"""
DeepSeek Web (chat.deepseek.com) provider adapter.
Reverse-engineered from chat.deepseek.com HAR capture (v2.10.0) and API endpoints:
- Auth: Bearer userToken (extracted from HAR or Chrome CDP localStorage)
- Client identity: Synchronized v2.10.0 headers, device ID, hif-leim token, and Shumei device profile
- PoW: DeepSeekHashV1 challenge solver via WASM / deepseek_pow
- Models: deepseek-chat (V3) and deepseek-reasoner (R1 with thinking tokens)
- Streaming: Server-Sent Events (SSE) with fragment tracking for thoughts and content.
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime
import hashlib
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, AsyncGenerator

import httpx

from agy_proxy.providers.base import BaseExternalProvider
from agy_proxy.providers.models import ExternalModelConfig
from agy_proxy.providers.web_prompt_utils import (
    WebToolCallStreamParser as _DSMLStreamParser,
    build_tool_schema_map as _build_tool_schema_map,
    extract_web_message_text as _extract_msg_text,
    format_web_continuation_prompt,
    format_web_prompt,
    parse_tool_calls_from_block as _parse_tool_calls_from_block,
    split_latest_turn as _split_latest_turn,
)

logger = logging.getLogger("agy_proxy.providers.deepseek_web")

_MAX_SESSION_TOKENS = 56000
_MAX_CACHED_SESSIONS = 200
_REFERENCE_TAG_RE = re.compile(r"\[reference:\d+\]")


def _parse_usage_breakdown(ub: Any) -> tuple[int, int, int]:
    """Parses DeepSeek usage_breakdown into (prompt_tokens, cached_tokens, completion_tokens)."""
    if not isinstance(ub, dict):
        return 0, 0, 0
    prompt_tokens = 0
    cached_tokens = 0
    completion_tokens = 0
    for section in ub.get("sections") or []:
        if not isinstance(section, dict):
            continue
        for item in section.get("items") or []:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip().lower()
            subtitle = str(item.get("subtitle") or "").strip().lower()
            qty_raw = str(item.get("quantity") or "")
            m = re.search(r"[\d,]+", qty_raw)
            if not m:
                continue
            try:
                qty = int(m.group(0).replace(",", ""))
            except ValueError:
                continue
            if title == "input":
                prompt_tokens += qty
                if "cache hit" in subtitle:
                    cached_tokens += qty
            elif title == "output":
                completion_tokens += qty
    return prompt_tokens, cached_tokens, completion_tokens

DEFAULT_CLIENT_VERSION = "2.10.2"
DEFAULT_CLIENT_BUNDLE_ID = "com.deepseek.chat"
DEFAULT_CLIENT_LOCALE = "en_US"
HIF_LEIM_URL = "https://hif-leim.deepseek.com/query"

_CLIENT_PROFILES: dict[str, dict[str, Any]] = {
    "web": {
        "user_agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
        ),
        "sec_ch_ua": '"Google Chrome";v="159", "Not/A)Brand";v="8", "Chromium";v="159"',
        "sec_ch_ua_mobile": "?0",
        "sec_ch_ua_platform": '"Linux"',
        "x_client_platform": "web",
        "x_device_model": "",
        "include_origin": True,
    },
    "mobile_web": {
        "user_agent": (
            "Mozilla/5.0 (Linux; Android 14; SM-A556B) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/159.0.0.0 Mobile Safari/537.36"
        ),
        "sec_ch_ua": '"Google Chrome";v="159", "Not/A)Brand";v="8", "Chromium";v="159"',
        "sec_ch_ua_mobile": "?1",
        "sec_ch_ua_platform": '"Android"',
        "x_client_platform": "web",
        "x_device_model": "",
        "include_origin": True,
    },
    "android": {
        "user_agent": f"DeepSeek/{DEFAULT_CLIENT_VERSION} Android/34",
        "sec_ch_ua": None,
        "sec_ch_ua_mobile": None,
        "sec_ch_ua_platform": None,
        "x_client_platform": "android",
        "x_device_model": "SM-A556B",
        "include_origin": False,
    },
}

_HAR_HEADER_TO_FIELD = {
    "user-agent": "user_agent",
    "sec-ch-ua": "sec_ch_ua",
    "sec-ch-ua-mobile": "sec_ch_ua_mobile",
    "sec-ch-ua-platform": "sec_ch_ua_platform",
    "x-client-platform": "client_platform",
    "x-client-version": "client_version",
    "x-client-locale": "client_locale",
    "x-client-bundle-id": "client_bundle_id",
    "x-client-timezone-offset": "timezone_offset",
    "x-device-id": "device_id",
    "x-device-model": "device_model",
    "x-hif-leim": "hif_leim",
    "x-shumei-device-id": "shumei_device_id",
}

_FIELD_TO_CONFIG_HEADER = {
    "user_agent": "User-Agent",
    "sec_ch_ua": "sec-ch-ua",
    "sec_ch_ua_mobile": "sec-ch-ua-mobile",
    "sec_ch_ua_platform": "sec-ch-ua-platform",
    "client_platform": "x-client-platform",
    "client_version": "x-client-version",
    "client_locale": "x-client-locale",
    "locale": "x-client-locale",
    "client_bundle_id": "x-client-bundle-id",
    "timezone_offset": "x-client-timezone-offset",
    "device_id": "x-device-id",
    "device_model": "x-device-model",
    "shumei_device_id": "x-shumei-device-id",
}


def _is_valid_shumei_device_id(val: Any) -> bool:
    """Validates DeepSeek Shumei SMSdk payload (real base64-JSON 'D...' or encrypted base64 'B...' blob; rejects test/hex strings)."""
    if not isinstance(val, str):
        return False
    s = val.strip()
    if len(s) < 24 or s[0] not in ("B", "D") or any(c.isspace() for c in s):
        return False
    raw_b64 = s[1:]
    # Enforce valid base64 padding if unpadded
    pad = (-len(raw_b64)) % 4
    padded = raw_b64 + ("=" * pad)
    try:
        decoded = base64.b64decode(padded, validate=True)
    except Exception:
        return False
    if s[0] == "D":
        try:
            obj = json.loads(decoded.decode("utf-8"))
            return isinstance(obj, dict) and ("appId" in obj or "organization" in obj)
        except Exception:
            return False
    return len(s) >= 64 and len(decoded) >= 32


def _is_invalid_token_message(msg: Any) -> bool:
    """Detects DeepSeek invalid/expired/revoked token messages regardless of casing."""
    if not msg:
        return False
    low = str(msg).lower()
    return any(p in low for p in ("invalid_token", "invalid token", "authorization failed", "unauthorized"))


def _get_local_timezone_offset() -> str:
    """Returns the local UTC offset in seconds as a string (e.g. '7200')."""
    offset = datetime.now().astimezone().utcoffset()
    return str(int(offset.total_seconds())) if offset is not None else "0"


def _decode_har_response_text(content: dict[str, Any]) -> str:
    """Decodes HAR response content text, handling optional base64 encoding."""
    text = content.get("text", "")
    if not text:
        return ""
    if content.get("encoding") == "base64":
        try:
            return base64.b64decode(text).decode("utf-8", errors="replace")
        except Exception:
            return ""
    return text


def _load_har_payload(raw_or_path: str | dict[str, Any]) -> tuple[Any, str | None]:
    """Parses raw HAR path, JSON text, dict, or raw bearer token string."""
    if not raw_or_path:
        return None, None
    if isinstance(raw_or_path, dict):
        return raw_or_path, None

    trimmed = raw_or_path.strip()
    if (trimmed.startswith("/") or trimmed.endswith(".har")) and Path(trimmed).is_file():
        try:
            with open(trimmed, "r", encoding="utf-8") as f:
                return json.load(f), None
        except Exception as e:
            logger.warning("Failed to parse HAR file %s: %s", trimmed, e)
            return trimmed, None
    if trimmed.startswith("{") and trimmed.endswith("}"):
        try:
            return json.loads(trimmed), None
        except Exception:
            return trimmed, None

    cleaned = trimmed.removeprefix("Bearer ").strip()
    if len(cleaned) > 20 and not cleaned.startswith("{"):
        return None, cleaned
    return trimmed, None


def extract_deepseek_session_from_har(raw_or_path: str | dict[str, Any]) -> dict[str, Any]:
    """
    Extracts token, user identity, client headers, device ID, hif-leim, and Shumei device ID
    from a HAR file, raw HAR JSON text/dict, or plain bearer token string.
    """
    session: dict[str, Any] = {
        "token": None,
        "email": None,
        "user_id": None,
        "user_agent": None,
        "sec_ch_ua": None,
        "sec_ch_ua_mobile": None,
        "sec_ch_ua_platform": None,
        "client_platform": None,
        "client_version": None,
        "client_locale": None,
        "client_bundle_id": None,
        "timezone_offset": None,
        "device_id": None,
        "device_model": None,
        "shumei_device_id": None,
        "hif_leim": None,
    }

    data, raw_token = _load_har_payload(raw_or_path)
    if raw_token:
        session["token"] = raw_token
        return session
    if not isinstance(data, dict):
        return session

    entries = data.get("log", {}).get("entries", [])
    for e in reversed(entries):
        req = e.get("request", {})
        resp = e.get("response", {})
        url = req.get("url", "")
        text = _decode_har_response_text(resp.get("content", {}))

        # 1. Extract user token and profile from /users/current or biz_data responses
        if not session["token"] and text and ('"token"' in text or "token" in text) and ('"user"' in text or "biz_data" in text):
            try:
                payload = json.loads(text)
                b_data = payload.get("data", {}).get("biz_data", {})
                if b_data and isinstance(b_data, dict):
                    u = b_data.get("user") or b_data
                    if isinstance(u, dict) and u.get("token"):
                        session["token"] = u.get("token")
                        session["email"] = u.get("email")
                        session["user_id"] = u.get("id")
            except Exception:
                pass

        # 2. Extract hif-leim value from hif-leim.deepseek.com/query response if not captured in request headers
        if not session["hif_leim"] and "hif-leim.deepseek.com/query" in url and text:
            try:
                hif_val = json.loads(text).get("data", {}).get("biz_data", {}).get("value")
                if hif_val:
                    session["hif_leim"] = str(hif_val)
            except Exception:
                pass

        # 3. Extract client headers & Authorization from DeepSeek requests
        if "deepseek.com" in url or not url:
            for h in req.get("headers", []):
                h_name = str(h.get("name", "")).lower()
                h_val = str(h.get("value", ""))
                if h_name == "authorization" and not session["token"] and "Bearer " in h_val:
                    session["token"] = h_val.replace("Bearer ", "").strip()
                elif h_name in _HAR_HEADER_TO_FIELD:
                    field = _HAR_HEADER_TO_FIELD[h_name]
                    if session[field] is None:
                        session[field] = h_val

        # 4. Extract shumei_device_id from /chat/completion POST payload
        if not session["shumei_device_id"] and "/api/v0/chat/completion" in url:
            post_text = req.get("postData", {}).get("text", "")
            if post_text and "shumei_device_id" in post_text:
                try:
                    body = json.loads(post_text)
                    smid = body.get("shumei_device_id")
                    if _is_valid_shumei_device_id(smid):
                        session["shumei_device_id"] = str(smid).strip()
                except Exception:
                    pass

    return session


def extract_deepseek_token_from_har(raw_or_path: str | dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """
    Extracts (token, email, user_id) from:
    - Path to a .har file (e.g. ~/.config/agy-proxy/har/chat.deepseek.com.har)
    - Raw HAR JSON text or dict
    - Plain token string (starts with BDW/ or dsu... or raw bearer)
    """
    session = extract_deepseek_session_from_har(raw_or_path)
    return session["token"], session["email"], session["user_id"]


def _normalize_tool_calls_for_hash(tool_calls: Any) -> list[tuple[str, str]]:
    if not isinstance(tool_calls, list):
        return []
    out: list[tuple[str, str]] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        name = str(fn.get("name", ""))
        raw_args = fn.get("arguments", "{}")
        try:
            args_obj = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
            args_canon = json.dumps(args_obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            args_canon = str(raw_args)
        out.append((name, args_canon))
    return out


def _hash_turn_prefix(prefix_msgs: list[dict[str, Any]]) -> str:
    """Computes a stable hash over conversation turns (ignoring dynamic system timestamps)."""
    canon = []
    for m in prefix_msgs:
        role = str(m.get("role", "")).lower()
        text = _extract_msg_text(m.get("content", ""))
        tcs = _normalize_tool_calls_for_hash(m.get("tool_calls"))
        canon.append([role, text, tcs])
    raw = json.dumps(canon, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class _CurlCffiResponseAdapter:
    """Adapts curl_cffi Response to the httpx.Response interface expected by DeepSeekWebProvider."""

    def __init__(self, resp: Any):
        self._resp = resp
        self.status_code: int = int(getattr(resp, "status_code", 0))
        self.headers = getattr(resp, "headers", {}) or {}

    @property
    def text(self) -> str:
        return getattr(self._resp, "text", "") or ""

    def json(self) -> Any:
        return self._resp.json()

    async def aread(self) -> bytes:
        if hasattr(self._resp, "acontent"):
            return await self._resp.acontent()
        return getattr(self._resp, "content", b"") or b""

    async def aiter_lines(self) -> AsyncGenerator[str, None]:
        async for raw_line in self._resp.aiter_lines():
            if isinstance(raw_line, (bytes, bytearray)):
                yield raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            else:
                yield str(raw_line).rstrip("\r\n")

    async def aclose(self) -> None:
        if hasattr(self._resp, "aclose"):
            await self._resp.aclose()


class _CurlCffiStreamContext:
    """Async context manager emulating httpx.AsyncClient.stream() over curl_cffi Chrome TLS/HTTP2."""

    def __init__(self, session: Any, method: str, url: str, kwargs: dict[str, Any]):
        self._session = session
        self._method = method
        self._url = url
        self._kwargs = kwargs
        self._adapted: _CurlCffiResponseAdapter | None = None

    async def __aenter__(self) -> _CurlCffiResponseAdapter:
        raw_resp = await self._session.request(self._method, self._url, stream=True, **self._kwargs)
        self._adapted = _CurlCffiResponseAdapter(raw_resp)
        return self._adapted

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        if self._adapted is not None:
            try:
                await self._adapted.aclose()
            except Exception:
                pass
        return False


class _CurlCffiClientAdapter:
    """Wraps curl_cffi.requests.AsyncSession(impersonate='chrome') with an httpx-compatible async API."""

    def __init__(self, timeout: float = 120.0, proxy: str | None = None):
        from curl_cffi.requests import AsyncSession as CffiAsyncSession

        kwargs: dict[str, Any] = {"impersonate": "chrome", "timeout": timeout}
        if proxy:
            kwargs["proxy"] = proxy
        self._session = CffiAsyncSession(**kwargs)
        self.is_closed = False

    async def get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> _CurlCffiResponseAdapter:
        req_kw: dict[str, Any] = {}
        if params is not None:
            req_kw["params"] = params
        if headers is not None:
            req_kw["headers"] = headers
        if timeout is not None:
            req_kw["timeout"] = timeout
        resp = await self._session.get(url, **req_kw)
        return _CurlCffiResponseAdapter(resp)

    async def post(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json: Any = None,
        files: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> _CurlCffiResponseAdapter:
        req_kw: dict[str, Any] = {}
        if headers is not None:
            req_kw["headers"] = headers
        if timeout is not None:
            req_kw["timeout"] = timeout
        if files:
            from curl_cffi import CurlMime

            mp = CurlMime()
            try:
                for field_name, spec in files.items():
                    if isinstance(spec, tuple):
                        fname = spec[0] if len(spec) > 0 else "file.bin"
                        fdata = spec[1] if len(spec) > 1 else b""
                        fmime = spec[2] if len(spec) > 2 else "application/octet-stream"
                        mp.addpart(field_name, content_type=fmime, filename=fname, data=fdata)
                resp = await self._session.post(url, multipart=mp, **req_kw)
            finally:
                try:
                    mp.close()
                except Exception:
                    pass
            return _CurlCffiResponseAdapter(resp)
        if json is not None:
            req_kw["json"] = json
        resp = await self._session.post(url, **req_kw)
        return _CurlCffiResponseAdapter(resp)

    def stream(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json: Any = None,
        timeout: float | None = None,
    ) -> _CurlCffiStreamContext:
        req_kw: dict[str, Any] = {}
        if headers is not None:
            req_kw["headers"] = headers
        if json is not None:
            req_kw["json"] = json
        if timeout is not None:
            req_kw["timeout"] = timeout
        return _CurlCffiStreamContext(self._session, method, url, req_kw)

    async def aclose(self) -> None:
        if not self.is_closed:
            self.is_closed = True
            try:
                await self._session.close()
            except Exception:
                pass


class DeepSeekWebProvider(BaseExternalProvider):
    """
    Direct web adapter for chat.deepseek.com (v2.10.0) sessions.
    Supports synchronized browser/mobile-web fingerprints, hif-leim header fetching,
    Shumei device profile attachment, PoW solving, and multi-turn session reuse.
    """

    DEFAULT_BASE_URL = "https://chat.deepseek.com/api/v0"

    def __init__(self, config):
        if not config.base_url or "api.deepseek.com" in config.base_url:
            config.base_url = self.DEFAULT_BASE_URL
        if not getattr(config, "models", None):
            from agy_proxy.providers.models import DEFAULT_PROVIDER_PRESETS, ExternalModelConfig
            preset_models = DEFAULT_PROVIDER_PRESETS.get("deepseek-web", {}).get("models", [])
            config.models = [ExternalModelConfig(**m) for m in preset_models]
        super().__init__(config)
        self.cached_user_email: str | None = None
        self.cached_user_id: str | None = None
        # Maps (is_reasoning, prefix_hash) -> {"session_id": str, "parent_message_id": int, "accumulated_tokens": int}
        self._chat_sessions: dict[tuple[bool, str], dict[str, Any]] = {}
        # Anti-hammering and account security protection
        self._last_rejected_token: str | None = None
        self._last_cdp_attempt_ts: float = 0.0
        self._cdp_cooldown_sec: float = 30.0
        self._cdp_lock = asyncio.Lock()

        # Synchronized client fingerprint / session metadata (hydrated from HAR or CDP when available)
        self._client_ua: str | None = None
        self._sec_ch_ua: str | None = None
        self._sec_ch_ua_mobile: str | None = None
        self._sec_ch_ua_platform: str | None = None
        self._client_platform: str | None = None
        self._client_version: str | None = None
        self._client_locale: str | None = None
        self._client_bundle_id: str | None = None
        self._timezone_offset: str | None = None
        self._device_id: str | None = None
        self._device_model: str | None = None
        self._shumei_device_id: str | None = None
        self._hif_leim: str | None = None
        self._hif_leim_expires_at: float = 0.0
        self._har_metadata_checked: bool = False
        self._hydrate_from_config_headers()

    def _hydrate_from_config_headers(self) -> None:
        """Restores synchronized browser/device fingerprint fields from persisted config.headers."""
        cfg_headers = self.config.headers or {}
        if not cfg_headers:
            return
        meta: dict[str, Any] = {}
        bad_smid_keys: list[str] = []
        for k, v in list(cfg_headers.items()):
            if v is None:
                continue
            low_k = str(k).lower()
            if low_k == "x-shumei-device-id" and not _is_valid_shumei_device_id(v):
                bad_smid_keys.append(k)
                continue
            field = _HAR_HEADER_TO_FIELD.get(low_k)
            if field:
                meta[field] = str(v)
        for bk in bad_smid_keys:
            cfg_headers.pop(bk, None)
        if meta:
            self._apply_session_metadata(meta, persist_to_headers=False)

    async def get_http_client(self) -> Any:
        """Returns a Chrome TLS/HTTP2 impersonating client (curl_cffi) when available, else httpx."""
        if self._http_client is None or getattr(self._http_client, "is_closed", False):
            effective_proxy = (
                self.config.proxy_url
                or os.environ.get("AGY_UPSTREAM_PROXY")
                or os.environ.get("ALL_PROXY")
                or None
            )
            no_cffi = os.environ.get("AGY_PROXY_DEEPSEEK_NO_CFFI", "").strip().lower() in ("1", "true", "yes")
            if not no_cffi:
                try:
                    self._http_client = _CurlCffiClientAdapter(
                        timeout=float(self.config.timeout or 120.0),
                        proxy=effective_proxy,
                    )
                    return self._http_client
                except Exception as e:
                    logger.debug("[DeepSeek Web] curl_cffi unavailable, falling back to httpx: %s", e)
            return await super().get_http_client()
        return self._http_client

    def _apply_session_metadata(self, meta: dict[str, Any], persist_to_headers: bool = False) -> None:
        """Applies extracted HAR or CDP client metadata onto this provider instance."""
        if meta.get("email"):
            self.cached_user_email = str(meta["email"])
        if meta.get("user_id"):
            self.cached_user_id = str(meta["user_id"])

        for meta_key, attr in (
            ("user_agent", "_client_ua"),
            ("sec_ch_ua", "_sec_ch_ua"),
            ("sec_ch_ua_mobile", "_sec_ch_ua_mobile"),
            ("sec_ch_ua_platform", "_sec_ch_ua_platform"),
            ("client_platform", "_client_platform"),
            ("client_version", "_client_version"),
            ("client_locale", "_client_locale"),
            ("locale", "_client_locale"),
            ("client_bundle_id", "_client_bundle_id"),
            ("timezone_offset", "_timezone_offset"),
            ("device_id", "_device_id"),
        ):
            val = meta.get(meta_key)
            if val:
                setattr(self, attr, str(val))

        smid_val = meta.get("shumei_device_id")
        if smid_val is not None:
            if _is_valid_shumei_device_id(smid_val):
                self._shumei_device_id = str(smid_val).strip()
            else:
                self._shumei_device_id = None
                if self.config.headers:
                    self.config.headers.pop("x-shumei-device-id", None)

        if meta.get("device_model") is not None:
            self._device_model = str(meta["device_model"])
        if meta.get("hif_leim"):
            self._hif_leim = str(meta["hif_leim"])
            # HAR hif-leim may be stale; keep a short grace window only if none fetched live
            if self._hif_leim_expires_at == 0.0:
                self._hif_leim_expires_at = time.time() + 120.0

        if persist_to_headers:
            if self.config.headers is None:
                self.config.headers = {}
            for meta_key, hdr_name in _FIELD_TO_CONFIG_HEADER.items():
                val = meta.get(meta_key)
                if meta_key == "shumei_device_id" and not _is_valid_shumei_device_id(val):
                    self.config.headers.pop(hdr_name, None)
                    continue
                if val is not None and (val != "" or meta_key == "device_model"):
                    self.config.headers[hdr_name] = str(val)

    def _hydrate_from_har(self, require_token_match: str | None = None) -> str | None:
        """Scans portable HAR search paths and hydrates token and/or matching session metadata."""
        from agy_proxy.config import get_har_search_paths

        for candidate_har in get_har_search_paths(["chat.deepseek.com.har"], ["*deepseek*.har"]):
            if not candidate_har.is_file():
                continue
            session = extract_deepseek_session_from_har(str(candidate_har))
            tok = session.get("token")
            if not tok:
                continue
            if require_token_match and tok != require_token_match:
                continue
            self._apply_session_metadata(session)
            return str(tok)
        return None

    @property
    def token(self) -> str:
        """Returns the active userToken, hydrating from local HAR if configured key is empty."""
        t = (self.config.api_key or "").strip()
        if not t:
            found = self._hydrate_from_har(require_token_match=None)
            if found:
                t = found
                self.config.api_key = t
                self._har_metadata_checked = True
        elif not self._har_metadata_checked:
            self._har_metadata_checked = True
            self._hydrate_from_har(require_token_match=t)
        return t

    @token.setter
    def token(self, val: str) -> None:
        """Sets the active userToken."""
        clean = (val or "").strip()
        self.config.api_key = clean
        if hasattr(self, "_api_key"):
            self._api_key = clean
        if clean and clean != self._last_rejected_token:
            self._last_rejected_token = None

    def _ensure_device_id(self) -> str:
        """Returns hydrated device ID or a stable UUIDv5 derived from the active token."""
        if self._device_id:
            return self._device_id
        seed = (self.config.api_key or self.id or "deepseek-web").strip()
        self._device_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"deepseek-device:{seed}"))
        return self._device_id

    def _resolve_profile_name(self) -> str:
        """Determines active header profile ('web', 'mobile_web', or 'android')."""
        cfg_headers = self.config.headers or {}
        explicit = str(cfg_headers.get("x-client-profile") or "").strip().lower()
        if explicit in _CLIENT_PROFILES:
            return explicit
        if self._client_ua and "Mobile" in self._client_ua and "Android" in self._client_ua:
            return "mobile_web"
        return "web"

    def _persist_refreshed_config(self, new_token: str, new_name: str | None) -> None:
        """Persists refreshed token, display name, and synchronized fingerprint headers if registered."""
        try:
            from agy_proxy.providers import external_provider_manager
            if not external_provider_manager:
                return
            existing = external_provider_manager.providers.get(self.id)
            if not existing:
                return
            existing.api_key = new_token
            if new_name:
                existing.name = new_name
            if not existing.models and self.config.models:
                existing.models = list(self.config.models)
            if self.config.headers:
                if existing.headers is None:
                    existing.headers = {}
                existing.headers.update(self.config.headers)
            if existing.headers and "x-shumei-device-id" in existing.headers:
                if not _is_valid_shumei_device_id(existing.headers.get("x-shumei-device-id")):
                    existing.headers.pop("x-shumei-device-id", None)
            external_provider_manager.save()
        except Exception as save_err:
            logger.debug("[DeepSeek Web] Failed to persist refreshed config: %s", save_err)

    async def _attempt_cdp_token_refresh(self) -> bool:
        """
        Attempts transparently to extract and update userToken (and browser fingerprint)
        via Chrome CDP. Enforces cooldown and anti-hammering guards to prevent repeated
        knocks and protect user account from security blocks.
        """
        async with self._cdp_lock:
            now = time.time()
            if (now - self._last_cdp_attempt_ts) < self._cdp_cooldown_sec:
                logger.debug(
                    "[DeepSeek Web] CDP refresh cooldown active (%.1fs remaining), skipping extra knock",
                    self._cdp_cooldown_sec - (now - self._last_cdp_attempt_ts),
                )
                return False

            self._last_cdp_attempt_ts = now

            try:
                from agy_proxy.providers.cdp_sync import extract_deepseek_via_cdp
                refreshed = await extract_deepseek_via_cdp()
                if not (refreshed and refreshed.get("token")):
                    return False

                new_token = str(refreshed["token"]).strip()

                # Anti-hammer safeguard: If extracted token is identical to the one that was just rejected,
                # do NOT retry to prevent account ban!
                if self._last_rejected_token and new_token == self._last_rejected_token:
                    logger.warning(
                        "[DeepSeek Web] CDP extracted the same token that was rejected. "
                        "Aborting retry to prevent account block. Please log into https://chat.deepseek.com in Chrome."
                    )
                    return False

                if new_token == self.token and self._last_rejected_token:
                    return False

                self.token = new_token
                self.config.api_key = new_token
                self._last_rejected_token = None
                self._apply_session_metadata(refreshed, persist_to_headers=True)

                if refreshed.get("username") and not self.cached_user_id:
                    self.cached_user_id = str(refreshed["username"])
                if refreshed.get("name"):
                    self.config.name = str(refreshed["name"])

                self._persist_refreshed_config(new_token, refreshed.get("name"))
                logger.info("[DeepSeek Web] Successfully refreshed userToken via CDP with fresh credentials")
                return True
            except Exception as ref_err:
                logger.debug("[DeepSeek Web] Inline CDP token refresh attempt failed: %s", ref_err)
            return False

    def get_auth_headers(
        self,
        referer: str | None = None,
        include_origin: bool | None = None,
        sec_fetch_site: str = "same-origin",
    ) -> dict[str, str]:
        """Constructs v2.10.2 headers synchronized with the active browser/HAR session."""
        tok = self.token
        profile_name = self._resolve_profile_name()
        profile = _CLIENT_PROFILES[profile_name]
        use_origin = profile["include_origin"] if include_origin is None else include_origin
        locale_val = self._client_locale or DEFAULT_CLIENT_LOCALE
        accept_lang = f"{locale_val.replace('_', '-')},en;q=0.9" if not locale_val.lower().startswith("en") else "en-US,en;q=0.9"

        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "*/*",
            "User-Agent": self._client_ua or profile["user_agent"],
            "x-client-platform": self._client_platform or profile["x_client_platform"],
            "x-client-version": self._client_version or DEFAULT_CLIENT_VERSION,
            "x-client-locale": locale_val,
            "x-client-bundle-id": self._client_bundle_id or DEFAULT_CLIENT_BUNDLE_ID,
            "x-client-timezone-offset": self._timezone_offset or _get_local_timezone_offset(),
            "x-device-id": self._ensure_device_id(),
            "x-device-model": self._device_model if self._device_model is not None else profile["x_device_model"],
            "Referer": referer or "https://chat.deepseek.com/",
        }

        if profile_name != "android":
            effective_ua = headers["User-Agent"]
            sec_ch_ua = self._sec_ch_ua
            if not sec_ch_ua:
                if self._client_ua:
                    m = re.search(r"Chrome/(\d+)", effective_ua)
                    sec_ch_ua = (
                        f'"Google Chrome";v="{m.group(1)}", "Not/A)Brand";v="8", "Chromium";v="{m.group(1)}"'
                        if m
                        else profile["sec_ch_ua"]
                    )
                else:
                    sec_ch_ua = profile["sec_ch_ua"]
            sec_ch_mobile = self._sec_ch_ua_mobile or profile["sec_ch_ua_mobile"]
            sec_ch_platform = self._sec_ch_ua_platform or profile["sec_ch_ua_platform"]
            headers["Accept-Language"] = accept_lang
            if sec_ch_ua:
                headers["sec-ch-ua"] = sec_ch_ua
            if sec_ch_mobile:
                headers["sec-ch-ua-mobile"] = sec_ch_mobile
            if sec_ch_platform:
                headers["sec-ch-ua-platform"] = sec_ch_platform
            headers["sec-fetch-dest"] = "empty"
            headers["sec-fetch-mode"] = "cors"
            headers["sec-fetch-site"] = sec_fetch_site
            headers["priority"] = "u=1, i"

        if use_origin and profile_name != "android":
            headers["Origin"] = "https://chat.deepseek.com"
        if tok:
            headers["Authorization"] = f"Bearer {tok}"

        if self.config.headers:
            for k, v in self.config.headers.items():
                if k.lower() in ("x-client-profile", "x-shumei-device-id", "x-tool-style"):
                    continue
                headers[k] = v
        return headers

    async def _ensure_hif_leim(self, client: httpx.AsyncClient) -> str | None:
        """
        Fetches and caches the short-lived routing/integrity token from hif-leim.deepseek.com/query.
        Fails softly so chat requests still proceed in offline/mocked environments.
        """
        now = time.time()
        if self._hif_leim and now < self._hif_leim_expires_at:
            return self._hif_leim

        if not hasattr(client, "get"):
            return self._hif_leim

        try:
            headers = self.get_auth_headers(
                referer="https://chat.deepseek.com/",
                include_origin=True,
                sec_fetch_site="same-site",
            )
            headers.pop("Authorization", None)
            headers.pop("Content-Type", None)
            headers.pop("x-device-id", None)
            headers.pop("x-device-model", None)
            resp = await client.get(HIF_LEIM_URL, headers=headers, timeout=4.0)
            if getattr(resp, "status_code", None) == 200:
                payload = resp.json()
                val = payload.get("data", {}).get("biz_data", {}).get("value")
                if val:
                    ttl = 600.0
                    raw_ttl = getattr(resp, "headers", {}).get("x-hif-ttl")
                    if raw_ttl:
                        try:
                            ttl = max(30.0, float(raw_ttl))
                        except Exception:
                            pass
                    self._hif_leim = str(val)
                    self._hif_leim_expires_at = time.time() + ttl
                    return self._hif_leim
        except Exception as e:
            logger.debug("[DeepSeek Web] Optional hif-leim fetch skipped: %s", e)
        return self._hif_leim

    async def check_device(self, client: httpx.AsyncClient | None = None) -> str | None:
        """
        Calls /api/v0/users/auth_token/check_device and applies any server-issued token rotation.
        Returns rotated token string if rotated, else None.
        """
        if not self.token:
            return None
        http_client = client or await self.get_http_client()
        if not hasattr(http_client, "post"):
            return None
        try:
            headers = self.get_auth_headers()
            body = {
                "device_id": self._ensure_device_id(),
                "device_model": self._device_model or "",
            }
            resp = await http_client.post(
                f"{self.base_url}/users/auth_token/check_device",
                headers=headers,
                json=body,
                timeout=8.0,
            )
            if getattr(resp, "status_code", None) == 200:
                data = resp.json()
                if data.get("code") == 0:
                    rotated = data.get("data", {}).get("biz_data", {}).get("rotate")
                    if isinstance(rotated, str) and rotated.strip():
                        new_tok = rotated.strip()
                        self.token = new_tok
                        self._persist_refreshed_config(new_tok, None)
                        logger.info("[DeepSeek Web] Applied rotated userToken from check_device")
                        return new_tok
        except Exception as e:
            logger.debug("[DeepSeek Web] check_device check skipped: %s", e)
        return None

    async def _post_with_cdp_refresh(
        self,
        client: httpx.AsyncClient,
        url: str,
        json_body: dict[str, Any],
        error_prefix: str,
        referer: str | None = None,
    ) -> dict[str, Any]:
        """Posts JSON to DeepSeek API, refreshing via CDP once if token is invalid, and failing fast if already rejected."""
        tok = self.token
        if self._last_rejected_token and tok and tok == self._last_rejected_token:
            if not await self._attempt_cdp_token_refresh():
                raise RuntimeError(
                    "DeepSeek Web Authorization Failed (invalid token): token already rejected; "
                    "re-login or Sync CDP/HAR before retrying."
                )

        headers = self.get_auth_headers(referer=referer)
        resp = await client.post(url, headers=headers, json=json_body, timeout=10.0)
        if resp.status_code == 401:
            self._last_rejected_token = self.token
            if await self._attempt_cdp_token_refresh():
                headers = self.get_auth_headers(referer=referer)
                resp = await client.post(url, headers=headers, json=json_body, timeout=10.0)
        if resp.status_code != 200:
            raise RuntimeError(f"{error_prefix} ({resp.status_code}): {resp.text}")
        data = resp.json()

        if data.get("code") != 0 and _is_invalid_token_message(data.get("msg")):
            self._last_rejected_token = self.token
            if await self._attempt_cdp_token_refresh():
                headers = self.get_auth_headers(referer=referer)
                retry_resp = await client.post(url, headers=headers, json=json_body, timeout=10.0)
                if retry_resp.status_code == 200:
                    data = retry_resp.json()

        return data

    async def _solve_pow_challenge(
        self,
        client: httpx.AsyncClient,
        target_path: str = "/api/v0/chat/completion",
        referer: str | None = None,
    ) -> str:
        """
        Requests and solves a Proof-of-Work challenge using DeepSeekHashV1 via deepseek_pow WASM.
        Returns base64-encoded x-ds-pow-response header (compact JSON matching browser JSON.stringify).
        """
        eff_referer = referer or getattr(self, "_active_session_referer", None)
        ch_data = await self._post_with_cdp_refresh(
            client,
            f"{self.base_url}/chat/create_pow_challenge",
            {"target_path": target_path},
            "DeepSeek PoW creation failed with status",
            referer=eff_referer,
        )
        if ch_data.get("code") != 0:
            raise RuntimeError(f"DeepSeek PoW error: {ch_data.get('msg')}")

        ch = ch_data.get("data", {}).get("biz_data", {}).get("challenge")
        if not ch:
            raise RuntimeError(f"DeepSeek PoW challenge payload missing: {ch_data}")

        def _solve():
            try:
                import typing as _typing

                if not hasattr(_typing, "override"):
                    _typing.override = lambda fn: fn
                from deepseek_pow import Challenge, registry
                solver = registry.get(ch["algorithm"])
                c_obj = Challenge(
                    algorithm=ch["algorithm"],
                    challenge=ch["challenge"],
                    salt=ch["salt"],
                    difficulty=ch["difficulty"],
                    expire_at=ch["expire_at"],
                    signature=ch["signature"],
                    target_path=ch.get("target_path") or target_path,
                )
                solution = solver.solve(c_obj)
                return int(solution.answer)
            except Exception as e:
                logger.error("DeepSeek PoW computation error: %s", e)
                raise

        answer = await asyncio.to_thread(_solve)

        pow_dict = {
            "algorithm": ch["algorithm"],
            "challenge": ch["challenge"],
            "salt": ch["salt"],
            "answer": answer,
            "signature": ch["signature"],
            "target_path": target_path,
        }
        return base64.b64encode(json.dumps(pow_dict, separators=(",", ":")).encode("utf-8")).decode("utf-8")

    @staticmethod
    def _extract_attachments_from_messages(messages: list[dict[str, Any]]) -> list[tuple[bytes, str, str]]:
        """Extracts (bytes, filename, mime_type) from OpenAI image_url / input_image / file content parts."""
        attachments: list[tuple[bytes, str, str]] = []
        idx = 0
        for msg in messages:
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for item in content:
                if not isinstance(item, dict):
                    continue
                itype = item.get("type")
                if itype in ("image_url", "input_image"):
                    raw_img = item.get("image_url")
                    img_url = raw_img.get("url", "") if isinstance(raw_img, dict) else (raw_img if isinstance(raw_img, str) else "")
                    if isinstance(img_url, str) and img_url.startswith("data:") and "," in img_url:
                        try:
                            header, b64_data = img_url.split(",", 1)
                            mime = header.split(";")[0].replace("data:", "").strip() or "image/jpeg"
                            ext = mime.split("/")[-1].split("+")[0] or "jpg"
                            if ext == "jpeg":
                                ext = "jpg"
                            attachments.append((base64.b64decode(b64_data), f"image_{idx}.{ext}", mime))
                            idx += 1
                        except Exception:
                            pass
                elif itype == "file":
                    fobj = item.get("file") or {}
                    if not isinstance(fobj, dict):
                        continue
                    file_data = fobj.get("file_data") or ""
                    filename = str(fobj.get("filename") or f"file_{idx}.bin")
                    if isinstance(file_data, str) and file_data:
                        try:
                            if file_data.startswith("data:") and "," in file_data:
                                header, b64_data = file_data.split(",", 1)
                                mime = header.split(";")[0].replace("data:", "").strip() or "application/octet-stream"
                            else:
                                b64_data = file_data
                                mime = "application/octet-stream"
                            attachments.append((base64.b64decode(b64_data), filename, mime))
                            idx += 1
                        except Exception:
                            pass
        return attachments

    async def _upload_file(
        self,
        client: httpx.AsyncClient,
        file_bytes: bytes,
        filename: str,
        mime_type: str,
        is_reasoning: bool = False,
        referer: str | None = None,
    ) -> str | None:
        """
        Uploads an image or file to DeepSeek Web (/api/v0/file/upload_file) with PoW,
        then polls /api/v0/file/fetch_files until parsing completes (SUCCESS).
        """
        if not hasattr(client, "post"):
            return None
        try:
            eff_referer = referer or getattr(self, "_active_session_referer", None) or "https://chat.deepseek.com/"
            self._active_session_referer = eff_referer
            pow_header = await self._solve_pow_challenge(
                client,
                target_path="/api/v0/file/upload_file",
            )
            headers = self.get_auth_headers(referer=eff_referer)
            headers.pop("Content-Type", None)
            headers["x-ds-pow-response"] = pow_header
            headers["x-file-size"] = str(len(file_bytes))
            headers["x-model-type"] = "default"
            headers["x-thinking-enabled"] = "1" if is_reasoning else "0"

            resp = await client.post(
                f"{self.base_url}/file/upload_file",
                headers=headers,
                files={"file": (filename, file_bytes, mime_type)},
                timeout=60.0,
            )
            if resp.status_code != 200:
                logger.warning("[DeepSeek Web] File upload failed (%s): %s", resp.status_code, resp.text[:200])
                return None

            data = resp.json()
            if data.get("code") != 0:
                logger.warning("[DeepSeek Web] File upload API error: %s", data.get("msg") or data)
                return None

            biz = (data.get("data") or {}).get("biz_data") or {}
            file_id = biz.get("id")
            status = biz.get("status")
            if not file_id:
                return None

            if status not in ("SUCCESS", "FAILED") and hasattr(client, "get"):
                poll_headers = self.get_auth_headers(referer=eff_referer, include_origin=False)
                poll_headers.pop("Content-Type", None)
                for _ in range(20):
                    await asyncio.sleep(0.5)
                    poll_resp = await client.get(
                        f"{self.base_url}/file/fetch_files",
                        params={"file_ids": file_id},
                        headers=poll_headers,
                        timeout=10.0,
                    )
                    if poll_resp.status_code != 200:
                        continue
                    files = ((poll_resp.json().get("data") or {}).get("biz_data") or {}).get("files") or []
                    if files and isinstance(files[0], dict):
                        status = files[0].get("status")
                        if status in ("SUCCESS", "FAILED"):
                            break

            if status == "FAILED":
                logger.warning("[DeepSeek Web] Uploaded file %s failed parsing", file_id)
                return None
            return str(file_id)
        except Exception as e:
            logger.warning("[DeepSeek Web] File upload exception: %s", e)
            return None

    async def _create_chat_session(self, client: httpx.AsyncClient) -> str:
        """Creates a new ephemeral chat session ID on DeepSeek Web."""
        data = await self._post_with_cdp_refresh(
            client,
            f"{self.base_url}/chat_session/create",
            {},
            "Failed to create DeepSeek chat session",
        )

        if data.get("code") != 0:
            msg = data.get("msg")
            if msg == "INVALID_TOKEN":
                raise RuntimeError(
                    "DeepSeek chat session creation rejected: INVALID_TOKEN. "
                    "Your DeepSeek Web userToken is invalid or expired. "
                    "Please log into https://chat.deepseek.com in Chrome browser and refresh credentials via dashboard."
                )
            raise RuntimeError(f"DeepSeek chat session creation rejected: {msg}")

        sess_id = data.get("data", {}).get("biz_data", {}).get("chat_session", {}).get("id")
        if not sess_id:
            raise RuntimeError(f"Missing chat_session id in response: {data}")
        return sess_id

    async def test_connection(self) -> dict[str, Any]:
        """Tests user token validity against /api/v0/users/current."""
        t0 = time.time()
        client = await self.get_http_client()
        headers = self.get_auth_headers(include_origin=False)
        headers.pop("Content-Type", None)

        if not self.token:
            return {
                "ok": False,
                "success": False,
                "latency_ms": 0,
                "provider": self.name,
                "error": "No userToken configured. Please import chat.deepseek.com.har or paste userToken.",
            }

        try:
            resp = await client.get(f"{self.base_url}/users/current", headers=headers, timeout=10.0)
            latency_ms = round((time.time() - t0) * 1000, 1)

            if resp.status_code == 200:
                data = resp.json()
                if data.get("code") != 0 or not data.get("data"):
                    err_msg = data.get("msg") or "Authentication failed (invalid token)"
                    return {
                        "ok": False,
                        "success": False,
                        "latency_ms": latency_ms,
                        "status_code": resp.status_code,
                        "provider": self.name,
                        "error": f"DeepSeek Web: {err_msg}",
                    }

                biz = data.get("data", {}).get("biz_data") or {}
                email = biz.get("email") or "Verified Web User"
                user_id = biz.get("id") or "unknown"
                self.cached_user_email = email
                self.cached_user_id = user_id
                await self.check_device(client)
                return {
                    "ok": True,
                    "success": True,
                    "latency_ms": latency_ms,
                    "status_code": 200,
                    "provider": self.name,
                    "email": email,
                    "user_id": user_id,
                    "message": f"Connected to DeepSeek Web as {email} ({latency_ms}ms)",
                }
            elif resp.status_code in (401, 403):
                return {
                    "ok": False,
                    "success": False,
                    "latency_ms": latency_ms,
                    "status_code": resp.status_code,
                    "provider": self.name,
                    "error": f"DeepSeek authentication failed ({resp.status_code}). User token may be expired.",
                }
            else:
                return {
                    "ok": False,
                    "success": False,
                    "latency_ms": latency_ms,
                    "status_code": resp.status_code,
                    "provider": self.name,
                    "error": f"DeepSeek Web returned status {resp.status_code}: {resp.text[:150]}",
                }
        except Exception as e:
            latency_ms = round((time.time() - t0) * 1000, 1)
            return {
                "ok": False,
                "success": False,
                "latency_ms": latency_ms,
                "provider": self.name,
                "error": f"Connection error: {str(e)}",
            }

    async def discover_models(self) -> list[ExternalModelConfig]:
        """Returns the native 2026 models supported by DeepSeek Web."""
        return [
            ExternalModelConfig(
                id="deepseek-flash",
                display_name="DeepSeek-V4.1-Flash (Web · Instant)",
                context_window=1048576,
                max_output_tokens=393216,
                supports_tools=True,
                supports_thinking=False,
                supports_vision=True,
                is_fallback=True,
                enabled=True,
            ),
            ExternalModelConfig(
                id="deepseek-v4-pro",
                display_name="DeepSeek-V4-Pro (Web · Expert / DeepThink)",
                context_window=1048576,
                max_output_tokens=393216,
                supports_tools=True,
                supports_thinking=True,
                supports_vision=True,
                is_fallback=True,
                enabled=True,
            ),
        ]

    def _resolve_tool_style(self) -> str:
        """Selects tool formatting style ('dsml' default or 'tool_call' via x-tool-style / env)."""
        cfg_headers = self.config.headers or {}
        for k, v in cfg_headers.items():
            if str(k).lower() == "x-tool-style" and v:
                val = str(v).strip().lower()
                if val in ("dsml", "tool_call"):
                    return val
        env_style = os.environ.get("AGY_PROXY_DEEPSEEK_TOOL_STYLE", "").strip().lower()
        if env_style in ("dsml", "tool_call"):
            return env_style
        return "dsml"

    def _format_prompt(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_prompt_chars: int = 100_000,
    ) -> str:
        """Formats OpenAI messages and compacted tool schemas into a prompt string for DeepSeek Web."""
        return format_web_prompt(
            messages,
            tools=tools,
            tool_style=self._resolve_tool_style(),
            max_prompt_chars=max_prompt_chars,
        )

    def _format_continuation_prompt(
        self,
        latest_msgs: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> str:
        """Formats only the new user / tool-result turns for an active DeepSeek Web chat."""
        return format_web_continuation_prompt(latest_msgs, tools=tools, tool_style=self._resolve_tool_style())

    def _save_session_state(
        self,
        is_reasoning: bool,
        prefix_hash: str,
        session_id: str,
        message_id: int,
        accumulated_tokens: int,
    ) -> None:
        key = (is_reasoning, prefix_hash)
        self._chat_sessions.pop(key, None)
        self._chat_sessions[key] = {
            "session_id": session_id,
            "parent_message_id": message_id,
            "accumulated_tokens": accumulated_tokens,
        }
        while len(self._chat_sessions) > _MAX_CACHED_SESSIONS:
            self._chat_sessions.pop(next(iter(self._chat_sessions)))

    async def stream_chat(self, payload: dict[str, Any]) -> AsyncGenerator[dict[str, Any], None]:
        """
        Streams completion from DeepSeek Web with multi-turn session reuse,
        automatic overflow rotation, PoW solving, hif-leim/Shumei metadata, and DSML tool-call parsing.
        """
        if not self.token:
            await self._attempt_cdp_token_refresh()

        client = await self.get_http_client()
        req_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        model = payload.get("model", "deepseek-flash")
        m_lower = model.lower()
        is_reasoning = (
            "reasoner" in m_lower
            or "r1" in m_lower
            or "pro" in m_lower
            or "expert" in m_lower
            or "deepthink" in m_lower
            or bool(payload.get("thinking_enabled"))
            or payload.get("reasoning_effort") is not None
        )

        messages = payload.get("messages", [])
        tools = payload.get("tools") or []
        schema_map = _build_tool_schema_map(tools)
        prefix_msgs, latest_msgs = _split_latest_turn(messages)
        prefix_hash = _hash_turn_prefix(prefix_msgs) if prefix_msgs else ""
        session_key = (is_reasoning, prefix_hash)
        cached_session = self._chat_sessions.get(session_key) if prefix_hash else None

        can_continue = bool(
            cached_session
            and cached_session.get("session_id")
            and cached_session.get("parent_message_id") is not None
            and cached_session.get("accumulated_tokens", 0) < _MAX_SESSION_TOKENS
        )

        role_chunk_yielded = False
        dsml_parser = _DSMLStreamParser(req_id, model, schema_map)
        emitted_content: list[str] = []
        emitted_reasoning: list[str] = []
        emitted_tool_calls: list[dict[str, Any]] = []
        response_message_id: int | None = None
        accumulated_tokens = 0
        ub_prompt_tokens = 0
        ub_cached_tokens = 0
        ub_completion_tokens = 0
        think_fragments_seen = 0
        sess_id: str | None = None
        yielded_any_output = False
        last_prompt_chars = 0

        def _collect_and_emit(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
            nonlocal yielded_any_output
            for ch in chunks:
                delta = ch.get("choices", [{}])[0].get("delta", {})
                if delta.get("content"):
                    emitted_content.append(delta["content"])
                    yielded_any_output = True
                if delta.get("reasoning_content"):
                    emitted_reasoning.append(delta["reasoning_content"])
                    yielded_any_output = True
                if delta.get("tool_calls"):
                    emitted_tool_calls.extend(delta["tool_calls"])
                    yielded_any_output = True
            return chunks

        def _emit_fragment_text(frag_type: str, text: str) -> list[dict[str, Any]]:
            if not text or frag_type not in ("THINK", "RESPONSE"):
                return []
            if frag_type == "THINK":
                return _collect_and_emit([{
                    "id": req_id,
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": model,
                    "choices": [{"index": 0, "delta": {"reasoning_content": text}, "finish_reason": None}],
                }])
            cleaned_text = _REFERENCE_TAG_RE.sub("", text)
            if not cleaned_text:
                return []
            return _collect_and_emit(dsml_parser.feed(cleaned_text))

        # Best-effort fetch of hif-leim token before starting completion attempts
        hif_leim = await self._ensure_hif_leim(client)
        raw_shumei = self._shumei_device_id or (self.config.headers or {}).get("x-shumei-device-id")
        shumei_id = str(raw_shumei).strip() if _is_valid_shumei_device_id(raw_shumei) else None

        prompt_char_budget = 100_000
        last_stream_error: str | None = None
        uploaded_file_ids_by_mode: dict[bool, list[str]] = {}
        explicit_ref_ids = [str(fid) for fid in (payload.get("ref_file_ids") or []) if fid]
        for attempt in range(3):
            use_continuation = can_continue and attempt == 0
            if use_continuation and cached_session:
                sess_id = cached_session["session_id"]
                parent_msg_id = cached_session["parent_message_id"]
                accumulated_tokens = int(cached_session.get("accumulated_tokens", 0))
                model_type = None
                prompt_text = self._format_continuation_prompt(latest_msgs, tools=tools or None)
            else:
                sess_id = await self._create_chat_session(client)
                parent_msg_id = None
                accumulated_tokens = 0
                model_type = "default"
                prompt_text = self._format_prompt(messages, tools=tools or None, max_prompt_chars=prompt_char_budget)
            last_prompt_chars = len(prompt_text)

            sess_referer = f"https://chat.deepseek.com/a/chat/s/{sess_id}"
            self._active_session_referer = sess_referer
            if use_continuation not in uploaded_file_ids_by_mode:
                source_msgs = latest_msgs if use_continuation else messages
                extracted = self._extract_attachments_from_messages(source_msgs)
                uploaded_ids: list[str] = []
                for f_bytes, f_name, f_mime in extracted:
                    fid = await self._upload_file(
                        client,
                        f_bytes,
                        f_name,
                        f_mime,
                        is_reasoning=is_reasoning,
                        referer=sess_referer,
                    )
                    if fid:
                        uploaded_ids.append(fid)
                uploaded_file_ids_by_mode[use_continuation] = uploaded_ids

            ref_file_ids = list(dict.fromkeys([*explicit_ref_ids, *uploaded_file_ids_by_mode[use_continuation]]))

            pow_header = await self._solve_pow_challenge(
                client,
                target_path="/api/v0/chat/completion",
            )
            headers = self.get_auth_headers(referer=sess_referer)
            headers["x-ds-pow-response"] = pow_header
            if hif_leim:
                headers.setdefault("x-hif-leim", hif_leim)

            req_body: dict[str, Any] = {
                "chat_session_id": sess_id,
                "parent_message_id": parent_msg_id,
                "model_type": model_type,
                "prompt": prompt_text,
                "ref_file_ids": ref_file_ids,
                "thinking_enabled": is_reasoning,
                "search_enabled": bool(payload.get("search_enabled", False)),
                "action": None,
                "preempt": False,
            }
            if shumei_id:
                req_body["shumei_device_id"] = shumei_id

            should_retry_fresh = False
            should_retry_compact = False
            last_stream_error = None
            async with client.stream(
                "POST",
                f"{self.base_url}/chat/completion",
                headers=headers,
                json=req_body,
                timeout=120.0,
            ) as resp:
                if resp.status_code != 200:
                    err_text = await resp.aread()
                    if resp.status_code == 401 and not getattr(self, "_auto_heal_tried", False):
                        self._last_rejected_token = self.token
                        logger.warning("[DeepSeek Web] Encountered 401 unauthorized. Attempting auto-heal via CDP...")
                        if await self._attempt_cdp_token_refresh():
                            self._auto_heal_tried = True
                            try:
                                async for chunk in self.stream_chat(payload):
                                    yield chunk
                                return
                            finally:
                                self._auto_heal_tried = False

                    if use_continuation:
                        logger.info(
                            "DeepSeek continuation failed (%s); rotating to a fresh chat session.",
                            resp.status_code,
                        )
                        self._chat_sessions.pop(session_key, None)
                        can_continue = False
                        continue
                    yield {
                        "id": req_id,
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": f"\n\n[DeepSeek Web Error ({resp.status_code}): {err_text.decode('utf-8', errors='replace')[:200]}]"},
                                "finish_reason": "error",
                            }
                        ],
                    }
                    return

                if not role_chunk_yielded:
                    yield {
                        "id": req_id,
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": model,
                        "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
                    }
                    role_chunk_yielded = True

                current_fragment_type = "THINK" if is_reasoning else "RESPONSE"
                seen_fragment_ids: set[Any] = set()
                last_event_name: str | None = None

                async for line in resp.aiter_lines():
                    if not line:
                        last_event_name = None
                        continue
                    if line.startswith("event:"):
                        last_event_name = line[6:].strip()
                        continue
                    if not line.startswith("data: "):
                        if line.startswith("{") and not yielded_any_output:
                            try:
                                err_obj = json.loads(line)
                                if err_obj.get("code") not in (None, 0):
                                    err_msg = str(err_obj.get("msg") or err_obj.get("message") or err_obj)
                                    if _is_invalid_token_message(err_msg) and not getattr(self, "_auto_heal_tried", False):
                                        self._last_rejected_token = self.token
                                        logger.warning("[DeepSeek Web] SSE returned INVALID_TOKEN. Attempting auto-heal via CDP...")
                                        if await self._attempt_cdp_token_refresh():
                                            self._auto_heal_tried = True
                                            try:
                                                async for chunk in self.stream_chat(payload):
                                                    yield chunk
                                                return
                                            finally:
                                                self._auto_heal_tried = False
                                    if use_continuation:
                                        should_retry_fresh = True
                                    else:
                                        err_code = err_obj.get("code")
                                        if err_code == 40303 or "CHALLENGE_REQUIRED" in err_msg.upper():
                                            prov_name = (err_obj.get("data") or {}).get("provider") if isinstance(err_obj.get("data"), dict) else None
                                            prov_hint = f", provider={prov_name}" if prov_name else ""
                                            last_stream_error = (
                                                f"DeepSeek security challenge required (40303: CHALLENGE_REQUIRED{prov_hint}). "
                                                f"Open https://chat.deepseek.com in Chrome, send one message or pass human verification/CAPTCHA, then retry (and run Sync CDP if needed)."
                                            )
                                        else:
                                            last_stream_error = f"DeepSeek API code {err_code}: {err_msg}"
                                    break
                            except Exception:
                                pass
                        continue

                    raw_data = line[6:].strip()
                    if raw_data == "[DONE]":
                        break

                    try:
                        ev = json.loads(raw_data)
                    except Exception:
                        continue

                    if not isinstance(ev, dict):
                        continue

                    cur_event = last_event_name
                    last_event_name = None

                    if ev.get("response_message_id") is not None:
                        response_message_id = ev["response_message_id"]

                    if cur_event in ("ready", "update_session", "update_chat_status", "update_file", "title"):
                        continue
                    if cur_event == "close":
                        break

                    # Handle DeepSeek SSE error/hint events (e.g. event: hint -> input_exceeds_limit)
                    if ev.get("type") == "error" or ev.get("finish_reason") == "input_exceeds_limit" or ev.get("code") not in (None, 0):
                        err_msg = str(ev.get("content") or ev.get("msg") or ev.get("message") or ev.get("finish_reason") or "Unknown error")
                        is_too_long = (
                            ev.get("finish_reason") == "input_exceeds_limit"
                            or "too long" in err_msg.lower()
                            or "exceed" in err_msg.lower()
                        )
                        if is_too_long and not yielded_any_output and prompt_char_budget > 45_000:
                            logger.warning(
                                "DeepSeek Web returned input_exceeds_limit (prompt=%d chars); retrying with tighter 45k budget.",
                                len(prompt_text),
                            )
                            prompt_char_budget = 45_000
                            should_retry_compact = True
                            self._chat_sessions.pop(session_key, None)
                            can_continue = False
                            break
                        if use_continuation and not yielded_any_output:
                            should_retry_fresh = True
                            break
                        last_stream_error = err_msg
                        logger.warning("DeepSeek Web stream error event: %s", err_msg)
                        break

                    frags_to_process: list[dict[str, Any]] = []
                    finished = False
                    batch_deltas: list[str] = []

                    if ev.get("p") == "response" and ev.get("o") == "BATCH" and isinstance(ev.get("v"), list):
                        for patch in ev["v"]:
                            if not isinstance(patch, dict):
                                continue
                            if patch.get("p") == "accumulated_token_usage" and isinstance(patch.get("v"), (int, float)):
                                accumulated_tokens = int(patch["v"])
                            elif patch.get("p") == "usage_breakdown" and isinstance(patch.get("v"), dict):
                                ub_prompt_tokens, ub_cached_tokens, ub_completion_tokens = _parse_usage_breakdown(patch["v"])
                            elif patch.get("p") == "fragments" and isinstance(patch.get("v"), list):
                                frags_to_process.extend(patch["v"])
                            elif patch.get("p") == "status" and patch.get("v") == "FINISHED":
                                finished = True

                    if "v" in ev and isinstance(ev["v"], dict) and "response" in ev["v"]:
                        r_obj = ev["v"]["response"]
                        if r_obj.get("message_id") is not None:
                            response_message_id = r_obj["message_id"]
                        if isinstance(r_obj.get("accumulated_token_usage"), (int, float)):
                            accumulated_tokens = int(r_obj["accumulated_token_usage"])
                        frags_to_process = r_obj.get("fragments", []) or []
                        finished = r_obj.get("status") == "FINISHED"
                    elif ev.get("p") == "response/fragments" and isinstance(ev.get("v"), list):
                        frags_to_process = ev["v"]
                    elif ev.get("p") == "response/status" and ev.get("v") == "FINISHED":
                        finished = True
                    elif (
                        (ev.get("p") == "response/fragments/-1" and ev.get("o") == "BATCH")
                        or ("p" not in ev and isinstance(ev.get("v"), list))
                    ) and isinstance(ev.get("v"), list):
                        for patch in ev["v"]:
                            if (
                                isinstance(patch, dict)
                                and patch.get("p") == "content"
                                and patch.get("o") == "APPEND"
                                and isinstance(patch.get("v"), str)
                            ):
                                batch_deltas.append(patch["v"])

                    for f in frags_to_process:
                        fid = f.get("id")
                        if fid is not None and fid not in seen_fragment_ids:
                            seen_fragment_ids.add(fid)
                            current_fragment_type = f.get("type", current_fragment_type)
                            init_text = f.get("content", "")
                            if current_fragment_type == "THINK":
                                if think_fragments_seen > 0 and emitted_reasoning and init_text:
                                    for chunk in _emit_fragment_text("THINK", "\n\n"):
                                        yield chunk
                                think_fragments_seen += 1
                            for chunk in _emit_fragment_text(current_fragment_type, init_text):
                                yield chunk

                    if finished:
                        break

                    # Streamed content delta (append to current fragment)
                    token_delta: str | None = None
                    if ev.get("p") == "response/fragments/-1/content" and ev.get("o") in (None, "APPEND") and isinstance(ev.get("v"), str):
                        token_delta = ev["v"]
                    elif "p" not in ev and "v" in ev and isinstance(ev["v"], str):
                        token_delta = ev["v"]
                    elif batch_deltas:
                        token_delta = "".join(batch_deltas)

                    if token_delta:
                        for chunk in _emit_fragment_text(current_fragment_type, token_delta):
                            yield chunk

            if should_retry_compact:
                dsml_parser = _DSMLStreamParser(req_id, model, schema_map)
                continue
            if should_retry_fresh or (use_continuation and not yielded_any_output and not dsml_parser.text_buf and not dsml_parser.tool_buf):
                logger.info("DeepSeek continuation returned empty/error; rotating to a fresh chat session.")
                self._chat_sessions.pop(session_key, None)
                can_continue = False
                dsml_parser = _DSMLStreamParser(req_id, model, schema_map)
                continue
            break

        for chunk in _collect_and_emit(dsml_parser.flush()):
            yield chunk

        if last_stream_error and not yielded_any_output:
            yield {
                "id": req_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [{
                    "index": 0,
                    "delta": {"content": f"[DeepSeek Web Error: {last_stream_error}]"},
                    "finish_reason": "stop",
                }],
            }
            return

        if not yielded_any_output:
            logger.warning("[DeepSeek Web] Stream finished with no output fragments (session=%s)", sess_id)
            yield {
                "id": req_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [{
                    "index": 0,
                    "delta": {"content": "[DeepSeek Web Error: Upstream returned an empty response]"},
                    "finish_reason": "stop",
                }],
            }
            return

        if sess_id and response_message_id is not None and (emitted_content or emitted_tool_calls):
            next_turns = prefix_msgs + latest_msgs + [{
                "role": "assistant",
                "content": "".join(emitted_content),
                "tool_calls": emitted_tool_calls,
            }]
            next_hash = _hash_turn_prefix(next_turns)
            self._save_session_state(is_reasoning, next_hash, sess_id, response_message_id, accumulated_tokens)

        reasoning_tok = len("".join(emitted_reasoning)) // 4
        content_tok = len("".join(emitted_content)) // 4
        prompt_tok = ub_prompt_tokens or (max(1, last_prompt_chars // 4) if last_prompt_chars else 0)
        completion_tok = ub_completion_tokens or max(1, content_tok + reasoning_tok)
        total_tok = (
            (ub_prompt_tokens + ub_completion_tokens)
            if (ub_prompt_tokens or ub_completion_tokens)
            else (accumulated_tokens or (prompt_tok + completion_tok))
        )
        usage_payload: dict[str, Any] = {
            "prompt_tokens": prompt_tok,
            "completion_tokens": completion_tok,
            "total_tokens": total_tok,
            "completion_tokens_details": {"reasoning_tokens": reasoning_tok},
        }
        if ub_cached_tokens > 0:
            usage_payload["prompt_tokens_details"] = {"cached_tokens": ub_cached_tokens}

        yield {
            "id": req_id,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [{
                "index": 0,
                "delta": {},
                "finish_reason": "tool_calls" if dsml_parser.emitted_tool_calls else "stop",
            }],
            "usage": usage_payload,
        }

    async def stream_chat_completion(self, payload: dict[str, Any]) -> AsyncGenerator[str, None]:
        """SSE formatted stream of chat completion chunks."""
        async for chunk in self.stream_chat(payload):
            yield f"data: {json.dumps(chunk)}\n\n"
        yield "data: [DONE]\n\n"

    async def chat_completion(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Unary chat completion accumulating chunks into a complete response."""
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls_list: list[dict[str, Any]] = []
        finish_reason = "stop"
        model = payload.get("model", "deepseek-chat")
        req_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"

        async for chunk in self.stream_chat(payload):
            choices = chunk.get("choices", [])
            if choices:
                c0 = choices[0]
                if c0.get("finish_reason"):
                    finish_reason = c0["finish_reason"]
                delta = c0.get("delta", {})
                if delta.get("content"):
                    content_parts.append(delta["content"])
                if delta.get("reasoning_content"):
                    reasoning_parts.append(delta["reasoning_content"])
                if delta.get("tool_calls"):
                    for tc in delta["tool_calls"]:
                        tool_calls_list.append({
                            "id": tc.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                            "type": tc.get("type", "function"),
                            "function": tc.get("function", {}),
                        })

        message: dict[str, Any] = {
            "role": "assistant",
            "content": "".join(content_parts),
        }
        if reasoning_parts:
            message["reasoning_content"] = "".join(reasoning_parts)
        if tool_calls_list:
            message["tool_calls"] = tool_calls_list

        return {
            "id": req_id,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": finish_reason,
                }
            ],
            "usage": {
                "prompt_tokens": len(str(payload.get("messages", ""))) // 4,
                "completion_tokens": (len(message["content"]) + len(message.get("reasoning_content", ""))) // 4,
                "total_tokens": (len(str(payload.get("messages", ""))) + len(message["content"]) + len(message.get("reasoning_content", ""))) // 4,
            },
        }

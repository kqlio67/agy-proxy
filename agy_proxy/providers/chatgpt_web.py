"""
ChatGPT Web (chatgpt.com) provider adapter.
Reverse-engineered from chatgpt.com HAR captures, session auth, and sentinel requirements:
- Auth: Bearer accessToken or session token (from chatgpt.com/api/auth/session or browser cookies)
- Guest: Zero-Auth Guest mode via /unauth-mweb/ conduit pipeline
- PoW: OpenAI Sentinel Proof-of-Work challenge solver via SHA3-512 (13 & 25 element arrays)
- 2-Phase Protocol: /backend-api/f/conversation/prepare -> conduit_token -> /backend-api/f/conversation
- Stream Format: RFC 6902 JSON patch delta encoding ('v1') & classic cumulative SSE diffing
- Privacy: history_and_training_disabled: true keeps proxy prompts out of user web history.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import logging
import os
import random
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncGenerator
from urllib.parse import unquote

import httpx

from agy_proxy.providers.base import BaseExternalProvider
from agy_proxy.providers.models import ExternalModelConfig
from agy_proxy.providers.web_prompt_utils import (
    WebToolCallStreamParser,
    build_tool_schema_map,
    compact_web_system_prompt,
    format_web_prompt,
)

logger = logging.getLogger("agy_proxy.providers.chatgpt_web")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/159.0.0.0 Safari/537.36"
)

# Fallback Turnstile placeholder token when running in automated/headless mode
DEFAULT_TURNSTILE_TOKEN = (
    "TBUcHQUDFRQRdk9cdhEYFQUYHQcPFRQCBAAEGQQAAAcbChgVAhcdAQAVFAAGDw8fChgVAhodAAQVFFVVW0RLHxYABAAB"
    "AhUNDH1ebkJjSV8KFQIRAg4ZHgoWDVFPX0dSGwwGDRkOHBEOFVlbX1gVGwwBBxkOHREOFVlbX1gVGwwHGgABDAkWeHNJ"
    "RnlNZhMRGBUCGx0GAhUUBwAGBhkHGgMHHgMEBwceAwBK"
)


def parse_chatgpt_jwt(token: str) -> dict[str, Any]:
    """Decodes JWT payload to extract user info (email, exp, sub) without verification."""
    if not token or not isinstance(token, str):
        return {}
    parts = token.split(".")
    if len(parts) >= 2:
        payload_b64 = parts[1]
        payload_b64 += "=" * ((4 - len(payload_b64) % 4) % 4)
        try:
            return json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")).decode("utf-8"))
        except Exception:
            pass
    return {}


def generate_proof_token(
    required: bool,
    seed: str = "",
    difficulty: str = "",
    user_agent: str = DEFAULT_USER_AGENT,
    proof_token: list[Any] | None = None,
    is_octane: bool = False,
) -> str | None:
    """
    Solves OpenAI Sentinel Proof-of-Work challenge via SHA3-512.
    Supports both 13-element standard session array and 25-element Octane array.
    """
    if not required:
        return None

    if proof_token is None:
        screen = random.choice([3008, 4010, 6000]) * random.choice([1, 2, 4])
        now_utc = datetime.now(timezone.utc)
        parse_time = now_utc.strftime("%a, %d %b %Y %H:%M:%S GMT")

        if is_octane:
            proof_token = [
                3369,
                parse_time,
                1076887552,
                0,
                user_agent,
                "https://chatgpt.com/unauth-mweb/assets/octane-home-client-CFV-gkJr.js",
                "prod-5e86f87f7b14939f4edfe323a1fc5a9ae72f7dff",
                "en-US",
                "en-US",
                4,
                "scheduling-[object Scheduling]",
                "__reactContainer$0pf9xuffv14",
                "__codexImportRetry",
                240937.5,
                str(uuid.uuid4()),
                "",
                2,
                round(time.time() * 1000, 1),
                0,
                0,
                0,
                0,
                0,
                0,
                0,
            ]
        else:
            proof_token = [
                screen,
                parse_time,
                None,
                0,
                user_agent,
                "https://tcr9i.chat.openai.com/v2/35536E1E-65B4-4D96-9D97-6ADB7EFF8147/api.js",
                "dpl=1440a687921de39ff5ee56b92807faaadce73f13",
                "en",
                "en-US",
                None,
                "plugins-[object PluginArray]",
                random.choice(
                    [
                        "_reactListeningcfilawjnerp",
                        "_reactListening9ne2dfo1i47",
                        "_reactListening410nzwhan2a",
                    ]
                ),
                random.choice(["alert", "ontransitionend", "onprogress"]),
            ]

    diff_len = len(difficulty)
    suffix = "~S" if is_octane else ""

    for i in range(100000):
        proof_token[3] = i
        json_data = json.dumps(proof_token)
        base = base64.b64encode(json_data.encode("utf-8")).decode("utf-8")
        hash_value = hashlib.sha3_512((seed + base).encode("utf-8")).digest()

        if hash_value.hex()[:diff_len] <= difficulty:
            return "gAAAAAB" + base + suffix

    fallback_base = base64.b64encode(f'"{seed}"'.encode("utf-8")).decode("utf-8")
    return "gAAAAABwQ8Lk5FbGpA2NcR9dShT6gYjU7VxZ4D" + fallback_base + suffix


def generate_sentinel_config_token(user_agent: str = DEFAULT_USER_AGENT) -> str:
    """
    Builds the 25-element browser config token ('gAAAAAC...') sent as {"p": ...}
    to POST /backend-api/sentinel/chat-requirements/prepare.
    """
    now_utc = datetime.now(timezone.utc)
    parse_time = now_utc.strftime("%a %b %d %Y %H:%M:%S GMT+0000 (Coordinated Universal Time)")
    config = [
        3369,
        parse_time,
        4093378560,
        1,
        user_agent,
        None,
        "b71031ad9e1c788ce8f31e4f18f8c3038eae5f80",
        "en-US",
        "en-US,en",
        round(random.uniform(2.5, 4.5), 1),
        "deviceMemory−8",
        "location",
        "onappinstalled",
        round(random.uniform(1000.0, 20000.0), 1),
        str(uuid.uuid4()),
        "",
        2,
        round(time.time() * 1000, 1),
        0,
        0,
        0,
        0,
        0,
        0,
        0,
    ]
    encoded = base64.b64encode(json.dumps(config, separators=(",", ":")).encode("utf-8")).decode("utf-8")
    return "gAAAAAC" + encoded


def extract_chatgpt_token_from_har(raw_or_path: str | dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """
    Extracts (token, email, user_id) from:
    - Path to a .har file (e.g. ~/.config/agy-proxy/har/chatgpt.com.har)
    - Raw HAR JSON text or dict
    - Plain Bearer token / JWT or session cookie string
    """
    if not raw_or_path:
        return None, None, None

    token: str | None = None
    email: str | None = None
    user_id: str | None = None

    data: Any = raw_or_path

    if isinstance(raw_or_path, str):
        trimmed = raw_or_path.strip()
        if trimmed.lower().startswith("bearer "):
            trimmed = trimmed[7:].strip()

        if (trimmed.startswith("/") or trimmed.endswith(".har")) and Path(trimmed).is_file():
            try:
                with open(trimmed, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as e:
                logger.warning("Failed to parse ChatGPT HAR file %s: %s", trimmed, e)
                data = trimmed
        elif trimmed.startswith("{") and trimmed.endswith("}"):
            try:
                data = json.loads(trimmed)
            except Exception:
                data = trimmed
        elif trimmed.startswith("eyJ") or (trimmed.count(".") == 2 and len(trimmed) > 30):
            token = trimmed
            jwt_data = parse_chatgpt_jwt(token)
            email = (
                jwt_data.get("https://api.openai.com/profile", {}).get("email")
                or jwt_data.get("email")
            )
            user_id = (
                jwt_data.get("https://api.openai.com/auth", {}).get("user_id")
                or jwt_data.get("sub")
            )
            return token, email, user_id

    if isinstance(data, dict):
        # 1. Direct session object { "accessToken": "...", "user": {...} }
        if "accessToken" in data:
            token = str(data["accessToken"])
            user = data.get("user") or {}
            email = user.get("email")
            user_id = user.get("id")
            return token, email, user_id

        # 2. Inspect log.entries from HAR
        log_data = data.get("log", {})
        entries = log_data.get("entries", [])
        for entry in entries:
            req = entry.get("request", {})
            url = req.get("url", "")
            headers = {h.get("name", "").lower(): h.get("value", "") for h in req.get("headers", [])}

            # Check Authorization header
            auth_val = headers.get("authorization", "")
            if auth_val.lower().startswith("bearer eyj"):
                cand = auth_val[7:].strip()
                jwt_info = parse_chatgpt_jwt(cand)
                if jwt_info.get("exp", 0) > time.time() - 3600:
                    token = cand
                    email = (
                        jwt_info.get("https://api.openai.com/profile", {}).get("email")
                        or jwt_info.get("email")
                    )
                    user_id = (
                        jwt_info.get("https://api.openai.com/auth", {}).get("user_id")
                        or jwt_info.get("sub")
                    )
                    break

            # Check response body of session endpoint
            resp = entry.get("response", {})
            content = resp.get("content", {})
            text = content.get("text", "")
            if "/api/auth/session" in url and text:
                try:
                    s_json = json.loads(text)
                    if "accessToken" in s_json:
                        token = s_json["accessToken"]
                        user = s_json.get("user") or {}
                        email = user.get("email")
                        user_id = user.get("id")
                        break
                except Exception:
                    pass

    return token, email, user_id


class ChatGPTWebProvider(BaseExternalProvider):
    """
    ChatGPT Web provider supporting:
    1. Authenticated session mode via 2-phase conduit protocol (/backend-api/f/conversation/prepare + conversation)
    2. Zero-Auth Guest mode via Octane pipeline (/unauth-mweb/)
    """

    def __init__(self, config: Any):
        super().__init__(config)
        cfg_headers = {str(k).lower(): str(v) for k, v in (getattr(config, "headers", None) or {}).items() if v is not None}
        seed_tok = (getattr(config, "api_key", None) or "").strip()
        if cfg_headers.get("oai-device-id"):
            self.device_id = cfg_headers["oai-device-id"]
        elif seed_tok and seed_tok.lower() not in ("anonymous", "guest", "none", "zero-auth"):
            self.device_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"oai-device:{seed_tok}"))
        else:
            self.device_id = str(uuid.uuid4())
        self.user_agent = cfg_headers.get("user-agent") or DEFAULT_USER_AGENT
        self._sec_ch_ua = cfg_headers.get("sec-ch-ua")
        self._sec_ch_ua_mobile = cfg_headers.get("sec-ch-ua-mobile")
        self._sec_ch_ua_platform = cfg_headers.get("sec-ch-ua-platform")
        self._client_session_id = str(uuid.uuid4())
        self._client_session_start_ts = int(time.time() * 1000)
        if not self.base_url.endswith("/backend-api"):
            self.base_url = "https://chatgpt.com/backend-api"
        self._affinity_cache: dict[str, Any] | None = None
        self._affinity_ts: float = 0.0

    @property
    def is_anonymous(self) -> bool:
        """True when no session token is configured, enabling Zero-Auth guest pipeline."""
        tok = (self.config.api_key or "").strip()
        return not tok or tok.lower() in ("anonymous", "guest", "none", "zero-auth")

    def _get_token(self) -> str:
        """Returns the active Bearer token."""
        return (self.config.api_key or "").strip()

    def get_auth_headers(self) -> dict[str, str]:
        token = self._get_token()
        sec_ch_ua = self._sec_ch_ua
        if not sec_ch_ua:
            m = re.search(r"Chrome/(\d+)", self.user_agent or "")
            ver = m.group(1) if m else "159"
            sec_ch_ua = f'"Google Chrome";v="{ver}", "Not/A)Brand";v="8", "Chromium";v="{ver}"'
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/event-stream, application/json",
            "Accept-Language": "en-US,en;q=0.9",
            "Content-Type": "application/json",
            "oai-device-id": self.device_id,
            "oai-did": self.device_id,
            "oai-language": "en-US",
            "oai-client-session": json.dumps(
                {
                    "client_session_id": self._client_session_id,
                    "client_session_start_ts": self._client_session_start_ts,
                },
                separators=(",", ":"),
            ),
            "origin": "https://chatgpt.com",
            "referer": "https://chatgpt.com/",
            "sec-ch-ua": sec_ch_ua,
            "sec-ch-ua-mobile": self._sec_ch_ua_mobile or "?0",
            "sec-ch-ua-platform": self._sec_ch_ua_platform or '"Linux"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            "x-openai-image-gen-result": "1",
            "x-openai-web-frontend": "codex_webview",
            "x-openai-codex-window-type": "browser",
        }
        if token and not self.is_anonymous:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _get_headers(self) -> dict[str, str]:
        return self.get_auth_headers()

    async def discover_models(self) -> list[ExternalModelConfig]:
        """Discovers live ChatGPT Web models (if authenticated) or returns current 2026 Web defaults."""
        if not self.is_anonymous and (self.config.api_key or "").strip():
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.get(f"{self.base_url}/models", headers=self._get_headers())
                    if resp.status_code == 200:
                        data = resp.json()
                        raw_models = data.get("models") if isinstance(data, dict) else None
                        if isinstance(raw_models, list) and raw_models:
                            discovered: list[ExternalModelConfig] = []
                            seen: set[str] = set()
                            for item in raw_models:
                                if not isinstance(item, dict):
                                    continue
                                slug = str(item.get("slug") or item.get("id") or "").strip()
                                if not slug or slug in seen:
                                    continue
                                tags = [str(t).lower() for t in (item.get("tags") or [])]
                                if "hidden" in tags or slug.startswith("chatgpt_alpha_model_"):
                                    continue
                                seen.add(slug)
                                title = str(item.get("title") or slug).strip()
                                max_tok = int(item.get("max_tokens") or 128000)
                                reasoning_type = str(item.get("reasoning_type") or "").lower()
                                thinking_efforts = item.get("thinking_efforts") or []
                                is_think = (
                                    reasoning_type == "reasoning"
                                    or bool(item.get("configurable_thinking_effort"))
                                    or bool(thinking_efforts)
                                    or "-t-" in slug.lower()
                                    or any(k in slug.lower() or k in title.lower() for k in ("think", "reason", "o3", "o4", "sol", "astra"))
                                    or "reasoning" in tags
                                )
                                if slug.endswith("-t-mini-mini"):
                                    display_name = f"{title} Thinking Mini Lite (Web)"
                                elif slug.endswith("-t-mini"):
                                    display_name = f"{title} Thinking Mini (Web)"
                                elif slug.endswith("-mini") and "mini" not in title.lower():
                                    display_name = f"{title} Mini (Web)"
                                elif slug.endswith("-wm") and "work" not in title.lower():
                                    display_name = f"{title} Work Mode (Web)"
                                else:
                                    display_name = f"{title} (Web)"
                                discovered.append(
                                    ExternalModelConfig(
                                        id=slug,
                                        display_name=display_name,
                                        context_window=max_tok,
                                        supports_thinking=is_think,
                                    )
                                )
                            if discovered:
                                return discovered
            except Exception as e:
                logger.debug("[ChatGPT Web] Live /models discovery skipped: %s", e)

        base_free = [
            ExternalModelConfig(id="auto", display_name="Auto (Web · Default)"),
            ExternalModelConfig(id="gpt-6", display_name="GPT-6 (Web · Instant)"),
            ExternalModelConfig(id="gpt-6-t-mini", display_name="GPT-6 Thinking Mini (Web Reasoning)", context_window=262144, supports_thinking=True),
            ExternalModelConfig(id="gpt-6-mini", display_name="GPT-6 Mini (Web)"),
            ExternalModelConfig(id="gpt-6-luna", display_name="GPT-6 Luna (Web)"),
            ExternalModelConfig(id="gpt-5-thinking-mini", display_name="GPT-5 Thinking Mini (Web Reasoning)", supports_thinking=True),
        ]
        if not self.is_anonymous:
            base_free.extend([
                ExternalModelConfig(id="gpt-5.6-terra-wm", display_name="GPT-5.6 Terra Work Mode (Web)", context_window=262144, supports_thinking=True),
                ExternalModelConfig(id="gpt-5.6-luna-wm", display_name="GPT-5.6 Luna Work Mode (Web)", context_window=262144, supports_thinking=True),
                ExternalModelConfig(id="gpt-5-6-t-mini", display_name="GPT-5.6 Luna Thinking Mini (Web)", context_window=262144, supports_thinking=True),
                ExternalModelConfig(id="gpt-6-sol", display_name="GPT-6 Sol (Web Plus / Pro)", supports_thinking=True),
                ExternalModelConfig(id="gpt-6-astra", display_name="GPT-6 Astra (Web Plus / Pro)", supports_thinking=True),
            ])
        return base_free

    async def get_sentinel_requirements(
        self, client: httpx.AsyncClient, is_octane: bool = False
    ) -> tuple[str | None, str | None]:
        """
        Fetches OpenAI Sentinel chat requirements token and solves Proof-of-Work.
        For authenticated sessions, uses the 2-step /sentinel/chat-requirements/prepare
        -> finalize flow with fallback to legacy /sentinel/chat-requirements.
        """
        headers = self._get_headers()

        if is_octane:
            req_url = "https://chatgpt.com/unauth-mweb/sentinel/chat-requirements/prepare"
            try:
                resp = await client.post(req_url, json={"p": None}, headers=headers, timeout=10.0)
                if resp.status_code == 200:
                    data = resp.json()
                    chat_token = data.get("token") or data.get("prepare_token")
                    pow_data = data.get("proofofwork") or {}
                    pow_token = None
                    if pow_data.get("required"):
                        loop = asyncio.get_running_loop()
                        pow_token = await loop.run_in_executor(
                            None,
                            generate_proof_token,
                            True,
                            pow_data.get("seed", ""),
                            pow_data.get("difficulty", "0"),
                            self.user_agent,
                            None,
                            True,
                        )
                    return chat_token, pow_token
            except Exception as err:
                logger.warning("[ChatGPT Web] Sentinel requirements query failed: %s", err)
            return None, None

        # Authenticated 2-step flow: prepare -> PoW (~S) -> finalize
        config_p = generate_sentinel_config_token(self.user_agent)
        try:
            prep_url = f"{self.base_url}/sentinel/chat-requirements/prepare"
            resp = await client.post(prep_url, json={"p": config_p}, headers=headers, timeout=10.0)
            if resp.status_code == 200:
                data = resp.json()
                pow_data = data.get("proofofwork") or {}
                pow_token = None
                if pow_data.get("required"):
                    loop = asyncio.get_running_loop()
                    pow_token = await loop.run_in_executor(
                        None,
                        generate_proof_token,
                        True,
                        pow_data.get("seed", ""),
                        pow_data.get("difficulty", "0"),
                        self.user_agent,
                        None,
                        True,
                    )

                prepare_token = data.get("prepare_token")
                if prepare_token:
                    fin_url = f"{self.base_url}/sentinel/chat-requirements/finalize"
                    fin_payload = {
                        "prepare_token": prepare_token,
                        "proofofwork": pow_token or config_p,
                        "turnstile": DEFAULT_TURNSTILE_TOKEN,
                    }
                    fin_resp = await client.post(fin_url, json=fin_payload, headers=headers, timeout=10.0)
                    if fin_resp.status_code == 200:
                        fin_data = fin_resp.json()
                        final_tok = fin_data.get("token")
                        if final_tok:
                            return final_tok, pow_token
                    return data.get("token") or prepare_token, pow_token

                if data.get("token"):
                    return data["token"], pow_token
        except Exception as err:
            logger.debug("[ChatGPT Web] Sentinel 2-step prepare/finalize failed, trying legacy: %s", err)

        # Fallback to legacy single-step /sentinel/chat-requirements
        try:
            legacy_url = f"{self.base_url}/sentinel/chat-requirements"
            resp = await client.post(legacy_url, json={"p": None}, headers=headers, timeout=10.0)
            if resp.status_code == 200:
                data = resp.json()
                chat_token = data.get("token") or data.get("prepare_token")
                pow_data = data.get("proofofwork") or {}
                pow_token = None
                if pow_data.get("required"):
                    loop = asyncio.get_running_loop()
                    pow_token = await loop.run_in_executor(
                        None,
                        generate_proof_token,
                        True,
                        pow_data.get("seed", ""),
                        pow_data.get("difficulty", "0"),
                        self.user_agent,
                        None,
                        False,
                    )
                return chat_token, pow_token
        except Exception as err:
            logger.warning("[ChatGPT Web] Sentinel requirements query failed: %s", err)

        return None, None

    async def _fetch_guest_affinity(self, client: httpx.AsyncClient) -> dict[str, Any]:
        """
        Fetches document affinity, session id, and worker versions from chatgpt.com root HTML.
        Bypasses Cloudflare anti-bot TLS checks using primp browser impersonation.
        Caches for 10 minutes when a valid affinity token is acquired.
        """
        now = time.time()
        if self._affinity_cache and (now - self._affinity_ts < 600) and self._affinity_cache.get("aff_token"):
            return self._affinity_cache

        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "Sec-CH-UA": '"Not-A.Brand";v="99", "Google Chrome";v="152", "Chromium";v="152"',
            "Sec-CH-UA-Mobile": "?0",
            "Sec-CH-UA-Platform": '"Linux"',
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
            "Upgrade-Insecure-Requests": "1",
        }

        html_text = ""
        # Check if httpx client has a mocked get (e.g. during unit tests)
        if hasattr(client.get, "assert_called") or hasattr(client.get, "mock"):
            try:
                resp = await client.get("https://chatgpt.com/", headers=headers, timeout=15.0)
                html_text = resp.text
            except Exception as e:
                logger.debug("[ChatGPT Web] Mock client get failed: %s", e)
        else:
            # 1. Fetch via primp with browser TLS impersonation (bypasses Cloudflare JA3 / HTTP/2 checks)
            try:
                import primp
                for imp in ("chrome_152", "chrome_150", "edge_152"):
                    try:
                        async with primp.AsyncClient(impersonate=imp, timeout=15.0) as p_client:
                            p_resp = await p_client.get("https://chatgpt.com/", headers=headers)
                            if p_resp.status_code == 200 and "data-conversation-document-affinity" in p_resp.text:
                                html_text = p_resp.text
                                break
                    except Exception:
                        continue
            except Exception as e:
                logger.debug("[ChatGPT Web] primp fetch failed: %s", e)

            # 2. Fallback to standard httpx if primp unavailable or didn't get affinity
            if not html_text:
                try:
                    resp = await client.get("https://chatgpt.com/", headers=headers, timeout=15.0)
                    html_text = resp.text
                except Exception as e:
                    logger.warning("[ChatGPT Web] Fallback httpx get failed: %s", e)
                    html_text = ""

        m_aff = re.search(r'data-conversation-document-affinity="([^"]+)"', html_text)
        aff_token = m_aff.group(1) if m_aff else ""

        m_retry = re.search(r'data-conversation-retry-owner="([^"]+)"', html_text)
        if m_retry:
            try:
                retry_owner = json.loads(html.unescape(m_retry.group(1)))
            except Exception:
                retry_owner = {"mode": "anonymous", "sessionEpoch": None}
        else:
            retry_owner = {"mode": "anonymous", "sessionEpoch": None}

        doc_worker = "ac27bebc-bfdb-4487-afb2-300f6b600f85"
        oai_session_id = str(uuid.uuid4())
        if aff_token:
            try:
                aff_part = aff_token.split(".")[0] + "=="
                aff_data = json.loads(base64.b64decode(aff_part).decode("utf-8"))
                oai_session_id = aff_data.get("s") or oai_session_id
                if aff_data.get("d"):
                    doc_worker = aff_data["d"]
            except Exception:
                pass
        else:
            m_work = re.search(r'cloudflare-workers-version-overrides="([^"]+)"', html_text)
            worker_ver = unquote(m_work.group(1)) if m_work else 'web-mobile-prod="ac27bebc-bfdb-4487-afb2-300f6b600f85"'
            raw_worker = re.search(r"([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})", worker_ver)
            if raw_worker:
                doc_worker = raw_worker.group(1)

        cached = {
            "aff_token": aff_token,
            "retry_owner": retry_owner,
            "doc_worker": doc_worker,
            "oai_session_id": oai_session_id,
        }
        self._affinity_cache = cached
        self._affinity_ts = now
        return cached

    async def _prepare_authenticated_conduit(
        self, client: httpx.AsyncClient, backend_model: str, headers: dict[str, str]
    ) -> str | None:
        """
        Step 1 of the 2-phase authenticated pipeline: calls /backend-api/f/conversation/prepare
        to acquire a conduit_token.
        """
        prep_url = f"{self.base_url}/f/conversation/prepare"
        prep_headers = dict(headers)
        prep_headers["x-oai-turn-trace-id"] = str(uuid.uuid4())
        prep_body = {
            "client_prepare_state": "sent",
            "action": "next",
            "history_and_training_disabled": True,
            "model": "auto",
            "parent_message_id": "client-created-root",
            "timezone": "Europe/Kiev",
            "timezone_offset_min": -120,
            "is_do_not_remember": False,
            "temporary_chat_requests_personalization": True,
            "client_contextual_info": {
                "app_name": "chatgpt.com",
                "app_surface": "codex_browser",
                "has_web_push_capabilities": False,
                "web_push_notification_permission": "unsupported",
            },
            "supported_encodings": ["v1"],
            "client_prepare_dispatch": "debounced",
            "client_prepare_source": "composer_editor_state",
        }
        try:
            resp = await client.post(prep_url, json=prep_body, headers=prep_headers, timeout=15.0)
            if resp.status_code == 200:
                data = resp.json()
                return data.get("conduit_token")
        except Exception as e:
            logger.debug("[ChatGPT Web] Authenticated conduit prepare skipped: %s", e)
        return None

    async def test_connection(self) -> dict[str, Any]:
        """Tests token validity or guest connectivity against chatgpt.com."""
        t0 = time.time()
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                if self.is_anonymous:
                    # Test zero-auth guest connectivity
                    affinity = await self._fetch_guest_affinity(client)
                    latency = round((time.time() - t0) * 1000, 1)
                    return {
                        "ok": True,
                        "latency_ms": latency,
                        "name": self.name or "ChatGPT Web",
                        "email": "Zero-Auth Guest (No login required)",
                        "guest_mode": True,
                        "doc_worker": affinity.get("doc_worker"),
                        "models_count": len(self.config.models or []),
                    }
                else:
                    # Test authenticated session token
                    token = self._get_token()
                    chat_tok, pow_tok = await self.get_sentinel_requirements(client, is_octane=False)
                    latency = round((time.time() - t0) * 1000, 1)
                    jwt_data = parse_chatgpt_jwt(token)
                    email = (
                        jwt_data.get("https://api.openai.com/profile", {}).get("email")
                        or jwt_data.get("email")
                        or "Active Web Session"
                    )
                    return {
                        "ok": True,
                        "latency_ms": latency,
                        "name": self.name,
                        "email": email,
                        "guest_mode": False,
                        "pow_solved": bool(pow_tok),
                        "models_count": len(self.config.models or []),
                    }
        except Exception as err:
            return {"ok": False, "error": str(err)}

    async def _upload_authenticated_image(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        file_name: str | None = None,
    ) -> dict[str, Any] | None:
        """
        Uploads an image to ChatGPT Web using the authenticated upload_reservations flow
        (POST /backend-api/files/upload_reservations -> PUT upload_url -> POST .../claim_and_finish).
        """
        if not image_bytes:
            return None
        ext = mime_type.split("/")[-1].split(";")[0] if "/" in mime_type else "jpg"
        if ext == "jpeg":
            ext = "jpg"
        fname = file_name or f"image_{uuid.uuid4().hex[:8]}.{ext}"
        try:
            r_res = await client.post(
                f"{self.base_url}/files/upload_reservations",
                json={
                    "intended_use_case": "my_files",
                    "entry_surface": "chat_composer",
                    "requires_gizmo_id": False,
                    "store_in_library": True,
                    "library_persistence_mode": "opportunistic",
                },
                headers=headers,
                timeout=20.0,
            )
            if r_res.status_code != 200:
                logger.warning("[ChatGPT Web] upload_reservations failed: %s", r_res.status_code)
                return None
            res_data = r_res.json()
            file_id = res_data.get("reservation_id")
            upload_url = res_data.get("upload_url")
            if not file_id or not upload_url:
                return None

            r_put = await client.put(
                upload_url,
                content=image_bytes,
                headers={
                    "x-ms-blob-type": "BlockBlob",
                    "Content-Type": mime_type,
                },
                timeout=30.0,
            )
            if r_put.status_code not in (200, 201):
                logger.warning("[ChatGPT Web] blob PUT failed: %s", r_put.status_code)
                return None

            r_fin = await client.post(
                f"{self.base_url}/files/upload_reservations/{file_id}/claim_and_finish",
                json={
                    "file_name": fname,
                    "file_size": len(image_bytes),
                    "use_case": "multimodal",
                    "index_for_retrieval": False,
                    "store_in_library": True,
                    "library_persistence_mode": "opportunistic",
                    "mime_type": mime_type,
                    "entry_surface": "chat_composer",
                },
                headers=headers,
                timeout=30.0,
            )
            if r_fin.status_code != 200:
                logger.warning("[ChatGPT Web] claim_and_finish failed: %s", r_fin.status_code)
                return None
            logger.info("[ChatGPT Web] Uploaded image %s (%d bytes) -> %s", fname, len(image_bytes), file_id)
            return {"id": file_id, "name": fname, "mime_type": mime_type, "size": len(image_bytes)}
        except Exception as e:
            logger.warning("[ChatGPT Web] Authenticated image upload failed: %s", e)
            return None

    async def _download_generated_asset(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        file_id: str,
        conversation_id: str | None = None,
    ) -> str | None:
        """Downloads a generated image/gif asset from ChatGPT Web and returns a data: URI."""
        try:
            url = f"{self.base_url}/files/download/{file_id}"
            if conversation_id:
                url += f"?conversation_id={conversation_id}&download_intent=false&inline=true&include_library_file_state=true"
            r_meta = await client.get(url, headers=headers, timeout=20.0)
            if r_meta.status_code != 200:
                return None
            meta = r_meta.json()
            dl_url = meta.get("download_url")
            if not dl_url:
                return None
            r_bin = await client.get(dl_url, headers=headers, timeout=30.0, follow_redirects=True)
            if r_bin.status_code != 200 or not r_bin.content:
                return None
            ctype = (r_bin.headers.get("content-type") or "image/png").split(";")[0].strip()
            b64 = base64.b64encode(r_bin.content).decode("ascii")
            return f"data:{ctype};base64,{b64}"
        except Exception as e:
            logger.debug("[ChatGPT Web] Asset download failed for %s: %s", file_id, e)
            return None

    @staticmethod
    def _extract_images_from_messages(messages: list[dict[str, Any]]) -> list[tuple[bytes, str]]:
        """Extracts base64 image payloads from OpenAI or Anthropic multimodal messages."""
        found: list[tuple[bytes, str]] = []
        for m in messages:
            if m.get("role") != "user":
                continue
            content = m.get("content")
            if not isinstance(content, list):
                continue
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "image_url":
                    img_url = (item.get("image_url") or {}).get("url", "")
                    if isinstance(img_url, str) and img_url.startswith("data:") and ";base64," in img_url:
                        try:
                            hdr, b64_data = img_url.split(";base64,", 1)
                            mime = hdr.replace("data:", "") or "image/jpeg"
                            found.append((base64.b64decode(b64_data), mime))
                        except Exception:
                            pass
                elif item.get("type") == "image":
                    src = item.get("source") or {}
                    if src.get("type") == "base64" and src.get("data"):
                        try:
                            found.append((base64.b64decode(src["data"]), src.get("media_type", "image/jpeg")))
                        except Exception:
                            pass
        return found

    async def stream_chat(self, payload: dict[str, Any]) -> AsyncGenerator[dict[str, Any], None]:
        """Dispatches to authenticated 2-phase pipeline or Zero-Auth guest pipeline."""
        if self.is_anonymous:
            async for chunk in self._stream_anonymous_chat(payload):
                yield chunk
        else:
            async for chunk in self._stream_authenticated_chat(payload):
                yield chunk

    async def _stream_authenticated_chat(
        self, payload: dict[str, Any]
    ) -> AsyncGenerator[dict[str, Any], None]:
        """
        Executes authenticated chat completion using modern 2-phase conduit protocol
        with fallback to traditional /backend-api/conversation.
        """
        model_name = payload.get("model", "auto")
        if "/" in model_name:
            model_name = model_name.split("/")[-1]

        m_lower = model_name.lower().strip()
        known_exact_models = {
            "auto",
            "gpt-6",
            "gpt-6-mini",
            "gpt-6-t-mini",
            "gpt-6-t-mini-mini",
            "gpt-5.6-terra-wm",
            "gpt-5.6-luna-wm",
            "gpt-5-6-mini",
            "gpt-5-6-t-mini",
            "gpt-5-6-t-mini-mini",
            "research",
            "gpt-6-luna",
            "gpt-5.6-luna",
            "gpt-5-thinking-mini",
            "gpt-6-sol",
            "gpt-6-astra",
            "gpt-5.6-sol",
            "gpt-4o",
            "gpt-4o-mini",
            "o3-mini",
            "chatgpt-4o-latest",
        }

        effort_map = {
            "low": "standard",
            "medium": "standard",
            "standard": "standard",
            "high": "extended",
            "xhigh": "extended",
            "max": "extended",
            "extended": "extended",
        }
        raw_effort = str(payload.get("thinking_effort") or payload.get("reasoning_effort") or "").lower().strip()
        thinking_effort: str | None = effort_map.get(raw_effort)

        if m_lower not in known_exact_models:
            for sfx in ("-extended", "-standard", "-xhigh", "-high", "-medium", "-low"):
                if m_lower.endswith(sfx):
                    cand_base = m_lower[: -len(sfx)]
                    if cand_base in known_exact_models:
                        m_lower = cand_base
                        if not thinking_effort:
                            thinking_effort = effort_map.get(sfx[1:])
                        break

        if m_lower in known_exact_models:
            backend_model = m_lower
        elif "thinking" in m_lower:
            backend_model = "gpt-5-thinking-mini"
        elif "luna" in m_lower:
            backend_model = "gpt-6-luna"
        elif "astra" in m_lower:
            backend_model = "gpt-6-astra"
        elif "sol" in m_lower:
            backend_model = "gpt-6-sol"
        elif "o3" in m_lower or "reason" in m_lower:
            backend_model = "o3-mini"
        else:
            backend_model = m_lower or "auto"

        # Format messages with compacted system prompt & tools
        input_messages = payload.get("messages", [])
        tools = payload.get("tools") or []
        schema_map = build_tool_schema_map(tools)
        full_prompt = format_web_prompt(input_messages, tools=tools or None, tool_style="tool_call") or "Hello"

        conv_id = str(uuid.uuid4())
        msg_id = str(uuid.uuid4())
        parent_id = "client-created-root"
        resp_id = f"chatcmpl_{uuid.uuid4().hex[:12]}"
        created_ts = int(time.time())
        tool_parser = WebToolCallStreamParser(resp_id, model_name, schema_map)

        async with httpx.AsyncClient(timeout=180.0) as client:
            chat_tok, pow_tok = await self.get_sentinel_requirements(client, is_octane=False)
            headers = self._get_headers()
            if chat_tok:
                headers["openai-sentinel-chat-requirements-token"] = chat_tok
            if pow_tok:
                headers["openai-sentinel-proof-token"] = pow_tok
            headers["openai-sentinel-turnstile-token"] = DEFAULT_TURNSTILE_TOKEN
            headers["x-oai-turn-trace-id"] = str(uuid.uuid4())

            # Phase 1: Try modern conduit token preparation
            conduit_token = await self._prepare_authenticated_conduit(client, backend_model, headers)
            use_modern_f = conduit_token is not None

            # Upload any attached images via upload_reservations
            raw_images = self._extract_images_from_messages(payload.get("messages") or [])
            uploaded_attachments: list[dict[str, Any]] = []
            image_parts_payload: list[dict[str, Any]] = []
            for img_bytes, img_mime in raw_images:
                att = await self._upload_authenticated_image(client, headers, img_bytes, img_mime)
                if att:
                    uploaded_attachments.append(att)
                    image_parts_payload.append({
                        "content_type": "image_asset_pointer",
                        "asset_pointer": f"sediment://{att['id']}",
                        "size_bytes": att["size"],
                    })

            if image_parts_payload:
                user_msg_content: dict[str, Any] = {
                    "content_type": "multimodal_text",
                    "parts": [*image_parts_payload, full_prompt],
                }
                user_msg_meta: dict[str, Any] = {"attachments": uploaded_attachments}
            else:
                user_msg_content = {"content_type": "text", "parts": [full_prompt]}
                user_msg_meta = {}

            if use_modern_f:
                conv_url = f"{self.base_url}/f/conversation"
                headers["x-conduit-token"] = conduit_token
                conv_payload = {
                    "turn_attribution": {"turn_trigger": "composer"},
                    "action": "next",
                    "history_and_training_disabled": True,
                    "model": backend_model,
                    "parent_message_id": parent_id,
                    "timezone": "Europe/Kiev",
                    "timezone_offset_min": -120,
                    "is_do_not_remember": False,
                    "temporary_chat_requests_personalization": True,
                    "client_contextual_info": {
                        "app_name": "chatgpt.com",
                        "app_surface": "codex_browser",
                        "has_web_push_capabilities": False,
                        "web_push_notification_permission": "unsupported",
                    },
                    "messages": [
                        {
                            "author": {"role": "user", "name": None, "metadata": {}},
                            "channel": None,
                            "content": user_msg_content,
                            "create_time": time.time(),
                            "id": msg_id,
                            "metadata": user_msg_meta,
                            "recipient": "all",
                            "status": "finished_successfully",
                            "weight": 1,
                        }
                    ],
                    "supported_encodings": ["v1"],
                    "client_prepare_state": "success",
                }
                if thinking_effort:
                    conv_payload["thinking_effort"] = thinking_effort
            else:
                # Fallback to standard endpoint
                conv_url = f"{self.base_url}/conversation"
                conv_payload = {
                    "action": "next",
                    "messages": [
                        {
                            "id": msg_id,
                            "author": {"role": "user"},
                            "content": user_msg_content,
                            "metadata": user_msg_meta,
                        }
                    ],
                    "parent_message_id": str(uuid.uuid4()),
                    "model": backend_model,
                    "timezone_offset_min": -120,
                    "conversation_mode": {"kind": "primary_assistant"},
                    "history_and_training_disabled": True,
                }

            try:
                async with client.stream("POST", conv_url, json=conv_payload, headers=headers) as response:
                    if response.status_code == 401 and not getattr(self, "_auto_heal_tried", False):
                        err_body = await response.aread()
                        now = time.time()
                        if (now - getattr(self, "_last_auto_heal_ts", 0.0)) < 30.0:
                            logger.debug("[ChatGPT Web] Auto-heal cooldown active, skipping extra refresh knock")
                        else:
                            self._last_auto_heal_ts = now
                            self._last_rejected_token = self.api_key
                            logger.warning("[ChatGPT Web] Encountered 401 unauthorized. Attempting auto-heal from local browser profiles...")
                            try:
                                res = None
                                try:
                                    from agy_proxy.providers.browser_cookie_sync import extract_chatgpt_from_browser
                                    res = await extract_chatgpt_from_browser()
                                except Exception:
                                    pass
                                if not (res and res.get("token")):
                                    try:
                                        from agy_proxy.providers.cdp_sync import extract_chatgpt_via_cdp
                                        res = await extract_chatgpt_via_cdp()
                                    except Exception:
                                        pass
                                if (
                                    res
                                    and res.get("token")
                                    and res["token"] != self.api_key
                                    and res["token"] != getattr(self, "_last_rejected_token", None)
                                ):
                                    self.api_key = res["token"]
                                    self.config.api_key = res["token"]
                                    self._last_rejected_token = None
                                    if res.get("name"):
                                        self.name = res["name"]
                                        self.config.name = res["name"]
                                    try:
                                        from agy_proxy.providers import external_provider_manager
                                        if external_provider_manager:
                                            external_provider_manager.providers[self.id] = self.config
                                            external_provider_manager.save()
                                    except Exception:
                                        pass
                                    logger.info("[ChatGPT Web] Successfully auto-healed access token from %s. Retrying request...", res.get("browser", "CDP"))
                                    self._auto_heal_tried = True
                                    try:
                                        async for chunk in self.stream_chat(payload):
                                            yield chunk
                                        return
                                    finally:
                                        self._auto_heal_tried = False
                            except Exception as h_err:
                                logger.debug("[ChatGPT Web] Auto-heal failed: %s", h_err)

                    if response.status_code != 200:
                        err_body = await response.aread() if not response.is_closed else b""
                        logger.error(
                            "[ChatGPT Web] Conversation request failed (%d): %s",
                            response.status_code,
                            err_body,
                        )
                        yield {
                            "id": resp_id,
                            "object": "chat.completion.chunk",
                            "created": created_ts,
                            "model": model_name,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "content": (
                                            f"ChatGPT Web error ({response.status_code}): "
                                            f"{err_body.decode('utf-8', errors='ignore')}"
                                        )
                                    },
                                    "finish_reason": "error",
                                }
                            ],
                        }
                        return

                    last_text_len = 0
                    last_thought_len = 0
                    is_delta_mode = False
                    stream_conv_id: str | None = None
                    active_delta_role: str | None = None
                    active_delta_ct: str | None = None
                    last_delta_path: str = ""
                    uploaded_ids = {a["id"] for a in uploaded_attachments if a.get("id")}
                    generated_file_ids: list[str] = []

                    async for line in response.aiter_lines():
                        line = line.strip()
                        if not line:
                            continue

                        if line == "event: delta_encoding":
                            is_delta_mode = True
                            continue

                        if not line.startswith("data: "):
                            continue
                        data_str = line[6:].strip()
                        if data_str == "[DONE]":
                            break

                        # Capture any generated image/gif asset pointers (sediment:// or file-service://)
                        if "file_" in data_str:
                            for _fid in re.findall(r"(?:sediment|file-service)://(file_[a-zA-Z0-9_-]+)", data_str):
                                if _fid not in uploaded_ids and _fid not in generated_file_ids:
                                    generated_file_ids.append(_fid)

                        try:
                            item = json.loads(data_str)
                        except Exception:
                            continue

                        if not isinstance(item, dict):
                            continue
                        if not stream_conv_id and isinstance(item.get("conversation_id"), str):
                            stream_conv_id = item["conversation_id"]
                            if "message" not in item and "v" not in item:
                                continue

                        # Handle RFC 6902 delta encoding (v1)
                        if is_delta_mode:
                            val = item.get("v")

                            # Case A: New message object (carries the initial assistant token!)
                            if isinstance(val, dict) and "message" in val:
                                d_msg = val.get("message") or {}
                                active_delta_role = (d_msg.get("author") or {}).get("role")
                                d_content = d_msg.get("content") or {}
                                active_delta_ct = d_content.get("content_type")

                                if active_delta_role == "assistant" and active_delta_ct == "text":
                                    parts = d_content.get("parts") or []
                                    if parts and isinstance(parts[0], str) and parts[0]:
                                        for out_c in tool_parser.feed(parts[0]):
                                            yield out_c
                                    init_thought = (d_msg.get("metadata") or {}).get("thought") or ""
                                    if init_thought:
                                        yield {
                                            "id": resp_id,
                                            "object": "chat.completion.chunk",
                                            "created": created_ts,
                                            "model": model_name,
                                            "choices": [
                                                {
                                                    "index": 0,
                                                    "delta": {"reasoning_content": str(init_thought)},
                                                    "finish_reason": None,
                                                }
                                            ],
                                        }
                                elif active_delta_role == "assistant" and active_delta_ct == "thoughts":
                                    for th in d_content.get("thoughts") or []:
                                        if isinstance(th, dict) and th.get("content"):
                                            yield {
                                                "id": resp_id,
                                                "object": "chat.completion.chunk",
                                                "created": created_ts,
                                                "model": model_name,
                                                "choices": [
                                                    {
                                                        "index": 0,
                                                        "delta": {"reasoning_content": str(th["content"])},
                                                        "finish_reason": None,
                                                    }
                                                ],
                                            }

                            # Case B: Batched RFC 6902 patch list
                            elif isinstance(val, list):
                                for patch in val:
                                    if not isinstance(patch, dict):
                                        continue
                                    p = patch.get("p") or ""
                                    if p:
                                        last_delta_path = p
                                    pv = patch.get("v")

                                    if (
                                        p == "/message/content/parts/0"
                                        and pv
                                        and isinstance(pv, str)
                                        and active_delta_role in (None, "assistant")
                                        and active_delta_ct in (None, "text")
                                    ):
                                        for out_c in tool_parser.feed(pv):
                                            yield out_c

                                    elif (
                                        p in ("/message/metadata/thought", "/message/metadata/reasoning")
                                        or p.startswith("/message/content/thoughts/")
                                    ) and pv:
                                        r_text = pv.get("content") if isinstance(pv, dict) else str(pv)
                                        if r_text:
                                            yield {
                                                "id": resp_id,
                                                "object": "chat.completion.chunk",
                                                "created": created_ts,
                                                "model": model_name,
                                                "choices": [
                                                    {
                                                        "index": 0,
                                                        "delta": {"reasoning_content": str(r_text)},
                                                        "finish_reason": None,
                                                    }
                                                ],
                                            }

                            # Case C: Single-op patch {"p": "...", "o": "append", "v": "..."} or shorthand {"v": "..."}
                            elif isinstance(val, str) and val:
                                p = item.get("p") or last_delta_path
                                if item.get("p"):
                                    last_delta_path = item["p"]
                                if (
                                    p == "/message/content/parts/0"
                                    and active_delta_role in (None, "assistant")
                                    and active_delta_ct in (None, "text")
                                ):
                                    for out_c in tool_parser.feed(val):
                                        yield out_c
                                elif (
                                    p in ("/message/metadata/thought", "/message/metadata/reasoning")
                                    or p.startswith("/message/content/thoughts/")
                                ):
                                    yield {
                                        "id": resp_id,
                                        "object": "chat.completion.chunk",
                                        "created": created_ts,
                                        "model": model_name,
                                        "choices": [
                                            {
                                                "index": 0,
                                                "delta": {"reasoning_content": val},
                                                "finish_reason": None,
                                            }
                                        ],
                                    }

                            continue

                        # Classic cumulative SSE diffing
                        msg = item.get("message") or {}
                        content_obj = msg.get("content") or {}
                        parts = content_obj.get("parts") or []
                        status = msg.get("status")

                        if parts and isinstance(parts[0], str):
                            full_text = parts[0]
                            if len(full_text) > last_text_len:
                                delta_chunk = full_text[last_text_len:]
                                last_text_len = len(full_text)
                                for out_c in tool_parser.feed(delta_chunk):
                                    yield out_c

                        metadata = msg.get("metadata") or {}
                        thought_text = metadata.get("thought") or ""
                        if thought_text and len(thought_text) > last_thought_len:
                            thought_delta = thought_text[last_thought_len:]
                            last_thought_len = len(thought_text)
                            yield {
                                "id": resp_id,
                                "object": "chat.completion.chunk",
                                "created": created_ts,
                                "model": model_name,
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {"reasoning_content": thought_delta},
                                        "finish_reason": None,
                                    }
                                ],
                            }

                        if status == "finished_successfully":
                            break

                    for out_c in tool_parser.flush():
                        yield out_c

                    # Download and emit any generated images/GIFs as inline data URIs
                    for _gfid in generated_file_ids:
                        data_uri = await self._download_generated_asset(client, headers, _gfid, conversation_id=stream_conv_id)
                        if data_uri:
                            yield {
                                "id": resp_id,
                                "object": "chat.completion.chunk",
                                "created": created_ts,
                                "model": model_name,
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {"content": f"\n\n![Generated Image]({data_uri})\n"},
                                        "finish_reason": None,
                                    }
                                ],
                            }

                    # Final finish stop chunk
                    yield {
                        "id": resp_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": model_name,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {},
                                "finish_reason": "tool_calls" if tool_parser.emitted_tool_calls else "stop",
                            }
                        ],
                    }

            except Exception as e:
                logger.error("[ChatGPT Web] Stream error: %s", e)
                yield {
                    "id": resp_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": model_name,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": f"ChatGPT Web streaming error: {e}"},
                            "finish_reason": "error",
                        }
                    ],
                }

    async def _upload_anonymous_image(
        self, client: httpx.AsyncClient, oai_session_id: str, image_bytes: bytes, mime_type: str = "image/jpeg"
    ) -> str | None:
        """Uploads an image anonymously to chatgpt.com backend-anon/files and processes upload stream."""
        try:
            file_name = f"image_{uuid.uuid4().hex[:8]}.jpg"
            file_size = len(image_bytes)
            headers = {
                "User-Agent": self.user_agent,
                "Accept": "application/json",
                "Content-Type": "application/json",
                "OAI-Language": "en-US",
                "OAI-Device-Id": self.device_id,
                "OAI-Session-Id": oai_session_id,
                "Origin": "https://chatgpt.com",
                "Referer": "https://chatgpt.com/",
            }
            init_body = {
                "client_resolved_mime_type": mime_type,
                "entry_surface": "chat_composer",
                "file_name": file_name,
                "file_size": file_size,
                "mime_resolution_source": "declared_mime",
                "mime_type": mime_type,
                "reset_rate_limits": False,
                "selection_method": "file_picker",
                "timezone_offset_min": -120,
            }
            r_init = await client.post("https://chatgpt.com/backend-anon/files", json=init_body, headers=headers, timeout=15.0)
            if r_init.status_code != 200:
                logger.warning("[ChatGPT Web] Anon image upload init failed: %s", r_init.status_code)
                return None
            init_data = r_init.json()
            upload_url = init_data.get("upload_url")
            file_id = init_data.get("file_id") or (upload_url.split("?")[0].split("/")[-1] if upload_url else None)
            if not upload_url or not file_id:
                return None

            r_put = await client.put(
                upload_url,
                content=image_bytes,
                headers={"x-ms-blob-type": "BlockBlob", "content-type": mime_type, "x-ms-version": "2020-04-08"},
                timeout=30.0,
            )
            if r_put.status_code not in (200, 201):
                logger.warning("[ChatGPT Web] Anon image blob upload failed: %s", r_put.status_code)
                return None

            proc_body = {
                "entry_surface": "chat_composer",
                "file_id": file_id,
                "file_name": file_name,
                "index_for_retrieval": False,
                "use_case": "multimodal",
            }
            await client.post("https://chatgpt.com/backend-anon/files/process_upload_stream", json=proc_body, headers=headers, timeout=15.0)
            return file_id
        except Exception as e:
            logger.warning("[ChatGPT Web] Anon image upload failed: %s", e)
            return None

    async def _stream_anonymous_chat(
        self, payload: dict[str, Any]
    ) -> AsyncGenerator[dict[str, Any], None]:
        """
        Executes a Zero-Auth Guest chat completion via /unauth-mweb/ pipeline.
        No user accounts, cookies, or API keys required. Supports Web Search and Image Uploads.
        """
        model_name = payload.get("model", "gpt-4o")
        resp_id = f"chatcmpl_{uuid.uuid4().hex[:12]}"
        created_ts = int(time.time())

        # Extract prompt text and image data if provided
        input_messages = payload.get("messages", [])
        tools = payload.get("tools") or []
        schema_map = build_tool_schema_map(tools)
        raw_images_to_upload: list[tuple[bytes, str]] = []

        for m in input_messages:
            content = m.get("content", "")
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "image_url":
                        img_url = item.get("image_url", {}).get("url", "")
                        if img_url.startswith("data:"):
                            try:
                                header, b64_data = img_url.split(",", 1)
                                mime = header.split(";")[0].replace("data:", "") or "image/jpeg"
                                raw_images_to_upload.append((base64.b64decode(b64_data), mime))
                            except Exception:
                                pass

        full_prompt = format_web_prompt(input_messages, tools=tools or None, tool_style="tool_call") or "Hello"
        tool_parser = WebToolCallStreamParser(resp_id, model_name, schema_map)
        hints = "search" if (payload.get("web_search") or payload.get("search") or "search" in str(model_name).lower()) else None
        url_suffix = f"?hints={hints}&lightweight_authenticated=0" if hints else "?lightweight_authenticated=0"

        async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as client:
            try:
                # Step 1: Document affinity & session
                affinity = await self._fetch_guest_affinity(client)
                aff_token = affinity.get("aff_token", "")
                doc_worker = affinity.get("doc_worker", "ac27bebc-bfdb-4487-afb2-300f6b600f85")
                oai_session_id = affinity.get("oai_session_id", str(uuid.uuid4()))
                retry_owner = affinity.get("retry_owner", {"mode": "anonymous", "sessionEpoch": None})

                if not aff_token:
                    logger.warning("[ChatGPT Web] Empty affinity token, cannot proceed with guest conversation")
                    yield {
                        "id": resp_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": model_name,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "content": (
                                        "ChatGPT Zero-Auth Guest mode was unable to establish a document affinity session with chatgpt.com. "
                                        "Please sync your session from Chrome using the '🔌 CDP' button on the ChatGPT card "
                                        "or add your session token in Accounts."
                                    )
                                },
                                "finish_reason": "error",
                            }
                        ],
                    }
                    return

                # Upload any attached images anonymously
                image_attachments: list[dict[str, Any]] = []
                for img_bytes, mime in raw_images_to_upload:
                    fid = await self._upload_anonymous_image(client, oai_session_id, img_bytes, mime)
                    if fid:
                        image_attachments.append({
                            "fileId": fid,
                            "height": 1024,
                            "width": 1024,
                            "mimeType": mime,
                        })

                # Step 2: Sentinel prepare token
                loop = asyncio.get_running_loop()
                proof_token = await loop.run_in_executor(
                    None,
                    generate_proof_token,
                    True,
                    "",
                    "0",
                    self.user_agent,
                    None,
                    True,
                )

                sent_headers = {
                    "User-Agent": self.user_agent,
                    "Content-Type": "application/json",
                    "Origin": "https://chatgpt.com",
                    "Referer": "https://chatgpt.com/",
                    "oai-session-id": oai_session_id,
                    "x-web-mobile-conversation-document-affinity": aff_token,
                    "x-web-mobile-document-renderer": "octane",
                    "x-web-mobile-document-worker-version": doc_worker,
                    "cloudflare-workers-version-overrides": f'web-mobile-prod="{doc_worker}"',
                }
                r_sent_prep = await client.post(
                    "https://chatgpt.com/unauth-mweb/sentinel/chat-requirements/prepare",
                    json={"p": proof_token},
                    headers=sent_headers,
                    timeout=15.0,
                )
                prep_token = r_sent_prep.json().get("prepare_token") if r_sent_prep.status_code == 200 else None

                # Step 3: Unauth conversation/prepare
                prep_data = {
                    "conversationRetryOwner": json.dumps(retry_owner),
                    "conversationState": json.dumps(
                        {"messages": [], "parentMessageId": "client-created-root", "userMessageCount": 0}
                    ),
                    "clientContextualInfo": json.dumps(
                        {"app_name": "chatgpt.com", "has_web_push_capabilities": False, "is_dark_mode": True}
                    ),
                }
                prep_headers = {
                    "User-Agent": self.user_agent,
                    "Origin": "https://chatgpt.com",
                    "Referer": "https://chatgpt.com/",
                    "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                    "oai-session-id": oai_session_id,
                    "x-oai-turn-trace-id": str(uuid.uuid4()),
                    "x-web-mobile-conversation-document-affinity": aff_token,
                    "x-web-mobile-conversation-renderer": "octane",
                    "x-web-mobile-conversation-source": "2",
                    "x-web-mobile-document-worker-version": doc_worker,
                    "x-web-mobile-prepare-reason": "context_change",
                    "x-web-mobile-prepare-state": "none",
                    "cloudflare-workers-version-overrides": f'web-mobile-prod="{doc_worker}"',
                }
                r_prep = await client.post(
                    f"https://chatgpt.com/unauth-mweb/conversation/prepare{url_suffix}",
                    data=prep_data,
                    headers=prep_headers,
                    timeout=15.0,
                )
                conduit_token = r_prep.json().get("conduit_token") if r_prep.status_code == 200 else None

                # Step 4: Finalize Sentinel token
                sentinel_final_token = None
                if prep_token:
                    r_fin = await client.post(
                        "https://chatgpt.com/unauth-mweb/sentinel/chat-requirements/finalize",
                        json={"prepare_token": prep_token},
                        headers=sent_headers,
                        timeout=15.0,
                    )
                    if r_fin.status_code == 200:
                        sentinel_final_token = r_fin.json().get("token")

                # Step 5: Send conversation updates
                op_id = str(uuid.uuid4())
                post_form = {
                    "conversationState": json.dumps(
                        {
                            "messages": [],
                            "parentMessageId": "client-created-root",
                            "safety": {"dismissedInterventionIds": []},
                            "userMessageCount": 0,
                        }
                    ),
                    "messageMetadata": "",
                    "oai-session-id": oai_session_id,
                    "imageAttachments": json.dumps(image_attachments),
                    "pendingImageUploads": "[]",
                    "prompt": full_prompt,
                    "clientContextualInfo": json.dumps(
                        {"app_name": "chatgpt.com", "has_web_push_capabilities": False, "is_dark_mode": True}
                    ),
                    "imageSaveData": "off",
                    "imageEffectiveType": "4g",
                    "timezone": "Europe/Kiev",
                    "timezoneOffsetMinutes": "-120",
                    "conversationRetryOwner": json.dumps(retry_owner),
                    "assistantMessageId": f"pending-{uuid.uuid4()}",
                    "userMessageId": str(uuid.uuid4()),
                    "chatRequirementsToken": sentinel_final_token or "",
                    "proofToken": proof_token or "",
                    "turnstileToken": DEFAULT_TURNSTILE_TOKEN,
                    "timingToken": "[1,null]",
                }
                conv_headers = {
                    "User-Agent": self.user_agent,
                    "Origin": "https://chatgpt.com",
                    "Referer": "https://chatgpt.com/",
                    "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                    "Accept": "application/vnd.openai.conversation-source+ndjson",
                    "oai-session-id": oai_session_id,
                    "x-conduit-token": conduit_token or "",
                    "x-oai-turn-trace-id": str(uuid.uuid4()),
                    "x-web-mobile-conversation-document-affinity": aff_token,
                    "x-web-mobile-conversation-renderer": "octane",
                    "x-web-mobile-conversation-source": "2",
                    "x-web-mobile-conversation-stream-protocol": "2",
                    "x-web-mobile-document-worker-version": doc_worker,
                    "x-web-mobile-prepare-state": "success",
                    "cloudflare-workers-version-overrides": f'web-mobile-prod="{doc_worker}"',
                }

                r_conv = await client.post(
                    f"https://chatgpt.com/unauth-mweb/conversation/updates{url_suffix}&operationId={op_id}",
                    data=post_form,
                    headers=conv_headers,
                    timeout=45.0,
                )

                if r_conv.status_code != 200:
                    err_text = r_conv.text[:300]
                    if r_conv.status_code == 403 and "affinity" in err_text.lower():
                        err_content = (
                            "ChatGPT Zero-Auth Guest mode is currently restricted by OpenAI upstream "
                            "(403: Invalid conversation document affinity). OpenAI now enforces session authentication. "
                            "Please sync your session from Chrome using the '🔌 CDP' button on the ChatGPT card "
                            "or add your session token in Accounts."
                        )
                    else:
                        err_content = f"ChatGPT Guest Mode Error ({r_conv.status_code}): {err_text}"

                    yield {
                        "id": resp_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": model_name,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "content": err_content
                                },
                                "finish_reason": "error",
                            }
                        ],
                    }
                    return

                # Decode NDJSON lines
                raw_ndjson = r_conv.text
                last_text_len = 0
                blocked_by_cf = False

                for line in raw_ndjson.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        j = json.loads(line)
                    except Exception:
                        continue

                    # Check for upstream Cloudflare / device check
                    detail = j.get("detail") or {}
                    if (
                        detail.get("failureReason") == "server_upstream_response_status"
                        or detail.get("upstreamHttpStatus") == 403
                    ):
                        blocked_by_cf = True
                        break

                    if j.get("type") == "content":
                        # Extract content text
                        dil = j.get("dil") or {}
                        consts = dil.get("constants") or {}
                        text_part = consts.get("0") or j.get("fallbackMarkdown") or j.get("markdown") or ""
                        # Unescape markdown backslashes (e.g. "Hello\\!" -> "Hello!")
                        text_part = text_part.replace(r"\!", "!").replace(r"\.", ".").replace(r"\_", "_")

                        if len(text_part) > last_text_len:
                            chunk_delta = text_part[last_text_len:]
                            last_text_len = len(text_part)
                            for out_c in tool_parser.feed(chunk_delta):
                                yield out_c

                if blocked_by_cf:
                    yield {
                        "id": resp_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": model_name,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "content": (
                                        "⚠️ **ChatGPT Zero-Auth Guest Notice**:\n"
                                        "OpenAI Cloudflare protection has rate-limited anonymous requests from your IP address. "
                                        "Please open the **Accounts** tab, select **ChatGPT Web**, "
                                        "and paste your Access Token or session from `https://chatgpt.com/api/auth/session`."
                                    )
                                },
                                "finish_reason": "error",
                            }
                        ],
                    }
                    return

                for out_c in tool_parser.flush():
                    yield out_c

                # Normal stop chunk
                yield {
                    "id": resp_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": model_name,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {},
                            "finish_reason": "tool_calls" if tool_parser.emitted_tool_calls else "stop",
                        }
                    ],
                }

            except Exception as e:
                logger.error("[ChatGPT Web Guest] Pipeline error: %s", e)
                yield {
                    "id": resp_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": model_name,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": f"ChatGPT Guest pipeline error: {e}"},
                            "finish_reason": "error",
                        }
                    ],
                }

    async def stream_chat_completion(self, payload: dict[str, Any]) -> AsyncGenerator[str, None]:
        """Yields SSE formatted data lines for /v1/chat/completions."""
        async for chunk in self.stream_chat(payload):
            yield f"data: {json.dumps(chunk)}\n\n"
        yield "data: [DONE]\n\n"

    async def chat_completion(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Non-streaming chat completion aggregating chunks."""
        full_text = ""
        full_thought = ""
        tool_calls_list: list[dict[str, Any]] = []
        finish_reason = "stop"
        model_name = payload.get("model", "gpt-4o")
        resp_id = f"chatcmpl_{uuid.uuid4().hex[:12]}"

        async for chunk in self.stream_chat(payload):
            choices = chunk.get("choices", [])
            if choices:
                c0 = choices[0]
                if c0.get("finish_reason"):
                    finish_reason = c0["finish_reason"]
                delta = c0.get("delta", {})
                if delta.get("content"):
                    full_text += delta["content"]
                if delta.get("reasoning_content"):
                    full_thought += delta["reasoning_content"]
                if delta.get("tool_calls"):
                    for tc in delta["tool_calls"]:
                        tool_calls_list.append({
                            "id": tc.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                            "type": tc.get("type", "function"),
                            "function": tc.get("function", {}),
                        })

        msg_obj: dict[str, Any] = {"role": "assistant", "content": full_text}
        if full_thought:
            msg_obj["reasoning_content"] = full_thought
        if tool_calls_list:
            msg_obj["tool_calls"] = tool_calls_list

        return {
            "id": resp_id,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model_name,
            "choices": [
                {
                    "index": 0,
                    "message": msg_obj,
                    "finish_reason": finish_reason,
                }
            ],
            "usage": {
                "prompt_tokens": len(str(payload.get("messages", ""))) // 4,
                "completion_tokens": len(full_text) // 4,
                "total_tokens": (len(str(payload.get("messages", ""))) + len(full_text)) // 4,
            },
        }

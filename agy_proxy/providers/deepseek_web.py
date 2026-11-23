"""
DeepSeek Web (chat.deepseek.com) provider adapter.
Reverse-engineered from chat.deepseek.com HAR capture and API endpoints:
- Auth: Bearer userToken (extracted from HAR or browser localStorage)
- PoW: DeepSeekHashV1 challenge solver via WASM / deepseek_pow
- Models: deepseek-chat (V3) and deepseek-reasoner (R1 with thinking tokens)
- Streaming: Server-Sent Events (SSE) with fragment tracking for thoughts and content.
"""

from __future__ import annotations

import asyncio
import base64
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


def extract_deepseek_token_from_har(raw_or_path: str | dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """
    Extracts (token, email, user_id) from:
    - Path to a .har file (e.g. ~/.config/agy-proxy/har/chat.deepseek.com.har)
    - Raw HAR JSON text or dict
    - Plain token string (starts with BDW/ or dsu... or raw bearer)
    """
    if not raw_or_path:
        return None, None, None

    token: str | None = None
    email: str | None = None
    user_id: str | None = None

    data: Any = raw_or_path

    # Check if string is a file path
    if isinstance(raw_or_path, str):
        trimmed = raw_or_path.strip()
        if (trimmed.startswith("/") or trimmed.endswith(".har")) and Path(trimmed).is_file():
            try:
                with open(trimmed, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as e:
                logger.warning("Failed to parse HAR file %s: %s", trimmed, e)
                data = trimmed
        elif trimmed.startswith("{") and trimmed.endswith("}"):
            try:
                data = json.loads(trimmed)
            except Exception:
                data = trimmed
        else:
            # Maybe a raw token string or Bearer prefix
            cleaned = trimmed.removeprefix("Bearer ").strip()
            if len(cleaned) > 20 and not cleaned.startswith("{"):
                return cleaned, None, None

    if isinstance(data, dict):
        # Scan HAR entries in reverse to get the most recent session/login token
        entries = data.get("log", {}).get("entries", [])
        for e in reversed(entries):
            # Check response content for user profile / token
            text = e.get("response", {}).get("content", {}).get("text", "")
            if text and ("\"token\"" in text or "token" in text) and ("\"user\"" in text or "biz_data" in text):
                try:
                    payload = json.loads(text)
                    b_data = payload.get("data", {}).get("biz_data", {})
                    if b_data and isinstance(b_data, dict):
                        u = b_data.get("user") or b_data
                        if isinstance(u, dict) and u.get("token"):
                            token = u.get("token")
                            email = u.get("email")
                            user_id = u.get("id")
                            break
                except Exception:
                    pass

        # Also check request headers for Authorization if not stripped
        if not token:
            for e in reversed(entries):
                for h in e.get("request", {}).get("headers", []):
                    if h.get("name", "").lower() == "authorization":
                        v = h.get("value", "")
                        if "Bearer " in v:
                            token = v.replace("Bearer ", "").strip()
                            break
                if token:
                    break

    return token, email, user_id


_MAX_SESSION_TOKENS = 56000
_MAX_CACHED_SESSIONS = 200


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


class DeepSeekWebProvider(BaseExternalProvider):
    """
    Direct web adapter for chat.deepseek.com web sessions.
    Bypasses official paid API requirements by leveraging the web session token and PoW solver.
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

    @property
    def token(self) -> str:
        """Returns the active userToken."""
        t = (self.config.api_key or "").strip()
        if not t:
            # Check standard portable HAR search paths (~/.config/agy-proxy/har, ~/Downloads, ~, cwd)
            from agy_proxy.config import get_har_search_paths
            for candidate_har in get_har_search_paths(["chat.deepseek.com.har"], ["*deepseek*.har"]):
                if candidate_har.is_file():
                    tok, email, uid = extract_deepseek_token_from_har(str(candidate_har))
                    if tok:
                        t = tok
                        self.config.api_key = t
                        if email:
                            self.cached_user_email = email
                        if uid:
                            self.cached_user_id = uid
                        break
        return t

    @token.setter
    def token(self, val: str) -> None:
        """Sets the active userToken."""
        clean = (val or "").strip()
        self.config.api_key = clean
        if hasattr(self, "_api_key"):
            self._api_key = clean

    async def _attempt_cdp_token_refresh(self) -> bool:
        """
        Attempts transparently to extract and update userToken via Chrome CDP.
        Enforces cooldown and anti-hammering guards to prevent repeated knocks
        and protect user account from security blocks.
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

                # Fresh token acquired
                self.token = new_token
                self.config.api_key = new_token
                self._last_rejected_token = None

                if refreshed.get("email"):
                    self.cached_user_email = refreshed["email"]
                if refreshed.get("username"):
                    self.cached_user_id = refreshed["username"]
                if refreshed.get("name"):
                    self.config.name = refreshed["name"]
                try:
                    from agy_proxy.providers import external_provider_manager
                    if external_provider_manager:
                        existing = external_provider_manager.providers.get(self.id)
                        if existing:
                            existing.api_key = new_token
                            if refreshed.get("name"):
                                existing.name = refreshed["name"]
                            if not existing.models and self.config.models:
                                existing.models = list(self.config.models)
                        else:
                            external_provider_manager.providers[self.id] = self.config
                        external_provider_manager.save()
                except Exception as save_err:
                    logger.debug("[DeepSeek Web] Failed to persist refreshed config: %s", save_err)
                logger.info("[DeepSeek Web] Successfully refreshed userToken via CDP with fresh credentials")
                return True
            except Exception as ref_err:
                logger.debug("[DeepSeek Web] Inline CDP token refresh attempt failed: %s", ref_err)
            return False

    def get_auth_headers(self) -> dict[str, str]:
        """Constructs headers required by DeepSeek Web endpoints."""
        tok = self.token
        headers = {
            "Content-Type": "application/json",
            "Accept": "*/*",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36",
            "x-client-platform": "web",
            "x-client-version": "2.7.1",
            "x-client-locale": "en_US",
            "Origin": "https://chat.deepseek.com",
            "Referer": "https://chat.deepseek.com/",
        }
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        if self.config.headers:
            headers.update(self.config.headers)
        return headers

    async def _solve_pow_challenge(self, client: httpx.AsyncClient, target_path: str = "/api/v0/chat/completion") -> str:
        """
        Requests and solves a Proof-of-Work challenge using DeepSeekHashV1 via deepseek_pow WASM.
        Returns base64-encoded x-ds-pow-response header.
        """
        headers = self.get_auth_headers()
        ch_resp = await client.post(
            f"{self.base_url}/chat/create_pow_challenge",
            headers=headers,
            json={"target_path": target_path},
            timeout=10.0,
        )
        if ch_resp.status_code != 200:
            raise RuntimeError(f"DeepSeek PoW creation failed with status {ch_resp.status_code}: {ch_resp.text}")

        ch_data = ch_resp.json()
        if ch_data.get("code") != 0 and ch_data.get("msg") == "INVALID_TOKEN":
            self._last_rejected_token = self.token
            if await self._attempt_cdp_token_refresh():
                headers = self.get_auth_headers()
                ch_resp = await client.post(
                    f"{self.base_url}/chat/create_pow_challenge",
                    headers=headers,
                    json={"target_path": target_path},
                    timeout=10.0,
                )
                if ch_resp.status_code == 200:
                    ch_data = ch_resp.json()

        if ch_data.get("code") != 0:
            raise RuntimeError(f"DeepSeek PoW error: {ch_data.get('msg')}")

        ch = ch_data.get("data", {}).get("biz_data", {}).get("challenge")
        if not ch:
            raise RuntimeError(f"DeepSeek PoW challenge payload missing: {ch_data}")

        def _solve():
            try:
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
        return base64.b64encode(json.dumps(pow_dict).encode("utf-8")).decode("utf-8")

    async def _create_chat_session(self, client: httpx.AsyncClient) -> str:
        """Creates a new ephemeral chat session ID on DeepSeek Web."""
        headers = self.get_auth_headers()
        resp = await client.post(
            f"{self.base_url}/chat_session/create",
            headers=headers,
            json={},
            timeout=10.0,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Failed to create DeepSeek chat session ({resp.status_code}): {resp.text}")
        data = resp.json()

        # If token is invalid, attempt transparent refresh via Chrome CDP if available
        if data.get("code") != 0 and data.get("msg") == "INVALID_TOKEN":
            self._last_rejected_token = self.token
            if await self._attempt_cdp_token_refresh():
                headers = self.get_auth_headers()
                retry_resp = await client.post(
                    f"{self.base_url}/chat_session/create",
                    headers=headers,
                    json={},
                    timeout=10.0,
                )
                if retry_resp.status_code == 200:
                    data = retry_resp.json()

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
        headers = self.get_auth_headers()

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
        """Returns the native models supported by DeepSeek Web."""
        return [
            ExternalModelConfig(
                id="deepseek-chat",
                display_name="DeepSeek V3 (Web Free)",
                context_window=65536,
                max_output_tokens=8192,
                supports_tools=True,
                supports_thinking=False,
                supports_vision=False,
                is_fallback=True,
                enabled=True,
            ),
            ExternalModelConfig(
                id="deepseek-reasoner",
                display_name="DeepSeek R1 (Web Free Thinking)",
                context_window=65536,
                max_output_tokens=8192,
                supports_tools=True,
                supports_thinking=True,
                supports_vision=False,
                is_fallback=True,
                enabled=True,
            ),
        ]

    def _format_prompt(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_prompt_chars: int = 100_000,
    ) -> str:
        """Formats OpenAI messages and compacted tool schemas into a prompt string for DeepSeek Web."""
        return format_web_prompt(messages, tools=tools, tool_style="dsml", max_prompt_chars=max_prompt_chars)

    def _format_continuation_prompt(
        self,
        latest_msgs: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> str:
        """Formats only the new user / tool-result turns for an active DeepSeek Web chat."""
        return format_web_continuation_prompt(latest_msgs, tools=tools, tool_style="dsml")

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
        automatic overflow rotation, PoW solving, and DSML tool-call parsing.
        """
        # Proactively attempt CDP sync if token is completely empty
        if not self.token:
            await self._attempt_cdp_token_refresh()

        client = await self.get_http_client()
        req_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        model = payload.get("model", "deepseek-chat")
        is_reasoning = (
            "reasoner" in model.lower()
            or "r1" in model.lower()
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
        emitted_tool_calls: list[dict[str, Any]] = []
        response_message_id: int | None = None
        accumulated_tokens = 0
        sess_id: str | None = None
        yielded_any_output = False

        def _collect_and_emit(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
            nonlocal yielded_any_output
            for ch in chunks:
                delta = ch.get("choices", [{}])[0].get("delta", {})
                if delta.get("content"):
                    emitted_content.append(delta["content"])
                    yielded_any_output = True
                if delta.get("reasoning_content"):
                    yielded_any_output = True
                if delta.get("tool_calls"):
                    emitted_tool_calls.extend(delta["tool_calls"])
                    yielded_any_output = True
            return chunks

        def _emit_fragment_text(frag_type: str, text: str) -> list[dict[str, Any]]:
            if not text:
                return []
            if frag_type == "THINK":
                return _collect_and_emit([{
                    "id": req_id,
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": model,
                    "choices": [{"index": 0, "delta": {"reasoning_content": text}, "finish_reason": None}],
                }])
            return _collect_and_emit(dsml_parser.feed(text))

        # Up to 3 attempts:
        # 1) Try continuing existing chat session (if cached)
        # 2) Rotate to fresh session (or compact more aggressively if DeepSeek returns input_exceeds_limit)
        prompt_char_budget = 100_000
        last_stream_error: str | None = None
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
                model_type = "deepseek-reasoner" if is_reasoning else "default"
                prompt_text = self._format_prompt(messages, tools=tools or None, max_prompt_chars=prompt_char_budget)

            pow_header = await self._solve_pow_challenge(client, target_path="/api/v0/chat/completion")
            headers = self.get_auth_headers()
            headers["x-ds-pow-response"] = pow_header

            req_body = {
                "chat_session_id": sess_id,
                "parent_message_id": parent_msg_id,
                "model_type": model_type,
                "prompt": prompt_text,
                "ref_file_ids": [],
                "thinking_enabled": is_reasoning,
                "search_enabled": bool(payload.get("search_enabled", False)),
                "action": None,
                "preempt": False,
            }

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

                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    if not line.startswith("data: "):
                        if line.startswith("{") and not yielded_any_output:
                            try:
                                err_obj = json.loads(line)
                                if err_obj.get("code") not in (None, 0):
                                    err_msg = str(err_obj.get("msg") or err_obj.get("message") or err_obj)
                                    if "INVALID_TOKEN" in err_msg.upper() and not getattr(self, "_auto_heal_tried", False):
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
                                        last_stream_error = f"DeepSeek API code {err_obj.get('code')}: {err_msg}"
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

                    # Track session message IDs and token usage
                    if ev.get("response_message_id") is not None:
                        response_message_id = ev["response_message_id"]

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

                    if ev.get("p") == "response" and ev.get("o") == "BATCH" and isinstance(ev.get("v"), list):
                        for patch in ev["v"]:
                            if isinstance(patch, dict) and patch.get("p") == "accumulated_token_usage" and isinstance(patch.get("v"), (int, float)):
                                accumulated_tokens = int(patch["v"])

                    # 1. Full response object or fragment list update
                    frags_to_process: list[dict[str, Any]] = []
                    finished = False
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

                    for f in frags_to_process:
                        fid = f.get("id")
                        if fid is not None and fid not in seen_fragment_ids:
                            seen_fragment_ids.add(fid)
                            current_fragment_type = f.get("type", current_fragment_type)
                            init_text = f.get("content", "")
                            for chunk in _emit_fragment_text(current_fragment_type, init_text):
                                yield chunk

                    if finished:
                        break

                    # 2. Streamed content delta (append to current fragment)
                    token_delta: str | None = None
                    if ev.get("p") == "response/fragments/-1/content" and ev.get("o") == "APPEND" and isinstance(ev.get("v"), str):
                        token_delta = ev["v"]
                    elif "p" not in ev and "v" in ev and isinstance(ev["v"], str):
                        token_delta = ev["v"]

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

        # Surface any unrecoverable DeepSeek Web error instead of returning a silent empty turn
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

        # Persist session state so the next turn reuses this exact chat session
        if sess_id and response_message_id is not None and (emitted_content or emitted_tool_calls):
            next_turns = prefix_msgs + latest_msgs + [{
                "role": "assistant",
                "content": "".join(emitted_content),
                "tool_calls": emitted_tool_calls,
            }]
            next_hash = _hash_turn_prefix(next_turns)
            self._save_session_state(is_reasoning, next_hash, sess_id, response_message_id, accumulated_tokens)

        # Final stop chunk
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

"""
Mistral Web (chat.mistral.ai / GLM-5.3 Flash Work & Code) Session Provider.

Protocol reverse-engineered from chat.mistral.ai HAR:
- Endpoint: POST https://chat.mistral.ai/api/chat
- Auth: Browser Cookie header (e.g. ory_session_... from chat.mistral.ai)
- Response stream: newline-delimited `<channel>:<json>` frames with JSON-patch
  operations on `/contentChunks` (`text` & `thinking` chunks) until
  `generationStatus == "success"`.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from datetime import date
from typing import Any, AsyncGenerator

import httpx

from agy_proxy.providers.base import BaseExternalProvider
from agy_proxy.providers.models import ExternalProviderConfig
from agy_proxy.providers.web_prompt_utils import (
    WebToolCallStreamParser,
    build_tool_schema_map,
    format_web_prompt,
)

logger = logging.getLogger("agy_proxy.providers.mistral_web")

_MODEL_MAP: dict[str, tuple[str, str, str]] = {
    # model_id -> (model_alias, reasoning_effort, product_type)
    "glm-5.3-flash": ("zai-glm-5-3-flash-vibe-free", "low", "work"),
    "glm-5.3-flash-thinking": ("zai-glm-5-3-flash-vibe-free", "high", "work"),
    "glm-5.3-flash-code": ("zai-glm-5-3-flash-vibe-free", "low", "code"),
    "glm-5.3-flash-code-thinking": ("zai-glm-5-3-flash-vibe-free", "high", "code"),
    # Mistral Pro subscription web models
    "glm-5.3": ("zai-glm-5-3", "low", "work"),
    "glm-5.3-thinking": ("zai-glm-5-3", "high", "work"),
    "mistral-large-4": ("mistral-large-4-0", "medium", "work"),
    "mistral-large-4-thinking": ("mistral-large-4-0", "high", "work"),
    # Backward-compatible aliases
    "vibe-free": ("zai-glm-5-3-flash-vibe-free", "low", "work"),
    "vibe-free-thinking": ("zai-glm-5-3-flash-vibe-free", "high", "work"),
    "vibe-code": ("zai-glm-5-3-flash-vibe-free", "low", "code"),
    "vibe-code-thinking": ("zai-glm-5-3-flash-vibe-free", "high", "code"),
    "zai-glm-5-3-flash-vibe-free": ("zai-glm-5-3-flash-vibe-free", "low", "work"),
    "zai-glm-5-3": ("zai-glm-5-3", "low", "work"),
    "mistral-large-4-0": ("mistral-large-4-0", "medium", "work"),
}


def parse_mistral_web_line(raw_line: str) -> dict[str, Any] | None:
    """Parses a `<digits>:<json>` streaming line from chat.mistral.ai/api/chat."""
    line = raw_line.strip()
    if not line:
        return None
    colon_idx = line.find(":")
    if colon_idx > 0 and line[:colon_idx].isdigit():
        line = line[colon_idx + 1 :]
    if not line.startswith("{"):
        return None
    try:
        return json.loads(line)
    except Exception:
        return None


def extract_mistral_patch_deltas(frame: dict[str, Any]) -> list[tuple[str, str]]:
    """
    Extracts (kind, text) deltas from a Mistral Web stream frame.
    kind is either "text" or "thinking".
    """
    out: list[tuple[str, str]] = []
    payload = frame.get("json") if isinstance(frame.get("json"), dict) else frame
    if not isinstance(payload, dict) or payload.get("type") != "message":
        return out

    patches = payload.get("patches")
    if not isinstance(patches, list):
        return out

    for patch in patches:
        if not isinstance(patch, dict):
            continue
        op = patch.get("op")
        path = str(patch.get("path") or "")
        val = patch.get("value")

        if op == "replace" and path == "/contentChunks" and isinstance(val, list):
            for chunk in val:
                if not isinstance(chunk, dict):
                    continue
                ctype = chunk.get("type")
                if ctype == "text" and isinstance(chunk.get("text"), str) and chunk["text"]:
                    out.append(("text", chunk["text"]))
                elif ctype == "thinking":
                    for sub in chunk.get("thinking") or []:
                        if isinstance(sub, dict) and isinstance(sub.get("text"), str) and sub["text"]:
                            out.append(("thinking", sub["text"]))
        elif op == "add" and path.startswith("/contentChunks/") and isinstance(val, dict):
            ctype = val.get("type")
            if ctype == "text" and isinstance(val.get("text"), str) and val["text"]:
                out.append(("text", val["text"]))
            elif ctype == "thinking":
                for sub in val.get("thinking") or []:
                    if isinstance(sub, dict) and isinstance(sub.get("text"), str) and sub["text"]:
                        out.append(("thinking", sub["text"]))
        elif op == "append" and isinstance(val, str) and val:
            if "thinking" in path:
                out.append(("thinking", val))
            elif path.startswith("/contentChunks/"):
                out.append(("text", val))

    return out


class MistralWebProvider(BaseExternalProvider):
    """Mistral Web (chat.mistral.ai / Vibe Work & Code) cookie-authenticated provider."""

    CHAT_URL = "https://chat.mistral.ai/api/chat"

    def __init__(self, config: ExternalProviderConfig):
        super().__init__(config)
        self._last_cdp_ts: float = 0.0

    async def _try_cdp_cookie_refresh(self) -> bool:
        """Auto-extracts fresh chat.mistral.ai cookies via Chrome CDP (with 30s cooldown)."""
        now = time.time()
        if (now - self._last_cdp_ts) < 30.0:
            return False
        self._last_cdp_ts = now
        try:
            from agy_proxy.providers.cdp_sync import extract_mistral_via_cdp
            res = await extract_mistral_via_cdp()
            tok = (res or {}).get("token", "").strip()
            if tok:
                self.config.api_key = tok
                try:
                    from agy_proxy.providers.manager import external_provider_manager
                    external_provider_manager.save_providers()
                except Exception:
                    pass
                logger.info("[Mistral Web] Auto-extracted session cookies via Chrome CDP")
                return True
        except Exception as e:
            logger.debug("[Mistral Web] CDP cookie refresh unavailable: %s", e)
        return False

    def _get_headers(self) -> dict[str, str]:
        cookie_str = (self.config.api_key or "").strip()
        headers = {
            "Accept": "*/*",
            "Content-Type": "application/json",
            "Origin": "https://chat.mistral.ai",
            "Referer": "https://chat.mistral.ai/work",
            "sec-ch-ua": '"Not-A.Brand";v="99", "Google Chrome";v="157", "Chromium";v="157"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Linux"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
            ),
        }
        if cookie_str:
            headers["Cookie"] = cookie_str
        return headers

    def _resolve_model_params(self, model_name: str) -> tuple[str, str, str]:
        clean = model_name.split("/", 1)[-1] if "/" in model_name else model_name
        return _MODEL_MAP.get(clean, ("zai-glm-5-3-flash-vibe-free", "low", "work"))

    async def stream_chat(self, payload: dict[str, Any]) -> AsyncGenerator[dict[str, Any], None]:
        model_name = payload.get("model") or "glm-5.3-flash"
        model_alias, reasoning_effort, product_type = self._resolve_model_params(model_name)

        messages = payload.get("messages") or []
        tools = payload.get("tools") or []
        schema_map = build_tool_schema_map(tools)
        full_prompt = format_web_prompt(messages, tools=tools)

        resp_id = f"chatcmpl_mw_{uuid.uuid4().hex[:12]}"
        created_ts = int(time.time())
        tool_parser = WebToolCallStreamParser(resp_id, model_name, schema_map)

        req_body = {
            "content": [{"type": "text", "text": full_prompt}],
            "transcriptionsMetadata": [],
            "incognito": False,
            "files": [],
            "uploadTargetChatId": str(uuid.uuid4()),
            "features": [
                "beta-code-interpreter",
                "beta-imagegen",
                "beta-trampoline",
                "beta-websearch",
                "agentic-harness",
            ],
            "integrations": [],
            "libraries": [],
            "modelConfig": {
                "model_alias": model_alias,
                "reasoning_effort": reasoning_effort,
            },
            "reviewComments": [],
            "mode": "create",
            "productType": product_type,
            "clientPromptData": {
                "currentDate": date.today().isoformat(),
                "userTimezone": "T+02:00 (Europe/Kiev)",
            },
            "disabledFeatures": [],
        }

        headers = self._get_headers()
        if not headers.get("Cookie"):
            if await self._try_cdp_cookie_refresh():
                headers = self._get_headers()
        if not headers.get("Cookie"):
            yield {
                "id": resp_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": model_name,
                "choices": [{
                    "index": 0,
                    "delta": {
                        "content": (
                            "Mistral Web requires browser cookies from chat.mistral.ai. "
                            "Log into https://chat.mistral.ai in Chrome (with CDP enabled) or paste your Cookie header as API key."
                        )
                    },
                    "finish_reason": "stop",
                }],
            }
            return

        try:
            # Prefer curl_cffi (Chrome TLS impersonation) to bypass Cloudflare 403 on chat.mistral.ai
            use_cffi = False
            try:
                from curl_cffi.requests import AsyncSession as CffiAsyncSession
                use_cffi = True
            except Exception:
                CffiAsyncSession = None

            if use_cffi and CffiAsyncSession is not None:
                async with CffiAsyncSession(impersonate="chrome", timeout=180.0) as session:
                    resp = await session.post(self.CHAT_URL, json=req_body, headers=headers, stream=True)
                    if resp.status_code in (401, 403) and await self._try_cdp_cookie_refresh():
                        headers = self._get_headers()
                        resp = await session.post(self.CHAT_URL, json=req_body, headers=headers, stream=True)
                    if resp.status_code != 200:
                        err_body = (await resp.acontent()).decode("utf-8", errors="ignore")[:300]
                        logger.warning("[Mistral Web] HTTP %d: %s", resp.status_code, err_body)
                        yield {
                            "id": resp_id,
                            "object": "chat.completion.chunk",
                            "created": created_ts,
                            "model": model_name,
                            "choices": [{
                                "index": 0,
                                "delta": {"content": f"Mistral Web error (HTTP {resp.status_code}): {err_body}"},
                                "finish_reason": "stop",
                            }],
                        }
                        return

                    async for raw_line in resp.aiter_lines():
                        line = raw_line.decode("utf-8", errors="ignore") if isinstance(raw_line, (bytes, bytearray)) else str(raw_line)
                        frame = parse_mistral_web_line(line)
                        if not frame:
                            continue
                        if frame.get("detail") and frame.get("code"):
                            yield {
                                "id": resp_id,
                                "object": "chat.completion.chunk",
                                "created": created_ts,
                                "model": model_name,
                                "choices": [{
                                    "index": 0,
                                    "delta": {"content": f"Mistral Web error ({frame.get('code')}): {frame.get('detail')}"},
                                    "finish_reason": "stop",
                                }],
                            }
                            return
                        for kind, text in extract_mistral_patch_deltas(frame):
                            if kind == "thinking":
                                yield {
                                    "id": resp_id,
                                    "object": "chat.completion.chunk",
                                    "created": created_ts,
                                    "model": model_name,
                                    "choices": [{
                                        "index": 0,
                                        "delta": {"reasoning_content": text},
                                        "finish_reason": None,
                                    }],
                                }
                            else:
                                for out_c in tool_parser.feed(text):
                                    yield out_c

                    for out_c in tool_parser.flush():
                        yield out_c

                    yield {
                        "id": resp_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": model_name,
                        "choices": [{
                            "index": 0,
                            "delta": {},
                            "finish_reason": "tool_calls" if tool_parser.emitted_tool_calls else "stop",
                        }],
                    }
                    return

            async with httpx.AsyncClient(timeout=180.0, follow_redirects=True) as client:
                async with client.stream("POST", self.CHAT_URL, json=req_body, headers=headers) as response:
                    if response.status_code in (401, 403) and await self._try_cdp_cookie_refresh():
                        headers = self._get_headers()
                        async with client.stream("POST", self.CHAT_URL, json=req_body, headers=headers) as retry_resp:
                            if retry_resp.status_code != 200:
                                err_body = (await retry_resp.aread()).decode("utf-8", errors="ignore")[:300]
                                yield {
                                    "id": resp_id,
                                    "object": "chat.completion.chunk",
                                    "created": created_ts,
                                    "model": model_name,
                                    "choices": [{
                                        "index": 0,
                                        "delta": {"content": f"Mistral Web error (HTTP {retry_resp.status_code}): {err_body}"},
                                        "finish_reason": "stop",
                                    }],
                                }
                                return
                            async for line in retry_resp.aiter_lines():
                                frame = parse_mistral_web_line(line)
                                if not frame:
                                    continue
                                for kind, text in extract_mistral_patch_deltas(frame):
                                    if kind == "thinking":
                                        yield {"id": resp_id, "object": "chat.completion.chunk", "created": created_ts, "model": model_name, "choices": [{"index": 0, "delta": {"reasoning_content": text}, "finish_reason": None}]}
                                    else:
                                        for out_c in tool_parser.feed(text):
                                            yield out_c
                            for out_c in tool_parser.flush():
                                yield out_c
                            yield {"id": resp_id, "object": "chat.completion.chunk", "created": created_ts, "model": model_name, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if tool_parser.emitted_tool_calls else "stop"}]}
                            return
                    if response.status_code != 200:
                        err_body = (await response.aread()).decode("utf-8", errors="ignore")[:300]
                        logger.warning("[Mistral Web] HTTP %d: %s", response.status_code, err_body)
                        yield {
                            "id": resp_id,
                            "object": "chat.completion.chunk",
                            "created": created_ts,
                            "model": model_name,
                            "choices": [{
                                "index": 0,
                                "delta": {"content": f"Mistral Web error (HTTP {response.status_code}): {err_body}"},
                                "finish_reason": "stop",
                            }],
                        }
                        return

                    async for line in response.aiter_lines():
                        frame = parse_mistral_web_line(line)
                        if not frame:
                            continue
                        if frame.get("detail") and frame.get("code"):
                            yield {
                                "id": resp_id,
                                "object": "chat.completion.chunk",
                                "created": created_ts,
                                "model": model_name,
                                "choices": [{
                                    "index": 0,
                                    "delta": {"content": f"Mistral Web error ({frame.get('code')}): {frame.get('detail')}"},
                                    "finish_reason": "stop",
                                }],
                            }
                            return

                        for kind, text in extract_mistral_patch_deltas(frame):
                            if kind == "thinking":
                                yield {
                                    "id": resp_id,
                                    "object": "chat.completion.chunk",
                                    "created": created_ts,
                                    "model": model_name,
                                    "choices": [{
                                        "index": 0,
                                        "delta": {"reasoning_content": text},
                                        "finish_reason": None,
                                    }],
                                }
                            else:
                                for out_c in tool_parser.feed(text):
                                    yield out_c

                    for out_c in tool_parser.flush():
                        yield out_c

                    yield {
                        "id": resp_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": model_name,
                        "choices": [{
                            "index": 0,
                            "delta": {},
                            "finish_reason": "tool_calls" if tool_parser.emitted_tool_calls else "stop",
                        }],
                    }
        except Exception as e:
            logger.error("[Mistral Web] Stream error: %s", e)
            yield {
                "id": resp_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": model_name,
                "choices": [{
                    "index": 0,
                    "delta": {"content": f"Mistral Web stream error: {e}"},
                    "finish_reason": "stop",
                }],
            }

    async def chat_completion(self, payload: dict[str, Any]) -> dict[str, Any]:
        full_text = ""
        full_thinking = ""
        tool_calls: list[dict[str, Any]] = []
        finish_reason = "stop"
        model_name = payload.get("model") or "glm-5.3-flash"
        resp_id = f"chatcmpl_mw_{uuid.uuid4().hex[:12]}"
        created_ts = int(time.time())

        async for chunk in self.stream_chat(payload):
            resp_id = chunk.get("id", resp_id)
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            if delta.get("content"):
                full_text += delta["content"]
            if delta.get("reasoning_content"):
                full_thinking += delta["reasoning_content"]
            if delta.get("tool_calls"):
                tool_calls.extend(delta["tool_calls"])
            if choices[0].get("finish_reason"):
                finish_reason = choices[0]["finish_reason"]

        msg: dict[str, Any] = {"role": "assistant", "content": full_text}
        if full_thinking:
            msg["reasoning_content"] = full_thinking
        if tool_calls:
            msg["tool_calls"] = tool_calls

        return {
            "id": resp_id,
            "object": "chat.completion",
            "created": created_ts,
            "model": model_name,
            "choices": [{
                "index": 0,
                "message": msg,
                "finish_reason": finish_reason,
            }],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }

    async def discover_models(self) -> list[dict[str, Any]]:
        return [m.model_dump() for m in self.config.models]

    async def fetch_models(self) -> list[dict[str, Any]]:
        return await self.discover_models()

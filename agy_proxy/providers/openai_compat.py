"""
Generic OpenAI-compatible provider adapter.
Powers OpenRouter, DeepSeek, Groq, NVIDIA NIM, LM Studio, vLLM, and custom endpoints.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, AsyncGenerator

import httpx

from agy_proxy.providers.base import BaseExternalProvider
from agy_proxy.providers.models import ExternalModelConfig

logger = logging.getLogger("agy_proxy.providers.openai")

_RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})
_RETRYABLE_EXCEPTIONS = (
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.PoolTimeout,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.RemoteProtocolError,
)
_MAX_RETRIES = 3
_BASE_RETRY_DELAY_S = 1.5
_MAX_RETRY_DELAY_S = 15.0


def _compute_retry_delay(response: httpx.Response, attempt: int) -> float:
    """Compute retry backoff in seconds, honoring Retry-After if numeric."""
    retry_after = response.headers.get("retry-after") or response.headers.get("Retry-After")
    if retry_after:
        try:
            parsed = float(retry_after.strip())
            if parsed > 0:
                return min(parsed, _MAX_RETRY_DELAY_S)
        except ValueError:
            pass
    return min(_BASE_RETRY_DELAY_S * (2 ** attempt), _MAX_RETRY_DELAY_S)


class OpenAICompatProvider(BaseExternalProvider):
    """Provider implementation for any OpenAI-compatible API."""

    def _get_stream_headers(self) -> dict[str, str]:
        """Build headers for SSE streaming, setting Accept: text/event-stream unless overridden."""
        headers = self.get_auth_headers()
        custom_has_accept = any(k.lower() == "accept" for k in (self.config.headers or {}))
        if not custom_has_accept:
            headers["Accept"] = "text/event-stream"
        return headers

    async def stream_chat(self, payload: dict[str, Any]) -> AsyncGenerator[dict[str, Any], None]:
        """Streams chat completion chunks from /chat/completions with retry on 429/5xx."""
        client = await self.get_http_client()
        headers = self._get_stream_headers()
        url = f"{self.base_url}/chat/completions"

        # Ensure stream is set to True
        stream_payload = dict(payload)
        stream_payload["stream"] = True

        for attempt in range(_MAX_RETRIES + 1):
            yielded_any = False
            try:
                async with client.stream(
                    "POST",
                    url,
                    json=stream_payload,
                    headers=headers,
                    timeout=self.config.timeout,
                ) as response:
                    if response.status_code != 200:
                        error_bytes = await response.aread()
                        error_text = error_bytes.decode("utf-8", errors="replace")
                        if response.status_code in _RETRYABLE_STATUS_CODES and attempt < _MAX_RETRIES:
                            delay = _compute_retry_delay(response, attempt)
                            logger.warning(
                                "[%s] HTTP %d (%s), retrying in %.1fs (attempt %d/%d)",
                                self.name,
                                response.status_code,
                                error_text[:120],
                                delay,
                                attempt + 1,
                                _MAX_RETRIES,
                            )
                            await asyncio.sleep(delay)
                            continue
                        logger.error(
                            "[%s] API returned error HTTP %d: %s",
                            self.name,
                            response.status_code,
                            error_text[:300],
                        )
                        raise httpx.HTTPStatusError(
                            f"[{self.name}] HTTP {response.status_code}: {error_text[:200]}",
                            request=response.request,
                            response=response,
                        )

                    async for line in response.aiter_lines():
                        if not line:
                            continue
                        line = line.strip()
                        if line.startswith("data:"):
                            data_str = line[5:].strip()
                            if data_str == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data_str)
                                if isinstance(chunk, dict):
                                    yielded_any = True
                                    yield chunk
                            except json.JSONDecodeError:
                                continue
                    return
            except httpx.HTTPStatusError:
                raise
            except Exception as e:
                err_desc = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                if not yielded_any and attempt < _MAX_RETRIES and isinstance(e, _RETRYABLE_EXCEPTIONS):
                    delay = min(_BASE_RETRY_DELAY_S * (2 ** attempt), _MAX_RETRY_DELAY_S)
                    logger.warning(
                        "[%s] Transient stream error (%s), retrying in %.1fs (attempt %d/%d)",
                        self.name,
                        err_desc,
                        delay,
                        attempt + 1,
                        _MAX_RETRIES,
                    )
                    await asyncio.sleep(delay)
                    continue
                logger.error("[%s] Stream error: %s", self.name, err_desc)
                raise

    async def chat_completion(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Executes a non-streaming chat completion with retry on 429/5xx."""
        client = await self.get_http_client()
        headers = self.get_auth_headers()
        url = f"{self.base_url}/chat/completions"

        call_payload = dict(payload)
        call_payload["stream"] = False

        for attempt in range(_MAX_RETRIES + 1):
            resp = await client.post(
                url,
                json=call_payload,
                headers=headers,
                timeout=self.config.timeout,
            )
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < _MAX_RETRIES:
                delay = _compute_retry_delay(resp, attempt)
                logger.warning(
                    "[%s] HTTP %d (%s), retrying in %.1fs (attempt %d/%d)",
                    self.name,
                    resp.status_code,
                    resp.text[:120],
                    delay,
                    attempt + 1,
                    _MAX_RETRIES,
                )
                await asyncio.sleep(delay)
                continue
            logger.error("[%s] Error HTTP %d: %s", self.name, resp.status_code, resp.text[:300])
            resp.raise_for_status()

        raise RuntimeError(f"[{self.name}] Exhausted retries without response")

    async def discover_models(self) -> list[ExternalModelConfig]:
        """Queries /models to list available models."""
        client = await self.get_http_client()
        headers = self.get_auth_headers()
        url = f"{self.base_url}/models"

        try:
            resp = await client.get(url, headers=headers, timeout=15.0)
            if resp.status_code != 200:
                logger.warning("[%s] Failed to fetch /models (HTTP %d)", self.name, resp.status_code)
                return []

            data = resp.json()
            models_list = data.get("data", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
            discovered: list[ExternalModelConfig] = []

            for item in models_list:
                if not isinstance(item, dict):
                    continue
                m_id = item.get("id") or item.get("name")
                if not m_id:
                    continue

                # Estimate capabilities from name / metadata
                m_id_str = str(m_id)
                disp_name = item.get("name") or m_id_str
                context_length = int(item.get("context_length", 131072) or 131072)
                supports_thinking = any(
                    k in m_id_str.lower()
                    for k in ("r1", "reasoner", "thinking", "think", "deepseek-r1")
                )
                supports_tools = not any(k in m_id_str.lower() for k in ("base", "coder-instruct"))

                discovered.append(
                    ExternalModelConfig(
                        id=m_id_str,
                        display_name=f"{disp_name} ({self.name})",
                        context_window=context_length,
                        max_output_tokens=8192,
                        supports_tools=supports_tools,
                        supports_thinking=supports_thinking,
                        supports_vision="vision" in m_id_str.lower() or "vl" in m_id_str.lower(),
                        is_fallback=True,
                        enabled=True,
                    )
                )

            return discovered
        except Exception as e:
            logger.warning("[%s] Model discovery failed: %s", self.name, e)
            return []

"""Thin async client talking to agy-proxy's OpenAI-compatible API."""

from __future__ import annotations

import json
import os
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx


class ProxyClient:
    """Connects lite_ls to a running agy-proxy instance (zero Go binary required)."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 120.0,
        models_ttl: float = 30.0,
    ) -> None:
        raw = base_url or os.environ.get("LITE_LS_PROXY_URL", "http://127.0.0.1:8000")
        self.base_url = raw.rstrip("/")
        self.api_key = api_key or os.environ.get("LITE_LS_PROXY_KEY", "")
        self.timeout = timeout
        self.models_ttl = models_ttl
        self._client: httpx.AsyncClient | None = None
        self._models_cache: list[dict[str, Any]] | None = None
        self._models_cache_ts: float = 0.0
        self._quota_cache: dict[str, Any] | None = None
        self._quota_cache_ts: float = 0.0
        self._accounts_cache: list[dict[str, Any]] | None = None
        self._accounts_cache_ts: float = 0.0
        self._meta_ttl: float = 10.0

    @staticmethod
    def _format_http_error(resp: httpx.Response) -> RuntimeError:
        retry_after = resp.headers.get("retry-after", "").strip()
        detail = ""
        try:
            body = resp.json()
            if isinstance(body, dict):
                err = body.get("error")
                if isinstance(err, dict):
                    detail = str(err.get("message") or err.get("code") or "")
                elif err:
                    detail = str(err)
                elif body.get("detail"):
                    detail = str(body.get("detail"))
        except Exception:
            detail = (resp.text or "").strip()[:300]
        if resp.status_code == 429:
            suffix = f" (Retry-After: {retry_after}s)" if retry_after else ""
            msg = f"Rate limited by agy-proxy (HTTP 429){suffix}"
            if detail:
                msg += f": {detail}"
            return RuntimeError(msg)
        msg = f"agy-proxy HTTP {resp.status_code}"
        if detail:
            msg += f": {detail}"
        return RuntimeError(msg)

    async def get_quota_summary(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """Softly query agy-proxy for quota info; never fails hard if unavailable."""
        now = time.monotonic()
        if (
            not force_refresh
            and self._quota_cache is not None
            and (now - self._quota_cache_ts) < self._meta_ttl
        ):
            return dict(self._quota_cache)

        client = self._get_client()
        # agy-proxy exposes all pool accounts (OAuth, Web, API Keys) on /api/accounts.
        # Aggregate remaining quota across ALL enabled accounts instead of showing only Primary.
        try:
            resp = await client.get(
                f"{self.base_url}/api/accounts", headers=self._headers(), timeout=3.0
            )
            if resp.status_code == 200:
                payload = resp.json()
                items = (
                    payload.get("accounts")
                    if isinstance(payload, dict)
                    else (payload if isinstance(payload, list) else [])
                )
                if isinstance(items, list) and items:
                    enabled = [a for a in items if isinstance(a, dict) and a.get("enabled", True)]
                    pool = enabled or [a for a in items if isinstance(a, dict)]

                    oauth_count = sum(1 for a in pool if str(a.get("auth_method") or "").lower() in ("consumer", "oauth", "antigravity"))
                    api_count = sum(1 for a in pool if "api_key" in str(a.get("auth_method") or "").lower())
                    web_count = sum(1 for a in pool if "web" in str(a.get("auth_method") or "").lower())
                    other_count = max(0, len(pool) - oauth_count - api_count - web_count)

                    # Aggregate bucket averages across all enabled accounts that report each bucket.
                    group_order: list[str] = []
                    group_meta: dict[str, dict[str, Any]] = {}
                    for acc in pool:
                        qsum = acc.get("quota_summary")
                        if not isinstance(qsum, dict):
                            continue
                        for grp in qsum.get("groups") or []:
                            if not isinstance(grp, dict):
                                continue
                            gname = str(grp.get("displayName") or "").strip()
                            if not gname:
                                continue
                            if gname not in group_meta:
                                group_order.append(gname)
                                group_meta[gname] = {
                                    "description": str(grp.get("description") or ""),
                                    "bucketOrder": [],
                                    "buckets": {},
                                }
                            ginfo = group_meta[gname]
                            for b in grp.get("buckets") or []:
                                if not isinstance(b, dict):
                                    continue
                                bid = str(b.get("bucketId") or b.get("displayName") or "").strip()
                                if not bid:
                                    continue
                                if bid not in ginfo["buckets"]:
                                    ginfo["bucketOrder"].append(bid)
                                    ginfo["buckets"][bid] = {
                                        "bucketId": bid,
                                        "displayName": str(b.get("displayName") or bid),
                                        "window": str(b.get("window") or ""),
                                        "fractions": [],
                                        "activeCount": 0,
                                        "resetTimes": [],
                                    }
                                rec = ginfo["buckets"][bid]
                                frac = b.get("remainingFraction")
                                if isinstance(frac, (int, float)):
                                    fval = max(0.0, min(1.0, float(frac)))
                                    rec["fractions"].append(fval)
                                    if fval > 0.0:
                                        rec["activeCount"] += 1
                                rt = b.get("resetTime")
                                if isinstance(rt, str) and rt:
                                    rec["resetTimes"].append(rt)

                    groups: list[dict[str, Any]] = []
                    for gname in group_order:
                        ginfo = group_meta[gname]
                        out_buckets: list[dict[str, Any]] = []
                        for bid in ginfo["bucketOrder"]:
                            rec = ginfo["buckets"][bid]
                            fracs = rec["fractions"]
                            if not fracs:
                                continue
                            avg_frac = sum(fracs) / len(fracs)
                            b_entry: dict[str, Any] = {
                                "bucketId": rec["bucketId"],
                                "displayName": rec["displayName"],
                                "window": rec["window"],
                                "remainingFraction": round(avg_frac, 6),
                                "description": (
                                    f"Pooled across {len(fracs)} enabled OAuth account(s) "
                                    f"({rec['activeCount']} with remaining quota)."
                                ),
                            }
                            if rec["resetTimes"]:
                                b_entry["resetTime"] = min(rec["resetTimes"])
                            out_buckets.append(b_entry)
                        if out_buckets:
                            groups.append({
                                "displayName": gname,
                                "description": ginfo["description"],
                                "buckets": out_buckets,
                            })

                    # Show non-OAuth pool providers (API Keys / Web sessions / Gateways).
                    extra_parts: list[str] = []
                    if api_count:
                        extra_parts.append(f"{api_count} API Key(s)")
                    if web_count:
                        extra_parts.append(f"{web_count} Web")
                    if other_count:
                        extra_parts.append(f"{other_count} Other")
                    if extra_parts:
                        groups.append({
                            "displayName": "Extra Providers",
                            "description": "Additional active sources outside Antigravity OAuth quota.",
                            "buckets": [
                                {
                                    "bucketId": "pool-extra-providers",
                                    "displayName": " · ".join(extra_parts),
                                    "window": "pool",
                                    "description": (
                                        f"{len(pool)} total enabled source(s) "
                                        f"({oauth_count} OAuth, {', '.join(extra_parts)})."
                                    ),
                                }
                            ],
                        })

                    pool_label = f"{len(pool)} active ({oauth_count} OAuth"
                    if api_count:
                        pool_label += f" · {api_count} API"
                    if web_count:
                        pool_label += f" · {web_count} Web"
                    if other_count:
                        pool_label += f" · {other_count} Other"
                    pool_label += ")"

                    result: dict[str, Any] = {
                        "available": True,
                        "source": "/api/accounts (pool)",
                        "groups": groups,
                        "account": {
                            "email": pool_label,
                            "name": "agy-proxy Pool",
                            "tierName": f"Multi-Account Pool · {pool_label}",
                            "tierId": "agy-proxy-pool",
                            "tierBadge": "Pool",
                            "availableCredits": [],
                        },
                        "raw": {"poolSize": len(pool), "oauth": oauth_count, "api": api_count, "web": web_count},
                    }
                    self._quota_cache = result
                    self._quota_cache_ts = now
                    return dict(result)
        except Exception:
            pass

        for path in ("/v1/quota", "/api/quota", "/health"):
            try:
                resp = await client.get(
                    f"{self.base_url}{path}", headers=self._headers(), timeout=3.0
                )
                if resp.status_code != 200:
                    continue
                payload = resp.json()
                if not isinstance(payload, dict):
                    continue
                groups = payload.get("groups") if isinstance(payload.get("groups"), list) else []
                result: dict[str, Any] = {
                    "available": True,
                    "source": path,
                    "groups": groups,
                    "raw": payload,
                }
                self._quota_cache = result
                self._quota_cache_ts = now
                return dict(result)
            except Exception:
                continue

        fallback = {"available": False, "source": "", "groups": [], "note": "Quota endpoint unavailable"}
        self._quota_cache = fallback
        self._quota_cache_ts = now
        return dict(fallback)

    async def get_accounts_summary(self, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        """Softly query agy-proxy for active account summaries; never fails hard."""
        now = time.monotonic()
        if (
            not force_refresh
            and self._accounts_cache is not None
            and (now - self._accounts_cache_ts) < self._meta_ttl
        ):
            return list(self._accounts_cache)

        client = self._get_client()
        for path in ("/api/accounts", "/v1/accounts"):
            try:
                resp = await client.get(
                    f"{self.base_url}{path}", headers=self._headers(), timeout=3.0
                )
                if resp.status_code != 200:
                    continue
                payload = resp.json()
                items = (
                    payload
                    if isinstance(payload, list)
                    else (payload.get("accounts") if isinstance(payload, dict) else [])
                )
                if not isinstance(items, list):
                    continue
                cleaned: list[dict[str, Any]] = []
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    cleaned.append({
                        "email": str(it.get("email") or ""),
                        "name": str(it.get("name") or it.get("label") or ""),
                        "status": str(it.get("status") or ("active" if it.get("enabled", True) else "disabled")),
                        "available": True,
                    })
                self._accounts_cache = cleaned
                self._accounts_cache_ts = now
                return list(cleaned)
            except Exception:
                continue

        self._accounts_cache = []
        self._accounts_cache_ts = now
        return []

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def list_models(self, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if (
            not force_refresh
            and self._models_cache is not None
            and (now - self._models_cache_ts) < self.models_ttl
        ):
            return list(self._models_cache)

        url = f"{self.base_url}/v1/models"
        client = self._get_client()
        resp = await client.get(url, headers=self._headers(), timeout=15.0)
        if resp.status_code >= 400:
            raise self._format_http_error(resp)
        payload = resp.json()
        items = payload.get("data", []) if isinstance(payload, dict) else []
        models = [
            {
                "id": str(m.get("id", "")),
                "displayName": str(m.get("display_name") or m.get("id", "")),
                "ownedBy": str(m.get("owned_by", "agy-proxy")),
                "remainingQuota": m.get("remaining_quota"),
            }
            for m in items
            if isinstance(m, dict) and m.get("id")
        ]
        self._models_cache = models
        self._models_cache_ts = now
        return list(models)

    async def chat_completion(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        temperature: float | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/v1/chat/completions"
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
        }
        if temperature is not None:
            body["temperature"] = temperature

        client = self._get_client()
        resp = await client.post(url, headers=self._headers(), json=body)
        if resp.status_code >= 400:
            raise self._format_http_error(resp)
        return resp.json()

    async def stream_chat_completion(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        temperature: float | None = None,
    ) -> AsyncIterator[tuple[str, str]]:
        """Stream (content_delta, reasoning_delta) tuples from OpenAI-compatible SSE."""
        url = f"{self.base_url}/v1/chat/completions"
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": True,
        }
        if temperature is not None:
            body["temperature"] = temperature

        client = self._get_client()
        async with client.stream("POST", url, headers=self._headers(), json=body) as resp:
            if resp.status_code >= 400:
                await resp.aread()
                raise self._format_http_error(resp)
            async for line in resp.aiter_lines():
                line = line.strip()
                if not line or line.startswith(":") or not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if raw == "[DONE]":
                    break
                try:
                    chunk = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                if not choices or not isinstance(choices[0], dict):
                    continue
                delta = choices[0].get("delta") or {}
                if not isinstance(delta, dict):
                    continue
                content_delta = str(delta.get("content") or "")
                reasoning_delta = str(
                    delta.get("reasoning_content") or delta.get("reasoning") or ""
                )
                if content_delta or reasoning_delta:
                    yield (content_delta, reasoning_delta)

    async def chat_completion_with_tools(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str = "auto",
        temperature: float | None = None,
    ) -> dict[str, Any]:
        """Run one OpenAI-compatible turn with tool definitions."""
        url = f"{self.base_url}/v1/chat/completions"
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "tools": tools,
            "tool_choice": tool_choice,
            "stream": False,
        }
        if temperature is not None:
            body["temperature"] = temperature

        client = self._get_client()
        resp = await client.post(url, headers=self._headers(), json=body)
        if resp.status_code >= 400:
            raise self._format_http_error(resp)
        payload = resp.json()
        choices = payload.get("choices") or []
        msg = (choices[0].get("message") if choices and isinstance(choices[0], dict) else {}) or {}
        content = str(msg.get("content") or "")
        thinking = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
        raw_calls = msg.get("tool_calls") or []
        tool_calls: list[dict[str, Any]] = []
        for idx, tc in enumerate(raw_calls):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            tool_calls.append({
                "id": str(tc.get("id") or f"call_{idx}"),
                "type": "function",
                "function": {
                    "name": str(fn.get("name") or ""),
                    "arguments": str(fn.get("arguments") or "{}"),
                },
            })
        return {"content": content, "thinking": thinking, "tool_calls": tool_calls}

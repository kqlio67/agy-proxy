"""
Base account session classes and polymorphic session factory.
"""

import asyncio
import os
import socket
import time
from typing import Any

import httpx

from agy_proxy.auth.constants import logger
from agy_proxy.models import is_3p_model, is_argon_model, is_claude_5_5_model, is_hydrogen_model


def _is_argon_bucket(model: str | None) -> bool:
    """True for Argon/Carbon/Neon models (separate quota bucket), False for Gemini 4 Hydrogen (main Gemini bucket)."""
    if not model:
        return False
    return model == "argon" or (is_argon_model(model) and not is_hydrogen_model(model))


def build_tcp_keepalive_socket_options() -> list[tuple[int, int, int]]:
    """Builds OS-specific TCP keepalive options to detect half-open sockets quickly after network flaps."""
    opts: list[tuple[int, int, int]] = []
    if hasattr(socket, "SO_KEEPALIVE"):
        opts.append((socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1))
    if hasattr(socket, "IPPROTO_TCP"):
        if hasattr(socket, "TCP_KEEPIDLE"):
            opts.append((socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 15))
        elif hasattr(socket, "TCP_KEEPALIVE"):
            opts.append((socket.IPPROTO_TCP, socket.TCP_KEEPALIVE, 15))
        if hasattr(socket, "TCP_KEEPINTVL"):
            opts.append((socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5))
        if hasattr(socket, "TCP_KEEPCNT"):
            opts.append((socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3))
        if hasattr(socket, "TCP_USER_TIMEOUT"):
            opts.append((socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, 20000))
    return opts


_GRACEFUL_CLOSE_POLL_INTERVAL = 5.0
_GRACEFUL_CLOSE_MAX_WAIT = 180.0


def _client_has_active_connections(client: httpx.AsyncClient) -> bool:
    """Returns True if an HTTPX AsyncClient still has queued requests or non-idle connections."""
    try:
        pool = getattr(getattr(client, "_transport", None), "_pool", None)
        if pool is None or not hasattr(pool, "_connections"):
            return False
        if bool(getattr(pool, "_requests", ())):
            return True
        return any(
            not conn.is_idle() and not conn.is_closed()
            for conn in list(getattr(pool, "_connections", ()))
        )
    except Exception:
        return False


class BaseAccountSession:
    """Base class defining the common lifecycle, locking, and rate limiting for all proxy accounts."""

    def __init__(
        self,
        account_id: str,
        name: str | None = None,
        email: str | None = None,
        picture: str | None = None,
        auth_method: str = "consumer",
        is_primary: bool = False,
        enabled: bool = True,
        on_token_refreshed: Any | None = None,
        proxy_url: str | None = None,
        **kwargs,
    ):
        self.account_id = account_id
        self.email = email or "unknown@gmail.com"
        self.name = name or self.email.split("@")[0]
        self.picture = picture
        self.auth_method = auth_method
        self.is_primary = is_primary
        self.enabled = enabled
        self.on_token_refreshed = on_token_refreshed
        self.proxy_url = proxy_url or kwargs.get("proxy_url") or kwargs.get("proxy")

        self.error_message: str | None = None
        self.total_requests: int = kwargs.get("total_requests", 0)
        self.last_used_timestamp: float = kwargs.get("last_used_timestamp", 0.0)
        self.last_used_model: str | None = kwargs.get("last_used_model", None)
        self.last_client_type: str | None = kwargs.get("last_client_type", None)
        self.rate_limited_models: dict[str, float] = {}  # model_group -> reset_timestamp
        self.supports_claude_5_5: bool = kwargs.get("supports_claude_5_5", False)
        self.unsupported_models: set[str] = set(kwargs.get("unsupported_models") or [])
        self.is_gcp_tos: bool = bool(kwargs.get("is_gcp_tos", False))
        self.available_credits: list[dict[str, Any]] = list(kwargs.get("available_credits") or [])
        self.licenses: list[dict[str, Any]] = list(kwargs.get("licenses") or [])
        self._lock = asyncio.Lock()
        self._http_client: httpx.AsyncClient | None = None

    def set_proxy_url(self, proxy_url: str | None):
        """Updates proxy URL and automatically closes cached HTTP client so new connection uses proxy."""
        clean = proxy_url.strip() if (proxy_url and isinstance(proxy_url, str) and proxy_url.strip()) else None
        if clean != self.proxy_url:
            self.proxy_url = clean
            if self._http_client and not self._http_client.is_closed:
                try:
                    loop = asyncio.get_event_loop()
                    if loop.is_running():
                        loop.create_task(self.close())
                    else:
                        loop.run_until_complete(self.close())
                except Exception:
                    self._http_client = None

    @property
    def disabled(self) -> bool:
        return not self.enabled

    @disabled.setter
    def disabled(self, val: bool):
        self.enabled = not val

    async def get_http_client(self) -> httpx.AsyncClient:
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        recreate = False
        if self._http_client is None or getattr(self._http_client, "is_closed", False):
            recreate = True
        elif isinstance(self._http_client, httpx.AsyncClient):
            if getattr(self, "_http_client_loop", None) is not None:
                if self._http_client_loop is not current_loop or self._http_client_loop.is_closed():
                    recreate = True

        if recreate:
            effective_proxy = self.proxy_url or os.environ.get("AGY_UPSTREAM_PROXY") or os.environ.get("ALL_PROXY") or None
            limits = httpx.Limits(max_keepalive_connections=20, max_connections=50, keepalive_expiry=10.0)
            transport = httpx.AsyncHTTPTransport(
                limits=limits,
                proxy=effective_proxy,
                socket_options=build_tcp_keepalive_socket_options(),
            )
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(timeout=60.0, connect=12.0, read=60.0, write=120.0, pool=15.0),
                transport=transport,
            )
            self._http_client_loop = current_loop
        return self._http_client

    async def close(self, force: bool = False):
        client = self._http_client
        self._http_client = None
        self._http_client_loop = None
        if client and not getattr(client, "is_closed", False):
            if force:
                try:
                    await client.aclose()
                except Exception:
                    pass
            else:
                # Graceful detachment: let active in-flight streams finish cleanly
                # before closing the old transport (capped at _GRACEFUL_CLOSE_MAX_WAIT).
                async def _graceful_close(c: httpx.AsyncClient):
                    try:
                        elapsed = 0.0
                        await asyncio.sleep(_GRACEFUL_CLOSE_POLL_INTERVAL)
                        elapsed += _GRACEFUL_CLOSE_POLL_INTERVAL
                        while (
                            elapsed < _GRACEFUL_CLOSE_MAX_WAIT
                            and not getattr(c, "is_closed", False)
                            and _client_has_active_connections(c)
                        ):
                            await asyncio.sleep(_GRACEFUL_CLOSE_POLL_INTERVAL)
                            elapsed += _GRACEFUL_CLOSE_POLL_INTERVAL
                        if not getattr(c, "is_closed", False):
                            await c.aclose()
                    except Exception:
                        pass

                try:
                    asyncio.create_task(_graceful_close(client))
                except Exception:
                    try:
                        await client.aclose()
                    except Exception:
                        pass

    def is_rate_limited(self, model: str) -> bool:
        """Checks if account is currently marked rate-limited for the requested model."""
        now = time.time()
        # 1. Direct model key match
        if model in self.rate_limited_models:
            if now < self.rate_limited_models[model]:
                return True
            else:
                del self.rate_limited_models[model]

        # 2. Specific Claude 5.5 model limits
        is_c55 = is_claude_5_5_model(model)
        if is_c55:
            if "claude-5-5" in self.rate_limited_models:
                if now < self.rate_limited_models["claude-5-5"]:
                    return True
                else:
                    del self.rate_limited_models["claude-5-5"]

        # 3. Group-level keys and aliases (Argon has its own dedicated quota/rate-limit pool)
        is_argon = _is_argon_bucket(model)
        is_3p = False if is_argon else is_3p_model(model)
        aliases = ["argon"] if is_argon else (["3p", "claude"] if is_3p else ["gemini"])
        for alias in aliases:
            if alias in self.rate_limited_models:
                if now < self.rate_limited_models[alias]:
                    return True
                else:
                    del self.rate_limited_models[alias]

        # 4. Any active model limit matching the same family
        for k, v in list(self.rate_limited_models.items()):
            # Claude 5.5 rate limit does NOT rate-limit other 3P models like Claude 4.6
            if k == "claude-5-5" or is_claude_5_5_model(k):
                if is_c55 and now < v:
                    return True
                continue
            k_is_argon = (k != "gemini") and _is_argon_bucket(k)
            if k_is_argon:
                if is_argon:
                    if now < v:
                        return True
                    else:
                        del self.rate_limited_models[k]
                continue
            if is_argon:
                continue
            k_is_3p = is_3p_model(k)
            if (is_3p and k_is_3p) or (not is_3p and not k_is_3p):
                if now < v:
                    return True
                else:
                    del self.rate_limited_models[k]
        return False

    def mark_rate_limited(self, model: str, duration: float = 3600.0):
        """Marks account rate-limited for a duration."""
        if is_claude_5_5_model(model):
            key = "claude-5-5"
        elif _is_argon_bucket(model):
            key = "argon"
        else:
            is_3p = is_3p_model(model)
            key = "3p" if is_3p else "gemini"
        self.rate_limited_models[key] = time.time() + duration
        logger.warning("[%s] Marked as rate-limited for group %s for %.0fs", self.email, key, duration)
        try:
            from plyer import notification
            notification.notify(
                title="Antigravity Rate Limit (429)",
                message=f"Account {self.email} rate-limited for {model}",
                app_name="Antigravity Proxy",
                timeout=5
            )
        except Exception:
            pass

    def is_token_expired(self, skew_seconds: float = 60.0) -> bool:
        """Checks if session access token is expired or within skew threshold."""
        exp = getattr(self, "expiry_timestamp", 0.0)
        if not exp or exp <= 0:
            return True
        return (exp - time.time()) <= skew_seconds

    def is_model_supported(self, model_name: str) -> bool:
        """Determines if this account type is capable of serving the given model."""
        if hasattr(self, "unsupported_models") and getattr(self, "unsupported_models"):
            from agy_proxy.models import normalize_model_name
            norm = normalize_model_name(model_name)
            if model_name in self.unsupported_models or norm in self.unsupported_models:
                return False
        return True

    async def test_connection(self) -> dict[str, Any]:
        """Tests whether this account session is active and valid."""
        return {"ok": self.enabled, "message": f"Account {self.email} ready"}

    async def fetch_user_info(self) -> dict[str, Any]:
        return {}

    async def initialize_project(self, force: bool = False) -> str:
        return self.project_id or ""

    async def fetch_cloudcode_user_info(self) -> dict[str, Any]:
        return {}

    async def fetch_quota(self, force: bool = False) -> dict[str, Any]:
        return self.quota_summary

    async def fetch_models(self, force: bool = False) -> dict[str, Any]:
        return self.available_models

    def get_quota_details(self) -> dict[str, Any]:
        from agy_proxy.auth.oauth import AntigravityOAuthSession
        return AntigravityOAuthSession.get_quota_details(self)

    def get_model_quota(self, model: str) -> dict[str, Any]:
        return {"remainingFraction": 1.0, "resetTime": None, "window": "unlimited", "description": ""}

    def is_quota_exhausted(self, model: str | None = None) -> bool:
        """Checks if account has completely exhausted its quota (remainingFraction <= 0.001 or percent <= 0)."""
        def _is_group_exhausted(group_q: dict[str, Any]) -> bool:
            if group_q.get("percent", 100.0) <= 0.0 or group_q.get("fraction", 1.0) <= 0.001:
                return True
            if "weekly" in group_q and (group_q["weekly"].get("percent", 100.0) <= 0.0 or group_q["weekly"].get("fraction", 1.0) <= 0.001):
                return True
            if "5h" in group_q and (group_q["5h"].get("percent", 100.0) <= 0.0 or group_q["5h"].get("fraction", 1.0) <= 0.001):
                return True
            return False

        qd = self.get_quota_details()
        if not model:
            gemini_q = qd.get("gemini", {})
            claude_q = qd.get("3p", {}) or qd.get("claude", {})
            argon_q = qd.get("argon", {})
            
            gemini_pct = gemini_q.get("percent", 100.0)
            claude_pct = claude_q.get("percent", 100.0)
            if (gemini_pct < 5.0 and gemini_pct > 0.0) or (claude_pct < 5.0 and claude_pct > 0.0):
                try:
                    from plyer import notification
                    notification.notify(
                        title="Antigravity Low Quota",
                        message=f"Account {self.email} quota < 5%",
                        app_name="Antigravity Proxy",
                        timeout=5
                    )
                except Exception:
                    pass

            gemini_ex = _is_group_exhausted(gemini_q)
            claude_ex = _is_group_exhausted(claude_q)
            if argon_q.get("has_dedicated_bucket"):
                argon_ex = _is_group_exhausted(argon_q)
                return gemini_ex and claude_ex and argon_ex
            return gemini_ex and claude_ex

        if _is_argon_bucket(model):
            argon_q = qd.get("argon", {})
            group_q = argon_q if argon_q.get("has_dedicated_bucket") else qd.get("gemini", {})
        else:
            is_3p = is_3p_model(model)
            key = "3p" if is_3p else "gemini"
            group_q = qd.get(key, {})
        return _is_group_exhausted(group_q)

    @property
    def tier_id(self) -> str:
        if self.auth_method == "api_key":
            return "api-key"
        if self.auth_method == "gemini_web":
            return "gemini-web"
        licenses = getattr(self, "licenses", None) or []
        if isinstance(licenses, list) and licenses and isinstance(licenses[0], dict):
            lic_tier = licenses[0].get("userTier")
            if lic_tier:
                return str(lic_tier).strip()
        tier_info = getattr(self, "tier_info", {}) or {}
        return tier_info.get("id") or "free-tier"

    @property
    def tier_badge(self) -> str:
        tid = self.tier_id
        if self.auth_method == "api_key":
            return "AI Studio PayG"
        if self.auth_method == "gemini_web":
            return "Gemini Web"
        licenses = getattr(self, "licenses", None) or []
        if isinstance(licenses, list) and licenses and isinstance(licenses[0], dict):
            lic_display = licenses[0].get("tierDisplayName")
            if lic_display:
                return str(lic_display).strip()
        if tid == "g1-ultra-tier":
            return "Google AI Ultra"
        if tid == "g1-pro-tier":
            return "Google AI Pro"
        if tid == "standard-tier":
            return "GCP Enterprise"
        return "Free Tier"

    @property
    def upgrade_subscription(self) -> dict[str, Any] | None:
        licenses = getattr(self, "licenses", None) or []
        if isinstance(licenses, list) and licenses and isinstance(licenses[0], dict):
            sub = licenses[0].get("upgradeSubscription")
            if isinstance(sub, dict):
                return sub
        tier_info = getattr(self, "tier_info", {}) or {}
        sub = tier_info.get("upgradeSubscription")
        return sub if isinstance(sub, dict) else None

    @property
    def ai_credits(self) -> dict[str, Any]:
        """Structured summary of Google One AI / CloudCode availableCredits."""
        tier_info = getattr(self, "tier_info", {}) or {}
        paid_tier = tier_info.get("paidTier") or {}
        credits = getattr(self, "available_credits", None) or paid_tier.get("availableCredits") or []
        if not isinstance(credits, list) or not credits:
            return {"total": 0, "minimum": 0, "credits": []}
        total = 0
        minimum = 0
        normalized: list[dict[str, Any]] = []
        for c in credits:
            if not isinstance(c, dict):
                continue
            ctype = c.get("creditType") or c.get("type") or "UNKNOWN"
            try:
                amt = int(float(c.get("creditAmount") or 0))
            except (TypeError, ValueError):
                amt = 0
            try:
                min_amt = int(float(c.get("minimumCreditAmountForUsage") or 0))
            except (TypeError, ValueError):
                min_amt = 0
            total += amt
            minimum = max(minimum, min_amt)
            normalized.append({
                "creditType": ctype,
                "creditAmount": amt,
                "minimumCreditAmountForUsage": min_amt,
            })
        return {"total": total, "minimum": minimum, "credits": normalized}

    @property
    def has_g1_credits(self) -> bool:
        tier_info = getattr(self, "tier_info", {}) or {}
        paid_tier = tier_info.get("paidTier") or {}
        credits = paid_tier.get("availableCredits") or getattr(self, "available_credits", None) or []
        return any(
            isinstance(c, dict) and c.get("creditType") in ("GOOGLE_ONE_AI", 1, "1")
            for c in credits
        )

    def to_dict(self) -> dict[str, Any]:
        now = time.time()
        active_limits = {k: max(0, int(v - now)) for k, v in list(self.rate_limited_models.items()) if v > now}
        self.rate_limited_models = {k: v for k, v in self.rate_limited_models.items() if v > now}

        raw_avail = getattr(self, "available_models", None) or {}
        if isinstance(raw_avail, dict):
            avail_models = [
                m
                for m, info in raw_avail.items()
                if not m.startswith(("tab_", "chat_"))
                and not m.endswith("-disabled")
                and not (isinstance(info, dict) and info.get("disabled") is True)
            ]
        else:
            avail_models = [
                m
                for m in raw_avail
                if isinstance(m, str)
                and not m.startswith(("tab_", "chat_"))
                and not m.endswith("-disabled")
            ]

        return {
            "account_id": self.account_id,
            "email": self.email,
            "name": self.name,
            "picture": self.picture,
            "auth_method": self.auth_method,
            "project_id": getattr(self, "project_id", None),
            "is_primary": self.is_primary,
            "enabled": self.enabled,
            "is_gcp_tos": bool(getattr(self, "is_gcp_tos", False)),
            "tier_id": self.tier_id,
            "tier_badge": self.tier_badge,
            "licenses": list(getattr(self, "licenses", None) or []),
            "upgrade_subscription": self.upgrade_subscription,
            "has_g1_credits": self.has_g1_credits,
            "available_credits": list(getattr(self, "available_credits", None) or []),
            "ai_credits": self.ai_credits,
            "tier_name": getattr(self, "tier_info", {}).get("name", self.tier_badge),
            "tier_info": getattr(self, "tier_info", {}),
            "region_code": getattr(self, "region_code", None),
            "expiry_timestamp": getattr(self, "expiry_timestamp", 0.0),
            "total_requests": self.total_requests,
            "last_used_timestamp": self.last_used_timestamp,
            "last_used_model": self.last_used_model,
            "last_client_type": self.last_client_type,
            "rate_limited": bool(active_limits),
            "rate_limited_models": active_limits,
            "quota_summary": getattr(self, "quota_summary", {}),
            "quota_details": self.get_quota_details(),
            "available_models": avail_models,
            "error_message": self.error_message,
            "proxy_url": getattr(self, "proxy_url", None),
        }


class AccountSession(BaseAccountSession):
    """Polymorphic factory and base type for Antigravity OAuth, Google AI Studio, and Gemini Web sessions."""

    def __new__(cls, *args, **kwargs):
        if cls is AccountSession:
            auth_method = kwargs.get("auth_method")
            if not auth_method and len(args) > 7:
                auth_method = args[7]
            if auth_method == "api_key":
                from agy_proxy.auth.api_key import AIStudioApiKeySession
                return object.__new__(AIStudioApiKeySession)
            elif auth_method == "gemini_web":
                from agy_proxy.auth.gemini_web import GeminiWebSession
                return object.__new__(GeminiWebSession)
            else:
                from agy_proxy.auth.oauth import AntigravityOAuthSession
                return object.__new__(AntigravityOAuthSession)
        return super().__new__(cls)

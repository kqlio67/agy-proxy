"""
Google CloudCode / Antigravity OAuth2 session management.
Handles token refreshing, project discovery, quota tracking, and gcloud integration.
"""

import asyncio
import inspect
import time
from typing import Any


from agy_proxy.auth.base import AccountSession
from agy_proxy.auth.constants import (
    AICODE_BASE_URL,
    CLOUDCODE_BASE_URL,
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    GCP_TOS_CLIENT_ID,
    GCP_TOS_CLIENT_SECRET,
    OAUTH_TOKEN_URL,
    USER_AGENT,
    USERINFO_URL,
    get_cloudcode_base_url,
    logger,
)
from agy_proxy.auth.token_utils import _decode_jwt_payload
from agy_proxy.models import is_3p_model


class _PermanentRefreshError(RuntimeError):
    """Refresh failure that retrying cannot fix (bad/absent refresh_token, 4xx)."""


class AntigravityOAuthSession(AccountSession):
    """Manages Google CloudCode / Antigravity OAuth2 sessions, tokens, projects, and quotas."""

    def __init__(
        self,
        account_id: str,
        refresh_token: str = "",
        access_token: str | None = None,
        expiry_timestamp: float = 0.0,
        email: str | None = None,
        name: str | None = None,
        picture: str | None = None,
        auth_method: str = "consumer",
        project_id: str | None = None,
        region_code: str | None = None,
        client_id: str = DEFAULT_CLIENT_ID,
        client_secret: str = DEFAULT_CLIENT_SECRET,
        is_primary: bool = False,
        enabled: bool = True,
        on_token_refreshed: Any | None = None,
        is_gcp_tos: bool = False,
        **kwargs,
    ):
        resolved_gcp_tos = bool(is_gcp_tos or kwargs.pop("is_gcp_tos", False) or client_id == GCP_TOS_CLIENT_ID)
        if resolved_gcp_tos and client_id == DEFAULT_CLIENT_ID:
            client_id = GCP_TOS_CLIENT_ID
            if client_secret == DEFAULT_CLIENT_SECRET:
                client_secret = GCP_TOS_CLIENT_SECRET
        elif client_id == GCP_TOS_CLIENT_ID and client_secret == DEFAULT_CLIENT_SECRET:
            client_secret = GCP_TOS_CLIENT_SECRET

        super().__init__(
            account_id=account_id,
            name=name,
            email=email,
            picture=picture,
            auth_method=auth_method or "consumer",
            is_primary=is_primary,
            enabled=enabled,
            on_token_refreshed=on_token_refreshed,
            is_gcp_tos=resolved_gcp_tos,
            **kwargs,
        )
        self.refresh_token = refresh_token
        self.access_token = access_token
        self.expiry_timestamp = expiry_timestamp
        self.project_id = project_id
        self.region_code = region_code
        self.client_id = client_id
        self.client_secret = client_secret
        self.id_token = kwargs.get("id_token")
        self.tier_info: dict[str, Any] = kwargs.get("tier_info") or {}
        self.licenses: list[dict[str, Any]] = list(kwargs.get("licenses") or [])
        self.gcp_managed: bool = bool(kwargs.get("gcp_managed", False))
        if not self.available_credits and isinstance(self.tier_info.get("paidTier"), dict):
            paid_credits = self.tier_info["paidTier"].get("availableCredits")
            if isinstance(paid_credits, list):
                self.available_credits = list(paid_credits)

        models_init = kwargs.get("available_models")
        if isinstance(models_init, list):
            self.available_models: dict[str, Any] = {m: {} for m in models_init}
        elif isinstance(models_init, dict):
            self.available_models: dict[str, Any] = dict(models_init)
        else:
            self.available_models: dict[str, Any] = {}
        self.quota_summary: dict[str, Any] = kwargs.get("quota_summary") or {}
        self.quota_details: dict[str, Any] | None = kwargs.get("quota_details")
        self._last_licenses_fetch_ts: float = 0.0
        self._last_quota_fetch_ts: float = 0.0
        self._last_models_fetch_ts: float = 0.0

    @property
    def api_key(self) -> str | None:
        return None

    @api_key.setter
    def api_key(self, val: str):
        pass

    async def refresh_access_token(self, force: bool = False) -> str:
        """Refreshes the OAuth access token for this account."""
        async with self._lock:
            now = time.time()
            if not force and self.access_token and (self.expiry_timestamp - now > 60):
                return self.access_token

            client = await self.get_http_client()
            logger.debug("[%s] Refreshing OAuth access token...", self.email)
            data = {
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": self.refresh_token,
                "grant_type": "refresh_token",
            }

            last_exc = None
            for retry in range(3):
                try:
                    if not self.refresh_token:
                        raise _PermanentRefreshError(
                            f"[{self.email or self.account_id}] No refresh_token stored for this account "
                            "(credential store entry missing); re-add the account instead of retrying."
                        )
                    resp = await client.post(OAUTH_TOKEN_URL, data=data, timeout=30.0)
                    if resp.status_code == 401 and "unauthorized_client" in (resp.text or "").lower():
                        alt_is_gcp = self.client_id != GCP_TOS_CLIENT_ID
                        alt_cid = GCP_TOS_CLIENT_ID if alt_is_gcp else DEFAULT_CLIENT_ID
                        alt_csec = GCP_TOS_CLIENT_SECRET if alt_is_gcp else DEFAULT_CLIENT_SECRET
                        alt_data = {
                            **data,
                            "client_id": alt_cid,
                            "client_secret": alt_csec,
                        }
                        logger.warning(
                            "[%s] OAuth client_id mismatch (unauthorized_client); retrying refresh with %s client...",
                            self.email,
                            "GCP ToS" if alt_is_gcp else "default consumer",
                        )
                        alt_resp = await client.post(OAUTH_TOKEN_URL, data=alt_data, timeout=30.0)
                        if alt_resp.status_code == 200:
                            resp = alt_resp
                            self.client_id = alt_cid
                            self.client_secret = alt_csec
                            self.is_gcp_tos = alt_is_gcp
                            logger.info(
                                "[%s] Recovered OAuth refresh using %s client_id (is_gcp_tos=%s).",
                                self.email,
                                "GCP ToS" if alt_is_gcp else "default consumer",
                                alt_is_gcp,
                            )
                    if resp.status_code != 200:
                        logger.error("[%s] Token refresh failed [%d]: %s", self.email, resp.status_code, resp.text)
                        exc = RuntimeError(f"Token refresh failed ({resp.status_code}): {resp.text}")
                        if 400 <= resp.status_code < 500 and resp.status_code != 429:
                            raise _PermanentRefreshError(str(exc)) from exc
                        raise exc

                    tok_data = resp.json()
                    self.access_token = tok_data["access_token"]
                    expires_in = tok_data.get("expires_in", 3600)
                    self.expiry_timestamp = time.time() + float(expires_in)
                    if tok_data.get("id_token"):
                        self.id_token = tok_data["id_token"]
                        claims = _decode_jwt_payload(self.id_token)
                        if not self.email or self.email == "unknown@gmail.com":
                            self.email = claims.get("email") or self.email
                        if not self.name:
                            self.name = claims.get("name") or self.name
                        if not self.picture:
                            self.picture = claims.get("picture") or self.picture

                    logger.info(
                        "[%s] Successfully refreshed access token (expires in %ds)",
                        self.email,
                        expires_in,
                    )

                    if self.on_token_refreshed:
                        try:
                            if inspect.iscoroutinefunction(self.on_token_refreshed):
                                await self.on_token_refreshed()
                            else:
                                self.on_token_refreshed()
                        except Exception as cb_err:
                            logger.error("[%s] on_token_refreshed callback error: %s", self.email, cb_err)

                    return self.access_token
                except _PermanentRefreshError:
                    raise
                except Exception as e:
                    last_exc = e
                    if retry < 2:
                        logger.warning("[%s] Refresh attempt %d failed (%s); retrying in 1s...", self.email, retry + 1, e)
                        await asyncio.sleep(1.0)

            raise last_exc

    async def get_valid_token(self) -> str:
        now = time.time()
        if not self.access_token or (self.expiry_timestamp - now <= 300):
            return await self.refresh_access_token()
        return self.access_token

    async def get_auth_headers(self) -> dict[str, str]:
        token = await self.get_valid_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }
        if (getattr(self, "auth_method", "consumer") or "consumer") == "consumer":
            headers["X-Aicode-Account-Track"] = "consumer"
        return headers

    async def fetch_user_info(self) -> dict[str, Any]:
        """Fetches Google user info (email, name, picture)."""
        headers = await self.get_auth_headers()
        client = await self.get_http_client()
        try:
            resp = await client.get(USERINFO_URL, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                self.email = data.get("email", self.email)
                self.name = data.get("name", self.name)
                self.picture = data.get("picture", self.picture)
                return data
        except Exception as e:
            logger.debug("[%s] Error fetching user info: %s", self.email, e)
        return {}

    @property
    def cloudcode_base_url(self) -> str:
        """Returns the CloudCode base URL appropriate for consumer or GCP ToS accounts."""
        if CLOUDCODE_BASE_URL != "https://daily-cloudcode-pa.googleapis.com":
            return CLOUDCODE_BASE_URL
        if getattr(self, "is_gcp_tos", False):
            proj = (getattr(self, "project_id", None) or "").strip()
            tier = getattr(self, "tier_info", None) or {}
            paid = tier.get("paidTier") if isinstance(tier, dict) else None
            explicit_gcp_tos = bool(
                (isinstance(tier, dict) and tier.get("usesGcpTos"))
                or (isinstance(paid, dict) and paid.get("usesGcpTos"))
                or getattr(self, "gcp_managed", False)
            )
            if proj == "aicode-consumers" and not explicit_gcp_tos:
                return get_cloudcode_base_url(False)
            return get_cloudcode_base_url(True)
        return get_cloudcode_base_url(False)

    async def initialize_project(self, force: bool = False) -> str:
        """Discovers active CloudCode project ID and tier for this account."""
        if self.project_id and not force:
            return self.project_id

        headers = await self.get_auth_headers()
        client = await self.get_http_client()
        base_url = self.cloudcode_base_url

        try:
            resp = await client.post(
                f"{base_url}/v1internal:loadCodeAssist",
                headers=headers,
                json={"metadata": {"ideType": "ANTIGRAVITY"}},
            )
            if resp.status_code == 200:
                data = resp.json()
                self.tier_info = data.get("currentTier", {}) if isinstance(data.get("currentTier"), dict) else {}
                paid_tier = data.get("paidTier")
                if isinstance(paid_tier, dict):
                    self.tier_info["paidTier"] = paid_tier
                    credits = paid_tier.get("availableCredits")
                    if isinstance(credits, list):
                        self.available_credits = list(credits)
                self.gcp_managed = bool(data.get("gcpManaged"))
                uses_gcp_tos = bool(
                    data.get("isGcpTos")
                    or self.gcp_managed
                    or self.tier_info.get("usesGcpTos")
                    or (isinstance(paid_tier, dict) and paid_tier.get("usesGcpTos"))
                )
                if uses_gcp_tos:
                    self.is_gcp_tos = True
                self.project_id = data.get("cloudaicompanionProject") or "aicode-consumers"
                logger.info("[%s] Discovered project: %s (Tier: %s / %s)", self.email, self.project_id, self.tier_id, self.tier_badge)
                # Automatically ensure account is onboarded to grant backend serviceUsage permissions
                await self.onboard_user(tier_id=self.tier_info.get("id", "free-tier"))
                # Also discover active subscription licenses and tier from v1alpha:fetchLicenses
                try:
                    await self.fetch_licenses()
                except Exception:
                    pass
            else:
                logger.warning("[%s] loadCodeAssist returned %d", self.email, resp.status_code)
                if not self.project_id:
                    self.project_id = "aicode-consumers"
        except Exception as e:
            logger.error("[%s] Error initializing project: %s", self.email, e)
            if not self.project_id:
                self.project_id = "aicode-consumers"

        return self.project_id

    @staticmethod
    def _extract_validation_url(body_or_text: Any) -> str | None:
        """Extracts Google's account verification URL from a VALIDATION_REQUIRED 403 response."""
        data = body_or_text
        if isinstance(body_or_text, str):
            import json
            try:
                data = json.loads(body_or_text)
            except Exception:
                return None
        if not isinstance(data, dict):
            return None
        details = data.get("error", {}).get("details", [])
        if not isinstance(details, list):
            return None
        for detail in details:
            if not isinstance(detail, dict):
                continue
            meta = detail.get("metadata")
            if isinstance(meta, dict):
                url = meta.get("validation_url")
                if isinstance(url, str) and url.startswith("http"):
                    return url
        return None

    async def onboard_user(self, tier_id: str = "free-tier") -> bool:
        """
        Enrolls/onboards account into Gemini Code Assist (aicode-consumers project).
        Required to grant roles/serviceusage.serviceUsageConsumer on Google's backend.
        """
        headers = await self.get_auth_headers()
        client = await self.get_http_client()
        base_url = self.cloudcode_base_url
        try:
            resp = await client.post(
                f"{base_url}/v1internal:onboardUser",
                headers=headers,
                json={"tierId": tier_id, "metadata": {"ideType": "ANTIGRAVITY"}},
            )
            if resp.status_code in (200, 409):
                logger.info("[%s] Successfully onboarded to %s in %s (status %d)", self.email, tier_id, self.project_id, resp.status_code)
                return True
            val_url = self._extract_validation_url(resp.text)
            if val_url:
                logger.warning("[%s] onboardUser returned %d (verification required). Verify account here: %s", self.email, resp.status_code, val_url)
            else:
                logger.warning("[%s] onboardUser returned %d: %s", self.email, resp.status_code, resp.text[:200])
        except Exception as e:
            logger.debug("[%s] onboardUser failed: %s", self.email, e)
        return False

    async def fetch_cloudcode_user_info(self) -> dict[str, Any]:
        """Fetches CloudCode user settings and detected geographic regionCode."""
        project = await self.initialize_project()
        headers = await self.get_auth_headers()
        client = await self.get_http_client()
        base_url = self.cloudcode_base_url
        try:
            resp = await client.post(
                f"{base_url}/v1internal:fetchUserInfo",
                headers=headers,
                json={"project": project},
            )
            if resp.status_code == 200:
                data = resp.json()
                reg = data.get("regionCode")
                if reg:
                    self.region_code = str(reg).upper()
                    logger.debug("[%s] Detected CloudCode region: %s", self.email, self.region_code)
                return data
        except Exception as e:
            logger.debug("[%s] Error fetching CloudCode user info: %s", self.email, e)
        return {}

    async def fetch_admin_controls(self) -> dict[str, Any]:
        """Fetches Enterprise/Workspace CloudCode admin controls (IDE v2.6)."""
        project = await self.initialize_project()
        headers = await self.get_auth_headers()
        client = await self.get_http_client()
        base_url = self.cloudcode_base_url
        try:
            resp = await client.post(
                f"{base_url}/v1internal:fetchAdminControls",
                headers=headers,
                json={"project": project},
            )
            if resp.status_code == 200:
                return resp.json()
        except Exception as e:
            logger.debug("[%s] fetchAdminControls error: %s", self.email, e)
        return {}

    async def fetch_licenses(self, force: bool = False) -> list[dict[str, Any]]:
        """Fetches user subscription licenses and tier details from aicode.googleapis.com with 24h cache."""
        now = time.time()
        if not force and getattr(self, "licenses", None) and (now - getattr(self, "_last_licenses_fetch_ts", 0.0) < 86400.0):
            return self.licenses

        headers = await self.get_auth_headers()
        client = await self.get_http_client()
        url = f"{AICODE_BASE_URL}/v1alpha:fetchLicenses"
        try:
            resp = await client.get(url, headers=headers, timeout=10.0)
            if resp.status_code == 200:
                self._last_licenses_fetch_ts = now
                data = resp.json()
                if isinstance(data, dict):
                    licenses = data.get("licenses", [])
                    if isinstance(licenses, list):
                        self.licenses = licenses
                        if licenses and isinstance(licenses[0], dict):
                            lic = licenses[0]
                            tier_id = lic.get("userTier")
                            tier_name = lic.get("tierDisplayName")
                            if not hasattr(self, "tier_info") or not isinstance(self.tier_info, dict):
                                self.tier_info = {}
                            if tier_id:
                                self.tier_info["id"] = tier_id
                            if tier_name:
                                self.tier_info["name"] = tier_name
                            upgrade_sub = lic.get("upgradeSubscription")
                            if upgrade_sub and isinstance(upgrade_sub, dict):
                                self.tier_info["upgradeSubscription"] = upgrade_sub
                        return self.licenses
            else:
                logger.debug("[%s] fetchLicenses returned status %d", self.email, resp.status_code)
        except Exception as e:
            logger.debug("[%s] fetchLicenses error: %s", self.email, e)
        return getattr(self, "licenses", [])

    async def fetch_quota(self, force: bool = False) -> dict[str, Any]:
        """Fetches live quota summary and bucket remaining fractions with 300s cache."""
        now = time.time()
        if not force and self.quota_summary and (now - getattr(self, "_last_quota_fetch_ts", 0.0) < 300.0):
            return self.quota_summary

        project = await self.initialize_project()
        headers = await self.get_auth_headers()
        client = await self.get_http_client()
        base_url = self.cloudcode_base_url
        try:
            resp = await client.post(
                f"{base_url}/v1internal:retrieveUserQuotaSummary",
                headers=headers,
                json={"project": project},
            )
            if resp.status_code == 200:
                self._last_quota_fetch_ts = now
                self.quota_summary = resp.json()
                return self.quota_summary
            elif resp.status_code == 403:
                try:
                    body = resp.json()
                except Exception:
                    body = {}
                err_msg = body.get("error", {}).get("message", "")
                reason = ""
                for detail in body.get("error", {}).get("details", []):
                    if isinstance(detail, dict) and detail.get("reason"):
                        reason = detail.get("reason")
                if reason == "TOS_VIOLATION" or "Terms of Service" in err_msg:
                    logger.error("[%s] Account has been suspended by Google for TOS violation. Auto-disabling in pool.", self.email)
                    self.enabled = False
                    self.disabled_reason = "TOS_VIOLATION: Service disabled by Google"
                    self.quota_summary = {"error": "TOS_VIOLATION"}
                    return self.quota_summary
                val_url = self._extract_validation_url(body)
                if val_url:
                    logger.warning("[%s] Account verification required (403). Verify account here: %s", self.email, val_url)
        except Exception as e:
            logger.debug("[%s] retrieveUserQuotaSummary error: %s", self.email, e)
        return self.quota_summary

    async def fetch_models(self, force: bool = False) -> dict[str, Any]:
        """Fetches available model catalog and quota fractions from CloudCode with 1h cache."""
        now = time.time()
        if not force and self.available_models and (now - getattr(self, "_last_models_fetch_ts", 0.0) < 3600.0):
            return self.available_models

        project = await self.initialize_project()
        headers = await self.get_auth_headers()
        client = await self.get_http_client()
        base_url = self.cloudcode_base_url
        try:
            resp = await client.post(
                f"{base_url}/v1internal:fetchAvailableModels",
                headers=headers,
                json={"project": project},
            )
            if resp.status_code == 200:
                self._last_models_fetch_ts = now
                self.available_models = resp.json().get("models", {})
                if self.on_token_refreshed:
                    try:
                        import inspect
                        if inspect.iscoroutinefunction(self.on_token_refreshed):
                            await self.on_token_refreshed()
                        else:
                            self.on_token_refreshed()
                    except Exception as cb_err:
                        logger.debug("[%s] on_token_refreshed callback error in fetch_models: %s", self.email, cb_err)
                return self.available_models
        except Exception as e:
            logger.debug("[%s] fetchAvailableModels error: %s", self.email, e)
        return self.available_models

    def is_model_supported(self, model_name: str) -> bool:
        """
        Determines if this account supports the given model.
        Antigravity OAuth accounts support Gemini, Claude 4.6, or Claude 5.5.
        NOTE: Accounts that support Claude 5.5 have been migrated by Google and NO LONGER
        support Claude 4.6 ("Claude Sonnet 4.6 is no longer available. Please switch to Claude Sonnet 5.5.").
        Conversely, accounts that have not been migrated support Claude 4.6 and do not support Claude 5.5.
        """
        from agy_proxy.models import (
            normalize_model_name,
            is_claude_5_5_model,
            is_claude_4_6_model,
            is_argon_model,
            is_hydrogen_model,
            is_neon_model,
            is_carbon_model,
            is_helium_model,
            is_deepagent_model,
            is_gemini_web_model,
            is_aistudio_model,
            resolve_cloudcode_argon_model,
        )
        norm = normalize_model_name(model_name)

        # -1. Strict isolation: AI Studio API Key models (aistudio/*) and Gemini Web browser models
        # are EXCLUSIVELY served by their own pools. CloudCode OAuth accounts reject both.
        if is_aistudio_model(model_name) or is_aistudio_model(norm):
            return False
        if is_gemini_web_model(model_name) or is_gemini_web_model(norm):
            return False

        # 0. DeepAgent swarm preset routes through gemini-4-hydrogen-high
        if is_deepagent_model(norm):
            return self.is_model_supported("gemini-4-hydrogen-high")

        # 1. Any model explicitly marked unsupported on this account
        unsupported = getattr(self, "unsupported_models", None)
        if unsupported and (model_name in unsupported or norm in unsupported):
            return False

        # 2. Determine if this account supports Claude 5.5 / 3P
        avail = getattr(self, "available_models", None) or {}
        enabled_avail_keys = {
            m
            for m, info in avail.items()
            if not str(m).endswith("-disabled") and not (isinstance(info, dict) and bool(info.get("disabled", False)))
        }
        has_enabled_5_5_in_avail = any(is_claude_5_5_model(m) for m in enabled_avail_keys)
        has_enabled_3p_in_avail = any(is_3p_model(m) for m in enabled_avail_keys)
        claude_explicitly_disabled = bool(avail) and not has_enabled_3p_in_avail
        flag_5_5 = bool(getattr(self, "supports_claude_5_5", False)) and not claude_explicitly_disabled
        has_5_5 = flag_5_5 or has_enabled_5_5_in_avail
        qs = getattr(self, "quota_summary", None)
        qs_groups = qs.get("groups", []) if isinstance(qs, dict) else []
        qs_has_3p = any(
            any(sub in (g.get("displayName") or "").lower() for sub in ("claude", "gpt", "3p", "anthropic", "sonnet", "opus"))
            for g in qs_groups
        )
        has_known_tier = bool(getattr(self, "tier_info", None) or getattr(self, "licenses", None))
        is_starter_tier = has_known_tier and (
            self.tier_id in ("free-tier", "g1-plus-tier")
            or self.tier_badge in ("Free Tier", "Antigravity Starter Quota")
        )

        # 3. If model is a Claude 5.5 variant
        if is_claude_5_5_model(norm):
            if flag_5_5:
                return True
            if avail:
                return norm in enabled_avail_keys or has_enabled_5_5_in_avail
            if is_starter_tier:
                return False
            if qs_groups and not qs_has_3p:
                return False
            # For unconfirmed accounts with no catalog fetched yet: allow trying unless marked unsupported
            return True

        # 4. If model is a Claude 4.6 variant
        if is_claude_4_6_model(norm):
            if avail:
                if norm in enabled_avail_keys or any(is_claude_4_6_model(m) for m in enabled_avail_keys):
                    return True
                if not has_enabled_3p_in_avail:
                    return False
            if is_starter_tier:
                return False
            if has_5_5:
                return False
            if qs_groups and not qs_has_3p:
                return False
            return True

        # 4b. Other 3P/Claude models when catalog or quota summary explicitly shows Gemini-only (e.g. free tier)
        if is_3p_model(norm):
            if avail and norm not in enabled_avail_keys and not has_enabled_3p_in_avail:
                return False
            if is_starter_tier and not has_enabled_3p_in_avail:
                return False
            if qs_groups and not qs_has_3p:
                return False

        # 5a. Gemini 4 Hydrogen models: first-class flagship model available across all Antigravity OAuth accounts
        if is_hydrogen_model(norm):
            if str(model_name).strip().lower() == "gemini-4-hydrogen-disabled":
                return False
            if avail:
                if norm in avail:
                    return not bool(avail[norm].get("disabled", False))
                # Check resolved variant (e.g. bare gemini-4-hydrogen -> gemini-4-hydrogen-high/medium)
                return any(
                    m in avail and not bool(avail[m].get("disabled", False))
                    for m in (
                        "gemini-4-hydrogen-high",
                        "gemini-4-hydrogen-medium",
                        "gemini-4-hydrogen-low",
                        "gemini-4-hydrogen-xhigh",
                        "gemini-4-hydrogen",
                    )
                )
            # When catalog is not yet populated: allow trying by default (consumer and enterprise accounts support Hydrogen)
            return True

        # 5b. Gemini 4 Neon, Carbon & Helium models: first-class CloudCode models (allow trying when catalog is empty or lacks family entries)
        if is_neon_model(norm) or is_carbon_model(norm) or is_helium_model(norm):
            if str(model_name).strip().lower() in (
                "gemini-4-neon-disabled",
                "gemini-4-carbon-disabled",
                "gemini-helium-disabled",
            ):
                return False
            if avail:
                if norm in avail:
                    return not bool(avail[norm].get("disabled", False))
                resolved = resolve_cloudcode_argon_model(norm)
                if resolved in avail:
                    return not bool(avail[resolved].get("disabled", False))
                variants = (
                    (
                        "gemini-4-neon-high",
                        "gemini-4-neon-medium",
                        "gemini-4-neon-low",
                        "gemini-4-neon-xhigh",
                        "gemini-4-neon",
                        "gemini-pro-orchestrator-neon",
                    )
                    if is_neon_model(norm)
                    else (
                        (
                            "gemini-4-carbon-high",
                            "gemini-4-carbon-medium",
                            "gemini-4-carbon-low",
                            "gemini-4-carbon-xhigh",
                            "gemini-4-carbon",
                        )
                        if is_carbon_model(norm)
                        else (
                            "gemini-helium-high",
                            "gemini-helium-medium",
                            "gemini-helium-low",
                            "gemini-helium-xhigh",
                            "gemini-helium-tiered-high",
                            "gemini-helium-tiered-xhigh",
                            "gemini-helium",
                        )
                    )
                )
                present = [m for m in variants if m in avail]
                if present:
                    return any(not bool(avail[m].get("disabled", False)) for m in present)
                return False
            return True

        # 5c. Removed Gemini 4 Argon models (retired in Antigravity v2.37.0):
        # Only allow if explicitly present and enabled in this account's available_models catalog.
        if is_argon_model(norm):
            if avail:
                if norm in avail:
                    return not bool(avail[norm].get("disabled", False))
                resolved = resolve_cloudcode_argon_model(norm)
                if resolved in avail:
                    return not bool(avail[resolved].get("disabled", False))
            return False

        # 6. Native Gemini or other models: check catalog if populated
        if avail and norm in avail:
            return not bool(avail[norm].get("disabled", False))

        return True

    def get_quota_details(self) -> dict[str, Any]:
        """Calculates structured quota fractions, window, reset times, and descriptions for Gemini, Claude/3P, and Argon."""
        is_gemini_limited = self.is_rate_limited("gemini")
        is_claude_limited = self.is_rate_limited("claude")
        is_argon_limited = self.is_rate_limited("argon")

        if not self.enabled or getattr(self, "disabled_reason", None) or (isinstance(getattr(self, "quota_summary", None), dict) and self.quota_summary.get("error") == "TOS_VIOLATION"):
            reason = getattr(self, "disabled_reason", "Account disabled / suspended")
            disabled_entry = {
                "fraction": 0.0,
                "percent": 0.0,
                "reset_time": None,
                "window": "disabled",
                "description": reason,
                "is_rate_limited": True,
                "5h": {"fraction": 0.0, "percent": 0.0, "reset_time": None, "description": reason},
                "weekly": {"fraction": 0.0, "percent": 0.0, "reset_time": None, "description": reason},
                "cooldown_seconds": 0,
            }
            return {
                "gemini": dict(disabled_entry),
                "3p": dict(disabled_entry),
                "argon": {**disabled_entry, "has_dedicated_bucket": False},
            }

        res = {
            "gemini": {
                "fraction": 1.0,
                "percent": 100.0,
                "reset_time": None,
                "window": "5h",
                "description": "",
                "is_rate_limited": is_gemini_limited,
                "5h": {"fraction": 1.0, "percent": 100.0, "reset_time": None, "description": ""},
                "weekly": {"fraction": 1.0, "percent": 100.0, "reset_time": None, "description": ""},
            },
            "3p": {
                "fraction": 1.0,
                "percent": 100.0,
                "reset_time": None,
                "window": "weekly",
                "description": "",
                "is_rate_limited": is_claude_limited,
                "5h": {"fraction": 1.0, "percent": 100.0, "reset_time": None, "description": ""},
                "weekly": {"fraction": 1.0, "percent": 100.0, "reset_time": None, "description": ""},
            },
            "argon": {
                "fraction": 1.0,
                "percent": 100.0,
                "reset_time": None,
                "window": "weekly",
                "description": "",
                "is_rate_limited": is_argon_limited,
                "has_dedicated_bucket": False,
                "5h": {"fraction": 1.0, "percent": 100.0, "reset_time": None, "description": ""},
                "weekly": {"fraction": 1.0, "percent": 100.0, "reset_time": None, "description": ""},
            },
        }

        qs = getattr(self, "quota_summary", None)
        found_3p = False
        qs_groups = qs.get("groups", []) if isinstance(qs, dict) else []
        if qs and isinstance(qs, dict):
            for group in qs_groups:
                g_name = (group.get("displayName") or "").lower()
                buckets = group.get("buckets", [])
                bucket_ids = [str(b.get("bucketId", "")).lower() for b in buckets]
                has_3p_bucket = any(
                    any(sub in bid for sub in ("claude", "gpt", "3p", "anthropic", "sonnet", "opus"))
                    for bid in bucket_ids
                )
                has_gemini_bucket = any(
                    "gemini" in bid and "argon" not in bid
                    for bid in bucket_ids
                )
                if has_3p_bucket and has_gemini_bucket:
                    def _apply_bucket_min(target_key: str, b_list: list[dict[str, Any]]) -> None:
                        valid = [b for b in b_list if "remainingFraction" in b]
                        if not valid:
                            return
                        min_b = min(valid, key=lambda x: float(x.get("remainingFraction", 1.0)))
                        frac = max(0.0, min(1.0, float(min_b.get("remainingFraction", 1.0))))
                        desc = min_b.get("description") or group.get("description", "")
                        res[target_key]["fraction"] = frac
                        res[target_key]["percent"] = round(frac * 100, 2)
                        res[target_key]["reset_time"] = min_b.get("resetTime")
                        res[target_key]["description"] = desc
                        win_payload = {
                            "fraction": frac,
                            "percent": round(frac * 100, 2),
                            "reset_time": min_b.get("resetTime"),
                            "description": desc,
                        }
                        res[target_key]["5h"] = dict(win_payload)
                        res[target_key]["weekly"] = dict(win_payload)

                    gemini_bs = [
                        b for b in buckets
                        if "gemini" in str(b.get("bucketId", "")).lower()
                        and "argon" not in str(b.get("bucketId", "")).lower()
                    ]
                    tp_bs = [
                        b for b in buckets
                        if any(sub in str(b.get("bucketId", "")).lower() for sub in ("claude", "gpt", "3p", "anthropic", "sonnet", "opus"))
                    ]
                    argon_bs = [b for b in buckets if "argon" in str(b.get("bucketId", "")).lower()]
                    _apply_bucket_min("gemini", gemini_bs)
                    if tp_bs:
                        found_3p = True
                        res["3p"]["available"] = True
                        _apply_bucket_min("3p", tp_bs)
                    if argon_bs:
                        res["argon"]["has_dedicated_bucket"] = True
                        _apply_bucket_min("argon", argon_bs)
                    continue

                is_argon_grp = (
                    "argon" in g_name
                    or any("argon" in bid for bid in bucket_ids)
                )
                if is_argon_grp:
                    key = "argon"
                    res["argon"]["has_dedicated_bucket"] = True
                elif any(sub in g_name for sub in ("claude", "gpt", "3p", "anthropic", "sonnet", "opus")):
                    key = "3p"
                    found_3p = True
                    res["3p"]["available"] = True
                else:
                    key = "gemini"

                b_5h = None
                b_wk = None
                for b in buckets:
                    wid = str(b.get("window", "")).lower()
                    bid = str(b.get("bucketId", "")).lower()
                    dname = str(b.get("displayName", "")).lower()
                    is_5h_bucket = (
                        wid in ("5h", "5-hour", "5hour", "five-hour", "five_hour")
                        or "5h" in bid
                        or "5-hour" in bid
                        or "5hour" in bid
                        or "five-hour" in bid
                        or "five_hour" in bid
                        or "five hour" in dname
                        or "5-hour" in dname
                        or "5h" in dname
                    )
                    is_wk_bucket = (
                        wid in ("weekly", "week", "1w", "7d", "wk")
                        or "weekly" in bid
                        or "week" in bid
                        or "wk" in bid
                        or "weekly" in dname
                        or "week" in dname
                    )
                    if is_5h_bucket:
                        b_5h = b
                    elif is_wk_bucket:
                        b_wk = b

                is_limited = self.is_rate_limited("argon" if key == "argon" else ("claude" if key == "3p" else "gemini"))
                res[key]["is_rate_limited"] = is_limited

                if b_5h:
                    f_5h = max(0.0, min(1.0, float(b_5h.get("remainingFraction", 1.0))))
                    res[key]["5h"] = {
                        "fraction": f_5h,
                        "percent": round(f_5h * 100, 2),
                        "reset_time": b_5h.get("resetTime"),
                        "description": b_5h.get("description", ""),
                        "available": True,
                    }
                if b_wk:
                    f_wk = max(0.0, min(1.0, float(b_wk.get("remainingFraction", 1.0))))
                    res[key]["weekly"] = {
                        "fraction": f_wk,
                        "percent": round(f_wk * 100, 2),
                        "reset_time": b_wk.get("resetTime"),
                        "description": b_wk.get("description", ""),
                        "available": True,
                    }
                if b_wk and not b_5h:
                    res[key]["5h"] = {**res[key]["weekly"], "available": False}
                elif b_5h and not b_wk:
                    res[key]["weekly"] = {**res[key]["5h"], "available": False}

                active_buckets = [b for b in buckets if not b.get("disabled", False)] or buckets
                if active_buckets:
                    target = min(active_buckets, key=lambda b: float(b.get("remainingFraction", 1.0)))

                    fraction = max(0.0, min(1.0, float(target.get("remainingFraction", 1.0))))

                    btn_window = "5h" if target == b_5h else ("weekly" if target == b_wk else str(target.get("window", "5h" if key == "gemini" else "weekly")))

                    res[key]["fraction"] = fraction
                    res[key]["percent"] = round(fraction * 100, 2)
                    res[key]["reset_time"] = target.get("resetTime")
                    res[key]["window"] = btn_window
                    res[key]["description"] = target.get("description", "")

                    if not b_5h and not b_wk:
                        win_payload = {
                            "fraction": fraction,
                            "percent": round(fraction * 100, 2),
                            "reset_time": target.get("resetTime"),
                            "description": target.get("description", ""),
                        }
                        res[key]["5h"] = dict(win_payload)
                        res[key]["weekly"] = dict(win_payload)
                elif not buckets and "remainingFraction" in group:
                    fraction = max(0.0, min(1.0, float(group.get("remainingFraction", 1.0))))
                    res[key]["fraction"] = fraction
                    res[key]["percent"] = round(fraction * 100, 2)
                    res[key]["reset_time"] = group.get("resetTime")
                    res[key]["description"] = group.get("description", "")
                    win_payload = {
                        "fraction": fraction,
                        "percent": round(fraction * 100, 2),
                        "reset_time": group.get("resetTime"),
                        "description": group.get("description", ""),
                    }
                    res[key]["5h"] = dict(win_payload)
                    res[key]["weekly"] = dict(win_payload)

        avail = getattr(self, "available_models", None) or {}
        enabled_avail = {
            m: info
            for m, info in avail.items()
            if not str(m).endswith("-disabled") and not (isinstance(info, dict) and bool(info.get("disabled", False)))
        }
        has_3p_in_avail = any(is_3p_model(m) for m in enabled_avail.keys()) if enabled_avail else False
        claude_explicitly_disabled = bool(avail) and not has_3p_in_avail
        effective_supports_5_5 = bool(getattr(self, "supports_claude_5_5", False)) and not claude_explicitly_disabled
        no_3p_in_qs = bool(qs_groups) and not found_3p
        no_3p_in_avail = bool(avail) and not has_3p_in_avail and not effective_supports_5_5
        has_fetched_tier = bool(getattr(self, "tier_info", None) or getattr(self, "licenses", None))
        has_known_tier = bool(getattr(self, "tier_info", None) or getattr(self, "licenses", None))
        is_starter_tier = has_known_tier and (
            self.tier_id in ("free-tier", "g1-plus-tier")
            or self.tier_badge in ("Free Tier", "Antigravity Starter Quota")
        )
        is_starter_without_3p = (
            has_fetched_tier
            and is_starter_tier
            and not found_3p
            and not has_3p_in_avail
            and not effective_supports_5_5
        )
        if no_3p_in_qs or (not qs_groups and no_3p_in_avail) or (not qs_groups and is_starter_without_3p):
            res["3p"] = {
                "fraction": 0.0,
                "percent": 0.0,
                "reset_time": None,
                "window": "n/a",
                "description": "Claude / 3P models are not available on this tier",
                "available": False,
                "is_rate_limited": False,
                "5h": {"fraction": 0.0, "percent": 0.0, "reset_time": None, "description": "", "available": False},
                "weekly": {"fraction": 0.0, "percent": 0.0, "reset_time": None, "description": "", "available": False},
            }

        # Fallback: when retrieveUserQuotaSummary returned empty/403 (e.g. VALIDATION_REQUIRED),
        # populate Gemini quota & resetTime directly from per-model quotaInfo in fetchAvailableModels.
        if not qs_groups:
            gemini_qinfos = [
                info.get("quotaInfo")
                for m, info in enabled_avail.items()
                if isinstance(info, dict)
                and isinstance(info.get("quotaInfo"), dict)
                and not is_3p_model(m)
                and not str(m).startswith("tab_")
            ]
            if gemini_qinfos:
                def _qi_frac(qi: dict[str, Any]) -> float:
                    if "remainingFraction" in qi and qi["remainingFraction"] is not None:
                        return float(qi["remainingFraction"])
                    if qi.get("resetTime"):
                        return 0.0
                    return 1.0

                with_reset = [qi for qi in gemini_qinfos if qi.get("resetTime")]
                chosen = min(
                    with_reset or gemini_qinfos,
                    key=_qi_frac,
                )
                g_frac = max(0.0, min(1.0, _qi_frac(chosen)))
                g_pct = round(g_frac * 100, 2)
                g_reset = chosen.get("resetTime")
                res["gemini"]["fraction"] = g_frac
                res["gemini"]["percent"] = g_pct
                res["gemini"]["reset_time"] = g_reset
                res["gemini"]["weekly"] = {
                    "fraction": g_frac,
                    "percent": g_pct,
                    "reset_time": g_reset,
                    "description": "",
                    "available": True,
                }
                if is_starter_without_3p or no_3p_in_avail:
                    res["gemini"]["window"] = "weekly"
                    res["gemini"]["5h"] = {
                        "fraction": g_frac,
                        "percent": g_pct,
                        "reset_time": g_reset,
                        "description": "",
                        "available": False,
                    }
                else:
                    res["gemini"]["5h"] = {
                        "fraction": g_frac,
                        "percent": g_pct,
                        "reset_time": g_reset,
                        "description": "",
                    }
            elif is_starter_without_3p or no_3p_in_avail:
                res["gemini"]["window"] = "weekly"
                if isinstance(res.get("gemini", {}).get("5h"), dict):
                    res["gemini"]["5h"]["available"] = False

        from agy_proxy.models import is_argon_model, normalize_model_name, resolve_cloudcode_argon_model
        now = time.time()
        for k in ("gemini", "3p", "argon"):
            max_limit = 0.0
            for rk, rv in self.rate_limited_models.items():
                if rk == k:
                    matches = True
                elif rk in ("gemini", "3p", "argon"):
                    matches = False
                else:
                    rk_is_argon = is_argon_model(rk) and bool(res["argon"].get("has_dedicated_bucket"))
                    rk_is_3p = False if rk_is_argon else is_3p_model(rk)
                    matches = (
                        (k == "argon" and rk_is_argon)
                        or (k == "3p" and rk_is_3p)
                        or (k == "gemini" and not rk_is_3p and not rk_is_argon)
                    )
                if matches and rv > max_limit:
                    max_limit = rv
            cooldown = max(0, int(max_limit - now)) if max_limit > now else 0
            res[k]["cooldown_seconds"] = cooldown
            if cooldown > 0:
                res[k]["is_rate_limited"] = True

        return res

    def get_model_quota(self, model: str) -> dict[str, Any]:
        """Returns the effective quota fraction and reset time for a specific model."""
        from agy_proxy.models import is_argon_model, normalize_model_name, resolve_cloudcode_argon_model
        norm = normalize_model_name(model)
        is_argon = (model == "argon") or is_argon_model(norm)
        is_3p = False if is_argon else is_3p_model(model)
        quotas = self.get_quota_details()
        if is_argon and quotas.get("argon", {}).get("has_dedicated_bucket"):
            group_quota = quotas["argon"]
        else:
            group_quota = quotas["3p"] if is_3p else quotas["gemini"]

        rem = group_quota["fraction"]
        reset_time = group_quota["reset_time"]

        lookup_key = model if model in self.available_models else resolve_cloudcode_argon_model(norm)
        model_q = self.available_models.get(lookup_key, {}).get("quotaInfo", {})
        if "remainingFraction" in model_q:
            rem = min(rem, float(model_q["remainingFraction"]))
        if not reset_time and "resetTime" in model_q:
            reset_time = model_q["resetTime"]

        if self.is_rate_limited(model):
            rem = 0.0

        return {
            "remainingFraction": rem,
            "resetTime": reset_time,
            "window": group_quota.get("window"),
            "description": group_quota.get("description", ""),
        }

    async def validate_live(self) -> dict[str, Any]:
        """Performs live OAuth token refresh and validation against Google."""
        result: dict[str, Any] = {"token_ok": None, "error": "", "quota_summary": {}}
        try:
            await self.get_valid_token()
            info = await self.fetch_user_info()
            result["token_ok"] = bool(info)
            if not result["token_ok"]:
                result["error"] = "Token rejected by Google (userinfo check failed)"
            else:
                try:
                    await self.fetch_cloudcode_user_info()
                except Exception:
                    pass
                try:
                    await self.fetch_licenses()
                except Exception:
                    pass
            try:
                result["quota_summary"] = await self.fetch_quota() or {}
                if getattr(self, "disabled_reason", None) or (isinstance(result["quota_summary"], dict) and result["quota_summary"].get("error") == "TOS_VIOLATION"):
                    result["token_ok"] = False
                    result["error"] = getattr(self, "disabled_reason", "CloudCode service disabled for Terms of Service violation")
            except Exception as qe:
                result["error"] = result["error"] or f"Quota fetch failed: {str(qe)[:40]}"
        except Exception as e:
            result["token_ok"] = False
            result["error"] = str(e)[:60]
        return result

    async def test_connection(self) -> dict[str, Any]:
        """Tests whether the account session is valid and active."""
        res = await self.validate_live()
        ok = bool(res.get("token_ok"))
        if ok and not getattr(self, "disabled_reason", None):
            return {
                "ok": True,
                "message": f"OAuth connection valid for {self.email}",
                "email": self.email,
                "quota_summary": res.get("quota_summary", {}),
            }
        else:
            return {"ok": False, "error": res.get("error") or getattr(self, "disabled_reason", "OAuth token validation failed")}

    def to_dict(self) -> dict[str, Any]:
        d = super().to_dict()
        d["tier_id"] = self.tier_id
        d["tier_badge"] = self.tier_badge
        d["licenses"] = list(getattr(self, "licenses", None) or [])
        d["upgrade_subscription"] = self.upgrade_subscription
        d["has_g1_credits"] = self.has_g1_credits
        d["is_gcp_tos"] = bool(getattr(self, "is_gcp_tos", False))
        d["available_credits"] = list(getattr(self, "available_credits", None) or [])
        d["ai_credits"] = self.ai_credits
        d["tier_name"] = self.tier_info.get("name") or self.tier_badge
        d["disabled_reason"] = getattr(self, "disabled_reason", None)
        return d

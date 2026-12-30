"""
Google AI Studio / Gemini API Key session management.
Handles direct GenerativeLanguage REST API calls, model discovery, and key validation.
"""

import time
from typing import Any


from agy_proxy.auth.base import AccountSession
from agy_proxy.auth.constants import GENAI_BASE_URL, USER_AGENT, logger
from agy_proxy.models import is_3p_model


class AIStudioApiKeySession(AccountSession):
    """Manages Google AI Studio / Gemini API Key sessions and direct GenerativeLanguage REST calls."""

    def __init__(
        self,
        account_id: str,
        refresh_token: str = "",
        access_token: str | None = None,
        expiry_timestamp: float = 0.0,
        email: str | None = None,
        name: str | None = None,
        picture: str | None = None,
        auth_method: str = "api_key",
        project_id: str | None = "google-ai-studio",
        region_code: str | None = None,
        is_primary: bool = False,
        enabled: bool = True,
        on_token_refreshed: Any | None = None,
        api_key: str | None = None,
        api_keys: list[str] | None = None,
        **kwargs,
    ):
        import re
        keys_list = api_keys or []
        raw_input = api_key or refresh_token or access_token or ""
        if not keys_list and raw_input:
            if isinstance(raw_input, list):
                keys_list = raw_input
            else:
                keys_list = [k.strip() for k in re.split(r'[\r\n,]+', str(raw_input)) if k.strip()]
        if not keys_list:
            keys_list = [""]

        self.api_keys = [k for k in keys_list if k]
        self._key_index = 0
        raw_key = self.api_keys[0] if self.api_keys else (api_key or "")

        masked_key = f"{raw_key[:6]}...{raw_key[-4:]}" if len(raw_key) > 10 else "api_key"
        super().__init__(
            account_id=account_id,
            name=name or ("Gemini API Keys" if len(self.api_keys) > 1 else "Gemini API Key"),
            email=email or f"{masked_key}@aistudio.google",
            picture=picture or "https://lh3.googleusercontent.com/COxitqgJr1sJnIDe8-jiKhxDx1FrYbtRHKJ9zqoA7h0vBpEdVUqqnvnulSVuCSSk27m470TeAqTAbPnLKNfaWA",
            auth_method="api_key",
            is_primary=is_primary,
            enabled=enabled,
            on_token_refreshed=on_token_refreshed,
            **kwargs,
        )
        self.api_key = raw_key
        self.project_id = project_id or "google-ai-studio"
        self.region_code = region_code
        self.expiry_timestamp = expiry_timestamp or (time.time() + 86400.0 * 365.0)
        self.available_models: dict[str, Any] = {}
        self.quota_summary: dict[str, Any] = {}
        self.tier_info: dict[str, Any] = {"name": "Google AI Studio"}

    def get_active_api_key(self) -> str:
        if self.api_keys:
            return self.api_keys[self._key_index % len(self.api_keys)]
        return self.api_key

    def rotate_key(self) -> str:
        if len(self.api_keys) > 1:
            self._key_index = (self._key_index + 1) % len(self.api_keys)
            self.api_key = self.api_keys[self._key_index]
        return self.api_key

    @property
    def refresh_token(self) -> str:
        return self.get_active_api_key()

    @refresh_token.setter
    def refresh_token(self, val: str):
        if val:
            import re
            parts = [k.strip() for k in re.split(r'[\r\n,]+', str(val)) if k.strip()]
            if parts:
                self.api_keys = parts
                self.api_key = parts[0]

    @property
    def access_token(self) -> str:
        return self.get_active_api_key()

    @access_token.setter
    def access_token(self, val: str):
        self.refresh_token = val

    async def refresh_access_token(self, force: bool = False) -> str:
        return self.get_active_api_key()

    async def get_valid_token(self) -> str:
        return self.get_active_api_key()

    async def get_auth_headers(self) -> dict[str, str]:
        return {
            "x-goog-api-key": self.get_active_api_key(),
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }

    def add_keys(self, raw_keys: str | list[str]) -> int:
        """Adds one or more unique project API keys to this account. Returns count of newly added keys."""
        import re
        if isinstance(raw_keys, list):
            parts = [str(k).strip() for k in raw_keys if str(k).strip()]
        else:
            parts = [k.strip() for k in re.split(r"[\r\n,]+", str(raw_keys or "")) if k.strip()]
        if not parts:
            return 0
        existing = set(self.api_keys)
        added = 0
        for k in parts:
            if k not in existing:
                self.api_keys.append(k)
                existing.add(k)
                added += 1
        if self.api_keys and not self.api_key:
            self.api_key = self.api_keys[0]
        return added

    def remove_key(self, index: int) -> bool:
        """Removes a project API key by index. Refuses to remove the last remaining key."""
        if not isinstance(index, int) or index < 0 or index >= len(self.api_keys):
            raise ValueError(f"Invalid API key index: {index}")
        if len(self.api_keys) <= 1:
            raise ValueError("Cannot remove the last remaining API key. Delete the account instead.")
        self.api_keys.pop(index)
        self._key_index = self._key_index % len(self.api_keys)
        self.api_key = self.api_keys[self._key_index]
        return True

    def get_masked_keys(self) -> list[dict[str, Any]]:
        """Returns masked metadata for all attached API keys without exposing secrets."""
        if not self.api_keys:
            return []
        active_idx = self._key_index % len(self.api_keys)
        out: list[dict[str, Any]] = []
        for i, k in enumerate(self.api_keys):
            masked = f"{k[:6]}...{k[-4:]}" if len(k) > 10 else "api_key"
            out.append({"index": i, "masked": masked, "active": i == active_idx})
        return out

    async def test_single_key(self, index: int) -> dict[str, Any]:
        """Tests a single attached API key by index against Google AI Studio /models."""
        if not isinstance(index, int) or index < 0 or index >= len(self.api_keys):
            raise ValueError(f"Invalid API key index: {index}")
        k = self.api_keys[index]
        masked = f"{k[:6]}...{k[-4:]}" if len(k) > 10 else "api_key"
        t0 = time.time()
        try:
            client = await self.get_http_client()
            resp = await client.get(f"{GENAI_BASE_URL}/models?key={k}", timeout=10.0)
            latency_ms = round((time.time() - t0) * 1000, 1)
            ok = resp.status_code == 200
            err = None
            if not ok:
                try:
                    err = resp.json().get("error", {}).get("message") or f"HTTP {resp.status_code}"
                except Exception:
                    err = f"HTTP {resp.status_code}"
            return {
                "index": index,
                "masked": masked,
                "ok": ok,
                "status_code": resp.status_code,
                "latency_ms": latency_ms,
                "error": err,
            }
        except Exception as e:
            return {
                "index": index,
                "masked": masked,
                "ok": False,
                "status_code": 0,
                "latency_ms": round((time.time() - t0) * 1000, 1),
                "error": str(e)[:120],
            }

    async def fetch_models(self) -> dict[str, Any]:
        """Fetches available chat model catalog from Google AI Studio REST API."""
        client = await self.get_http_client()
        attempts = max(1, len(self.api_keys))
        last_err_msg = None
        last_status = 0
        non_chat_tokens = (
            "-tts",
            "transcribe",
            "lyria-",
            "imagen-",
            "veo-",
            "embedding",
            "-image",
            "nano-banana",
            "computer-use",
            "antigravity-preview",
            "aqa",
        )
        prev_models = self.available_models if isinstance(self.available_models, dict) else {}
        for _ in range(attempts):
            active_key = self.get_active_api_key()
            try:
                resp = await client.get(
                    f"{GENAI_BASE_URL}/models?key={active_key}",
                    timeout=15.0,
                )
                last_status = resp.status_code
                if resp.status_code == 200:
                    self.error_message = None
                    self.rate_limited_models.pop("gemini", None)
                    models_list = resp.json().get("models", [])
                    res_dict: dict[str, Any] = {}
                    for m in models_list:
                        methods = m.get("supportedGenerationMethods", [])
                        if "generateContent" not in methods:
                            continue
                        raw_name = m.get("name", "").replace("models/", "")
                        low_name = raw_name.lower()
                        if any(tok in low_name for tok in non_chat_tokens):
                            continue
                        entry: dict[str, Any] = {
                            "displayName": m.get("displayName", raw_name),
                            "maxTokens": m.get("inputTokenLimit", 1048576),
                            "quotaInfo": {"remainingFraction": 1.0},
                            "description": m.get("description", ""),
                        }
                        prev_entry = prev_models.get(raw_name)
                        if isinstance(prev_entry, dict):
                            for mk in ("supports_thinking", "thinking_suffixes", "custom"):
                                if mk in prev_entry:
                                    entry[mk] = prev_entry[mk]
                        res_dict[raw_name] = entry
                    self.available_models = res_dict
                    return self.available_models
                err_msg = "API key expired or invalid"
                try:
                    err_data = resp.json()
                    err_msg = err_data.get("error", {}).get("message", err_msg)
                except Exception:
                    pass
                last_err_msg = err_msg
                logger.warning("[%s] AI Studio fetch models returned %d: %s", self.email, resp.status_code, err_msg)
                if attempts > 1:
                    self.rotate_key()
            except Exception as e:
                last_err_msg = str(e)
                logger.warning("[%s] Error fetching AI Studio models: %s", self.email, e)
                if attempts > 1:
                    self.rotate_key()
                else:
                    self.error_message = f"AI Studio Connection Error: {last_err_msg}"
                    return self.available_models

        if last_err_msg:
            self.error_message = f"AI Studio Error: {last_err_msg}"
            if last_status == 429:
                self.rate_limited_models["gemini"] = time.time() + 60.0
            elif last_status in (400, 401, 403):
                self.rate_limited_models["gemini"] = time.time() + 86400 * 365
        return self.available_models

    def is_model_supported(self, model_name: str) -> bool:
        """Google AI Studio API Key accounts only support Gemini models, never Claude, 3P, or Gemini Web models."""
        from agy_proxy.models import (
            is_3p_model,
            is_argon_model,
            is_gemini_web_model,
            is_helium_model,
            is_hydrogen_model,
            is_neon_model,
        )
        if is_gemini_web_model(model_name):
            return False
        raw = str(model_name or "").strip().lower()
        if raw.startswith("aistudio/"):
            return not is_3p_model(raw[len("aistudio/"):])
        if is_3p_model(model_name) or (
            is_argon_model(model_name)
            and not is_hydrogen_model(model_name)
            and not is_helium_model(model_name)
            and not is_neon_model(model_name)
        ):
            return False
        return True

    def get_quota_details(self) -> dict[str, Any]:
        """Calculates structured quota fractions for Google AI Studio API Key."""
        is_gemini_limited = self.is_rate_limited("gemini")
        now = time.time()
        max_limit = 0.0
        for rk, rv in self.rate_limited_models.items():
            if not is_3p_model(rk):
                if rv > max_limit:
                    max_limit = rv
        cooldown = max(0, int(max_limit - now)) if max_limit > now else 0

        return {
            "gemini": {
                "fraction": 1.0,
                "percent": 100.0,
                "reset_time": None,
                "window": "unlimited",
                "description": "Google AI Studio API Key (PayG / Free)",
                "is_rate_limited": is_gemini_limited,
                "cooldown_seconds": cooldown,
                "5h": {"fraction": 1.0, "percent": 100.0, "reset_time": None, "description": "PayG"},
                "weekly": {"fraction": 1.0, "percent": 100.0, "reset_time": None, "description": "PayG"},
            },
            "3p": {
                "fraction": 0.0,
                "percent": 0.0,
                "reset_time": None,
                "window": "n/a",
                "description": "API Key accounts do not support Claude / 3P models",
                "is_rate_limited": False,
                "cooldown_seconds": 0,
                "5h": {"fraction": 0.0, "percent": 0.0, "reset_time": None, "description": ""},
                "weekly": {"fraction": 0.0, "percent": 0.0, "reset_time": None, "description": ""},
            },
        }

    def get_model_quota(self, model: str) -> dict[str, Any]:
        """Returns the effective quota fraction and reset time for an AI Studio model."""
        if not self.is_model_supported(model):
            return {"remainingFraction": 0.0, "resetTime": None, "window": "n/a", "description": "Unsupported model"}
        return {"remainingFraction": 1.0, "resetTime": None, "window": "unlimited", "description": "API Key"}

    async def validate_live(self) -> dict[str, Any]:
        """Validates API key against Google AI Studio API."""
        result: dict[str, Any] = {"token_ok": None, "error": "", "quota_summary": {}}
        try:
            client = await self.get_http_client()
            resp = await client.get(
                f"{GENAI_BASE_URL}/models?key={self.get_active_api_key()}",
                timeout=10.0,
            )
            result["token_ok"] = resp.status_code == 200
            if not result["token_ok"]:
                result["error"] = f"API key rejected (HTTP {resp.status_code})"
            result["quota_summary"] = self.quota_summary
        except Exception as e:
            result["token_ok"] = False
            result["error"] = str(e)[:60]
        return result

    async def test_connection(self) -> dict[str, Any]:
        """Tests whether the API key is active and valid."""
        res = await self.validate_live()
        ok = bool(res.get("token_ok"))
        if ok:
            return {
                "ok": True,
                "message": f"API key valid for {self.name or self.email or 'Google AI Studio'}",
                "models_count": len(self.available_models or {}),
            }
        else:
            return {"ok": False, "error": res.get("error") or "API key validation failed"}

    async def verify_and_prune_models(self, prune: bool = True) -> dict[str, Any]:
        """
        Probes each model in available_models with a minimal generateContent request
        (rotating across attached API keys) and checks thinkingConfig support.
        When prune=True, removes models that fail (400/404/429 quota=0 / non-text).
        """
        import asyncio
        if not self.available_models:
            await self.fetch_models()
        models_map = (
            dict(self.available_models)
            if isinstance(self.available_models, dict)
            else {m: {} for m in (self.available_models or []) if isinstance(m, str)}
        )
        model_ids = list(models_map.keys())
        if not model_ids or not self.api_keys:
            return {"ok": True, "working": [], "removed": [], "working_count": 0, "removed_count": 0}

        client = await self.get_http_client()
        sem = asyncio.Semaphore(4)

        async def _probe_one(idx: int, m_id: str) -> tuple[str, bool, int, str, bool | None]:
            key = self.api_keys[idx % len(self.api_keys)]
            url = f"{GENAI_BASE_URL}/models/{m_id}:generateContent?key={key}"
            payload = {
                "contents": [{"role": "user", "parts": [{"text": "Reply OK"}]}],
                "generationConfig": {"maxOutputTokens": 16},
            }
            async with sem:
                try:
                    r = await client.post(url, json=payload, timeout=15.0)
                    if r.status_code != 200:
                        reason = f"HTTP {r.status_code}"
                        try:
                            err = r.json().get("error", {})
                            reason = f"{err.get('status', '')}: {err.get('message', '')[:120]}".strip(": ")
                        except Exception:
                            pass
                        return (m_id, False, r.status_code, reason, None)

                    data = r.json()
                    cands = data.get("candidates") or []
                    has_text = False
                    if cands:
                        parts = (cands[0].get("content") or {}).get("parts") or []
                        has_text = any(isinstance(p, dict) and bool(p.get("text")) for p in parts)
                    if not has_text:
                        return (m_id, False, 200, "No text output (audio/non-chat model)", None)

                    # Probe thinking support (thinkingLevel first, then thinkingBudget)
                    supports_thinking = False
                    t_payload = {
                        "contents": [{"role": "user", "parts": [{"text": "Reply OK"}]}],
                        "generationConfig": {"maxOutputTokens": 64, "thinkingConfig": {"includeThoughts": True, "thinkingLevel": "LOW"}},
                    }
                    try:
                        rt = await client.post(url, json=t_payload, timeout=15.0)
                        if rt.status_code == 200:
                            supports_thinking = True
                        else:
                            t2 = {
                                "contents": [{"role": "user", "parts": [{"text": "Reply OK"}]}],
                                "generationConfig": {"maxOutputTokens": 64, "thinkingConfig": {"includeThoughts": True, "thinkingBudget": 128}},
                            }
                            rt2 = await client.post(url, json=t2, timeout=15.0)
                            if rt2.status_code == 200:
                                supports_thinking = True
                    except Exception:
                        pass
                    return (m_id, True, 200, "OK", supports_thinking)
                except Exception as e:
                    return (m_id, False, 0, str(e)[:120], None)

        results = await asyncio.gather(*(_probe_one(i, m) for i, m in enumerate(model_ids)))
        working: list[dict[str, Any]] = []
        removed: list[dict[str, Any]] = []
        new_models: dict[str, Any] = {}

        for m_id, ok, status, reason, supports_thinking in results:
            if ok:
                info = dict(models_map.get(m_id) or {})
                info["supports_thinking"] = bool(supports_thinking)
                if supports_thinking and not info.get("thinking_suffixes"):
                    from agy_proxy.models import get_aistudio_thinking_suffixes
                    info["thinking_suffixes"] = list(get_aistudio_thinking_suffixes(m_id))
                new_models[m_id] = info
                working.append({"id": m_id, "supports_thinking": bool(supports_thinking)})
            else:
                removed.append({"id": m_id, "status": status, "reason": reason})
                if not prune:
                    new_models[m_id] = models_map.get(m_id) or {}

        if prune:
            self.available_models = new_models
        else:
            self.available_models = new_models

        return {
            "ok": True,
            "working": working,
            "removed": removed,
            "working_count": len(working),
            "removed_count": len(removed),
            "pruned": prune,
        }

    def to_dict(self) -> dict[str, Any]:
        d = super().to_dict()
        active_k = self.get_active_api_key()
        d["api_key"] = f"{active_k[:6]}...{active_k[-4:]}" if len(active_k) > 10 else "api_key"
        d["api_keys_count"] = len(self.api_keys) if self.api_keys else 1
        d["api_keys_masked"] = self.get_masked_keys()
        raw_avail = self.available_models if isinstance(self.available_models, dict) else {}
        d["available_models_meta"] = {
            m: {
                "supports_thinking": info.get("supports_thinking"),
                "thinking_suffixes": info.get("thinking_suffixes"),
                "custom": bool(info.get("custom", False)),
            }
            for m, info in raw_avail.items()
            if isinstance(info, dict)
        }
        d["tier_name"] = "Google AI Studio"
        return d

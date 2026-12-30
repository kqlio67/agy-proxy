"""
Manager for external LLM providers, persistence, model catalog resolution, and failover routing.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from agy_proxy.providers.base import BaseExternalProvider
from agy_proxy.providers.models import (
    DEFAULT_PROVIDER_PRESETS,
    ExternalModelConfig,
    ExternalProviderConfig,
    RoutingSettings,
)
from agy_proxy.providers.ollama import OllamaProvider
from agy_proxy.providers.openai_compat import OpenAICompatProvider

logger = logging.getLogger("agy_proxy.providers.manager")

PROVIDERS_FILE = Path.home() / ".config" / "agy-proxy" / "external_providers.json"
ROUTING_FILE = Path.home() / ".config" / "agy-proxy" / "routing_settings.json"


def _create_provider_instance(config: ExternalProviderConfig) -> BaseExternalProvider:
    """Factory creating the appropriate provider instance."""
    p_type = (config.provider_type or "").lower()
    p_id = (config.id or "").lower()
    if p_type == "anthropic" or p_id == "anthropic" or p_id.startswith("anthropic"):
        from agy_proxy.providers.anthropic import AnthropicProvider
        return AnthropicProvider(config)
    if (
        p_type in ("deepseek_web", "deepseek-web")
        or p_id.startswith("deepseek-web")
        or p_id.startswith("deepseek_web")
    ):
        from agy_proxy.providers.deepseek_web import DeepSeekWebProvider
        return DeepSeekWebProvider(config)
    if (
        p_type in ("mistral_web", "mistral-web")
        or p_id.startswith("mistral-web")
        or p_id.startswith("mistral_web")
    ):
        from agy_proxy.providers.mistral_web import MistralWebProvider
        return MistralWebProvider(config)
    if (
        p_type in ("chatgpt_web", "chatgpt-web")
        or p_id.startswith("chatgpt-web")
        or p_id.startswith("chatgpt_web")
        or "chatgpt" in p_id
    ):
        from agy_proxy.providers.chatgpt_web import ChatGPTWebProvider
        return ChatGPTWebProvider(config)
    if (
        p_type in ("gemini_guest", "gemini_web_guest")
        or p_id.startswith("gemini-guest")
        or p_id.startswith("gemini-web-guest")
        or p_id.startswith("gemini_guest")
        or p_id.startswith("gemini_web_guest")
    ):
        from agy_proxy.providers.gemini_guest import GeminiGuestProvider
        return GeminiGuestProvider(config)
    if p_type == "ollama" or p_id == "ollama" or p_id.startswith("ollama"):
        return OllamaProvider(config)
    return OpenAICompatProvider(config)


class ExternalProviderManager:
    """Manages lifecycle, persistence, and request routing across external LLM providers."""

    def __init__(self, config_path: Path | None = None, routing_path: Path | None = None):
        self.config_path = config_path or PROVIDERS_FILE
        self.routing_path = routing_path or ROUTING_FILE
        self.providers: dict[str, ExternalProviderConfig] = {}
        self._instances: dict[str, BaseExternalProvider] = {}
        self.routing_settings = RoutingSettings()
        self.load()

    def load(self) -> None:
        """Loads provider configurations and routing settings from disk."""
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        if self.config_path.exists():
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        self.providers = {}
                        for item in data:
                            cfg = ExternalProviderConfig(**item)
                            self.providers[cfg.id] = cfg
                    elif isinstance(data, dict):
                        self.providers = {k: ExternalProviderConfig(**v) for k, v in data.items()}
            except Exception as e:
                logger.error("Failed to load external providers from %s: %s", self.config_path, e)

            # Presets are NOT auto-added: the provider list contains only what the user added.
            modified = False

            # Migrate legacy ChatGPT Web & DeepSeek presets that still only list retired models
            legacy_cgpt_ids = {"gpt-4o", "gpt-4o-mini", "o3-mini", "chatgpt-4o-latest"}
            legacy_ds_ids = {"deepseek-chat", "deepseek-reasoner"}
            for prov in self.providers.values():
                if prov.provider_type == "chatgpt_web":
                    cur_ids = {m.id for m in (prov.models or [])}
                    if cur_ids and cur_ids.issubset(legacy_cgpt_ids):
                        is_guest = (prov.api_key or "") in ("zero-auth", "guest") or "guest" in prov.id.lower()
                        preset_key = "chatgpt-web-guest" if is_guest else "chatgpt-web"
                        from agy_proxy.providers.models import ExternalModelConfig
                        prov.models = [ExternalModelConfig(**m) for m in DEFAULT_PROVIDER_PRESETS[preset_key]["models"]]
                        modified = True
                elif prov.provider_type in ("deepseek", "deepseek_web"):
                    cur_ids = {m.id for m in (prov.models or [])}
                    if cur_ids and cur_ids.issubset(legacy_ds_ids):
                        preset_key = "deepseek-web" if prov.provider_type == "deepseek_web" else "deepseek"
                        from agy_proxy.providers.models import ExternalModelConfig
                        prov.models = [ExternalModelConfig(**m) for m in DEFAULT_PROVIDER_PRESETS[preset_key]["models"]]
                        modified = True

            # If deepseek-web has no token, auto-detect from portable HAR paths if available
            if "deepseek-web" in self.providers and not self.providers["deepseek-web"].api_key:
                from agy_proxy.config import get_har_search_paths
                from agy_proxy.providers.deepseek_web import extract_deepseek_token_from_har
                for har_path in get_har_search_paths(["chat.deepseek.com.har"], ["*deepseek*.har"]):
                    if har_path.is_file():
                        tok, em, uid = extract_deepseek_token_from_har(str(har_path))
                        if tok:
                            self.providers["deepseek-web"].api_key = tok
                            self.providers["deepseek-web"].enabled = True
                            if em:
                                self.providers["deepseek-web"].name = f"DeepSeek Web ({em})"
                            modified = True
                            break

            if modified:
                self.save()
        else:
            # No file yet: start with an empty provider list (presets stay available in the Add dialog)
            self.providers = {}
            self.save()

        # Load routing settings
        if self.routing_path.exists():
            try:
                with open(self.routing_path, "r", encoding="utf-8") as f:
                    r_data = json.load(f)
                    self.routing_settings = RoutingSettings(**r_data)
            except Exception as e:
                logger.debug("Failed to load routing settings from %s: %s", self.routing_path, e)

        # Invalidate active instances
        self._instances.clear()

    def save(self) -> bool:
        """Persists provider configurations and routing settings to disk."""
        if os.environ.get("PYTEST_CURRENT_TEST") and self.config_path == PROVIDERS_FILE:
            logger.debug("Skipping write to live %s during pytest run", self.config_path)
            return False
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            data = {k: v.model_dump() for k, v in self.providers.items()}
            temp_file = self.config_path.with_suffix(".tmp")
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            temp_file.replace(self.config_path)

            # Save routing settings
            temp_r = self.routing_path.with_suffix(".tmp")
            with open(temp_r, "w", encoding="utf-8") as f:
                json.dump(self.routing_settings.model_dump(), f, indent=2, ensure_ascii=False)
            temp_r.replace(self.routing_path)

            return True
        except Exception as e:
            logger.error("Failed to save external providers to %s: %s", self.config_path, e)
            return False

    def get_provider_instance(self, provider_id: str) -> BaseExternalProvider | None:
        """Returns or instantiates the BaseExternalProvider for a given provider ID."""
        cfg = self.providers.get(provider_id)
        if not cfg or not cfg.enabled:
            return None
        if provider_id not in self._instances:
            self._instances[provider_id] = _create_provider_instance(cfg)
        return self._instances[provider_id]

    def add_or_update_provider(self, config: ExternalProviderConfig) -> None:
        """Adds or updates an external provider."""
        self.providers[config.id] = config
        if config.id in self._instances:
            # Recreate instance with new config
            self._instances.pop(config.id, None)
        self.save()

    def remove_provider(self, provider_id: str) -> bool:
        """Deletes an external provider."""
        if provider_id in self.providers:
            del self.providers[provider_id]
            self._instances.pop(provider_id, None)
            self.save()
            return True
        return False

    def toggle_provider(self, provider_id: str, enabled: bool | None = None) -> bool:
        """Toggles the enabled status of a provider."""
        if provider_id not in self.providers:
            return False
        if enabled is None:
            self.providers[provider_id].enabled = not self.providers[provider_id].enabled
        else:
            self.providers[provider_id].enabled = enabled
        self._instances.pop(provider_id, None)
        self.save()
        return True

    def is_external_model(self, model_name: str) -> bool:
        """Determines if a model name refers to an enabled external provider."""
        if not model_name:
            return False
        return self.resolve_model_with_effort(model_name) is not None

    def resolve_model_with_effort(
        self, model_name: str
    ) -> tuple[BaseExternalProvider, str, ExternalModelConfig | None, str | None] | None:
        """
        Resolves model name to (provider_instance, upstream_model_id, model_config, thinking_effort).
        Handles exact matches first, then strips universal thinking-effort suffixes
        (-low, -medium, -high, -xhigh, -minimal, -off) ONLY when the base model matches
        a configured enabled model on an external provider.
        Never hijacks Google AI Studio (aistudio/*) or Gemini Web (*-web) models.
        """
        if not model_name:
            return None
        clean = model_name.strip()
        from agy_proxy.models import (
            VALID_CLOUDCODE_MODELS,
            VALID_WEB_MODELS,
            is_aistudio_model,
            strip_thinking_effort_suffix,
        )
        if is_aistudio_model(clean):
            return None

        # Only reject Gemini Web models when NOT explicitly addressed to a configured external provider
        # (external providers like "deepseek-web" or "chatgpt-web" legitimately contain "-web" in their ID).
        _clean_no_gw = clean
        if _clean_no_gw.startswith("anthropic."):
            _clean_no_gw = _clean_no_gw[len("anthropic."):]
        elif _clean_no_gw.startswith("anthropic/") and "/" in _clean_no_gw[len("anthropic/"):]:
            _clean_no_gw = _clean_no_gw[len("anthropic/"):]
        has_ext_prefix = any(_clean_no_gw.startswith(f"{p_id}/") for p_id in self.providers)
        low_no_gw = _clean_no_gw.lower()
        if not has_ext_prefix and (
            low_no_gw in VALID_WEB_MODELS
            or low_no_gw.startswith(("web-", "web_", "web/", "web:"))
            or ("gemini" in low_no_gw and ("-web" in low_no_gw or "_web" in low_no_gw or "(web)" in low_no_gw or "[web]" in low_no_gw))
        ):
            return None

        def _try_resolve_exact(
            candidate: str,
            require_configured: bool = False,
        ) -> tuple[BaseExternalProvider, str, ExternalModelConfig | None, str | None] | None:
            # 1. Prefix match
            for p_id, p_cfg in self.providers.items():
                prefix = f"{p_id}/"
                if candidate.startswith(prefix):
                    upstream_id = candidate[len(prefix):]
                    instance = self.get_provider_instance(p_id)
                    if not instance:
                        return None
                    matched_model = next((m for m in p_cfg.models if m.id == upstream_id), None)
                    if matched_model is not None:
                        return instance, upstream_id, matched_model, None
                    # If not an exact configured model, check if upstream_id has a thinking suffix
                    # whose base model IS configured on this provider
                    base_up, up_effort = strip_thinking_effort_suffix(upstream_id)
                    if up_effort is not None and base_up != upstream_id:
                        base_matched = next(
                            (m for m in p_cfg.models if m.enabled and m.id == base_up),
                            None,
                        )
                        if base_matched is not None:
                            return instance, base_matched.id, base_matched, up_effort
                    if require_configured:
                        return None
                    return instance, upstream_id, None, None

            # 2. Exact match against configured models (skip if colliding with native Antigravity CloudCode models)
            if candidate not in VALID_CLOUDCODE_MODELS:
                for p_id, p_cfg in self.providers.items():
                    if not p_cfg.enabled:
                        continue
                    # Skip web scraper presets from hijacking standard OpenAI / Gemini compatibility aliases
                    if p_id in ("chatgpt-web-guest", "chatgpt-web", "gemini-web-guest") and candidate in (
                        "gpt-4o",
                        "gpt-4o-mini",
                        "o3-mini",
                        "chatgpt-4o-latest",
                        "gemini-2.0-flash-lite",
                        "gemini-flash-lite",
                    ):
                        continue
                    for m in p_cfg.models:
                        if m.enabled and (m.id == candidate or m.display_name == candidate or m.name == candidate):
                            instance = self.get_provider_instance(p_id)
                            if instance:
                                return instance, m.id, m, None
            return None

        def _resolve_with_gateway_prefixes(
            candidate: str,
            require_configured: bool = False,
        ) -> tuple[BaseExternalProvider, str, ExternalModelConfig | None, str | None] | None:
            res = _try_resolve_exact(candidate, require_configured=require_configured)
            if res is not None:
                return res
            if candidate.startswith("anthropic."):
                return _try_resolve_exact(candidate[len("anthropic."):], require_configured=require_configured)
            if candidate.startswith("anthropic/") and "/" in candidate[len("anthropic/"):]:
                return _try_resolve_exact(candidate[len("anthropic/"):], require_configured=require_configured)
            return None

        resolved = _resolve_with_gateway_prefixes(clean, require_configured=False)
        if resolved is not None:
            return resolved

        # Fallback: strip universal thinking-effort suffix and match configured base model
        base_candidate, effort = strip_thinking_effort_suffix(clean)
        if effort is not None and base_candidate != clean:
            base_resolved = _resolve_with_gateway_prefixes(base_candidate, require_configured=True)
            if base_resolved is not None:
                inst, up_id, m_cfg, _ = base_resolved
                return inst, up_id, m_cfg, effort

        return None

    def resolve_model(self, model_name: str) -> tuple[BaseExternalProvider, str, ExternalModelConfig | None] | None:
        """
        Resolves model name to (provider_instance, upstream_model_id, model_config).
        Handles formats:
        - "ollama/qwen2.5-coder:latest" -> provider: ollama, upstream: "qwen2.5-coder:latest"
        - "openrouter/deepseek/deepseek-r1" -> provider: openrouter, upstream: "deepseek/deepseek-r1"
        - "deepseek-chat" -> provider: deepseek, upstream: "deepseek-chat"
        - "deepseek/deepseek-reasoner-high" -> provider: deepseek, upstream: "deepseek-reasoner"
        """
        resolved = self.resolve_model_with_effort(model_name)
        if resolved is None:
            return None
        return resolved[0], resolved[1], resolved[2]

    def get_fallback_target(self) -> tuple[BaseExternalProvider, str, ExternalModelConfig | None] | None:
        """Returns the configured fallback provider and model if auto-failover is enabled."""
        if not self.routing_settings.auto_failover_enabled or not self.routing_settings.fallback_model:
            return None
        return self.resolve_model(self.routing_settings.fallback_model)

    def get_all_active_models(self, include_thinking_variants: bool = False) -> list[dict[str, Any]]:
        """Returns a list of all enabled external models formatted for catalog and IDE dropdowns."""
        from agy_proxy.models import strip_thinking_effort_suffix

        effort_labels = {
            "low": "Low",
            "medium": "Medium",
            "high": "High",
            "xhigh": "XHigh",
        }
        catalog: list[dict[str, Any]] = []
        for p_id, p_cfg in self.providers.items():
            if not p_cfg.enabled:
                continue
            for m in p_cfg.models:
                if not m.enabled:
                    continue
                # Unique composite ID for routing e.g. "ollama/qwen2.5-coder:32b"
                composite_id = f"{p_id}/{m.id}" if not m.id.startswith(f"{p_id}/") else m.id
                base_entry = {
                    "id": composite_id,
                    "raw_id": m.id,
                    "provider_id": p_id,
                    "provider_name": p_cfg.name,
                    "display_name": m.display_name,
                    "context_window": m.context_window,
                    "max_output_tokens": m.max_output_tokens,
                    "supports_tools": m.supports_tools,
                    "supports_thinking": m.supports_thinking,
                    "supports_vision": m.supports_vision,
                    "is_fallback": m.is_fallback,
                }
                catalog.append(base_entry)
                if include_thinking_variants and m.supports_thinking and p_cfg.provider_type != "deepseek_web":
                    _, existing_effort = strip_thinking_effort_suffix(m.id)
                    if existing_effort is None:
                        for effort in ("low", "medium", "high", "xhigh"):
                            lbl = effort_labels[effort]
                            catalog.append({
                                "id": f"{composite_id}-{effort}",
                                "raw_id": f"{m.id}-{effort}",
                                "base_model_id": composite_id,
                                "thinking_effort": effort,
                                "provider_id": p_id,
                                "provider_name": p_cfg.name,
                                "display_name": f"{m.display_name} — Thinking {lbl}",
                                "context_window": m.context_window,
                                "max_output_tokens": m.max_output_tokens,
                                "supports_tools": m.supports_tools,
                                "supports_thinking": True,
                                "supports_vision": m.supports_vision,
                                "is_fallback": False,
                            })
        catalog.sort(key=lambda e: (
            provider_rank(e["provider_id"], e["provider_name"]),
            str(e["provider_name"]).lower(),
        ))
        return catalog


# Display order shared by dashboard and Web Hub model list:
# Anthropic → OpenAI → DeepSeek → Local → OpenRouter → Groq → NVIDIA → custom
PROVIDER_ORDER: tuple[tuple[str, ...], ...] = (
    ("anthropic", "claude"),
    ("openai", "gpt"),
    ("deepseek",),
    ("mistral",),
    ("ollama", "lmstudio", "localai", "local"),
    ("openrouter",),
    ("groq",),
    ("nvidia",),
)


def provider_rank(provider_id: str, provider_name: str = "") -> int:
    key = f"{provider_id} {provider_name}".lower()
    for i, group in enumerate(PROVIDER_ORDER):
        if any(k in key for k in group):
            return i
    return len(PROVIDER_ORDER)


# Singleton manager instance
external_provider_manager = ExternalProviderManager()

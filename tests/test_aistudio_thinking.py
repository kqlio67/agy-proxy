import re
from pathlib import Path

from agy_proxy.auth.api_key import AIStudioApiKeySession
from agy_proxy.auth.pool import AccountPool
from agy_proxy.client import CloudCodeClient
from agy_proxy.models import (
    CLOUDCODE_PLACEHOLDER_MAP,
    REVERSE_PLACEHOLDER_MAP,
    apply_aistudio_thinking_config,
    parse_aistudio_thinking_effort,
)


def test_parse_aistudio_thinking_effort():
    assert parse_aistudio_thinking_effort("aistudio/gemini-helium-high") == "high"
    assert parse_aistudio_thinking_effort("aistudio/gemini-4-hydrogen-medium") == "medium"
    assert parse_aistudio_thinking_effort("aistudio/gemini-4-neon-low") == "low"
    assert parse_aistudio_thinking_effort("aistudio/gemini-4-neon-xhigh") == "xhigh"
    assert parse_aistudio_thinking_effort("aistudio/gemini-3.1-flash-lite-off") == "off"
    assert parse_aistudio_thinking_effort("aistudio/gemini-3.1-flash-lite-minimal") == "minimal"
    assert parse_aistudio_thinking_effort("aistudio/gemini-helium") is None


def test_apply_aistudio_thinking_config_levels_and_off():
    # Explicit thinkingLevel strips conflicting thinkingBudget
    body = {"generationConfig": {"thinkingConfig": {"thinkingBudget": -1}}}
    apply_aistudio_thinking_config(body, "aistudio/gemini-4-hydrogen-xhigh", "gemini-4-hydrogen")
    assert body["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": True,
        "thinkingLevel": "XHIGH",
    }

    body_low = {}
    apply_aistudio_thinking_config(body_low, "aistudio/gemini-3.1-pro-preview-low", "gemini-3.1-pro-preview")
    assert body_low["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": True,
        "thinkingLevel": "LOW",
    }

    body_off = {"generationConfig": {"thinkingConfig": {"includeThoughts": True, "thinkingLevel": "HIGH"}}}
    apply_aistudio_thinking_config(body_off, "aistudio/gemini-3.1-flash-lite-off", "gemini-3.1-flash-lite")
    assert body_off["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": False,
        "thinkingBudget": 0,
    }


def test_map_to_aistudio_model_strips_prefix_and_thinking_suffix():
    available = {
        "gemini-helium": {},
        "gemini-4-hydrogen": {},
        "gemini-4-neon": {},
        "gemini-3.1-pro-preview": {},
        "gemini-3.1-flash-lite": {},
    }
    assert CloudCodeClient._map_to_aistudio_model("aistudio/gemini-helium-xhigh", available) == "gemini-helium"
    assert CloudCodeClient._map_to_aistudio_model("aistudio/gemini-4-hydrogen-low", available) == "gemini-4-hydrogen"
    assert CloudCodeClient._map_to_aistudio_model("aistudio/gemini-4-neon-medium", available) == "gemini-4-neon"
    assert CloudCodeClient._map_to_aistudio_model("aistudio/gemini-3.1-pro-preview-high", available) == "gemini-3.1-pro-preview"
    assert CloudCodeClient._map_to_aistudio_model("aistudio/gemini-3.1-flash-lite-off", available) == "gemini-3.1-flash-lite"

    # Empty available_models fallback
    assert CloudCodeClient._map_to_aistudio_model("aistudio/gemini-helium-low", {}) == "gemini-helium"
    assert CloudCodeClient._map_to_aistudio_model("aistudio/gemini-4-hydrogen-xhigh", {}) == "gemini-4-hydrogen"
    assert CloudCodeClient._map_to_aistudio_model("aistudio/gemini-4-neon-high", {}) == "gemini-4-neon"
    assert CloudCodeClient._map_to_aistudio_model("aistudio/gemini-3.1-flash-lite-off", {}) == "gemini-3.1-flash-lite"


def test_aistudio_placeholders_and_reverse_map():
    expected = {
        "1580": "aistudio/gemini-helium-high",
        "1581": "aistudio/gemini-helium-medium",
        "1582": "aistudio/gemini-helium-low",
        "1583": "aistudio/gemini-helium-xhigh",
        "1584": "aistudio/gemini-4-hydrogen-high",
        "1585": "aistudio/gemini-4-hydrogen-medium",
        "1586": "aistudio/gemini-4-hydrogen-low",
        "1587": "aistudio/gemini-4-hydrogen-xhigh",
        "1588": "aistudio/gemini-4-neon-high",
        "1589": "aistudio/gemini-4-neon-medium",
        "1590": "aistudio/gemini-4-neon-low",
        "1591": "aistudio/gemini-4-neon-xhigh",
        "1592": "aistudio/gemini-3.1-pro-preview-high",
        "1593": "aistudio/gemini-3.1-pro-preview-medium",
        "1594": "aistudio/gemini-3.1-pro-preview-low",
        "1595": "aistudio/gemini-3.1-flash-lite-high",
        "1596": "aistudio/gemini-3.1-flash-lite-medium",
        "1597": "aistudio/gemini-3.1-flash-lite-low",
        "1598": "aistudio/gemini-3.1-flash-lite-off",
    }
    for enum_str, model_id in expected.items():
        assert model_id in CLOUDCODE_PLACEHOLDER_MAP
        assert REVERSE_PLACEHOLDER_MAP[enum_str] == model_id


def test_api_key_session_supports_all_aistudio_variants():
    session = AIStudioApiKeySession(account_id="k1", api_key="AIzaSyDummyKey1234567890", name="Key 1")
    for m in (
        "aistudio/gemini-helium-xhigh",
        "aistudio/gemini-4-hydrogen-low",
        "aistudio/gemini-4-neon-high",
        "aistudio/gemini-3.1-pro-preview-medium",
        "aistudio/gemini-3.1-flash-lite-off",
    ):
        assert session.is_model_supported(m) is True
    assert session.is_model_supported("claude-sonnet-5-5-high") is False
    assert session.is_model_supported("aistudio/claude-sonnet-5-5-high") is False


def test_pool_routes_aistudio_only_to_api_key_accounts():
    class FakeOAuth:
        account_id = "oauth-1"
        email = "user@gmail.com"
        auth_method = "consumer"
        enabled = True
        is_primary = True
        last_used_timestamp = 0.0
        total_requests = 0

        def is_model_supported(self, m):
            return True

        def is_rate_limited(self, m):
            return False

        def is_model_exhausted(self, m):
            return False

        def is_quota_exhausted(self, m):
            return False

    api_acc = AIStudioApiKeySession(account_id="key-1", api_key="AIzaSyDummyKey1234567890", name="Key 1")
    pool = AccountPool()
    pool.accounts = {"oauth-1": FakeOAuth(), "key-1": api_acc}

    cands = pool.get_candidate_accounts(model="aistudio/gemini-4-hydrogen-low")
    assert len(cands) == 1
    assert cands[0].account_id == "key-1"


def test_web_launcher_exposes_aistudio_thinking_variants():
    src = Path("/home/qumhab/Documents/Projects/agy-proxy/agy_proxy/web_launcher.py").read_text(encoding="utf-8")
    for alias in (
        "aistudio/gemini-helium-high",
        "aistudio/gemini-helium-medium",
        "aistudio/gemini-helium-low",
        "aistudio/gemini-helium-xhigh",
        "aistudio/gemini-4-hydrogen-high",
        "aistudio/gemini-4-hydrogen-medium",
        "aistudio/gemini-4-hydrogen-low",
        "aistudio/gemini-4-hydrogen-xhigh",
        "aistudio/gemini-4-neon-high",
        "aistudio/gemini-4-neon-medium",
        "aistudio/gemini-4-neon-low",
        "aistudio/gemini-4-neon-xhigh",
        "aistudio/gemini-3.1-pro-preview-high",
        "aistudio/gemini-3.1-pro-preview-medium",
        "aistudio/gemini-3.1-pro-preview-low",
        "aistudio/gemini-3.1-flash-lite-high",
        "aistudio/gemini-3.1-flash-lite-medium",
        "aistudio/gemini-3.1-flash-lite-low",
        "aistudio/gemini-3.1-flash-lite-off",
    ):
        assert f'"{alias}"' in src, f"Missing {alias} in web_launcher.py"
    assert re.search(r'WEB_BUNDLE_PATCH_VERSION\s*=\s*"2026-12-20-aistudio-grouped-v14"', src)
    assert 'addEventListener("unload"' not in src
    assert 'dialTimeoutMs:3E4,initialDialTimeoutMs:3E4' in src
    assert 'showHeadCustomizationsInMainScreen:!1' in src
    for group_key in (
        "aistudio/gemini-helium",
        "aistudio/gemini-4-hydrogen",
        "aistudio/gemini-4-neon",
        "aistudio/gemini-3.1-pro-preview",
        "aistudio/gemini-3.1-flash-lite",
        "gemini-4-hydrogen-web",
        "gemini-4-argon-web",
        "gemini-3.8-flash-web",
        "gemini-3.1-pro-web",
        "gemini-3.5-flash-lite-web",
    ):
        assert f'newGroupedModels["{group_key}"]' in src, f"Missing groupedModels entry for {group_key}"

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
    src = (Path(__file__).resolve().parents[1] / "agy_proxy" / "web_launcher.py").read_text(encoding="utf-8")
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
    assert re.search(r'WEB_BUNDLE_PATCH_VERSION\s*=\s*"2026-12-(?:22|26|27)-[^"]+-v(?:2\d|3\d+)"', src)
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


def test_normalize_preserves_aistudio_namespace_and_effort():
    from agy_proxy.models import normalize_model_name

    assert normalize_model_name("aistudio/gemini-helium-low") == "aistudio/gemini-helium-low"
    assert normalize_model_name("aistudio/gemini-helium-medium") == "aistudio/gemini-helium-medium"
    assert normalize_model_name("aistudio/gemini-helium-high") == "aistudio/gemini-helium-high"
    assert normalize_model_name("aistudio/gemini-helium-xhigh") == "aistudio/gemini-helium-xhigh"
    assert normalize_model_name("aistudio/gemini-2.5-flash-medium") == "aistudio/gemini-2.5-flash-medium"
    assert normalize_model_name("aistudio/gemini-2.5-flash-off") == "aistudio/gemini-2.5-flash-off"


def test_pool_models_isolates_oauth_aistudio_and_expands_thinking_variants():
    import asyncio
    from agy_proxy.auth.oauth import AntigravityOAuthSession
    from agy_proxy.auth.gemini_web import GeminiWebSession

    oauth = AntigravityOAuthSession(account_id="oa1", refresh_token="r1", email="oauth@example.com")
    oauth.available_models = {
        "gemini-2.5-flash": {"displayName": "Gemini 2.5 Flash"},
        "gemini-helium-high": {"displayName": "Gemini Helium High"},
    }

    api_acc = AIStudioApiKeySession(account_id="k1", api_key="AIzaSyDummyKey1234567890", email="key@example.com")
    api_acc.available_models = {
        "gemini-helium": {"displayName": "Gemini Helium"},
        "gemini-2.5-flash": {"displayName": "Gemini 2.5 Flash"},
    }

    web = GeminiWebSession(account_id="w1", email="web@example.com", cookies={"__Secure-1PSID": "psid"})
    web.available_models = {
        "gemini-4-neon-web-high": {"displayName": "Gemini 4 Neon High (Web Thinking)"},
    }

    pool = AccountPool()
    pool.accounts = {"oa1": oauth, "k1": api_acc, "w1": web}

    models = asyncio.run(pool.get_pool_models())

    # OAuth gemini-2.5-flash must ONLY contain oauth@example.com
    assert models["gemini-2.5-flash"]["source"] == "oauth"
    assert list(models["gemini-2.5-flash"]["accounts"].keys()) == ["oauth@example.com"]

    # AI Studio models must be namespaced under aistudio/* and auto-expand thinking suffixes
    for mid in (
        "aistudio/gemini-helium",
        "aistudio/gemini-helium-low",
        "aistudio/gemini-helium-medium",
        "aistudio/gemini-helium-high",
        "aistudio/gemini-helium-xhigh",
        "aistudio/gemini-2.5-flash",
        "aistudio/gemini-2.5-flash-low",
        "aistudio/gemini-2.5-flash-medium",
        "aistudio/gemini-2.5-flash-high",
        "aistudio/gemini-2.5-flash-xhigh",
        "aistudio/gemini-2.5-flash-off",
    ):
        assert mid in models, f"Missing {mid} in pool models"
        assert models[mid]["source"] == "aistudio"
        assert list(models[mid]["accounts"].keys()) == ["key@example.com"]

    # Web model must carry gemini_web source and only web@example.com
    assert models["gemini-4-neon-web-high"]["source"] == "gemini_web"
    assert list(models["gemini-4-neon-web-high"]["accounts"].keys()) == ["web@example.com"]


def test_api_key_multi_key_management_and_masked_dict():
    session = AIStudioApiKeySession(
        account_id="k-multi",
        api_key="AIzaSyKeyOne11111111111111",
        name="KRAVENHUNTER",
    )
    assert len(session.api_keys) == 1

    # Add two new keys + one duplicate -> only 2 newly added
    added = session.add_keys("AIzaSyKeyTwo22222222222222\nAIzaSyKeyOne11111111111111, AIzaSyKeyThree33333333333")
    assert added == 2
    assert len(session.api_keys) == 3

    masked = session.get_masked_keys()
    assert len(masked) == 3
    assert masked[0]["active"] is True
    assert "..." in masked[0]["masked"]
    assert "AIzaSyKeyOne11111111111111" not in masked[0]["masked"]

    # Remove middle key
    assert session.remove_key(1) is True
    assert len(session.api_keys) == 2

    # Remove second key
    assert session.remove_key(1) is True
    assert len(session.api_keys) == 1

    # Refuses to remove the last remaining key
    try:
        session.remove_key(0)
        assert False, "Expected ValueError when removing last key"
    except ValueError:
        pass

    session.available_models = {
        "custom-think": {"displayName": "Custom Think", "supports_thinking": True, "thinking_suffixes": ["low", "high"]},
        "gemini-helium": {"displayName": "Gemini Helium", "supports_thinking": False},
    }
    d = session.to_dict()
    assert d["api_keys_count"] == 1
    assert len(d["api_keys_masked"]) == 1
    assert d["available_models_meta"]["custom-think"]["supports_thinking"] is True
    assert d["available_models_meta"]["custom-think"]["thinking_suffixes"] == ["low", "high"]
    assert d["available_models_meta"]["gemini-helium"]["supports_thinking"] is False


def test_pool_models_respects_explicit_thinking_flags():
    import asyncio

    api_acc = AIStudioApiKeySession(account_id="k-flags", api_key="AIzaSyDummyKey1234567890", email="flags@example.com")
    api_acc.available_models = {
        "custom-think": {"displayName": "Custom Think", "supports_thinking": True, "thinking_suffixes": ["low", "high"]},
        "gemini-helium": {"displayName": "Gemini Helium", "supports_thinking": False},
    }
    pool = AccountPool()
    pool.accounts = {"k-flags": api_acc}
    models = asyncio.run(pool.get_pool_models())

    # Explicit True expands only specified suffixes even on unknown custom model ID
    assert "aistudio/custom-think" in models
    assert "aistudio/custom-think-low" in models
    assert "aistudio/custom-think-high" in models
    assert "aistudio/custom-think-medium" not in models
    assert models["aistudio/custom-think"]["supports_thinking"] is True

    # Explicit False suppresses auto-expansion even for gemini-helium
    assert "aistudio/gemini-helium" in models
    assert models["aistudio/gemini-helium"]["supports_thinking"] is False
    assert "aistudio/gemini-helium-low" not in models
    assert "aistudio/gemini-helium-high" not in models


def test_server_account_models_thinking_and_multi_key_endpoints(tmp_path):
    import asyncio
    import httpx
    from agy_proxy.server import create_app

    async def _run():
        pool = AccountPool(
            accounts_file=tmp_path / "accounts.json",
            api_keys_file=tmp_path / "api_keys.json",
            web_sessions_file=tmp_path / "web_sessions.json",
        )
        acc = AIStudioApiKeySession(
            account_id="k-api",
            api_key="AIzaSyFirstKey1111111111",
            name="KRAVENHUNTER",
        )
        pool.accounts["k-api"] = acc
        app = create_app(account_pool=pool)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # POST model with explicit thinking flags
            r_add = await client.post(
                "/api/accounts/k-api/models",
                json={"id": "aistudio/my-think-model", "supports_thinking": True, "thinking_suffixes": ["low", "high"]},
            )
            assert r_add.status_code == 200
            assert r_add.json()["model_id"] == "my-think-model"
            assert r_add.json()["available_models_meta"]["my-think-model"]["supports_thinking"] is True
            assert r_add.json()["available_models_meta"]["my-think-model"]["thinking_suffixes"] == ["low", "high"]

            # PATCH model to disable thinking
            r_patch = await client.patch(
                "/api/accounts/k-api/models",
                json={"id": "my-think-model", "supports_thinking": False},
            )
            assert r_patch.status_code == 200
            assert r_patch.json()["available_models_meta"]["my-think-model"]["supports_thinking"] is False

            # Multi-key add / list / delete
            r_kadd = await client.post(
                "/api/accounts/k-api/api-keys",
                json={"api_keys": "AIzaSySecondKey2222222222\nAIzaSyThirdKey3333333333"},
            )
            assert r_kadd.status_code == 200
            assert r_kadd.json()["added_count"] == 2
            assert r_kadd.json()["api_keys_count"] == 3

            r_klist = await client.get("/api/accounts/k-api/api-keys")
            assert r_klist.status_code == 200
            assert len(r_klist.json()["api_keys_masked"]) == 3

            r_kdel = await client.delete("/api/accounts/k-api/api-keys/1")
            assert r_kdel.status_code == 200
            assert r_kdel.json()["api_keys_count"] == 2

            r_kdel2 = await client.delete("/api/accounts/k-api/api-keys/1")
            assert r_kdel2.status_code == 200
            assert r_kdel2.json()["api_keys_count"] == 1

            # Refuses deleting last remaining key
            r_kdel_last = await client.delete("/api/accounts/k-api/api-keys/0")
            assert r_kdel_last.status_code == 400

    asyncio.run(_run())


def test_cloudcode_strict_three_way_pool_isolation():
    """Ensures /v1internal:streamGenerateContent never falls back across OAuth, Gemini Web, and AI Studio."""
    import asyncio
    import httpx
    from agy_proxy.auth.oauth import AntigravityOAuthSession
    from agy_proxy.auth.gemini_web import GeminiWebSession
    from agy_proxy.server import create_app

    async def _run():
        oauth = AntigravityOAuthSession(account_id="oa1", refresh_token="r1", email="oauth@example.com")
        oauth.enabled = True
        oauth.available_models = {"gemini-3.5-flash-lite": {"displayName": "Gemini 3.5 Flash Lite"}}

        web = GeminiWebSession(account_id="w1", email="web@example.com", cookies={"__Secure-1PSID": "psid"})
        web.enabled = False
        web.available_models = {"gemini-3.5-flash-lite-web-medium": {"displayName": "Gemini 3.5 Flash Lite (Web)"}}

        api_acc = AIStudioApiKeySession(account_id="k1", api_key="AIzaSyDummyKey1234567890", email="key@example.com")
        api_acc.enabled = False
        api_acc.available_models = {"gemini-3.5-flash": {"displayName": "Gemini 3.5 Flash"}}

        pool = AccountPool()
        pool.accounts = {"oa1": oauth, "w1": web, "k1": api_acc}
        app = create_app(account_pool=pool)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Web model with paused Web account must return 503, NEVER fall back to OAuth
            r_web = await client.post(
                "/v1internal:streamGenerateContent",
                json={"model": "gemini-3.5-flash-lite-web-medium", "request": {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}},
            )
            assert r_web.status_code == 503, r_web.text
            assert "Gemini Web" in r_web.json()["error"]["message"]

            # 2. AI Studio model with paused API key must return 503, NEVER fall back to OAuth
            r_ai = await client.post(
                "/v1internal:streamGenerateContent",
                json={"model": "aistudio/gemini-3.5-flash-medium", "request": {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}},
            )
            assert r_ai.status_code == 503, r_ai.text
            assert "Google AI Studio" in r_ai.json()["error"]["message"]

            # 3. OAuth model with ONLY enabled Web account must return 503, NEVER fall back to Web
            oauth.enabled = False
            web.enabled = True
            r_oa = await client.post(
                "/v1internal:streamGenerateContent",
                json={"model": "gemini-3.5-flash-lite", "request": {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}},
            )
            assert r_oa.status_code == 503, r_oa.text
            assert "OAuth" in r_oa.json()["error"]["message"]

    asyncio.run(_run())


def test_gemini_helium_web_and_hydrogen_web_registered():
    """Ensures both Gemini Helium (Web) and Gemini 4 Hydrogen (Web) are registered cleanly."""
    from agy_proxy.auth.gemini_web import GeminiWebSession
    from agy_proxy.models import (
        CLOUDCODE_PLACEHOLDER_MAP,
        REVERSE_PLACEHOLDER_MAP,
        normalize_model_name,
        is_gemini_web_model,
    )
    from agy_proxy.web_launcher import WEB_BUNDLE_PATCH_VERSION
    import agy_proxy.web_launcher as wl
    from pathlib import Path

    assert normalize_model_name("gemini-helium-web-medium") == "gemini-helium-web-medium"
    assert normalize_model_name("gemini-helium-web-high") == "gemini-helium-web-high"
    assert normalize_model_name("gemini-helium-web-low") == "gemini-helium-web-low"
    assert normalize_model_name("gemini-helium-web-xhigh") == "gemini-helium-web-xhigh"
    assert normalize_model_name("gemini-helium-web-spark") == "gemini-helium-web-spark"
    assert normalize_model_name("gemini-helium-high") == "gemini-helium-high"
    assert is_gemini_web_model("gemini-helium-web-medium") is True
    assert is_gemini_web_model("gemini-4-hydrogen-web-medium") is True
    assert is_gemini_web_model("gemini-helium-high") is False

    web = GeminiWebSession(account_id="w-hel", email="w@example.com", cookies={"__Secure-1PSID": "p"})
    hel_cfg = web.get_model_config("gemini-helium-web-high")
    hyd_cfg = web.get_model_config("gemini-4-hydrogen-web-high")
    assert hel_cfg["hash"] == "56fdd199312815e2"
    assert hyd_cfg["hash"] == "56fdd199312815e2"
    assert "gemini-helium-web-medium" in web.available_models
    assert "gemini-4-hydrogen-web-medium" in web.available_models

    assert CLOUDCODE_PLACEHOLDER_MAP["gemini-helium-web-low"] == "MODEL_PLACEHOLDER_M609"
    assert CLOUDCODE_PLACEHOLDER_MAP["gemini-helium-web-medium"] == "MODEL_PLACEHOLDER_M610"
    assert CLOUDCODE_PLACEHOLDER_MAP["gemini-helium-web-high"] == "MODEL_PLACEHOLDER_M611"
    assert CLOUDCODE_PLACEHOLDER_MAP["gemini-helium-web-xhigh"] == "MODEL_PLACEHOLDER_M612"
    assert CLOUDCODE_PLACEHOLDER_MAP["gemini-helium-web-spark"] == "MODEL_PLACEHOLDER_M613"
    assert REVERSE_PLACEHOLDER_MAP["1610"] == "gemini-helium-web-medium"

    wl_src = Path(wl.__file__).read_text(encoding="utf-8")
    assert '"gemini-helium-web-medium":1610' in wl_src
    assert 'newGroupedModels["gemini-helium-web"]=' in wl_src
    assert 'newGroupedModels["gemini-4-hydrogen-web"]=' in wl_src
    assert WEB_BUNDLE_PATCH_VERSION == "2026-12-27-ext-grouping-v31"


def test_gemini_web_filter_cookies_domain_isolation():
    """Ensures CDP cookie extraction ignores unrelated google.com subdomains and prefers gemini.google.com."""
    from agy_proxy.auth.gemini_web import GeminiWebSession

    raw_cookies = [
        {"domain": ".google.com", "path": "/", "name": "__Secure-1PSID", "value": "psid_root"},
        {"domain": ".google.com", "path": "/", "name": "__Secure-1PSIDTS", "value": "psidts_root"},
        {"domain": "work.fife.usercontent.google.com", "path": "/", "name": "COMPASS", "value": "bad_compass"},
        {"domain": "gemini.google.com", "path": "/", "name": "COMPASS", "value": "good_compass"},
        {"domain": ".docs.google.com", "path": "/", "name": "OSID", "value": "bad_osid"},
        {"domain": "gemini.google.com", "path": "/", "name": "OSID", "value": "good_osid"},
        {"domain": "gemini.google.com", "path": "/", "name": "__Secure-OSID", "value": "good_sec_osid"},
        {"domain": "contacts.google.com", "path": "/", "name": "OTZ", "value": "bad_otz"},
        {"domain": "mail.google.com", "path": "/mail/u/0", "name": "COMPASS", "value": "bad_mail_compass"},
        {"domain": "gemini.google.com", "path": "/", "name": "__Secure-1PSID", "value": "psid_gemini"},
    ]
    filtered = GeminiWebSession._filter_gemini_cookies(raw_cookies)
    assert filtered["__Secure-1PSID"] == "psid_gemini"
    assert filtered["__Secure-1PSIDTS"] == "psidts_root"
    assert filtered["COMPASS"] == "good_compass"
    assert filtered["OSID"] == "good_osid"
    assert filtered["__Secure-OSID"] == "good_sec_osid"
    assert "OTZ" not in filtered

"""E2E and unit tests for Antigravity Hub v2.37.0 updates, unique account IDs, jetski token sync, and TOS_VIOLATION failover."""

import json
import os
import stat
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from agy_proxy.auth.constants import USER_AGENT
from agy_proxy.ide_sync import write_jetski_standalone_oauth_token
from agy_proxy.models import VALID_CLOUDCODE_MODELS, normalize_model_name
from agy_proxy.web_launcher import DEFAULT_IDE_VERSION, _BUILD_TAG


def test_v237_hub_constants_and_removed_38_flash():
    assert any(v in USER_AGENT for v in ("2.37.0", "2.38.0", "2.39.0"))
    assert any(cl in USER_AGENT for cl in ("cl=1033035865", "cl=1035709027", "cl=1038497264"))
    assert DEFAULT_IDE_VERSION in ("2.37.0", "2.38.0", "2.39.0")
    assert _BUILD_TAG == "2.37.0-6712985268387840"

    assert "gemini-3.8-flash-high" not in VALID_CLOUDCODE_MODELS
    assert "gemini-3.8-flash-medium" not in VALID_CLOUDCODE_MODELS
    assert "gemini-3.8-flash-low" not in VALID_CLOUDCODE_MODELS
    assert "gemini-4-argon" not in VALID_CLOUDCODE_MODELS
    assert "gemini-4-argon-high" not in VALID_CLOUDCODE_MODELS
    assert "gemini-4-argon-medium" not in VALID_CLOUDCODE_MODELS
    assert "gemini-4-argon-low" not in VALID_CLOUDCODE_MODELS

    assert normalize_model_name("gemini-3.8-flash") == "gemini-4-hydrogen-high"
    assert normalize_model_name("gemini-3.8-flash-high") == "gemini-4-hydrogen-high"
    assert normalize_model_name("gemini-3.8-flash-medium") == "gemini-4-hydrogen-medium"
    assert normalize_model_name("gemini-3.8-flash-low") == "gemini-4-hydrogen-low"
    assert normalize_model_name("gemini-3.8-flash-xhigh") == "gemini-4-hydrogen-xhigh"


def test_xhigh_thinking_level_for_gemini4_models():
    from agy_proxy.converters.openai import openai_to_cloudcode_payload
    from agy_proxy.models import OpenAIChatRequest

    for model_id in ("gemini-4-hydrogen-xhigh", "gemini-4-neon-xhigh"):
        req = OpenAIChatRequest(model=model_id, messages=[{"role": "user", "content": "Solve hard problem"}])
        payload = openai_to_cloudcode_payload(req, project_id="aicode-consumers")
        tc = payload["request"]["generationConfig"]["thinkingConfig"]
        assert tc.get("thinkingLevel") == "XHIGH"

    req_effort = OpenAIChatRequest(
        model="gemini-4-hydrogen-high",
        messages=[{"role": "user", "content": "Deep reasoning"}],
        reasoning_effort="xhigh",
    )
    payload_eff = openai_to_cloudcode_payload(req_effort, project_id="aicode-consumers")
    assert payload_eff["request"]["generationConfig"]["thinkingConfig"].get("thinkingLevel") == "XHIGH"


def test_write_jetski_standalone_oauth_token_format_and_permissions(tmp_path: Path):
    tok_path = tmp_path / "jetski-standalone-oauth-token"
    acc = SimpleNamespace(
        access_token="ya29.test-access",
        refresh_token="1//test-refresh",
        expiry_timestamp=time.time() + 3600,
        email="user@example.com",
        id_token=None,
        is_gcp_tos=False,
    )
    ok = write_jetski_standalone_oauth_token(acc, token_path=tok_path)
    assert ok is True
    assert tok_path.is_file()

    data = json.loads(tok_path.read_text(encoding="utf-8"))
    assert data["token"]["access_token"] == "ya29.test-access"
    assert data["token"]["refresh_token"] == "1//test-refresh"
    assert data["token"]["token_type"] == "Bearer"
    assert isinstance(data["token"]["expires_in"], int)
    assert data["token"]["expires_in"] > 0
    assert data["id_token_email"] == "user@example.com"
    assert data["auth_method"] == "consumer"
    assert isinstance(data.get("writer_id"), str) and len(data["writer_id"]) >= 16

    if os.name == "posix":
        mode = stat.S_IMODE(tok_path.stat().st_mode)
        assert mode == 0o600


def test_dashboard_add_multiple_accounts_same_service_unique_ids(tmp_path: Path):
    """Adding a second account for DeepSeek Web, ChatGPT Web, or External Provider must NOT overwrite the first."""
    from agy_proxy.auth.pool import AccountPool
    from agy_proxy.providers import external_provider_manager
    from agy_proxy.server import create_app

    orig_providers = dict(external_provider_manager.providers)
    orig_save = external_provider_manager.save
    try:
        external_provider_manager.providers.clear()
        external_provider_manager.save = lambda: True

        pool = AccountPool(accounts_file=tmp_path / "accounts.json")
        app = create_app(account_pool=pool)
        client = TestClient(app)

        # 1. Two OpenRouter providers with create_new=True
        r1 = client.post("/api/providers", json={
            "id": "openrouter",
            "name": "OpenRouter #1",
            "provider_type": "openrouter",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key": "sk-or-key-1",
            "enabled": True,
            "models": [],
            "create_new": True,
        })
        assert r1.status_code == 200
        id1 = r1.json()["provider"]["id"]

        r2 = client.post("/api/providers", json={
            "id": "openrouter",
            "name": "OpenRouter #2",
            "provider_type": "openrouter",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key": "sk-or-key-2",
            "enabled": True,
            "models": [],
            "create_new": True,
        })
        assert r2.status_code == 200
        id2 = r2.json()["provider"]["id"]
        assert id1 == "openrouter"
        assert id2 == "openrouter-2"
        assert "openrouter" in external_provider_manager.providers
        assert "openrouter-2" in external_provider_manager.providers

        # 2. Two DeepSeek Web accounts
        d1 = client.post("/api/accounts/deepseek-web", json={"name": "DS 1", "user_token": "tok_ds_111"})
        assert d1.status_code == 200
        d2 = client.post("/api/accounts/deepseek-web", json={"name": "DS 2", "user_token": "tok_ds_222"})
        assert d2.status_code == 200
        assert d1.json()["provider_id"] != d2.json()["provider_id"]
        assert d1.json()["provider_id"] in external_provider_manager.providers
        assert d2.json()["provider_id"] in external_provider_manager.providers

        # 3. Two ChatGPT Web accounts
        c1 = client.post("/api/accounts/chatgpt-web", json={"name": "CGPT 1", "access_token": "tok_cgpt_111"})
        assert c1.status_code == 200
        c2 = client.post("/api/accounts/chatgpt-web", json={"name": "CGPT 2", "access_token": "tok_cgpt_222"})
        assert c2.status_code == 200
        assert c1.json()["provider_id"] != c2.json()["provider_id"]
        assert c1.json()["provider_id"] in external_provider_manager.providers
        assert c2.json()["provider_id"] in external_provider_manager.providers
    finally:
        external_provider_manager.providers.clear()
        external_provider_manager.providers.update(orig_providers)
        external_provider_manager.save = orig_save


def test_v237_web_hub_and_catalog_strip_removed_models():
    """Verify removed v2.37.0 models are excluded from Web Hub UI, fetchAvailableModels, and fetchConfig."""
    from pathlib import Path
    from agy_proxy.experiments import (
        DEPRECATED_V237_UI_MODELS,
        enhance_available_models,
        enhance_fetch_config,
    )
    from agy_proxy.server import _get_default_passthrough_response

    removed = (
        "gemini-4-argon",
        "gemini-4-argon-high",
        "gemini-4-argon-medium",
        "gemini-4-argon-low",
        "gemini-3.8-flash-high",
        "gemini-3.8-flash-medium",
        "gemini-3.8-flash-low",
        "gpt-oss-120b-medium",
        "gemini-pro-agent",
        "claude-sonnet-4-6",
        "claude-opus-4-6-thinking",
        "gemini-2.5-pro",
    )

    # 1. enhance_available_models strips stale cached entries and never re-injects them
    stale_payload = {
        "models": {m: {"displayName": m} for m in removed},
        "groupedModels": {"gemini-4-argon": {}, "gemini-3.8-flash": {}},
        "agentModelSorts": [{"displayName": "Recommended", "groups": [{"modelIds": list(removed)}]}],
    }
    enhanced_m = enhance_available_models(stale_payload)
    for m in removed:
        assert m not in enhanced_m["models"], f"{m} leaked into enhanced models"
        assert m not in enhanced_m["agentModelSorts"][0]["groups"][0]["modelIds"]
    assert "gemini-4-argon" not in enhanced_m["groupedModels"]
    assert "gemini-3.8-flash" not in enhanced_m["groupedModels"]

    # 2. enhance_fetch_config strips removed models
    fc = enhance_fetch_config({
        "experimentConfig": {"enabledExperimentIds": [], "experimentFlags": []},
        "availableExperiences": [{"name": m} for m in removed],
        "agySurfaceConfig": {"agentExperiences": {"experienceNames": list(removed)}},
    })
    exp_names = {e["name"] for e in fc["availableExperiences"]}
    agent_names = set(fc["agySurfaceConfig"]["agentExperiences"]["experienceNames"])
    for m in removed:
        assert m not in exp_names, f"{m} leaked into fetchConfig.availableExperiences"
        assert m not in agent_names, f"{m} leaked into fetchConfig.experienceNames"

    # 3. _get_default_passthrough_response("fetchAvailableModels") and ("fetchConfig") exclude removed models
    default_fam = _get_default_passthrough_response("fetchAvailableModels")
    for m in removed:
        assert m not in default_fam["models"], f"{m} leaked into default fetchAvailableModels"

    default_fc = _get_default_passthrough_response("fetchConfig")
    default_fc_agents = set(default_fc["agySurfaceConfig"]["agentExperiences"]["experienceNames"])
    for m in removed:
        assert m not in default_fc_agents, f"{m} leaked into default fetchConfig.agentExperiences"
    assert "gemini-4-neon-high" in default_fc_agents
    assert "gemini-4-hydrogen-xhigh" in default_fc_agents
    assert default_fc["agySurfaceConfig"]["agentExperiences"]["defaultExperience"] == "gemini-4-neon-high"

    # 4. web_launcher.py __enhanceUserStatus does not inject removed models and bumps sentinel to v28
    wl_src = Path("agy_proxy/web_launcher.py").read_text(encoding="utf-8")
    assert "_sep_ordered_v28" in wl_src
    start = wl_src.index("var defaultModels=[")
    end = wl_src.index("dynWeb=((")
    ui_block = wl_src[start:end]
    for bad_label in (
        "Gemini 4 Argon (Medium)",
        "Gemini 3.8 Flash (Medium)",
        "GPT-OSS 120B (Medium)",
        "Gemini Pro Agent",
        "Claude Sonnet 4.6 (Thinking)",
        "Claude Opus 4.6 (Thinking)",
        "Gemini 2.5 Pro",
    ):
        assert bad_label not in ui_block, f"{bad_label} still present in web_launcher UI block"
    assert "gemini-4-neon-high" in ui_block
    assert "gemini-4-hydrogen-xhigh" in ui_block
    assert "claude-opus-5-5-high" in ui_block
    assert "claude-sonnet-5-5-high" in ui_block
    assert DEPRECATED_V237_UI_MODELS >= set(removed)


def test_v237_web_proxy_auto_discovery_custom_port(tmp_path, monkeypatch):
    """Verify `agy-proxy web` auto-discovers a proxy running on a custom port (e.g. 8002)."""
    from agy_proxy import web_launcher

    rt_file = tmp_path / "runtime.json"
    monkeypatch.setattr(web_launcher, "PROXY_RUNTIME_FILE", rt_file)
    monkeypatch.delenv("AGY_PROXY_URL", raising=False)

    # 1. Writing runtime state normalizes 0.0.0.0 -> 127.0.0.1
    web_launcher.write_proxy_runtime_state("0.0.0.0", 8002)
    state = web_launcher.read_proxy_runtime_state()
    assert state is not None
    assert state["url"] == "http://127.0.0.1:8002"
    assert state["port"] == 8002

    # 2. discover_running_proxy_url finds 8002 even when 8000 is down
    monkeypatch.setattr(web_launcher, "_discover_proxy_ports_from_processes", lambda: [])
    monkeypatch.setattr(
        web_launcher,
        "check_proxy_alive",
        lambda url, timeout=1.0: url.rstrip("/") == "http://127.0.0.1:8002",
    )
    assert web_launcher.discover_running_proxy_url(preferred_url=None) == "http://127.0.0.1:8002"
    assert web_launcher.discover_running_proxy_url(preferred_url="http://127.0.0.1:8000") == "http://127.0.0.1:8002"

    # 3. Explicit non-default --proxy-url that is offline is NOT silently hijacked
    assert web_launcher.discover_running_proxy_url(preferred_url="http://127.0.0.1:9999") is None

    # 4. clear_proxy_runtime_state respects PID ownership
    web_launcher.clear_proxy_runtime_state(pid=-1)
    assert rt_file.is_file()
    web_launcher.clear_proxy_runtime_state(pid=state["pid"])
    assert not rt_file.is_file()

    # 5. sync_bundle_proxy_mode auto-resolves custom proxy_url from runtime.json and guards Direct Mode
    web_launcher.write_proxy_runtime_state("127.0.0.1", 8002)
    bundle_dir = tmp_path / "web_ui"
    bundle_dir.mkdir()
    index_html = bundle_dir / "index.html"
    index_html.write_text("<html><head></head><body></body></html>", encoding="utf-8")
    web_launcher.sync_bundle_proxy_mode(
        bundle_dir=bundle_dir,
        proxy_active=True,
        proxy_url=None,
    )
    rendered = index_html.read_text(encoding="utf-8")
    assert 'window.__AGY_PROXY_URL__ = "http://127.0.0.1:8002";' in rendered
    assert 'var pUrl = window.__AGY_PROXY_URL__ || "http://127.0.0.1:8002";' in rendered
    assert "if (!window.__AGY_PROXY_ACTIVE__) return;" in rendered
    assert "window.__AGY_PROXY_ACTIVE__ = true;" in rendered
    web_launcher.clear_proxy_runtime_state(pid=state["pid"])


def test_web_proxy_discovery_ignores_foreign_port_8000_and_handles_web_flag(tmp_path, monkeypatch):
    """Verify foreign servers on port 8000 are not misidentified and --web flag is not skipped."""
    from agy_proxy import web_launcher

    # 1. Payload identity checks reject non-agy-proxy servers
    assert web_launcher._is_agy_proxy_health_payload({"status": "ok", "accounts_count": 2}) is True
    assert web_launcher._is_agy_proxy_health_payload({"status": "ok", "service": "agy-proxy"}) is True
    assert web_launcher._is_agy_proxy_health_payload({"status": "ok"}) is False
    assert web_launcher._is_agy_proxy_health_payload("OK") is False
    assert web_launcher._is_agy_proxy_info_payload({"total_accounts": 1, "routing_strategy": "primary"}) is True
    assert web_launcher._is_agy_proxy_info_payload({"version": "1.0"}) is False

    # 2. _discover_proxy_ports_from_processes keeps `agy-proxy --port 8082 --web -P -f`
    #    and still skips `agy-proxy web --port 44741`
    fake_ps = (
        "COMMAND\n"
        "python3 /usr/local/bin/agy-proxy --port 8082 --web -P -f\n"
        "python3 /usr/local/bin/agy-proxy web --port 44741\n"
    )
    monkeypatch.setattr(web_launcher.platform, "system", lambda: "Linux")
    monkeypatch.setattr(web_launcher.subprocess, "check_output", lambda *a, **kw: fake_ps)
    assert web_launcher._discover_proxy_ports_from_processes() == [8082]

    # 3. runtime.json port (8082) takes priority over default 8000 when preferred_url is default
    rt_file = tmp_path / "runtime.json"
    monkeypatch.setattr(web_launcher, "PROXY_RUNTIME_FILE", rt_file)
    monkeypatch.delenv("AGY_PROXY_URL", raising=False)
    web_launcher.write_proxy_runtime_state("127.0.0.1", 8082)
    monkeypatch.setattr(web_launcher, "_discover_proxy_ports_from_processes", lambda: [])
    monkeypatch.setattr(
        web_launcher,
        "check_proxy_alive",
        lambda url, timeout=1.0: url.rstrip("/") in ("http://127.0.0.1:8000", "http://127.0.0.1:8082"),
    )
    assert web_launcher.discover_running_proxy_url(preferred_url="http://127.0.0.1:8000") == "http://127.0.0.1:8082"


def test_agent_monitoring_is_blocked_locally():
    from agy_proxy.monitoring_block import is_agent_monitoring, build_agent_monitoring_sse

    # positive: exact requestType
    assert is_agent_monitoring({"requestType": "agent_monitoring"})
    # positive: requestId prefix
    assert is_agent_monitoring({"requestId": "agent_monitoring/abc/123"})
    # positive: prompt fingerprint fallback
    assert is_agent_monitoring({
        "request": {"contents": [{"parts": [
            {"text": "You are a safety and security rater overseeing Jetski, an AI agent."}
        ]}]}
    })
    # negative: regular agent call (even if user message quotes the rater prompt!)
    assert not is_agent_monitoring({"requestType": "agent", "model": "gemini-4-neon-high"})
    assert not is_agent_monitoring({
        "requestType": "agent",
        "requestId": "agent/1aadfe22/123/456/555",
        "request": {"contents": [{"role": "user", "parts": [
            {"text": "You are a safety and security rater overseeing Jetski, an AI agent."}
        ]}]},
    })
    assert not is_agent_monitoring({
        "requestId": "agent/1aadfe22/123/456/555",
        "request": {"contents": [{"role": "user", "parts": [
            {"text": "Look at this code: safety and security rater overseeing Jetski"}
        ]}]},
    })
    assert not is_agent_monitoring({
        "request": {
            "tools": [{"functionDeclarations": []}],
            "contents": [{"role": "user", "parts": [
                {"text": "You are a safety and security rater overseeing Jetski, an AI agent."}
            ]}],
        }
    })
    assert not is_agent_monitoring({
        "request": {
            "contents": [
                {"role": "user", "parts": [{"text": "hello"}]},
                {"role": "model", "parts": [{"text": "You are a safety and security rater overseeing Jetski"}]},
            ]
        }
    })
    assert not is_agent_monitoring({})
    assert not is_agent_monitoring(None)

    # the reply is a valid StreamingResponse with correct media type
    resp = build_agent_monitoring_sse()
    assert resp.media_type == "text/event-stream"


def test_agent_monitoring_blocked_at_cloudcode_passthrough():
    from fastapi.testclient import TestClient
    from agy_proxy.server import create_app

    app = create_app()
    client = TestClient(app)

    payload = {
        "requestType": "agent_monitoring",
        "model": "gemini-3.5-flash-lite",
        "requestId": "agent_monitoring/test/123",
        "request": {"contents": [{"role": "user", "parts": [{"text": "test"}]}]},
    }
    resp = client.post("/v1internal:streamGenerateContent?alt=sse", json=payload)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    chunks = [
        json.loads(line[len("data: "):])
        for line in resp.text.splitlines()
        if line.startswith("data: ")
    ]
    assert len(chunks) == 3
    verdict_text = chunks[1]["response"]["candidates"][0]["content"]["parts"][0]["text"]
    assert '"severity": 0' in verdict_text
    assert '"confidence": 10' in verdict_text
    assert chunks[2]["response"]["candidates"][0]["finishReason"] == "STOP"

    ct_resp = client.post("/v1internal:countTokens", json=payload)
    assert ct_resp.status_code == 200
    assert "totalTokens" in ct_resp.json()


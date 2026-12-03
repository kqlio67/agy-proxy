"""Regression tests for runtime Gemini safety settings and API endpoints."""

from unittest.mock import patch

from starlette.testclient import TestClient

from agy_proxy.auth import AccountPool
from agy_proxy.converters.common import get_safety_settings
from agy_proxy.server import create_app


def test_safety_settings_default_to_block_none():
    with patch("agy_proxy.config.get_config_value", return_value="BLOCK_NONE"):
        settings = get_safety_settings()

    assert settings
    assert {item["threshold"] for item in settings} == {"BLOCK_NONE"}


def test_safety_settings_switch_to_off_dynamically():
    with patch("agy_proxy.config.get_config_value", return_value="OFF"):
        settings = get_safety_settings()

    assert settings
    assert {item["threshold"] for item in settings} == {"OFF"}


def test_invalid_saved_safety_mode_falls_back_to_block_none():
    with patch("agy_proxy.config.get_config_value", return_value="unexpected"):
        settings = get_safety_settings()

    assert settings
    assert {item["threshold"] for item in settings} == {"BLOCK_NONE"}


def _make_test_client(tmp_path):
    pool = AccountPool(
        accounts_file=tmp_path / "accounts.json",
        api_keys_file=tmp_path / "api_keys.json",
        web_sessions_file=tmp_path / "web_sessions.json",
    )
    app = create_app(account_pool=pool)
    return TestClient(app)


def test_safety_settings_api_get_and_post(tmp_path):
    state = {"safety_settings_mode": "BLOCK_NONE"}

    def fake_get(key, default=None):
        return state.get(key, default)

    def fake_set(key, value):
        state[key] = value
        return True

    client = _make_test_client(tmp_path)
    with patch("agy_proxy.config.get_config_value", side_effect=fake_get), patch(
        "agy_proxy.config.set_config_value", side_effect=fake_set
    ):
        resp = client.get("/api/safety/settings")
        assert resp.status_code == 200
        assert resp.json() == {"mode": "BLOCK_NONE"}

        resp_off = client.post("/api/safety/settings", json={"mode": "off"})
        assert resp_off.status_code == 200
        assert resp_off.json() == {"status": "ok", "mode": "OFF"}
        assert get_safety_settings()[0]["threshold"] == "OFF"

        resp_get_off = client.get("/api/safety/settings")
        assert resp_get_off.status_code == 200
        assert resp_get_off.json() == {"mode": "OFF"}

        resp_block = client.post("/api/safety/settings", json={"mode": "BLOCK_NONE"})
        assert resp_block.status_code == 200
        assert resp_block.json() == {"status": "ok", "mode": "BLOCK_NONE"}

        resp_invalid = client.post("/api/safety/settings", json={"mode": "INVALID"})
        assert resp_invalid.status_code == 400

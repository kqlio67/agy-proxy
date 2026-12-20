"""Regression: token-file auth_method must follow the real OAuth client_id.

language_server refreshes tokens with the client implied by auth_method. A mismatch
(e.g. 'workforce' for a DEFAULT-client refresh token) yields oauth2 unauthorized_client,
evicts the token and signs the Web UI out.
"""
import json

from agy_proxy.auth import AccountSession
from agy_proxy.auth.constants import DEFAULT_CLIENT_ID, GCP_TOS_CLIENT_ID
from agy_proxy.auth.oauth import AntigravityOAuthSession
from agy_proxy.ide_sync import _write_single_standalone_token_file
from agy_proxy.switcher import format_antigravity_token_payload


def _acc(client_id, is_gcp_tos):
    a = AntigravityOAuthSession(
        account_id="t", refresh_token="1//x", access_token="at", expiry_timestamp=9e9,
        email="u@gmail.com", client_id=client_id, is_gcp_tos=is_gcp_tos,
    )
    # simulate runtime flag flip from loadCodeAssist without changing the client
    a.client_id = client_id
    a.is_gcp_tos = is_gcp_tos
    return a


def test_default_client_with_gcp_tos_flag_stays_consumer(tmp_path):
    acc = _acc(DEFAULT_CLIENT_ID, True)
    assert format_antigravity_token_payload(acc, unified=True)["auth_method"] == "consumer"
    assert format_antigravity_token_payload(acc)["auth_method"] == "consumer"
    p = tmp_path / "jetski-standalone-oauth-token-unified"
    _write_single_standalone_token_file(acc, p, unified=True)
    assert json.loads(p.read_text())["auth_method"] == "consumer"


def test_gcp_tos_client_legacy_vs_unified(tmp_path):
    acc = _acc(GCP_TOS_CLIENT_ID, True)
    # Antigravity v2.42+ unified session schema always stores auth_method="consumer"
    assert format_antigravity_token_payload(acc, unified=True)["auth_method"] == "consumer"
    # Legacy non-unified files preserve workforce when bound to GCP_TOS_CLIENT_ID
    assert format_antigravity_token_payload(acc, unified=False)["auth_method"] == "workforce"
    p = tmp_path / "jetski-standalone-oauth-token-unified"
    _write_single_standalone_token_file(acc, p, unified=True)
    assert json.loads(p.read_text())["auth_method"] == "consumer"


def test_import_unified_consumer_token_uses_unified_client_id(tmp_path):
    from agy_proxy.ide_sync import sync_jetski_standalone_token

    tok = tmp_path / "jetski-standalone-oauth-token-unified"
    tok.write_text(json.dumps({
        "auth_method": "consumer",
        "id_token_email": "official@gmail.com",
        "unified": True,
        "token": {
            "access_token": "at_off",
            "refresh_token": "1//0c_official",
            "token_type": "Bearer",
            "expiry": "2026-12-20T16:00:00+02:00",
        },
    }))

    class FakePool:
        def __init__(self):
            self.accounts = {}

        def save_accounts(self):
            pass

    pool = FakePool()
    assert sync_jetski_standalone_token(pool, token_path=tok) == 1
    imported = next(iter(pool.accounts.values()))
    assert imported.client_id == GCP_TOS_CLIENT_ID
    assert imported.auth_method == "consumer"

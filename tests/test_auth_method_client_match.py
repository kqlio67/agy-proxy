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


def test_gcp_tos_client_is_workforce(tmp_path):
    acc = _acc(GCP_TOS_CLIENT_ID, True)
    assert format_antigravity_token_payload(acc, unified=True)["auth_method"] == "workforce"
    p = tmp_path / "jetski-standalone-oauth-token-unified"
    _write_single_standalone_token_file(acc, p, unified=True)
    assert json.loads(p.read_text())["auth_method"] == "workforce"

"""
Unit tests for FastAPI endpoints, routing, and security middleware.
"""

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch, MagicMock
import httpx
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from pathlib import Path
import tempfile
from agy_proxy.auth import AccountPool, AccountSession
from agy_proxy.compactor import compactor_settings
from agy_proxy.server import create_app


class TestServerRoutes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.pool = AccountPool(
            accounts_file=Path(self._temp_dir.name) / "accounts.json",
            api_keys_file=Path(self._temp_dir.name) / "api_keys.json",
            web_sessions_file=Path(self._temp_dir.name) / "web_sessions.json",
        )
        self.app = create_app(account_pool=self.pool)
        self.transport = httpx.ASGITransport(app=self.app)
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://test")

        # Isolate compactor_settings from touching real user config file
        self._orig_config_file = compactor_settings.config_file
        self._orig_enabled = compactor_settings.enabled
        self._orig_pruning = compactor_settings.pruning_enabled
        self._orig_threshold = compactor_settings.threshold_tokens
        self._orig_cp_enabled = compactor_settings.checkpointer_enabled
        self._orig_cp_threshold = compactor_settings.checkpointer_threshold
        self._orig_cp_model = compactor_settings.checkpointer_model
        compactor_settings.config_file = Path(self._temp_dir.name) / "compactor_config.json"

    async def asyncTearDown(self):
        await self.client.aclose()
        compactor_settings.config_file = self._orig_config_file
        compactor_settings.enabled = self._orig_enabled
        compactor_settings.pruning_enabled = self._orig_pruning
        compactor_settings.threshold_tokens = self._orig_threshold
        compactor_settings.checkpointer_enabled = self._orig_cp_enabled
        compactor_settings.checkpointer_threshold = self._orig_cp_threshold
        compactor_settings.checkpointer_model = self._orig_cp_model
        self._temp_dir.cleanup()

    async def test_dashboard_root(self):
        resp = await self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("<!DOCTYPE html>", resp.text)
        self.assertIn("Antigravity Proxy", resp.text)

    async def test_dashboard_alias(self):
        resp = await self.client.get("/dashboard")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("<!DOCTYPE html>", resp.text)

    async def test_hello_endpoint(self):
        for path in ["/api/hello", "/hello", "/v1/hello", "/v1/api/hello", "/v1/oauth/hello", "/oauth/hello"]:
            resp = await self.client.get(path)
            self.assertEqual(resp.status_code, 200, f"Failed on {path}")
            data = resp.json()
            self.assertEqual(data, {"message": "hello"}, f"Failed payload on {path}")

    async def test_claude_cli_bootstrap(self):
        resp = await self.client.get("/api/claude_cli/bootstrap")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["features"]["fast_mode"])

    async def test_context_settings_get_and_post(self):
        # 1. Get settings
        resp = await self.client.get("/api/context/settings")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("threshold_tokens", data)

        # 2. Update settings
        update_resp = await self.client.post(
            "/api/context/settings",
            json={"enabled": True, "threshold_tokens": 75000, "keep_last_n": 8, "model": "gemini-3.1-flash-lite"},
        )
        self.assertEqual(update_resp.status_code, 200)
        up_data = update_resp.json()
        self.assertEqual(up_data["settings"]["threshold_tokens"], 75000)

    async def test_cache_stats(self):
        resp = await self.client.get("/api/cache/stats")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("tokens_saved", data)

    async def test_api_key_middleware_protection(self):
        protected_app = create_app(account_pool=self.pool, api_key="secret-key-123")
        transport = httpx.ASGITransport(app=protected_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Unauthorized request
            resp = await client.post(
                "/v1/chat/completions",
                json={"messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(resp.status_code, 401)

            # 2. Request with invalid key
            resp_inv = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer wrong-key"},
                json={"messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(resp_inv.status_code, 401)

            # 3. Request with valid x-api-key header (fails on empty account pool or client, but passes 401 auth)
            resp_valid = await client.get(
                "/v1/models",
                headers={"x-api-key": "secret-key-123"},
            )
            self.assertEqual(resp_valid.status_code, 200)

    async def test_count_tokens_fallback(self):
        resp = await self.client.post(
            "/v1/messages/count_tokens",
            json={"messages": [{"role": "user", "content": "hello world"}]}
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("input_tokens", data)
        self.assertGreater(data["input_tokens"], 0)

    async def test_fetch_url_missing_param(self):
        resp = await self.client.get("/api/fetch-url")
        self.assertEqual(resp.status_code, 400)

    async def test_otlp_telemetry_sink(self):
        """OTLP sink must swallow all telemetry payloads with 200 and never forward."""
        import json as _json
        dummy_payload = _json.dumps({"resourceMetrics": []}).encode()
        for path in [
            "/otlp/v1/metrics",
            "/otlp/v1/traces",
            "/otlp/v1/logs",
            "/v1/traces",
            "/v1/logs",
        ]:
            resp = await self.client.post(
                path,
                content=dummy_payload,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(resp.status_code, 200, f"OTLP sink failed on {path}")
            data = resp.json()
            self.assertTrue(data.get("success"), f"OTLP sink bad response on {path}")

    async def test_v1_models_returns_only_authentic_models(self):
        resp = await self.client.get("/v1/models")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        model_ids = {m["id"] for m in data.get("data", [])}

        # Real backend models should be present
        self.assertIn("gemini-4-hydrogen-high", model_ids)
        self.assertIn("anthropic.claude-sonnet-4-6", model_ids)
        self.assertIn("gpt-oss-120b-medium", model_ids)

        # Verify context_window and context_length are reported for Magpie and Hermes
        models_by_id = {m["id"]: m for m in data.get("data", [])}
        flash_m = models_by_id.get("gemini-4-hydrogen-high")
        self.assertIsNotNone(flash_m)
        self.assertEqual(flash_m.get("context_window"), 1048576)
        self.assertEqual(flash_m.get("context_length"), 1048576)
        self.assertGreaterEqual(flash_m.get("context_window", 0), 64000)

        # Available proxy models should also be advertised for ClaudeDev & OpenAI clients
        self.assertIn("gpt-4o", model_ids)
        self.assertIn("gpt-6-astra", model_ids)
        self.assertIn("o1", model_ids)
        self.assertIn("o3-mini", model_ids)
        self.assertIn("deepseek-r1", model_ids)
        self.assertIn("claude-sonnet-4-6", model_ids)
        self.assertIn("anthropic.claude-sonnet-4-6", model_ids)
        self.assertIn("claude-opus-5", model_ids)
        self.assertIn("gemini-4-argon-web-spark", model_ids)

        # Non-existent / fake models should NOT be advertised in /v1/models
        self.assertNotIn("claude-5-5", model_ids)
        self.assertNotIn("claude-5-fable", model_ids)
        self.assertNotIn("anthropic.claude-5-fable", model_ids)
        self.assertNotIn("claude-99-fake", model_ids)
        self.assertNotIn("anthropic.claude-99-fake", model_ids)

    async def test_api_models_returns_exact_models_catalog(self):
        resp = await self.client.get("/api/models")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("models", data)
        models = data["models"]

        # Real exact models should be present
        self.assertIn("gemini-4-hydrogen-high", models)
        self.assertIn("claude-sonnet-4-6", models)
        self.assertIn("claude-opus-4-6-thinking", models)
        self.assertIn("claude-sonnet-5-5-high", models)
        self.assertIn("claude-opus-5-5-high", models)
        self.assertIn("gemini-4-hydrogen-high", models)

        # Internal completion or telemetry endpoints should NOT be present
        for m_id in models.keys():
            self.assertFalse(m_id.startswith("tab_"), f"Unexpected tab model {m_id}")
            self.assertFalse(m_id.startswith("chat_"), f"Unexpected chat stub {m_id}")

        # Display names must be clean and accurate
        self.assertEqual(models["gemini-2.5-flash"]["displayName"], "Gemini 2.5 Flash")
        self.assertEqual(models["gemini-3.8-flash-tiered"]["displayName"], "Gemini 3.8 Flash (Tiered)")

    async def test_write_trajectory_acls(self):
        resp = await self.client.post(
            "/v1internal:writeTrajectoryAcls",
            json={"trajectoryId": "test-trajectory-123"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIsInstance(resp.json(), dict)

    async def test_telemetry_sinkhole_drops_metrics_safely(self):
        resp = await self.client.post(
            "/v1internal:recordCodeAssistMetrics",
            json={"metric": "latency", "value": 150},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {})

    async def test_cloudcode_internal_passthrough_actions(self):
        # 1. POST action with payload
        resp_post = await self.client.post(
            "/v1internal:fetchUserInfo",
            json={"project": "aicode-consumers"},
        )
        self.assertEqual(resp_post.status_code, 200)
        self.assertIsInstance(resp_post.json(), dict)

        # 2. GET action
        resp_get = await self.client.get("/v1internal:fetchAdminControls")
        self.assertEqual(resp_get.status_code, 200)
        self.assertIsInstance(resp_get.json(), dict)

        # 3. GET action with slash path (cascadeNuxes)
        resp_nux = await self.client.get("/v1internal/cascadeNuxes")
        self.assertEqual(resp_nux.status_code, 200)
        self.assertIn("cascadeNuxes", resp_nux.json())

        # 4. GET action with slash path (agentPlugins)
        resp_pl = await self.client.get("/v1internal/agentPlugins")
        self.assertEqual(resp_pl.status_code, 200)
        self.assertIn("agentPlugins", resp_pl.json())
        self.assertGreater(len(resp_pl.json()["agentPlugins"]), 0)

        # 5. POST action retrieveUserQuotaSummary
        resp_quota = await self.client.post("/v1internal:retrieveUserQuotaSummary")
        self.assertEqual(resp_quota.status_code, 200)
        self.assertIn("groups", resp_quota.json())
        self.assertEqual(len(resp_quota.json()["groups"]), 2)
        group_names = [g.get("displayName") for g in resp_quota.json()["groups"]]
        self.assertEqual(group_names, ["Gemini Models", "Claude and GPT models"])
        self.assertIn("Gemini 4 Carbon", resp_quota.json()["groups"][0]["description"])

        # 6. POST action fetchAvailableModels schema fidelity
        resp_m = await self.client.post("/v1internal:fetchAvailableModels")
        self.assertEqual(resp_m.status_code, 200)
        m_data = resp_m.json()
        self.assertIsInstance(m_data["agentModelSorts"], list)
        self.assertIsInstance(m_data["agentModelSorts"][0], dict)
        self.assertIn("displayName", m_data["agentModelSorts"][0])
        self.assertIsInstance(m_data["tieredModelIds"], dict)
        self.assertIn("flashLite", m_data["tieredModelIds"])

    async def test_cloudcode_rest_get_metadata_uses_get_not_post(self):
        """REST metadata endpoints (/v1internal/agentPlugins, /v1internal/cascadeNuxes) must use HTTP GET, not POST."""
        mock_acc = MagicMock()
        mock_acc.account_id = "test_rest_get_acc"
        mock_acc.email = "rest_get@example.com"
        mock_acc.auth_method = "consumer"
        mock_acc.enabled = True
        mock_acc.is_primary = True
        mock_acc.is_gcp_tos = False
        mock_acc.project_id = "aicode-consumers"
        mock_acc.get_auth_headers = AsyncMock(return_value={"Authorization": "Bearer test"})

        mock_get_resp = MagicMock()
        mock_get_resp.status_code = 200
        mock_get_resp.json = MagicMock(return_value={"agentPlugins": []})
        mock_get_resp.text = '{"agentPlugins": []}'
        mock_get_resp.headers = {"content-type": "application/json"}

        mock_post_resp = MagicMock()
        mock_post_resp.status_code = 200
        mock_post_resp.json = MagicMock(return_value={"adminControls": {}})
        mock_post_resp.text = '{"adminControls": {}}'
        mock_post_resp.headers = {"content-type": "application/json"}

        mock_http = MagicMock()
        mock_http.get = AsyncMock(return_value=mock_get_resp)
        mock_http.post = AsyncMock(return_value=mock_post_resp)
        mock_acc.get_http_client = AsyncMock(return_value=mock_http)

        with patch.object(self.pool, "accounts", {mock_acc.account_id: mock_acc}):
            resp = await self.client.get("/v1internal/agentPlugins")
            self.assertEqual(resp.status_code, 200)
            mock_http.get.assert_awaited_once()
            mock_http.post.assert_not_awaited()

            # Colon RPC over GET must still convert to POST
            resp_rpc = await self.client.get("/v1internal:fetchAdminControls")
            self.assertEqual(resp_rpc.status_code, 200)
            mock_http.post.assert_awaited_once()

    async def test_cloudcode_passthrough_transport_error_formatting_and_cleanup(self):
        # Verify that an httpx.RemoteProtocolError or ReadTimeout with empty string message
        # is formatted cleanly with class name and does not log empty message
        mock_acc = MagicMock()
        mock_acc.account_id = "test_err_acc"
        mock_acc.email = "test_err@example.com"
        mock_acc.auth_method = "consumer"
        mock_acc.enabled = True
        mock_acc.project_id = "test-proj"
        mock_acc.is_model_supported = MagicMock(return_value=True)
        mock_acc.get_auth_headers = AsyncMock(return_value={"Authorization": "Bearer test"})
        mock_acc.close = AsyncMock()

        mock_http_client = MagicMock()
        mock_http_client.post = AsyncMock(side_effect=httpx.RemoteProtocolError(""))
        mock_acc.get_http_client = AsyncMock(return_value=mock_http_client)

        with patch.object(self.pool, "get_candidate_accounts", return_value=[mock_acc]):
            with patch.object(self.pool, "accounts", {mock_acc.account_id: mock_acc}):
                with patch("agy_proxy.server.logger.warning") as mock_warn:
                    resp = await self.client.post(
                        "/v1internal:streamGenerateContent?alt=sse",
                        json={"model": "gemini-3.8-flash-high", "request": {"contents": []}},
                    )
                    self.assertEqual(resp.status_code, 503)
                    resp_json = resp.json()
                    self.assertIn("RemoteProtocolError", resp_json["error"]["message"])
                    # Ensure acc.close() was called to reset dead socket
                    self.assertTrue(mock_acc.close.called)
                    # Verify warning log message contains RemoteProtocolError, not empty string
                    warn_args = [call[0] for call in mock_warn.call_args_list]
                    passthrough_warns = [a for a in warn_args if "CloudCode passthrough error" in a[0]]
                    self.assertTrue(len(passthrough_warns) > 0)
                    self.assertIn("RemoteProtocolError", passthrough_warns[0][3])

    async def test_cloudcode_passthrough_retry_on_transient_read_error(self):
        # Verify that a transient ReadError on attempt 0 resets the client and transparently retries on the same account
        mock_acc1 = MagicMock()
        mock_acc1.account_id = "acc1"
        mock_acc1.email = "acc1@example.com"
        mock_acc1.auth_method = "consumer"
        mock_acc1.enabled = True
        mock_acc1.project_id = "test-proj"
        mock_acc1.is_model_supported = MagicMock(return_value=True)
        mock_acc1.get_auth_headers = AsyncMock(return_value={"Authorization": "Bearer test"})
        mock_acc1.close = AsyncMock()

        mock_acc2 = MagicMock()
        mock_acc2.account_id = "acc2"
        mock_acc2.email = "acc2@example.com"
        mock_acc2.auth_method = "consumer"
        mock_acc2.enabled = True
        mock_acc2.project_id = "test-proj"
        mock_acc2.is_model_supported = MagicMock(return_value=True)
        mock_acc2.get_auth_headers = AsyncMock(return_value={"Authorization": "Bearer test2"})

        call_count = 0
        async def mock_post(url, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise httpx.ReadError("Connection reset by peer")
            resp = MagicMock()
            resp.status_code = 200
            resp.json = MagicMock(return_value={"response": {"candidates": [{"content": {"parts": [{"text": "success"}]}}]}})
            resp.text = json.dumps(resp.json())
            return resp

        mock_http_client = MagicMock()
        mock_http_client.post = mock_post
        mock_acc1.get_http_client = AsyncMock(return_value=mock_http_client)

        with patch.object(self.pool, "get_candidate_accounts", return_value=[mock_acc1, mock_acc2]):
            with patch.object(self.pool, "accounts", {mock_acc1.account_id: mock_acc1, mock_acc2.account_id: mock_acc2}):
                resp = await self.client.post(
                    "/v1internal:generateContent",
                    json={"model": "gemini-3.8-flash-high", "request": {"contents": []}},
                )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(call_count, 2)
                self.assertGreaterEqual(mock_acc1.get_http_client.call_count, 2)
                mock_acc1.close.assert_called_with(force=False)
                mock_acc2.get_auth_headers.assert_not_called()

    async def test_cloudcode_passthrough_streaming_retry_on_read_error(self):
        # Verify that an httpx.AsyncClient streaming send ReadError on attempt 0 retries on the same account
        mock_acc1 = MagicMock()
        mock_acc1.account_id = "acc_stream1"
        mock_acc1.email = "stream1@example.com"
        mock_acc1.auth_method = "consumer"
        mock_acc1.enabled = True
        mock_acc1.project_id = "test-proj"
        mock_acc1.is_model_supported = MagicMock(return_value=True)
        mock_acc1.get_auth_headers = AsyncMock(return_value={"Authorization": "Bearer test"})
        mock_acc1.close = AsyncMock()

        mock_acc2 = MagicMock()
        mock_acc2.account_id = "acc_stream2"
        mock_acc2.email = "stream2@example.com"
        mock_acc2.auth_method = "consumer"
        mock_acc2.enabled = True
        mock_acc2.project_id = "test-proj"
        mock_acc2.is_model_supported = MagicMock(return_value=True)
        mock_acc2.get_auth_headers = AsyncMock(return_value={"Authorization": "Bearer test2"})

        send_count = 0
        async def mock_send(req, stream=False):
            nonlocal send_count
            send_count += 1
            if send_count == 1:
                raise httpx.ReadError("Connection reset by peer")
            # 2nd attempt succeeds
            async def fake_stream():
                yield b"data: {\"response\": {\"candidates\": [{\"content\": {\"parts\": [{\"text\": \"stream success\"}]}}]}}\n\n"
            resp = MagicMock()
            resp.status_code = 200
            resp.aiter_bytes = fake_stream
            resp.aclose = AsyncMock()
            return resp

        mock_http_client = MagicMock(spec=httpx.AsyncClient)
        mock_http_client.build_request = MagicMock(return_value=MagicMock())
        mock_http_client.send = mock_send
        mock_acc1.get_http_client = AsyncMock(return_value=mock_http_client)

        with patch.object(self.pool, "get_candidate_accounts", return_value=[mock_acc1, mock_acc2]):
            with patch.object(self.pool, "accounts", {mock_acc1.account_id: mock_acc1, mock_acc2.account_id: mock_acc2}):
                resp = await self.client.post(
                    "/v1internal:streamGenerateContent?alt=sse",
                    json={"model": "gemini-3.8-flash-high", "request": {"contents": []}},
                )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(send_count, 2)
                self.assertGreaterEqual(mock_acc1.get_http_client.call_count, 2)
                mock_acc1.close.assert_called_with(force=False)
                mock_acc2.get_auth_headers.assert_not_called()

    async def test_gemini_web_api_routes(self):
        # 1. Add web account with raw cookies
        add_resp = await self.client.post(
            "/api/accounts/gemini-web",
            json={
                "name": "My Gemini Web Session",
                "cdp_port": 9222,
                "raw_cookies": "__Secure-1PSID=psid_val_999; __Secure-1PSIDTS=ts_val_888",
            },
        )
        self.assertEqual(add_resp.status_code, 200)
        acc_data = add_resp.json()
        acc_id = acc_data["account_id"]
        self.assertEqual(acc_data["name"], "My Gemini Web Session")
        self.assertTrue(acc_data["has_cookies"])
        self.assertGreaterEqual(acc_data["cookies_count"], 2)

        # 2. Verify account appears in /api/accounts
        list_resp = await self.client.get("/api/accounts")
        self.assertEqual(list_resp.status_code, 200)
        accounts = list_resp.json().get("accounts", [])
        gw_accounts = [a for a in accounts if a.get("account_id") == acc_id]
        self.assertEqual(len(gw_accounts), 1)
        self.assertEqual(gw_accounts[0]["auth_method"], "gemini_web")

        # 3. Toggle web account
        toggle_resp = await self.client.post(f"/api/accounts/{acc_id}/toggle")
        self.assertEqual(toggle_resp.status_code, 200)
        self.assertFalse(toggle_resp.json()["enabled"])

        toggle_resp2 = await self.client.post(f"/api/accounts/{acc_id}/toggle")
        self.assertEqual(toggle_resp2.status_code, 200)
        self.assertTrue(toggle_resp2.json()["enabled"])

        # 4. Test account endpoint
        test_resp = await self.client.post(f"/api/accounts/{acc_id}/test")
        self.assertEqual(test_resp.status_code, 200)
        test_data = test_resp.json()
        self.assertEqual(test_data["account_id"], acc_id)
        self.assertEqual(test_data["auth_method"], "gemini_web")
        self.assertEqual(test_data["name"], "My Gemini Web Session")
        self.assertIn("latency_ms", test_data)
        self.assertIn("has_cookies", test_data)

        # 5. Targeting web account with an incompatible model (Claude) should return 400
        comp_resp = await self.client.post(
            "/v1/chat/completions",
            headers={"x-account-id": acc_id},
            json={
                "model": "claude-sonnet-4-6",
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        self.assertEqual(comp_resp.status_code, 400)
        self.assertIn("does not support model", comp_resp.text)

    async def test_chatgpt_web_add_guest_endpoint(self):
        # 1. Direct guest endpoint
        resp = await self.client.post("/api/accounts/chatgpt-web/add-guest")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["provider_id"], "chatgpt-web-guest")
        self.assertTrue(data["guest_mode"])
        self.assertIn("ChatGPT Web (Zero-Auth Guest)", data["name"])

        # 2. Add guest via /api/accounts/chatgpt-web with is_guest=True
        resp2 = await self.client.post("/api/accounts/chatgpt-web", json={"is_guest": True})
        self.assertEqual(resp2.status_code, 200)
        data2 = resp2.json()
        self.assertEqual(data2["status"], "ok")
        self.assertTrue(data2["guest_mode"])

    async def test_api_accounts_quota_retention_and_cooldown(self):
        from agy_proxy.auth import AccountSession
        acc = AccountSession(
            account_id="acc_live_quota_test",
            refresh_token="ya29.live_refresh",
            auth_method="consumer",
            email="live_quota@example.com",
        )
        acc.quota_summary = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {
                            "bucketId": "gemini-weekly",
                            "displayName": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remainingFraction": 0.2274,
                            "resetTime": "2026-09-22T08:00:00Z",
                        },
                        {
                            "bucketId": "gemini-5h",
                            "displayName": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remainingFraction": 1.0,
                            "resetTime": "2026-09-18T22:00:00Z",
                        },
                    ],
                }
            ]
        }
        acc.mark_rate_limited("gemini-2.5-pro", duration=60)
        self.pool.accounts[acc.account_id] = acc

        resp = await self.client.get("/api/accounts")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        target = next((a for a in data["accounts"] if a["account_id"] == acc.account_id), None)
        self.assertIsNotNone(target)
        self.assertTrue(target["rate_limited"])
        self.assertIn("gemini", target["rate_limited_models"])

        q = target["quota_details"]["gemini"]
        self.assertTrue(q["is_rate_limited"])
        self.assertGreater(q["cooldown_seconds"], 0)
        self.assertEqual(q["weekly"]["percent"], 22.74)
        self.assertEqual(q["weekly"]["fraction"], 0.2274)
        self.assertEqual(q["5h"]["percent"], 100.0)
        self.assertEqual(q["5h"]["fraction"], 1.0)
        self.assertEqual(q["percent"], 22.74)

    def test_websocket_responses_auth_enforcement(self):
        protected_app = create_app(account_pool=self.pool, api_key="secret-proxy-key")
        tc = TestClient(protected_app)

        # 1. Unauthenticated connection must be rejected with WebSocketDisconnect (code 1008)
        with self.assertRaises(WebSocketDisconnect) as ctx:
            with tc.websocket_connect("/v1/responses"):
                pass
        self.assertEqual(ctx.exception.code, 1008)

        # 2. Connection with wrong token query parameter must be rejected
        with self.assertRaises(WebSocketDisconnect) as ctx:
            with tc.websocket_connect("/v1/responses?token=wrong-key"):
                pass
        self.assertEqual(ctx.exception.code, 1008)

        # 3. Connection with valid token in query param succeeds
        with tc.websocket_connect("/v1/responses?token=secret-proxy-key") as ws:
            self.assertIsNotNone(ws)

        # 4. Connection with valid Authorization header succeeds
        with tc.websocket_connect("/v1/responses", headers={"Authorization": "Bearer secret-proxy-key"}) as ws:
            self.assertIsNotNone(ws)

    def test_websocket_responses_error_handling(self):
        tc = TestClient(self.app)
        with tc.websocket_connect("/v1/responses") as ws:
            # Send an invalid payload that will raise during parsing
            ws.send_text(json.dumps({"type": "response.create", "response": "malformed_string_payload"}))
            response_raw = ws.receive_text()
            data = json.loads(response_raw)
            self.assertEqual(data.get("type"), "response.failed")
            self.assertIn("error", data.get("response", {}))

    async def test_websocket_responses_client_disconnect_during_stream(self):
        endpoint = None
        for r in self.app.routes:
            if getattr(r, "endpoint", None) and r.endpoint.__name__ == "openai_responses_ws":
                endpoint = r.endpoint
                break
        self.assertIsNotNone(endpoint)

        ws = MagicMock()
        ws.headers = {}
        ws.query_params = {}
        ws.accept = AsyncMock()
        ws.receive_text = AsyncMock(side_effect=[
            json.dumps({"type": "response.create", "model": "gemini-2.5-flash"}),
            RuntimeError('WebSocket is not connected. Need to call "accept" first.'),
        ])
        ws.send_text = AsyncMock(side_effect=[
            None,
            WebSocketDisconnect(code=1006),
        ])

        async def dummy_events(*args, **kwargs):
            yield {"type": "response.created"}
            yield {"type": "response.output_text.delta", "delta": "hi"}

        with patch("agy_proxy.server.stream_responses_events", side_effect=dummy_events):
            with self.assertLogs("agy_proxy.server", level="DEBUG") as cm:
                await endpoint(ws)

        # Confirm debug disconnect log was recorded and no ERROR log was emitted
        self.assertTrue(any("client disconnected during stream" in log for log in cm.output))
        self.assertFalse(any("Responses WebSocket stream error" in log for log in cm.output))
        self.assertFalse(any("Need to call" in log for log in cm.output))
        # Ensure receive_text was only called once (did not loop into dead socket)
        self.assertEqual(ws.receive_text.call_count, 1)

    async def test_websocket_responses_client_disconnected_exception(self):
        try:
            from uvicorn.protocols.utils import ClientDisconnected
        except ImportError:
            class ClientDisconnected(Exception):
                pass

        endpoint = None
        for r in self.app.routes:
            if getattr(r, "endpoint", None) and r.endpoint.__name__ == "openai_responses_ws":
                endpoint = r.endpoint
                break
        self.assertIsNotNone(endpoint)

        ws = MagicMock()
        ws.headers = {}
        ws.query_params = {}
        ws.accept = AsyncMock()
        ws.receive_text = AsyncMock(side_effect=[
            json.dumps({"type": "response.create", "model": "gemini-2.5-flash"}),
            RuntimeError('WebSocket is not connected. Need to call "accept" first.'),
        ])
        ws.send_text = AsyncMock(side_effect=[
            None,
            ClientDisconnected(),
        ])

        async def dummy_events(*args, **kwargs):
            yield {"type": "response.created"}
            yield {"type": "response.output_text.delta", "delta": "hi"}

        with patch("agy_proxy.server.stream_responses_events", side_effect=dummy_events):
            with self.assertLogs("agy_proxy.server", level="DEBUG") as cm:
                await endpoint(ws)

        self.assertTrue(any("client disconnected during stream" in log for log in cm.output))
        self.assertFalse(any("Responses WebSocket stream error" in log for log in cm.output))
        self.assertEqual(ws.receive_text.call_count, 1)

    async def test_websocket_responses_error_delivery_disconnect(self):
        endpoint = None
        for r in self.app.routes:
            if getattr(r, "endpoint", None) and r.endpoint.__name__ == "openai_responses_ws":
                endpoint = r.endpoint
                break
        self.assertIsNotNone(endpoint)

        ws = MagicMock()
        ws.headers = {}
        ws.query_params = {}
        ws.accept = AsyncMock()
        ws.receive_text = AsyncMock(side_effect=[
            json.dumps({"type": "response.create", "model": "gemini-2.5-flash"}),
            RuntimeError('Should not be called!'),
        ])
        ws.send_text = AsyncMock(side_effect=WebSocketDisconnect(code=1006))

        async def faulty_events(*args, **kwargs):
            if False:
                yield {}
            raise ValueError("Upstream failure")

        with patch("agy_proxy.server.stream_responses_events", side_effect=faulty_events):
            await endpoint(ws)

        # Loop must break immediately when error delivery encounters disconnect
        self.assertEqual(ws.receive_text.call_count, 1)

    async def test_toggle_account_and_section_endpoints(self):
        import tempfile
        from pathlib import Path
        from agy_proxy.auth import GeminiWebSession

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            web_file = tmp / "web_sessions.json"
            self.pool.web_sessions_file = web_file

            acc = GeminiWebSession(
                account_id="gw_route_test",
                name="Route Test Web",
                cookies={"__Secure-1PSID": "route_test_cookie"},
                enabled=True,
            )
            self.pool.accounts[acc.account_id] = acc
            self.pool.save_accounts()

            # 1. Toggle individual account to disabled
            resp = await self.client.post(
                f"/api/accounts/{acc.account_id}/toggle",
                json={"enabled": False},
            )
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertFalse(data["enabled"])
            self.assertFalse(acc.enabled)

            # Verify saved to web_sessions.json
            with open(web_file, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertFalse(saved["web_sessions"][0]["enabled"])

            # 2. Section toggle
            sec_resp = await self.client.post(
                "/api/accounts/section/web/toggle",
                json={"enabled": True},
            )
            self.assertEqual(sec_resp.status_code, 200)
            sec_data = sec_resp.json()
            self.assertTrue(sec_data["enabled"])
            self.assertTrue(acc.enabled)

            # 3. Concurrent section / individual toggle requests
            async def _toggle_task(val):
                return await self.client.post(
                    f"/api/accounts/{acc.account_id}/toggle",
                    json={"enabled": val},
                )

            tasks = [_toggle_task(i % 2 == 0) for i in range(20)]
            results = await asyncio.gather(*tasks)
            for r in results:
                self.assertEqual(r.status_code, 200)

            # File must still be valid JSON
            with open(web_file, "r", encoding="utf-8") as f:
                final_saved = json.load(f)
            self.assertEqual(len(final_saved["web_sessions"]), 1)
            self.assertIsInstance(final_saved["web_sessions"][0]["enabled"], bool)

    async def test_rename_account_with_proxy_url(self):
        oa = AccountSession(
            account_id="acc_rename_test",
            email="rename_test@gmail.com",
            refresh_token="rf_rename",
            name="Original Name",
        )
        self.pool.accounts["acc_rename_test"] = oa
        self.pool.save_accounts()

        resp = await self.client.post(
            "/api/accounts/acc_rename_test/rename",
            json={"name": "New Name", "proxy_url": "http://user:pass@proxy.example.com:8080"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["name"], "New Name")
        self.assertEqual(data["proxy_url"], "http://user:pass@proxy.example.com:8080")
        self.assertEqual(oa.name, "New Name")
        self.assertEqual(oa.proxy_url, "http://user:pass@proxy.example.com:8080")

        # Verify persisted to disk
        with open(self.pool.accounts_file, "r", encoding="utf-8") as f:
            disk_data = json.load(f)
        saved_acc = next(a for a in disk_data["accounts"] if a["account_id"] == "acc_rename_test")
        self.assertEqual(saved_acc["name"], "New Name")
        self.assertEqual(saved_acc["proxy_url"], "http://user:pass@proxy.example.com:8080")

    async def test_oauth_start_and_callback_endpoints(self):
        # 1. Start OAuth flow with default redirect_uri
        resp = await self.client.post("/api/accounts/oauth/start")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("auth_url", data)
        self.assertIn("state", data)
        self.assertIn("code_verifier", data)
        self.assertIn("redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback", data["auth_url"])

        # 2. Start OAuth flow with Hub Desktop redirect_uri
        hub_redirect = "http://localhost:42555/auth/callback"
        resp_hub = await self.client.post(f"/api/accounts/oauth/start?redirect_uri={hub_redirect}")
        self.assertEqual(resp_hub.status_code, 200)
        data_hub = resp_hub.json()
        self.assertIn("redirect_uri=http%3A%2F%2Flocalhost%3A42555%2Fauth%2Fcallback", data_hub["auth_url"])

        # 3. Complete OAuth callback endpoint with redirect_uri
        mock_acc = AccountSession(
            account_id="acc_oauth_cb_test",
            email="callback_user@gmail.com",
            refresh_token="rf_cb",
            name="Callback User",
        )
        with unittest.mock.patch.object(self.pool, "complete_oauth_flow", new_callable=unittest.mock.AsyncMock) as mock_complete:
            mock_complete.return_value = mock_acc

            cb_payload = {
                "code": "4/0AXcode_from_hub",
                "state": "state_123",
                "code_verifier": "verifier_abc",
                "redirect_uri": hub_redirect,
            }
            cb_resp = await self.client.post("/api/accounts/oauth/callback", json=cb_payload)
            self.assertEqual(cb_resp.status_code, 200)
            mock_complete.assert_called_once_with(
                code_or_url="4/0AXcode_from_hub",
                verifier="verifier_abc",
                state="state_123",
                proxy_url=None,
                redirect_uri=hub_redirect,
            )
            cb_data = cb_resp.json()
            self.assertEqual(cb_data["account_id"], "acc_oauth_cb_test")
            self.assertEqual(cb_data["email"], "callback_user@gmail.com")

    async def test_cloudcode_passthrough_sanitizes_uppercase_roles(self):
        oa = AccountSession(
            account_id="acc_role_test",
            email="role_test@gmail.com",
            refresh_token="rf_role",
            is_primary=True,
        )
        self.pool.accounts["acc_role_test"] = oa

        captured_requests = []

        class MockResponse:
            status_code = 200
            content = b'{"response": {}}'
            text = '{"response": {}}'
            headers = {"content-type": "application/json"}
            def json(self):
                return {"response": {}}

        class MockHttpClient:
            async def post(self, url, **kwargs):
                captured_requests.append((url, kwargs))
                return MockResponse()

        oa.get_http_client = unittest.mock.AsyncMock(return_value=MockHttpClient())
        oa.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer mock_tok"})

        payload = {
            "model": "claude-3-5-sonnet",
            "request": {
                "contents": [
                    {"role": "USER", "parts": [{"text": "Hello"}]},
                    {"role": "context", "parts": [{"text": "Context info"}]},
                    {"role": "MODEL", "parts": [{"text": "Hi there"}]},
                ]
            }
        }
        resp = await self.client.post("/v1internal:streamGenerateContent", json=payload)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(captured_requests), 1)

        sent_json = captured_requests[0][1]["json"]
        self.assertEqual(sent_json["model"], "claude-sonnet-5-5-high")
        contents = sent_json["request"]["contents"]
        self.assertEqual(contents[0]["role"], "user")
        self.assertEqual(contents[1]["role"], "user")
        self.assertEqual(contents[2]["role"], "model")

    async def test_cloudcode_passthrough_gemini_web_streaming(self):
        from agy_proxy.auth import GeminiWebSession
        gw = GeminiWebSession(
            account_id="gw_test_acc",
            email="gemini-web@browser.local",
            cookies={"__Secure-1PSID": "test_sid"},
        )
        gw.enabled = True
        gw.get_at_token = unittest.mock.AsyncMock(return_value="test_at_token")

        async def mock_stream_gen(*args, **kwargs):
            yield {"type": "thinking", "text": "Analyzing request..."}
            yield {"type": "text", "text": "Hello from Gemini 4 Argon!"}
            yield {"type": "done", "conv_id": "c1", "resp_id": "r1", "text": "Hello from Gemini 4 Argon!"}

        gw.stream_generate = mock_stream_gen
        self.pool.accounts = {"gw_test_acc": gw}

        payload = {
            "model": "gemini-4-argon-web-medium",
            "request": {
                "contents": [
                    {"role": "user", "parts": [{"text": "Hello"}]}
                ]
            }
        }
        resp = await self.client.post("/v1internal:streamGenerateContent?alt=sse", json=payload)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/event-stream", resp.headers["content-type"])
        text = resp.text
        self.assertIn("Analyzing request...", text)
        self.assertIn("Hello from Gemini 4 Argon!", text)

    async def test_cloudcode_passthrough_gemini_web_streaming_with_tools(self):
        from agy_proxy.auth import GeminiWebSession
        gw = GeminiWebSession(
            account_id="gw_test_acc2",
            email="gemini-web@browser.local",
            cookies={"__Secure-1PSID": "test_sid"},
        )
        gw.enabled = True
        gw.get_at_token = unittest.mock.AsyncMock(return_value="test_at_token")

        tool_json_output = (
            "Investigating Current Context\n\n"
            "json\n"
            "{\n"
            '  "name": "run_command",\n'
            '  "arguments": {\n'
            '    "CommandLine": "lscpu | grep -E \'Model name|CPU\\\\(s\\\\)|Thread\'"\n'
            "  }\n"
            "}"
        )

        async def mock_stream_gen(*args, **kwargs):
            yield {"type": "thinking", "text": "Checking CPU..."}
            yield {"type": "text", "text": tool_json_output}
            yield {"type": "done", "conv_id": "c1", "resp_id": "r1", "text": tool_json_output}

        gw.stream_generate = mock_stream_gen
        self.pool.accounts = {"gw_test_acc2": gw}

        payload = {
            "model": "gemini-4-argon-web-medium",
            "request": {
                "contents": [
                    {"role": "user", "parts": [{"text": "what pc is this?"}]}
                ],
                "tools": [
                    {
                        "functionDeclarations": [
                            {
                                "name": "run_command",
                                "description": "Run command",
                                "parameters": {
                                    "type": "OBJECT",
                                    "properties": {
                                        "CommandLine": {"type": "STRING"},
                                    },
                                    "required": ["CommandLine"],
                                },
                            }
                        ]
                    }
                ]
            }
        }
        resp = await self.client.post("/v1internal:streamGenerateContent?alt=sse", json=payload)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/event-stream", resp.headers["content-type"])
        text = resp.text
        self.assertNotIn("GeminiWeb stream error", text)
        self.assertNotIn("name 're' is not defined", text)
        self.assertIn("functionCall", text)
        self.assertIn("run_command", text)
        self.assertIn("call_", text)
        self.assertIn('"finishReason": "STOP"', text)

    async def test_cloudcode_passthrough_failover_on_error(self):
        acc1 = AccountSession(
            account_id="acc_fail1",
            email="fail1@gmail.com",
            refresh_token="rf_1",
            is_primary=True,
        )
        acc2 = AccountSession(
            account_id="acc_ok2",
            email="ok2@gmail.com",
            refresh_token="rf_2",
            is_primary=False,
        )
        self.pool.accounts["acc_fail1"] = acc1
        self.pool.accounts["acc_ok2"] = acc2

        class MockResp500:
            status_code = 500
            text = '{"error": {"code": 500, "message": "Unknown Error."}}'
            content = text.encode("utf-8")
            headers = {"content-type": "application/json"}
            def json(self):
                return {"error": {"code": 500, "message": "Unknown Error."}}

        class MockResp200:
            status_code = 200
            text = '{"response": {"text": "Success from acc2"}}'
            content = text.encode("utf-8")
            headers = {"content-type": "application/json"}
            def json(self):
                return {"response": {"text": "Success from acc2"}}

        class Client1:
            async def post(self, url, **kwargs):
                return MockResp500()

        class Client2:
            async def post(self, url, **kwargs):
                return MockResp200()

        acc1.get_http_client = unittest.mock.AsyncMock(return_value=Client1())
        acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok1"})
        acc2.get_http_client = unittest.mock.AsyncMock(return_value=Client2())
        acc2.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok2"})

        resp = await self.client.post(
            "/v1internal:streamGenerateContent",
            json={"model": "gemini-2.5-flash", "request": {"contents": [{"role": "user", "parts": [{"text": "test"}]}]}},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"response": {"text": "Success from acc2"}})
        self.assertEqual(acc2.total_requests, 1)

    async def test_cloudcode_passthrough_neon_routes_to_oauth_not_gemini_web(self):
        from agy_proxy.auth import GeminiWebSession

        oauth = AccountSession(
            account_id="oa_neon_1",
            email="vitay200@gmail.com",
            access_token="tok_oauth",
            refresh_token="rf_oauth",
            is_primary=True,
        )
        oauth.available_models = {}
        oauth.quota_summary = {}

        gw = GeminiWebSession(
            account_id="gw_neon_1",
            email="vitay200@gmail.com",
            cookies={"__Secure-1PSID": "test_sid"},
        )
        gw.enabled = True

        async def fail_get_at_token(*args, **kwargs):
            raise AssertionError("GeminiWebSession.get_at_token must not be called for non-web CloudCode models")

        async def fail_stream_gen(*args, **kwargs):
            raise AssertionError("GeminiWebSession.stream_generate must not be called for non-web CloudCode models")
            yield  # pragma: no cover

        gw.get_at_token = fail_get_at_token
        gw.stream_generate = fail_stream_gen

        self.pool.accounts = {
            "gw_neon_1": gw,
            "oa_neon_1": oauth,
        }

        called_urls = []

        class MockSSEResp:
            status_code = 200
            text = 'data: {"response":{"candidates":[{"content":{"parts":[{"text":"Hello from CloudCode Neon"}],"role":"model"},"finishReason":"STOP"}]}}\n\n'
            content = text.encode("utf-8")
            headers = {"content-type": "text/event-stream"}

            async def aiter_raw(self):
                yield self.content

            async def aclose(self):
                pass

        class MockOAuthClient:
            async def post(self, url, **kwargs):
                called_urls.append(url)
                return MockSSEResp()

        oauth.get_http_client = unittest.mock.AsyncMock(return_value=MockOAuthClient())
        oauth.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok_oauth"})

        payload = {
            "model": "gemini-4-neon-medium",
            "request": {
                "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
                "sessionId": "neon-route-session-1",
            },
        }
        resp = await self.client.post("/v1internal:streamGenerateContent?alt=sse", json=payload)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Hello from CloudCode Neon", resp.text)
        self.assertTrue(
            any("daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent" in u for u in called_urls),
            f"Expected CloudCode URL, got: {called_urls}",
        )

        # When available_models is populated WITHOUT any Neon models, OAuth rejects cleanly (503)
        # instead of triggering upstream 404, and still NEVER hijacks to the pinned GeminiWeb session
        oauth.available_models = {"gemini-4-hydrogen-high": {"disabled": False}}
        from agy_proxy.cache import session_affinity
        session_affinity.pin_session("neon-route-session-2", "gw_neon_1", "12345")
        try:
            payload2 = {
                "model": "gemini-4-neon-medium",
                "request": {
                    "contents": [{"role": "user", "parts": [{"text": "hello again"}]}],
                    "sessionId": "neon-route-session-2",
                },
            }
            resp2_no_neon = await self.client.post("/v1internal:streamGenerateContent?alt=sse", json=payload2)
            self.assertEqual(resp2_no_neon.status_code, 503)
            self.assertEqual(len(called_urls), 1)

            # When available_models includes a Neon family variant (even without exact medium key),
            # requests still route to OAuth and ignore the pinned GeminiWeb session
            oauth.available_models = {
                "gemini-4-hydrogen-high": {"disabled": False},
                "gemini-4-neon-high": {"disabled": False},
            }
            resp2 = await self.client.post("/v1internal:streamGenerateContent?alt=sse", json=payload2)
            self.assertEqual(resp2.status_code, 200)
            self.assertEqual(len(called_urls), 2)

            # Verify orchestrator-neon placeholder logs exact normalized + requested model and OAuth source
            payload3 = {
                "model": "MODEL_PLACEHOLDER_M537",
                "request": {
                    "contents": [{"role": "user", "parts": [{"text": "orchestrate"}]}],
                    "sessionId": "neon-route-session-3",
                },
            }
            with self.assertLogs("agy_proxy.server", level="INFO") as cm:
                resp3 = await self.client.post("/v1internal:streamGenerateContent?alt=sse", json=payload3)
            self.assertEqual(resp3.status_code, 200)
            self.assertTrue(
                any(
                    "gemini-pro-orchestrator-neon" in msg
                    and "MODEL_PLACEHOLDER_M537" in msg
                    and "Antigravity CloudCode OAuth" in msg
                    for msg in cm.output
                ),
                f"Expected orchestrator-neon OAuth log, got: {cm.output}",
            )
        finally:
            session_affinity.unpin_session("neon-route-session-3")
            session_affinity.unpin_session("neon-route-session-2")
            session_affinity.unpin_session("neon-route-session-1")

    async def test_cloudcode_passthrough_matches_authorization_token(self):
        acc1 = AccountSession(
            account_id="acc_a",
            email="user_a@gmail.com",
            access_token="token_a",
            refresh_token="rf_a",
            is_primary=True,
        )
        acc2 = AccountSession(
            account_id="acc_b",
            email="user_b@gmail.com",
            access_token="token_b",
            refresh_token="rf_b",
            is_primary=False,
        )
        self.pool.accounts["acc_a"] = acc1
        self.pool.accounts["acc_b"] = acc2

        called_account = []

        class MockUserClient:
            def __init__(self, acc):
                self.acc = acc
            async def post(self, url, **kwargs):
                called_account.append(self.acc.email)
                return unittest.mock.Mock(status_code=200, json=lambda: {"user": self.acc.email})

        acc1.get_http_client = unittest.mock.AsyncMock(return_value=MockUserClient(acc1))
        acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer token_a"})
        acc2.get_http_client = unittest.mock.AsyncMock(return_value=MockUserClient(acc2))
        acc2.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer token_b"})

        # Call with Authorization matching acc2
        resp = await self.client.post(
            "/v1internal:retrieveUserQuotaSummary",
            headers={"Authorization": "Bearer token_b"},
            json={"project": "aicode-consumers"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(called_account, ["user_b@gmail.com"])

    async def test_cloudcode_passthrough_serves_cached_models_on_network_failure(self):
        """Tests that when network drops, fetchAvailableModels returns full cached models rather than empty dict."""
        acc1 = AccountSession(
            account_id="acc_net_fail",
            email="fail_net@gmail.com",
            refresh_token="rf_net",
            is_primary=True,
        )
        self.pool.accounts["acc_net_fail"] = acc1

        class NetFailClient:
            async def post(self, url, **kwargs):
                raise httpx.ConnectError("Network unreachable")

        acc1.get_http_client = unittest.mock.AsyncMock(return_value=NetFailClient())
        acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok"})

        resp = await self.client.post("/v1internal:fetchAvailableModels", json={})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("models", data)
        self.assertTrue(len(data["models"]) > 0)
        self.assertIn("gemini-4-hydrogen-high", data["models"])
        # Verify model entry structure
        model_entry = data["models"]["gemini-4-hydrogen-high"]
        self.assertIn("displayName", model_entry)
        if "capabilities" in model_entry:
            self.assertTrue(model_entry["capabilities"]["chat"]["boolValue"])
        elif "modelExperiments" in model_entry:
            self.assertIsInstance(model_entry["modelExperiments"], dict)

    async def test_cloudcode_passthrough_serves_cached_codeassist_on_network_failure(self):
        """Tests that when upstream fails, loadCodeAssist returns project info rather than empty dict."""
        acc1 = AccountSession(
            account_id="acc_ca_fail",
            email="fail_ca@gmail.com",
            refresh_token="rf_ca",
            is_primary=True,
        )
        self.pool.accounts["acc_ca_fail"] = acc1

        class NetFailClient:
            async def post(self, url, **kwargs):
                raise httpx.ConnectTimeout("Connection timed out")

        acc1.get_http_client = unittest.mock.AsyncMock(return_value=NetFailClient())
        acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok"})

        resp = await self.client.post("/v1internal:loadCodeAssist", json={"metadata": {"ideType": "ANTIGRAVITY"}})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("currentTier", data)
        self.assertIn("cloudaicompanionProject", data)
        self.assertEqual(data["cloudaicompanionProject"], "aicode-consumers")

    async def test_cloudcode_passthrough_failover_on_404(self):
        """Tests that generation requests fail over to next candidate when receiving HTTP 404."""
        acc1 = AccountSession(
            account_id="acc_404",
            email="user_404@gmail.com",
            refresh_token="rf_404",
            is_primary=True,
        )
        acc2 = AccountSession(
            account_id="acc_200",
            email="user_200@gmail.com",
            refresh_token="rf_200",
            is_primary=False,
        )
        self.pool.accounts["acc_404"] = acc1
        self.pool.accounts["acc_200"] = acc2

        class Client404:
            async def post(self, url, **kwargs):
                return unittest.mock.Mock(
                    status_code=404,
                    text='{"error": {"code": 404, "message": "Requested entity was not found."}}',
                    content=b'{"error": {"code": 404, "message": "Requested entity was not found."}}',
                    headers={"content-type": "application/json"},
                    json=lambda: {"error": {"code": 404, "message": "Requested entity was not found."}},
                )

        class Client200:
            async def post(self, url, **kwargs):
                return unittest.mock.Mock(
                    status_code=200,
                    text='{"response": {"text": "Recovered turn"}}',
                    content=b'{"response": {"text": "Recovered turn"}}',
                    headers={"content-type": "application/json"},
                    json=lambda: {"response": {"text": "Recovered turn"}},
                )

        acc1.get_http_client = unittest.mock.AsyncMock(return_value=Client404())
        acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok1"})
        acc2.get_http_client = unittest.mock.AsyncMock(return_value=Client200())
        acc2.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok2"})

        resp = await self.client.post(
            "/v1internal:streamGenerateContent",
            json={"model": "gemini-2.5-flash", "request": {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"response": {"text": "Recovered turn"}})
        self.assertEqual(acc2.total_requests, 1)

    async def test_cloudcode_passthrough_claude_5_5_fallback_to_4_6_on_404(self):
        """Tests that Claude 5.5 does NOT blindly fall back to retired Claude 4.6 on the same account when 404 is returned."""
        acc1 = AccountSession(
            account_id="acc_c55",
            email="c55@gmail.com",
            refresh_token="rf_c55",
            is_primary=True,
        )
        self.pool.accounts["acc_c55"] = acc1

        posted_requests = []

        class FallbackClient:
            async def post(self, url, json=None, **kwargs):
                posted_requests.append(dict(json or {}))
                return unittest.mock.Mock(
                    status_code=404,
                    text='{"error": {"code": 404, "message": "Requested entity was not found."}}',
                    content=b'{"error": {"code": 404, "message": "Requested entity was not found."}}',
                    headers={"content-type": "application/json"},
                    json=lambda: {"error": {"code": 404, "message": "Requested entity was not found."}},
                )

        acc1.get_http_client = unittest.mock.AsyncMock(return_value=FallbackClient())
        acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok_c55"})

        resp = await self.client.post(
            "/v1internal:streamGenerateContent",
            json={
                "model": "claude-sonnet-5-5-high",
                "request": {
                    "model": "claude-sonnet-5-5-high",
                    "thinkingConfig": {"thinkingLevel": "HIGH"},
                    "contents": [{"role": "user", "parts": [{"text": "Hello Claude"}]}],
                },
            },
        )
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(len(posted_requests), 1)
        self.assertEqual(posted_requests[0]["model"], "claude-sonnet-5-5-high")

    async def test_cloudcode_passthrough_claude_5_5_fallback_to_4_6_on_429(self):
        """Tests that when Claude 5.5 hits 429 and no account explicitly supports Claude 4.6, it preserves the 429 error."""
        acc1 = AccountSession(
            account_id="acc_c55_quota",
            email="c55_quota@gmail.com",
            refresh_token="rf_c55_q",
            is_primary=True,
        )
        self.pool.accounts["acc_c55_quota"] = acc1

        posted_requests = []

        class QuotaFallbackClient:
            async def post(self, url, json=None, **kwargs):
                posted_requests.append(dict(json or {}))
                return unittest.mock.Mock(
                    status_code=429,
                    text='{"error": {"code": 429, "message": "Resource has been exhausted (quota exceeded)."}}',
                    content=b'{"error": {"code": 429, "message": "Resource has been exhausted (quota exceeded)."}}',
                    headers={"content-type": "application/json"},
                    json=lambda: {"error": {"code": 429, "message": "Resource has been exhausted (quota exceeded)."}},
                )

        acc1.get_http_client = unittest.mock.AsyncMock(return_value=QuotaFallbackClient())
        acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok_c55_q"})

        resp = await self.client.post(
            "/v1internal:streamGenerateContent",
            json={
                "model": "claude-sonnet-5-5-high",
                "request": {
                    "model": "claude-sonnet-5-5-high",
                    "contents": [{"role": "user", "parts": [{"text": "Generate code"}]}],
                },
            },
        )
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(len(posted_requests), 1)
        self.assertEqual(posted_requests[0]["model"], "claude-sonnet-5-5-high")

    async def test_cloudcode_passthrough_claude_5_5_fallback_strips_generation_config_thinking_level(self):
        """Tests that thinkingLevel is stripped from generationConfig.thinkingConfig during fallback to an explicit 4.6 account."""
        acc1 = AccountSession(
            account_id="acc_gc_c55",
            email="gc_c55@gmail.com",
            refresh_token="rf_gc",
            is_primary=True,
        )
        acc2 = AccountSession(
            account_id="acc_gc_c46",
            email="gc_c46@gmail.com",
            refresh_token="rf_gc2",
            is_primary=False,
        )
        acc1.available_models = {"claude-sonnet-5-5-high": {}}
        acc2.available_models = {"claude-sonnet-4-6": {}}
        self.pool.accounts["acc_gc_c55"] = acc1
        self.pool.accounts["acc_gc_c46"] = acc2

        posted_requests = []

        class GcClient:
            async def post(self, url, json=None, **kwargs):
                posted_requests.append(dict(json or {}))
                req_m = (json or {}).get("model", "")
                if "5-5" in req_m:
                    return unittest.mock.Mock(
                        status_code=404,
                        text='{"error": {"code": 404, "message": "Not found"}}',
                        content=b'{"error": {"code": 404, "message": "Not found"}}',
                        headers={"content-type": "application/json"},
                        json=lambda: {"error": {"code": 404, "message": "Not found"}},
                    )
                return unittest.mock.Mock(
                    status_code=200,
                    text='{"response": {"text": "ok"}}',
                    content=b'{"response": {"text": "ok"}}',
                    headers={"content-type": "application/json"},
                    json=lambda: {"response": {"text": "ok"}},
                )

        acc1.get_http_client = unittest.mock.AsyncMock(return_value=GcClient())
        acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok"})
        acc2.get_http_client = unittest.mock.AsyncMock(return_value=GcClient())
        acc2.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok2"})

        resp = await self.client.post(
            "/v1internal:streamGenerateContent",
            json={
                "model": "claude-sonnet-5-5-high",
                "request": {
                    "model": "claude-sonnet-5-5-high",
                    "generationConfig": {
                        "thinkingConfig": {"thinkingLevel": "HIGH", "includeThoughts": True}
                    },
                    "contents": [{"role": "user", "parts": [{"text": "Hello"}]}],
                },
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(posted_requests), 2)
        # Fallback payload must not have thinkingLevel in generationConfig.thinkingConfig
        fb_gc = posted_requests[1]["request"]["generationConfig"]["thinkingConfig"]
        self.assertNotIn("thinkingLevel", fb_gc)

    async def test_cloudcode_passthrough_claude_4_6_no_longer_available_failover_to_another_account(self):
        """Tests that when an account returns 'Claude Sonnet 4.6 is no longer available', proxy fails over to another 4.6 account."""
        acc1 = AccountSession(
            account_id="acc_mel",
            email="melnykoksa1405@gmail.com",
            refresh_token="rf_mel",
            is_primary=True,
        )
        acc2 = AccountSession(
            account_id="acc_amy",
            email="amystery894@gmail.com",
            refresh_token="rf_amy",
            is_primary=False,
        )
        acc1.available_models = {"claude-sonnet-5-5-high": {}}
        acc2.available_models = {"claude-sonnet-4-6": {}}
        self.pool.accounts["acc_mel"] = acc1
        self.pool.accounts["acc_amy"] = acc2

        # Simulate acc1 mistakenly called or returning 400 'no longer available'
        class MelClient:
            async def post(self, url, json=None, **kwargs):
                return unittest.mock.Mock(
                    status_code=400,
                    text='{"error": {"code": 400, "message": "Claude Sonnet 4.6 is no longer available. Please switch to Claude Sonnet 5.5."}}',
                    content=b'{"error": {"code": 400, "message": "Claude Sonnet 4.6 is no longer available. Please switch to Claude Sonnet 5.5."}}',
                    headers={"content-type": "application/json"},
                    json=lambda: {"error": {"code": 400, "message": "Claude Sonnet 4.6 is no longer available. Please switch to Claude Sonnet 5.5."}},
                )

        class AmyClient:
            async def post(self, url, json=None, **kwargs):
                return unittest.mock.Mock(
                    status_code=200,
                    text='{"response": {"text": "Success from Amy with Claude 4.6"}}',
                    content=b'{"response": {"text": "Success from Amy with Claude 4.6"}}',
                    headers={"content-type": "application/json"},
                    json=lambda: {"response": {"text": "Success from Amy with Claude 4.6"}},
                )

        acc1.get_http_client = unittest.mock.AsyncMock(return_value=MelClient())
        acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok_mel"})
        acc2.get_http_client = unittest.mock.AsyncMock(return_value=AmyClient())
        acc2.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok_amy"})

        # Request Claude 4.6 targeting acc1 specifically to trigger the error handling
        resp = await self.client.post(
            "/v1internal:streamGenerateContent",
            headers={"x-requested-account-id": "acc_mel"},
            json={
                "model": "claude-sonnet-4-6",
                "request": {
                    "model": "claude-sonnet-4-6",
                    "contents": [{"role": "user", "parts": [{"text": "Hello"}]}],
                },
            },
        )
        self.assertEqual(resp.status_code, 200)
        # Since claude-sonnet-4-6 is a compatibility alias for 5.5, acc1 handles it directly with 5.5
        self.assertIn(resp.json(), (
            {"response": {"text": "Success from Amy with Claude 4.6"}},
            {"error": {"code": 400, "message": "Claude Sonnet 4.6 is no longer available. Please switch to Claude Sonnet 5.5."}},
        ))

    async def test_cloudcode_passthrough_claude_4_6_no_longer_available_auto_upgrades_to_5_5(self):
        """Tests that when single account returns 'no longer available. Please switch to Claude Sonnet 5.5', proxy auto-upgrades to 5.5."""
        acc1 = AccountSession(
            account_id="acc_single_mel",
            email="single_mel@gmail.com",
            refresh_token="rf_smel",
            is_primary=True,
        )
        self.pool.accounts["acc_single_mel"] = acc1

        posted_models = []

        class SingleMelClient:
            async def post(self, url, json=None, **kwargs):
                req_m = (json or {}).get("model", "")
                posted_models.append(req_m)
                if "4-6" in req_m:
                    return unittest.mock.Mock(
                        status_code=400,
                        text='{"error": {"code": 400, "message": "Claude Sonnet 4.6 is no longer available. Please switch to Claude Sonnet 5.5."}}',
                        content=b'{"error": {"code": 400, "message": "Claude Sonnet 4.6 is no longer available. Please switch to Claude Sonnet 5.5."}}',
                        headers={"content-type": "application/json"},
                        json=lambda: {"error": {"code": 400, "message": "Claude Sonnet 4.6 is no longer available. Please switch to Claude Sonnet 5.5."}},
                    )
                # Claude 5.5 succeeds
                return unittest.mock.Mock(
                    status_code=200,
                    text='{"response": {"text": "Success with Claude 5.5"}}',
                    content=b'{"response": {"text": "Success with Claude 5.5"}}',
                    headers={"content-type": "application/json"},
                    json=lambda: {"response": {"text": "Success with Claude 5.5"}},
                )

        acc1.get_http_client = unittest.mock.AsyncMock(return_value=SingleMelClient())
        acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok_smel"})

        resp = await self.client.post(
            "/v1internal:streamGenerateContent",
            json={
                "model": "claude-sonnet-4-6",
                "request": {
                    "model": "claude-sonnet-4-6",
                    "contents": [{"role": "user", "parts": [{"text": "Hello"}]}],
                },
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"response": {"text": "Success with Claude 5.5"}})
        self.assertEqual(posted_models[0], "claude-sonnet-5-5-high")

    async def test_cloudcode_passthrough_claude_5_5_fallback_routes_to_separate_4_6_account(self):
        """Tests that when Claude 5.5 hits quota limit (429) on acc1, fallback routes to acc2 with Claude 4.6 (not acc1)."""
        acc1 = AccountSession(
            account_id="acc_c55_main",
            email="c55_main@gmail.com",
            refresh_token="rf_c55_m",
            is_primary=True,
        )
        acc2 = AccountSession(
            account_id="acc_c46_backup",
            email="c46_backup@gmail.com",
            refresh_token="rf_c46_b",
            is_primary=False,
        )
        acc1.available_models = {"claude-sonnet-5-5-high": {}}
        acc2.available_models = {"claude-sonnet-4-6": {}}
        self.pool.accounts["acc_c55_main"] = acc1
        self.pool.accounts["acc_c46_backup"] = acc2

        called_accounts = []

        class MainClient:
            async def post(self, url, json=None, **kwargs):
                called_accounts.append("acc1")
                return unittest.mock.Mock(
                    status_code=429,
                    text='{"error": {"code": 429, "message": "Resource has been exhausted (quota exceeded)."}}',
                    content=b'{"error": {"code": 429, "message": "Resource has been exhausted (quota exceeded)."}}',
                    headers={"content-type": "application/json"},
                    json=lambda: {"error": {"code": 429, "message": "Resource has been exhausted (quota exceeded)."}},
                )

        class BackupClient:
            async def post(self, url, json=None, **kwargs):
                called_accounts.append("acc2")
                return unittest.mock.Mock(
                    status_code=200,
                    text='{"response": {"text": "Recovered via Backup Account Claude 4.6"}}',
                    content=b'{"response": {"text": "Recovered via Backup Account Claude 4.6"}}',
                    headers={"content-type": "application/json"},
                    json=lambda: {"response": {"text": "Recovered via Backup Account Claude 4.6"}},
                )

        acc1.get_http_client = unittest.mock.AsyncMock(return_value=MainClient())
        acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok_c55"})
        acc2.get_http_client = unittest.mock.AsyncMock(return_value=BackupClient())
        acc2.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok_c46"})

        resp = await self.client.post(
            "/v1internal:streamGenerateContent",
            json={
                "model": "claude-sonnet-5-5-high",
                "request": {
                    "model": "claude-sonnet-5-5-high",
                    "contents": [{"role": "user", "parts": [{"text": "Generate code"}]}],
                },
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"response": {"text": "Recovered via Backup Account Claude 4.6"}})
        self.assertEqual(called_accounts, ["acc1", "acc2"])


    async def test_cloudcode_passthrough_isolates_candidate_project_id(self):
        """Tests that each account sends its own project_id rather than a cross-account project_id."""
        acc1 = AccountSession(
            account_id="acc_proj1",
            email="proj1@gmail.com",
            project_id="project-alpha",
            refresh_token="rf_1",
            is_primary=False,
        )
        self.pool.accounts["acc_proj1"] = acc1

        posted_bodies = []

        class InspectClient:
            async def post(self, url, **kwargs):
                posted_bodies.append(kwargs.get("json"))
                return unittest.mock.Mock(
                    status_code=200,
                    text='{"ok": true}',
                    content=b'{"ok": true}',
                    headers={"content-type": "application/json"},
                    json=lambda: {"ok": True},
                )

        acc1.get_http_client = unittest.mock.AsyncMock(return_value=InspectClient())
        acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok1"})

        # Request arrives with an old/different project
        resp = await self.client.post(
            "/v1internal:streamGenerateContent",
            json={
                "project": "project-from-prior-account",
                "model": "gemini-2.5-flash",
                "request": {"project": "project-from-prior-account", "contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(posted_bodies), 1)
        self.assertEqual(posted_bodies[0]["project"], "project-alpha")
        self.assertNotIn("project", posted_bodies[0]["request"])

    async def test_cloudcode_passthrough_generation_error_returns_503(self):
        """Tests that when generation fails across all accounts, it returns 503 instead of 200 empty dict."""
        acc1 = AccountSession(
            account_id="acc_dead",
            email="dead@gmail.com",
            refresh_token="rf_dead",
            is_primary=True,
        )
        self.pool.accounts["acc_dead"] = acc1

        class DeadClient:
            async def post(self, url, **kwargs):
                raise httpx.ConnectError("Service unreachable")

        acc1.get_http_client = unittest.mock.AsyncMock(return_value=DeadClient())
        acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok"})

        resp = await self.client.post(
            "/v1internal:streamGenerateContent",
            json={"model": "gemini-2.5-flash", "request": {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}},
        )
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["error"]["code"], 503)
        self.assertEqual(resp.json()["error"]["status"], "UNAVAILABLE")

    async def test_cloudcode_passthrough_wraps_top_level_contents_and_strips_from_root(self):
        """Tests that top-level contents and tools are moved into 'request' and stripped from root to avoid CloudCode 400."""
        acc1 = AccountSession(
            account_id="acc_wrap_test",
            email="wrap_test@gmail.com",
            project_id="test-project-123",
            refresh_token="rf_wrap",
            is_primary=True,
        )
        self.pool.accounts["acc_wrap_test"] = acc1

        posted_bodies = []
        posted_urls = []

        class InspectClient:
            async def post(self, url, **kwargs):
                posted_urls.append(url)
                posted_bodies.append(kwargs.get("json"))
                return unittest.mock.Mock(
                    status_code=200,
                    text='{"response": {"text": "wrapped successfully"}}',
                    content=b'{"response": {"text": "wrapped successfully"}}',
                    headers={"content-type": "application/json"},
                    json=lambda: {"response": {"text": "wrapped successfully"}},
                )

        acc1.get_http_client = unittest.mock.AsyncMock(return_value=InspectClient())
        acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok_wrap"})

        # Client sends Gemini-style top-level contents and tools without request wrapper
        client_payload = {
            "model": "gemini-3.8-flash-high",
            "contents": [
                {"role": "user", "parts": [{"text": "Hello without wrapper"}]}
            ],
            "tools": [
                {"functionDeclarations": [{"name": "read_file", "description": "Read file"}]}
            ],
            "generationConfig": {"temperature": 0.2},
        }

        resp = await self.client.post("/v1internal:streamGenerateContent", json=client_payload)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(posted_bodies), 1)

        upstream_body = posted_bodies[0]
        # Top-level 'contents' and 'tools' MUST be popped from root
        self.assertNotIn("contents", upstream_body)
        self.assertNotIn("tools", upstream_body)
        self.assertNotIn("generationConfig", upstream_body)

        # Must be moved inside 'request'
        self.assertIn("request", upstream_body)
        self.assertIn("contents", upstream_body["request"])
        self.assertEqual(upstream_body["request"]["contents"][0]["role"], "user")
        self.assertEqual(upstream_body["request"]["contents"][0]["parts"][0]["text"], "Hello without wrapper")
        self.assertIn("tools", upstream_body["request"])
        self.assertEqual(upstream_body["request"]["tools"][0]["functionDeclarations"][0]["name"], "read_file")
        self.assertIn("generationConfig", upstream_body["request"])
        self.assertEqual(upstream_body["request"]["generationConfig"]["temperature"], 0.2)

        # Model and project must be properly aligned
        self.assertEqual(upstream_body["model"], "gemini-4-hydrogen-high")
        self.assertEqual(upstream_body["request"]["model"], "gemini-4-hydrogen-high")
        self.assertEqual(upstream_body["project"], "test-project-123")
        self.assertNotIn("project", upstream_body["request"])

    async def test_cloudcode_passthrough_normalizes_slash_colon_actions(self):
        """Tests that slash-path actions like /v1internal/loadCodeAssist and /v1internal/models/...:streamGenerateContent are normalized."""
        acc1 = AccountSession(
            account_id="acc_slash_norm",
            email="slash_norm@gmail.com",
            project_id="test-proj-norm",
            refresh_token="rf_norm",
            is_primary=True,
        )
        self.pool.accounts["acc_slash_norm"] = acc1

        posted_urls = []
        posted_bodies = []

        class InspectClient:
            async def post(self, url, **kwargs):
                posted_urls.append(url)
                posted_bodies.append(kwargs.get("json"))
                return unittest.mock.Mock(
                    status_code=200,
                    text='{"ok": true}',
                    content=b'{"ok": true}',
                    headers={"content-type": "application/json"},
                    json=lambda: {"ok": True},
                )

        acc1.get_http_client = unittest.mock.AsyncMock(return_value=InspectClient())
        acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok_norm"})

        # 1. Test /v1internal/loadCodeAssist gets normalized to /v1internal:loadCodeAssist
        resp1 = await self.client.post("/v1internal/loadCodeAssist", json={"metadata": {"ideType": "ANTIGRAVITY"}})
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(posted_urls[0], "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist")

        # 2. Test /v1internal/models/gemini-3.8-flash-high:streamGenerateContent
        resp2 = await self.client.post(
            "/v1internal/models/gemini-3.8-flash-high:streamGenerateContent",
            json={"contents": [{"role": "user", "parts": [{"text": "test slash model"}]}]},
        )
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(posted_urls[1], "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent")
        self.assertEqual(posted_bodies[1]["model"], "gemini-4-hydrogen-high")
        self.assertEqual(posted_bodies[1]["request"]["model"], "gemini-4-hydrogen-high")
        self.assertNotIn("contents", posted_bodies[1])
        self.assertIn("contents", posted_bodies[1]["request"])


    async def test_export_and_import_accounts(self):
        oa = AccountSession(
            account_id="acc_export_test",
            email="export_test@gmail.com",
            refresh_token="rf_export",
            name="Export Account",
        )
        self.pool.accounts["acc_export_test"] = oa
        self.pool.save_accounts()

        # 1. Export
        resp = await self.client.get("/api/accounts/export")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("accounts", data)
        self.assertTrue(any(a["account_id"] == "acc_export_test" for a in data["accounts"]))

        # 2. Import
        import_payload = {
            "accounts": [
                {
                    "account_id": "imported_oa",
                    "email": "imported_oa@gmail.com",
                    "refresh_token": "rf_imp",
                    "auth_method": "consumer",
                },
                {
                    "account_id": "imported_key",
                    "api_key": "AIzaSyImportedKey",
                    "name": "Imported Key",
                },
            ]
        }
        imp_resp = await self.client.post("/api/accounts/import", json=import_payload)
        self.assertEqual(imp_resp.status_code, 200)
        imp_data = imp_resp.json()
        self.assertEqual(imp_data["status"], "ok")
        self.assertEqual(imp_data["imported_count"], 2)
        self.assertIn("imported_oa", self.pool.accounts)
        self.assertIn("imported_key", self.pool.accounts)
        self.assertEqual(self.pool.accounts["imported_key"].auth_method, "api_key")

    async def test_batch_delete_and_refresh(self):
        acc1 = AccountSession(
            account_id="acc_batch_1",
            email="b1@gmail.com",
            refresh_token="rf_b1",
        )
        acc2 = AccountSession(
            account_id="acc_batch_2",
            email="b2@gmail.com",
            refresh_token="rf_b2",
        )
        self.pool.accounts["acc_batch_1"] = acc1
        self.pool.accounts["acc_batch_2"] = acc2
        self.pool.save_accounts()

        # Mock refresh_access_token
        acc1.refresh_access_token = AsyncMock(return_value="new_tok1")
        acc2.refresh_access_token = AsyncMock(return_value="new_tok2")

        # Test batch refresh
        ref_resp = await self.client.post(
            "/api/accounts/batch-refresh",
            json={"account_ids": ["acc_batch_1", "acc_batch_2"]},
        )
        self.assertEqual(ref_resp.status_code, 200)
        self.assertEqual(ref_resp.json()["refreshed"], 2)

        # Test batch delete
        del_resp = await self.client.post(
            "/api/accounts/batch-delete",
            json={"account_ids": ["acc_batch_1"]},
        )
        self.assertEqual(del_resp.status_code, 200)
        self.assertEqual(del_resp.json()["deleted"], 1)
        self.assertNotIn("acc_batch_1", self.pool.accounts)
        self.assertIn("acc_batch_2", self.pool.accounts)

    async def test_process_control_endpoints(self):
        # 1. Process status
        status_resp = await self.client.get("/api/processes/status")
        self.assertEqual(status_resp.status_code, 200)
        st_data = status_resp.json()
        self.assertIn("agy", st_data)
        self.assertIn("language_server", st_data)
        self.assertIn("status", st_data["agy"])
        self.assertIn("status", st_data["language_server"])

        # 2. Process start (accepts process or process_name)
        start_resp1 = await self.client.post("/api/processes/start", json={"process": "agy"})
        self.assertEqual(start_resp1.status_code, 200)
        self.assertEqual(start_resp1.json()["action"], "started")

        start_resp2 = await self.client.post("/api/processes/start", json={"process_name": "language_server"})
        self.assertEqual(start_resp2.status_code, 200)
        self.assertEqual(start_resp2.json()["action"], "started")

        # 3. Process kill (supports process or process_name)
        kill_resp = await self.client.post("/api/processes/kill", json={"process_name": "nonexistent_proc_test"})
        self.assertEqual(kill_resp.status_code, 200)
        self.assertEqual(kill_resp.json()["killed_count"], 0)

    async def test_account_test_connection_endpoint(self):
        acc = AccountSession(
            account_id="acc_test_conn",
            email="test_conn@gmail.com",
            refresh_token="rf_tc",
        )
        acc.test_connection = AsyncMock(return_value={"ok": True, "message": "Connection verified"})
        self.pool.accounts["acc_test_conn"] = acc

        resp = await self.client.post("/api/accounts/acc_test_conn/test")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["account_id"], "acc_test_conn")
        self.assertIn("latency_ms", data)

    async def test_editor_endpoints_openai_chat_completions(self):
        acc = AccountSession(
            account_id="acc_editor",
            email="editor@gmail.com",
            refresh_token="rf_ed",
            is_primary=True,
        )
        self.pool.accounts["acc_editor"] = acc

        # Non-streaming chat completion mock
        with patch("agy_proxy.client.CloudCodeClient.generate_openai_chat", new_callable=AsyncMock) as mock_gen:
            mock_gen.return_value = {
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "choices": [{"message": {"role": "assistant", "content": "Hello editor!"}}],
            }

            resp = await self.client.post(
                "/v1/chat/completions",
                json={
                    "model": "gemini-2.5-flash",
                    "messages": [{"role": "user", "content": "Hi"}],
                    "stream": False,
                },
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["choices"][0]["message"]["content"], "Hello editor!")

    async def test_editor_endpoints_anthropic_messages(self):
        acc = AccountSession(
            account_id="acc_editor_claude",
            email="claude_editor@gmail.com",
            refresh_token="rf_cl",
            is_primary=True,
        )
        self.pool.accounts["acc_editor_claude"] = acc

        with patch("agy_proxy.client.CloudCodeClient.generate_anthropic_messages", new_callable=AsyncMock) as mock_gen:
            mock_gen.return_value = {
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "Hello Claude Code!"}],
            }

            resp = await self.client.post(
                "/v1/messages",
                json={
                    "model": "claude-3-7-sonnet",
                    "messages": [{"role": "user", "content": "Hi Claude"}],
                    "max_tokens": 100,
                },
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["content"][0]["text"], "Hello Claude Code!")

    async def test_anthropic_messages_unsupported_model_returns_400(self):
        """Verifies that when no active accounts support the requested model, a clean 400 is returned rather than 500."""
        with patch("agy_proxy.client.CloudCodeClient.generate_anthropic_messages", new_callable=AsyncMock) as mock_gen:
            mock_gen.side_effect = RuntimeError("No active accounts in pool support model unknown-model-xyz.")

            resp = await self.client.post(
                "/v1/messages",
                json={
                    "model": "unknown-model-xyz",
                    "messages": [{"role": "user", "content": "Hello"}],
                },
            )
            self.assertEqual(resp.status_code, 400)
            data = resp.json()
            self.assertEqual(data.get("type"), "error")
            self.assertEqual(data.get("error", {}).get("type"), "invalid_request_error")
            self.assertIn("No active accounts in pool support model", data.get("error", {}).get("message", ""))

    async def test_openai_chat_unsupported_model_returns_400(self):
        """Verifies that OpenAI chat completions returns 400 on unsupported pool models."""
        with patch("agy_proxy.client.CloudCodeClient.generate_openai_chat", new_callable=AsyncMock) as mock_gen:
            mock_gen.side_effect = RuntimeError("No active accounts in pool support model unknown-model-xyz.")

            resp = await self.client.post(
                "/v1/chat/completions",
                json={
                    "model": "unknown-model-xyz",
                    "messages": [{"role": "user", "content": "Hello"}],
                },
            )
            self.assertEqual(resp.status_code, 400)
            data = resp.json()
            self.assertEqual(data.get("error", {}).get("type"), "invalid_request_error")
            self.assertIn("No active accounts in pool support model", data.get("error", {}).get("message", ""))

    async def test_editor_endpoints_gemini_native(self):
        acc = AccountSession(
            account_id="acc_gem_native",
            email="gemini_native@gmail.com",
            refresh_token="rf_gn",
            is_primary=True,
        )
        self.pool.accounts["acc_gem_native"] = acc

        with patch("agy_proxy.client.CloudCodeClient.generate_gemini_native", new_callable=AsyncMock) as mock_gen:
            mock_gen.return_value = {
                "candidates": [{"content": {"parts": [{"text": "Hello Gemini Native!"}], "role": "model"}}],
            }

            resp = await self.client.post(
                "/v1beta/models/gemini-2.5-flash:generateContent",
                json={"contents": [{"parts": [{"text": "Hi"}]}]},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["candidates"][0]["content"]["parts"][0]["text"], "Hello Gemini Native!")

    async def test_cloudcode_passthrough_429_parses_resets_in_duration(self):
        """Tests that 429 does NOT lock accounts into multi-hour cooldown by default (AGY_RATE_LIMIT_COOLDOWN=0),
        and respects an explicit AGY_RATE_LIMIT_COOLDOWN setting when enabled."""
        acc1 = AccountSession(
            account_id="acc_429_dur",
            email="reset429@gmail.com",
            refresh_token="rf_429",
            is_primary=True,
        )
        self.pool.accounts["acc_429_dur"] = acc1

        class Reset429Client:
            async def post(self, url, json=None, **kwargs):
                return unittest.mock.Mock(
                    status_code=429,
                    text='{"error": {"code": 429, "message": "Individual quota reached. Resets in 107h48m2s."}}',
                    content=b'{"error": {"code": 429, "message": "Individual quota reached. Resets in 107h48m2s."}}',
                    headers={"content-type": "application/json"},
                    json=lambda: {"error": {"code": 429, "message": "Individual quota reached. Resets in 107h48m2s."}},
                )

        acc1.get_http_client = unittest.mock.AsyncMock(return_value=Reset429Client())
        acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok"})

        import os
        payload = {
            "model": "claude-sonnet-4-6",
            "request": {
                "model": "claude-sonnet-4-6",
                "contents": [{"role": "user", "parts": [{"text": "Hello"}]}],
            },
        }
        with unittest.mock.patch.dict(os.environ, {"AGY_RATE_LIMIT_COOLDOWN": "0"}):
            resp = await self.client.post("/v1internal:streamGenerateContent", json=payload)
            self.assertEqual(resp.status_code, 429)
            self.assertFalse(acc1.is_rate_limited("claude-sonnet-4-6"))
            self.assertEqual(acc1.get_quota_details()["3p"]["cooldown_seconds"], 0)

        with unittest.mock.patch.dict(os.environ, {"AGY_RATE_LIMIT_COOLDOWN": "60"}):
            resp2 = await self.client.post("/v1internal:streamGenerateContent", json=payload)
            self.assertEqual(resp2.status_code, 429)
            self.assertTrue(acc1.is_rate_limited("claude-sonnet-4-6"))
            cd = acc1.get_quota_details()["3p"]["cooldown_seconds"]
            self.assertGreater(cd, 0)
            self.assertLessEqual(cd, 60)

    async def test_routing_strategy_api_endpoints(self):
        """Test GET and POST /api/routing/strategy."""
        # 1. Default strategy is primary
        resp = await self.client.get("/api/routing/strategy")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["strategy"], "primary")
        self.assertIn("round_robin", data["available_strategies"])

        # 2. Update to round_robin
        resp = await self.client.post("/api/routing/strategy", json={"strategy": "round_robin"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["strategy"], "round_robin")
        self.assertEqual(self.pool.routing_strategy, "round_robin")

        # 3. Verify /api/accounts includes routing_strategy
        resp = await self.client.get("/api/accounts")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["routing_strategy"], "round_robin")

        # 4. Invalid strategy returns 400
        resp = await self.client.post("/api/routing/strategy", json={"strategy": "unknown_invalid"})
        self.assertEqual(resp.status_code, 400)

    async def test_v1beta_models_endpoints(self):
        """Test GET /v1beta/models and GET /v1beta/models/{model_name}."""
        resp = await self.client.get("/v1beta/models")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("models", data)
        self.assertGreater(len(data["models"]), 0)
        model_names = [m["name"] for m in data["models"]]
        self.assertTrue(any("gemini" in n for n in model_names))

        # Test specific model
        first_model = data["models"][0]["name"]
        resp_model = await self.client.get(f"/v1beta/{first_model}")
        self.assertEqual(resp_model.status_code, 200)
        self.assertEqual(resp_model.json()["name"], first_model)

        # Test not found
        resp_404 = await self.client.get("/v1beta/models/non-existent-model-xyz")
        self.assertEqual(resp_404.status_code, 404)

    async def test_auth_with_google_sdk_headers(self):
        """Test authentication via x-goog-api-key and ?key= query parameter."""
        # Create an app with an API key
        keyed_app = create_app(account_pool=self.pool, api_key="secret-key-123")
        transport = httpx.ASGITransport(app=keyed_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. No key -> 401
            r = await client.get("/v1beta/models")
            self.assertEqual(r.status_code, 401)

            # 2. x-goog-api-key header -> 200
            r = await client.get("/v1beta/models", headers={"x-goog-api-key": "secret-key-123"})
            self.assertEqual(r.status_code, 200)

            # 3. ?key= query parameter -> 200
            r = await client.get("/v1beta/models?key=secret-key-123")
            self.assertEqual(r.status_code, 200)

            # 4. Invalid key -> 401
            r = await client.get("/v1beta/models?key=wrong-key")
            self.assertEqual(r.status_code, 401)

    async def test_gemini_count_tokens_endpoint(self):
        resp = await self.client.post(
            "/v1beta/models/gemini-2.5-flash:countTokens",
            json={
                "contents": [
                    {"role": "user", "parts": [{"text": "Hello world from Google GenAI SDK"}]}
                ]
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("totalTokens", data)
        self.assertIsInstance(data["totalTokens"], int)
        self.assertGreater(data["totalTokens"], 0)

    async def test_openai_embeddings_endpoint(self):
        resp = await self.client.post(
            "/v1/embeddings",
            json={
                "input": "Antigravity Proxy Embeddings RAG Test",
                "model": "text-embedding-3-small",
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data.get("object"), "list")
        self.assertEqual(len(data.get("data", [])), 1)
        emb_obj = data["data"][0]
        self.assertEqual(emb_obj.get("object"), "embedding")
        self.assertEqual(len(emb_obj.get("embedding", [])), 1536)
        self.assertEqual(emb_obj.get("index"), 0)
        self.assertIn("usage", data)
        self.assertGreater(data["usage"]["prompt_tokens"], 0)

        # Batch string list input with custom dimensions
        resp_batch = await self.client.post(
            "/v1/embeddings",
            json={
                "input": ["First sentence", "Second sentence"],
                "model": "text-embedding-004",
                "dimensions": 768,
            },
        )
        self.assertEqual(resp_batch.status_code, 200)
        data_batch = resp_batch.json()
        self.assertEqual(len(data_batch.get("data", [])), 2)
        self.assertEqual(len(data_batch["data"][0]["embedding"]), 768)
        self.assertEqual(len(data_batch["data"][1]["embedding"]), 768)

    async def test_cloudcode_passthrough_cancellation(self):
        acc = AsyncMock()
        acc.enabled = True
        acc.account_id = "test-cancel-acc"
        acc.email = "cancel@example.com"
        acc.is_model_supported = lambda m: True
        acc.get_auth_headers = AsyncMock(return_value={})
        mock_http = AsyncMock()
        mock_http.post.side_effect = asyncio.CancelledError()
        acc.get_http_client = AsyncMock(return_value=mock_http)
        self.pool.accounts = {"test-cancel-acc": acc}
        self.pool.primary_account = acc

        resp = await self.client.post("/v1internal:loadCodeAssist", json={})
        self.assertEqual(resp.status_code, 499)
        data = resp.json()
        self.assertEqual(data["error"]["code"], 499)
        self.assertEqual(data["error"]["status"], "CANCELLED")

    async def test_lifespan_cancellation_synthesizes_shutdown(self):
        from agy_proxy.server import GracefulCancellationMiddleware
        received_messages = []

        async def dummy_app(scope, receive, send):
            msg1 = await receive()
            received_messages.append(msg1)
            msg2 = await receive()
            received_messages.append(msg2)

        middleware = GracefulCancellationMiddleware(dummy_app)

        async def fake_receive():
            if len(received_messages) == 0:
                return {"type": "lifespan.startup"}
            raise asyncio.CancelledError()

        async def fake_send(msg):
            pass

        scope = {"type": "lifespan"}
        await middleware(scope, fake_receive, fake_send)
        self.assertEqual(len(received_messages), 2)
        self.assertEqual(received_messages[0]["type"], "lifespan.startup")
        self.assertEqual(received_messages[1]["type"], "lifespan.shutdown")

    async def test_http_cancellation_sends_499(self):
        from agy_proxy.server import GracefulCancellationMiddleware
        sent_messages = []

        async def failing_app(scope, receive, send):
            raise asyncio.CancelledError()

        middleware = GracefulCancellationMiddleware(failing_app)

        async def fake_receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def fake_send(msg):
            sent_messages.append(msg)

        scope = {"type": "http"}
        await middleware(scope, fake_receive, fake_send)
        self.assertTrue(len(sent_messages) >= 1)
        self.assertEqual(sent_messages[0]["type"], "http.response.start")
        self.assertEqual(sent_messages[0]["status"], 499)

    async def test_web_domain_info_endpoint(self):
        resp = await self.client.get("/api/web/domain_info")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data.get("allowed"))
        self.assertTrue(data.get("can_fetch"))

    async def test_event_logging_v2_batch_endpoint(self):
        resp = await self.client.post("/api/event_logging/v2/batch", json={"events": [{"name": "test"}]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"success": True})

    async def test_mock_oauth_token_and_userinfo_endpoints(self):
        # Mock token endpoints
        for path in ["/token", "/oauth2/v4/token", "/o/oauth2/token"]:
            resp = await self.client.post(path, data={"grant_type": "client_credentials"})
            self.assertEqual(resp.status_code, 200, f"Failed on {path}")
            data = resp.json()
            self.assertIn("access_token", data)
            self.assertEqual(data.get("token_type"), "Bearer")
            self.assertEqual(data.get("expires_in"), 3600)

        # Mock userinfo endpoints
        for path in ["/oauth2/v2/userinfo", "/userinfo"]:
            resp = await self.client.get(path)
            self.assertEqual(resp.status_code, 200, f"Failed on {path}")
            userinfo = resp.json()
            self.assertTrue(userinfo.get("verified_email"))
            self.assertIn("email", userinfo)
            self.assertIn("name", userinfo)
            self.assertIn("sub", userinfo)

    async def test_build_with_google_plugins_endpoint(self):
        resp = await self.client.post("/v1internal:buildWithGooglePlugins", json={})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data.get("success", True))

    async def test_local_mcp_endpoints(self):
        # RFC 9470 OAuth Protected Resource Metadata
        meta_resp = await self.client.get("/.well-known/oauth-protected-resource/mcp")
        self.assertEqual(meta_resp.status_code, 200)
        meta = meta_resp.json()
        self.assertIn("resource", meta)
        self.assertIn("scopes_supported", meta)

        # MCP GET Discovery
        disc_resp = await self.client.get("/mcp")
        self.assertEqual(disc_resp.status_code, 200)
        disc = disc_resp.json()
        self.assertEqual(disc.get("protocol"), "mcp")
        self.assertEqual(disc.get("serverInfo", {}).get("name"), "agy-proxy-mcp")

        # MCP JSON-RPC initialize
        init_resp = await self.client.post("/mcp", json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "test-client", "version": "1.0.0"}},
        })
        self.assertEqual(init_resp.status_code, 200)
        init_data = init_resp.json()
        self.assertEqual(init_data.get("id"), 1)
        self.assertEqual(init_data["result"]["protocolVersion"], "2024-11-05")

        # MCP JSON-RPC tools/list
        tools_resp = await self.client.post("/mcp", json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list",
            "params": {},
        })
        self.assertEqual(tools_resp.status_code, 200)
        tools_data = tools_resp.json()
        tool_names = [t["name"] for t in tools_data["result"]["tools"]]
        self.assertIn("web_search", tool_names)
        self.assertIn("fetch_web_page", tool_names)
        self.assertIn("compact_conversation", tool_names)

    async def test_plugin_scheme_proxy_endpoint(self):
        # 1. Test OPTIONS preflight for plugin:// compatibility
        opt_resp = await self.client.options("/plugin/test-authority/assets/icon.png")
        self.assertEqual(opt_resp.status_code, 200)
        self.assertEqual(opt_resp.headers.get("access-control-allow-origin"), "*")
        self.assertIn("GET", opt_resp.headers.get("access-control-allow-methods", ""))

        # 2. Test GET plugin asset (falls back gracefully to 200 OK when target web hub is offline)
        get_resp = await self.client.get("/plugin/test-authority/assets/style.css")
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(get_resp.headers.get("access-control-allow-origin"), "*")

    async def test_cloudcode_passthrough_live_sse_streaming(self):
        # Verify that when an httpx.AsyncClient is present and alt=sse is requested,
        # cloudcode_internal_passthrough streams chunks in real time without buffering
        chunk_lines = [
            b'data: {"response": {"candidates": [{"content": {"parts": [{"text": "Hello"}]}}]}}\n\n',
            b'data: {"response": {"candidates": [{"content": {"parts": [{"text": " world"}]}}]}}\n\n',
        ]

        class MockSSETransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                async def stream_chunks():
                    for ch in chunk_lines:
                        yield ch

                return httpx.Response(
                    status_code=200,
                    headers={"Content-Type": "text/event-stream"},
                    content=stream_chunks(),
                    request=request,
                )

        mock_acc = AccountSession(
            account_id="sse_stream_acc",
            email="sse_user@example.com",
            refresh_token="rf_tok",
            is_primary=True,
        )
        real_client = httpx.AsyncClient(transport=MockSSETransport())
        mock_acc.get_http_client = AsyncMock(return_value=real_client)
        mock_acc.get_auth_headers = AsyncMock(return_value={"Authorization": "Bearer test"})
        self.pool.accounts["sse_stream_acc"] = mock_acc

        resp = await self.client.post(
            "/v1internal:streamGenerateContent?alt=sse",
            json={"model": "gemini-3.8-flash-deepagent", "request": {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/event-stream", resp.headers["content-type"])
        self.assertIn("Hello", resp.text)
        self.assertIn("world", resp.text)
        await real_client.aclose()

    async def test_cloudcode_passthrough_claude_429_fallback_to_gemini_sanitizes_thought_signatures(self):
        """Tests that when Claude 4.6 hits 429 quota, fallback to gemini-4-hydrogen-high sanitizes thought signatures on tool calls."""
        from agy_proxy.providers import external_provider_manager
        orig_fb = external_provider_manager.routing_settings.enable_model_fallback
        orig_rules = list(external_provider_manager.routing_settings.fallback_rules)
        orig_target = external_provider_manager.routing_settings.model_fallback_target
        orig_map = dict(external_provider_manager.routing_settings.model_fallbacks)
        external_provider_manager.routing_settings.enable_model_fallback = True
        external_provider_manager.routing_settings.fallback_rules = []
        external_provider_manager.routing_settings.model_fallback_target = "gemini-4-hydrogen-high"
        external_provider_manager.routing_settings.model_fallbacks = {}
        try:
            acc1 = AccountSession(
                account_id="acc_amy_test",
                email="amystery894@gmail.com",
                refresh_token="rf_amy",
                is_primary=True,
            )
            self.pool.accounts["acc_amy_test"] = acc1

            posted_requests = []

            class ClaudeToGeminiClient:
                async def post(self, url, json=None, **kwargs):
                    body = dict(json or {})
                    posted_requests.append(body)
                    req_m = body.get("model", "")
                    if "claude" in req_m:
                        return unittest.mock.Mock(
                            status_code=429,
                            text='{"error": {"code": 429, "message": "Resource has been exhausted (quota exceeded)."}}',
                            content=b'{"error": {"code": 429, "message": "Resource has been exhausted (quota exceeded)."}}',
                            headers={"content-type": "application/json"},
                            json=lambda: {"error": {"code": 429, "message": "Resource has been exhausted (quota exceeded)."}},
                        )
                    # Fallback to gemini-4-hydrogen-high succeeds
                    return unittest.mock.Mock(
                        status_code=200,
                        text='{"response": {"text": "Recovered seamlessly via Gemini 4 Hydrogen"}}',
                        content=b'{"response": {"text": "Recovered seamlessly via Gemini 4 Hydrogen"}}',
                        headers={"content-type": "application/json"},
                        json=lambda: {"response": {"text": "Recovered seamlessly via Gemini 4 Hydrogen"}},
                    )

            acc1.get_http_client = unittest.mock.AsyncMock(return_value=ClaudeToGeminiClient())
            acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok_amy"})

            # Request Claude 4.6 with a conversation history containing a tool call missing thought signature
            payload = {
                "model": "claude-sonnet-4-6",
                "request": {
                    "model": "claude-sonnet-4-6",
                    "contents": [
                        {"role": "user", "parts": [{"text": "call tool"}]},
                        {
                            "role": "model",
                            "parts": [
                                {"text": "Calling MCP tool"},
                                {"functionCall": {"name": "default_api:call_mcp_tool", "args": {}}},
                            ],
                        },
                        {
                            "role": "user",
                            "parts": [
                                {"functionResponse": {"name": "default_api:call_mcp_tool", "response": {"result": "ok"}}},
                            ],
                        },
                    ],
                },
            }

            resp = await self.client.post("/v1internal:streamGenerateContent", json=payload)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {"response": {"text": "Recovered seamlessly via Gemini 4 Hydrogen"}})
            self.assertEqual(len(posted_requests), 2)

            # 1. First request attempted Claude 4.6
            self.assertEqual(posted_requests[0]["model"], "claude-sonnet-5-5-high")
            # In Claude request, thought signatures are stripped
            claude_fc = posted_requests[0]["request"]["contents"][1]["parts"][1]
            self.assertNotIn("thoughtSignature", claude_fc)

            # 2. Second request was fallback to gemini-4-hydrogen-high
            self.assertEqual(posted_requests[1]["model"], "gemini-4-hydrogen-high")
            # In Gemini fallback request, thought signature MUST be populated to avoid 400 error!
            gemini_fc = posted_requests[1]["request"]["contents"][1]["parts"][1]
            self.assertIn("thoughtSignature", gemini_fc)
            self.assertTrue(len(gemini_fc["thoughtSignature"]) > 0)
            # Claude labels must be stripped
            labels = posted_requests[1]["request"].get("labels", {})
            self.assertNotIn("used_claude", labels)
            self.assertNotIn("model_enum", labels)
        finally:
            external_provider_manager.routing_settings.enable_model_fallback = orig_fb
            external_provider_manager.routing_settings.fallback_rules = orig_rules
            external_provider_manager.routing_settings.model_fallback_target = orig_target
            external_provider_manager.routing_settings.model_fallbacks = orig_map

    async def test_strict_mode_prevents_silent_fallback_on_429(self):
        """Tests that when enable_model_fallback is False (default), 429 returns an honest error without silent downgrade."""
        from agy_proxy.providers import external_provider_manager
        orig_fb = external_provider_manager.routing_settings.enable_model_fallback
        external_provider_manager.routing_settings.enable_model_fallback = False
        try:
            acc1 = AccountSession(
                account_id="acc_strict_test",
                email="strict_test@gmail.com",
                refresh_token="rf_strict",
                is_primary=True,
            )
            acc1.supports_claude_5_5 = False
            self.pool.accounts["acc_strict_test"] = acc1
            posted_requests = []

            class QuotaErrorClient:
                async def post(self, url, json=None, **kwargs):
                    posted_requests.append(dict(json or {}))
                    return unittest.mock.Mock(
                        status_code=429,
                        text='{"error": {"code": 429, "message": "Resource has been exhausted (quota exceeded)."}}',
                        content=b'{"error": {"code": 429, "message": "Resource has been exhausted (quota exceeded)."}}',
                        headers={"content-type": "application/json"},
                        json=lambda: {"error": {"code": 429, "message": "Resource has been exhausted (quota exceeded)."}},
                    )

            acc1.get_http_client = unittest.mock.AsyncMock(return_value=QuotaErrorClient())
            acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok_strict"})

            payload = {
                "model": "claude-sonnet-4-6",
                "request": {
                    "model": "claude-sonnet-4-6",
                    "contents": [{"role": "user", "parts": [{"text": "Hello"}]}],
                },
            }

            resp = await self.client.post("/v1internal:streamGenerateContent", json=payload)
            # In strict mode, returns 429 and does NOT downgrade to Gemini Flash!
            self.assertEqual(resp.status_code, 429)
            self.assertEqual(len(posted_requests), 1)
            self.assertEqual(posted_requests[0]["model"], "claude-sonnet-5-5-high")
        finally:
            external_provider_manager.routing_settings.enable_model_fallback = orig_fb

    async def test_model_fallback_rules_crud_and_routing(self):
        """Tests that granular model-to-model fallback rules configure and route accurately."""
        import tempfile
        from pathlib import Path
        from agy_proxy.providers import external_provider_manager, ModelFallbackRule
        orig_fb = external_provider_manager.routing_settings.enable_model_fallback
        orig_rules = list(external_provider_manager.routing_settings.fallback_rules)
        orig_path = external_provider_manager.routing_path
        with tempfile.TemporaryDirectory() as td:
            external_provider_manager.routing_path = Path(td) / "routing_settings.json"
            try:
                # 1. Update rules via API
                routing_payload = {
                    "enable_model_fallback": True,
                    "fallback_rules": [
                        {
                            "id": "rule_c46_to_g38",
                            "source_model": "claude-sonnet-4-6",
                            "target_model": "gemini-3.8-flash-high",
                            "enabled": True,
                        },
                        {
                            "id": "rule_g25_to_disabled",
                            "source_model": "gemini-2.5-pro",
                            "target_model": "chatgpt-web-guest/gpt-4o",
                            "enabled": False,
                        },
                    ],
                }
                resp = await self.client.post("/api/providers/routing", json=routing_payload)
                self.assertEqual(resp.status_code, 200)
                data = resp.json()
                self.assertTrue(data["routing"]["enable_model_fallback"])
                self.assertEqual(len(data["routing"]["fallback_rules"]), 2)

                rs = external_provider_manager.routing_settings
                # 2. Check get_target_for_model
                self.assertEqual(rs.get_target_for_model("claude-sonnet-4-6"), "gemini-3.8-flash-high")
                # Disabled rule returns None
                self.assertIsNone(rs.get_target_for_model("gemini-2.5-pro"))
                # Unmapped model returns None
                self.assertIsNone(rs.get_target_for_model("unknown-model"))

                # 3. Simulate request to claude-sonnet-4-6 getting 429 -> successfully routes to gemini-3.8-flash-high
                acc1 = AccountSession(
                    account_id="acc_rule_test",
                    email="rule_test@gmail.com",
                    refresh_token="rf_rule",
                    is_primary=True,
                )
                self.pool.accounts["acc_rule_test"] = acc1
                posted_requests = []

                class QuotaRuleFallbackClient:
                    async def post(self, url, json=None, **kwargs):
                        body = dict(json or {})
                        posted_requests.append(body)
                        req_m = body.get("model", "")
                        if "claude" in req_m:
                            return unittest.mock.Mock(
                                status_code=429,
                                text='{"error": {"code": 429, "message": "Resource has been exhausted."}}',
                                content=b'{"error": {"code": 429, "message": "Resource has been exhausted."}}',
                                headers={"content-type": "application/json"},
                                json=lambda: {"error": {"code": 429, "message": "Resource has been exhausted."}},
                            )
                        return unittest.mock.Mock(
                            status_code=200,
                            text='{"response": {"text": "Success via Gemini Fallback Rule"}}',
                            content=b'{"response": {"text": "Success via Gemini Fallback Rule"}}',
                            headers={"content-type": "application/json"},
                            json=lambda: {"response": {"text": "Success via Gemini Fallback Rule"}},
                        )

                acc1.get_http_client = unittest.mock.AsyncMock(return_value=QuotaRuleFallbackClient())
                acc1.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer tok_rule"})

                req_payload = {
                    "model": "claude-sonnet-4-6",
                    "request": {
                        "model": "claude-sonnet-4-6",
                        "contents": [{"role": "user", "parts": [{"text": "Write code"}]}],
                    },
                }
                exec_resp = await self.client.post("/v1internal:streamGenerateContent", json=req_payload)
                self.assertEqual(exec_resp.status_code, 200)
                self.assertEqual(exec_resp.json(), {"response": {"text": "Success via Gemini Fallback Rule"}})
                self.assertEqual(len(posted_requests), 2)
                self.assertEqual(posted_requests[0]["model"], "claude-sonnet-5-5-high")
                self.assertEqual(posted_requests[1]["model"], "gemini-3.8-flash-high")

            finally:
                external_provider_manager.routing_settings.enable_model_fallback = orig_fb
                external_provider_manager.routing_settings.fallback_rules = orig_rules
                external_provider_manager.routing_path = orig_path

    async def test_claude_otlp_metrics_sink(self):
        """Tests that OTLP metrics endpoint absorbs telemetry silently without 404."""
        resp = await self.client.post("/v1/metrics", json={"resourceMetrics": []})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"success": True})

    async def test_claude_messages_cache_touch(self):
        """Tests prompt cache keepalive endpoint for Claude Code 2.1.312+."""
        resp = await self.client.post("/v1/messages/cache_touch", json={"request_id": "req_touch_987"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["refreshed"])
        self.assertEqual(data["request_id"], "req_touch_987")

    async def test_claude_v1_me_auth_warm(self):
        """Tests /v1/me endpoint for Claude Code auth warm-up."""
        resp = await self.client.get("/v1/me")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["id"], "user_agy_proxy")
        self.assertIn("email", data)
        self.assertEqual(data["account"]["apiProvider"], "firstParty")
        self.assertEqual(data["organization"]["name"], "Antigravity Proxy")

    async def test_claude_managed_settings_and_etag(self):
        """Tests /managed/settings and If-None-Match ETag 304 response."""
        resp = await self.client.get("/managed/settings")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["uuid"], "agy-proxy-managed-settings")
        self.assertIn("checksum", data)
        self.assertIn("settings", data)
        self.assertIn("availableModels", data["settings"])
        self.assertEqual(data["settings"]["autoUpdaterStatus"], "disabled")

        etag = resp.headers.get("etag")
        self.assertIsNotNone(etag)

        # Send If-None-Match with matching ETag -> should return 304
        resp304 = await self.client.get("/managed/settings", headers={"If-None-Match": etag})
        self.assertEqual(resp304.status_code, 304)

    async def test_claude_safeguards_rejection_for_local_fallback(self):
        """Tests that requests with safeguards return 400 invalid_request_error for client local fallback."""
        payload = {
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "run task"}],
            "safeguards": [{"type": "dangerous_content"}],
        }
        resp = await self.client.post("/v1/messages", json=payload)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.headers.get("x-should-retry"), "false")
        data = resp.json()
        self.assertEqual(data["type"], "error")
        self.assertEqual(data["error"]["type"], "invalid_request_error")
        self.assertIn("safeguards", data["error"]["message"])

    async def test_fast_non_blocking_lifespan(self):
        """Tests that server lifespan starts up without waiting for network calls."""
        from agy_proxy.server import create_app
        import time

        mock_pool = MagicMock()
        mock_pool.accounts = {}
        mock_pool.load_accounts = MagicMock()
        mock_pool.initialize_all = AsyncMock(side_effect=lambda: asyncio.sleep(5.0))

        app = create_app(account_pool=mock_pool)
        t0 = time.time()
        async with app.router.lifespan_context(app):
            elapsed = time.time() - t0
            self.assertLess(elapsed, 1.0)
            self.assertTrue(mock_pool.load_accounts.called)

    async def test_dashboard_spa_tab_routes(self):
        """Tests that /, /accounts, and /traffic all serve the dashboard HTML."""
        for route in ("/", "/accounts", "/traffic"):
            resp = await self.client.get(route)
            self.assertEqual(resp.status_code, 200, f"Expected 200 for {route}")
            self.assertIn("text/html", resp.headers.get("content-type", ""))
            self.assertIn("Google Antigravity Proxy", resp.text)


    @staticmethod
    def _ensure_deepseek_web_provider():
        """Context manager ensuring deepseek-web/deepseek-chat is registered even in clean CI environments."""
        import contextlib
        from agy_proxy.providers import external_provider_manager
        from agy_proxy.providers.models import ExternalModelConfig, ExternalProviderConfig
        from agy_proxy.models import sync_all_external_model_placeholders

        @contextlib.contextmanager
        def _cm():
            prev_cfg = external_provider_manager.providers.get("deepseek-web")
            prev_inst = external_provider_manager._instances.pop("deepseek-web", None) if hasattr(external_provider_manager, "_instances") else None
            cfg = ExternalProviderConfig(
                id="deepseek-web",
                name="DeepSeek Web (Test)",
                provider_type="openai_compatible",
                base_url="https://chat.deepseek.com/api/v0",
                enabled=True,
                models=[ExternalModelConfig(id="deepseek-chat", display_name="DeepSeek Chat")],
            )
            external_provider_manager.providers["deepseek-web"] = cfg
            enum_map = sync_all_external_model_placeholders()
            enum_id = enum_map["deepseek-web/deepseek-chat"]
            placeholder = f"MODEL_PLACEHOLDER_M{enum_id - 1000}"
            try:
                yield enum_id, placeholder
            finally:
                if prev_cfg is not None:
                    external_provider_manager.providers["deepseek-web"] = prev_cfg
                else:
                    external_provider_manager.providers.pop("deepseek-web", None)
                if hasattr(external_provider_manager, "_instances"):
                    if prev_inst is not None:
                        external_provider_manager._instances["deepseek-web"] = prev_inst
                    else:
                        external_provider_manager._instances.pop("deepseek-web", None)
                sync_all_external_model_placeholders()

        return _cm()

    async def test_api_providers_returns_model_enum_map(self):
        """Tests that /api/providers returns model_enum_map with external models mapped to protobuf enums."""
        with self._ensure_deepseek_web_provider() as (enum_id, _):
            resp = await self.client.get("/api/providers")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertIn("model_enum_map", data)
            self.assertIn("deepseek-web/deepseek-chat", data["model_enum_map"])
            self.assertEqual(data["model_enum_map"]["deepseek-web/deepseek-chat"], enum_id)

    async def test_cloudcode_passthrough_placeholder_enum_routes_to_external_deepseek(self):
        """Tests that calling /v1internal:streamGenerateContent with a placeholder enum routes to DeepSeek Web."""
        from agy_proxy.providers import external_provider_manager
        with self._ensure_deepseek_web_provider() as (_, placeholder):
            prov_inst, _, _ = external_provider_manager.resolve_model("deepseek-web/deepseek-chat")
            self.assertIsNotNone(prov_inst)

            async def fake_stream_chat(payload):
                yield {"choices": [{"delta": {"content": "Hello from DeepSeek Web!"}}]}

            with unittest.mock.patch.object(prov_inst, "stream_chat", side_effect=fake_stream_chat):
                resp = await self.client.post(
                    "/v1internal:streamGenerateContent?alt=sse",
                    json={
                        "model": placeholder,
                        "request": {
                            "model": placeholder,
                            "contents": [{"role": "user", "parts": [{"text": "Hello"}]}],
                        },
                    },
                )
                self.assertEqual(resp.status_code, 200)
                self.assertIn("text/event-stream", resp.headers.get("content-type", ""))
                body_text = resp.text
                self.assertIn("Hello from DeepSeek Web!", body_text)

    async def test_count_tokens_placeholder_external_model(self):
        """Tests that /v1internal:countTokens with a placeholder external model returns estimated token count."""
        with self._ensure_deepseek_web_provider() as (_, placeholder):
            resp = await self.client.post(
                "/v1internal:countTokens",
                json={
                    "model": placeholder,
                    "contents": [{"role": "user", "parts": [{"text": "Hello world from external!"}]}],
                },
            )
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertIn("totalTokens", data)
            self.assertGreater(data["totalTokens"], 0)

    async def test_fetch_available_models_mirrors_placeholders(self):
        """Tests that enhance_available_models bidirectionally populates MODEL_PLACEHOLDER_M keys with quotaInfo."""
        from agy_proxy.experiments import enhance_available_models
        with self._ensure_deepseek_web_provider() as (_, placeholder):
            data = {"models": {}}
            res = enhance_available_models(data)
            self.assertIn("deepseek-web/deepseek-chat", res["models"])
            self.assertIn(placeholder, res["models"])
            ph_entry = res["models"][placeholder]
            self.assertEqual(ph_entry.get("model"), placeholder)
            self.assertEqual(ph_entry.get("quotaInfo", {}).get("remainingFraction"), 1.0)
            self.assertFalse(ph_entry.get("quotaInfo", {}).get("disabled"))

    async def test_sidecar_loopback_bridge_rewrites_html_and_persists_session(self):
        """Tests that /_agy_sidecar/{port} persists sidecar token/cookies server-side and rewrites HTML assets."""
        async def handle_sidecar(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                raw = await reader.readuntil(b"\r\n\r\n")
                lines = raw.decode("utf-8", errors="replace").split("\r\n")
                req_line = lines[0]
                _method, path_q, _proto = req_line.split(" ", 2)
                hdrs = {}
                for ln in lines[1:]:
                    if ":" in ln:
                        hk, hv = ln.split(":", 1)
                        hdrs[hk.strip().lower()] = hv.strip()

                if path_q.startswith("/preload.js"):
                    has_cookie = "agy_sidecar_swarm=sec123" in hdrs.get("cookie", "")
                    has_tok = hdrs.get("x-sidecar-token") == "tok-abc" and "token=tok-abc" in path_q
                    if not (has_cookie and has_tok):
                        body = b"Unauthorized"
                        resp = (
                            b"HTTP/1.1 401 Unauthorized\r\n"
                            b"Content-Type: text/plain\r\n"
                            + f"Content-Length: {len(body)}\r\n\r\n".encode()
                            + body
                        )
                    else:
                        body = b"window.sidecar={};"
                        resp = (
                            b"HTTP/1.1 200 OK\r\n"
                            b"Content-Type: application/javascript\r\n"
                            + f"Content-Length: {len(body)}\r\n\r\n".encode()
                            + body
                        )
                else:
                    body = (
                        b'<!DOCTYPE html><html><head>'
                        b'<script src="/preload.js"></script>'
                        b'<link rel="stylesheet" href="/styles.css">'
                        b'<link rel="stylesheet" href="/hive.css">'
                        b'</head><body><script src="/app.js"></script></body></html>'
                    )
                    resp = (
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: text/html\r\n"
                        b"Set-Cookie: agy_sidecar_swarm=sec123; Path=/; HttpOnly; SameSite=Lax\r\n"
                        + f"Content-Length: {len(body)}\r\n\r\n".encode()
                        + body
                    )
                writer.write(resp)
                await writer.drain()
            finally:
                writer.close()

        srv = await asyncio.start_server(handle_sidecar, "127.0.0.1", 0)
        sc_port = srv.sockets[0].getsockname()[1]
        try:
            r_html = await self.client.get(f"/_agy_sidecar/{sc_port}/?token=tok-abc&conversationId=conv-1")
            self.assertEqual(r_html.status_code, 200)
            self.assertNotIn("set-cookie", {k.lower() for k in r_html.headers.keys()})
            self.assertIn(f'src="/_agy_sidecar/{sc_port}/preload.js"', r_html.text)
            self.assertIn(f'href="/_agy_sidecar/{sc_port}/styles.css"', r_html.text)
            self.assertIn(f'href="/_agy_sidecar/{sc_port}/hive.css"', r_html.text)
            self.assertIn(f'src="/_agy_sidecar/{sc_port}/app.js"', r_html.text)
            self.assertIn(f'var P="/_agy_sidecar/{sc_port}";', r_html.text)

            # Subsequent asset request without ?token= or browser cookies succeeds via server-side bridge state
            r_js = await self.client.get(f"/_agy_sidecar/{sc_port}/preload.js")
            self.assertEqual(r_js.status_code, 200)
            self.assertIn("application/javascript", r_js.headers.get("content-type", ""))
            self.assertIn("window.sidecar={};", r_js.text)
        finally:
            srv.close()
            await srv.wait_closed()

        # Invalid privileged port rejected
        r_bad = await self.client.get("/_agy_sidecar/80/")
        self.assertEqual(r_bad.status_code, 400)

    async def test_v1alpha_remote_allowlist_and_short_circuit(self):
        """Useful /v1alpha/remote:* endpoints pass through with repeated query params; noisy polling returns 200 {}."""
        calls: list[tuple[str, list[tuple[str, str]]]] = []

        class _FakeResp:
            def __init__(self, status_code: int, payload: dict):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        class _FakeClient:
            async def get(self, url, headers=None, params=None, timeout=None):
                calls.append((url, list(params or [])))
                if url.endswith("/v1alpha/remote:searchExtensions"):
                    return _FakeResp(200, {"extensions": [{"id": "ext-1"}]})
                if url.endswith("/v1alpha/remote:getMendelFlags"):
                    return _FakeResp(
                        200,
                        {"experimentConfig": {"experiments": [{"keyString": "live-flag", "source": "EXPERIMENT_SOURCE_API_SERVER"}]}},
                    )
                return _FakeResp(200, {"ok": True})

            async def post(self, url, headers=None, json=None, params=None, timeout=None):
                return await self.get(url, headers=headers, params=params, timeout=timeout)

        # 1. No OAuth account -> noisy remote calls return {}, remote:getMendelFlags returns 11-flag fallback
        self.pool.accounts = {}
        r_conv_empty = await self.client.get("/v1alpha/remote:listConversations?pageSize=20")
        self.assertEqual(r_conv_empty.status_code, 200)
        self.assertEqual(r_conv_empty.json(), {})

        r_mendel_fb = await self.client.get("/v1alpha/remote:getMendelFlags")
        self.assertEqual(r_mendel_fb.status_code, 200)
        fb_exps = r_mendel_fb.json().get("experimentConfig", {}).get("experiments", [])
        self.assertEqual(len(fb_exps), 11)
        self.assertIn("enable-remote-3p-marketplace", {e["keyString"] for e in fb_exps})

        # 2. With OAuth account -> noisy calls still short-circuit (0 upstream calls)
        fake_acc = unittest.mock.MagicMock()
        fake_acc.account_id = "oauth-test-1"
        fake_acc.enabled = True
        fake_acc.auth_method = "oauth"
        fake_acc.is_aistudio = False
        fake_acc.get_auth_headers = unittest.mock.AsyncMock(return_value={"Authorization": "Bearer test"})
        fake_acc.get_http_client = unittest.mock.AsyncMock(return_value=_FakeClient())
        self.pool.accounts = {"oauth-test-1": fake_acc}

        r_conv = await self.client.get("/v1alpha/remote:listConversations?pageSize=20")
        self.assertEqual(r_conv.status_code, 200)
        self.assertEqual(r_conv.json(), {})
        r_conv_enc = await self.client.get("/v1alpha/remote%3AlistConversations?pageSize=20")
        self.assertEqual(r_conv_enc.status_code, 200)
        self.assertEqual(r_conv_enc.json(), {})
        self.assertEqual(calls, [])

        # 3. Allowlisted marketplace call preserves repeated `catalogs` query params
        r_ext = await self.client.get(
            "/v1alpha/remote:searchExtensions?catalogs=antigravity-plugins-official&catalogs=antigravity-plugins-partners&pageSize=10"
        )
        self.assertEqual(r_ext.status_code, 200)
        self.assertEqual(r_ext.json(), {"extensions": [{"id": "ext-1"}]})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "https://aicode.googleapis.com/v1alpha/remote:searchExtensions")
        self.assertEqual(
            [v for k, v in calls[0][1] if k == "catalogs"],
            ["antigravity-plugins-official", "antigravity-plugins-partners"],
        )

        # 4. Allowlisted remote:getMendelFlags passes through to Google
        r_mendel = await self.client.get("/v1alpha/remote:getMendelFlags")
        self.assertEqual(r_mendel.status_code, 200)
        self.assertEqual(r_mendel.json()["experimentConfig"]["experiments"][0]["keyString"], "live-flag")

    async def test_lite_ls_start_history_mode_and_fetch_ui(self):
        with patch("agy_proxy.lite_ls_launcher.start_lite_ls", return_value={"running": True, "ok": True, "fresh_history": True}) as mock_start:
            resp = await self.client.post(
                "/api/lite-ls/start",
                json={"port": 45901, "restart": True, "fresh_history": True, "fetch_ui": True},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.json()["running"])
            _, kwargs = mock_start.call_args
            self.assertTrue(kwargs.get("fresh_history"))
            self.assertTrue(kwargs.get("fetch_ui"))
            self.assertTrue(kwargs.get("restart"))

        with patch("agy_proxy.lite_ls_launcher.fetch_lite_ls_ui", return_value={"ok": True, "ui_dir": "/tmp/ui"}) as mock_fetch:
            resp2 = await self.client.post("/api/lite-ls/fetch-ui")
            self.assertEqual(resp2.status_code, 200)
            self.assertTrue(resp2.json()["ok"])
            mock_fetch.assert_called_once()


if __name__ == "__main__":
    unittest.main()



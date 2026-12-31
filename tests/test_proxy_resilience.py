import json

import httpx
from fastapi.testclient import TestClient

from agy_proxy.auth.pool import AccountPool
from agy_proxy.server import _shallow_copy_payload, create_app


def _make_isolated_pool(accounts: dict | None = None) -> AccountPool:
    pool = AccountPool.__new__(AccountPool)
    pool.accounts = dict(accounts or {})
    pool.reload_if_modified = lambda min_interval=0.0: False
    pool._strategy = "round_robin"
    pool.primary_account = next(iter(pool.accounts.values()), None)
    return pool


def _make_fake_account(
    account_id: str,
    email: str,
    *,
    enabled: bool = True,
    auth_method: str = "oauth",
    available_models: dict | None = None,
):
    rate_limits: list[tuple[str, float]] = []
    closed_calls: list[bool] = []
    unsupported: set[str] = set()

    class _FakeAccount:
        def __init__(self):
            self.account_id = account_id
            self.email = email
            self.name = email
            self.enabled = enabled
            self.is_primary = False
            self.auth_method = auth_method
            self.is_aistudio = auth_method == "api_key"
            self.is_gcp_tos = False
            self.project_id = "aicode-consumers"
            self.cloudcode_base_url = "https://daily-cloudcode-pa.googleapis.com"
            self.available_models = available_models if available_models is not None else {}
            self.unsupported_models = unsupported
            self.rate_limits = rate_limits
            self.closed_calls = closed_calls
            self._http_client = object()
            self._http_client_loop = object()

        def is_rate_limited(self, model=None):
            return False

        def is_quota_exhausted(self, model=None):
            return False

        def is_model_supported(self, model):
            return model not in self.unsupported_models

        def mark_rate_limited(self, model="default", duration=60.0):
            self.rate_limits.append((model, duration))

        async def get_valid_token(self):
            return "fake-token"

        async def get_auth_headers(self):
            return {"Authorization": "Bearer fake-token"}

        async def get_http_client(self):
            if self._http_client is None:
                self._http_client = object()
            return self._http_client

        async def close(self, force=False):
            self.closed_calls.append(force)
            self._http_client = None

    return _FakeAccount()


def test_g4_cloudcode_excludes_api_key_and_paused_accounts():
    oauth_acc = _make_fake_account("oauth-1", "oauth@example.com", enabled=True, auth_method="oauth")
    paused_oauth = _make_fake_account("oauth-2", "paused@example.com", enabled=False, auth_method="oauth")
    api_key_acc = _make_fake_account("key-1", "key@aistudio.google", enabled=True, auth_method="api_key")
    paused_key = _make_fake_account("key-2", "pausedkey@aistudio.google", enabled=False, auth_method="api_key")

    pool = _make_isolated_pool({
        oauth_acc.account_id: oauth_acc,
        paused_oauth.account_id: paused_oauth,
        api_key_acc.account_id: api_key_acc,
        paused_key.account_id: paused_key,
    })

    candidates = pool.get_candidate_accounts("gemini-4-hydrogen-low")
    assert [a.account_id for a in candidates] == ["oauth-1"]


def test_429_quota_exhausted_applies_cooldown_even_when_env_is_zero(monkeypatch):
    monkeypatch.setenv("AGY_RATE_LIMIT_COOLDOWN", "0")
    acc1 = _make_fake_account("acc-1", "primary@example.com")
    acc2 = _make_fake_account("acc-2", "secondary@example.com")
    pool = _make_isolated_pool({"acc-1": acc1, "acc-2": acc2})
    app = create_app(account_pool=pool)

    class _FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self.headers = {"content-type": "application/json"}
            self.text = json.dumps(payload)
            self.content = self.text.encode("utf-8")

        def json(self):
            return json.loads(self.text)

    class _Client1:
        async def post(self, *args, **kwargs):
            return _FakeResp(429, {"error": {"message": "Individual quota reached. Resets in 46h45m42s."}})

    class _Client2:
        async def post(self, *args, **kwargs):
            return _FakeResp(200, {"response": {"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}})

    acc1._http_client = _Client1()
    acc2._http_client = _Client2()

    client = TestClient(app)
    resp = client.post(
        "/v1internal:generateContent",
        json={"model": "gemini-4-hydrogen-low", "request": {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}},
    )
    assert resp.status_code == 200
    assert ("gemini-4-hydrogen-low", 120.0) in acc1.rate_limits


def test_transient_writetimeout_uses_graceful_detach_not_force_close():
    acc1 = _make_fake_account("acc-1", "primary@example.com")
    pool = _make_isolated_pool({"acc-1": acc1})
    app = create_app(account_pool=pool)

    calls = {"n": 0}

    class _FakeResp:
        status_code = 200
        headers = {"content-type": "application/json"}
        text = json.dumps({"response": {"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}})
        content = text.encode("utf-8")

        def json(self):
            return json.loads(self.text)

    class _ClientFlaky:
        async def post(self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise httpx.WriteTimeout("timed out")
            return _FakeResp()

    async def _get_client():
        if acc1._http_client is None:
            acc1._http_client = _ClientFlaky()
        return acc1._http_client

    acc1._http_client = _ClientFlaky()
    acc1.get_http_client = _get_client

    client = TestClient(app)
    resp = client.post(
        "/v1internal:generateContent",
        json={"model": "gemini-4-neon-low", "request": {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}},
    )
    assert resp.status_code == 200
    assert acc1.closed_calls == [False]


def test_403_verify_cooldown_and_404_is_last_records_unsupported():
    acc1 = _make_fake_account("acc-1", "verify@example.com")
    acc2 = _make_fake_account("acc-2", "nomodel@example.com")
    pool = _make_isolated_pool({"acc-1": acc1, "acc-2": acc2})
    app = create_app(account_pool=pool)

    class _FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self.headers = {"content-type": "application/json"}
            self.text = json.dumps(payload)
            self.content = self.text.encode("utf-8")

        def json(self):
            return json.loads(self.text)

    class _Client403:
        async def post(self, *args, **kwargs):
            return _FakeResp(403, {"error": {"message": "Verify your account to continue."}})

    class _Client404:
        async def post(self, *args, **kwargs):
            return _FakeResp(404, {"error": {"message": "Requested entity was not found."}})

    acc1._http_client = _Client403()
    acc2._http_client = _Client404()

    client = TestClient(app)
    resp = client.post(
        "/v1internal:generateContent",
        json={"model": "gemini-4-neon-low", "request": {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}},
    )
    assert resp.status_code == 404
    assert ("default", 1800.0) in acc1.rate_limits
    assert ("gemini-4-neon-low", 1800.0) in acc1.rate_limits
    assert "gemini-4-neon-low" in acc2.unsupported_models


def test_new_v239_models_registered():
    from agy_proxy.models import normalize_model_name

    assert normalize_model_name("MODEL_PLACEHOLDER_M470") == "gemini-nano-banana-3"
    assert normalize_model_name("nano-banana-3") == "gemini-nano-banana-3"
    assert normalize_model_name("gemini-2.5-flash-image") == "gemini-3.1-flash-image"
    assert normalize_model_name("gemini-3-pro-image") == "gemini-nano-banana-3"


def test_detect_request_role_tag():
    from agy_proxy.server import detect_request_role_tag

    assert detect_request_role_tag({}, "gemini-3.5-flash-lite", is_title_gen=True) == "Title"
    assert detect_request_role_tag({"requestType": "checkpoint"}, "gemini-4-hydrogen-low") == "Compact"
    assert detect_request_role_tag(
        {"request": {"tools": [{"functionDeclarations": [{"name": "exit_plan_mode"}]}]}},
        "gemini-4-neon-medium",
    ) == "Orchestrator · Plan"
    assert detect_request_role_tag(
        {"request": {"tools": [{"functionDeclarations": [{"name": "enter_plan_mode"}]}]}},
        "gemini-4-hydrogen-low",
    ) == "Orchestrator · Executor"
    assert detect_request_role_tag(
        {"request": {"systemInstruction": {"parts": [{"text": "You are a <swarm_worker>."}]}}},
        "gemini-4-hydrogen-low",
    ) == "Swarm"
    assert detect_request_role_tag({"requestId": "subagent/123"}, "gemini-4-hydrogen-low") == "Subagent"
    assert detect_request_role_tag({"request": {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}}, "gemini-4-neon-medium") == ""


def test_fetch_config_and_cascade_nuxes_ttl_cache(monkeypatch):
    from agy_proxy import server as server_mod
    monkeypatch.setattr(server_mod, "_PASSTHROUGH_METADATA_CACHE", {})
    monkeypatch.setattr(server_mod, "_save_passthrough_cache", lambda **kw: None)
    acc = _make_fake_account("acc-ttl", "ttl@example.com")
    pool = _make_isolated_pool({"acc-ttl": acc})
    app = create_app(account_pool=pool)

    calls = {"fetchConfig": 0, "cascadeNuxes": 0}

    class _FakeResp:
        def __init__(self, payload):
            self.status_code = 200
            self.headers = {"content-type": "application/json"}
            self.text = json.dumps(payload)
            self.content = self.text.encode("utf-8")

        def json(self):
            return json.loads(self.text)

    class _FakeClient:
        async def get(self, url, *args, **kwargs):
            if "fetchConfig" in url:
                calls["fetchConfig"] += 1
                return _FakeResp({"experiments": []})
            calls["cascadeNuxes"] += 1
            return _FakeResp({"cascadeNuxes": []})

    acc._http_client = _FakeClient()
    client = TestClient(app)

    monkeypatch.setenv("AGY_METADATA_CACHE_TTL", "120")
    assert client.get("/v1alpha:fetchConfig").status_code == 200
    assert client.get("/v1alpha:fetchConfig").status_code == 200
    assert calls["fetchConfig"] == 1

    assert client.get("/v1internal/cascadeNuxes").status_code == 200
    assert client.get("/v1internal/cascadeNuxes").status_code == 200
    assert calls["cascadeNuxes"] == 1

    monkeypatch.setenv("AGY_METADATA_CACHE_TTL", "0")
    assert client.get("/v1alpha:fetchConfig").status_code == 200
    assert calls["fetchConfig"] == 2


def test_shallow_copy_payload_preserves_contents_reference():
    heavy_contents = [{"role": "user", "parts": [{"text": "x" * 1000}]}]
    orig = {"project": "p1", "model": "m1", "request": {"project": "p1", "contents": heavy_contents}}
    copied = _shallow_copy_payload(orig)

    copied["project"] = "p2"
    copied["request"]["project"] = "p2"
    assert orig["project"] == "p1"
    assert orig["request"]["project"] == "p1"
    assert copied["request"]["contents"] is heavy_contents


def test_dns_offline_circuit_breaker_stops_after_two_accounts():
    accounts = {}
    tried = []

    class _OfflineClient:
        def __init__(self, aid):
            self.aid = aid

        async def post(self, *args, **kwargs):
            if self.aid not in tried:
                tried.append(self.aid)
            raise httpx.ConnectError("[Errno -3] Temporary failure in name resolution")

    for i in range(5):
        aid = f"acc-{i}"
        acc = _make_fake_account(aid, f"u{i}@example.com")
        acc._http_client = _OfflineClient(aid)
        acc.get_http_client = (lambda c: (lambda: _async_val(c)))(acc._http_client)
        accounts[aid] = acc

    async def _async_val(v):
        return v

    pool = _make_isolated_pool(accounts)
    app = create_app(account_pool=pool)
    client = TestClient(app)

    resp = client.post(
        "/v1internal:generateContent",
        json={"model": "gemini-4-hydrogen-low", "request": {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}},
    )
    assert resp.status_code == 503
    assert len(tried) == 2


def test_429_triggers_force_quota_refresh(monkeypatch):
    monkeypatch.setenv("AGY_RATE_LIMIT_COOLDOWN", "0")
    acc1 = _make_fake_account("acc-1", "primary@example.com")
    acc2 = _make_fake_account("acc-2", "secondary@example.com")
    force_calls = []

    async def _fake_fetch_quota(force=False):
        force_calls.append(force)
        return {}

    acc1.fetch_quota = _fake_fetch_quota
    pool = _make_isolated_pool({"acc-1": acc1, "acc-2": acc2})
    app = create_app(account_pool=pool)

    class _FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self.headers = {"content-type": "application/json"}
            self.text = json.dumps(payload)
            self.content = self.text.encode("utf-8")

        def json(self):
            return json.loads(self.text)

    class _Client1:
        async def post(self, *args, **kwargs):
            return _FakeResp(429, {"error": {"message": "Individual quota reached. Resets in 3h9m27s."}})

    class _Client2:
        async def post(self, *args, **kwargs):
            return _FakeResp(200, {"response": {"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}})

    acc1._http_client = _Client1()
    acc2._http_client = _Client2()

    client = TestClient(app)
    resp = client.post(
        "/v1internal:generateContent",
        json={"model": "gemini-4-hydrogen-low", "request": {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}},
    )
    assert resp.status_code == 200
    assert force_calls == [True]


def test_tcp_keepalive_socket_options_and_client_creation():
    import asyncio
    import socket
    from agy_proxy.auth.base import BaseAccountSession, build_tcp_keepalive_socket_options

    opts = build_tcp_keepalive_socket_options()
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in opts
    if hasattr(socket, "TCP_KEEPIDLE"):
        assert any(opt[1] == socket.TCP_KEEPIDLE for opt in opts)
    if hasattr(socket, "TCP_USER_TIMEOUT"):
        assert any(opt[1] == socket.TCP_USER_TIMEOUT for opt in opts)

    sess = BaseAccountSession(account_id="tcp-1", email="tcp@example.com")

    async def _run():
        client = await sess.get_http_client()
        assert isinstance(client, httpx.AsyncClient)
        assert client.timeout.connect == 12.0
        assert client.timeout.read == 60.0
        await sess.close(force=True)

    asyncio.run(_run())


def test_sse_pre_first_chunk_idle_timeout_fails_over_and_detaches(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    monkeypatch.setenv("AGY_STREAM_READ_TIMEOUT", "0.05")
    acc1 = _make_fake_account("acc-hang", "hang@example.com")
    acc2 = _make_fake_account("acc-ok", "ok@example.com")

    class _HangingResp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def aiter_bytes(self):
            await asyncio.sleep(5.0)
            yield b"data: {}\n\n"

        async def aclose(self):
            pass

    class _OkResp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def aiter_bytes(self):
            yield b'data: {"response": {"candidates": [{"content": {"role": "model", "parts": [{"text": "recovered"}]}}]}}\n\n'

        async def aclose(self):
            pass

    c1 = MagicMock(spec=httpx.AsyncClient)
    c1.build_request = MagicMock(return_value=MagicMock())
    c1.send = AsyncMock(return_value=_HangingResp())

    c2 = MagicMock(spec=httpx.AsyncClient)
    c2.build_request = MagicMock(return_value=MagicMock())
    c2.send = AsyncMock(return_value=_OkResp())

    acc1._http_client = c1
    acc2._http_client = c2

    async def _get_c2():
        if acc2._http_client is None:
            acc2._http_client = c2
        return acc2._http_client

    acc2.get_http_client = _get_c2

    pool = _make_isolated_pool({"acc-hang": acc1, "acc-ok": acc2})
    app = create_app(account_pool=pool)
    client = TestClient(app)

    resp = client.post(
        "/v1internal:streamGenerateContent?alt=sse",
        json={"model": "gemini-4-hydrogen-low", "request": {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}},
    )
    assert resp.status_code == 200
    assert "recovered" in resp.text
    assert acc1.closed_calls == [False]
    assert acc2.closed_calls == [False]


def test_sse_mid_stream_drop_aborts_without_bogus_event_error(monkeypatch):
    import asyncio
    import pytest
    from agy_proxy.server import _make_sse_passthrough_response

    acc1 = _make_fake_account("acc-drop-1", "drop1@example.com")
    acc2 = _make_fake_account("acc-drop-2", "drop2@example.com")
    acc1._http_client = object()
    acc2._http_client = object()
    pool = _make_isolated_pool({"acc-drop-1": acc1, "acc-drop-2": acc2})

    class _DroppingResp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def aiter_bytes(self):
            yield b'data: {"response": {"candidates": [{"content": {"role": "model", "parts": [{"text": "part1"}]}}]}}\n\n'
            await asyncio.sleep(5.0)
            yield b'data: {"never": true}\n\n'

        async def aclose(self):
            pass

    async def _run():
        resp = await _make_sse_passthrough_response(
            resp=_DroppingResp(),
            acc=acc1,
            acc_label="drop1@example.com",
            route_desc="/v1internal:streamGenerateContent",
            stream_read_timeout=0.05,
            pool_obj=pool,
        )
        chunks = []
        with pytest.raises((asyncio.TimeoutError, TimeoutError)):
            async for ch in resp.body_iterator:
                chunks.append(ch)
        joined = b"".join(c if isinstance(c, bytes) else c.encode("utf-8") for c in chunks)
        assert b"part1" in joined
        assert b"event: error" not in joined
        assert acc1.closed_calls == [False]
        assert acc2.closed_calls == [False]

    asyncio.run(_run())


def test_sse_all_accounts_timeout_returns_503_with_retry_after(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    monkeypatch.setenv("AGY_STREAM_READ_TIMEOUT", "0.05")
    acc1 = _make_fake_account("acc-t1", "t1@example.com")

    class _HangingResp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def aiter_bytes(self):
            await asyncio.sleep(5.0)
            yield b"data: {}\n\n"

        async def aclose(self):
            pass

    c1 = MagicMock(spec=httpx.AsyncClient)
    c1.build_request = MagicMock(return_value=MagicMock())
    c1.send = AsyncMock(return_value=_HangingResp())
    acc1._http_client = c1

    pool = _make_isolated_pool({"acc-t1": acc1})
    app = create_app(account_pool=pool)
    client = TestClient(app)

    resp = client.post(
        "/v1internal:streamGenerateContent?alt=sse",
        json={"model": "gemini-4-hydrogen-low", "request": {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}},
    )
    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "2"


def test_sse_mid_stream_read_error_marks_abort_and_suppressed_by_uvicorn_filter():
    import asyncio
    import logging
    import pytest
    from agy_proxy.server import ExpectedStreamAbortLogFilter, _make_sse_passthrough_response

    acc = _make_fake_account("acc-re-1", "re1@example.com")
    pool = _make_isolated_pool({"acc-re-1": acc})

    class _ReadErrorResp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def aiter_bytes(self):
            yield b'data: {"response": {"candidates": [{"content": {"role": "model", "parts": [{"text": "part1"}]}}]}}\n\n'
            raise httpx.ReadError("")

        async def aclose(self):
            pass

    class _BugResp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def aiter_bytes(self):
            yield b'data: {"response": {"candidates": [{"content": {"role": "model", "parts": [{"text": "part1"}]}}]}}\n\n'
            raise RuntimeError("bug")

        async def aclose(self):
            pass

    def _make_exc_record(exc):
        return logging.LogRecord(
            name="uvicorn.error",
            level=logging.ERROR,
            pathname="httptools_impl.py",
            lineno=422,
            msg="Exception in ASGI application\n",
            args=(),
            exc_info=(type(exc), exc, None),
        )

    async def _run():
        resp = await _make_sse_passthrough_response(
            resp=_ReadErrorResp(),
            acc=acc,
            acc_label="re1@example.com",
            route_desc="/v1internal:streamGenerateContent",
            stream_read_timeout=5.0,
            pool_obj=pool,
        )
        with pytest.raises(httpx.ReadError) as exc_info:
            async for _ in resp.body_iterator:
                pass
        err = exc_info.value
        assert getattr(err, "_agy_stream_aborted", False) is True

        log_filter = ExpectedStreamAbortLogFilter()
        # Direct tagged exception
        assert log_filter.filter(_make_exc_record(err)) is False
        # Wrapped via __cause__
        wrapper = RuntimeError("wrapped")
        wrapper.__cause__ = err
        assert log_filter.filter(_make_exc_record(wrapper)) is False
        # Wrapped in BaseExceptionGroup (Python 3.11+)
        import sys as _sys
        if _sys.version_info >= (3, 11):
            eg = ExceptionGroup("eg", [err])
            assert log_filter.filter(_make_exc_record(eg)) is False

        # Unmarked ReadError must NOT be suppressed
        unmarked = httpx.ReadError("")
        assert log_filter.filter(_make_exc_record(unmarked)) is True

        # Genuine programming bug raised in sse_passthrough_stream must NOT be marked or suppressed
        bug_resp = await _make_sse_passthrough_response(
            resp=_BugResp(),
            acc=acc,
            acc_label="re1@example.com",
            route_desc="/v1internal:streamGenerateContent",
            stream_read_timeout=5.0,
            pool_obj=pool,
        )
        with pytest.raises(RuntimeError) as bug_info:
            async for _ in bug_resp.body_iterator:
                pass
        bug_err = bug_info.value
        assert getattr(bug_err, "_agy_stream_aborted", False) is False
        assert log_filter.filter(_make_exc_record(bug_err)) is True

    asyncio.run(_run())


def test_graceful_close_waits_for_active_connections_before_aclose(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from agy_proxy.auth import base as auth_base

    monkeypatch.setattr(auth_base, "_GRACEFUL_CLOSE_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(auth_base, "_GRACEFUL_CLOSE_MAX_WAIT", 1.0)

    state = {"idle": False}

    class _FakeConn:
        def is_idle(self):
            return state["idle"]

        def is_closed(self):
            return False

    class _FakePool:
        _connections = [_FakeConn()]
        _requests = []

    class _FakeTransport:
        _pool = _FakePool()

    class _FakeClient:
        is_closed = False
        _transport = _FakeTransport()

        def __init__(self):
            self.aclose = AsyncMock()

    async def _run():
        sess = auth_base.BaseAccountSession(account_id="drain-1", email="drain@example.com")
        fake_client = _FakeClient()
        sess._http_client = fake_client

        await sess.close(force=False)
        assert sess._http_client is None
        await asyncio.sleep(0.03)
        fake_client.aclose.assert_not_awaited()

        state["idle"] = True
        await asyncio.sleep(0.04)
        fake_client.aclose.assert_awaited_once()

    asyncio.run(_run())

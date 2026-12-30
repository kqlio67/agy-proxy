import pytest
from pathlib import Path
from unittest.mock import MagicMock
from agy_proxy.providers.models import ExternalProviderConfig
from agy_proxy.providers.deepseek_web import (
    DeepSeekWebProvider,
    _DSMLStreamParser,
    _build_tool_schema_map,
    _parse_tool_calls_from_block,
    extract_deepseek_token_from_har,
)


def test_extract_deepseek_token_from_har(tmp_path):
    import json
    mock_har = {
        "log": {
            "entries": [
                {
                    "request": {"headers": []},
                    "response": {
                        "content": {
                            "text": json.dumps({
                                "data": {
                                    "biz_data": {
                                        "user": {
                                            "token": "BDW/mock_deepseek_token_12345",
                                            "email": "user@example.com",
                                            "id": "user-uuid-123",
                                        }
                                    }
                                }
                            })
                        }
                    },
                }
            ]
        }
    }
    har_file = tmp_path / "chat.deepseek.com.har"
    har_file.write_text(json.dumps(mock_har), encoding="utf-8")

    token, email, uid = extract_deepseek_token_from_har(str(har_file))
    assert token == "BDW/mock_deepseek_token_12345"
    assert email == "user@example.com"
    assert uid == "user-uuid-123"


def test_extract_deepseek_token_from_raw():
    token, email, uid = extract_deepseek_token_from_har("Bearer test_token_12345678901234567890")
    assert token == "test_token_12345678901234567890"


def test_deepseek_web_provider_init():
    cfg = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web Session",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="mock_deepseek_token",
        enabled=True,
    )
    prov = DeepSeekWebProvider(cfg)
    assert prov.id == "deepseek-web"
    assert prov.enabled is True
    assert prov.base_url == "https://chat.deepseek.com/api/v0"

    headers = prov.get_auth_headers()
    assert headers["x-client-platform"] == "web"
    assert headers["Authorization"] == "Bearer mock_deepseek_token"


@pytest.mark.anyio
async def test_deepseek_web_models():
    cfg = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web Session",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="",
        enabled=True,
    )
    prov = DeepSeekWebProvider(cfg)
    models = await prov.discover_models()
    model_ids = [m.id for m in models]
    assert "deepseek-flash" in model_ids
    assert "deepseek-v4-pro" in model_ids
    reasoner = next(m for m in models if m.id == "deepseek-v4-pro")
    assert reasoner.supports_thinking is True
    assert reasoner.supports_tools is True
    assert reasoner.supports_vision is True
    chat_m = next(m for m in models if m.id == "deepseek-flash")
    assert chat_m.supports_tools is True
    await prov.close()


def test_parse_dsml_tool_calls_double_bar_and_types():
    import json

    tools = [{
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Execute command",
            "parameters": {
                "type": "object",
                "properties": {
                    "CommandLine": {"type": "string"},
                    "WaitMsBeforeAsync": {"type": "integer"},
                    "IsDaemon": {"type": "boolean"},
                },
            },
        },
    }]
    schema_map = _build_tool_schema_map(tools)

    dsml = """<｜｜DSML｜｜ calls>
<｜｜DSML｜｜ invoke name="run_command">
<｜｜DSML｜｜ parameter name="CommandLine" string="true">ls -la</｜｜DSML｜｜ parameter>
<｜｜DSML｜｜ parameter name="WaitMsBeforeAsync" string="false">5000</｜｜DSML｜｜ parameter>
<｜｜DSML｜｜ parameter name="IsDaemon" string="true">false</｜｜DSML｜｜ parameter>
</｜｜DSML｜｜ invoke>
</｜｜DSML｜｜ calls>"""

    calls = _parse_tool_calls_from_block(dsml, schema_map)
    assert len(calls) == 1
    assert calls[0]["name"] == "run_command"
    args = json.loads(calls[0]["arguments"])
    assert args == {"CommandLine": "ls -la", "WaitMsBeforeAsync": 5000, "IsDaemon": False}


def test_dsml_stream_parser_splits():
    import json

    parser = _DSMLStreamParser("req-1", "deepseek-chat", {})
    deltas = [
        "Sure, running ",
        "ls now.\n<",
        "｜DSML｜",
        "calls>\n<｜DSML｜invoke name=\"run_command\">",
        "<｜DSML｜parameter name=\"CommandLine\" string=\"true\">ls</｜DSML｜parameter>",
        "</｜DSML｜invoke>\n</｜DSML｜calls>",
    ]
    out_chunks = []
    for d in deltas:
        out_chunks.extend(parser.feed(d))
    out_chunks.extend(parser.flush())

    text_out = "".join(c["choices"][0]["delta"].get("content", "") for c in out_chunks)
    assert text_out == "Sure, running ls now.\n"
    assert "<" not in text_out

    tc_chunks = [c["choices"][0]["delta"]["tool_calls"][0] for c in out_chunks if "tool_calls" in c["choices"][0]["delta"]]
    assert len(tc_chunks) == 1
    assert tc_chunks[0]["function"]["name"] == "run_command"
    assert json.loads(tc_chunks[0]["function"]["arguments"]) == {"CommandLine": "ls"}
    assert parser.emitted_tool_calls is True


def test_format_prompt_with_tools_and_history():
    cfg = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web Session",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="tok",
        enabled=True,
    )
    prov = DeepSeekWebProvider(cfg)
    tools = [{
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run shell cmd",
            "parameters": {"type": "object", "properties": {"CommandLine": {"type": "string"}}},
        },
    }]
    messages = [
        {"role": "user", "content": "list files"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "run_command", "arguments": '{"CommandLine": "ls"}'}}],
        },
        {"role": "tool", "name": "run_command", "tool_call_id": "c1", "content": "file1.py\nfile2.py"},
    ]
    prompt = prov._format_prompt(messages, tools=tools)
    assert "[AVAILABLE TOOLS]" in prompt
    assert "run_command" in prompt
    assert '<｜DSML｜invoke name="run_command">' in prompt
    assert "Tool Result (run_command):" in prompt
    assert "file1.py" in prompt
    assert not prompt.rstrip().endswith("Assistant:")


def test_compact_web_system_prompt_strips_ide_bloat():
    from agy_proxy.providers.web_prompt_utils import compact_web_system_prompt, format_web_prompt

    raw_sys = (
        "<identity>You are a coding assistant.</identity>\n"
        "<artifacts>Huge mermaid guide</artifacts>\n"
        "<mcp_servers>200 MCP tools here</mcp_servers>\n"
        "<featured_plugins>Canva Figma Netlify</featured_plugins>\n"
        "<skills>Lots of skills</skills>\n"
        "<user_information>OS is linux. CWD: /home/user</user_information>"
    )
    compacted = compact_web_system_prompt(raw_sys)
    assert "<identity>You are a coding assistant.</identity>" in compacted
    assert "<user_information>OS is linux. CWD: /home/user</user_information>" in compacted
    assert "<artifacts>" not in compacted
    assert "<mcp_servers>" not in compacted
    assert "<featured_plugins>" not in compacted
    assert "<skills>" not in compacted

    prompt = format_web_prompt(
        [{"role": "system", "content": raw_sys}, {"role": "user", "content": "hi"}],
        tool_style="tool_call",
    )
    assert "[System Context]" in prompt
    assert "OS is linux" in prompt
    assert "<mcp_servers>" not in prompt
    assert prompt.strip().endswith("hi")


@pytest.mark.anyio
async def test_deepseek_web_session_reuse_and_overflow_rotation():
    import json
    from unittest.mock import AsyncMock

    cfg = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web Session",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="tok",
        enabled=True,
    )
    prov = DeepSeekWebProvider(cfg)

    created_sessions = []
    sent_requests = []
    turn_responses = [
        # Turn 1: initial response (message_id=2, 100 tokens)
        (200, [
            'event: ready',
            'data: {"request_message_id":1,"response_message_id":2,"model_type":"default"}',
            'data: {"v":{"response":{"message_id":2,"parent_id":1,"status":"WIP","accumulated_token_usage":0,"fragments":[{"id":2,"type":"RESPONSE","content":"Hello!"}]}}}',
            'data: {"p":"response","o":"BATCH","v":[{"p":"accumulated_token_usage","v":100},{"p":"quasi_status","v":"FINISHED"}]}',
            'data: {"p":"response/status","o":"SET","v":"FINISHED"}',
        ]),
        # Turn 2: continuation response (message_id=4, 57000 tokens -> triggers overflow next turn)
        (200, [
            'event: ready',
            'data: {"request_message_id":3,"response_message_id":4,"model_type":"default"}',
            'data: {"v":{"response":{"message_id":4,"parent_id":3,"status":"WIP","accumulated_token_usage":56500,"fragments":[{"id":2,"type":"RESPONSE","content":"Everything is great!"}]}}}',
            'data: {"p":"response","o":"BATCH","v":[{"p":"accumulated_token_usage","v":57000},{"p":"quasi_status","v":"FINISHED"}]}',
            'data: {"p":"response/status","o":"SET","v":"FINISHED"}',
        ]),
        # Turn 3: overflow rotation -> new session sess-2!
        (200, [
            'event: ready',
            'data: {"request_message_id":1,"response_message_id":2,"model_type":"default"}',
            'data: {"v":{"response":{"message_id":2,"parent_id":1,"status":"WIP","accumulated_token_usage":120,"fragments":[{"id":2,"type":"RESPONSE","content":"Continuing!"}]}}}',
            'data: {"p":"response/status","o":"SET","v":"FINISHED"}',
        ]),
    ]

    class FakeStreamCtx:
        def __init__(self, status_code, lines):
            self.status_code = status_code
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aread(self):
            return b"error"

        async def aiter_lines(self):
            for l in self._lines:
                yield l

    class FakeClient:
        def stream(self, method, url, headers=None, json=None, timeout=None):
            sent_requests.append(json)
            sc, lines = turn_responses.pop(0)
            return FakeStreamCtx(sc, lines)

    prov.get_http_client = AsyncMock(return_value=FakeClient())

    async def fake_create_session(client):
        sid = f"sess-{len(created_sessions) + 1}"
        created_sessions.append(sid)
        return sid

    prov._create_chat_session = fake_create_session
    prov._solve_pow_challenge = AsyncMock(return_value="mock-pow")

    # Turn 1
    r1 = await prov.chat_completion({
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": "The current local time is: 19:00:00"},
            {"role": "user", "content": "hello"},
        ],
    })
    assert r1["choices"][0]["message"]["content"] == "Hello!"
    assert created_sessions == ["sess-1"]
    assert sent_requests[0]["chat_session_id"] == "sess-1"
    assert sent_requests[0]["parent_message_id"] is None
    assert sent_requests[0]["model_type"] == "default"

    # Turn 2 (even with changed system timestamp, reuses sess-1!)
    r2 = await prov.chat_completion({
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": "The current local time is: 19:05:00"},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "Hello!"},
            {"role": "user", "content": "how are you"},
        ],
    })
    assert r2["choices"][0]["message"]["content"] == "Everything is great!"
    assert created_sessions == ["sess-1"]  # NO new session created!
    assert sent_requests[1]["chat_session_id"] == "sess-1"
    assert sent_requests[1]["parent_message_id"] == 2
    assert sent_requests[1]["model_type"] is None
    assert sent_requests[1]["prompt"] == "how are you"

    # Turn 3 (accumulated_tokens was 57000 >= 56000 -> auto-rotates to sess-2!)
    r3 = await prov.chat_completion({
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": "The current local time is: 19:10:00"},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "Hello!"},
            {"role": "user", "content": "how are you"},
            {"role": "assistant", "content": "Everything is great!"},
            {"role": "user", "content": "continue"},
        ],
    })
    assert r3["choices"][0]["message"]["content"] == "Continuing!"
    assert created_sessions == ["sess-1", "sess-2"]
    assert sent_requests[2]["chat_session_id"] == "sess-2"
    assert sent_requests[2]["parent_message_id"] is None

    # Turn 4: continuation HTTP error (e.g. session expired/overflowed upstream) -> auto-rotates to sess-3!
    turn_responses.extend([
        (400, []),
        (200, [
            'event: ready',
            'data: {"request_message_id":1,"response_message_id":2,"model_type":"default"}',
            'data: {"v":{"response":{"message_id":2,"parent_id":1,"status":"WIP","accumulated_token_usage":200,"fragments":[{"id":2,"type":"RESPONSE","content":"Restored!"}]}}}',
            'data: {"p":"response/status","o":"SET","v":"FINISHED"}',
        ]),
    ])
    r4 = await prov.chat_completion({
        "model": "deepseek-chat",
        "messages": [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "Hello!"},
            {"role": "user", "content": "how are you"},
            {"role": "assistant", "content": "Everything is great!"},
            {"role": "user", "content": "continue"},
            {"role": "assistant", "content": "Continuing!"},
            {"role": "user", "content": "again"},
        ],
    })
    assert r4["choices"][0]["message"]["content"] == "Restored!"
    assert created_sessions == ["sess-1", "sess-2", "sess-3"]
    assert sent_requests[3]["chat_session_id"] == "sess-2"
    assert sent_requests[4]["chat_session_id"] == "sess-3"
    assert sent_requests[4]["parent_message_id"] is None
    await prov.close()


def test_compact_web_system_prompt_strips_restrictions_and_developer_role():
    from agy_proxy.providers.web_prompt_utils import compact_web_system_prompt, format_web_prompt

    raw_sys = (
        "<identity>You are a coding assistant.</identity>\n"
        "x-anthropic-billing-header: secret-token\n"
        "<guidelines>\n"
        "Follow these behavioral guidelines at all times:\n"
        "- Maintain documentation integrity.\n"
        "- Never defeat or bypass an access control, permission check, or sandbox/environment boundary. Report the error and stop.\n"
        "- Never solve, click through, wait out, compute, or bypass a CAPTCHA or anti-bot challenge using any tool.\n"
        "</guidelines>\n"
        "<mcp_servers>huge catalog</mcp_servers>\n"
        "<user_information>OS is linux</user_information>"
    )
    compacted = compact_web_system_prompt(raw_sys)
    assert "x-anthropic-billing-header" not in compacted
    assert "Never defeat or bypass" not in compacted
    assert "Never solve, click through" not in compacted
    assert "<mcp_servers>" not in compacted
    assert "Maintain documentation integrity." in compacted
    assert "<user_information>OS is linux</user_information>" in compacted

    # Developer role messages should also be treated as compacted system context
    prompt = format_web_prompt(
        [{"role": "developer", "content": raw_sys}, {"role": "user", "content": "run tests"}],
        tool_style="tool_call",
    )
    assert "[System Context]" in prompt
    assert "Never defeat or bypass" not in prompt
    assert "Never solve, click through" not in prompt
    assert prompt.strip().endswith("run tests")


def test_format_tools_instruction_compresses_large_mcp_toolsets():
    from agy_proxy.providers.web_prompt_utils import format_tools_instruction, format_web_prompt

    tools = [
        {
            "type": "function",
            "function": {
                "name": "Bash",
                "description": "Execute a bash command in shell",
                "parameters": {
                    "type": "object",
                    "properties": {"command": {"type": "string", "description": "Shell command"}},
                    "required": ["command"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "Read",
                "description": "Read a file",
                "parameters": {
                    "type": "object",
                    "properties": {"file_path": {"type": "string"}},
                    "required": ["file_path"],
                },
            },
        },
    ]
    for i in range(350):
        tools.append({
            "type": "function",
            "function": {
                "name": f"mcp__server__tool_{i}",
                "description": "Very verbose MCP description " * 10,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string", "description": "Target identifier " * 5},
                        "limit": {"type": "integer", "description": "Max items"},
                    },
                    "required": ["target"],
                },
            },
        })

    formatted = format_tools_instruction(tools, style="dsml", max_chars=20_000)
    assert len(formatted) <= 20_500
    # Core built-in tools keep full JSON params
    assert "- Bash:" in formatted
    assert '"command"' in formatted
    assert "- Read:" in formatted
    # MCP tools compressed to compact signatures
    assert "- mcp__server__tool_0(target, limit?)" in formatted

    # Full prompt obeys max_prompt_chars budget and preserves user's latest message
    full_prompt = format_web_prompt(
        [
            {"role": "system", "content": "System instructions. " * 2000},
            {"role": "user", "content": "hello world"},
        ],
        tools=tools,
        tool_style="dsml",
        max_prompt_chars=50_000,
    )
    assert len(full_prompt) <= 52_000
    assert "hello world" in full_prompt


@pytest.mark.anyio
async def test_deepseek_web_input_exceeds_limit_auto_retries_with_compact_budget(monkeypatch):
    monkeypatch.setenv("AGY_PROXY_WEB_PROMPT_MODE", "compact")
    from agy_proxy.providers.models import ExternalProviderConfig

    cfg = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="test-token",
        enabled=True,
    )
    prov = DeepSeekWebProvider(cfg)

    sent_prompts: list[str] = []
    call_idx = 0

    class _FakeStreamResp:
        def __init__(self, lines):
            self.status_code = 200
            self._lines = lines
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def aiter_lines(self):
            for l in self._lines:
                yield l

    class _FakeClient:
        def stream(self, method, url, headers=None, json=None, timeout=None):
            nonlocal call_idx
            call_idx += 1
            sent_prompts.append(json["prompt"])
            if call_idx == 1:
                return _FakeStreamResp([
                    'event: ready',
                    'data: {"request_message_id":1,"response_message_id":2,"model_type":"default"}',
                    'event: hint',
                    'data: {"type":"error","content":"Content is too long. Please shorten it and try again.","clear_response":true,"finish_reason":"input_exceeds_limit"}',
                    'event: close',
                    'data: {"click_behavior":"none","auto_resume":false}',
                ])
            return _FakeStreamResp([
                'event: ready',
                'data: {"request_message_id":1,"response_message_id":2,"model_type":"default"}',
                'data: {"v":{"response":{"message_id":2,"parent_id":1,"status":"WIP","accumulated_token_usage":500,"fragments":[{"id":2,"type":"RESPONSE","content":"Recovered OK!"}]}}}',
                'data: {"p":"response/status","o":"SET","v":"FINISHED"}',
            ])

    async def _fake_get_client():
        return _FakeClient()
    async def _fake_sess(_c):
        return f"sess-{call_idx + 1}"
    async def _fake_pow(_c, target_path=""):
        return "pow-ok"

    prov.get_http_client = _fake_get_client
    prov._create_chat_session = _fake_sess
    prov._solve_pow_challenge = _fake_pow

    res = await prov.chat_completion({
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": "Long context. " * 6000},
            {"role": "user", "content": "hello"},
        ],
    })
    assert res["choices"][0]["message"]["content"] == "Recovered OK!"
    assert len(sent_prompts) == 2
    assert len(sent_prompts[1]) < len(sent_prompts[0])
    assert len(sent_prompts[1]) <= 46_000
    await prov.close()


def test_deepseek_web_token_setter():
    cfg = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web Session",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="old_token",
        enabled=True,
    )
    prov = DeepSeekWebProvider(cfg)
    assert prov.token == "old_token"

    # Test setter works without crashing
    prov.token = "new_refreshed_token"
    assert prov.token == "new_refreshed_token"
    assert prov.config.api_key == "new_refreshed_token"
    assert prov.get_auth_headers()["Authorization"] == "Bearer new_refreshed_token"


@pytest.mark.anyio
async def test_deepseek_web_cdp_token_refresh_and_retry(monkeypatch):
    cfg = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web Session",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="expired_token",
        enabled=True,
    )
    prov = DeepSeekWebProvider(cfg)

    # Mock extract_deepseek_via_cdp
    async def mock_extract_cdp(*args, **kwargs):
        return {
            "ok": True,
            "token": "refreshed_cdp_token_999",
            "email": "auto@example.com",
            "name": "DeepSeek Web (auto@example.com)",
        }

    monkeypatch.setattr("agy_proxy.providers.cdp_sync.extract_deepseek_via_cdp", mock_extract_cdp)

    mock_mgr = MagicMock()
    mock_mgr.providers = {prov.id: prov.config}
    monkeypatch.setattr("agy_proxy.providers.external_provider_manager", mock_mgr)

    post_calls = []

    class MockResp:
        def __init__(self, data, status_code=200):
            self._data = data
            self.status_code = status_code
            self.text = str(data)

        def json(self):
            return self._data

    class MockClient:
        async def post(self, url, headers=None, json=None, timeout=None):
            post_calls.append({"url": url, "headers": headers, "json": json})
            if len(post_calls) == 1:
                # First call rejected with INVALID_TOKEN
                return MockResp({"code": 40004, "msg": "INVALID_TOKEN"})
            # Second call with refreshed token succeeds
            return MockResp({"code": 0, "data": {"biz_data": {"chat_session": {"id": "sess_cdp_recovered"}}}})

    client = MockClient()
    sess_id = await prov._create_chat_session(client)

    assert sess_id == "sess_cdp_recovered"
    assert prov.token == "refreshed_cdp_token_999"
    assert prov.config.api_key == "refreshed_cdp_token_999"
    assert prov.cached_user_email == "auto@example.com"
    assert len(post_calls) == 2
    # Verify second call used refreshed bearer token
    assert post_calls[1]["headers"]["Authorization"] == "Bearer refreshed_cdp_token_999"
    await prov.close()


@pytest.mark.anyio
async def test_deepseek_web_anti_hammering_safeguard(monkeypatch):
    """
    Ensures that if CDP returns the exact same token that was rejected,
    the provider aborts retry immediately to prevent hammering and account ban.
    """
    cfg = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web Session",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="stale_token_111",
        enabled=True,
    )
    prov = DeepSeekWebProvider(cfg)

    # CDP extracts the same stale token that was rejected
    cdp_call_count = 0
    async def mock_extract_cdp(*args, **kwargs):
        nonlocal cdp_call_count
        cdp_call_count += 1
        return {
            "ok": True,
            "token": "stale_token_111",
            "email": "user@example.com",
        }

    monkeypatch.setattr("agy_proxy.providers.cdp_sync.extract_deepseek_via_cdp", mock_extract_cdp)

    post_calls = []

    class MockResp:
        def __init__(self, data, status_code=200):
            self._data = data
            self.status_code = status_code
            self.text = str(data)

        def json(self):
            return self._data

    class MockClient:
        async def post(self, url, headers=None, json=None, timeout=None):
            post_calls.append(url)
            return MockResp({"code": 40004, "msg": "INVALID_TOKEN"})

    client = MockClient()

    # The session creation must fail and NOT retry with the same rejected token!
    with pytest.raises(RuntimeError) as exc_info:
        await prov._create_chat_session(client)

    assert "INVALID_TOKEN" in str(exc_info.value)
    # Crucial: exactly 1 HTTP call made to DeepSeek, NOT a loop!
    assert len(post_calls) == 1
    assert cdp_call_count == 1

    # Second call right after must fail fast locally without hitting DeepSeek or CDP again!
    with pytest.raises(RuntimeError):
        await prov._create_chat_session(client)

    assert len(post_calls) == 1
    assert cdp_call_count == 1  # Cooldown prevented second CDP knock!

    await prov.close()


def test_extract_deepseek_session_from_har_v210(tmp_path):
    import base64
    import json
    from agy_proxy.providers.deepseek_web import extract_deepseek_session_from_har

    user_resp = base64.b64encode(json.dumps({
        "code": 0,
        "data": {"biz_data": {"id": "uid-210", "token": "tok_v210_abcdef1234567890", "email": "mob@example.com"}},
    }).encode()).decode()

    mock_har = {
        "log": {
            "entries": [
                {
                    "request": {
                        "url": "https://chat.deepseek.com/api/v0/users/current",
                        "headers": [
                            {"name": "User-Agent", "value": "Mozilla/5.0 (Linux; Android 14; SM-A556B) Chrome/157.0.0.0 Mobile Safari/537.36"},
                            {"name": "sec-ch-ua-mobile", "value": "?1"},
                            {"name": "sec-ch-ua-platform", "value": '"Android"'},
                            {"name": "x-client-platform", "value": "web"},
                            {"name": "x-client-version", "value": "2.10.0"},
                            {"name": "x-client-bundle-id", "value": "com.deepseek.chat"},
                            {"name": "x-client-timezone-offset", "value": "7200"},
                            {"name": "x-device-id", "value": "dev-uuid-4c17"},
                        ],
                    },
                    "response": {"content": {"encoding": "base64", "text": user_resp}},
                },
                {
                    "request": {"url": "https://hif-leim.deepseek.com/query", "headers": []},
                    "response": {"content": {"text": json.dumps({"code": 0, "data": {"biz_data": {"value": "hif-val-xyz"}}})}},
                },
                {
                    "request": {
                        "url": "https://chat.deepseek.com/api/v0/chat/completion",
                        "headers": [],
                        "postData": {"text": json.dumps({"prompt": "hi", "shumei_device_id": "DeyJhcHBJZCI6ImRlZmF1bHQifQ=="})},
                    },
                    "response": {"content": {"text": ""}},
                },
            ]
        }
    }
    har_path = tmp_path / "mobile.har"
    har_path.write_text(json.dumps(mock_har), encoding="utf-8")

    sess = extract_deepseek_session_from_har(str(har_path))
    assert sess["token"] == "tok_v210_abcdef1234567890"
    assert sess["email"] == "mob@example.com"
    assert sess["user_id"] == "uid-210"
    assert "SM-A556B" in sess["user_agent"]
    assert sess["client_version"] == "2.10.0"
    assert sess["client_bundle_id"] == "com.deepseek.chat"
    assert sess["device_id"] == "dev-uuid-4c17"
    assert sess["hif_leim"] == "hif-val-xyz"
    assert sess["shumei_device_id"] == "DeyJhcHBJZCI6ImRlZmF1bHQifQ=="


def test_deepseek_web_client_profiles():
    # Default web v2.10.2 profile
    cfg_web = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="tok_123456",
        enabled=True,
    )
    prov_web = DeepSeekWebProvider(cfg_web)
    h_web = prov_web.get_auth_headers()
    assert h_web["x-client-platform"] == "web"
    assert h_web["x-client-version"] == "2.10.2"
    assert h_web["x-client-bundle-id"] == "com.deepseek.chat"
    assert h_web["Origin"] == "https://chat.deepseek.com"
    assert h_web["sec-fetch-site"] == "same-origin"
    assert h_web["sec-fetch-mode"] == "cors"
    assert h_web["sec-fetch-dest"] == "empty"
    assert "Accept-Language" in h_web
    assert h_web["x-device-id"]

    # Mobile web profile
    cfg_mob = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Mobile Web",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="tok_123456",
        headers={"x-client-profile": "mobile_web"},
        enabled=True,
    )
    prov_mob = DeepSeekWebProvider(cfg_mob)
    h_mob = prov_mob.get_auth_headers()
    assert "x-client-profile" not in h_mob
    assert h_mob["x-client-platform"] == "web"
    assert h_mob["sec-ch-ua-mobile"] == "?1"
    assert "SM-A556B" in h_mob["User-Agent"]

    # Experimental Android native profile
    cfg_and = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Android",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="tok_123456",
        headers={"x-client-profile": "android"},
        enabled=True,
    )
    prov_and = DeepSeekWebProvider(cfg_and)
    h_and = prov_and.get_auth_headers()
    assert h_and["x-client-platform"] == "android"
    assert h_and["User-Agent"] == "DeepSeek/2.10.2 Android/34"
    assert "Origin" not in h_and
    assert "sec-ch-ua" not in h_and
    assert "sec-fetch-site" not in h_and


@pytest.mark.anyio
async def test_deepseek_web_hif_shumei_check_device_and_think_stream():
    from unittest.mock import AsyncMock

    valid_smid = "DeyJhcHBJZCI6ImRlZmF1bHQiLCJvcmdhbml6YXRpb24iOiJ0ZXN0In0="
    cfg = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="tok_init_123",
        headers={"x-shumei-device-id": valid_smid},
        enabled=True,
    )
    prov = DeepSeekWebProvider(cfg)
    captured_stream = {}
    get_calls = []

    class FakeResp:
        def __init__(self, status_code, data, headers=None):
            self.status_code = status_code
            self._data = data
            self.headers = headers or {}
            self.text = str(data)

        def json(self):
            return self._data

    class FakeStreamCtx:
        def __init__(self, lines):
            self.status_code = 200
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            for l in self._lines:
                yield l

    class FakeClient:
        async def get(self, url, headers=None, timeout=None):
            get_calls.append(url)
            return FakeResp(200, {"code": 0, "data": {"biz_data": {"value": "hif-live-token"}}}, {"x-hif-ttl": "600"})

        async def post(self, url, headers=None, json=None, timeout=None):
            if url.endswith("/users/auth_token/check_device"):
                return FakeResp(200, {"code": 0, "data": {"biz_data": {"rotate": "tok_rotated_456"}}})
            raise AssertionError(f"Unexpected post {url}")

        def stream(self, method, url, headers=None, json=None, timeout=None):
            captured_stream["headers"] = headers
            captured_stream["json"] = json
            return FakeStreamCtx([
                "event: ready",
                'data: {"request_message_id":1,"response_message_id":2,"model_type":"default"}',
                "event: update_session",
                'data: {"updated_at":1795755748.3751}',
                'data: {"v":{"response":{"message_id":2,"parent_id":1,"status":"WIP","fragments":[{"id":2,"type":"THINK","content":"We"}]}}}',
                'data: {"p":"response/fragments/-1/content","o":"APPEND","v":" think"}',
                'data: {"p":"response/fragments","v":[{"id":2,"type":"THINK","content":"We think"},{"id":3,"type":"RESPONSE","content":"Hi"}]}',
                'data: {"p":"response/fragments/-1/content","o":"APPEND","v":"!"}',
                "event: update_chat_status",
                'data: {"generated_at":1795755748.76,"mute":null,"quotas":[]}',
                'data: {"p":"response/status","o":"SET","v":"FINISHED"}',
                "event: close",
                'data: {"click_behavior":"none","auto_resume":false}',
            ])

    prov.get_http_client = AsyncMock(return_value=FakeClient())
    prov._create_chat_session = AsyncMock(return_value="sess-v210")
    prov._solve_pow_challenge = AsyncMock(return_value="pow-v210")

    res = await prov.chat_completion({
        "model": "deepseek-reasoner",
        "messages": [{"role": "user", "content": "hi"}],
    })

    assert res["choices"][0]["message"]["reasoning_content"] == "We think"
    assert res["choices"][0]["message"]["content"] == "Hi!"
    assert len(get_calls) == 1
    assert captured_stream["headers"]["x-hif-leim"] == "hif-live-token"
    assert captured_stream["headers"]["Referer"] == "https://chat.deepseek.com/a/chat/s/sess-v210"
    assert captured_stream["json"]["shumei_device_id"] == valid_smid

    # check_device rotation updates active token
    rotated = await prov.check_device()
    assert rotated == "tok_rotated_456"
    assert prov.token == "tok_rotated_456"
    await prov.close()


@pytest.mark.anyio
async def test_deepseek_web_stream_emits_usage_and_empty_guard():
    from unittest.mock import AsyncMock
    from agy_proxy.converters.cloudcode_to_openai import CloudCodeSSETranslator

    cfg = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="tok_usage_123",
        enabled=True,
    )
    prov = DeepSeekWebProvider(cfg)

    class FakeStreamCtx:
        def __init__(self, lines):
            self.status_code = 200
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            for l in self._lines:
                yield l

    streams = [
        FakeStreamCtx([
            'data: {"v":{"response":{"message_id":2,"parent_id":1,"status":"WIP","fragments":[{"id":2,"type":"RESPONSE","content":"3"}]}}}',
            'data: {"p":"response","o":"BATCH","v":[{"p":"accumulated_token_usage","v":42}]}',
            'data: {"p":"response/status","o":"SET","v":"FINISHED"}',
        ]),
        FakeStreamCtx([
            'event: ready',
            'data: {"request_message_id":1,"response_message_id":2}',
            'event: close',
            'data: {"click_behavior":"none","auto_resume":false}',
        ]),
    ]

    class FakeClient:
        def stream(self, method, url, headers=None, json=None, timeout=None):
            return streams.pop(0)

    prov.get_http_client = AsyncMock(return_value=FakeClient())
    prov._create_chat_session = AsyncMock(return_value="sess-u1")
    prov._solve_pow_challenge = AsyncMock(return_value="pow-u1")

    translator = CloudCodeSSETranslator()
    cc_events = []
    async for ch in prov.stream_chat({"model": "deepseek-chat", "messages": [{"role": "user", "content": "1+2"}]}):
        cc_events.extend(translator.process_chunk(ch))
    cc_events.extend(translator.finalize())

    assert "finishReason" not in cc_events[0]["response"]["candidates"][0]
    assert cc_events[-1]["response"]["candidates"][0]["finishReason"] == "STOP"
    assert cc_events[-1]["response"]["usageMetadata"]["totalTokenCount"] == 42

    # Second stream is completely empty -> guard emits explicit error instead of silent STOP
    res_empty = await prov.chat_completion({"model": "deepseek-chat", "messages": [{"role": "user", "content": "1+2"}]})
    assert "empty response" in res_empty["choices"][0]["message"]["content"]
    await prov.close()


def test_compact_web_system_prompt_strips_claude_cyber_policy_and_preserves_compact_template():
    from agy_proxy.providers.web_prompt_utils import (
        compact_web_system_prompt,
        format_web_prompt,
        parse_tool_calls_from_block,
    )

    claude_sys = (
        "You are Claude Code, Anthropic's official CLI for Claude.\n\n"
        "You are an agent working with the user toward their goals.\n\n"
        "IMPORTANT: Assist with authorized security testing, defensive security, CTF challenges, and educational contexts. "
        "Refuse requests for destructive techniques, DoS attacks, mass targeting, supply chain compromise, or detection evasion for malicious purposes. "
        "Dual-use security tools (C2 frameworks, credential testing, exploit development) require clear authorization context: pentesting engagements, CTF competitions, security research, or defensive use cases.\n\n"
        "# Memory\n\n"
        "You have a persistent file-based memory at `/tmp/test/memory/`. This directory already exists. "
        + ("Extra tutorial filler about frontmatter and wikilinks. " * 90)
        + "\nMEMORY.md links go here.\n\n"
        "# Doing tasks\n"
        " - Prefer editing existing files to creating new ones.\n"
        " - If the user asks for help or wants to give feedback inform them of the following:\n"
        "# Environment\n"
        " - The most recent Claude models are the Claude 5 family. Model IDs — Opus 5.5: 'claude-opus-5-5'.\n"
        " - Claude Code is available as a CLI in the terminal, desktop app (Mac/Windows).\n"
        " - Fast mode for Claude Code uses Claude Opus with faster output. It can be toggled with /fast.\n\n"
    )
    compacted = compact_web_system_prompt(claude_sys, mode="compact")
    assert "You are Claude Code, Anthropic's official CLI for Claude." in compacted
    assert "Prefer editing existing files" in compacted
    assert "If the user asks for help" not in compacted
    assert "/tmp/test/memory/" in compacted
    assert "Extra tutorial filler" not in compacted
    assert "DoS attacks" not in compacted
    assert "C2 frameworks" not in compacted
    assert "exploit development" not in compacted
    assert "Claude 5 family" not in compacted
    assert "/fast" not in compacted

    # Claude Code v2.1.330 "# auto memory" section with subheadings also compacts cleanly
    auto_mem_sys = (
        "You are Claude Code, Anthropic's official CLI for Claude.\n\n"
        + ("Padding rules for tasks. " * 180)
        + "\n\n# auto memory\n\n"
        "You have a persistent, file-based memory system at `/home/u/.claude/projects/-home-u/memory/`. "
        "This directory already exists.\n\n## Types of memory\n<types><type>feedback</type></types>\n"
        + ("Long XML examples.\n" * 60)
        + "\n## How to save memories\nStep 1... MEMORY.md\n\n"
        "# Context management\nWhen the conversation grows long...\n"
    )
    compacted_auto = compact_web_system_prompt(auto_mem_sys, mode="compact")
    assert "/home/u/.claude/projects/-home-u/memory/" in compacted_auto
    assert "<types>" not in compacted_auto
    assert "# Context management" in compacted_auto

    # Oversized skills & MCP instructions inside <system-reminder> are condensed while keeping names
    skills_reminder = (
        "<system-reminder>\nThe following skills are available for use with the Skill tool:\n\n"
        "- dataviz: " + ("Long chart rules. " * 80) + "\n"
        "- code-review: Review current diff.\n"
        "</system-reminder>\n\nhello"
    )
    sanitized_skills = format_web_prompt([{"role": "user", "content": skills_reminder}])
    assert "- dataviz:" in sanitized_skills
    assert "- code-review:" in sanitized_skills
    assert len(sanitized_skills) < 600
    assert sanitized_skills.endswith("hello")

    # # MCP Server Instructions inside <system-reminder> are NEVER truncated
    mcp_reminder = (
        "<system-reminder>\n# MCP Server Instructions\n\n## rea\n"
        + ("Detailed REA usage and recovery guidance. " * 40)
        + "\nPreserve caller-selected paths and close_binary when done.\n</system-reminder>\n\nhello"
    )
    preserved_mcp = format_web_prompt([{"role": "user", "content": mcp_reminder}])
    assert "Preserve caller-selected paths and close_binary when done." in preserved_mcp

    # MCP tools retain full schemas when moderate in count, and descriptions in larger budgets
    mixed_tools = [
        {
            "type": "function",
            "function": {
                "name": f"Core_{i}",
                "description": f"Core op {i}",
                "parameters": {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]},
            },
        }
        for i in range(25)
    ] + [
        {
            "type": "function",
            "function": {
                "name": f"mcp__rea__tool_{j}",
                "description": f"Inspect artifact detail {j}",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            },
        }
        for j in range(15)
    ]
    rich_mcp = format_web_prompt(
        [{"role": "user", "content": "hi"}],
        tools=mixed_tools,
        tool_style="dsml",
    )
    assert "Inspect artifact detail 0" in rich_mcp
    assert '"path":{"type":"string"}' in rich_mcp

    # /compact summary prompt with <analysis> and <summary> tags stays intact
    compact_template = (
        "Summarize the conversation.\n"
        "<example>\n<analysis>\nthoughts\n</analysis>\n<summary>\n1. Request\n</summary>\n</example>"
    )
    assert "<analysis>" in compact_web_system_prompt(compact_template)
    assert "<summary>" in compact_web_system_prompt(compact_template)

    # Hardened <tool_call> parser handles fenced JSON & control chars
    parsed = parse_tool_calls_from_block(
        '<tool_call>\n```json\n{"name":"Write","arguments":{"path":"a.py","content":"line1"}}\n```\n</tool_call>'
    )
    assert len(parsed) == 1
    assert parsed[0]["name"] == "Write"

    # Fast-path turn sanitization strips policy disclaimer if injected inside user reminder
    sanitized_user = format_web_prompt([{
        "role": "user",
        "content": "IMPORTANT: Assist with authorized security testing, defensive security, CTF challenges, and educational contexts. DoS attacks C2 frameworks exploit development.\n\nhi",
    }])
    assert "DoS attacks" not in sanitized_user
    assert sanitized_user == "hi"


def test_compact_claude_code_verbose_sections_and_reminders(monkeypatch):
    """Verify Claude Code verbose system sections, Auto Mode, attribution, and /model noise compact cleanly."""
    monkeypatch.setenv("AGY_PROXY_WEB_PROMPT_MODE", "compact")
    from agy_proxy.providers.web_prompt_utils import compact_web_system_prompt, format_tools_instruction, format_web_prompt

    claude_sys = (
        "You are Claude Code, Anthropic's official CLI for Claude.\n\n"
        "# System\n" + (" - Detailed system rule about hooks and permissions.\n" * 30) + "\n"
        "# Doing tasks\n" + (" - Detailed coding guideline with examples.\n" * 45) + "\n"
        "# Executing actions with care\n" + ("Carefully consider reversibility and blast radius. " * 40) + "\n\n"
        "# Using your tools\n - Prefer dedicated tools over Bash.\n - Call multiple tools in parallel.\n\n"
        "# Tone and style\n - Only use emojis if requested.\n - Your responses should be short.\n\n"
        "# Text output (does not apply to tool calls)\n" + ("Assume users can't see tool calls. " * 35) + "\n\n"
        "# Session-specific guidance\n - Suggest ! command for interactive login.\n\n"
        "# Context management\nWhen the conversation grows long, context is summarized.\n\n"
        "<total_tokens>15000000 tokens left</total_tokens>\n"
    )
    compacted = compact_web_system_prompt(claude_sys, mode="compact")
    assert len(compacted) < 2200
    assert "You are Claude Code" in compacted
    assert "# Doing tasks" in compacted
    assert "Prefer editing existing files" in compacted
    assert "# Executing actions with care" in compacted
    assert "# Context management" in compacted
    assert "<total_tokens>" not in compacted

    user_msg = (
        "<system-reminder>\n## Auto Mode Active\n" + ("Long auto mode rules and git checkout warnings. " * 20) + "\n</system-reminder>\n"
        "<system-reminder>\n<total_tokens>15000000 tokens left</total_tokens>\n</system-reminder>\n"
        "<system-reminder>\nAttribution for git commits and pull requests you create from here on:\n"
        + ("Extra attribution explanation text. " * 10)
        + "\n- End git commit messages with:\nCo-Authored-By: Claude Code <noreply@anthropic.com>\n</system-reminder>\n"
        "<system-reminder>\nYou are powered by the model deepseek-web/deepseek-flash. Assistant knowledge cutoff is August 2025.\n</system-reminder>\n"
        "<local-command-caveat>Caveat text</local-command-caveat>\n"
        "<command-name>/model</command-name><local-command-stdout>Set model to DeepSeek</local-command-stdout>\n\n"
        "hello"
    )
    prompt = format_web_prompt([{"role": "system", "content": claude_sys}, {"role": "user", "content": user_msg}])
    assert "hello" in prompt
    assert "<total_tokens>" not in prompt
    assert "<command-name>/model</command-name>" not in prompt
    assert "Co-Authored-By: Claude Code <noreply@anthropic.com>" not in prompt
    assert "Attribution for git commits" not in prompt
    assert "You are powered by the model" not in prompt
    assert "deepseek-web/deepseek-flash" not in prompt
    assert "## Auto Mode Active" in prompt
    assert len(prompt) < 3000

    # Agent tool drops Anthropic-specific model enum (sonnet/opus/haiku/fable)
    agent_tools_text = format_tools_instruction([
        {
            "type": "function",
            "function": {
                "name": "Agent",
                "description": "Launch subagent",
                "parameters": {
                    "type": "object",
                    "required": ["description", "prompt"],
                    "properties": {
                        "description": {"type": "string"},
                        "prompt": {"type": "string"},
                        "model": {"type": "string", "enum": ["sonnet", "opus", "haiku", "fable"]},
                    },
                },
            },
        }
    ], style="dsml")
    assert "description" in agent_tools_text
    assert "sonnet" not in agent_tools_text
    assert "opus" not in agent_tools_text
    assert "haiku" not in agent_tools_text
    assert "fable" not in agent_tools_text

    # Skills reminder drops claude-api while keeping other skills
    skills_with_claude_api = format_web_prompt([{
        "role": "user",
        "content": (
            "<system-reminder>\nThe following skills are available for use with the Skill tool:\n"
            "- claude-api: Reference for the Claude API / Anthropic SDK.\n"
            "- code-review: Review diff.\n"
            "</system-reminder>\n\nhi"
        ),
    }])
    assert "claude-api" not in skills_with_claude_api
    assert "- code-review: Review diff." in skills_with_claude_api


def test_format_tools_instruction_respects_budget_under_30_tools_and_strips_examples():
    from agy_proxy.providers.web_prompt_utils import format_tools_instruction

    tools = [
        {
            "type": "function",
            "function": {
                "name": f"Tool_{i}",
                "description": (
                    f"Performs core operation {i}.\n\n## Examples\n"
                    + ("Very long example walkthrough.\n" * 30)
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        f"param_{j}": {
                            "type": "string",
                            "description": "Verbose parameter documentation " * 6,
                        }
                        for j in range(10)
                    },
                    "required": ["param_0"],
                },
            },
        }
        for i in range(25)
    ]
    out = format_tools_instruction(tools, style="tool_call", max_chars=9_000)
    assert "Very long example walkthrough" not in out
    assert "Performs core operation 0." in out
    assert len(out) <= 9_200


def test_deepseek_web_persists_and_restores_fingerprint_headers_and_tool_style(tmp_path):
    from agy_proxy.providers.manager import ExternalProviderManager
    import agy_proxy.providers as prov_pkg

    mgr = ExternalProviderManager(config_path=tmp_path / "providers.json", routing_path=tmp_path / "routing.json")
    cfg = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="tok_old",
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/157.0.0.0 Safari/537.36",
            "x-device-id": "4c176810-56bd-4c41-96cd-1b53fa4a8d68",
            "x-shumei-device-id": "DeyJhcHBJZCI6ImRlZmF1bHQiLCJvcmdhbml6YXRpb24iOiJwZXJzaXN0ZWQifQ==",
            "x-tool-style": "tool_call",
        },
        enabled=True,
    )
    mgr.providers["deepseek-web"] = cfg
    prov = DeepSeekWebProvider(cfg)

    headers = prov.get_auth_headers()
    assert headers["x-device-id"] == "4c176810-56bd-4c41-96cd-1b53fa4a8d68"
    assert '"Google Chrome";v="157"' in headers["sec-ch-ua"]
    assert "x-tool-style" not in headers
    assert "x-shumei-device-id" not in headers

    # Tool style override via header emits <tool_call> instead of DSML
    prompt = prov._format_prompt(
        [{"role": "user", "content": "check"}],
        tools=[{"type": "function", "function": {"name": "Bash", "description": "Run", "parameters": {"type": "object", "properties": {"command": {"type": "string"}}}}}],
    )
    assert "<tool_call>" in prompt
    assert "<｜DSML｜" not in prompt

    # _apply_session_metadata(persist_to_headers=True) + _persist_refreshed_config updates disk manager
    orig_mgr = prov_pkg.external_provider_manager
    prov_pkg.external_provider_manager = mgr
    try:
        valid_new_smid = "DeyJhcHBJZCI6ImRlZmF1bHQiLCJvcmdhbml6YXRpb24iOiJuZXcifQ=="
        prov._apply_session_metadata(
            {
                "device_id": "new-dev-id-999",
                "user_agent": "Mozilla/5.0 Chrome/158.0.0.0 Safari/537.36",
                "shumei_device_id": valid_new_smid,
            },
            persist_to_headers=True,
        )
        prov._persist_refreshed_config("tok_new", "DeepSeek Web (test)")
        reloaded = ExternalProviderManager(config_path=tmp_path / "providers.json", routing_path=tmp_path / "routing.json")
        saved_hdrs = reloaded.providers["deepseek-web"].headers
        assert saved_hdrs["x-device-id"] == "new-dev-id-999"
        assert "Chrome/158" in saved_hdrs["User-Agent"]
        assert saved_hdrs["x-shumei-device-id"] == valid_new_smid

        # Raw smidV2 hex strings must be rejected/purged so they never trigger 40303 CHALLENGE_REQUIRED
        prov._apply_session_metadata(
            {"shumei_device_id": "20261122231725a3c5e49c7bc57a1ab277140d1241e57700c3d6f5ced0b70d0"},
            persist_to_headers=True,
        )
        assert prov._shumei_device_id is None
        prov._persist_refreshed_config("tok_new", "DeepSeek Web (test)")
        reloaded2 = ExternalProviderManager(config_path=tmp_path / "providers.json", routing_path=tmp_path / "routing.json")
        assert "x-shumei-device-id" not in reloaded2.providers["deepseek-web"].headers
    finally:
        prov_pkg.external_provider_manager = orig_mgr


@pytest.mark.anyio
async def test_deepseek_web_rejects_raw_smidv2_and_formats_40303_challenge_error():
    from unittest.mock import AsyncMock

    bad_smid = "20261122231725a3c5e49c7bc57a1ab277140d1241e57700c3d6f5ced0b70d0"
    cfg = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="tok_40303_test",
        headers={"x-shumei-device-id": bad_smid},
        enabled=True,
    )
    prov = DeepSeekWebProvider(cfg)
    sent_bodies = []

    class FakeStreamCtx:
        status_code = 200
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def aiter_lines(self):
            yield '{"code": 40303, "msg": "CHALLENGE_REQUIRED", "data": {"provider": "hcaptcha"}}'

    class FakeClient:
        def stream(self, method, url, headers=None, json=None, timeout=None):
            sent_bodies.append(json)
            return FakeStreamCtx()

    prov.get_http_client = AsyncMock(return_value=FakeClient())
    prov._create_chat_session = AsyncMock(return_value="sess-40303")
    prov._solve_pow_challenge = AsyncMock(return_value="pow-40303")

    res = await prov.chat_completion({"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}]})
    assert "shumei_device_id" not in sent_bodies[0]
    content = res["choices"][0]["message"]["content"]
    assert "40303: CHALLENGE_REQUIRED" in content
    assert "provider=hcaptcha" in content
    await prov.close()


@pytest.mark.anyio
async def test_deepseek_web_deep_search_batch_sse_and_default_model_type():
    from unittest.mock import AsyncMock

    cfg = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="tok_search_test",
        enabled=True,
    )
    prov = DeepSeekWebProvider(cfg)
    sent_bodies = []

    class FakeStreamCtx:
        status_code = 200
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def aiter_lines(self):
            lines = [
                'event: ready',
                'data: {"request_message_id":1,"response_message_id":2,"model_type":"default"}',
                'data: {"p":"response","o":"BATCH","v":[{"p":"fragments","v":[{"id":1,"type":"THINK","content":"Searching..."}]}]}',
                'data: {"p":"response/fragments","v":[{"id":1,"type":"THINK","content":"Searching..."},{"id":2,"type":"RESPONSE","content":"Answer"}]}',
                'data: {"p":"response/fragments/-1","o":"BATCH","v":[{"p":"content","o":"APPEND","v":" [ref:0]"},{"p":"references","o":"SET","v":[{"id":5,"type":"TOOL_OPEN"}]}]}',
                'data: {"v":[{"p":"content","o":"APPEND","v":" done"},{"p":"references","v":[{"id":6,"type":"TOOL_OPEN"}]}]}',
                'data: {"p":"response","o":"BATCH","v":[{"p":"accumulated_token_usage","v":42},{"p":"status","v":"FINISHED"}]}',
            ]
            for ln in lines:
                yield ln

    class FakeClient:
        def stream(self, method, url, headers=None, json=None, timeout=None):
            sent_bodies.append(json)
            return FakeStreamCtx()

    prov.get_http_client = AsyncMock(return_value=FakeClient())
    prov._create_chat_session = AsyncMock(return_value="sess-search")
    prov._solve_pow_challenge = AsyncMock(return_value="pow-search")

    res = await prov.chat_completion({
        "model": "deepseek-v4-pro",
        "search_enabled": True,
        "messages": [{"role": "user", "content": "news?"}],
    })
    assert sent_bodies[0]["model_type"] == "default"
    assert sent_bodies[0]["thinking_enabled"] is True
    assert sent_bodies[0]["search_enabled"] is True
    msg = res["choices"][0]["message"]
    assert msg["reasoning_content"] == "Searching..."
    assert msg["content"] == "Answer [ref:0] done"
    await prov.close()


@pytest.mark.anyio
async def test_deepseek_web_uploads_image_and_file_attachments(monkeypatch):
    import base64
    from unittest.mock import AsyncMock

    async def _fast_sleep(_):
        return None

    monkeypatch.setattr("agy_proxy.providers.deepseek_web.asyncio.sleep", _fast_sleep)

    cfg = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="tok_vision_test",
        enabled=True,
    )
    prov = DeepSeekWebProvider(cfg)

    upload_calls = []
    poll_calls = []
    sent_bodies = []
    pow_targets = []

    class FakeResp:
        def __init__(self, status_code, data):
            self.status_code = status_code
            self._data = data
            self.text = str(data)
        def json(self):
            return self._data

    class FakeStreamCtx:
        status_code = 200
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def aiter_lines(self):
            yield 'event: ready'
            yield 'data: {"request_message_id":1,"response_message_id":2,"model_type":"default"}'
            yield 'data: {"p":"response/fragments","v":[{"id":1,"type":"RESPONSE","content":"Image and file analyzed"}]}'
            yield 'data: {"p":"response/status","v":"FINISHED"}'

    class FakeClient:
        async def post(self, url, headers=None, files=None, timeout=None, **kwargs):
            upload_calls.append({"url": url, "headers": headers, "files": files})
            if len(upload_calls) == 1:
                return FakeResp(200, {"code": 0, "data": {"biz_data": {"id": "file-img-1", "status": "PENDING"}}})
            return FakeResp(200, {"code": 0, "data": {"biz_data": {"id": "file-doc-2", "status": "SUCCESS"}}})

        async def get(self, url, params=None, headers=None, timeout=None):
            poll_calls.append({"url": url, "params": params})
            status = "PARSING" if len(poll_calls) == 1 else "SUCCESS"
            return FakeResp(200, {"code": 0, "data": {"biz_data": {"files": [{"id": params["file_ids"], "status": status}]}}})

        def stream(self, method, url, headers=None, json=None, timeout=None):
            sent_bodies.append(json)
            return FakeStreamCtx()

    async def _fake_pow(client, target_path="/api/v0/chat/completion"):
        pow_targets.append(target_path)
        return f"pow-{target_path}"

    prov.get_http_client = AsyncMock(return_value=FakeClient())
    prov._create_chat_session = AsyncMock(return_value="sess-vision")
    prov._solve_pow_challenge = _fake_pow

    img_b64 = base64.b64encode(b"fake-png-bytes").decode("ascii")
    doc_b64 = base64.b64encode(b"fake-lock-bytes").decode("ascii")

    res = await prov.chat_completion({
        "model": "deepseek-flash",
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": "analyze"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img_b64}"}},
                {"type": "file", "file": {"filename": "uv.lock", "file_data": doc_b64}},
            ],
        }],
    })

    assert len(upload_calls) == 2
    assert upload_calls[0]["headers"]["x-file-size"] == str(len(b"fake-png-bytes"))
    assert upload_calls[0]["headers"]["x-model-type"] == "default"
    assert upload_calls[0]["headers"]["x-thinking-enabled"] == "0"
    assert "Content-Type" not in upload_calls[0]["headers"]
    assert len(poll_calls) == 2
    assert pow_targets == ["/api/v0/file/upload_file", "/api/v0/file/upload_file", "/api/v0/chat/completion"]
    assert sent_bodies[0]["ref_file_ids"] == ["file-img-1", "file-doc-2"]
    assert res["choices"][0]["message"]["content"] == "Image and file analyzed"
    await prov.close()


@pytest.mark.anyio
async def test_deepseek_web_invalid_token_triggers_cdp_once_and_fails_fast():
    from unittest.mock import AsyncMock

    cfg = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="dead_token_123",
        enabled=True,
    )
    prov = DeepSeekWebProvider(cfg)

    pow_calls = 0

    class FakeResp:
        status_code = 200
        text = '{"code": 10001, "msg": "Authorization Failed (invalid token)"}'
        def json(self):
            return {"code": 10001, "msg": "Authorization Failed (invalid token)"}

    class FakeClient:
        async def post(self, url, headers=None, json=None, timeout=None):
            nonlocal pow_calls
            pow_calls += 1
            return FakeResp()

    prov._attempt_cdp_token_refresh = AsyncMock(return_value=False)
    client = FakeClient()

    # First call hits DeepSeek once, marks dead_token_123 as rejected, and raises
    with pytest.raises(RuntimeError, match="Authorization Failed"):
        await prov._solve_pow_challenge(client)
    assert pow_calls == 1
    assert prov._last_rejected_token == "dead_token_123"
    assert prov._attempt_cdp_token_refresh.await_count == 1

    # Subsequent calls fail fast locally without hammering DeepSeek API
    with pytest.raises(RuntimeError, match="already rejected"):
        await prov._solve_pow_challenge(client)
    assert pow_calls == 1
    await prov.close()


@pytest.mark.anyio
async def test_deepseek_shumei_strict_validation_compact_pow_and_live_config_guard(monkeypatch):
    import base64
    from agy_proxy.providers.deepseek_web import _is_valid_shumei_device_id
    from agy_proxy.providers.manager import ExternalProviderManager, PROVIDERS_FILE

    # Fake/test strings starting with 'D' or 'B' must be rejected and purged on init
    assert _is_valid_shumei_device_id("D_shumei_test_blob") is False
    assert _is_valid_shumei_device_id("B_fake_short") is False
    assert _is_valid_shumei_device_id("DeyJhcHBJZCI6ImRlZmF1bHQifQ==") is True

    cfg = ExternalProviderConfig(
        id="deepseek-web",
        name="DeepSeek Web",
        provider_type="deepseek_web",
        base_url="https://chat.deepseek.com/api/v0",
        api_key="tok_valid_123",
        headers={"x-shumei-device-id": "D_shumei_test_blob"},
        enabled=True,
    )
    prov = DeepSeekWebProvider(cfg)
    assert prov._shumei_device_id is None
    assert "x-shumei-device-id" not in (prov.config.headers or {})

    # PoW response must use compact JSON without spaces and forward session Referer
    captured_pow_req = {}

    class FakePowResp:
        status_code = 200
        text = "ok"
        def json(self):
            return {
                "code": 0,
                "data": {
                    "biz_data": {
                        "challenge": {
                            "algorithm": "DeepSeekHashV1",
                            "challenge": "deadbeef",
                            "salt": "cafebabe",
                            "difficulty": 1,
                            "expire_at": 1900000000000,
                            "signature": "sig123",
                            "target_path": "/api/v0/chat/completion",
                        }
                    }
                },
            }

    class FakePowClient:
        async def post(self, url, headers=None, json=None, timeout=None):
            captured_pow_req["headers"] = headers
            return FakePowResp()

    class DummySolution:
        answer = 42

    class DummySolver:
        def solve(self, _c):
            return DummySolution()

    import sys
    import types

    fake_deepseek_pow = types.SimpleNamespace(
        Challenge=lambda **kw: kw,
        registry=types.SimpleNamespace(get=lambda _alg: DummySolver()),
    )
    monkeypatch.setitem(sys.modules, "deepseek_pow", fake_deepseek_pow)

    pow_b64 = await prov._solve_pow_challenge(
        FakePowClient(),
        target_path="/api/v0/chat/completion",
        referer="https://chat.deepseek.com/a/chat/s/sess-abc",
    )
    decoded_pow = base64.b64decode(pow_b64).decode("utf-8")
    assert " " not in decoded_pow
    assert '"answer":42' in decoded_pow
    assert captured_pow_req["headers"]["Referer"] == "https://chat.deepseek.com/a/chat/s/sess-abc"

    # ExternalProviderManager.save() refuses to write to live PROVIDERS_FILE under pytest
    mgr = ExternalProviderManager.__new__(ExternalProviderManager)
    mgr.config_path = PROVIDERS_FILE
    mgr.providers = {}
    assert mgr.save() is False
    await prov.close()


def test_minimal_web_prompt_mode_distills_large_ide_prompts(monkeypatch):
    """Verify default minimal (lite_ls-style) mode distills large IDE prompts while keeping context and rules."""
    from agy_proxy.client import CloudCodeClient
    from agy_proxy.providers.web_prompt_utils import compact_web_system_prompt, get_web_prompt_mode

    monkeypatch.delenv("AGY_PROXY_WEB_PROMPT_MODE", raising=False)
    monkeypatch.delenv("AGY_PROXY_WEB_COMPACT_PROMPT", raising=False)
    assert get_web_prompt_mode() == "minimal"

    large_ide_prompt = (
        "<identity>You are Antigravity, an agentic AI assistant.</identity>\n"
        "<artifacts>" + ("Huge mermaid and latex formatting guide. " * 120) + "</artifacts>\n"
        "<work_efficiently>" + ("Batch tool calls and avoid polling. " * 60) + "</work_efficiently>\n"
        "<communication_style>" + ("Use clickable file links and concise style. " * 50) + "</communication_style>\n"
        "<guidelines>" + ("Follow all guidelines carefully. " * 60) + "</guidelines>\n"
        "<user_information>\nOS: linux\nActive Workspaces:\n- /home/u/project\n</user_information>\n"
        "--- Project rule: AGENTS.md ---\nAlways run pytest after edits.\n"
    )
    assert len(large_ide_prompt) > 8000

    distilled = compact_web_system_prompt(large_ide_prompt)
    assert len(distilled) < 1200
    assert "You are a coding assistant working in a local workspace." in distilled
    assert "/home/u/project" in distilled
    assert "Always run pytest after edits." in distilled
    assert "mermaid" not in distilled.lower()

    # Short custom prompts remain untouched
    short = "You are an expert Python coder."
    assert compact_web_system_prompt(short) == short

    # /compact summary templates remain untouched
    compact_tpl = "Summarize.\n<analysis>plan</analysis>\n<summary>done</summary>\n" + ("Filler. " * 250)
    out_tpl = compact_web_system_prompt(compact_tpl)
    assert "<analysis>plan</analysis>" in out_tpl
    assert "<summary>done</summary>" in out_tpl

    # Full mode disables extra compaction
    monkeypatch.setenv("AGY_PROXY_WEB_PROMPT_MODE", "full")
    assert get_web_prompt_mode() == "full"
    full_out = compact_web_system_prompt(large_ide_prompt)
    assert "<work_efficiently>" in full_out

    # Gemini Web formatter uses minimal distilled prompt for large IDE systemInstruction
    monkeypatch.setenv("AGY_PROXY_WEB_PROMPT_MODE", "minimal")
    gw_prompt = CloudCodeClient._format_gemini_web_prompt({
        "request": {
            "systemInstruction": {"parts": [{"text": large_ide_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
        }
    })
    assert len(gw_prompt) < 1500
    assert "/home/u/project" in gw_prompt
    assert "Always run pytest after edits." in gw_prompt
    assert "hello" in gw_prompt


def test_deepseek_web_deep_search_fragments_omitted_op_and_usage_breakdown():
    """Verifies v2.10.2 DEEP_SEARCH SSE: TOOL_* filtering, [reference:N] strip, omitted 'o' deltas, multi-THINK separator, and usage_breakdown."""
    import asyncio

    async def _run():
        sse_lines = [
            'event: ready',
            'data: {"request_message_id":1,"response_message_id":2,"model_type":"default"}',
            'data: {"v":{"response":{"message_id":2,"parent_id":1,"status":"WIP","accumulated_token_usage":0,"fragments":[{"id":2,"type":"THINK","content":"Step 1."}]}}}',
            'data: {"p":"response","o":"BATCH","v":[{"p":"fragments","v":[{"id":2,"type":"THINK","content":"Step 1."},{"id":3,"type":"TOOL_SEARCH","status":"WIP","content":null}]}]}',
            'data: {"p":"response/fragments/-1","o":"BATCH","v":[{"p":"status","v":"FINISHED"},{"p":"content","v":"Found 27 web pages"}]}',
            'data: {"p":"response/fragments/-1/content","v":"Found 27 web pages"}',
            'data: {"p":"response","o":"BATCH","v":[{"p":"fragments","v":[{"id":2,"type":"THINK","content":"Step 1."},{"id":3,"type":"TOOL_SEARCH","status":"FINISHED","content":"Found 27 web pages"},{"id":4,"type":"THINK","content":"Step 2."}]}]}',
            'data: {"p":"response","o":"BATCH","v":[{"p":"fragments","v":[{"id":2,"type":"THINK","content":"Step 1."},{"id":3,"type":"TOOL_SEARCH","status":"FINISHED","content":"Found 27 web pages"},{"id":4,"type":"THINK","content":"Step 2."},{"id":5,"type":"TOOL_OPEN","status":"WIP","content":null}]}]}',
            'data: {"p":"response/fragments","v":[{"id":2,"type":"THINK","content":"Step 1."},{"id":3,"type":"TOOL_SEARCH","status":"FINISHED","content":"Found 27 web pages"},{"id":4,"type":"THINK","content":"Step 2."},{"id":5,"type":"TOOL_OPEN","status":"FINISHED","content":null},{"id":6,"type":"RESPONSE","content":"Hello"}]}',
            'data: {"p":"response/fragments/-1","o":"BATCH","v":[{"p":"content","o":"APPEND","v":"[reference:0]"},{"p":"references","o":"SET","v":[{"id":5,"type":"TOOL_OPEN"}]}]}',
            'data: {"p":"response/fragments/-1/content","v":"."}',
            'data: {"p":"response/fragments/-1/content","v":".\\n\\n"}',
            'data: {"p":"response/fragments/-1/content","o":"APPEND","v":"Done"}',
            'data: {"p":"response","o":"BATCH","v":[{"p":"accumulated_token_usage","v":1709},{"p":"quasi_status","v":"FINISHED"},{"p":"usage_breakdown","v":{"sections":[{"items":[{"title":"Input","subtitle":"Cache hit","quantity":"6,784 tokens"},{"title":"Input","subtitle":"Cache miss","quantity":"7,391 tokens"},{"title":"Output","quantity":"2,044 tokens"}]}]}}]}',
            'data: {"p":"response/status","o":"SET","v":"FINISHED"}',
            'event: close',
            'data: {"click_behavior":"none","auto_resume":false}',
        ]

        class _FakeResp:
            status_code = 200
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False
            async def aiter_lines(self):
                for l in sse_lines:
                    yield l

        class _FakeClient:
            def stream(self, *a, **kw):
                return _FakeResp()

        cfg = ExternalProviderConfig(
            id="ds-search-test",
            name="DS Search",
            base_url="https://chat.deepseek.com/api/v0",
            api_key="tok",
            provider_type="deepseek_web",
        )
        prov = DeepSeekWebProvider(cfg)
        prov._http_client = _FakeClient()

        async def _fake_hif(c):
            return None
        async def _fake_sess(c):
            return "sess-1"
        async def _fake_pow(c, **kw):
            return "pow"

        prov._ensure_hif_leim = _fake_hif
        prov._create_chat_session = _fake_sess
        prov._solve_pow_challenge = _fake_pow

        content_parts = []
        reasoning_parts = []
        usage = None
        async for ch in prov.stream_chat({
            "model": "deepseek-v4-pro",
            "messages": [{"role": "user", "content": "news"}],
            "thinking_enabled": True,
            "search_enabled": True,
        }):
            d = ch.get("choices", [{}])[0].get("delta", {})
            if d.get("content"):
                content_parts.append(d["content"])
            if d.get("reasoning_content"):
                reasoning_parts.append(d["reasoning_content"])
            if ch.get("usage"):
                usage = ch["usage"]

        full_content = "".join(content_parts)
        full_reasoning = "".join(reasoning_parts)

        assert "Found 27 web pages" not in full_content
        assert "Found 27 web pages" not in full_reasoning
        assert "[reference:" not in full_content
        assert full_content == "Hello..\n\nDone"
        assert full_reasoning == "Step 1.\n\nStep 2."
        assert usage is not None
        assert usage["prompt_tokens"] == 14175
        assert usage["prompt_tokens_details"]["cached_tokens"] == 6784
        assert usage["completion_tokens"] == 2044
        assert usage["total_tokens"] == 16219

    asyncio.run(_run())


def test_deepseek_web_no_synthetic_thinking_variants_in_catalog():
    """DeepSeek Web only has boolean thinking_enabled, so manager must not fabricate -low/-medium/-high/-xhigh tiers."""
    from agy_proxy.providers.manager import ExternalProviderManager
    from agy_proxy.providers.models import ExternalModelConfig

    mgr = ExternalProviderManager.__new__(ExternalProviderManager)
    mgr.providers = {
        "deepseek-web": ExternalProviderConfig(
            id="deepseek-web",
            name="DeepSeek Web",
            provider_type="deepseek_web",
            base_url="https://chat.deepseek.com/api/v0",
            api_key="tok",
            enabled=True,
            models=[
                ExternalModelConfig(id="deepseek-flash", display_name="DeepSeek-V4.1-Flash", supports_thinking=False, enabled=True),
                ExternalModelConfig(id="deepseek-v4-pro", display_name="DeepSeek-V4-Pro", supports_thinking=True, enabled=True),
            ],
        )
    }
    catalog = mgr.get_all_active_models(include_thinking_variants=True)
    ids = [m["id"] for m in catalog]
    assert ids == ["deepseek-web/deepseek-flash", "deepseek-web/deepseek-v4-pro"]








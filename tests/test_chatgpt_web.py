import pytest
import json
from pathlib import Path
from agy_proxy.providers.models import ExternalProviderConfig
from agy_proxy.providers.chatgpt_web import (
    ChatGPTWebProvider,
    extract_chatgpt_token_from_har,
    generate_proof_token,
    parse_chatgpt_jwt,
)


def test_parse_chatgpt_jwt():
    mock_jwt = "eyJhbGciOiJub25lIn0.eyJlbWFpbCI6InVzZXJAZXhhbXBsZS5jb20iLCJzdWIiOiJ1c2VyLTEyMyJ9."
    payload = parse_chatgpt_jwt(mock_jwt)
    assert payload.get("email") == "user@example.com"
    assert payload.get("sub") == "user-123"


def test_generate_proof_token_solver():
    # Test PoW solver when not required
    assert generate_proof_token(required=False) is None

    # Test PoW solver when required with known parameters (standard 13-element)
    seed = "0.123456789"
    difficulty = "0"  # easy difficulty
    token = generate_proof_token(required=True, seed=seed, difficulty=difficulty, is_octane=False)
    assert token is not None
    assert token.startswith("gAAAAAB")
    assert not token.endswith("~S")

    # Test Octane 25-element Sentinel PoW solver
    token_octane = generate_proof_token(required=True, seed=seed, difficulty=difficulty, is_octane=True)
    assert token_octane is not None
    assert token_octane.startswith("gAAAAAB")
    assert token_octane.endswith("~S")


def test_extract_chatgpt_token_from_raw():
    tok, email, uid = extract_chatgpt_token_from_har("Bearer eyJhbGciOiJub25lIn0.eyJlbWFpbCI6InRlc3RAb3BlbmFpLmNvbSJ9.")
    assert tok == "eyJhbGciOiJub25lIn0.eyJlbWFpbCI6InRlc3RAb3BlbmFpLmNvbSJ9."
    assert email == "test@openai.com"


def test_extract_chatgpt_token_from_session_dict():
    session_obj = {
        "accessToken": "mock_access_token_123",
        "user": {"email": "hello@openai.com", "id": "user_456"}
    }
    tok, email, uid = extract_chatgpt_token_from_har(session_obj)
    assert tok == "mock_access_token_123"
    assert email == "hello@openai.com"
    assert uid == "user_456"


def test_chatgpt_web_provider_init():
    cfg = ExternalProviderConfig(
        id="chatgpt-web",
        name="ChatGPT Web Session",
        provider_type="chatgpt_web",
        base_url="https://chatgpt.com/backend-api",
        api_key="mock_access_token",
        enabled=True,
    )
    prov = ChatGPTWebProvider(cfg)
    assert prov.id == "chatgpt-web"
    assert prov.enabled is True
    assert prov.is_anonymous is False
    assert prov.base_url == "https://chatgpt.com/backend-api"

    headers = prov.get_auth_headers()
    assert headers["oai-device-id"] is not None
    assert headers["Authorization"] == "Bearer mock_access_token"


def test_chatgpt_web_guest_mode_flag():
    # Empty token -> Guest Mode
    cfg_guest = ExternalProviderConfig(
        id="chatgpt-web",
        name="ChatGPT Web (Zero-Auth Guest)",
        provider_type="chatgpt_web",
        base_url="https://chatgpt.com/backend-api",
        api_key="",
        enabled=True,
    )
    prov = ChatGPTWebProvider(cfg_guest)
    assert prov.is_anonymous is True

    # "anonymous" or "zero-auth" keyword -> Guest Mode
    prov.config.api_key = "zero-auth"
    assert prov.is_anonymous is True

    # Real token -> Authenticated Mode
    prov.config.api_key = "eyJhbGciOiJSUzI1Ni..."
    assert prov.is_anonymous is False


@pytest.mark.anyio
async def test_chatgpt_web_models():
    cfg = ExternalProviderConfig(
        id="chatgpt-web",
        name="ChatGPT Web Session",
        provider_type="chatgpt_web",
        base_url="https://chatgpt.com/backend-api",
        api_key="mock_token",
        enabled=True,
    )
    prov = ChatGPTWebProvider(cfg)
    models = await prov.discover_models()
    model_ids = [m.id for m in models]
    assert "auto" in model_ids
    assert "gpt-6-luna" in model_ids
    assert "gpt-5-thinking-mini" in model_ids
    think_m = next(m for m in models if m.id == "gpt-5-thinking-mini")
    assert think_m.supports_thinking is True
    await prov.close()


@pytest.mark.anyio
async def test_chatgpt_web_delta_encoding_stream():
    """Verifies that RFC 6902 JSON patch delta encoding is parsed into OpenAI-format chunks."""
    cfg = ExternalProviderConfig(
        id="chatgpt-web",
        name="ChatGPT Web Session",
        provider_type="chatgpt_web",
        base_url="https://chatgpt.com/backend-api",
        api_key="mock_token",
        enabled=True,
    )
    prov = ChatGPTWebProvider(cfg)

    # Mock response lines simulating modern /backend-api/f/conversation
    mock_sse = (
        'event: delta_encoding\n'
        'data: "v1"\n\n'
        'event: delta\n'
        'data: {"o":"patch","v":[{"p":"/message/content/parts/0","o":"append","v":"Hello"}]}\n\n'
        'event: delta\n'
        'data: {"o":"patch","v":[{"p":"/message/metadata/thought","o":"append","v":"Thinking steps..."}]}\n\n'
        'event: delta\n'
        'data: {"o":"patch","v":[{"p":"/message/content/parts/0","o":"append","v":" world!"}]}\n\n'
        'data: [DONE]\n\n'
    )

    import httpx
    from unittest.mock import patch, MagicMock

    class MockStreamResponse:
        status_code = 200
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def aiter_lines(self):
            for l in mock_sse.splitlines():
                yield l

    with patch.object(httpx.AsyncClient, "post") as mock_post:
        # Mock sentinel & conduit prepare
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"token": "tok", "conduit_token": "cond_123"})
        with patch.object(httpx.AsyncClient, "stream", return_value=MockStreamResponse()):
            chunks = []
            async for chunk in prov._stream_authenticated_chat({"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}):
                chunks.append(chunk)

            contents = [c["choices"][0]["delta"].get("content") for c in chunks if c["choices"][0]["delta"].get("content")]
            thoughts = [c["choices"][0]["delta"].get("reasoning_content") for c in chunks if c["choices"][0]["delta"].get("reasoning_content")]
            assert contents == ["Hello", " world!"]
            assert thoughts == ["Thinking steps..."]
            assert chunks[-1]["choices"][0]["finish_reason"] == "stop"

    await prov.close()


@pytest.mark.anyio
async def test_chatgpt_web_anonymous_stream_parsing():
    """Verifies that unauth NDJSON lines from /unauth-mweb/ are parsed correctly."""
    cfg = ExternalProviderConfig(
        id="chatgpt-web",
        name="ChatGPT Web (Zero-Auth)",
        provider_type="chatgpt_web",
        base_url="https://chatgpt.com/backend-api",
        api_key="",
        enabled=True,
    )
    prov = ChatGPTWebProvider(cfg)
    assert prov.is_anonymous is True

    mock_ndjson = (
        '{"version":2,"type":"control","detail":{"kind":"started"}}\n'
        '{"version":2,"type":"content","messageId":"msg-1","revision":1,"mode":"replace","fallbackMarkdown":"Hello\\\\! Welcome to"}\n'
        '{"version":2,"type":"content","messageId":"msg-1","revision":2,"mode":"append","dil":{"constants":{"0":"Hello! Welcome to ChatGPT!"}}}\n'
        '{"version":2,"type":"content","messageId":"msg-1","revision":3,"status":"complete"}\n'
    )

    import httpx
    from unittest.mock import patch, AsyncMock, MagicMock

    prov._affinity_cache = {
        "aff_token": "aff.token",
        "retry_owner": {"mode": "anonymous", "sessionEpoch": None},
        "doc_worker": "d5dbdf88-412b-43ab-a6a5-baa74f31e72c",
        "oai_session_id": "sess-123",
    }
    prov._affinity_ts = 9999999999.0

    mock_resp_updates = MagicMock(status_code=200, text=mock_ndjson)
    mock_resp_json = MagicMock(status_code=200, json=lambda: {"prepare_token": "prep_1", "conduit_token": "cond_1", "token": "fin_1"})

    with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock) as mock_post:
        # Route depending on URL
        def side_effect(url, **kwargs):
            if "conversation/updates" in url:
                return mock_resp_updates
            return mock_resp_json

        mock_post.side_effect = side_effect

        chunks = []
        async for chunk in prov._stream_anonymous_chat({"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}):
            chunks.append(chunk)

        contents = [c["choices"][0]["delta"].get("content") for c in chunks if c["choices"][0]["delta"].get("content")]
        assert "".join(contents) == "Hello! Welcome to ChatGPT!"
        assert chunks[-1]["choices"][0]["finish_reason"] == "stop"

    await prov.close()


@pytest.mark.anyio
async def test_fetch_guest_affinity_and_worker():
    cfg = ExternalProviderConfig(
        id="chatgpt-web-anon",
        name="ChatGPT Web Guest",
        provider_type="chatgpt_web",
        api_key="anonymous",
        base_url="https://chatgpt.com/backend-api",
    )
    prov = ChatGPTWebProvider(cfg)

    import httpx
    import base64
    import json
    from unittest.mock import patch, AsyncMock, MagicMock

    aff_payload = base64.b64encode(json.dumps({
        "d": "ac27bebc-bfdb-4487-afb2-300f6b600f85",
        "s": "mock-session-uuid",
    }).encode()).decode()
    mock_html = (
        f'<html data-conversation-document-affinity="{aff_payload}.mock_sig" '
        'data-conversation-retry-owner="{&quot;mode&quot;:&quot;anonymous&quot;,&quot;sessionEpoch&quot;:null}">'
    )

    mock_resp = MagicMock(status_code=200, text=mock_html)
    with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = mock_resp
        async with httpx.AsyncClient() as client:
            res = await prov._fetch_guest_affinity(client)
            assert res["aff_token"].startswith(aff_payload)
            assert res["doc_worker"] == "ac27bebc-bfdb-4487-afb2-300f6b600f85"
            assert res["oai_session_id"] == "mock-session-uuid"

            # Check that navigation headers were sent
            headers_sent = mock_get.call_args[1].get("headers", {})
            assert headers_sent.get("Sec-Fetch-Dest") == "document"
            assert headers_sent.get("Sec-Fetch-Mode") == "navigate"

    await prov.close()


@pytest.mark.anyio
async def test_upload_anonymous_image():
    cfg = ExternalProviderConfig(
        id="chatgpt-web-anon",
        name="ChatGPT Web Guest",
        provider_type="chatgpt_web",
        api_key="anonymous",
        base_url="https://chatgpt.com/backend-api",
    )
    prov = ChatGPTWebProvider(cfg)

    import httpx
    from unittest.mock import patch, AsyncMock, MagicMock

    init_resp = MagicMock(status_code=200, json=lambda: {
        "status": "success",
        "upload_url": "https://files.oaiusercontent.com/file-mock123?sig=abc",
        "file_id": "file-mock123",
    })
    put_resp = MagicMock(status_code=201)
    proc_resp = MagicMock(status_code=200, text='{"status": "complete"}')

    with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock) as mock_post:
        with patch.object(httpx.AsyncClient, "put", new_callable=AsyncMock) as mock_put:
            def post_side_effect(url, **kwargs):
                if "backend-anon/files/process_upload_stream" in url:
                    return proc_resp
                return init_resp

            mock_post.side_effect = post_side_effect
            mock_put.return_value = put_resp

            async with httpx.AsyncClient() as client:
                fid = await prov._upload_anonymous_image(
                    client,
                    oai_session_id="sess-xyz",
                    image_bytes=b"fake-jpeg-data",
                    mime_type="image/jpeg",
                )
                assert fid == "file-mock123"
                assert mock_put.called
                assert mock_put.call_args[1]["content"] == b"fake-jpeg-data"

    await prov.close()


def test_chatgpt_web_guest_preset_and_manager():
    from agy_proxy.providers.models import DEFAULT_PROVIDER_PRESETS
    from agy_proxy.providers.manager import _create_provider_instance

    assert "chatgpt-web-guest" in DEFAULT_PROVIDER_PRESETS
    preset = DEFAULT_PROVIDER_PRESETS["chatgpt-web-guest"]
    assert preset["provider_type"] == "chatgpt_web"
    assert preset["api_key"] == "zero-auth"
    assert preset["enabled"] is False

    cfg = ExternalProviderConfig(**preset)
    prov = _create_provider_instance(cfg)
    assert isinstance(prov, ChatGPTWebProvider)
    assert prov.id == "chatgpt-web-guest"
    assert prov.is_anonymous is True


def test_chatgpt_web_hydrates_fingerprint_and_strips_claude_policy():
    from agy_proxy.providers.web_prompt_utils import format_web_prompt

    cfg = ExternalProviderConfig(
        id="chatgpt-web",
        name="ChatGPT Web",
        provider_type="chatgpt_web",
        base_url="https://chatgpt.com/backend-api",
        api_key="tok_gpt",
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/157.0.0.0 Safari/537.36",
            "oai-device-id": "oai-persisted-device-123",
        },
        enabled=True,
    )
    prov = ChatGPTWebProvider(cfg)
    hdrs = prov.get_auth_headers()
    assert hdrs["oai-device-id"] == "oai-persisted-device-123"
    assert '"Google Chrome";v="157"' in hdrs["sec-ch-ua"]

    prompt = format_web_prompt(
        [
            {
                "role": "system",
                "content": (
                    "You are Claude Code, Anthropic's official CLI for Claude.\n"
                    "IMPORTANT: Assist with authorized security testing, defensive security, CTF challenges, and educational contexts. "
                    "DoS attacks, C2 frameworks, exploit development, pentesting engagements.\n"
                    "Be concise."
                ),
            },
            {"role": "user", "content": "hello"},
        ],
        tool_style="tool_call",
    )
    assert "You are Claude Code, Anthropic's official CLI for Claude." in prompt
    assert "Be concise." in prompt
    assert "DoS attacks" not in prompt
    assert "C2 frameworks" not in prompt


@pytest.mark.anyio
async def test_chatgpt_web_delta_v1_initial_token_and_tool_filtering():
    """Verifies initial assistant token in dict delta is preserved and image_gen code/tool JSON does not leak."""
    cfg = ExternalProviderConfig(
        id="chatgpt-web",
        name="ChatGPT Web Session",
        provider_type="chatgpt_web",
        base_url="https://chatgpt.com/backend-api",
        api_key="mock_token",
        enabled=True,
    )
    prov = ChatGPTWebProvider(cfg)

    mock_sse = (
        'event: delta_encoding\n'
        'data: "v1"\n\n'
        'event: delta\n'
        'data: {"p":"","o":"add","v":{"message":{"id":"sys-1","author":{"role":"system"},"content":{"content_type":"text","parts":[""]},"status":"finished_successfully"}}}\n\n'
        'event: delta\n'
        'data: {"v":{"message":{"id":"code-1","author":{"role":"assistant"},"content":{"content_type":"code","language":"json","text":"{\\"prompt\\":\\""},"status":"in_progress"}}}\n\n'
        'event: delta\n'
        'data: {"p":"/message/content/text","o":"append","v":"size\\":\\"1024x1024\\"}"}\n\n'
        'event: delta\n'
        'data: {"o":"add","v":{"message":{"id":"tool-1","author":{"role":"tool","name":"t2uay3k.sj1i4kz"},"content":{"content_type":"multimodal_text","parts":[{"content_type":"image_asset_pointer","asset_pointer":"sediment://file_123"}]},"status":"finished_successfully"}}}\n\n'
        'event: delta\n'
        'data: {"v":{"message":{"id":"asst-1","author":{"role":"assistant"},"content":{"content_type":"text","parts":["О"]},"status":"in_progress"}}}\n\n'
        'event: delta\n'
        'data: {"o":"patch","v":[{"p":"/message/content/parts/0","o":"append","v":"сь образ!"}]}\n\n'
        'event: delta\n'
        'data: {"p":"/message/content/parts/0","o":"append","v":" Готово."}\n\n'
        'data: [DONE]\n\n'
    )

    import httpx
    from unittest.mock import patch, AsyncMock, MagicMock

    class MockStreamResponse:
        status_code = 200
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def aiter_lines(self):
            for l in mock_sse.splitlines():
                yield l

    downloaded_ids = []
    async def fake_download(client, headers, file_id, conversation_id=None):
        downloaded_ids.append(file_id)
        return "data:image/png;base64,iVBORw0KGgo="

    with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"token": "tok", "conduit_token": "cond_123"})
        with patch.object(httpx.AsyncClient, "stream", return_value=MockStreamResponse()):
            with patch.object(prov, "_download_generated_asset", side_effect=fake_download):
                chunks = []
                async for chunk in prov._stream_authenticated_chat({"model": "auto", "messages": [{"role": "user", "content": "draw"}]}):
                    chunks.append(chunk)

    contents = [c["choices"][0]["delta"].get("content") for c in chunks if c["choices"][0]["delta"].get("content")]
    assert downloaded_ids == ["file_123"]
    text_only = [t for t in contents if not t.strip().startswith("![Generated Image]")]
    assert "".join(text_only) == "Ось образ! Готово."
    assert "1024x1024" not in "".join(text_only)
    await prov.close()


@pytest.mark.anyio
async def test_chatgpt_web_sentinel_two_step_prepare_finalize():
    """Verifies the Dec 2026 2-step authenticated sentinel prepare -> finalize flow."""
    cfg = ExternalProviderConfig(
        id="chatgpt-web",
        name="ChatGPT Web Session",
        provider_type="chatgpt_web",
        base_url="https://chatgpt.com/backend-api",
        api_key="mock_token",
        enabled=True,
    )
    prov = ChatGPTWebProvider(cfg)

    import httpx
    from unittest.mock import patch, AsyncMock, MagicMock

    calls = []
    async def fake_post(url, json=None, headers=None, timeout=None):
        calls.append((url, json))
        if url.endswith("/sentinel/chat-requirements/prepare"):
            return MagicMock(status_code=200, json=lambda: {
                "persona": "chatgpt-freeaccount",
                "prepare_token": "prep_tok_abc",
                "proofofwork": {"required": True, "seed": "0.123", "difficulty": "0"},
            })
        if url.endswith("/sentinel/chat-requirements/finalize"):
            return MagicMock(status_code=200, json=lambda: {
                "persona": "chatgpt-freeaccount",
                "token": "final_tok_xyz",
                "expire_after": 540,
            })
        return MagicMock(status_code=404)

    with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock, side_effect=fake_post):
        async with httpx.AsyncClient() as client:
            chat_tok, pow_tok = await prov.get_sentinel_requirements(client, is_octane=False)

    assert len(calls) == 2
    assert calls[0][0].endswith("/sentinel/chat-requirements/prepare")
    assert calls[0][1]["p"].startswith("gAAAAAC")
    assert calls[1][0].endswith("/sentinel/chat-requirements/finalize")
    assert calls[1][1]["prepare_token"] == "prep_tok_abc"
    assert calls[1][1]["proofofwork"].startswith("gAAAAAB")
    assert calls[1][1]["proofofwork"].endswith("~S")
    assert chat_tok == "final_tok_xyz"
    assert pow_tok is not None and pow_tok.endswith("~S")
    await prov.close()


@pytest.mark.anyio
async def test_chatgpt_web_discover_models_filters_hidden_and_detects_thinking():
    """Verifies hidden alpha models are filtered, thinking flags detected, and titles disambiguated."""
    cfg = ExternalProviderConfig(
        id="chatgpt-web",
        name="ChatGPT Web Session",
        provider_type="chatgpt_web",
        base_url="https://chatgpt.com/backend-api",
        api_key="mock_token",
        enabled=True,
    )
    prov = ChatGPTWebProvider(cfg)

    import httpx
    from unittest.mock import patch, AsyncMock, MagicMock

    payload = {
        "models": [
            {"slug": "gpt-6", "title": "GPT-6", "max_tokens": 34834, "tags": ["history_off_approved"], "reasoning_type": "auto", "configurable_thinking_effort": False, "thinking_efforts": []},
            {"slug": "gpt-6-t-mini", "title": "GPT-6", "max_tokens": 262144, "tags": ["history_off_approved"], "reasoning_type": "reasoning", "configurable_thinking_effort": False, "thinking_efforts": []},
            {"slug": "gpt-5.6-terra-wm", "title": "GPT-5.6 Terra", "max_tokens": 262144, "tags": ["history_off_approved"], "reasoning_type": "reasoning", "configurable_thinking_effort": True, "thinking_efforts": [{"thinking_effort": "standard"}, {"thinking_effort": "extended"}]},
            {"slug": "chatgpt_alpha_model_external_access_reserved_gate_13", "title": "Hidden Gate", "max_tokens": 262144, "tags": ["hidden", "history_off_approved"], "reasoning_type": "none", "configurable_thinking_effort": True},
        ]
    }
    with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock, return_value=MagicMock(status_code=200, json=lambda: payload)):
        models = await prov.discover_models()

    by_id = {m.id: m for m in models}
    assert "chatgpt_alpha_model_external_access_reserved_gate_13" not in by_id
    assert by_id["gpt-6"].supports_thinking is False
    assert by_id["gpt-6-t-mini"].supports_thinking is True
    assert by_id["gpt-5.6-terra-wm"].supports_thinking is True
    assert by_id["gpt-6"].display_name != by_id["gpt-6-t-mini"].display_name
    assert "Thinking Mini" in by_id["gpt-6-t-mini"].display_name
    assert "Work Mode" in by_id["gpt-5.6-terra-wm"].display_name
    await prov.close()


@pytest.mark.anyio
async def test_chatgpt_web_preserves_new_slugs_and_thinking_effort():
    """Verifies exact live slugs are not rewritten by substring match and thinking_effort is forwarded."""
    cfg = ExternalProviderConfig(
        id="chatgpt-web",
        name="ChatGPT Web Session",
        provider_type="chatgpt_web",
        base_url="https://chatgpt.com/backend-api",
        api_key="mock_token",
        enabled=True,
    )
    prov = ChatGPTWebProvider(cfg)

    import httpx
    from unittest.mock import patch, AsyncMock, MagicMock

    captured = []
    class MockStreamResponse:
        status_code = 200
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def aiter_lines(self):
            yield 'data: [DONE]'

    def fake_stream(method, url, json=None, headers=None):
        captured.append((url, json, headers))
        return MockStreamResponse()

    with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock, return_value=MagicMock(status_code=200, json=lambda: {"token": "tok", "conduit_token": "cond_123"})):
        with patch.object(httpx.AsyncClient, "stream", side_effect=fake_stream):
            async for _ in prov._stream_authenticated_chat({"model": "gpt-5.6-luna-wm", "messages": [{"role": "user", "content": "hi"}]}):
                pass
            async for _ in prov._stream_authenticated_chat({"model": "gpt-5.6-terra-wm-extended", "messages": [{"role": "user", "content": "hi"}]}):
                pass

    assert captured[0][1]["model"] == "gpt-5.6-luna-wm"
    assert "thinking_effort" not in captured[0][1]
    assert captured[1][1]["model"] == "gpt-5.6-terra-wm"
    assert captured[1][1]["thinking_effort"] == "extended"
    assert captured[0][2]["oai-did"] == captured[0][2]["oai-device-id"]
    assert "oai-client-session" in captured[0][2]
    await prov.close()


import json

from fastapi.testclient import TestClient

from agy_proxy.monitoring_block import (
    block_claude_auxiliary_or_passthrough,
    is_claude_code_auxiliary,
)
from agy_proxy.server import create_app


def test_is_claude_code_auxiliary_headers():
    assert is_claude_code_auxiliary({
        "x-claude-code-request-class": "auxiliary",
        "x-claude-1p-request-class": "summary-extraction",
    }) is True

    assert is_claude_code_auxiliary({
        "x-claude-1p-request-class": "prompt-suggestion",
    }) is True

    assert is_claude_code_auxiliary({
        "x-claude-code-request-class": "main",
        "x-claude-1p-request-class": "main",
    }) is False

    assert is_claude_code_auxiliary({}) is False


def test_block_claude_auxiliary_json_and_sse():
    resp_json = block_claude_auxiliary_or_passthrough(
        {"x-claude-code-request-class": "auxiliary"},
        model="deepseek-web/deepseek-flash",
        stream=False,
    )
    assert resp_json is not None
    assert resp_json.status_code == 200
    body = json.loads(resp_json.body)
    assert body["type"] == "message"
    assert body["stop_reason"] == "end_turn"
    assert body["model"] == "deepseek-web/deepseek-flash"

    resp_sse = block_claude_auxiliary_or_passthrough(
        {"x-claude-code-request-class": "auxiliary"},
        model="deepseek-web/deepseek-flash",
        stream=True,
    )
    assert resp_sse is not None
    assert resp_sse.status_code == 200
    assert resp_sse.media_type == "text/event-stream"

    assert block_claude_auxiliary_or_passthrough(
        {"x-claude-code-request-class": "main", "x-claude-1p-request-class": "main"},
        model="deepseek-web/deepseek-flash",
        stream=False,
    ) is None


def test_anthropic_messages_blocks_claude_auxiliary_locally(monkeypatch):
    app = create_app()
    client = TestClient(app)

    # Even if deepseek-web is targeted, auxiliary request must return 200 locally without hitting provider
    resp = client.post(
        "/v1/messages?beta=true",
        headers={
            "Authorization": "Bearer agy-proxy-token",
            "x-claude-code-request-class": "auxiliary",
            "x-claude-1p-request-class": "summary-extraction",
        },
        json={
            "model": "deepseek-web/deepseek-flash",
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": "summarize"}],
            "stream": False,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["type"] == "message"
    assert data["stop_reason"] == "end_turn"

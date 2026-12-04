"""Tests for Mistral Web provider parsing and model resolution."""

from __future__ import annotations

from agy_proxy.providers.mistral_web import (
    MistralWebProvider,
    extract_mistral_patch_deltas,
    parse_mistral_web_line,
)
from agy_proxy.providers.models import DEFAULT_PROVIDER_PRESETS, ExternalProviderConfig


def test_parse_mistral_web_line():
    assert parse_mistral_web_line("") is None
    assert parse_mistral_web_line("15:{\"type\":\"ping\"}") == {"type": "ping"}
    assert parse_mistral_web_line("{\"type\":\"message\",\"patches\":[]}") == {
        "type": "message",
        "patches": [],
    }
    assert parse_mistral_web_line("not-json") is None


def test_extract_mistral_patch_deltas():
    frame = {
        "json": {
            "type": "message",
            "patches": [
                {
                    "op": "replace",
                    "path": "/contentChunks",
                    "value": [
                        {"type": "thinking", "thinking": [{"text": "Let me think."}]},
                        {"type": "text", "text": "Hello"},
                    ],
                },
                {"op": "append", "path": "/contentChunks/1/text", "value": " world"},
                {"op": "append", "path": "/contentChunks/0/thinking/0/text", "value": " Done."},
            ],
        }
    }
    deltas = extract_mistral_patch_deltas(frame)
    assert deltas == [
        ("thinking", "Let me think."),
        ("text", "Hello"),
        ("text", " world"),
        ("thinking", " Done."),
    ]


def test_mistral_web_model_resolution_and_presets():
    preset = DEFAULT_PROVIDER_PRESETS["mistral-web"]
    assert preset["name"] == "Mistral (Web)"
    model_ids = [m["id"] for m in preset["models"]]
    assert model_ids == [
        "glm-5.3-flash",
        "glm-5.3-flash-thinking",
        "glm-5.3-flash-code",
        "glm-5.3",
        "mistral-large-4",
    ]
    for m in preset["models"]:
        assert "free" not in m["display_name"].lower()

    cfg = ExternalProviderConfig(**preset)
    prov = MistralWebProvider(cfg)
    assert prov._resolve_model_params("glm-5.3-flash") == ("zai-glm-5-3-flash-vibe-free", "low", "work")
    assert prov._resolve_model_params("glm-5.3-flash-thinking") == ("zai-glm-5-3-flash-vibe-free", "high", "work")
    assert prov._resolve_model_params("glm-5.3-flash-code") == ("zai-glm-5-3-flash-vibe-free", "low", "code")
    assert prov._resolve_model_params("glm-5.3") == ("zai-glm-5-3", "low", "work")
    assert prov._resolve_model_params("mistral-large-4") == ("mistral-large-4-0", "medium", "work")
    # Backward-compatible aliases
    assert prov._resolve_model_params("vibe-free") == ("zai-glm-5-3-flash-vibe-free", "low", "work")
    assert prov._resolve_model_params("vibe-code-thinking") == ("zai-glm-5-3-flash-vibe-free", "high", "code")

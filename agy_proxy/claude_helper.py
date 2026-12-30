"""
Helper utilities for setting up, managing, and restoring Claude Code CLI configuration.
Configures ~/.claude/settings.json with Antigravity Proxy environment variables
to permanently resolve 'Not logged in' issues across both foreground and background daemon tasks.
"""

import json
import logging
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("agy_proxy.claude_helper")


CLAUDE_RECOMMENDED_MODELS: dict[str, dict[str, str]] = {
    # ── Antigravity Gemini 4 Neon, Argon, Hydrogen & Carbon (CloudCode API) ──
    "gemini-4-neon-high": {
        "displayName": "Gemini 4 Neon (High Reasoning)",
        "description": "Google Antigravity Flagship Model (1M Context)",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "gemini-4-neon-medium": {
        "displayName": "Gemini 4 Neon (Medium Reasoning)",
        "description": "Google Antigravity Balanced Flagship Model",
        "effortLevel": "medium",
        "behavesAs": "claude-opus-4-6",
    },
    "gemini-4-neon-low": {
        "displayName": "Gemini 4 Neon (Low Reasoning)",
        "description": "Google Antigravity Fast Flagship Model",
        "effortLevel": "low",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-4-neon": {
        "displayName": "Gemini 4 Neon",
        "description": "Google Antigravity Flagship Model (1M Context)",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "gemini-4-argon-high": {
        "displayName": "Gemini 4 Argon (High Reasoning)",
        "description": "Google Argon AI Pro CloudCode Flagship (1M Context)",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "gemini-4-argon-medium": {
        "displayName": "Gemini 4 Argon (Medium Reasoning)",
        "description": "Google Argon AI Pro Balanced Flagship Model",
        "effortLevel": "medium",
        "behavesAs": "claude-opus-4-6",
    },
    "gemini-4-argon-low": {
        "displayName": "Gemini 4 Argon (Low Reasoning)",
        "description": "Google Argon AI Pro Fast Flagship Model",
        "effortLevel": "low",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-4-argon": {
        "displayName": "Gemini 4 Argon",
        "description": "Google Argon AI Pro CloudCode Flagship (1M Context)",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "gemini-4-hydrogen-high": {
        "displayName": "Gemini 4 Hydrogen (High Reasoning)",
        "description": "Google CloudCode Model with 256k Output Tokens",
        "effortLevel": "high",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-4-hydrogen-medium": {
        "displayName": "Gemini 4 Hydrogen (Medium Reasoning)",
        "description": "Google CloudCode Model with 256k Output Tokens",
        "effortLevel": "medium",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-4-hydrogen-low": {
        "displayName": "Gemini 4 Hydrogen (Low Reasoning)",
        "description": "Google CloudCode Model with 256k Output Tokens",
        "effortLevel": "low",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-4-hydrogen": {
        "displayName": "Gemini 4 Hydrogen",
        "description": "Google CloudCode Model with 256k Output Tokens",
        "effortLevel": "high",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-4-carbon-high": {
        "displayName": "Gemini 4 Carbon (High Reasoning)",
        "description": "Google Next-Gen Experimental Model",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "gemini-4-carbon-medium": {
        "displayName": "Gemini 4 Carbon (Medium Reasoning)",
        "description": "Google Next-Gen Experimental Model",
        "effortLevel": "medium",
        "behavesAs": "claude-opus-4-6",
    },
    "gemini-4-carbon": {
        "displayName": "Gemini 4 Carbon",
        "description": "Google Next-Gen Experimental Model",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "gpt-oss-120b-medium": {
        "displayName": "GPT-OSS 120B (Medium)",
        "description": "Google CloudCode Open-Weights Model",
        "effortLevel": "medium",
        "behavesAs": "claude-sonnet-4-6",
    },

    # ── Anthropic Claude 5.5 & 5.0 (Next-Gen Models) ──
    "claude-sonnet-5-5-high": {
        "displayName": "Claude Sonnet 5.5 (High Reasoning)",
        "description": "Anthropic Claude Sonnet 5.5 flagship hybrid model with extended thinking",
        "effortLevel": "high",
        "behavesAs": "claude-sonnet-4-6",
    },
    "claude-sonnet-5-5-medium": {
        "displayName": "Claude Sonnet 5.5 (Medium Reasoning)",
        "description": "Anthropic Claude Sonnet 5.5 with medium thinking depth",
        "effortLevel": "medium",
        "behavesAs": "claude-sonnet-4-6",
    },
    "claude-sonnet-5-5-low": {
        "displayName": "Claude Sonnet 5.5 (Low Reasoning)",
        "description": "Anthropic Claude Sonnet 5.5 with fast low reasoning",
        "effortLevel": "low",
        "behavesAs": "claude-sonnet-4-6",
    },
    "claude-sonnet-5-5": {
        "displayName": "Claude Sonnet 5.5",
        "description": "Anthropic Claude Sonnet 5.5 flagship hybrid model with 1M context native",
        "effortLevel": "high",
        "behavesAs": "claude-sonnet-4-6",
    },
    "claude-sonnet-5": {
        "displayName": "Claude Sonnet 5",
        "description": "Anthropic Claude Sonnet 5 next-generation flagship hybrid model ($2/M in, $10/M out)",
        "effortLevel": "high",
        "behavesAs": "claude-sonnet-4-6",
    },
    "claude-sonnet-5-high": {
        "displayName": "Claude Sonnet 5 (High Reasoning)",
        "description": "Anthropic Claude Sonnet 5 with deep thinking depth",
        "effortLevel": "high",
        "behavesAs": "claude-sonnet-4-6",
    },
    "claude-sonnet-5-medium": {
        "displayName": "Claude Sonnet 5 (Medium Reasoning)",
        "description": "Anthropic Claude Sonnet 5 with balanced reasoning depth",
        "effortLevel": "medium",
        "behavesAs": "claude-sonnet-4-6",
    },
    "claude-sonnet-5-low": {
        "displayName": "Claude Sonnet 5 (Low Reasoning)",
        "description": "Anthropic Claude Sonnet 5 with fast lightweight reasoning",
        "effortLevel": "low",
        "behavesAs": "claude-sonnet-4-6",
    },
    "claude-opus-5-5-high": {
        "displayName": "Claude Opus 5.5 (High Reasoning)",
        "description": "Anthropic Claude Opus 5.5 high-capability reasoning model with deep thinking",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "claude-opus-5-5-medium": {
        "displayName": "Claude Opus 5.5 (Medium Reasoning)",
        "description": "Anthropic Claude Opus 5.5 with medium thinking depth",
        "effortLevel": "medium",
        "behavesAs": "claude-opus-4-6",
    },
    "claude-opus-5-5-low": {
        "displayName": "Claude Opus 5.5 (Low Reasoning)",
        "description": "Anthropic Claude Opus 5.5 with fast low reasoning",
        "effortLevel": "low",
        "behavesAs": "claude-opus-4-6",
    },
    "claude-opus-5-5": {
        "displayName": "Claude Opus 5.5 (Thinking)",
        "description": "Anthropic Claude Opus 5.5 high-capability reasoning model with 1M context native",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "claude-opus-5": {
        "displayName": "Claude Opus 5 (Thinking)",
        "description": "Anthropic Claude Opus 5 high-capability frontier model ($5/M in, $25/M out)",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "claude-opus-5-high": {
        "displayName": "Claude Opus 5 (High Reasoning)",
        "description": "Anthropic Claude Opus 5 with deep thinking depth",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "claude-opus-5-medium": {
        "displayName": "Claude Opus 5 (Medium Reasoning)",
        "description": "Anthropic Claude Opus 5 with balanced reasoning depth",
        "effortLevel": "medium",
        "behavesAs": "claude-opus-4-6",
    },
    "claude-fable-5-2": {
        "displayName": "Claude Fable 5.2 (Deep Reasoning)",
        "description": "Anthropic specialized planning and autonomous execution model (Tier 3 Reasoning)",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "claude-fable-5": {
        "displayName": "Claude Fable 5",
        "description": "Anthropic next-generation autonomous planning model",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "claude-mythos-5": {
        "displayName": "Claude Mythos 5 (Frontier Intelligence)",
        "description": "Anthropic frontier flagship intelligence model (Tier 3 Reasoning)",
        "effortLevel": "max",
        "behavesAs": "claude-opus-4-6",
    },
    "claude-mythos-5-2": {
        "displayName": "Claude Mythos 5.2",
        "description": "Anthropic highest intelligence frontier model with 1M context native",
        "effortLevel": "max",
        "behavesAs": "claude-opus-4-6",
    },
    "claude-mythos-preview": {
        "displayName": "Claude Mythos Preview",
        "description": "Anthropic Claude Mythos next-generation preview model",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "opusplan": {
        "displayName": "OpusPlan (Opus 5.5 Plan + Sonnet 4.6 Exec)",
        "description": "Anthropic hybrid dual-model preset: Opus 5.5 for architectural planning, Sonnet 4.6 for coding",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "claude-haiku-5-5": {
        "displayName": "Claude Haiku 5.5",
        "description": "Anthropic ultra-low cost high-efficiency model with native 1M context ($0.10/M in, $0.50/M out)",
        "effortLevel": "low",
        "behavesAs": "claude-haiku-4-5",
    },
    "claude-haiku-5-5-thinking": {
        "displayName": "Claude Haiku 5.5 (Thinking)",
        "description": "Anthropic Claude Haiku 5.5 with adaptive reasoning effort",
        "effortLevel": "medium",
        "behavesAs": "claude-haiku-4-5",
    },
    "claude-sonnet-4-6": {
        "displayName": "Claude Sonnet 4.6 (Thinking)",
        "description": "Anthropic flagship hybrid model with extended thinking (Default 3P)",
        "effortLevel": "high",
        "behavesAs": "claude-sonnet-4-6",
    },
    "claude-sonnet-4-6-deepagent": {
        "displayName": "Claude Sonnet 4.6 (DeepAgent)",
        "description": "Anthropic Claude Sonnet 4.6 autonomous agent preset with 64k thinking budget",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "claude-opus-4-6-thinking": {
        "displayName": "Claude Opus 4.6 (Thinking)",
        "description": "Anthropic high-capability reasoning model with thinking",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "claude-opus-4-6-deepagent": {
        "displayName": "Claude Opus 4.6 (DeepAgent)",
        "description": "Anthropic Claude Opus 4.6 autonomous agent preset with 64k thinking budget",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "claude-3-7-sonnet": {
        "displayName": "Claude 3.7 Sonnet",
        "description": "Standard alias mapping to Claude Sonnet 4.6 with hybrid reasoning",
        "effortLevel": "high",
        "behavesAs": "claude-sonnet-4-6",
    },
    "claude-3-5-sonnet": {
        "displayName": "Claude 3.5 Sonnet",
        "description": "Standard alias mapping to Claude Sonnet 4.6",
        "effortLevel": "medium",
        "behavesAs": "claude-sonnet-4-6",
    },
    "claude-haiku-4-5": {
        "displayName": "Claude 4.5 Haiku",
        "description": "Anthropic Claude 4.5 Haiku ultra-fast lightweight model (Antigravity 3P)",
        "effortLevel": "low",
        "behavesAs": "claude-haiku-4-5",
    },
    "claude-haiku-4-5-thinking": {
        "displayName": "Claude 4.5 Haiku (Thinking)",
        "description": "Anthropic Claude 4.5 Haiku with hybrid reasoning (Antigravity 3P)",
        "effortLevel": "medium",
        "behavesAs": "claude-haiku-4-5",
    },
    "claude-4-5-haiku": {
        "displayName": "Claude 4.5 Haiku",
        "description": "Anthropic Claude 4.5 Haiku model alias",
        "effortLevel": "low",
        "behavesAs": "claude-haiku-4-5",
    },
    "claude-3-5-haiku": {
        "displayName": "Claude 3.5 Haiku",
        "description": "Ultra fast lightweight model alias mapping to Claude 4.5 Haiku",
        "effortLevel": "low",
        "behavesAs": "claude-haiku-4-5",
    },

    # ── Image Generation & Unlimited Tab Models ──
    "gemini-3.1-flash-image": {
        "displayName": "Gemini 3.1 Flash Image (Imagen 3)",
        "description": "Google multimodal image generation & synthesis model",
        "effortLevel": "medium",
        "behavesAs": "claude-sonnet-4-6",
    },
    "tab_flash_lite_preview": {
        "displayName": "Antigravity Tab (Flash Lite Preview)",
        "description": "Ultra-fast unlimited code completion & tab agent model",
        "effortLevel": "low",
        "behavesAs": "claude-haiku-4-5",
    },
    "tab_jump_flash_lite_preview": {
        "displayName": "Antigravity Tab Jump (Flash Lite Preview)",
        "description": "Ultra-fast code jump navigation & completion model",
        "effortLevel": "low",
        "behavesAs": "claude-haiku-4-5",
    },

    # ── Gemini 3.8 Flash & Additional CloudCode Models ──
    "gemini-3.8-flash-high": {
        "displayName": "Gemini 3.8 Flash (High Reasoning)",
        "description": "Google Flagship model with deep thinking & reasoning capabilities",
        "effortLevel": "high",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-3.8-flash-medium": {
        "displayName": "Gemini 3.8 Flash (Medium Reasoning)",
        "description": "Google Gemini 3.8 Flash with balanced reasoning depth",
        "effortLevel": "medium",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-3.8-flash-low": {
        "displayName": "Gemini 3.8 Flash (Low Reasoning)",
        "description": "Google Gemini 3.8 Flash with fast lightweight reasoning",
        "effortLevel": "low",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-3.8-flash-tiered": {
        "displayName": "Gemini 3.8 Flash (Tiered Reasoning)",
        "description": "Google Gemini 3.8 Flash with dynamic adaptive reasoning effort",
        "effortLevel": "high",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-3.8-flash-deepagent": {
        "displayName": "Gemini 3.8 Flash (DeepAgent Swarm)",
        "description": "Autonomous multi-agent swarm preset with 64k thinking budget",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "gemini-3.8-flash": {
        "displayName": "Gemini 3.8 Flash",
        "description": "Google Flagship model with thinking",
        "effortLevel": "high",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-3.5-flash-lite": {
        "displayName": "Gemini 3.5 Flash Lite",
        "description": "Ultra-fast lightweight high-efficiency coding model",
        "effortLevel": "low",
        "behavesAs": "claude-haiku-4-5",
    },
    "gemini-3.1-flash-lite": {
        "displayName": "Gemini 3.1 Flash Lite",
        "description": "Ultra-fast low-latency assistant model",
        "effortLevel": "low",
        "behavesAs": "claude-haiku-4-5",
    },
    "gemini-2.5-pro": {
        "displayName": "Gemini 2.5 Pro",
        "description": "Google multimodal complex reasoning powerhouse",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "gemini-2.5-flash": {
        "displayName": "Gemini 2.5 Flash",
        "description": "High speed multimodal flagship model",
        "effortLevel": "medium",
        "behavesAs": "claude-sonnet-4-6",
    },

    # ── Anthropic Compatibility Aliases (Claude Code Model Picker) ──
    "anthropic.gemini-4-hydrogen-high": {
        "displayName": "Gemini 4 Hydrogen (High Reasoning)",
        "description": "Google Gemini 4 Hydrogen Flagship Model (1M Context, All Tiers)",
        "effortLevel": "high",
        "behavesAs": "claude-sonnet-4-6",
    },
    "anthropic.gemini-4-neon-high": {
        "displayName": "Gemini 4 Neon (High Reasoning)",
        "description": "Google Antigravity Flagship Model (1M Context)",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "anthropic.gemini-4-argon-high": {
        "displayName": "Gemini 4 Argon (High Reasoning)",
        "description": "Google Argon AI Pro CloudCode Flagship (1M Context)",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "anthropic.gemini-3.8-flash-high": {
        "displayName": "Gemini 3.8 Flash (High Reasoning)",
        "description": "Google Flagship model with deep thinking & reasoning capabilities",
        "effortLevel": "high",
        "behavesAs": "claude-sonnet-4-6",
    },
    "anthropic.gemini-3.8-flash": {
        "displayName": "Gemini 3.8 Flash",
        "description": "Google Flagship model with thinking",
        "effortLevel": "high",
        "behavesAs": "claude-sonnet-4-6",
    },
    "anthropic.gemini-3.8-pro": {
        "displayName": "Gemini 3.8 Pro",
        "description": "Google Multimodal Complex Reasoning",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "anthropic.gemini-2.5-flash": {
        "displayName": "Gemini 2.5 Flash",
        "description": "High Speed Multimodal Model",
        "effortLevel": "medium",
        "behavesAs": "claude-sonnet-4-6",
    },
    "anthropic.gemini-2.5-pro": {
        "displayName": "Gemini 2.5 Pro",
        "description": "Google Multimodal Complex Reasoning",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "anthropic.gemini-4-argon-web-high": {
        "displayName": "Gemini 4 Argon (Web High)",
        "description": "Google Next-Gen Gemini 4 Argon Web model with extended thinking",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },

    # ── Gemini Web Models (gemini.google.com session) ──
    "gemini-4-argon-web-high": {
        "displayName": "Gemini 4 Argon (Web High)",
        "description": "Google Next-Gen Gemini 4 Argon via Gemini Web session (High Reasoning)",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "gemini-4-argon-web-medium": {
        "displayName": "Gemini 4 Argon (Web Medium)",
        "description": "Google Next-Gen Gemini 4 Argon via Gemini Web session (Medium Reasoning)",
        "effortLevel": "medium",
        "behavesAs": "claude-opus-4-6",
    },
    "gemini-4-argon-web-low": {
        "displayName": "Gemini 4 Argon (Web Low)",
        "description": "Google Next-Gen Gemini 4 Argon via Gemini Web session (Fast Low Reasoning)",
        "effortLevel": "low",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-4-argon-web-spark": {
        "displayName": "Gemini 4 Argon (Web Spark Agent)",
        "description": "Google Next-Gen Gemini 4 Argon autonomous agent preset with Spark tools",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "gemini-3.8-flash-web-high": {
        "displayName": "Gemini 3.8 Flash (Web High)",
        "description": "Google Gemini 3.8 Flash via Gemini Web session (High Reasoning)",
        "effortLevel": "high",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-3.8-flash-web-medium": {
        "displayName": "Gemini 3.8 Flash (Web Medium)",
        "description": "Google Gemini 3.8 Flash via Gemini Web session (Medium Reasoning)",
        "effortLevel": "medium",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-3.8-flash-web-low": {
        "displayName": "Gemini 3.8 Flash (Web Low)",
        "description": "Google Gemini 3.8 Flash via Gemini Web session (Low Reasoning)",
        "effortLevel": "low",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-3.8-flash-web-spark": {
        "displayName": "Gemini 3.8 Flash (Web Spark Agent)",
        "description": "Gemini 3.8 Flash autonomous agent preset with Spark Web execution",
        "effortLevel": "high",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-3.1-pro-web-high": {
        "displayName": "Gemini 3.1 Pro (Web High)",
        "description": "Google Gemini 3.1 Pro via Gemini Web session (High Reasoning)",
        "effortLevel": "high",
        "behavesAs": "claude-opus-4-6",
    },
    "gemini-3.1-pro-web-medium": {
        "displayName": "Gemini 3.1 Pro (Web Medium)",
        "description": "Google Gemini 3.1 Pro via Gemini Web session (Medium Reasoning)",
        "effortLevel": "medium",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-3.1-pro-web-low": {
        "displayName": "Gemini 3.1 Pro (Web Low)",
        "description": "Google Gemini 3.1 Pro via Gemini Web session (Low Reasoning)",
        "effortLevel": "low",
        "behavesAs": "claude-sonnet-4-6",
    },
    "gemini-3.5-flash-lite-web-high": {
        "displayName": "Gemini 3.5 Flash Lite (Web High)",
        "description": "Google Gemini 3.5 Flash Lite via Gemini Web session (High Reasoning)",
        "effortLevel": "high",
        "behavesAs": "claude-haiku-4-5",
    },
    "gemini-3.5-flash-lite-web-medium": {
        "displayName": "Gemini 3.5 Flash Lite (Web Medium)",
        "description": "Google Gemini 3.5 Flash Lite via Gemini Web session (Medium Reasoning)",
        "effortLevel": "medium",
        "behavesAs": "claude-haiku-4-5",
    },
    "gemini-3.5-flash-lite-web-low": {
        "displayName": "Gemini 3.5 Flash Lite (Web Low)",
        "description": "Google Gemini 3.5 Flash Lite via Gemini Web session (Low Reasoning)",
        "effortLevel": "low",
        "behavesAs": "claude-haiku-4-5",
    },
}


_NON_CHAT_MODEL_PREFIXES = (
    "tab_",
    "chat_",
    "lyria-",
    "veo-",
    "imagen-",
    "nano-banana",
    "gemini-robotics-",
    "text-embedding",
)

_NON_CHAT_MODEL_SUBSTRINGS = (
    "-tts",
    "_tts",
    "-transcribe",
    "-image",
    "-embedding",
    "nano-banana",
    "-disabled",
    "deep-research",
    "antigravity-preview",
)

# Priority ordering for native CloudCode models in Claude Code /model picker
_PRIORITY_CLOUDCODE_MODELS = [
    "gemini-4-neon-xhigh",
    "gemini-4-neon-high",
    "gemini-4-neon-medium",
    "gemini-4-neon-low",
    "gemini-4-neon",
    "gemini-4-argon-high",
    "gemini-4-argon-medium",
    "gemini-4-argon-low",
    "gemini-4-argon",
    "claude-opus-5-5-high",
    "claude-opus-5-5-medium",
    "claude-opus-5-5-low",
    "claude-sonnet-5-5-high",
    "claude-sonnet-5-5-medium",
    "claude-sonnet-5-5-low",
    "gemini-4-hydrogen-xhigh",
    "gemini-4-hydrogen-high",
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-low",
    "gemini-4-hydrogen",
    "gemini-4-carbon-high",
    "gemini-4-carbon-medium",
    "gemini-4-carbon-low",
    "gemini-4-carbon",
    "claude-opus-4-6-thinking",
    "claude-sonnet-4-6",
    "claude-haiku-4-5",
    "gemini-3.8-flash-high",
    "gemini-3.8-flash-medium",
    "gemini-3.8-flash-low",
    "gemini-3.8-flash-tiered",
    "gemini-3.8-flash",
    "gpt-oss-120b-medium",
    "gemini-pro-orchestrator-neon",
    "gemini-pro-orchestrator-g1-pro",
    "gemini-3.5-flash-lite",
    "gemini-3.1-pro-high",
    "gemini-3.1-pro-medium",
    "gemini-3.1-pro-low",
    "gemini-3.1-pro",
    "gemini-2.5-pro",
    "gemini-2.5-flash-thinking",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-3-flash",
    "gemini-3.1-flash-lite",
]

# Priority ordering for Gemini Web session models in Claude Code /model picker
_PRIORITY_WEB_MODELS = [
    "gemini-4-neon-web-xhigh",
    "gemini-4-neon-web-high",
    "gemini-4-neon-web-medium",
    "gemini-4-neon-web-low",
    "gemini-4-neon-web-spark",
    "gemini-4-neon-web",
    "gemini-helium-web-xhigh",
    "gemini-helium-web-high",
    "gemini-helium-web-medium",
    "gemini-helium-web-low",
    "gemini-helium-web-spark",
    "gemini-helium-web",
    "gemini-4-argon-web-high",
    "gemini-4-argon-web-medium",
    "gemini-4-argon-web-low",
    "gemini-4-argon-web-spark",
    "gemini-4-argon-web",
    "gemini-4-hydrogen-web-xhigh",
    "gemini-4-hydrogen-web-high",
    "gemini-4-hydrogen-web-medium",
    "gemini-4-hydrogen-web-low",
    "gemini-4-hydrogen-web-spark",
    "gemini-4-hydrogen-web",
    "gemini-4-carbon-web-high",
    "gemini-4-carbon-web-medium",
    "gemini-4-carbon-web-low",
    "gemini-4-carbon-web-spark",
    "gemini-4-carbon-web",
    "gemini-3.8-flash-web-high",
    "gemini-3.8-flash-web-medium",
    "gemini-3.8-flash-web-low",
    "gemini-3.8-flash-web-spark",
    "gemini-3.8-flash-web",
    "gemini-3.1-pro-web-high",
    "gemini-3.1-pro-web-medium",
    "gemini-3.1-pro-web-low",
    "gemini-3.1-pro-web",
    "gemini-3.5-flash-lite-web-high",
    "gemini-3.5-flash-lite-web-medium",
    "gemini-3.5-flash-lite-web-low",
    "gemini-3.5-flash-lite-web",
    "gemini-auto-web",
    "gemini-auto-web-spark",
]


def is_claude_code_compatible_model(model_id: str, info: dict[str, Any] | None = None) -> bool:
    """Returns True if a model is chat/agent-capable and active for Claude Code."""
    if not model_id or not isinstance(model_id, str):
        return False
    clean = model_id.strip()
    if not clean:
        return False
    # Never show anthropic.* duplicate alias rows in picker (they stay in availableModels allowlist)
    if clean.startswith("anthropic."):
        return False

    if isinstance(info, dict):
        if info.get("disabled") is True:
            return False
        if "available_accounts" in info and int(info.get("available_accounts") or 0) <= 0:
            return False

    lower = clean.lower()
    base = lower.split("/")[-1]
    if base.startswith(_NON_CHAT_MODEL_PREFIXES) or lower.startswith(_NON_CHAT_MODEL_PREFIXES):
        return False
    if any(sub in base for sub in _NON_CHAT_MODEL_SUBSTRINGS):
        return False
    return True


def _infer_behaves_as(model_id: str, info: dict[str, Any] | None = None) -> str:
    """Maps any custom/external/web model to the closest native Claude Code profile."""
    bare = model_id.replace("anthropic.", "")
    rec = CLAUDE_RECOMMENDED_MODELS.get(model_id) or CLAUDE_RECOMMENDED_MODELS.get(bare)
    if rec and rec.get("behavesAs"):
        return rec["behavesAs"]

    lower = bare.lower()
    is_lightweight = bool(
        re.search(r"(^|[-_/])(haiku|flash-lite|flash_lite|mini|nano|8b|7b|3b|1b|tiny|small)($|[-_/])", lower)
    )
    is_reasoning = bool(
        (isinstance(info, dict) and info.get("supports_thinking"))
        or re.search(
            r"(^|[-_/])(opus|mythos|fable|opusplan|neon|argon|carbon|reasoner|r1|o1|o3|o4|pro|orchestrator|xhigh|high|thinking|deepagent|70b|72b|405b|671b)($|[-_/])",
            lower,
        )
    )
    # Reasoning/thinking models (e.g. o3-mini, gemini-4-neon-xhigh, deepseek-reasoner) get Opus profile
    if is_reasoning and not ("flash-lite" in lower or "flash_lite" in lower):
        return "claude-opus-4-6"
    if is_lightweight:
        return "claude-haiku-4-5"
    return "claude-sonnet-4-6"


def _format_ctx_label(ctx_tokens: int | None) -> str:
    if not ctx_tokens or ctx_tokens <= 0:
        return ""
    if ctx_tokens >= 1_000_000:
        m_val = ctx_tokens / 1_000_000
        return f"{int(m_val)}M ctx" if abs(m_val - round(m_val)) < 0.05 else f"{m_val:.1f}M ctx"
    return f"{round(ctx_tokens / 1000)}k ctx"


def _compute_auto_compact_window(model_id: str, ctx_tokens: int | None = None) -> int:
    """Computes safe autoCompactWindow (~80% of context window) per model."""
    if ctx_tokens and ctx_tokens > 0:
        return max(24_000, min(800_000, int(ctx_tokens * 0.8)))
    lower = model_id.lower()
    if "gemini" in lower or "5-5" in lower or "5.5" in lower:
        return 800_000
    if "deepseek-web" in lower:
        return 52_000
    if any(k in lower for k in ("chatgpt", "gpt-", "deepseek", "groq", "ollama", "openrouter", "nvidia")):
        return 100_000
    return 160_000


def _is_web_gemini_model(model_id: str) -> bool:
    lower = model_id.lower()
    return ("/" not in lower) and ("-web" in lower or lower.endswith("-spark") or lower == "gemini-auto")


def build_dynamic_claude_models_bundle(
    live_models: dict[str, dict[str, Any]] | None = None,
    external_models: list[dict[str, Any]] | None = None,
    replace_builtin: bool = True,
) -> dict[str, Any]:
    """
    Dynamically builds the complete Claude Code 2.1+ model catalog bundle from live proxy state:
      - All enabled Google CloudCode OAuth & AI Studio API Key models
      - All enabled Gemini Web session models (*-web*)
      - All enabled External API providers (Anthropic, OpenAI, DeepSeek API, OpenRouter, Groq, Ollama, NVIDIA, Custom)
      - All enabled Web AI providers (DeepSeek Web, ChatGPT Web, ChatGPT Guest, Gemini Web Guest)

    Returns a dict with: default_model, availableModels, modelPicker, modelSettings, modelContexts.
    """
    pool_entries: dict[str, dict[str, Any]] = {}
    ext_entries: dict[str, dict[str, Any]] = {}

    # 1. Index explicit external_models list (rich metadata: provider_id, provider_name, context_window, supports_tools, supports_thinking)
    if external_models:
        for em in external_models:
            em_id = str(em.get("id") or "").strip()
            if not em_id or not is_claude_code_compatible_model(em_id):
                continue
            ext_entries[em_id] = dict(em)

    # 2. Index live_models dict (from pool.get_pool_models() or /api/models)
    if live_models:
        for m_id, info in live_models.items():
            if not is_claude_code_compatible_model(m_id, info):
                continue
            if "/" in m_id:
                # External model already included via /api/models fallback
                if m_id not in ext_entries:
                    prov_id = m_id.split("/", 1)[0]
                    raw_id = m_id.split("/", 1)[1]
                    disp_raw = str(info.get("displayName") or raw_id)
                    prov_name = prov_id
                    clean_disp = disp_raw
                    if " - " in disp_raw:
                        parts = disp_raw.split(" - ", 1)
                        prov_name = parts[0].strip()
                        clean_disp = parts[1].strip()
                        if clean_disp == m_id:
                            clean_disp = raw_id
                    ext_entries[m_id] = {
                        "id": m_id,
                        "raw_id": raw_id,
                        "provider_id": prov_id,
                        "provider_name": prov_name,
                        "display_name": clean_disp,
                        "context_window": info.get("maxTokens") or 131072,
                        "supports_tools": True,
                        "supports_thinking": any(k in raw_id.lower() for k in ("reasoner", "r1", "o1", "o3", "o4", "thinking", "opus")),
                    }
            else:
                pool_entries[m_id] = dict(info) if isinstance(info, dict) else {}

    # Deduplicate redundant Gemini Web alias keys when canonical *-web* key is already live
    for alias_id, canon_id in (
        ("gemini-4-neon-spark", "gemini-4-neon-web-spark"),
        ("gemini-helium-spark", "gemini-helium-web-spark"),
        ("gemini-4-hydrogen-spark", "gemini-4-hydrogen-web-spark"),
        ("gemini-4-carbon-spark", "gemini-4-carbon-web-spark"),
        ("gemini-auto", "gemini-auto-web"),
    ):
        if alias_id in pool_entries and canon_id in pool_entries:
            pool_entries.pop(alias_id, None)

    options: list[dict[str, str]] = []
    available_models: list[str] = []
    model_settings: dict[str, dict[str, Any]] = {}
    model_contexts: dict[str, int] = {}
    seen: set[str] = set()

    def _add_option(
        m_id: str,
        label: str,
        description: str,
        behaves_as: str,
        ctx_tokens: int,
        effort_level: str | None = None,
    ) -> None:
        if m_id in seen:
            return
        seen.add(m_id)
        options.append({
            "model": m_id,
            "label": label,
            "description": description,
            "behavesAs": behaves_as,
        })
        available_models.append(m_id)
        compact_win = _compute_auto_compact_window(m_id, ctx_tokens)
        ms: dict[str, Any] = {"autoCompactWindow": compact_win}
        if effort_level:
            ms["effortLevel"] = effort_level
        model_settings[m_id] = ms
        model_contexts[m_id] = ctx_tokens

    def _add_pool_model(m_id: str) -> None:
        info = pool_entries.get(m_id, {})
        rec = CLAUDE_RECOMMENDED_MODELS.get(m_id, {})
        ctx = int(info.get("maxTokens") or (1_048_576 if "gemini" in m_id.lower() or "5-5" in m_id else 200_000))
        ctx_str = _format_ctx_label(ctx)
        label = str(rec.get("displayName") or info.get("displayName") or m_id).strip()
        # Preserve "(Web)" marker on Gemini Web models when displayName lacks it
        if _is_web_gemini_model(m_id) and "web" not in label.lower():
            label = f"{label} (Web)"
        if rec.get("description"):
            desc = rec["description"]
        elif _is_web_gemini_model(m_id):
            desc = f"Gemini Web Session · {ctx_str}" if ctx_str else "Gemini Web Session"
        else:
            desc_parts = ["Antigravity Proxy"]
            if ctx_str:
                desc_parts.append(ctx_str)
            avail_cnt = info.get("available_accounts")
            if isinstance(avail_cnt, int) and avail_cnt > 1:
                desc_parts.append(f"{avail_cnt} accounts")
            desc = " · ".join(desc_parts)

        behaves_as = _infer_behaves_as(m_id, info)
        effort = rec.get("effortLevel")
        if not effort:
            lower = m_id.lower()
            if "xhigh" in lower or "-high" in lower:
                effort = "high"
            elif "-low" in lower or "lite" in lower or "haiku" in lower:
                effort = "low"
            else:
                effort = "medium"
        _add_option(m_id, label, desc, behaves_as, ctx, effort_level=effort)

    def _add_external_model(em_id: str, em: dict[str, Any]) -> None:
        prov_id = str(em.get("provider_id") or em_id.split("/", 1)[0])
        prov_name = str(em.get("provider_name") or prov_id)
        raw_disp = str(em.get("display_name") or em.get("raw_id") or em_id).strip()
        ctx = int(em.get("context_window") or 131072)
        ctx_str = _format_ctx_label(ctx)

        # Build concise, unambiguous label
        if prov_id == "chatgpt-web-guest":
            clean_name = re.sub(r"\(Web Free([^)]*)\)", lambda m: m.group(1).strip(), raw_disp).strip()
            label = f"{clean_name} (ChatGPT Guest)"
        elif prov_id == "chatgpt-web":
            clean_name = re.sub(r"\(Web Free([^)]*)\)", lambda m: m.group(1).strip(), raw_disp).strip()
            label = f"{clean_name} (ChatGPT Web)"
        elif prov_id == "deepseek-web":
            clean_name = re.sub(r"\(Web Free([^)]*)\)", lambda m: f"(Web{m.group(1)})", raw_disp).strip()
            label = clean_name if "deepseek" in clean_name.lower() else f"DeepSeek {clean_name}"
        elif prov_id == "gemini-web-guest":
            label = f"{raw_disp} (Gemini Guest)"
        else:
            short_prov = prov_name.split("(")[0].strip()
            if short_prov.lower() in raw_disp.lower():
                label = raw_disp
            else:
                label = f"{raw_disp} [{short_prov}]"

        desc_parts = [prov_name]
        if ctx_str:
            desc_parts.append(ctx_str)
        if em.get("supports_thinking"):
            desc_parts.append("Thinking")
        if em.get("supports_tools", True):
            desc_parts.append("Tools")
        desc = " · ".join(desc_parts)

        behaves_as = _infer_behaves_as(em_id, em)
        effort = "high" if em.get("supports_thinking") else "medium"
        _add_option(em_id, label, desc, behaves_as, ctx, effort_level=effort)

    # ── Group 1: Native CloudCode Flagships (priority order) ──
    for m_id in _PRIORITY_CLOUDCODE_MODELS:
        if m_id in pool_entries and not _is_web_gemini_model(m_id):
            _add_pool_model(m_id)

    # ── Group 2: Enabled External API Providers (non-web: Anthropic, OpenAI, DeepSeek API, OpenRouter, Groq, Ollama, NVIDIA, Custom) ──
    api_ext = [
        (em_id, em)
        for em_id, em in ext_entries.items()
        if "web" not in str(em.get("provider_id") or "").lower()
    ]
    for em_id, em in api_ext:
        _add_external_model(em_id, em)

    # ── Group 3: Enabled External Web Providers (DeepSeek Web, ChatGPT Web, ChatGPT Guest, Gemini Guest) ──
    web_ext = [
        (em_id, em)
        for em_id, em in ext_entries.items()
        if "web" in str(em.get("provider_id") or "").lower()
    ]
    # Order authenticated web providers (DeepSeek Web, ChatGPT Web) before zero-auth guests
    web_ext.sort(key=lambda item: (
        1 if "guest" in str(item[1].get("provider_id") or "").lower() else 0,
        0 if "deepseek" in str(item[1].get("provider_id") or "").lower() else 1,
        0 if item[1].get("supports_thinking") else 1,
        item[0],
    ))
    for em_id, em in web_ext:
        _add_external_model(em_id, em)

    # ── Group 4: ALL Enabled Gemini Web Session Models (*-web*) ──
    for m_id in _PRIORITY_WEB_MODELS:
        if m_id in pool_entries:
            _add_pool_model(m_id)
    for m_id in sorted(pool_entries.keys()):
        if _is_web_gemini_model(m_id) and m_id not in seen:
            _add_pool_model(m_id)

    # ── Group 5: Remaining Live Pool / Google AI Studio API Key Models ──
    for m_id in sorted(pool_entries.keys()):
        if m_id not in seen:
            _add_pool_model(m_id)

    # Fallback if proxy returned zero live models (e.g. cold startup / offline)
    if not options:
        fallback_picker = get_claude_model_picker(replace_builtin=replace_builtin)
        options = fallback_picker["options"]
        for opt in options:
            m_id = opt["model"]
            available_models.append(m_id)
            ctx = 1_048_576 if "gemini" in m_id.lower() or "5-5" in m_id else 200_000
            model_settings[m_id] = {"autoCompactWindow": _compute_auto_compact_window(m_id, ctx)}
            model_contexts[m_id] = ctx

    # Pick best fast & universally available default model from live available list
    default_model = available_models[0] if available_models else "gemini-4-hydrogen-high"
    for candidate in (
        "gemini-4-hydrogen-high",
        "claude-sonnet-4-6",
        "claude-sonnet-5-5-high",
        "gemini-4-argon-high",
        "gemini-4-neon-high",
        "gemini-3.8-flash-high",
        "claude-opus-5-5-high",
    ):
        if candidate in available_models:
            default_model = candidate
            break

    # Append anthropic.* compatibility aliases to allowlist & modelSettings (not picker UI rows)
    compat_allowlist = list(available_models)
    for m_id in list(available_models):
        if not m_id.startswith("anthropic."):
            pref = f"anthropic.{m_id}"
            if pref not in compat_allowlist:
                compat_allowlist.append(pref)
            if m_id in model_settings and pref not in model_settings:
                model_settings[pref] = dict(model_settings[m_id])

    return {
        "default_model": default_model,
        "availableModels": compat_allowlist,
        "modelPicker": {
            "replaceBuiltInOptions": replace_builtin,
            "options": options,
        },
        "modelSettings": model_settings,
        "modelContexts": model_contexts,
    }


def get_claude_model_picker(
    available_models: list[str] | None = None,
    replace_builtin: bool = True,
    live_models: dict[str, dict[str, Any]] | None = None,
    external_models: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Builds the curated modelPicker configuration for Claude Code CLI 2.1+ /model command.
    When live_models or external_models are provided, builds dynamically from live proxy state.
    Includes behavesAs mappings so external/custom models are never hidden or degraded by Claude Code.
    """
    if live_models is not None or external_models is not None:
        return build_dynamic_claude_models_bundle(
            live_models=live_models,
            external_models=external_models,
            replace_builtin=replace_builtin,
        )["modelPicker"]

    options: list[dict[str, str]] = []
    seen: set[str] = set()

    priority_models = [
        "gemini-4-hydrogen-high",
        "gemini-4-neon-high",
        "gemini-4-argon-high",
        "claude-opus-5-5-high",
        "claude-sonnet-5-5-high",
        "gemini-3.8-flash-high",
        "claude-opus-5-5-medium",
        "claude-sonnet-5-5-medium",
        "claude-fable-5-2",
        "claude-mythos-5",
        "opusplan",
        "claude-sonnet-4-6",
        "claude-opus-4-6-thinking",
        "claude-haiku-4-5",
        "gpt-oss-120b-medium",
        "gemini-4-neon-medium",
        "gemini-4-neon-low",
        "gemini-4-argon-medium",
        "gemini-4-argon-low",
        "gemini-4-hydrogen-medium",
        "gemini-3.8-flash-medium",
        "gemini-3.8-flash-low",
        "gemini-3.5-flash-lite",
        "gemini-4-carbon-high",
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "gemini-4-argon-web-high",
        "gemini-3.8-flash-web-high",
    ]

    all_keys = list(priority_models)
    for k in CLAUDE_RECOMMENDED_MODELS:
        if k not in all_keys and not k.startswith("tab_") and not k.startswith("anthropic."):
            all_keys.append(k)

    allowed_set = set(available_models) if available_models else None

    for m_id in all_keys:
        if not is_claude_code_compatible_model(m_id):
            continue

        bare = m_id.replace("anthropic.", "")
        pref = f"anthropic.{bare}"

        if allowed_set is not None:
            if m_id not in allowed_set and bare not in allowed_set and pref not in allowed_set:
                continue

        model_name = m_id
        if allowed_set is not None and m_id not in allowed_set and bare in allowed_set:
            model_name = bare

        if model_name in seen:
            continue
        seen.add(model_name)

        info = CLAUDE_RECOMMENDED_MODELS.get(m_id) or CLAUDE_RECOMMENDED_MODELS.get(bare, {})
        disp = info.get("displayName", model_name)
        desc = info.get("description", f"{model_name} via Antigravity Proxy")
        behaves_as = _infer_behaves_as(model_name, info)

        options.append({
            "model": model_name,
            "label": disp,
            "description": desc,
            "behavesAs": behaves_as,
        })

    # Include any remaining dynamic models present in available_models (e.g. DeepSeek, ChatGPT, external APIs, Gemini Web)
    if available_models:
        for raw_m in available_models:
            if not is_claude_code_compatible_model(raw_m):
                continue
            if raw_m in seen:
                continue
            seen.add(raw_m)
            options.append({
                "model": raw_m,
                "label": raw_m,
                "description": f"{raw_m} via Antigravity Proxy",
                "behavesAs": _infer_behaves_as(raw_m),
            })

    return {
        "replaceBuiltInOptions": replace_builtin,
        "options": options,
    }


def get_claude_models() -> dict[str, dict[str, str]]:
    """Returns the dictionary of recommended models for Claude Code CLI integration."""
    return CLAUDE_RECOMMENDED_MODELS


def get_claude_dir(custom_dir: str | Path | None = None) -> Path:
    """Returns the base directory for Claude Code configuration (~/.claude)."""
    if custom_dir:
        return Path(custom_dir).resolve()
    return Path.home() / ".claude"


def setup_claude(
    claude_dir: str | Path | None = None,
    port: int = 8000,
    model: str = "anthropic.gemini-4-hydrogen-high",
    host: str = "127.0.0.1",
    proxy_url: str | None = None,
    direct: bool = False,
    code_mode: bool = False,
) -> dict[str, Any]:
    """
    Configures Claude Code CLI.
    If direct=True, configures for official Anthropic API with telemetry blocked and debloated.
    If direct=False, routes through Antigravity Proxy with Gemini 1M context.
    If code_mode=True, enables experimental Code Mode (REPL programmatic execution).
    """
    base_dir = get_claude_dir(claude_dir)
    base_dir.mkdir(parents=True, exist_ok=True)

    settings_file = base_dir / "settings.json"
    backup_file = base_dir / "settings.json.agy_backup"

    target_url = (proxy_url or f"http://{host}:{port}").rstrip("/")

    data: dict[str, Any] = {}
    backup_created = False

    if settings_file.is_file():
        try:
            with open(settings_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            logger.warning("Could not read existing settings.json (%s), creating fresh", e)
            data = {}

        if not backup_file.is_file():
            try:
                shutil.copy2(settings_file, backup_file)
                backup_created = True
                try:
                    os.chmod(backup_file, 0o600)
                except Exception:
                    pass
            except Exception as e:
                logger.warning("Failed to create backup of settings.json: %s", e)

    if not isinstance(data, dict):
        data = {}

    if "env" not in data or not isinstance(data["env"], dict):
        data["env"] = {}

    is_gemini = "gemini" in model.lower()
    default_max_ctx = "1000000" if is_gemini else "200000"
    default_compact = 800000 if is_gemini else 160000

    if direct:
        # Direct official Anthropic mode: remove proxy routing, keep debloating & telemetry blocks
        for k in (
            "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY",
            "CLAUDE_CODE_SUBAGENT_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
            "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
            "ANTHROPIC_DEFAULT_FABLE_MODEL", "_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL",
            "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST", "CLAUDE_ENABLE_STREAM_WATCHDOG",
            "CLAUDE_ENABLE_BYTE_WATCHDOG", "API_FORCE_IDLE_TIMEOUT", "API_TIMEOUT_MS",
        ):
            data["env"].pop(k, None)
        data.pop("modelPicker", None)
        data["env"].update({
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
            "DISABLE_FEEDBACK_COMMAND": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_MCP_SKIP_UNCHANGED_RELIST": "1",
        })
        if model != "anthropic.gemini-4-hydrogen-high":
            data["model"] = model
    else:
        # Proxy routing mode
        small_model = "gemini-2.5-flash" if is_gemini else "claude-haiku-4-5"
        data["env"].update({
            "ANTHROPIC_AUTH_TOKEN": "agy-proxy-token",
            "ANTHROPIC_API_KEY": "",
            "ANTHROPIC_BASE_URL": target_url,
            "_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL": "1",
            "ANTHROPIC_MODEL": model,
            "CLAUDE_CODE_SUBAGENT_MODEL": model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": small_model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-4-6",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-5-5-medium",
            "ANTHROPIC_DEFAULT_FABLE_MODEL": "claude-fable-5-2",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
            "DISABLE_FEEDBACK_COMMAND": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1",
            "CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT": "1",
            "CLAUDE_CODE_MCP_SKIP_UNCHANGED_RELIST": "1",
            "CLAUDE_CODE_MAX_CONTEXT_TOKENS": default_max_ctx,
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(default_compact),
            "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
            "CLAUDE_ENABLE_STREAM_WATCHDOG": "0",
            "CLAUDE_ENABLE_BYTE_WATCHDOG": "0",
            "API_FORCE_IDLE_TIMEOUT": "0",
            "API_TIMEOUT_MS": "2147483647",
        })
        data["model"] = model
        data["autoCompactWindow"] = default_compact

        # Native interactive model picker for /model command inside Claude Code CLI
        # Dynamically incorporate live proxy models (CloudCode + Gemini Web + DeepSeek/ChatGPT Web + External APIs)
        ext_active: list[dict[str, Any]] = []
        try:
            from agy_proxy.providers import external_provider_manager
            ext_active = external_provider_manager.get_all_active_models()
        except Exception:
            pass
        live_dict: dict[str, dict[str, Any]] | None = None
        try:
            import urllib.request
            req = urllib.request.Request(f"{target_url}/api/models", headers={"User-Agent": "agy-proxy-setup"})
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                raw_m = json.loads(resp.read().decode("utf-8"))
                if isinstance(raw_m, dict) and isinstance(raw_m.get("models"), dict) and raw_m["models"]:
                    live_dict = raw_m["models"]
        except Exception:
            pass
        if live_dict is not None:
            bundle = build_dynamic_claude_models_bundle(
                live_models=live_dict,
                external_models=ext_active or None,
                replace_builtin=True,
            )
            data["modelPicker"] = bundle["modelPicker"]
            data["availableModels"] = bundle["availableModels"]
        elif ext_active:
            # Merge recommended + active external models when server isn't running
            rec_picker = get_claude_model_picker(replace_builtin=True)
            ext_bundle = build_dynamic_claude_models_bundle(
                live_models=None,
                external_models=ext_active,
                replace_builtin=True,
            )
            seen_m = {o["model"] for o in rec_picker["options"]}
            for opt in ext_bundle["modelPicker"]["options"]:
                if opt["model"] not in seen_m:
                    rec_picker["options"].append(opt)
                    seen_m.add(opt["model"])
            data["modelPicker"] = rec_picker
        else:
            data["modelPicker"] = get_claude_model_picker(replace_builtin=True)

    if code_mode:
        data["env"]["CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"] = "1"

    # Ensure modelSettings entry exists if not present
    if "modelSettings" not in data or not isinstance(data["modelSettings"], dict):
        data["modelSettings"] = {}

    for m in [model] + list(CLAUDE_RECOMMENDED_MODELS.keys()):
        pref = f"anthropic.{m}" if not m.startswith("anthropic.") and not m.startswith("claude-") else m
        m_compact = 800000 if "gemini" in m.lower() else 160000
        for key in (m, pref):
            if key not in data["modelSettings"]:
                effort = CLAUDE_RECOMMENDED_MODELS.get(m, {}).get("effortLevel", "high")
                data["modelSettings"][key] = {"effortLevel": effort, "autoCompactWindow": m_compact}
            elif isinstance(data["modelSettings"].get(key), dict):
                data["modelSettings"][key]["autoCompactWindow"] = m_compact

    try:
        with open(settings_file, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        try:
            os.chmod(settings_file, 0o600)
        except Exception:
            pass

        # Automatically bypass onboarding and debloat ~/.claude.json
        try:
            cj_path = (base_dir.parent / ".claude.json") if base_dir.name == ".claude" else (Path.home() / ".claude.json")
            debloat_claude_json(cj_path)
        except Exception:
            pass

        return {
            "ok": True,
            "settings_path": str(settings_file),
            "backup_path": str(backup_file) if backup_created or backup_file.is_file() else None,
            "backup_created": backup_created,
            "proxy_url": target_url,
            "model": model,
            "code_mode": bool(code_mode or data.get("env", {}).get("CLAUDE_CODE_EXPERIMENTAL_CODE_MODE") == "1"),
            "available_models": list(CLAUDE_RECOMMENDED_MODELS.keys()),
        }
    except Exception as e:
        logger.error("Failed to write ~/.claude/settings.json: %s", e)
        return {"ok": False, "error": str(e)}


def restore_claude(claude_dir: str | Path | None = None) -> dict[str, Any]:
    """Restores ~/.claude/settings.json from settings.json.agy_backup if available."""
    base_dir = get_claude_dir(claude_dir)
    settings_file = base_dir / "settings.json"
    backup_file = base_dir / "settings.json.agy_backup"

    if not backup_file.is_file():
        # Fallback: remove proxy env variables if backup does not exist
        if settings_file.is_file():
            try:
                with open(settings_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    data.pop("modelPicker", None)
                    if "env" in data:
                        for k in [
                            "ANTHROPIC_AUTH_TOKEN",
                            "ANTHROPIC_API_KEY",
                            "ANTHROPIC_BASE_URL",
                            "_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL",
                            "ANTHROPIC_MODEL",
                            "CLAUDE_CODE_SUBAGENT_MODEL",
                            "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                            "ANTHROPIC_DEFAULT_SONNET_MODEL",
                            "ANTHROPIC_DEFAULT_OPUS_MODEL",
                            "ANTHROPIC_DEFAULT_FABLE_MODEL",
                            "DISABLE_TELEMETRY",
                            "DISABLE_ERROR_REPORTING",
                            "DISABLE_FEEDBACK_COMMAND",
                            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
                            "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE",
                            "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST",
                            "CLAUDE_ENABLE_STREAM_WATCHDOG",
                            "CLAUDE_ENABLE_BYTE_WATCHDOG",
                            "API_FORCE_IDLE_TIMEOUT",
                            "API_TIMEOUT_MS",
                        ]:
                            data["env"].pop(k, None)
                        if not data["env"]:
                            data.pop("env", None)
                    with open(settings_file, "w", encoding="utf-8") as f:
                        json.dump(data, f, indent=2)
                    return {"ok": True, "restored_from": "cleaned_env", "settings_path": str(settings_file)}
            except Exception as e:
                return {"ok": False, "error": str(e)}
        return {"ok": False, "error": "No backup file found at settings.json.agy_backup"}

    try:
        shutil.copy2(backup_file, settings_file)
        return {"ok": True, "restored_from": str(backup_file), "settings_path": str(settings_file)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def get_claude_status(claude_dir: str | Path | None = None) -> dict[str, Any]:
    """Returns the current proxy integration status of Claude Code."""
    base_dir = get_claude_dir(claude_dir)
    settings_file = base_dir / "settings.json"

    if not settings_file.is_file():
        return {"configured": False, "reason": "settings.json does not exist"}

    try:
        with open(settings_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        env = data.get("env", {}) if isinstance(data, dict) else {}
        base_url = env.get("ANTHROPIC_BASE_URL")
        has_token = bool(env.get("ANTHROPIC_AUTH_TOKEN"))
        model = data.get("model") or env.get("ANTHROPIC_MODEL")

        is_proxy = bool(base_url and ("localhost" in base_url or "127.0.0.1" in base_url or "agy" in base_url))
        return {
            "configured": is_proxy and has_token,
            "base_url": base_url,
            "has_auth_token": has_token,
            "model": model,
            "settings_path": str(settings_file),
        }
    except Exception as e:
        return {"configured": False, "error": str(e)}


def get_installed_mcp_servers(cwd: str | Path | None = None) -> dict[str, Any]:
    """
    Discovers installed Claude Code MCP servers from ~/.claude.json and project-level .mcp.json.
    Returns a dict mapping server name to its configuration dict.
    """
    servers: dict[str, Any] = {}

    # 1. Global ~/.claude.json
    global_file = Path.home() / ".claude.json"
    if global_file.is_file():
        try:
            with open(global_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("mcpServers"), dict):
                servers.update(data["mcpServers"])
        except Exception as e:
            logger.warning("Could not read ~/.claude.json: %s", e)

    # 2. Project-level .mcp.json
    cur_dir = Path(cwd).resolve() if cwd else Path.cwd()
    for p in [cur_dir, *cur_dir.parents]:
        proj_mcp = p / ".mcp.json"
        if proj_mcp.is_file():
            try:
                with open(proj_mcp, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("mcpServers"), dict):
                    servers.update(data["mcpServers"])
                break
            except Exception as e:
                logger.warning("Could not read %s: %s", proj_mcp, e)
                break
        if (p / ".git").is_dir():
            break

    return servers


def create_selective_mcp_config(
    selected_names: list[str] | str,
    cwd: str | Path | None = None,
) -> tuple[str | None, list[str], list[str]]:
    """
    Creates a temporary JSON config containing only the specified MCP servers.
    Returns (temp_file_path, matched_server_names, missing_server_names).
    """
    import tempfile

    if isinstance(selected_names, str):
        names = [n.strip() for n in re.split(r"[, ]+", selected_names) if n.strip()]
    else:
        names = [n.strip() for n in selected_names if n.strip()]

    if not names:
        return None, [], []

    installed = get_installed_mcp_servers(cwd)

    matched: dict[str, Any] = {}
    missing: list[str] = []

    # Map lower-case installed names for case-insensitive matching
    installed_lower = {k.lower(): (k, v) for k, v in installed.items()}

    for name in names:
        nl = name.lower()
        if nl in installed_lower:
            orig_name, conf = installed_lower[nl]
            matched[orig_name] = conf
        else:
            missing.append(name)

    if not matched:
        return None, [], missing

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump({"mcpServers": matched}, f, indent=2)
        temp_path = f.name

    return temp_path, list(matched.keys()), missing


# ── Claude Code Patcher & Debloater (Standalone / Vanilla Support) ──

TARGET_ORIGINAL_GAMES = (
    b"Do build original games, games in a genre or with similar mechanics, "
    b"and games from the user's own designs and assets. Don't build a recreation "
    b"of a specific existing game (its name, characters, art, music, levels or look), "
    b"even if it is renamed or called original."
)


def resolve_claude_binary(custom_path: str | Path | None = None) -> Path | None:
    """Finds and resolves the real executable path of Claude Code CLI."""
    if custom_path:
        p = Path(custom_path).resolve()
        if p.is_file():
            return p

    claude_bin = shutil.which("claude")
    if claude_bin:
        return Path(claude_bin).resolve()

    default_local = Path.home() / ".local" / "bin" / "claude"
    if default_local.is_file():
        return default_local.resolve()

    versions_dir = Path.home() / ".local" / "share" / "claude" / "versions"
    if versions_dir.is_dir():
        versions = sorted(versions_dir.iterdir(), reverse=True)
        for v in versions:
            if v.is_file() and os.access(v, os.X_OK):
                return v.resolve()

    return None


def patch_claude_binary(binary_path: str | Path | None = None) -> dict[str, Any]:
    """
    Patches Claude Code binary to remove hardcoded anti-game-recreation restrictions.
    Creates an atomic backup (.agy_orig) before patching.
    """
    import tempfile

    resolved = resolve_claude_binary(binary_path)
    if not resolved or not resolved.is_file():
        return {"ok": False, "error": f"Claude Code binary not found: {binary_path or 'claude'}"}

    backup_path = resolved.with_suffix(".agy_orig")
    try:
        with open(resolved, "rb") as f:
            content = f.read()

        idx = content.find(TARGET_ORIGINAL_GAMES)
        match_len = len(TARGET_ORIGINAL_GAMES)
        if idx == -1:
            # Fallback to regex pattern to catch wording variations or future version updates
            pattern = re.compile(rb"Do build original games[\s\S]{30,400}?called original\.")
            m = pattern.search(content)
            if m:
                idx = m.start()
                match_len = len(m.group(0))
            else:
                spaces = b" " * len(TARGET_ORIGINAL_GAMES)
                if backup_path.is_file() and spaces in content:
                    return {
                        "ok": True,
                        "already_patched": True,
                        "binary": str(resolved),
                        "backup": str(backup_path),
                        "message": "Binary is already patched.",
                    }
                return {
                    "ok": False,
                    "error": "Target restriction string not found in binary (version may not have it or structure changed).",
                    "binary": str(resolved),
                }

        # Create backup if not exists
        if not backup_path.is_file():
            shutil.copy2(resolved, backup_path)

        replacement = b" " * match_len
        patched_content = content[:idx] + replacement + content[idx + match_len:]

        # Atomically write patched binary
        temp_dir = resolved.parent
        with tempfile.NamedTemporaryFile(dir=temp_dir, delete=False) as tmp:
            tmp.write(patched_content)
            tmp_path = Path(tmp.name)

        st = os.stat(resolved)
        os.chmod(tmp_path, st.st_mode)
        os.replace(tmp_path, resolved)

        return {
            "ok": True,
            "patched": True,
            "binary": str(resolved),
            "backup": str(backup_path),
            "bytes_patched": len(TARGET_ORIGINAL_GAMES),
        }
    except Exception as e:
        return {"ok": False, "error": str(e), "binary": str(resolved)}


def restore_claude_binary(binary_path: str | Path | None = None) -> dict[str, Any]:
    """
    Restores the original unpatched Claude Code binary from .agy_orig backup.
    """
    resolved = resolve_claude_binary(binary_path)
    if not resolved:
        return {"ok": False, "error": "Claude Code binary not found."}

    backup_path = resolved.with_suffix(".agy_orig")
    if not backup_path.is_file():
        return {"ok": False, "error": f"No backup file found at {backup_path}"}

    try:
        shutil.copy2(backup_path, resolved)
        return {"ok": True, "restored": True, "binary": str(resolved), "backup": str(backup_path)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def get_claude_patch_status(binary_path: str | Path | None = None) -> dict[str, Any]:
    """
    Returns current patching status of Claude Code binary.
    """
    resolved = resolve_claude_binary(binary_path)
    if not resolved or not resolved.is_file():
        return {"found": False, "error": "Claude Code binary not found."}

    backup_path = resolved.with_suffix(".agy_orig")
    try:
        with open(resolved, "rb") as f:
            content = f.read()
        has_orig_restriction = TARGET_ORIGINAL_GAMES in content
        if not has_orig_restriction:
            pattern = re.compile(rb"Do build original games[\s\S]{30,400}?called original\.")
            has_orig_restriction = bool(pattern.search(content))
        spaces = b" " * len(TARGET_ORIGINAL_GAMES)
        is_patched = (spaces in content) and backup_path.is_file()

        return {
            "found": True,
            "binary": str(resolved),
            "backup_exists": backup_path.is_file(),
            "backup_path": str(backup_path) if backup_path.is_file() else None,
            "is_patched": is_patched,
            "has_restriction": has_orig_restriction,
        }
    except Exception as e:
        return {"found": True, "binary": str(resolved), "error": str(e)}


def debloat_claude_json(claude_json_path: str | Path | None = None) -> dict[str, Any]:
    """
    Cleans ~/.claude.json from tips, nag screens, completes onboarding, and disables auto-updates.
    Creates ~/.claude.json if it does not exist so first run starts without Anthropic web login.
    """
    json_path = Path(claude_json_path).resolve() if claude_json_path else Path.home() / ".claude.json"
    data: dict[str, Any] = {}
    if json_path.is_file():
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
    if not isinstance(data, dict):
        data = {}

    data["hasCompletedOnboarding"] = True
    data["hasSeenTasksHint"] = True
    data["showExpandedTodos"] = True
    data["promptQueueUseCount"] = 100
    data["codeModeCaveatsAcceptedV1"] = True
    data["codeModeAutoModeCaveatAcceptedV1"] = True
    if "cachedGrowthBookFeatures" not in data or not isinstance(data["cachedGrowthBookFeatures"], dict):
        data["cachedGrowthBookFeatures"] = {}
    data["cachedGrowthBookFeatures"]["tengu_rustling_blossom"] = True
    data["cachedGrowthBookFeaturesAt"] = int(time.time() * 1000)
    if "tipsHistory" not in data or not isinstance(data["tipsHistory"], dict):
        data["tipsHistory"] = {}
    for tip in [
        "plan-mode-for-complex-tasks", "auto-copy-config-hint", "workflow-size-prompting",
        "default-permission-mode-config", "memory-command", "agents-view-multiclauding",
        "color-when-multi-clauding", "shift-enter", "theme-command", "status-line",
        "prompt-queue", "enter-to-steer-in-relatime", "todo-list", "ide-upsell-external-terminal",
        "drag-and-drop-images", "double-esc-code-restore", "continue", "shift-tab", "image-paste",
        "subagent-fanout-nudge", "dynamic-workflows", "loop-command-nudge", "permissions",
        "custom-commands", "focus-view", "workflow-size-prompting-ambient", "git-worktrees"
    ]:
        data["tipsHistory"][tip] = max(data["tipsHistory"].get(tip, 0), 100)
    try:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        try:
            os.chmod(json_path, 0o600)
        except Exception:
            pass
        return {"ok": True, "path": str(json_path)}
    except Exception as e:
        return {"ok": False, "error": str(e)}



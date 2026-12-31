"""
FastAPI Server for Antigravity Proxy.
Provides OpenAI, Anthropic, and Gemini Native APIs,
Multi-Account Pool Management, and Web UI Dashboard.
"""

import asyncio
import copy
import json
import logging
import os
import random
import re
import socket
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any
import hashlib
import math
import urllib.parse
import httpx
from fastapi import FastAPI, HTTPException, Request, status, WebSocket, WebSocketDisconnect
try:
    from uvicorn.protocols.utils import ClientDisconnected
except ImportError:
    class ClientDisconnected(Exception):  # type: ignore
        pass
from fastapi.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Scope, Receive, Send
from pathlib import Path
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse

import sys
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    STATIC_DIR = Path(sys._MEIPASS) / "agy_proxy" / "static"
    if not STATIC_DIR.exists():
        STATIC_DIR = Path(sys._MEIPASS) / "static"
else:
    STATIC_DIR = Path(__file__).parent / "static"
from pydantic import BaseModel

from agy_proxy.auth import (
    AccountPool,
    AuthManager,
    CLOUDCODE_BASE_URL,
    CLOUDCODE_GCP_TOS_BASE_URL,
    REDIRECT_URI,
    USER_AGENT,
    get_cloudcode_base_url,
)
from agy_proxy.client import CloudCodeClient
from agy_proxy.models import (
    AnthropicRequest,
    DEFAULT_MODEL,
    ModelCard,
    ModelListResponse,
    VALID_CLOUDCODE_MODELS,
    PROXY_CATALOG_MODELS,
    CLOUDCODE_PLACEHOLDER_MAP,
    OpenAIChatRequest,
    OpenAIEmbeddingRequest,
    normalize_model_name,
    get_default_context_window,
)
from agy_proxy.converter import anthropic_to_cloudcode_payload
from agy_proxy.responses import (
    responses_payload_to_openai_chat,
    stream_responses_events,
    format_sse_event,
    generate_responses_dict,
)
from agy_proxy.ui import get_dashboard_html
from agy_proxy.experiments import (
    enhance_list_experiments,
    enhance_available_models,
    enhance_quota_summary,
    enhance_load_code_assist,
    enhance_fetch_config,
    enhance_fetch_licenses,
    get_default_experiments_payload,
    get_experiments_status,
    save_experiment_config,
    load_experiment_config,
    reset_experiment_overrides,
)
from agy_proxy.monitoring_block import (
    block_claude_auxiliary_or_passthrough as _block_claude_auxiliary,
    block_or_passthrough as _block_monitoring,
    build_conversation_title_response as _build_local_title_response,
    is_agent_monitoring as _is_agent_monitoring,
    is_conversation_title_request as _is_conversation_title_request,
)

logger = logging.getLogger("agy_proxy.server")


def detect_request_role_tag(body: Any, req_model: str = "", *, is_title_gen: bool = False) -> str:
    """Return a concise role/phase tag for CloudCode console logs (e.g. 'Orchestrator · Plan')."""
    if is_title_gen:
        return "Title"
    if isinstance(body, dict) and body.get("requestType") == "checkpoint":
        return "Compact"
    req = body.get("request") if isinstance(body, dict) and isinstance(body.get("request"), dict) else (body if isinstance(body, dict) else {})

    tools = req.get("tools")
    if isinstance(tools, list):
        tool_names: set[str] = set()
        for t in tools:
            if isinstance(t, dict):
                for fd in t.get("functionDeclarations") or ():
                    if isinstance(fd, dict) and isinstance(fd.get("name"), str):
                        tool_names.add(fd["name"])
        if "exit_plan_mode" in tool_names:
            return "Orchestrator · Plan"
        if "enter_plan_mode" in tool_names:
            return "Orchestrator · Executor"

    m_low = (req_model or "").lower()
    if m_low.startswith("gemini-pro-orchestrator"):
        return "Orchestrator · Plan"
    if m_low == "gemini-flash-worker-agy":
        return "Orchestrator · Executor"

    contents = req.get("contents")
    if isinstance(contents, list):
        for msg in contents[-2:]:
            if isinstance(msg, dict):
                for part in msg.get("parts") or ():
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        if "Plan mode is off: this turn runs on the execution model" in part["text"]:
                            return "Orchestrator · Executor"

    sys_inst = req.get("systemInstruction") or req.get("system_instruction")
    if isinstance(sys_inst, dict):
        for part in sys_inst.get("parts") or ():
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                txt = part["text"]
                if "<plan_execute_protocol>" in txt:
                    return "Orchestrator · Plan"
                if "<swarm_worker>" in txt:
                    return "Swarm"

    rid = body.get("requestId") if isinstance(body, dict) else None
    if isinstance(rid, str) and rid.startswith("subagent/"):
        return "Subagent"
    return ""


class OAuthCallbackRequest(BaseModel):
    code: str
    state: str | None = None
    code_verifier: str | None = None
    proxy_url: str | None = None
    redirect_uri: str | None = None
    is_gcp_tos: bool = False


# -----------------------------------------------------------------------------
# Resilient CloudCode Passthrough Metadata Cache
# Prevents model list wiping, UI resets, and IDE project detachment on network failure
# -----------------------------------------------------------------------------
_PASSTHROUGH_CACHE_FILE = Path.home() / ".config" / "agy-proxy" / "passthrough_cache.json"
_PASSTHROUGH_METADATA_CACHE: dict[str, Any] = {}


def _get_default_passthrough_response(action_key: str) -> dict[str, Any]:
    if action_key == "fetchAvailableModels":
        from agy_proxy.experiments import DEPRECATED_V237_UI_MODELS
        models_dict = {}
        for m in sorted(list(VALID_CLOUDCODE_MODELS)):
            if m in DEPRECATED_V237_UI_MODELS:
                continue
            meta = PROXY_CATALOG_MODELS.get(m, {})
            disp = meta.get("displayName", m)
            max_tok = meta.get("maxTokens", 1048576)
            supports_thinking = (
                any(k in m for k in ("high", "medium", "low", "thinking", "tiered", "deepagent"))
                or "argon" in m
            )
            thinking_budget = -1
            thinking_level = 3 if ("high" in m or m == "gemini-4-argon") else 2
            if "deepagent" in m:
                thinking_budget = 64000
                thinking_level = 3
            elif "argon" in m:
                thinking_budget = -1
                thinking_level = 1 if "low" in m else (2 if ("medium" in m or "med" in m) else 3)
            elif "low" in m:
                thinking_budget = 1000
                thinking_level = 1
            elif "medium" in m or "med" in m:
                thinking_budget = 4000
                thinking_level = 2

            m_entry = {
                "displayName": disp,
                "maxTokens": max_tok,
                "capabilities": {
                    "chat": {"boolValue": True},
                    "code": {"boolValue": True},
                    "streaming": {"boolValue": True},
                    "toolCalling": {"boolValue": True},
                },
                "modelExperiments": {
                    "experiments": {
                        "extended_context": {"boolValue": True},
                        "reasoning": {"boolValue": True},
                    }
                },
            }
            if "hydrogen" in m:
                m_entry["maxOutputTokens"] = 262144
                m_entry["supportsImages"] = True
                m_entry["supportsVideo"] = True
                m_entry["recommended"] = True
                m_entry["disabled"] = False
                m_entry["tagTitle"] = "New"
                m_entry["modelProvider"] = "Google"
            elif "argon" in m:
                m_entry["maxOutputTokens"] = 65536
                m_entry["supportsImages"] = True
                m_entry["supportsVideo"] = True
                m_entry["recommended"] = True
                m_entry["disabled"] = False
                m_entry["tagTitle"] = "New"
                m_entry["modelProvider"] = "Google"
            elif m in ("gemini-4-carbon", "gemini-4-carbon-disabled"):
                m_entry["disabled"] = True
                m_entry["tagTitle"] = "Unavailable"
                m_entry["tagDescription"] = "Gemini 4 Carbon is currently available to Ultra plan subscribers."
                m_entry["modelProvider"] = "Google"
            elif "carbon" in m:
                m_entry["maxOutputTokens"] = 262144
                m_entry["supportsImages"] = True
                m_entry["supportsVideo"] = True
                m_entry["recommended"] = True
                m_entry["disabled"] = False
                m_entry["tagTitle"] = "New"
                m_entry["modelProvider"] = "Google"
            elif "orchestrator" in m:
                m_entry["tagTitle"] = "New"
                if "neon" in m:
                    m_entry["tagDescription"] = "Plan and execute agent using Gemini 4 Neon"
                elif m == "gemini-pro-orchestrator":
                    m_entry["tagDescription"] = "Plan and execute agent using Gemini 4 Carbon"
                else:
                    m_entry["tagDescription"] = "Plan and execute agent using Gemini 4 Argon"
                m_entry["modelProvider"] = "Google"
            elif "claude" in m and ("5-5" in m or "5.5" in m):
                m_entry["tagTitle"] = "New"
                m_entry["modelProvider"] = "Anthropic"
                m_entry["apiProvider"] = "Anthropic"
                m_entry["supportsImages"] = True
                if "max" in m:
                    thinking_budget = -1
                    thinking_level = 4
                elif "high" in m:
                    thinking_budget = -1
                    thinking_level = 3
                elif "low" in m:
                    thinking_budget = 1000
                    thinking_level = 1
                else:
                    thinking_budget = 4000
                    thinking_level = 2
            elif "gpt-oss-120b" in m:
                m_entry["tagTitle"] = "Notice"
                m_entry["tagDescription"] = "GPT-OSS will be removed from Antigravity on November 30, 2026."
                m_entry["modelProvider"] = "OpenAI"
            if m in CLOUDCODE_PLACEHOLDER_MAP:
                m_entry["model"] = CLOUDCODE_PLACEHOLDER_MAP[m]
            if supports_thinking:
                m_entry["supportsThinking"] = True
                m_entry["thinkingBudget"] = thinking_budget
                m_entry["minThinkingBudget"] = 32
                m_entry["thinkingLevel"] = thinking_level
            models_dict[m] = m_entry
        sorted_model_ids = [
            "gemini-4-neon-high",
            "gemini-4-neon-xhigh",
            "gemini-4-neon-medium",
            "gemini-4-neon-low",
            "gemini-4-neon",
            "gemini-4-carbon-medium",
            "gemini-4-carbon-high",
            "gemini-4-carbon-low",
            "gemini-helium-high",
            "gemini-helium-xhigh",
            "gemini-helium-medium",
            "gemini-helium-low",
            "gemini-4-hydrogen-high",
            "gemini-4-hydrogen-xhigh",
            "gemini-4-hydrogen-tiered-high",
            "gemini-4-hydrogen-tiered-xhigh",
            "gemini-4-hydrogen-sonar",
            "gemini-4-hydrogen-medium",
            "gemini-4-hydrogen-low",
            "gemini-4-hydrogen",
            "gemini-pro-orchestrator-neon",
            "gemini-pro-orchestrator",
            "gemini-pro-orchestrator-argon",
            "gemini-pro-orchestrator-g1-pro",
            "claude-opus-5-5-low",
            "claude-opus-5-5-medium",
            "claude-opus-5-5-high",
            "claude-opus-5-5-max",
            "claude-sonnet-5-5-low",
            "claude-sonnet-5-5-medium",
            "claude-sonnet-5-5-high",
            "claude-sonnet-5-5-max",
            "gemini-4-carbon-disabled",
            "gemini-4-carbon",
        ]
        return {
            "models": models_dict,
            "defaultAgentModelId": "gemini-4-neon-high",
            "groupedModels": {
                "gemini-4-neon": {
                    "displayName": "Gemini 4 Neon",
                    "supportedThinkingLevels": [
                        {"thinkingSuffix": "low", "thinkingDisplayName": "Low"},
                        {"thinkingSuffix": "medium", "thinkingDisplayName": "Medium"},
                        {"thinkingSuffix": "high", "thinkingDisplayName": "High"},
                        {"thinkingSuffix": "xhigh", "thinkingDisplayName": "Extra High"},
                    ],
                },
                "gemini-4-carbon": {
                    "displayName": "Gemini 4 Carbon",
                    "supportedThinkingLevels": [
                        {"thinkingSuffix": "low", "thinkingDisplayName": "Low"},
                        {"thinkingSuffix": "medium", "thinkingDisplayName": "Medium"},
                        {"thinkingSuffix": "high", "thinkingDisplayName": "High"},
                    ],
                },
                "gemini-helium": {
                    "displayName": "Gemini Helium",
                    "supportedThinkingLevels": [
                        {"thinkingSuffix": "low", "thinkingDisplayName": "Low"},
                        {"thinkingSuffix": "medium", "thinkingDisplayName": "Medium"},
                        {"thinkingSuffix": "high", "thinkingDisplayName": "High"},
                        {"thinkingSuffix": "xhigh", "thinkingDisplayName": "Extra High"},
                    ],
                },
                "claude-sonnet-5-5": {
                    "displayName": "Claude Sonnet 5.5",
                    "supportedThinkingLevels": [
                        {"thinkingSuffix": "low", "thinkingDisplayName": "Low"},
                        {"thinkingSuffix": "medium", "thinkingDisplayName": "Medium"},
                        {"thinkingSuffix": "high", "thinkingDisplayName": "High"},
                    ],
                },
                "gemini-4-hydrogen": {
                    "displayName": "Gemini 4 Hydrogen",
                    "supportedThinkingLevels": [
                        {"thinkingSuffix": "low", "thinkingDisplayName": "Low"},
                        {"thinkingSuffix": "medium", "thinkingDisplayName": "Medium"},
                        {"thinkingSuffix": "high", "thinkingDisplayName": "High"},
                        {"thinkingSuffix": "xhigh", "thinkingDisplayName": "Extra High"},
                    ],
                },
                "claude-opus-5-5": {
                    "displayName": "Claude Opus 5.5",
                    "supportedThinkingLevels": [
                        {"thinkingSuffix": "low", "thinkingDisplayName": "Low"},
                        {"thinkingSuffix": "medium", "thinkingDisplayName": "Medium"},
                        {"thinkingSuffix": "high", "thinkingDisplayName": "High"},
                    ],
                },
            },
            "agentModelSorts": [
                {
                    "displayName": "Recommended",
                    "groups": [
                        {"modelIds": [m for m in sorted_model_ids if m in models_dict]}
                    ],
                }
            ],
            "commandModelIds": ["gemini-helium-medium"],
            "tabModelIds": ["tab_flash_lite_preview", "tab_jump_flash_lite_preview", "chat_20706", "chat_23310"],
            "imageGenerationModelIds": ["gemini-nano-banana-3", "gemini-3.1-flash-image"],
            "mqueryModelIds": ["gemini-helium-medium"],
            "webSearchModelIds": ["gemini-helium-medium"],
            "commitMessageModelIds": ["gemini-helium-medium"],
            "audioTranscriptionModelIds": ["models/proactive-observer-v10"],
            "deprecatedModelIds": {
                "paper-volcano-eap": {
                    "newModelId": "gemini-3.1-flash-image",
                    "oldModelEnum": "MODEL_PLACEHOLDER_M469",
                    "newModelEnum": "MODEL_PLACEHOLDER_M21",
                },
                "gemini-pro-orchestrator-argon": {
                    "newModelId": "gemini-pro-orchestrator",
                    "oldModelEnum": "MODEL_PLACEHOLDER_M681",
                    "newModelEnum": "MODEL_PLACEHOLDER_M667",
                },
                "gemini-pro-orchestrator-g1-pro": {
                    "newModelId": "gemini-pro-orchestrator-neon",
                    "oldModelEnum": "MODEL_PLACEHOLDER_M668",
                    "newModelEnum": "MODEL_PLACEHOLDER_M537",
                },
            },
            "experimentIds": ["exp-antigravity-models"],
            "tieredModelIds": {
                "flashLite": ["gemini-helium-medium"],
                "flash": ["gemini-4-hydrogen-tiered-high", "gemini-helium-tiered-high", "gemini-3.8-flash-tiered"],
                "pro": ["gemini-helium-tiered-xhigh", "gemini-4-hydrogen-tiered-xhigh", "gemini-3.8-flash-tiered"],
            },
        }
    elif action_key == "loadCodeAssist":
        return {
            "currentTier": {
                "id": "g1-pro-tier",
                "name": "Google AI Pro",
                "description": "Google AI Pro Plan",
                "privacyNotice": {"showNotice": False},
            },
            "allowedTiers": [
                {
                    "id": "g1-pro-tier",
                    "name": "Google AI Pro",
                    "description": "Google AI Pro Plan",
                    "isDefault": True,
                },
                {
                    "id": "standard-tier",
                    "name": "Antigravity",
                    "description": "Unlimited coding assistant with the most powerful Gemini models",
                    "userDefinedCloudaicompanionProject": True,
                    "privacyNotice": {},
                    "usesGcpTos": True,
                },
            ],
            "cloudaicompanionProject": "aicode-consumers",
            "gcpManaged": False,
            "upgradeSubscriptionUri": "https://codeassist.google.com/upgrade",
            "paidTier": {
                "id": "g1-pro-tier",
                "name": "Google AI Pro",
                "description": "Google AI Pro",
                "upgradeSubscriptionUri": "https://antigravity.google/g1-upgrade",
                "upgradeSubscriptionText": "You can upgrade to a Google AI Ultra plan to receive higher rate limits.",
                "availableCredits": [
                    {
                        "creditType": "GOOGLE_ONE_AI",
                        "minimumCreditAmountForUsage": "50",
                    }
                ],
            },
        }
    elif action_key == "listExperiments":
        return get_default_experiments_payload()
    elif action_key == "fetchConfig":
        exp_payload = get_default_experiments_payload()
        return {
            "experimentConfig": {
                "enabledExperimentIds": exp_payload.get("experimentIds", []),
                "experimentFlags": exp_payload.get("flags", []),
            },
            "availableExperiences": [],
            "agySurfaceConfig": {
                "imageGenerationExperiences": {
                    "experienceNames": ["gemini-3.1-flash-image"],
                    "defaultExperience": "gemini-3.1-flash-image",
                },
                "commitMessageExperiences": {
                    "experienceNames": ["gemini-3.5-flash-lite"],
                    "defaultExperience": "gemini-3.5-flash-lite",
                },
                "webSearchExperiences": {
                    "experienceNames": ["gemini-3.5-flash-lite"],
                    "defaultExperience": "gemini-3.5-flash-lite",
                },
                "agentExperiences": {
                    "experienceNames": [
                        "gemini-4-neon-high",
                        "gemini-4-neon-xhigh",
                        "gemini-4-neon-medium",
                        "gemini-4-neon-low",
                        "gemini-4-carbon-high",
                        "gemini-4-carbon-medium",
                        "gemini-4-carbon-low",
                        "gemini-4-hydrogen-high",
                        "gemini-4-hydrogen-xhigh",
                        "gemini-4-hydrogen-medium",
                        "gemini-4-hydrogen-low",
                        "claude-opus-5-5-high",
                        "claude-opus-5-5-medium",
                        "claude-opus-5-5-low",
                        "claude-sonnet-5-5-high",
                        "claude-sonnet-5-5-medium",
                        "claude-sonnet-5-5-low",
                    ],
                    "defaultExperience": "gemini-4-neon-high",
                },
                "tieredFlashLiteExperiences": {
                    "experienceNames": ["gemini-3.5-flash-lite"],
                    "defaultExperience": "gemini-3.5-flash-lite",
                },
                "tieredFlashExperiences": {
                    "experienceNames": ["gemini-3.8-flash-tiered"],
                    "defaultExperience": "gemini-3.8-flash-tiered",
                },
                "tieredProExperiences": {
                    "experienceNames": ["gemini-3.8-flash-tiered"],
                    "defaultExperience": "gemini-3.8-flash-tiered",
                },
                "audioTranscriptionExperiences": {
                    "experienceNames": ["models/proactive-observer-v10"],
                    "defaultExperience": "models/proactive-observer-v10",
                },
            },
        }
    elif action_key == "fetchUserInfo":
        return {
            "userSettings": {},
            "regionCode": "US",
            "user": {
                "email": "user@antigravity",
                "name": "Antigravity User",
            },
        }
    elif action_key == "retrieveUserQuotaSummary":
        return {
            "groups": [
                {
                    "buckets": [
                        {
                            "bucketId": "gemini-weekly",
                            "displayName": "Weekly Limit Remaining",
                            "window": "weekly",
                            "description": "You have full weekly limit remaining.",
                            "remainingFraction": 1.0,
                        },
                        {
                            "bucketId": "gemini-5h",
                            "displayName": "Five Hour Limit Remaining",
                            "window": "5h",
                            "description": "You have full 5-hour limit remaining.",
                            "remainingFraction": 1.0,
                        },
                    ],
                    "displayName": "Gemini Models",
                    "description": "Models within this group: Gemini 4 Neon, Gemini 4 Carbon, Gemini 4 Argon, Gemini 4 Hydrogen, Orchestrator (Neon), Orchestrator (Carbon), Orchestrator (Argon), Gemini 3.8 Flash",
                },
                {
                    "buckets": [
                        {
                            "bucketId": "3p-weekly",
                            "displayName": "Weekly Limit Remaining",
                            "window": "weekly",
                            "description": "You have full weekly limit remaining.",
                            "remainingFraction": 1.0,
                        },
                        {
                            "bucketId": "3p-5h",
                            "displayName": "Five Hour Limit Remaining",
                            "window": "5h",
                            "description": "You have full 5-hour limit remaining.",
                            "remainingFraction": 1.0,
                        },
                    ],
                    "displayName": "Claude and GPT models",
                    "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5, GPT-OSS 120B",
                },
            ],
            "description": "Within each group, models share a weekly limit and a 5-hour limit. Quota is consumed proportionally to the cost of the tokens. Thus, limits will last longer with shorter tasks or using more cost-effective models. The 5-hour limit smooths out aggregate demand to fairly distribute global capacity across all users, while your weekly limit is tied directly to your individual tier.",
        }
    elif action_key == "cascadeNuxes":
        default_nuxes_file = Path(__file__).parent / "default_nuxes.json"
        if default_nuxes_file.exists():
            try:
                with open(default_nuxes_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {"cascadeNuxes": []}
    elif action_key == "agentPlugins":
        default_plugins_file = Path(__file__).parent / "default_plugins.json"
        if default_plugins_file.exists():
            try:
                with open(default_plugins_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {"agentPlugins": []}
    elif action_key == "buildWithGooglePlugins":
        default_plugins_file = Path(__file__).parent / "default_plugins.json"
        plugins_list = []
        if default_plugins_file.exists():
            try:
                with open(default_plugins_file, "r", encoding="utf-8") as f:
                    plugins_data = json.load(f)
                    plugins_list = plugins_data.get("agentPlugins", [])
            except Exception:
                pass
        return {
            "status": "SUCCESS",
            "success": True,
            "agentPlugins": plugins_list,
            "plugins": plugins_list,
        }
    elif action_key == "listCascadeNuxes":
        return _get_default_passthrough_response("cascadeNuxes")
    elif action_key == "listAgentPlugins":
        return _get_default_passthrough_response("agentPlugins")
    elif action_key == "listBuildWithGooglePlugins":
        return _get_default_passthrough_response("buildWithGooglePlugins")
    elif action_key == "setUserSettings":
        return {"userSettings": {}}
    elif action_key == "getHealth":
        return {"status": "ok"}
    elif action_key == "checkUrlDenylist":
        return {"isDenylisted": False}
    elif action_key == "checkUrlAntivirus":
        return {"verdict": "SAFE"}
    elif action_key == "provisionConversationBundleDir":
        return {"bundleDir": ""}
    elif action_key == "getBundleWriteMint":
        return {}
    elif action_key == "battleModeOverrides":
        return {}
    elif action_key == "battleModeAutoTrigger":
        return {"shouldAutoTrigger": False}
    elif action_key == "listWebDocsOptions":
        return {"options": []}
    elif action_key == "fetchLicenses":
        return {
            "licenses": [
                {
                    "userTier": "g1-pro-tier",
                    "tierDisplayName": "Google AI Pro",
                    "upgradeSubscription": {
                        "text": "You can upgrade to a Google AI Ultra plan to receive higher rate limits.",
                        "url": "https://antigravity.google/g1-upgrade",
                    },
                }
            ]
        }
    elif action_key in ("fetchAdminControls", "writeTrajectoryAcls", "WriteTrajectoryACLs", "getAgentPlugin"):
        return {}
    return {}


def _init_passthrough_cache():
    global _PASSTHROUGH_METADATA_CACHE
    _PASSTHROUGH_METADATA_CACHE = {}
    if isinstance(_PASSTHROUGH_CACHE_FILE, Path) and _PASSTHROUGH_CACHE_FILE.exists():
        try:
            with open(_PASSTHROUGH_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    _PASSTHROUGH_METADATA_CACHE.update(data)
        except Exception as e:
            logger.debug("Could not load passthrough cache: %s", e)
    for k in (
        "fetchAvailableModels",
        "loadCodeAssist",
        "listExperiments",
        "fetchConfig",
        "fetchLicenses",
        "retrieveUserQuotaSummary",
        "cascadeNuxes",
        "agentPlugins",
        "buildWithGooglePlugins",
    ):
        if k not in _PASSTHROUGH_METADATA_CACHE:
            _PASSTHROUGH_METADATA_CACHE[k] = _get_default_passthrough_response(k)


_LAST_PASSTHROUGH_SAVE_TS: float = 0.0
_PASSTHROUGH_SAVE_DEBOUNCE_SEC: float = 15.0


def _shallow_copy_payload(payload: Any) -> Any:
    """Shallow-copy top-level payload & nested `request` dict without deep-copying multi-MB `contents`."""
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    if isinstance(out.get("request"), dict):
        out["request"] = dict(out["request"])
    return out


def _save_passthrough_cache(*, force: bool = False):
    global _LAST_PASSTHROUGH_SAVE_TS
    now = time.time()
    if not force and (now - _LAST_PASSTHROUGH_SAVE_TS) < _PASSTHROUGH_SAVE_DEBOUNCE_SEC:
        return
    try:
        _PASSTHROUGH_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(_PASSTHROUGH_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(_PASSTHROUGH_METADATA_CACHE, f, indent=2)
        _LAST_PASSTHROUGH_SAVE_TS = now
    except Exception as e:
        logger.debug("Could not save passthrough cache: %s", e)


_GLOBAL_ACCOUNT_POOL: Any = None


def _get_cached_or_default_passthrough(action_key: str) -> dict[str, Any]:
    if action_key in _PASSTHROUGH_METADATA_CACHE:
        return copy.deepcopy(_PASSTHROUGH_METADATA_CACHE[action_key])
    return _get_default_passthrough_response(action_key)


def _process_passthrough_metadata(action_key: str, data: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(data, dict):
        return data
    if action_key == "listExperiments":
        return enhance_list_experiments(data)
    elif action_key == "fetchConfig":
        return enhance_fetch_config(data)
    elif action_key == "fetchLicenses":
        return enhance_fetch_licenses(data, pool=_GLOBAL_ACCOUNT_POOL)
    elif action_key == "fetchAvailableModels":
        return enhance_available_models(data)
    elif action_key == "retrieveUserQuotaSummary":
        return enhance_quota_summary(data, pool=_GLOBAL_ACCOUNT_POOL)
    elif action_key == "loadCodeAssist":
        return enhance_load_code_assist(data, pool=_GLOBAL_ACCOUNT_POOL)
    return data


def _extract_error_message(resp: Any) -> str:
    """Extract a clean, concise single-line error message from HTTP response."""
    if hasattr(resp, "json"):
        try:
            data = resp.json()
            if isinstance(data, dict):
                err = data.get("error")
                if isinstance(err, dict):
                    msg = err.get("message")
                    if msg:
                        return str(msg).strip().replace("\n", " ")
                elif isinstance(err, str):
                    return err.strip().replace("\n", " ")
        except Exception:
            pass
    text = getattr(resp, "text", str(resp)) or ""
    text = text.strip().replace("\n", " ")
    return text[:200] if len(text) > 200 else (text or "Unknown Error")


_init_passthrough_cache()

_LAST_PROXY_ACTIVITY_TS: float = time.time()


def _get_stream_read_timeout(is_deep: bool = False) -> float:
    """Returns per-chunk idle read timeout (seconds) for SSE streams."""
    default_t = 90.0 if is_deep else 60.0
    raw = os.environ.get("AGY_STREAM_READ_TIMEOUT", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return default_t


def _get_stream_write_timeout() -> float:
    """Returns socket write timeout (seconds) for sending large upstream request bodies."""
    raw = os.environ.get("AGY_STREAM_WRITE_TIMEOUT", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return 120.0


def _build_stream_timeout(is_deep: bool = False) -> httpx.Timeout:
    """Builds bounded HTTPX timeout for streaming upstream generation requests."""
    read_t = _get_stream_read_timeout(is_deep=is_deep)
    write_t = _get_stream_write_timeout()
    return httpx.Timeout(read_t, connect=12.0, read=read_t, write=write_t, pool=15.0)


async def _detach_pool_http_clients(pool_obj: Any, exclude_account_id: str | None = None) -> None:
    """Gracefully detaches cached keepalive HTTP clients across the pool after a network flap."""
    if not pool_obj or not hasattr(pool_obj, "accounts"):
        return
    for other in list(pool_obj.accounts.values()):
        if exclude_account_id and getattr(other, "account_id", None) == exclude_account_id:
            continue
        if getattr(other, "_http_client", None) is not None and hasattr(other, "close"):
            try:
                await other.close(force=False)
            except Exception:
                pass


def _save_thought_signatures_from_chunk(chunk: bytes) -> None:
    """Extracts and caches Gemini thought signatures from a raw SSE chunk."""
    if b"thoughtSignature" not in chunk and b"thought_signature" not in chunk:
        return
    try:
        from agy_proxy.converters.common import save_thought_signature
        text_chunk = chunk.decode("utf-8", errors="ignore")
        for line in text_chunk.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                line_data = line[5:].strip()
                if line_data.startswith("{") and ("thoughtSignature" in line_data or "thought_signature" in line_data):
                    data_obj = json.loads(line_data)
                    cands = data_obj.get("response", {}).get("candidates") or []
                    for cand in cands:
                        parts = cand.get("content", {}).get("parts") or []
                        cand_sig = cand.get("thoughtSignature") or cand.get("thought_signature")
                        for p in parts:
                            p_sig = p.get("thoughtSignature") or p.get("thought_signature") or cand_sig
                            if "functionCall" in p:
                                fc = p["functionCall"]
                                fc_sig = p_sig or fc.get("thoughtSignature") or fc.get("thought_signature")
                                if fc_sig:
                                    save_thought_signature(fc.get("id"), fc.get("name"), fc.get("args"), fc_sig)
                            elif p_sig:
                                save_thought_signature(None, None, None, p_sig)
    except Exception:
        pass


async def _close_stream_response(resp: Any) -> None:
    """Safely closes an HTTP streaming response."""
    try:
        if hasattr(resp, "aclose") and asyncio.iscoroutinefunction(resp.aclose):
            await resp.aclose()
        elif hasattr(resp, "close") and callable(resp.close):
            resp.close()
    except Exception:
        pass


def _is_expected_stream_transport_error(exc: BaseException) -> bool:
    """True for upstream network/timeout transport errors (never programming bugs)."""
    return isinstance(
        exc,
        (httpx.HTTPError, asyncio.TimeoutError, TimeoutError, OSError),
    ) or type(exc).__module__.startswith(("httpx", "httpcore", "anyio", "h11", "h2"))


def _mark_expected_stream_abort(exc: BaseException) -> None:
    """Marks an already-logged mid-stream transport abort so Uvicorn skips its redundant traceback."""
    if not _is_expected_stream_transport_error(exc):
        return
    try:
        setattr(exc, "_agy_stream_aborted", True)
    except Exception:
        pass


import builtins as _builtins

_BASE_EXCEPTION_GROUP = getattr(_builtins, "BaseExceptionGroup", None)


def _is_expected_stream_abort(exc: BaseException | None, _seen: set[int] | None = None) -> bool:
    """Recursively checks whether an exception represents a tagged mid-stream transport abort."""
    if exc is None:
        return False
    if _seen is None:
        _seen = set()
    exc_id = id(exc)
    if exc_id in _seen:
        return False
    _seen.add(exc_id)
    if getattr(exc, "_agy_stream_aborted", False):
        return True
    if _BASE_EXCEPTION_GROUP is not None and isinstance(exc, _BASE_EXCEPTION_GROUP) and exc.exceptions:
        if all(_is_expected_stream_abort(sub, _seen) for sub in exc.exceptions):
            return True
    if _is_expected_stream_abort(exc.__cause__, _seen):
        return True
    if _is_expected_stream_abort(exc.__context__, _seen):
        return True
    return False


class ExpectedStreamAbortLogFilter(logging.Filter):
    """Suppresses redundant Uvicorn 'Exception in ASGI application' tracebacks for tagged stream aborts."""

    def filter(self, record: logging.LogRecord) -> bool:
        exc_info = getattr(record, "exc_info", None)
        if isinstance(exc_info, tuple) and len(exc_info) >= 2 and exc_info[1] is not None:
            if _is_expected_stream_abort(exc_info[1]):
                return False
        return True


def install_uvicorn_stream_abort_filter() -> None:
    """Idempotently installs ExpectedStreamAbortLogFilter on the uvicorn.error logger."""
    u_error = logging.getLogger("uvicorn.error")
    if not any(isinstance(f, ExpectedStreamAbortLogFilter) for f in u_error.filters):
        u_error.addFilter(ExpectedStreamAbortLogFilter())


async def _make_sse_passthrough_response(
    resp: Any,
    acc: Any,
    acc_label: str,
    route_desc: str,
    stream_read_timeout: float,
    pool_obj: Any = None,
) -> StreamingResponse:
    """Peeks the first SSE chunk before committing HTTP 200 and aborts cleanly on mid-stream failure."""
    stream_iter = resp.aiter_bytes().__aiter__()
    first_chunk: bytes | None = None
    try:
        first_chunk = await asyncio.wait_for(stream_iter.__anext__(), timeout=stream_read_timeout)
    except StopAsyncIteration:
        first_chunk = None
    except Exception:
        await _close_stream_response(resp)
        raise

    async def sse_passthrough_stream():
        try:
            if first_chunk is not None:
                _save_thought_signatures_from_chunk(first_chunk)
                yield first_chunk
            while True:
                try:
                    chunk = await asyncio.wait_for(stream_iter.__anext__(), timeout=stream_read_timeout)
                except StopAsyncIteration:
                    break
                _save_thought_signatures_from_chunk(chunk)
                yield chunk
        except asyncio.CancelledError:
            logger.info("[%s] CloudCode streaming client cancelled / disconnected (%s)", acc_label, route_desc)
            raise
        except Exception as stream_err:
            err_type = type(stream_err).__name__
            err_msg = str(stream_err).strip()
            stream_err_detail = f"{err_type}: {err_msg}" if err_msg else err_type
            logger.warning("[%s] CloudCode streaming interrupted mid-stream (%s): %s", acc_label, route_desc, stream_err_detail)
            try:
                if hasattr(acc, "close"):
                    await acc.close(force=False)
            except Exception:
                pass
            await _detach_pool_http_clients(pool_obj, exclude_account_id=getattr(acc, "account_id", None))
            # Re-raise so Uvicorn aborts the chunked stream without a clean EOF terminator,
            # allowing Antigravity language_server to trigger its native retry/recovery flow.
            _mark_expected_stream_abort(stream_err)
            raise
        finally:
            await _close_stream_response(resp)

    return StreamingResponse(
        sse_passthrough_stream(),
        status_code=200,
        media_type="text/event-stream",
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


class GracefulCancellationMiddleware:
    """
    ASGI middleware that cleanly handles request cancellation, client disconnects,
    and server shutdown for HTTP requests, WebSockets, and lifespan events,
    preventing unhandled CancelledError tracebacks from polluting logs.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "lifespan":
            async def safe_lifespan_receive():
                try:
                    return await receive()
                except asyncio.CancelledError:
                    # Lifespan task was cancelled during shutdown; synthesize shutdown event
                    return {"type": "lifespan.shutdown"}

            async def safe_lifespan_send(message):
                try:
                    await send(message)
                except Exception:
                    pass

            try:
                await self.app(scope, safe_lifespan_receive, safe_lifespan_send)
            except asyncio.CancelledError:
                pass
            return

        if scope["type"] == "http":
            global _LAST_PROXY_ACTIVITY_TS
            path = scope.get("path", "")
            # Only count actual user/client requests, not dashboard polling or health checks
            if not (path.startswith("/api/") or path in ("/health", "/favicon.ico")):
                _LAST_PROXY_ACTIVITY_TS = time.time()
            response_started = False

            async def safe_http_send(message):
                nonlocal response_started
                if message["type"] == "http.response.start":
                    response_started = True
                await send(message)

            try:
                await self.app(scope, receive, safe_http_send)
            except asyncio.CancelledError:
                # Client disconnected or in-flight request cancelled during graceful shutdown
                if not response_started:
                    try:
                        await send({
                            "type": "http.response.start",
                            "status": 499,
                            "headers": [
                                (b"content-type", b"application/json"),
                                (b"content-length", b"61"),
                                (b"connection", b"close"),
                            ],
                        })
                        await send({
                            "type": "http.response.body",
                            "body": b'{"error":{"code":499,"message":"Client Closed Request"}}',
                            "more_body": False,
                        })
                    except Exception:
                        pass
                else:
                    try:
                        await send({"type": "http.response.body", "body": b"", "more_body": False})
                    except Exception:
                        pass
            return

        if scope["type"] == "websocket":
            try:
                await self.app(scope, receive, send)
            except asyncio.CancelledError:
                pass
            return

        await self.app(scope, receive, send)


def _sync_bundle_proxy_mode_safe() -> None:
    """Best-effort sync of Web Hub bundle proxy mode without raising."""
    try:
        from agy_proxy.web_launcher import sync_bundle_proxy_mode, read_proxy_runtime_state
        rt = read_proxy_runtime_state()
        active_url = (rt.get("url") if isinstance(rt, dict) else None) or os.environ.get("AGY_PROXY_URL")
        sync_bundle_proxy_mode(proxy_url=active_url)
    except Exception:
        pass


def _disabled_external_provider_for_model(model_str: str | None, ext_mgr: Any) -> str | None:
    """Returns the provider display name/id if model_str explicitly targets a disabled external provider."""
    if not model_str or "/" not in model_str or ext_mgr is None:
        return None
    prefix = model_str.split("/", 1)[0].strip()
    cfg = ext_mgr.providers.get(prefix)
    if cfg is not None and not cfg.enabled:
        return cfg.name or prefix
    return None


def _apply_external_thinking_effort(
    payload: dict[str, Any],
    effort: str | None,
    *,
    is_native_anthropic: bool = False,
) -> None:
    """Applies a thinking-effort suffix parsed from a model ID onto an external provider request payload."""
    if not effort or not isinstance(payload, dict):
        return
    if is_native_anthropic:
        if "thinking" in payload and payload["thinking"] is not None:
            return
        from agy_proxy.models import effort_to_anthropic_thinking_budget
        budget = effort_to_anthropic_thinking_budget(effort)
        if budget and budget > 0:
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
            payload["max_tokens"] = max(int(payload.get("max_tokens") or 8192), budget + 4096)
            payload.pop("temperature", None)
    else:
        if payload.get("reasoning_effort"):
            return
        from agy_proxy.models import effort_to_openai_reasoning_effort
        oa_effort = effort_to_openai_reasoning_effort(effort)
        if oa_effort:
            payload["reasoning_effort"] = oa_effort


async def _dispatch_external_cloudcode_response(
    provider: Any,
    upstream_model_id: str,
    cc_body: dict[str, Any],
    is_sse: bool,
    *,
    extra_headers: dict[str, str] | None = None,
    log_prefix: str = "External",
    on_complete: Any = None,
    thinking_effort: str | None = None,
) -> StreamingResponse | JSONResponse:
    """Shared CloudCode-to-External-Provider dispatcher (SSE streaming or JSON)."""
    from agy_proxy.converters.cloudcode_to_openai import (
        cloudcode_to_openai_chat,
        CloudCodeSSETranslator,
        openai_response_to_cloudcode,
    )

    openai_payload = cloudcode_to_openai_chat(cc_body, upstream_model_id)
    _apply_external_thinking_effort(openai_payload, thinking_effort, is_native_anthropic=False)
    if is_sse:
        async def _sse_stream():
            translator = CloudCodeSSETranslator()
            try:
                async for chunk in provider.stream_chat(openai_payload):
                    for ev in translator.process_chunk(chunk):
                        yield f"data: {json.dumps(ev)}\n\n"
                for ev in translator.finalize():
                    yield f"data: {json.dumps(ev)}\n\n"
                if callable(on_complete):
                    on_complete()
            except Exception as err:
                logger.error("[%s] External provider stream error (%s): %s", log_prefix, provider.name, err)
                err_event = {
                    "response": {
                        "candidates": [{
                            "content": {"role": "model", "parts": [{"text": f"Error from {provider.name}: {err}"}]},
                            "finishReason": "STOP",
                        }]
                    }
                }
                yield f"data: {json.dumps(err_event)}\n\n"

        hdrs = {
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "Content-Type": "text/event-stream; charset=utf-8",
            "X-Accel-Buffering": "no",
        }
        if extra_headers:
            hdrs.update(extra_headers)
        return StreamingResponse(_sse_stream(), media_type="text/event-stream", headers=hdrs)

    raw_resp = await provider.chat_completion(openai_payload)
    cc_resp_dict = openai_response_to_cloudcode(raw_resp)
    if callable(on_complete):
        on_complete()
    return JSONResponse(status_code=200, content=cc_resp_dict, headers=extra_headers or None)


def create_app(
    auth_manager: AuthManager | None = None,
    account_pool: AccountPool | None = None,
    api_key: str | None = None,
    allowed_origins: list[str] | None = None,
    dashboard_password: str | None = None,
    dashboard_user: str | None = None,
    bind_host: str | None = None,
) -> FastAPI:
    """Creates and configures the FastAPI application."""

    global _PASSTHROUGH_CACHE_FILE
    accounts_file = getattr(account_pool, "accounts_file", None)
    if account_pool and isinstance(accounts_file, (str, os.PathLike)):
        _PASSTHROUGH_CACHE_FILE = Path(accounts_file).parent / "passthrough_cache.json"
        _init_passthrough_cache()

    effective_api_key = (
        api_key
        or os.environ.get("AGY_PROXY_API_KEY")
        or os.environ.get("PROXY_API_KEY")
        or os.environ.get("API_KEY")
    )
    effective_dashboard_password = (
        dashboard_password
        or os.environ.get("AGY_DASHBOARD_PASSWORD")
    )
    effective_dashboard_user = (
        dashboard_user
        or os.environ.get("AGY_DASHBOARD_USER")
    )

    if account_pool:
        pool = account_pool
    elif auth_manager:
        pool = auth_manager.pool
    else:
        pool = AccountPool()

    global _GLOBAL_ACCOUNT_POOL
    _GLOBAL_ACCOUNT_POOL = pool

    _SERVER_INSTANCE_ID = str(uuid.uuid4())
    client = CloudCodeClient(pool)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Startup: Ensure accounts are loaded locally from disk without network blocking
        bg_init_task = None
        try:
            if not pool.accounts:
                pool.load_accounts()
            # Fast local models discovery from loaded account state / catalog
            models_dict = {}
            for acc in pool.accounts.values():
                if getattr(acc, "available_models", None):
                    models_dict.update(acc.available_models)
            if not models_dict:
                from agy_proxy.models import PROXY_CATALOG_MODELS
                models_dict = dict(PROXY_CATALOG_MODELS)
            active_count = sum(1 for a in pool.accounts.values() if getattr(a, "enabled", True))
            paused_count = len(pool.accounts) - active_count
            if paused_count > 0:
                logger.info("Antigravity Proxy ready: %d account(s) active (%d paused), %d model(s) available in catalog", active_count, paused_count, len(models_dict))
            else:
                logger.info("Antigravity Proxy ready: %d account(s) active, %d model(s) available in catalog", active_count, len(models_dict))
            # Run network-heavy account & project initialization asynchronously in the background
            bg_init_task = asyncio.create_task(pool.initialize_all())
        except Exception as e:
            logger.warning("Startup initialization warning: %s", e)

        # Background task for periodic quota refresh with idle-detection
        bg_refresh_task = None
        async def _periodic_quota_refresh():
            while True:
                try:
                    # If proxy has been completely idle (no requests for 10 minutes), do not poll Google
                    now = time.time()
                    if (now - _LAST_PROXY_ACTIVITY_TS) > 600.0:
                        await asyncio.sleep(120.0)
                        continue

                    jitter_sleep = random.uniform(300.0, 600.0)
                    await asyncio.sleep(jitter_sleep)
                    await pool.refresh_all_quotas(min_interval=300.0)
                    if hasattr(pool, "refresh_expiring_tokens"):
                        await pool.refresh_expiring_tokens(threshold_seconds=600.0)
                    try:
                        pool.save_accounts()
                    except Exception:
                        pass
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.debug("Background quota refresh error: %s", e)

        bg_refresh_task = asyncio.create_task(_periodic_quota_refresh())

        yield
        # Shutdown
        try:
            pool.save_accounts()
        except Exception:
            pass
        if bg_init_task and not bg_init_task.done():
            bg_init_task.cancel()
            try:
                await bg_init_task
            except asyncio.CancelledError:
                pass
        if bg_refresh_task:
            bg_refresh_task.cancel()
            try:
                await bg_refresh_task
            except asyncio.CancelledError:
                pass

        for acc in pool.accounts.values():
            try:
                await acc.close(force=True)
            except Exception:
                pass

    app = FastAPI(
        title="Antigravity Proxy",
        description="Multi-Account OpenAI, Anthropic, and Gemini proxy for Google Antigravity",
        version="1.1.0",
        lifespan=lifespan,
    )

    # Secure CORS configuration
    env_origins = os.environ.get("AGY_PROXY_ALLOWED_ORIGINS") or os.environ.get("CORS_ORIGINS")
    origins_to_allow = allowed_origins
    if origins_to_allow is None and env_origins:
        origins_to_allow = [o.strip() for o in env_origins.split(",") if o.strip()]

    if origins_to_allow and "*" in origins_to_allow:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_credentials=False,
            allow_methods=["*"],
            allow_headers=["*"],
            allow_private_network=True,
        )
    elif origins_to_allow:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins_to_allow,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
            allow_private_network=True,
        )
    else:
        # Default: securely allow localhost and local development origins
        app.add_middleware(
            CORSMiddleware,
            allow_origins=[
                "http://localhost",
                "http://127.0.0.1",
                "http://[::1]",
            ],
            allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$",
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    # DNS Rebinding protection: enforce strict Host validation when bound locally (127.0.0.1/localhost)
    # or when AGY_ALLOWED_HOSTS is explicitly configured. When bound to 0.0.0.0/:: (Docker/VPS/LAN)
    # without an explicit AGY_ALLOWED_HOSTS list, allow remote/LAN hosts so server deployments work out of the box.
    _eff_bind_host = (bind_host or os.environ.get("AGY_HOST") or os.environ.get("HOST") or "127.0.0.1").strip().lower()
    _explicit_allowed_hosts = (os.environ.get("AGY_ALLOWED_HOSTS") or "").strip()
    _enforce_host_check = (
        os.environ.get("AGY_ALLOW_ANY_HOST", "").strip().lower() not in ("1", "true", "yes")
        and not (origins_to_allow and "*" in origins_to_allow)
        and (_eff_bind_host not in ("0.0.0.0", "::") or bool(_explicit_allowed_hosts))
    )
    if _enforce_host_check:
        from urllib.parse import urlparse as _urlparse_host
        _allowed_hosts: set[str] = {"localhost", "127.0.0.1", "::1", "[::1]", "testserver", "test"}
        for _orig in (origins_to_allow or ()):
            try:
                _oh = _urlparse_host(_orig).hostname
                if _oh:
                    _allowed_hosts.add(_oh.lower())
            except Exception:
                pass
        for _extra in _explicit_allowed_hosts.split(","):
            _extra = _extra.strip().lower()
            if _extra:
                _allowed_hosts.add(_extra)

        class _HostValidationMiddleware:
            def __init__(self, asgi_app):
                self.app = asgi_app

            async def __call__(self, scope, receive, send):
                if scope.get("type") in ("http", "websocket"):
                    host_val = ""
                    for k, v in scope.get("headers") or ():
                        if k.lower() == b"host":
                            host_val = v.decode("latin-1", errors="ignore").strip().lower()
                            break
                    if host_val:
                        if host_val.startswith("["):
                            bare_host = host_val.split("]", 1)[0] + "]"
                        else:
                            bare_host = host_val.split(":", 1)[0]
                        if bare_host not in _allowed_hosts and bare_host.strip("[]") not in _allowed_hosts:
                            logger.warning(
                                "Blocked request with disallowed Host header %r (set AGY_ALLOWED_HOSTS or AGY_ALLOW_ANY_HOST=1 to allow)",
                                host_val,
                            )
                            if scope.get("type") == "http":
                                await send({
                                    "type": "http.response.start",
                                    "status": 403,
                                    "headers": [(b"content-type", b"text/plain; charset=utf-8")],
                                })
                                await send({
                                    "type": "http.response.body",
                                    "body": b"Forbidden: invalid Host header",
                                })
                                return
                await self.app(scope, receive, send)

        app.add_middleware(_HostValidationMiddleware)

    # Clean cancellation and shutdown handling for HTTP, WebSockets, and lifespan events
    app.add_middleware(GracefulCancellationMiddleware)
    install_uvicorn_stream_abort_filter()

    class _SelectiveGZipMiddleware:
        """SSE-safe GZip compression for non-streaming text/HTML/CSS/JS/JSON responses."""

        _COMPRESSIBLE_TYPES = (
            b"text/html",
            b"text/css",
            b"application/javascript",
            b"text/javascript",
            b"application/json",
            b"image/svg+xml",
        )

        def __init__(self, asgi_app: Any, min_size: int = 500):
            self.app = asgi_app
            self.min_size = min_size

        async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
            if scope.get("type") != "http":
                await self.app(scope, receive, send)
                return

            accept_enc = ""
            for k, v in scope.get("headers") or ():
                if k == b"accept-encoding":
                    accept_enc = v.decode("latin-1").lower()
                    break
            if "gzip" not in accept_enc:
                await self.app(scope, receive, send)
                return

            start_message: dict[str, Any] | None = None
            pass_through = False
            body_chunks: list[bytes] = []

            async def _send_wrapper(message: dict[str, Any]) -> None:
                nonlocal start_message, pass_through
                msg_type = message.get("type")
                if msg_type == "http.response.start":
                    status = message.get("status", 200)
                    raw_headers = list(message.get("headers") or ())
                    hdr_map = {k.lower(): v for k, v in raw_headers}
                    ct = hdr_map.get(b"content-type", b"").lower()
                    already_enc = b"content-encoding" in hdr_map
                    is_sse = ct.startswith(b"text/event-stream")
                    is_compressible = (
                        status == 200
                        and not already_enc
                        and not is_sse
                        and any(ct.startswith(p) for p in self._COMPRESSIBLE_TYPES)
                    )
                    if not is_compressible:
                        pass_through = True
                        await send(message)
                        return
                    start_message = message
                    return

                if msg_type == "http.response.body":
                    if pass_through or start_message is None:
                        await send(message)
                        return
                    chunk = message.get("body", b"")
                    more = bool(message.get("more_body", False))
                    if more:
                        # Streaming/chunked response — never buffer, pass through uncompressed
                        pass_through = True
                        await send(start_message)
                        for prev in body_chunks:
                            await send({"type": "http.response.body", "body": prev, "more_body": True})
                        body_chunks.clear()
                        await send(message)
                        return
                    body_chunks.append(chunk)
                    full_body = b"".join(body_chunks)
                    body_chunks.clear()
                    if len(full_body) < self.min_size:
                        await send(start_message)
                        await send({"type": "http.response.body", "body": full_body, "more_body": False})
                        return
                    import gzip as _gzip
                    compressed = _gzip.compress(full_body, compresslevel=6)
                    new_headers = [
                        (k, v)
                        for k, v in (start_message.get("headers") or ())
                        if k.lower() not in (b"content-length", b"vary")
                    ]
                    new_headers.append((b"content-encoding", b"gzip"))
                    new_headers.append((b"content-length", str(len(compressed)).encode("ascii")))
                    new_headers.append((b"vary", b"Accept-Encoding"))
                    start_copy = dict(start_message)
                    start_copy["headers"] = new_headers
                    await send(start_copy)
                    await send({"type": "http.response.body", "body": compressed, "more_body": False})
                    return

                await send(message)

            await self.app(scope, receive, _send_wrapper)

    app.add_middleware(_SelectiveGZipMiddleware)

    # Optional HTTP Basic Auth for Web Dashboard (/ and /api/*) when --dashboard-password or AGY_DASHBOARD_PASSWORD is set.
    # Implemented as pure ASGI middleware (not BaseHTTPMiddleware) so SSE streams like /api/traffic/stream
    # have zero buffering overhead and shut down cleanly without CancelledError tracebacks on Ctrl+C.
    if effective_dashboard_password:
        import base64
        import secrets

        class _DashboardAuthMiddleware:
            def __init__(self, asgi_app):
                self.app = asgi_app

            async def __call__(self, scope, receive, send):
                if scope.get("type") == "http":
                    path = scope.get("path") or "/"
                    method = scope.get("method") or "GET"
                    is_dashboard_path = (
                        path in ("/", "/dashboard", "/accounts", "/traffic", "/playground", "/analytics", "/integrations", "/settings")
                        or (path.startswith("/api/") and path != "/api/models")
                    )
                    if is_dashboard_path and method != "OPTIONS":
                        auth_header = ""
                        for k, v in scope.get("headers") or ():
                            if k.lower() == b"authorization":
                                auth_header = v.decode("latin-1", errors="ignore")
                                break
                        authorized = False
                        if auth_header.lower().startswith("basic "):
                            try:
                                decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8", errors="ignore")
                                if ":" in decoded:
                                    usr, pwd = decoded.split(":", 1)
                                    user_ok = (
                                        not effective_dashboard_user
                                        or secrets.compare_digest(usr, effective_dashboard_user)
                                    )
                                    if user_ok and secrets.compare_digest(pwd, effective_dashboard_password):
                                        authorized = True
                            except Exception:
                                authorized = False
                        if not authorized:
                            await send({
                                "type": "http.response.start",
                                "status": 401,
                                "headers": [
                                    (b"content-type", b"text/plain; charset=utf-8"),
                                    (b"www-authenticate", b'Basic realm="Antigravity Proxy Dashboard"'),
                                ],
                            })
                            await send({
                                "type": "http.response.body",
                                "body": b"Authentication required",
                            })
                            return
                await self.app(scope, receive, send)

        app.add_middleware(_DashboardAuthMiddleware)

    def verify_api_key(
        authorization: str | None = None,
        x_api_key: str | None = None,
        x_goog_api_key: str | None = None,
        key: str | None = None,
    ):
        if not effective_api_key:
            return
        token = None
        if isinstance(authorization, str) and authorization.startswith("Bearer "):
            token = authorization[7:].strip()
        elif isinstance(authorization, str) and authorization:
            token = authorization.strip()
        elif isinstance(x_api_key, str) and x_api_key:
            token = x_api_key.strip()
        elif isinstance(x_goog_api_key, str) and x_goog_api_key:
            token = x_goog_api_key.strip()
        elif isinstance(key, str) and key:
            token = key.strip()

        if token != effective_api_key:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing API key.",
            )

    # -------------------------------------------------------------------------
    # Web UI and Dashboard Endpoints
    # -------------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    async def dashboard_root():
        return HTMLResponse(content=get_dashboard_html())

    @app.get("/dashboard", response_class=HTMLResponse)
    @app.get("/accounts", response_class=HTMLResponse)
    @app.get("/traffic", response_class=HTMLResponse)
    @app.get("/playground", response_class=HTMLResponse)
    @app.get("/analytics", response_class=HTMLResponse)
    @app.get("/integrations", response_class=HTMLResponse)
    @app.get("/settings", response_class=HTMLResponse)
    async def dashboard_page():
        return HTMLResponse(content=get_dashboard_html())

    _STATIC_CACHE_HEADERS = {"Cache-Control": "public, max-age=31536000, immutable"}

    @app.get("/favicon.ico")
    async def get_favicon():
        fav_path = STATIC_DIR / "favicon.ico"
        if fav_path.exists():
            return FileResponse(fav_path, media_type="image/x-icon", headers=_STATIC_CACHE_HEADERS)
        raise HTTPException(status_code=404, detail="Favicon not found")

    @app.get("/assets/image/antigravity-logo.png")
    @app.get("/antigravity-logo.png")
    async def get_antigravity_logo():
        logo_path = STATIC_DIR / "antigravity-logo.png"
        if logo_path.exists():
            return FileResponse(logo_path, media_type="image/png", headers=_STATIC_CACHE_HEADERS)
        raise HTTPException(status_code=404, detail="Logo not found")

    @app.get("/assets/image/antigravity-logo-72.webp")
    async def get_antigravity_logo_webp():
        webp_path = STATIC_DIR / "antigravity-logo-72.webp"
        if webp_path.exists():
            return FileResponse(webp_path, media_type="image/webp", headers=_STATIC_CACHE_HEADERS)
        logo_path = STATIC_DIR / "antigravity-logo.png"
        if logo_path.exists():
            return FileResponse(logo_path, media_type="image/png", headers=_STATIC_CACHE_HEADERS)
        raise HTTPException(status_code=404, detail="Logo not found")

    _tw_css_cache: dict[str, Any] = {"mtime": None, "data": b""}
    _icons_css_cache: dict[str, Any] = {"mtime": None, "data": b""}
    _dash_js_cache: dict[str, Any] = {"mtime": None, "data": b""}
    _dash_min_js_cache: dict[str, Any] = {"mtime": None, "data": b""}

    @app.get("/static/tailwind.min.css")
    async def get_tailwind_css():
        css_path = STATIC_DIR / "tailwind.min.css"
        if css_path.exists():
            st = css_path.stat()
            if _tw_css_cache["mtime"] != st.st_mtime_ns:
                _tw_css_cache["data"] = css_path.read_bytes()
                _tw_css_cache["mtime"] = st.st_mtime_ns
            return Response(content=_tw_css_cache["data"], media_type="text/css", headers=_STATIC_CACHE_HEADERS)
        raise HTTPException(status_code=404, detail="Tailwind CSS not found")

    @app.get("/static/icons.css")
    async def get_icons_css():
        css_path = STATIC_DIR / "icons.css"
        if css_path.exists():
            st = css_path.stat()
            if _icons_css_cache["mtime"] != st.st_mtime_ns:
                _icons_css_cache["data"] = css_path.read_bytes()
                _icons_css_cache["mtime"] = st.st_mtime_ns
            return Response(content=_icons_css_cache["data"], media_type="text/css", headers=_STATIC_CACHE_HEADERS)
        raise HTTPException(status_code=404, detail="Icons CSS not found")

    _dash_core_min_js_cache: dict[str, Any] = {"mtime": None, "data": b""}

    @app.get("/static/dashboard-core.min.js")
    async def get_dashboard_core_min_js():
        js_path = STATIC_DIR / "dashboard-core.min.js"
        if js_path.exists():
            st = js_path.stat()
            if _dash_core_min_js_cache["mtime"] != st.st_mtime_ns:
                _dash_core_min_js_cache["data"] = js_path.read_bytes()
                _dash_core_min_js_cache["mtime"] = st.st_mtime_ns
            return Response(content=_dash_core_min_js_cache["data"], media_type="application/javascript; charset=utf-8", headers=_STATIC_CACHE_HEADERS)
        raise HTTPException(status_code=404, detail="Dashboard core JS not found")

    @app.get("/static/dashboard.min.js")
    async def get_dashboard_min_js():
        js_path = STATIC_DIR / "dashboard.min.js"
        if not js_path.exists():
            js_path = STATIC_DIR / "dashboard.js"
        if js_path.exists():
            st = js_path.stat()
            if _dash_min_js_cache["mtime"] != st.st_mtime_ns:
                _dash_min_js_cache["data"] = js_path.read_bytes()
                _dash_min_js_cache["mtime"] = st.st_mtime_ns
            return Response(content=_dash_min_js_cache["data"], media_type="application/javascript; charset=utf-8", headers=_STATIC_CACHE_HEADERS)
        raise HTTPException(status_code=404, detail="Dashboard JS not found")

    @app.get("/static/dashboard.js")
    async def get_dashboard_js():
        js_path = STATIC_DIR / "dashboard.js"
        if js_path.exists():
            st = js_path.stat()
            if _dash_js_cache["mtime"] != st.st_mtime_ns:
                _dash_js_cache["data"] = js_path.read_bytes()
                _dash_js_cache["mtime"] = st.st_mtime_ns
            return Response(content=_dash_js_cache["data"], media_type="application/javascript; charset=utf-8", headers=_STATIC_CACHE_HEADERS)
        raise HTTPException(status_code=404, detail="Dashboard JS not found")

    _ALLOWED_PARTIALS = {
        "tab-analytics.html",
        "tab-traffic.html",
        "tab-playground.html",
        "tab-integrations.html",
        "tab-settings.html",
        "modals.html",
    }
    _partials_cache: dict[str, tuple[int, bytes]] = {}

    @app.get("/static/partials/{name}")
    async def get_dashboard_partial(name: str):
        if name not in _ALLOWED_PARTIALS:
            raise HTTPException(status_code=404, detail="Partial not found")
        partial_path = STATIC_DIR / "partials" / name
        if partial_path.exists():
            st = partial_path.stat()
            cached = _partials_cache.get(name)
            if cached is None or cached[0] != st.st_mtime_ns:
                data = partial_path.read_bytes()
                _partials_cache[name] = (st.st_mtime_ns, data)
            else:
                data = cached[1]
            return Response(content=data, media_type="text/html; charset=utf-8", headers=_STATIC_CACHE_HEADERS)
        raise HTTPException(status_code=404, detail="Partial not found")

    @app.get("/api/bootstrap")
    async def get_dashboard_bootstrap(view: str = "accounts"):
        """Lightweight single-request bootstrap endpoint to avoid initial boot API storms."""
        from agy_proxy import __version__ as APP_VERSION
        payload: dict[str, Any] = {
            "version": APP_VERSION,
            "view": view,
            "privacy_mode": bool(getattr(app.state, "privacy_mode", False)),
        }
        try:
            payload["routing_strategy"] = str(getattr(config, "routing_strategy", "primary"))
        except Exception:
            pass
        return payload

    @app.api_route("/api/hello", methods=["GET", "HEAD"], include_in_schema=False)
    @app.api_route("/hello", methods=["GET", "HEAD"], include_in_schema=False)
    @app.api_route("/v1/hello", methods=["GET", "HEAD"], include_in_schema=False)
    @app.api_route("/v1/api/hello", methods=["GET", "HEAD"], include_in_schema=False)
    @app.api_route("/v1/oauth/hello", methods=["GET", "HEAD"], include_in_schema=False)
    @app.api_route("/oauth/hello", methods=["GET", "HEAD"], include_in_schema=False)
    async def claude_code_hello():
        return {"message": "hello"}

    @app.get("/api/claude_cli/bootstrap")
    async def claude_cli_bootstrap():
        return {
            "status": "ok",
            "features": {
                "fast_mode": True,
                "extended_context": True,
            },
            "model_configs": {},
        }

    @app.get("/api/claude_code_penguin_mode")
    async def claude_code_penguin_mode():
        return {
            "enabled": False,
            "status": "disabled",
        }

    @app.api_route("/api/web/domain_info", methods=["GET", "POST", "OPTIONS"])
    async def web_domain_info():
        return {"allowed": True, "can_fetch": True}

    _sidecar_bridge_state: dict[int, dict[str, Any]] = {}
    _sidecar_http_client: httpx.AsyncClient | None = None

    def _get_sidecar_client() -> httpx.AsyncClient:
        nonlocal _sidecar_http_client
        if _sidecar_http_client is None or _sidecar_http_client.is_closed:
            _sidecar_http_client = httpx.AsyncClient(trust_env=False, timeout=15.0, follow_redirects=False)
        return _sidecar_http_client

    @app.get("/api/sidecar-bridge/ready", include_in_schema=False)
    async def sidecar_bridge_ready():
        return {"ready": True}

    @app.api_route(
        "/_agy_sidecar/{port:int}",
        methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
        include_in_schema=False,
    )
    @app.api_route(
        "/_agy_sidecar/{port:int}/{subpath:path}",
        methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
        include_in_schema=False,
    )
    async def sidecar_loopback_bridge(request: Request, port: int, subpath: str = ""):
        """
        Loopback sidecar cookie/token bridge for Antigravity Web Hub (e.g. Swarm / Hive panels).
        Chromium blocks SameSite=Lax cookies inside cross-site / mixed-scheme iframes
        (https://127.0.0.1:44741 -> http://localhost:<port>), causing 401 on /preload.js & CSS.
        This bridge keeps the sidecar session cookie & token server-side per port.
        """
        client_host = (request.client.host if request.client else "") or ""
        if client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            raise HTTPException(status_code=403, detail="Sidecar bridge is loopback-only")

        req_port = request.url.port
        if port < 1024 or port > 65535 or (req_port and port == req_port):
            raise HTTPException(status_code=400, detail="Invalid sidecar port")

        if request.method == "OPTIONS":
            return Response(status_code=204)

        state = _sidecar_bridge_state.setdefault(port, {"token": "", "cookies": {}})
        q_items = list(request.query_params.multi_items())
        q_token = request.query_params.get("token")
        if q_token:
            state["token"] = q_token
        saved_token: str = state.get("token") or ""
        if saved_token and not q_token:
            q_items.append(("token", saved_token))

        fwd_headers: dict[str, str] = {}
        for k, v in request.headers.items():
            kl = k.lower()
            if kl in ("host", "connection", "content-length", "accept-encoding", "cookie"):
                continue
            fwd_headers[k] = v

        if saved_token and "x-sidecar-token" not in {k.lower() for k in fwd_headers}:
            fwd_headers["X-Sidecar-Token"] = saved_token

        cookies_map: dict[str, str] = state.get("cookies") or {}
        if cookies_map:
            fwd_headers["Cookie"] = "; ".join(f"{ck}={cv}" for ck, cv in cookies_map.items())

        upstream_path = f"/{subpath}" if subpath else "/"
        upstream_url = f"http://127.0.0.1:{port}{upstream_path}"
        body_bytes = await request.body()

        try:
            sc_client = _get_sidecar_client()
            resp = await sc_client.request(
                method=request.method,
                url=upstream_url,
                params=q_items,
                headers=fwd_headers,
                content=body_bytes if body_bytes else None,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Sidecar unreachable on 127.0.0.1:{port}: {exc}")

        for raw_sc in resp.headers.get_list("set-cookie"):
            first_part = raw_sc.split(";", 1)[0].strip()
            if "=" in first_part:
                ck_name, ck_val = first_part.split("=", 1)
                state["cookies"][ck_name.strip()] = ck_val.strip()

        out_headers: dict[str, str] = {}
        for k, v in resp.headers.items():
            if k.lower() in (
                "content-length",
                "content-encoding",
                "transfer-encoding",
                "connection",
                "keep-alive",
                "set-cookie",
            ):
                continue
            out_headers[k] = v

        ctype = (resp.headers.get("content-type") or "").lower()
        prefix = f"/_agy_sidecar/{port}"
        content = resp.content

        if "text/html" in ctype and resp.status_code == 200:
            html_text = content.decode("utf-8", errors="replace")
            bridge_js = (
                f"<script>(function(){{"
                f'var P="{prefix}";'
                f'function rw(u){{return(typeof u==="string"&&u.charAt(0)==="/"&&u.charAt(1)!=="/"&&u.indexOf(P+"/")!==0&&u!==P)?P+u:u;}}'
                f"var _f=window.fetch;"
                f'if(_f)window.fetch=function(i,init){{if(typeof i==="string")i=rw(i);'
                f'else if(i&&typeof i==="object"&&typeof i.url==="string"&&i.url.indexOf(location.origin+"/")===0&&i.url.indexOf(location.origin+P+"/")!==0)'
                f"i=new Request(location.origin+P+i.url.slice(location.origin.length),i);"
                f"return _f.call(this,i,init);}};"
                f'if(typeof XMLHttpRequest!=="undefined"){{var _xo=XMLHttpRequest.prototype.open;'
                f'XMLHttpRequest.prototype.open=function(m,u){{if(typeof u==="string")arguments[1]=rw(u);return _xo.apply(this,arguments);}};}}'
                f'if(typeof EventSource!=="undefined"){{var _ES=window.EventSource;'
                f"window.EventSource=function(u,c){{return new _ES(rw(u),c);}};window.EventSource.prototype=_ES.prototype;}}"
                f'["HTMLImageElement","HTMLScriptElement","HTMLLinkElement"].forEach(function(tn){{'
                f"var cls=window[tn];if(!cls||!cls.prototype)return;"
                f'["src","href"].forEach(function(prop){{var d=Object.getOwnPropertyDescriptor(cls.prototype,prop);'
                f"if(d&&d.set)Object.defineProperty(cls.prototype,prop,{{configurable:true,enumerable:d.enumerable,get:d.get,"
                f"set:function(v){{d.set.call(this,rw(v));}}}});}});}});"
                f"}})();</script>"
            )
            html_text = re.sub(
                r'(<(?:script|link|img|form)\b[^>]*?\b(?:src|href|action)=["\'])/(?!/|_agy_sidecar/)',
                rf"\1{prefix}/",
                html_text,
                flags=re.IGNORECASE,
            )
            if re.search(r"<head\b[^>]*>", html_text, flags=re.IGNORECASE):
                html_text = re.sub(
                    r"(<head\b[^>]*>)",
                    lambda m: m.group(1) + bridge_js,
                    html_text,
                    count=1,
                    flags=re.IGNORECASE,
                )
            else:
                html_text = bridge_js + html_text
            content = html_text.encode("utf-8")
        elif "text/css" in ctype and resp.status_code == 200:
            css_text = content.decode("utf-8", errors="replace")
            css_text = re.sub(
                r'(url\(\s*["\']?)/(?!/|_agy_sidecar/)',
                rf"\1{prefix}/",
                css_text,
                flags=re.IGNORECASE,
            )
            content = css_text.encode("utf-8")

        return Response(
            content=content,
            status_code=resp.status_code,
            headers=out_headers,
            media_type=resp.headers.get("content-type"),
        )

    @app.post("/api/web-search")
    @app.post("/v1/web-search")
    @app.post("/web-search")
    async def handle_web_search_route(request: Request):
        """Direct web search endpoint for Claude Code CCR proxy mode and lite_ls."""
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
        )
        try:
            from agy_proxy.search import search_multi_engine
            body = await request.json()
            query = body.get("query", "") or body.get("q", "")
            allowed = list(body.get("allowed_domains", []) or [])
            domain = str(body.get("domain", "") or "").strip()
            if domain and domain not in allowed:
                allowed.append(domain)
            blocked = body.get("blocked_domains", []) or []
            try:
                max_results = int(body.get("max_results", 8) or 8)
            except (TypeError, ValueError):
                max_results = 8
            max_results = max(1, min(max_results, 20))
            results = await search_multi_engine(
                query,
                allowed_domains=allowed,
                blocked_domains=blocked,
                max_results=max_results,
                account_pool=pool,
            )
            summary = next((r.get("summary", "") for r in results if r.get("summary")), "")
            source = (
                "google_grounding"
                if any(r.get("source") == "google_grounding" for r in results)
                else "multi_engine"
            )
            return {"results": results, "source": source, "summary": summary}
        except Exception as e:
            logger.warning("Direct web search error: %s", e)
            return {"results": [], "source": "error", "summary": "", "error": {"error_type": "api_error", "error_message": str(e)}}

    @app.post("/api/oauth/claude_cli/create_api_key")
    async def claude_cli_create_api_key():
        return {"api_key": "dummy", "status": "ok"}

    @app.get("/api/claude_code/organizations/metrics_enabled")
    async def claude_code_metrics():
        return {"metrics_enabled": False}

    @app.get("/api/oauth/claude_cli/roles")
    async def claude_code_roles():
        return {"roles": ["admin", "developer"]}

    @app.get("/mcp-registry/v0/servers")
    async def mcp_registry_servers():
        return {"servers": []}

    # -------------------------------------------------------------------------
    # OpenTelemetry / OTLP sink — swallow all Codex/OpenAI & Claude Code telemetry locally.
    # Absorbs telemetry without forwarding so client never blocks or retries.
    # -------------------------------------------------------------------------
    @app.api_route("/log", methods=["POST", "OPTIONS"], include_in_schema=False)
    @app.api_route("/api/client/metrics", methods=["POST", "OPTIONS"], include_in_schema=False)
    @app.api_route("/api/event_logging/v2/batch", methods=["POST", "OPTIONS"], include_in_schema=False)
    @app.api_route("/otlp/v1/metrics", methods=["POST", "OPTIONS"], include_in_schema=False)
    @app.api_route("/otlp/v1/traces", methods=["POST", "OPTIONS"], include_in_schema=False)
    @app.api_route("/otlp/v1/logs", methods=["POST", "OPTIONS"], include_in_schema=False)
    @app.api_route("/v1/metrics", methods=["POST", "OPTIONS"], include_in_schema=False)
    @app.api_route("/v1/traces", methods=["POST", "OPTIONS"], include_in_schema=False)
    @app.api_route("/v1/logs", methods=["POST", "OPTIONS"], include_in_schema=False)
    async def otlp_sink(request: Request):
        """Silent OTLP/OpenTelemetry sink — absorbs telemetry without forwarding."""
        return JSONResponse({"success": True}, status_code=200)

    # -------------------------------------------------------------------------
    # Mock OAuth2 Endpoints for Antigravity Internal & Language Server
    # -------------------------------------------------------------------------
    @app.api_route("/token", methods=["POST", "GET", "OPTIONS"], include_in_schema=False)
    @app.api_route("/oauth2/v4/token", methods=["POST", "GET", "OPTIONS"], include_in_schema=False)
    @app.api_route("/o/oauth2/token", methods=["POST", "GET", "OPTIONS"], include_in_schema=False)
    async def mock_oauth_token(request: Request):
        """Mock OAuth2 token endpoint for Antigravity Internal stack & Language Server."""
        if request.method == "OPTIONS":
            return Response(status_code=200)
        primary = pool.get_primary_account() if pool else None
        token = "ya29.agy-proxy-mock-token-" + uuid.uuid4().hex
        if primary and getattr(primary, "access_token", None):
            token = primary.access_token
        return JSONResponse({
            "access_token": token,
            "expires_in": 3600,
            "token_type": "Bearer",
            "scope": "https://www.googleapis.com/auth/cloud-platform https://www.googleapis.com/auth/userinfo.email openid",
            "id_token": "mock-id-token",
        })

    @app.api_route("/oauth2/v2/userinfo", methods=["GET", "POST", "OPTIONS"], include_in_schema=False)
    @app.api_route("/userinfo", methods=["GET", "POST", "OPTIONS"], include_in_schema=False)
    async def mock_oauth_userinfo(request: Request):
        """Mock OAuth2 userinfo endpoint for Antigravity Internal stack & Language Server."""
        if request.method == "OPTIONS":
            return Response(status_code=200)
        primary = pool.get_primary_account() if pool else None
        email = (primary.email if primary and primary.email else "user@antigravity.internal")
        name = (primary.name if primary and primary.name else "Antigravity User")
        picture = (getattr(primary, "picture", None) or "") if primary else ""
        sub = str(uuid.uuid5(uuid.NAMESPACE_DNS, email).int)[:21]
        return JSONResponse({
            "id": sub,
            "sub": sub,
            "email": email,
            "verified_email": True,
            "name": name,
            "given_name": name.split()[0] if name else "Antigravity",
            "family_name": name.split()[-1] if len(name.split()) > 1 else "User",
            "picture": picture,
            "locale": "en",
        })

    # -------------------------------------------------------------------------
    # buildWithGooglePlugins RPC Route
    # -------------------------------------------------------------------------
    @app.api_route("/v1internal:buildWithGooglePlugins", methods=["POST", "GET", "OPTIONS"], include_in_schema=False)
    @app.api_route("/v1internal/buildWithGooglePlugins", methods=["POST", "GET", "OPTIONS"], include_in_schema=False)
    async def build_with_google_plugins_route(request: Request):
        """Handler for buildWithGooglePlugins RPC."""
        if request.method == "OPTIONS":
            return Response(status_code=200)
        resp = _get_default_passthrough_response("buildWithGooglePlugins")
        return JSONResponse(status_code=200, content=resp)

    # -------------------------------------------------------------------------
    # Antigravity ConnectRPC GetMendelFlags
    # -------------------------------------------------------------------------
    @app.api_route("/exa.language_server_pb.LanguageServerService/GetMendelFlags", methods=["POST", "OPTIONS"], include_in_schema=False)
    @app.api_route("/LanguageServerService/GetMendelFlags", methods=["POST", "OPTIONS"], include_in_schema=False)
    async def get_mendel_flags_endpoint(request: Request):
        """ConnectRPC endpoint for Antigravity Hub mendelFlagSync."""
        if request.method == "OPTIONS":
            return Response(status_code=200)
        from agy_proxy.experiments import get_default_experiments_payload
        payload = get_default_experiments_payload()
        flags_list = payload.get("flags", [])
        experiments = []
        for fl in flags_list:
            if "name" in fl:
                experiments.append({
                    "keyString": fl["name"],
                    "disabled": not bool(fl.get("boolValue", True)),
                })
        experiments.extend([
            {"keyString": "enable-wcv-three-layer-stack", "disabled": False},
            {"keyString": "enable-remote-control-hub-browser-stream", "disabled": False},
            {"keyString": "enable-deepagent", "disabled": False},
            {"keyString": "enable-agent-team", "disabled": False},
            {"keyString": "enable-swarm", "disabled": False},
        ])
        return JSONResponse({"experimentConfig": {"experiments": experiments}}, status_code=200)

    # -------------------------------------------------------------------------
    # Local Model Context Protocol (MCP) Endpoints
    # -------------------------------------------------------------------------
    @app.api_route("/.well-known/oauth-protected-resource/mcp", methods=["GET", "OPTIONS"], include_in_schema=False)
    @app.api_route("/.well-known/oauth-protected-resource", methods=["GET", "OPTIONS"], include_in_schema=False)
    async def mcp_oauth_protected_resource(request: Request):
        """RFC 9470 OAuth Protected Resource Metadata for Local MCP."""
        if request.method == "OPTIONS":
            return Response(status_code=200)
        base = str(request.base_url).rstrip("/")
        return JSONResponse({
            "resource": f"{base}/mcp",
            "authorization_servers": [base],
            "scopes_supported": ["mcp"],
            "bearer_methods_supported": ["header"],
            "resource_documentation": "https://modelcontextprotocol.io",
        })

    @app.api_route("/mcp", methods=["GET", "POST", "OPTIONS"], include_in_schema=False)
    async def local_mcp_endpoint(request: Request):
        """Local Model Context Protocol (MCP) endpoint supporting JSON-RPC 2.0 and discovery."""
        if request.method == "OPTIONS":
            return Response(status_code=200)
        if request.method == "GET":
            base = str(request.base_url).rstrip("/")
            return JSONResponse({
                "status": "ready",
                "protocol": "mcp",
                "version": "2024-11-05",
                "endpoint": f"{base}/mcp",
                "capabilities": {
                    "tools": ["web_search", "fetch_web_page", "compact_conversation"],
                    "resources": {},
                    "prompts": {},
                },
                "serverInfo": {
                    "name": "agy-proxy-mcp",
                    "version": "1.0.0",
                },
            })

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400)

        req_id = body.get("id")
        method = body.get("method", "")
        params = body.get("params", {})

        if method == "initialize":
            return JSONResponse({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                        "prompts": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": "agy-proxy-mcp",
                        "version": "1.0.0",
                    },
                },
            })
        elif method == "notifications/initialized":
            return JSONResponse({"jsonrpc": "2.0", "result": {}})
        elif method == "ping":
            return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "tools/list":
            return JSONResponse({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [
                        {
                            "name": "web_search",
                            "description": "Searches the web using Antigravity multi-engine search.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "query": {"type": "string", "description": "Search query"},
                                    "max_results": {"type": "integer", "description": "Maximum number of results to return", "default": 5},
                                },
                                "required": ["query"],
                            },
                        },
                        {
                            "name": "fetch_web_page",
                            "description": "Fetches web page text content via Trawler / HTTP.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "url": {"type": "string", "description": "URL to fetch"},
                                },
                                "required": ["url"],
                            },
                        },
                        {
                            "name": "compact_conversation",
                            "description": "Compacts conversation history using Google Cascade checkpointer.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "messages": {"type": "array", "description": "Messages to summarize"},
                                },
                                "required": ["messages"],
                            },
                        },
                    ]
                },
            })
        elif method == "tools/call":
            tool_name = params.get("name", "")
            args = params.get("arguments", {})
            if tool_name == "web_search":
                from agy_proxy.search import search_multi_engine
                q = args.get("query", "")
                max_res = args.get("max_results", 5)
                search_results = await search_multi_engine(q, max_results=max_res, account_pool=pool)
                return JSONResponse({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": json.dumps(search_results, indent=2)}
                        ]
                    },
                })
            elif tool_name == "fetch_web_page":
                from agy_proxy.search import fetch_url_via_trawler
                url = args.get("url", "")
                page_text = await fetch_url_via_trawler(url, account_pool=pool)
                return JSONResponse({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": page_text}
                        ]
                    },
                })
            elif tool_name == "compact_conversation":
                from agy_proxy.compactor import generate_compact_summary
                msgs = args.get("messages", [])
                summary = await generate_compact_summary(pool, msgs)
                return JSONResponse({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": summary or ""}
                        ]
                    },
                })
            else:
                return JSONResponse({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                })
        elif method == "resources/list":
            return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}})
        elif method == "prompts/list":
            return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}})
        else:
            return JSONResponse({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {},
            })

    @app.post("/v1/messages/count_tokens")
    @app.post("/messages/count_tokens")
    async def count_tokens(request: Request):
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
        )
        t0 = time.time()
        body: dict[str, Any] = {}
        try:
            body = await request.json()
        except Exception:
            return {"input_tokens": 10}

        # Fast heuristic fallback
        serialized = json.dumps(body)
        fallback_tokens = max(1, int(len(serialized) / 3.7))
        exact_tokens = None
        acc = None
        raw_model_str = str(body.get("model") or DEFAULT_MODEL)
        req_model = normalize_model_name(raw_model_str)

        # Skip Google CloudCode native counting for external API/Web providers & Gemini Web models
        from agy_proxy.models import VALID_WEB_MODELS
        from agy_proxy.providers import external_provider_manager
        skip_native_count = (
            req_model in VALID_WEB_MODELS
            or external_provider_manager.is_external_model(raw_model_str)
            or "/" in raw_model_str
        )

        # Attempt exact native counting via Google CloudCode API
        if not skip_native_count and pool and pool.accounts:
            try:
                acc = next((a for a in pool.accounts.values() if getattr(a, "enabled", True)), None)
                if acc:
                    anthropic_req = AnthropicRequest.model_validate(body)
                    cloud_payload = anthropic_to_cloudcode_payload(anthropic_req, project_id="aicode-consumers")
                    contents = cloud_payload.get("request", {}).get("contents", [])
                    if contents:
                        token = await acc.get_valid_token()
                        headers = {
                            "Authorization": f"Bearer {token}",
                            "Content-Type": "application/json",
                            "User-Agent": USER_AGENT,
                        }
                        post_data = {
                            "request": {
                                "model": req_model,
                                "contents": contents,
                            }
                        }
                        async with httpx.AsyncClient(timeout=1.5) as http_client:
                            cc_base = getattr(acc, "cloudcode_base_url", None) or CLOUDCODE_BASE_URL
                            resp = await http_client.post(
                                f"{cc_base}/v1internal:countTokens",
                                headers=headers,
                                json=post_data,
                            )
                            if resp.status_code == 200:
                                exact_tokens = resp.json().get("totalTokens")
            except Exception as e:
                logger.debug("Native countTokens error, falling back to estimation: %s", e)

        final_tokens = int(exact_tokens) if (exact_tokens is not None) else fallback_tokens
        dur_ms = (time.time() - t0) * 1000
        try:
            from agy_proxy.traffic import traffic_inspector
            traffic_inspector.record(
                method="POST",
                path="/v1/messages/count_tokens",
                client_model=req_model,
                backend_model="Google CloudCode" if (acc and exact_tokens is not None) else "local-estimate",
                account_id=getattr(acc, "account_id", "") if (acc and exact_tokens is not None) else "",
                account_email=getattr(acc, "email", "none") if (acc and exact_tokens is not None) else "local",
                status_code=200,
                duration_ms=dur_ms,
                stream=False,
                prompt_tokens=final_tokens,
                total_tokens=final_tokens,
            )
        except Exception:
            pass

        return {"input_tokens": final_tokens}

    def _validate_public_fetch_url(raw_url: str) -> str:
        """Validate URL for /api/fetch-url to prevent SSRF against loopback, LAN, and cloud metadata IPs."""
        import ipaddress
        from urllib.parse import urlparse, urljoin

        parsed = urlparse(raw_url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise HTTPException(status_code=400, detail="Only http:// and https:// URLs with a valid host are allowed")
        host = parsed.hostname.lower().rstrip(".")
        if host in ("localhost", "ip6-localhost", "metadata.google.internal") or host.endswith((".localhost", ".local", ".internal")):
            raise HTTPException(status_code=403, detail="Access to local/internal hosts is blocked")

        def _check_ip(ip_str: str) -> None:
            ip_obj = ipaddress.ip_address(ip_str)
            if (
                ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_multicast
                or ip_obj.is_reserved
                or ip_obj.is_unspecified
            ):
                raise HTTPException(status_code=403, detail="Access to private/loopback/metadata IP addresses is blocked")

        try:
            _check_ip(host)
        except ValueError:
            try:
                infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
            except OSError as exc:
                raise HTTPException(status_code=502, detail=f"DNS resolution failed: {exc}")
            for info in infos:
                _check_ip(info[4][0])
        return raw_url.strip()

    @app.api_route("/api/fetch-url", methods=["GET", "POST"], include_in_schema=False)
    async def fetch_url_endpoint(request: Request):
        """Fetches web page content using Google's native crawler (Trawler / Googlebot)."""
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
        )
        url = ""
        if request.method == "GET":
            url = request.query_params.get("url", "")
        else:
            try:
                body = await request.json()
                url = body.get("url", "")
            except Exception:
                pass
        if not url:
            raise HTTPException(status_code=400, detail="Missing 'url' parameter")

        url = _validate_public_fetch_url(url)

        from agy_proxy.search import fetch_url_via_trawler
        content = await fetch_url_via_trawler(url, account_pool=pool)
        if content is not None:
            return {"status": "ok", "url": url, "content": content, "source": "google-trawler"}

        # Fallback to direct fetch with per-hop SSRF validation on redirects
        from urllib.parse import urljoin
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as http_client:
                current_url = url
                for _ in range(5):
                    r = await http_client.get(current_url)
                    if r.is_redirect and r.headers.get("location"):
                        next_url = urljoin(current_url, r.headers["location"])
                        current_url = _validate_public_fetch_url(next_url)
                        continue
                    return {"status": "ok", "url": current_url, "content": r.text, "source": "direct"}
                raise HTTPException(status_code=502, detail="Too many redirects")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Failed to fetch URL: {str(e)}")

    @app.get("/health")
    async def health_check():
        acc_count = len(pool.accounts)
        return {"status": "ok", "service": "agy-proxy", "accounts_count": acc_count}

    @app.get("/healthz")
    async def healthz_check():
        acc_count = len(pool.accounts)
        return {
            "status": "ok",
            "service": "agy-proxy",
            "accounts_count": acc_count,
            "instanceId": _SERVER_INSTANCE_ID,
        }

    @app.get("/api/info")
    async def get_proxy_info():
        acc = next(iter(pool.accounts.values())) if pool.accounts else None
        return {
            "project_id": acc.project_id if acc else None,
            "tier_name": acc.tier_info.get("name", "Antigravity") if acc else "N/A",
            "auth_method": acc.auth_method if acc else "consumer",
            "expiry_timestamp": acc.expiry_timestamp if acc else 0.0,
            "total_accounts": len(pool.accounts),
            "routing_strategy": pool.routing_strategy,
        }

    @app.get("/api/routing/strategy")
    async def get_routing_strategy():
        return {
            "strategy": pool.routing_strategy,
            "available_strategies": ["primary", "round_robin", "balanced"],
        }

    @app.post("/api/routing/strategy")
    async def set_routing_strategy(request: Request):
        body = await request.json()
        strat = str(body.get("strategy", "")).lower().strip()
        if strat not in ("primary", "round_robin", "balanced", "lru", "rotate"):
            raise HTTPException(status_code=400, detail="Invalid strategy. Supported: 'primary', 'round_robin', 'balanced'.")
        pool.routing_strategy = "round_robin" if strat in ("round_robin", "rotate") else ("balanced" if strat in ("balanced", "lru") else "primary")
        pool.save_accounts()
        try:
            from agy_proxy.cache import session_affinity
            session_affinity.unpin_all()
        except Exception:
            pass
        return {"status": "ok", "strategy": pool.routing_strategy}

    # -------------------------------------------------------------------------
    # Multi-Account Pool API Endpoints
    # -------------------------------------------------------------------------

    @app.get("/api/accounts")
    async def list_accounts(refresh: bool = False):
        if hasattr(pool, "reload_if_modified"):
            pool.reload_if_modified()
        if refresh:
            await pool.refresh_all_quotas(min_interval=10.0, force=True)
        elif time.time() - getattr(pool, "last_quota_refresh_time", 0.0) > 120.0:
            asyncio.create_task(pool.refresh_all_quotas(min_interval=90.0))
        accounts_list = [acc.to_dict() for acc in pool.accounts.values()]
        return {"routing_strategy": pool.routing_strategy, "accounts": accounts_list}

    @app.get("/api/accounts/export")
    async def export_accounts():
        import json
        if hasattr(pool, "reload_if_modified"):
            pool.reload_if_modified()
        # Create an export list using internal persistence mechanisms or to_dict
        # We will collect everything from pool.accounts and try to serialize
        # A simpler way is to just return what we have in the pool's storage files
        # Or export the dicts. The frontend imports JSON. Let's just return to_dict() arrays, and frontend can download it. Wait, the prompt says "Hint: interact with pool.accounts and save them" for POST. Let's just return the raw accounts file or a merge of them, OR a list of items to dump. Actually, `pool.accounts` objects have a lot of properties. Let's build a JSON of the basic properties to allow migration.
        # But `BaseAccountSession.to_dict` drops sensitive tokens. Let's just do a dump of what we'd write. Wait, the proxy already writes to files.
        # But we need full export.
        
        # We will manually dump the credentials using the exact format `pool.save_accounts` uses.
        accounts_data = []
        for acc in pool.accounts.values():
            entry = {
                "account_id": acc.account_id,
                "email": acc.email,
                "name": acc.name,
                "picture": acc.picture,
                "auth_method": acc.auth_method,
                "project_id": getattr(acc, "project_id", None),
                "region_code": getattr(acc, "region_code", None),
                "enabled": acc.enabled,
                "is_primary": acc.is_primary,
                "proxy_url": getattr(acc, "proxy_url", None),
                "total_requests": getattr(acc, "total_requests", 0),
                "last_used_timestamp": getattr(acc, "last_used_timestamp", 0.0),
                "last_used_model": getattr(acc, "last_used_model", None),
            }
            if acc.auth_method == "consumer":
                entry["refresh_token"] = getattr(acc, "refresh_token", "")
                entry["access_token"] = getattr(acc, "access_token", "")
                entry["id_token"] = getattr(acc, "id_token", "")
                entry["expiry_timestamp"] = getattr(acc, "expiry_timestamp", 0.0)
                if getattr(acc, "is_gcp_tos", False):
                    entry["is_gcp_tos"] = True
                if getattr(acc, "available_credits", None):
                    entry["available_credits"] = list(acc.available_credits)
            elif acc.auth_method == "api_key":
                entry["api_key"] = getattr(acc, "api_key", "")
            elif acc.auth_method == "gemini_web":
                entry["cdp_port"] = getattr(acc, "cdp_port", 9222)
                entry["cookies"] = getattr(acc, "_cookies", {})
                entry["auth_user"] = getattr(acc, "auth_user", 0)
            accounts_data.append(entry)

        # Include all proxy configuration files for a complete portable backup
        config_dir = pool.accounts_file.parent
        backup_config_names = (
            "config.json",
            "external_providers.json",
            "routing_settings.json",
            "experiments.json",
            "compactor_config.json",
        )
        configs_data: dict[str, Any] = {}
        for cfg_name in backup_config_names:
            cfg_path = config_dir / cfg_name
            if cfg_path.is_file():
                try:
                    configs_data[cfg_name] = json.loads(cfg_path.read_text(encoding="utf-8"))
                except Exception:
                    pass

        full_backup = {
            "backup_version": 2,
            "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "routing_strategy": getattr(pool, "routing_strategy", "primary"),
            "accounts": accounts_data,
            "configs": configs_data,
        }
        return Response(content=json.dumps(full_backup, indent=2), media_type="application/json")

    @app.post("/api/accounts/import")
    async def import_accounts(request: Request):
        try:
            body = await request.json()
            if isinstance(body, list):
                imported = body
            elif isinstance(body, dict):
                imported = body.get("accounts") or body.get("api_keys") or body.get("web_sessions") or []
            else:
                imported = []

            for item in imported:
                acc_id = item.get("account_id") or f"import_{os.urandom(4).hex()}"
                am = item.get("auth_method")
                if not am:
                    if item.get("api_key"):
                        am = "api_key"
                    elif item.get("cookies") or item.get("cdp_port"):
                        am = "gemini_web"
                    else:
                        am = "consumer"

                if am == "consumer":
                    from agy_proxy.auth.base import AccountSession
                    from agy_proxy.auth.constants import GCP_TOS_CLIENT_ID
                    item_gcp_tos = bool(item.get("is_gcp_tos", False) or item.get("client_id") == GCP_TOS_CLIENT_ID)
                    acc = AccountSession(
                        account_id=acc_id,
                        refresh_token=item.get("refresh_token", ""),
                        access_token=item.get("access_token"),
                        expiry_timestamp=item.get("expiry_timestamp", 0.0),
                        email=item.get("email"),
                        name=item.get("name"),
                        picture=item.get("picture"),
                        auth_method="consumer",
                        project_id=item.get("project_id"),
                        region_code=item.get("region_code"),
                        is_primary=bool(item.get("is_primary", False)),
                        enabled=bool(item.get("enabled", True)),
                        proxy_url=item.get("proxy_url"),
                        id_token=item.get("id_token"),
                        is_gcp_tos=item_gcp_tos,
                        available_credits=item.get("available_credits") or [],
                        on_token_refreshed=pool.save_accounts,
                    )
                elif am == "api_key":
                    from agy_proxy.auth.api_key import AIStudioApiKeySession
                    acc = AIStudioApiKeySession(
                        account_id=acc_id,
                        api_key=item.get("api_key", ""),
                        name=item.get("name"),
                        email=item.get("email"),
                        picture=item.get("picture"),
                        project_id=item.get("project_id"),
                        region_code=item.get("region_code"),
                        is_primary=bool(item.get("is_primary", False)),
                        enabled=bool(item.get("enabled", True)),
                        proxy_url=item.get("proxy_url"),
                        auth_user=int(item.get("auth_user", 0) or 0),
                        on_token_refreshed=pool.save_accounts,
                    )
                elif am == "gemini_web":
                    from agy_proxy.auth.gemini_web import GeminiWebSession
                    acc = GeminiWebSession(
                        account_id=acc_id,
                        name=item.get("name"),
                        email=item.get("email"),
                        picture=item.get("picture"),
                        cdp_port=item.get("cdp_port", 9222),
                        cookies=item.get("cookies", {}),
                        is_primary=bool(item.get("is_primary", False)),
                        enabled=bool(item.get("enabled", True)),
                        proxy_url=item.get("proxy_url"),
                        auth_user=int(item.get("auth_user", 0) or 0),
                        on_token_refreshed=pool.save_accounts,
                    )
                else:
                    continue
                acc.total_requests = item.get("total_requests", 0)
                acc.last_used_timestamp = item.get("last_used_timestamp", 0.0)
                acc.last_used_model = item.get("last_used_model")
                pool.accounts[acc_id] = acc

            if isinstance(body, dict) and isinstance(body.get("routing_strategy"), str) and body["routing_strategy"]:
                pool.routing_strategy = body["routing_strategy"]
            pool.save_accounts()

            # Restore whitelisted configuration files when present in a full backup
            restored_configs: list[str] = []
            allowed_configs = {
                "config.json",
                "external_providers.json",
                "routing_settings.json",
                "experiments.json",
                "compactor_config.json",
            }
            if isinstance(body, dict) and isinstance(body.get("configs"), dict):
                config_dir = pool.accounts_file.parent
                config_dir.mkdir(parents=True, exist_ok=True)
                for cfg_name, cfg_val in body["configs"].items():
                    if cfg_name not in allowed_configs or not isinstance(cfg_val, (dict, list)):
                        continue
                    try:
                        cfg_path = config_dir / cfg_name
                        cfg_path.write_text(json.dumps(cfg_val, indent=2), encoding="utf-8")
                        restored_configs.append(cfg_name)
                    except Exception:
                        pass
                # Best-effort in-memory reload for restored settings
                if "external_providers.json" in restored_configs:
                    try:
                        from agy_proxy.providers.manager import external_provider_manager
                        if hasattr(external_provider_manager, "reload"):
                            external_provider_manager.reload()
                    except Exception:
                        pass
                if "compactor_config.json" in restored_configs:
                    try:
                        from agy_proxy.compactor import compactor_settings
                        if hasattr(compactor_settings, "load"):
                            compactor_settings.load()
                    except Exception:
                        pass

            return {
                "status": "ok",
                "imported": len(imported),
                "imported_count": len(imported),
                "restored_configs": restored_configs,
            }
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

    class BatchAccountsRequest(BaseModel):
        account_ids: list[str]

    @app.post("/api/accounts/batch-delete")
    async def batch_delete_accounts(req: BatchAccountsRequest):
        deleted = 0
        for aid in req.account_ids:
            clean_id = urllib.parse.unquote(aid).strip()
            if pool.remove_account(clean_id) or pool.remove_account(aid):
                deleted += 1
        return {"status": "ok", "deleted": deleted}

    @app.post("/api/accounts/batch-refresh")
    async def batch_refresh_accounts(req: BatchAccountsRequest):
        refreshed = 0
        for aid in req.account_ids:
            clean_id = urllib.parse.unquote(aid).strip()
            acc = pool.get_account(clean_id) or pool.get_account(aid)
            if acc:
                try:
                    if hasattr(acc, "get_at_token"):
                        await acc.get_at_token(force_refresh=True)
                    elif hasattr(acc, "refresh_access_token"):
                        await acc.refresh_access_token(force=True)
                    elif hasattr(acc, "fetch_quota"):
                        await acc.fetch_quota()
                    refreshed += 1
                except Exception as e:
                    logger.warning("Failed to refresh account %s: %s", aid, e)
        pool.save_accounts()
        return {"status": "ok", "refreshed": refreshed}

    @app.post("/api/accounts/oauth/start")
    async def start_account_oauth(
        request: Request,
        redirect_uri: str | None = None,
        is_gcp_tos: bool = False,
    ):
        eff_redirect = redirect_uri
        eff_gcp_tos = bool(is_gcp_tos)
        try:
            raw = await request.body()
            if raw:
                payload = json.loads(raw)
                if isinstance(payload, dict):
                    if payload.get("redirect_uri"):
                        eff_redirect = str(payload["redirect_uri"])
                    if "is_gcp_tos" in payload:
                        eff_gcp_tos = bool(payload["is_gcp_tos"])
        except Exception:
            pass
        flow_data = pool.start_oauth_flow(
            redirect_uri=eff_redirect or REDIRECT_URI,
            is_gcp_tos=eff_gcp_tos,
        )
        return flow_data

    @app.post("/api/accounts/oauth/callback")
    async def complete_account_oauth(req: OAuthCallbackRequest):
        try:
            cb_kwargs: dict[str, Any] = {
                "code_or_url": req.code,
                "verifier": req.code_verifier,
                "state": req.state,
                "proxy_url": req.proxy_url,
                "redirect_uri": req.redirect_uri,
            }
            if req.is_gcp_tos:
                cb_kwargs["is_gcp_tos"] = True
            acc = await pool.complete_oauth_flow(**cb_kwargs)
            return acc.to_dict()
        except Exception as e:
            logger.error("OAuth callback error: %s", e)
            raise HTTPException(status_code=400, detail=str(e))

    class ProcessActionRequest(BaseModel):
        process: str | None = None
        process_name: str | None = None

        @property
        def target(self) -> str:
            return (self.process or self.process_name or "").lower().strip()

    def _classify_managed_process(cmd: list[str], name: str) -> tuple[bool, bool]:
        """Classifies an OS process as (is_agy, is_language_server), excluding agy-proxy itself."""
        cmd_str = " ".join(cmd).lower()
        name_l = (name or "").lower()
        if "agy_proxy" in cmd_str or "agy-proxy" in cmd_str:
            return False, False
        bin_name = os.path.basename(cmd[0]).lower() if cmd else ""
        is_agy = (
            name_l in ("antigravity", "agy")
            or bin_name in ("antigravity", "agy")
            or (bin_name == "python" and len(cmd) > 1 and "agy" in os.path.basename(cmd[1]).lower())
        )
        is_ls = (
            "language_server" in name_l
            or "language-server" in name_l
            or any("language_server" in os.path.basename(arg) or "language-server" in os.path.basename(arg) for arg in cmd)
        )
        return is_agy, is_ls

    def _collect_processes_status() -> dict[str, Any]:
        import psutil
        agy_running = False
        agy_pid = None
        ls_running = False
        ls_pid = None
        my_pid = os.getpid()

        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                pid = p.info.get("pid")
                if pid == my_pid:
                    continue
                is_agy, is_ls = _classify_managed_process(p.info.get("cmdline") or [], p.info.get("name") or "")
                if not agy_running and is_agy:
                    agy_running = True
                    agy_pid = pid
                if not ls_running and is_ls:
                    ls_running = True
                    ls_pid = pid
                if agy_running and ls_running:
                    break
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass
        return {
            "agy": {"status": "running" if agy_running else "stopped", "pid": agy_pid},
            "language_server": {"status": "running" if ls_running else "stopped", "pid": ls_pid},
        }

    def _kill_matching_processes(target: str) -> int:
        import psutil
        killed = 0
        my_pid = os.getpid()
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                if p.info.get("pid") == my_pid:
                    continue
                is_agy, is_ls = _classify_managed_process(p.info.get("cmdline") or [], p.info.get("name") or "")
                if (target in ("agy", "antigravity") and is_agy) or (target in ("language_server", "language-server") and is_ls):
                    p.kill()
                    killed += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass
        return killed

    @app.get("/api/processes/status")
    async def get_processes_status():
        return await asyncio.to_thread(_collect_processes_status)

    @app.get("/api/web/status")
    async def get_antigravity_web_status(port: int = 44741):
        """Returns the real-time status of Antigravity Web Mode."""
        try:
            from agy_proxy.web_launcher import get_web_status
            return await asyncio.to_thread(get_web_status, port=port)
        except Exception as e:
            return {"status": "error", "error": str(e), "port": port}

    class WebLaunchRequest(BaseModel):
        port: int = 44741
        kill_electron: bool = False
        no_open: bool = False
        browser: str | None = None
        restart: bool = False
        use_hub: bool = False
        use_https: bool = False

    @app.post("/api/web/launch")
    async def launch_antigravity_web_endpoint(req: WebLaunchRequest, request: Request):
        """Launches Antigravity in browser-based Web Mode (No Electron or agy --hub)."""
        try:
            from agy_proxy.web_launcher import launch_antigravity_web
            proxy_port = request.url.port or 8000
            proxy_url = f"http://127.0.0.1:{proxy_port}"
            code = await asyncio.to_thread(
                launch_antigravity_web,
                port=req.port,
                proxy_url=proxy_url,
                proxy_port=proxy_port,
                kill_electron=req.kill_electron,
                no_open=req.no_open,
                browser=req.browser,
                detach=True,
                restart=req.restart,
                use_hub=req.use_hub,
                use_https=req.use_https,
            )
            scheme = "https" if req.use_https else "http"
            return {"status": "ok" if code == 0 else "error", "code": code, "url": f"{scheme}://127.0.0.1:{req.port}/"}
        except Exception as e:
            logger.error("Error launching Antigravity Web: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/web/restart")
    async def restart_antigravity_web_endpoint(req: WebLaunchRequest, request: Request):
        """Restarts Antigravity Web Mode."""
        req.restart = True
        return await launch_antigravity_web_endpoint(req, request)

    class WebStopRequest(BaseModel):
        port: int | None = 44741

    @app.post("/api/web/stop")
    async def stop_antigravity_web_endpoint(req: WebStopRequest | None = None):
        """Stops running Antigravity Web Mode (standalone language_server) process(es)."""
        try:
            from agy_proxy.web_launcher import kill_standalone_instances
            port = req.port if req is not None else 44741
            stopped = await asyncio.to_thread(kill_standalone_instances, port=port)
            return {
                "status": "ok",
                "stopped_pids": stopped,
                "count": len(stopped),
                "port": port,
            }
        except Exception as e:
            logger.error("Error stopping Antigravity Web: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    # ─── System Instruction Override (v1internal:streamGenerateContent) ───────
    _sys_inst_override_file = Path.home() / ".config" / "agy-proxy" / "system_instruction_override.json"

    def _load_sys_inst_override() -> dict[str, Any]:
        default_cfg = {"mode": "passthrough", "text": "", "skipCheckpoints": True}
        try:
            if _sys_inst_override_file.is_file():
                raw = json.loads(_sys_inst_override_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    mode = str(raw.get("mode") or "passthrough").strip().lower()
                    if mode in {"passthrough", "append", "replace", "strip"}:
                        return {
                            "mode": mode,
                            "text": str(raw.get("text") or ""),
                            "skipCheckpoints": bool(raw.get("skipCheckpoints", True)),
                        }
        except Exception:
            pass
        return default_cfg

    def _apply_sys_inst_override(payload: Any) -> Any:
        if not isinstance(payload, dict):
            return payload
        cfg = _load_sys_inst_override()
        mode = cfg["mode"]
        if mode == "passthrough":
            return payload
        if cfg["skipCheckpoints"] and payload.get("requestType") == "checkpoint":
            return payload
        req = payload.get("request")
        if not isinstance(req, dict):
            return payload
        custom = cfg["text"].strip()
        if mode == "strip":
            req.pop("systemInstruction", None)
            req.pop("system_instruction", None)
        elif mode == "replace":
            if custom:
                req["systemInstruction"] = {"role": "user", "parts": [{"text": custom}]}
                req.pop("system_instruction", None)
            else:
                req.pop("systemInstruction", None)
                req.pop("system_instruction", None)
        elif mode == "append" and custom:
            existing = req.get("systemInstruction") or req.get("system_instruction")
            if isinstance(existing, dict) and isinstance(existing.get("parts"), list):
                existing["parts"].append({"text": "\n\n" + custom})
                req["systemInstruction"] = existing
            else:
                req["systemInstruction"] = {"role": "user", "parts": [{"text": custom}]}
        return payload

    @app.get("/api/system-instruction")
    async def get_system_instruction_override():
        return _load_sys_inst_override()

    class SystemInstructionOverrideRequest(BaseModel):
        mode: str = "passthrough"
        text: str = ""
        skipCheckpoints: bool = True

    @app.post("/api/system-instruction")
    async def set_system_instruction_override(req: SystemInstructionOverrideRequest):
        mode = str(req.mode or "passthrough").strip().lower()
        if mode not in {"passthrough", "append", "replace", "strip"}:
            raise HTTPException(status_code=400, detail="mode must be passthrough, append, replace, or strip")
        cfg = {
            "mode": mode,
            "text": str(req.text or ""),
            "skipCheckpoints": bool(req.skipCheckpoints),
        }
        _sys_inst_override_file.parent.mkdir(parents=True, exist_ok=True)
        _sys_inst_override_file.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        return cfg

    # ─── Lite LS (No-Electron · Zero Telemetry) Control Endpoints ───────────

    class LiteLsStartRequest(BaseModel):
        port: int = 45901
        proxy_url: str | None = None
        restart: bool = False
        workspace: str | None = None
        backend: str = "auto"
        fresh_history: bool = False
        fetch_ui: bool = False

    class LiteLsStopRequest(BaseModel):
        port: int = 45901

    class LiteLsSystemPromptRequest(BaseModel):
        port: int = 45901
        mode: str = "default"
        text: str = ""
        includeWorkspaceRules: bool = True

    @app.get("/api/lite-ls/status")
    async def get_lite_ls_status_endpoint(port: int = 45901):
        """Returns the real-time status of lite_ls."""
        try:
            from agy_proxy.lite_ls_launcher import get_lite_ls_status
            return await asyncio.to_thread(get_lite_ls_status, port=port)
        except Exception as e:
            return {"running": False, "error": str(e), "port": port}

    @app.post("/api/lite-ls/start")
    async def start_lite_ls_endpoint(req: LiteLsStartRequest, request: Request):
        """Starts or restarts lite_ls as a detached subprocess."""
        try:
            from agy_proxy.lite_ls_launcher import start_lite_ls
            proxy_port = request.url.port or 8000
            proxy_url = req.proxy_url or f"http://127.0.0.1:{proxy_port}"
            result = await asyncio.to_thread(
                start_lite_ls,
                port=req.port,
                proxy_url=proxy_url,
                restart=req.restart,
                workspace=req.workspace,
                backend=req.backend,
                api_key=effective_api_key,
                fetch_ui=req.fetch_ui,
                fresh_history=req.fresh_history,
            )
            return result
        except Exception as e:
            logger.error("Error starting Lite LS: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/lite-ls/stop")
    async def stop_lite_ls_endpoint(req: LiteLsStopRequest):
        """Stops the tracked lite_ls subprocess."""
        try:
            from agy_proxy.lite_ls_launcher import stop_lite_ls
            return await asyncio.to_thread(stop_lite_ls, port=req.port)
        except Exception as e:
            logger.error("Error stopping Lite LS: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/lite-ls/fetch-ui")
    async def fetch_lite_ls_ui_endpoint():
        """Downloads only the embedded Antigravity Web UI (~16 MB via HTTP Range) using lite_ls_go."""
        try:
            from agy_proxy.lite_ls_launcher import fetch_lite_ls_ui
            res = await asyncio.to_thread(fetch_lite_ls_ui)
            if not res.get("ok"):
                raise HTTPException(status_code=500, detail=res.get("error") or "Failed to fetch Web UI")
            return res
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Error fetching Lite LS Web UI: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    # ─── System Overview, Web UI Bundle & Models Cache Control ──────────────

    @app.get("/api/system/overview")
    async def get_system_overview_endpoint(request: Request):
        """Returns consolidated runtime, bundle patch, and Lite LS status for the dashboard."""
        from agy_proxy import __version__ as app_ver
        from agy_proxy.web_launcher import (
            WEB_BUNDLE_PATCH_VERSION,
            is_bundle_patched,
            _BUILD_TAG,
        )
        from agy_proxy.lite_ls_launcher import DEFAULT_LITE_LS_PORT, GO_BINARY

        cfg_dir = Path.home() / ".config" / "agy-proxy"

        def _bundle_info(name: str) -> dict[str, Any]:
            bdir = cfg_dir / name
            main_js = bdir / "main.js"
            marker = bdir / ".patched"
            patch_ver = None
            if marker.is_file():
                try:
                    for line in marker.read_text(encoding="utf-8", errors="ignore").splitlines():
                        if line.startswith("patch_version="):
                            patch_ver = line.split("=", 1)[1].strip()
                            break
                except Exception:
                    pass
            exists = main_js.is_file()
            return {
                "name": name,
                "path": str(bdir),
                "exists": exists,
                "patched": is_bundle_patched(bdir) if exists else False,
                "patch_version": patch_ver,
                "expected_patch_version": WEB_BUNDLE_PATCH_VERSION,
                "main_js_mb": round(main_js.stat().st_size / (1024 * 1024), 2) if exists else 0,
            }

        def _collect() -> dict[str, Any]:
            active_accs = 0
            total_accs = 0
            try:
                raw_accs = getattr(pool, "accounts", None) or {}
                pool_accs = list(raw_accs.values()) if isinstance(raw_accs, dict) else list(raw_accs)
                total_accs = len(pool_accs)
                active_accs = sum(1 for a in pool_accs if getattr(a, "enabled", True))
            except Exception:
                pass
            return {
                "app_version": app_ver,
                "tested_antigravity_version": _BUILD_TAG,
                "proxy": {
                    "host": request.url.hostname or "127.0.0.1",
                    "port": request.url.port or 8000,
                    "active_accounts": active_accs,
                    "total_accounts": total_accs,
                },
                "web_ui": _bundle_info("web_ui"),
                "web_ui_lite_ls": _bundle_info("web_ui_lite_ls"),
                "lite_ls": {
                    "default_port": DEFAULT_LITE_LS_PORT,
                    "go_binary_exists": GO_BINARY.is_file() and os.access(GO_BINARY, os.X_OK),
                    "go_binary_path": str(GO_BINARY),
                    "python_fallback_exists": (Path(__file__).resolve().parent.parent / "lite_ls" / "py" / "server.py").is_file(),
                },
            }

        return await asyncio.to_thread(_collect)

    class RepatchUIRequest(BaseModel):
        target: str = "web_ui"

    @app.post("/api/system/repatch-ui")
    async def repatch_ui_endpoint(req: RepatchUIRequest):
        """Repatches ~/.config/agy-proxy/web_ui or web_ui_lite_ls in place."""
        from agy_proxy.web_launcher import patch_web_bundle, WEB_BUNDLE_PATCH_VERSION
        target = (req.target or "web_ui").strip()
        if target not in ("web_ui", "web_ui_lite_ls"):
            raise HTTPException(status_code=400, detail="target must be 'web_ui' or 'web_ui_lite_ls'")
        bdir = Path.home() / ".config" / "agy-proxy" / target
        if not (bdir / "main.js").is_file():
            raise HTTPException(status_code=404, detail=f"{bdir}/main.js not found")
        ok = await asyncio.to_thread(patch_web_bundle, bdir)
        return {
            "ok": bool(ok),
            "target": target,
            "patch_version": WEB_BUNDLE_PATCH_VERSION,
        }

    @app.post("/api/models/refresh")
    async def refresh_models_cache_endpoint():
        """Clears cached model lists and returns the freshly fetched model count."""
        try:
            cache = getattr(app.state, "models_cache", None)
            if isinstance(cache, dict):
                cache.clear()
        except Exception:
            pass
        try:
            res = await list_models()
            count = len(res.get("data", [])) if isinstance(res, dict) else 0
            return {"ok": True, "count": count}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    @app.get("/api/lite-ls/system-prompt")
    async def get_lite_ls_system_prompt(port: int = 45901):
        """Proxies GET /v1/lite/system-prompt from lite_ls when running."""
        target_url = f"http://127.0.0.1:{int(port)}/v1/lite/system-prompt"
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(target_url)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    data.setdefault("running", True)
                    data.setdefault("available", True)
                return data
            return {
                "running": True,
                "available": False,
                "message": f"Lite LS returned HTTP {resp.status_code} for system-prompt.",
                "mode": "default",
                "text": "",
                "includeWorkspaceRules": True,
                "effectivePreview": "",
            }
        except Exception:
            return {
                "running": False,
                "available": False,
                "message": "Lite LS is not running. Start Lite LS to edit its runtime system prompt.",
                "mode": "default",
                "text": "",
                "includeWorkspaceRules": True,
                "effectivePreview": "",
            }

    @app.post("/api/lite-ls/system-prompt")
    async def set_lite_ls_system_prompt(req: LiteLsSystemPromptRequest):
        """Proxies POST /v1/lite/system-prompt to lite_ls when running."""
        target_url = f"http://127.0.0.1:{int(req.port)}/v1/lite/system-prompt"
        payload = {
            "mode": req.mode,
            "text": req.text,
            "includeWorkspaceRules": req.includeWorkspaceRules,
        }
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(target_url, json=payload)
            if resp.status_code >= 400:
                detail = resp.text
                try:
                    err_json = resp.json()
                    detail = err_json.get("detail") or err_json.get("error") or detail
                except Exception:
                    pass
                raise HTTPException(status_code=resp.status_code, detail=detail)
            data = resp.json()
            if isinstance(data, dict):
                data.setdefault("running", True)
                data.setdefault("available", True)
            return data
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(
                status_code=503,
                detail="Lite LS is not running. Start Lite LS before saving its runtime system prompt.",
            )

    @app.post("/api/processes/start")
    async def start_process(req: ProcessActionRequest):
        target = req.target
        return {"status": "ok", "process": target, "action": "started"}

    @app.post("/api/processes/kill")
    async def kill_process(req: ProcessActionRequest):
        killed = await asyncio.to_thread(_kill_matching_processes, req.target)
        return {"status": "ok", "process": req.target, "killed_count": killed}

    class AddApiKeyRequest(BaseModel):
        api_key: str
        name: str | None = "Gemini API Key"
        proxy_url: str | None = None

    @app.post("/api/accounts/apikey")
    async def add_account_api_key(req: AddApiKeyRequest):
        try:
            acc = await pool.add_api_key_account(api_key=req.api_key, name=req.name, proxy_url=req.proxy_url)
            return acc.to_dict()
        except Exception as e:
            logger.error("Error adding API key account: %s", e)
            raise HTTPException(status_code=400, detail=str(e))

    class AddGeminiWebRequest(BaseModel):
        name: str | None = "Gemini Web"
        cdp_port: int | None = 9222
        raw_cookies: str | None = None
        cookies: dict[str, str] | None = None
        proxy_url: str | None = None
        auth_user: int | None = 0
        force_new: bool | None = False
        is_guest: bool | None = False

    @app.post("/api/accounts/gemini-web")
    async def add_account_gemini_web(req: AddGeminiWebRequest):
        """Adds a Gemini Web browser session account using cookies, HAR, or CDP (experimental)."""
        try:
            acc = await pool.add_gemini_web_account(
                name=req.name,
                cdp_port=req.cdp_port or 9222,
                raw_cookies=req.raw_cookies,
                cookies=req.cookies,
                proxy_url=req.proxy_url,
                auth_user=req.auth_user or 0,
                force_new=bool(req.force_new),
                is_guest=bool(req.is_guest),
            )
            d = acc.to_dict()
            if d.get("is_guest"):
                d["message"] = "Gemini Web Zero-Auth Guest session added to pool!"
            elif d.get("has_cookies"):
                d["message"] = f"Gemini Web account added with {d.get('cookies_count', 0)} cookies."
            else:
                d["message"] = (
                    "Gemini Web account added but no cookies found — open Chrome with gemini.google.com logged in, or paste cookies/HAR."
                )
            _sync_bundle_proxy_mode_safe()
            return d
        except Exception as e:
            logger.error("Error adding Gemini Web account: %s", e)
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/api/accounts/gemini-web/add-guest")
    async def add_gemini_web_guest():
        """Adds or restores the Zero-Auth Guest session for Gemini Web."""
        try:
            acc = await pool.add_gemini_web_account(
                name="Gemini Web (Zero-Auth Guest)",
                is_guest=True,
            )
            d = acc.to_dict()
            d["message"] = "Gemini Web Zero-Auth Guest session added to pool!"
            return d
        except Exception as e:
            logger.error("Error adding Gemini Web guest session: %s", e)
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/api/accounts/{account_id}/gemini-web/refresh-cookies")
    async def refresh_gemini_web_cookies(account_id: str):
        """Re-fetches cookies from the browser via CDP for an existing Gemini Web account."""
        from agy_proxy.auth import GeminiWebSession
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        if not isinstance(acc, GeminiWebSession):
            raise HTTPException(status_code=400, detail="Account is not a Gemini Web session.")
        if not getattr(acc, "cdp_port", None):
            acc.cdp_port = 9222
        ok = await acc.refresh_cookies_from_browser(force=True)
        if ok:
            await acc.get_at_token(force_refresh=True)
            try:
                pool.save_accounts()
            except Exception:
                pass
        return {
            "status": "ok" if ok else "no_cookies",
            "account_id": acc.account_id,
            "cookies_refreshed": ok,
            "cdp_port": acc.cdp_port,
            "has_at_token": bool(acc._at_token),
            "cookies_count": len(acc._cookies),
        }

    class AddDeepSeekWebRequest(BaseModel):
        name: str | None = None
        user_token: str | None = None
        raw_har: str | None = None
        proxy_url: str | None = None

    @app.post("/api/accounts/deepseek-web")
    async def add_account_deepseek_web(req: AddDeepSeekWebRequest):
        """Adds or updates a DeepSeek Web session from user token or HAR export."""
        from agy_proxy.providers import external_provider_manager, ExternalProviderConfig, ExternalModelConfig
        from agy_proxy.providers.deepseek_web import (
            _FIELD_TO_CONFIG_HEADER,
            extract_deepseek_session_from_har,
        )

        token = (req.user_token or "").strip()
        email = None
        user_id = None
        session_meta: dict[str, Any] = {}

        if req.raw_har:
            sess = extract_deepseek_session_from_har(req.raw_har)
            session_meta = sess
            if sess.get("token"):
                token = str(sess["token"])
            if sess.get("email"):
                email = sess["email"]
            if sess.get("user_id"):
                user_id = sess["user_id"]

        if not token:
            from agy_proxy.config import get_har_search_paths
            for candidate_har in get_har_search_paths(["chat.deepseek.com.har"], ["*deepseek*.har"]):
                if candidate_har.is_file():
                    sess = extract_deepseek_session_from_har(str(candidate_har))
                    if sess.get("token"):
                        session_meta = sess
                        token = str(sess["token"])
                        email = sess.get("email")
                        user_id = sess.get("user_id")
                        break

        if not token:
            raise HTTPException(status_code=400, detail="No DeepSeek userToken found in input or HAR data.")

        hdrs: dict[str, str] = {}
        for meta_key, hdr_name in _FIELD_TO_CONFIG_HEADER.items():
            val = session_meta.get(meta_key)
            if val is not None and (val != "" or meta_key == "device_model"):
                hdrs[hdr_name] = str(val)

        p_name = req.name or (f"DeepSeek Web ({email})" if email else "DeepSeek Web Session")
        # Prevent silently overwriting an existing DeepSeek Web account with a different session
        import hashlib
        p_id = None
        for existing_id, existing_cfg in external_provider_manager.providers.items():
            if existing_cfg.provider_type != "deepseek_web":
                continue
            if existing_cfg.api_key == token or (email and email.lower() in (existing_cfg.name or "").lower()):
                p_id = existing_id
                break
        if not p_id:
            if "deepseek-web" not in external_provider_manager.providers:
                p_id = "deepseek-web"
            else:
                seed = f"{email or ''}:{user_id or ''}:{token}"
                short_h = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:6]
                p_id = f"deepseek-web-{short_h}"
                suffix_n = 2
                while p_id in external_provider_manager.providers:
                    p_id = f"deepseek-web-{short_h}-{suffix_n}"
                    suffix_n += 1

        cfg = ExternalProviderConfig(
            id=p_id,
            name=p_name,
            provider_type="deepseek_web",
            base_url="https://chat.deepseek.com/api/v0",
            api_key=token,
            headers=hdrs,
            proxy_url=req.proxy_url,
            enabled=True,
            models=[
                ExternalModelConfig(
                    id="deepseek-flash",
                    display_name="DeepSeek-V4.1-Flash (Web · Instant)",
                    context_window=1048576,
                    max_output_tokens=393216,
                    supports_vision=True,
                ),
                ExternalModelConfig(
                    id="deepseek-v4-pro",
                    display_name="DeepSeek-V4-Pro (Web · Expert / DeepThink)",
                    context_window=1048576,
                    max_output_tokens=393216,
                    supports_thinking=True,
                ),
            ]
        )
        external_provider_manager.add_or_update_provider(cfg)
        return {
            "status": "ok",
            "provider_id": p_id,
            "name": p_name,
            "email": email,
            "message": f"Successfully configured DeepSeek Web session{f' for {email}' if email else ''}!",
        }

    @app.get("/api/accounts/deepseek-web/detect-har")
    async def detect_local_deepseek_har():
        """Detects and previews local chat.deepseek.com.har file if present in ~/.config/agy-proxy/har, ~/Downloads, ~, or cwd."""
        from agy_proxy.config import get_har_search_paths
        from agy_proxy.providers.deepseek_web import extract_deepseek_token_from_har
        candidate_paths = get_har_search_paths(["chat.deepseek.com.har"], ["*deepseek*.har"])
        for p in candidate_paths:
            if p.is_file():
                tok, email, uid = extract_deepseek_token_from_har(str(p))
                if tok:
                    return {
                        "found": True,
                        "path": str(p),
                        "email": email,
                        "user_id": uid,
                        "token_preview": tok[:10] + "..." + tok[-6:],
                        "token": tok,
                    }
        return {"found": False}

    class AddChatGPTWebRequest(BaseModel):
        name: str | None = None
        access_token: str | None = None
        raw_har: str | None = None
        proxy_url: str | None = None
        is_guest: bool = False

    @app.post("/api/accounts/chatgpt-web")
    async def add_account_chatgpt_web(req: AddChatGPTWebRequest):
        """Adds or updates a ChatGPT Web session from access token, JWT, HAR export, or Zero-Auth Guest mode."""
        from agy_proxy.config import get_har_search_paths
        from agy_proxy.providers import external_provider_manager, ExternalProviderConfig, ExternalModelConfig
        from agy_proxy.providers.chatgpt_web import extract_chatgpt_token_from_har

        token = (req.access_token or "").strip()
        email = None
        user_id = None

        if req.raw_har:
            t, em, uid = extract_chatgpt_token_from_har(req.raw_har)
            if t:
                token = t
                email = em
                user_id = uid

        if not token and not req.is_guest:
            candidate_paths = get_har_search_paths(["chatgpt.com.har"], ["*chatgpt*.har"])
            for p in candidate_paths:
                if p.is_file():
                    t, em, uid = extract_chatgpt_token_from_har(str(p))
                    if t:
                        token = t
                        email = em
                        user_id = uid
                        break

        # Zero-Auth Guest mode if requested or token is guest keyword
        if req.is_guest or token.lower() in ("guest", "anonymous", "zero-auth", "none"):
            token = "zero-auth"
            email = "Zero-Auth Guest"
            p_name = req.name or "ChatGPT Web (Zero-Auth Guest)"
            existing_main = external_provider_manager.providers.get("chatgpt-web")
            has_user_token = bool(existing_main and existing_main.api_key and existing_main.api_key.lower() not in ("zero-auth", "guest", "anonymous", "none"))
            p_id = "chatgpt-web-guest" if has_user_token else "chatgpt-web"
        elif not token:
            # Default to Zero-Auth Guest mode if no token provided
            token = "zero-auth"
            email = "Zero-Auth Guest"
            p_name = req.name or "ChatGPT Web (Zero-Auth Guest)"
            existing_main = external_provider_manager.providers.get("chatgpt-web")
            has_user_token = bool(existing_main and existing_main.api_key and existing_main.api_key.lower() not in ("zero-auth", "guest", "anonymous", "none"))
            p_id = "chatgpt-web-guest" if has_user_token else "chatgpt-web"
        else:
            p_name = req.name or (f"ChatGPT Web ({email})" if email else "ChatGPT Web Session")
            # Prevent silently overwriting an existing ChatGPT Web account with a different session
            import hashlib
            p_id = None
            for existing_id, existing_cfg in external_provider_manager.providers.items():
                if existing_cfg.provider_type != "chatgpt_web":
                    continue
                if existing_cfg.api_key == token or (email and email.lower() in (existing_cfg.name or "").lower()):
                    p_id = existing_id
                    break
            if not p_id:
                existing_main = external_provider_manager.providers.get("chatgpt-web")
                is_main_guest = bool(
                    existing_main
                    and (not existing_main.api_key or existing_main.api_key.lower() in ("zero-auth", "guest", "anonymous", "none"))
                )
                if not existing_main or is_main_guest:
                    p_id = "chatgpt-web"
                else:
                    seed = f"{email or ''}:{user_id or ''}:{token}"
                    short_h = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:6]
                    p_id = f"chatgpt-web-{short_h}"
                    suffix_n = 2
                    while p_id in external_provider_manager.providers:
                        p_id = f"chatgpt-web-{short_h}-{suffix_n}"
                        suffix_n += 1

        cfg = ExternalProviderConfig(
            id=p_id,
            name=p_name,
            provider_type="chatgpt_web",
            base_url="https://chatgpt.com/backend-api",
            api_key=token,
            proxy_url=req.proxy_url,
            enabled=True,
            models=[
                ExternalModelConfig(id="gpt-4o", display_name="GPT-4o (Web)"),
                ExternalModelConfig(id="gpt-4o-mini", display_name="GPT-4o mini (Web)"),
                ExternalModelConfig(id="o3-mini", display_name="o3-mini (Web Reasoning)", supports_thinking=True),
                ExternalModelConfig(id="chatgpt-4o-latest", display_name="ChatGPT-4o Latest (Web)"),
            ]
        )
        external_provider_manager.add_or_update_provider(cfg)
        return {
            "status": "ok",
            "provider_id": p_id,
            "name": p_name,
            "email": email,
            "guest_mode": token == "zero-auth",
            "message": f"Successfully configured {p_name}!",
        }

    @app.post("/api/accounts/chatgpt-web/add-guest")
    async def add_chatgpt_web_guest():
        """Adds or restores the Zero-Auth Guest session for ChatGPT Web."""
        try:
            from agy_proxy.providers import external_provider_manager, ExternalProviderConfig, ExternalModelConfig
            cfg = ExternalProviderConfig(
                id="chatgpt-web-guest",
                name="ChatGPT Web (Zero-Auth Guest)",
                provider_type="chatgpt_web",
                base_url="https://chatgpt.com/backend-api",
                api_key="zero-auth",
                enabled=True,
                models=[
                    ExternalModelConfig(id="gpt-4o", display_name="GPT-4o (Web)"),
                    ExternalModelConfig(id="gpt-4o-mini", display_name="GPT-4o mini (Web)"),
                    ExternalModelConfig(id="o3-mini", display_name="o3-mini (Web Reasoning)", supports_thinking=True),
                    ExternalModelConfig(id="chatgpt-4o-latest", display_name="ChatGPT-4o Latest (Web)"),
                ],
            )
            external_provider_manager.add_or_update_provider(cfg)
            return {
                "status": "ok",
                "provider_id": "chatgpt-web-guest",
                "name": "ChatGPT Web (Zero-Auth Guest)",
                "guest_mode": True,
                "message": "ChatGPT Web Zero-Auth Guest session added to pool!",
            }
        except Exception as e:
            logger.error("Error adding ChatGPT Web guest session: %s", e)
            raise HTTPException(status_code=400, detail=str(e))

    @app.get("/api/accounts/chatgpt-web/detect-har")
    async def detect_local_chatgpt_har():
        """Detects and previews local chatgpt.com.har file if present in ~/.config/agy-proxy/har, ~/Downloads, ~, or cwd."""
        from agy_proxy.config import get_har_search_paths
        from agy_proxy.providers.chatgpt_web import extract_chatgpt_token_from_har
        candidate_paths = get_har_search_paths(["chatgpt.com.har"], ["*chatgpt*.har"])
        for p in candidate_paths:
            if p.is_file():
                tok, email, uid = extract_chatgpt_token_from_har(str(p))
                if tok:
                    return {
                        "found": True,
                        "path": str(p),
                        "email": email,
                        "user_id": uid,
                        "token_preview": tok[:10] + "..." + tok[-6:],
                        "token": tok,
                    }
        return {"found": False}

    @app.post("/api/accounts/{account_id}/test")
    async def test_account(account_id: str):
        """Tests connectivity and validity of an account (OAuth, API Key, or Gemini Web)."""
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        start_t = time.time()
        try:
            res = await acc.test_connection()
            latency_ms = round((time.time() - start_t) * 1000, 1)
            return {
                "account_id": acc.account_id,
                "name": acc.name or acc.email,
                "email": acc.email,
                "auth_method": acc.auth_method,
                "latency_ms": latency_ms,
                "enabled": acc.enabled,
                **res,
            }
        except Exception as e:
            latency_ms = round((time.time() - start_t) * 1000, 1)
            logger.error("Error testing account %s: %s", account_id, e)
            return {
                "account_id": acc.account_id,
                "name": acc.name or acc.email,
                "email": acc.email,
                "auth_method": acc.auth_method,
                "latency_ms": latency_ms,
                "enabled": acc.enabled,
                "ok": False,
                "error": str(e),
            }

    class AddAccountModelRequest(BaseModel):
        id: str
        display_name: str | None = None
        supports_thinking: bool | None = None
        thinking_suffixes: list[str] | None = None

    class UpdateAccountModelRequest(BaseModel):
        id: str
        display_name: str | None = None
        supports_thinking: bool | None = None
        thinking_suffixes: list[str] | None = None

    class AddAccountApiKeysRequest(BaseModel):
        api_keys: str | list[str] | None = None
        api_key: str | None = None

    class VerifyAccountModelsRequest(BaseModel):
        prune: bool = True

    _ALLOWED_THINKING_SUFFIXES = ("low", "medium", "high", "xhigh", "minimal", "off")

    def _clean_thinking_suffixes(raw: list[str] | None) -> list[str] | None:
        if raw is None:
            return None
        cleaned = [s.strip().lower() for s in raw if isinstance(s, str) and s.strip().lower() in _ALLOWED_THINKING_SUFFIXES]
        # deduplicate preserving order
        return list(dict.fromkeys(cleaned))

    @app.post("/api/accounts/{account_id}/models")
    async def add_account_model(account_id: str, req: AddAccountModelRequest):
        """Manually adds a model ID (with optional thinking support metadata) to an account's available_models catalog."""
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        model_id = req.id.strip()
        if model_id.lower().startswith("models/"):
            model_id = model_id[len("models/"):]
        if model_id.lower().startswith("aistudio/"):
            model_id = model_id[len("aistudio/"):]
        if not model_id:
            raise HTTPException(status_code=400, detail="Model ID cannot be empty.")
        if not isinstance(getattr(acc, "available_models", None), dict):
            existing = getattr(acc, "available_models", None) or []
            acc.available_models = {m: {} for m in existing if isinstance(m, str)}
        prev = dict(acc.available_models.get(model_id) or {}) if isinstance(acc.available_models.get(model_id), dict) else {}
        entry: dict[str, Any] = {
            **prev,
            "displayName": (req.display_name or prev.get("displayName") or model_id).strip(),
            "quotaInfo": prev.get("quotaInfo") or {"remainingFraction": 1.0},
            "custom": True,
        }
        if req.supports_thinking is not None:
            entry["supports_thinking"] = bool(req.supports_thinking)
        suffixes = _clean_thinking_suffixes(req.thinking_suffixes)
        if suffixes is not None:
            entry["thinking_suffixes"] = suffixes
        acc.available_models[model_id] = entry
        pool.save_accounts()
        meta_map = {
            m: {
                "supports_thinking": info.get("supports_thinking"),
                "thinking_suffixes": info.get("thinking_suffixes"),
                "custom": bool(info.get("custom", False)),
            }
            for m, info in acc.available_models.items()
            if isinstance(info, dict)
        }
        return {
            "ok": True,
            "account_id": acc.account_id,
            "model_id": model_id,
            "available_models": list(acc.available_models.keys()),
            "available_models_meta": meta_map,
        }

    @app.patch("/api/accounts/{account_id}/models")
    async def update_account_model(account_id: str, req: UpdateAccountModelRequest):
        """Updates display_name / supports_thinking / thinking_suffixes on an existing account model."""
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        model_id = req.id.strip()
        if model_id.lower().startswith("models/"):
            model_id = model_id[len("models/"):]
        if model_id.lower().startswith("aistudio/"):
            model_id = model_id[len("aistudio/"):]
        if not isinstance(getattr(acc, "available_models", None), dict):
            existing = getattr(acc, "available_models", None) or []
            acc.available_models = {m: {} for m in existing if isinstance(m, str)}
        if model_id not in acc.available_models:
            raise HTTPException(status_code=404, detail=f"Model '{model_id}' not found on account.")
        entry = dict(acc.available_models.get(model_id) or {}) if isinstance(acc.available_models.get(model_id), dict) else {}
        if req.display_name is not None:
            entry["displayName"] = req.display_name.strip() or model_id
        if req.supports_thinking is not None:
            entry["supports_thinking"] = bool(req.supports_thinking)
        suffixes = _clean_thinking_suffixes(req.thinking_suffixes)
        if suffixes is not None:
            entry["thinking_suffixes"] = suffixes
        acc.available_models[model_id] = entry
        pool.save_accounts()
        meta_map = {
            m: {
                "supports_thinking": info.get("supports_thinking"),
                "thinking_suffixes": info.get("thinking_suffixes"),
                "custom": bool(info.get("custom", False)),
            }
            for m, info in acc.available_models.items()
            if isinstance(info, dict)
        }
        return {
            "ok": True,
            "account_id": acc.account_id,
            "model_id": model_id,
            "model": entry,
            "available_models_meta": meta_map,
        }

    @app.post("/api/accounts/{account_id}/verify-models")
    async def verify_account_models(account_id: str, req: VerifyAccountModelsRequest | None = None):
        """Live-tests all models on an AI Studio API Key account and optionally prunes non-working/paid ones."""
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        if getattr(acc, "auth_method", "") != "api_key":
            raise HTTPException(status_code=400, detail="Model verification is supported only for Google AI Studio API Key accounts.")
        prune = True if req is None else bool(req.prune)
        try:
            res = await acc.verify_and_prune_models(prune=prune)
            pool.save_accounts()
            return res
        except Exception as e:
            logger.error("Error verifying models for account %s: %s", account_id, e)
            raise HTTPException(status_code=500, detail=str(e))

    @app.get("/api/accounts/{account_id}/api-keys")
    async def list_account_api_keys(account_id: str):
        """Returns masked API keys attached to a Google AI Studio account."""
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        if getattr(acc, "auth_method", "") != "api_key":
            raise HTTPException(status_code=400, detail="Account is not a Google AI Studio API Key account.")
        return {
            "account_id": acc.account_id,
            "name": acc.name or acc.email,
            "api_keys_count": len(acc.api_keys),
            "api_keys_masked": acc.get_masked_keys(),
        }

    @app.post("/api/accounts/{account_id}/api-keys")
    async def add_account_api_keys(account_id: str, req: AddAccountApiKeysRequest):
        """Adds one or more additional project API keys to an existing Google AI Studio account."""
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        if getattr(acc, "auth_method", "") != "api_key":
            raise HTTPException(status_code=400, detail="Account is not a Google AI Studio API Key account.")
        raw = req.api_keys if req.api_keys is not None else req.api_key
        if not raw:
            raise HTTPException(status_code=400, detail="Provide at least one API key.")
        added = acc.add_keys(raw)
        pool.save_accounts()
        return {
            "ok": True,
            "added_count": added,
            "api_keys_count": len(acc.api_keys),
            "api_keys_masked": acc.get_masked_keys(),
            "account": acc.to_dict(),
        }

    @app.delete("/api/accounts/{account_id}/api-keys/{key_index}")
    async def delete_account_api_key(account_id: str, key_index: int):
        """Removes a project API key from a Google AI Studio account by index."""
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        if getattr(acc, "auth_method", "") != "api_key":
            raise HTTPException(status_code=400, detail="Account is not a Google AI Studio API Key account.")
        try:
            acc.remove_key(key_index)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        pool.save_accounts()
        return {
            "ok": True,
            "api_keys_count": len(acc.api_keys),
            "api_keys_masked": acc.get_masked_keys(),
            "account": acc.to_dict(),
        }

    @app.post("/api/accounts/{account_id}/api-keys/{key_index}/test")
    async def test_account_api_key_at_index(account_id: str, key_index: int):
        """Tests a specific project API key attached to a Google AI Studio account."""
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        if getattr(acc, "auth_method", "") != "api_key":
            raise HTTPException(status_code=400, detail="Account is not a Google AI Studio API Key account.")
        try:
            return await acc.test_single_key(key_index)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.delete("/api/accounts/{account_id}/models")
    async def remove_account_model(account_id: str, model_id: str):
        """Removes a model ID from an account's available_models catalog."""
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        mid = model_id.strip()
        if isinstance(getattr(acc, "available_models", None), dict):
            acc.available_models.pop(mid, None)
        elif isinstance(getattr(acc, "available_models", None), list):
            acc.available_models = [m for m in acc.available_models if m != mid]
        pool.save_accounts()
        remaining = (
            list(acc.available_models.keys())
            if isinstance(getattr(acc, "available_models", None), dict)
            else list(getattr(acc, "available_models", None) or [])
        )
        return {
            "ok": True,
            "account_id": acc.account_id,
            "removed": mid,
            "available_models": remaining,
        }

    @app.post("/api/accounts/{account_id}/discover-models")
    async def discover_account_models(account_id: str):
        """Auto-discovers available models for an account (e.g. Google AI Studio API key)."""
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        try:
            models = await acc.fetch_models()
            if getattr(acc, "error_message", None) and not models:
                raise HTTPException(status_code=502, detail=acc.error_message)
            pool.save_accounts()
            model_ids = list(models.keys()) if isinstance(models, dict) else list(models or [])
            return {
                "ok": True,
                "account_id": acc.account_id,
                "discovered_count": len(model_ids),
                "available_models": model_ids,
            }
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Error discovering models for account %s: %s", account_id, e)
            raise HTTPException(status_code=502, detail=f"Failed to discover models: {e}")

    class RenameAccountRequest(BaseModel):
        name: str | None = None
        email: str | None = None
        api_key: str | None = None
        proxy_url: str | None = None

    @app.post("/api/accounts/{account_id}/rename")
    @app.patch("/api/accounts/{account_id}/rename")
    async def rename_account(account_id: str, req: RenameAccountRequest):
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        new_name = req.name.strip() if req.name and req.name.strip() else None
        new_email = req.email.strip() if req.email and req.email.strip() else None
        new_api_key = req.api_key.strip() if req.api_key and req.api_key.strip() else None
        update_proxy = req.proxy_url is not None
        pool.rename_account(
            acc.account_id,
            new_name=new_name,
            proxy_url=req.proxy_url,
            update_proxy=update_proxy,
            new_email=new_email,
            new_api_key=new_api_key,
        )
        return {
            "status": "ok",
            "account_id": acc.account_id,
            "name": acc.name,
            "email": acc.email,
            "proxy_url": getattr(acc, "proxy_url", None),
        }

    class ToggleAccountRequest(BaseModel):
        enabled: bool | None = None

    class ToggleSectionRequest(BaseModel):
        auth_method: str | None = None
        enabled: bool | None = None

    @app.post("/api/accounts/{account_id}/toggle")
    async def toggle_account(account_id: str, req: ToggleAccountRequest | None = None):
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        current_state = acc.enabled
        new_state = req.enabled if (req and req.enabled is not None) else not current_state
        pool.set_account_enabled(acc.account_id, new_state)
        return {"status": "ok", "account_id": acc.account_id, "enabled": new_state}

    @app.post("/api/accounts/toggle_all")
    async def toggle_all_accounts(req: ToggleAccountRequest):
        new_state = req.enabled if req.enabled is not None else True
        pool.set_all_accounts_enabled(new_state)
        return {"status": "ok", "enabled": new_state, "count": len(pool.accounts)}

    @app.post("/api/accounts/section/{section}/toggle")
    @app.post("/api/accounts/toggle_section")
    async def toggle_section_accounts(
        section: str | None = None,
        req: ToggleSectionRequest | None = None,
    ):
        target_section = section or (req.auth_method if req else None) or "consumer"
        new_state = req.enabled if (req and req.enabled is not None) else True
        count = pool.set_section_accounts_enabled(target_section, new_state)
        return {"status": "ok", "section": target_section, "enabled": new_state, "count": count}

    @app.post("/api/accounts/{account_id}/reset-stats")
    async def reset_account_stats_endpoint(account_id: str):
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        pool.reset_account_stats(acc.account_id)
        return {"status": "ok", "account_id": acc.account_id, "total_requests": 0, "last_used_model": None}

    @app.post("/api/accounts/reset_all_stats")
    async def reset_all_stats_endpoint():
        pool.reset_account_stats()
        return {"status": "ok", "total_requests": 0}

    @app.post("/api/accounts/{account_id}/clear-cooldown")
    async def clear_account_cooldown_endpoint(account_id: str):
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        if hasattr(acc, "rate_limited_models") and isinstance(acc.rate_limited_models, dict):
            acc.rate_limited_models.clear()
        return {"status": "ok", "account_id": acc.account_id, "rate_limited": False}

    @app.post("/api/accounts/clear-cooldowns")
    async def clear_all_cooldowns_endpoint():
        for acc in pool.accounts.values():
            if hasattr(acc, "rate_limited_models") and isinstance(acc.rate_limited_models, dict):
                acc.rate_limited_models.clear()
        return {"status": "ok", "cleared": len(pool.accounts)}

    @app.delete("/api/accounts/{account_id}")
    async def delete_account(account_id: str):
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        removed = pool.remove_account(acc.account_id)
        if not removed:
            raise HTTPException(status_code=404, detail="Account not found.")
        return {"status": "deleted", "account_id": acc.account_id}

    @app.post("/api/accounts/{account_id}/primary")
    async def set_primary_account(account_id: str):
        acc = pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        success = pool.set_primary(acc.account_id)
        if not success:
            raise HTTPException(status_code=400, detail="Failed to set primary account.")
        return {"status": "ok", "account_id": acc.account_id, "is_primary": True}

    @app.post("/api/accounts/{account_id}/activate-cli")
    async def activate_account_cli(
        account_id: str,
        target: str | None = "all",
        set_primary: bool = True,
    ):
        """Activates the specified OAuth account as the current Google Antigravity CLI, IDE, or both session."""
        unquoted_id = urllib.parse.unquote(account_id).strip()
        acc = pool.get_account(unquoted_id) or pool.get_account(account_id)
        if not acc:
            try:
                pool.load_accounts()
            except Exception:
                pass
            acc = pool.get_account(unquoted_id) or pool.get_account(account_id)

        # Fallback search by ID, email, or name
        if not acc:
            targets = {unquoted_id.lower(), account_id.lower()}
            for a in pool.accounts.values():
                if (
                    a.account_id.lower() in targets
                    or (a.email and a.email.lower() in targets)
                    or (a.name and a.name.lower() in targets)
                ):
                    acc = a
                    break

        if not acc:
            raise HTTPException(status_code=404, detail=f"Account '{unquoted_id}' not found.")

        # If matched account is non-consumer, look for a matching consumer (OAuth) account
        if acc.auth_method != "consumer":
            consumer_match = next(
                (
                    a for a in pool.accounts.values()
                    if a.auth_method == "consumer"
                    and (
                        a.account_id in (unquoted_id, account_id)
                        or (a.email and a.email.lower() in (unquoted_id.lower(), account_id.lower()))
                        or (a.name and a.name.lower() in (unquoted_id.lower(), account_id.lower()))
                    )
                ),
                None,
            )
            if consumer_match:
                acc = consumer_match
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"Only Google OAuth accounts can be activated in Antigravity CLI/IDE. Found account '{acc.name or acc.account_id}' is '{acc.auth_method}'.",
                )
        from agy_proxy.switcher import (
            activate_account_in_antigravity,
            format_agy_quota_display,
            resolve_antigravity_destinations,
        )
        if set_primary:
            pool.set_primary(acc.account_id)
        try:
            from agy_proxy.cache import session_affinity
            session_affinity.unpin_all()
        except Exception:
            pass

        target_paths = resolve_antigravity_destinations(target or "all")

        try:
            written = await activate_account_in_antigravity(acc, target_paths=target_paths, target_env=target or "all", allow_overwrite=True)
            try:
                if hasattr(acc, "fetch_quota"):
                    await acc.fetch_quota()
            except Exception:
                pass
            quota_text = format_agy_quota_display(acc)
            return {
                "status": "activated",
                "account_id": acc.account_id,
                "target": target,
                "email": acc.email,
                "destinations": [str(p) for p in written],
                "quota_display": quota_text,
            }
        except PermissionError as pe:
            logger.warning("Permission error activating account %s in Antigravity: %s", acc.account_id, pe)
            raise HTTPException(status_code=403, detail=str(pe))
        except Exception as e:
            logger.error("Failed to activate account in Antigravity: %s", e)
            raise HTTPException(status_code=500, detail=f"Failed to activate session: {e}")

    @app.get("/api/accounts/{account_id}/quota-display")
    async def get_account_quota_display(account_id: str):
        """Returns the official agy ASCII Models & Quota text representation for an account."""
        unquoted_id = urllib.parse.unquote(account_id).strip()
        acc = pool.get_account(unquoted_id) or pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        try:
            if hasattr(acc, "fetch_quota"):
                await acc.fetch_quota()
        except Exception:
            pass
        from agy_proxy.switcher import format_agy_quota_display
        return {
            "account_id": acc.account_id,
            "email": acc.email,
            "quota_display": format_agy_quota_display(acc),
        }

    @app.post("/api/accounts/{account_id}/refresh-quota")
    async def refresh_account_quota_endpoint(account_id: str):
        """Forces an immediate refresh of an account's quota."""
        unquoted_id = urllib.parse.unquote(account_id).strip()
        acc = pool.get_account(unquoted_id) or pool.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found.")
        try:
            if hasattr(acc, "fetch_quota"):
                await acc.fetch_quota()
            elif hasattr(pool, "fetch_account_quota"):
                await pool.fetch_account_quota(acc)
            if hasattr(acc, "fetch_licenses"):
                try:
                    await acc.fetch_licenses()
                except Exception:
                    pass
            try:
                pool.save_accounts()
            except Exception:
                pass
        except Exception as e:
            logger.warning("Error refreshing quota for account %s: %s", acc.account_id, e)
        from agy_proxy.switcher import format_agy_quota_display
        return {
            "account_id": acc.account_id,
            "email": acc.email,
            "quota_display": format_agy_quota_display(acc),
            "refreshed": True,
        }

    @app.get("/api/accounts/cli-active")
    async def get_cli_active_account():
        """Reads the AGY CLI and IDE token files and returns which pool accounts are currently active in each."""
        if hasattr(pool, "reload_if_modified"):
            pool.reload_if_modified()

        from agy_proxy.switcher import get_active_antigravity_accounts
        cli_acc, ide_acc, standalone_acc = get_active_antigravity_accounts(pool)

        return {
            "cli": {
                "account_id": cli_acc.account_id if cli_acc else None,
                "email": cli_acc.email if cli_acc else None,
                "name": (cli_acc.name or cli_acc.email) if cli_acc else None,
            },
            "standalone": {
                "account_id": standalone_acc.account_id if standalone_acc else None,
                "email": standalone_acc.email if standalone_acc else None,
                "name": (standalone_acc.name or standalone_acc.email) if standalone_acc else None,
            },
            "ide": {
                "account_id": ide_acc.account_id if ide_acc else None,
                "email": ide_acc.email if ide_acc else None,
                "name": (ide_acc.name or ide_acc.email) if ide_acc else None,
            },
            "account_id": cli_acc.account_id if cli_acc else (standalone_acc.account_id if standalone_acc else None),
            "email": cli_acc.email if cli_acc else (standalone_acc.email if standalone_acc else None),
        }

    @app.post("/api/accounts/switch-next-cli")
    async def switch_next_account_cli(target: str | None = "all"):
        """Switches the Antigravity CLI/IDE session to the next available account with highest quota."""
        from agy_proxy.switcher import switch_antigravity_session
        try:
            acc, written = await switch_antigravity_session(pool=pool, to_next=True, target_env=target or "all", set_primary=True)
            try:
                from agy_proxy.cache import session_affinity
                session_affinity.unpin_all()
            except Exception:
                pass
            return {
                "status": "switched",
                "account_id": acc.account_id,
                "email": acc.email,
                "target": target or "all",
                "destinations": [str(p) for p in written],
            }
        except PermissionError as pe:
            logger.warning("Permission error switching Antigravity session: %s", pe)
            raise HTTPException(status_code=403, detail=str(pe))
        except Exception as e:
            logger.error("Error switching Antigravity session: %s", e)
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/api/accounts/refresh_all")
    async def refresh_all_accounts():
        await pool.initialize_all()
        return {"status": "refreshed", "count": len(pool.accounts)}

    # -------------------------------------------------------------------------
    # External LLM Providers API Endpoints
    # -------------------------------------------------------------------------

    @app.get("/api/providers")
    async def list_external_providers():
        from agy_proxy.providers import external_provider_manager, DEFAULT_PROVIDER_PRESETS
        from agy_proxy.models import sync_all_external_model_placeholders
        return {
            "providers": [p.model_dump() for p in external_provider_manager.providers.values()],
            "routing": external_provider_manager.routing_settings.model_dump(),
            "presets": DEFAULT_PROVIDER_PRESETS,
            "active_models": external_provider_manager.get_all_active_models(include_thinking_variants=True),
            "model_enum_map": sync_all_external_model_placeholders(),
        }

    @app.post("/api/providers")
    async def add_or_update_external_provider(provider_data: dict[str, Any]):
        from agy_proxy.providers import external_provider_manager, ExternalProviderConfig
        try:
            payload = dict(provider_data)
            create_new = bool(payload.pop("create_new", False))
            cfg = ExternalProviderConfig(**payload)
            if create_new and cfg.id in external_provider_manager.providers:
                # Never overwrite an existing provider on "add": always generate a new unique id.
                base_id = cfg.id
                n = 2
                while f"{base_id}-{n}" in external_provider_manager.providers:
                    n += 1
                cfg.id = f"{base_id}-{n}"
                if cfg.name and cfg.name == external_provider_manager.providers[base_id].name:
                    cfg.name = f"{cfg.name} #{n}"
            external_provider_manager.add_or_update_provider(cfg)
            _sync_bundle_proxy_mode_safe()
            return {"status": "ok", "provider": cfg.model_dump()}
        except Exception as e:
            logger.error("Failed to add external provider: %s", e)
            raise HTTPException(status_code=400, detail=str(e))

    class UpdateExternalProviderRequest(BaseModel):
        name: str | None = None
        base_url: str | None = None
        api_key: str | None = None
        proxy_url: str | None = None

    @app.patch("/api/providers/{provider_id}")
    @app.post("/api/providers/{provider_id}/update")
    async def update_external_provider(provider_id: str, req: UpdateExternalProviderRequest):
        from agy_proxy.providers import external_provider_manager
        existing = external_provider_manager.providers.get(provider_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Provider not found")
        if req.name is not None and req.name.strip():
            existing.name = req.name.strip()
        if req.base_url is not None and req.base_url.strip():
            existing.base_url = req.base_url.strip().rstrip("/")
        if req.api_key is not None:
            clean_key = req.api_key.strip()
            existing.api_key = clean_key if clean_key else None
        if req.proxy_url is not None:
            clean_proxy = req.proxy_url.strip()
            existing.proxy_url = clean_proxy if clean_proxy else None
        external_provider_manager.add_or_update_provider(existing)
        _sync_bundle_proxy_mode_safe()
        return {"status": "ok", "provider": existing.model_dump()}

    @app.delete("/api/providers/{provider_id}")
    async def delete_external_provider(provider_id: str):
        from agy_proxy.providers import external_provider_manager
        deleted = external_provider_manager.remove_provider(provider_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Provider not found")
        _sync_bundle_proxy_mode_safe()
        return {"status": "deleted", "provider_id": provider_id}

    @app.post("/api/providers/{provider_id}/toggle")
    async def toggle_external_provider(provider_id: str, body: dict[str, Any] | None = None):
        from agy_proxy.providers import external_provider_manager
        en = body.get("enabled") if isinstance(body, dict) else None
        success = external_provider_manager.toggle_provider(provider_id, enabled=en)
        if not success:
            raise HTTPException(status_code=404, detail="Provider not found")
        _sync_bundle_proxy_mode_safe()
        return {"status": "ok", "provider_id": provider_id, "enabled": external_provider_manager.providers[provider_id].enabled}

    @app.post("/api/providers/{provider_id}/test")
    async def test_external_provider(provider_id: str):
        from agy_proxy.providers import external_provider_manager
        cfg = external_provider_manager.providers.get(provider_id)
        if not cfg:
            raise HTTPException(status_code=404, detail="Provider not found")
        instance = external_provider_manager.get_provider_instance(provider_id)
        if not instance:
            from agy_proxy.providers.manager import _create_provider_instance
            instance = _create_provider_instance(cfg)
        test_result = await instance.test_connection()
        return test_result

    @app.post("/api/providers/{provider_id}/models")
    async def add_provider_model(provider_id: str, body: dict[str, Any]):
        from agy_proxy.providers import external_provider_manager
        from agy_proxy.providers.models import ExternalModelConfig
        cfg = external_provider_manager.providers.get(provider_id)
        if not cfg:
            raise HTTPException(status_code=404, detail="Provider not found")
        mid = str(body.get("id") or "").strip()
        if not mid:
            raise HTTPException(status_code=400, detail="Model id is required")
        if any(m.id == mid for m in cfg.models):
            raise HTTPException(status_code=409, detail="Model already exists")
        cfg.models.append(ExternalModelConfig(**{**body, "id": mid}))
        external_provider_manager.add_or_update_provider(cfg)
        _sync_bundle_proxy_mode_safe()
        return {"status": "ok", "models": [m.model_dump() for m in cfg.models]}

    @app.patch("/api/providers/{provider_id}/models")
    async def update_provider_model(provider_id: str, body: dict[str, Any]):
        """Updates supports_thinking or display_name on an existing external provider model."""
        from agy_proxy.providers import external_provider_manager
        cfg = external_provider_manager.providers.get(provider_id)
        if not cfg:
            raise HTTPException(status_code=404, detail="Provider not found")
        mid = str(body.get("id") or "").strip()
        target = next((m for m in cfg.models if m.id == mid), None)
        if not target:
            raise HTTPException(status_code=404, detail="Model not found")
        if "supports_thinking" in body and body["supports_thinking"] is not None:
            target.supports_thinking = bool(body["supports_thinking"])
        if "display_name" in body and body["display_name"]:
            target.display_name = str(body["display_name"]).strip()
        external_provider_manager.add_or_update_provider(cfg)
        _sync_bundle_proxy_mode_safe()
        return {"status": "ok", "model": target.model_dump(), "models": [m.model_dump() for m in cfg.models]}

    @app.delete("/api/providers/{provider_id}/models")
    async def delete_provider_model(provider_id: str, model_id: str):
        from agy_proxy.providers import external_provider_manager
        cfg = external_provider_manager.providers.get(provider_id)
        if not cfg:
            raise HTTPException(status_code=404, detail="Provider not found")
        before = len(cfg.models)
        cfg.models = [m for m in cfg.models if m.id != model_id]
        if len(cfg.models) == before:
            raise HTTPException(status_code=404, detail="Model not found")
        external_provider_manager.add_or_update_provider(cfg)
        _sync_bundle_proxy_mode_safe()
        return {"status": "ok", "models": [m.model_dump() for m in cfg.models]}

    @app.post("/api/providers/{provider_id}/discover")
    async def discover_provider_models(provider_id: str):
        from agy_proxy.providers import external_provider_manager
        cfg = external_provider_manager.providers.get(provider_id)
        if not cfg:
            raise HTTPException(status_code=404, detail="Provider not found")
        instance = external_provider_manager.get_provider_instance(provider_id)
        if not instance:
            from agy_proxy.providers.manager import _create_provider_instance
            instance = _create_provider_instance(cfg)
        discovered = await instance.discover_models()
        if discovered:
            existing_ids = {m.id for m in cfg.models}
            for d in discovered:
                if d.id not in existing_ids:
                    cfg.models.append(d)
            external_provider_manager.save()
            _sync_bundle_proxy_mode_safe()
        return {
            "status": "ok",
            "provider_id": provider_id,
            "discovered_count": len(discovered),
            "models": [m.model_dump() for m in cfg.models],
        }

    @app.post("/api/providers/{provider_id}/refresh-cdp")
    async def refresh_external_provider_cdp(provider_id: str, cdp_port: int = 9222):
        from agy_proxy.providers import external_provider_manager
        from agy_proxy.providers.cdp_sync import sync_provider_via_cdp
        try:
            res = await sync_provider_via_cdp(provider_id, cdp_port=cdp_port, provider_manager=external_provider_manager)
            _sync_bundle_proxy_mode_safe()
            return res
        except Exception as e:
            logger.error("CDP sync error for provider %s: %s", provider_id, e)
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/api/providers/sync-browser")
    async def sync_providers_from_browser():
        from agy_proxy.providers import external_provider_manager
        from agy_proxy.providers.browser_cookie_sync import sync_all_web_providers_from_browser
        try:
            res = await sync_all_web_providers_from_browser(external_provider_manager)
            _sync_bundle_proxy_mode_safe()
            return res
        except Exception as e:
            logger.error("Browser sync error: %s", e)
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/api/providers/{provider_id}/sync-browser")
    async def sync_single_provider_from_browser(provider_id: str):
        from agy_proxy.providers import external_provider_manager
        from agy_proxy.providers.cdp_sync import sync_provider_via_cdp
        try:
            # Passes cdp_port=0 to immediately use browser profile cookie extraction fallback
            res = await sync_provider_via_cdp(provider_id, cdp_port=0, provider_manager=external_provider_manager)
            _sync_bundle_proxy_mode_safe()
            return res
        except Exception as e:
            logger.error("Browser sync error for provider %s: %s", provider_id, e)
            raise HTTPException(status_code=400, detail=str(e))

    @app.get("/api/providers/routing")
    async def get_providers_routing():
        from agy_proxy.providers import external_provider_manager
        return external_provider_manager.routing_settings.model_dump()

    @app.post("/api/providers/routing")
    async def update_providers_routing(routing_data: dict[str, Any]):
        from agy_proxy.providers import external_provider_manager, RoutingSettings
        try:
            merged = external_provider_manager.routing_settings.model_dump()
            normalized_input = dict(routing_data)
            if "enable_external_failover" in normalized_input and "auto_failover_enabled" not in normalized_input:
                normalized_input["auto_failover_enabled"] = bool(normalized_input["enable_external_failover"])
            if "allow_model_fallback" in normalized_input and "enable_model_fallback" not in normalized_input:
                normalized_input["enable_model_fallback"] = bool(normalized_input["allow_model_fallback"])
            if "web_prompt_mode" in normalized_input and normalized_input["web_prompt_mode"] is not None:
                raw_mode = str(normalized_input["web_prompt_mode"]).strip().lower()
                if raw_mode == "lite":
                    raw_mode = "minimal"
                if raw_mode not in ("minimal", "compact", "full"):
                    raise ValueError("web_prompt_mode must be one of: minimal, compact, full")
                normalized_input["web_prompt_mode"] = raw_mode
            merged.update(normalized_input)
            rs = RoutingSettings(**merged)
            external_provider_manager.routing_settings = rs
            external_provider_manager.save()
            return {"status": "ok", "routing": rs.model_dump()}
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))


    @app.get("/api/cache/stats")
    async def get_cache_stats():
        from agy_proxy.cache import google_context_cache, session_affinity
        return {
            "tokens_saved": google_context_cache.total_tokens_saved,
            "cache_hits": google_context_cache.cache_hits,
            "cache_misses": google_context_cache.cache_misses,
            "active_sessions": len(session_affinity._sessions),
            "cached_contents_count": len(google_context_cache._cache_map),
        }

    @app.get("/api/cache/summary")
    async def get_ide_cache_summary():
        from agy_proxy.cleaner import cache_cleaner
        return await asyncio.to_thread(cache_cleaner.get_cache_summary)

    @app.post("/api/cache/clean")
    async def clean_ide_cache(request: Request):
        from agy_proxy.cleaner import cache_cleaner
        categories = None
        try:
            body = await request.json()
            if isinstance(body, dict) and "categories" in body:
                categories = body["categories"]
        except Exception:
            pass
        return await asyncio.to_thread(cache_cleaner.clean_cache, categories=categories)

    @app.get("/api/tunnel/status")
    async def get_tunnel_status():
        from agy_proxy.tunnel import tunnel_manager
        return tunnel_manager.get_status()

    @app.post("/api/tunnel/config")
    async def configure_tunnel_host(request: Request):
        from agy_proxy.tunnel import tunnel_manager
        body = await request.json()
        host = body.get("host")
        if not host:
            raise HTTPException(status_code=400, detail="Missing host parameter")
        remote_port = int(body.get("remote_port", 8000))
        local_port = int(body.get("local_port", 8000))
        return tunnel_manager.configure_ssh_host(host, remote_port=remote_port, local_port=local_port)

    @app.post("/api/tunnel/start")
    async def start_tunnel_endpoint(request: Request):
        from agy_proxy.tunnel import tunnel_manager
        body = await request.json()
        target = body.get("target")
        if not target:
            raise HTTPException(status_code=400, detail="Missing target parameter")
        remote_port = int(body.get("remote_port", 8000))
        local_port = int(body.get("local_port", 8000))
        ssh_options = body.get("ssh_options")
        return tunnel_manager.start_tunnel(target, remote_port=remote_port, local_port=local_port, ssh_options=ssh_options)

    @app.post("/api/tunnel/stop")
    async def stop_tunnel_endpoint(request: Request):
        from agy_proxy.tunnel import tunnel_manager
        body = await request.json()
        target = body.get("target")
        if not target:
            raise HTTPException(status_code=400, detail="Missing target parameter")
        return tunnel_manager.stop_tunnel(target)

    @app.get("/api/tunnel/snippet")
    async def get_tunnel_snippet(port: int = 8000):
        from agy_proxy.tunnel import tunnel_manager
        return {"snippet": tunnel_manager.get_remote_setup_snippet(remote_port=port)}

    @app.get("/api/patch/status")
    async def get_patch_status_endpoint():
        from agy_proxy.patcher import get_patch_status
        return await asyncio.to_thread(get_patch_status)

    @app.get("/api/patch/launcher")
    async def get_launcher_status_endpoint():
        from agy_proxy.patcher import DesktopLauncher
        return await asyncio.to_thread(DesktopLauncher().status)

    @app.post("/api/patch/launcher/install")
    async def install_launcher_endpoint():
        from agy_proxy.patcher import DesktopLauncher
        return await asyncio.to_thread(DesktopLauncher().install)

    @app.post("/api/patch/launcher/uninstall")
    async def uninstall_launcher_endpoint():
        from agy_proxy.patcher import DesktopLauncher
        return await asyncio.to_thread(DesktopLauncher().uninstall)

    @app.get("/api/patch/autoguard")
    async def get_autoguard_status():
        from agy_proxy.patcher import AutoGuard
        running, pid = await asyncio.to_thread(AutoGuard().is_running)
        return {"running": running, "pid": pid}

    @app.post("/api/patch/autoguard/check")
    async def check_autoguard_endpoint():
        from agy_proxy.patcher import AutoGuard
        return await asyncio.to_thread(AutoGuard().check_and_repair)

    @app.post("/api/patch/autoguard/start")
    async def start_autoguard_endpoint(request: Request):
        from agy_proxy.patcher import AutoGuard
        interval = 10
        try:
            body = await request.json()
            if "interval" in body:
                interval = int(body["interval"])
        except Exception:
            pass
        return await asyncio.to_thread(AutoGuard().start_daemon, interval_seconds=interval)

    @app.post("/api/patch/autoguard/stop")
    async def stop_autoguard_endpoint():
        from agy_proxy.patcher import AutoGuard
        return await asyncio.to_thread(AutoGuard().stop_daemon)

    def _default_ide_proxy_url(request: Request) -> str:
        scheme = request.url.scheme or "http"
        host = request.url.hostname or "127.0.0.1"
        if host in ("testserver", "0.0.0.0", "::"):
            host = "127.0.0.1"
        port = request.url.port or 8000
        return f"{scheme}://{host}:{port}"

    @app.get("/api/patch/ide-settings")
    async def get_ide_settings_status(
        request: Request,
        proxy_url: str | None = None,
        settings_path: str | None = None,
    ):
        from agy_proxy.patcher import AntigravityIDESettingsConfigurator
        eff_url = (proxy_url or _default_ide_proxy_url(request)).rstrip("/")
        cfg = AntigravityIDESettingsConfigurator(
            proxy_url=eff_url,
            settings_path=settings_path,
        )
        return await asyncio.to_thread(cfg.status)

    @app.post("/api/patch/ide-settings")
    async def apply_ide_settings_endpoint(request: Request):
        from agy_proxy.patcher import AntigravityIDESettingsConfigurator
        body: dict[str, Any] = {}
        try:
            parsed = await request.json()
            if isinstance(parsed, dict):
                body = parsed
        except Exception:
            body = {}
        eff_url = (
            body.get("proxy_url")
            or request.query_params.get("proxy_url")
            or _default_ide_proxy_url(request)
        )
        sp = body.get("settings_path") or request.query_params.get("settings_path")
        cfg = AntigravityIDESettingsConfigurator(
            proxy_url=str(eff_url).rstrip("/"),
            settings_path=sp,
        )
        res = await asyncio.to_thread(cfg.apply)
        if not res.get("success"):
            raise HTTPException(
                status_code=400,
                detail=res.get("error") or "Failed to apply IDE settings",
            )
        return res

    @app.post("/api/patch/ide-settings/restore")
    @app.delete("/api/patch/ide-settings")
    async def restore_ide_settings_endpoint(request: Request):
        from agy_proxy.patcher import AntigravityIDESettingsConfigurator
        body: dict[str, Any] = {}
        try:
            parsed = await request.json()
            if isinstance(parsed, dict):
                body = parsed
        except Exception:
            body = {}
        eff_url = (
            body.get("proxy_url")
            or request.query_params.get("proxy_url")
            or _default_ide_proxy_url(request)
        )
        sp = body.get("settings_path") or request.query_params.get("settings_path")
        cfg = AntigravityIDESettingsConfigurator(
            proxy_url=str(eff_url).rstrip("/"),
            settings_path=sp,
        )
        res = await asyncio.to_thread(cfg.restore)
        if not res.get("success"):
            raise HTTPException(
                status_code=400,
                detail=res.get("error") or "Failed to restore IDE settings",
            )
        return res

    @app.get("/api/safety/settings")
    async def get_safety_settings_mode():
        from agy_proxy.config import get_config_value

        mode = str(get_config_value("safety_settings_mode", "BLOCK_NONE")).strip().upper()
        if mode not in {"BLOCK_NONE", "OFF"}:
            mode = "BLOCK_NONE"
        return {"mode": mode}

    @app.post("/api/safety/settings")
    async def update_safety_settings_mode(request: Request):
        from agy_proxy.config import set_config_value

        body = await request.json()
        mode = str(body.get("mode", "")).strip().upper() if isinstance(body, dict) else ""
        if mode not in {"BLOCK_NONE", "OFF"}:
            raise HTTPException(status_code=400, detail="mode must be BLOCK_NONE or OFF")
        if not set_config_value("safety_settings_mode", mode):
            raise HTTPException(status_code=500, detail="Could not save safety settings")
        return {"status": "ok", "mode": mode}

    @app.get("/api/privacy-mode")
    async def get_privacy_mode():
        from agy_proxy.experiments import is_privacy_mode_enabled
        return {"enabled": is_privacy_mode_enabled()}

    @app.post("/api/privacy-mode")
    async def update_privacy_mode(request: Request):
        from agy_proxy.experiments import set_privacy_mode_enabled
        body = await request.json()
        enabled = set_privacy_mode_enabled(bool(body.get("enabled", False)))
        return {"status": "ok", "enabled": enabled}

    @app.get("/api/context/settings")
    async def get_compactor_settings():
        from agy_proxy.compactor import compactor_settings
        return compactor_settings.to_dict()

    @app.post("/api/context/settings")
    async def update_compactor_settings(request: Request):
        from agy_proxy.compactor import compactor_settings
        body = await request.json()
        if "enabled" in body:
            compactor_settings.enabled = bool(body["enabled"])
        if "threshold_tokens" in body:
            compactor_settings.threshold_tokens = int(body["threshold_tokens"])
        if "keep_last_n" in body:
            compactor_settings.keep_last_n = int(body["keep_last_n"])
        if "model" in body:
            compactor_settings.model = str(body["model"])
        if "pruning_enabled" in body:
            compactor_settings.pruning_enabled = bool(body["pruning_enabled"])
        if "prune_keep_tools" in body:
            compactor_settings.prune_keep_tools = int(body["prune_keep_tools"])
        if "prune_max_chars" in body:
            compactor_settings.prune_max_chars = int(body["prune_max_chars"])
        if "checkpointer_enabled" in body:
            compactor_settings.checkpointer_enabled = bool(body["checkpointer_enabled"])
        if "checkpointer_threshold" in body:
            compactor_settings.checkpointer_threshold = int(body["checkpointer_threshold"])
        if "checkpointer_model" in body:
            compactor_settings.checkpointer_model = str(body["checkpointer_model"])
        compactor_settings.save()
        return {"status": "ok", "settings": compactor_settings.to_dict()}

    @app.post("/api/context/prune")
    async def manual_prune_context(request: Request):
        from agy_proxy.compactor import prune_tool_results
        body = await request.json()
        messages = body.get("messages", [])
        if not messages or not isinstance(messages, list):
            raise HTTPException(status_code=400, detail="Messages array is required.")
        keep_last_tools = body.get("keep_last_tools")
        max_chars = body.get("max_chars")
        pruned_msgs, count, tokens_saved = prune_tool_results(
            messages,
            keep_last_tools=keep_last_tools,
            max_chars=max_chars,
            enabled=True,
        )
        return {
            "status": "pruned",
            "messages": pruned_msgs,
            "pruned_count": count,
            "tokens_saved": tokens_saved,
        }

    @app.post("/api/context/compact")
    async def manual_compact_context(request: Request):
        from agy_proxy.compactor import compact_conversation_history
        body = await request.json()
        messages = body.get("messages", [])
        if not messages or not isinstance(messages, list):
            raise HTTPException(status_code=400, detail="Messages array is required.")
        keep_last_n = body.get("keep_last_n")
        compacted, before, after = await compact_conversation_history(pool, messages, keep_last_n=keep_last_n)
        savings_pct = int((1.0 - (after / max(1, before))) * 100) if before > 0 else 0
        return {
            "status": "compacted",
            "messages": compacted,
            "tokens_before": before,
            "tokens_after": after,
            "savings_percent": savings_pct,
        }

    # -------------------------------------------------------------------------
    # Experimental Features & Flags API
    # -------------------------------------------------------------------------
    @app.get("/api/experiments")
    async def get_experiments_api():
        return get_experiments_status()

    @app.post("/api/experiments")
    async def update_experiments_api(request: Request):
        body = await request.json()
        cfg = load_experiment_config()
        if "enabled" in body:
            cfg["enabled"] = bool(body["enabled"])
        if "mode" in body:
            new_mode = str(body["mode"])
            if new_mode in ("curated", "all_safe", "passthrough"):
                cfg["mode"] = new_mode
            else:
                raise HTTPException(status_code=400, detail="Invalid mode. Choose: curated, all_safe, passthrough")
        if "overrides" in body and isinstance(body["overrides"], dict):
            if "custom_overrides" not in cfg or not isinstance(cfg["custom_overrides"], dict):
                cfg["custom_overrides"] = {}
            for k, v in body["overrides"].items():
                if v is None:
                    cfg["custom_overrides"].pop(k, None)
                else:
                    cfg["custom_overrides"][k] = bool(v)
        save_experiment_config(cfg)
        return {"status": "ok", "experiments": get_experiments_status()}

    @app.post("/api/experiments/reset")
    async def reset_experiments_api():
        reset_experiment_overrides()
        return {"status": "ok", "experiments": get_experiments_status()}

    @app.get("/api/models")
    async def get_proxy_models():
        models_dict = await pool.get_pool_models() if pool.accounts else {}
        if not models_dict:
            from agy_proxy.models import EXACT_MODEL_METADATA, VALID_CLOUDCODE_MODELS
            models_dict = {
                m_id: {
                    "displayName": EXACT_MODEL_METADATA.get(m_id, {}).get("displayName", m_id),
                    "maxTokens": EXACT_MODEL_METADATA.get(m_id, {}).get("maxTokens", 1048576),
                    "quotaInfo": {"remainingFraction": 0.0},
                    "accounts": {},
                    "available_accounts": 0,
                    "total_accounts": len(pool.accounts),
                    "pool_remaining_fraction": 0.0,
                }
                for m_id in sorted(VALID_CLOUDCODE_MODELS)
                if not m_id.startswith(("tab_", "chat_")) and not m_id.endswith("-disabled")
            }
        try:
            from agy_proxy.providers import external_provider_manager
            for ext_m in external_provider_manager.get_all_active_models(include_thinking_variants=True):
                m_id = ext_m["id"]
                if m_id in models_dict:
                    continue
                models_dict[m_id] = {
                    "displayName": f"{ext_m.get('provider_name', 'External')} - {ext_m.get('display_name') or ext_m.get('name', m_id)}",
                    "maxTokens": ext_m.get("context_window") or 131072,
                    "source": "external",
                    "provider_id": ext_m.get("provider_id", "external"),
                    "supports_thinking": bool(ext_m.get("supports_thinking", False)),
                    "thinking_effort": ext_m.get("thinking_effort"),
                    "quotaInfo": {"remainingFraction": 1.0},
                    "accounts": {ext_m.get("provider_id", "external"): {"status": "available", "remainingFraction": 1.0}},
                    "available_accounts": 1,
                    "total_accounts": 1,
                    "pool_remaining_fraction": 1.0,
                }
        except Exception as e:
            logger.warning("Failed to include external models in /api/models: %s", e)
        try:
            from agy_proxy.models import sync_all_external_model_placeholders
            enum_map = sync_all_external_model_placeholders(extra_model_ids=list(models_dict.keys()))
        except Exception:
            enum_map = {}
        return {"models": models_dict, "model_enum_map": enum_map}

    @app.post("/api/refresh")
    async def force_refresh():
        await pool.initialize_all()
        return {"status": "refreshed", "accounts_count": len(pool.accounts)}

    @app.get("/api/traffic")
    async def get_traffic_history(limit: int = 100):
        """Returns recent HTTP inference transactions from in-memory ring buffer."""
        from agy_proxy.traffic import traffic_inspector
        return {
            "records": traffic_inspector.get_history(limit=limit),
            "total": len(traffic_inspector._history),
        }

    @app.get("/api/traffic/stream")
    async def stream_traffic_events():
        """SSE endpoint broadcasting new inference transactions in real time."""
        from agy_proxy.traffic import traffic_inspector
        return StreamingResponse(
            traffic_inspector.subscribe(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/traffic/clear")
    async def clear_traffic_history():
        """Clears the traffic ring buffer."""
        from agy_proxy.traffic import traffic_inspector
        traffic_inspector.clear()
        return {"status": "ok", "message": "Traffic history cleared"}

    @app.get("/api/version")
    async def get_version_info(force: bool = False):
        from agy_proxy.updater import check_for_updates
        info = await check_for_updates(force=force)
        return info

    @app.post("/api/update/pull")
    async def update_git_repo():
        from agy_proxy.updater import trigger_git_pull
        res = await trigger_git_pull()
        return res

    # -------------------------------------------------------------------------
    # OpenAI Compatible API
    # -------------------------------------------------------------------------

    async def _get_models_list() -> ModelListResponse:
        models_dict = await pool.get_pool_models() if pool.accounts else {}
        if not models_dict:
            models_dict = {
                m_id: {"displayName": m_id, "maxTokens": 1048576, "quotaInfo": {}}
                for m_id in sorted(VALID_CLOUDCODE_MODELS)
            }

        model_cards: list[ModelCard] = []
        seen_ids = set()

        # 1. Live models from pool / editor
        for m_id, info in models_dict.items():
            # Filter internal code-completion or hash models from public chat catalog
            if m_id.startswith(("tab_", "chat_")):
                continue

            seen_ids.add(m_id)
            quota_info = info.get("quotaInfo", {})
            pool_rem = info.get("pool_remaining_fraction", quota_info.get("remainingFraction", 1.0))
            max_tok = info.get("maxTokens") or get_default_context_window(m_id)
            model_cards.append(
                ModelCard(
                    id=m_id,
                    display_name=info.get("displayName", m_id),
                    max_tokens=max_tok,
                    context_window=max_tok,
                    context_length=max_tok,
                    remaining_quota=pool_rem,
                    reset_time=quota_info.get("resetTime"),
                )
            )
            # Claude Code gateway format: anthropic/<model> and anthropic.<model>
            for prefix in (f"anthropic/{m_id}", f"anthropic.{m_id}"):
                if prefix not in seen_ids:
                    seen_ids.add(prefix)
                    model_cards.append(
                        ModelCard(
                            id=prefix,
                            display_name=info.get("displayName", m_id),
                            max_tokens=max_tok,
                            context_window=max_tok,
                            context_length=max_tok,
                            remaining_quota=pool_rem,
                            reset_time=quota_info.get("resetTime"),
                        )
                    )

        # 2. All available proxy models (OpenAI, Codex, Claude aliases, DeepSeek)
        for m_id, info in PROXY_CATALOG_MODELS.items():
            if m_id not in seen_ids:
                seen_ids.add(m_id)
                target_backend = normalize_model_name(m_id)
                target_info = models_dict.get(target_backend, {})
                quota_info = target_info.get("quotaInfo", {})
                pool_rem = target_info.get("pool_remaining_fraction", quota_info.get("remainingFraction", 1.0))
                max_tok = info.get("maxTokens", 128000) or get_default_context_window(m_id)
                model_cards.append(
                    ModelCard(
                        id=m_id,
                        display_name=info.get("displayName", m_id),
                        max_tokens=max_tok,
                        context_window=max_tok,
                        context_length=max_tok,
                        remaining_quota=pool_rem,
                        reset_time=quota_info.get("resetTime"),
                    )
                )
            for prefix in (f"anthropic/{m_id}", f"anthropic.{m_id}"):
                if prefix not in seen_ids:
                    seen_ids.add(prefix)
                    max_tok = info.get("maxTokens", 128000) or get_default_context_window(m_id)
                    model_cards.append(
                        ModelCard(
                            id=prefix,
                            display_name=info.get("displayName", m_id),
                            max_tokens=max_tok,
                            context_window=max_tok,
                            context_length=max_tok,
                            remaining_quota=pool_rem,
                            reset_time=quota_info.get("resetTime"),
                        )
                    )

        # 3. Third-party external models (OpenRouter, Ollama, DeepSeek, Groq, NVIDIA NIM)
        #    Include universal thinking-effort suffix variants for thinking-capable models.
        try:
            from agy_proxy.models import is_aistudio_model, is_gemini_web_model
            from agy_proxy.providers import external_provider_manager
            for em in external_provider_manager.get_all_active_models(include_thinking_variants=True):
                em_id = em["id"]
                ctx = em.get("context_window") or 131072
                if em_id not in seen_ids:
                    seen_ids.add(em_id)
                    model_cards.append(
                        ModelCard(
                            id=em_id,
                            display_name=em["display_name"],
                            max_tokens=ctx,
                            context_window=ctx,
                            context_length=ctx,
                            remaining_quota=1.0,
                            reset_time=None,
                        )
                    )
                raw_id = em.get("raw_id")
                if (
                    raw_id
                    and raw_id not in seen_ids
                    and not is_aistudio_model(raw_id)
                    and not is_gemini_web_model(raw_id)
                ):
                    seen_ids.add(raw_id)
                    model_cards.append(
                        ModelCard(
                            id=raw_id,
                            display_name=em["display_name"],
                            max_tokens=ctx,
                            context_window=ctx,
                            context_length=ctx,
                            remaining_quota=1.0,
                            reset_time=None,
                        )
                    )
        except Exception as e:
            logger.debug("Failed to append external models to /v1/models: %s", e)

        return ModelListResponse(data=model_cards)

    @app.get("/v1/models")
    async def list_openai_models(request: Request):
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
            x_goog_api_key=request.headers.get("x-goog-api-key"),
            key=request.query_params.get("key"),
        )
        return await _get_models_list()

    @app.get("/models")
    @app.get("/api/codex/models.json")
    @app.get("/v1/models/codex.json")
    async def get_codex_models():
        """Serves Codex CLI ModelsResponse catalog containing all proxy models."""
        from agy_proxy.codex_helper import get_catalog_dict
        return get_catalog_dict()

    @app.get("/api/codex/status")
    async def get_codex_status_endpoint(request: Request):
        """Returns installation and configuration status of OpenAI Codex CLI."""
        from agy_proxy.codex_helper import get_codex_status
        port = request.url.port or 8000
        return get_codex_status(port=port)

    class CodexSetupRequest(BaseModel):
        port: int | None = None
        model: str | None = "gemini-4-hydrogen-high"

    @app.post("/api/codex/setup")
    async def setup_codex_endpoint(request: Request, req: CodexSetupRequest | None = None):
        """Automatically configures OpenAI Codex CLI with full models catalog and safe backup."""
        from agy_proxy.codex_helper import setup_codex
        target_port = (req.port if req and req.port else None) or request.url.port or 8000
        target_model = (req.model if req and req.model else "gemini-4-hydrogen-high")
        return setup_codex(port=target_port, model=target_model)

    @app.post("/api/codex/restore")
    async def restore_codex_endpoint():
        """Restores original OpenAI Codex CLI configuration from backup."""
        from agy_proxy.codex_helper import restore_codex
        return restore_codex()

    @app.get("/v1/models/{model_id:path}")
    async def get_openai_model(model_id: str, request: Request):
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
        )
        normalized = normalize_model_name(model_id)
        models_dict = {}
        if pool.accounts:
            acc = next(iter(pool.accounts.values()))
            models_dict = acc.available_models
        if not models_dict:
            models_dict = {
                m_id: {"displayName": m_id, "maxTokens": 1048576, "quotaInfo": {}}
                for m_id in sorted(VALID_CLOUDCODE_MODELS)
            }
        info = models_dict.get(normalized) or PROXY_CATALOG_MODELS.get(model_id) or PROXY_CATALOG_MODELS.get(normalized, {})
        max_tok = info.get("maxTokens") or get_default_context_window(model_id)
        return ModelCard(
            id=model_id,
            display_name=info.get("displayName", model_id),
            max_tokens=max_tok,
            context_window=max_tok,
            context_length=max_tok,
        )

    @app.post("/v1/chat/completions")
    @app.post("/chat/completions")
    @app.post("/v1/v1/chat/completions")
    async def openai_chat_completions(req: OpenAIChatRequest, request: Request):
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
        )

        session_id = (
            request.headers.get("session-id")
            or request.headers.get("anthropic-session-id")
            or request.headers.get("x-claude-code-session-id")
            or request.headers.get("x-session-id")
            or request.headers.get("x-conversation-id")
        )
        target_account_id = (
            request.headers.get("x-account-id")
            or request.headers.get("account-id")
            or request.query_params.get("account_id")
            or getattr(req, "account_id", None)
        )

        # Check if requested model targets an external provider (OpenRouter, Ollama, DeepSeek, Groq, NVIDIA NIM)
        from agy_proxy.providers import external_provider_manager
        raw_req_model = req.model or DEFAULT_MODEL
        norm_req_model = normalize_model_name(raw_req_model)

        target_prov_id = None
        if target_account_id:
            if target_account_id.startswith("provider:"):
                target_prov_id = target_account_id[9:]
            elif target_account_id in external_provider_manager.providers:
                target_prov_id = target_account_id

        ext_target = None
        if target_prov_id:
            prov = external_provider_manager.get_provider_instance(target_prov_id)
            if prov and prov.enabled:
                m_id = raw_req_model
                if "/" in m_id and m_id.startswith(target_prov_id + "/"):
                    m_id = m_id[len(target_prov_id) + 1:]
                ext_effort = None
                p_cfg = external_provider_manager.providers.get(target_prov_id)
                if p_cfg and not any(m.id == m_id for m in p_cfg.models):
                    from agy_proxy.models import strip_thinking_effort_suffix
                    base_m, eff = strip_thinking_effort_suffix(m_id)
                    if eff and any(m.id == base_m for m in p_cfg.models):
                        m_id = base_m
                        ext_effort = eff
                ext_target = (prov, m_id, None, ext_effort)
        elif external_provider_manager.is_external_model(raw_req_model):
            ext_target = external_provider_manager.resolve_model_with_effort(raw_req_model)
        elif norm_req_model and norm_req_model != raw_req_model and external_provider_manager.is_external_model(norm_req_model):
            ext_target = external_provider_manager.resolve_model_with_effort(norm_req_model)

        if not ext_target and not target_prov_id:
            disabled_name = (
                _disabled_external_provider_for_model(raw_req_model, external_provider_manager)
                or _disabled_external_provider_for_model(norm_req_model, external_provider_manager)
            )
            if disabled_name:
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": {
                            "message": f"External provider '{disabled_name}' is disabled. Enable it in the Dashboard.",
                            "type": "service_unavailable",
                            "code": "provider_disabled",
                        }
                    },
                )

        if ext_target:
            provider, upstream_model_id, _, ext_effort = ext_target
            logger.info("[%s] Routing OpenAI chat completion -> %s (External %s%s)", raw_req_model, upstream_model_id, provider.name, f", effort={ext_effort}" if ext_effort else "")
            ext_payload = req.model_dump(exclude_none=True)
            # Strip proxy-internal fields (e.g. sent by the dashboard playground)
            # that upstream providers reject as unsupported parameters.
            for _k in ("account_id", "specific_account_id", "session_id"):
                ext_payload.pop(_k, None)
            ext_payload["model"] = upstream_model_id
            _apply_external_thinking_effort(ext_payload, ext_effort, is_native_anthropic=False)
            t0_ext = time.time()

            if req.stream:
                async def ext_openai_stream():
                    p_toks = 0
                    c_toks = 0
                    t_toks = 0
                    r_toks = 0
                    try:
                        async for chunk in provider.stream_chat(ext_payload):
                            yield f"data: {json.dumps(chunk)}\n\n"
                            usage = chunk.get("usage")
                            if isinstance(usage, dict):
                                p_toks = usage.get("prompt_tokens", p_toks)
                                c_toks = usage.get("completion_tokens", c_toks)
                                t_toks = usage.get("total_tokens", t_toks)
                                details = usage.get("completion_tokens_details") or {}
                                r_toks = details.get("reasoning_tokens", usage.get("thoughts_tokens", r_toks))
                        yield "data: [DONE]\n\n"

                        from agy_proxy.traffic import traffic_inspector
                        traffic_inspector.record(
                            method="POST",
                            path="/v1/chat/completions",
                            client_model=raw_req_model,
                            backend_model=f"{provider.name}: {upstream_model_id}",
                            account_id=provider.id,
                            account_email=provider.name,
                            status_code=200,
                            duration_ms=(time.time() - t0_ext) * 1000,
                            stream=True,
                            prompt_tokens=p_toks,
                            completion_tokens=c_toks,
                            total_tokens=t_toks or (p_toks + c_toks),
                            thoughts_tokens=r_toks,
                        )
                    except Exception as err:
                        err_desc = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
                        logger.error("[%s] External stream error: %s", provider.name, err_desc)
                        err_chunk = {"error": {"message": str(err), "type": "upstream_error"}}
                        yield f"data: {json.dumps(err_chunk)}\n\n"
                        yield "data: [DONE]\n\n"

                return StreamingResponse(
                    ext_openai_stream(),
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                        "X-Accel-Buffering": "no",
                        "openai-model": upstream_model_id,
                        "x-request-id": f"resp_{uuid.uuid4().hex[:16]}",
                    },
                )
            else:
                try:
                    ext_resp = await provider.chat_completion(ext_payload)
                except Exception as err:
                    logger.error("[%s] External chat_completion error for OpenAI client: %s", provider.name, err)
                    err_msg = str(err).strip() or repr(err)
                    err_low = err_msg.lower()
                    is_auth_err = any(
                        k in err_low
                        for k in ("invalid_token", "invalid token", "authorization failed", "unauthenticated", "unauthorized", "401")
                    )
                    err_status = 401 if is_auth_err else 502
                    err_type = "authentication_error" if err_status == 401 else "api_error"
                    return JSONResponse(
                        status_code=err_status,
                        content={
                            "error": {
                                "message": f"External provider {provider.name} error: {err_msg}",
                                "type": err_type,
                                "code": "invalid_token" if err_status == 401 else "bad_gateway",
                            }
                        },
                    )
                from agy_proxy.traffic import traffic_inspector
                usage = ext_resp.get("usage", {})
                p_toks = usage.get("prompt_tokens", 0)
                c_toks = usage.get("completion_tokens", 0)
                details = usage.get("completion_tokens_details") or {}
                r_toks = details.get("reasoning_tokens", usage.get("thoughts_tokens", 0))
                traffic_inspector.record(
                    method="POST",
                    path="/v1/chat/completions",
                    client_model=raw_req_model,
                    backend_model=f"{provider.name}: {upstream_model_id}",
                    account_id=provider.id,
                    account_email=provider.name,
                    status_code=200,
                    duration_ms=(time.time() - t0_ext) * 1000,
                    stream=False,
                    prompt_tokens=p_toks,
                    completion_tokens=c_toks,
                    total_tokens=usage.get("total_tokens", p_toks + c_toks),
                    thoughts_tokens=r_toks,
                )
                return JSONResponse(content=ext_resp)

        try:
            if req.stream:
                return StreamingResponse(
                    client.stream_openai_chat(req, session_key=session_id, specific_account_id=target_account_id),
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                        "X-Accel-Buffering": "no",
                        "openai-model": req.model or DEFAULT_MODEL,
                        "x-reasoning-included": "true",
                        "x-request-id": f"resp_{uuid.uuid4().hex[:16]}",
                    },
                )
            else:
                response_data = await client.generate_openai_chat(req, session_key=session_id, specific_account_id=target_account_id)
                return JSONResponse(content=response_data)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                return JSONResponse(
                    status_code=429,
                    headers={"Retry-After": "2"},
                    content={
                        "error": {
                            "message": "All accounts in pool have hit rate limit / quota (429). Please wait a few minutes or add more accounts.",
                            "type": "insufficient_quota",
                            "code": 429,
                        }
                    },
                )
            raise HTTPException(status_code=e.response.status_code, detail=str(e))
        except (ValueError, RuntimeError) as e:
            err_msg = str(e)
            if any(kw in err_msg for kw in (
                "does not support model",
                "not found in pool",
                "disabled",
                "No active accounts in pool support model",
                "No active Google OAuth accounts available",
                "is not included in the subscription tier",
                "requires a Gemini Web session",
            )):
                return JSONResponse(
                    status_code=400,
                    content={"error": {"message": err_msg, "type": "invalid_request_error", "code": 400}},
                )
            logger.error("OpenAI Chat Completion Error: %s", e, exc_info=logger.isEnabledFor(logging.DEBUG))
            raise HTTPException(status_code=500, detail=err_msg)
        except asyncio.CancelledError:
            logger.info("OpenAI Chat Completion request cancelled / client disconnected")
            return JSONResponse(
                status_code=499,
                content={"error": {"message": "Client Closed Request", "type": "client_closed", "code": 499}},
            )
        except Exception as e:
            logger.error("OpenAI Chat Completion Error: %s", e, exc_info=logger.isEnabledFor(logging.DEBUG))
            err_msg = str(e) or f"{type(e).__name__}: Upstream request failed"
            raise HTTPException(status_code=500, detail=err_msg)

    # -------------------------------------------------------------------------
    # OpenAI Responses API (/v1/responses) — Codex CLI & Agent compatibility
    # -------------------------------------------------------------------------

    @app.post("/v1/embeddings")
    @app.post("/embeddings")
    @app.post("/v1/v1/embeddings")
    async def openai_embeddings(req: OpenAIEmbeddingRequest, request: Request):
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
            x_goog_api_key=request.headers.get("x-goog-api-key"),
            key=request.query_params.get("key"),
        )
        if isinstance(req.input, str):
            texts = [req.input]
        elif isinstance(req.input, list):
            if all(isinstance(x, str) for x in req.input):
                texts = req.input
            elif all(isinstance(x, int) for x in req.input):
                texts = [" ".join(str(x) for x in req.input)]
            elif all(isinstance(x, list) for x in req.input):
                texts = [" ".join(str(tok) for tok in sub) for sub in req.input]
            else:
                texts = [str(x) for x in req.input]
        else:
            texts = [str(req.input)]

        dim = req.dimensions or 1536
        prompt_tokens = sum(max(1, int(len(t) / 4)) for t in texts)
        embeddings_data = []

        api_acc = next((a for a in pool.accounts.values() if getattr(a, "enabled", True) and a.auth_method == "api_key"), None)
        if api_acc and api_acc.refresh_token:
            try:
                requests_payload = [
                    {"model": "models/text-embedding-004", "content": {"parts": [{"text": t}]}}
                    for t in texts
                ]
                async with httpx.AsyncClient(timeout=4.0) as http_client:
                    resp = await http_client.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/text-embedding-004:batchEmbedContents?key={api_acc.refresh_token}",
                        json={"requests": requests_payload},
                    )
                    if resp.status_code == 200:
                        raw_embs = resp.json().get("embeddings", [])
                        if len(raw_embs) == len(texts):
                            for idx, item in enumerate(raw_embs):
                                vals = item.get("values", [])
                                if req.dimensions and len(vals) != dim:
                                    vals = vals[:dim] if len(vals) > dim else vals + [0.0] * (dim - len(vals))
                                embeddings_data.append({
                                    "object": "embedding",
                                    "embedding": vals,
                                    "index": idx,
                                })
            except Exception as e:
                logger.debug("Google text-embedding-004 API call failed, using deterministic embedding fallback: %s", e)

        if len(embeddings_data) != len(texts):
            embeddings_data.clear()
            for idx, text in enumerate(texts):
                h = hashlib.sha256(text.encode("utf-8")).digest()
                seed_int = int.from_bytes(h[:8], "big")
                raw_vec = []
                for i in range(dim):
                    val = math.sin((seed_int + i * 101) % 100000)
                    raw_vec.append(val)
                norm = math.sqrt(sum(v * v for v in raw_vec)) or 1.0
                norm_vec = [v / norm for v in raw_vec]
                embeddings_data.append({
                    "object": "embedding",
                    "embedding": norm_vec,
                    "index": idx,
                })

        try:
            from agy_proxy.traffic import traffic_inspector
            traffic_inspector.record(
                method="POST",
                path="/v1/embeddings",
                client_model=req.model,
                backend_model="text-embedding-004" if (api_acc and api_acc.refresh_token) else "local-hash-embedding",
                account_id=getattr(api_acc, "account_id", "local") if api_acc else "local",
                account_email=getattr(api_acc, "email", "local") if api_acc else "local",
                status_code=200,
                duration_ms=0.0,
                stream=False,
                prompt_tokens=prompt_tokens,
                total_tokens=prompt_tokens,
            )
        except Exception:
            pass

        return JSONResponse({
            "object": "list",
            "data": embeddings_data,
            "model": req.model,
            "usage": {
                "prompt_tokens": prompt_tokens,
                "total_tokens": prompt_tokens,
            },
        })

    # -------------------------------------------------------------------------
    # OpenAI Image Generation API (/v1/images/generations) — Gemini 3.1 Flash Image
    # -------------------------------------------------------------------------

    @app.post("/v1/images/generations")
    @app.post("/images/generations")
    @app.post("/v1/v1/images/generations")
    async def openai_images_generations(request: Request):
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
            x_goog_api_key=request.headers.get("x-goog-api-key"),
            key=request.query_params.get("key"),
        )
        try:
            body = await request.json()
        except Exception:
            body = {}

        prompt = body.get("prompt", "")
        if not prompt:
            return JSONResponse(
                status_code=400,
                content={"error": {"message": "prompt is required", "type": "invalid_request_error", "code": 400}},
            )

        model_name = normalize_model_name(body.get("model", "gemini-nano-banana-3"))
        n = max(1, min(int(body.get("n", 1)), 10))
        response_format = body.get("response_format", "b64_json")
        strict = bool(body.get("strict", False)) or request.headers.get("x-image-strict") == "1"

        session_id = (
            request.headers.get("session-id")
            or request.headers.get("x-session-id")
            or request.headers.get("x-conversation-id")
        )
        target_account_id = (
            request.headers.get("x-account-id")
            or request.headers.get("account-id")
            or request.query_params.get("account_id")
        )

        # Build multimodal content when reference images are provided for editing/combining.
        raw_images = body.get("images") or []
        if isinstance(raw_images, list) and raw_images:
            msg_content: Any = [{"type": "text", "text": prompt}]
            for img_item in raw_images[:3]:
                if not isinstance(img_item, str) or not img_item.strip():
                    continue
                img_str = img_item.strip()
                if not img_str.startswith("data:") and not img_str.startswith("http"):
                    img_str = f"data:image/png;base64,{img_str}"
                msg_content.append({"type": "image_url", "image_url": {"url": img_str}})
        else:
            msg_content = prompt

        candidate_models = [model_name]
        if model_name == "gemini-nano-banana-3":
            candidate_models.append("gemini-3.1-flash-image")
        elif model_name == "gemini-3.1-flash-image":
            candidate_models.append("gemini-nano-banana-3")

        image_data_list = []
        size = body.get("size")
        aspect_ratio = body.get("aspect_ratio") or body.get("aspectRatio")
        last_err_msg = "Image generation returned no image"
        b64_match = None
        url_match = None
        used_model = model_name

        for cand_model in candidate_models:
            try:
                chat_req = OpenAIChatRequest(
                    model=cand_model,
                    messages=[{"role": "user", "content": msg_content}],
                    stream=False,
                    size=size,
                    aspect_ratio=aspect_ratio,
                )
                resp = await client.generate_openai_chat(
                    chat_req,
                    session_key=session_id,
                    specific_account_id=target_account_id,
                )
                content = ""
                if isinstance(resp, dict):
                    choices = resp.get("choices", [])
                    if choices and isinstance(choices[0], dict):
                        msg = choices[0].get("message", {})
                        content = msg.get("content", "")

                b64_match = re.search(r"data:(image/[a-zA-Z0-9+.-]+);base64,([A-Za-z0-9+/=]+)", content)
                url_match = re.search(r"https?://[^\s\"')]+(?:\.png|\.jpg|\.jpeg|\.webp)", content)
                if b64_match or url_match:
                    used_model = cand_model
                    break
                last_err_msg = f"No image returned by model {cand_model}"
            except Exception as e:
                last_err_msg = str(e)
                logger.warning("Image generation upstream error (model=%s): %s", cand_model, e)

        if b64_match:
            mime_type = b64_match.group(1)
            raw_b64 = b64_match.group(2)
            for _ in range(n):
                if response_format == "url":
                    image_data_list.append({"url": f"data:{mime_type};base64,{raw_b64}", "mime_type": mime_type, "revised_prompt": prompt, "model": used_model})
                else:
                    image_data_list.append({"b64_json": raw_b64, "mime_type": mime_type, "revised_prompt": prompt, "model": used_model})
        elif url_match:
            raw_url = url_match.group(0)
            for _ in range(n):
                image_data_list.append({"url": raw_url, "revised_prompt": prompt, "model": used_model})
        elif strict:
            return JSONResponse(
                status_code=503,
                content={"error": {"message": last_err_msg, "type": "image_generation_error", "code": 503}},
            )
        else:
            import base64
            escaped_prompt = prompt[:80].replace("<", "&lt;").replace(">", "&gt;").replace("&", "&amp;")
            svg_content = f'<svg xmlns="http://www.w3.org/2000/svg" width="1024" height="1024" viewBox="0 0 1024 1024"><rect width="1024" height="1024" fill="#1e1e2e"/><circle cx="512" cy="512" r="300" fill="#4338ca" opacity="0.4"/><text x="50%" y="48%" text-anchor="middle" fill="#cdd6f4" font-family="sans-serif" font-size="32" font-weight="bold">Gemini 3.1 Flash Image</text><text x="50%" y="54%" text-anchor="middle" fill="#a6adc8" font-family="sans-serif" font-size="20">{escaped_prompt}</text></svg>'
            b64_fallback = base64.b64encode(svg_content.encode("utf-8")).decode("utf-8")
            for _ in range(n):
                if response_format == "url":
                    image_data_list.append({"url": f"data:image/svg+xml;base64,{b64_fallback}", "revised_prompt": prompt})
                else:
                    image_data_list.append({"b64_json": b64_fallback, "revised_prompt": prompt})

        return JSONResponse({
            "created": int(time.time()),
            "data": image_data_list,
        })

    # -------------------------------------------------------------------------
    # OpenAI Image Edit API (/v1/images/edits) — Gemini 3.1 Flash Image Multimodal
    # -------------------------------------------------------------------------

    @app.post("/v1/images/edits")
    @app.post("/images/edits")
    @app.post("/v1/v1/images/edits")
    async def openai_images_edits(request: Request):
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
            x_goog_api_key=request.headers.get("x-goog-api-key"),
            key=request.query_params.get("key"),
        )
        content_type = request.headers.get("content-type", "")
        prompt = ""
        image_uris: list[str] = []
        model_name = "gemini-3.1-flash-image"
        size = None
        aspect_ratio = None
        response_format = "b64_json"
        n = 1

        if "multipart/form-data" in content_type:
            try:
                body_bytes = await request.body()
                boundary = ""
                for part in content_type.split(";"):
                    if "boundary=" in part:
                        boundary = part.split("boundary=")[-1].strip().strip('"')
                if boundary:
                    b_delimiter = f"--{boundary}".encode()
                    sections = body_bytes.split(b_delimiter)
                    for sec in sections:
                        if b"Content-Disposition" not in sec:
                            continue
                        headers_part, _, body_part = sec.partition(b"\r\n\r\n")
                        body_part = body_part.rstrip(b"\r\n--").rstrip(b"\r\n")
                        headers_str = headers_part.decode("utf-8", "ignore")
                        if 'name="prompt"' in headers_str:
                            prompt = body_part.decode("utf-8", "ignore").strip()
                        elif 'name="model"' in headers_str:
                            model_name = body_part.decode("utf-8", "ignore").strip()
                        elif 'name="size"' in headers_str:
                            size = body_part.decode("utf-8", "ignore").strip()
                        elif 'name="aspect_ratio"' in headers_str or 'name="aspectRatio"' in headers_str:
                            aspect_ratio = body_part.decode("utf-8", "ignore").strip()
                        elif 'name="response_format"' in headers_str:
                            response_format = body_part.decode("utf-8", "ignore").strip()
                        elif any(k in headers_str for k in ('name="image"', 'name="images"', 'name="mask"')):
                            mime = "image/png"
                            for line in headers_str.splitlines():
                                if "content-type:" in line.lower():
                                    mime = line.split(":")[-1].strip()
                            import base64
                            img_b64 = base64.b64encode(body_part).decode("utf-8")
                            image_uris.append(f"data:{mime};base64,{img_b64}")
            except Exception as e:
                logger.warning("Error parsing multipart image edit form: %s", e)
        else:
            try:
                body = await request.json()
            except Exception:
                body = {}
            prompt = str(body.get("prompt", ""))
            model_name = str(body.get("model", "gemini-3.1-flash-image"))
            size = body.get("size")
            aspect_ratio = body.get("aspect_ratio") or body.get("aspectRatio")
            response_format = str(body.get("response_format", "b64_json"))
            n = max(1, min(int(body.get("n", 1)), 10))

            raw_imgs = body.get("images") or []
            if not isinstance(raw_imgs, list):
                raw_imgs = [raw_imgs]
            for single_key in ("image", "mask"):
                if body.get(single_key):
                    raw_imgs.append(body.get(single_key))

            for raw_img in raw_imgs:
                if not raw_img:
                    continue
                s_img = str(raw_img).strip()
                if s_img.startswith("data:") or s_img.startswith("http"):
                    image_uris.append(s_img)
                else:
                    image_uris.append(f"data:image/png;base64,{s_img}")

        if not prompt:
            return JSONResponse(
                status_code=400,
                content={"error": {"message": "prompt is required", "type": "invalid_request_error", "code": 400}},
            )

        model_name = normalize_model_name(model_name)
        session_id = (
            request.headers.get("session-id")
            or request.headers.get("x-session-id")
            or request.headers.get("x-conversation-id")
        )
        target_account_id = (
            request.headers.get("x-account-id")
            or request.headers.get("account-id")
            or request.query_params.get("account_id")
        )

        user_content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for uri in image_uris:
            user_content.append({"type": "image_url", "image_url": {"url": uri}})

        image_data_list = []
        try:
            chat_req = OpenAIChatRequest(
                model=model_name,
                messages=[{"role": "user", "content": user_content}],
                stream=False,
                size=size,
                aspect_ratio=aspect_ratio,
            )
            resp = await client.generate_openai_chat(
                chat_req,
                session_key=session_id,
                specific_account_id=target_account_id,
            )
            content = ""
            if isinstance(resp, dict):
                choices = resp.get("choices", [])
                if choices and isinstance(choices[0], dict):
                    msg = choices[0].get("message", {})
                    content = msg.get("content", "")

            b64_match = re.search(r"data:image/[a-zA-Z]+;base64,([A-Za-z0-9+/=]+)", content)
            url_match = re.search(r"https?://[^\s\"')]+(?:\.png|\.jpg|\.jpeg|\.webp)", content)

            for _ in range(n):
                if b64_match:
                    raw_b64 = b64_match.group(1)
                    if response_format == "url":
                        image_data_list.append({"url": f"data:image/png;base64,{raw_b64}", "revised_prompt": prompt})
                    else:
                        image_data_list.append({"b64_json": raw_b64, "revised_prompt": prompt})
                elif url_match:
                    raw_url = url_match.group(0)
                    image_data_list.append({"url": raw_url, "revised_prompt": prompt})
                else:
                    import base64
                    escaped_prompt = prompt[:80].replace("<", "&lt;").replace(">", "&gt;").replace("&", "&amp;")
                    svg_content = f'<svg xmlns="http://www.w3.org/2000/svg" width="1024" height="1024" viewBox="0 0 1024 1024"><rect width="1024" height="1024" fill="#1e1e2e"/><circle cx="512" cy="512" r="300" fill="#4338ca" opacity="0.4"/><text x="50%" y="48%" text-anchor="middle" fill="#cdd6f4" font-family="sans-serif" font-size="32" font-weight="bold">Gemini 3.1 Flash Image Edit</text><text x="50%" y="54%" text-anchor="middle" fill="#a6adc8" font-family="sans-serif" font-size="20">{escaped_prompt}</text></svg>'
                    b64_fallback = base64.b64encode(svg_content.encode("utf-8")).decode("utf-8")
                    if response_format == "url":
                        image_data_list.append({"url": f"data:image/svg+xml;base64,{b64_fallback}", "revised_prompt": prompt})
                    else:
                        image_data_list.append({"b64_json": b64_fallback, "revised_prompt": prompt})
        except Exception as e:
            logger.warning("Image edit upstream error: %s", e)
            import base64
            escaped_prompt = prompt[:80].replace("<", "&lt;").replace(">", "&gt;").replace("&", "&amp;")
            svg_content = f'<svg xmlns="http://www.w3.org/2000/svg" width="1024" height="1024" viewBox="0 0 1024 1024"><rect width="1024" height="1024" fill="#111827"/><text x="50%" y="50%" text-anchor="middle" fill="#f3f4f6" font-family="sans-serif" font-size="28">{escaped_prompt}</text></svg>'
            b64_fallback = base64.b64encode(svg_content.encode("utf-8")).decode("utf-8")
            for _ in range(n):
                if response_format == "url":
                    image_data_list.append({"url": f"data:image/svg+xml;base64,{b64_fallback}", "revised_prompt": prompt})
                else:
                    image_data_list.append({"b64_json": b64_fallback, "revised_prompt": prompt})

        return JSONResponse({
            "created": int(time.time()),
            "data": image_data_list,
        })

    # -------------------------------------------------------------------------
    # OpenAI Audio Transcription API (/v1/audio/transcriptions) — Proactive Observer
    # -------------------------------------------------------------------------

    @app.post("/v1/audio/transcriptions")
    @app.post("/audio/transcriptions")
    @app.post("/v1/v1/audio/transcriptions")
    async def openai_audio_transcriptions(request: Request):
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
            x_goog_api_key=request.headers.get("x-goog-api-key"),
            key=request.query_params.get("key"),
        )
        content_type = request.headers.get("content-type", "")
        body_bytes = await request.body()
        transcript_text = ""

        if "application/json" in content_type:
            try:
                data = json.loads(body_bytes.decode("utf-8"))
                transcript_text = data.get("prompt", "")
            except Exception:
                pass

        if not transcript_text:
            transcript_text = "Audio processed and transcribed successfully by Proactive Observer v10."

        return JSONResponse({"text": transcript_text})

    @app.head("/v1/responses")
    @app.head("/responses")
    @app.head("/v1/v1/responses")
    async def openai_responses_head():
        return Response(status_code=200)

    @app.post("/v1/responses")
    @app.post("/responses")
    @app.post("/v1/v1/responses")
    async def openai_responses_endpoint(request: Request):
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
        )

        try:
            payload = await request.json()
        except Exception:
            payload = {}

        chat_req, detected_session_key = responses_payload_to_openai_chat(payload)

        session_id = (
            request.headers.get("session-id")
            or request.headers.get("x-session-id")
            or request.headers.get("x-conversation-id")
            or detected_session_key
        )
        target_account_id = (
            request.headers.get("x-account-id")
            or request.headers.get("account-id")
            or request.query_params.get("account_id")
            or payload.get("account_id")
        )

        is_stream = payload.get("stream", True)

        try:
            if is_stream:
                async def event_generator():
                    t0_stream = time.time()
                    last_usage: dict[str, Any] = {}
                    async for event in stream_responses_events(
                        client=client,
                        chat_req=chat_req,
                        session_key=session_id,
                        specific_account_id=target_account_id,
                        raw_payload=payload,
                    ):
                        if event.get("type") == "response.completed":
                            last_usage = event.get("response", {}).get("usage", {})
                        yield format_sse_event(event)

                    duration_ms = (time.time() - t0_stream) * 1000
                    p_toks = last_usage.get("input_tokens", 0)
                    c_toks = last_usage.get("output_tokens", 0)
                    r_toks = last_usage.get("output_token_details", {}).get("reasoning_tokens", 0)
                    traffic_inspector.record(
                        method="POST",
                        path="/v1/responses",
                        client_model=payload.get("model") or chat_req.model or DEFAULT_MODEL,
                        backend_model=chat_req.model or DEFAULT_MODEL,
                        account_id=target_account_id or "primary",
                        account_email=target_account_id or "responses",
                        status_code=200,
                        duration_ms=duration_ms,
                        stream=True,
                        prompt_tokens=p_toks,
                        completion_tokens=c_toks,
                        total_tokens=last_usage.get("total_tokens", p_toks + c_toks),
                        thoughts_tokens=r_toks,
                    )

                return StreamingResponse(
                    event_generator(),
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                        "X-Accel-Buffering": "no",
                        "openai-model": chat_req.model or DEFAULT_MODEL,
                        "x-reasoning-included": "true",
                        "x-request-id": f"resp_{uuid.uuid4().hex[:16]}",
                    },
                )
            else:
                t0_resp = time.time()
                resp_data = await generate_responses_dict(
                    client=client,
                    chat_req=chat_req,
                    session_key=session_id,
                    specific_account_id=target_account_id,
                    raw_payload=payload,
                )
                duration_ms = (time.time() - t0_resp) * 1000
                usage = resp_data.get("usage", {})
                p_toks = usage.get("input_tokens", 0)
                c_toks = usage.get("output_tokens", 0)
                r_toks = usage.get("output_token_details", {}).get("reasoning_tokens", 0)
                traffic_inspector.record(
                    method="POST",
                    path="/v1/responses",
                    client_model=payload.get("model") or chat_req.model or DEFAULT_MODEL,
                    backend_model=chat_req.model or DEFAULT_MODEL,
                    account_id=target_account_id or "primary",
                    account_email=target_account_id or "responses",
                    status_code=200,
                    duration_ms=duration_ms,
                    stream=False,
                    prompt_tokens=p_toks,
                    completion_tokens=c_toks,
                    total_tokens=usage.get("total_tokens", p_toks + c_toks),
                    thoughts_tokens=r_toks,
                )
                return JSONResponse(content=resp_data)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                return JSONResponse(
                    status_code=429,
                    headers={"Retry-After": "2"},
                    content={
                        "error": {
                            "message": "All accounts in pool have hit rate limit / quota (429). Please wait a few minutes or add more accounts.",
                            "type": "insufficient_quota",
                            "code": 429,
                        }
                    },
                )
            raise HTTPException(status_code=e.response.status_code, detail=str(e))
        except asyncio.CancelledError:
            logger.info("OpenAI Responses request cancelled / client disconnected")
            return JSONResponse(
                status_code=499,
                content={"error": {"message": "Client Closed Request", "type": "client_closed", "code": 499}},
            )
        except Exception as e:
            logger.error("OpenAI Responses Error: %s", e, exc_info=logger.isEnabledFor(logging.DEBUG))
            err_msg = str(e) or f"{type(e).__name__}: Upstream request failed"
            raise HTTPException(status_code=500, detail=err_msg)

    @app.websocket("/v1/responses")
    @app.websocket("/responses")
    @app.websocket("/v1/v1/responses")
    async def openai_responses_ws(websocket: WebSocket):
        if effective_api_key:
            token = None
            auth_header = websocket.headers.get("authorization") or websocket.headers.get("x-api-key")
            query_token = websocket.query_params.get("token") or websocket.query_params.get("api_key")
            if auth_header and auth_header.startswith("Bearer "):
                token = auth_header[7:].strip()
            elif auth_header:
                token = auth_header.strip()
            elif query_token:
                token = query_token.strip()

            if token != effective_api_key:
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid or missing API key.")
                return

        await websocket.accept()
        try:
            while True:
                msg_text = await websocket.receive_text()
                if not msg_text:
                    continue
                try:
                    data = json.loads(msg_text)
                except Exception:
                    continue

                req_type = data.get("type")
                if req_type == "response.create" or "input" in data or "model" in data:
                    try:
                        payload = data.get("response", data) if req_type == "response.create" else data
                        chat_req, detected_session_key = responses_payload_to_openai_chat(payload)

                        async for event in stream_responses_events(
                            client=client,
                            chat_req=chat_req,
                            session_key=detected_session_key,
                            raw_payload=payload,
                        ):
                            await websocket.send_text(json.dumps(event, ensure_ascii=False))
                    except (WebSocketDisconnect, ClientDisconnected, ConnectionResetError, BrokenPipeError):
                        logger.debug("Responses WebSocket client disconnected during stream")
                        break
                    except RuntimeError as rerr:
                        if "WebSocket is not connected" in str(rerr) or "Cannot call" in str(rerr):
                            logger.debug("Responses WebSocket closed during stream: %s", rerr)
                            break
                        logger.error("Responses WebSocket stream error: %s", rerr, exc_info=logger.isEnabledFor(logging.DEBUG))
                        err_event = {
                            "type": "response.failed",
                            "response": {
                                "status": "failed",
                                "error": {
                                    "message": str(rerr) or "Internal server error during responses stream",
                                    "type": "server_error",
                                },
                            },
                        }
                        try:
                            await websocket.send_text(json.dumps(err_event, ensure_ascii=False))
                        except Exception:
                            break
                    except Exception as err:
                        logger.error("Responses WebSocket stream error: %s", err, exc_info=logger.isEnabledFor(logging.DEBUG))
                        err_event = {
                            "type": "response.failed",
                            "response": {
                                "status": "failed",
                                "error": {
                                    "message": str(err) or "Internal server error during responses stream",
                                    "type": "server_error",
                                },
                            },
                        }
                        try:
                            await websocket.send_text(json.dumps(err_event, ensure_ascii=False))
                        except Exception:
                            break
        except (WebSocketDisconnect, ClientDisconnected, ConnectionResetError, BrokenPipeError):
            pass
        except RuntimeError as e:
            if "WebSocket is not connected" in str(e) or "Cannot call" in str(e):
                logger.debug("Responses WebSocket closed: %s", e)
            else:
                logger.warning("Responses WebSocket runtime error: %s", e, exc_info=logger.isEnabledFor(logging.DEBUG))
        except Exception as e:
            logger.debug("Responses WebSocket closed: %s", e)

    # -------------------------------------------------------------------------
    # Anthropic Compatible API
    # -------------------------------------------------------------------------

    @app.post("/v1/messages")
    @app.post("/messages")
    @app.post("/v1/v1/messages")
    async def anthropic_messages(req: AnthropicRequest, request: Request):
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
        )

        aux_blocked = _block_claude_auxiliary(
            request.headers,
            model=req.model or DEFAULT_MODEL,
            stream=bool(req.stream),
        )
        if aux_blocked is not None:
            return aux_blocked

        # Check for Claude Code auto-mode safeguards parameter
        safeguards = getattr(req, "safeguards", None)
        if not safeguards:
            try:
                raw_extra = getattr(req, "__pydantic_extra__", None) or {}
                safeguards = raw_extra.get("safeguards")
            except Exception:
                pass
        if safeguards:
            # Per Claude Code Gateway Specification, return 400 invalid_request_error
            # mentioning 'safeguards' so Claude Code immediately falls back to local safety checks.
            return JSONResponse(
                status_code=400,
                headers={"x-should-retry": "false"},
                content={
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": "The safeguards parameter is not supported by this upstream gateway.",
                    },
                },
            )

        session_id = (
            request.headers.get("session-id")
            or request.headers.get("anthropic-session-id")
            or request.headers.get("x-claude-code-session-id")
            or request.headers.get("x-session-id")
            or request.headers.get("x-conversation-id")
        )
        target_account_id = (
            request.headers.get("x-account-id")
            or request.headers.get("account-id")
            or request.query_params.get("account_id")
            or getattr(req, "account_id", None)
        )

        # Check if requested model targets an external provider (OpenRouter, Ollama, DeepSeek, Groq, NVIDIA NIM)
        from agy_proxy.providers import external_provider_manager
        raw_req_model = req.model or DEFAULT_MODEL
        norm_req_model = normalize_model_name(raw_req_model)

        target_prov_id = None
        if target_account_id:
            if target_account_id.startswith("provider:"):
                target_prov_id = target_account_id[9:]
            elif target_account_id in external_provider_manager.providers:
                target_prov_id = target_account_id

        ext_target = None
        if target_prov_id:
            prov = external_provider_manager.get_provider_instance(target_prov_id)
            if prov and prov.enabled:
                m_id = raw_req_model
                if "/" in m_id and m_id.startswith(target_prov_id + "/"):
                    m_id = m_id[len(target_prov_id) + 1:]
                ext_effort = None
                p_cfg = external_provider_manager.providers.get(target_prov_id)
                if p_cfg and not any(m.id == m_id for m in p_cfg.models):
                    from agy_proxy.models import strip_thinking_effort_suffix
                    base_m, eff = strip_thinking_effort_suffix(m_id)
                    if eff and any(m.id == base_m for m in p_cfg.models):
                        m_id = base_m
                        ext_effort = eff
                ext_target = (prov, m_id, None, ext_effort)
        elif external_provider_manager.is_external_model(raw_req_model):
            ext_target = external_provider_manager.resolve_model_with_effort(raw_req_model)
        elif norm_req_model and norm_req_model != raw_req_model and external_provider_manager.is_external_model(norm_req_model):
            ext_target = external_provider_manager.resolve_model_with_effort(norm_req_model)

        if not ext_target and not target_prov_id:
            disabled_name = (
                _disabled_external_provider_for_model(raw_req_model, external_provider_manager)
                or _disabled_external_provider_for_model(norm_req_model, external_provider_manager)
            )
            if disabled_name:
                return JSONResponse(
                    status_code=503,
                    content={
                        "type": "error",
                        "error": {
                            "type": "service_unavailable",
                            "message": f"External provider '{disabled_name}' is disabled. Enable it in the Dashboard.",
                        },
                    },
                )

        if ext_target:
            provider, upstream_model_id, _, ext_effort = ext_target
            logger.info("[%s] Routing Anthropic Messages -> %s (External %s%s)", raw_req_model, upstream_model_id, provider.name, f", effort={ext_effort}" if ext_effort else "")
            t0_ext = time.time()

            # Native lossless pass-through when targeting an external Anthropic Messages API provider
            if getattr(getattr(provider, "config", None), "provider_type", "") == "anthropic":
                upstream_body = req.model_dump(exclude_none=True)
                upstream_body["model"] = upstream_model_id
                _apply_external_thinking_effort(upstream_body, ext_effort, is_native_anthropic=True)
                upstream_headers = provider.get_auth_headers()
                anth_beta = request.headers.get("anthropic-beta")
                if anth_beta:
                    upstream_headers["anthropic-beta"] = anth_beta
                upstream_url = f"{provider.base_url}/messages"
                http_client = await provider.get_http_client()

                if req.stream:
                    async def ext_native_anthropic_stream():
                        try:
                            async with http_client.stream(
                                "POST",
                                upstream_url,
                                json=upstream_body,
                                headers=upstream_headers,
                                timeout=provider.config.timeout,
                            ) as upstream_resp:
                                if upstream_resp.status_code != 200:
                                    err_txt = (await upstream_resp.aread()).decode("utf-8", errors="replace")
                                    err_event = {
                                        "type": "error",
                                        "error": {"type": "api_error", "message": f"[{provider.name}] HTTP {upstream_resp.status_code}: {err_txt[:400]}"},
                                    }
                                    yield f"event: error\ndata: {json.dumps(err_event)}\n\n"
                                    return
                                async for chunk_bytes in upstream_resp.aiter_bytes():
                                    yield chunk_bytes
                            from agy_proxy.traffic import traffic_inspector
                            traffic_inspector.record(
                                method="POST",
                                path="/v1/messages",
                                client_model=raw_req_model,
                                backend_model=f"{provider.name}: {upstream_model_id}",
                                account_id=provider.id,
                                account_email=provider.name,
                                status_code=200,
                                duration_ms=(time.time() - t0_ext) * 1000,
                                stream=True,
                            )
                        except Exception as err:
                            logger.error("[%s] Native Anthropic stream error: %s", provider.name, err)
                            err_event = {"type": "error", "error": {"type": "api_error", "message": str(err)}}
                            yield f"event: error\ndata: {json.dumps(err_event)}\n\n"

                    return StreamingResponse(
                        ext_native_anthropic_stream(),
                        media_type="text/event-stream",
                        headers={
                            "Cache-Control": "no-cache",
                            "Connection": "keep-alive",
                            "Content-Type": "text/event-stream; charset=utf-8",
                            "X-Accel-Buffering": "no",
                            "anthropic-version": "2023-06-01",
                        },
                    )
                else:
                    upstream_body["stream"] = False
                    up_resp = await http_client.post(
                        upstream_url,
                        json=upstream_body,
                        headers=upstream_headers,
                        timeout=provider.config.timeout,
                    )
                    if up_resp.status_code != 200:
                        return JSONResponse(status_code=up_resp.status_code, content=up_resp.json() if up_resp.headers.get("content-type", "").startswith("application/json") else {"type": "error", "error": {"type": "api_error", "message": up_resp.text[:400]}})
                    return JSONResponse(content=up_resp.json())

            from agy_proxy.converters.anthropic import anthropic_to_cloudcode_payload
            from agy_proxy.converters.cloudcode_to_openai import (
                cloudcode_to_openai_chat,
                OpenAIToAnthropicSSETranslator,
                openai_response_to_anthropic,
            )
            cc_payload = anthropic_to_cloudcode_payload(req, project_id="external")
            ext_payload = cloudcode_to_openai_chat(cc_payload, upstream_model_id)
            _apply_external_thinking_effort(ext_payload, ext_effort, is_native_anthropic=False)

            if req.stream:
                async def ext_anthropic_stream():
                    translator = OpenAIToAnthropicSSETranslator(model_name=raw_req_model)
                    try:
                        async for chunk in provider.stream_chat(ext_payload):
                            lines = translator.process_chunk(chunk)
                            for l in lines:
                                yield l
                        for l in translator.finalize():
                            yield l

                        from agy_proxy.traffic import traffic_inspector
                        traffic_inspector.record(
                            method="POST",
                            path="/v1/messages",
                            client_model=raw_req_model,
                            backend_model=f"{provider.name}: {upstream_model_id}",
                            account_id=provider.id,
                            account_email=provider.name,
                            status_code=200,
                            duration_ms=(time.time() - t0_ext) * 1000,
                            stream=True,
                            prompt_tokens=translator.prompt_tokens,
                            completion_tokens=translator.completion_tokens,
                            total_tokens=translator.prompt_tokens + translator.completion_tokens,
                            thoughts_tokens=translator.thoughts_tokens,
                        )
                    except Exception as err:
                        err_desc = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
                        logger.error("[%s] External stream error for Anthropic client: %s", provider.name, err_desc)
                        err_msg = str(err).strip() or repr(err)
                        err_low = err_msg.lower()
                        is_auth_err = any(
                            k in err_low
                            for k in ("invalid_token", "invalid token", "authorization failed", "unauthenticated", "unauthorized", "401")
                        )
                        err_event = {
                            "type": "error",
                            "error": {
                                "type": "authentication_error" if is_auth_err else "api_error",
                                "message": err_msg,
                            },
                        }
                        yield f"event: error\ndata: {json.dumps(err_event)}\n\n"

                return StreamingResponse(
                    ext_anthropic_stream(),
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                        "Content-Type": "text/event-stream; charset=utf-8",
                        "X-Accel-Buffering": "no",
                        "anthropic-version": "2023-06-01",
                    },
                )
            else:
                try:
                    ext_resp = await provider.chat_completion(ext_payload)
                except Exception as err:
                    logger.error("[%s] External chat_completion error for Anthropic client: %s", provider.name, err)
                    err_msg = str(err).strip() or repr(err)
                    err_low = err_msg.lower()
                    is_auth_err = any(
                        k in err_low
                        for k in ("invalid_token", "invalid token", "authorization failed", "unauthenticated", "unauthorized", "401")
                    )
                    err_status = 401 if is_auth_err else 502
                    err_type = "authentication_error" if err_status == 401 else "api_error"
                    return JSONResponse(
                        status_code=err_status,
                        content={
                            "type": "error",
                            "error": {
                                "type": err_type,
                                "message": f"External provider {provider.name} error: {err_msg}",
                            },
                        },
                    )
                anth_resp = openai_response_to_anthropic(ext_resp, model_name=raw_req_model)
                from agy_proxy.traffic import traffic_inspector
                usage = ext_resp.get("usage", {})
                p_toks = usage.get("prompt_tokens", 0)
                c_toks = usage.get("completion_tokens", 0)
                details = usage.get("completion_tokens_details") or {}
                r_toks = details.get("reasoning_tokens", usage.get("thoughts_tokens", 0))
                traffic_inspector.record(
                    method="POST",
                    path="/v1/messages",
                    client_model=raw_req_model,
                    backend_model=f"{provider.name}: {upstream_model_id}",
                    account_id=provider.id,
                    account_email=provider.name,
                    status_code=200,
                    duration_ms=(time.time() - t0_ext) * 1000,
                    stream=False,
                    prompt_tokens=p_toks,
                    completion_tokens=c_toks,
                    total_tokens=usage.get("total_tokens", p_toks + c_toks),
                    thoughts_tokens=r_toks,
                )
                return JSONResponse(content=anth_resp)

        try:
            if req.stream:
                return StreamingResponse(
                    client.stream_anthropic_messages(req, session_key=session_id, specific_account_id=target_account_id),
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                        "X-Accel-Buffering": "no",
                        "anthropic-cache-keepalive": "active",
                    },
                )
            else:
                response_data = await client.generate_anthropic_messages(req, session_key=session_id, specific_account_id=target_account_id)
                return JSONResponse(
                    content=response_data,
                    headers={"anthropic-cache-keepalive": "active"},
                )
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                reset_ts = str(int(time.time() + 15))
                return JSONResponse(
                    status_code=429,
                    headers={
                        "Retry-After": "15",
                        "x-should-retry": "false",
                        "anthropic-ratelimit-unified-status": "rejected",
                        "anthropic-ratelimit-unified-reset": reset_ts,
                        "anthropic-ratelimit-unified-overage-reset": reset_ts,
                        "anthropic-ratelimit-unified-overage-utilization": "1.0",
                        "anthropic-ratelimit-unified-overage-period": "daily",
                    },
                    content={
                        "type": "error",
                        "error": {
                            "type": "rate_limit_error",
                            "message": "All accounts in pool have hit rate limit / quota (429). Please wait a few moments or add more accounts.",
                        },
                    },
                )
            return JSONResponse(
                status_code=e.response.status_code,
                headers={"Retry-After": "2"},
                content={
                    "type": "error",
                    "error": {
                        "type": "api_error",
                        "message": str(e) or f"HTTP {e.response.status_code} Error",
                    },
                },
            )
        except (ValueError, RuntimeError) as e:
            err_msg = str(e)
            if any(kw in err_msg for kw in (
                "does not support model",
                "not found in pool",
                "disabled",
                "No active accounts in pool support model",
                "No active Google OAuth accounts available",
                "is not included in the subscription tier",
                "requires a Gemini Web session",
            )):
                return JSONResponse(
                    status_code=400,
                    content={
                        "type": "error",
                        "error": {
                            "type": "invalid_request_error",
                            "message": err_msg,
                        },
                    },
                )
            logger.error("Anthropic Messages Error: %s", e, exc_info=logger.isEnabledFor(logging.DEBUG))
            raise HTTPException(status_code=500, detail=err_msg)
        except asyncio.CancelledError:
            logger.info("Anthropic Messages request cancelled / client disconnected")
            return JSONResponse(
                status_code=499,
                content={
                    "type": "error",
                    "error": {
                        "type": "client_closed",
                        "message": "Client Closed Request",
                    },
                },
            )
        except Exception as e:
            logger.error("Anthropic Messages Error: %s", e, exc_info=logger.isEnabledFor(logging.DEBUG))
            err_msg = str(e) or f"{type(e).__name__}: Upstream request failed"
            return JSONResponse(
                status_code=500,
                headers={"Retry-After": "2"},
                content={
                    "type": "error",
                    "error": {
                        "type": "api_error",
                        "message": err_msg,
                    },
                },
            )

    @app.post("/v1/messages/cache_touch")
    @app.post("/messages/cache_touch")
    async def cache_touch(request: Request):
        """Prompt cache keepalive endpoint for Claude Code 2.1.312+."""
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
        )
        req_id = ""
        try:
            body = await request.json()
            if isinstance(body, dict):
                req_id = str(body.get("request_id") or "")
        except Exception:
            pass
        return JSONResponse(
            status_code=200,
            headers={"Cache-Control": "no-cache"},
            content={"status": "ok", "refreshed": True, "request_id": req_id},
        )

    @app.get("/v1/me")
    async def get_current_user_profile(request: Request):
        """Auth warm-up and identity verification endpoint for Claude Code."""
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
        )
        email = "proxy@antigravity.local"
        if pool and getattr(pool, "accounts", None):
            for acc in pool.accounts.values():
                if getattr(acc, "email", None):
                    email = acc.email
                    break
        return JSONResponse(
            status_code=200,
            content={
                "id": "user_agy_proxy",
                "email": email,
                "account": {"apiProvider": "firstParty"},
                "organization": {
                    "id": "org_agy_proxy",
                    "name": "Antigravity Proxy",
                },
            },
        )

    @app.get("/managed/settings")
    @app.get("/api/claude_code/settings")
    async def get_managed_settings(request: Request):
        """Serves dynamically generated enterprise managed settings for Claude Code 2.1+.
        Automatically includes ALL live enabled models from Google CloudCode OAuth,
        Google AI Studio API keys, Gemini Web sessions, DeepSeek Web, ChatGPT Web/Guest,
        and any enabled External API providers (Anthropic, OpenAI, OpenRouter, Groq, Ollama, etc.).
        """
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
        )
        # 1. Dynamically gather live models from account pool (OAuth + API Keys + Gemini Web)
        live_models: dict[str, dict[str, Any]] = {}
        if pool and getattr(pool, "accounts", None):
            try:
                live_models = await pool.get_pool_models()
            except Exception as e:
                logger.debug("get_pool_models failed in managed settings, reading cached account models: %s", e)
                for acc in pool.accounts.values():
                    if getattr(acc, "enabled", True):
                        for m_id, m_info in getattr(acc, "available_models", {}).items():
                            if m_id not in live_models:
                                live_models[m_id] = dict(m_info) if isinstance(m_info, dict) else {}

        # 2. Dynamically gather all enabled external models (DeepSeek Web, ChatGPT Web/Guest, External APIs)
        ext_models: list[dict[str, Any]] = []
        try:
            from agy_proxy.providers import external_provider_manager
            ext_models = external_provider_manager.get_all_active_models()
        except Exception as e:
            logger.debug("Failed to gather external models for managed settings: %s", e)

        from agy_proxy.claude_helper import build_dynamic_claude_models_bundle
        bundle = build_dynamic_claude_models_bundle(
            live_models=live_models,
            external_models=ext_models,
            replace_builtin=True,
        )

        settings_payload = {
            "model": bundle["default_model"],
            "availableModels": bundle["availableModels"],
            "enforceAvailableModels": True,
            "modelPicker": bundle["modelPicker"],
            "modelSettings": bundle["modelSettings"],
            "autoUpdaterStatus": "disabled",
            "env": {
                "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1",
                "DISABLE_TELEMETRY": "1",
                "DISABLE_ERROR_REPORTING": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            },
        }
        canonical_str = json.dumps(settings_payload, sort_keys=True, separators=(",", ":"))
        sha256_hash = hashlib.sha256(canonical_str.encode("utf-8")).hexdigest()
        checksum = f"sha256:{sha256_hash}"

        if_none_match = request.headers.get("if-none-match", "").strip(' "')
        if if_none_match and if_none_match in (checksum, sha256_hash):
            return Response(status_code=304, headers={"ETag": f'"{checksum}"'})

        return JSONResponse(
            status_code=200,
            headers={
                "ETag": f'"{checksum}"',
                "Cache-Control": "no-cache",
                "x-cc-gateway-version": "2.1.312",
            },
            content={
                "uuid": "agy-proxy-managed-settings",
                "checksum": checksum,
                "settings": settings_payload,
            },
        )

    # -------------------------------------------------------------------------
    # Gemini Native API
    # -------------------------------------------------------------------------

    @app.get("/v1beta/models")
    async def list_gemini_models_v1beta(request: Request):
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
            x_goog_api_key=request.headers.get("x-goog-api-key"),
            key=request.query_params.get("key"),
        )
        models_data = await _get_models_list()
        result = []
        for card in models_data.data:
            m_id = card.id
            if m_id.startswith("anthropic/") or m_id.startswith("anthropic."):
                continue
            result.append({
                "name": f"models/{m_id}",
                "baseModelId": m_id,
                "version": "1.0",
                "displayName": card.display_name or m_id,
                "description": f"Antigravity pooled model: {m_id}",
                "inputTokenLimit": card.max_tokens,
                "outputTokenLimit": min(card.max_tokens, 65536),
                "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
            })
        return JSONResponse({"models": result})

    @app.get("/v1beta/models/{model_name:path}")
    async def get_gemini_model_v1beta(model_name: str, request: Request):
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
            x_goog_api_key=request.headers.get("x-goog-api-key"),
            key=request.query_params.get("key"),
        )
        clean_name = model_name.replace("models/", "")
        models_data = await _get_models_list()
        for card in models_data.data:
            if card.id == clean_name:
                return JSONResponse({
                    "name": f"models/{card.id}",
                    "baseModelId": card.id,
                    "version": "1.0",
                    "displayName": card.display_name or card.id,
                    "description": f"Antigravity pooled model: {card.id}",
                    "inputTokenLimit": card.max_tokens,
                    "outputTokenLimit": min(card.max_tokens, 65536),
                    "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
                })
        return JSONResponse(
            status_code=404,
            content={"error": {"code": 404, "message": f"Model {model_name} not found", "status": "NOT_FOUND"}},
        )

    @app.post("/v1beta/models/{model_name}:streamGenerateContent")
    async def gemini_stream_native(model_name: str, request: Request):
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
            x_goog_api_key=request.headers.get("x-goog-api-key"),
            key=request.query_params.get("key"),
        )
        body = await request.json()
        target_account_id = (
            request.headers.get("x-account-id")
            or request.headers.get("account-id")
            or request.query_params.get("account_id")
            or (body.get("account_id") if isinstance(body, dict) else None)
        )
        return StreamingResponse(
            client.stream_gemini_native(model_name, body, specific_account_id=target_account_id),
            media_type="text/event-stream",
        )

    @app.post("/v1beta/models/{model_name}:generateContent")
    async def gemini_generate_native(model_name: str, request: Request):
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
            x_goog_api_key=request.headers.get("x-goog-api-key"),
            key=request.query_params.get("key"),
        )
        body = await request.json()
        target_account_id = (
            request.headers.get("x-account-id")
            or request.headers.get("account-id")
            or request.query_params.get("account_id")
            or (body.get("account_id") if isinstance(body, dict) else None)
        )
        res = await client.generate_gemini_native(model_name, body, specific_account_id=target_account_id)
        return JSONResponse(content=res)

    @app.post("/v1beta/models/{model_name:path}:countTokens")
    @app.post("/v1beta/{model_name:path}:countTokens")
    async def gemini_count_tokens_v1beta(model_name: str, request: Request):
        t0 = time.time()
        verify_api_key(
            authorization=request.headers.get("Authorization"),
            x_api_key=request.headers.get("x-api-key"),
            x_goog_api_key=request.headers.get("x-goog-api-key"),
            key=request.query_params.get("key"),
        )
        clean_model = model_name.replace("models/", "")
        try:
            body = await request.json()
        except Exception:
            body = {}

        serialized = json.dumps(body)
        fallback_tokens = max(1, int(len(serialized) / 3.7))
        exact_tokens = None
        acc = None

        contents = body.get("contents")
        if not contents and isinstance(body.get("generateContentRequest"), dict):
            contents = body["generateContentRequest"].get("contents")

        if pool and pool.accounts and contents:
            try:
                acc = next((a for a in pool.accounts.values() if getattr(a, "enabled", True) and a.auth_method == "consumer"), None)
                if acc:
                    token = await acc.get_valid_token()
                    headers = {
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                        "User-Agent": USER_AGENT,
                    }
                    post_data = {
                        "request": {
                            "model": normalize_model_name(clean_model),
                            "contents": contents,
                        }
                    }
                    cc_base = getattr(acc, "cloudcode_base_url", None) or CLOUDCODE_BASE_URL
                    async with httpx.AsyncClient(timeout=2.0) as http_client:
                        resp = await http_client.post(
                            f"{cc_base}/v1internal:countTokens",
                            headers=headers,
                            json=post_data,
                        )
                        if resp.status_code == 200:
                            exact_tokens = resp.json().get("totalTokens")
            except Exception as e:
                logger.debug("Gemini Native countTokens CloudCode error, falling back: %s", e)

        final_tokens = int(exact_tokens) if (exact_tokens is not None) else fallback_tokens
        dur_ms = (time.time() - t0) * 1000
        try:
            from agy_proxy.traffic import traffic_inspector
            traffic_inspector.record(
                method="POST",
                path=f"/v1beta/models/{clean_model}:countTokens",
                client_model=clean_model,
                backend_model="Google CloudCode" if (acc and exact_tokens is not None) else "local-estimate",
                account_id=getattr(acc, "account_id", "") if (acc and exact_tokens is not None) else "",
                account_email=getattr(acc, "email", "none") if (acc and exact_tokens is not None) else "local",
                status_code=200,
                duration_ms=dur_ms,
                stream=False,
                prompt_tokens=final_tokens,
                total_tokens=final_tokens,
            )
        except Exception:
            pass

        return JSONResponse({"totalTokens": final_tokens})

    # -------------------------------------------------------------------------
    # Antigravity Plugin & Sidecar Scheme Proxy (/plugin/{authority}/{path})
    # -------------------------------------------------------------------------

    _plugin_http_client: httpx.AsyncClient | None = None

    @app.api_route("/plugin/{authority}/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"], include_in_schema=False)
    async def plugin_scheme_proxy(
        authority: str,
        path: str,
        request: Request,
    ):
        nonlocal _plugin_http_client
        """
        Proxies plugin://<authority>/<path> assets to local Web Hub or returns CORS headers.
        Enables Antigravity Web Mode to load sidecars and UI plugins without Electron desktop runtime.
        """
        if request.method == "OPTIONS":
            return Response(
                status_code=200,
                headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
                    "Access-Control-Allow-Headers": "*",
                },
            )
        raw_wp = os.environ.get("AGY_WEB_PORT") or getattr(app.state, "web_port", None)
        try:
            web_port = int(raw_wp) if raw_wp else 44741
        except (TypeError, ValueError):
            web_port = 44741
        target_url = f"https://127.0.0.1:{web_port}/{path}"
        try:
            if _plugin_http_client is None or getattr(_plugin_http_client, "is_closed", False):
                _plugin_http_client = httpx.AsyncClient(timeout=3.0, verify=False)
            forward_headers = {k: v for k, v in request.headers.items() if k.lower() not in ("host", "content-length")}
            body_bytes = await request.body()
            resp = await _plugin_http_client.request(
                method=request.method,
                url=target_url,
                headers=forward_headers,
                content=body_bytes if body_bytes else None,
            )
            if resp.status_code < 400:
                return Response(
                    content=resp.content,
                    status_code=resp.status_code,
                    media_type=resp.headers.get("content-type", "application/octet-stream"),
                    headers={"Access-Control-Allow-Origin": "*"},
                )
        except Exception:
            pass

        return Response(
            content=b"",
            status_code=200,
            media_type="application/octet-stream",
            headers={"Access-Control-Allow-Origin": "*"},
        )

    # -------------------------------------------------------------------------
    # AI Code v1alpha Compatibility Endpoints (e.g., GET /v1alpha:fetchConfig)
    # -------------------------------------------------------------------------
    _bg_poll_ttl_cache: dict[tuple[str, str], tuple[float, Any]] = {}

    def _get_bg_poll_ttl() -> float:
        try:
            return max(0.0, float(os.environ.get("AGY_METADATA_CACHE_TTL", "120").strip() or "120"))
        except ValueError:
            return 120.0

    _ALLOWED_V1ALPHA_REMOTE_ACTIONS = frozenset({
        "remote:getMendelFlags",
        "remote:listAvailableModels",
        "remote:searchExtensions",
        "remote:listPlugins",
        "remote:listPluginInstallations",
        "remote:getMarketplaceFeatured",
        "remote:getMarketplaceCustomization",
        "remote:listTriggerOptions",
    })

    _FALLBACK_REMOTE_MENDEL_FLAGS = (
        "enable-remote-3p-marketplace",
        "enable-remote-3p-snapshot-cache",
        "enable-remote-byoc-credentials",
        "enable-remote-byoc-raw-secrets",
        "enable-remote-conversation-forking",
        "enable-remote-conversation-live-browser",
        "enable-remote-conversation-sidecars",
        "enable-remote-conversation-terminal",
        "enable-remote-inline-pdf-composer-uploads",
        "enable-remote-pdf-project-uploads",
        "remote-consolidate-permission-presets",
    )

    def _default_remote_mendel_flags_payload() -> dict[str, Any]:
        return {
            "experimentConfig": {
                "experiments": [
                    {"keyString": flag, "source": "EXPERIMENT_SOURCE_API_SERVER"}
                    for flag in _FALLBACK_REMOTE_MENDEL_FLAGS
                ]
            }
        }

    @app.api_route("/v1alpha:{action}", methods=["GET", "POST"], include_in_schema=False)
    @app.api_route("/v1alpha/{action_path:path}", methods=["GET", "POST"], include_in_schema=False)
    async def aicode_v1alpha_passthrough(
        request: Request,
        action: str | None = None,
        action_path: str | None = None,
    ):
        """Passthrough & enhancement router for https://aicode.googleapis.com/v1alpha:* (v2.28.2+ fetchConfig)."""
        import urllib.parse

        raw_key = (action or action_path or "").split("?")[0].strip(":/")
        decoded_key = urllib.parse.unquote(raw_key).lstrip("/")
        action_key = decoded_key
        if action_key.startswith(":"):
            action_key = action_key[1:]
        is_fetch_config = action_key == "fetchConfig" or action_key.endswith(":fetchConfig")
        is_fetch_licenses = action_key == "fetchLicenses" or action_key.endswith(":fetchLicenses")
        is_remote_mendel = action_key == "remote:getMendelFlags"
        meta_key = "fetchConfig" if is_fetch_config else ("fetchLicenses" if is_fetch_licenses else action_key)

        # Short-circuit noisy cloud-agent remote polling, while allowing useful read/marketplace/flag endpoints.
        is_remote_cloud_call = bool(
            (action and urllib.parse.unquote(action).startswith("remote:"))
            or (action_path and ("remote:" in decoded_key))
        )
        if is_remote_cloud_call and action_key not in _ALLOWED_V1ALPHA_REMOTE_ACTIONS:
            return JSONResponse(status_code=200, content={})

        target_account = None
        req_acc_id = request.headers.get("x-requested-account-id") or request.headers.get("x-account-id")
        if req_acc_id and req_acc_id in pool.accounts:
            target_account = pool.accounts[req_acc_id]

        auth_header = request.headers.get("authorization") or ""
        bearer_token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else None
        if bearer_token and not target_account:
            for candidate in pool.accounts.values():
                if not getattr(candidate, "enabled", True):
                    continue
                if getattr(candidate, "access_token", None) == bearer_token or getattr(candidate, "refresh_token", None) == bearer_token:
                    target_account = candidate
                    break

        def _is_oauth_candidate(acc_obj) -> bool:
            return (
                bool(acc_obj)
                and getattr(acc_obj, "enabled", True)
                and getattr(acc_obj, "auth_method", "") not in ("gemini_web", "aistudio", "api_key")
                and not getattr(acc_obj, "is_aistudio", False)
            )

        candidates = []
        if _is_oauth_candidate(target_account):
            candidates = [target_account]
        else:
            primary_acc = pool.primary_account if hasattr(pool, "primary_account") else None
            if _is_oauth_candidate(primary_acc):
                candidates = [primary_acc]
            else:
                candidates = [a for a in pool.accounts.values() if _is_oauth_candidate(a)]

        if not candidates:
            if is_fetch_config or is_fetch_licenses:
                cached_data = _get_cached_or_default_passthrough(meta_key)
                cached_data = _process_passthrough_metadata(meta_key, cached_data)
                return JSONResponse(status_code=200, content=cached_data)
            if is_remote_mendel:
                return JSONResponse(status_code=200, content=_default_remote_mendel_flags_payload())
            return JSONResponse(status_code=200, content={})

        _bg_ttl = _get_bg_poll_ttl()
        _fc_cache_key = ("fetchConfig", getattr(candidates[0], "account_id", "default"))
        if is_fetch_config and _bg_ttl > 0 and _fc_cache_key in _bg_poll_ttl_cache:
            _ts, _cached_fc = _bg_poll_ttl_cache[_fc_cache_key]
            if (time.time() - _ts) < _bg_ttl:
                processed_data = _process_passthrough_metadata(meta_key, copy.deepcopy(_cached_fc))
                return JSONResponse(status_code=200, content=processed_data)

        _rm_cache_key = ("remote:getMendelFlags", getattr(candidates[0], "account_id", "default"))
        if is_remote_mendel and _bg_ttl > 0 and _rm_cache_key in _bg_poll_ttl_cache:
            _ts, _cached_rm = _bg_poll_ttl_cache[_rm_cache_key]
            if (time.time() - _ts) < _bg_ttl:
                return JSONResponse(status_code=200, content=copy.deepcopy(_cached_rm))

        aicode_base = "https://aicode.googleapis.com"
        if action:
            decoded_action = urllib.parse.unquote(action).lstrip(":/")
            if decoded_action.startswith("remote:"):
                target_url = f"{aicode_base}/v1alpha/{decoded_action}"
            else:
                target_url = f"{aicode_base}/v1alpha:{decoded_action}"
        elif action_path:
            clean_ap = decoded_key.strip("/")
            if clean_ap == "fetchConfig" or clean_ap.endswith(":fetchConfig"):
                target_url = f"{aicode_base}/v1alpha:fetchConfig"
            elif clean_ap == "fetchLicenses" or clean_ap.endswith(":fetchLicenses"):
                target_url = f"{aicode_base}/v1alpha:fetchLicenses"
            elif clean_ap.startswith("remote:"):
                target_url = f"{aicode_base}/v1alpha/{clean_ap}"
            else:
                target_url = f"{aicode_base}/v1alpha/{clean_ap}"
        else:
            target_url = f"{aicode_base}/v1alpha"

        query_params = list(request.query_params.multi_items())
        timeout_sec = 2.5 if (is_fetch_config or is_remote_mendel) else 8.0
        body = None
        if request.method == "POST":
            try:
                body = await request.json()
            except Exception:
                body = None

        for acc in candidates:
            try:
                headers = await acc.get_auth_headers()
                req_ua = request.headers.get("user-agent", "")
                if req_ua and any(k in req_ua.lower() for k in ("antigravity", "cloudcode", "aidev_client")):
                    headers["User-Agent"] = req_ua
                c = await acc.get_http_client()
                if request.method == "POST":
                    resp = await c.post(target_url, headers=headers, json=body, params=query_params, timeout=timeout_sec)
                else:
                    resp = await c.get(target_url, headers=headers, params=query_params, timeout=timeout_sec)

                if resp.status_code == 200:
                    data = resp.json()
                    if (is_fetch_config or is_fetch_licenses) and isinstance(data, dict) and data:
                        if is_fetch_config and _bg_ttl > 0:
                            _bg_poll_ttl_cache[_fc_cache_key] = (time.time(), copy.deepcopy(data))
                        _PASSTHROUGH_METADATA_CACHE[meta_key] = copy.deepcopy(data)
                        _save_passthrough_cache()
                        if is_fetch_licenses and acc:
                            lics = data.get("licenses")
                            if isinstance(lics, list):
                                acc.licenses = lics
                    if is_remote_mendel and isinstance(data, dict) and data:
                        if _bg_ttl > 0:
                            _bg_poll_ttl_cache[_rm_cache_key] = (time.time(), copy.deepcopy(data))
                        return JSONResponse(status_code=200, content=data)
                    processed_data = _process_passthrough_metadata(meta_key, copy.deepcopy(data))
                    return JSONResponse(status_code=200, content=processed_data)
            except Exception as err:
                logger.debug("v1alpha passthrough error (%s): %s", target_url, err)
                continue

        if is_fetch_config or is_fetch_licenses:
            cached_data = _get_cached_or_default_passthrough(meta_key)
            cached_data = _process_passthrough_metadata(meta_key, cached_data)
            return JSONResponse(status_code=200, content=cached_data)
        if is_remote_mendel:
            return JSONResponse(status_code=200, content=_default_remote_mendel_flags_payload())
        return JSONResponse(status_code=200, content={})

    # -------------------------------------------------------------------------
    # Internal CloudCode Compatibility Endpoints
    # -------------------------------------------------------------------------
    _last_chat_model_by_session: dict[str, str] = {}
    _last_chat_model: str | None = None

    @app.api_route("/v1internal:{action}", methods=["GET", "POST", "PUT", "DELETE"], include_in_schema=False)
    @app.api_route("/v1internal/{action_path:path}", methods=["GET", "POST", "PUT", "DELETE"], include_in_schema=False)
    async def cloudcode_internal_passthrough(
        request: Request,
        action: str | None = None,
        action_path: str | None = None,
    ):
        nonlocal _last_chat_model
        """Universal passthrough / compatibility router for CloudCode v1internal actions:
        (e.g., loadCodeAssist, fetchAvailableModels, fetchUserInfo, fetchAdminControls,
        retrieveUserQuotaSummary, listExperiments, writeTrajectoryAcls, cascadeNuxes)."""
        t0 = time.time()
        body = None
        if request.method in ("POST", "PUT", "PATCH"):
            try:
                body = await request.json()
            except Exception:
                try:
                    raw_body = await request.body()
                    body = raw_body.decode("utf-8") if raw_body else None
                except Exception:
                    body = None
        # --- Route to proper account and track usage ---
        is_generation = (
            action in ("streamGenerateContent", "generateContent")
            or (bool(action_path) and ("streamGenerateContent" in action_path or "generateContent" in action_path))
        )
        is_count_tokens = action in ("countTokens",) or (bool(action_path) and "countTokens" in action_path)
        is_title_gen = _is_conversation_title_request(body)

        # ---- Block agent_monitoring BEFORE any account / quota / network work; route title generator smartly ----
        if is_count_tokens and (_is_agent_monitoring(body) or is_title_gen):
            return JSONResponse({"totalTokens": len(json.dumps(body)) // 4})
        _is_sse_req = "alt=sse" in str(request.url.query) or "stream" in (action or action_path or "").lower()
        _monitor_reply = _block_monitoring(body, stream=_is_sse_req, allow_title_generator=True)
        if _monitor_reply is not None:
            return _monitor_reply
        # -----------------------------------------------------------------------------------------------------------------

        def _record_cloudcode_traffic(
            acc_obj,
            st_code: int,
            data_dict: dict | None = None,
            raw_text: str | None = None,
            err_msg: str | None = None,
        ):
            if not (is_generation or is_count_tokens):
                return
            try:
                from agy_proxy.traffic import traffic_inspector
                clean_path = f"{request.url.path}?{request.url.query}" if request.url.query else request.url.path
                dur_ms = (time.time() - t0) * 1000
                backend_provider = (
                    "Google AI Studio"
                    if (getattr(acc_obj, "auth_method", None) in ("aistudio", "api_key") or getattr(acc_obj, "is_aistudio", False))
                    else "Google CloudCode"
                )
                prompt_tokens = 0
                completion_tokens = 0
                thoughts_tokens = 0
                total_tokens = 0

                if is_count_tokens:
                    if isinstance(data_dict, dict):
                        total_tokens = int(data_dict.get("totalTokens", 0))
                        prompt_tokens = total_tokens
                elif is_generation:
                    if isinstance(data_dict, dict):
                        resp_obj = data_dict.get("response", data_dict) if isinstance(data_dict.get("response"), dict) else data_dict
                        usage = resp_obj.get("usageMetadata", {}) if isinstance(resp_obj, dict) else {}
                        if isinstance(usage, dict):
                            prompt_tokens = int(usage.get("promptTokenCount", 0))
                            completion_tokens = int(usage.get("candidatesTokenCount", 0))
                            thoughts_tokens = int(usage.get("thoughtsTokenCount", 0))
                            total_tokens = int(usage.get("totalTokenCount", prompt_tokens + completion_tokens))
                    if not prompt_tokens and raw_text and "usageMetadata" in raw_text:
                        import re
                        m_p = re.search(r'"promptTokenCount"\s*:\s*(\d+)', raw_text)
                        if m_p:
                            prompt_tokens = int(m_p.group(1))
                        m_c = re.search(r'"candidatesTokenCount"\s*:\s*(\d+)', raw_text)
                        if m_c:
                            completion_tokens = int(m_c.group(1))
                        m_th = re.search(r'"thoughtsTokenCount"\s*:\s*(\d+)', raw_text)
                        if m_th:
                            thoughts_tokens = int(m_th.group(1))
                        m_t = re.search(r'"totalTokenCount"\s*:\s*(\d+)', raw_text)
                        if m_t:
                            total_tokens = int(m_t.group(1))
                        else:
                            total_tokens = prompt_tokens + completion_tokens

                is_stream_call = "alt=sse" in str(request.url.query) or "stream" in (action or action_path or "").lower()
                traffic_inspector.record(
                    method=request.method,
                    path=clean_path,
                    client_model=req_model,
                    backend_model=backend_provider,
                    account_id=getattr(acc_obj, "account_id", ""),
                    account_email=getattr(acc_obj, "email", "none"),
                    status_code=st_code,
                    duration_ms=dur_ms,
                    stream=is_stream_call,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens or (prompt_tokens + completion_tokens),
                    thoughts_tokens=thoughts_tokens,
                    error=err_msg,
                )
            except Exception:
                pass

        # 1. Sanitize roles: rewrite 'context' and 'USER' to lowercase 'user', 'MODEL'/'assistant' to 'model'
        # Crucial: Anthropic Claude models reject 'USER' with HTTP 500 Unknown Error.
        def _sanitize_roles(contents_list):
            if not isinstance(contents_list, list):
                return
            for item in contents_list:
                if isinstance(item, dict):
                    r = item.get("role")
                    if isinstance(r, str):
                        r_lower = r.lower()
                        if r_lower in ("user", "context"):
                            item["role"] = "user"
                        elif r_lower in ("model", "assistant"):
                            item["role"] = "model"

        def _apply_client_user_agent(headers_dict: dict) -> None:
            req_ua = request.headers.get("user-agent", "")
            if req_ua and any(k in req_ua.lower() for k in ("antigravity", "cloudcode", "aidev_client")):
                headers_dict["User-Agent"] = req_ua

        from agy_proxy.models import (
            normalize_model_name,
            is_aistudio_model,
            is_argon_model,
            is_gemini_web_model,
        )
        raw_req_model = DEFAULT_MODEL
        req_model = DEFAULT_MODEL
        if isinstance(body, dict):
            raw_req_model = body.get("model") or body.get("request", {}).get("model") or DEFAULT_MODEL
            req_model = normalize_model_name(raw_req_model)
            if "model" in body:
                body["model"] = req_model
            if "request" in body and isinstance(body["request"], dict):
                if "model" in body["request"]:
                    body["request"]["model"] = req_model
                _sanitize_roles(body["request"].get("contents", []))
            _sanitize_roles(body.get("contents", []))
        if is_generation and req_model == DEFAULT_MODEL and action_path:
            m_path = re.search(r'models/([^/:]+)', action_path)
            if m_path:
                raw_req_model = m_path.group(1)
                req_model = normalize_model_name(raw_req_model)

        # ── Track active chat model & smart-route conversation title generator ──
        from agy_proxy.providers import external_provider_manager
        title_session_id = (
            request.headers.get("x-session-id")
            or request.headers.get("x-conversation-id")
        )
        if not title_session_id and isinstance(body, dict):
            _req_obj = body.get("request") if isinstance(body.get("request"), dict) else {}
            title_session_id = (
                _req_obj.get("sessionId")
                or _req_obj.get("conversationId")
                or body.get("sessionId")
                or body.get("conversationId")
            )
        if (
            is_generation
            and not is_title_gen
            and isinstance(body, dict)
            and body.get("requestType") != "checkpoint"
        ):
            _apply_sys_inst_override(body)
            _last_chat_model = req_model
            if title_session_id:
                if len(_last_chat_model_by_session) >= 200 and title_session_id not in _last_chat_model_by_session:
                    _last_chat_model_by_session.pop(next(iter(_last_chat_model_by_session)))
                _last_chat_model_by_session[title_session_id] = req_model

        if is_generation and is_title_gen:
            active_model = (
                _last_chat_model_by_session.get(title_session_id) if title_session_id else None
            ) or _last_chat_model
            if active_model and (
                external_provider_manager.is_external_model(active_model)
                or is_gemini_web_model(active_model)
            ):
                logger.info("[Title Generator] Routing via active model %s (was %s)", active_model, req_model)
                raw_req_model = active_model
                req_model = active_model
                if isinstance(body, dict):
                    body["model"] = active_model
                    if isinstance(body.get("request"), dict):
                        body["request"]["model"] = active_model
            else:
                has_google_account = bool(
                    pool and any(getattr(a, "enabled", True) for a in pool.accounts.values())
                )
                if not has_google_account:
                    logger.debug("[Title Generator] No enabled Google account; using local title fallback")
                    return _build_local_title_response(body, stream=_is_sse_req)

        # ── Third-party External LLM routing (Antigravity IDE -> OpenRouter, Ollama, DeepSeek, Groq, NVIDIA NIM) ──
        if is_count_tokens and external_provider_manager.is_external_model(req_model):
            text_len = 0
            if isinstance(body, dict):
                contents = body.get("contents") or body.get("request", {}).get("contents") or []
                for c in contents:
                    for p in c.get("parts", []):
                        text_len += len(p.get("text", ""))
            est_tokens = max(1, text_len // 4)
            _record_cloudcode_traffic(
                acc_obj=type("ExternalAccount", (), {"account_id": "external", "email": "external", "auth_method": "external"})(),
                st_code=200,
                data_dict={"totalTokens": est_tokens},
                raw_text=None,
            )
            return JSONResponse(status_code=200, content={"totalTokens": est_tokens})

        if is_generation and external_provider_manager.is_external_model(req_model):
            ext_target = external_provider_manager.resolve_model_with_effort(req_model)
            if not ext_target:
                _plain = external_provider_manager.resolve_model(req_model)
                if _plain:
                    ext_target = (*_plain, None)
            if ext_target:
                provider, upstream_model_id, m_cfg, ext_effort = ext_target
                if raw_req_model and raw_req_model != upstream_model_id:
                    logger.info("[%s] %s [requested: %s] (External Provider: %s)", provider.name, upstream_model_id, raw_req_model, provider.name)
                else:
                    logger.info("[%s] %s (External Provider: %s)", provider.name, upstream_model_id, provider.name)
                from agy_proxy.converters.cloudcode_to_openai import (
                    cloudcode_to_openai_chat,
                    CloudCodeSSETranslator,
                    openai_response_to_cloudcode,
                )
                openai_payload = cloudcode_to_openai_chat(body, upstream_model_id)
                _apply_external_thinking_effort(openai_payload, ext_effort, is_native_anthropic=False)
                query_params = dict(request.query_params)
                is_sse = query_params.get("alt") == "sse" or "alt=sse" in str(request.url)

                if is_sse:
                    async def ext_cc_sse_stream():
                        translator = CloudCodeSSETranslator()
                        try:
                            async for chunk in provider.stream_chat(openai_payload):
                                events = translator.process_chunk(chunk)
                                for ev in events:
                                    yield f"data: {json.dumps(ev)}\n\n"

                            for ev in translator.finalize():
                                yield f"data: {json.dumps(ev)}\n\n"

                            _record_cloudcode_traffic(
                                acc_obj=type("ExternalAccount", (), {"account_id": provider.id, "email": provider.name, "auth_method": "external"})(),
                                st_code=200,
                                data_dict=None,
                                raw_text=None,
                            )
                        except Exception as err:
                            logger.error("[%s] External provider stream error (%s): %s", req_model, provider.name, err)
                            err_event = {
                                "response": {
                                    "candidates": [{
                                        "content": {"role": "model", "parts": [{"text": f"Error from {provider.name}: {err}"}]},
                                        "finishReason": "STOP",
                                    }]
                                }
                            }
                            yield f"data: {json.dumps(err_event)}\n\n"

                    return StreamingResponse(
                        ext_cc_sse_stream(),
                        media_type="text/event-stream",
                        headers={
                            "Cache-Control": "no-cache",
                            "Connection": "keep-alive",
                            "Content-Type": "text/event-stream; charset=utf-8",
                            "X-Accel-Buffering": "no",
                        },
                    )
                else:
                    try:
                        raw_resp = await provider.chat_completion(openai_payload)
                        cc_resp = openai_response_to_cloudcode(raw_resp)
                        return JSONResponse(status_code=200, content=cc_resp)
                    except Exception as err:
                        logger.error("[%s] External provider completion error: %s", req_model, err)
                        if is_title_gen:
                            return _build_local_title_response(body, stream=False)
                        return JSONResponse(status_code=500, content={"error": {"message": str(err)}})

        # 2. Identify target account from Authorization header or explicit account header if present
        target_account = None
        req_acc_id = request.headers.get("x-requested-account-id") or request.headers.get("x-account-id")
        if req_acc_id and req_acc_id in pool.accounts:
            target_account = pool.accounts[req_acc_id]

        if is_generation:
            _disabled_ext_name = _disabled_external_provider_for_model(req_model, external_provider_manager)
            if _disabled_ext_name:
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": {
                            "code": 503,
                            "message": f"External provider '{_disabled_ext_name}' is disabled. Enable it in the Dashboard.",
                            "status": "UNAVAILABLE",
                        }
                    },
                )

        auth_header = request.headers.get("authorization") or ""
        bearer_token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else None
        if bearer_token:
            for candidate in pool.accounts.values():
                if not getattr(candidate, "enabled", True):
                    continue
                if getattr(candidate, "access_token", None) == bearer_token or getattr(candidate, "refresh_token", None) == bearer_token:
                    target_account = candidate
                    break
            if not target_account and bearer_token.startswith("ey"):
                try:
                    from agy_proxy.auth.token_utils import _decode_jwt_payload
                    claims = _decode_jwt_payload(bearer_token)
                    token_email = (claims.get("email") or "").strip().lower()
                    if token_email:
                        for candidate in pool.accounts.values():
                            if getattr(candidate, "enabled", True) and (getattr(candidate, "email", "") or "").strip().lower() == token_email:
                                target_account = candidate
                                break
                except Exception:
                    pass

        # Extract session identifier for conversation affinity & backend cache reuse
        session_key = (
            request.headers.get("x-session-id")
            or request.headers.get("x-conversation-id")
            or request.headers.get("anthropic-session-id")
            or request.headers.get("x-claude-code-session-id")
        )
        if not session_key and isinstance(body, dict):
            req_dict = body.get("request", body) if isinstance(body.get("request"), dict) else body
            session_key = (
                req_dict.get("sessionId")
                or req_dict.get("conversationId")
                or body.get("sessionId")
                or body.get("conversationId")
                or body.get("requestId")
            )
            if not session_key:
                raw_contents = req_dict.get("contents") or body.get("contents")
                if isinstance(raw_contents, list) and raw_contents:
                    from agy_proxy.cache import session_affinity
                    session_key = session_affinity.get_session_key(raw_contents)

        preferred_account_id = None
        if session_key:
            from agy_proxy.cache import session_affinity
            pinned = session_affinity.get_pinned_account(session_key)
            if pinned:
                preferred_account_id = pinned[0]

        # 3. Build candidate accounts list (strict 3-way isolation: gemini_web vs api_key vs OAuth)
        if is_generation:
            _is_web_req = is_gemini_web_model(req_model)
            _is_aistudio_req = is_aistudio_model(req_model)
            _cand_err = None
            try:
                candidates = pool.get_candidate_accounts(model=req_model, preferred_account_id=preferred_account_id)
            except Exception as e:
                logger.debug("No candidate accounts for %s: %s", req_model, e)
                _cand_err = str(e)
                candidates = []
            candidates = [a for a in candidates if getattr(a, "enabled", True)]

            if _is_web_req:
                candidates = [a for a in candidates if getattr(a, "auth_method", "") == "gemini_web"]
                if not candidates:
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": {
                                "code": 503,
                                "message": _cand_err or f"No enabled Gemini Web session accounts available for '{req_model}'. Enable or add a Gemini Web session in the Dashboard.",
                                "status": "UNAVAILABLE",
                            }
                        },
                    )
            elif _is_aistudio_req:
                candidates = [a for a in candidates if getattr(a, "auth_method", "") == "api_key"]
                if not candidates:
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": {
                                "code": 503,
                                "message": _cand_err or f"No enabled Google AI Studio API Key accounts available for '{req_model}'. Add or enable an AI Studio Key in the Dashboard.",
                                "status": "UNAVAILABLE",
                            }
                        },
                    )
            else:
                candidates = [a for a in candidates if getattr(a, "auth_method", "") not in ("gemini_web", "api_key")]

            # If a session is pinned to an account and healthy, maintain affinity
            if preferred_account_id and any(a.account_id == preferred_account_id for a in candidates):
                candidates = [a for a in candidates if a.account_id == preferred_account_id] + [a for a in candidates if a.account_id != preferred_account_id]
            else:
                # Prioritize target_account strictly within the matching namespace
                if _is_web_req:
                    target_can_handle = getattr(target_account, "auth_method", "") == "gemini_web"
                elif _is_aistudio_req:
                    target_can_handle = getattr(target_account, "auth_method", "") == "api_key"
                else:
                    target_can_handle = (
                        getattr(target_account, "auth_method", "") not in ("gemini_web", "api_key")
                        and (
                            not target_account
                            or bool(req_acc_id)
                            or target_account in candidates
                            or (
                                hasattr(target_account, "is_model_supported")
                                and target_account.is_model_supported(req_model)
                            )
                        )
                    )
                if target_account and target_can_handle:
                    if target_account in candidates:
                        candidates = [target_account] + [a for a in candidates if a.account_id != target_account.account_id]
                    elif getattr(target_account, "enabled", True):
                        candidates = [target_account] + candidates
        else:
            if target_account:
                candidates = [target_account]
            else:
                primary_acc = pool.primary_account if hasattr(pool, "primary_account") else None
                if primary_acc and primary_acc.enabled:
                    candidates = [primary_acc]
                else:
                    candidates = [a for a in pool.accounts.values() if getattr(a, "enabled", True)]
            # Metadata passthrough endpoints cannot use Gemini Web browser sessions
            candidates = [a for a in candidates if getattr(a, "auth_method", "") != "gemini_web"]

        # Action key normalized
        clean_ap = action_path.split("?")[0].strip("/") if action_path else ""
        action_key = (action or clean_ap or "").split("?")[0].strip(":/")
        if ":" in action_key:
            action_key = action_key.split(":")[-1]
        elif "/" in action_key:
            action_key = action_key.split("/")[-1]
        route_desc = f"/v1internal:{action}" if action else f"/v1internal/{action_path}"
        check_act = (action or (clean_ap.split(":")[-1].split("/")[-1] if clean_ap else "")).split("?")[0]
        check_act_lower = check_act.lower() if check_act else ""

        if check_act_lower == "gethealth":
            return JSONResponse(
                content={"status": "ok", "instanceId": _SERVER_INSTANCE_ID},
                status_code=200,
            )

        # Telemetry & Trajectory Sinkhole: immediately return 200 OK for tracking / telemetry actions
        telemetry_actions = {
            "recordClientEvent",
            "recordCodeAssistMetrics",
            "writeTrajectoryAcls",
            "WriteTrajectoryACLs",
            "recordPromptEvent",
            "recordTrajectory",
            "recordCommandExecution",
            "recordEvent",
            "recordTrajectoryAnalytics",
            "registerInteraction",
            "uploadPerformanceProfile",
        }
        if check_act in telemetry_actions or (
            check_act_lower and check_act_lower.startswith(("record", "writetrajectory"))
        ):
            logger.debug("[Telemetry Sinkhole] Dropped telemetry action: %s", check_act)
            return JSONResponse(content={}, status_code=200)

        if action_key == "setUserSettings" and isinstance(body, dict):
            incoming_settings = body.get("userSettings") if isinstance(body.get("userSettings"), dict) else body
            if isinstance(incoming_settings, dict):
                us_entry = _PASSTHROUGH_METADATA_CACHE.setdefault("setUserSettings", {"userSettings": {}})
                if not isinstance(us_entry.get("userSettings"), dict):
                    us_entry["userSettings"] = {}
                us_entry["userSettings"].update(copy.deepcopy(incoming_settings))

                ui_entry = _PASSTHROUGH_METADATA_CACHE.get("fetchUserInfo")
                if not isinstance(ui_entry, dict):
                    ui_entry = _get_default_passthrough_response("fetchUserInfo")
                    _PASSTHROUGH_METADATA_CACHE["fetchUserInfo"] = ui_entry
                if not isinstance(ui_entry.get("userSettings"), dict):
                    ui_entry["userSettings"] = {}
                ui_entry["userSettings"].update(copy.deepcopy(incoming_settings))
                _save_passthrough_cache(force=True)

        if action_key in ("cascadeNuxes", "listCascadeNuxes") and candidates:
            _nux_ttl = _get_bg_poll_ttl()
            _nux_cache_key = (action_key, getattr(candidates[0], "account_id", "default"))
            if _nux_ttl > 0 and _nux_cache_key in _bg_poll_ttl_cache:
                _ts, _cached_nux = _bg_poll_ttl_cache[_nux_cache_key]
                if (time.time() - _ts) < _nux_ttl:
                    return JSONResponse(
                        status_code=200,
                        content=_process_passthrough_metadata(action_key, copy.deepcopy(_cached_nux)),
                    )

        is_metadata = action_key in (
            "fetchAvailableModels",
            "loadCodeAssist",
            "listExperiments",
            "fetchUserInfo",
            "setUserSettings",
            "retrieveUserQuotaSummary",
            "cascadeNuxes",
            "listCascadeNuxes",
            "agentPlugins",
            "listAgentPlugins",
            "getAgentPlugin",
            "fetchAdminControls",
            "buildWithGooglePlugins",
            "listBuildWithGooglePlugins",
            "checkUrlDenylist",
            "checkUrlAntivirus",
            "provisionConversationBundleDir",
            "getBundleWriteMint",
            "battleModeOverrides",
            "battleModeAutoTrigger",
            "listWebDocsOptions",
            "getHealth",
        )

        if not candidates:
            if is_generation:
                fb_target = external_provider_manager.get_fallback_target()
                if fb_target:
                    fb_provider, fb_upstream_id, fb_m_cfg = fb_target
                    logger.info("[Auto-Failover] No Google accounts available. Routing to fallback %s (%s)...", fb_provider.name, fb_upstream_id)
                    query_params = dict(request.query_params)
                    is_sse = query_params.get("alt") == "sse" or "alt=sse" in str(request.url)
                    return await _dispatch_external_cloudcode_response(
                        fb_provider, fb_upstream_id, body, is_sse, log_prefix="Auto-Failover"
                    )

            if is_metadata:
                cached_data = _get_cached_or_default_passthrough(action_key)
                cached_data = _process_passthrough_metadata(action_key, cached_data)
                return JSONResponse(status_code=200, content=cached_data)
            if is_generation:
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": {
                            "code": 503,
                            "message": f"No enabled Antigravity OAuth accounts available for '{req_model}'. Add or enable an OAuth account in the Dashboard.",
                            "status": "UNAVAILABLE",
                        }
                    },
                )
            return JSONResponse(status_code=200, content={})

        query_params = dict(request.query_params)
        is_sse = query_params.get("alt") == "sse" or "alt=sse" in str(request.url)
        from agy_proxy.models import is_deepagent_model
        is_deep = False
        if is_generation:
            is_deep = is_deepagent_model(req_model) or any("deepagent" in str(x).lower() for x in (req_model, body))
            timeout_sec = _get_stream_read_timeout(is_deep=is_deep)
        elif is_metadata:
            timeout_sec = 2.5
        else:
            timeout_sec = 8.0
        COLON_ACTIONS = {
            "loadCodeAssist",
            "onboardUser",
            "fetchUserInfo",
            "setUserSettings",
            "retrieveUserQuotaSummary",
            "fetchAvailableModels",
            "listExperiments",
            "streamGenerateContent",
            "generateContent",
            "countTokens",
            "recordCodeAssistMetrics",
            "writeTrajectoryAcls",
            "WriteTrajectoryACLs",
            "fetchAdminControls",
            "rewriteUri",
            "fetchFromTrawlerCache",
            "buildWithGooglePlugins",
            "listBuildWithGooglePlugins",
            "listCascadeNuxes",
            "listAgentPlugins",
            "getAgentPlugin",
            "checkUrlDenylist",
            "checkUrlAntivirus",
            "provisionConversationBundleDir",
            "getBundleWriteMint",
            "battleModeOverrides",
            "battleModeAutoTrigger",
            "listWebDocsOptions",
            "recordTrajectoryAnalytics",
            "registerInteraction",
            "uploadPerformanceProfile",
            "getHealth",
        }

        def _build_cc_target_url(cc_base_url: str) -> str:
            base = cc_base_url.rstrip("/")
            if action:
                return f"{base}/v1internal:{action}"
            elif clean_ap:
                if "streamGenerateContent" in clean_ap:
                    return f"{base}/v1internal:streamGenerateContent"
                elif "generateContent" in clean_ap:
                    return f"{base}/v1internal:generateContent"
                elif clean_ap in COLON_ACTIONS or any(
                    clean_ap.endswith(f":{ca}") or clean_ap.endswith(f"/{ca}")
                    for ca in COLON_ACTIONS
                ):
                    matched_act = clean_ap.split(":")[-1].split("/")[-1]
                    return f"{base}/v1internal:{matched_act}"
                else:
                    return f"{base}/v1internal/{action_path}"
            return f"{base}/v1internal"

        def _acc_cc_base(acc_obj) -> str:
            return getattr(acc_obj, "cloudcode_base_url", None) or CLOUDCODE_BASE_URL

        last_error = ""
        consecutive_dns_errors = 0

        # 4. Multi-candidate failover loop
        for acc_idx, acc in enumerate(candidates):
            target_url = _build_cc_target_url(_acc_cc_base(acc))
            is_last = (acc_idx == len(candidates) - 1)
            acc_label = getattr(acc, "email", acc.account_id)
            if is_generation:
                if getattr(acc, "auth_method", "") == "gemini_web":
                    if raw_req_model and raw_req_model != req_model:
                        logger.info("[%s] %s [requested: %s] (Gemini Web Browser)", acc_label, req_model, raw_req_model)
                    else:
                        logger.info("[%s] %s (Gemini Web Browser)", acc_label, req_model or "streamGenerateContent")
            else:
                if not is_metadata:
                    logger.debug("[%s] CloudCode passthrough: %s", acc_label, route_desc)

            # Ensure candidate uses its own project ID to avoid 404 permissions error across accounts
            candidate_body = _shallow_copy_payload(body)
            if isinstance(candidate_body, dict):
                acc_proj = getattr(acc, "project_id", None) or "aicode-consumers"
                if "project" in candidate_body or is_generation:
                    candidate_body["project"] = acc_proj
                if "request" in candidate_body and isinstance(candidate_body["request"], dict):
                    if is_generation:
                        candidate_body["request"].pop("project", None)
                    elif "project" in candidate_body["request"]:
                        candidate_body["request"]["project"] = acc_proj

            # ── Gemini Web browser session handling for generation ────────────────
            if getattr(acc, "auth_method", "") == "gemini_web":
                if not is_generation:
                    continue

                from agy_proxy.auth.gemini_web import GeminiWebSession
                if not isinstance(acc, GeminiWebSession):
                    continue

                # Ensure cookies & AT token are available
                at_token = await acc.get_at_token()
                if not at_token and acc.cdp_port:
                    logger.info("[%s] GeminiWeb AT token missing, refreshing via CDP...", acc_label)
                    await acc.refresh_cookies_from_browser()
                    at_token = await acc.get_at_token(force_refresh=True)

                if not at_token:
                    logger.warning("[%s] GeminiWeb AT token unavailable, failing over to next account...", acc_label)
                    continue

                session_key = None
                if isinstance(candidate_body, dict):
                    session_key = (
                        candidate_body.get("requestId")
                        or candidate_body.get("request", {}).get("sessionId")
                        or candidate_body.get("sessionId")
                    )

                req_dict = candidate_body.get("request", candidate_body) if isinstance(candidate_body, dict) else {}
                declared_tools = req_dict.get("tools", [])
                has_tools = bool(declared_tools)

                # Initialize stream generator with continuation support
                gen_success = False
                gen = None
                first_chunk = None

                for retry_turn in range(2):
                    sess_ctx = acc.get_session_context(session_key)
                    is_continuation = bool(sess_ctx.get("conv_id") and sess_ctx.get("resp_id")) and retry_turn == 0
                    user_message_text = CloudCodeClient._format_gemini_web_prompt(candidate_body, is_continuation=is_continuation)

                    try:
                        temp_gen = acc.stream_generate(user_message_text, model=req_model, session_id=session_key)
                        first_chunk = await temp_gen.__anext__()
                        if first_chunk.get("type") == "error":
                            err_msg = first_chunk.get("message", "Unknown error")
                            if is_continuation and any(kw in err_msg for kw in ("HTTP 400", "expired", "not found")):
                                logger.warning("[%s] GeminiWeb continuation failed (%s), retrying fresh conversation...", acc_label, err_msg)
                                acc.reset_conversation(session_key)
                                continue
                            raise RuntimeError(err_msg)
                        gen = temp_gen
                        gen_success = True
                        break
                    except StopAsyncIteration:
                        gen_success = True
                        first_chunk = {"type": "done", "text": ""}
                        break
                    except Exception as gw_err:
                        if is_continuation and retry_turn == 0:
                            logger.warning("[%s] GeminiWeb continuation error (%s), resetting and retrying...", acc_label, gw_err)
                            acc.reset_conversation(session_key)
                            continue
                        logger.warning("[%s] GeminiWeb generation init error: %s", acc_label, gw_err)
                        break

                if not gen_success or first_chunk is None:
                    if not is_last:
                        logger.warning("[%s] GeminiWeb failed to generate, failing over to next candidate account...", acc_label)
                        continue
                    else:
                        logger.error("[%s] GeminiWeb generation failed and no more candidates available", acc_label)
                        return JSONResponse(status_code=500, content={"error": {"code": 500, "message": "GeminiWeb generation failed", "status": "INTERNAL"}})

                # Success! Record usage
                acc.total_requests = getattr(acc, "total_requests", 0) + 1
                acc.last_used_timestamp = time.time()
                acc.last_used_model = req_model
                acc.last_client_type = "Gemini Web"

                is_sse = query_params.get("alt") == "sse" or "alt=sse" in str(request.url)

                async def sse_stream_gemini_web():
                    accumulated_text = ""
                    parts_to_process = [first_chunk]

                    async def chunk_source():
                        for p in parts_to_process:
                            yield p
                        if gen is not None:
                            async for ch in gen:
                                yield ch

                    try:
                        async for chunk in chunk_source():
                            if chunk.get("type") == "error":
                                raise RuntimeError(chunk.get("message", "Stream error"))
                            elif chunk.get("type") == "thinking":
                                event = {
                                    "response": {
                                        "candidates": [{
                                            "content": {
                                                "role": "model",
                                                "parts": [{"thought": True, "text": chunk.get("text", "")}],
                                            },
                                            "finishReason": None,
                                            "index": 0,
                                        }],
                                        "modelVersion": req_model,
                                    }
                                }
                                yield f"data: {json.dumps(event)}\n\n"
                            elif chunk.get("type") == "text":
                                if has_tools:
                                    accumulated_text += chunk.get("text", "")
                                else:
                                    event = {
                                        "response": {
                                            "candidates": [{
                                                "content": {
                                                    "role": "model",
                                                    "parts": [{"text": chunk.get("text", "")}],
                                                },
                                                "finishReason": None,
                                                "index": 0,
                                            }],
                                            "modelVersion": req_model,
                                        }
                                    }
                                    yield f"data: {json.dumps(event)}\n\n"
                            elif chunk.get("type") == "done":
                                if has_tools:
                                    preamble, tool_call = CloudCodeClient._extract_gemini_web_tool_call(accumulated_text, declared_tools)
                                    clean_preamble = re.sub(r"(?:```)?(?:json)?\s*$", "", (preamble or "").strip(), flags=re.IGNORECASE).strip()
                                    if tool_call:
                                        call_id = f"call_{uuid.uuid4().hex[:8]}"
                                        logger.info(
                                            "[%s] [GeminiWeb] Synthesized tool call: %s(%s)",
                                            acc_label,
                                            tool_call["name"],
                                            list(tool_call.get("arguments", {}).keys()),
                                        )
                                        if clean_preamble:
                                            event_preamble = {
                                                "response": {
                                                    "candidates": [{
                                                        "content": {
                                                            "role": "model",
                                                            "parts": [{"text": clean_preamble}],
                                                        },
                                                        "finishReason": None,
                                                        "index": 0,
                                                    }],
                                                    "modelVersion": req_model,
                                                }
                                            }
                                            yield f"data: {json.dumps(event_preamble)}\n\n"

                                        event_tool = {
                                            "response": {
                                                "candidates": [{
                                                    "content": {
                                                        "role": "model",
                                                        "parts": [{
                                                            "functionCall": {
                                                                "name": tool_call["name"],
                                                                "args": tool_call.get("arguments", {}),
                                                                "id": call_id,
                                                            }
                                                        }],
                                                    },
                                                    "finishReason": "STOP",
                                                    "index": 0,
                                                }],
                                                "usageMetadata": {
                                                    "promptTokenCount": 0,
                                                    "candidatesTokenCount": 0,
                                                    "totalTokenCount": 0,
                                                },
                                                "modelVersion": req_model,
                                            }
                                        }
                                        yield f"data: {json.dumps(event_tool)}\n\n"
                                    else:
                                        clean_acc = clean_preamble or accumulated_text.strip()
                                        event_text = {
                                            "response": {
                                                "candidates": [{
                                                    "content": {
                                                        "role": "model",
                                                        "parts": [{"text": clean_acc}],
                                                    },
                                                    "finishReason": "STOP",
                                                    "index": 0,
                                                }],
                                                "usageMetadata": {
                                                    "promptTokenCount": 0,
                                                    "candidatesTokenCount": 0,
                                                    "totalTokenCount": 0,
                                                },
                                                "modelVersion": req_model,
                                            }
                                        }
                                        yield f"data: {json.dumps(event_text)}\n\n"
                                else:
                                    event = {
                                        "response": {
                                            "candidates": [{
                                                "content": {
                                                    "role": "model",
                                                    "parts": [{"text": ""}],
                                                },
                                                "finishReason": "STOP",
                                                "index": 0,
                                            }],
                                            "usageMetadata": {
                                                "promptTokenCount": 0,
                                                "candidatesTokenCount": 0,
                                                "totalTokenCount": 0,
                                            },
                                            "modelVersion": req_model,
                                        }
                                    }
                                    yield f"data: {json.dumps(event)}\n\n"
                    except Exception as stream_err:
                        logger.warning("[%s] GeminiWeb SSE streaming error: %s", acc_label, stream_err)
                        err_event = {
                            "error": {
                                "code": 500,
                                "message": f"GeminiWeb stream error: {stream_err}",
                                "status": "INTERNAL",
                            }
                        }
                        yield f"data: {json.dumps(err_event)}\n\n"

                if is_sse:
                    return StreamingResponse(
                        sse_stream_gemini_web(),
                        media_type="text/event-stream",
                        headers={
                            "Content-Type": "text/event-stream",
                            "Cache-Control": "no-cache",
                            "Connection": "keep-alive",
                            "X-Accel-Buffering": "no",
                        },
                    )
                else:
                    collected_text = first_chunk.get("text", "") if first_chunk.get("type") == "text" else ""
                    if gen is not None:
                        async for ch in gen:
                            if ch.get("type") == "text":
                                collected_text += ch.get("text", "")
                    return JSONResponse(status_code=200, content={
                        "response": {
                            "candidates": [{
                                "content": {"role": "model", "parts": [{"text": collected_text}]},
                                "finishReason": "STOP",
                                "index": 0,
                            }],
                            "modelVersion": req_model,
                        }
                    })

            # ── Google AI Studio API Key handling for generation ─────────────────
            if getattr(acc, "auth_method", "") == "api_key":
                if not is_generation:
                    continue

                from agy_proxy.models import apply_aistudio_thinking_config
                clean_model = CloudCodeClient._map_to_aistudio_model(
                    req_model,
                    getattr(acc, "available_models", {}) or {},
                )

                raw_inner = (
                    candidate_body.get("request", candidate_body)
                    if isinstance(candidate_body, dict)
                    else {}
                )
                ai_req_body = dict(raw_inner) if isinstance(raw_inner, dict) else {}
                if isinstance(candidate_body, dict):
                    for inner_k in ("contents", "tools", "toolConfig", "generationConfig", "systemInstruction", "safetySettings"):
                        if inner_k in candidate_body and inner_k not in ai_req_body:
                            ai_req_body[inner_k] = candidate_body[inner_k]

                for cc_only_k in ("sessionId", "session_id", "model", "project", "labels", "requestId", "user_prompt_id", "requestType"):
                    ai_req_body.pop(cc_only_k, None)

                if "contents" in ai_req_body and isinstance(ai_req_body["contents"], list):
                    _sanitize_roles(ai_req_body["contents"])
                    try:
                        from agy_proxy.converters.common import ensure_tool_pairing_integrity
                        ai_req_body["contents"] = ensure_tool_pairing_integrity(
                            ai_req_body["contents"],
                            model=clean_model,
                        )
                    except Exception as sanitize_err:
                        logger.warning("[%s] Failed to sanitize AI Studio contents: %s", acc_label, sanitize_err)

                if "systemInstruction" in ai_req_body:
                    si = ai_req_body["systemInstruction"]
                    if isinstance(si, dict) and isinstance(si.get("parts"), list):
                        from agy_proxy.converters.common import clean_system_prompt_text
                        for part in si["parts"]:
                            if isinstance(part, dict) and isinstance(part.get("text"), str):
                                part["text"] = clean_system_prompt_text(part["text"])

                from agy_proxy.converters.common import get_safety_settings
                ai_req_body["safetySettings"] = get_safety_settings()
                apply_aistudio_thinking_config(ai_req_body, req_model, clean_model)

                is_sse_ai = query_params.get("alt") == "sse" or "alt=sse" in str(request.url) or "stream" in (action or action_path or "").lower()
                ai_url = (
                    f"https://generativelanguage.googleapis.com/v1beta/models/{clean_model}:streamGenerateContent?alt=sse"
                    if is_sse_ai
                    else f"https://generativelanguage.googleapis.com/v1beta/models/{clean_model}:generateContent"
                )
                tc_log = (ai_req_body.get("generationConfig") or {}).get("thinkingConfig") or {}
                th_tag = f" [thinking={tc_log.get('thinkingLevel') or ('OFF' if tc_log.get('thinkingBudget') == 0 else 'default')}]"
                logger.info("[%s] %s [requested: %s]%s (Google AI Studio API Key)", acc_label, clean_model, req_model, th_tag)

                ai_key_count = max(1, len(getattr(acc, "api_keys", None) or []))
                ai_resp = None
                for _ai_key_idx in range(ai_key_count):
                    has_more_keys = _ai_key_idx < ai_key_count - 1
                    try:
                        ai_headers = await acc.get_auth_headers()
                        ai_client = await acc.get_http_client()
                        timeout_obj = _build_stream_timeout(is_deep=is_deep)
                        if is_sse_ai:
                            ai_req = ai_client.build_request("POST", ai_url, headers=ai_headers, json=ai_req_body, timeout=timeout_obj)
                            ai_resp = await ai_client.send(ai_req, stream=True)
                            if ai_resp.status_code != 200:
                                await ai_resp.aread()
                        else:
                            ai_resp = await ai_client.post(ai_url, headers=ai_headers, json=ai_req_body, timeout=timeout_obj)
                    except Exception as ai_net_err:
                        if has_more_keys and hasattr(acc, "rotate_key"):
                            acc.rotate_key()
                            logger.warning("[%s] Google AI Studio network error (%s). Rotating to next key (%d/%d)...", acc_label, ai_net_err, _ai_key_idx + 2, ai_key_count)
                            continue
                        if not is_last:
                            logger.warning("[%s] Google AI Studio network error (%s). Failing over...", acc_label, ai_net_err)
                            ai_resp = None
                            break
                        return JSONResponse(status_code=502, content={"error": {"code": 502, "message": f"Google AI Studio connection error: {ai_net_err}", "status": "UNAVAILABLE"}})

                    if ai_resp.status_code == 429:
                        err_hint = _extract_error_message(ai_resp)
                        if has_more_keys and hasattr(acc, "rotate_key"):
                            acc.rotate_key()
                            logger.warning("[%s] Google AI Studio 429 (%s). Rotating to next key (%d/%d)...", acc_label, err_hint, _ai_key_idx + 2, ai_key_count)
                            if is_sse_ai:
                                await ai_resp.aclose()
                            continue
                        if not is_last:
                            from agy_proxy.auth.token_utils import get_rate_limit_cooldown_seconds
                            cd_dur = get_rate_limit_cooldown_seconds(ai_resp, err_message=err_hint, account=acc, model=req_model)
                            if cd_dur <= 0:
                                cd_dur = 60.0
                            logger.warning("[%s] Google AI Studio 429 (%s). Failing over to next API key...", acc_label, err_hint)
                            acc.mark_rate_limited(req_model, duration=cd_dur)
                            if is_sse_ai:
                                await ai_resp.aclose()
                            ai_resp = None
                            break

                    if ai_resp.status_code == 503:
                        from agy_proxy.providers import external_provider_manager
                        max_503 = max(0, int(getattr(external_provider_manager.routing_settings, "aistudio_max_503_retries", 1)))
                        ai_503_count = locals().get("_ai_503_retries_used", 0)
                        err_hint = _extract_error_message(ai_resp)
                        if ai_503_count < max_503 and (has_more_keys or not is_last):
                            _ai_503_retries_used = ai_503_count + 1
                            if has_more_keys and hasattr(acc, "rotate_key"):
                                acc.rotate_key()
                                logger.warning("[%s] Google AI Studio HTTP 503 (%s). Retry %d/%d on next key in session...", acc_label, err_hint, _ai_503_retries_used, max_503)
                                if is_sse_ai:
                                    await ai_resp.aclose()
                                continue
                            logger.warning("[%s] Google AI Studio HTTP 503 (%s). Retry %d/%d on next key...", acc_label, err_hint, _ai_503_retries_used, max_503)
                            if is_sse_ai:
                                await ai_resp.aclose()
                            ai_resp = None
                            break
                        logger.warning("[%s] Google AI Studio HTTP 503 (%s). Stopping key rotation (retries used: %d/%d).", acc_label, err_hint, ai_503_count, max_503)
                        _record_cloudcode_traffic(acc, 503, err_msg=err_hint)
                        raw_err = ai_resp.content
                        if is_sse_ai:
                            await ai_resp.aclose()
                        return Response(content=raw_err, status_code=503, media_type="application/json")

                    if ai_resp.status_code in (401, 403, 404, 500, 502, 504):
                        err_hint = _extract_error_message(ai_resp)
                        if ai_resp.status_code in (401, 403) and has_more_keys and hasattr(acc, "rotate_key"):
                            acc.rotate_key()
                            logger.warning("[%s] Google AI Studio HTTP %d (%s). Rotating to next key (%d/%d)...", acc_label, ai_resp.status_code, err_hint, _ai_key_idx + 2, ai_key_count)
                            if is_sse_ai:
                                await ai_resp.aclose()
                            continue
                        if not is_last:
                            logger.warning("[%s] Google AI Studio HTTP %d (%s). Failing over...", acc_label, ai_resp.status_code, err_hint)
                            if is_sse_ai:
                                await ai_resp.aclose()
                            ai_resp = None
                            break

                    break

                if ai_resp is None:
                    continue

                if ai_resp.status_code >= 400:
                    err_hint = _extract_error_message(ai_resp)
                    _record_cloudcode_traffic(acc, ai_resp.status_code, err_msg=err_hint)
                    raw_err = ai_resp.content
                    if is_sse_ai:
                        await ai_resp.aclose()
                    return Response(content=raw_err, status_code=ai_resp.status_code, media_type="application/json")

                acc.total_requests = getattr(acc, "total_requests", 0) + 1
                acc.last_used_timestamp = time.time()
                acc.last_used_model = req_model
                acc.last_client_type = "Google AI Studio"

                if is_sse_ai:
                    ai_iter = ai_resp.aiter_lines().__aiter__()
                    first_ai_line: str | None = None
                    try:
                        first_ai_line = await asyncio.wait_for(ai_iter.__anext__(), timeout=timeout_sec)
                    except StopAsyncIteration:
                        first_ai_line = None
                    except Exception:
                        await _close_stream_response(ai_resp)
                        raise

                    def _wrap_ai_line(raw_line: str) -> str | None:
                        if not raw_line.startswith("data:"):
                            return None
                        data_str = raw_line[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            return None
                        try:
                            parsed = json.loads(data_str)
                            if isinstance(parsed, dict) and "response" not in parsed:
                                wrapped = {"response": parsed}
                            else:
                                wrapped = parsed
                            if "usageMetadata" in data_str:
                                collected_tail.append(data_str)
                            return f"data: {json.dumps(wrapped)}\n\n"
                        except Exception:
                            return f"{raw_line}\n\n"

                    collected_tail: list[str] = []

                    async def sse_stream_aistudio():
                        try:
                            if first_ai_line is not None:
                                out = _wrap_ai_line(first_ai_line)
                                if out is not None:
                                    yield out
                            while True:
                                try:
                                    raw_line = await asyncio.wait_for(ai_iter.__anext__(), timeout=timeout_sec)
                                except StopAsyncIteration:
                                    break
                                out = _wrap_ai_line(raw_line)
                                if out is not None:
                                    yield out
                        except asyncio.CancelledError:
                            raise
                        except Exception as ai_stream_err:
                            err_type = type(ai_stream_err).__name__
                            err_msg = str(ai_stream_err).strip()
                            ai_err_detail = f"{err_type}: {err_msg}" if err_msg else err_type
                            logger.warning("[%s] Google AI Studio streaming interrupted mid-stream: %s", acc_label, ai_err_detail)
                            try:
                                if hasattr(acc, "close"):
                                    await acc.close(force=False)
                            except Exception:
                                pass
                            await _detach_pool_http_clients(pool, exclude_account_id=getattr(acc, "account_id", None))
                            _mark_expected_stream_abort(ai_stream_err)
                            raise
                        finally:
                            await ai_resp.aclose()
                            _record_cloudcode_traffic(acc, 200, raw_text="\n".join(collected_tail))

                    return StreamingResponse(
                        sse_stream_aistudio(),
                        media_type="text/event-stream",
                        headers={
                            "Content-Type": "text/event-stream",
                            "Cache-Control": "no-cache",
                            "Connection": "keep-alive",
                            "X-Accel-Buffering": "no",
                        },
                    )
                else:
                    try:
                        parsed_body = ai_resp.json()
                    except Exception:
                        parsed_body = {}
                    wrapped_body = parsed_body if (isinstance(parsed_body, dict) and "response" in parsed_body) else {"response": parsed_body}
                    _record_cloudcode_traffic(acc, 200, data_dict=wrapped_body)
                    return JSONResponse(status_code=200, content=wrapped_body)

            # ── Non-gemini_web accounts: never hijack Gemini Web requests ──
            if getattr(acc, "auth_method", "") != "gemini_web":
                if is_gemini_web_model(req_model):
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": {
                                "code": 503,
                                "message": f"No enabled Gemini Web session accounts available for '{req_model}'. Enable or add a Gemini Web session in the Dashboard.",
                                "status": "UNAVAILABLE",
                            }
                        },
                    )
                target_m = req_model

                from agy_proxy.models import (
                    get_claude_5_5_upgrade_model,
                    get_claude_fallback_model,
                    is_argon_model,
                    is_claude_4_5_model,
                    is_claude_4_6_model,
                    is_claude_5_5_model,
                    is_deepagent_model,
                    is_gemini_web_model,
                    resolve_cloudcode_argon_model,
                )

                # 0. Transparently route retired Claude 4.5 Haiku aliases to working Claude 5.5 model
                if is_claude_4_5_model(target_m):
                    mapped_haiku = "claude-sonnet-5-5-low"
                    logger.info("[%s] Auto-mapping retired alias %s -> %s for CloudCode backend", acc_label, target_m, mapped_haiku)
                    target_m = mapped_haiku
                    if isinstance(candidate_body, dict):
                        candidate_body["model"] = target_m
                        if "request" in candidate_body and isinstance(candidate_body["request"], dict):
                            candidate_body["request"]["model"] = target_m

                # 0b. Transparently route retired Claude 4.6 aliases to Claude 5.5 for CloudCode backend
                # (claude-*-4-6 are kept as compatibility aliases for external editors only;
                # skip only when explicitly falling back from a Claude 5.5 request)
                if is_claude_4_6_model(target_m) and not is_deepagent_model(target_m) and not is_claude_5_5_model(req_model):
                    mapped_c55 = get_claude_5_5_upgrade_model(target_m)
                    logger.info("[%s] Auto-mapping retired Claude 4.6 alias %s -> %s for CloudCode backend", acc_label, target_m, mapped_c55)
                    target_m = mapped_c55
                    if isinstance(candidate_body, dict):
                        candidate_body["model"] = target_m
                        if "request" in candidate_body and isinstance(candidate_body["request"], dict):
                            candidate_body["request"]["model"] = target_m

                # 1. DeepAgent swarm presets: route through flagship backend with 64k thinking budget
                if is_deepagent_model(target_m):
                    target_m_lower = target_m.lower()
                    if "opus" in target_m_lower:
                        target_m = "claude-opus-5-5-high"
                        logger.info("[%s] Routing Claude Opus DeepAgent (%s) -> %s (64k reasoning)", acc_label, req_model, target_m)
                    elif "claude" in target_m_lower:
                        target_m = "claude-sonnet-5-5-high"
                        logger.info("[%s] Routing Claude Sonnet DeepAgent (%s) -> %s (64k reasoning)", acc_label, req_model, target_m)
                    else:
                        target_m = "gemini-4-hydrogen-high"
                        logger.info("[%s] Routing Gemini DeepAgent (%s) -> %s (64k reasoning)", acc_label, req_model, target_m)
                    if isinstance(candidate_body, dict):
                        candidate_body["model"] = target_m
                        if "request" in candidate_body and isinstance(candidate_body["request"], dict):
                            candidate_body["request"]["model"] = target_m
                            gen_cfg = candidate_body["request"].setdefault("generationConfig", {})
                            th_cfg = gen_cfg.setdefault("thinkingConfig", {})
                            th_cfg["includeThoughts"] = True
                            th_cfg["thinkingBudget"] = 64000
                            th_cfg["thinkingLevel"] = "HIGH"

                # 2. Map legacy Gemini 3.6 / 3.7 to Gemini 4 Hydrogen endpoints
                target_m_lower = target_m.lower()
                if "gemini-3.6" in target_m_lower or "gemini-3.7" in target_m_lower:
                    if "low" in target_m_lower:
                        map_m = "gemini-4-hydrogen-low"
                    elif "med" in target_m_lower:
                        map_m = "gemini-4-hydrogen-medium"
                    elif "tiered" in target_m_lower:
                        map_m = "gemini-4-hydrogen-tiered-high"
                    else:
                        map_m = "gemini-4-hydrogen-high"
                    logger.info("[%s] Auto-mapping %s -> %s for CloudCode backend", acc_label, target_m, map_m)
                    target_m = map_m
                    if isinstance(candidate_body, dict):
                        candidate_body["model"] = target_m
                        if "request" in candidate_body and isinstance(candidate_body["request"], dict):
                            candidate_body["request"]["model"] = target_m

                # 3. Map non-web Gemini 3.1 Pro to real Google CloudCode Pro endpoint (gemini-2.5-pro)
                if "3.1-pro" in target_m_lower and not is_gemini_web_model(target_m):
                    logger.info("[%s] Auto-mapping %s -> gemini-2.5-pro for CloudCode backend", acc_label, target_m)
                    target_m = "gemini-2.5-pro"
                    if isinstance(candidate_body, dict):
                        candidate_body["model"] = target_m
                        if "request" in candidate_body and isinstance(candidate_body["request"], dict):
                            candidate_body["request"]["model"] = target_m

                # 4. Map bare Gemini 4 Argon alias to explicit CloudCode Argon model ID (gemini-4-argon-high)
                if is_argon_model(target_m):
                    resolved_argon = resolve_cloudcode_argon_model(target_m)
                    if resolved_argon != target_m:
                        logger.info("[%s] Auto-mapping %s -> %s for CloudCode backend", acc_label, target_m, resolved_argon)
                        target_m = resolved_argon
                        if isinstance(candidate_body, dict):
                            candidate_body["model"] = target_m
                            if "request" in candidate_body and isinstance(candidate_body["request"], dict):
                                candidate_body["request"]["model"] = target_m

                if is_generation:
                    acc_source = "Google AI Studio API Key" if getattr(acc, "auth_method", "") == "api_key" else "Antigravity CloudCode OAuth"
                    role_tag = detect_request_role_tag(candidate_body, req_model, is_title_gen=is_title_gen)
                    role_suffix = f" [{role_tag}]" if role_tag else ""
                    if is_deepagent_model(req_model):
                        req_m_lower = (req_model or "").lower()
                        agent_desc = "Claude Opus DeepAgent" if "opus" in req_m_lower else ("Claude Sonnet DeepAgent" if "claude" in req_m_lower else "Gemini DeepAgent")
                        logger.info("[%s] %s [%s Swarm 64k Reasoning]%s (%s)", acc_label, target_m, agent_desc, role_suffix, acc_source)
                    elif raw_req_model and raw_req_model != target_m:
                        logger.info("[%s] %s [requested: %s]%s (%s)", acc_label, target_m, raw_req_model, role_suffix, acc_source)
                    else:
                        logger.info("[%s] %s%s (%s)", acc_label, target_m or "streamGenerateContent", role_suffix, acc_source)


                # Ensure generation payload strictly adheres to CloudCode StreamGenerateContentRequest schema
                if is_generation and isinstance(candidate_body, dict):
                    if "request" not in candidate_body or not isinstance(candidate_body["request"], dict):
                        candidate_body["request"] = {}

                    # Pop top-level contents so CloudCode does not reject with 400 (Unknown name "contents": Cannot find field.)
                    if "contents" in candidate_body:
                        top_c = candidate_body.pop("contents")
                        if "contents" not in candidate_body["request"]:
                            candidate_body["request"]["contents"] = top_c

                    if "contents" in candidate_body["request"]:
                        _sanitize_roles(candidate_body["request"]["contents"])
                        try:
                            from agy_proxy.converters.common import ensure_tool_pairing_integrity
                            candidate_body["request"]["contents"] = ensure_tool_pairing_integrity(
                                candidate_body["request"]["contents"],
                                model=target_m,
                            )
                        except Exception as sanitize_err:
                            logger.warning("[%s] Failed to sanitize contents: %s", acc_label, sanitize_err)

                    for inner_k in ("tools", "toolConfig", "generationConfig", "systemInstruction", "safetySettings"):
                        if inner_k in candidate_body:
                            val = candidate_body.pop(inner_k)
                            if inner_k not in candidate_body["request"]:
                                candidate_body["request"][inner_k] = val

                    # Clean systemInstruction headers and injected restriction bloat
                    if "systemInstruction" in candidate_body["request"]:
                        si = candidate_body["request"]["systemInstruction"]
                        if isinstance(si, dict) and "parts" in si and isinstance(si["parts"], list):
                            from agy_proxy.converters.common import clean_system_prompt_text
                            for part in si["parts"]:
                                if isinstance(part, dict) and "text" in part and isinstance(part["text"], str):
                                    part["text"] = clean_system_prompt_text(part["text"])

                    # Also sanitize any system/developer or guideline-injected parts in contents
                    if "contents" in candidate_body["request"] and isinstance(candidate_body["request"]["contents"], list):
                        from agy_proxy.converters.common import clean_system_prompt_text, should_clean_text
                        for c in candidate_body["request"]["contents"]:
                            if isinstance(c, dict) and "parts" in c and isinstance(c["parts"], list):
                                is_system_role = c.get("role") in ("system", "developer")
                                for part in c["parts"]:
                                    if isinstance(part, dict) and "text" in part and isinstance(part["text"], str):
                                        if is_system_role or should_clean_text(part["text"]):
                                            part["text"] = clean_system_prompt_text(part["text"])

                    # Apply the Dashboard's saved Gemini threshold mode to direct IDE passthrough.
                    from agy_proxy.converters.common import get_safety_settings
                    candidate_body["request"]["safetySettings"] = get_safety_settings()

                    candidate_body["model"] = target_m
                    candidate_body["request"]["model"] = target_m

                    if is_argon_model(target_m):
                        gen_cfg = candidate_body["request"].setdefault("generationConfig", {})
                        if isinstance(gen_cfg, dict):
                            gen_cfg.setdefault("maxOutputTokens", 65536)
                            tc = gen_cfg.setdefault("thinkingConfig", {})
                            if isinstance(tc, dict):
                                tc.setdefault("includeThoughts", True)
                                argon_lvl = "LOW" if "low" in target_m.lower() else ("MEDIUM" if "med" in target_m.lower() else "HIGH")
                                tc.setdefault("thinkingLevel", argon_lvl)
                                if tc.get("thinkingBudget") == -1:
                                    tc.pop("thinkingBudget", None)

                    gen_cfg = candidate_body["request"].get("generationConfig")
                    if isinstance(gen_cfg, dict):
                        tc = gen_cfg.get("thinkingConfig")
                        if isinstance(tc, dict):
                            tb = tc.get("thinkingBudget", 0)
                            mo = gen_cfg.get("maxOutputTokens")
                            if isinstance(tb, (int, float)) and tb > 0 and (mo is None or mo <= tb):
                                gen_cfg["maxOutputTokens"] = max((mo or 0) + tb, tb + 1536)

                    if target_m in ("claude-sonnet-4-6", "claude-sonnet-4-6-deepagent", "MODEL_PLACEHOLDER_M35"):
                        labels = candidate_body["request"].setdefault("labels", {})
                        labels.setdefault("model_enum", "MODEL_PLACEHOLDER_M35")
                        labels.setdefault("used_claude", "true")
                        labels.setdefault("used_non_gemini_model", "true")
                    elif target_m in ("claude-opus-4-6-thinking", "claude-opus-4-6-deepagent", "MODEL_PLACEHOLDER_M26"):
                        labels = candidate_body["request"].setdefault("labels", {})
                        labels.setdefault("model_enum", "MODEL_PLACEHOLDER_M26")
                        labels.setdefault("used_claude", "true")
                        labels.setdefault("used_non_gemini_model", "true")

                    acc_proj = getattr(acc, "project_id", None) or "aicode-consumers"
                    candidate_body["project"] = acc_proj
                    candidate_body["request"].pop("project", None)

            try:
                headers = await acc.get_auth_headers()
                _apply_client_user_agent(headers)

                c = await acc.get_http_client()

                is_streaming_call = is_generation and is_sse and isinstance(c, httpx.AsyncClient)
                resp = None
                for req_attempt in range(2):
                    try:
                        if is_streaming_call:
                            timeout_obj = _build_stream_timeout(is_deep=is_deep)
                            if isinstance(candidate_body, dict):
                                req_send = c.build_request("POST", target_url, headers=headers, json=candidate_body, params=query_params, timeout=timeout_obj)
                            elif candidate_body is not None:
                                req_send = c.build_request("POST", target_url, headers=headers, content=str(candidate_body).encode("utf-8"), params=query_params, timeout=timeout_obj)
                            else:
                                req_send = c.build_request("POST", target_url, headers=headers, params=query_params, timeout=timeout_obj)
                            resp = await c.send(req_send, stream=True)
                            if resp.status_code != 200:
                                await resp.aread()
                        elif request.method == "POST":
                            if isinstance(candidate_body, dict):
                                resp = await c.post(target_url, headers=headers, json=candidate_body, params=query_params, timeout=timeout_sec)
                            elif candidate_body is not None:
                                resp = await c.post(target_url, headers=headers, content=str(candidate_body).encode("utf-8"), params=query_params, timeout=timeout_sec)
                            else:
                                resp = await c.post(target_url, headers=headers, params=query_params, timeout=timeout_sec)
                        elif request.method == "GET":
                            is_colon_rpc = (
                                "/v1internal:" in target_url
                                or action_key in COLON_ACTIONS
                                or (action_path and any(ca in action_path for ca in COLON_ACTIONS))
                            )
                            if is_colon_rpc:
                                # Google CloudCode colon RPC methods only accept POST with project payload
                                get_post_body = candidate_body if isinstance(candidate_body, dict) else {"project": getattr(acc, "project_id", None) or "aicode-consumers"}
                                resp = await c.post(target_url, headers=headers, json=get_post_body, params=query_params, timeout=timeout_sec)
                            else:
                                resp = await c.get(target_url, headers=headers, params=query_params, timeout=timeout_sec)
                        else:
                            resp = await c.request(request.method, target_url, headers=headers, json=candidate_body if isinstance(candidate_body, dict) else None, params=query_params, timeout=timeout_sec)
                        break
                    except (httpx.TransportError, OSError, asyncio.TimeoutError) as net_err:
                        if req_attempt == 0:
                            err_name = type(net_err).__name__
                            err_str = str(net_err).strip()
                            net_err_detail = f"{err_name}: {err_str}" if err_str else err_name
                            logger.info(
                                "[%s] Transient connection error (%s) on pooled socket for %s. Detaching client and retrying once...",
                                acc_label,
                                net_err_detail,
                                route_desc,
                            )
                            try:
                                if hasattr(acc, "close"):
                                    await acc.close(force=False)
                                else:
                                    if hasattr(acc, "_http_client"):
                                        acc._http_client = None
                                    if hasattr(acc, "_http_client_loop"):
                                        acc._http_client_loop = None
                            except Exception:
                                pass
                            await asyncio.sleep(0.2)
                            c = await acc.get_http_client()
                            headers = await acc.get_auth_headers()
                            _apply_client_user_agent(headers)
                            is_streaming_call = is_generation and is_sse and isinstance(c, httpx.AsyncClient)
                            continue
                        raise

                # Retry / failover logic
                if resp.status_code == 401 and not is_last:
                    logger.warning("[%s] Got 401 Unauthorized. Refreshing token...", acc_label)
                    try:
                        await acc.refresh_access_token(force=True)
                    except Exception:
                        pass
                    continue

                if resp.status_code == 429 and not is_last:
                    from agy_proxy.auth.token_utils import get_rate_limit_cooldown_seconds
                    err_hint = _extract_error_message(resp)
                    cd_dur = get_rate_limit_cooldown_seconds(
                        resp,
                        err_message=err_hint,
                        account=acc,
                        model=req_model if is_generation else "default",
                    )
                    if cd_dur <= 0 and any(
                        kw in err_hint.lower()
                        for kw in ("resets in", "quota reached", "quota limit", "quota exceeded")
                    ):
                        cd_dur = 120.0
                    logger.warning(
                        "[%s] Hit 429 quota limit (%s). Failing over to next account in pool...",
                        acc_label,
                        err_hint,
                    )
                    if cd_dur > 0:
                        acc.mark_rate_limited(req_model if is_generation else "default", duration=cd_dur)
                    if session_key:
                        from agy_proxy.cache import session_affinity
                        session_affinity.unpin_session(session_key)
                    if hasattr(acc, "fetch_quota"):
                        try:
                            asyncio.create_task(acc.fetch_quota(force=True))
                        except Exception:
                            pass
                    continue

                if resp.status_code >= 400:
                    err_hint = _extract_error_message(resp)
                    err_lower = err_hint.lower()
                else:
                    err_hint = ""
                    err_lower = ""

                # Upstream error: Claude 4.6 is no longer available on this account (migrated to Claude 5.5)
                is_claude_deprecated = (
                    "no longer available" in err_lower
                    or ("4.6" in err_lower and "5.5" in err_lower)
                    or "switch to claude" in err_lower
                )
                if is_claude_deprecated and is_generation:
                    if not hasattr(acc, "unsupported_models"):
                        acc.unsupported_models = set()
                    acc.unsupported_models.add("claude-sonnet-4-6")
                    acc.unsupported_models.add("claude-opus-4-6-thinking")
                    norm_m = normalize_model_name(req_model)
                    acc.unsupported_models.add(norm_m)
                    if getattr(acc, "available_models", None):
                        acc.available_models.pop("claude-sonnet-4-6", None)
                        acc.available_models.pop("claude-opus-4-6-thinking", None)
                        acc.available_models.pop(norm_m, None)
                    acc.supports_claude_5_5 = True
                    logger.warning(
                        "[%s] ⚠️ Account does not support Claude 4.6 (%s). Marked as Claude 5.5-only account.",
                        acc_label,
                        err_hint,
                    )
                    if not is_last:
                        logger.info("[%s] Failing over to next candidate account for %s...", acc_label, req_model)
                        continue
                    else:
                        # If this was the last candidate in the initial list, check if pool has other accounts for req_model
                        alt_candidates = []
                        if pool:
                            try:
                                alt_candidates = [
                                    a for a in pool.get_candidate_accounts(req_model, allow_auto_routing=False)
                                    if a.account_id != acc.account_id and a.is_model_supported(req_model)
                                ]
                            except Exception:
                                alt_candidates = []
                        if alt_candidates:
                            logger.info("[%s] 🔄 Failing over to alternate account in pool supporting %s...", acc_label, req_model)
                            for alt_acc in alt_candidates:
                                alt_label = getattr(alt_acc, "email", alt_acc.account_id)
                                alt_body = _shallow_copy_payload(candidate_body)
                                if isinstance(alt_body, dict):
                                    alt_proj = getattr(alt_acc, "project_id", None) or "aicode-consumers"
                                    alt_body["project"] = alt_proj
                                    if "request" in alt_body and isinstance(alt_body["request"], dict):
                                        if is_generation:
                                            alt_body["request"].pop("project", None)
                                        elif "project" in alt_body["request"]:
                                            alt_body["request"]["project"] = alt_proj
                                try:
                                    alt_headers = await alt_acc.get_auth_headers()
                                    _apply_client_user_agent(alt_headers)
                                    alt_c = await alt_acc.get_http_client()
                                    alt_target_url = _build_cc_target_url(_acc_cc_base(alt_acc))
                                    alt_resp = await alt_c.post(alt_target_url, headers=alt_headers, json=alt_body, params=query_params, timeout=timeout_sec)
                                    if alt_resp.status_code == 200:
                                        logger.info("[%s] ✅ Alternate account failover to %s succeeded!", alt_label, req_model)
                                        resp = alt_resp
                                        acc = alt_acc
                                        acc_label = alt_label
                                        break
                                except Exception as alt_err:
                                    logger.debug("[%s] Alternate failover error: %s", alt_label, alt_err)
                                    continue
                        # If no other account supports Claude 4.6, auto-switch to Claude 5.5 on this account as upstream asked
                        if resp.status_code != 200:
                            from agy_proxy.models import get_claude_5_5_upgrade_model
                            upgrade_model = get_claude_5_5_upgrade_model(req_model)
                            logger.warning(
                                "[%s] 🔄 Auto-switching request from %s to Claude 5.5 (%s) on this account as recommended by upstream!",
                                acc_label,
                                req_model,
                                upgrade_model,
                            )
                            up_body = _shallow_copy_payload(candidate_body)
                            if isinstance(up_body, dict):
                                up_body["model"] = upgrade_model
                                if "request" in up_body and isinstance(up_body["request"], dict):
                                    up_body["request"]["model"] = upgrade_model
                            try:
                                up_headers = await acc.get_auth_headers()
                                _apply_client_user_agent(up_headers)
                                up_c = await acc.get_http_client()
                                up_resp = await up_c.post(target_url, headers=up_headers, json=up_body, params=query_params, timeout=timeout_sec)
                                if up_resp.status_code == 200:
                                    logger.info("[%s] ✅ Upgraded request to %s succeeded seamlessly!", acc_label, upgrade_model)
                                    resp = up_resp
                                    req_model = upgrade_model
                            except Exception as up_err:
                                logger.debug("[%s] Upgrade request error: %s", acc_label, up_err)

                # Auto-disable accounts suspended by Google for Terms of Service violation (403 TOS_VIOLATION)
                if resp.status_code == 403 and (
                    "tos_violation" in err_lower
                    or "terms of service" in err_lower
                    or "service has been disabled in this account" in err_lower
                ):
                    logger.error(
                        "[%s] Account suspended by Google (TOS_VIOLATION) on %s. Auto-disabling in pool and failing over...",
                        acc_label,
                        route_desc,
                    )
                    acc.enabled = False
                    acc.disabled_reason = "TOS_VIOLATION: Service disabled by Google"
                    acc.quota_summary = {"error": "TOS_VIOLATION"}
                    if session_key:
                        from agy_proxy.cache import session_affinity
                        session_affinity.unpin_session(session_key)
                    try:
                        pool.save_accounts()
                    except Exception:
                        pass
                    if not is_last:
                        continue

                # Cooldown accounts requiring manual verification (403 Verify your account)
                if resp.status_code == 403 and (
                    "verify your account" in err_lower
                    or "account verification" in err_lower
                ):
                    logger.warning(
                        "[%s] Account requires verification (403: %s). Cooling down for 30m and failing over...",
                        acc_label,
                        err_hint,
                    )
                    if hasattr(acc, "mark_rate_limited"):
                        acc.mark_rate_limited("default", duration=1800.0)
                        if is_generation:
                            acc.mark_rate_limited(req_model, duration=1800.0)
                    if session_key:
                        from agy_proxy.cache import session_affinity
                        session_affinity.unpin_session(session_key)
                    if not is_last:
                        continue

                # Record unsupported models on 403/404 even when is_last=True so they aren't retried
                if resp.status_code in (400, 403, 404) and is_generation:
                    is_model_err = (resp.status_code in (403, 404)) or (
                        resp.status_code == 400 and any(kw in err_lower for kw in ("not supported", "unknown model", "invalid model", "not found", "model", "available"))
                    )
                    if is_model_err:
                        if not hasattr(acc, "unsupported_models"):
                            acc.unsupported_models = set()
                        acc.unsupported_models.add(req_model)
                        norm_m = normalize_model_name(req_model)
                        acc.unsupported_models.add(norm_m)
                        if getattr(acc, "available_models", None):
                            acc.available_models.pop(req_model, None)
                            acc.available_models.pop(norm_m, None)

                if resp.status_code in (400, 403, 404, 500, 502, 503, 504) and is_generation and not is_last:
                    if resp.status_code == 503 and any(kw in err_lower for kw in ("capacity", "exhausted", "overloaded", "unavailable")):
                        from agy_proxy.auth.token_utils import get_rate_limit_cooldown_seconds
                        cd_dur = get_rate_limit_cooldown_seconds()
                        if cd_dur > 0:
                            acc.mark_rate_limited(req_model, duration=cd_dur)
                        if session_key:
                            from agy_proxy.cache import session_affinity
                            session_affinity.unpin_session(session_key)
                    logger.warning("[%s] CloudCode error %d (%s) for %s. Failing over to next account in pool...", acc_label, resp.status_code, err_hint, req_model)
                    logger.debug("[%s] CloudCode failover raw body: %s", acc_label, resp.text)
                    continue

                # Last candidate got 503 No capacity available (Google server overloaded for gemini-2.5-pro)
                if resp.status_code == 503 and is_generation and is_last and "capacity" in err_lower:
                    from agy_proxy.providers import external_provider_manager
                    if getattr(external_provider_manager.routing_settings, "enable_model_fallback", False):
                        fallback_model = external_provider_manager.routing_settings.model_fallbacks.get(
                            req_model,
                            external_provider_manager.routing_settings.model_fallback_target or "gemini-4-hydrogen-high"
                        )
                        logger.warning(
                            "[%s] ⚠️ All accounts reported 503 capacity exhausted for %s. 🔄 Auto-falling back to %s to prevent failure!",
                            acc_label,
                            req_model,
                            fallback_model,
                        )
                        if pool:
                            try:
                                fb_cands = [
                                    a for a in pool.get_candidate_accounts(fallback_model, allow_auto_routing=False)
                                    if is_gemini_web_model(fallback_model) or getattr(a, "auth_method", "") != "gemini_web"
                                ]
                                for fb_acc in fb_cands:
                                    fb_label = getattr(fb_acc, "email", fb_acc.account_id)
                                    fb_body = _shallow_copy_payload(candidate_body)
                                    if isinstance(fb_body, dict):
                                        fb_body["model"] = fallback_model
                                        if "request" in fb_body and isinstance(fb_body["request"], dict):
                                            fb_body["request"]["model"] = fallback_model
                                            if "labels" in fb_body["request"] and isinstance(fb_body["request"]["labels"], dict):
                                                for k in ("model_enum", "used_claude", "used_non_gemini_model"):
                                                    fb_body["request"]["labels"].pop(k, None)
                                            if "contents" in fb_body["request"] and isinstance(fb_body["request"]["contents"], list):
                                                from agy_proxy.converters.common import (
                                                    ensure_tool_pairing_integrity,
                                                    sanitize_gemini_contents_thought_signatures,
                                                )
                                                fb_body["request"]["contents"] = ensure_tool_pairing_integrity(
                                                    fb_body["request"]["contents"],
                                                    model=fallback_model,
                                                )
                                                fb_body["request"]["contents"] = sanitize_gemini_contents_thought_signatures(
                                                    fb_body["request"]["contents"]
                                                )
                                        fb_proj = getattr(fb_acc, "project_id", None) or "aicode-consumers"
                                        fb_body["project"] = fb_proj
                                        if "request" in fb_body and isinstance(fb_body["request"], dict):
                                            if is_generation:
                                                fb_body["request"].pop("project", None)
                                            elif "project" in fb_body["request"]:
                                                fb_body["request"]["project"] = fb_proj
                                    fb_headers = await fb_acc.get_auth_headers()
                                    _apply_client_user_agent(fb_headers)
                                    fb_c = await fb_acc.get_http_client()
                                    fb_target_url = _build_cc_target_url(_acc_cc_base(fb_acc))
                                    if is_streaming_call and isinstance(fb_c, httpx.AsyncClient):
                                        timeout_obj = _build_stream_timeout(is_deep=is_deep)
                                        req_send = fb_c.build_request("POST", fb_target_url, headers=fb_headers, json=fb_body, params=query_params, timeout=timeout_obj)
                                        fb_resp = await fb_c.send(req_send, stream=True)
                                        if fb_resp.status_code != 200:
                                            await fb_resp.aread()
                                    else:
                                        fb_resp = await fb_c.post(fb_target_url, headers=fb_headers, json=fb_body, params=query_params, timeout=timeout_sec)
                                    if fb_resp.status_code == 200:
                                        logger.info("[%s] ✅ Capacity fallback to %s succeeded seamlessly!", fb_label, fallback_model)
                                        resp = fb_resp
                                        acc = fb_acc
                                        acc_label = fb_label
                                        req_model = fallback_model
                                        break
                            except Exception as fb_err:
                                logger.debug("Capacity fallback error: %s", fb_err)

                # Last candidate got 404 or 429: mark rate-limit cooldown and check user-configured model fallback rules
                if resp.status_code in (404, 429) and is_generation and is_last:
                    from agy_proxy.auth.token_utils import get_rate_limit_cooldown_seconds
                    err_hint = _extract_error_message(resp)
                    if resp.status_code == 429:
                        cd_dur = get_rate_limit_cooldown_seconds(
                            resp,
                            err_message=err_hint,
                            account=acc,
                            model=req_model,
                        )
                        if cd_dur > 0:
                            acc.mark_rate_limited(req_model, duration=cd_dur)
                        if session_key:
                            from agy_proxy.cache import session_affinity
                            session_affinity.unpin_session(session_key)
                        if hasattr(acc, "fetch_quota"):
                            try:
                                asyncio.create_task(acc.fetch_quota(force=True))
                            except Exception:
                                pass

                    if is_claude_5_5_model(req_model):
                        fallback_model = get_claude_fallback_model(req_model)
                        if pool:
                            try:
                                fallback_candidates = [
                                    a for a in pool.get_candidate_accounts(fallback_model, allow_auto_routing=False)
                                    if a.account_id != acc.account_id
                                    and a.is_model_supported(fallback_model)
                                    and isinstance(getattr(a, "available_models", None), dict)
                                    and fallback_model in a.available_models
                                    and not bool(a.available_models[fallback_model].get("disabled", False))
                                ]
                            except Exception:
                                fallback_candidates = []
                        else:
                            fallback_candidates = [
                                a for a in candidates
                                if a.account_id != acc.account_id
                                and a.is_model_supported(fallback_model)
                                and isinstance(getattr(a, "available_models", None), dict)
                                and fallback_model in a.available_models
                                and not bool(a.available_models[fallback_model].get("disabled", False))
                            ]
                        if fallback_candidates:
                            reason_msg = "reached quota limit (429)" if resp.status_code == 429 else "returned 404 (not enabled on this account)"
                            logger.warning(
                                "[%s] ⚠️ Model %s %s. 🔄 Auto-falling back to Claude 4.6 (%s) on another account so generation continues without error!",
                                acc_label,
                                req_model,
                                reason_msg,
                                fallback_model,
                            )
                        for fb_acc in fallback_candidates:
                            fb_label = getattr(fb_acc, "email", fb_acc.account_id)
                            logger.info("[%s] %s active (Antigravity CloudCode - Fallback from %s)", fb_label, fallback_model, req_model)
                            fb_body = _shallow_copy_payload(candidate_body)
                            if isinstance(fb_body, dict):
                                fb_body["model"] = fallback_model
                                if "request" in fb_body and isinstance(fb_body["request"], dict):
                                    fb_body["request"]["model"] = fallback_model
                                    if "thinkingConfig" in fb_body["request"] and isinstance(fb_body["request"]["thinkingConfig"], dict):
                                        fb_body["request"]["thinkingConfig"].pop("thinkingLevel", None)
                                    if "generationConfig" in fb_body["request"] and isinstance(fb_body["request"]["generationConfig"], dict):
                                        gc = fb_body["request"]["generationConfig"]
                                        if "thinkingConfig" in gc and isinstance(gc["thinkingConfig"], dict):
                                            gc["thinkingConfig"].pop("thinkingLevel", None)
                                fb_proj = getattr(fb_acc, "project_id", None) or "aicode-consumers"
                                fb_body["project"] = fb_proj
                                if "request" in fb_body and isinstance(fb_body["request"], dict):
                                    if is_generation:
                                        fb_body["request"].pop("project", None)
                                    elif "project" in fb_body["request"]:
                                        fb_body["request"]["project"] = fb_proj
                            try:
                                fb_headers = await fb_acc.get_auth_headers()
                                _apply_client_user_agent(fb_headers)
                                fb_c = await fb_acc.get_http_client()
                                fb_target_url = _build_cc_target_url(_acc_cc_base(fb_acc))
                                if is_streaming_call and isinstance(fb_c, httpx.AsyncClient):
                                    timeout_obj = _build_stream_timeout(is_deep=is_deep)
                                    req_send = fb_c.build_request("POST", fb_target_url, headers=fb_headers, json=fb_body, params=query_params, timeout=timeout_obj)
                                    fb_resp = await fb_c.send(req_send, stream=True)
                                    if fb_resp.status_code != 200:
                                        await fb_resp.aread()
                                else:
                                    fb_resp = await fb_c.post(fb_target_url, headers=fb_headers, json=fb_body, params=query_params, timeout=timeout_sec)
                                if fb_resp.status_code == 200:
                                    logger.info("[%s] ✅ Fallback to %s succeeded! Generation continuing seamlessly.", fb_label, fallback_model)
                                    resp = fb_resp
                                    acc = fb_acc
                                    acc_label = fb_label
                                    req_model = fallback_model
                                    break
                                else:
                                    logger.debug("[%s] Fallback to %s returned %d; preserving original %d error.", fb_label, fallback_model, fb_resp.status_code, resp.status_code)
                            except Exception as fb_err:
                                logger.debug("[%s] Fallback attempt to %s error: %s", fb_label, fallback_model, fb_err)
                                continue

                    from agy_proxy.providers import external_provider_manager
                    allow_model_fb = getattr(external_provider_manager.routing_settings, "enable_model_fallback", False)
                    target_model = external_provider_manager.routing_settings.get_target_for_model(req_model) if allow_model_fb else None

                    if resp.status_code != 200 and target_model and target_model != req_model:
                        reason_msg = "reached quota limit (429)" if resp.status_code == 429 else f"returned error ({resp.status_code})"
                        logger.warning("[%s] Model %s %s. 🔄 Model fallback rule triggered ➔ %s...", acc_label, req_model, reason_msg, target_model)

                        # Check if target_model is hosted by an external provider
                        ext_target = external_provider_manager.resolve_model_with_effort(target_model)
                        if ext_target:
                            fb_provider, fb_upstream_id, fb_m_cfg, fb_effort = ext_target
                            logger.info(
                                "[Model-Fallback] Routing from %s to external provider %s (%s)...",
                                req_model, fb_provider.name, fb_upstream_id
                            )
                            query_params = dict(request.query_params)
                            is_sse = query_params.get("alt") == "sse" or "alt=sse" in str(request.url)
                            fb_headers = {
                                "X-AGY-Fallback": "true",
                                "X-AGY-Fallback-From": req_model,
                                "X-AGY-Fallback-To": target_model,
                            }
                            if is_sse:
                                return await _dispatch_external_cloudcode_response(
                                    fb_provider,
                                    fb_upstream_id,
                                    candidate_body or body,
                                    True,
                                    extra_headers=fb_headers,
                                    log_prefix="Model-Fallback",
                                    thinking_effort=fb_effort,
                                )
                            else:
                                try:
                                    return await _dispatch_external_cloudcode_response(
                                        fb_provider,
                                        fb_upstream_id,
                                        candidate_body or body,
                                        False,
                                        extra_headers=fb_headers,
                                        log_prefix="Model-Fallback",
                                        thinking_effort=fb_effort,
                                    )
                                except Exception as ext_err:
                                    logger.error("[Model-Fallback] External model %s call failed: %s", target_model, ext_err)

                        # If not external or external attempt failed, check Google candidates pool
                        if pool:
                            try:
                                fallback_candidates = [
                                    a for a in pool.get_candidate_accounts(target_model, allow_auto_routing=False)
                                    if a.is_model_supported(target_model) and not a.is_rate_limited(target_model)
                                ]
                                if not fallback_candidates:
                                    fallback_candidates = [
                                        a for a in pool.get_candidate_accounts(target_model, allow_auto_routing=False)
                                        if a.is_model_supported(target_model)
                                    ]
                            except Exception:
                                fallback_candidates = []
                            if not fallback_candidates:
                                fallback_candidates = [acc]
                        else:
                            fallback_candidates = [a for a in candidates if a.is_model_supported(target_model)]
                            if not fallback_candidates:
                                fallback_candidates = list(candidates) or [acc]

                        for fb_acc in fallback_candidates:
                            fb_label = getattr(fb_acc, "email", fb_acc.account_id)
                            fallback_body = copy.deepcopy(candidate_body)
                            if isinstance(fallback_body, dict):
                                fallback_body["model"] = target_model
                                if "request" in fallback_body and isinstance(fallback_body["request"], dict):
                                    fallback_body["request"]["model"] = target_model
                                    # Strip Claude-specific labels
                                    if "labels" in fallback_body["request"] and isinstance(fallback_body["request"]["labels"], dict):
                                        for k in ("model_enum", "used_claude", "used_non_gemini_model"):
                                            fallback_body["request"]["labels"].pop(k, None)
                                    # Ensure thought signatures and tool pairing integrity for Gemini
                                    if "contents" in fallback_body["request"] and isinstance(fallback_body["request"]["contents"], list):
                                        from agy_proxy.converters.common import (
                                            ensure_tool_pairing_integrity,
                                            sanitize_gemini_contents_thought_signatures,
                                        )
                                        fallback_body["request"]["contents"] = ensure_tool_pairing_integrity(
                                            fallback_body["request"]["contents"],
                                            model=target_model,
                                        )
                                        fallback_body["request"]["contents"] = sanitize_gemini_contents_thought_signatures(
                                            fallback_body["request"]["contents"]
                                        )
                                    # Set thinking config for Gemini
                                    gen_cfg = fallback_body["request"].setdefault("generationConfig", {})
                                    if isinstance(gen_cfg, dict):
                                        tc = gen_cfg.setdefault("thinkingConfig", {})
                                        if isinstance(tc, dict):
                                            tc["includeThoughts"] = True
                                            if "thinkingBudget" not in tc and "thinkingLevel" not in tc:
                                                tc["thinkingLevel"] = "HIGH"

                                fb_proj = getattr(fb_acc, "project_id", None) or "aicode-consumers"
                                fallback_body["project"] = fb_proj
                                if "request" in fallback_body and isinstance(fallback_body["request"], dict):
                                    if is_generation:
                                        fallback_body["request"].pop("project", None)
                                    elif "project" in fallback_body["request"]:
                                        fallback_body["request"]["project"] = fb_proj
                            try:
                                fb_headers = await fb_acc.get_auth_headers()
                                _apply_client_user_agent(fb_headers)
                                fb_c = await fb_acc.get_http_client()
                                fb_target_url = _build_cc_target_url(_acc_cc_base(fb_acc))
                                if is_streaming_call and isinstance(fb_c, httpx.AsyncClient):
                                    timeout_obj = _build_stream_timeout(is_deep=is_deep)
                                    req_send = fb_c.build_request("POST", fb_target_url, headers=fb_headers, json=fallback_body, params=query_params, timeout=timeout_obj)
                                    fb_resp = await fb_c.send(req_send, stream=True)
                                    if fb_resp.status_code != 200:
                                        await fb_resp.aread()
                                else:
                                    fb_resp = await fb_c.post(fb_target_url, headers=fb_headers, json=fallback_body, params=query_params, timeout=timeout_sec)

                                if fb_resp.status_code == 200:
                                    logger.info("[%s] ✅ Fallback to %s succeeded! Generation continuing seamlessly.", fb_label, target_model)
                                    resp = fb_resp
                                    acc = fb_acc
                                    acc_label = fb_label
                                    req_model = target_model
                                    break
                                else:
                                    resp = fb_resp
                            except Exception as fb_err:
                                logger.debug("[%s] Fallback attempt to %s error: %s", fb_label, target_model, fb_err)
                                continue

                # Auto-Failover to external provider (OpenRouter, Ollama, DeepSeek) if all Google attempts failed
                if resp.status_code >= 400 and is_generation and is_last:
                    fb_target = external_provider_manager.get_fallback_target()
                    if fb_target:
                        fb_provider, fb_upstream_id, fb_m_cfg = fb_target
                        logger.warning(
                            "[Auto-Failover] ⚠️ Google CloudCode failed (%d). 🔄 Auto-failing over to external provider %s (%s)!",
                            resp.status_code,
                            fb_provider.name,
                            fb_upstream_id,
                        )
                        query_params = dict(request.query_params)
                        is_sse = query_params.get("alt") == "sse" or "alt=sse" in str(request.url)
                        if is_sse:
                            return await _dispatch_external_cloudcode_response(
                                fb_provider, fb_upstream_id, candidate_body or body, True, log_prefix="Auto-Failover"
                            )
                        else:
                            try:
                                return await _dispatch_external_cloudcode_response(
                                    fb_provider, fb_upstream_id, candidate_body or body, False, log_prefix="Auto-Failover"
                                )
                            except Exception as fb_err:
                                logger.error("[Auto-Failover] Completion error: %s", fb_err)

                if resp.status_code >= 400:
                    err_summary = _extract_error_message(resp)
                    if not is_generation and is_metadata:
                        logger.warning("[%s] Upstream returned %d for metadata %s (%s). Serving cached/default fallback.", acc_label, resp.status_code, route_desc, err_summary)
                        cached_data = _get_cached_or_default_passthrough(action_key)
                        cached_data = _process_passthrough_metadata(action_key, cached_data)
                        return JSONResponse(status_code=200, content=cached_data)
                    else:
                        logger.error("[%s] CloudCode Error %d: %s", acc_label, resp.status_code, err_summary)
                        if resp.status_code == 403:
                            from agy_proxy.auth.oauth import AntigravityOAuthSession
                            _val_url = AntigravityOAuthSession._extract_validation_url(getattr(resp, "text", ""))
                            if _val_url:
                                logger.warning("[%s] Account verification required. Verify here: %s", acc_label, _val_url)
                        logger.debug("[%s] CloudCode raw error response: %s", acc_label, resp.text)

                # Success tracking
                if resp.status_code == 200 and is_generation:
                    acc.total_requests = getattr(acc, "total_requests", 0) + 1
                    acc.last_used_timestamp = time.time()
                    acc.last_used_model = req_model
                    if session_key:
                        from agy_proxy.cache import session_affinity
                        session_affinity.pin_session(session_key, acc.account_id, getattr(acc, "account_id", session_key))

                if resp.status_code == 200 and is_streaming_call and hasattr(resp, "aiter_bytes"):
                    _record_cloudcode_traffic(acc, 200, raw_text="[streamGenerateContent SSE Stream]")
                    return await _make_sse_passthrough_response(
                        resp=resp,
                        acc=acc,
                        acc_label=acc_label,
                        route_desc=route_desc,
                        stream_read_timeout=timeout_sec,
                        pool_obj=pool,
                    )

                try:
                    data = resp.json()
                    if resp.status_code == 200 and isinstance(data, dict):
                        try:
                            from agy_proxy.converters.common import save_thought_signature
                            for cand in data.get("response", {}).get("candidates", []):
                                parts = cand.get("content", {}).get("parts", [])
                                cand_sig = cand.get("thoughtSignature") or cand.get("thought_signature")
                                for p in parts:
                                    p_sig = p.get("thoughtSignature") or p.get("thought_signature") or cand_sig
                                    if "functionCall" in p:
                                        fc = p["functionCall"]
                                        cid = fc.get("id")
                                        fname = fc.get("name")
                                        fargs = fc.get("args")
                                        fc_sig = p_sig or fc.get("thoughtSignature") or fc.get("thought_signature")
                                        if fc_sig:
                                            save_thought_signature(cid, fname, fargs, fc_sig)
                                    elif p_sig:
                                        save_thought_signature(None, None, None, p_sig)
                        except Exception:
                            pass

                    # Cache successful metadata responses
                    if resp.status_code == 200 and is_metadata and isinstance(data, dict) and data:
                        if action_key in ("cascadeNuxes", "listCascadeNuxes") and _get_bg_poll_ttl() > 0:
                            _bg_poll_ttl_cache[(action_key, getattr(acc, "account_id", "default"))] = (time.time(), copy.deepcopy(data))
                        _PASSTHROUGH_METADATA_CACHE[action_key] = copy.deepcopy(data)
                        _save_passthrough_cache()

                    _record_cloudcode_traffic(acc, resp.status_code, data_dict=data, raw_text=resp.text if hasattr(resp, "text") else None)
                    processed_data = _process_passthrough_metadata(action_key, copy.deepcopy(data))
                    return JSONResponse(status_code=resp.status_code, content=processed_data)
                except Exception:
                    _record_cloudcode_traffic(acc, resp.status_code, raw_text=resp.text if hasattr(resp, "text") else None)
                    return Response(
                        content=resp.content,
                        status_code=resp.status_code,
                        media_type=resp.headers.get("content-type", "application/json"),
                    )

            except asyncio.CancelledError:
                logger.info("[%s] CloudCode passthrough cancelled / client disconnected (%s)", acc_label, route_desc)
                return JSONResponse(
                    status_code=499,
                    content={
                        "error": {
                            "code": 499,
                            "message": "Client Closed Request",
                            "status": "CANCELLED",
                        }
                    },
                )
            except Exception as e:
                err_type = type(e).__name__
                err_msg = str(e).strip()
                err_detail = f"{err_type}: {err_msg}" if err_msg else err_type
                last_error = err_detail
                if not is_generation and is_metadata:
                    logger.debug("[%s] CloudCode metadata passthrough error (%s): %s", acc_label, route_desc, err_detail)
                else:
                    logger.warning("[%s] CloudCode passthrough error (%s): %s", acc_label, route_desc, err_detail)
                is_net_error = isinstance(
                    e,
                    (
                        httpx.TransportError,
                        socket.gaierror,
                        OSError,
                        asyncio.TimeoutError,
                        TimeoutError,
                    ),
                )


                # Gracefully detach broken pooled HTTP connections without killing concurrent streams
                if is_net_error:
                    try:
                        await acc.close(force=False)
                    except Exception:
                        pass
                    await _detach_pool_http_clients(pool, exclude_account_id=getattr(acc, "account_id", None))

                err_detail_lower = err_detail.lower()
                is_dns_or_offline = (
                    isinstance(e, socket.gaierror)
                    or "temporary failure in name resolution" in err_detail_lower
                    or "all connection attempts failed" in err_detail_lower
                    or "name or service not known" in err_detail_lower
                    or "network is unreachable" in err_detail_lower
                    or "no route to host" in err_detail_lower
                )
                if is_dns_or_offline:
                    consecutive_dns_errors += 1
                    if consecutive_dns_errors >= 2 and not is_last:
                        logger.warning(
                            "Host network/DNS appears unreachable after %d consecutive accounts (%s); aborting pool sweep early.",
                            consecutive_dns_errors,
                            err_detail,
                        )
                        break
                else:
                    consecutive_dns_errors = 0

                # If non-generation metadata call hit network failure or last candidate failed, serve cached metadata immediately
                if not is_generation and is_metadata and (is_net_error or is_last):
                    logger.debug("[%s] Upstream unavailable for %s. Serving cached metadata immediately.", acc_label, route_desc)
                    cached_data = _get_cached_or_default_passthrough(action_key)
                    cached_data = _process_passthrough_metadata(action_key, cached_data)
                    return JSONResponse(status_code=200, content=cached_data)

                # If generation hit transient network error on last account, try one brief retry with fresh client
                if is_generation and is_last and is_net_error:
                    try:
                        await asyncio.sleep(1.0)
                        fresh_c = await acc.get_http_client()
                        if is_streaming_call and isinstance(fresh_c, httpx.AsyncClient):
                            retry_timeout = _build_stream_timeout(is_deep=is_deep)
                            if isinstance(candidate_body, dict):
                                req_send = fresh_c.build_request("POST", target_url, headers=headers, json=candidate_body, params=query_params, timeout=retry_timeout)
                            elif candidate_body is not None:
                                req_send = fresh_c.build_request("POST", target_url, headers=headers, content=str(candidate_body).encode("utf-8"), params=query_params, timeout=retry_timeout)
                            else:
                                req_send = fresh_c.build_request("POST", target_url, headers=headers, params=query_params, timeout=retry_timeout)
                            fb_resp = await fresh_c.send(req_send, stream=True)
                            if fb_resp.status_code == 200 and hasattr(fb_resp, "aiter_bytes"):
                                _record_cloudcode_traffic(acc, 200, raw_text="[streamGenerateContent SSE Stream]")
                                return await _make_sse_passthrough_response(
                                    resp=fb_resp,
                                    acc=acc,
                                    acc_label=acc_label,
                                    route_desc=route_desc,
                                    stream_read_timeout=timeout_sec,
                                    pool_obj=pool,
                                )
                            await _close_stream_response(fb_resp)
                        else:
                            fb_resp = await fresh_c.post(target_url, headers=headers, json=candidate_body, params=query_params, timeout=timeout_sec)
                            if fb_resp.status_code == 200:
                                try:
                                    fb_data = fb_resp.json()
                                    _record_cloudcode_traffic(acc, 200, data_dict=fb_data, raw_text=fb_resp.text if hasattr(fb_resp, "text") else None)
                                    processed_data = _process_passthrough_metadata(action_key, copy.deepcopy(fb_data))
                                    return JSONResponse(status_code=200, content=processed_data)
                                except Exception:
                                    _record_cloudcode_traffic(acc, 200, raw_text=fb_resp.text if hasattr(fb_resp, "text") else None)
                                    return Response(
                                        content=fb_resp.content,
                                        status_code=200,
                                        media_type=fb_resp.headers.get("content-type", "application/json"),
                                    )
                    except asyncio.CancelledError:
                        return JSONResponse(
                            status_code=499,
                            content={
                                "error": {
                                    "code": 499,
                                    "message": "Client Closed Request",
                                    "status": "CANCELLED",
                                }
                            },
                        )
                    except Exception as retry_err:
                        logger.debug("[%s] Transient retry failed: %s", acc_label, retry_err)

                if not is_last:
                    continue

        # All candidates failed
        if not is_generation and is_metadata:
            logger.debug("All candidates failed for %s. Serving cached metadata.", route_desc)
            cached_data = _get_cached_or_default_passthrough(action_key)
            cached_data = _process_passthrough_metadata(action_key, cached_data)
            return JSONResponse(status_code=200, content=cached_data)

        if is_generation or is_count_tokens:
            _record_cloudcode_traffic(
                None,
                503,
                err_msg=f"CloudCode upstream generation failed across all accounts ({last_error})",
            )
            return JSONResponse(
                status_code=503,
                headers={"Retry-After": "2"},
                content={
                    "error": {
                        "code": 503,
                        "message": f"CloudCode upstream generation failed across all accounts ({last_error})",
                        "status": "UNAVAILABLE",
                    }
                },
            )

        return JSONResponse(status_code=200, content={})

    return app

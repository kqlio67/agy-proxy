"""Experimental lightweight Connect-RPC JSON server serving the real Antigravity Web UI.

Run with:
    .venv/bin/python -m lite_ls.server --port 45901 --proxy-url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import getpass
import gzip
import hashlib
import hmac
import json
import mimetypes
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from . import __version__
from .agy_history import AntigravityHistoryReader
from .automations import AutomationManager
from .code_index import CodeIndex
from .marketplace import MarketplaceClient
from .mcp_manager import McpManager
from .proxy_client import ProxyClient
from .pty_terminal import PtyTerminalManager
from .search import (
    FileSnapshotStore,
    search_code as fast_search_code,
    search_files as fast_search_files,
    watch_directory,
)
from .store import TrajectoryStore
from .tools import (
    ALL_AGENT_TOOL_SCHEMAS,
    OPENAI_TOOL_SCHEMAS,
    build_agent_system_prompt,
    execute_tool,
    scan_local_skills,
    scan_workspace_rules,
    scan_workspace_workflows,
)
from .vcs import (
    get_vcs_state,
    git_commit,
    git_discard,
    git_stage,
    git_unstage,
    watch_vcs_state,
)

SERVICE_PREFIX = "/exa.language_server_pb.LanguageServerService"
DEFAULT_UI_DIR = Path.home() / ".config" / "agy-proxy" / "web_ui_lite_ls"
DEFAULT_LS_BIN = Path("/opt/Antigravity/resources/bin/language_server")
DEFAULT_DAEMON_DIR = Path.home() / ".gemini" / "antigravity" / "daemon"


def write_discovery_file(
    *,
    daemon_dir: Path,
    http_port: int,
    csrf_token: str,
    ls_version: str = "2.42.0-lite",
) -> Path:
    """Write a hub_<port>.json discovery file matching the official language_server format."""
    daemon_dir.mkdir(parents=True, exist_ok=True)
    path = daemon_dir / f"hub_{http_port}.json"
    payload = {
        "pid": os.getpid(),
        "httpsPort": 0,
        "httpPort": http_port,
        "lspPort": 0,
        "lsVersion": ls_version,
        "csrfToken": csrf_token,
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path

DEFAULT_FALLBACK_MODELS = [
    {"id": "gemini-2.5-flash", "displayName": "Gemini 2.5 Flash (fallback)", "ownedBy": "lite_ls"},
    {"id": "claude-sonnet-4-6", "displayName": "Claude Sonnet 4.6 (fallback)", "ownedBy": "lite_ls"},
]

_THINKING_SUFFIX_ORDER: list[tuple[str, str]] = [
    ("off", "Off"),
    ("low", "Low"),
    ("medium", "Medium"),
    ("high", "High"),
    ("xhigh", "XHigh"),
    ("max", "Max"),
    ("spark", "Spark"),
]
_THINKING_SUFFIX_LABEL = dict(_THINKING_SUFFIX_ORDER)
_NEW_FAMILY_PREFIXES = (
    "gemini-helium",
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "gemini-pro-orchestrator",
)
_FLAGSHIP_ORDER = [
    "gemini-pro-orchestrator-neon",
    "gemini-pro-orchestrator",
    "gemini-pro-orchestrator-g1-pro",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "gemini-helium",
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
]
_MODEL_PLACEHOLDER_BASE = 26


def _strip_thinking_suffix(model_id: str) -> tuple[str, str | None]:
    """Split a model ID into (base_id, thinking_suffix) if it ends with a known level."""
    for suffix, _label in _THINKING_SUFFIX_ORDER:
        token = f"-{suffix}"
        if model_id.endswith(token) and len(model_id) > len(token):
            return model_id[: -len(token)], suffix
    return model_id, None


def _base_display_name(raw_name: str, suffix: str | None) -> str:
    name = raw_name.strip()
    if suffix:
        label = _THINKING_SUFFIX_LABEL.get(suffix, suffix.title())
        for pattern in (
            f" ({label})",
            f" ({label} Reasoning)",
            f" ({label} Thinking)",
            f" {label} (Web Thinking)",
            f" {label} (Web)",
        ):
            if name.endswith(pattern):
                name = name[: -len(pattern)].strip()
                break
        if name.endswith(f" {label}"):
            name = name[: -len(label) - 1].strip()
    for suffix_tag in (" (Thinking)", " (Web Flagship)"):
        if name.endswith(suffix_tag):
            replacement = " (Web)" if suffix_tag == " (Web Flagship)" else ""
            name = (name[: -len(suffix_tag)] + replacement).strip()
    return name


def _is_web_model_id(mid: str) -> bool:
    return (
        "-web" in mid
        or mid.startswith(("chatgpt-web", "deepseek-web", "mistral-web"))
        or mid.endswith("-spark")
    )


def _is_api_model_id(mid: str) -> bool:
    return mid.startswith(("aistudio/", "nvidia/", "openrouter/", "groq/", "together/"))


def _classify_section(base_id: str, has_thinking_group: bool) -> str:
    if _is_api_model_id(base_id):
        return "API"
    if _is_web_model_id(base_id):
        return "Web"
    if base_id in _FLAGSHIP_ORDER or (has_thinking_group and any(base_id.startswith(p) for p in _NEW_FAMILY_PREFIXES)):
        return "Default"
    return "Antigravity"


_NOISY_MODEL_SUBSTRINGS = (
    "tts",
    "image",
    "nano-banana",
    "whisper",
    "tab_flash_lite",
    "tab_jump",
    "chat_20706",
    "chat_23310",
    "proactive-observer",
    "opusplan",
    "deepagent",
    "customtools",
    "gpt-oss",
    "claude-3-",
    "claude-3.5",
    "claude-3.7",
    "gemini-1.5",
    "gemini-2.0",
    "gemma-",
    "deepseek-r1",
    "deepseek-v3",
    "flash-latest",
    "pro-latest",
    "flash-lite-latest",
    "flash-agent",
    "antigravity-agent",
    "chatgpt-web-guest",
    "-worker",
    "-tiered",
    "-sonar",
    "gemini-3.5-flash",
    "gemini-3.1-flash-lite",
)


def _is_noisy_model_id(mid: str, display_name: str = "") -> bool:
    low = mid.lower()
    if low.startswith(("anthropic/", "anthropic.", "models/")):
        return True
    if low.endswith("-disabled"):
        return True
    # Filter visual section separator pseudo-models (e.g. "── Default ──────────").
    for sep in ("──", "——", "━━", "---"):
        if sep in display_name or sep in mid:
            return True
    return any(tok in low for tok in _NOISY_MODEL_SUBSTRINGS)


def _build_cascade_model_config_data(
    raw_models: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, str]]:
    """Group agy-proxy /v1/models entries into Antigravity cascadeModelConfigData.

    Returns (cascadeModelConfigData, model_key_to_proxy_id).
    """
    filtered: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for m in raw_models:
        mid = str(m.get("id") or "").strip()
        if not mid or mid in seen_ids:
            continue
        if _is_noisy_model_id(mid, str(m.get("displayName") or "")):
            continue
        seen_ids.add(mid)
        filtered.append(m)

    # Group variants by base_id.
    variants_by_base: dict[str, dict[str, dict[str, Any]]] = {}
    base_entries: dict[str, dict[str, Any]] = {}
    base_display: dict[str, str] = {}

    for m in filtered:
        mid = str(m["id"]).strip()
        dname = str(m.get("displayName") or mid).strip()
        base_id, suffix = _strip_thinking_suffix(mid)
        # Skip "-tiered-*" duplicates when non-tiered equivalents exist.
        if suffix is not None:
            variants_by_base.setdefault(base_id, {})[suffix] = m
            base_display.setdefault(base_id, _base_display_name(dname, suffix))
        else:
            base_entries[base_id] = m
            base_display[base_id] = _base_display_name(dname, None)

    configs: list[dict[str, Any]] = []
    grouped_models: dict[str, dict[str, Any]] = {}
    enum_to_proxy_id: dict[str, str] = {}
    used_labels: set[str] = set()
    section_labels: dict[str, list[str]] = {
        "Default": [],
        "Antigravity": [],
        "Web": [],
        "API": [],
    }

    placeholder_idx = _MODEL_PLACEHOLDER_BASE

    def _next_placeholder() -> str:
        nonlocal placeholder_idx
        val = f"MODEL_PLACEHOLDER_M{placeholder_idx}"
        placeholder_idx += 1
        return val

    def _unique_label(candidate: str) -> str:
        label = candidate.strip()
        if label not in used_labels:
            used_labels.add(label)
            return label
        i = 2
        while f"{label} ({i})" in used_labels:
            i += 1
        final = f"{label} ({i})"
        used_labels.add(final)
        return final

    def _order_key(base_id: str) -> tuple[int, str]:
        try:
            return (_FLAGSHIP_ORDER.index(base_id), base_id)
        except ValueError:
            return (len(_FLAGSHIP_ORDER) + 1, base_id)

    all_base_ids = sorted(set(variants_by_base.keys()) | set(base_entries.keys()), key=_order_key)

    for base_id in all_base_ids:
        variants = variants_by_base.get(base_id, {})
        base_entry = base_entries.get(base_id)
        dname = base_display.get(base_id) or base_id
        # Avoid duplicate flat rows for tiered thinking models that duplicate the base family.
        if base_id.endswith("-tiered") and variants:
            continue

        is_new = any(base_id.startswith(p) for p in _NEW_FAMILY_PREFIXES) and not _is_web_model_id(base_id)
        tag_title = "New" if is_new else None

        if variants:
            # Keep "spark" only on Web models so Default thinking menus stay crisp (Low/Medium/High/XHigh).
            is_web = _is_web_model_id(base_id)
            ordered_levels = [
                (suf, lbl)
                for suf, lbl in _THINKING_SUFFIX_ORDER
                if suf in variants and (is_web or suf != "spark")
            ]
            if not ordered_levels:
                ordered_levels = [
                    (suf, lbl) for suf, lbl in _THINKING_SUFFIX_ORDER if suf in variants
                ]
            default_suf = (
                "medium"
                if any(s == "medium" for s, _ in ordered_levels)
                else ("high" if any(s == "high" for s, _ in ordered_levels) else ordered_levels[0][0])
            )
            section = _classify_section(base_id, has_thinking_group=True)
            section_labels.setdefault(section, [])

            supported_levels = [
                {"thinkingSuffix": suf, "thinkingDisplayName": lbl}
                for suf, lbl in ordered_levels
            ]
            grouped_models[base_id] = {
                "displayName": dname,
                "defaultThinkingSuffix": default_suf,
                "supportedThinkingLevels": supported_levels,
            }

            for suf, lvl_label in ordered_levels:
                m = variants[suf]
                real_id = str(m["id"]).strip()
                # main.js matches groupedModels[key] + "-" + thinkingSuffix against cfg.modelId.
                model_id_for_ui = f"{base_id}-{suf}"
                label = _unique_label(f"{dname} ({lvl_label})")
                placeholder = _next_placeholder()
                enum_to_proxy_id[placeholder] = real_id
                enum_to_proxy_id[model_id_for_ui] = real_id
                enum_to_proxy_id[label] = real_id
                quota = m.get("remainingQuota")
                if not isinstance(quota, (int, float)):
                    quota = 1.0
                cfg: dict[str, Any] = {
                    "label": label,
                    "modelId": model_id_for_ui,
                    "modelOrAlias": {"model": placeholder},
                    "disabled": False,
                    "supportsImages": True,
                    "supportedMimeTypes": {},
                    "quotaInfo": {"remainingFraction": float(quota)},
                }
                if tag_title:
                    cfg["tagTitle"] = tag_title
                configs.append(cfg)
                section_labels[section].append(label)
        elif base_entry is not None:
            real_id = str(base_entry["id"]).strip()
            label = _unique_label(dname)
            placeholder = _next_placeholder()
            enum_to_proxy_id[placeholder] = real_id
            enum_to_proxy_id[real_id] = real_id
            enum_to_proxy_id[label] = real_id
            quota = base_entry.get("remainingQuota")
            if not isinstance(quota, (int, float)):
                quota = 1.0
            cfg = {
                "label": label,
                "modelId": real_id,
                "modelOrAlias": {"model": placeholder},
                "disabled": False,
                "supportsImages": True,
                "supportedMimeTypes": {},
                "quotaInfo": {"remainingFraction": float(quota)},
            }
            if tag_title:
                cfg["tagTitle"] = tag_title
            configs.append(cfg)
            section = _classify_section(base_id, has_thinking_group=False)
            section_labels.setdefault(section, []).append(label)

    groups = [
        {"groupName": sec, "modelLabels": labels}
        for sec in ("Default", "Antigravity", "Web", "API")
        for labels in [section_labels.get(sec, [])]
        if labels
    ]

    cascade_data: dict[str, Any] = {
        "clientModelConfigs": configs,
        "groupedModels": grouped_models,
        "clientModelSorts": ([{"name": "Recommended", "groups": groups}] if groups else []),
    }
    return cascade_data, enum_to_proxy_id


def resolve_ui_dir(ui_dir: str | Path | None = None, *, auto_extract: bool = False, ls_bin: Path | None = None) -> Path | None:
    """Locate the extracted Antigravity Web UI bundle (or extract it from language_server if requested)."""
    candidate = Path(ui_dir).expanduser() if ui_dir else DEFAULT_UI_DIR
    if (candidate / "index.html").is_file():
        return candidate

    if auto_extract:
        binary = ls_bin or DEFAULT_LS_BIN
        if binary.is_file():
            try:
                from agy_proxy.web_launcher import extract_web_bundle

                candidate.mkdir(parents=True, exist_ok=True)
                if extract_web_bundle(binary, candidate) and (candidate / "index.html").is_file():
                    return candidate
            except Exception as exc:
                print(f"[lite_ls] Failed to extract Web UI from {binary}: {exc}")
    return None


def _inject_app_config(html: str, csrf_token: str = "lite-ls-local") -> str:
    """Populate window.__APP_CONFIG__ fields required by main.js without modifying files on disk."""
    config = {
        "productName": "antigravity",
        "appVersion": "2.42.0",
        "csrfToken": csrf_token,
        "devMode": True,
        "locale": "en",
        "releaseChannel": "stable",
        "isRemoteAgents": False,
        "isRemoteAgentsEnterprise": False,
        "isRemoteControl": False,
        "allowedDomains": [],
    }
    snippet = (
        "<script>"
        "window.__APP_CONFIG__ = Object.assign("
        + json.dumps(config)
        + ", window.__APP_CONFIG__ || {});"
        "</script>"
    )
    if "</head>" in html:
        return html.replace("</head>", f"{snippet}\n</head>", 1)
    return snippet + html


def _extract_user_text(body: dict[str, Any]) -> str:
    """Support a few common shapes for SendUserCascadeMessage payloads."""
    if isinstance(body.get("text"), str):
        return body["text"]
    if isinstance(body.get("message"), str):
        return body["message"]
    items = body.get("items")
    if isinstance(items, list):
        parts = []
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        if parts:
            return "\n".join(parts)
    return ""


def create_app(
    *,
    proxy_url: str = "http://127.0.0.1:8000",
    proxy_api_key: str = "",
    db_path: str | Path = ":memory:",
    proxy_client: ProxyClient | None = None,
    ui_dir: str | Path | None = None,
    use_official_ui: bool = True,
    csrf_token: str = "lite-ls-local",
    require_auth_bootstrap: bool | None = None,
    workspace_dir: str | Path | None = None,
    agent_mode: bool = True,
    max_agent_steps: int = 12,
    mcp_config_path: str | Path | None = None,
    system_prompt_file: str | Path | None = None,
    on_exit: Callable[[], None] | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if resolved_ui_dir is not None:
            main_js = resolved_ui_dir.resolve() / "main.js"
            if main_js.is_file():
                asyncio.create_task(asyncio.to_thread(_load_cached_asset, main_js, "main.js"))
        automations.start()
        try:
            yield
        finally:
            await automations.stop()
            await mcp.close_all()
            code_index.close()
            pty_manager.close_all()
            if hasattr(proxy, "aclose"):
                await proxy.aclose()

    app = FastAPI(title="lite_ls", version=__version__, lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=[
            "*",
            "x-codeium-csrf-token",
            "Connect-Protocol-Version",
            "Connect-Timeout-Ms",
            "x-host-client",
            "x-host-ide-version",
            "x-host-browser-enabled",
        ],
    )
    store = TrajectoryStore(db_path)
    proxy = proxy_client or ProxyClient(base_url=proxy_url, api_key=proxy_api_key)
    marketplace = MarketplaceClient()
    mcp = McpManager(str(mcp_config_path) if mcp_config_path is not None else None)
    agy_history = AntigravityHistoryReader()
    code_index = CodeIndex(
        db_path=":memory:" if str(db_path) == ":memory:" else Path(db_path).expanduser().with_suffix(".fts.sqlite3")
    )
    resolved_ui_dir = resolve_ui_dir(ui_dir) if use_official_ui else None
    active_workspace = Path(workspace_dir).expanduser().resolve() if workspace_dir else Path.cwd().resolve()
    enforce_auth = (
        (
            os.environ.get("AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP", "") == "1"
            and bool(os.environ.get("ANTIGRAVITY_SERVER_CSRF_TOKEN", "").strip())
        )
        if require_auth_bootstrap is None
        else bool(require_auth_bootstrap)
    )
    minted_bootstrap_tokens: set[str] = set()
    default_projects: dict[str, dict[str, Any]] = {
        active_workspace.name: {
            "id": active_workspace.name,
            "name": active_workspace.name,
            "path": str(active_workspace),
            "uri": active_workspace.as_uri(),
        }
    }
    loaded_projects = store.get_kv("projects")
    projects: dict[str, dict[str, Any]] = (
        loaded_projects if isinstance(loaded_projects, dict) and loaded_projects else default_projects
    )
    if active_workspace.name not in projects:
        projects[active_workspace.name] = default_projects[active_workspace.name]
    loaded_workspaces = store.get_kv("tracked_workspaces")
    tracked_workspaces: list[str] = (
        [str(u) for u in loaded_workspaces if u]
        if isinstance(loaded_workspaces, list) and loaded_workspaces
        else [active_workspace.as_uri()]
    )
    project_subscribers: list[asyncio.Queue[dict[str, Any]]] = []
    plugin_subscribers: list[asyncio.Queue[dict[str, Any]]] = []
    app_state_subscribers: list[asyncio.Queue[dict[str, Any]]] = []
    rpc_hits: Counter[str] = Counter()
    unimplemented_hits: Counter[str] = Counter()
    other_service_hits: Counter[str] = Counter()
    active_tasks: dict[str, asyncio.Task[Any]] = {}
    subagents_by_parent: dict[str, list[dict[str, Any]]] = {}
    state_subscribers: dict[str, list[asyncio.Queue[dict[str, Any]]]] = {}
    summary_subscribers: list[asyncio.Queue[dict[str, Any]]] = []
    model_key_to_proxy_id: dict[str, str] = {}
    cascade_cache: dict[str, Any] = {"sig": None, "data": None, "mapping": {}}
    # rel_path -> (mtime_ns, size, raw_bytes, gz_bytes, etag, media_type)
    asset_cache: dict[str, tuple[int, int, bytes, bytes, str, str]] = {}
    started_at = time.time()

    def _is_valid_csrf(candidate: str) -> bool:
        return bool(candidate) and hmac.compare_digest(candidate, csrf_token)

    def _is_authorized_request(headers: Any, query_params: Any = None) -> bool:
        if not enforce_auth:
            return True
        tok = (headers.get("x-codeium-csrf-token") or "").strip()
        if _is_valid_csrf(tok) or (tok and tok in minted_bootstrap_tokens):
            return True
        auth_hdr = (headers.get("authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            bt = auth_hdr[7:].strip()
            if _is_valid_csrf(bt) or (bt and bt in minted_bootstrap_tokens):
                return True
        if query_params is not None:
            qt = (query_params.get("token") or query_params.get("t") or "").strip()
            if _is_valid_csrf(qt) or (qt and qt in minted_bootstrap_tokens):
                return True
        return False

    pending_approvals: dict[str, dict[str, Any]] = {}
    app.state.pending_approvals = pending_approvals

    async def _request_approval(approval_id: str, cascade_id: str, details: dict[str, Any] | None = None) -> bool:
        ev = asyncio.Event()
        entry: dict[str, Any] = {
            "approvalId": approval_id,
            "cascadeId": cascade_id,
            "event": ev,
            "approved": False,
            "details": details or {},
        }
        pending_approvals[approval_id] = entry
        try:
            await ev.wait()
            return bool(entry.get("approved"))
        finally:
            pending_approvals.pop(approval_id, None)

    app.state.request_approval = _request_approval

    def _iso_utc(ts: float) -> str:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    def _to_proto_run_status(status: str) -> str:
        return "CASCADE_RUN_STATUS_RUNNING" if status == "RUNNING" else "CASCADE_RUN_STATUS_IDLE"

    def _to_proto_summary(traj: dict[str, Any]) -> dict[str, Any]:
        meta = traj.get("metadata") if isinstance(traj.get("metadata"), dict) else {}
        annotations = meta.get("annotations") if isinstance(meta.get("annotations"), dict) else None
        summary: dict[str, Any] = {
            "summary": traj["title"],
            "stepCount": traj["stepCount"],
            "status": _to_proto_run_status(traj["status"]),
            "source": "CORTEX_TRAJECTORY_SOURCE_JETBOX",
            "createdTime": _iso_utc(traj["createdAt"]),
            "lastModifiedTime": _iso_utc(traj["updatedAt"]),
            "lastUserInputTime": _iso_utc(traj["updatedAt"]),
            "trajectoryId": traj["cascadeId"],
            "workspaces": [{"workspaceFolderAbsoluteUri": active_workspace.as_uri()}],
        }
        if annotations:
            summary["annotations"] = annotations
        else:
            # Default lastUserViewTime to lastModifiedTime so chats do not show
            # a stuck unread blue dot after page reload.
            summary["annotations"] = {
                "lastUserViewTime": _iso_utc(traj["updatedAt"]),
                "markedAsUnread": False,
            }
        return summary

    async def _broadcast_summary_update(cid: str) -> None:
        if not summary_subscribers:
            return
        traj = store.get_trajectory(cid)
        if not traj:
            return
        payload = {"updates": {cid: _to_proto_summary(traj)}, "deletes": []}
        for q in list(summary_subscribers):
            await q.put(payload)

    async def _broadcast_summary_delete(cid: str) -> None:
        if not summary_subscribers:
            return
        payload = {"updates": {}, "deletes": [cid]}
        for q in list(summary_subscribers):
            await q.put(payload)

    def _load_cached_asset(candidate: Path, rel: str) -> tuple[bytes, bytes, str, str]:
        st = candidate.stat()
        cached = asset_cache.get(rel)
        if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2], cached[3], cached[4], cached[5]

        raw_bytes = candidate.read_bytes()
        # Work around patched __enhanceUserStatus inserting plain JS objects into
        # groupedModels (missing $typeName), which makes protobuf-es equals() throw
        # ForeignFieldError in setUserStatus. Done in memory only (disk file untouched).
        if rel == "main.js":
            js_text = raw_bytes.decode("utf-8", errors="replace")
            js_changed = False
            target = "Qf(J.UserStatusSchema,a,b.payload)"
            if target in js_text:
                # Compare lightweight fields instead of returning always-false (!1),
                # which otherwise triggers full-app Redux/React re-renders on every poll.
                fast_eq = (
                    "(a.email===b.payload?.email"
                    "&&a.cascadeModelConfigData?.clientModelConfigs?.length==="
                    "b.payload?.cascadeModelConfigData?.clientModelConfigs?.length)"
                )
                js_text = js_text.replace(target, fast_eq, 1)
                js_changed = True

            # Render section separator pseudo-models (e.g. "── Default ──────────")
            # as non-clickable, non-selectable dividers instead of model items.
            sep_target = (
                'H.createElement(kM,{"data-testid":"model-selector-item","data-model-label":ba,'
                'selected:R,disabled:T,className:p?"gap-1.5!":void 0,onClick:()=>{b(a)}},'
                'H.createElement(n2,{iconDetails:v,\nreserveSlot:p}),V)'
            )
            if sep_target in js_text:
                sep_replacement = (
                    '(typeof ba==="string"&&(ba.startsWith("──")||ba.includes("────")||ba.startsWith("——")||ba.startsWith("━━"))'
                    '?H.createElement("div",{"data-testid":"model-selector-separator","aria-hidden":"true",'
                    'className:"px-2 py-1.5 text-[11px] font-medium text-muted-foreground/70 select-none pointer-events-none cursor-default flex items-center gap-2"},'
                    'H.createElement("span",{className:"h-px flex-1 bg-border/60"}),ba.replace(/^[─—━\\s]+|[─—━\\s]+$/g,"")||ba,'
                    'H.createElement("span",{className:"h-px flex-1 bg-border/60"}))'
                    ':' + sep_target + ')'
                )
                js_text = js_text.replace(sep_target, sep_replacement, 1)
                js_changed = True

            if js_changed:
                raw_bytes = js_text.encode("utf-8")

        gz_bytes = gzip.compress(raw_bytes, compresslevel=5)
        etag = f'"{hashlib.sha1(raw_bytes).hexdigest()[:16]}"'
        media_type, _ = mimetypes.guess_type(str(candidate))
        if rel.endswith(".js"):
            media_type = "application/javascript"
        elif not media_type:
            media_type = "application/octet-stream"
        asset_cache[rel] = (st.st_mtime_ns, st.st_size, raw_bytes, gz_bytes, etag, media_type)
        return raw_bytes, gz_bytes, etag, media_type

    def _resolve_proxy_model(raw_model: Any, fallback: str = "gemini-2.5-flash") -> str:
        key = str(raw_model or "").strip()
        if not key:
            return fallback
        if key in model_key_to_proxy_id:
            return model_key_to_proxy_id[key]
        # Handle {"model": "MODEL_PLACEHOLDER_M26"} or full model names sent by official UI.
        if key.startswith("MODEL_PLACEHOLDER_M"):
            return fallback
        return key

    def _to_proto_step(step: dict[str, Any]) -> dict[str, Any]:
        meta = step.get("metadata") or {}
        if isinstance(meta.get("protoStep"), dict):
            return meta["protoStep"]
        if step["role"] == "user":
            return {
                "type": "CORTEX_STEP_TYPE_USER_INPUT",
                "status": "CORTEX_STEP_STATUS_DONE",
                "userInput": {
                    "userResponse": step["content"],
                    "items": [{"text": step["content"]}],
                },
            }
        planner: dict[str, Any] = {"response": step["content"]}
        thinking = meta.get("thinking")
        if thinking:
            planner["thinking"] = str(thinking)
        return {
            "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
            "status": "CORTEX_STEP_STATUS_DONE",
            "plannerResponse": planner,
        }

    def _build_state_update(
        cid: str,
        *,
        status: str = "CASCADE_RUN_STATUS_IDLE",
        fully_idle: bool = True,
        live_step: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        steps = store.get_steps(cid)
        proto_steps = [_to_proto_step(s) for s in steps]
        if live_step is not None:
            proto_steps.append(live_step)
        return {
            "update": {
                "conversationId": cid,
                "trajectoryId": cid,
                "status": status,
                "fullyIdle": fully_idle,
                "mainTrajectoryUpdate": {
                    "stepsUpdate": {
                        "totalLength": len(proto_steps),
                        "indices": list(range(len(proto_steps))),
                        "steps": proto_steps,
                    }
                },
            }
        }

    async def _broadcast_state(
        cid: str,
        *,
        status: str = "CASCADE_RUN_STATUS_IDLE",
        fully_idle: bool = True,
        live_step: dict[str, Any] | None = None,
    ) -> None:
        queues = list(state_subscribers.get(cid, []))
        if not queues:
            return
        payload = _build_state_update(
            cid, status=status, fully_idle=fully_idle, live_step=live_step
        )
        for q in queues:
            await q.put(payload)

    app.state.store = store
    app.state.proxy = proxy
    app.state.mcp = mcp
    app.state.ui_dir = resolved_ui_dir
    app.state.csrf_token = csrf_token
    app.state.require_auth_bootstrap = enforce_auth
    app.state.minted_bootstrap_tokens = minted_bootstrap_tokens
    app.state.host_bridge_token = ""
    app.state.rpc_hits = rpc_hits
    app.state.unimplemented_hits = unimplemented_hits

    @app.post("/auth/mint")
    async def auth_mint(request: Request) -> JSONResponse:
        if enforce_auth:
            tok = (request.headers.get("x-codeium-csrf-token") or "").strip()
            if not _is_valid_csrf(tok):
                return JSONResponse(
                    status_code=403,
                    content={"code": "permission_denied", "message": "Invalid CSRF token"},
                )
        bootstrap_token = secrets.token_urlsafe(24)
        minted_bootstrap_tokens.add(bootstrap_token)
        return JSONResponse(status_code=200, content={"bootstrapToken": bootstrap_token})

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {
            "ok": True,
            "name": "lite_ls",
            "version": __version__,
            "uptimeSec": round(time.time() - started_at, 2),
            "proxyUrl": proxy.base_url,
            "officialUiDir": str(resolved_ui_dir) if resolved_ui_dir else None,
            "trajectories": len(store.list_trajectories()),
        }

    loaded_sp_cfg = store.get_kv("system_prompt_config")
    system_prompt_config: dict[str, Any] = (
        {
            "mode": str(loaded_sp_cfg.get("mode") or "default").strip().lower(),
            "text": str(loaded_sp_cfg.get("text") or ""),
            "includeWorkspaceRules": bool(loaded_sp_cfg.get("includeWorkspaceRules", True)),
        }
        if isinstance(loaded_sp_cfg, dict)
        else {"mode": "default", "text": "", "includeWorkspaceRules": True}
    )
    if system_prompt_file:
        sp_path = Path(system_prompt_file).expanduser()
        if sp_path.is_file():
            system_prompt_config = {
                "mode": "replace",
                "text": sp_path.read_text(encoding="utf-8", errors="replace"),
                "includeWorkspaceRules": bool(system_prompt_config.get("includeWorkspaceRules", True)),
            }
            store.set_kv("system_prompt_config", system_prompt_config)
    app.state.system_prompt_config = system_prompt_config

    def _effective_system_prompt(*, allow_subagents: bool = True) -> str:
        return build_agent_system_prompt(
            active_workspace,
            allow_subagents=allow_subagents,
            mode=str(system_prompt_config.get("mode") or "default"),
            custom_prompt=str(system_prompt_config.get("text") or ""),
            include_workspace_rules=bool(system_prompt_config.get("includeWorkspaceRules", True)),
        )

    @app.get("/v1/lite/antigravity-chats")
    async def list_antigravity_chats(limit: int = 100, q: str = "") -> dict[str, Any]:
        items = await asyncio.to_thread(agy_history.list_conversations, limit=limit, query=q)
        return {"conversations": items, "count": len(items), "dataDir": str(agy_history.data_dir)}

    @app.get("/v1/lite/antigravity-chats/{conversation_id}")
    async def get_antigravity_chat_messages(conversation_id: str, limit: int = 200) -> dict[str, Any]:
        msgs = await asyncio.to_thread(agy_history.read_messages, conversation_id, max_messages=limit)
        return {"conversationId": conversation_id, "messages": msgs, "count": len(msgs)}

    @app.post("/v1/lite/antigravity-chats/{conversation_id}/import")
    async def import_antigravity_chat(conversation_id: str, request: Request) -> JSONResponse:
        model = "gemini-2.5-flash"
        try:
            body = await request.json()
            if isinstance(body, dict) and body.get("model"):
                model = str(body["model"]).strip()
        except Exception:
            pass
        result = await asyncio.to_thread(
            agy_history.import_into_store,
            conversation_id,
            store,
            model=model,
        )
        if not result.get("ok"):
            return JSONResponse(status_code=404, content=result)
        await _broadcast_summary(result["cascadeId"])
        return JSONResponse(status_code=200, content=result)

    @app.get("/v1/lite/index/status")
    async def get_code_index_status() -> dict[str, Any]:
        return code_index.status()

    @app.post("/v1/lite/index/rebuild")
    async def rebuild_code_index() -> dict[str, Any]:
        return await asyncio.to_thread(code_index.index_workspace, active_workspace)

    @app.get("/v1/lite/system-prompt")
    async def get_system_prompt_config() -> dict[str, Any]:
        return {
            "mode": system_prompt_config["mode"],
            "text": system_prompt_config["text"],
            "includeWorkspaceRules": system_prompt_config["includeWorkspaceRules"],
            "effectivePreview": _effective_system_prompt(allow_subagents=True),
        }

    @app.post("/v1/lite/system-prompt")
    async def set_system_prompt_config(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception as exc:
            return JSONResponse(status_code=400, content={"code": "invalid_argument", "message": f"Invalid JSON: {exc}"})
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"code": "invalid_argument", "message": "Expected JSON object"})
        mode = str(body.get("mode", system_prompt_config["mode"])).strip().lower()
        if mode not in ("default", "append", "replace", "empty"):
            return JSONResponse(
                status_code=400,
                content={"code": "invalid_argument", "message": f"Invalid mode: {mode}. Must be default, append, replace, or empty."},
            )
        text = str(body.get("text", system_prompt_config["text"]))
        include_rules = bool(body.get("includeWorkspaceRules", system_prompt_config["includeWorkspaceRules"]))
        system_prompt_config.update({
            "mode": mode,
            "text": text,
            "includeWorkspaceRules": include_rules,
        })
        store.set_kv("system_prompt_config", system_prompt_config)
        return JSONResponse(
            status_code=200,
            content={
                "mode": system_prompt_config["mode"],
                "text": system_prompt_config["text"],
                "includeWorkspaceRules": system_prompt_config["includeWorkspaceRules"],
                "effectivePreview": _effective_system_prompt(allow_subagents=True),
            },
        )

    @app.get("/v1/lite/rpc-map")
    async def rpc_map() -> dict[str, Any]:
        return {
            "service": "exa.language_server_pb.LanguageServerService",
            "officialUiDir": str(resolved_ui_dir) if resolved_ui_dir else None,
            "implemented": sorted(handlers.keys()),
            "hits": dict(rpc_hits.most_common()),
            "unimplementedHits": dict(unimplemented_hits.most_common()),
            "otherServiceHits": dict(other_service_hits.most_common()),
        }

    async def h_heartbeat(_body: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "timestamp": time.time()}

    async def h_get_status(_body: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": "STATUS_LEVEL_OK",
            "version": f"lite_ls/{__version__}",
            "proxyUrl": proxy.base_url,
            "binaryRequired": False,
        }

    async def h_get_auth_status(_body: dict[str, Any]) -> dict[str, Any]:
        return {
            "authenticated": True,
            "authMode": "agy-proxy",
            "hasAuthToken": True,
            "email": "proxy@local",
            "authResult": {
                "hasValidAuth": True,
                "sessionGeneration": "1",
                "email": "proxy@local",
            },
        }

    async def _get_cached_cascade_data(body: dict[str, Any]) -> tuple[dict[str, Any], str]:
        models_data = await h_get_available_models(body)
        models = models_data["models"]
        sig = (models_data["source"], tuple(str(m.get("id") or "") for m in models))
        if cascade_cache["sig"] == sig and cascade_cache["data"] is not None:
            return cascade_cache["data"], models_data["source"]
        cascade_data, mapping = _build_cascade_model_config_data(models)
        cascade_cache["sig"] = sig
        cascade_cache["data"] = cascade_data
        cascade_cache["mapping"] = mapping
        model_key_to_proxy_id.clear()
        model_key_to_proxy_id.update(mapping)
        return cascade_data, models_data["source"]

    async def h_get_user_status(body: dict[str, Any]) -> dict[str, Any]:
        cascade_data, _source = await _get_cached_cascade_data(body)
        if app_state.get("lastSelectedAgentModel") == "MODEL_PLACEHOLDER_M26":
            by_id = {c["modelId"]: c["modelOrAlias"]["model"] for c in cascade_data["clientModelConfigs"]}
            for preferred in ("gemini-helium-medium", "gemini-4-neon-medium"):
                if preferred in by_id:
                    app_state["lastSelectedAgentModel"] = by_id[preferred]
                    break
        user_name = "Local Proxy"
        user_email = "proxy@local"
        plan_name = "lite_ls"
        tier_id = "free-tier"
        tier_name = "agy-proxy"
        if hasattr(proxy, "get_quota_summary"):
            try:
                info = await proxy.get_quota_summary()
                acc = info.get("account") if isinstance(info, dict) else None
                if isinstance(acc, dict):
                    if acc.get("name"):
                        user_name = str(acc["name"])
                    if acc.get("email"):
                        user_email = str(acc["email"])
                    if acc.get("tierName"):
                        plan_name = str(acc["tierName"])
                        tier_name = str(acc["tierName"])
                    if acc.get("tierId"):
                        tier_id = str(acc["tierId"])
            except Exception:
                pass
        return {
            "userStatus": {
                "name": user_name,
                "email": user_email,
                "disableTelemetry": True,
                "userDataCollectionForceDisabled": True,
                "planStatus": {
                    "planInfo": {
                        "planName": plan_name,
                    }
                },
                "userTier": {
                    "id": tier_id,
                    "name": tier_name,
                },
                "cascadeModelConfigData": cascade_data,
            }
        }

    def _build_llm_messages(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Convert stored trajectory steps into OpenAI-compatible messages including tool turns."""
        messages: list[dict[str, Any]] = []
        valid_tool_call_ids: set[str] = set()
        for s in history:
            role = str(s.get("role") or "")
            content = str(s.get("content") or "")
            meta = s.get("metadata") if isinstance(s.get("metadata"), dict) else {}
            if role == "user":
                messages.append({"role": "user", "content": content})
            elif role == "assistant":
                tcs = meta.get("toolCalls")
                if isinstance(tcs, list) and tcs:
                    for tc in tcs:
                        if isinstance(tc, dict) and tc.get("id"):
                            valid_tool_call_ids.add(str(tc["id"]))
                    messages.append({
                        "role": "assistant",
                        "content": content or None,
                        "tool_calls": tcs,
                    })
                else:
                    messages.append({"role": "assistant", "content": content})
            elif role == "tool":
                tc_id = str(meta.get("toolCallId") or "")
                if tc_id and tc_id in valid_tool_call_ids:
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": content,
                    })
        return messages

    loaded_user_settings = store.get_kv("user_settings")
    user_settings: dict[str, Any] = (
        loaded_user_settings
        if isinstance(loaded_user_settings, dict)
        else {
            "remoteControlEnabled": False,
            "telemetryEnabled": False,
        }
    )
    loaded_permission_settings = store.get_kv("permission_settings")
    permission_settings: dict[str, Any] = (
        loaded_permission_settings if isinstance(loaded_permission_settings, dict) else {}
    )
    loaded_user_config = store.get_kv("user_config")
    user_config: dict[str, Any] = (
        loaded_user_config if isinstance(loaded_user_config, dict) else {}
    )

    async def h_get_user_settings(_body: dict[str, Any]) -> dict[str, Any]:
        return {"userSettings": dict(user_settings)}

    async def h_set_user_settings(body: dict[str, Any]) -> dict[str, Any]:
        incoming = body.get("userSettings") if isinstance(body.get("userSettings"), dict) else body
        if isinstance(incoming, dict):
            user_settings.update(incoming)
            store.set_kv("user_settings", user_settings)
        return {"userSettings": dict(user_settings)}

    async def h_get_permission_settings(_body: dict[str, Any]) -> dict[str, Any]:
        return {"settings": dict(permission_settings), "permissionSettings": dict(permission_settings)}

    async def h_update_permission_settings(body: dict[str, Any]) -> dict[str, Any]:
        incoming = body.get("settings") or body.get("permissionSettings") or body
        if isinstance(incoming, dict):
            permission_settings.update(incoming)
            store.set_kv("permission_settings", permission_settings)
        return {"settings": dict(permission_settings), "permissionSettings": dict(permission_settings)}

    async def h_get_available_models(_body: dict[str, Any]) -> dict[str, Any]:
        try:
            models = await proxy.list_models()
            source = "agy-proxy"
        except Exception as exc:
            models = list(DEFAULT_FALLBACK_MODELS)
            source = f"fallback ({type(exc).__name__}: {exc})"
        return {"models": models, "source": source}

    async def h_get_cascade_model_config_data(body: dict[str, Any]) -> dict[str, Any]:
        cascade_data, source = await _get_cached_cascade_data(body)
        return {**cascade_data, "source": source}

    async def h_get_user_quota_summary(body: dict[str, Any]) -> dict[str, Any]:
        force_refresh = bool((body or {}).get("forceRefresh"))
        if hasattr(proxy, "get_quota_summary"):
            try:
                try:
                    info = await proxy.get_quota_summary(force_refresh=force_refresh)
                except TypeError:
                    info = await proxy.get_quota_summary()
                if isinstance(info, dict) and info.get("available"):
                    return {
                        "groups": info.get("groups") or [],
                        "available": True,
                        "source": info.get("source") or "agy-proxy",
                    }
            except Exception:
                pass
        return {"groups": [], "available": False, "note": "Quota is managed by agy-proxy pool"}

    async def h_retrieve_user_quota_summary(body: dict[str, Any]) -> dict[str, Any]:
        summary = await h_get_user_quota_summary(body)
        return {
            "response": {
                "groups": summary.get("groups") or [],
            }
        }

    async def h_get_all_cascade_trajectories(_body: dict[str, Any]) -> dict[str, Any]:
        trajectories = store.list_trajectories()
        return {
            "trajectorySummaries": {t["cascadeId"]: _to_proto_summary(t) for t in trajectories},
            "trajectories": trajectories,
        }

    async def h_get_cascade_trajectory(body: dict[str, Any]) -> JSONResponse | dict[str, Any]:
        cid = str(body.get("cascadeId", ""))
        traj = store.get_trajectory(cid)
        if not traj:
            return JSONResponse(
                status_code=404,
                content={"code": "not_found", "message": f"Unknown cascadeId: {cid}"},
            )
        traj["steps"] = store.get_steps(cid)
        return {"trajectory": traj}

    async def h_get_cascade_trajectory_steps(body: dict[str, Any]) -> dict[str, Any]:
        cid = str(body.get("cascadeId", ""))
        offset = int(body.get("stepOffset", body.get("offset", 0)) or 0)
        limit = int(body.get("limit", 500) or 500)
        return {"steps": store.get_steps(cid, offset=offset, limit=limit)}

    async def h_start_cascade(body: dict[str, Any]) -> dict[str, Any]:
        model = _resolve_proxy_model(body.get("model"), fallback="gemini-2.5-flash")
        title = str(body.get("title") or "New conversation")
        req_cid = str(body.get("cascadeId") or body.get("conversationId") or "").strip() or None
        if req_cid:
            existing = store.get_trajectory(req_cid)
            if existing is not None:
                return {"cascadeId": existing["cascadeId"], "trajectory": existing}
        traj = store.create_trajectory(
            cascade_id=req_cid,
            title=title,
            model=model,
            metadata=body.get("metadata"),
        )
        await _broadcast_summary_update(traj["cascadeId"])
        return {"cascadeId": traj["cascadeId"], "trajectory": traj}

    async def h_fork_conversation(body: dict[str, Any]) -> JSONResponse | dict[str, Any]:
        src_cid = str(body.get("sourceCascadeId") or body.get("cascadeId") or "").strip()
        src = store.get_trajectory(src_cid) if src_cid else None
        if src is None:
            return JSONResponse(
                status_code=404,
                content={"code": "not_found", "message": f"Unknown sourceCascadeId: {src_cid}"},
            )
        fork_at = body.get("forkAtStepIndex")
        fork_idx = int(fork_at) if isinstance(fork_at, (int, float)) else None
        new_title = f"{src['title']} (Fork)"
        new_meta = dict(src.get("metadata") or {})
        new_meta["forkedFrom"] = src_cid
        new_traj = store.create_trajectory(
            title=new_title,
            model=str(src.get("model") or "gemini-2.5-flash"),
            metadata=new_meta,
        )
        new_cid = new_traj["cascadeId"]
        for s in store.get_steps(src_cid, limit=5000):
            if fork_idx is not None and int(s.get("stepIndex", 0)) > fork_idx:
                break
            store.append_step(
                new_cid,
                role=str(s.get("role") or "user"),
                step_type=str(s.get("stepType") or "STEP_TYPE_USER_INPUT"),
                content=str(s.get("content") or ""),
                metadata=s.get("metadata") if isinstance(s.get("metadata"), dict) else None,
            )
        await _broadcast_summary_update(new_cid)
        return {"newCascadeId": new_cid, "warnings": []}

    async def h_delete_cascade_trajectory(body: dict[str, Any]) -> dict[str, Any]:
        cid = str(body.get("cascadeId") or body.get("conversationId") or "")
        task = active_tasks.pop(cid, None)
        if task and not task.done():
            task.cancel()
        deleted = store.delete_trajectory(cid)
        if deleted:
            snapshots.clear_cascade(cid)
            await _broadcast_summary_delete(cid)
        return {"deleted": deleted, "cascadeId": cid}

    async def h_cancel_cascade_invocation(body: dict[str, Any]) -> dict[str, Any]:
        cid = str(body.get("cascadeId") or body.get("conversationId") or "")
        for aid, entry in list(pending_approvals.items()):
            if entry.get("cascadeId") == cid:
                entry["approved"] = False
                ev = entry.get("event")
                if isinstance(ev, asyncio.Event):
                    ev.set()
                pending_approvals.pop(aid, None)
        task = active_tasks.pop(cid, None)
        if task and not task.done():
            task.cancel()
        if cid:
            store.set_status(cid, "IDLE")
            await _broadcast_summary_update(cid)
        return {"cancelled": bool(task), "cascadeId": cid}

    async def h_force_stop_cascade_tree(body: dict[str, Any]) -> dict[str, Any]:
        cid = str(body.get("cascadeId") or body.get("conversationId") or "")
        stopped: list[str] = []
        if cid:
            t = active_tasks.pop(cid, None)
            if t and not t.done():
                t.cancel()
                stopped.append(cid)
            for ch in subagents_by_parent.get(cid, []):
                child_cid = ch.get("conversationId", "")
                if not child_cid:
                    continue
                ct = active_tasks.pop(child_cid, None)
                if ct and not ct.done():
                    ct.cancel()
                    stopped.append(child_cid)
                ch["status"] = "CANCELLED"
                store.set_status(child_cid, "CANCELLED")
                await _broadcast_summary_update(child_cid)
            store.set_status(cid, "IDLE")
            await _broadcast_summary_update(cid)
        return {"stopped": stopped, "cascadeId": cid}

    async def _run_subagent_turn(
        *,
        parent_cid: str,
        child_cid: str,
        role: str,
        model: str,
        prompt: str,
    ) -> tuple[str, str]:
        store.update_title_if_default(child_cid, f"[{role}] {prompt}")
        store.append_step(
            child_cid, role="user", step_type="STEP_TYPE_USER_INPUT", content=prompt
        )
        store.set_status(child_cid, "RUNNING")
        await _broadcast_state(child_cid, status="CASCADE_RUN_STATUS_RUNNING", fully_idle=False)
        await _broadcast_summary_update(child_cid)

        history = store.get_steps(child_cid)
        base_msgs = _build_llm_messages(history)
        reply, thinking, _tools = await _run_agent_loop(
            cid=child_cid,
            model=model,
            messages=base_msgs,
            allow_subagents=False,
            max_turns=min(8, max_agent_steps),
        )
        meta: dict[str, Any] = {"model": model, "parentCascadeId": parent_cid, "role": role}
        if thinking:
            meta["thinking"] = thinking
        store.append_step(
            child_cid,
            role="assistant",
            step_type="STEP_TYPE_PLANNER_RESPONSE",
            content=reply,
            metadata=meta,
        )
        store.set_status(child_cid, "IDLE")
        await _broadcast_state(child_cid, status="CASCADE_RUN_STATUS_IDLE", fully_idle=True)
        await _broadcast_summary_update(child_cid)
        return reply, thinking

    async def _exec_subagent_tool(
        *,
        parent_cid: str,
        parent_model: str,
        tool_name: str,
        raw_args: dict[str, Any] | str,
    ) -> tuple[str, dict[str, Any]]:
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError:
                args = {}
        else:
            args = raw_args or {}

        if tool_name == "invoke_subagent":
            role = str(args.get("role") or "Subagent").strip()
            prompt = str(args.get("prompt") or "").strip()
            sub_model = _resolve_proxy_model(args.get("model"), fallback=parent_model)
            if not prompt:
                return "Subagent prompt is empty", {
                    "type": "CORTEX_STEP_TYPE_GENERIC",
                    "status": "CORTEX_STEP_STATUS_ERROR",
                    "generic": {"toolName": "invoke_subagent", "error": "empty prompt"},
                }
            traj = store.create_trajectory(
                title=f"[{role}] {prompt[:48]}",
                model=sub_model,
                metadata={"parentCascadeId": parent_cid, "role": role, "isSubagent": True},
            )
            child_cid = traj["cascadeId"]
            entry = {"conversationId": child_cid, "role": role, "model": sub_model, "status": "RUNNING"}
            subagents_by_parent.setdefault(parent_cid, []).append(entry)
            try:
                task = asyncio.create_task(
                    _run_subagent_turn(
                        parent_cid=parent_cid,
                        child_cid=child_cid,
                        role=role,
                        model=sub_model,
                        prompt=prompt,
                    )
                )
                active_tasks[child_cid] = task
                reply, _thinking = await task
                entry["status"] = "DONE"
                text = f"Subagent {role} (conversationId={child_cid}) finished:\n{reply}"
                return text, {
                    "type": "CORTEX_STEP_TYPE_GENERIC",
                    "status": "CORTEX_STEP_STATUS_DONE",
                    "generic": {"toolName": "invoke_subagent", "conversationId": child_cid, "role": role},
                }
            except asyncio.CancelledError:
                entry["status"] = "CANCELLED"
                store.set_status(child_cid, "CANCELLED")
                await _broadcast_summary_update(child_cid)
                raise
            except Exception as exc:
                entry["status"] = "ERROR"
                store.set_status(child_cid, "ERROR")
                await _broadcast_summary_update(child_cid)
                err = f"Subagent {role} failed: {type(exc).__name__}: {exc}"
                return err, {
                    "type": "CORTEX_STEP_TYPE_GENERIC",
                    "status": "CORTEX_STEP_STATUS_ERROR",
                    "generic": {"toolName": "invoke_subagent", "conversationId": child_cid, "error": err},
                }
            finally:
                active_tasks.pop(child_cid, None)

        if tool_name == "send_message":
            child_cid = str(args.get("conversation_id") or "").strip()
            msg = str(args.get("message") or "").strip()
            child = store.get_trajectory(child_cid) if child_cid else None
            if child is None or not msg:
                err = f"Invalid subagent conversation_id or empty message: {child_cid}"
                return err, {
                    "type": "CORTEX_STEP_TYPE_GENERIC",
                    "status": "CORTEX_STEP_STATUS_ERROR",
                    "generic": {"toolName": "send_message", "error": err},
                }
            role = str((child.get("metadata") or {}).get("role") or "Subagent")
            sub_model = str(child.get("model") or parent_model)
            reply, _thinking = await _run_subagent_turn(
                parent_cid=parent_cid,
                child_cid=child_cid,
                role=role,
                model=sub_model,
                prompt=msg,
            )
            return f"Subagent {role} (conversationId={child_cid}) replied:\n{reply}", {
                "type": "CORTEX_STEP_TYPE_GENERIC",
                "status": "CORTEX_STEP_STATUS_DONE",
                "generic": {"toolName": "send_message", "conversationId": child_cid},
            }

        if tool_name == "manage_subagents":
            action = str(args.get("action") or "list").strip()
            children = subagents_by_parent.get(parent_cid, [])
            if action == "list":
                return json.dumps({"subagents": children}, ensure_ascii=False), {
                    "type": "CORTEX_STEP_TYPE_GENERIC",
                    "status": "CORTEX_STEP_STATUS_DONE",
                    "generic": {"toolName": "manage_subagents", "action": "list"},
                }
            if action == "kill_all":
                killed: list[str] = []
                for ch in children:
                    cid_k = ch["conversationId"]
                    t = active_tasks.pop(cid_k, None)
                    if t and not t.done():
                        t.cancel()
                    ch["status"] = "KILLED"
                    killed.append(cid_k)
                return json.dumps({"killed": killed}), {
                    "type": "CORTEX_STEP_TYPE_GENERIC",
                    "status": "CORTEX_STEP_STATUS_DONE",
                    "generic": {"toolName": "manage_subagents", "action": "kill_all"},
                }
            if action == "kill":
                req_ids = [str(i) for i in (args.get("conversation_ids") or [])]
                killed = []
                for ch in children:
                    if ch["conversationId"] in req_ids:
                        t = active_tasks.pop(ch["conversationId"], None)
                        if t and not t.done():
                            t.cancel()
                        ch["status"] = "KILLED"
                        killed.append(ch["conversationId"])
                return json.dumps({"killed": killed}), {
                    "type": "CORTEX_STEP_TYPE_GENERIC",
                    "status": "CORTEX_STEP_STATUS_DONE",
                    "generic": {"toolName": "manage_subagents", "action": "kill"},
                }

        return f"Unknown subagent tool: {tool_name}", {
            "type": "CORTEX_STEP_TYPE_GENERIC",
            "status": "CORTEX_STEP_STATUS_ERROR",
            "generic": {"toolName": tool_name},
        }

    async def _run_agent_loop(
        *,
        cid: str,
        model: str,
        messages: list[dict[str, Any]],
        allow_subagents: bool = True,
        max_turns: int | None = None,
    ) -> tuple[str, str, list[dict[str, Any]]]:
        executed_tools: list[dict[str, Any]] = []
        turn_limit = max_turns if max_turns is not None else max_agent_steps
        if agent_mode and hasattr(proxy, "chat_completion_with_tools"):
            base_schemas = ALL_AGENT_TOOL_SCHEMAS if allow_subagents else OPENAI_TOOL_SCHEMAS
            mcp_tool_map: dict[str, tuple[str, str]] = {}
            mcp_schemas: list[dict[str, Any]] = []
            for mt in mcp.get_all_tools():
                srv = str(mt.get("server") or "")
                t_orig = str(mt.get("name") or "")
                if not srv or not t_orig:
                    continue
                alias = f"mcp__{srv}__{t_orig}"
                mcp_tool_map[alias] = (srv, t_orig)
                mcp_schemas.append({
                    "type": "function",
                    "function": {
                        "name": alias,
                        "description": str(mt.get("description") or f"MCP tool {t_orig} on {srv}"),
                        "parameters": mt.get("inputSchema") if isinstance(mt.get("inputSchema"), dict) else {"type": "object", "properties": {}},
                    },
                })
            tool_schemas = [*base_schemas, *mcp_schemas]
            sys_prompt = _effective_system_prompt(allow_subagents=allow_subagents)
            agent_msgs: list[dict[str, Any]] = (
                [{"role": "system", "content": sys_prompt}, *messages]
                if sys_prompt
                else list(messages)
            )
            all_thinking: list[str] = []
            for _turn in range(turn_limit):
                res = await proxy.chat_completion_with_tools(
                    model=model,
                    messages=agent_msgs,
                    tools=tool_schemas,
                )
                t_content = str(res.get("content") or "")
                t_thinking = str(res.get("thinking") or "")
                tool_calls = res.get("tool_calls") or []
                if t_thinking:
                    all_thinking.append(t_thinking)
                if not tool_calls:
                    return t_content, "\n".join(all_thinking), executed_tools

                if t_content or t_thinking or tool_calls:
                    step_meta_a: dict[str, Any] = {"model": model, "toolCalls": tool_calls}
                    if t_thinking:
                        step_meta_a["thinking"] = t_thinking
                    store.append_step(
                        cid,
                        role="assistant",
                        step_type="STEP_TYPE_PLANNER_RESPONSE",
                        content=t_content,
                        metadata=step_meta_a,
                    )
                    await _broadcast_state(cid, status="CASCADE_RUN_STATUS_RUNNING", fully_idle=False)

                agent_msgs.append({
                    "role": "assistant",
                    "content": t_content or None,
                    "tool_calls": tool_calls,
                })

                for tc in tool_calls:
                    fn = tc.get("function") or {}
                    tname = str(fn.get("name") or "")
                    targs = fn.get("arguments") or "{}"
                    await _broadcast_state(
                        cid,
                        status="CASCADE_RUN_STATUS_RUNNING",
                        fully_idle=False,
                        live_step={
                            "type": "CORTEX_STEP_TYPE_GENERIC",
                            "status": "CORTEX_STEP_STATUS_RUNNING",
                            "generic": {"toolName": tname},
                        },
                    )
                    if allow_subagents and tname in ("invoke_subagent", "send_message", "manage_subagents"):
                        tool_text, proto_step = await _exec_subagent_tool(
                            parent_cid=cid,
                            parent_model=model,
                            tool_name=tname,
                            raw_args=targs,
                        )
                    elif tname in mcp_tool_map:
                        srv, orig_name = mcp_tool_map[tname]
                        try:
                            parsed_args = json.loads(targs) if isinstance(targs, str) and targs.strip() else (targs if isinstance(targs, dict) else {})
                        except json.JSONDecodeError:
                            parsed_args = {}
                        res_mcp = await mcp.call_tool(srv, orig_name, parsed_args)
                        is_err = bool(res_mcp.get("isError"))
                        tool_text = json.dumps(res_mcp, ensure_ascii=False)
                        proto_step = {
                            "type": "CORTEX_STEP_TYPE_GENERIC",
                            "status": "CORTEX_STEP_STATUS_ERROR" if is_err else "CORTEX_STEP_STATUS_DONE",
                            "generic": {"toolName": tname, "server": srv},
                        }
                    else:
                        if tname in ("write_file", "edit_file"):
                            try:
                                parsed_targs = json.loads(targs) if isinstance(targs, str) and targs.strip() else (targs if isinstance(targs, dict) else {})
                                target_raw = str(parsed_targs.get("path") or "")
                                if target_raw:
                                    cur_steps = store.get_steps(cid, limit=5000)
                                    next_step_idx = len(cur_steps)
                                    snapshots.capture_before_write(cid, next_step_idx, str(_safe_ws_path(target_raw)))
                            except Exception:
                                pass
                        tool_text, proto_step = await execute_tool(tname, targs, active_workspace)
                    store.append_step(
                        cid,
                        role="tool",
                        step_type=proto_step.get("type", "CORTEX_STEP_TYPE_GENERIC"),
                        content=tool_text,
                        metadata={
                            "toolName": tname,
                            "toolCallId": str(tc.get("id") or ""),
                            "protoStep": proto_step,
                        },
                    )
                    executed_tools.append({"name": tname, "status": proto_step.get("status")})
                    await _broadcast_state(cid, status="CASCADE_RUN_STATUS_RUNNING", fully_idle=False)
                    agent_msgs.append({
                        "role": "tool",
                        "tool_call_id": str(tc.get("id") or ""),
                        "content": tool_text,
                    })

            return (
                f"Reached max agent steps ({turn_limit}).",
                "\n".join(all_thinking),
                executed_tools,
            )

        if not hasattr(proxy, "stream_chat_completion"):
            completion = await proxy.chat_completion(model=model, messages=messages)
            choices = completion.get("choices") or []
            reply_text = ""
            if choices and isinstance(choices[0], dict):
                msg = choices[0].get("message") or {}
                reply_text = str(msg.get("content") or "")
            return reply_text, "", executed_tools

        content_parts: list[str] = []
        thinking_parts: list[str] = []
        last_emit = 0.0
        async for content_delta, reasoning_delta in proxy.stream_chat_completion(
            model=model, messages=messages
        ):
            if content_delta:
                content_parts.append(content_delta)
            if reasoning_delta:
                thinking_parts.append(reasoning_delta)
            now = time.monotonic()
            if now - last_emit >= 0.08:
                last_emit = now
                planner: dict[str, Any] = {"response": "".join(content_parts)}
                if thinking_parts:
                    planner["thinking"] = "".join(thinking_parts)
                await _broadcast_state(
                    cid,
                    status="CASCADE_RUN_STATUS_RUNNING",
                    fully_idle=False,
                    live_step={
                        "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                        "status": "CORTEX_STEP_STATUS_GENERATING",
                        "plannerResponse": planner,
                    },
                )
        return "".join(content_parts), "".join(thinking_parts), executed_tools

    async def _run_automation_prompt(sidecar_id: str, prompt: str) -> str:
        default_model = _resolve_proxy_model(
            app_state.get("lastSelectedAgentModel"), fallback="gemini-2.5-flash"
        )
        traj = store.create_trajectory(
            title=f"[Automation] {sidecar_id}",
            model=default_model,
            metadata={"sidecarId": sidecar_id, "isAutomation": True},
        )
        cid = traj["cascadeId"]
        store.append_step(cid, role="user", step_type="STEP_TYPE_USER_INPUT", content=prompt)
        store.set_status(cid, "RUNNING")
        await _broadcast_summary_update(cid)
        try:
            reply, thinking, _tools = await _run_agent_loop(
                cid=cid,
                model=default_model,
                messages=[{"role": "user", "content": prompt}],
                allow_subagents=True,
            )
            meta: dict[str, Any] = {"model": default_model, "sidecarId": sidecar_id}
            if thinking:
                meta["thinking"] = thinking
            store.append_step(
                cid,
                role="assistant",
                step_type="STEP_TYPE_PLANNER_RESPONSE",
                content=reply,
                metadata=meta,
            )
            store.set_status(cid, "IDLE")
            await _broadcast_summary_update(cid)
            return cid
        except Exception:
            store.set_status(cid, "ERROR")
            await _broadcast_summary_update(cid)
            raise

    automations = AutomationManager(store, _run_automation_prompt)
    app.state.automations = automations

    async def h_send_user_cascade_message(body: dict[str, Any]) -> JSONResponse | dict[str, Any]:
        cid = str(body.get("cascadeId") or body.get("conversationId") or "")
        text = _extract_user_text(body)
        if not text:
            return JSONResponse(
                status_code=400,
                content={"code": "invalid_argument", "message": "Message text is empty"},
            )
        if not model_key_to_proxy_id:
            await _get_cached_cascade_data({})
        default_model = _resolve_proxy_model(
            app_state.get("lastSelectedAgentModel"), fallback="gemini-2.5-flash"
        )
        traj = store.get_trajectory(cid) if cid else None
        if traj is None:
            model_init = _resolve_proxy_model(body.get("model"), fallback=default_model)
            traj = store.create_trajectory(model=model_init, cascade_id=cid or None)
            cid = traj["cascadeId"]

        cascade_cfg = body.get("cascadeConfig") if isinstance(body.get("cascadeConfig"), dict) else {}
        planner_cfg = cascade_cfg.get("plannerConfig") if isinstance(cascade_cfg.get("plannerConfig"), dict) else {}
        requested_model = (
            body.get("model")
            or body.get("requestedModel")
            or cascade_cfg.get("model")
            or cascade_cfg.get("requestedModel")
            or planner_cfg.get("requestedModel")
            or planner_cfg.get("planModel")
        )
        if isinstance(requested_model, dict):
            requested_model = requested_model.get("model") or requested_model.get("alias")
        model = _resolve_proxy_model(requested_model, fallback=traj["model"] or default_model)
        print(f"[lite_ls] chat model: raw={requested_model!r} -> {model}")
        store.update_title_if_default(cid, text)
        user_step = store.append_step(
            cid, role="user", step_type="STEP_TYPE_USER_INPUT", content=text
        )
        store.set_status(cid, "RUNNING")
        await _broadcast_state(cid, status="CASCADE_RUN_STATUS_RUNNING", fully_idle=False)
        await _broadcast_summary_update(cid)

        history = store.get_steps(cid)
        messages = _build_llm_messages(history)
        run_sync = bool(body.get("sync") or body.get("wait"))

        async def _run_and_finalize() -> tuple[str, str, list[dict[str, Any]], dict[str, Any]]:
            try:
                reply, thinking, tool_events = await _run_agent_loop(
                    cid=cid,
                    model=model,
                    messages=messages,
                    allow_subagents=True,
                )
                step_meta: dict[str, Any] = {"model": model}
                if thinking:
                    step_meta["thinking"] = thinking
                assistant_step = store.append_step(
                    cid,
                    role="assistant",
                    step_type="STEP_TYPE_PLANNER_RESPONSE",
                    content=reply,
                    metadata=step_meta,
                )
                store.set_status(cid, "IDLE")
                await _broadcast_state(cid, status="CASCADE_RUN_STATUS_IDLE", fully_idle=True)
                await _broadcast_summary_update(cid)
                return reply, thinking, tool_events, assistant_step
            except asyncio.CancelledError:
                store.set_status(cid, "CANCELLED")
                await _broadcast_state(cid, status="CASCADE_RUN_STATUS_IDLE", fully_idle=True)
                await _broadcast_summary_update(cid)
                raise
            except Exception:
                store.set_status(cid, "ERROR")
                await _broadcast_state(cid, status="CASCADE_RUN_STATUS_IDLE", fully_idle=True)
                await _broadcast_summary_update(cid)
                raise
            finally:
                active_tasks.pop(cid, None)

        task = asyncio.create_task(_run_and_finalize())
        active_tasks[cid] = task

        if not run_sync:
            return {
                "cascadeId": cid,
                "model": model,
                "status": "CASCADE_RUN_STATUS_RUNNING",
                "queued": True,
                "userStep": user_step,
            }

        try:
            reply, _thinking, tool_events, assistant_step = await task
            return {
                "cascadeId": cid,
                "model": model,
                "reply": reply,
                "toolEvents": tool_events,
                "userStep": user_step,
                "assistantStep": assistant_step,
            }
        except asyncio.CancelledError:
            return JSONResponse(
                status_code=499,
                content={"code": "canceled", "message": "Invocation cancelled"},
            )
        except Exception as exc:
            return JSONResponse(
                status_code=502,
                content={
                    "code": "unavailable",
                    "message": f"agy-proxy request failed: {exc}",
                },
            )

    async def h_record_analytics_event(_body: dict[str, Any]) -> dict[str, Any]:
        # Intentionally a no-op (zero telemetry).
        return {}

    async def h_get_local_user_info(_body: dict[str, Any]) -> dict[str, Any]:
        return {
            "username": getpass.getuser(),
            "homeDirUri": Path.home().as_uri(),
        }

    async def h_get_server_configuration(_body: dict[str, Any]) -> dict[str, Any]:
        return {
            "config": {
                "sidecars": {"enabled": True, "allowAll": True},
            }
        }

    _REMOTE_DEFAULT_MENDEL_FLAGS: tuple[str, ...] = (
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
    mendel_cache: dict[str, Any] = {"ts": 0.0, "experiments": None}
    raw_mendel_overrides = store.get_kv("mendel_flag_overrides", {})
    mendel_flag_overrides: dict[str, Any] = (
        dict(raw_mendel_overrides) if isinstance(raw_mendel_overrides, dict) else {}
    )

    async def h_get_mendel_flags(_body: dict[str, Any]) -> dict[str, Any]:
        now = time.monotonic()
        base_exps: list[dict[str, Any]] | None = mendel_cache.get("experiments")
        if base_exps is None or (now - float(mendel_cache.get("ts") or 0.0)) > 30.0:
            fetched: list[dict[str, Any]] = []
            try:
                client = proxy._get_client() if hasattr(proxy, "_get_client") else None
                if client is not None:
                    resp = await client.post(
                        f"{proxy.base_url}/exa.language_server_pb.LanguageServerService/GetMendelFlags",
                        json={},
                        timeout=2.0,
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        exps = ((data.get("experimentConfig") or {}).get("experiments")) if isinstance(data, dict) else None
                        if isinstance(exps, list):
                            fetched = [dict(e) for e in exps if isinstance(e, dict) and e.get("keyString")]
            except Exception:
                pass
            mendel_cache["experiments"] = fetched
            mendel_cache["ts"] = now
            base_exps = fetched

        merged: dict[str, dict[str, Any]] = {}
        for entry in base_exps or []:
            key = str(entry.get("keyString") or "").strip()
            if key:
                merged[key] = dict(entry)
        for key in _REMOTE_DEFAULT_MENDEL_FLAGS:
            if key not in merged:
                merged[key] = {
                    "keyString": key,
                    "source": "EXPERIMENT_SOURCE_API_SERVER",
                }
        for key, val in mendel_flag_overrides.items():
            k = str(key).strip()
            if not k:
                continue
            if isinstance(val, bool):
                entry = dict(merged.get(k) or {"keyString": k, "source": "EXPERIMENT_SOURCE_OVERRIDE"})
                entry["disabled"] = not val
                merged[k] = entry
            elif isinstance(val, dict):
                entry = dict(merged.get(k) or {"keyString": k, "source": "EXPERIMENT_SOURCE_OVERRIDE"})
                entry.update(val)
                merged[k] = entry
        return {"experimentConfig": {"experiments": list(merged.values())}}

    async def h_set_mendel_flag_overrides(body: dict[str, Any]) -> dict[str, Any]:
        overrides = body.get("overrides") if isinstance(body.get("overrides"), dict) else {}
        for k, v in overrides.items():
            key = str(k).strip()
            if not key:
                continue
            if v is None:
                mendel_flag_overrides.pop(key, None)
            else:
                mendel_flag_overrides[key] = v
        # Also support single flag form: {"keyString": "...", "disabled": bool}
        single_key = str(body.get("keyString") or body.get("key") or "").strip()
        if single_key:
            if "disabled" in body:
                mendel_flag_overrides[single_key] = {"disabled": bool(body["disabled"])}
            elif "enabled" in body:
                mendel_flag_overrides[single_key] = {"disabled": not bool(body["enabled"])}
        store.set_kv("mendel_flag_overrides", mendel_flag_overrides)
        return {"ok": True, "overrides": dict(mendel_flag_overrides)}

    async def h_has_auth_token(_body: dict[str, Any]) -> dict[str, Any]:
        # Report signed-in state backed by agy-proxy so the UI skips the Google login screen.
        return {
            "hasToken": True,
            "hasUncommittedCandidate": False,
            "sessionGeneration": "1",
        }

    async def h_list_projects(_body: dict[str, Any]) -> dict[str, Any]:
        return {"projectIds": list(projects.keys())}

    async def h_read_projects(body: dict[str, Any]) -> dict[str, Any]:
        ids = body.get("ids")
        req_ids = [str(i) for i in ids] if isinstance(ids, list) else list(projects.keys())
        found: list[dict[str, Any]] = []
        not_found: list[str] = []
        for pid in req_ids:
            proj = projects.get(pid)
            if proj is not None:
                found.append({"id": proj["id"], "name": proj["name"]})
            else:
                not_found.append(pid)
        return {"projects": found, "notFoundIds": not_found, "failedIds": []}

    def _uri_to_path(uri: str) -> Path | None:
        raw = str(uri or "").strip()
        if not raw:
            return None
        if raw.startswith("file://"):
            parsed = urlparse(raw)
            return Path(unquote(parsed.path)).expanduser()
        return Path(unquote(raw)).expanduser()

    async def h_resolve_folder(body: dict[str, Any]) -> dict[str, Any]:
        folder_uri = str(body.get("folderUri") or "")
        folder_path = _uri_to_path(folder_uri)
        if folder_path is not None and (folder_path / ".git").exists():
            # resourceType 2 = gitFolder, vcsType 4 = git
            return {"resourceType": 2, "vcsType": 4}
        # resourceType 4 = plain folderUri, vcsType 0 = unspecified
        return {"resourceType": 4, "vcsType": 0}

    def _read_git_repo_info(repo_uri: str) -> dict[str, Any] | None:
        repo_path = _uri_to_path(repo_uri)
        if repo_path is None or not repo_path.exists():
            return None
        if not (repo_path / ".git").exists():
            return None
        current_branch = ""
        head_commit = ""
        branches: list[dict[str, Any]] = []
        try:
            cur = subprocess.run(
                ["git", "-C", str(repo_path), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if cur.returncode == 0:
                current_branch = cur.stdout.strip()
            head = subprocess.run(
                ["git", "-C", str(repo_path), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if head.returncode == 0:
                head_commit = head.stdout.strip()
            br = subprocess.run(
                ["git", "-C", str(repo_path), "branch", "--format=%(refname:short)"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if br.returncode == 0:
                for line in br.stdout.splitlines():
                    name = line.strip()
                    if name:
                        branches.append({"name": name, "isCurrentBranch": name == current_branch})
        except Exception:
            pass
        if current_branch and not any(b["name"] == current_branch for b in branches):
            branches.insert(0, {"name": current_branch, "isCurrentBranch": True})
        info: dict[str, Any] = {
            "name": repo_path.name,
            "repoUri": repo_uri,
            "branches": branches,
            "scmType": 4,
            "abfsWorkspace": False,
        }
        if head_commit:
            info["headCommit"] = head_commit
        return info

    async def h_read_dir(body: dict[str, Any]) -> dict[str, Any]:
        raw_uri = str(body.get("uri") or "")
        dir_path = _uri_to_path(raw_uri) or active_workspace
        if not dir_path.is_dir():
            return {"entries": []}
        entries: list[dict[str, Any]] = []
        try:
            for item in sorted(dir_path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
                try:
                    is_dir = item.is_dir()
                    entries.append({
                        "uri": item.as_uri(),
                        "fileType": 2 if is_dir else 1,
                    })
                except OSError:
                    continue
        except OSError:
            return {"entries": []}
        return {"entries": entries}

    async def h_stat_uri(body: dict[str, Any]) -> JSONResponse | dict[str, Any]:
        raw_uri = str(body.get("uri") or "")
        target = _uri_to_path(raw_uri)
        if target is None or not target.exists():
            return JSONResponse(
                status_code=404,
                content={"code": "not_found", "message": f"Not found: {raw_uri}"},
            )
        st = target.stat()
        return {
            "type": 2 if target.is_dir() else 1,
            "size": str(st.st_size),
        }

    async def h_get_repo_infos(body: dict[str, Any]) -> dict[str, Any]:
        repo_uris = body.get("repoUris")
        if not isinstance(repo_uris, list):
            return {"repos": []}
        repos: list[dict[str, Any]] = []
        for uri in repo_uris:
            info = _read_git_repo_info(str(uri))
            if info is not None:
                repos.append(info)
        return {"repos": repos}

    async def h_create_project(body: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(body.get("path") or body.get("rootUri") or "").replace("file://", "")
        proj_path = Path(raw_path).expanduser().resolve() if raw_path else active_workspace
        pid = str(body.get("id") or body.get("name") or proj_path.name)
        projects[pid] = {
            "id": pid,
            "name": str(body.get("name") or proj_path.name),
            "path": str(proj_path),
            "uri": proj_path.as_uri(),
        }
        store.set_kv("projects", projects)
        payload = {"projectList": {"projectIds": list(projects.keys())}}
        for q in list(project_subscribers):
            await q.put(payload)
        return {"project": projects[pid], "projectIds": list(projects.keys())}

    async def h_fetch_admin_controls(_body: dict[str, Any]) -> dict[str, Any]:
        return {}

    async def h_get_all_skills(_body: dict[str, Any]) -> dict[str, Any]:
        return {"skills": scan_local_skills(active_workspace)}

    async def h_get_all_rules(_body: dict[str, Any]) -> dict[str, Any]:
        rules = scan_workspace_rules(active_workspace)
        return {"memories": rules, "rules": rules}

    async def h_get_all_workflows(_body: dict[str, Any]) -> dict[str, Any]:
        return {"workflows": scan_workspace_workflows(active_workspace)}

    async def h_get_slash_commands(_body: dict[str, Any]) -> dict[str, Any]:
        # Official main.js expects SlashCommandInfo nested under `info` with `type` (1=SYSTEM, 2=SKILL).
        builtin_cmds = [
            ("goal", "Run until the specified goal is completely finished."),
            ("compact", "Compact the conversation now (summarize history to free up the context window)."),
            ("schedule", "Run an instruction on a recurring schedule or as a one-time timer."),
            ("plan", "Plan carefully before executing a task."),
            ("grill-me", "Interview me to align on a plan."),
            ("teamwork", "Invoke a team of agents to autonomously tackle large projects."),
            ("learn", "Reflect on recent successes or corrections to capture reusable skills or rules."),
            ("help", "Show lite_ls local agent capabilities."),
            ("status", "Show active workspace and proxy status."),
        ]
        commands = [
            {
                "info": {"name": name, "type": 1},
                "description": desc,
            }
            for name, desc in builtin_cmds
        ]
        for wf in scan_workspace_workflows(active_workspace):
            commands.append({
                "info": {"name": wf["name"], "type": 2},
                "description": f"Workflow: {wf['name']}",
            })
        return {"commands": commands}

    loaded_app_state = store.get_kv("app_state")
    app_state: dict[str, Any] = (
        loaded_app_state
        if isinstance(loaded_app_state, dict) and loaded_app_state
        else {"lastSelectedAgentModel": "MODEL_PLACEHOLDER_M26"}
    )

    async def h_fetch_user_info(_body: dict[str, Any]) -> dict[str, Any]:
        return {
            "userSettings": dict(user_settings),
            "email": "proxy@local",
            "name": "Local Proxy",
        }

    async def h_jetbox_write_state(body: dict[str, Any]) -> dict[str, Any]:
        incoming = body.get("appState")
        if isinstance(incoming, dict):
            app_state.update(incoming)
        elif isinstance(body, dict):
            app_state.update(body)
        store.set_kv("app_state", app_state)
        payload = {"appState": dict(app_state)}
        for q in list(app_state_subscribers):
            await q.put(payload)
        return payload

    async def h_jetbox_write_user_config(body: dict[str, Any]) -> dict[str, Any]:
        incoming = body.get("userConfig") if isinstance(body.get("userConfig"), dict) else body
        if isinstance(incoming, dict):
            user_config.update(incoming)
            store.set_kv("user_config", user_config)
        return {"userConfig": dict(user_config)}

    async def h_list_remote_plugins(_body: dict[str, Any]) -> dict[str, Any]:
        return {"plugins": await marketplace.list_plugins()}

    async def h_get_marketplace_featured(_body: dict[str, Any]) -> dict[str, Any]:
        return await marketplace.get_featured()

    async def h_search_marketplace(body: dict[str, Any]) -> dict[str, Any]:
        return await marketplace.search(
            str(body.get("query") or ""),
            group_id=str(body.get("groupId") or ""),
        )

    async def _broadcast_plugins() -> None:
        payload = {"plugins": marketplace.list_installed_plugins()}
        for q in list(plugin_subscribers):
            await q.put(payload)

    async def h_get_marketplace_customization(body: dict[str, Any]) -> dict[str, Any]:
        cust = await marketplace.get_customization(str(body.get("id") or ""))
        return {"customization": cust} if cust else {}

    async def h_install_customization(body: dict[str, Any]) -> dict[str, Any]:
        res = await marketplace.install_customization(str(body.get("id") or ""))
        if res.get("success"):
            await _broadcast_plugins()
        return res

    async def h_delete_plugin(body: dict[str, Any]) -> dict[str, Any]:
        deleted = marketplace.delete_plugin(str(body.get("pluginId") or ""))
        if deleted:
            await _broadcast_plugins()
        return {"deleted": deleted}

    async def h_get_all_plugins(_body: dict[str, Any]) -> dict[str, Any]:
        return {"plugins": marketplace.list_installed_plugins()}

    async def h_get_plugin(body: dict[str, Any]) -> dict[str, Any]:
        pid = str(body.get("pluginId") or "").strip()
        for p in marketplace.list_installed_plugins():
            if pid in (p.get("name"), p.get("installDir"), (p.get("installedFrom") or {}).get("id")):
                return {"plugin": p}
        return {}

    async def _empty(data: dict[str, Any]) -> dict[str, Any]:
        return data

    async def h_update_conversation_annotations(body: dict[str, Any]) -> dict[str, Any]:
        raw_ids = body.get("cascadeIds")
        if isinstance(raw_ids, list):
            cids = [str(i) for i in raw_ids if i]
        else:
            single = str(body.get("cascadeId") or body.get("conversationId") or "")
            cids = [single] if single else []
        annotations = body.get("annotations") if isinstance(body.get("annotations"), dict) else {}
        merge = bool(body.get("mergeAnnotations", True))
        for cid in cids:
            updated = store.update_annotations(cid, annotations, merge=merge)
            if updated is not None:
                await _broadcast_summary_update(cid)
        return {}

    pty_manager = PtyTerminalManager()
    app.state.pty_manager = pty_manager
    snapshots = FileSnapshotStore()
    app.state.snapshots = snapshots

    def _safe_ws_path(raw: str | None) -> Path:
        candidate = _uri_to_path(raw or "") if raw else active_workspace
        if candidate is None:
            return active_workspace
        if not candidate.is_absolute():
            candidate = active_workspace / candidate
        return candidate.resolve()

    async def h_read_file(body: dict[str, Any]) -> JSONResponse | dict[str, Any]:
        raw = str(body.get("uri") or body.get("path") or "")
        if not raw:
            return JSONResponse(status_code=400, content={"code": "invalid_argument", "message": "Missing path/uri"})
        target = _safe_ws_path(raw)
        if not target.is_file():
            return JSONResponse(status_code=404, content={"code": "not_found", "message": f"File not found: {target}"})
        text = target.read_text(encoding="utf-8", errors="replace")
        return {
            "content": text,
            "path": str(target),
            "uri": target.as_uri(),
            "size": str(len(text.encode("utf-8"))),
        }

    async def h_write_file(body: dict[str, Any]) -> JSONResponse | dict[str, Any]:
        raw = str(body.get("uri") or body.get("path") or "")
        if not raw:
            return JSONResponse(status_code=400, content={"code": "invalid_argument", "message": "Missing path/uri"})
        target = _safe_ws_path(raw)
        cid = str(body.get("cascadeId") or body.get("conversationId") or "")
        if cid:
            step_idx = len(store.get_steps(cid, limit=5000))
            snapshots.capture_before_write(cid, step_idx, str(target))
        content = str(body.get("content") or "")
        append = bool(body.get("append", False))
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a" if append else "w", encoding="utf-8") as fh:
            fh.write(content)
        return {"ok": True, "path": str(target), "uri": target.as_uri(), "bytesWritten": len(content.encode("utf-8"))}

    async def h_create_directory(body: dict[str, Any]) -> JSONResponse | dict[str, Any]:
        raw = str(body.get("uri") or body.get("path") or "")
        if not raw:
            return JSONResponse(status_code=400, content={"code": "invalid_argument", "message": "Missing path/uri"})
        target = _safe_ws_path(raw)
        target.mkdir(parents=True, exist_ok=True)
        return {"ok": True, "path": str(target), "uri": target.as_uri()}

    async def h_delete_file_or_directory(body: dict[str, Any]) -> JSONResponse | dict[str, Any]:
        raw = str(body.get("uri") or body.get("path") or "")
        if not raw:
            return JSONResponse(status_code=400, content={"code": "invalid_argument", "message": "Missing path/uri"})
        target = _safe_ws_path(raw)
        if target == active_workspace:
            return JSONResponse(status_code=400, content={"code": "invalid_argument", "message": "Refusing to delete workspace root"})
        if not target.exists():
            return {"deleted": False, "path": str(target)}
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        return {"deleted": True, "path": str(target)}

    async def h_search_files(body: dict[str, Any]) -> dict[str, Any]:
        raw_pattern = str(body.get("pattern") or body.get("query") or "").strip()
        base = _safe_ws_path(str(body.get("path") or body.get("uri") or ""))
        max_results = int(body.get("maxResults") or body.get("max_results") or 200)
        if any(ch in raw_pattern for ch in ("*", "?", "[")):
            text, proto = await execute_tool(
                "find_files", {"pattern": raw_pattern, "path": str(base)}, active_workspace
            )
            results = (proto.get("find") or {}).get("results") or []
            return {"files": results[:max_results], "paths": results[:max_results], "output": text}
        results = await fast_search_files(str(base), query=raw_pattern, max_results=max_results)
        return {"files": results, "paths": results, "output": "\n".join(results)}

    async def h_search_code(body: dict[str, Any]) -> dict[str, Any]:
        query = str(body.get("query") or "").strip()
        if not query:
            return {"matches": [], "totalResults": 0}
        base = _safe_ws_path(str(body.get("path") or body.get("uri") or ""))
        max_results = int(body.get("maxResults") or body.get("max_results") or 200)
        case_sensitive = bool(body.get("caseSensitive") or body.get("case_sensitive") or False)
        is_regex = bool(body.get("isRegex") or body.get("is_regex") or False)
        hits = await fast_search_code(
            str(base),
            query,
            max_results=max_results,
            case_sensitive=case_sensitive,
            is_regex=is_regex,
        )
        lines = [f"{h['path']}:{h['line']}:{h['text']}" for h in hits]
        return {
            "matches": lines,
            "results": hits,
            "totalResults": len(hits),
        }

    async def hs_watch_directory(ws: WebSocket, stream_id: str, body: dict[str, Any]) -> None:
        ws_path = str(_safe_ws_path(str(body.get("path") or body.get("uri") or "")))
        interval = float(body.get("intervalSec") or 1.5)
        async for event in watch_directory(ws_path, interval_sec=interval):
            await ws.send_json({
                "streamId": stream_id,
                "type": "data",
                "payload": event,
            })

    async def h_get_workspace_infos(_body: dict[str, Any]) -> dict[str, Any]:
        infos: list[dict[str, Any]] = []
        for uri in tracked_workspaces:
            p = _uri_to_path(uri)
            if p is None:
                continue
            infos.append({
                "workspaceUri": p.as_uri(),
                "path": str(p),
                "name": p.name,
                "isGitRepo": (p / ".git").exists(),
            })
        return {"workspaceInfos": infos, "workspaces": infos}

    async def h_add_tracked_workspace(body: dict[str, Any]) -> dict[str, Any]:
        raw = str(body.get("workspaceUri") or body.get("uri") or body.get("path") or "").strip()
        if raw:
            p = _safe_ws_path(raw)
            uri = p.as_uri()
            if uri not in tracked_workspaces:
                tracked_workspaces.append(uri)
                store.set_kv("tracked_workspaces", tracked_workspaces)
        return {"workspaceUris": list(tracked_workspaces)}

    async def h_remove_tracked_workspace(body: dict[str, Any]) -> dict[str, Any]:
        raw = str(body.get("workspaceUri") or body.get("uri") or body.get("path") or "").strip()
        if raw:
            p = _safe_ws_path(raw)
            uri = p.as_uri()
            if uri in tracked_workspaces:
                tracked_workspaces.remove(uri)
                store.set_kv("tracked_workspaces", tracked_workspaces)
        return {"workspaceUris": list(tracked_workspaces)}

    async def h_get_sidecars(_body: dict[str, Any]) -> dict[str, Any]:
        return {"sidecars": automations.list_sidecars()}

    async def h_exit(_body: dict[str, Any]) -> dict[str, Any]:
        if on_exit is not None:
            loop = asyncio.get_running_loop()
            loop.call_soon(on_exit)
        return {"ok": True}

    async def h_handle_cascade_user_interaction(body: dict[str, Any]) -> dict[str, Any]:
        cid = str(body.get("cascadeId") or body.get("conversationId") or "")
        approval_id = str(body.get("approvalId") or body.get("interactionId") or body.get("id") or "")
        approved_raw = body.get("approved")
        if approved_raw is None:
            decision = str(body.get("decision") or body.get("action") or "approve").strip().lower()
            approved = decision not in ("deny", "denied", "reject", "rejected", "cancel", "false", "0")
        else:
            approved = bool(approved_raw)
        resolved = False
        if approval_id and approval_id in pending_approvals:
            entry = pending_approvals[approval_id]
            entry["approved"] = approved
            ev = entry.get("event")
            if isinstance(ev, asyncio.Event):
                ev.set()
            resolved = True
        elif cid:
            for aid, entry in list(pending_approvals.items()):
                if entry.get("cascadeId") == cid:
                    entry["approved"] = approved
                    ev = entry.get("event")
                    if isinstance(ev, asyncio.Event):
                        ev.set()
                    resolved = True
        return {
            "accepted": True,
            "resolved": resolved,
            "approved": approved,
            "cascadeId": cid,
            "approvalId": approval_id,
        }

    async def h_acknowledge_cascade_code_edit(body: dict[str, Any]) -> dict[str, Any]:
        return {"acknowledged": True, "cascadeId": str(body.get("cascadeId") or body.get("conversationId") or "")}

    async def h_get_revert_preview(body: dict[str, Any]) -> dict[str, Any]:
        cid = str(body.get("cascadeId") or body.get("conversationId") or "")
        step_idx = int(body.get("stepIndex") if body.get("stepIndex") is not None else -1)
        steps = store.get_steps(cid, limit=5000) if cid else []
        to_remove = sum(1 for s in steps if int(s.get("stepIndex", 0)) > step_idx)
        snap_preview = snapshots.preview_revert(cid, step_idx) if cid else {"files": []}
        return {
            "cascadeId": cid,
            "stepIndex": step_idx,
            "stepsToRemove": to_remove,
            "fileChanges": snap_preview.get("files", []),
        }

    async def h_revert_to_cascade_step(body: dict[str, Any]) -> dict[str, Any]:
        cid = str(body.get("cascadeId") or body.get("conversationId") or "")
        step_idx = int(body.get("stepIndex") if body.get("stepIndex") is not None else -1)
        removed = store.delete_steps_after(cid, step_idx) if cid else 0
        file_revert = (
            snapshots.revert(cid, step_idx)
            if cid
            else {"revertedFiles": [], "deletedFiles": [], "errors": []}
        )
        if cid:
            await _broadcast_state(cid, status="CASCADE_RUN_STATUS_IDLE", fully_idle=True)
            await _broadcast_summary_update(cid)
        return {
            "cascadeId": cid,
            "stepIndex": step_idx,
            "removedSteps": removed,
            "fileRevert": file_revert,
        }

    async def h_cancel_cascade_steps(body: dict[str, Any]) -> dict[str, Any]:
        cid = str(body.get("cascadeId") or body.get("conversationId") or "")
        task = active_tasks.pop(cid, None)
        if task and not task.done():
            task.cancel()
        if cid:
            store.set_status(cid, "IDLE")
            await _broadcast_state(cid, status="CASCADE_RUN_STATUS_IDLE", fully_idle=True)
            await _broadcast_summary_update(cid)
        return {"cancelled": bool(task), "cascadeId": cid}

    async def h_delete_queued_user_input_step(_body: dict[str, Any]) -> dict[str, Any]:
        return {"deleted": False}

    async def h_git_stage(body: dict[str, Any]) -> dict[str, Any]:
        ws = str(_safe_ws_path(str(body.get("workspaceUri") or body.get("path") or "")))
        paths = body.get("paths") if isinstance(body.get("paths"), list) else None
        return await git_stage(ws, [str(p) for p in paths] if paths is not None else None)

    async def h_git_unstage(body: dict[str, Any]) -> dict[str, Any]:
        ws = str(_safe_ws_path(str(body.get("workspaceUri") or body.get("path") or "")))
        paths = body.get("paths") if isinstance(body.get("paths"), list) else None
        return await git_unstage(ws, [str(p) for p in paths] if paths is not None else None)

    async def h_git_commit(body: dict[str, Any]) -> dict[str, Any]:
        ws = str(_safe_ws_path(str(body.get("workspaceUri") or body.get("path") or "")))
        message = str(body.get("message") or "")
        return await git_commit(ws, message)

    async def h_git_discard(body: dict[str, Any]) -> dict[str, Any]:
        ws = str(_safe_ws_path(str(body.get("workspaceUri") or body.get("path") or "")))
        paths = body.get("paths") if isinstance(body.get("paths"), list) else []
        return await git_discard(ws, [str(p) for p in paths])

    async def h_create_terminal(body: dict[str, Any]) -> dict[str, Any]:
        ws_uri = str(body.get("workspaceUri") or body.get("cwd") or "")
        cwd_path = _uri_to_path(ws_uri) if ws_uri else active_workspace
        cwd = str(cwd_path) if cwd_path and cwd_path.is_dir() else str(active_workspace)
        cols = int(body.get("cols") or 80)
        rows = int(body.get("rows") or 24)
        shell = str(body.get("shell") or "").strip() or None
        info = pty_manager.create_terminal(cwd=cwd, shell=shell, cols=cols, rows=rows)
        shell_name = os.path.basename(str(info.get("shell") or "bash")) or "bash"
        info["title"] = str(body.get("title") or shell_name)
        info["cwd"] = cwd
        info["conversationId"] = str(body.get("conversationId") or "")
        info["projectId"] = str(body.get("projectId") or "")
        info["splitGroupId"] = str(body.get("splitFromTerminalId") or "")
        return {"terminal": info}

    async def h_close_terminal(body: dict[str, Any]) -> dict[str, Any]:
        tid = str(body.get("terminalId") or "")
        removed = pty_manager.close_terminal(tid, kill=False)
        return {"closed": removed}

    async def h_kill_terminal(body: dict[str, Any]) -> dict[str, Any]:
        tid = str(body.get("terminalId") or "")
        removed = pty_manager.close_terminal(tid, kill=True)
        return {"closed": removed}

    async def h_send_terminal_input(body: dict[str, Any]) -> dict[str, Any]:
        tid = str(body.get("terminalId") or "")
        try:
            input_offset = int(body.get("inputOffset") or 0)
        except (TypeError, ValueError):
            input_offset = 0

        # Protobuf-JSON oneof from main.js can be either flattened (`resize`/`input`)
        # or wrapped (`action: {case, value}`).
        action = body.get("action") if isinstance(body.get("action"), dict) else {}
        resize_payload = body.get("resize")
        if not isinstance(resize_payload, dict) and action.get("case") == "resize":
            if isinstance(action.get("value"), dict):
                resize_payload = action["value"]
        if isinstance(resize_payload, dict):
            cols = int(resize_payload.get("cols") or 80)
            rows = int(resize_payload.get("rows") or 24)
            ok = pty_manager.resize_terminal(tid, cols, rows)
            return {"ok": ok, "ackedOffset": str(input_offset)}

        raw_bytes = b""
        data = ""
        b64_input = body.get("input")
        if b64_input is None and action.get("case") == "input":
            b64_input = action.get("value")

        if isinstance(b64_input, str) and b64_input:
            try:
                raw_bytes = base64.b64decode(b64_input)
            except Exception:
                # Fallback if caller sent plain UTF-8 string in `input`
                raw_bytes = b64_input.encode("utf-8", errors="replace")
        elif isinstance(b64_input, (bytes, bytearray)):
            raw_bytes = bytes(b64_input)
        elif isinstance(b64_input, list):
            raw_bytes = bytes(int(x) & 0xFF for x in b64_input)
        elif body.get("data"):
            raw_bytes = str(body.get("data")).encode("utf-8", errors="replace")

        ok = await asyncio.to_thread(pty_manager.send_input_bytes, tid, raw_bytes) if raw_bytes else True
        acked = input_offset + len(raw_bytes)
        return {"ok": ok, "ackedOffset": str(acked)}

    async def h_resize_terminal(body: dict[str, Any]) -> dict[str, Any]:
        tid = str(body.get("terminalId") or "")
        cols = int(body.get("cols") or 80)
        rows = int(body.get("rows") or 24)
        return {"ok": pty_manager.resize_terminal(tid, cols, rows)}

    async def hs_stream_terminal_output(ws: WebSocket, stream_id: str, body: dict[str, Any]) -> None:
        tid = str(body.get("terminalId") or "")
        if not tid:
            b64_ready = base64.b64encode(b"lite_ls local terminal ready.\r\n").decode("ascii")
            await ws.send_json({
                "streamId": stream_id,
                "type": "data",
                "payload": {"output": b64_ready, "isScrollback": False},
            })
            await asyncio.Event().wait()
            return
        # Send initial process metadata matching protobuf-es oneof `event`.
        term_info = next((t for t in pty_manager.list_terminals() if t.get("terminalId") == tid), None)
        if term_info:
            shell_name = os.path.basename(str(term_info.get("shell") or "bash")) or "bash"
            await ws.send_json({
                "streamId": stream_id,
                "type": "data",
                "payload": {"title": shell_name},
            })
            if term_info.get("cwd"):
                await ws.send_json({
                    "streamId": stream_id,
                    "type": "data",
                    "payload": {"cwd": str(term_info["cwd"])},
                })
        async for chunk in pty_manager.stream_output(tid):
            b64_chunk = base64.b64encode(chunk.encode("utf-8", errors="replace")).decode("ascii")
            await ws.send_json({
                "streamId": stream_id,
                "type": "data",
                "payload": {"output": b64_chunk, "isScrollback": False},
            })
        term_after = next((t for t in pty_manager.list_terminals() if t.get("terminalId") == tid), None)
        exit_code = int(term_after["exitCode"]) if term_after and term_after.get("exitCode") is not None else 0
        await ws.send_json({
            "streamId": stream_id,
            "type": "data",
            "payload": {"exitCode": exit_code},
        })
        await ws.send_json({"streamId": stream_id, "type": "end", "statusCode": 200})

    async def h_noop(_body: dict[str, Any]) -> dict[str, Any]:
        return {}

    async def hs_jetbox_subscribe_to_state(ws: WebSocket, stream_id: str, _body: dict[str, Any]) -> None:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        app_state_subscribers.append(queue)
        try:
            await ws.send_json({
                "streamId": stream_id,
                "type": "data",
                "payload": {
                    "appState": dict(app_state),
                },
            })
            while True:
                update = await queue.get()
                await ws.send_json({
                    "streamId": stream_id,
                    "type": "data",
                    "payload": update,
                })
        finally:
            try:
                app_state_subscribers.remove(queue)
            except ValueError:
                pass

    async def hs_subscribe_to_nuxes(ws: WebSocket, stream_id: str, _body: dict[str, Any]) -> None:
        await ws.send_json({
            "streamId": stream_id,
            "type": "data",
            "payload": {
                "catalogNuxes": [],
                "ephemeralEvents": [],
                "catalogLoaded": True,
            },
        })
        await asyncio.Event().wait()

    async def h_jetbox_write_summary(body: dict[str, Any]) -> dict[str, Any]:
        cid = str(
            body.get("cascadeId")
            or body.get("conversationId")
            or body.get("trajectoryId")
            or ""
        )
        summary_obj = body.get("summary")
        if isinstance(summary_obj, dict):
            title = str(summary_obj.get("summary") or summary_obj.get("title") or "")
        elif isinstance(summary_obj, str):
            title = summary_obj
        else:
            title = str(body.get("title") or "")
        if cid:
            if store.get_trajectory(cid) is None:
                store.create_trajectory(
                    cascade_id=cid,
                    title=title or "New conversation",
                    model=_resolve_proxy_model(
                        app_state.get("lastSelectedAgentModel"), fallback="gemini-2.5-flash"
                    ),
                )
            elif title:
                store.update_title(cid, title)
            await _broadcast_summary_update(cid)
        return {}

    async def h_jetbox_delete_summary(body: dict[str, Any]) -> dict[str, Any]:
        cid = str(
            body.get("cascadeId")
            or body.get("conversationId")
            or body.get("trajectoryId")
            or ""
        )
        if cid:
            task = active_tasks.pop(cid, None)
            if task and not task.done():
                task.cancel()
            store.delete_trajectory(cid)
            await _broadcast_summary_delete(cid)
        return {}

    async def hs_jetbox_subscribe_to_summaries(ws: WebSocket, stream_id: str, _body: dict[str, Any]) -> None:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        summary_subscribers.append(queue)
        try:
            trajectories = store.list_trajectories()
            await ws.send_json({
                "streamId": stream_id,
                "type": "data",
                "payload": {
                    "updates": {t["cascadeId"]: _to_proto_summary(t) for t in trajectories},
                    "deletes": [],
                },
            })
            while True:
                update = await queue.get()
                await ws.send_json({
                    "streamId": stream_id,
                    "type": "data",
                    "payload": update,
                })
        finally:
            try:
                summary_subscribers.remove(queue)
            except ValueError:
                pass

    async def hs_project_updates_stream(ws: WebSocket, stream_id: str, _body: dict[str, Any]) -> None:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        project_subscribers.append(queue)
        try:
            await ws.send_json({
                "streamId": stream_id,
                "type": "data",
                "payload": {"projectList": {"projectIds": list(projects.keys())}},
            })
            while True:
                update = await queue.get()
                await ws.send_json({
                    "streamId": stream_id,
                    "type": "data",
                    "payload": update,
                })
        finally:
            try:
                project_subscribers.remove(queue)
            except ValueError:
                pass

    async def hs_subscribe_to_plugins(ws: WebSocket, stream_id: str, _body: dict[str, Any]) -> None:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        plugin_subscribers.append(queue)
        try:
            await ws.send_json({
                "streamId": stream_id,
                "type": "data",
                "payload": {"plugins": marketplace.list_installed_plugins()},
            })
            while True:
                update = await queue.get()
                await ws.send_json({
                    "streamId": stream_id,
                    "type": "data",
                    "payload": update,
                })
        finally:
            try:
                plugin_subscribers.remove(queue)
            except ValueError:
                pass

    async def hs_subscribe_to_mcp_server_states(ws: WebSocket, stream_id: str, _body: dict[str, Any]) -> None:
        queue = mcp.subscribe()
        try:
            await ws.send_json({
                "streamId": stream_id,
                "type": "data",
                "payload": {"states": mcp.list_states()},
            })
            while True:
                states = await queue.get()
                await ws.send_json({
                    "streamId": stream_id,
                    "type": "data",
                    "payload": {"states": states},
                })
        finally:
            mcp.unsubscribe(queue)

    async def h_get_mcp_server_states(_body: dict[str, Any]) -> dict[str, Any]:
        return {"states": mcp.list_states()}

    async def h_refresh_mcp_servers(_body: dict[str, Any]) -> dict[str, Any]:
        return {"states": await mcp.refresh_all()}

    async def h_toggle_mcp_server(body: dict[str, Any]) -> dict[str, Any]:
        name = str(body.get("name") or body.get("serverName") or body.get("server") or "").strip()
        if "enabled" in body:
            enabled = bool(body.get("enabled"))
        else:
            enabled = not bool(body.get("disabled"))
        state = await mcp.toggle_server(name, enabled)
        return {"state": state, "states": mcp.list_states()}

    async def h_list_mcp_prompts(_body: dict[str, Any]) -> dict[str, Any]:
        return {"prompts": mcp.list_prompts()}

    async def h_get_mcp_prompt(body: dict[str, Any]) -> dict[str, Any]:
        srv = str(body.get("server") or body.get("serverName") or "")
        name = str(body.get("name") or body.get("promptName") or "")
        args = body.get("arguments") if isinstance(body.get("arguments"), dict) else None
        return await mcp.get_prompt(srv, name, args)

    async def h_list_mcp_resources(_body: dict[str, Any]) -> dict[str, Any]:
        return {"resources": mcp.list_resources()}

    async def h_read_mcp_resource(body: dict[str, Any]) -> dict[str, Any]:
        srv = str(body.get("server") or body.get("serverName") or "")
        uri = str(body.get("uri") or "")
        return await mcp.read_resource(srv, uri)

    async def h_get_mcp_app_resource(body: dict[str, Any]) -> dict[str, Any]:
        srv = str(body.get("server") or body.get("serverName") or "")
        uri = str(body.get("uri") or body.get("resourceUri") or "")
        return await mcp.read_resource(srv, uri)

    async def h_call_mcp_app_tool(body: dict[str, Any]) -> dict[str, Any]:
        srv = str(body.get("server") or body.get("serverName") or "")
        tool = str(body.get("tool") or body.get("toolName") or body.get("name") or "")
        args = body.get("arguments") if isinstance(body.get("arguments"), dict) else {}
        return await mcp.call_tool(srv, tool, args)

    async def h_launch_mcp_app(body: dict[str, Any]) -> dict[str, Any]:
        srv = str(body.get("server") or body.get("serverName") or "")
        uri = str(body.get("uri") or body.get("resourceUri") or "")
        return {"ok": True, "serverName": srv, "uri": uri}

    async def h_index_workspace(body: dict[str, Any]) -> dict[str, Any]:
        target = _safe_ws_path(str(body.get("path") or body.get("uri") or ""))
        return await asyncio.to_thread(code_index.index_workspace, target)

    async def h_get_index_status(_body: dict[str, Any]) -> dict[str, Any]:
        return code_index.status()

    async def h_transcribe_audio(body: dict[str, Any]) -> dict[str, Any]:
        audio_b64 = str(body.get("audio") or body.get("audioBase64") or "").strip()
        mime = str(body.get("mimeType") or "audio/webm").strip()
        if not audio_b64:
            return {"ok": False, "text": "", "error": "No audio data provided"}
        try:
            raw_audio = base64.b64decode(audio_b64)
        except Exception as exc:
            return {"ok": False, "text": "", "error": f"Invalid base64 audio: {exc}"}
        ext = "webm" if "webm" in mime else ("wav" if "wav" in mime else "mp3")
        try:
            client = proxy._get_client() if hasattr(proxy, "_get_client") else None
            if client is not None:
                headers = proxy._headers() if hasattr(proxy, "_headers") else {}
                headers.pop("Content-Type", None)
                resp = await client.post(
                    f"{proxy.base_url}/v1/audio/transcriptions",
                    headers=headers,
                    files={"file": (f"audio.{ext}", raw_audio, mime)},
                    data={"model": str(body.get("model") or "whisper-1")},
                    timeout=30.0,
                )
                if resp.status_code == 200:
                    payload = resp.json()
                    return {"ok": True, "text": str(payload.get("text") or ""), "raw": payload}
                return {
                    "ok": False,
                    "text": "",
                    "error": f"agy-proxy transcription HTTP {resp.status_code}",
                }
        except Exception as exc:
            return {"ok": False, "text": "", "error": str(exc)}
        return {"ok": False, "text": "", "error": "Audio transcription endpoint unavailable"}

    async def hs_watch_version_control_state(ws: WebSocket, stream_id: str, body: dict[str, Any]) -> None:
        ws_uri = str(body.get("workspaceUri") or body.get("path") or "")
        ws_path = str(_safe_ws_path(ws_uri))
        initial = await get_vcs_state(ws_path)
        await ws.send_json({
            "streamId": stream_id,
            "type": "data",
            "payload": {
                "state": {
                    **initial,
                    "stagedChanges": initial.get("staged", []),
                    "unstagedChanges": initial.get("unstaged", []),
                },
                "environmentState": 2,
            },
        })
        first = True
        async for snap in watch_vcs_state(ws_path, interval_sec=2.0):
            if first:
                first = False
                continue
            await ws.send_json({
                "streamId": stream_id,
                "type": "data",
                "payload": {
                    "state": {
                        **snap,
                        "stagedChanges": snap.get("staged", []),
                        "unstagedChanges": snap.get("unstaged", []),
                    },
                    "environmentState": 2,
                },
            })

    async def h_manage_sidecar(body: dict[str, Any]) -> dict[str, Any]:
        return await automations.handle_manage(body)

    async def h_get_sidecar_events(body: dict[str, Any]) -> dict[str, Any]:
        sid = str(body.get("sidecarId") or "")
        return {"events": store.list_sidecar_events(sid)}

    async def h_resolve_sidecar_config(body: dict[str, Any]) -> dict[str, Any]:
        sid = str(body.get("sidecarId") or "")
        sc = store.get_sidecar(sid)
        return {"resolvedConfig": sc["config"] if sc else {}}

    async def hs_subscribe_to_sidecars(ws: WebSocket, stream_id: str, _body: dict[str, Any]) -> None:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        automations.subscribers.append(queue)
        try:
            await ws.send_json({
                "streamId": stream_id,
                "type": "data",
                "payload": {"sidecars": automations.list_sidecars()},
            })
            while True:
                update = await queue.get()
                await ws.send_json({
                    "streamId": stream_id,
                    "type": "data",
                    "payload": update,
                })
        finally:
            try:
                automations.subscribers.remove(queue)
            except ValueError:
                pass

    async def hs_get_sidecar_logs(ws: WebSocket, stream_id: str, body: dict[str, Any]) -> None:
        sid = str(body.get("sidecarId") or "")
        events = store.list_sidecar_events(sid, limit=100)
        lines = [f"[{e['kind']}] {e['message']}" for e in reversed(events)]
        await ws.send_json({
            "streamId": stream_id,
            "type": "data",
            "payload": {"lines": lines},
        })
        await asyncio.Event().wait()

    async def hs_stream_agent_state_updates(ws: WebSocket, stream_id: str, body: dict[str, Any]) -> None:
        cid = str(body.get("conversationId") or body.get("cascadeId") or "")
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        if cid:
            state_subscribers.setdefault(cid, []).append(queue)
        try:
            initial_traj = store.get_trajectory(cid) if cid else None
            is_running = bool(initial_traj and initial_traj.get("status") == "RUNNING")
            initial_payload = _build_state_update(
                cid,
                status="CASCADE_RUN_STATUS_RUNNING" if is_running else "CASCADE_RUN_STATUS_IDLE",
                fully_idle=not is_running,
            )
            await ws.send_json({
                "streamId": stream_id,
                "type": "data",
                "payload": initial_payload,
            })
            while True:
                update = await queue.get()
                await ws.send_json({
                    "streamId": stream_id,
                    "type": "data",
                    "payload": update,
                })
        finally:
            if cid and cid in state_subscribers:
                try:
                    state_subscribers[cid].remove(queue)
                except ValueError:
                    pass
                if not state_subscribers[cid]:
                    state_subscribers.pop(cid, None)

    handlers: dict[str, Any] = {
        "Heartbeat": h_heartbeat,
        "GetStatus": h_get_status,
        "GetAuthStatus": h_get_auth_status,
        "GetUserStatus": h_get_user_status,
        "GetUserSettings": h_get_user_settings,
        "SetUserSettings": h_set_user_settings,
        "GetPermissionSettings": h_get_permission_settings,
        "UpdatePermissionSettings": h_update_permission_settings,
        "GetAvailableModels": h_get_available_models,
        "GetCascadeModelConfigData": h_get_cascade_model_config_data,
        "GetUserQuotaSummary": h_get_user_quota_summary,
        "RetrieveUserQuotaSummary": h_retrieve_user_quota_summary,
        "GetAllCascadeTrajectories": h_get_all_cascade_trajectories,
        "GetCascadeTrajectory": h_get_cascade_trajectory,
        "GetCascadeTrajectorySteps": h_get_cascade_trajectory_steps,
        "StartCascade": h_start_cascade,
        "ForkConversation": h_fork_conversation,
        "SendUserCascadeMessage": h_send_user_cascade_message,
        "DeleteCascadeTrajectory": h_delete_cascade_trajectory,
        "CancelCascadeInvocation": h_cancel_cascade_invocation,
        "CancelCascadeSteps": h_cancel_cascade_steps,
        "DeleteQueuedUserInputStep": h_delete_queued_user_input_step,
        "ForceStopCascadeTree": h_force_stop_cascade_tree,
        "HandleCascadeUserInteraction": h_handle_cascade_user_interaction,
        "AcknowledgeCascadeCodeEdit": h_acknowledge_cascade_code_edit,
        "GetRevertPreview": h_get_revert_preview,
        "RevertToCascadeStep": h_revert_to_cascade_step,
        "RecordAnalyticsEvent": h_record_analytics_event,
        "RecordError": h_noop,
        "RecordObservabilityData": h_noop,
        "SetMendelFlagOverrides": h_set_mendel_flag_overrides,
        "GetLocalUserInfo": h_get_local_user_info,
        "GetServerConfiguration": h_get_server_configuration,
        "GetMendelFlags": h_get_mendel_flags,
        "HasAuthToken": h_has_auth_token,
        "ListProjects": h_list_projects,
        "ReadProjects": h_read_projects,
        "ResolveFolder": h_resolve_folder,
        "ReadDir": h_read_dir,
        "ReadFile": h_read_file,
        "WriteFile": h_write_file,
        "CreateDirectory": h_create_directory,
        "DeleteFileOrDirectory": h_delete_file_or_directory,
        "SearchFiles": h_search_files,
        "SearchCode": h_search_code,
        "GetWorkspaceInfos": h_get_workspace_infos,
        "AddTrackedWorkspace": h_add_tracked_workspace,
        "RemoveTrackedWorkspace": h_remove_tracked_workspace,
        "GitStage": h_git_stage,
        "GitUnstage": h_git_unstage,
        "GitCommit": h_git_commit,
        "GitDiscard": h_git_discard,
        "StatUri": h_stat_uri,
        "GetRepoInfos": h_get_repo_infos,
        "CreateProject": h_create_project,
        "FetchAdminControls": h_fetch_admin_controls,
        "GetAllSkills": h_get_all_skills,
        "FetchUserInfo": h_fetch_user_info,
        "WarmUpEnvironment": h_noop,
        "JetboxWriteState": h_jetbox_write_state,
        "JetboxReadAppState": lambda _b: _empty({"appState": dict(app_state)}),
        "JetboxReadUserConfig": lambda _b: _empty({"userConfig": dict(user_config)}),
        "JetboxWriteUserConfig": h_jetbox_write_user_config,
        "GetTokenBase": lambda _b: _empty({}),
        "GetLoadCodeAssist": lambda _b: _empty({
            "response": {
                "currentTier": {"id": "free-tier", "name": "agy-proxy"},
                "cloudaicompanionProject": "",
            }
        }),
        "ListBackgroundTasks": lambda _b: _empty({"tasks": []}),
        "GetAllPlugins": h_get_all_plugins,
        "GetPlugin": h_get_plugin,
        "GetMarketplaceCustomization": h_get_marketplace_customization,
        "InstallCustomization": h_install_customization,
        "DeletePlugin": h_delete_plugin,
        "GetContribVariants": lambda _b, _c: (200, {"variants": []}),
        "GetCustomizationStates": lambda _b: _empty({"states": []}),
        "GetRemoteControlInfo": lambda _b: _empty({"enabled": False}),
        "ListRemotePlugins": h_list_remote_plugins,
        "ListPluginAuthProviders": lambda _b: _empty({"providers": [], "catalogMcpServers": []}),
        "ListPluginPermissionGrants": lambda _b: _empty({"grants": []}),
        "GetMarketplacePluginUpdates": lambda _b: _empty({"updates": []}),
        "DismissMarketplacePluginUpdates": h_noop,
        "GetMarketplaceFeatured": h_get_marketplace_featured,
        "SearchMarketplace": h_search_marketplace,
        "ListContextProviders": lambda _b: _empty({"providers": []}),
        "GetMcpServerStates": h_get_mcp_server_states,
        "RefreshMcpServers": h_refresh_mcp_servers,
        "ToggleMcpServer": h_toggle_mcp_server,
        "ListMcpPrompts": h_list_mcp_prompts,
        "GetMcpPrompt": h_get_mcp_prompt,
        "ListMcpResources": h_list_mcp_resources,
        "ReadMcpResource": h_read_mcp_resource,
        "GetMcpAppResource": h_get_mcp_app_resource,
        "CallMcpAppTool": h_call_mcp_app_tool,
        "LaunchMcpApp": h_launch_mcp_app,
        "IndexWorkspace": h_index_workspace,
        "GetIndexStatus": h_get_index_status,
        "TranscribeAudio": h_transcribe_audio,
        "GetSlashCommands": h_get_slash_commands,
        "GetAllWorkflows": h_get_all_workflows,
        "GetAllRules": h_get_all_rules,
        "GetAgentScripts": lambda _b: _empty({"scripts": []}),
        "GetInputCompletion": lambda _b: _empty({"completions": []}),
        "JetboxWriteSummary": h_jetbox_write_summary,
        "JetboxDeleteSummary": h_jetbox_delete_summary,
        "ListTerminals": lambda _b: _empty({"terminals": pty_manager.list_terminals()}),
        "CreateTerminal": h_create_terminal,
        "CloseTerminal": h_close_terminal,
        "KillTerminal": h_kill_terminal,
        "SendTerminalInput": h_send_terminal_input,
        "ResizeTerminal": h_resize_terminal,
        "GetSidecars": h_get_sidecars,
        "Exit": h_exit,
        "ManageSidecar": h_manage_sidecar,
        "GetSidecarEvents": h_get_sidecar_events,
        "ListSidecarLogFiles": lambda _b: _empty({"logFilenames": []}),
        "ResolveSidecarConfig": h_resolve_sidecar_config,
        "ListConversationSidecars": lambda _b: _empty({"sidecars": []}),
        "UpdateConversationAnnotations": h_update_conversation_annotations,
    }

    stream_handlers: dict[str, Any] = {
        "JetboxSubscribeToState": hs_jetbox_subscribe_to_state,
        "SubscribeToNuxes": hs_subscribe_to_nuxes,
        "JetboxSubscribeToSummaries": hs_jetbox_subscribe_to_summaries,
        "ProjectUpdatesStream": hs_project_updates_stream,
        "SubscribeToPlugins": hs_subscribe_to_plugins,
        "SubscribeToMcpServerStates": hs_subscribe_to_mcp_server_states,
        "WatchVersionControlState": hs_watch_version_control_state,
        "SubscribeToSidecars": hs_subscribe_to_sidecars,
        "GetSidecarLogs": hs_get_sidecar_logs,
        "StreamTerminalOutput": hs_stream_terminal_output,
        "StreamAgentStateUpdates": hs_stream_agent_state_updates,
        "WatchDirectory": hs_watch_directory,
    }

    @app.api_route(f"{SERVICE_PREFIX}/{{method}}", methods=["POST", "GET"])
    async def dispatch_rpc(method: str, request: Request) -> Any:
        if enforce_auth and not _is_authorized_request(request.headers):
            return JSONResponse(
                status_code=403,
                content={"code": "permission_denied", "message": "Invalid CSRF or bootstrap token"},
            )
        rpc_hits[method] += 1
        ctype = (request.headers.get("content-type") or "").lower()
        body: dict[str, Any] = {}
        if request.method == "GET":
            msg_param = request.query_params.get("message", "")
            if msg_param:
                try:
                    parsed = json.loads(unquote(msg_param))
                    if isinstance(parsed, dict):
                        body = parsed
                except json.JSONDecodeError:
                    body = {"_rawQueryMessage": msg_param[:120]}
        else:
            raw = await request.body()
            if raw.strip():
                if "json" in ctype or not ctype:
                    try:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            body = parsed
                    except json.JSONDecodeError as exc:
                        return JSONResponse(
                            status_code=400,
                            content={"code": "invalid_argument", "message": f"Invalid JSON: {exc}"},
                        )
                else:
                    # Track binary/proto Connect-RPC calls without failing noisily on parsing.
                    body = {"_contentType": ctype, "_bytes": len(raw)}

        handler = handlers.get(method)
        if handler is None:
            unimplemented_hits[method] += 1
            print(f"[lite_ls] unimplemented RPC: {request.method} {method} ({ctype or 'no-content-type'})")
            return JSONResponse(
                status_code=501,
                content={
                    "code": "unimplemented",
                    "message": f"{method} is not implemented in lite_ls",
                },
            )

        return await handler(body)

    @app.api_route("/exa.{service}/{method}", methods=["POST", "GET"])
    async def dispatch_other_exa_rpc(service: str, method: str, request: Request) -> JSONResponse:
        full = f"exa.{service}/{method}"
        other_service_hits[full] += 1
        print(f"[lite_ls] unimplemented service RPC: {request.method} {full}")
        return JSONResponse(
            status_code=501,
            content={"code": "unimplemented", "message": f"{full} is not implemented in lite_ls"},
        )

    @app.websocket("/connect-websocket")
    async def connect_websocket(ws: WebSocket) -> None:
        if enforce_auth and not _is_authorized_request(ws.headers, ws.query_params):
            await ws.close(code=4403, reason="Invalid CSRF or bootstrap token")
            return
        await ws.accept()
        print("[lite_ls] WebSocket /connect-websocket connected")
        ws_streams: dict[str, asyncio.Task[Any]] = {}
        ws_send_lock = asyncio.Lock()

        class _LockedWebSocket:
            def __init__(self, inner: WebSocket) -> None:
                self._inner = inner

            async def send_json(self, data: Any) -> None:
                async with ws_send_lock:
                    await self._inner.send_json(data)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        locked_ws = _LockedWebSocket(ws)

        async def _safe_send(data: dict[str, Any]) -> bool:
            try:
                await locked_ws.send_json(data)
                return True
            except (WebSocketDisconnect, RuntimeError):
                return False

        async def _run_stream(stream_id: str, method: str, s_handler: Any, body: dict[str, Any]) -> None:
            try:
                await s_handler(locked_ws, stream_id, body)
            except (asyncio.CancelledError, WebSocketDisconnect, RuntimeError):
                return
            except Exception as exc:
                await _safe_send({
                    "streamId": stream_id,
                    "type": "end",
                    "statusCode": 500,
                    "error": f"{method}: {exc}",
                })
            finally:
                ws_streams.pop(stream_id, None)

        try:
            while True:
                raw_text = await ws.receive_text()
                try:
                    frame = json.loads(raw_text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(frame, dict):
                    continue
                ftype = frame.get("type")
                stream_id = frame.get("streamId")
                if not stream_id:
                    continue

                if ftype in ("cancel", "end"):
                    existing = ws_streams.pop(stream_id, None)
                    if existing and not existing.done():
                        existing.cancel()
                    continue

                if ftype != "start":
                    continue

                procedure = str(frame.get("procedure") or "")
                payload = frame.get("payload")
                body = payload if isinstance(payload, dict) else {}

                if procedure.startswith(f"{SERVICE_PREFIX}/"):
                    method = procedure[len(SERVICE_PREFIX) + 1 :]
                    rpc_hits[method] += 1
                    is_stream = bool(frame.get("stream"))

                    s_handler = stream_handlers.get(method)
                    if s_handler is not None:
                        existing = ws_streams.pop(stream_id, None)
                        if existing and not existing.done():
                            existing.cancel()
                        ws_streams[stream_id] = asyncio.create_task(
                            _run_stream(stream_id, method, s_handler, body)
                        )
                        continue

                    handler = handlers.get(method)
                    if handler is None:
                        unimplemented_hits[method] += 1
                        print(f"[lite_ls] WS unimplemented RPC: {method} (stream={is_stream})")
                        if not await _safe_send({
                            "streamId": stream_id,
                            "type": "end",
                            "statusCode": 501,
                            "error": f"{method} is not implemented in lite_ls",
                        }):
                            break
                        continue
                    try:
                        res = await handler(body)
                        if isinstance(res, JSONResponse):
                            try:
                                err_payload = json.loads(bytes(res.body).decode("utf-8", "replace"))
                            except Exception:
                                err_payload = {"message": f"status {res.status_code}"}
                            if not await _safe_send({
                                "streamId": stream_id,
                                "type": "end",
                                "statusCode": res.status_code,
                                "error": err_payload.get("message", str(err_payload)),
                            }):
                                break
                        else:
                            if not await _safe_send({
                                "streamId": stream_id,
                                "type": "data",
                                "payload": res,
                            }):
                                break
                            if not await _safe_send({
                                "streamId": stream_id,
                                "type": "end",
                                "statusCode": 200,
                            }):
                                break
                    except Exception as exc:
                        if not await _safe_send({
                            "streamId": stream_id,
                            "type": "end",
                            "statusCode": 500,
                            "error": str(exc),
                        }):
                            break
                else:
                    full = procedure.lstrip("/")
                    other_service_hits[full] += 1
                    print(f"[lite_ls] WS unimplemented service RPC: {full}")
                    if not await _safe_send({
                        "streamId": stream_id,
                        "type": "end",
                        "statusCode": 501,
                        "error": f"{full} is not implemented in lite_ls",
                    }):
                        break
        except WebSocketDisconnect:
            print("[lite_ls] WebSocket /connect-websocket disconnected")
        finally:
            for t in list(ws_streams.values()):
                if not t.done():
                    t.cancel()
            ws_streams.clear()

    @app.get("/{full_path:path}")
    async def serve_ui(full_path: str, request: Request) -> Response:
        if resolved_ui_dir is None:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "Official Antigravity Web UI bundle not found.",
                    "hint": "Start lite_ls with --extract-ui or pass --ui-dir <path>.",
                    "proxyUrl": proxy.base_url,
                },
            )

        root = resolved_ui_dir.resolve()
        rel = full_path.lstrip("/")
        if rel:
            candidate = (root / rel).resolve()
            if str(candidate).startswith(str(root) + os.sep) and candidate.is_file():
                cache_ctrl = "public, max-age=3600"
                if rel.endswith((".js", ".css", ".json", ".svg")) and candidate.stat().st_size <= 25 * 1024 * 1024:
                    raw_bytes, gz_bytes, etag, media_type = _load_cached_asset(candidate, rel)
                    if request.headers.get("if-none-match") == etag:
                        return Response(
                            status_code=304,
                            headers={"ETag": etag, "Cache-Control": cache_ctrl},
                        )
                    accept_enc = (request.headers.get("accept-encoding") or "").lower()
                    if "gzip" in accept_enc:
                        return Response(
                            content=gz_bytes,
                            media_type=media_type,
                            headers={
                                "Content-Encoding": "gzip",
                                "Vary": "Accept-Encoding",
                                "ETag": etag,
                                "Cache-Control": cache_ctrl,
                            },
                        )
                    return Response(
                        content=raw_bytes,
                        media_type=media_type,
                        headers={"ETag": etag, "Cache-Control": cache_ctrl},
                    )
                media_type, _ = mimetypes.guess_type(str(candidate))
                return FileResponse(candidate, media_type=media_type, headers={"Cache-Control": cache_ctrl})

        # Serve index.html for "/" and SPA routes.
        index_path = root / "index.html"
        html = index_path.read_text(encoding="utf-8", errors="replace")
        return HTMLResponse(_inject_app_config(html, csrf_token=csrf_token))

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Experimental lightweight language_server replacement")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=45900)
    parser.add_argument(
        "--http_server_port",
        type=int,
        default=None,
        help="Electron-compatible HTTP port flag (supports 0 for ephemeral OS-assigned port)",
    )
    parser.add_argument("--https_server_port", type=int, default=0)
    parser.add_argument("--stamp", action="store_true", help="Print build stamp and exit 0")
    parser.add_argument("--standalone", action="store_true")
    parser.add_argument("--override_ide_name", default="")
    parser.add_argument("--subclient_type", default="")
    parser.add_argument("--override_ide_version", default="")
    parser.add_argument("--override_user_agent_name", default="")
    parser.add_argument("--app_data_dir", default="")
    parser.add_argument("--api_server_url", default="")
    parser.add_argument("--cloud_code_endpoint", default="")
    parser.add_argument("--enable_sidecars", action="store_true")
    parser.add_argument("--host_bridge_url", default="")
    parser.add_argument("--read_host_bridge_token_from_stdin", action="store_true")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--exit_on_stdin_close", action="store_true")
    parser.add_argument("--proxy-url", default=os.environ.get("LITE_LS_PROXY_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--proxy-api-key", default=os.environ.get("LITE_LS_PROXY_KEY", ""))
    parser.add_argument(
        "--ui-dir",
        default=str(DEFAULT_UI_DIR),
        help="Path to extracted Antigravity Web UI bundle (default: ~/.config/agy-proxy/web_ui)",
    )
    parser.add_argument(
        "--extract-ui",
        action="store_true",
        help="Auto-extract Web UI from language_server binary if --ui-dir is missing",
    )
    parser.add_argument(
        "--lite-only",
        action="store_true",
        help="Disable official Web UI bundle and serve only the built-in minimal test page",
    )
    default_csrf = (
        os.environ.get("ANTIGRAVITY_SERVER_CSRF_TOKEN")
        or os.environ.get("LITE_LS_CSRF_TOKEN")
        or "lite-ls-local"
    )
    parser.add_argument("--csrf-token", "--csrf_token", dest="csrf_token", default=default_csrf)
    parser.add_argument(
        "--write-discovery",
        action="store_true",
        help="Write hub_<port>.json into ~/.gemini/antigravity/daemon/ matching official language_server",
    )
    parser.add_argument(
        "--db",
        default=str(Path.home() / ".config" / "agy-proxy" / "lite_ls.sqlite3"),
        help="SQLite file path for trajectories (use :memory: for ephemeral runs)",
    )
    parser.add_argument(
        "--workspace",
        default=os.environ.get("LITE_LS_WORKSPACE", os.getcwd()),
        help="Active workspace directory for local coding agent tools",
    )
    parser.add_argument(
        "--no-agent",
        action="store_true",
        help="Disable local tool-calling agent loop (pure chat mode)",
    )
    parser.add_argument(
        "--system-prompt-file",
        default="",
        help="Load initial system prompt override (mode='replace') from a file",
    )
    args, _unknown = parser.parse_known_args()

    if args.stamp:
        print("Built at CL: 0", flush=True)
        return

    if args.db != ":memory:":
        Path(args.db).parent.mkdir(parents=True, exist_ok=True)

    resolved_ui = None
    if not args.lite_only:
        resolved_ui = resolve_ui_dir(args.ui_dir, auto_extract=args.extract_ui)
        if resolved_ui:
            print(f"[lite_ls] Serving official Antigravity Web UI from: {resolved_ui}", flush=True)
        else:
            print(
                f"[lite_ls] Official Web UI not found at {args.ui_dir} "
                "(pass --extract-ui to extract from language_server). Falling back to /lite UI.",
                flush=True,
            )

    bind_port = args.http_server_port if args.http_server_port is not None else args.port
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((args.host, bind_port))
    sock.listen(128)
    actual_port = int(sock.getsockname()[1])

    discovery_path = None
    if args.write_discovery:
        discovery_path = write_discovery_file(
            daemon_dir=DEFAULT_DAEMON_DIR,
            http_port=actual_port,
            csrf_token=args.csrf_token,
        )
        print(f"[lite_ls] Wrote discovery file: {discovery_path}", flush=True)

    server_ref: dict[str, uvicorn.Server] = {}

    def _request_exit() -> None:
        srv = server_ref.get("server")
        if srv is not None:
            srv.should_exit = True

    app = create_app(
        proxy_url=args.proxy_url,
        proxy_api_key=args.proxy_api_key,
        db_path=args.db,
        ui_dir=resolved_ui,
        use_official_ui=resolved_ui is not None,
        csrf_token=args.csrf_token,
        workspace_dir=args.workspace,
        agent_mode=not args.no_agent,
        system_prompt_file=args.system_prompt_file or None,
        on_exit=_request_exit,
    )

    if args.read_host_bridge_token_from_stdin or args.exit_on_stdin_close:
        def _stdin_watcher() -> None:
            got_token = False
            try:
                for line in sys.stdin:
                    stripped = line.strip()
                    if args.read_host_bridge_token_from_stdin and not got_token and stripped:
                        app.state.host_bridge_token = stripped
                        got_token = True
            except Exception:
                pass
            if args.exit_on_stdin_close:
                _request_exit()

        threading.Thread(target=_stdin_watcher, daemon=True).start()

    config = uvicorn.Config(app, host=args.host, port=actual_port, log_level="info")
    server = uvicorn.Server(config)
    server_ref["server"] = server

    print(f"Language server listening on loopback port at {actual_port} for HTTP", flush=True)
    try:
        server.run(sockets=[sock])
    finally:
        try:
            sock.close()
        except OSError:
            pass
        if discovery_path and discovery_path.exists():
            try:
                discovery_path.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    main()

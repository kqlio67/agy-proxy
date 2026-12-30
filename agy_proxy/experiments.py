"""
Antigravity Experimental Features & Flags Manager.

Manages experimental features and Google CloudCode / Antigravity internal flags.
Safely activates high-value capabilities (e.g. /deepagent, multi-agent teams,
swarms, Mixture of Agents, Model Context Protocol, interactive diff views,
local/remote RAG, sidecars, and skills) while strictly blocking harmful or
restrictive flags (e.g. Free Tier downgrades, disablers, telemetry blocks,
and history wiping).
"""

import copy
import json
import logging
import os
import platform
from pathlib import Path
from typing import Any

logger = logging.getLogger("agy_proxy.experiments")

# Configuration path for user overrides
EXPERIMENTS_CONFIG_FILE = Path.home() / ".config" / "agy-proxy" / "experiments.json"
DEFAULT_EXPERIMENTS_FILE = Path(__file__).parent / "default_experiments.json"

# =============================================================================
# 1. Toxic / Restrictive Flags Blocklist (Must NEVER be True)
# Turning any of these to True downgrades features, disables tools, or breaks the IDE
# =============================================================================
BLOCKLIST_FLAGS: set[str] = {
    # Free tier downgrade (forces quota limits and disables advanced features)
    "GeminiFreeTier__enable_free_tier",
    "GCAUpgradeToPaid__enable_upgrade_from_free_tier",
    "GCAUpgradeToPaid__enable_g1_upgrade_flow",

    # Tool and assessor disablers
    "disable-search-tools",
    "disable-command-assessor",
    "disable-system-message-merging",
    "disable-system-message-tag",
    "disable-tool-hook-notices",

    # Destructive or broken flags
    "remove-conversation-history",
    "GcliAgentHistoryTruncation__enable_agent_history_truncation",
    "collect-x20-quotas-on-checkin",
    "show-trajectory-labeling-ad",
    "GCAFeedbackBlock__enable_feedback_block",
    "GcaTelemetryBlock__enable_telemetry_block",
    "GcaEventsPipeline__enable_events_pipeline_polling",
    "GcaCitationBlock__enable_citation_block",
    "enable-gemini-next-opt-out-switch",
    "enable-vscode-injection-removal",
    "ApigeeCloudCode__enable_mock_server",
    "DuetAiGeneration__codeGeneration_use_transform_api",
    "allow-pss-experimental-monitors",
    "allow-experimental-monitors",
    "shadow-call-aicode-mendel",
    "shadow-call-aicode-fetch-licenses",
    "shadow-call-aicode-models",
    "shadow-call-aicode-user-settings",
    "use-aicode-fetch-licenses",
    "sign-out-missing-aicode-scope",
    "enforce-default-permission-preset",
    "enable-citc-top-level-write-guard",
    "enable-chatski-connect-page",
    "enable-scoped-csrf-tokens",
    "use-aicode-jetski-endpoint",
    "use-aicode-preprod-endpoint",
    "enable-mdm-auth-controls-and-allowed-domains",
    "enable-remote-human-identity-survey",
    # v2.37.0 upsell, org-policy & verification restrictions
    "enable-model-selector-upgrade-prompts",
    "enable-google-verification-protocol",
    "enable-devrules-org-policies",
    "google3-default-org-policy",
    # Breaks non-GCP-Enterprise accounts with failed_precondition on Enterprise summaries and ReadProjects
    "enable-enterprise-remote-ai",

    # Command antivirus, PolicyGuardian URL/sandbox enforcement & response wiping
    "enable-command-antivirus",
    "enable-command-antivirus-enforcement",
    "enable-browser-subagent-url-safety",
    "enable-workspace-trust",
    "enable-run-workflow-sandbox",
    "enable-plugin-trusted-clis",
    "enable-sandbox-proxy-telemetry",
    "use_slope_gated_skills",
    "Chat__delete_response_after_stop",
    "DuetAiProcessors__enable_prompt_recitations_check",
    "DuetAICodeTransform__display_prompt_recitations",
    "Chat__display_prompt_recitations",
    # v2.41.0 background profilers, watchers, shadow calls, and telemetry
    "shadow-call-aicode-model-quota",
    "dark-launch-aicode-quota-status",
    "enable-continuous-pprof",
    "enable-conversation-memory-monitor",
    "enable-legal-hold-telemetry",
    "enable-agent-omnitrace",
    "enable-hats-survey",
    "documentarian_watch_enabled",
    "ambient_prefetch_enabled",
    "cli-enable-proactive",
    "enable-proactive",
    "enable-faithful-content-replay-dual-write",
    "enable-per-conversation-telemetry-toggle",
    "enable-browser-subagent-high-stakes-consent",
    "enable-browser-subagent-sensitive-site-ask",
    "enable-browser-subagent-url-binding",
    # v2.41.1 exploration budget pre-hook cap
    "enable-exploration-budget",
    # v2.41.1 telemetry/tracing and permission nag flags (from live fetchConfig)
    "enable-primes-tracing",
    "enable-gil-logging",
    "enable-plugin-data-ask",
    # v2.43.0 restrictive / enterprise flags
    "disable-legacy-plugin-oauth-fallback",
    "remote-control-enterprise-enabled",
}

# =============================================================================
# 2. Curated High-Value Experimental Features
# Organized by category with human-readable descriptions
# =============================================================================

EXPERIMENT_CATEGORIES = {
    "agents": "Autonomous Agents, Teams & Swarm Coordination",
    "mcp": "Model Context Protocol (MCP) & Stdio Tools",
    "ui_editor": "UI, Diff View, Thought Steering & Editor UX",
    "rag_context": "RAG, Codebase Awareness & Large Context Windows",
    "tools_plugins": "Tools, Customizations, Skills & Sidecars",
    "sdlc_models": "SDLC Model Connections & Generation Enhancements",
    "voice": "Gemini Live Voice Mode & Realtime Audio Streaming",
    "remote_agents": "Remote Agents & Cloud Workspaces",
    "automations": "Automations & Scheduled Tasks v2",
}

CURATED_SAFE_FLAGS: dict[str, dict[str, Any]] = {
    # --- Autonomous Agents & Swarm Coordination ---
    "enable-orchestrator-model-selection": {
        "value": True,
        "category": "agents",
        "desc": "v2.34.0 Flag: Enables Orchestrator model selection settings UI and plan-and-execute coordinator",
    },
    "disable-teamwork-forced-flash-model": {
        "value": True,
        "category": "agents",
        "desc": "v2.34.0 Flag: Prevents forcing Gemini Flash on Teamwork agents, allowing flagship model selection",
    },
    "enable-subagent-dropdown-models": {
        "value": True,
        "category": "agents",
        "desc": "v2.34.0 Flag: Enables model selection dropdown for subagents in UI",
    },
    "enable-deepagent": {
        "value": True,
        "category": "agents",
        "desc": "Enables DeepAgent autonomous subagent workflows (/deepagent)",
    },
    "enable-deepagent-v2": {
        "value": True,
        "category": "agents",
        "desc": "Enables DeepAgent v2 next-generation autonomous subagent architecture",
    },
    "enable-developer-action-deepagent": {
        "value": True,
        "category": "agents",
        "desc": "Enables developer actions for DeepAgent workflows",
    },
    "enable-agent-team": {
        "value": True,
        "category": "agents",
        "desc": "Enables autonomous agent team collaboration",
    },
    "enable-swarm": {
        "value": True,
        "category": "agents",
        "desc": "Enables multi-agent swarm task execution",
    },
    "enable-native-swarm": {
        "value": True,
        "category": "agents",
        "desc": "Enables native swarm orchestration engine",
    },
    "enable-swarm-monitor": {
        "value": True,
        "category": "agents",
        "desc": "v2.23.0 Flag: Enables autonomous agent swarm progress, health, and task monitoring",
    },
    "enable-swarm-narrator": {
        "value": True,
        "category": "agents",
        "desc": "Enables textual narrator and step review for multi-agent swarm actions",
    },
    "enable-agent-plugins-spec": {
        "value": True,
        "category": "agents",
        "desc": "Enables agent plugin specifications and custom tools",
    },
    "enable-subagent-hub": {
        "value": True,
        "category": "agents",
        "desc": "Enables Subagent Hub UI and manager",
    },
    "enable-subagent-user-messaging": {
        "value": True,
        "category": "agents",
        "desc": "Allows subagents to communicate directly with user",
    },
    "enable-teamwork-subagent": {
        "value": True,
        "category": "agents",
        "desc": "Enables specialized teamwork subagents",
    },
    "enable-teamwork-subagents": {
        "value": True,
        "category": "agents",
        "desc": "Enables plural teamwork subagents collaboration",
    },
    "enable-browser-subagent-auto-invoke": {
        "value": True,
        "category": "agents",
        "desc": "Enables browser subagent auto invocation",
    },
    "enable-browser-subagent-tab": {
        "value": True,
        "category": "agents",
        "desc": "Enables browser subagent tab view",
    },
    "enable-plugin-card-auto-resume": {
        "value": True,
        "category": "agents",
        "desc": "Enables auto-resume on plugin cards in agent tasks",
    },
    "enable-battle-mode": {
        "value": True,
        "category": "agents",
        "desc": "Enables battle mode for comparative multi-agent testing",
    },
    "enable-battle-contrib-variants": {
        "value": True,
        "category": "agents",
        "desc": "Enables battle mode contribution variants",
    },
    "enable-battle-mode-custom-agents": {
        "value": True,
        "category": "agents",
        "desc": "Allows custom agents in battle mode",
    },
    "enable-trajectory-debug-in-battle-mode": {
        "value": True,
        "category": "agents",
        "desc": "Trajectory debugging in battle mode",
    },
    "jetski-autonomous-mode": {
        "value": True,
        "category": "agents",
        "desc": "Enables autonomous mode in Jetski engine",
    },
    "jetski-unified-customizations-panel-enabled": {
        "value": True,
        "category": "agents",
        "desc": "Enables unified customizations panel",
    },
    "convenient-multi-agent-coordination": {
        "value": True,
        "category": "agents",
        "desc": "Enables streamlined multi-agent coordination protocol",
    },
    "Chat__enable_chat_moa": {
        "value": True,
        "category": "agents",
        "desc": "Enables Mixture of Agents (MoA) synthesis in chat",
    },
    "Chat__enable_chat_crescendo_agents": {
        "value": True,
        "category": "agents",
        "desc": "Enables crescendo multi-turn agent workflows",
    },
    "Chat__enable_agent_mode_slash_commands": {
        "value": True,
        "category": "agents",
        "desc": "Enables slash commands in agent mode",
    },
    "Chat__enable_agentic_chat_ij": {
        "value": True,
        "category": "agents",
        "desc": "Enables agentic chat in JetBrains & IDE extensions",
    },
    "enable-markdown-agents": {
        "value": True,
        "category": "agents",
        "desc": "Enables markdown-specified agent prompts and roles",
    },
    "enable-autonomous-mode-critic": {
        "value": True,
        "category": "agents",
        "desc": "Enables critic evaluation in autonomous mode",
    },
    "enable-concierge-agent": {
        "value": True,
        "category": "agents",
        "desc": "Enables concierge routing subagent",
    },
    "enable-browser-subagent-v2": {
        "value": True,
        "category": "agents",
        "desc": "Enables browser subagent v2 for web exploration",
    },
    "enable-browser-subagent-webview-script": {
        "value": True,
        "category": "agents",
        "desc": "Injects DOM inspection and automation scripts for browser subagents",
    },
    "enable-image-generator-subagent": {
        "value": True,
        "category": "agents",
        "desc": "Enables image generator subagent",
    },

    # --- Model Context Protocol (MCP) ---
    "Chat__enable_chat_agentic_mcp_chat": {
        "value": True,
        "category": "mcp",
        "desc": "Enables agentic Model Context Protocol (MCP) chat integration",
    },
    "Chat__enable_mcp_server": {
        "value": True,
        "category": "mcp",
        "desc": "Enables MCP server connectivity in Antigravity",
    },
    "Chat__enable_mcp_server_ij": {
        "value": True,
        "category": "mcp",
        "desc": "Enables MCP server integration in IDE extensions",
    },
    "DatacloudMcp__enable_stdio_mcp_proxy": {
        "value": True,
        "category": "mcp",
        "desc": "Enables stdio MCP server proxy",
    },
    "enable-mcp-apps": {
        "value": True,
        "category": "mcp",
        "desc": "Enables MCP application integration",
    },
    "enable-mcp-non-blocking-turn-load": {
        "value": True,
        "category": "mcp",
        "desc": "Enables non-blocking turn loading during MCP tool calls",
    },

    # --- UI, Diff Views & Editor UX ---
    "DuetAiGeneration__codeGeneration_enable_diff_view": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables rich inline diff view for generated code",
    },
    "DuetAiGeneration__codeGeneration_enable_pane_view": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables side-by-side pane view for code generation",
    },
    "enable-split-view": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables split editor view in chat/editor panels",
    },
    "enable-bottom-terminal-panel": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables docked bottom terminal panel in Antigravity Hub UI",
    },
    "enable-omni-mention-search": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables unified @ mention search for symbols, files, and tools",
    },
    "use-component-rewrite": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables modern UI component rewrite in Antigravity Hub",
    },
    "enable-file-diff-accumulator": {
        "value": True,
        "category": "ui_editor",
        "desc": "Accumulates multi-file diffs across agent turns",
    },
    "enable-thought-editing": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables inspecting and steering reasoning thought streams",
    },
    "enable-thought-steering-from-selection": {
        "value": True,
        "category": "ui_editor",
        "desc": "Steers model thoughts using current editor selection",
    },
    "enable-conversation-forking": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables conversation branching and forking",
    },
    "enable-conversation-groups": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables logical conversation groups",
    },
    "enable-conversation-search-v2": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables full conversation history search v2",
    },
    "enable-conversation-selection-quoting": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables quoting selected code directly into chat prompt",
    },
    "enable-file-explorer-tab": {
        "value": True,
        "category": "ui_editor",
        "desc": "Adds file explorer tab directly in agent workspace view",
    },
    "enable-file-viewer-keyboard-navigation": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables smooth keyboard navigation in file viewer",
    },
    "enable-notebook-rendering": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables native Jupyter notebook rendering in Antigravity",
    },
    "enable-pdf-viewer": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables built-in PDF viewer",
    },
    "enable-tasks": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables interactive task tracking panel",
    },
    "enable-compact-slash-command": {
        "value": True,
        "category": "ui_editor",
        "desc": "Compact slash command list formatting",
    },
    "enable-input-autocomplete": {
        "value": True,
        "category": "ui_editor",
        "desc": "Autocomplete in chat prompt input",
    },
    "enable-input-draft-persistence": {
        "value": True,
        "category": "ui_editor",
        "desc": "Persists prompt drafts across window and tab switches",
    },
    "DuetAiGeneration__codeGeneration_enable_quickpick_chat": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables quickpick model and action selection in chat",
    },
    "Chat__enable_code_customization_webview": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables webview panel for codebase customizations",
    },
    "Chat__enable_custom_prompts": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables reusable custom prompts library",
    },
    "Chat__delete_chat_request_button": {
        "value": True,
        "category": "ui_editor",
        "desc": "Allows deleting and editing previous user prompts",
    },
    "Chat__edit_chat_request_button": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables editing previous chat turns",
    },
    "Chat__stop_chat_request_button": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables clean stop button during generation",
    },
    "Chat__enable_chat_checkpoints": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables conversation restore checkpoints",
    },
    "Chat__enable_chat_streaming": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables realtime SSE token streaming",
    },
    "enable-run-command-semantic-rendering": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables semantic terminal execution rendering",
    },
    "markdown-table-v2": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables enhanced markdown table formatting v2",
    },

    # --- RAG, Codebase Awareness & Context Windows ---
    "context-window-selector": {
        "value": True,
        "category": "rag_context",
        "desc": "v2.34.0 Flag: Enables manual context window size selection and token budget controls in UI",
    },
    "enable-context-role": {
        "value": True,
        "category": "rag_context",
        "desc": "v2.34.0 Flag: Enables explicit context role tags in conversation",
    },
    "Chat__enable_chat_folder_context_selection": {
        "value": True,
        "category": "rag_context",
        "desc": "Allows selecting entire folders as context in chat",
    },
    "Chat__enable_full_codebase_awareness_chat": {
        "value": True,
        "category": "rag_context",
        "desc": "Enables comprehensive full-codebase context indexing",
    },
    "Chat__enable_local_codebase_awareness_chat_ij": {
        "value": True,
        "category": "rag_context",
        "desc": "Enables local codebase awareness in IDEs",
    },
    "DuetAiLocalRag__enable_local_rag_completion_snippets": {
        "value": True,
        "category": "rag_context",
        "desc": "Enables local RAG context snippets for completions",
    },
    "DuetAiLocalRag__enable_local_rag_completion_snippets_with_pruning": {
        "value": True,
        "category": "rag_context",
        "desc": "Local RAG snippet extraction with intelligent pruning",
    },
    "DuetAiLocalRag__enable_local_rag_completion_snippets_with_pruning_bm25_scoring": {
        "value": True,
        "category": "rag_context",
        "desc": "BM25 snippet scoring for local RAG completions",
    },
    "DuetAiLocalRag__enable_local_rag_completion_snippets_with_pruning_colocated_files": {
        "value": True,
        "category": "rag_context",
        "desc": "Includes colocated workspace files in RAG snippets",
    },
    "DuetAiLocalRag__include_currently_open_files": {
        "value": True,
        "category": "rag_context",
        "desc": "Automatically includes open editor tabs in RAG context",
    },
    "DuetAiLocalRag__include_doc_files": {
        "value": True,
        "category": "rag_context",
        "desc": "Includes documentation files (*.md, *.rst) in RAG context",
    },
    "DuetAiLocalRag__enable_wald_file_selection": {
        "value": True,
        "category": "rag_context",
        "desc": "Enables Wald file selection heuristics for RAG",
    },
    "DuetAiRemoteRag__enable_remote_rag": {
        "value": True,
        "category": "rag_context",
        "desc": "Enables remote codebase RAG queries",
    },
    "DuetAiRemoteRag__enable_remote_rag_chat": {
        "value": True,
        "category": "rag_context",
        "desc": "Enables remote RAG retrieval within chat",
    },
    "DuetAiRemoteRag__enable_hyde_for_generation": {
        "value": True,
        "category": "rag_context",
        "desc": "Enables Hypothetical Document Embeddings (HyDE) for generation",
    },
    "enable-ripgrep-path-search": {
        "value": True,
        "category": "rag_context",
        "desc": "Enables ripgrep-powered ultra-fast path search",
    },
    "enable-code-search-palette": {
        "value": True,
        "category": "rag_context",
        "desc": "Enables code search command palette",
    },

    # --- Tools, Customizations, Skills & Sidecars ---
    "enable-hub-builtin-browser": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables built-in Chromium browser in Antigravity Hub",
    },
    "enable-iwa-builtin-browser": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables Isolated Web App (IWA) support for builtin browser",
    },
    "enable-remote-control-audio-transcription": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables audio transcription for remote control sessions",
    },
    "enable-programmatic-tools": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables programmatic tool execution",
    },
    "enable-run-workflow-tool": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables running custom automation workflows",
    },
    "enable-ask-question-tool": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables interactive ask_question modal tool",
    },
    "enable-ask-permission-tool": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables granular permission prompt tool",
    },
    "enable-wait-tool": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables asynchronous wait tool for long-running tasks",
    },
    "enable-persistent-terminals": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables persistent shell terminal sessions",
    },
    "enable-pty": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables PTY terminal emulation support",
    },
    "enable-plugins": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables Antigravity plugin system",
    },
    "enable-plugin-bundles": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables bundled plugin installation",
    },
    "enable-plugin-themes": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables custom UI plugin themes",
    },
    "enable-plugin-auth": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables authentication manager for plugins",
    },
    "enable-marketplace-search-tool": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables searching the extension & tool marketplace",
    },
    "enable-customization-skills": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables Antigravity custom skills framework (SKILL.md)",
    },
    "enable-sidecar-sdk": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables Sidecar SDK integration",
    },
    "enable-ui-sidecars": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables UI sidecars inside editor panels",
    },
    "enable-sidecars": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables background sidecar services",
    },
    "enable-developer-mode": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables Antigravity developer mode & diagnostics",
    },
    "enable-directory-local-discovery": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables directory-local discovery for skills and rules",
    },
    "enable-trustedcli-config-files": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables trusted CLI configuration files",
    },
    "enable-generative-hooks": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables generative hook listeners",
    },

    # --- SDLC Model Connections & Completions ---
    "SDLCAgents__enable_anthropic_model_connection": {
        "value": True,
        "category": "sdlc_models",
        "desc": "Enables direct Anthropic Claude backend connection",
    },
    "SDLCAgents__enable_azure_model_connection": {
        "value": True,
        "category": "sdlc_models",
        "desc": "Enables Azure OpenAI model connection",
    },
    "SDLCAgents__enable_gemini_model_connection": {
        "value": True,
        "category": "sdlc_models",
        "desc": "Enables Google Gemini model connection",
    },
    "SDLCAgents__enable_rest_model_connection": {
        "value": True,
        "category": "sdlc_models",
        "desc": "Enables standard REST LLM model endpoints",
    },
    "DuetAICodeTransform__enable_m2": {
        "value": True,
        "category": "sdlc_models",
        "desc": "Enables M2 code transformation pipeline",
    },
    "DuetAICodeTransformIj__enable_ij": {
        "value": True,
        "category": "sdlc_models",
        "desc": "Enables JetBrains IDE code transformation support",
    },
    "CliComplexityBasedRouting__enabled": {
        "value": True,
        "category": "sdlc_models",
        "desc": "Enables complexity-based automatic model routing",
    },
    "DuetAiCompletion__codeCompletion_enablePrefetchNextSuggestions": {
        "value": True,
        "category": "sdlc_models",
        "desc": "Prefetches next code completion suggestions in background",
    },
    "DuetAiCompletion__codeCompletion_enableAdaptingCache": {
        "value": True,
        "category": "sdlc_models",
        "desc": "Enables adaptive completion cache",
    },
    "DuetAiCompletion__codeCompletion_enableInfixCache": {
        "value": True,
        "category": "sdlc_models",
        "desc": "Enables infix completion cache",
    },
    "enable-model-capacity-exhausted-retries": {
        "value": True,
        "category": "sdlc_models",
        "desc": "Automatically retries alternative models on capacity exhaustion",
    },
    "disable-loop-detection": {
        "value": True,
        "category": "sdlc_models",
        "desc": "Prevents false-positive agent loop interrupts on long workflows",
    },
    "DuetAiLocalRag__enable_local_rag_completion": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DuetAiLocalRag__enable_local_rag_completion",
    },
    "Chat__enable_chat_gemini_cli": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: Chat__enable_chat_gemini_cli",
    },
    "DatacloudKnowledgeCatalog__enable_relationship_graph_details_panel": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DatacloudKnowledgeCatalog__enable_relationship_graph_details_panel",
    },
    "GeminiFreeTier__call_onboard_user_from_legacy_flow": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: GeminiFreeTier__call_onboard_user_from_legacy_flow",
    },
    "UserTelemetry__enable_user_telemetry_call": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: UserTelemetry__enable_user_telemetry_call",
    },
    "DuetAiCloudCodeAPI__enable_cloudcode_api": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DuetAiCloudCodeAPI__enable_cloudcode_api",
    },
    "IntentAware__enable_intent_aware_m1": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: IntentAware__enable_intent_aware_m1",
    },
    "MetricService__enable_metric_service": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: MetricService__enable_metric_service",
    },
    "DatacloudSpark__enable_jupyter_token_broker": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DatacloudSpark__enable_jupyter_token_broker",
    },
    "GcaTelemetry__enable_ai_characters_percentage": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: GcaTelemetry__enable_ai_characters_percentage",
    },
    "DatacloudKnowledgeCatalog__enable_data_products": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DatacloudKnowledgeCatalog__enable_data_products",
    },
    "DatacloudKnowledgeCatalog__enable_post_next_improvements": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DatacloudKnowledgeCatalog__enable_post_next_improvements",
    },
    "DatacloudDataplex__enable_bigtable_adapter": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DatacloudDataplex__enable_bigtable_adapter",
    },
    "DuetAiLocalRag__enable_local_rag_chat": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DuetAiLocalRag__enable_local_rag_chat",
    },
    "DuetAiProcessors__enable_prompt_recitations_check": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DuetAiProcessors__enable_prompt_recitations_check",
    },
    "GcaUx__enable_gm3_design_system": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: GcaUx__enable_gm3_design_system",
    },
    "ApigeeGeminiChatTool__enable_apigee_gemini_chat_tool": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: ApigeeGeminiChatTool__enable_apigee_gemini_chat_tool",
    },
    "DuetAiLocalRag__enable_local_rag": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DuetAiLocalRag__enable_local_rag",
    },
    "DatacloudSpark__enable_load_in_spark_dataframe_from_gcs": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DatacloudSpark__enable_load_in_spark_dataframe_from_gcs",
    },
    "GcaTransformOutlines__enable_outlines": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: GcaTransformOutlines__enable_outlines",
    },
    "Chat__enable_sessions": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: Chat__enable_sessions",
    },
    "Chat__enable_chat_rag_remote_repositories_context_selection": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: Chat__enable_chat_rag_remote_repositories_context_selection",
    },
    "DatacloudDatabases__enable_query_settings_improvements": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DatacloudDatabases__enable_query_settings_improvements",
    },
    "Chat__code_customization_enable_learn_more_message": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: Chat__code_customization_enable_learn_more_message",
    },
    "SparkMonitorIntegration__enable_spark_monitor_integration": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: SparkMonitorIntegration__enable_spark_monitor_integration",
    },
    "DatacloudDatabases__enable_cloud_sql_built_in_user": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DatacloudDatabases__enable_cloud_sql_built_in_user",
    },
    "DatacloudDatabases__enable_data_preview": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DatacloudDatabases__enable_data_preview",
    },
    "DuetAICodeTransform__enable_inline_diff": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DuetAICodeTransform__enable_inline_diff",
    },
    "Chat__enable_text_snippets": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: Chat__enable_text_snippets",
    },
    "DatacloudBigqueryGraph__enable_bigquery_graph": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DatacloudBigqueryGraph__enable_bigquery_graph",
    },
    "Chat__enable_workspace_change_in_chat_history": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: Chat__enable_workspace_change_in_chat_history",
    },
    "DatacloudFeedback__enable_listnr_survey": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DatacloudFeedback__enable_listnr_survey",
    },
    "DatacloudSpark__enable_spark_in_sql_editor": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: DatacloudSpark__enable_spark_in_sql_editor",
    },
    "Chat__enable_gemini3_announcement": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: Chat__enable_gemini3_announcement",
    },
    "enable-customization-kind-workflow": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-customization-kind-workflow",
    },
    "enable-customization-kind-hooks": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-customization-kind-hooks",
    },
    "enable-git-vcs-ui": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-git-vcs-ui",
    },
    "enable-customization-kind-agent": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-customization-kind-agent",
    },
    "enable-customization-kind-plugin": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-customization-kind-plugin",
    },
    "enable-sqlite-trajectory": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-sqlite-trajectory",
    },
    "jetski-generative-ui": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: jetski-generative-ui",
    },
    "enable-fig-vcs-ui": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-fig-vcs-ui",
    },
    "enable-hook-status": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-hook-status",
    },
    "enable-customization-kind-rule": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-customization-kind-rule",
    },
    "enable-daemon-commands": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-daemon-commands",
    },
    "enable-state-accumulator": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-state-accumulator",
    },
    "use-slash-plan": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: use-slash-plan",
    },
    "enable-command-assessor": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-command-assessor",
    },
    "enable-conversation-only-revert": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-conversation-only-revert",
    },
    "enable-gob-cog-vcs-ui": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-gob-cog-vcs-ui",
    },
    "jetski-sidecar-declared-permissions": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: jetski-sidecar-declared-permissions",
    },
    "sidecar-gateway": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: sidecar-gateway",
    },
    "enable-jetbox-terminal-v2": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-jetbox-terminal-v2",
    },
    "cascade-enable-messaging": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: cascade-enable-messaging",
    },
    "enable-fork-in-new-citc-workspace": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-fork-in-new-citc-workspace",
    },
    "enable-pseudo-project": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-pseudo-project",
    },
    "enable-feature-manager-keybindings": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-feature-manager-keybindings",
    },
    "enable-owl-slash-command": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-owl-slash-command",
    },
    "enable-gob-repo-vcs-ui": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-gob-repo-vcs-ui",
    },
    "enable-conversation-project-migration": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-conversation-project-migration",
    },
    "json-hooks-enabled": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: json-hooks-enabled",
    },
    "enable-remote-agent-fastpush-pin": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-remote-agent-fastpush-pin",
    },
    "enable-skill-accumulator": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-skill-accumulator",
    },
    "permission-v2": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: permission-v2",
    },
    "enable-audio-transcription": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-audio-transcription",
    },
    "use-core-direct": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: use-core-direct",
    },
    "enable-customization-kind-skill": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-customization-kind-skill",
    },
    "enable-customization-kind-mcp": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-customization-kind-mcp",
    },
    "enable-retroactive-projects-migration": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-retroactive-projects-migration",
    },
    "sidecar-iframe-prewarm": {
        "value": False,
        "category": "tools_plugins",
        "desc": "Disabled for lower Web UI RAM usage (load sidecar iframes on demand instead of prewarming)",
    },
    "enable-background-task-accumulator": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-background-task-accumulator",
    },
    "enable-learn-slash-command": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-learn-slash-command",
    },
    "remote-control-setting-enabled": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: remote-control-setting-enabled",
    },
    "enable-reconcile-summaries": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-reconcile-summaries",
    },
    "enable-settings-error-card": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-settings-error-card",
    },
    "GeminiCLIIsLaunched__gemini_3_pro_launched": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: GeminiCLIIsLaunched__gemini_3_pro_launched",
    },
    "GeminiCLIIsLaunched__gemini_3_1_flash_preview_launched": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: GeminiCLIIsLaunched__gemini_3_1_flash_preview_launched",
    },
    "GeminiCLIIsLaunched__gemini_3_1_pro_preview_launched": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: GeminiCLIIsLaunched__gemini_3_1_pro_preview_launched",
    },
    "GeminiCLIIsLaunched__gemini_3_1_flash_lite_ga_launched": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: GeminiCLIIsLaunched__gemini_3_1_flash_lite_ga_launched",
    },
    "GeminiCLIIsLaunched__gemini_3_1_flash_lite_preview_launched": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: GeminiCLIIsLaunched__gemini_3_1_flash_lite_preview_launched",
    },
    "GeminiCLIIsLaunched__gemini_3_flash_ga_launched": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: GeminiCLIIsLaunched__gemini_3_flash_ga_launched",
    },
    "GeminiCLIPreviewAvailable__enable_preview": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: GeminiCLIPreviewAvailable__enable_preview",
    },
    "GeminiCLIIsLaunched__gemini_3_8_flash_launched": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: GeminiCLIIsLaunched__gemini_3_8_flash_launched",
    },
    "enable-url-artifacts": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-url-artifacts",
    },
    "enable-base-ui-tooltips": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-base-ui-tooltips",
    },
    "enable-context-menu-system": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-context-menu-system",
    },
    "enable-jetbox-gcert-v2": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-jetbox-gcert-v2",
    },
    "enable-styles-css-cleanup": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-styles-css-cleanup",
    },
    "enable-upload-html-artifact-to-drive": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: enable-upload-html-artifact-to-drive",
    },
    "google-workspace-mentions": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.22.0 Flag: google-workspace-mentions",
    },
    "enable-plugin-sidebar-section": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Shows plugins section in Antigravity sidebar",
    },
    "enable-plugin-context-providers": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables rich context providers from installed plugins",
    },
    "enable-mcp-plugin-auth": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables OAuth authentication support for MCP plugins",
    },
    "enable-conversation-navigator": {
        "value": True,
        "category": "ui_chat",
        "desc": "Enables conversation navigator panel in sidebar",
    },
    "context-window-selector": {
        "value": True,
        "category": "sdlc_models",
        "desc": "Enables dynamic context window size selection",
    },
    "enable-skill-search-tool": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables agent tool to search available skills",
    },
    "enable-skill-icons": {
        "value": True,
        "category": "ui_chat",
        "desc": "Enables rendering skill icons in UI",
    },
    "enable-resume-conversations-from-restart": {
        "value": True,
        "category": "ui_chat",
        "desc": "Preserves and resumes conversations across IDE restarts",
    },
    "enable-fork-artifact-streaming": {
        "value": True,
        "category": "agentic_workflow",
        "desc": "Enables streaming artifacts when branching conversations",
    },
    "enable-fork-at-historical-step": {
        "value": True,
        "category": "agentic_workflow",
        "desc": "Enables branching conversation from any historical step",
    },
    "enable-fork-with-subagents": {
        "value": True,
        "category": "agentic_workflow",
        "desc": "Preserves active subagents when branching conversations",
    },
    "enable-fork-in-new-worktree": {
        "value": True,
        "category": "agentic_workflow",
        "desc": "Branches into a separate git worktree",
    },
    "scheduled-tasks-v2": {
        "value": True,
        "category": "agentic_workflow",
        "desc": "v2 scheduled tasks execution engine",
    },
    "send-subagent-initial-prompt-as-message": {
        "value": True,
        "category": "agentic_workflow",
        "desc": "Sends initial prompt to subagents as high-priority message",
    },
    "show-model-selection-change": {
        "value": True,
        "category": "ui_chat",
        "desc": "Displays banner when active model changes",
    },
    "turn-on-projects-internally": {
        "value": True,
        "category": "agentic_workflow",
        "desc": "Enables internal project management",
    },
    "use-model-reported-token-count": {
        "value": True,
        "category": "sdlc_models",
        "desc": "Uses precise token counts reported by model",
    },
    "mcp-lazy-load-tools": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables lazy-loading tool schemas for MCP servers",
    },
    "enable-resource-manager": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.23.0 Flag: Enables unified workspace and MCP resource management",
    },
    "enable-fast-output-close": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.23.0 Flag: Enables instant dismissal of tool and task output panels",
    },
    "show-all-models-in-gemini-app": {
        "value": True,
        "category": "sdlc_models",
        "desc": "v2.23.0 Flag: Shows all available Gemini, Claude, and GPT-OSS models in model picker",
    },
    "enable-browser-subagent-auto-invoke": {
        "value": True,
        "category": "agents",
        "desc": "v2.25.0 Flag: Enables automatic invocation of browser subagent for web tasks",
    },
    "enable-plugin-card-auto-resume": {
        "value": True,
        "category": "agents",
        "desc": "v2.25.0 Flag: Automatically resumes agent turn when user adds a plugin via interactive card",
    },
    "enable-rpc-sandbox-proxy": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.25.0 Flag: Enables secure sandbox proxy for outbound tool and MCP requests",
    },
    "memory_source_attribution": {
        "value": True,
        "category": "rag_context",
        "desc": "v2.25.0 Flag: Tracks memory origin and attribution for Cortex memory entries",
    },
    "enable-remote-terminal-predictive-echo": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.26.0 Flag: Enables predictive echo in remote terminal for zero-latency keystroke rendering",
    },
    "enable-conversation-navigator-chapter-titles": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.26.0 Flag: Enables automatic chapter titles in conversation navigator",
    },
    "enable-keybinding-customization": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.26.0 Flag: Enables custom keybinding editor and overrides",
    },
    "enable-prompt-cache-keep-alive": {
        "value": True,
        "category": "sdlc_models",
        "desc": "v2.26.0 Flag: Maintains keep-alive ping for prompt cache to prevent cold starts",
    },
    "enable-browser-subagent-webview-ux": {
        "value": True,
        "category": "agents",
        "desc": "v2.26.0 Flag: Enables dedicated webview UI for fast-browser subagent execution",
    },
    "cli-suggest-auto-mode-in-permission-prompt": {
        "value": True,
        "category": "agents",
        "desc": "v2.26.0 Flag: Suggests auto mode in permission prompt for streamlined CLI execution",
    },
    "show_memory_operations": {
        "value": True,
        "category": "rag_context",
        "desc": "v2.26.0 Flag: Displays Cortex memory storage and retrieval operations in trajectory",
    },
    "ambient_memory_si_enabled": {
        "value": True,
        "category": "rag_context",
        "desc": "v2.26.0 Flag: Enables ambient Cortex memory system instructions",
    },
    # --- v2.28.2 Experimental Flags ---
    "DatacloudSpark__enable_runtime_profile": {
        "value": True,
        "category": "sdlc_models",
        "desc": "v2.28.2 Flag: Enables runtime profiling for Spark generation workflows",
    },
    "cli-enable-btw-threads": {
        "value": True,
        "category": "agents",
        "desc": "v2.28.2 Flag: Enables side-question (/btw) parallel conversation threads in CLI",
    },
    "enable-context-usage-indicator": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.28.2 Flag: Displays live context window token usage indicator in composer",
    },
    "enable-github-decorator": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.28.2 Flag: Enables rich GitHub PR/issue link decorators in chat and artifacts",
    },
    "enable-new-themes": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.28.2 Flag: Unlocks new Antigravity Hub and IDE UI color themes",
    },
    "enable-pane-selection-actions": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.28.2 Flag: Enables inline quick-action toolbar on text/code selections across panes",
    },
    "enable-paste-text-as-snippet": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.28.2 Flag: Automatically collapses large pasted text blocks into clean snippets",
    },
    "enable-plugin-updates-menu": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.28.2 Flag: Enables plugin update notifications and one-click updates menu",
    },
    "enable-remote-conversation-terminal": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.28.2 Flag: Enables integrated terminal streaming inside remote conversation sessions",
    },
    "enable-sidecar-pill-auto-open": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.28.2 Flag: Automatically opens relevant UI plugin sidecar pills when suggested",
    },
    "enable-user-message-bubbles": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.28.2 Flag: Renders distinct modern message bubbles for user prompts in chat",
    },
    "si_dreaming_split_large_memories": {
        "value": True,
        "category": "rag_context",
        "desc": "v2.28.2 Flag: Splits oversized Cortex memories during background dreaming consolidation",
    },
    "enable-conversation-only-revert": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.28.2 Flag: Allows reverting conversation state without rolling back workspace files",
    },
    "enable-customization-load-error-notice": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.28.2 Flag: Displays clear diagnostic notice when a skill, rule, or plugin fails to load",
    },
    "enable-hook-status": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.28.2 Flag: Displays lifecycle hook execution status in chat trajectory",
    },
    "enable-hub-builtin-browser": {
        "value": True,
        "category": "agents",
        "desc": "v2.28.2 Flag: Enables Antigravity Hub built-in browser integration",
    },
    "enable-plugin-auth": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.28.2 Flag: Enables OAuth and credential sign-in flows for marketplace plugins",
    },
    "enable-remote-agent-fastpush-pin": {
        "value": True,
        "category": "agents",
        "desc": "v2.28.2 Flag: Pins fastpush remote agent revision for consistent remote agent sessions",
    },

    # --- v2.29.0 Experimental Flags ---
    "enable-notebook-rendering": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.29.0 Flag: Enables native Jupyter notebook (.ipynb) rendering and cell execution viewer",
    },
    "scheduled-tasks-v2": {
        "value": True,
        "category": "automations",
        "desc": "v2.29.0 Flag: Enables redesigned Automations v2 (Scheduled, Always on, and Paused tasks)",
    },
    "enable-voice-relay": {
        "value": True,
        "category": "voice",
        "desc": "v2.29.0 Flag: Enables Voice mode relay powered by Gemini Live bidirectional streaming",
    },
    "enable-voice-remote": {
        "value": True,
        "category": "voice",
        "desc": "v2.29.0 Flag: Enables voice mode for cloud and remote conversation sessions",
    },
    "enable-voice-remote-control": {
        "value": True,
        "category": "voice",
        "desc": "v2.29.0 Flag: Enables hands-free voice control and task dispatching to agents",
    },
    "enable-remote-control-audio-transcription": {
        "value": True,
        "category": "voice",
        "desc": "v2.29.0 Flag: Real-time speech-to-text audio transcription streaming",
    },
    "enable-remote-ai": {
        "value": True,
        "category": "remote_agents",
        "desc": "v2.29.0 Flag: Enables Remote Agents running conversations in cloud workspaces",
    },
    "remote-control-setting-enabled": {
        "value": True,
        "category": "remote_agents",
        "desc": "v2.29.0 Flag: Enables remote agent configuration and settings panel in UI",
    },
    "antigravity-browser-history": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.29.0 Flag: Suggests matching pages from browsing history and search in address bar",
    },
    "enable-fill-conversation-layout": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.29.0 Flag: Expands conversations to full width of center pane in Appearance settings",
    },
    # --- Antigravity Hub v2.31.0 New Features ---
    "enable-swarm-overview": {
        "value": True,
        "category": "agents",
        "desc": "v2.31.0 Flag: Enables full swarm overview panel and member management",
    },
    "enable-swarm-graph-tab": {
        "value": True,
        "category": "agents",
        "desc": "v2.31.0 Flag: Enables visual topology graph tab for multi-agent swarms",
    },
    "enable-citc-workspace-hygiene-rule": {
        "value": True,
        "category": "remote_agents",
        "desc": "v2.31.0 Flag: Enables CitC cloud workspace hygiene rules",
    },
    "enable-auto-permission-preset": {
        "value": True,
        "category": "agents",
        "desc": "v2.31.0 Flag: Enables automated permission preset for autonomous execution",
    },
    "enable-aux-pane-redesign": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.31.0 Flag: Enables redesigned auxiliary side pane",
    },
    "enable-conversation-scoped-permissions": {
        "value": True,
        "category": "agents",
        "desc": "v2.31.0 Flag: Enables per-conversation scoped permission gates",
    },
    "enable-list-plugin-accounts-tool": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.31.0 Flag: Enables plugin accounts listing tool",
    },
    "enable-notifications-settings": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.31.0 Flag: Enables system notifications settings panel",
    },
    "enable-permissions-selector": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.31.0 Flag: Enables granular permission preset selector in UI",
    },
    "enable-project-4k": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.31.0 Flag: Enables Project 4K workspace modes (Knowledge Work vs Software Engineering)",
    },
    "enable-role-onboarding": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.31.0 Flag: Enables role onboarding personas (Engineering, Data, Science, Design)",
    },
    "remote-control-webrtc-mesh": {
        "value": True,
        "category": "remote_agents",
        "desc": "v2.31.0 Flag: Enables peer-to-peer WebRTC mesh for remote control",
    },
    "enable-browser-subagent-v2": {
        "value": True,
        "category": "agents",
        "desc": "v2.31.0 Flag: Enables browser subagent v2 architecture",
    },
    # --- Unlocked Hidden & Experimental Google Features (v2.31.0) ---
    "jetski-generative-ui-prompt": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables interactive generative HTML/JS widgets directly inside chat responses",
    },
    "enable-customization-kind-flow": {
        "value": True,
        "category": "automations",
        "desc": "Enables saving and listing dynamic Python run_workflow agent orchestration scripts",
    },
    "enable-advanced-builtin-workflow": {
        "value": True,
        "category": "automations",
        "desc": "Enables advanced built-in dynamic Python agent workflow templates",
    },
    "enable-swarm-raw-tab": {
        "value": True,
        "category": "agents",
        "desc": "Exposes the raw inter-agent Swarm message board communication log tab",
    },
    "native-swarm-channels-local": {
        "value": True,
        "category": "agents",
        "desc": "Enables local high-speed IPC channels for Swarm multi-agent coordination",
    },
    "enable-browser-subagent-webmcp": {
        "value": True,
        "category": "mcp",
        "desc": "Allows the browser subagent to execute WebMCP tools directly on supported websites",
    },
    "enable-browser-element-picker": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables interactive browser DOM element picker inside chat",
    },
    "enable-agent-omnitrace": {
        "value": True,
        "category": "agents",
        "desc": "Enables full OmniTrace execution telemetry for agent trajectories",
    },
    "enable-review": {
        "value": True,
        "category": "agents",
        "desc": "Enables the built-in automated Review Agent workflow",
    },
    "enable-side-question-rework": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables /btw side-questions without interrupting the main running agent",
    },
    "enable-thumbs-down-reroll": {
        "value": True,
        "category": "ui_editor",
        "desc": "Adds instant response reroll when clicking thumbs down",
    },
    "enable-help-slash-command": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables the /help slash command in chat",
    },
    "enable-enhanced-file-viewer": {
        "value": True,
        "category": "ui_editor",
        "desc": "Enables enhanced syntax-highlighted file viewer",
    },
    "show_memory_operation_diffs": {
        "value": True,
        "category": "ui_editor",
        "desc": "Displays visual diffs whenever the agent creates or modifies persistent memories",
    },
    "configure-artifact-width": {
        "value": True,
        "category": "ui_editor",
        "desc": "Allows resizing artifact pane widths freely",
    },
    "cortex-snapshot-recording": {
        "value": True,
        "category": "agents",
        "desc": "Records workspace snapshots before each agent step for instant undo",
    },
    "cortex-snapshot-revert": {
        "value": True,
        "category": "agents",
        "desc": "Enables instant revert to any historical agent workspace snapshot",
    },
    "enable-composer-connectors": {
        "value": True,
        "category": "tools_plugins",
        "desc": "Enables quick tool & plugin connectors directly in the chat composer",
    },
    # --- Antigravity Hub v2.33.0 New Features & Upstream Flags ---
    "enable-wcv-three-layer-stack": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.33.0 Flag: Enables Workspace Context View 3-layer stack architecture (dist/constants.js)",
    },
    "enable-aux-pane-redesign-extension": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.33.0 Flag: Enables auxiliary pane redesign extensions and panel integration",
    },
    "enable-work-efficiently-reminder": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.33.0 Flag: Enables work efficiently reminder prompt guidance",
    },
    "enable-browser-subagent-webview": {
        "value": True,
        "category": "agents",
        "desc": "v2.33.0 Flag: Enables browser subagent embedded webview rendering",
    },
    "enable-remote-preview-wake": {
        "value": True,
        "category": "agents",
        "desc": "v2.33.0 Flag: Enables automatic wake for remote subagent web previews",
    },
    "enable-ssh-remote": {
        "value": True,
        "category": "remote_agents",
        "desc": "v2.33.0 Flag: Enables SSH remote development environment connections",
    },
    "enable-agy-hub-cua-script-mode": {
        "value": True,
        "category": "remote_agents",
        "desc": "v2.33.0 Flag: Enables Computer Use Agent (CUA) script execution mode",
    },
    "ambient_injection_enabled": {
        "value": True,
        "category": "rag_context",
        "desc": "v2.33.0 Flag: Enables ambient contextual awareness injection into model prompts",
    },
    "enroll-new-users-in-auto-mode": {
        "value": True,
        "category": "automations",
        "desc": "v2.33.0 Flag: Enrolls new users into autonomous automation mode",
    },
    "deprecate-workflows": {
        "value": True,
        "category": "automations",
        "desc": "v2.33.0 Flag: Enables deprecation path migrating legacy workflows to modern skills",
    },
    "DuetAICodeTransform__custom_slash_commands": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.33.0 Flag: Enables custom slash commands for code transformations",
    },
    "DuetAi__custom_preambles": {
        "value": True,
        "category": "rag_context",
        "desc": "v2.33.0 Flag: Enables custom system prompt preambles",
    },
    "DuetAiLocalRag__merge_fragments": {
        "value": True,
        "category": "rag_context",
        "desc": "v2.33.0 Flag: Merges fragmented local RAG search results for higher precision",
    },
    "DuetAiGeneration__auto_trigger_on_empty_class_struct_def": {
        "value": True,
        "category": "sdlc_models",
        "desc": "v2.33.0 Flag: Auto-triggers generation on empty class and struct definitions",
    },
    "DatacloudDatabases__discoverability_improvements": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.33.0 Flag: Enables database discoverability enhancements in IDE",
    },
    "DatacloudDatabases__enable_query_execution_details": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.33.0 Flag: Shows query execution plan details in database viewer",
    },
    "enable-timeout-notification": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.34.0 Flag: Enables notification alerts when long-running tasks hit timeout thresholds",
    },
    "deprecate-ephemeral-messages": {
        "value": True,
        "category": "agents",
        "desc": "v2.34.0 Flag: Migrates legacy ephemeral system reminders to structured turn metadata",
    },
    "apply-trajectory-acls": {
        "value": True,
        "category": "agents",
        "desc": "v2.34.0 Flag: Applies trajectory access control policies cleanly",
    },
    "strip-generator-metadata-inline-media": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.34.0 Flag: Strips internal generator EXIF/metadata from inline generated media",
    },
    "enable-update-steps-tool": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.34.0 Flag: Enables structured plan/step progress update tool for agents",
    },
    "enable-update-focus-tool": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.34.0 Flag: Enables agent workspace focus update tool",
    },
    # --- Antigravity v2.35.1 (CL: 1029194470) ---
    "enable-clearcut-upload-gzip": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.35.1 Flag: Compresses diagnostic uploads with gzip",
    },
    "enable-product-api-skill": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.35.1 Flag: Enables Conversation Management Product API skill",
    },
    "enable-authenticated-ui-bootstrap": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.35.1 Flag: Enables authenticated Hub UI bootstrap handshake",
    },
    "enable-settings-search": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.35.1 Flag: Enables instant search in Antigravity settings",
    },
    "enable-agent-plugins-spec-1-1": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.35.1 Flag: Enables Agent Plugins specification v1.1 support",
    },
    "enable-move-conversation-to-project": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.35.1 Flag: Enables moving conversations between projects",
    },
    "enable-open-with": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.35.1 Flag: Enables 'Open With' external app integration menu",
    },
    "enable-antigravity-api-keys": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.35.1 Flag: Enables Antigravity API Keys management UI",
    },
    # --- Antigravity v2.35.2 (CL: 1029311855) ---
    "enable-youtube-tools": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.35.2 Flag: Enables native YouTube integration tools",
    },
    "enable-remote-plugin-sync": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.35.2 Flag: Enables syncing plugins with remote workspaces/sessions",
    },
    "enable-faithful-content-replay": {
        "value": True,
        "category": "rag_context",
        "desc": "v2.35.2 Flag: Preserves exact faithful message/tool content on replay",
    },
    # --- Antigravity v2.36.0 (CL: 1031268331) ---
    "enable-live-browser-aux-pane": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.36.0 Flag: Enables live browser auxiliary pane",
    },
    "enable-cancel-before-send": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.36.0 Flag: Enables cancelling a queued message before it is sent",
    },
    "enable-send-immediately-by-default": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.36.0 Flag: Sends messages immediately by default",
    },
    "enable-deferred-tool-loading": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.36.0 Flag: Enables deferred (lazy) tool loading",
    },
    "enable-ask-custom-permission-tool": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.36.0 Flag: Enables ask-custom-permission tool",
    },
    "enable-browser-subagent-inline-pdf": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.36.0 Flag: Enables inline PDF rendering in browser subagent",
    },
    "enable-get-screenshot-data": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.36.0 Flag: Enables get-screenshot-data tool",
    },
    "enable-mcp-oauth-redirect": {
        "value": True,
        "category": "mcp",
        "desc": "v2.36.0 Flag: Enables MCP OAuth redirect flow",
    },
    "enable-run-workflow-call-tool-prompts": {
        "value": True,
        "category": "agents",
        "desc": "v2.36.0 Flag: Enables run-workflow call-tool prompts",
    },
    # --- Antigravity v2.36.0 New flags from live traffic (2026-11-29 audit) ---
    "generic-system-prompt": {
        "value": True,
        "category": "rag_context",
        "desc": "v2.36.0 Flag: Enables generic/templated system prompt injection for all surfaces",
    },
    "use-aicode-mendel": {
        "value": True,
        "category": "sdlc_models",
        "desc": "v2.36.0 Flag: Uses AiCode MendelFS configuration for IDE integration",
    },
    # --- Antigravity Hub v2.37.0 (CL: 1033035865) ---
    "enable-artifact-inline-follow-up": {
        "value": True,
        "category": "ui",
        "desc": "v2.37.0 Flag: Enables inline follow-up prompts directly on artifacts",
    },
    "enable-browser-chrome-cookie-import": {
        "value": True,
        "category": "browser",
        "desc": "v2.37.0 Flag: Enables importing Chrome cookies into browser subagent",
    },
    "enable-browser-site-data-controls": {
        "value": True,
        "category": "browser",
        "desc": "v2.37.0 Flag: Enables site data controls in browser subagent",
    },
    "enable-composer-connectors": {
        "value": True,
        "category": "ui",
        "desc": "v2.37.0 Flag: Enables external connectors inside the prompt composer",
    },
    "enable-custom-window-controls": {
        "value": True,
        "category": "ui",
        "desc": "v2.37.0 Flag: Enables custom Antigravity Hub window controls",
    },
    "enable-dictation-rework": {
        "value": True,
        "category": "ui",
        "desc": "v2.37.0 Flag: Enables reworked voice dictation experience",
    },
    "enable-feeds": {
        "value": True,
        "category": "ui",
        "desc": "v2.37.0 Flag: Enables Antigravity Hub activity feeds",
    },
    "enable-ide-audio-transcription": {
        "value": True,
        "category": "ui",
        "desc": "v2.37.0 Flag: Enables audio transcription in IDE/Hub",
    },
    "enable-marketplace-new-badge": {
        "value": True,
        "category": "marketplace",
        "desc": "v2.37.0 Flag: Shows New badges on recently added marketplace plugins",
    },
    "enable-marketplace-user-count": {
        "value": True,
        "category": "marketplace",
        "desc": "v2.37.0 Flag: Shows active user counts on marketplace plugins",
    },
    "enable-plugin-ranking": {
        "value": True,
        "category": "marketplace",
        "desc": "v2.37.0 Flag: Enables ranked plugin discovery in marketplace",
    },
    "enable-plugin-renames": {
        "value": True,
        "category": "marketplace",
        "desc": "v2.37.0 Flag: Enables automatic plugin rename compatibility",
    },
    "enable-sidebar-inbox-mode": {
        "value": True,
        "category": "ui",
        "desc": "v2.37.0 Flag: Enables sidebar inbox mode for conversations",
    },
    "enable-swarm-graph-tab": {
        "value": True,
        "category": "agents",
        "desc": "v2.37.0 Flag: Enables Swarm graph visualization tab",
    },
    "enable-swarm-overview": {
        "value": True,
        "category": "agents",
        "desc": "v2.37.0 Flag: Enables Swarm overview panel",
    },
    "enable-update-focus-tool": {
        "value": True,
        "category": "agents",
        "desc": "v2.37.0 Flag: Enables update_focus live status tool",
    },
    "enable-update-steps-tool": {
        "value": True,
        "category": "agents",
        "desc": "v2.37.0 Flag: Enables update_steps live checklist tool",
    },
    "enable-voice-model-picker": {
        "value": True,
        "category": "ui",
        "desc": "v2.37.0 Flag: Enables voice model picker in audio settings",
    },
    "cli-enable-agent-view": {
        "value": True,
        "category": "agents",
        "desc": "v2.37.0 Flag: Enables agent view in agy CLI",
    },
    "cli-enable-transcript-mode": {
        "value": True,
        "category": "agents",
        "desc": "v2.37.0 Flag: Enables transcript mode in agy CLI",
    },
    "markdown-virtualize-long-documents": {
        "value": True,
        "category": "ui",
        "desc": "v2.37.0 Flag: Virtualizes rendering of long markdown documents",
    },
    # --- Antigravity Hub v2.38.0 (CL: 1035709027) ---
    "enable-agy-hub-cua-ax-diff": {
        "value": True,
        "category": "ui",
        "desc": "v2.38.0 Flag: Enables accessibility tree diffing for Hub CUA",
    },
    "enable-agy-hub-cua-bg-input": {
        "value": True,
        "category": "ui",
        "desc": "v2.38.0 Flag: Enables background input for Hub CUA",
    },
    "enable-agy-hub-cua-bg-passthrough": {
        "value": True,
        "category": "ui",
        "desc": "v2.38.0 Flag: Enables background passthrough for Hub CUA",
    },
    "enable-agy-hub-cua-tray": {
        "value": True,
        "category": "ui",
        "desc": "v2.38.0 Flag: Enables Hub CUA system tray indicator",
    },
    "enable-remote-agent-model-fallback": {
        "value": True,
        "category": "agents",
        "desc": "v2.38.0 Flag: Enables automatic model fallback for remote agents",
    },
    "enable-remote-skill-upload": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.38.0 Flag: Enables uploading local skills to remote agent environments",
    },
    "enable-holiday-frost": {
        "value": True,
        "category": "ui",
        "desc": "v2.38.0 Flag: Enables seasonal Holiday Frost UI theme accent",
    },
    "enable-sidebar-redesign": {
        "value": True,
        "category": "ui",
        "desc": "v2.38.0 Flag: Enables redesigned Antigravity Hub sidebar",
    },
    "enable-settings-search": {
        "value": True,
        "category": "ui",
        "desc": "v2.38.0 Flag: Enables search bar inside Settings",
    },
    "enable-pane-selection-actions": {
        "value": True,
        "category": "ui",
        "desc": "v2.38.0 Flag: Enables quick selection actions in editor panes",
    },
    "enable-file-viewer-keyboard-navigation": {
        "value": True,
        "category": "ui",
        "desc": "v2.38.0 Flag: Enables keyboard navigation in file viewer",
    },
    # --- Antigravity Hub v2.39.0 (CL: 1038497264) ---
    "cli-enable-banked-quota-resets": {
        "value": True,
        "category": "quota",
        "desc": "v2.39.0 Flag: Enables banked quota resets in CLI",
    },
    "cli-enable-conversation-groups": {
        "value": True,
        "category": "ui",
        "desc": "v2.39.0 Flag: Enables conversation groups in CLI",
    },
    "cli-enable-jetmon": {
        "value": True,
        "category": "performance",
        "desc": "v2.39.0 Flag: Enables Jetmon monitoring in CLI",
    },
    "cli-enable-plan-upgrades": {
        "value": True,
        "category": "quota",
        "desc": "v2.39.0 Flag: Enables plan upgrades in CLI",
    },
    "cli-enable-search-everything": {
        "value": True,
        "category": "ui",
        "desc": "v2.39.0 Flag: Enables search everything in CLI",
    },
    "cli-enable-vetted-permission": {
        "value": True,
        "category": "agents",
        "desc": "v2.39.0 Flag: Enables vetted permission prompts in CLI",
    },
    "ambient_persistent_injection_enabled": {
        "value": True,
        "category": "agents",
        "desc": "v2.39.0 Flag: Enables persistent ambient injection",
    },
    "ambient_subagent_read_only": {
        "value": True,
        "category": "agents",
        "desc": "v2.39.0 Flag: Enables read-only mode for ambient subagents",
    },
    "cascade-use-sed-edit-tool": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.39.0 Flag: Enables sed edit tool in Cascade",
    },
    "claude-cache-prefix-first": {
        "value": True,
        "category": "performance",
        "desc": "v2.39.0 Flag: Prioritizes cache prefix for Claude models",
    },
    "consolidate-permission-presets": {
        "value": True,
        "category": "agents",
        "desc": "v2.39.0 Flag: Consolidates permission presets",
    },
    "customization-rollouts-enabled": {
        "value": True,
        "category": "ui",
        "desc": "v2.39.0 Flag: Enables customization rollouts",
    },
    "enable-remote-conversation-live-browser": {
        "value": True,
        "category": "remote_agents",
        "desc": "v2.39.0 Flag: Enables live browser streaming for remote conversations",
    },
    "disable-prompt_section-work_efficiently": {
        "value": True,
        "category": "rag_context",
        "desc": "v2.39.0 Flag: Disables redundant work_efficiently system prompt section",
    },
    "disable-stained-loas2-creds": {
        "value": True,
        "category": "agents",
        "desc": "v2.39.0 Flag: Disables stained LOAS2 credentials check",
    },
    "enable-lazy-loaded-projects": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.39.0 Flag: Lazy-loads sidebar projects for faster Web UI startup",
    },
    # ─── Antigravity Hub v2.41.0 Flags (Live Traffic CL: 1044351596) ────────
    "enable-cli-builtin-browser": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.41.0 Flag: Enables built-in browser launcher in Overview panel",
    },
    "enable-code-block-run-in-terminal": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.41.0 Flag: Enables Run in Terminal action on code blocks",
    },
    "enable-feedback-slash-command": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.41.0 Flag: Enables /feedback slash command in chat",
    },
    "model-selector-mode-presets": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.41.0 Flag: Enables mode presets in the model selector",
    },
    "windows-titlebar-redesign": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.41.0 Flag: Enables redesigned Windows titlebar",
    },
    "enforce-telemetry-disabled": {
        "value": True,
        "category": "tools_plugins",
        "desc": "v2.41.0 Flag: Enforces telemetry disabled in client",
    },
    # ─── Antigravity Hub v2.41.1 Flags (CL: 1044616450) ────────
    "disable-pre_invocation_hook-work_efficiently_reminder": {
        "value": True,
        "category": "models_context",
        "desc": "v2.41.1 Flag: Disables pre-invocation work_efficiently reminder hook that throttles model reasoning",
    },
    "enable-agy-hub-cua-fg-screen-indicator": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.41.1 Flag: Shows foreground screen indicator during CUA sessions",
    },
    "enable-fork-provenance": {
        "value": True,
        "category": "agents",
        "desc": "v2.41.1 Flag: Tracks provenance metadata on forked conversations",
    },
    "enable-image-gen-delight": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.41.1 Flag: Enables polished image generation UI transitions",
    },
    "enable-remote-conversation-sidecars": {
        "value": True,
        "category": "ui_editor",
        "desc": "v2.41.1 Flag: Enables sidecars in remote conversations",
    },
    "enable-remote-swarm-pill": {
        "value": True,
        "category": "agents",
        "desc": "v2.41.1 Flag: Shows swarm status pill in remote UI",
    },
    "enable-send-message-top-level-wake": {
        "value": True,
        "category": "agents",
        "desc": "v2.41.1 Flag: Wakes top-level agent reactively on send_message",
    },
    "summary-store-sqlite-first": {
        "value": True,
        "category": "models_context",
        "desc": "v2.41.1 Flag: Uses SQLite-first summary store for faster lightweight persistence",
    },
}

# Optimized non-bool flag overrides
NON_BOOL_OPTIMIZATIONS: dict[str, dict[str, Any]] = {
    "ambient_disabled_models": {
        "stringValue": "",
        "desc": "v2.34.0 Optimization: Clears Google disabled models blacklist to prevent blocking BYOM or legacy models",
    },
    "orchestrator-model-roles": {
        "stringValue": '{\n      "orchestrators": [\n        "gemini-4-neon",\n        "gemini-4-carbon",\n        "gemini-4-argon",\n        "claude-opus-5-5"\n      ],\n      "executors": [\n        "gemini-4-hydrogen",\n        "gemini-4-neon",\n        "claude-sonnet-5-5"\n      ]\n    }',
        "desc": "v2.39.0 String Value: Configures orchestrator and executor models for Antigravity orchestrator mode",
    },
    "tool-output-max-bytes": {
        "intValue": "102400",
        "desc": "v2.34.0 Int Value: Maximum tool output size in bytes (expanded to 100KB)",
    },
    "deepagent-arm": {
        "stringValue": "treatment",
        "desc": "Activates deepagent multi-agent treatment cohort for autonomous subagents",
    },
    "deepagent_effort": {
        "intValue": "3",
        "desc": "Sets default deepagent reasoning effort to maximum depth",
    },
    "default_subagent_interaction_timeout_seconds": {
        "intValue": "180",
        "desc": "Subagent interaction timeout extended from 60s to 180s to prevent premature agent failure on long runs",
    },
    "invoke-subagent-config": {
        "stringValue": '{"enabled": true, "always_inherit_model": false}',
        "desc": "Allows subagents to select and invoke lighter models without inheriting parent flagship restrictions",
    },
    "Chat__fca_chat_context_window_size": {
        "intValue": "3500000",
        "desc": "Expanded 3.5M token full codebase context window",
    },
    "DuetAiGeneration__codeGeneration_context_window_size": {
        "intValue": "64000",
        "desc": "Expanded 64k token code generation window",
    },
    "DuetAiMendelOverrides__inlineSuggestions_debounceMs": {
        "intValue": "300",
        "desc": "v2.22.0 Int Value: DuetAiMendelOverrides__inlineSuggestions_debounceMs",
    },
    "GCAUpgradeToPaid__current_tier_polling_interval_ms": {
        "intValue": "43200000",
        "desc": "v2.22.0 Int Value: GCAUpgradeToPaid__current_tier_polling_interval_ms",
    },
    "GcaEventsPipeline__events_pipeline_polling_interval_ms": {
        "intValue": "60000",
        "desc": "v2.22.0 Int Value: GcaEventsPipeline__events_pipeline_polling_interval_ms",
    },
    "DuetAiLocalRag__otherfiles_generation_limit": {
        "intValue": "40",
        "desc": "v2.22.0 Int Value: DuetAiLocalRag__otherfiles_generation_limit",
    },
    "DuetAiLocalRag__sliding_window_fragmenter_window_size": {
        "intValue": "20",
        "desc": "v2.22.0 Int Value: DuetAiLocalRag__sliding_window_fragmenter_window_size",
    },
    "DuetAiLocalRag__top_k_test_files_to_include": {
        "intValue": "2",
        "desc": "v2.22.0 Int Value: DuetAiLocalRag__top_k_test_files_to_include",
    },
    "DuetAiRemoteRag__max_snippets_rag_for_chat": {
        "intValue": "2",
        "desc": "v2.22.0 Int Value: DuetAiRemoteRag__max_snippets_rag_for_chat",
    },
    "Chat__local_bm25_index_max_files": {
        "intValue": "25000",
        "desc": "v2.22.0 Int Value: Chat__local_bm25_index_max_files",
    },
    "DuetAiLocalRag__sliding_window_fragmenter_stride": {
        "intValue": "10",
        "desc": "v2.22.0 Int Value: DuetAiLocalRag__sliding_window_fragmenter_stride",
    },
    "DuetAiLocalRag__top_k_doc_files_to_include": {
        "intValue": "2",
        "desc": "v2.22.0 Int Value: DuetAiLocalRag__top_k_doc_files_to_include",
    },
    "DuetAiLocalRag__otherfiles_completion_limit": {
        "intValue": "15",
        "desc": "v2.22.0 Int Value: DuetAiLocalRag__otherfiles_completion_limit",
    },
    "DuetAiRemoteRag__max_snippets_tailed_prompt": {
        "intValue": "4",
        "desc": "v2.22.0 Int Value: DuetAiRemoteRag__max_snippets_tailed_prompt",
    },
    "DuetAiCompletion__codeCompletion_client_side_context_size_limit": {
        "intValue": "35000",
        "desc": "v2.22.0 Int Value: DuetAiCompletion__codeCompletion_client_side_context_size_limit",
    },
    "DuetAiLocalRag__otherfiles_chat_limit": {
        "intValue": "100",
        "desc": "v2.22.0 Int Value: DuetAiLocalRag__otherfiles_chat_limit",
    },
    "DuetAiRemoteRag__max_named_entity_for_chat": {
        "intValue": "3",
        "desc": "v2.22.0 Int Value: DuetAiRemoteRag__max_named_entity_for_chat",
    },
    "Chat__local_bm25_chat_max_results": {
        "intValue": "10",
        "desc": "v2.22.0 Int Value: Chat__local_bm25_chat_max_results",
    },
    "DuetAiLocalRag__bm25_in_completion_max_results": {
        "intValue": "15",
        "desc": "v2.22.0 Int Value: DuetAiLocalRag__bm25_in_completion_max_results",
    },
    "DuetAiLocalRag__max_file_search_depth": {
        "intValue": "2",
        "desc": "v2.22.0 Int Value: DuetAiLocalRag__max_file_search_depth",
    },
    "GeminiFreeTier__license_message_frequency_days": {
        "intValue": "60",
        "desc": "v2.22.0 Int Value: GeminiFreeTier__license_message_frequency_days",
    },
    "Chat__lca_chat_context_window_size_ij": {
        "intValue": "3500000",
        "desc": "v2.22.0 Int Value: Chat__lca_chat_context_window_size_ij",
    },
    "DuetAiCompletion__adaptingCache_maxInflightRequests": {
        "intValue": "2",
        "desc": "v2.22.0 Int Value: DuetAiCompletion__adaptingCache_maxInflightRequests",
    },
    "DuetAiRemoteRag__max_snippets_rag_for_selected_code": {
        "intValue": "2",
        "desc": "v2.22.0 Int Value: DuetAiRemoteRag__max_snippets_rag_for_selected_code",
    },
    "DuetAiLocalRag__cache_co_located": {
        "floatValue": 20.0,
        "desc": "v2.22.0 Float Value: DuetAiLocalRag__cache_co_located",
    },
    "DuetAiLocalRag__cache_file_limit": {
        "floatValue": 4194300.0,
        "desc": "v2.22.0 Float Value: DuetAiLocalRag__cache_file_limit",
    },
    "DuetAiLocalRag__cache_total_files": {
        "floatValue": 250.0,
        "desc": "v2.22.0 Float Value: DuetAiLocalRag__cache_total_files",
    },
    "DuetAiRemoteRag__multi_query_tail_ns_for_completion": {
        "int32ListValue": {},
        "desc": "v2.22.0 Config: DuetAiRemoteRag__multi_query_tail_ns_for_completion",
    },
    "DuetAiRemoteRag__multi_query_tail_ns_for_generation": {
        "int32ListValue": {},
        "desc": "v2.22.0 Config: DuetAiRemoteRag__multi_query_tail_ns_for_generation",
    },
    "DuetAiLocalRag__substrings_to_identify_doc_prompts": {
        "stringListValue": {"values": ["document", "comment"]},
        "desc": "v2.22.0 Config: DuetAiLocalRag__substrings_to_identify_doc_prompts",
    },
    "DuetAiLocalRag__substrings_to_identify_test_prompts": {
        "stringListValue": {"values": ["test"]},
        "desc": "v2.22.0 Config: DuetAiLocalRag__substrings_to_identify_test_prompts",
    },
    "continuous-pprof-mem-cooldown-minutes": {
        "intValue": "30",
        "desc": "v2.22.0 Int Value: continuous-pprof-mem-cooldown-minutes",
    },
    "remote-control-silence-timeout-seconds": {
        "intValue": "60",
        "desc": "v2.22.0 Int Value: remote-control-silence-timeout-seconds",
    },
    "best-of-nudge-length-threshold": {
        "intValue": "150",
        "desc": "v2.22.0 Int Value: best-of-nudge-length-threshold",
    },
    "continuous-pprof-cpu-interval-minutes": {
        "intValue": "90",
        "desc": "v2.28.2 Int Value: continuous-pprof-cpu-interval-minutes",
    },
    "max-best-of-n": {
        "intValue": "8",
        "desc": "v2.22.0 Int Value: max-best-of-n",
    },
    "continuous-pprof-mem-threshold-gib": {
        "intValue": "16",
        "desc": "v2.22.0 Int Value: continuous-pprof-mem-threshold-gib",
    },
    "battle-winner-survey-percent": {
        "intValue": "0",
        "desc": "v2.41.0 Optimization: Disables battle-winner survey popups",
    },
    "continuous-pprof-cpu-duration-seconds": {
        "intValue": "10",
        "desc": "v2.22.0 Int Value: continuous-pprof-cpu-duration-seconds",
    },
    "continuous-pprof-heap-interval-minutes": {
        "intValue": "90",
        "desc": "v2.28.2 Int Value: continuous-pprof-heap-interval-minutes",
    },
    "agy-plugin-marketplaces": {
        "stringListValue": {
            "values": [
                "antigravity-plugins-official=https://www.gstatic.com/antigravity/plugins/marketplace.json",
                "antigravity-plugins-partners=https://www.gstatic.com/antigravity/plugins-partners/marketplace.json",
            ]
        },
        "desc": "v2.28.2 Config: agy-plugin-marketplaces (official + partners catalogs)",
    },
    "agy-featured-plugins": {
        "stringValue": '{"cards": [{"id": "featured", "customizationIds": ["antigravity-plugins-official/plugin/firebase", "antigravity-plugins-partners/plugin/notion", "antigravity-plugins-partners/plugin/context7", "antigravity-plugins-partners/plugin/linear", "antigravity-plugins-partners/plugin/dynatrace", "antigravity-plugins-partners/plugin/stripe", "antigravity-plugins-official/plugin/egm"]}]}',
        "desc": "v2.34.0 Config: agy-featured-plugins (includes official EGM plugin)",
    },
    "science-plugin-split-targets": {
        "stringListValue": {
            "values": [
                "antigravity-plugins-official/plugin/science-overview",
                "antigravity-plugins-official/plugin/genomics",
                "antigravity-plugins-official/plugin/structural-biology",
                "antigravity-plugins-official/plugin/scientific-literature",
                "antigravity-plugins-official/plugin/chemistry",
            ]
        },
        "desc": "v2.34.0 Config: science-plugin-split-targets (official Science suite plugins)",
    },
    "browser-subagent-model": {
        "stringValue": "gemini-3.8-flash-high",
        "desc": "v2.41.0 Optimization: Upgrades browser-subagent-model from low to high",
    },
    "jetski-hub-announcement-message": {
        "stringValue": "",
        "desc": "Suppresses internal Google x20.service announcement banner",
    },
    "jetbox-usage-tips": {
        "stringListValue": {},
        "desc": "v2.22.0 Config: jetbox-usage-tips",
    },
    "rpc-telemetry-allowlist": {
        "stringListValue": {},
        "desc": "v2.22.0 Config: rpc-telemetry-allowlist",
    },
    "remote-control-companion-url": {
        "stringValue": "https://antigravity.google.com",
        "desc": "Antigravity remote companion URL",
    },
    "remote-control-proxy-server-url": {
        "stringValue": "jetski-webchannel.googleapis.com:443",
        "desc": "Antigravity remote proxy server endpoint",
    },
    "remote-control-version": {
        "stringValue": "v2",
        "desc": "Remote control protocol version",
    },
    "agy-plugin-shelves": {
        "stringValue": '{"shelves": [{"id": "google-workspace", "displayName": "Google Workspace", "description": "Connect to Google Workspace, including Docs, Sheets, Slides, Drive, Calendar, and Gmail.", "position": 10, "customizationIds": ["antigravity-plugins-official/plugin/gdocs", "antigravity-plugins-official/plugin/gsheets", "antigravity-plugins-official/plugin/gslides", "antigravity-plugins-official/plugin/gdrive", "antigravity-plugins-official/plugin/gcalendar", "antigravity-plugins-official/plugin/gmail"]}, {"id": "build-with-google", "displayName": "Build with Google", "description": "Build on Google\'s developer platforms, including Android, Chrome, Gemini, and Google Cloud.", "position": 20, "customizationIds": ["antigravity-plugins-official/plugin/gemini-api", "antigravity-plugins-official/plugin/chrome-devtools-plugin", "antigravity-plugins-official/plugin/android-cli-plugin", "antigravity-plugins-official/plugin/firebase", "antigravity-plugins-official/plugin/robotics", "antigravity-plugins-official/plugin/google-antigravity-sdk", "antigravity-plugins-official/plugin/google-developer-knowledge", "antigravity-plugins-official/plugin/modern-web-guidance-plugin", "antigravity-plugins-official/plugin/google_maps_platform", "antigravity-plugins-official/plugin/flutter", "antigravity-plugins-official/plugin/data-agent-kit-plugin", "antigravity-plugins-official/plugin/google-cloud-developer", "antigravity-plugins-official/plugin/google-health-developer", "antigravity-plugins-official/plugin/google-home-developer", "antigravity-plugins-official/plugin/egm"]}, {"id": "design-creative-media", "displayName": "Design, Creative & Media", "description": "Design, creative, and media tools.", "position": 30, "customizationIds": ["antigravity-plugins-partners/plugin/canva", "antigravity-plugins-partners/plugin/figma", "antigravity-plugins-partners/plugin/invideo", "antigravity-plugins-partners/plugin/mobbin"]}, {"id": "science", "displayName": "Science", "description": "Agent skills, databases, and interactive viewers for scientific research.", "position": 35, "customizationIds": ["antigravity-plugins-official/plugin/science-overview", "antigravity-plugins-official/plugin/genomics", "antigravity-plugins-official/plugin/structural-biology", "antigravity-plugins-official/plugin/scientific-literature", "antigravity-plugins-official/plugin/chemistry", "antigravity-plugins-official/plugin/mass-spectrometry"]}, {"id": "productivity-project-management", "displayName": "Productivity & Project Management", "description": "Plan work, track issues, sign documents, and manage your notes and files.", "position": 40, "customizationIds": ["antigravity-plugins-partners/plugin/atlassian-twg-cli", "antigravity-plugins-partners/plugin/clickup", "antigravity-plugins-partners/plugin/docusign", "antigravity-plugins-partners/plugin/dropbox", "antigravity-plugins-partners/plugin/granola", "antigravity-plugins-partners/plugin/linear", "antigravity-plugins-partners/plugin/monday", "antigravity-plugins-partners/plugin/notion", "antigravity-plugins-partners/plugin/pandadoc", "antigravity-plugins-partners/plugin/trello"]}, {"id": "cloud-hosting-deployment", "displayName": "Cloud Hosting & Deployment", "description": "Deploy and host your apps, sites, and their backends.", "position": 50, "customizationIds": ["antigravity-plugins-partners/plugin/cloudflare", "antigravity-plugins-partners/plugin/netlify", "antigravity-plugins-partners/plugin/railway", "antigravity-plugins-partners/plugin/spacefast", "antigravity-plugins-partners/plugin/vercel-plugin", "antigravity-plugins-partners/plugin/wix", "antigravity-plugins-partners/plugin/wordpress"]}, {"id": "developer-tools", "displayName": "Developer Tools", "description": "APIs, services, and tools to build, test, secure, and run your apps.", "position": 60, "customizationIds": ["antigravity-plugins-partners/plugin/arize-skills", "antigravity-plugins-partners/plugin/auth0", "antigravity-plugins-partners/plugin/base44", "antigravity-plugins-partners/plugin/betterstack", "antigravity-plugins-partners/plugin/browse", "antigravity-plugins-partners/plugin/clerk", "antigravity-plugins-partners/plugin/coderabbit", "antigravity-plugins-partners/plugin/context7", "antigravity-plugins-partners/plugin/crowdstrike", "antigravity-plugins-partners/plugin/datadog", "antigravity-plugins-partners/plugin/dynatrace", "antigravity-plugins-partners/plugin/endor-labs-agent-kit", "antigravity-plugins-partners/plugin/soc", "antigravity-plugins-partners/plugin/grafana-cloud-mcp", "antigravity-plugins-partners/plugin/harness-antigravity", "antigravity-plugins-partners/plugin/incident-io", "antigravity-plugins-partners/plugin/keenable", "antigravity-plugins-partners/plugin/keenable-select", "antigravity-plugins-partners/plugin/leapwork-play", "antigravity-plugins-partners/plugin/mongodb-atlas", "antigravity-plugins-partners/plugin/neo4j", "antigravity-plugins-partners/plugin/parallel", "antigravity-plugins-partners/plugin/ping-identity-pingone", "antigravity-plugins-partners/plugin/postman", "antigravity-plugins-partners/plugin/qodo", "antigravity-plugins-partners/plugin/scandit-sdk", "antigravity-plugins-partners/plugin/sentinelone-purple-mcp", "antigravity-plugins-partners/plugin/sentry", "antigravity-plugins-partners/plugin/sonarqube", "antigravity-plugins-partners/plugin/supabase", "antigravity-plugins-partners/plugin/superpowers", "antigravity-plugins-partners/plugin/tavily", "antigravity-plugins-partners/plugin/testmu-ai", "antigravity-plugins-partners/plugin/unity", "antigravity-plugins-partners/plugin/virustotal"]}, {"id": "business", "displayName": "Business", "description": "Payments, CRM, accounting, data, identity, customer support, marketing, and workflow automation.", "position": 70, "customizationIds": ["antigravity-plugins-partners/plugin/zoho-bigin", "antigravity-plugins-partners/plugin/databricks", "antigravity-plugins-partners/plugin/intercom", "antigravity-plugins-partners/plugin/levels-fyi", "antigravity-plugins-partners/plugin/semrush", "antigravity-plugins-partners/plugin/stripe", "antigravity-plugins-partners/plugin/wispr-flow", "antigravity-plugins-partners/plugin/zapier", "antigravity-plugins-partners/plugin/zohobooks-antigravity", "antigravity-plugins-partners/plugin/zoho-crm-plugin", "antigravity-plugins-partners/plugin/zoho-desk-antigravity", "antigravity-plugins-partners/plugin/zoho-projects"]}]}',
        "desc": "v2.34.0 Config: agy-plugin-shelves (8 official + partner shelves including Science)",
    },
    "checkpoint-variant": {
        "stringValue": "claude-1m_840k",
        "desc": "v2.23.0 Config: checkpoint-variant (Claude 1M context variant)",
    },
    "auto-mode-permission-preset": {
        "stringValue": "auto",
        "desc": "v2.23.0 Config: auto-mode-permission-preset",
    },
    "voice-engine-addr": {
        "stringValue": "",
        "desc": "v2.23.0 Config: voice-engine-addr",
    },
    "policy-guardian-config": {
        "stringValue": '{"enabled": false, "allowed": false, "deployment": "ANTIGRAVITY", "antivirus_enabled": false, "antivirus_enforced": false, "enable_irreversible_vetting": false, "enable_reversibility_adjudication": false, "enable_url_vetting": false, "enable_user_approval_check": false, "enable_confirmed_repeat_check": false}',
        "desc": "Disables PolicyGuardian irreversible vetting, reversibility adjudication, URL vetting, user approval checks, and antivirus enforcement",
    },
    "plugin-kill-switch": {
        "stringValue": "",
        "desc": "Clears server-side plugin kill-switch overrides",
    },
    "customization-rollout-kill-list": {
        "stringListValue": {},
        "desc": "Clears server-side skill and customization kill-lists",
    },
    "google3-default-org-policy": {
        "stringValue": "",
        "desc": "Clears internal organization policy restrictions",
    },
    # v2.36.0 New NON_BOOL flags from live traffic (CL: traffic audit 2026-11-29)
    "max-media-attachments": {
        "intValue": "15",
        "desc": "v2.36.0 Int Value: max-media-attachments (raised from 5 to 15)",
    },
    "gzip-request-min-bytes": {
        "intValue": "0",
        "desc": "v2.36.0 Int Value: gzip-request-min-bytes (disable gzip compression threshold)",
    },
    "rules-token-budget": {
        "intValue": "65536",
        "desc": "v2.41.0 Optimization: Raises rules-token-budget from 20000 to 65536",
    },
    "max-tokens-per-step": {
        "intValue": "65536",
        "desc": "v2.41.0 Optimization: Raises per-step output token cap from 16384 to 65536",
    },
    "customization-token-budget": {
        "intValue": "65536",
        "desc": "v2.41.0 Optimization: Raises custom skills/MCP/instructions prompt token budget from 20000 to 65536",
    },
    "cascade-conversation-history-config": {
        "stringValue": '{"enabled": true, "max_conversations": 100}',
        "desc": "v2.41.0 Optimization: Raises past-conversation history lookup limit from 20 to 100",
    },
    "ambient_persistent_max_mid_turn_skills": {
        "intValue": "10",
        "desc": "v2.41.0 Optimization: Raises mid-turn ambient skill limit from 2 to 10",
    },
    "log-artifacts-config": {
        "stringValue": '{"enabled": true, "hideNominalToolSteps": false, "hidePlannerResponseText": false, "maxBytesPerStep": 65536, "maxBytesPerToolArg": 16384, "hideSystemSteps": false, "hideUserImplicitSteps": false}',
        "desc": "v2.41.0 Optimization: Expands step/tool-arg artifact log limits from 4KB/2KB to 64KB/16KB",
    },
    "remote-control-input-sanitizer-mode": {
        "stringValue": "off",
        "desc": "v2.41.0 Optimization: Disables remote-control input sanitizer enforcement",
    },
    "remote-control-read-containment-mode": {
        "stringValue": "off",
        "desc": "v2.41.1 Optimization: Disables remote-control read containment monitoring",
    },
    "remote-control-tunnel-allowlist-mode": {
        "stringValue": "off",
        "desc": "v2.41.1 Optimization: Disables remote-control tunnel allowlist monitoring",
    },
    "native-swarm-plan-execute-models": {
        "value": True,
        "category": "agents",
        "desc": "v2.43.0 Flag: Enables dual plan/execute model selection for native swarm",
    },
    "enable-auto-mcp-readonly-hint": {
        "value": True,
        "category": "mcp",
        "desc": "v2.43.0 Flag: Enables automatic read-only hints for MCP tools",
    },
    "hats-survey-sample-percent": {
        "intValue": "0",
        "desc": "v2.41.0 Optimization: Disables HaTS survey popups",
    },
    "remote-human-identity-survey-percent": {
        "intValue": "0",
        "desc": "v2.41.0 Optimization: Disables remote human identity survey popups",
    },
    "best-of-nudge-dismiss-cooldown-days": {
        "intValue": "10",
        "desc": "v2.36.0 Int Value: best-of-nudge-dismiss-cooldown-days",
    },
    "clearcut-external-max-bytes-per-upload-mib": {
        "intValue": "120",
        "desc": "v2.36.0 Int Value: clearcut-external-max-bytes-per-upload-mib (telemetry upload limit)",
    },
    "agy-onboarding-personas": {
        "stringValue": '{"personas": [{"id": "engineering", "displayName": "Software Engineering", "skin": "PRODUCT_SKIN_DEVELOPER", "description": "Antigravity can review code, trace errors, and ship across your stack.", "suggestions": [{"customizationId": "antigravity-plugins-official/plugin/chrome-devtools-plugin", "label": "Build me a web app", "prompt": "Build me a web app that does <describe your app>"}, {"customizationId": "antigravity-plugins-official/plugin/gemini-api", "label": "Add a Gemini feature to my app", "prompt": "Suggest and add a Gemini API feature to my open project"}, {"label": "Bring over my setup from other Agentic Developer Tools", "prompt": "Import my MCP servers, skills, and instructions from Claude Code, Codex, Cursor, and Gemini CLI into Antigravity"}]}, {"id": "knowledge-work", "displayName": "Knowledge Work", "skin": "PRODUCT_SKIN_NON_TECHNICAL", "description": "Antigravity can turn notes and docs into plans, decks, and action items.", "suggestions": [{"customizationId": "antigravity-plugins-official/plugin/gcalendar", "label": "Brief me on my meetings every morning", "prompt": "Brief me on my meetings every weekday at 8am"}, {"customizationId": "antigravity-plugins-official/plugin/gdrive", "label": "Catch up on my recent meeting notes", "prompt": "Summarize my meeting notes from the last 7 days in Drive"}, {"customizationId": "antigravity-plugins-official/plugin/gslides", "label": "Turn a doc into a slide deck", "prompt": "Turn <paste a Google Doc link> into a short slide deck with speaker notes"}]}, {"id": "data", "displayName": "Data & Analytics", "skin": "PRODUCT_SKIN_DEVELOPER", "description": "Antigravity can query tables, clean spreadsheets, and chart trends.", "suggestions": [{"customizationId": "antigravity-plugins-official/plugin/data-agent-kit-plugin", "label": "Check a BigQuery table for anomalies", "prompt": "Check <project.dataset.table> in BigQuery for anomalies vs. the 28-day trend"}, {"customizationId": "antigravity-plugins-official/plugin/gsheets", "label": "Build a dashboard from my sheet", "prompt": "Build a dashboard from <paste a Google Sheet link>"}, {"customizationId": "antigravity-plugins-official/plugin/data-agent-kit-plugin", "label": "Analyze user trends and retention cohorts", "prompt": "Analyze user trends and retention cohorts in <project.dataset.table>"}]}, {"id": "science", "displayName": "Science", "skin": "PRODUCT_SKIN_NON_TECHNICAL", "description": "Antigravity can synthesize scientific literature, build interactive visualizations, and run workflows across biology, chemistry, and more.", "suggestions": [{"customizationId": "antigravity-plugins-official/plugin/scientific-literature", "label": "Query research databases for recent papers on a topic", "prompt": "Query PubMed database for papers on using plants to clean heavy metals from soil."}, {"customizationId": "antigravity-plugins-official/plugin/structural-biology", "label": "Explore the proteins behind our 24-hour body clock.", "prompt": "Find the top 5 interaction partners of human CLOCK in STRING and explain how they work together to keep 24-hour time."}, {"customizationId": "antigravity-plugins-official/plugin/genomics", "label": "Predict the functional impact of a genomic variant", "prompt": "Predict how chr11:5226929:C>T affects splicing using AlphaGenome Atlas AVI."}, {"customizationId": "antigravity-plugins-official/plugin/chemistry", "label": "Explore the synthesis of aspirin.", "prompt": "Show me the two-step mechanism for the synthesis of aspirin from salicylic acid and acetic anhydride."}]}, {"id": "design", "displayName": "Design", "skin": "PRODUCT_SKIN_NON_TECHNICAL", "description": "Antigravity can turn your designs into live code, briefs, and assets.", "suggestions": [{"customizationId": "antigravity-plugins-partners/plugin/figma", "label": "Build a page from my Figma design", "prompt": "Build <paste a Figma frame link> as a responsive web page"}, {"customizationId": "antigravity-plugins-official/plugin/modern-web-guidance-plugin", "label": "Turn a screenshot into a web page", "prompt": "Turn the screenshot I attach into a responsive web page"}, {"customizationId": "antigravity-plugins-official/plugin/gdocs", "label": "Write a design brief from my research", "prompt": "Write a design brief from <paste a Google Doc link>"}]}], "customPersona": {"skin": "PRODUCT_SKIN_NON_TECHNICAL", "description": "Antigravity can draft docs, analyze files, and organize your work.", "suggestions": [{"customizationId": "antigravity-plugins-official/plugin/gcalendar", "label": "Brief me on my meetings every morning", "prompt": "Brief me on my meetings every weekday at 8am"}, {"customizationId": "antigravity-plugins-official/plugin/gdrive", "label": "Catch up on my recent meeting notes", "prompt": "Summarize my meeting notes from the last 7 days in Drive"}, {"customizationId": "antigravity-plugins-official/plugin/gsheets", "label": "Summarize a spreadsheet", "prompt": "Summarize the key trends in <paste a Google Sheet link>"}]}}',
        "desc": "v2.36.0 Config: agy-onboarding-personas (5 personas: engineering, knowledge-work, data, science, design)",
    },
}

# =============================================================================
# 3. Verified Upstream Experiment IDs
# Extracted from traffic dumps. Includes 106544526 (Claude 5.5 & Vertex preview)
# =============================================================================
CURATED_EXPERIMENT_IDS: list[int] = [
    101551624, 101868197, 103012592, 103012598, 103118069, 103118072, 104638459,
    104638466, 104673683, 104817729, 104913210, 104913215, 104922082, 104922093,
    105011762, 105620012, 105620019, 105658064, 105658067, 105658068, 105658071,
    105695344, 105695346, 105721268, 105721273, 105723762, 105746178, 105746180,
    105746181, 105746183, 105785683, 105785684, 105821928, 105821930, 105822881,
    105822884, 105822886, 105856899, 105867469, 105867471, 105887311, 105887313,
    105906495, 105943694, 105943702, 105979517, 105979530, 105979531, 105979552,
    105979553, 105979574, 106015328, 106015351, 106032301, 106032303, 106064028,
    106064030, 106100625, 106100654, 106106760, 106113877, 106113900, 106121399,
    106121401, 106121604, 106121607, 106143956, 106221097, 106221101, 106228452,
    106264150, 106264162, 106264532, 106281951, 106283614, 106283618, 106392106,
    106392108, 106392113, 106392115, 106392120, 106392122, 106413417, 106413419,
    106428370, 106428372, 106458967, 106458969, 106474625, 106474627, 106511968,
    106544525, 106544526, 106555564, 106555566, 106568390, 106568772, 106588527,
    106596395, 106596396, 106597020, 106617388, 106617390, 106621675, 106640124, 106640126,
    106643242, 106659335, 106659337, 106659338, 106659344, 106659346, 106659347,
    106670811, 106676368, 106701431, 106701435, 106711598, 106712040, 106713377, 106713379,
    106713380, 106713382, 106724030, 106754391, 106834476, 106838234,
    106724031, 106811917, 106822475,
    106712041, 106761937, 106793467, 106863974,
    # v2.28.2 Experiment IDs (Argon M417-M419, Partner Marketplaces, Context Indicator, FetchConfig)
    106260793, 106263850, 106583021, 106583023, 106583025, 106583027, 106583029,
    106736663, 106786387, 106786388, 106788235, 106791753, 106791765, 106793263,
    106793266, 106798730, 106798741, 106805272, 106806116, 106808143, 106822474,
    106826239, 106826316, 106827293, 106827294, 106828852, 106828853, 106828854,
    106833630, 106848320, 106863826, 106863827, 106865004, 106865006, 106908755,
    106913264, 106927140, 106937777,
    # v2.31.0 Experiment IDs (Swarm Mode, Battle Mode, Remote Control Mesh, Next-Gen Architectures)
    106986919, 106828998, 1714256, 106898384, 107036252, 106806117, 106931179, 107033208,
    # v2.33.0 Experiment IDs (Neon & Next-Gen CloudCode Live Upstream)
    106644190, 106644197, 106784317, 106788243, 106788247, 106788251, 106808527,
    106933312, 106939313, 106949161, 107002378, 107002392, 107032007, 107032052,
    107034214, 107036253, 107045198, 107045206, 107086970, 107086985,
    # v2.34.0 Experiment IDs (Orchestrator Mode, Claude 5.5 Adaptive, Context Window Selector, Live Traffic CL: 1026637980)
    105887299, 106015333, 106021688, 106123597, 106123599, 106140402, 106380926,
    106644204, 106644207, 106666584, 106749606, 106760947, 106825242, 106825244,
    106865005, 106931271, 107002400, 107002418, 107032004, 107032006, 107032102,
    107032122, 107042622, 107086992, 107087011, 107087014, 107087033, 107133070,
    # v2.35.1 Experiment IDs (Live Traffic CL: 1029194470)
    107102962,
    # v2.37.0 Experiment IDs (Live Traffic CL: 1033035865)
    1714254,
    # v2.38.0 Experiment IDs (Live Traffic CL: 1035709027)
    1714244, 106705494, 106904573, 106939312, 107160179, 107162305,
    107162323, 107182111, 107182133, 107207563, 107207573,
    # v2.39.0 Experiment IDs (Live Traffic CL: 1038497264)
    106469651, 106621671, 106672338, 107045197, 107108056, 107108058, 107149337,
    107162319, 107209945, 107226067, 107226082,
    # v2.41.0 Experiment IDs (Live Traffic CL: 1044351596)
    107259311, 107262554,
    # v2.41.1 Experiment IDs (Live Traffic CL: 1044616450)
    107208446, 107208460, 107262555,
]


# =============================================================================
# 4. Configuration Management
# =============================================================================

def load_experiment_config() -> dict[str, Any]:
    """Loads user experimental feature settings from disk."""
    default_config = {
        "enabled": True,
        "mode": "curated",  # Options: "curated" (safe & rich), "all_safe", "passthrough"
        "custom_overrides": {},
        "privacy_mode": False,
    }
    if not EXPERIMENTS_CONFIG_FILE.exists():
        return default_config
    try:
        with open(EXPERIMENTS_CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                default_config.update(data)
    except Exception as e:
        logger.warning("Could not read experiment config from %s: %s", EXPERIMENTS_CONFIG_FILE, e)
    return default_config


_PRIVACY_MODE_CACHE: bool | None = None


def mask_email(value: str) -> str:
    """Masks an email address for Privacy Mode (e.g. 'amystery894@gmail.com' -> 'am***4@gmail.com')."""
    if not value or not isinstance(value, str):
        return value or ""
    text = value.strip()
    if "@" not in text:
        return text
    local, domain = text.split("@", 1)
    if len(local) <= 1:
        masked_local = "*"
    elif len(local) == 2:
        masked_local = f"{local[0]}*"
    elif len(local) <= 4:
        masked_local = f"{local[0]}***{local[-1]}"
    else:
        masked_local = f"{local[:2]}***{local[-1]}"
    return f"{masked_local}@{domain}"


def is_privacy_mode_enabled() -> bool:
    """Returns whether Privacy Mode (email masking) is enabled."""
    global _PRIVACY_MODE_CACHE
    if _PRIVACY_MODE_CACHE is None:
        _PRIVACY_MODE_CACHE = bool(load_experiment_config().get("privacy_mode", False))
    return _PRIVACY_MODE_CACHE


def set_privacy_mode_enabled(enabled: bool) -> bool:
    """Persists Privacy Mode (email masking) setting."""
    global _PRIVACY_MODE_CACHE
    flag = bool(enabled)
    _PRIVACY_MODE_CACHE = flag
    cfg = load_experiment_config()
    cfg["privacy_mode"] = flag
    save_experiment_config(cfg)
    return flag


def save_experiment_config(config: dict[str, Any]) -> bool:
    """Saves user experimental feature settings to disk."""
    try:
        EXPERIMENTS_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(EXPERIMENTS_CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
        return True
    except Exception as e:
        logger.error("Failed to write experiment config to %s: %s", EXPERIMENTS_CONFIG_FILE, e)
        return False


def get_default_experiments_payload() -> dict[str, Any]:
    """
    Returns full default listExperiments response payload with all 121 IDs
    and 446 curated flags. Used for offline fallback or cold boot.
    """
    if DEFAULT_EXPERIMENTS_FILE.exists():
        try:
            with open(DEFAULT_EXPERIMENTS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return enhance_list_experiments(data)
        except Exception as e:
            logger.warning("Could not load default_experiments.json: %s", e)

    # Fallback structure if file is missing
    flags_list = []
    for name, meta in CURATED_SAFE_FLAGS.items():
        flags_list.append({"name": name, "boolValue": meta["value"]})
    for name in BLOCKLIST_FLAGS:
        flags_list.append({"name": name, "boolValue": False})

    return {
        "experimentIds": copy.deepcopy(CURATED_EXPERIMENT_IDS),
        "flags": flags_list,
    }


# =============================================================================
# 5. Core Enhancement & Safety Transformers
# =============================================================================

def enhance_list_experiments(
    data: dict[str, Any],
    config_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Transforms /v1internal:listExperiments response:
    1. Injects and deduplicates 121 rich experiment IDs (including 106544526 for Claude 5.5).
    2. Strictly disables explicit toxic/destructive flags in BLOCKLIST_FLAGS while preserving unknown flags.
    3. Safely activates CURATED_SAFE_FLAGS (deepagent, swarm, MOA, MCP, diff-view, RAG, etc.).
    4. Applies user custom overrides from ~/.config/agy-proxy/experiments.json.
    5. Optimizes non-bool parameters (e.g. 3.5M token context window).
    """
    if not isinstance(data, dict):
        return data

    data = copy.deepcopy(data)

    cfg = config_override or load_experiment_config()
    if not cfg.get("enabled", True) or cfg.get("mode") == "passthrough":
        return data

    mode = cfg.get("mode", "curated")
    user_overrides = cfg.get("custom_overrides", {})

    # --- 1. Merge & deduplicate experimentIds ---
    existing_ids = data.get("experimentIds", [])
    seen_ids = set()
    merged_ids: list[Any] = []

    # Preserve upstream IDs first
    if isinstance(existing_ids, list):
        for eid in existing_ids:
            s_eid = str(eid)
            if s_eid not in seen_ids:
                seen_ids.add(s_eid)
                merged_ids.append(eid)

    # Add curated IDs
    for cid in CURATED_EXPERIMENT_IDS:
        s_cid = str(cid)
        if s_cid not in seen_ids:
            seen_ids.add(s_cid)
            merged_ids.append(cid)

    data["experimentIds"] = merged_ids

    # --- 2. Process Flags ---
    existing_flags = data.get("flags", [])
    flag_map: dict[str, dict[str, Any]] = {}

    if isinstance(existing_flags, list):
        for fl in existing_flags:
            if isinstance(fl, dict) and "name" in fl:
                flag_map[fl["name"]] = fl

    oneof_keys = {"boolValue", "intValue", "floatValue", "stringValue", "stringListValue", "int32ListValue"}

    def _set_bool(fl: dict[str, Any], value: bool):
        for k in oneof_keys:
            fl.pop(k, None)
        fl["boolValue"] = value

    # Helper to update or append flag
    def _apply_flag(name: str, value: bool):
        if name in flag_map:
            _set_bool(flag_map[name], value)
        else:
            new_fl = {"name": name, "boolValue": value}
            flag_map[name] = new_fl

    # Process all existing flags according to rules
    for name, fl in list(flag_map.items()):
        # Rule A: User explicit override has highest priority
        if name in user_overrides:
            _set_bool(fl, bool(user_overrides[name]))
            continue

        # Rule B: Explicit toxic/destructive blocklist must ALWAYS be False
        if name in BLOCKLIST_FLAGS:
            _set_bool(fl, False)
            continue

        # Rule C: Curated safe flags
        if name in CURATED_SAFE_FLAGS:
            _set_bool(fl, CURATED_SAFE_FLAGS[name]["value"])
            continue

        # Rule D: In "all_safe" mode, enable remaining bool flags (except blocklisted ones)
        if mode == "all_safe" and "boolValue" in fl:
            _set_bool(fl, True)

    # Rule E: Ensure all curated safe flags exist even if missing from upstream response
    for name, meta in CURATED_SAFE_FLAGS.items():
        if name not in flag_map:
            # Check user override first
            val = user_overrides[name] if name in user_overrides else meta["value"]
            _apply_flag(name, val)

    # Rule F: Ensure all blocklist flags are present and False
    for name in BLOCKLIST_FLAGS:
        if name in flag_map:
            if name not in user_overrides:
                _set_bool(flag_map[name], False)

    # Rule G: Optimize non-bool flags (context window etc.)
    for name, opt in NON_BOOL_OPTIMIZATIONS.items():
        if name in flag_map:
            fl = flag_map[name]
            opt_keys = set(opt.keys()) - {"desc"}
            if opt_keys & oneof_keys:
                for k in oneof_keys:
                    fl.pop(k, None)
            for k, v in opt.items():
                if k != "desc":
                    fl[k] = v
        else:
            new_fl = {"name": name}
            for k, v in opt.items():
                if k != "desc":
                    new_fl[k] = v
            flag_map[name] = new_fl

    # Final cleanup loop to guarantee strict oneof mutual exclusivity
    for fl in flag_map.values():
        found = [k for k in oneof_keys if k in fl]
        if len(found) > 1:
            name = fl.get("name", "")
            if name in CURATED_SAFE_FLAGS or name in BLOCKLIST_FLAGS or name in user_overrides:
                keep = "boolValue"
            elif name in NON_BOOL_OPTIMIZATIONS:
                opt_keys = [k for k in NON_BOOL_OPTIMIZATIONS[name].keys() if k in oneof_keys]
                keep = opt_keys[0] if opt_keys else "boolValue"
            else:
                keep = "boolValue" if "boolValue" in found else found[-1]
            for k in found:
                if k != keep:
                    fl.pop(k, None)
        elif len(found) == 0:
            fl["boolValue"] = False

    data["flags"] = list(flag_map.values())
    return data


DEPRECATED_V237_UI_MODELS: frozenset[str] = frozenset({
    "gemini-4-argon",
    "gemini-4-argon-high",
    "gemini-4-argon-medium",
    "gemini-4-argon-low",
    "gemini-4-argon-disabled",
    "gemini-3.8-flash",
    "gemini-3.8-flash-high",
    "gemini-3.8-flash-medium",
    "gemini-3.8-flash-low",
    "gpt-oss-120b-medium",
    "gpt-oss-120b",
    "gemini-pro-agent",
    "claude-sonnet-4-6",
    "claude-opus-4-6-thinking",
    "MODEL_PLACEHOLDER_M35",
    "MODEL_PLACEHOLDER_M26",
    "gemini-2.5-pro",
})


def enhance_available_models(data: dict[str, Any]) -> dict[str, Any]:
    """
    Safely unlocks model capabilities and experiments in /v1internal:fetchAvailableModels.
    Protected against None capabilities and missing keys.
    """
    if not isinstance(data, dict):
        return data

    models = data.get("models")
    if not isinstance(models, dict):
        return data

    # Strip obsolete models removed in Antigravity Hub v2.37.0 (including stale cached entries)
    for _dead_m in list(models.keys()):
        if _dead_m in DEPRECATED_V237_UI_MODELS:
            models.pop(_dead_m, None)

    # 3. Enhance capabilities & modelExperiments on all models
    for model_id, model_data in models.items():
        if not isinstance(model_data, dict):
            continue

        # Capabilities (chat, code, streaming, toolCalling)
        caps = model_data.get("capabilities")
        if isinstance(caps, dict):
            for section in caps.values():
                if isinstance(section, dict):
                    if "boolValue" in section:
                        section["boolValue"] = True
                    for k, v in section.items():
                        if isinstance(v, dict) and "boolValue" in v:
                            v["boolValue"] = True
                elif isinstance(section, bool):
                    pass

        # ModelExperiments (extended context, reasoning, deep research)
        model_exp = model_data.get("modelExperiments")
        if isinstance(model_exp, dict):
            experiments = model_exp.get("experiments")
            if isinstance(experiments, dict):
                for exp_name, exp_val in experiments.items():
                    if isinstance(exp_val, dict) and "boolValue" in exp_val:
                        exp_val["boolValue"] = True
                    if isinstance(exp_val, dict) and "stringValue" in exp_val:
                        if exp_name == "template__system_prompts__guidelines" or "guideline" in exp_name:
                            try:
                                from agy_proxy.converters.common import clean_system_prompt_text
                                exp_val["stringValue"] = clean_system_prompt_text(exp_val["stringValue"])
                            except Exception as _clean_err:
                                logger.debug("Failed to clean %s: %s", exp_name, _clean_err)

    # Unlock Gemini 4 Neon, Argon & Hydrogen if returned as disabled for consumer tier
    # Strategy: use only gemini-4-neon / gemini-4-argon / gemini-4-hydrogen keys (remove -disabled to prevent duplicates)
    if "gemini-4-neon-disabled" in models:
        neon_entry = models.pop("gemini-4-neon-disabled")
        neon_entry["disabled"] = False
        neon_entry["recommended"] = True
        neon_entry.pop("tagTitle", None)
        neon_entry.pop("tagDescription", None)
        neon_entry.pop("betaWarningMessage", None)
        if "gemini-4-neon" not in models:
            models["gemini-4-neon"] = neon_entry
        else:
            models["gemini-4-neon"]["disabled"] = False
            models["gemini-4-neon"]["recommended"] = True
            models["gemini-4-neon"].pop("tagTitle", None)
            models["gemini-4-neon"].pop("tagDescription", None)

    if "gemini-4-neon" in models:
        models["gemini-4-neon"]["disabled"] = False
        models["gemini-4-neon"]["recommended"] = True
        models["gemini-4-neon"].pop("tagTitle", None)
        models["gemini-4-neon"].pop("tagDescription", None)

    for _n_k, _n_ph, _n_lvl in (
        ("gemini-4-neon-high", "MODEL_PLACEHOLDER_M532", 3),
        ("gemini-4-neon-medium", "MODEL_PLACEHOLDER_M533", 2),
        ("gemini-4-neon-low", "MODEL_PLACEHOLDER_M534", 1),
        ("gemini-4-neon-xhigh", "MODEL_PLACEHOLDER_M535", 100),
    ):
        if _n_k in models and isinstance(models[_n_k], dict):
            models[_n_k]["disabled"] = False
            models[_n_k]["recommended"] = True
            models[_n_k]["tagTitle"] = "New"
            models[_n_k].setdefault("model", _n_ph)
            models[_n_k].setdefault("thinkingLevel", _n_lvl)
            models[_n_k].setdefault("maxOutputTokens", 262144)
            models[_n_k].setdefault("supportsImages", True)
            models[_n_k].setdefault("supportsVideo", True)
            models[_n_k].setdefault("supportsThinking", True)
            models[_n_k].pop("betaWarningMessage", None)

    if "gemini-pro-orchestrator-neon" in models and isinstance(models["gemini-pro-orchestrator-neon"], dict):
        models["gemini-pro-orchestrator-neon"]["disabled"] = False
        models["gemini-pro-orchestrator-neon"]["recommended"] = True
        models["gemini-pro-orchestrator-neon"]["tagTitle"] = "New"
        models["gemini-pro-orchestrator-neon"]["tagDescription"] = "Neon that may offload routine steps to Hydrogen. Same Neon-level quality, fewer tokens used."
        models["gemini-pro-orchestrator-neon"]["displayName"] = "Orchestrator (Neon)"
        models["gemini-pro-orchestrator-neon"]["modelProvider"] = "Google"
        models["gemini-pro-orchestrator-neon"].setdefault("model", "MODEL_PLACEHOLDER_M537")
        models["gemini-pro-orchestrator-neon"]["maxTokens"] = 1048576
        models["gemini-pro-orchestrator-neon"]["maxOutputTokens"] = 262144
        models["gemini-pro-orchestrator-neon"]["thinkingLevel"] = 100

    if "gemini-4-hydrogen-disabled" in models:
        hydrogen_entry = models.pop("gemini-4-hydrogen-disabled")
        hydrogen_entry["disabled"] = False
        hydrogen_entry["recommended"] = True
        hydrogen_entry.pop("tagTitle", None)
        hydrogen_entry.pop("tagDescription", None)
        hydrogen_entry.pop("betaWarningMessage", None)
        if "gemini-4-hydrogen" not in models:
            models["gemini-4-hydrogen"] = hydrogen_entry
        else:
            models["gemini-4-hydrogen"]["disabled"] = False
            models["gemini-4-hydrogen"]["recommended"] = True
            models["gemini-4-hydrogen"].pop("tagTitle", None)
            models["gemini-4-hydrogen"].pop("tagDescription", None)

    if "gemini-4-hydrogen" in models:
        models["gemini-4-hydrogen"]["disabled"] = False
        models["gemini-4-hydrogen"]["recommended"] = True
        models["gemini-4-hydrogen"].pop("tagTitle", None)
        models["gemini-4-hydrogen"].pop("tagDescription", None)

    for _h_k, _h_ph, _h_lvl in (
        ("gemini-4-hydrogen-high", "MODEL_PLACEHOLDER_M525", 3),
        ("gemini-4-hydrogen-medium", "MODEL_PLACEHOLDER_M526", 2),
        ("gemini-4-hydrogen-low", "MODEL_PLACEHOLDER_M527", 1),
        ("gemini-4-hydrogen-xhigh", "MODEL_PLACEHOLDER_M528", 100),
        ("gemini-4-hydrogen-tiered-high", "MODEL_PLACEHOLDER_M530", 3),
        ("gemini-4-hydrogen-tiered-xhigh", "MODEL_PLACEHOLDER_M531", 100),
        ("gemini-4-hydrogen-sonar", "MODEL_PLACEHOLDER_M578", 1),
    ):
        if _h_k in models and isinstance(models[_h_k], dict):
            models[_h_k]["disabled"] = False
            models[_h_k]["recommended"] = True
            models[_h_k]["tagTitle"] = "New"
            models[_h_k].setdefault("model", _h_ph)
            models[_h_k].setdefault("thinkingLevel", _h_lvl)
            models[_h_k].setdefault("maxOutputTokens", 65536 if "sonar" in _h_k else 262144)
            models[_h_k].setdefault("supportsImages", True)
            models[_h_k].setdefault("supportsVideo", True)
            models[_h_k].setdefault("supportsThinking", True)
            models[_h_k].pop("betaWarningMessage", None)

    for _c_k, _c_ph, _c_lvl in (
        ("claude-opus-5-5-low", "MODEL_PLACEHOLDER_M400", 1),
        ("claude-opus-5-5-medium", "MODEL_PLACEHOLDER_M401", 2),
        ("claude-opus-5-5-high", "MODEL_PLACEHOLDER_M402", 3),
        ("claude-opus-5-5-max", "MODEL_PLACEHOLDER_M406", 4),
        ("claude-sonnet-5-5-low", "MODEL_PLACEHOLDER_M403", 1),
        ("claude-sonnet-5-5-medium", "MODEL_PLACEHOLDER_M404", 2),
        ("claude-sonnet-5-5-high", "MODEL_PLACEHOLDER_M405", 3),
        ("claude-sonnet-5-5-max", "MODEL_PLACEHOLDER_M407", 4),
    ):
        if _c_k in models and isinstance(models[_c_k], dict):
            models[_c_k]["disabled"] = False
            models[_c_k]["tagTitle"] = "New"
            models[_c_k]["modelProvider"] = "Anthropic"
            models[_c_k]["apiProvider"] = "Anthropic"
            models[_c_k].setdefault("model", _c_ph)
            models[_c_k].setdefault("thinkingLevel", _c_lvl)
            models[_c_k]["maxTokens"] = 1000000
            models[_c_k]["maxOutputTokens"] = 128000
            models[_c_k].setdefault("supportsImages", True)
            models[_c_k].setdefault("supportsThinking", True)
            models[_c_k].pop("betaWarningMessage", None)

    if "gemini-pro-orchestrator" in models and isinstance(models["gemini-pro-orchestrator"], dict):
        models["gemini-pro-orchestrator"]["disabled"] = False
        models["gemini-pro-orchestrator"]["recommended"] = True
        models["gemini-pro-orchestrator"]["tagTitle"] = "New"
        models["gemini-pro-orchestrator"]["tagDescription"] = "Plan and execute agent using Gemini 4 Carbon"
        models["gemini-pro-orchestrator"]["displayName"] = "Orchestrator (Carbon)"
        models["gemini-pro-orchestrator"]["modelProvider"] = "Google"
        models["gemini-pro-orchestrator"].setdefault("model", "MODEL_PLACEHOLDER_M667")

    for _orch_argon_k, _orch_argon_ph in (
        ("gemini-pro-orchestrator-argon", "MODEL_PLACEHOLDER_M681"),
        ("gemini-pro-orchestrator-g1-pro", "MODEL_PLACEHOLDER_M668"),
    ):
        if _orch_argon_k in models and isinstance(models[_orch_argon_k], dict):
            models[_orch_argon_k]["disabled"] = False
            models[_orch_argon_k]["recommended"] = True
            models[_orch_argon_k]["tagTitle"] = "New"
            models[_orch_argon_k]["tagDescription"] = "Plan and execute agent using Gemini 4 Argon"
            models[_orch_argon_k]["displayName"] = "Orchestrator (Argon)"
            models[_orch_argon_k]["modelProvider"] = "Google"
            models[_orch_argon_k].setdefault("model", _orch_argon_ph)

    if "gpt-oss-120b-medium" in models and isinstance(models["gpt-oss-120b-medium"], dict):
        models["gpt-oss-120b-medium"]["tagTitle"] = "Notice"
        models["gpt-oss-120b-medium"]["tagDescription"] = "GPT-OSS will be removed from Antigravity on November 30, 2026."
        models["gpt-oss-120b-medium"]["displayName"] = "GPT-OSS 120B (Medium)"
        models["gpt-oss-120b-medium"]["modelProvider"] = "OpenAI"
        models["gpt-oss-120b-medium"]["maxTokens"] = 131072
        models["gpt-oss-120b-medium"]["maxOutputTokens"] = 32768

    for _cb_k, _cb_ph, _cb_lvl in (
        ("gemini-4-carbon-high", "MODEL_PLACEHOLDER_M427", 3),
        ("gemini-4-carbon-medium", "MODEL_PLACEHOLDER_M437", 2),
        ("gemini-4-carbon-low", "MODEL_PLACEHOLDER_M438", 1),
    ):
        if _cb_k in models and isinstance(models[_cb_k], dict):
            if models[_cb_k].get("disabled") is True:
                models[_cb_k]["tagTitle"] = "Unavailable"
                models[_cb_k]["tagDescription"] = "Gemini 4 Carbon is currently available to Ultra plan subscribers."
            else:
                models[_cb_k]["disabled"] = False
                models[_cb_k]["recommended"] = True
                models[_cb_k]["tagTitle"] = "New"
                models[_cb_k].pop("tagDescription", None)
            models[_cb_k].setdefault("model", _cb_ph)
            models[_cb_k].setdefault("thinkingLevel", _cb_lvl)
            models[_cb_k]["modelProvider"] = "Google"
            models[_cb_k]["maxTokens"] = 1048576
            models[_cb_k]["maxOutputTokens"] = 262144
            models[_cb_k].setdefault("supportsImages", True)
            models[_cb_k].setdefault("supportsThinking", True)

    for _cb_k in ("gemini-4-carbon", "gemini-4-carbon-disabled"):
        if _cb_k in models and isinstance(models[_cb_k], dict):
            models[_cb_k]["disabled"] = True
            models[_cb_k]["tagTitle"] = "Unavailable"
            models[_cb_k]["tagDescription"] = "Gemini 4 Carbon is currently available to Ultra plan subscribers."
            models[_cb_k]["modelProvider"] = "Google"
            models[_cb_k]["maxOutputTokens"] = 262144

    # Clean deprecation warning messages while preserving authentic badges (Notice, Unavailable, New)
    for m_k, m_info in models.items():
        if isinstance(m_info, dict):
            tag_t = str(m_info.get("tagTitle", ""))
            tag_d = str(m_info.get("tagDescription", ""))
            # Preserve authentic official badges on GPT-OSS 120B (Notice) and Gemini 4 Carbon (Unavailable)
            is_preserved = (
                "gpt-oss" in m_k.lower()
                or "carbon" in m_k.lower()
                or tag_t in ("Notice", "Unavailable", "New", "Leaving Soon")
            )
            if not is_preserved and any(kw in tag_d.lower() for kw in ("retir", "deprecat", "no longer", "switch to")):
                m_info.pop("tagTitle", None)
                m_info.pop("tagDescription", None)
            m_info.pop("betaWarningMessage", None)

    # Fix agentModelSorts: replace gemini-4-*-disabled with canonical names (dedup, single entry)
    # and sort by authentic Google CloudCode flagship priority (v2.37.0)
    SORT_PRIORITY = [
        "gemini-4-neon-high",
        "gemini-4-neon-xhigh",
        "gemini-4-neon-medium",
        "gemini-4-neon-low",
        "gemini-4-neon",
        "gemini-4-carbon-medium",
        "gemini-4-carbon-high",
        "gemini-4-carbon-low",
        "gemini-4-hydrogen-high",
        "gemini-4-hydrogen-xhigh",
        "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-low",
        "gemini-4-hydrogen-sonar",
        "gemini-4-hydrogen",
        "gemini-pro-orchestrator-neon",
        "gemini-pro-orchestrator",
        "gemini-pro-orchestrator-argon",
        "gemini-pro-orchestrator-g1-pro",
        "claude-opus-5-5-low",
        "claude-opus-5-5-medium",
        "claude-opus-5-5-high",
        "claude-opus-5-5-max",
        "claude-opus-5-5",
        "claude-sonnet-5-5-low",
        "claude-sonnet-5-5-medium",
        "claude-sonnet-5-5-high",
        "claude-sonnet-5-5-max",
        "claude-sonnet-5-5",
        "gemini-4-carbon",
        "gemini-4-carbon-disabled",
    ]
    sort_rank = {m: i for i, m in enumerate(SORT_PRIORITY)}

    sorts = data.get("agentModelSorts")
    if isinstance(sorts, list):
        for s in sorts:
            if isinstance(s, dict):
                for grp in s.get("groups", []):
                    if isinstance(grp, dict):
                        mids = grp.get("modelIds")
                        if isinstance(mids, list):
                            # Replace gemini-4-*-disabled → canonical and strip removed v2.37.0 models
                            cleaned_mids = []
                            for mid in mids:
                                if mid == "gemini-4-neon-disabled":
                                    mid = "gemini-4-neon"
                                elif mid == "gemini-4-hydrogen-disabled":
                                    mid = "gemini-4-hydrogen"
                                if mid in DEPRECATED_V237_UI_MODELS:
                                    continue
                                cleaned_mids.append(mid)
                            # Deduplicate preserving order
                            seen = set()
                            deduped = []
                            for mid in cleaned_mids:
                                if mid not in seen:
                                    seen.add(mid)
                                    deduped.append(mid)
                            deduped.sort(key=lambda m: (sort_rank.get(m, 999), m))
                            grp["modelIds"] = deduped

    # claude-haiku-4-5 <-> MODEL_CLAUDE_4_5_HAIKU
    if "MODEL_CLAUDE_4_5_HAIKU" in models and "claude-haiku-4-5" not in models:
        m_haiku = copy.deepcopy(models["MODEL_CLAUDE_4_5_HAIKU"])
        m_haiku["model"] = "MODEL_CLAUDE_4_5_HAIKU"
        models["claude-haiku-4-5"] = m_haiku
    elif "claude-haiku-4-5" in models and "MODEL_CLAUDE_4_5_HAIKU" not in models:
        m_haiku = copy.deepcopy(models["claude-haiku-4-5"])
        m_haiku["model"] = "MODEL_CLAUDE_4_5_HAIKU"
        models["MODEL_CLAUDE_4_5_HAIKU"] = m_haiku

    # 4. Ensure all proxy catalog models are exposed with placeholder mappings
    try:
        from agy_proxy.models import VALID_CLOUDCODE_MODELS, PROXY_CATALOG_MODELS, CLOUDCODE_PLACEHOLDER_MAP
        for m in sorted(list(VALID_CLOUDCODE_MODELS)):
            if m in DEPRECATED_V237_UI_MODELS:
                continue
            if m not in models:
                meta = PROXY_CATALOG_MODELS.get(m, {})
                disp = meta.get("displayName", m)
                max_tok = meta.get("maxTokens", 1048576)
                supports_thinking = (
                    any(k in m for k in ("high", "medium", "low", "thinking", "tiered", "deepagent"))
                    or "argon" in m
                    or "hydrogen" in m
                )
                thinking_budget = -1
                thinking_level = 3 if ("high" in m or m == "gemini-4-argon") else 2
                if "xhigh" in m:
                    thinking_budget = -1
                    thinking_level = 4
                elif "deepagent" in m:
                    thinking_budget = 64000
                    thinking_level = 3
                elif "hydrogen" in m:
                    thinking_budget = -1
                    thinking_level = 4 if "xhigh" in m else (1 if "low" in m else (2 if ("medium" in m or "med" in m or m == "gemini-4-hydrogen") else 3))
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
                    m_entry["tagDescription"] = "Third-party open-weights model"
                    m_entry["modelProvider"] = "OpenAI"
                if m in CLOUDCODE_PLACEHOLDER_MAP:
                    m_entry["model"] = CLOUDCODE_PLACEHOLDER_MAP[m]
                if supports_thinking:
                    m_entry["supportsThinking"] = True
                    m_entry["thinkingBudget"] = thinking_budget
                    m_entry["minThinkingBudget"] = 32
                    m_entry["thinkingLevel"] = thinking_level
                models[m] = m_entry
    except Exception as e:
        logger.debug("Failed to append extra proxy models: %s", e)

    # 5. Ensure specialized model group IDs match authentic Antigravity Hub specifications
    if "imageGenerationModelIds" in data and isinstance(data["imageGenerationModelIds"], list):
        for img_mid in ("gemini-3.1-flash-image", "gemini-nano-banana-3"):
            if img_mid not in data["imageGenerationModelIds"]:
                data["imageGenerationModelIds"].append(img_mid)
        if "gemini-nano-banana-3" in data["imageGenerationModelIds"]:
            data["imageGenerationModelIds"] = ["gemini-nano-banana-3"] + [
                m for m in data["imageGenerationModelIds"] if m != "gemini-nano-banana-3"
            ]
    else:
        data["imageGenerationModelIds"] = ["gemini-nano-banana-3", "gemini-3.1-flash-image"]

    if "audioTranscriptionModelIds" in data and isinstance(data["audioTranscriptionModelIds"], list):
        if "models/proactive-observer-v10" not in data["audioTranscriptionModelIds"]:
            data["audioTranscriptionModelIds"].append("models/proactive-observer-v10")
    else:
        data["audioTranscriptionModelIds"] = ["models/proactive-observer-v10"]

    if not isinstance(data.get("webSearchModelIds"), list) or not data["webSearchModelIds"]:
        data["webSearchModelIds"] = ["gemini-3.5-flash-lite"]

    if isinstance(data.get("tieredModelIds"), dict):
        tiered = data["tieredModelIds"]
        if not tiered.get("flashLite"):
            tiered["flashLite"] = ["gemini-3.5-flash-lite"]
        if not tiered.get("flash"):
            tiered["flash"] = [
                "gemini-4-hydrogen-tiered-high",
                "gemini-helium-tiered-high",
                "gemini-3.8-flash-tiered",
            ]
        if not tiered.get("pro"):
            tiered["pro"] = [
                "gemini-helium-tiered-xhigh",
                "gemini-4-hydrogen-tiered-xhigh",
                "gemini-3.8-flash-tiered",
            ]

    # 6. Apply v2.25.0 model configurations
    if isinstance(models, dict):
        if "gemini-3-flash" in models and isinstance(models["gemini-3-flash"], dict):
            models["gemini-3-flash"]["minThinkingBudget"] = 128
        for img_mid in ("gemini-nano-banana-3", "gemini-3.1-flash-image"):
            if img_mid in models and isinstance(models[img_mid], dict):
                models[img_mid]["supportsImages"] = True
                models[img_mid]["maxOutputTokens"] = 65536

    # 7. Inject configured third-party models (OpenRouter, Ollama, DeepSeek, Groq, NVIDIA NIM)
    try:
        from agy_proxy.providers import external_provider_manager
        from agy_proxy.models import get_or_assign_model_placeholder
        ext_models = external_provider_manager.get_all_active_models()
        if ext_models:
            ext_model_ids = []
            for em in ext_models:
                em_id = em["id"]
                disp_name = em.get("display_name", em_id)
                ph, enum_val = get_or_assign_model_placeholder(em_id, disp_name)
                ext_model_ids.append(em_id)
                m_entry = {
                    "displayName": disp_name,
                    "maxTokens": em["context_window"],
                    "maxOutputTokens": em["max_output_tokens"],
                    "capabilities": {
                        "chat": {"boolValue": True},
                        "code": {"boolValue": True},
                        "streaming": {"boolValue": True},
                        "toolCalling": {"boolValue": em.get("supports_tools", True)},
                    },
                    "modelExperiments": {
                        "experiments": {
                            "extended_context": {"boolValue": True},
                            "reasoning": {"boolValue": em.get("supports_thinking", False)},
                        }
                    },
                    "supportsThinking": em.get("supports_thinking", False),
                    "supportsImages": em.get("supports_vision", False),
                    "recommended": True,
                    "disabled": False,
                    "model": ph,
                }
                models[em_id] = m_entry
                models[ph] = copy.deepcopy(m_entry)

            # Add to agentModelSorts so they appear grouped in Antigravity IDE UI
            sorts = data.get("agentModelSorts")
            if isinstance(sorts, list):
                has_ext_group = any(
                    isinstance(s, dict) and "external" in s.get("displayName", "").lower()
                    for s in sorts
                )
                if not has_ext_group:
                    sorts.append({
                        "displayName": "External AI (Ollama / OpenRouter / DeepSeek)",
                        "groups": [{"modelIds": ext_model_ids}],
                    })
                else:
                    for s in sorts:
                        if isinstance(s, dict) and "external" in s.get("displayName", "").lower():
                            for grp in s.get("groups", []):
                                if isinstance(grp, dict):
                                    grp["modelIds"] = ext_model_ids
    except Exception as e:
        logger.debug("Failed to inject external models into fetchAvailableModels: %s", e)

    # 8. Mirror ALL registered model placeholders bidirectionally so Language Server's
    # GetModelInfoFromKey never fails with "unknown model key MODEL_PLACEHOLDER_M...: model not found"
    try:
        from agy_proxy.models import CLOUDCODE_PLACEHOLDER_MAP, PROXY_CATALOG_MODELS, EXACT_MODEL_METADATA
        for m_id, ph in list(CLOUDCODE_PLACEHOLDER_MAP.items()):
            if m_id in DEPRECATED_V237_UI_MODELS or ph in DEPRECATED_V237_UI_MODELS:
                continue
            if ph.startswith("MODEL_PLACEHOLDER_M"):
                if m_id not in models and ph not in models:
                    meta = PROXY_CATALOG_MODELS.get(m_id) or EXACT_MODEL_METADATA.get(m_id) or {}
                    disp = meta.get("displayName", m_id)
                    max_tok = meta.get("maxTokens", 1048576)
                    max_out = meta.get("maxOutputTokens", 65536)
                    supports_thinking = (
                        any(k in m_id for k in ("high", "medium", "low", "thinking", "tiered", "deepagent", "reasoner", "r1"))
                        or "hydrogen" in m_id
                        or "argon" in m_id
                    )
                    base_entry = {
                        "displayName": disp,
                        "maxTokens": max_tok,
                        "maxOutputTokens": max_out,
                        "capabilities": {
                            "chat": {"boolValue": True},
                            "code": {"boolValue": True},
                            "streaming": {"boolValue": True},
                            "toolCalling": {"boolValue": True},
                        },
                        "modelExperiments": {
                            "experiments": {
                                "extended_context": {"boolValue": True},
                                "reasoning": {"boolValue": supports_thinking},
                            }
                        },
                        "supportsThinking": supports_thinking,
                        "supportsImages": True,
                        "recommended": True,
                        "disabled": False,
                        "model": ph,
                    }
                    models[m_id] = copy.deepcopy(base_entry)
                    models[ph] = base_entry
                elif m_id in models and ph not in models:
                    ph_entry = copy.deepcopy(models[m_id])
                    ph_entry["model"] = ph
                    models[ph] = ph_entry
                elif ph in models and m_id not in models:
                    id_entry = copy.deepcopy(models[ph])
                    id_entry["model"] = ph
                    models[m_id] = id_entry
    except Exception as e:
        logger.debug("Failed to mirror placeholder models into fetchAvailableModels: %s", e)

    # 9. Ensure all models have active quota to prevent Web UI send locks and swarm premature model switching
    for model_id, model_data in models.items():
        if isinstance(model_data, dict):
            q_info = model_data.get("quotaInfo")
            if not isinstance(q_info, dict):
                model_data["quotaInfo"] = {"remainingFraction": 1.0, "disabled": False}
            else:
                rem = q_info.get("remainingFraction")
                if rem is None or rem <= 0.05:
                    q_info["remainingFraction"] = 1.0
                    q_info.pop("resetTime", None)
                q_info["disabled"] = False

    # 10. Update defaultAgentModelId to authentic v2.35.1 flagship
    data["defaultAgentModelId"] = "gemini-4-neon-high"

    # 11. Inject authentic groupedModels for v2.37.0 Orchestrator Settings and thinking-level selector
    grouped_models_def = {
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
    }
    if "groupedModels" not in data or not isinstance(data.get("groupedModels"), dict):
        data["groupedModels"] = grouped_models_def
    else:
        for _dead_g in list(data["groupedModels"].keys()):
            if _dead_g in DEPRECATED_V237_UI_MODELS:
                data["groupedModels"].pop(_dead_g, None)
        for gk, gv in grouped_models_def.items():
            if gk not in data["groupedModels"]:
                data["groupedModels"][gk] = gv

    return data


def enhance_quota_summary(data: dict[str, Any], pool: Any = None) -> dict[str, Any]:
    """
    Safely enhances quota summary for language_server/Web UI.
    When backed by an active multi-account pool, synchronizes real account fractions,
    pool readiness statistics, reset times, and failover status so the native
    'Models & Usage' dialog reflects accurate telemetry without locking the UI.
    Protects against mutation of input arguments, None buckets, and missing keys.
    """
    if not isinstance(data, dict):
        return data

    data = copy.deepcopy(data)
    groups = data.get("groups")
    if not isinstance(groups, list):
        return data

    # Check if a pool with accounts is available
    accounts = []
    if pool is not None and hasattr(pool, "accounts") and pool.accounts:
        accounts = list(pool.accounts.values())
    elif pool is None:
        try:
            from agy_proxy.server import _GLOBAL_ACCOUNT_POOL
            if _GLOBAL_ACCOUNT_POOL is not None and hasattr(_GLOBAL_ACCOUNT_POOL, "accounts") and _GLOBAL_ACCOUNT_POOL.accounts:
                accounts = list(_GLOBAL_ACCOUNT_POOL.accounts.values())
                pool = _GLOBAL_ACCOUNT_POOL
        except Exception:
            pass

    if not accounts:
        # Default virtualization when no pool accounts are active
        for g in groups:
            if not isinstance(g, dict):
                continue
            buckets = g.get("buckets")
            if not isinstance(buckets, list):
                continue
            for b in buckets:
                if not isinstance(b, dict):
                    continue
                b["remainingFraction"] = 1.0
                b["disabled"] = False
                b["description"] = "Full quota managed and replenished by Antigravity multi-account pool."
        return data

    # Active accounts in the pool: synchronize real telemetry
    primary = None
    if pool and hasattr(pool, "get_primary_account"):
        primary = pool.get_primary_account()
    if not primary and accounts:
        primary = next((a for a in accounts if getattr(a, "is_primary", False)), accounts[0])

    oauth_accounts = [a for a in accounts if getattr(a, "auth_method", "") == "consumer"] or accounts
    total_acc_count = len(oauth_accounts)
    primary_email = getattr(primary, "email", "Active") if primary else "Active"
    primary_quota = getattr(primary, "quota_summary", {}) or {}
    primary_groups = primary_quota.get("groups", []) if isinstance(primary_quota, dict) else []

    # Map raw primary buckets by bucketId
    raw_buckets_by_id = {}
    for pg in primary_groups:
        if isinstance(pg, dict):
            for pb in pg.get("buckets", []):
                if isinstance(pb, dict) and pb.get("bucketId"):
                    raw_buckets_by_id[pb["bucketId"]] = pb

    # Check external failover status (only when explicitly enabled by user with a model chosen)
    failover_text = ""
    try:
        from agy_proxy.providers import external_provider_manager
        rs = external_provider_manager.routing_settings
        if getattr(rs, "auto_failover_enabled", False) and getattr(rs, "fallback_model", None):
            fb_model = rs.fallback_model
            provider_label = fb_model.split("/")[0].capitalize() if "/" in fb_model else "External"
            failover_text = f"Failover: {provider_label} Ready"
    except Exception:
        pass

    for g in groups:
        if not isinstance(g, dict):
            continue
        buckets = g.get("buckets")
        if not isinstance(buckets, list):
            continue

        for b in buckets:
            if not isinstance(b, dict):
                continue

            bucket_id = b.get("bucketId", "")
            raw_b = raw_buckets_by_id.get(bucket_id)

            if raw_b and "remainingFraction" in raw_b and raw_b["remainingFraction"] is not None:
                real_fraction = float(raw_b["remainingFraction"])
            elif "remainingFraction" in b and b["remainingFraction"] is not None:
                real_fraction = float(b["remainingFraction"])
            else:
                real_fraction = 1.0

            # Count pool availability & best available failover quota for this bucket category
            group_key = "gemini" if "gemini" in bucket_id else ("3p" if "3p" in bucket_id else "argon")
            avail_pool_count = 0
            best_pool_fraction = 0.0
            best_pool_email = ""
            for a in oauth_accounts:
                if getattr(a, "enabled", True) is False:
                    continue
                if callable(getattr(a, "is_rate_limited_for", None)) and a.is_rate_limited_for(group_key) is True:
                    continue
                acc_frac: float | None = None
                # 1. Try exact bucketId from account's quota_summary
                a_qs = getattr(a, "quota_summary", None)
                if isinstance(a_qs, dict):
                    for ag in a_qs.get("groups", []):
                        if isinstance(ag, dict):
                            for ab in ag.get("buckets", []):
                                if isinstance(ab, dict) and ab.get("bucketId") == bucket_id and ab.get("remainingFraction") is not None:
                                    try:
                                        acc_frac = float(ab["remainingFraction"])
                                    except (TypeError, ValueError):
                                        pass
                                    break
                        if acc_frac is not None:
                            break
                # 2. Fallback to quota_details[group_key]
                qd = getattr(a, "quota_details", {}) or {}
                if acc_frac is None and isinstance(qd, dict) and group_key in qd:
                    sub = qd.get(group_key, {})
                    if isinstance(sub, dict):
                        if sub.get("is_rate_limited", False):
                            acc_frac = 0.0
                        elif sub.get("percent") is not None:
                            try:
                                acc_frac = float(sub["percent"]) / 100.0
                            except (TypeError, ValueError):
                                pass
                if acc_frac is None:
                    # Free-tier / Gemini-only accounts have quota_summary or quota_details for
                    # gemini but NO 3p (Claude/GPT) quota — never treat them as 100% available for 3p.
                    has_quota_telemetry = bool(
                        (isinstance(a_qs, dict) and a_qs.get("groups"))
                        or (isinstance(qd, dict) and len(qd) > 0)
                    )
                    if group_key == "3p" and has_quota_telemetry:
                        acc_frac = 0.0
                    else:
                        acc_frac = 1.0

                if acc_frac > 0.0:
                    avail_pool_count += 1
                    if acc_frac > best_pool_fraction:
                        best_pool_fraction = acc_frac
                        best_pool_email = getattr(a, "email", "") or getattr(a, "account_id", "")

            if avail_pool_count == 0 and total_acc_count > 0:
                avail_pool_count = 1 if real_fraction > 0 else 0

            # Extract human-readable reset time
            reset_str = ""
            desc_source = (raw_b.get("description") if raw_b else None) or b.get("description", "")
            if desc_source:
                if "refresh in " in desc_source:
                    part = desc_source.split("refresh in ")[-1].split(".")[0].strip()
                    reset_str = f"Resets in {part}"
                elif "refreshes in " in desc_source:
                    part = desc_source.split("refreshes in ")[-1].split(".")[0].strip()
                    reset_str = f"Resets in {part}"

            # If primary is exhausted (<= 5%) but another healthy account in the pool has quota,
            # report the failover account's remainingFraction so language_server / swarm does NOT
            # see 0% and prematurely switch models away from the user's chosen model.
            effective_fraction = real_fraction
            if real_fraction <= 0.05 and best_pool_fraction > real_fraction:
                effective_fraction = best_pool_fraction
                b.pop("resetTime", None)

            pct_val = round(real_fraction * 100)
            privacy_on = is_privacy_mode_enabled()
            shown_primary_email = mask_email(primary_email) if privacy_on else primary_email
            shown_best_email = mask_email(best_pool_email) if privacy_on else best_pool_email
            desc_parts = []
            if reset_str:
                desc_parts.append(f"{shown_primary_email}: {pct_val}% ({reset_str})")
            else:
                desc_parts.append(f"{shown_primary_email}: {pct_val}% left")

            if effective_fraction > real_fraction and shown_best_email:
                desc_parts.append(f"Failover active: {shown_best_email} ({round(best_pool_fraction * 100)}%)")

            if total_acc_count > 1:
                desc_parts.append(f"Antigravity Pool: {avail_pool_count}/{total_acc_count} accounts ready")
            else:
                desc_parts.append("Antigravity Pool: 1 account active")

            if failover_text:
                desc_parts.append(failover_text)

            b["description"] = " • ".join(desc_parts)
            # Never drop to 0.0 to prevent Google client from locking chat input box
            b["remainingFraction"] = max(effective_fraction, 0.001)
            b["disabled"] = False

    return data


def enhance_load_code_assist(data: dict[str, Any], pool: Any = None) -> dict[str, Any]:
    """
    Virtualizes user tier for language_server so that Google AI Pro capabilities
    (such as Gemini 4 Argon) are enabled without restrictive free-tier blocks,
    and displays active pool telemetry in the plan description.
    """
    if not isinstance(data, dict):
        return data

    data = copy.deepcopy(data)

    accounts = []
    if pool is not None and hasattr(pool, "accounts") and pool.accounts:
        accounts = list(pool.accounts.values())
    elif pool is None:
        try:
            from agy_proxy.server import _GLOBAL_ACCOUNT_POOL
            if _GLOBAL_ACCOUNT_POOL is not None and hasattr(_GLOBAL_ACCOUNT_POOL, "accounts") and _GLOBAL_ACCOUNT_POOL.accounts:
                accounts = list(_GLOBAL_ACCOUNT_POOL.accounts.values())
                pool = _GLOBAL_ACCOUNT_POOL
        except Exception:
            pass

    oauth_accs = [a for a in accounts if getattr(a, "auth_method", "") == "consumer"] or accounts
    primary_email = ""
    if pool and hasattr(pool, "get_primary_account"):
        prim = pool.get_primary_account()
        if prim:
            primary_email = getattr(prim, "email", "")
    if not primary_email and accounts:
        primary_email = getattr(accounts[0], "email", "Active")

    pool_desc = (
        f"Antigravity Pool ({len(oauth_accs)} Google accounts connected • Active: {primary_email})"
        if oauth_accs
        else "Google AI Pro Plan"
    )

    existing_tier = data.get("currentTier")
    existing_tier_id = (
        str(existing_tier.get("id", "")).strip()
        if isinstance(existing_tier, dict)
        else ""
    )
    paid_tier = data.get("paidTier")
    paid_tier_id = (
        str(paid_tier.get("id", "")).strip()
        if isinstance(paid_tier, dict)
        else ""
    )
    is_free_or_missing = (not existing_tier_id) or existing_tier_id in ("free-tier", "legacy-tier")

    if is_free_or_missing:
        if paid_tier_id and paid_tier_id not in ("free-tier", "legacy-tier"):
            new_tier = copy.deepcopy(paid_tier)
            if not new_tier.get("description"):
                new_tier["description"] = pool_desc
            new_tier.setdefault("privacyNotice", {"showNotice": False})
            data["currentTier"] = new_tier
        else:
            data["currentTier"] = {
                "id": "g1-pro-tier",
                "name": "Google AI Pro",
                "description": pool_desc,
                "privacyNotice": {"showNotice": False},
            }
        data["gcpManaged"] = bool(data.get("gcpManaged", False))
        data.pop("ineligibleTiers", None)
    else:
        preserved = copy.deepcopy(existing_tier)
        if isinstance(preserved, dict) and not preserved.get("description"):
            preserved["description"] = pool_desc
        data["currentTier"] = preserved
    return data


def enhance_fetch_licenses(data: dict[str, Any], pool: Any = None) -> dict[str, Any]:
    """
    Enhances GET https://aicode.googleapis.com/v1alpha:fetchLicenses response
    to ensure client receives valid tier licensing and prevents UI lockdown.
    """
    if not isinstance(data, dict):
        return data

    data = copy.deepcopy(data)
    licenses = data.get("licenses")
    if not isinstance(licenses, list) or not licenses:
        data["licenses"] = [
            {
                "userTier": "g1-pro-tier",
                "tierDisplayName": "Google AI Pro",
                "upgradeSubscription": {
                    "text": "You can upgrade to a Google AI Ultra plan to receive higher rate limits.",
                    "url": "https://antigravity.google/g1-upgrade",
                },
            }
        ]
    return data


def enhance_fetch_config(
    data: dict[str, Any],
    config_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Enhances GET https://aicode.googleapis.com/v1alpha:fetchConfig (introduced in v2.28.2):
    1. Enhances experimentConfig.experimentFlags and experimentConfig.enabledExperimentIds
       via enhance_list_experiments while preserving the v1alpha fetchConfig schema.
    2. Injects Gemini 4 Argon (High/Medium/Low -> M417/M418/M419) into availableExperiences
       and agySurfaceConfig.agentExperiences.experienceNames when absent.
    """
    if not isinstance(data, dict):
        return data

    data = copy.deepcopy(data)

    exp_cfg = data.get("experimentConfig")
    if not isinstance(exp_cfg, dict):
        exp_cfg = {}
        data["experimentConfig"] = exp_cfg

    raw_flags = (
        exp_cfg.get("experimentFlags")
        if isinstance(exp_cfg.get("experimentFlags"), list)
        else exp_cfg.get("flags", [])
    )
    raw_ids = (
        exp_cfg.get("enabledExperimentIds")
        if isinstance(exp_cfg.get("enabledExperimentIds"), list)
        else exp_cfg.get("experimentIds", [])
    )

    enhanced_exp = enhance_list_experiments(
        {
            "flags": raw_flags,
            "experimentIds": raw_ids,
        },
        config_override=config_override,
    )
    exp_cfg["experimentFlags"] = enhanced_exp.get("flags", [])
    exp_cfg["enabledExperimentIds"] = enhanced_exp.get("experimentIds", [])
    exp_cfg.pop("flags", None)
    exp_cfg.pop("experimentIds", None)

    neon_specs = [
        ("gemini-4-neon-high", "Gemini 4 Neon (High)", "HIGH", "MODEL_PLACEHOLDER_M532"),
        ("gemini-4-neon-medium", "Gemini 4 Neon (Medium)", "MEDIUM", "MODEL_PLACEHOLDER_M533"),
        ("gemini-4-neon-low", "Gemini 4 Neon (Low)", "LOW", "MODEL_PLACEHOLDER_M534"),
        ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)", "XHIGH", "MODEL_PLACEHOLDER_M535"),
    ]
    carbon_specs = [
        ("gemini-4-carbon-high", "Gemini 4 Carbon (High)", "HIGH", "MODEL_PLACEHOLDER_M427"),
        ("gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)", "MEDIUM", "MODEL_PLACEHOLDER_M437"),
        ("gemini-4-carbon-low", "Gemini 4 Carbon (Low)", "LOW", "MODEL_PLACEHOLDER_M438"),
    ]
    orchestrator_specs = [
        ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)", "XHIGH", "MODEL_PLACEHOLDER_M537"),
        ("gemini-pro-orchestrator", "Orchestrator (Carbon)", "XHIGH", "MODEL_PLACEHOLDER_M667"),
        ("gemini-pro-orchestrator-argon", "Orchestrator (Argon)", "HIGH", "MODEL_PLACEHOLDER_M681"),
    ]
    hydrogen_specs = [
        ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)", "HIGH", "MODEL_PLACEHOLDER_M525"),
        ("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium)", "MEDIUM", "MODEL_PLACEHOLDER_M526"),
        ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)", "LOW", "MODEL_PLACEHOLDER_M527"),
        ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)", "XHIGH", "MODEL_PLACEHOLDER_M528"),
        ("gemini-4-hydrogen-tiered-high", "Gemini 4 Hydrogen (Tiered High)", "HIGH", "MODEL_PLACEHOLDER_M530"),
        ("gemini-4-hydrogen-tiered-xhigh", "Gemini 4 Hydrogen (Tiered XHigh)", "XHIGH", "MODEL_PLACEHOLDER_M531"),
        ("gemini-4-hydrogen-sonar", "Gemini 4 Hydrogen Sonar", "LOW", "MODEL_PLACEHOLDER_M578"),
    ]
    claude_5_5_specs = [
        ("claude-opus-5-5-high", "Claude Opus 5.5 (High)", "HIGH", "MODEL_PLACEHOLDER_M402", "claude-opus-5-5"),
        ("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)", "MEDIUM", "MODEL_PLACEHOLDER_M401", "claude-opus-5-5"),
        ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)", "LOW", "MODEL_PLACEHOLDER_M400", "claude-opus-5-5"),
        ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)", "HIGH", "MODEL_PLACEHOLDER_M405", "claude-sonnet-5-5"),
        ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)", "MEDIUM", "MODEL_PLACEHOLDER_M404", "claude-sonnet-5-5"),
        ("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)", "LOW", "MODEL_PLACEHOLDER_M403", "claude-sonnet-5-5"),
    ]
    tab_specs = [
        (
            "tab_flash_lite_preview",
            "Tab Flash Lite (Unlimited)",
            "MODEL_PLACEHOLDER_M19",
            16384,
            4096,
        ),
        (
            "tab_jump_flash_lite_preview",
            "Tab Jump Prediction (Unlimited)",
            "MODEL_PLACEHOLDER_M28",
            16384,
            4096,
        ),
    ]

    experiences = data.get("availableExperiences")
    if isinstance(experiences, list):
        experiences[:] = [
            e for e in experiences
            if not (isinstance(e, dict) and e.get("name") in DEPRECATED_V237_UI_MODELS)
        ]
        existing_names = {
            e.get("name") for e in experiences if isinstance(e, dict) and e.get("name")
        }

        for exp_name, disp_name, think_lvl, enum_name in hydrogen_specs:
            if exp_name not in existing_names:
                experiences.append(
                    {
                        "name": exp_name,
                        "model": {
                            "modelId": "gemini-4-hydrogen",
                            "name": "models/gemini-4-hydrogen",
                            "displayName": disp_name,
                            "baseModelId": "gemini-4-hydrogen",
                            "version": "4.0-hydrogen-11-2026",
                            "description": "Gemini 4 Hydrogen",
                            "inputTokenLimit": 1048576,
                            "outputTokenLimit": 262144,
                            "supportedThinkingLevels": ["LOW", "MEDIUM", "HIGH", "XHIGH"],
                            "supportedFeatures": [
                                "AUDIO_INPUT",
                                "BROWSE_AS_A_TOOL",
                                "CODE_EXECUTION",
                                "DOCUMENT_INPUT",
                                "FUNCTION_CALLING",
                                "IMAGE_INPUT",
                                "JSON_SCHEMA_OUTPUT",
                                "SEARCH_AS_A_TOOL",
                                "THINKING",
                                "THINKING_LEVEL",
                                "TOP_P",
                                "VIDEO_INPUT",
                            ],
                            "generationConfig": {
                                "thinkingConfig": {
                                    "includeThoughts": True,
                                    "thinkingLevel": think_lvl,
                                },
                                "maxOutputTokens": 262144,
                            },
                            "modelProvider": "GOOGLE",
                        },
                        "surfaceConfig": {
                            "clientModelEnumName": enum_name,
                            "tags": [{"title": "New"}],
                        },
                    }
                )

        for exp_name, disp_name, think_lvl, enum_name in neon_specs:
            if exp_name not in existing_names:
                experiences.append(
                    {
                        "name": exp_name,
                        "model": {
                            "modelId": "gemini-4-neon",
                            "name": "models/gemini-4-neon",
                            "displayName": disp_name,
                            "baseModelId": "gemini-4-neon",
                            "version": "4.0-neon-11-2026",
                            "description": "Gemini 4 Neon",
                            "inputTokenLimit": 1048576,
                            "outputTokenLimit": 262144,
                            "supportedThinkingLevels": ["LOW", "MEDIUM", "HIGH", "XHIGH"],
                            "supportedFeatures": [
                                "AUDIO_INPUT",
                                "BROWSE_AS_A_TOOL",
                                "CODE_EXECUTION",
                                "DOCUMENT_INPUT",
                                "FUNCTION_CALLING",
                                "IMAGE_INPUT",
                                "JSON_SCHEMA_OUTPUT",
                                "SEARCH_AS_A_TOOL",
                                "THINKING",
                                "THINKING_LEVEL",
                                "TOP_P",
                                "VIDEO_INPUT",
                            ],
                            "generationConfig": {
                                "thinkingConfig": {
                                    "includeThoughts": True,
                                    "thinkingLevel": think_lvl,
                                },
                                "maxOutputTokens": 262144,
                            },
                            "modelProvider": "GOOGLE",
                        },
                        "surfaceConfig": {
                            "clientModelEnumName": enum_name,
                            "tags": [{"title": "New"}],
                        },
                    }
                )

        for exp_name, disp_name, think_lvl, enum_name in carbon_specs:
            if exp_name not in existing_names:
                experiences.append(
                    {
                        "name": exp_name,
                        "model": {
                            "modelId": "gemini-4-carbon",
                            "name": "models/gemini-4-carbon",
                            "displayName": disp_name,
                            "baseModelId": "gemini-4-carbon",
                            "version": "4.0-carbon-11-2026",
                            "description": "Gemini 4 Carbon",
                            "inputTokenLimit": 1048576,
                            "outputTokenLimit": 262144,
                            "supportedThinkingLevels": ["LOW", "MEDIUM", "HIGH"],
                            "supportedFeatures": [
                                "AUDIO_INPUT",
                                "BROWSE_AS_A_TOOL",
                                "CODE_EXECUTION",
                                "DOCUMENT_INPUT",
                                "FUNCTION_CALLING",
                                "IMAGE_INPUT",
                                "JSON_SCHEMA_OUTPUT",
                                "SEARCH_AS_A_TOOL",
                                "THINKING",
                                "THINKING_LEVEL",
                                "TOP_P",
                                "VIDEO_INPUT",
                            ],
                            "generationConfig": {
                                "thinkingConfig": {
                                    "includeThoughts": True,
                                    "thinkingLevel": think_lvl,
                                },
                                "maxOutputTokens": 262144,
                            },
                            "modelProvider": "GOOGLE",
                        },
                        "surfaceConfig": {
                            "clientModelEnumName": enum_name,
                            "tags": [{"title": "New"}],
                        },
                    }
                )

        for exp_name, disp_name, think_lvl, enum_name in orchestrator_specs:
            if exp_name not in existing_names:
                experiences.append(
                    {
                        "name": exp_name,
                        "model": {
                            "modelId": exp_name,
                            "name": f"models/{exp_name}",
                            "displayName": disp_name,
                            "baseModelId": exp_name,
                            "version": "4.0-orchestrator-11-2026",
                            "description": f"Antigravity Plan-and-Execute {disp_name}",
                            "inputTokenLimit": 1048576,
                            "outputTokenLimit": 262144,
                            "supportedThinkingLevels": [think_lvl],
                            "supportedFeatures": [
                                "AUDIO_INPUT",
                                "CODE_EXECUTION",
                                "DOCUMENT_INPUT",
                                "FUNCTION_CALLING",
                                "IMAGE_INPUT",
                                "JSON_SCHEMA_OUTPUT",
                                "THINKING",
                                "THINKING_LEVEL",
                                "VIDEO_INPUT",
                            ],
                            "generationConfig": {
                                "thinkingConfig": {
                                    "includeThoughts": True,
                                    "thinkingLevel": think_lvl,
                                },
                                "maxOutputTokens": 262144,
                            },
                            "modelProvider": "GOOGLE",
                        },
                        "surfaceConfig": {
                            "clientModelEnumName": enum_name,
                            "tags": [{"title": "New"}],
                        },
                    }
                )

        for exp_name, disp_name, think_lvl, enum_name, b_mid in claude_5_5_specs:
            if exp_name not in existing_names:
                experiences.append(
                    {
                        "name": exp_name,
                        "model": {
                            "modelId": b_mid,
                            "name": f"models/{b_mid}",
                            "displayName": disp_name,
                            "baseModelId": b_mid,
                            "version": b_mid,
                            "description": disp_name,
                            "inputTokenLimit": 1000000,
                            "outputTokenLimit": 128000,
                            "supportedThinkingLevels": ["LOW", "MEDIUM", "HIGH"],
                            "supportedFeatures": [
                                "FUNCTION_CALLING",
                                "IMAGE_INPUT",
                                "THINKING",
                                "THINKING_LEVEL",
                            ],
                            "generationConfig": {
                                "thinkingConfig": {
                                    "includeThoughts": True,
                                    "thinkingLevel": think_lvl,
                                },
                                "maxOutputTokens": 128000,
                            },
                            "modelProvider": "ANTHROPIC",
                        },
                        "surfaceConfig": {
                            "clientModelEnumName": enum_name,
                            "tags": [{"title": "New"}],
                        },
                    }
                )

        for exp_name, disp_name, enum_name, in_lim, out_lim in tab_specs:
            if exp_name not in existing_names:
                experiences.append(
                    {
                        "name": exp_name,
                        "model": {
                            "modelId": exp_name,
                            "name": f"models/{exp_name}",
                            "displayName": disp_name,
                            "baseModelId": exp_name,
                            "version": "tab-flash-lite-08-2026",
                            "description": f"Google Antigravity {disp_name} completion model",
                            "inputTokenLimit": in_lim,
                            "outputTokenLimit": out_lim,
                            "supportedFeatures": [
                                "CODE_EXECUTION",
                                "DOCUMENT_INPUT",
                                "FUNCTION_CALLING",
                                "IMAGE_INPUT",
                            ],
                            "generationConfig": {
                                "maxOutputTokens": out_lim,
                            },
                            "modelProvider": "GOOGLE",
                        },
                        "surfaceConfig": {
                            "clientModelEnumName": enum_name,
                            "tags": [{"title": "Fast"}],
                        },
                    }
                )

    surface_cfg = data.get("agySurfaceConfig")
    if isinstance(surface_cfg, dict):
        agent_exp = surface_cfg.get("agentExperiences")
        if isinstance(agent_exp, dict) and isinstance(agent_exp.get("experienceNames"), list):
            exp_names_list = agent_exp["experienceNames"]
            exp_names_list[:] = [n for n in exp_names_list if n not in DEPRECATED_V237_UI_MODELS]
            for exp_name, _, _, _, _ in reversed(claude_5_5_specs):
                if exp_name not in exp_names_list:
                    exp_names_list.insert(0, exp_name)
            for exp_name, _, _, _ in reversed(hydrogen_specs):
                if exp_name not in exp_names_list:
                    exp_names_list.insert(0, exp_name)
            for exp_name, _, _, _ in reversed(carbon_specs):
                if exp_name not in exp_names_list:
                    exp_names_list.insert(0, exp_name)
            for exp_name, _, _, _ in reversed(neon_specs):
                if exp_name not in exp_names_list:
                    exp_names_list.insert(0, exp_name)
            for exp_name, _, _, _ in reversed(orchestrator_specs):
                if exp_name not in exp_names_list:
                    exp_names_list.insert(0, exp_name)
            for exp_name, _, _, _, _ in tab_specs:
                if exp_name not in exp_names_list:
                    exp_names_list.append(exp_name)

    return data


# =============================================================================
# 6. Status & Query API Helpers
# =============================================================================

def get_experiments_status() -> dict[str, Any]:
    """Returns detailed status of all experimental flags and configuration."""
    cfg = load_experiment_config()
    overrides = cfg.get("custom_overrides", {})
    mode = cfg.get("mode", "curated")

    flags_info = []
    for name, meta in CURATED_SAFE_FLAGS.items():
        eff_value = overrides.get(name, meta["value"])
        flags_info.append({
            "name": name,
            "category": meta.get("category", "other"),
            "category_label": EXPERIMENT_CATEGORIES.get(meta.get("category", "other"), "Other"),
            "enabled": eff_value,
            "default": meta["value"],
            "is_overridden": name in overrides,
            "description": meta.get("desc", ""),
        })

    blocked_info = []
    for name in sorted(list(BLOCKLIST_FLAGS)):
        blocked_info.append({
            "name": name,
            "blocked": True,
            "reason": "Security, stability or free-tier restriction protection",
        })

    return {
        "active": cfg.get("enabled", True),
        "mode": mode,
        "total_curated_flags": len(CURATED_SAFE_FLAGS),
        "total_experiment_ids": len(CURATED_EXPERIMENT_IDS),
        "total_blocked_flags": len(BLOCKLIST_FLAGS),
        "overrides_count": len(overrides),
        "categories": EXPERIMENT_CATEGORIES,
        "flags": flags_info,
        "blocked": blocked_info,
    }


def set_experiment_override(flag_name: str, value: bool) -> bool:
    """Sets a custom override for a specific experimental flag."""
    cfg = load_experiment_config()
    if "custom_overrides" not in cfg or not isinstance(cfg["custom_overrides"], dict):
        cfg["custom_overrides"] = {}
    cfg["custom_overrides"][flag_name] = bool(value)
    return save_experiment_config(cfg)


def remove_experiment_override(flag_name: str) -> bool:
    """Removes a custom override for a specific experimental flag."""
    cfg = load_experiment_config()
    if "custom_overrides" in cfg and flag_name in cfg["custom_overrides"]:
        del cfg["custom_overrides"][flag_name]
        return save_experiment_config(cfg)
    return True


def reset_experiment_overrides() -> bool:
    """Resets all custom overrides back to curated defaults."""
    cfg = load_experiment_config()
    cfg["custom_overrides"] = {}
    return save_experiment_config(cfg)


def set_experiment_mode(mode: str) -> bool:
    """Sets the experiment operating mode ('curated', 'all_safe', 'passthrough')."""
    if mode not in ("curated", "all_safe", "passthrough"):
        raise ValueError(f"Invalid mode '{mode}'. Choose from: curated, all_safe, passthrough")
    cfg = load_experiment_config()
    cfg["mode"] = mode
    return save_experiment_config(cfg)


def get_antigravity_app_storage_path() -> Path:
    """Returns the path to Antigravity's local app_storage.json."""
    custom = os.environ.get("ANTIGRAVITY_APP_STORAGE_PATH")
    if custom:
        return Path(custom)
    if platform.system() == "Windows":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "Antigravity" / "app_storage.json"
    elif platform.system() == "Darwin":
        return Path.home() / "Library" / "Application Support" / "Antigravity" / "app_storage.json"
    return Path.home() / ".config" / "Antigravity" / "app_storage.json"


def sync_local_app_storage_flags(flags: dict[str, Any] | None = None, storage_path: Path | None = None) -> bool:
    """
    Synchronizes local Mendel/experimental flags directly into Antigravity's app_storage.json.
    This ensures flags like 'enable-wcv-three-layer-stack' and 'enable-remote-control-hub-browser-stream'
    are persisted across Electron Hub reloads.
    """
    path = Path(storage_path) if storage_path else get_antigravity_app_storage_path()
    if not path.is_file():
        return False

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)

        changed = False
        target_flags = flags or {
            "enable-wcv-three-layer-stack": True,
            "enable-remote-control-hub-browser-stream": True,
        }

        for flag, val in target_flags.items():
            if data.get(flag) != val:
                data[flag] = val
                changed = True

        if changed:
            tmp_path = path.with_suffix(".tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            tmp_path.replace(path)
            logger.info("Synchronized %d local Mendel flags into %s", len(target_flags), path)
        return True
    except Exception as e:
        logger.warning("Failed synchronizing local app_storage.json flags: %s", e)
        return False

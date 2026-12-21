# Documentation Hub

Welcome to the **`agy-proxy`** documentation tree. Start with the root [README.md](../README.md) for installation and quick-start commands, then jump into the focused guide you need below.

```text
agy-proxy/
├── README.md                          # Overview, quick start, and main commands
├── docs/
│   ├── README.md                      # This documentation index
│   ├── LITE_LS_GUIDE.md               # Lite LS (lightweight zero-telemetry Python LS)
│   ├── UPGRADING_ANTIGRAVITY.md       # Upgrade checklist for agy-proxy, lite_ls & web_ui
│   ├── web_mode.md                    # Official Antigravity Web Mode (language_server)
│   ├── accounts_and_failover.md       # Multi-account pool, OAuth, API keys & failover
│   ├── web_providers.md               # Gemini Web, DeepSeek Web & ChatGPT Web
│   ├── experiments_and_flags.md       # Mendel / Custom Flags
│   ├── compactor.md                   # Context Compactor (token saver)
│   ├── sdk_and_api.md                 # OpenAI, Anthropic & Gemini API endpoints
│   ├── antigravity_cli.md             # agy CLI & ACP integration
│   ├── antigravity_ide.md             # Antigravity IDE integration
│   ├── claude_code.md                 # Claude Code CLI setup
│   ├── codex_cli.md                   # OpenAI Codex CLI setup
│   ├── ides_and_agents.md             # Cursor, Windsurf, Cline, Roo Code, Aider
│   ├── deployment_and_services.md     # Docker, systemd & Termux
│   └── cloudflare_and_remote.md       # Cloudflare Workers & remote access
└── lite_ls/
    └── README.md                      # Lite LS module overview & tests
```

## By Topic

### Browser Modes & Language Server
- **[Lite LS Guide](LITE_LS_GUIDE.md)** — Recommended lightweight Python replacement for `language_server` (no Electron, zero telemetry, pooled quotas, real PTY, Git, MCP, FTS5 code index, read-only Antigravity chat import, System Prompt Control).
- **[Antigravity Web Mode](web_mode.md)** — Running the official Go `language_server` binary in standalone browser mode (`agy-proxy web`).
- **[Lite LS Module README](../lite_ls/README.md)** — Short technical summary of modules inside `lite_ls/`.

### Core Proxy & Accounts
- **[Accounts & Failover](accounts_and_failover.md)** — OAuth accounts, AI Studio keys, routing strategies (`primary`, `round_robin`, `balanced`), and 429 cooldowns.
- **[Web Providers](web_providers.md)** — Gemini Web, DeepSeek Web, and ChatGPT Web setup.
- **[Experiments & Flags](experiments_and_flags.md)** — Custom Mendel feature flags.
- **[Context Compactor](compactor.md)** — Saving tokens on long conversations.
- **[SDK & API Reference](sdk_and_api.md)** — Universal `/v1`, `/v1beta`, and `/v1/messages` endpoints.

### CLI & IDE Integrations
- **[Antigravity CLI & ACP](antigravity_cli.md)**
- **[Antigravity IDE](antigravity_ide.md)**
- **[Claude Code CLI](claude_code.md)**
- **[OpenAI Codex CLI](codex_cli.md)**
- **[IDEs & Coding Agents](ides_and_agents.md)** — Cursor, Windsurf, Cline, Roo Code, Continue, Aider.

### Operations, Deployment & Upgrades
- **[Upgrading to a New Antigravity Version](UPGRADING_ANTIGRAVITY.md)** — Separate checklists for `agy-proxy`, `lite_ls`, and `web_ui`.
- **[Deployment & Services](deployment_and_services.md)** — Docker, Docker Compose, systemd, and Android/Termux.
- **[Cloudflare & Remote Access](cloudflare_and_remote.md)** — Cloudflare Workers gateway setup.

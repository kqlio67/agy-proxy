# Lite LS Guide

`lite_ls` is a lightweight, zero-telemetry Python replacement for the ~280 MB Go `language_server` binary in Antigravity. It is designed to run standalone in any browser (no Electron required) or optionally as a drop-in launcher, backed by `agy-proxy`.

## Quick Start

```bash
# Recommended: launch agy-proxy + Lite LS together
agy-proxy --lite-ls

# Custom Lite LS port
agy-proxy --lite-ls --lite-ls-port 45901

# Standalone Lite LS (when agy-proxy is already running)
.venv/bin/python -m lite_ls.server --port 45901 --proxy-url http://127.0.0.1:8000 --write-discovery
```

Open:
- **Proxy Dashboard:** `http://127.0.0.1:8000/`
- **Antigravity Web UI (on Lite LS):** `http://127.0.0.1:45901/`

## Architecture

| Module | Responsibility |
| --- | --- |
| `lite_ls/server.py` | FastAPI Connect-RPC JSON server + WebSocket multiplexer (`/connect-websocket`), official Web UI static server (pre-gzip, ETag/304, in-memory `main.js` patches), Electron launch compatibility, System Prompt Control API, and audio transcription proxy. |
| `lite_ls/store.py` | Thread-safe SQLite store (WAL mode) for `trajectories`, `steps`, `sidecars`, `sidecar_events`, and `kv_store`. |
| `lite_ls/proxy_client.py` | Async OpenAI-compatible client for `agy-proxy` (`/v1/models`, `/v1/chat/completions`, SSE streaming, HTTP 429 formatting) and pooled multi-account quota aggregation (`/api/accounts`). |
| `lite_ls/tools.py` | Local agent tools (`read_file`, `write_file`, `edit_file`, `list_directory`, `find_files`, `grep_search`, `run_command`), local subagents, workspace rules/skills/workflows scanning, and `build_agent_system_prompt`. |
| `lite_ls/pty_terminal.py` | Stdlib PTY terminal manager with non-blocking `select`-guarded writes and protobuf-JSON `StreamTerminalOutput` / `SendTerminalInput` (`ackedOffset`). |
| `lite_ls/vcs.py` | Async Git/VCS status watcher (`WatchVersionControlState`) and mutations (`GitStage`, `GitUnstage`, `GitCommit`, `GitDiscard`). |
| `lite_ls/mcp_manager.py` | Lightweight stdio + HTTP JSON-RPC 2.0 MCP server manager, live state stream, prompts, resources, MCP Apps hooks, and agent tool exposure. |
| `lite_ls/search.py` | Fast workspace search via `ripgrep` (`rg`) with Python fallback, `os.scandir` directory watcher, and `FileSnapshotStore` for unified-diff revert previews and file restoration. |
| `lite_ls/code_index.py` | Incremental SQLite FTS5 full-text code index (stdlib only, zero external services). |
| `lite_ls/marketplace.py` | Plugin catalog and ZIP installer into `~/.config/agy-proxy/plugins`. |
| `lite_ls/automations.py` | Local cron scheduler for Sidecars/Automations backed by SQLite. |
| `lite_ls/launch_electron_ls.sh` | Executable wrapper forwarding CLI flags to `lite_ls.server` when plugging into Electron. |

## CLI Flags

| Flag | Default | Description |
| --- | --- | --- |
| `--host` | `127.0.0.1` | Bind address |
| `--port` / `--http_server_port` | `45900` | Listen port (`0` selects an ephemeral OS-assigned port) |
| `--proxy-url` | `$LITE_LS_PROXY_URL` or `http://127.0.0.1:8000` | `agy-proxy` base URL |
| `--proxy-api-key` | `$LITE_LS_PROXY_KEY` or empty | Optional bearer token for `agy-proxy` |
| `--ui-dir` | `~/.config/agy-proxy/web_ui` | Path to extracted Antigravity Web UI bundle |
| `--extract-ui` | `false` | Extract Web UI bundle from `/opt/Antigravity/resources/bin/language_server` if missing |
| `--db` | `~/.config/agy-proxy/lite_ls.sqlite3` | SQLite database path (`:memory:` supported) |
| `--workspace` | `$LITE_LS_WORKSPACE` or `cwd` | Default workspace directory |
| `--system-prompt-file` | none | Seed `system_prompt_config` with `mode="replace"` from a file |
| `--no-agent` | `false` | Disable local tool-calling loop (pure chat mode) |
| `--write-discovery` | `false` | Write `~/.gemini/antigravity/daemon/hub_<port>.json` |
| `--stamp` | `false` | Print `Built at CL: 0` and exit `0` |

## Key HTTP & Control Endpoints

### Lite LS (`http://127.0.0.1:45901`)
- `GET /healthz` — Server health, version, uptime, active `proxyUrl`, `officialUiDir`, trajectory count.
- `GET /v1/lite/rpc-map` — Implemented RPC list, call counters, `unimplementedHits`, `otherServiceHits`.
- `GET /v1/lite/system-prompt` — Current system prompt config and `effectivePreview`.
- `POST /v1/lite/system-prompt` — Update config: `{"mode": "default"|"append"|"replace"|"empty", "text": "...", "includeWorkspaceRules": true}`.
- `GET /v1/lite/index/status` — SQLite FTS5 code index status.
- `POST /v1/lite/index/rebuild` — Trigger incremental FTS5 workspace indexing.
- `GET /v1/lite/antigravity-chats` — Read-only list of local Antigravity conversations (`?limit=100&q=...`).
- `GET /v1/lite/antigravity-chats/{id}` — Read-only transcript messages extracted from `transcript.jsonl`.
- `POST /v1/lite/antigravity-chats/{id}/import` — Import an Antigravity conversation into `lite_ls.sqlite3` so you can continue it via `agy-proxy`.
- `POST /auth/mint` — Mint UI bootstrap token (enforced when launched by Electron with `AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP=1` and `ANTIGRAVITY_SERVER_CSRF_TOKEN`).
- `POST|GET /exa.language_server_pb.LanguageServerService/{method}` — Connect-RPC JSON dispatch.
- `WS /connect-websocket` — Multiplexed JSON streaming transport.

### Proxy Dashboard API (`http://127.0.0.1:8000`)
- `GET /api/lite-ls/status` — Check Lite LS status and PID.
- `POST /api/lite-ls/start` — Start or restart Lite LS.
- `POST /api/lite-ls/stop` — Stop Lite LS cleanly (`SIGTERM` → `SIGKILL` fallback).
- `GET|POST /api/lite-ls/system-prompt` — Proxy to Lite LS System Prompt Control.
- `POST /api/web/stop` — Stop standalone `language_server` Antigravity Web Mode process(es).
- `GET|POST /api/system-instruction` — Configure optional `systemInstruction` override in `agy-proxy` for external clients calling `v1internal:streamGenerateContent` (leaves `requestType: "checkpoint"` untouched so conversation title generation continues working).

## System Prompt Control

Unlike the heavy Go `language_server`, `lite_ls` never injects Antigravity's giant `<identity>...</identity>` prompt. Instead, `build_agent_system_prompt()` emits a compact 3-line prompt plus up to 3 workspace rule files — or nothing at all in `empty` mode.

Modes:
- `default` — Compact base prompt + optional workspace rules.
- `append` — Base prompt + optional workspace rules + custom text.
- `replace` — Only custom text + optional workspace rules.
- `empty` — No system message sent to the model (unless `includeWorkspaceRules` is enabled).

## Pooled Quotas & Mendel Flags

- **Quotas (`GetUserQuotaSummary` / `RetrieveUserQuotaSummary`):** Aggregates remaining quota across **all enabled accounts** in `agy-proxy` (`GET /api/accounts`), showing pooled averages for Gemini and Claude/GPT buckets plus an `Extra Providers` summary for API keys and Web sessions without fake percentage rings.
- **Mendel Flags (`GetMendelFlags` / `SetMendelFlagOverrides`):** Merges flags from `agy-proxy` with the 11 remote feature flags (forking, terminal, sidecars, 3p marketplace, PDF uploads, permission presets) and persists user overrides in SQLite.

## Lite LS vs Original `language_server`

| Feature | `lite_ls` | Original `language_server` |
| --- | --- | --- |
| Binary / runtime | Lightweight Python + SQLite | ~280 MB Go binary |
| Telemetry / Google logging | None (zero analytics) | Built-in telemetry & cloud stubs |
| System prompt | Minimal / fully configurable (`empty` supported) | Large hardcoded `<identity>...</identity>` |
| Multi-account quotas | Pooled across all `agy-proxy` accounts | Single signed-in account |
| Terminals | Real stdlib PTY (non-blocking) | Native PTY |
| Code search | `ripgrep` + incremental SQLite FTS5 | Heavy vector/semantic indexer |
| MCP | `stdio` + HTTP, tools/prompts/resources/apps | Full native MCP + OAuth UI |
| Browser/Computer Use (`h2c` binary) | Not included | Built-in (`ActuatorService`) |

## Upgrading to a New Antigravity Version

See the dedicated upgrade checklist in [UPGRADING_ANTIGRAVITY.md](UPGRADING_ANTIGRAVITY.md) (covers `agy-proxy`, `lite_ls`, and `web_ui` separately).

## Troubleshooting

- **Stale process on port `45901`:** Use **Restart** in the Dashboard **Settings → Processes & Quick Controls** strip, or run `POST http://127.0.0.1:8000/api/lite-ls/start` with `{"restart": true}`.
- **Model dropdown changes or separator patch not visible:** Hard-refresh the browser (`Ctrl+Shift+R`).
- **Missing official Web UI bundle:** Start once with `--extract-ui` or pass `--ui-dir /path/to/web_ui`.
- **Logs:** `~/.config/agy-proxy/lite_ls.log`.

## Running Tests

```bash
.venv/bin/pytest lite_ls/test_lite_ls.py -v
```

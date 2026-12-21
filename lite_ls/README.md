# lite_ls — Lightweight Python Alternative to `language_server`

A fast, zero-telemetry Python replacement for the ~280 MB Go binary `/opt/Antigravity/resources/bin/language_server`, backed by `agy-proxy`.

## What Is Implemented

1. **`server.py`** — FastAPI Connect-RPC JSON server + WebSocket multiplexer (`/connect-websocket`):
   - **109 unary RPCs** and **12 streaming RPCs** under `exa.language_server_pb.LanguageServerService`.
   - **Electron compatibility (`app.asar`):**
     - `--stamp` prints `Built at CL: 0` and exits `0`.
     - `--http_server_port 0` (OS-assigned ephemeral port) and all Electron flags (`--standalone`, `--override_ide_name`, `--subclient_type`, `--override_ide_version`, `--app_data_dir`, `--enable_sidecars`, `--host_bridge_url`, `--read_host_bridge_token_from_stdin`, `--headless`, `--exit_on_stdin_close`).
     - Stdout readiness line: `Language server listening on loopback port at <port> for HTTP`.
     - `POST /auth/mint` (`{"bootstrapToken": "..."}`) + CSRF/bootstrap validation on HTTP and WebSocket (`4403`) when launched by Electron (`AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP=1` and `ANTIGRAVITY_SERVER_CSRF_TOKEN`).
   - **Chat & Agent:** `StartCascade`, `ForkConversation`, `SendUserCascadeMessage` (non-blocking background task by default; supports `sync: true`), full multi-turn `tool` history replay, `CancelCascadeInvocation`, `ForceStopCascadeTree`, `HandleCascadeUserInteraction` approval gate, `GetRevertPreview`, `RevertToCascadeStep`.
   - **State & Workspace:** Live broadcast for `JetboxSubscribeToState`, `JetboxSubscribeToSummaries`, `ProjectUpdatesStream`, `WatchDirectory`; file/workspace RPCs (`ReadFile`, `WriteFile`, `CreateDirectory`, `DeleteFileOrDirectory`, `SearchFiles`, `SearchCode`, `GetWorkspaceInfos`, `AddTrackedWorkspace`, `RemoveTrackedWorkspace`).
   - **Persistence:** `userSettings`, `permissionSettings`, `userConfig`, `appState`, `projects`, `tracked_workspaces`, `mendel_flag_overrides`, and `system_prompt_config` stored in SQLite (`kv_store`).
   - **Official Web UI:** Serves the extracted Antigravity Web UI on `/` (with in-memory pre-gzip, ETag/304, protobuf-es `equals()` patch, and non-clickable section divider patch in `main.js`).
   - **Diagnostics & Controls:** `GET /healthz`, `GET /v1/lite/rpc-map`, `GET|POST /v1/lite/system-prompt` (`default | append | replace | empty` + `includeWorkspaceRules`, plus `--system-prompt-file`).
   - **Pooled Quotas & Flags:** Aggregates remaining quota across all enabled accounts in `agy-proxy` (`GET /api/accounts`), and merges `agy-proxy` Mendel flags with the 11 remote feature flags.
2. **`store.py`** — Thread-safe SQLite store (WAL mode) for `trajectories`, `steps`, `sidecars`, `sidecar_events`, and `kv_store`.
3. **`proxy_client.py`** — Async client for `agy-proxy` OpenAI-compatible API (`/v1/models`, `/v1/chat/completions`, SSE streaming, pooled `/api/accounts` quota aggregation, and HTTP 429 error formatting).
4. **`tools.py`** — Local coding tools (`read_file`, `write_file`, `edit_file`, `list_directory`, `find_files`, `grep_search`, `run_command`), local subagents, workspace rule/workflow/skill scanning, and configurable `build_agent_system_prompt`.
5. **`pty_terminal.py`** — Real stdlib PTY terminal manager with non-blocking `select`-guarded writes and protobuf-JSON `StreamTerminalOutput` / `SendTerminalInput` (`ackedOffset`).
6. **`vcs.py`** — Async Git/VCS status watcher and mutations (`WatchVersionControlState`, `GitStage`, `GitUnstage`, `GitCommit`, `GitDiscard`).
7. **`mcp_manager.py`** — Lightweight stdio + HTTP JSON-RPC 2.0 MCP server manager (`GetMcpServerStates`, `SubscribeToMcpServerStates`, `RefreshMcpServers`, `ToggleMcpServer`, prompts, resources, and agent tool exposure).
8. **`search.py`** — Fast `rg` search with Python fallback (`SearchFiles`, `SearchCode`), `os.scandir` directory watcher (`WatchDirectory`), and `FileSnapshotStore` for unified-diff revert preview and file restoration.
9. **`marketplace.py`** — Plugin catalog and installation from `aicode.googleapis.com` into `~/.config/agy-proxy/plugins`.
10. **`code_index.py`** — Incremental SQLite FTS5 full-text code index (`IndexWorkspace`, `GetIndexStatus`, `GET /v1/lite/index/status`, `POST /v1/lite/index/rebuild`).
11. **`automations.py`** — Local cron scheduler for Sidecars/Automations backed by SQLite.
12. **`launch_electron_ls.sh`** — Wrapper script for optionally plugging `lite_ls` into Electron.

See [docs/LITE_LS_GUIDE.md](../docs/LITE_LS_GUIDE.md) for the full architecture, CLI flags, API endpoints, and troubleshooting guide.

## Usage

```bash
# Recommended: launch agy-proxy + Lite LS together
agy-proxy --lite-ls

# Standalone
.venv/bin/python -m lite_ls.server --port 45901 --proxy-url http://127.0.0.1:8000 --write-discovery

# With custom system prompt override
.venv/bin/python -m lite_ls.server --port 45901 --proxy-url http://127.0.0.1:8000 --system-prompt-file ./prompt.txt
```

## Tests

```bash
.venv/bin/pytest lite_ls/test_lite_ls.py -v
```

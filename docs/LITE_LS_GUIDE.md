# Lite LS Guide (`lite_ls_go`)

`lite_ls_go` is a lightweight, zero-telemetry pure-Go replacement for the ~268 MB Antigravity `language_server` binary. It uses only the Go standard library (zero external dependencies) and works both with `agy-proxy` and in Direct OAuth mode without a proxy.

- **Binary location:** `lite_ls/lite_ls_go`
- **Tested Antigravity Hub version:** `2.43.1-4643048328658944`

## Quick Start

`agy-proxy --lite-ls` automatically uses a local `lite_ls/lite_ls_go` build if present, or downloads our prebuilt `lite_ls_go` binary from [GitHub Releases](https://github.com/kqlio67/agy-proxy/releases) into `~/.config/agy-proxy/bin/`.

Official Antigravity is Bring-Your-Own (BYO): install it from https://antigravity.google/download (or https://antigravity.google/releases/), then explicitly point `agy-proxy` to your folder or binary with `--ls-path /opt/Antigravity` (or choose from the interactive prompt). If no `web_ui` bundle is attached yet, `lite_ls_go` serves a clean setup page on its root URL.

```bash
# Build lite_ls_go locally (optional — stripped, pure stdlib)
cd lite_ls
go vet ./... && go test ./...
CGO_ENABLED=0 go build -ldflags="-s -w" -o lite_ls_go .
cd ..

# Recommended: launch agy-proxy + lite_ls_go together
agy-proxy --lite-ls

# Auto-fetch only the web_ui ZIP (~16 MB via HTTP Range, no full binary download)
agy-proxy --lite-ls --fetch-ui

# Or fetch directly with lite_ls_go
./lite_ls/lite_ls_go --fetch-ui

# Custom port
agy-proxy --lite-ls --lite-ls-port 45901

# Standalone (when agy-proxy is already running)
./lite_ls/lite_ls_go --port 45901 --proxy-url http://127.0.0.1:8000

# Direct OAuth mode (no proxy required)
./lite_ls/lite_ls_go --port 45901 --direct
```

Open:
- **Proxy Dashboard:** `http://127.0.0.1:8000/`
- **Antigravity Web UI (on `lite_ls_go`):** `http://127.0.0.1:45901/`

## Architecture

| File | Responsibility |
| --- | --- |
| `lite_ls/main.go` | Connect-RPC JSON HTTP server, `/connect-websocket` multiplexer, trajectory runner, conversation title generator (`gemini-3.5-flash-lite`), media upload/serving, and clean Web UI hosting. |
| `lite_ls/compat_handlers.go` | Full compatibility layer for Connect-RPC endpoints used by the Antigravity Hub Web UI, including revert previews, conversation-only reverts, and slash commands. |
| `lite_ls/proxy.go` | OpenAI-compatible SSE client for `agy-proxy` (`/v1/models`, `/v1/chat/completions`, `/api/models`), `model_enum_map` sync, and pooled quota aggregation. |
| `lite_ls/direct.go` | Direct Google CloudCode OAuth & Gemini API key client (models, streaming SSE, native `googleSearch` grounding with `groundingSupports` citations, and `fetchFromTrawlerCache`). |
| `lite_ls/web_search.go` | `search_web` (Proxy `/api/web-search` → Direct CloudCode OAuth Grounding → DuckDuckGo fallback) and `read_url_content` (Google Trawler → direct HTTP fallback). |
| `lite_ls/media_docs.go` | Document extraction (PDF/DOCX/PPTX/XLSX/ODT/ODP/ODS) and `generate_image` (`gemini-nano-banana-3` default with `gemini-3.1-flash-image` 503 fallback, `ImageName`, and `ImagePaths` editing). |
| `lite_ls/slash_commands.go` | Full `items[]` scope parsing, real LLM-summarized `/compact`, `/status`, `/help`, slash directives (`/plan`, `/goal`, `/grill-me`, `/teamwork`, etc.), and local workflows/skills. |
| `lite_ls/retry.go` | Stream-safe HTTP client (per-chunk idle timeout, exponential backoff with jitter on transient errors, structured `CORTEX_STEP_TYPE_ERROR_MESSAGE` reporting). |
| `lite_ls/pty.go`, `pty_linux.go`, `pty_other.go` | Cross-platform terminal manager (Linux `/dev/ptmx` PTY, portable stdin/stdout pipe on macOS/Windows). |
| `lite_ls/proc_unix.go`, `proc_windows.go` | Cross-platform process group management and syscall error classification. |
| `lite_ls/browser.go`, `browser_stream.go` | Chrome/Chromium CDP automation, external Electron browser discovery (`AGY_BROWSER_WS_URL`), and WebRTC/MJPEG streaming hooks. |
| `lite_ls/mcp.go`, `subagents.go`, `tasks_scheduler.go` | MCP stdio/HTTP JSON-RPC 2.0 client, local subagents/swarm orchestration, background commands, timers, and cron scheduler. |
| `lite_ls/flags.go`, `flags_gen.go` | Offline Mendel experiment flags baseline with telemetry strictly disabled and seasonal UI decorations off. |
| `lite_ls/store.go` | Persistent local JSON state store for trajectories, steps, settings, and automations. |
| `lite_ls/launch_electron_ls.sh` | Drop-in Electron wrapper that routes through `lite_ls_go` when `agy-proxy` is reachable and falls back cleanly when offline. |

## Native Web Search & Image Generation

- **Web Search (`search_web`):** Uses Google CloudCode OAuth native `googleSearch` grounding (`model: "gemini-3.5-flash-lite"`, `enhancedContent.imageSearch.maxResultCount: 5`) with UTF-8 byte-offset inline `[1][2]` citations from `groundingSupports` and a `Sources:` block. Falls back to DuckDuckGo HTML/Instant only when no proxy or OAuth/API key is available.
- **URL Reading (`read_url_content`):** Uses Google Trawler (`v1internal:fetchFromTrawlerCache`) first, falling back to direct HTTP + HTML-to-text conversion.
- **Image Generation (`generate_image`):** Defaults to `gemini-nano-banana-3` with automatic fallback to `gemini-3.1-flash-image` on HTTP `503`/`429`/`404`. Supports `ImageName`, `AspectRatio`, and up to 3 reference files via `ImagePaths`.

## Cross-Platform Builds

`lite_ls_go` compiles cleanly with `CGO_ENABLED=0` across Linux, macOS, and Windows:

```bash
cd lite_ls
GOOS=linux   GOARCH=amd64 CGO_ENABLED=0 go build -ldflags="-s -w" -o lite_ls_go .
GOOS=linux   GOARCH=arm64 CGO_ENABLED=0 go build -ldflags="-s -w" -o lite_ls_go-linux-arm64 .
GOOS=darwin  GOARCH=arm64 CGO_ENABLED=0 go build -ldflags="-s -w" -o lite_ls_go-darwin-arm64 .
GOOS=windows GOARCH=amd64 CGO_ENABLED=0 go build -ldflags="-s -w" -o lite_ls_go.exe .
```

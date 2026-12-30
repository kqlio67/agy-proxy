# `lite_ls` — Lightweight Zero-Telemetry Language Server

`lite_ls` is a lightweight drop-in replacement for Antigravity's ~268 MB `language_server` binary, backed by `agy-proxy` (`http://127.0.0.1:8000`).

- **Current tested Antigravity Hub version:** `2.43.1-4643048328658944` (renderer layout `r42`)
- **Exposed in `/healthz`:** `"testedAntigravityVersion": "2.43.1-4643048328658944"`

## Directory Layout

`lite_ls/` contains only the pure Go stdlib implementation (0 external deps, ~8.3 MB stripped) and the Electron wrapper script [`launch_electron_ls.sh`](launch_electron_ls.sh).

> The legacy Python/FastAPI implementation has been archived to the standalone orphan branch **`lite-ls-py`** (`git checkout lite-ls-py`).

## Which Mode / Patch Should You Use?

| Mode | Command / Setup | What It Changes | Best For |
|---|---|---|---|
| **Proxy only** | `agy-proxy` | Nothing in Antigravity | API clients, OpenAI-compatible tools (`http://127.0.0.1:8000`). |
| **Web Hub (patched UI)** | `agy-proxy --web -P` | Uses original `language_server` + auto-extracts & patches `~/.config/agy-proxy/web_ui` | Full official backend behavior in a browser tab. |
| **Wrapper patch** | `agy-proxy patch install` | Wraps `language_server` with proxy env + auto-fallback to Google | Keeping the original binary with minimal setup. |
| **Drop-in `lite_ls_go`** | `agy-proxy patch install --lite-ls <path>` (or run standalone `--port 45902`) | Backs up `language_server` to `.real` and replaces it with the ~8.3 MB Go binary | Zero telemetry, low RAM, standalone browser or Electron test copy. |

> Keep `~/.config/agy-proxy/web_ui` (for `agy-proxy --web`) and `~/.config/agy-proxy/web_ui_lite_ls` (for `lite_ls_go`) separate.

## Setup Step by Step

### 1. Install Official Antigravity Hub (BYO)

`agy-proxy` does **not** redistribute or silently download Google's Antigravity binaries. Install official Antigravity directly from Google:

- **Download:** https://antigravity.google/download
- **Releases archive:** https://antigravity.google/releases/

Example (Linux x64) unpacking to a separate directory without touching `/opt/Antigravity`:

```bash
mkdir -p ~/Antigravity/Antigravity-x64
tar -xzf Antigravity.tar.gz -C ~/Antigravity/Antigravity-x64 --strip-components=1
```

> Our own `lite_ls_go` binary **is** automatically downloaded from [GitHub Releases](https://github.com/kqlio67/agy-proxy/releases) when you run `agy-proxy --lite-ls` without a local build.
>
> To get the Web UI without downloading the full ~285 MB binary, use HTTP `Range` extraction (~16 MB total, works on Linux, macOS, and Windows):
>
> ```bash
> ./lite_ls/lite_ls_go --fetch-ui
> # or with agy-proxy:
> agy-proxy --lite-ls --fetch-ui
> ```
>
> If no `web_ui` bundle is attached yet, `http://127.0.0.1:45901/` displays a setup page with a one-click **Fetch Web UI (~16 MB)** button and the local `--extract-ui` command.

### 2. Option A — Build & Use `lite_ls_go` (Standalone or Drop-In)

```bash
cd lite_ls
go vet ./... && go test -v ./...
go build -ldflags="-s -w" -o lite_ls_go .

# Extract the clean embedded web UI from the official language_server binary
./lite_ls_go --extract-ui ~/Antigravity/Antigravity-x64/resources/bin/language_server \
  --ui-dir ~/.config/agy-proxy/web_ui_lite_ls

# Optional: add subagent actual-model badges (no Electron IPC)
cd ..
python3 -m agy_proxy.subagent_badges ~/.config/agy-proxy/web_ui_lite_ls/main.js

# Run standalone in a browser
./lite_ls/lite_ls_go --port 45902 --proxy-url http://127.0.0.1:8000
```

To use `lite_ls_go` inside your **copied** Electron app (one command with automatic `.real` backup and clean rollback):

```bash
agy-proxy patch install --lite-ls ~/Antigravity/Antigravity-x64
# Check status:
agy-proxy patch status ~/Antigravity/Antigravity-x64
# Restore the original binary:
agy-proxy patch restore ~/Antigravity/Antigravity-x64
```

Manual replacement (equivalent):

```bash
BIN=~/Antigravity/Antigravity-x64/resources/bin
cp "$BIN/language_server" "$BIN/language_server.real"
cp ./lite_ls/lite_ls_go "$BIN/language_server.new"
mv -f "$BIN/language_server.new" "$BIN/language_server"
```

### 3. Option B — Use `agy-proxy --web` (Original Backend + Patched UI)

```bash
agy-proxy --web -P
```

`agy-proxy` automatically locates the official `language_server`, extracts the web UI to `~/.config/agy-proxy/web_ui`, applies the patches (including `subagent_badges.py` for layouts `r40` / `r41` / `r42`), and starts the Web Hub.

## Legacy Python Implementation (`lite-ls-py` branch)

New features and fixes are implemented only in Go (`lite_ls/`). The original Python/FastAPI implementation is archived on the standalone orphan branch `lite-ls-py`:

```bash
git checkout lite-ls-py
```

# Upgrading to a New Antigravity Version

When a new Antigravity release ships, use the matching checklist below depending on which component you run.

---

## 1. `agy-proxy`

1. **Client version, `User-Agent`, and headers:**
   Update the IDE version/CL string and check for added or removed headers sent to `daily-cloudcode-pa.googleapis.com` and `aicode.googleapis.com`.
2. **Model catalog & aliases:**
   Add newly released model IDs/display names, remove retired ones, and verify thinking-level suffixes (`-low`, `-medium`, `-high`, `-xhigh`).
3. **Upstream API paths & request body:**
   Verify `v1internal:streamGenerateContent`, `requestType` values (`agent`, `checkpoint`), `systemInstruction` structure (used by `/api/system-instruction`), and `thinkingConfig`.
4. **Mendel flags (`agy_proxy/experiments.py`):**
   Sync new, changed, or removed experiment keys served by `/exa.language_server_pb.LanguageServerService/GetMendelFlags`.
5. **Quota & account schema (`/api/accounts`):**
   Confirm `quota_summary.groups`, `buckets`, `tier_name`, and `available_credits` shapes still match.
6. **Official Web launcher (`agy_proxy/web_launcher.py`):**
   Only if you still use `agy-proxy web`, verify its `main.js` injection regexes still match the new minified bundle.

---

## 2. `lite_ls` & `web_ui`

1. **Fetch or extract the updated `web_ui` bundle (optional):**
   Run `lite_ls` once with `--fetch-ui` (downloads only the ~16 MB embedded zip via HTTP `Range` from official Google Cloud Storage) or `--extract-ui` from a local Antigravity `language_server` binary to refresh `~/.config/agy-proxy/web_ui`. The previous bundle continues working, but new UI features require the updated bundle.
2. **Check in-memory `main.js` patches in `lite_ls/main.go`:**
   - `Qf(J.UserStatusSchema,a,b.payload)` — avoids `ForeignFieldError` in `groupedModels`.
   - `H.createElement(kM,{"data-testid":"model-selector-item",...})` — keeps section dividers non-clickable.
   Because `main.js` is re-minified each release, update the anchor strings if either patch stops matching.
3. **Audit `GET http://127.0.0.1:45901/v1/lite/rpc-map`:**
   Click through chat, terminal, models, plugins, and settings in the UI, then check `unimplementedHits` and `otherServiceHits` for new RPC methods or `/exa.*` services.
4. **Spot-check key RPC schemas:**
   - `GetUserStatus`, `RetrieveUserQuotaSummary`, `GetAvailableModels`.
   - `StreamTerminalOutput` / `SendTerminalInput` (`output` base64, `ackedOffset`, `exitCode`).
   - `StreamAgentStateUpdates` (new `CORTEX_STEP_*` types).
5. **Electron flags & remote Mendel flags:**
   - If using `lite_ls/launch_electron_ls.sh`, compare CLI flags and the stdout readiness regex in `app.asar` (`dist/languageServer.js`).
   - Add or update remote feature flags in `lite_ls/flags.go` (and `lite_ls/flags_gen.go`) plus `agy_proxy/experiments.py`.
6. **Local chat history schema (`lite_ls/history.go`):**
   Verify `conversation_summaries.db` columns and `transcript.jsonl` record keys still match.

> Core Go modules (`store.go`, `pty.go`, `vcs.go`, `mcp.go`, `search.go`, `code_index.go`, `automations.go`, `prompt.go`, `direct.go`, `bundle_zip.go`) and `agy-proxy` routing normally need zero changes across Antigravity updates.

---

## 3. Verification

```bash
# Run Python test suite
.venv/bin/pytest -q

# Vet, test, and rebuild the pure-Go lite_ls binary
cd lite_ls && go vet ./... && go test ./... && CGO_ENABLED=0 go build -ldflags="-s -w" -o lite_ls_go .

# Check live Lite LS RPC coverage after clicking through the UI
curl -sS http://127.0.0.1:45901/v1/lite/rpc-map | python3 -m json.tool
```

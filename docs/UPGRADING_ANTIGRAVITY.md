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

1. **Extract the updated `web_ui` bundle (optional):**
   Start `lite_ls` once with `--extract-ui` (or update `~/.config/agy-proxy/web_ui`). The previous bundle continues working, but new UI features require the updated bundle.
2. **Check both in-memory `main.js` patches in `lite_ls/server.py`:**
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
   - Add any new remote feature flags to `_REMOTE_DEFAULT_MENDEL_FLAGS` in `lite_ls/server.py`.
6. **Local chat history schema (`lite_ls/agy_history.py`):**
   Verify `conversation_summaries.db` columns and `transcript.jsonl` record keys still match.

> Core modules (`store.py`, `pty_terminal.py`, `vcs.py`, `mcp_manager.py`, `search.py`, `code_index.py`, `automations.py`, System Prompt Control, and `agy-proxy` routing) normally need zero changes across Antigravity updates.

---

## 3. Verification

```bash
# Syntax check modified proxy modules
.venv/bin/python -m py_compile agy_proxy/server.py agy_proxy/cli.py agy_proxy/lite_ls_launcher.py

# Run Lite LS test suite
.venv/bin/pytest lite_ls/test_lite_ls.py -v

# Check live Lite LS RPC coverage after clicking through the UI
curl -sS http://127.0.0.1:45901/v1/lite/rpc-map | python3 -m json.tool
```

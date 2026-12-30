import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Default Constants
DEFAULT_PROXY_HOST = "127.0.0.1"
DEFAULT_PROXY_PORT = 8000
DEFAULT_PROXY_URL = f"http://{DEFAULT_PROXY_HOST}:{DEFAULT_PROXY_PORT}"
DEFAULT_WAIT_TIMEOUT = 2
DEFAULT_WATCHDOG_LOG = Path(tempfile.gettempdir()) / "agy_ls_watchdog.log"


class Patcher:
    """
    Legacy and low-level patching mechanisms for agy-proxy:
    - Atomic on-the-fly binary patching (x86-64/ARM64)
    - macOS resign (codesign)
    - JS injections for Eligibility Check bypass
    """

    def __init__(self):
        pass

    def patch_binary(self, binary_path: str, search_bytes: bytes, replace_bytes: bytes) -> bool:
        """
        Atomically replaces `search_bytes` with `replace_bytes` in a given binary.
        Supports any architecture (x86-64/ARM64) assuming correct byte sequences.
        """
        if len(search_bytes) != len(replace_bytes):
            logger.error("Search and replace bytes must be of the same length to preserve offsets.")
            return False

        if not os.path.exists(binary_path):
            logger.error(f"Binary not found: {binary_path}")
            return False

        try:
            dir_name = os.path.dirname(os.path.abspath(binary_path))
            with tempfile.NamedTemporaryFile(dir=dir_name, delete=False) as tmp:
                with open(binary_path, "rb") as f:
                    content = f.read()

                if search_bytes not in content:
                    logger.warning(f"Target bytes not found in binary: {binary_path}")
                    os.unlink(tmp.name)
                    return False

                new_content = content.replace(search_bytes, replace_bytes)
                tmp.write(new_content)
                tmp_name = tmp.name

            st = os.stat(binary_path)
            os.chmod(tmp_name, st.st_mode)
            os.replace(tmp_name, binary_path)
            logger.info(f"Successfully patched binary: {binary_path}")
            return True
        except Exception as e:
            logger.error(f"Failed to patch binary {binary_path}: {e}")
            return False

    def resign_macos_binary(self, binary_path: str, entitlements_path: Optional[str] = None) -> bool:
        """Resigns a macOS binary using codesign."""
        if not os.path.exists(binary_path):
            logger.error(f"Binary not found: {binary_path}")
            return False

        try:
            cmd = ["codesign", "-f", "-s", "-"]
            if entitlements_path and os.path.exists(entitlements_path):
                cmd.extend(["--entitlements", entitlements_path])
            cmd.append(binary_path)

            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                logger.error(f"codesign failed for {binary_path}: {result.stderr}")
                return False

            logger.info(f"Successfully resigned {binary_path}")
            return True
        except Exception as e:
            logger.error(f"Failed to resign binary {binary_path}: {e}")
            return False

    def inject_js(self, html_path: str, js_code: str) -> bool:
        """
        Injects JS for Eligibility Check bypass into a specified HTML file.
        Injections are placed before </head> or </body>.
        """
        if not os.path.exists(html_path):
            logger.error(f"HTML file not found: {html_path}")
            return False

        try:
            dir_name = os.path.dirname(os.path.abspath(html_path))
            with tempfile.NamedTemporaryFile(mode="w", dir=dir_name, delete=False, encoding="utf-8") as tmp:
                with open(html_path, "r", encoding="utf-8") as f:
                    content = f.read()

                injection = f"\n<script>\n{js_code}\n</script>\n"

                if "</head>" in content:
                    new_content = content.replace("</head>", f"{injection}</head>", 1)
                elif "</body>" in content:
                    new_content = content.replace("</body>", f"{injection}</body>", 1)
                else:
                    new_content = content + injection

                tmp.write(new_content)
                tmp_name = tmp.name

            st = os.stat(html_path)
            os.chmod(tmp_name, st.st_mode)
            os.replace(tmp_name, html_path)
            logger.info(f"Successfully injected JS into {html_path}")
            return True
        except Exception as e:
            logger.error(f"Failed to inject JS into {html_path}: {e}")
            return False


# ==============================================================================
# Antigravity Language Server Desktop Patcher (Wrapper & Watchdog)
# ==============================================================================

def is_wrapper_script(file_path: Path) -> bool:
    """Checks whether the file is a shell wrapper script instead of an executable binary."""
    if not file_path.is_file():
        return False
    try:
        with open(file_path, "rb") as f:
            header = f.read(512)
            if header.startswith(b"#!"):
                first_line = header.split(b"\n")[0].decode("utf-8", errors="ignore")
                return bool(re.search(r"^#!(/bin/sh|/bin/bash|/usr/bin/env)", first_line))
    except Exception:
        pass
    return False


def lite_ls_marker_path(file_path: Path) -> Path:
    """Returns the sidecar marker JSON path used to identify a lite_ls_go drop-in binary."""
    return file_path.parent / f".{file_path.name}.lite-ls.json"


def is_lite_ls_binary(file_path: Path) -> bool:
    """Checks whether the file is a lite_ls_go drop-in replacement binary."""
    if not file_path.is_file() or is_wrapper_script(file_path):
        return False
    try:
        file_size = file_path.stat().st_size
    except Exception:
        return False

    marker = lite_ls_marker_path(file_path)
    if marker.is_file():
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("mode") == "lite_ls":
                expected_size = data.get("size")
                if expected_size is None or expected_size == file_size:
                    return True
        except Exception:
            pass

    # Fallback check for manually copied lite_ls_go binaries without a marker
    if file_size < 50 * 1024 * 1024:
        try:
            with open(file_path, "rb") as f:
                return b"/v1/lite/rpc-map" in f.read()
        except Exception:
            pass
    return False


def run_privileged_cmd(cmd: List[str]) -> subprocess.CompletedProcess:
    """Executes a command, prompting for sudo if normal execution lacks permissions."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=True)
    except (PermissionError, subprocess.CalledProcessError):
        logger.info(f"Elevated permissions needed, attempting sudo: {' '.join(cmd)}")
        return subprocess.run(["sudo"] + cmd, capture_output=True, text=True, check=True)


def generate_wrapper_script(
    proxy_url: str = DEFAULT_PROXY_URL,
    proxy_host: str = DEFAULT_PROXY_HOST,
    proxy_port: int = DEFAULT_PROXY_PORT,
    wait_timeout: int = DEFAULT_WAIT_TIMEOUT,
    real_bin_name: str = "language_server.real",
    enable_watchdog: bool = True,
) -> str:
    """
    Generates the shell wrapper script that intercepts Antigravity language_server
    and routes requests through agy-proxy with auto-fallback and live watchdog.
    """
    watchdog_val = "1" if enable_watchdog else "0"

    script = f"""#!/usr/bin/env bash
# ==============================================================================
# Antigravity Language Server Proxy Wrapper
# Intercepts IDE requests and routes them through agy-proxy
# Auto-Fallback (Direct Bypass): connects directly to Google if proxy is offline
# Live Auto-Switching: dynamic watchdog auto-detects proxy connect/disconnect
# Generated by agy-proxy LanguageServerPatcher
# ==============================================================================

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REAL_LS="${{SCRIPT_DIR}}/{real_bin_name}"

# Default configuration (overrideable via environment variables)
PROXY_HOST="${{PROXY_HOST:-{proxy_host}}}"
PROXY_PORT="${{PROXY_PORT:-{proxy_port}}}"
PROXY_URL="${{AGY_PROXY_URL:-{proxy_url}}}"
WAIT_TIMEOUT="${{AGY_PROXY_WAIT:-{wait_timeout}}}"
ENABLE_WATCHDOG="${{AGY_PROXY_WATCHDOG:-{watchdog_val}}}"

# Default Google backend endpoints for Antigravity (native fallback)
DEFAULT_API_URL="https://generativelanguage.googleapis.com"
DEFAULT_CC_ENDPOINT="https://daily-cloudcode-pa.googleapis.com"

if [ ! -f "$REAL_LS" ]; then
    echo "[wrapper] ❌ ERROR: Real binary not found at: $REAL_LS" >&2
    exit 1
fi

# Fast-path bypass for one-shot info probes (--stamp, --version, -v)
for probe_arg in "$@"; do
    if [ "$probe_arg" = "--stamp" ] || [ "$probe_arg" = "--version" ] || [ "$probe_arg" = "-v" ]; then
        exec "$REAL_LS" "$@"
    fi
done

# Quick connectivity check for agy-proxy (/health or /api/info)
is_proxy_alive() {{
    curl -sf --max-time 1 "${{PROXY_URL}}/health" > /dev/null 2>&1 || \\
    curl -sf --max-time 1 "${{PROXY_URL}}/api/info" > /dev/null 2>&1
}}

# Auto-Fallback Check: verify if agy-proxy is responding at startup
proxy_online=0
if is_proxy_alive; then
    proxy_online=1
elif [ "${{WAIT_TIMEOUT}}" -gt 0 ] 2>/dev/null; then
    elapsed=0
    while [ "$elapsed" -lt "$WAIT_TIMEOUT" ]; do
        sleep 1
        elapsed=$((elapsed + 1))
        if is_proxy_alive; then
            proxy_online=1
            break
        fi
    done
fi

TARGET_PID=$$
WATCHDOG_LOG="${{TMPDIR:-/tmp}}/agy_ls_watchdog.log"

if [ "$proxy_online" -eq 1 ]; then
    CURRENT_MODE="proxy"
    export CLOUD_CODE_URL="${{PROXY_URL}}"
    unset AICODE_ENDPOINT_URL 2>/dev/null || true
    export USER_INFO_OVERRIDE_URL="${{PROXY_URL}}/oauth2/v2/userinfo"
    export ANTIGRAVITY_VSCODE_HOST=1
    if [ -n "${{AGY_CA_CERT:-}}" ] && [ -f "${{AGY_CA_CERT:-}}" ]; then
        export AGY_CA_CERT="${{AGY_CA_CERT}}"
    elif [ -f "${{SCRIPT_DIR}}/ca.crt" ]; then
        export AGY_CA_CERT="${{SCRIPT_DIR}}/ca.crt"
    fi
    echo "[wrapper] ⚡ agy-proxy active at ${{PROXY_URL}} -> routing traffic through proxy" >&2
else
    CURRENT_MODE="direct"
    unset CLOUD_CODE_URL AICODE_ENDPOINT_URL USER_INFO_OVERRIDE_URL ANTIGRAVITY_VSCODE_HOST 2>/dev/null || true
    echo "[wrapper] ⚠️  agy-proxy offline / not responding at ${{PROXY_URL}} (timeout ${{WAIT_TIMEOUT}}s)" >&2
    echo "[wrapper] 🔄 Auto-Fallback: launching language_server in DIRECT mode (Google backend)" >&2
fi

# Reconstruct arguments:
# In PROXY mode: inject/point to PROXY_URL
# In DIRECT mode: ensure native Google backend endpoints are present
args=("$@")
FINAL_ARGS=()
has_api_url=0
has_cloud_endpoint=0

for ((i=0; i<${{#args[@]}}; i++)); do
    arg="${{args[i]}}"

    if [[ "$arg" == "--api_server_url" ]]; then
        next_val="${{args[i+1]}}"
        if [ "$CURRENT_MODE" = "proxy" ]; then
            FINAL_ARGS+=("$arg" "$PROXY_URL")
        else
            if [[ "$next_val" == *"127.0.0.1"* || "$next_val" == *"localhost"* || "$next_val" == "$PROXY_URL"* || -z "$next_val" ]]; then
                FINAL_ARGS+=("$arg" "$DEFAULT_API_URL")
            else
                FINAL_ARGS+=("$arg" "$next_val")
            fi
        fi
        has_api_url=1
        i=$((i+1))
    elif [[ "$arg" == --api_server_url=* ]]; then
        val="${{arg#--api_server_url=}}"
        if [ "$CURRENT_MODE" = "proxy" ]; then
            FINAL_ARGS+=("--api_server_url=$PROXY_URL")
        else
            if [[ "$val" == *"127.0.0.1"* || "$val" == *"localhost"* || "$val" == "$PROXY_URL"* || -z "$val" ]]; then
                FINAL_ARGS+=("--api_server_url=$DEFAULT_API_URL")
            else
                FINAL_ARGS+=("$arg")
            fi
        fi
        has_api_url=1
    elif [[ "$arg" == "--cloud_code_endpoint" ]]; then
        next_val="${{args[i+1]}}"
        if [ "$CURRENT_MODE" = "proxy" ]; then
            FINAL_ARGS+=("$arg" "$PROXY_URL")
        else
            if [[ "$next_val" == *"127.0.0.1"* || "$next_val" == *"localhost"* || "$next_val" == "$PROXY_URL"* || -z "$next_val" ]]; then
                FINAL_ARGS+=("$arg" "$DEFAULT_CC_ENDPOINT")
            else
                FINAL_ARGS+=("$arg" "$next_val")
            fi
        fi
        has_cloud_endpoint=1
        i=$((i+1))
    elif [[ "$arg" == --cloud_code_endpoint=* ]]; then
        val="${{arg#--cloud_code_endpoint=}}"
        if [ "$CURRENT_MODE" = "proxy" ]; then
            FINAL_ARGS+=("--cloud_code_endpoint=$PROXY_URL")
        else
            if [[ "$val" == *"127.0.0.1"* || "$val" == *"localhost"* || "$val" == "$PROXY_URL"* || -z "$val" ]]; then
                FINAL_ARGS+=("--cloud_code_endpoint=$DEFAULT_CC_ENDPOINT")
            else
                FINAL_ARGS+=("$arg")
            fi
        fi
        has_cloud_endpoint=1
    else
        FINAL_ARGS+=("$arg")
    fi
done

if [ "$has_api_url" -eq 0 ]; then
    if [ "$CURRENT_MODE" = "proxy" ]; then
        FINAL_ARGS+=("--api_server_url" "$PROXY_URL")
    else
        FINAL_ARGS+=("--api_server_url" "$DEFAULT_API_URL")
    fi
fi
if [ "$has_cloud_endpoint" -eq 0 ]; then
    if [ "$CURRENT_MODE" = "proxy" ]; then
        FINAL_ARGS+=("--cloud_code_endpoint" "$PROXY_URL")
    else
        FINAL_ARGS+=("--cloud_code_endpoint" "$DEFAULT_CC_ENDPOINT")
    fi
fi

# Inject --web_bundle_path when proxy is active (patched web UI with custom models)
AGY_WEB_BUNDLE="${{AGY_WEB_BUNDLE_PATH:-$HOME/.config/agy-proxy/web_ui}}"
if [ "$CURRENT_MODE" = "proxy" ] && [ -d "$AGY_WEB_BUNDLE" ] && [ -f "$AGY_WEB_BUNDLE/main.js" ]; then
    has_web_bundle=0
    for arg in "${{FINAL_ARGS[@]}}"; do
        if [[ "$arg" == "--web_bundle_path" || "$arg" == --web_bundle_path=* ]]; then
            has_web_bundle=1
            break
        fi
    done
    if [ "$has_web_bundle" -eq 0 ]; then
        FINAL_ARGS+=("--web_bundle_path" "$AGY_WEB_BUNDLE")
        echo "[wrapper] 🧩 Injecting patched web bundle: $AGY_WEB_BUNDLE" >&2
    fi
fi

# Ensure telemetry is disabled for performance and privacy
has_disable_telem=0
for arg in "${{FINAL_ARGS[@]}}"; do
    if [[ "$arg" == "--disable_telemetry" || "$arg" == --disable_telemetry=* ]]; then
        has_disable_telem=1
        break
    fi
done
if [ "$has_disable_telem" -eq 0 ]; then
    FINAL_ARGS+=("--disable_telemetry=true")
fi

# Live Auto-Switching: Watchdog monitors proxy connectivity and signals language_server when state changes
if [ "${{ENABLE_WATCHDOG}}" != "0" ]; then
    (
        exec </dev/null
        exec >> "$WATCHDOG_LOG" 2>&1

        WATCHDOG_PID_FILE="${{TMPDIR:-/tmp}}/agy_ls_watchdog_${{TARGET_PID}}.pid"
        echo "${{BASHPID:-$$}}" > "$WATCHDOG_PID_FILE"
        trap 'rm -f "$WATCHDOG_PID_FILE"' EXIT INT TERM

        if [ -f "$WATCHDOG_LOG" ] && [ "$(stat -c%s "$WATCHDOG_LOG" 2>/dev/null || stat -f%z "$WATCHDOG_LOG" 2>/dev/null || echo 0)" -gt 524288 ]; then
            tail -n 500 "$WATCHDOG_LOG" > "${{WATCHDOG_LOG}}.tmp" 2>/dev/null && mv "${{WATCHDOG_LOG}}.tmp" "$WATCHDOG_LOG" 2>/dev/null || true
        fi

        echo "$(date '+%Y-%m-%d %H:%M:%S') [watchdog] Started for PID ${{TARGET_PID}} in mode: ${{CURRENT_MODE}} (monitoring ${{PROXY_URL}})"

        sleep 4

        consecutive_triggers=0
        TRIGGER_THRESHOLD="${{AGY_WATCHDOG_THRESHOLD:-2}}"

        while true; do
            if ! kill -0 "$TARGET_PID" 2>/dev/null; then
                echo "$(date '+%Y-%m-%d %H:%M:%S') [watchdog] Supervised process ${{TARGET_PID}} exited. Terminating watchdog."
                exit 0
            fi

            if curl -sf --max-time 1 "${{PROXY_URL}}/health" >/dev/null 2>&1 || \\
               curl -sf --max-time 1 "${{PROXY_URL}}/api/info" >/dev/null 2>&1; then
                proxy_now=1
            else
                proxy_now=0
            fi

            if [ "$CURRENT_MODE" = "proxy" ]; then
                if [ "$proxy_now" -eq 0 ]; then
                    consecutive_triggers=$((consecutive_triggers + 1))
                    if [ "$consecutive_triggers" -ge "$TRIGGER_THRESHOLD" ]; then
                        echo "$(date '+%Y-%m-%d %H:%M:%S') [watchdog] ⚠️ agy-proxy disconnected! Signaling PID ${{TARGET_PID}} to switch to DIRECT mode..."
                        kill -TERM "$TARGET_PID" 2>/dev/null || true
                        exit 0
                    fi
                else
                    consecutive_triggers=0
                fi
            else
                if [ "$proxy_now" -eq 1 ]; then
                    consecutive_triggers=$((consecutive_triggers + 1))
                    if [ "$consecutive_triggers" -ge "$TRIGGER_THRESHOLD" ]; then
                        echo "$(date '+%Y-%m-%d %H:%M:%S') [watchdog] ⚡ agy-proxy detected online! Signaling PID ${{TARGET_PID}} to switch to PROXY mode..."
                        kill -TERM "$TARGET_PID" 2>/dev/null || true
                        exit 0
                    fi
                else
                    consecutive_triggers=0
                fi
            fi

            sleep 2
        done
    ) &
fi

exec "$REAL_LS" "${{FINAL_ARGS[@]}}"
"""
    return script


class LanguageServerPatcher:
    """
    Manages patching, unpatching, status inspection, and process restarting
    for Google Antigravity desktop applications (Electron IDE).
    """

    def __init__(
        self,
        target_path: Optional[str | Path] = None,
        proxy_url: str = DEFAULT_PROXY_URL,
        proxy_host: str = DEFAULT_PROXY_HOST,
        proxy_port: int = DEFAULT_PROXY_PORT,
        wait_timeout: int = DEFAULT_WAIT_TIMEOUT,
        enable_watchdog: bool = True,
    ):
        self.target_path = Path(target_path) if target_path else None
        self.proxy_url = proxy_url.rstrip("/")
        self.proxy_host = proxy_host
        self.proxy_port = proxy_port
        self.wait_timeout = wait_timeout
        self.enable_watchdog = enable_watchdog

    def resolve_target(self) -> Tuple[Optional[Path], Optional[Path]]:
        """
        Resolves the language_server file and its backup (.real) file.
        Returns:
            Tuple[ls_file, real_file]
        """
        from agy_proxy.web_launcher import find_language_server

        candidate: Optional[Path] = None
        if self.target_path:
            p = self.target_path.expanduser().resolve()
            if p.is_file():
                candidate = p
            elif p.is_dir():
                candidate = find_language_server(custom_path=p, interactive=False, persist=False)
        else:
            candidate = find_language_server(interactive=False, persist=False)

        if not candidate:
            return None, None

        if candidate.name.endswith(".real"):
            base_name = candidate.name[:-5]
            ls_file = candidate.parent / base_name
            real_file = candidate
        else:
            ls_file = candidate
            real_file = candidate.parent / f"{candidate.name}.real"

        return ls_file, real_file

    def get_running_pids(self, target_bin: Optional[Path] = None) -> List[int]:
        """Finds running language_server PIDs associated with this binary."""
        pids: List[int] = []
        target_str = str(target_bin.resolve()) if target_bin and target_bin.exists() else None
        current_pid = os.getpid()

        try:
            output = subprocess.check_output(["pgrep", "-f", "language_server"], text=True)
            for line in output.strip().splitlines():
                if not line.strip():
                    continue
                pid = int(line.strip())
                if pid == current_pid:
                    continue

                cmdline_path = Path(f"/proc/{pid}/cmdline")
                cmdline = ""
                if cmdline_path.exists():
                    try:
                        cmdline = cmdline_path.read_text(errors="ignore").replace("\x00", " ")
                    except Exception:
                        pass

                if "patch_language_server" in cmdline or "agy_ls_watchdog" in cmdline:
                    continue

                if target_str:
                    exe_link = Path(f"/proc/{pid}/exe")
                    exe_path = ""
                    if exe_link.exists():
                        try:
                            exe_path = str(exe_link.resolve())
                        except Exception:
                            pass
                    if exe_path and exe_path != target_str and target_str not in cmdline:
                        continue
                    elif not exe_path and target_str not in cmdline:
                        continue

                pids.append(pid)
        except Exception:
            pass

        return pids

    def kill_running_instances(self, target_bin: Optional[Path] = None) -> List[int]:
        """Terminates running language_server instances."""
        pids = self.get_running_pids(target_bin)
        killed = []
        for pid in pids:
            try:
                os.kill(pid, 15)  # SIGTERM
                killed.append(pid)
            except Exception:
                try:
                    os.kill(pid, 9)  # SIGKILL
                    killed.append(pid)
                except Exception:
                    pass
        return killed

    def install(
        self,
        force: bool = False,
        lite_ls: bool = False,
        lite_ls_bin: Optional[str | Path] = None,
        extract_ui: bool = True,
    ) -> Dict[str, Any]:
        """
        Installs either the proxy wrapper script (default) or replaces language_server
        with the pure-Go lite_ls_go drop-in binary (lite_ls=True).
        Backs up the original binary to language_server.real.
        """
        ls_file, real_file = self.resolve_target()
        if not ls_file or not real_file:
            return {
                "success": False,
                "error": "Could not locate Antigravity language_server binary.",
                "ls_file": None,
                "real_file": None,
            }

        bin_dir = ls_file.parent
        marker = lite_ls_marker_path(ls_file)

        # Resolve lite_ls_go source binary up front before touching target files
        source_bin: Optional[Path] = None
        if lite_ls:
            if lite_ls_bin:
                cand = Path(lite_ls_bin).expanduser().resolve()
                if not cand.is_file():
                    return {
                        "success": False,
                        "error": f"lite_ls_go binary not found at: {cand}",
                        "ls_file": ls_file,
                        "real_file": real_file,
                    }
                source_bin = cand
            else:
                from agy_proxy.lite_ls_launcher import download_lite_ls_binary, resolve_lite_ls_binary

                source_bin = resolve_lite_ls_binary() or download_lite_ls_binary()
                if not source_bin or not source_bin.is_file():
                    return {
                        "success": False,
                        "error": "Could not find or download lite_ls_go binary. Build lite_ls/lite_ls_go or pass --lite-ls-bin.",
                        "ls_file": ls_file,
                        "real_file": real_file,
                    }

        # 1. Ensure real binary backup is valid and present
        if real_file.is_file():
            if is_wrapper_script(real_file):
                return {
                    "success": False,
                    "error": f"{real_file.name} appears to be a shell script, not the original binary!",
                    "ls_file": ls_file,
                    "real_file": real_file,
                }
            if is_lite_ls_binary(real_file):
                return {
                    "success": False,
                    "error": f"{real_file.name} appears to be a lite_ls_go binary, not the original binary!",
                    "ls_file": ls_file,
                    "real_file": real_file,
                }
        elif ls_file.is_file():
            if is_wrapper_script(ls_file):
                return {
                    "success": False,
                    "error": f"{ls_file.name} is already a wrapper script, but {real_file.name} is missing!",
                    "ls_file": ls_file,
                    "real_file": real_file,
                }
            if is_lite_ls_binary(ls_file):
                return {
                    "success": False,
                    "error": f"{ls_file.name} is already a lite_ls_go binary, but {real_file.name} is missing!",
                    "ls_file": ls_file,
                    "real_file": real_file,
                }
            # Backup original binary
            try:
                if os.access(bin_dir, os.W_OK) and os.access(ls_file, os.W_OK):
                    shutil.move(str(ls_file), str(real_file))
                    os.chmod(str(real_file), 0o755)
                else:
                    run_privileged_cmd(["mv", str(ls_file), str(real_file)])
                    run_privileged_cmd(["chmod", "+x", str(real_file)])
            except Exception as e:
                return {
                    "success": False,
                    "error": f"Failed to backup original binary: {e}",
                    "ls_file": ls_file,
                    "real_file": real_file,
                }
        else:
            return {
                "success": False,
                "error": f"Neither {ls_file.name} nor {real_file.name} found in {bin_dir}",
                "ls_file": ls_file,
                "real_file": real_file,
            }

        # 2A. Drop-in lite_ls_go binary replacement
        if lite_ls and source_bin is not None:
            tmp_path: Optional[Path] = None
            try:
                if os.access(bin_dir, os.W_OK) and (not ls_file.exists() or os.access(ls_file, os.W_OK)):
                    with tempfile.NamedTemporaryFile(dir=str(bin_dir), prefix=f".{ls_file.name}.", delete=False) as tmp:
                        tmp_path = Path(tmp.name)
                    shutil.copy2(str(source_bin), str(tmp_path))
                    os.chmod(str(tmp_path), 0o755)
                    os.replace(str(tmp_path), str(ls_file))
                    tmp_path = None
                else:
                    run_privileged_cmd(["cp", str(source_bin), str(ls_file)])
                    run_privileged_cmd(["chmod", "755", str(ls_file)])
            except Exception as e:
                return {
                    "success": False,
                    "error": f"Failed to install lite_ls_go binary to {ls_file}: {e}",
                    "ls_file": ls_file,
                    "real_file": real_file,
                }
            finally:
                if tmp_path is not None and tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except Exception:
                        pass

            # Write sidecar marker JSON
            marker_payload = json.dumps(
                {
                    "mode": "lite_ls",
                    "proxy_url": self.proxy_url,
                    "source_binary": str(source_bin),
                    "size": ls_file.stat().st_size,
                },
                indent=2,
            )
            tmp_marker: Optional[Path] = None
            try:
                with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tm:
                    tm.write(marker_payload)
                    tmp_marker = Path(tm.name)
                if os.access(bin_dir, os.W_OK):
                    shutil.copy2(str(tmp_marker), str(marker))
                    os.chmod(str(marker), 0o644)
                else:
                    run_privileged_cmd(["cp", str(tmp_marker), str(marker)])
                    run_privileged_cmd(["chmod", "644", str(marker)])
            except Exception as e:
                logger.warning("Could not write lite_ls marker %s: %s", marker, e)
            finally:
                if tmp_marker is not None and tmp_marker.exists():
                    try:
                        tmp_marker.unlink()
                    except Exception:
                        pass

            # Best-effort Web UI extraction into ~/.config/agy-proxy/web_ui_lite_ls
            ui_dir = Path.home() / ".config" / "agy-proxy" / "web_ui_lite_ls"
            ui_extracted = False
            if extract_ui and not (ui_dir / "main.js").is_file():
                try:
                    res = subprocess.run(
                        [str(source_bin), "--extract-ui", str(real_file), "--ui-dir", str(ui_dir)],
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    ui_extracted = bool(res.returncode == 0 and (ui_dir / "main.js").is_file())
                except Exception as e:
                    logger.debug("Optional web_ui extraction skipped: %s", e)

            return {
                "success": True,
                "status": "installed",
                "mode": "lite_ls",
                "ls_file": ls_file,
                "real_file": real_file,
                "lite_ls_bin": source_bin,
                "proxy_url": self.proxy_url,
                "ui_extracted": ui_extracted,
                "ui_dir": str(ui_dir),
            }

        # 2B. Write wrapper script
        wrapper_content = generate_wrapper_script(
            proxy_url=self.proxy_url,
            proxy_host=self.proxy_host,
            proxy_port=self.proxy_port,
            wait_timeout=self.wait_timeout,
            real_bin_name=real_file.name,
            enable_watchdog=self.enable_watchdog,
        )

        with tempfile.NamedTemporaryFile("w", delete=False) as tmp:
            tmp.write(wrapper_content)
            tmp_path = Path(tmp.name)

        os.chmod(tmp_path, 0o755)

        try:
            if os.access(bin_dir, os.W_OK) and (not ls_file.exists() or os.access(ls_file, os.W_OK)):
                shutil.copy2(str(tmp_path), str(ls_file))
                os.chmod(str(ls_file), 0o755)
            else:
                run_privileged_cmd(["cp", str(tmp_path), str(ls_file)])
                run_privileged_cmd(["chmod", "755", str(ls_file)])
        except Exception as e:
            return {
                "success": False,
                "error": f"Failed to install wrapper script to {ls_file}: {e}",
                "ls_file": ls_file,
                "real_file": real_file,
            }
        finally:
            if tmp_path.exists():
                tmp_path.unlink()

        # Remove leftover lite_ls marker if switching from lite_ls -> wrapper
        if marker.exists():
            try:
                if os.access(bin_dir, os.W_OK):
                    marker.unlink()
                else:
                    run_privileged_cmd(["rm", "-f", str(marker)])
            except Exception as e:
                logger.warning("Could not remove stale lite_ls marker %s: %s", marker, e)

        return {
            "success": True,
            "status": "installed",
            "mode": "wrapper",
            "ls_file": ls_file,
            "real_file": real_file,
            "proxy_url": self.proxy_url,
            "watchdog_enabled": self.enable_watchdog,
        }

    def restore(self) -> Dict[str, Any]:
        """
        Restores the original unpatched binary from language_server.real.
        """
        ls_file, real_file = self.resolve_target()
        if not ls_file or not real_file:
            return {
                "success": False,
                "error": "Could not locate Antigravity language_server paths.",
                "ls_file": None,
                "real_file": None,
            }

        bin_dir = ls_file.parent
        marker = lite_ls_marker_path(ls_file)

        if not real_file.is_file():
            if ls_file.is_file() and is_lite_ls_binary(ls_file):
                return {
                    "success": False,
                    "error": f"{ls_file.name} is a lite_ls_go binary, but backup binary {real_file.name} does not exist!",
                    "ls_file": ls_file,
                    "real_file": real_file,
                }
            if ls_file.is_file() and not is_wrapper_script(ls_file):
                return {
                    "success": True,
                    "status": "already_original",
                    "message": f"{ls_file.name} is already the original binary.",
                    "ls_file": ls_file,
                    "real_file": real_file,
                }
            return {
                "success": False,
                "error": f"Backup binary {real_file.name} does not exist!",
                "ls_file": ls_file,
                "real_file": real_file,
            }

        if is_wrapper_script(real_file):
            return {
                "success": False,
                "error": f"Backup file {real_file.name} is a script, not the original binary!",
                "ls_file": ls_file,
                "real_file": real_file,
            }

        if is_lite_ls_binary(real_file):
            return {
                "success": False,
                "error": f"Backup file {real_file.name} is a lite_ls_go binary, not the original binary!",
                "ls_file": ls_file,
                "real_file": real_file,
            }

        try:
            if os.access(bin_dir, os.W_OK):
                if ls_file.exists():
                    ls_file.unlink()
                shutil.move(str(real_file), str(ls_file))
                os.chmod(str(ls_file), 0o755)
                if marker.exists():
                    marker.unlink()
            else:
                if ls_file.exists():
                    run_privileged_cmd(["rm", "-f", str(ls_file)])
                run_privileged_cmd(["mv", str(real_file), str(ls_file)])
                run_privileged_cmd(["chmod", "755", str(ls_file)])
                if marker.exists():
                    run_privileged_cmd(["rm", "-f", str(marker)])
        except Exception as e:
            return {
                "success": False,
                "error": f"Failed to restore original binary: {e}",
                "ls_file": ls_file,
                "real_file": real_file,
            }

        return {
            "success": True,
            "status": "restored",
            "ls_file": ls_file,
            "real_file": real_file,
        }

    def status(self) -> Dict[str, Any]:
        """
        Inspects the current patching state, proxy reachability, and running processes.
        """
        from agy_proxy.web_launcher import check_proxy_alive

        ls_file, real_file = self.resolve_target()
        ls_exists = ls_file.is_file() if ls_file else False
        real_exists = real_file.is_file() if real_file else False
        is_wrapper = is_wrapper_script(ls_file) if ls_file and ls_exists else False
        is_lite = is_lite_ls_binary(ls_file) if ls_file and ls_exists else False
        patch_mode = "lite_ls" if is_lite else ("wrapper" if is_wrapper else "original")
        is_patched = is_wrapper or is_lite

        running_pids = self.get_running_pids(real_file if real_exists else ls_file)
        proxy_alive = check_proxy_alive(self.proxy_url)

        # Inspect running process commandlines for routing mode
        pid_modes = {}
        for pid in running_pids:
            cmdline_path = Path(f"/proc/{pid}/cmdline")
            mode = "unknown"
            if cmdline_path.exists():
                try:
                    cmdline = cmdline_path.read_text(errors="ignore")
                    if ":8000" in cmdline or "127.0.0.1" in cmdline:
                        mode = "proxy"
                    elif "googleapis.com" in cmdline:
                        mode = "direct"
                except Exception:
                    pass
            pid_modes[pid] = mode

        return {
            "ls_file": ls_file,
            "real_file": real_file,
            "exists": ls_exists or real_exists,
            "is_patched": is_patched,
            "is_lite_ls": is_lite,
            "patch_mode": patch_mode,
            "backup_exists": real_exists,
            "proxy_url": self.proxy_url,
            "proxy_alive": proxy_alive,
            "running_pids": running_pids,
            "pid_modes": pid_modes,
        }


# Convenience Functions
def patch_language_server(
    target_path: Optional[str | Path] = None,
    proxy_url: str = DEFAULT_PROXY_URL,
    wait_timeout: int = DEFAULT_WAIT_TIMEOUT,
    enable_watchdog: bool = True,
    lite_ls: bool = False,
    lite_ls_bin: Optional[str | Path] = None,
    extract_ui: bool = True,
) -> Dict[str, Any]:
    patcher = LanguageServerPatcher(
        target_path=target_path,
        proxy_url=proxy_url,
        wait_timeout=wait_timeout,
        enable_watchdog=enable_watchdog,
    )
    return patcher.install(lite_ls=lite_ls, lite_ls_bin=lite_ls_bin, extract_ui=extract_ui)


def restore_language_server(target_path: Optional[str | Path] = None) -> Dict[str, Any]:
    patcher = LanguageServerPatcher(target_path=target_path)
    return patcher.restore()


def get_patch_status(
    target_path: Optional[str | Path] = None,
    proxy_url: str = DEFAULT_PROXY_URL,
) -> Dict[str, Any]:
    patcher = LanguageServerPatcher(target_path=target_path, proxy_url=proxy_url)
    st = patcher.status()
    try:
        st["ide_settings"] = AntigravityIDESettingsConfigurator(proxy_url=proxy_url).status()
    except Exception:
        pass
    return st


def restart_language_server(target_path: Optional[str | Path] = None) -> List[int]:
    patcher = LanguageServerPatcher(target_path=target_path)
    ls_file, real_file = patcher.resolve_target()
    return patcher.kill_running_instances(real_file if real_file and real_file.exists() else ls_file)


# ==============================================================================
# AutoGuard & Non-Destructive Desktop Launcher
# ==============================================================================

class AutoGuard:
    """
    Auto-Guard supervisor for Antigravity Language Server.
    Prevents patch decay caused by automatic background IDE updates:
    - Inspects binary state.
    - If Google Antigravity updates and replaces language_server with an unpatched binary,
      AutoGuard detects it, backs up the newly updated binary, and seamlessly re-applies the wrapper.
    - Provides background daemon loop or on-demand check/repair.
    """
    PID_FILE = Path(tempfile.gettempdir()) / "agy_autoguard.pid"
    LOG_FILE = Path(tempfile.gettempdir()) / "agy_autoguard.log"

    def __init__(
        self,
        target_path: Optional[str | Path] = None,
        proxy_url: str = DEFAULT_PROXY_URL,
    ):
        self.patcher = LanguageServerPatcher(target_path=target_path, proxy_url=proxy_url)

    def check_and_repair(self, force: bool = False) -> Dict[str, Any]:
        """
        Inspects the binary. If language_server was overwritten by an official IDE update,
        it atomically updates the backup binary and re-wraps it.
        """
        ls_file, real_file = self.patcher.resolve_target()
        if not ls_file or not real_file:
            return {"repaired": False, "reason": "binary_not_found"}

        # If already wrapped, healthy
        if ls_file.is_file() and is_wrapper_script(ls_file):
            return {"repaired": False, "status": "already_wrapped", "ls_file": str(ls_file)}

        # If real_file exists but ls_file is NOT a wrapper script,
        # an IDE update has overwritten the wrapper with a fresh real binary!
        if real_file.is_file() and ls_file.is_file() and not is_wrapper_script(ls_file):
            logger.warning("[AutoGuard] Official Antigravity update detected! Overwriting backup with new binary and re-wrapping...")
            try:
                bin_dir = ls_file.parent
                if os.access(bin_dir, os.W_OK) and os.access(ls_file, os.W_OK):
                    shutil.copy2(str(ls_file), str(real_file))
                else:
                    run_privileged_cmd(["cp", "-f", str(ls_file), str(real_file)])
            except Exception as e:
                return {"repaired": False, "error": f"Failed to backup updated binary: {e}"}

            res = self.patcher.install(force=True)
            return {
                "repaired": res.get("success", False),
                "reason": "ide_update_detected_and_rewrapped",
                "details": res,
            }

        if force and ls_file.is_file():
            res = self.patcher.install(force=True)
            return {"repaired": res.get("success", False), "reason": "force_applied", "details": res}

        return {"repaired": False, "status": "no_action_needed"}

    def is_running(self) -> Tuple[bool, Optional[int]]:
        """Checks whether the AutoGuard background process is running."""
        if not self.PID_FILE.exists():
            return False, None
        try:
            pid = int(self.PID_FILE.read_text().strip())
            os.kill(pid, 0)
            return True, pid
        except (ValueError, OSError):
            try:
                self.PID_FILE.unlink(missing_ok=True)
            except Exception:
                pass
            return False, None

    def start_daemon(self, interval_seconds: int = 10) -> Dict[str, Any]:
        """Starts AutoGuard background loop as a detached daemon process."""
        running, pid = self.is_running()
        if running:
            return {"success": True, "message": f"AutoGuard already running (PID {pid})", "pid": pid}

        cmd = [
            sys.executable,
            "-m", "agy_proxy.cli",
            "patch", "guard", "--loop",
            "--interval", str(interval_seconds),
        ]
        with open(self.LOG_FILE, "a") as log_f:
            proc = subprocess.Popen(
                cmd,
                stdout=log_f,
                stderr=log_f,
                start_new_session=True,
            )
        self.PID_FILE.write_text(str(proc.pid))
        return {"success": True, "message": f"AutoGuard daemon started (PID {proc.pid})", "pid": proc.pid}

    def stop_daemon(self) -> Dict[str, Any]:
        """Stops the AutoGuard background daemon."""
        running, pid = self.is_running()
        if not running or not pid:
            return {"success": True, "message": "AutoGuard daemon is not running"}

        try:
            os.kill(pid, 15)
        except OSError:
            pass
        try:
            self.PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        return {"success": True, "message": f"AutoGuard daemon stopped (PID {pid})"}


class DesktopLauncher:
    """
    Non-destructive launcher wrapper.
    Instead of modifying the language_server binary in /opt/Antigravity,
    this creates user-level desktop overrides (~/.local/share/applications/antigravity.desktop)
    and CLI wrappers (~/.local/bin/antigravity) that inject proxy environment variables:
    CLOUD_CODE_URL, USER_INFO_OVERRIDE_URL, ANTIGRAVITY_VSCODE_HOST.
    Zero binary modification, 100% immune to official Antigravity IDE updates.
    """
    def __init__(self, proxy_url: str = DEFAULT_PROXY_URL):
        self.proxy_url = proxy_url.rstrip("/")

    @staticmethod
    def get_desktop_file_path() -> Path:
        return Path.home() / ".local" / "share" / "applications" / "antigravity.desktop"

    @staticmethod
    def get_cli_wrapper_path() -> Path:
        return Path.home() / ".local" / "bin" / "antigravity"

    @staticmethod
    def get_agy_cli_wrapper_path() -> Path:
        return Path.home() / ".local" / "bin" / "agy-proxy-exec"

    def install(self) -> Dict[str, Any]:
        """Installs the desktop launcher override and ~/.local/bin/antigravity wrapper."""
        results: Dict[str, Any] = {}

        orig_bin = None
        home = Path.home()
        for cand_bin in (
            "/opt/Antigravity IDE/antigravity-ide",
            "/opt/Antigravity IDE/antigravity",
            str(home / "Antigravity IDE" / "Antigravity IDE" / "antigravity-ide"),
            str(home / "Antigravity IDE" / "antigravity-ide"),
            str(home / ".local" / "share" / "Antigravity IDE" / "antigravity-ide"),
            str(home / "Downloads" / "Antigravity IDE" / "Antigravity IDE" / "antigravity-ide"),
            "/opt/Antigravity/antigravity",
        ):
            if Path(cand_bin).is_file():
                orig_bin = cand_bin
                break
        cli_path = self.get_cli_wrapper_path()
        if orig_bin is None:
            for bin_cmd in ("antigravity-ide", "antigravity"):
                which_antigravity = shutil.which(bin_cmd)
                if which_antigravity and Path(which_antigravity).resolve() != cli_path.resolve():
                    orig_bin = which_antigravity
                    break
        if orig_bin is None:
            orig_bin = "/opt/Antigravity/antigravity"

        # 1. CLI wrapper
        cli_path.parent.mkdir(parents=True, exist_ok=True)
        cli_content = f"""#!/usr/bin/env bash
# Antigravity Non-Destructive Proxy Launcher (generated by agy-proxy)
export CLOUD_CODE_URL="{self.proxy_url}"
export USER_INFO_OVERRIDE_URL="{self.proxy_url}/oauth2/v2/userinfo"
export ANTIGRAVITY_VSCODE_HOST=1
export AGY_CLI_DISABLE_SAFETY_FILTERING=1
exec "{orig_bin}" "$@"
"""
        cli_path.write_text(cli_content)
        cli_path.chmod(0o755)
        results["cli_wrapper"] = str(cli_path)

        # 2. Desktop file
        desktop_path = self.get_desktop_file_path()
        desktop_path.parent.mkdir(parents=True, exist_ok=True)
        desktop_content = f"""[Desktop Entry]
Name=Antigravity (agy-proxy)
Comment=Experience liftoff with agy-proxy non-destructive routing
Exec=env CLOUD_CODE_URL={self.proxy_url} USER_INFO_OVERRIDE_URL={self.proxy_url}/oauth2/v2/userinfo ANTIGRAVITY_VSCODE_HOST=1 AGY_CLI_DISABLE_SAFETY_FILTERING=1 "{orig_bin}" %U
Icon=antigravity
Type=Application
StartupNotify=true
StartupWMClass=Antigravity
Categories=Development;IDE;
MimeType=application/x-antigravity-workspace;x-scheme-handler/antigravity;
"""
        desktop_path.write_text(desktop_content)
        results["desktop_file"] = str(desktop_path)

        # 3. agy CLI proxy runner (~/.local/bin/agy-proxy-exec)
        from agy_proxy.web_launcher import find_agy_cli_binary
        agy_real = find_agy_cli_binary()
        if agy_real and agy_real.is_file():
            agy_wrap_path = self.get_agy_cli_wrapper_path()
            agy_wrap_content = f"""#!/usr/bin/env bash
# Antigravity CLI Proxy Runner (generated by agy-proxy)
export CLOUD_CODE_URL="{self.proxy_url}"
unset AICODE_ENDPOINT_URL 2>/dev/null || true
export USER_INFO_OVERRIDE_URL="{self.proxy_url}/oauth2/v2/userinfo"
export ANTIGRAVITY_VSCODE_HOST=1
export ANTIGRAVITY_CLI_TELEMETRY=0
export AGY_CLI_DISABLE_SAFETY_FILTERING=1
exec "{agy_real}" "$@"
"""
            agy_wrap_path.parent.mkdir(parents=True, exist_ok=True)
            agy_wrap_path.write_text(agy_wrap_content)
            agy_wrap_path.chmod(0o755)
            results["agy_cli_wrapper"] = str(agy_wrap_path)

        results["success"] = True
        return results

    def uninstall(self) -> Dict[str, Any]:
        """Removes the desktop launcher override and ~/.local/bin/antigravity wrapper."""
        removed = []
        cli_path = self.get_cli_wrapper_path()
        if cli_path.exists():
            cli_path.unlink()
            removed.append(str(cli_path))

        desktop_path = self.get_desktop_file_path()
        if desktop_path.exists():
            desktop_path.unlink()
            removed.append(str(desktop_path))

        agy_wrap_path = self.get_agy_cli_wrapper_path()
        if agy_wrap_path.exists():
            agy_wrap_path.unlink()
            removed.append(str(agy_wrap_path))

        return {"success": True, "removed": removed}

    def status(self) -> Dict[str, Any]:
        cli_path = self.get_cli_wrapper_path()
        desktop_path = self.get_desktop_file_path()
        agy_wrap_path = self.get_agy_cli_wrapper_path()
        return {
            "cli_wrapper_installed": cli_path.exists(),
            "cli_wrapper_path": str(cli_path),
            "desktop_file_installed": desktop_path.exists(),
            "desktop_file_path": str(desktop_path),
            "agy_cli_wrapper_installed": agy_wrap_path.exists(),
            "agy_cli_wrapper_path": str(agy_wrap_path),
            "proxy_url": self.proxy_url,
        }


class WindowsDllProxy:
    """
    Windows support helper for non-destructive proxying (inspired by yuaotian/antigravity-proxy).
    Provides PowerShell launcher generation and version.dll hook guidance.
    """
    @staticmethod
    def get_candidate_paths() -> List[Path]:
        candidates = []
        localappdata = os.environ.get("LOCALAPPDATA")
        if localappdata:
            candidates.append(Path(localappdata) / "Programs" / "Antigravity")
        programfiles = os.environ.get("ProgramFiles")
        if programfiles:
            candidates.append(Path(programfiles) / "Antigravity")
        return candidates

    @staticmethod
    def generate_powershell_launcher(proxy_url: str = DEFAULT_PROXY_URL) -> str:
        return f"""# Antigravity Non-Destructive Windows Launcher (agy-proxy)
$env:CLOUD_CODE_URL = "{proxy_url}"
$env:USER_INFO_OVERRIDE_URL = "{proxy_url}/oauth2/v2/userinfo"
$env:ANTIGRAVITY_VSCODE_HOST = "1"
$antigravityExe = "$env:LOCALAPPDATA\\Programs\\Antigravity\\Antigravity.exe"
if (Test-Path $antigravityExe) {{
    Start-Process $antigravityExe -ArgumentList $args
}} else {{
    Write-Error "Antigravity.exe not found at $antigravityExe"
}}
"""


class AntigravityIDESettingsConfigurator:
    """
    Zero-Patch configurator for Antigravity IDE v2.6+ (`User/settings.json`).
    Writes native IDE extension settings (`jetski.cloudCodeUrl` and `antigravity.serverArgs`)
    so the Electron IDE and `agy --hub` route through agy-proxy without touching any binary files.
    """

    APP_DIRS = ("Antigravity IDE", "Antigravity", "Code")

    def __init__(
        self,
        proxy_url: str = DEFAULT_PROXY_URL,
        settings_path: Optional[str | Path] = None,
    ):
        self.proxy_url = proxy_url.rstrip("/")
        self.settings_path = Path(settings_path).expanduser() if settings_path else None

    @classmethod
    def get_candidate_settings_paths(cls) -> List[Path]:
        system = platform.system()
        home = Path.home()
        paths: List[Path] = []
        if system == "Windows":
            appdata = os.environ.get("APPDATA")
            if appdata:
                for app_dir in cls.APP_DIRS:
                    paths.append(Path(appdata) / app_dir / "User" / "settings.json")
        elif system == "Darwin":
            for app_dir in cls.APP_DIRS:
                paths.append(home / "Library" / "Application Support" / app_dir / "User" / "settings.json")
        else:
            for app_dir in cls.APP_DIRS:
                paths.append(home / ".config" / app_dir / "User" / "settings.json")
        return paths

    def resolve_settings_path(self) -> Path:
        if self.settings_path:
            return self.settings_path
        candidates = self.get_candidate_settings_paths()
        for cand in candidates:
            if cand.is_file():
                return cand
        for cand in candidates:
            if cand.parent.parent.exists():
                return cand
        return candidates[0] if candidates else (Path.home() / ".config" / "Antigravity IDE" / "User" / "settings.json")

    @staticmethod
    def _strip_injected_server_args(args: Any) -> List[str]:
        if not isinstance(args, list):
            return []
        cleaned: List[str] = []
        skip_next = False
        for item in args:
            if skip_next:
                skip_next = False
                continue
            s = str(item)
            if s in ("--cloud_code_endpoint", "--api_server_url"):
                skip_next = True
                continue
            if s.startswith("--cloud_code_endpoint=") or s.startswith("--api_server_url="):
                continue
            cleaned.append(s)
        return cleaned

    @staticmethod
    def _read_settings_json(path: Path) -> Dict[str, Any]:
        if not path.is_file():
            return {}
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            # Handle VS Code JSONC full-line // comments gracefully
            filtered_lines = [line for line in raw.splitlines() if not line.lstrip().startswith("//")]
            data = json.loads("\n".join(filtered_lines))
        if not isinstance(data, dict):
            raise ValueError(f"Expected JSON object in {path}")
        return data

    @staticmethod
    def _write_settings_json(path: Path, data: Dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", dir=str(path.parent), delete=False, encoding="utf-8", suffix=".tmp"
        ) as tmp:
            json.dump(data, tmp, indent=4, ensure_ascii=False)
            tmp.write("\n")
            tmp_name = tmp.name
        os.replace(tmp_name, path)

    def apply(self) -> Dict[str, Any]:
        target = self.resolve_settings_path()
        bak_path = target.with_name(f"{target.name}.agy_proxy_bak")
        try:
            if target.is_file() and not bak_path.exists():
                shutil.copy2(target, bak_path)
            data = self._read_settings_json(target)
            data["jetski.cloudCodeUrl"] = self.proxy_url
            cleaned_args = self._strip_injected_server_args(data.get("antigravity.serverArgs"))
            cleaned_args.append(f"--cloud_code_endpoint={self.proxy_url}")
            cleaned_args.append(f"--api_server_url={self.proxy_url}")
            data["antigravity.serverArgs"] = cleaned_args
            self._write_settings_json(target, data)
            return {
                "success": True,
                "status": "applied",
                "settings_file": str(target),
                "proxy_url": self.proxy_url,
                "backup_file": str(bak_path) if bak_path.exists() else None,
            }
        except Exception as e:
            return {
                "success": False,
                "error": str(e),
                "settings_file": str(target),
            }

    def restore(self) -> Dict[str, Any]:
        target = self.resolve_settings_path()
        bak_path = target.with_name(f"{target.name}.agy_proxy_bak")
        try:
            if not target.is_file():
                return {
                    "success": True,
                    "status": "not_found",
                    "settings_file": str(target),
                }
            data = self._read_settings_json(target)
            changed = False
            if "jetski.cloudCodeUrl" in data:
                del data["jetski.cloudCodeUrl"]
                changed = True
            if "antigravity.serverArgs" in data:
                cleaned = self._strip_injected_server_args(data.get("antigravity.serverArgs"))
                if cleaned:
                    data["antigravity.serverArgs"] = cleaned
                else:
                    del data["antigravity.serverArgs"]
                changed = True
            if changed:
                self._write_settings_json(target, data)
            if bak_path.is_file():
                try:
                    bak_path.unlink()
                except Exception:
                    pass
            return {
                "success": True,
                "status": "restored",
                "changed": changed,
                "settings_file": str(target),
            }
        except Exception as e:
            return {
                "success": False,
                "error": str(e),
                "settings_file": str(target),
            }

    def status(self) -> Dict[str, Any]:
        target = self.resolve_settings_path()
        bak_path = target.with_name(f"{target.name}.agy_proxy_bak")
        exists = target.is_file()
        jetski_url = None
        server_args: List[str] = []
        configured = False
        parse_error = None
        if exists:
            try:
                data = self._read_settings_json(target)
                jetski_url = data.get("jetski.cloudCodeUrl")
                raw_args = data.get("antigravity.serverArgs")
                if isinstance(raw_args, list):
                    server_args = [str(x) for x in raw_args]
                has_cc_flag = any(
                    a == f"--cloud_code_endpoint={self.proxy_url}"
                    or (isinstance(jetski_url, str) and jetski_url.rstrip("/") == self.proxy_url)
                    for a in ([""] + server_args)
                )
                configured = (
                    isinstance(jetski_url, str) and jetski_url.rstrip("/") == self.proxy_url
                ) or (f"--cloud_code_endpoint={self.proxy_url}" in server_args)
            except Exception as e:
                parse_error = str(e)

        return {
            "settings_file": str(target),
            "exists": exists,
            "configured": configured,
            "jetski_cloud_code_url": jetski_url,
            "antigravity_server_args": server_args,
            "backup_exists": bak_path.is_file(),
            "proxy_url": self.proxy_url,
            "error": parse_error,
        }



"""
Lite LS (No-Electron, Zero Telemetry) Subprocess Launcher.
Launches the standalone Go binary (``lite_ls/lite_ls_go``).
"""

from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger("agy_proxy.lite_ls_launcher")

DEFAULT_LITE_LS_PORT = 45901
DEFAULT_PROXY_URL = "http://127.0.0.1:8000"
CONFIG_DIR = Path.home() / ".config" / "agy-proxy"
LITE_LS_BIN_DIR = CONFIG_DIR / "bin"
LITE_LS_GITHUB_REPO = "kqlio67/agy-proxy"
LOG_FILE = CONFIG_DIR / "lite_ls.log"
PID_FILE = CONFIG_DIR / "lite_ls.pid"
REPO_ROOT = Path(__file__).resolve().parent.parent
GO_BINARY = REPO_ROOT / "lite_ls" / ("lite_ls_go.exe" if os.name == "nt" else "lite_ls_go")


def _lite_ls_binary_name() -> str:
    return "lite_ls_go.exe" if os.name == "nt" else "lite_ls_go"


def _lite_ls_release_asset_name() -> Optional[str]:
    sys_name = platform.system().lower()
    mach = platform.machine().lower()
    if sys_name == "linux":
        if mach in ("x86_64", "amd64"):
            return "lite-ls-go-linux-amd64.tar.gz"
        if mach in ("aarch64", "arm64"):
            return "lite-ls-go-linux-arm64.tar.gz"
    elif sys_name == "darwin":
        if mach in ("arm64", "aarch64"):
            return "lite-ls-go-darwin-arm64.tar.gz"
    elif sys_name == "windows":
        if mach in ("amd64", "x86_64"):
            return "lite-ls-go-windows-amd64.zip"
    return None


def resolve_lite_ls_binary() -> Optional[Path]:
    """Return the first executable lite_ls_go binary (repo build, then downloaded cache)."""
    bname = _lite_ls_binary_name()
    for cand in (REPO_ROOT / "lite_ls" / bname, LITE_LS_BIN_DIR / bname):
        if cand.is_file() and (os.name == "nt" or os.access(cand, os.X_OK)):
            return cand
    return None


def download_lite_ls_binary(
    dest_dir: Optional[Path] = None,
    repo: str = LITE_LS_GITHUB_REPO,
    timeout: float = 15.0,
) -> Optional[Path]:
    """Download our own lite_ls_go binary from GitHub Releases into dest_dir."""
    asset_name = _lite_ls_release_asset_name()
    if not asset_name:
        logger.warning("No prebuilt lite_ls_go release asset for platform %s/%s", platform.system(), platform.machine())
        return None
    target_dir = Path(dest_dir) if dest_dir else LITE_LS_BIN_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        req = urllib.request.Request(
            api_url,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "agy-proxy"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            release = json.loads(resp.read().decode("utf-8"))
        dl_url = None
        for asset in release.get("assets") or []:
            if asset.get("name") == asset_name and asset.get("browser_download_url"):
                dl_url = asset["browser_download_url"]
                break
        if not dl_url:
            logger.warning("Release asset %s not found in %s", asset_name, api_url)
            return None

        suffix = ".zip" if asset_name.endswith(".zip") else ".tar.gz"
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp_fh:
            tmp_path = Path(tmp_fh.name)
        try:
            dl_req = urllib.request.Request(dl_url, headers={"User-Agent": "agy-proxy"})
            with urllib.request.urlopen(dl_req, timeout=max(timeout, 60.0)) as dl_resp, open(tmp_path, "wb") as out_fh:
                shutil.copyfileobj(dl_resp, out_fh)

            bname = _lite_ls_binary_name()
            out_path = target_dir / bname
            if suffix == ".zip":
                with zipfile.ZipFile(tmp_path) as zf:
                    member = next((n for n in zf.namelist() if Path(n).name in (bname, "lite_ls_go", "lite_ls_go.exe")), None)
                    if not member:
                        return None
                    with zf.open(member) as src, open(out_path, "wb") as dst:
                        shutil.copyfileobj(src, dst)
            else:
                with tarfile.open(tmp_path, "r:gz") as tf:
                    member = next((m for m in tf.getmembers() if m.isfile() and Path(m.name).name in (bname, "lite_ls_go", "lite_ls_go.exe")), None)
                    if not member:
                        return None
                    src = tf.extractfile(member)
                    if src is None:
                        return None
                    with src, open(out_path, "wb") as dst:
                        shutil.copyfileobj(src, dst)

            if os.name != "nt":
                os.chmod(out_path, 0o755)
            logger.info("Downloaded lite_ls_go to %s", out_path)
            return out_path
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except Exception:
                pass
    except Exception as exc:
        logger.warning("Failed to download lite_ls_go from %s: %s", repo, exc)
        return None


def _pid_file_for_port(port: int) -> Path:
    if int(port) == DEFAULT_LITE_LS_PORT:
        return PID_FILE
    return CONFIG_DIR / f"lite_ls_{int(port)}.pid"


def _read_pid(port: int) -> Optional[int]:
    pf = _pid_file_for_port(port)
    try:
        raw = pf.read_text(encoding="utf-8").strip()
        if raw.isdigit():
            return int(raw)
    except Exception:
        pass
    return None


def _write_pid(port: int, pid: int) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        _pid_file_for_port(port).write_text(f"{int(pid)}\n", encoding="utf-8")
    except Exception as e:
        logger.debug("Failed to write lite_ls PID file: %s", e)


def _clear_pid(port: int) -> None:
    try:
        pf = _pid_file_for_port(port)
        if pf.exists():
            pf.unlink()
    except Exception:
        pass


def _is_pid_running(pid: Optional[int]) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _probe_healthz(port: int, timeout: float = 0.8) -> Optional[Dict[str, Any]]:
    url = f"http://127.0.0.1:{int(port)}/healthz"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, dict) and data.get("ok"):
                    return data
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        pass
    return None


def get_lite_ls_status(port: int = DEFAULT_LITE_LS_PORT) -> Dict[str, Any]:
    """Check /healthz and tracked PID for lite_ls on the given port."""
    port = int(port)
    pid = _read_pid(port)
    pid_alive = _is_pid_running(pid)
    if pid is not None and not pid_alive:
        _clear_pid(port)
        pid = None

    health = _probe_healthz(port)
    running = health is not None

    bin_path = resolve_lite_ls_binary()
    ui_bundle_exists = (CONFIG_DIR / "web_ui_lite_ls" / "index.html").is_file() or (
        CONFIG_DIR / "web_ui" / "index.html"
    ).is_file()
    return {
        "running": running,
        "url": f"http://127.0.0.1:{port}/",
        "port": port,
        "pid": pid if running or pid_alive else None,
        "version": health.get("version") if health else None,
        "proxy_url": health.get("proxyUrl") if health else None,
        "uptime_sec": health.get("uptimeSec") if health else None,
        "trajectories": health.get("trajectories") if health else None,
        "fresh_history": bool(health.get("freshHistory")) if health and "freshHistory" in health else None,
        "ui_bundle_exists": ui_bundle_exists,
        "go_binary_exists": bin_path is not None,
        "go_binary_path": str(bin_path or GO_BINARY),
    }


def fetch_lite_ls_ui(ui_dir: Optional[Path] = None, force: bool = False) -> Dict[str, Any]:
    """Download only the embedded web_ui ZIP (~16 MB via HTTP Range) using lite_ls_go --fetch-ui."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    bin_path = resolve_lite_ls_binary() or download_lite_ls_binary()
    if bin_path is None:
        return {
            "ok": False,
            "error": (
                f"lite_ls_go binary not found at {GO_BINARY} and could not be downloaded from "
                f"https://github.com/{LITE_LS_GITHUB_REPO}/releases."
            ),
        }
    target_dir = Path(ui_dir) if ui_dir else (CONFIG_DIR / "web_ui_lite_ls")
    if not force and (target_dir / "index.html").is_file():
        return {
            "ok": True,
            "already_exists": True,
            "ui_dir": str(target_dir),
            "output": f"Web UI bundle already exists at {target_dir}",
        }
    try:
        proc = subprocess.run(
            [str(bin_path), "--fetch-ui", "--ui-dir", str(target_dir)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode != 0:
            return {"ok": False, "ui_dir": str(target_dir), "error": out or f"Exit code {proc.returncode}"}
        return {"ok": True, "ui_dir": str(target_dir), "output": out}
    except Exception as e:
        return {"ok": False, "ui_dir": str(target_dir), "error": str(e)}


def start_lite_ls(
    port: int = DEFAULT_LITE_LS_PORT,
    proxy_url: str = DEFAULT_PROXY_URL,
    restart: bool = False,
    workspace: str | None = None,
    backend: str = "auto",
    api_key: str | None = None,
    browser: str | None = None,
    fetch_ui: bool = False,
    fresh_history: bool = False,
) -> Dict[str, Any]:
    """
    Launch ``lite_ls_go`` as a detached subprocess logging to
    ``~/.config/agy-proxy/lite_ls.log`` and wait briefly (up to 5s) for /healthz.
    """
    port = int(port)
    if restart:
        stop_lite_ls(port=port)
    else:
        current = get_lite_ls_status(port=port)
        if current["running"]:
            current["ok"] = True
            current["already_running"] = True
            return current

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    bin_path = resolve_lite_ls_binary()
    if bin_path is None:
        bin_path = download_lite_ls_binary()
    if bin_path is None:
        st = get_lite_ls_status(port=port)
        st["ok"] = False
        st["error"] = (
            f"lite_ls_go binary not found at {GO_BINARY} and could not be downloaded from "
            f"https://github.com/{LITE_LS_GITHUB_REPO}/releases. "
            "Build locally with: cd lite_ls && go build -ldflags=\"-s -w\" -o lite_ls_go ."
        )
        return st

    cmd = [
        str(bin_path),
        "--port",
        str(port),
        "--proxy-url",
        str(proxy_url),
    ]
    label = "lite_ls_go"
    if workspace:
        cmd.extend(["--workspace", str(workspace)])
    if fresh_history:
        cmd.append("--fresh-history")

    # Optionally fetch only the web_ui ZIP (~16 MB via HTTP Range) when requested and missing.
    target_ui_dir = CONFIG_DIR / "web_ui_lite_ls"
    if fetch_ui and not (target_ui_dir / "index.html").is_file() and not (CONFIG_DIR / "web_ui" / "index.html").is_file():
        try:
            logger.info("Fetching official Antigravity web_ui (~16 MB via HTTP Range)...")
            subprocess.run(
                [str(bin_path), "--fetch-ui", "--ui-dir", str(target_ui_dir)],
                check=False,
                timeout=120,
            )
        except Exception as e:
            logger.warning("Failed to fetch web_ui via --fetch-ui: %s", e)

    # If no extracted web_ui exists, attach --ui-dir ONLY when the user explicitly configured
    # an Antigravity language_server path (never silently scan unrelated installs).
    if not (CONFIG_DIR / "web_ui_lite_ls" / "index.html").is_file() and not (CONFIG_DIR / "web_ui" / "index.html").is_file():
        try:
            from agy_proxy.config import get_configured_ls_path
            explicit_ls = os.environ.get("ANTIGRAVITY_LS_PATH") or get_configured_ls_path()
            if explicit_ls and Path(explicit_ls).is_file():
                cmd.extend(["--ui-dir", str(explicit_ls)])
        except Exception:
            pass

    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")
    effective_key = api_key or env.get("AGY_PROXY_API_KEY") or env.get("PROXY_API_KEY")
    if effective_key:
        env["LITE_LS_PROXY_KEY"] = effective_key
    if browser is not None:
        env["AGY_BROWSER"] = str(browser)
    # Standalone browser mode must not inherit Electron's strict UI bootstrap lock.
    env.pop("AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP", None)
    env.pop("ANTIGRAVITY_SERVER_CSRF_TOKEN", None)
    if fresh_history:
        env["LITE_LS_FRESH_HISTORY"] = "1"
    else:
        env.pop("LITE_LS_FRESH_HISTORY", None)

    try:
        log_fh = open(LOG_FILE, "ab")
    except Exception as e:
        return {
            **get_lite_ls_status(port=port),
            "ok": False,
            "error": f"Failed to open log file {LOG_FILE}: {e}",
        }

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
    except Exception as e:
        log_fh.close()
        return {
            **get_lite_ls_status(port=port),
            "ok": False,
            "error": f"Failed to spawn {label}: {e}",
        }
    finally:
        try:
            log_fh.close()
        except Exception:
            pass

    _write_pid(port, proc.pid)

    deadline = time.time() + 5.0
    while time.time() < deadline:
        if proc.poll() is not None:
            _clear_pid(port)
            st = get_lite_ls_status(port=port)
            st["ok"] = False
            st["error"] = f"{label} exited early (code {proc.returncode}). Check {LOG_FILE}"
            return st
        health = _probe_healthz(port, timeout=0.5)
        if health is not None:
            st = get_lite_ls_status(port=port)
            st["ok"] = True
            return st
        time.sleep(0.2)

    st = get_lite_ls_status(port=port)
    st["ok"] = bool(st["running"])
    if not st["running"]:
        st["error"] = f"{label} did not respond on /healthz within 5s. Check {LOG_FILE}"
    return st


def stop_lite_ls(port: int = DEFAULT_LITE_LS_PORT) -> Dict[str, Any]:
    """Cleanly stop lite_ls via PID file (SIGTERM -> SIGKILL fallback)."""
    port = int(port)
    pid = _read_pid(port)
    stopped = False

    if pid and _is_pid_running(pid):
        try:
            os.kill(pid, signal.SIGTERM)
            deadline = time.time() + 2.5
            while time.time() < deadline:
                if not _is_pid_running(pid):
                    stopped = True
                    break
                time.sleep(0.1)
            if not stopped and _is_pid_running(pid):
                os.kill(pid, signal.SIGKILL)
                time.sleep(0.2)
                stopped = not _is_pid_running(pid)
        except ProcessLookupError:
            stopped = True
        except Exception as e:
            logger.debug("Error stopping lite_ls (pid=%s): %s", pid, e)
            return {"ok": False, "stopped": False, "pid": pid, "port": port, "error": str(e)}

    _clear_pid(port)
    return {"ok": True, "stopped": stopped, "pid": pid, "port": port}

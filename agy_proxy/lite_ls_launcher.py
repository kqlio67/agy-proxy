"""
Lite LS (No-Electron, Zero Telemetry) Subprocess Launcher.
Manages the standalone ``lite_ls.server`` process alongside agy-proxy.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger("agy_proxy.lite_ls_launcher")

DEFAULT_LITE_LS_PORT = 45901
DEFAULT_PROXY_URL = "http://127.0.0.1:8000"
CONFIG_DIR = Path.home() / ".config" / "agy-proxy"
LOG_FILE = CONFIG_DIR / "lite_ls.log"
PID_FILE = CONFIG_DIR / "lite_ls.pid"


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

    return {
        "running": running,
        "url": f"http://127.0.0.1:{port}/",
        "port": port,
        "pid": pid if running or pid_alive else None,
        "version": health.get("version") if health else None,
        "proxy_url": health.get("proxyUrl") if health else None,
        "uptime_sec": health.get("uptimeSec") if health else None,
        "trajectories": health.get("trajectories") if health else None,
    }


def start_lite_ls(
    port: int = DEFAULT_LITE_LS_PORT,
    proxy_url: str = DEFAULT_PROXY_URL,
    restart: bool = False,
    workspace: str | None = None,
) -> Dict[str, Any]:
    """
    Launch ``lite_ls.server`` as a detached subprocess logging to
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
    cmd = [
        sys.executable,
        "-m",
        "lite_ls.server",
        "--port",
        str(port),
        "--proxy-url",
        str(proxy_url),
        "--write-discovery",
    ]
    if workspace:
        cmd.extend(["--workspace", str(workspace)])

    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")
    # Standalone browser mode must not inherit Electron's strict UI bootstrap lock.
    env.pop("AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP", None)
    env.pop("ANTIGRAVITY_SERVER_CSRF_TOKEN", None)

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
            "error": f"Failed to spawn lite_ls.server: {e}",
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
            st["error"] = f"lite_ls.server exited early (code {proc.returncode}). Check {LOG_FILE}"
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
        st["error"] = f"lite_ls.server did not respond on /healthz within 5s. Check {LOG_FILE}"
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

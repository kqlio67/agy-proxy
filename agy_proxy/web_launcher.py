"""
Antigravity Web Mode Launcher.
Launches the official Antigravity language_server in standalone HTTPS Web mode,
bypassing the heavy Electron GUI process and saving RAM.
Automatically connects to agy-proxy for multi-account pooling and quota failover.
"""

import io
import json
import logging
import os
import platform
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import uuid
import webbrowser
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import psutil
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from agy_proxy.config import (
    get_configured_editor_path,
    get_configured_ls_path,
    set_configured_editor_path,
    set_configured_ls_path,
)

logger = logging.getLogger("agy_proxy.web_launcher")
console = Console()

DEFAULT_WEB_PORT = 44741
DEFAULT_PROXY_PORT = 8000
DEFAULT_PROXY_URL = f"http://127.0.0.1:{DEFAULT_PROXY_PORT}"
DEFAULT_IDE_VERSION = "2.43.1"
DEFAULT_BUNDLE_DIR = Path.home() / ".config" / "agy-proxy" / "web_ui"
DEFAULT_BIN_DIR = Path.home() / ".config" / "agy-proxy" / "bin"

# ─── Auto-download URLs for the Antigravity Hub standalone binary ────────────
#   Platform key → (download_url, archive_type)
#   archive_type: "tar.gz" → extract language_server from tar; "exe" → copy directly
_BUILD_TAG = "2.43.1-4643048328658944"
_BASE_URL = f"https://storage.googleapis.com/antigravity-public/antigravity-hub/{_BUILD_TAG}"
RELEASES_API_URL = "https://antigravity-hub-auto-updater-974169037036.us-central1.run.app/releases"
CLI_MANIFEST_BASE_URL = "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests"
_CLI_PLATFORM_MAP: Dict[str, str] = {
    "linux-x64": "linux_amd64",
    "linux-arm": "linux_arm64",
    "darwin-arm": "darwin_arm64",
    "darwin-x64": "darwin_amd64",
    "windows-x64": "windows_amd64",
    "windows-arm": "windows_arm64",
}


def fetch_latest_hub_release(timeout: float = 3.0) -> Optional[dict]:
    """
    Fetches the latest official Antigravity Hub release metadata from Google's Cloud Run auto-updater.
    Returns dict with 'version' and 'execution_id', e.g. {'version': '2.26.0', 'execution_id': '6546645232517120'}.
    """
    try:
        import json
        req = urllib.request.Request(
            RELEASES_API_URL,
            headers={"User-Agent": "Antigravity-AutoUpdater/2.0"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, list) and data:
                    latest = data[0]
                    if "version" in latest and "execution_id" in latest:
                        return latest
    except Exception as e:
        logger.debug(f"Failed to fetch dynamic hub release: {e}")
    return None


def get_hub_build_tag(fetch_dynamic: bool = True) -> str:
    """Gets the latest build tag dynamically, falling back to static _BUILD_TAG."""
    if fetch_dynamic:
        rel = fetch_latest_hub_release()
        if rel:
            return f"{rel['version']}-{rel['execution_id']}"
    return _BUILD_TAG


def get_download_urls(build_tag: Optional[str] = None) -> Dict[str, tuple]:
    """Builds platform download URLs for a given build tag."""
    tag = build_tag or _BUILD_TAG
    base = f"https://storage.googleapis.com/antigravity-public/antigravity-hub/{tag}"
    return {
        "linux-x64":    (f"{base}/linux-x64/Antigravity.tar.gz", "tar.gz"),
        "linux-arm":    (f"{base}/linux-arm/Antigravity.tar.gz", "tar.gz"),
        "darwin-arm":   (f"{base}/darwin-arm/Antigravity.dmg",   "dmg"),
        "darwin-x64":   (f"{base}/darwin-x64/Antigravity.dmg",   "dmg"),
        "windows-x64":  (f"{base}/windows-x64/Antigravity-x64.exe", "exe"),
        "windows-arm":  (f"{base}/windows-arm/Antigravity-arm64.exe", "exe"),
    }


DOWNLOAD_URLS: Dict[str, tuple] = get_download_urls()

KNOWN_CANDIDATE_DIRS = [
    # Auto-downloaded binary (highest priority after explicit paths)
    str(DEFAULT_BIN_DIR),
    # Linux (Desktop App & Hub)
    "/opt/Antigravity/resources/bin",
    "/opt/Antigravity",
    "/opt/antigravity/resources/bin",
    "/opt/antigravity",
    os.path.expanduser("~/Antigravity/Antigravity-x64/resources/bin"),
    os.path.expanduser("~/Antigravity/Antigravity-x64"),
    os.path.expanduser("~/Antigravity/resources/bin"),
    os.path.expanduser("~/Antigravity"),
    os.path.expanduser("~/.local/share/Antigravity/resources/bin"),
    os.path.expanduser("~/.local/share/Antigravity"),
    os.path.expanduser("~/.local/share/antigravity/resources/bin"),
    os.path.expanduser("~/.local/share/antigravity"),
    "/usr/lib/antigravity/resources/bin",
    "/usr/lib/antigravity",
    "/usr/share/antigravity",
    # Linux (Dedicated Antigravity IDE)
    "/opt/Antigravity IDE/resources/app/extensions/antigravity/bin",
    "/opt/Antigravity IDE",
    "/opt/antigravity-ide/resources/app/extensions/antigravity/bin",
    "/opt/antigravity-ide",
    os.path.expanduser("~/.local/share/Antigravity IDE/resources/app/extensions/antigravity/bin"),
    os.path.expanduser("~/.local/share/Antigravity IDE"),
    os.path.expanduser("~/Downloads/Antigravity IDE/Antigravity IDE/resources/app/extensions/antigravity/bin"),
    os.path.expanduser("~/Downloads/Antigravity IDE/Antigravity IDE"),
    os.path.expanduser("~/Downloads/Antigravity IDE"),
    os.path.expanduser("~/Downloads/Antigravity app"),
    # macOS (Desktop App & Hub)
    "/Applications/Antigravity.app/Contents/Resources/bin",
    "/Applications/Antigravity.app/Contents/Resources/app/resources/bin",
    "/Applications/Antigravity.app",
    os.path.expanduser("~/Applications/Antigravity.app/Contents/Resources/bin"),
    os.path.expanduser("~/Applications/Antigravity.app"),
    # macOS (Dedicated Antigravity IDE)
    "/Applications/Antigravity IDE.app/Contents/Resources/app/extensions/antigravity/bin",
    "/Applications/Antigravity IDE.app",
    os.path.expanduser("~/Applications/Antigravity IDE.app/Contents/Resources/app/extensions/antigravity/bin"),
    os.path.expanduser("~/Applications/Antigravity IDE.app"),
    # Windows (Desktop App & Hub)
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Antigravity\resources\bin"),
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Antigravity"),
    os.path.expandvars(r"%LOCALAPPDATA%\Antigravity\resources\bin"),
    os.path.expandvars(r"%LOCALAPPDATA%\Antigravity"),
    os.path.expandvars(r"%APPDATA%\Antigravity\resources\bin"),
    os.path.expandvars(r"%APPDATA%\Antigravity"),
    os.path.expandvars(r"%PROGRAMFILES%\Antigravity\resources\bin"),
    os.path.expandvars(r"%PROGRAMFILES%\Antigravity"),
    os.path.expandvars(r"%PROGRAMFILES(X86)%\Antigravity\resources\bin"),
    os.path.expandvars(r"%PROGRAMFILES(X86)%\Antigravity"),
    # Windows (Dedicated Antigravity IDE)
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Antigravity IDE\resources\app\extensions\antigravity\bin"),
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Antigravity IDE"),
    os.path.expandvars(r"%LOCALAPPDATA%\Antigravity IDE\resources\app\extensions\antigravity\bin"),
    os.path.expandvars(r"%LOCALAPPDATA%\Antigravity IDE"),
    os.path.expandvars(r"%PROGRAMFILES%\Antigravity IDE\resources\app\extensions\antigravity\bin"),
    os.path.expandvars(r"%PROGRAMFILES%\Antigravity IDE"),
    os.path.expandvars(r"%PROGRAMFILES(X86)%\Antigravity IDE\resources\app\extensions\antigravity\bin"),
    os.path.expandvars(r"%PROGRAMFILES(X86)%\Antigravity IDE"),
]

KNOWN_BIN_NAMES = [
    # Universal / Desktop App (Linux & macOS)
    "language_server",
    # Windows Desktop App
    "language_server.exe",
    # Linux Dedicated IDE (x64, arm / arm64)
    "language_server_linux_x64",
    "language_server_linux_arm",
    "language_server_linux_arm64",
    # macOS Dedicated IDE (Apple Silicon & Intel)
    "language_server_macos_arm",
    "language_server_macos_x64",
    "language_server_darwin_arm64",
    "language_server_darwin_x64",
    # Windows Dedicated IDE (x64 & arm)
    "language_server_windows_x64.exe",
    "language_server_windows_arm.exe",
]

KNOWN_SUBPATHS = [
    "resources/bin",
    "resources/app/extensions/antigravity/bin",
    "Contents/Resources/bin",
    "Contents/Resources/app/resources/bin",
    "Contents/Resources/app/extensions/antigravity/bin",
    "Antigravity IDE/resources/app/extensions/antigravity/bin",
    "Antigravity IDE.app/Contents/Resources/app/extensions/antigravity/bin",
    "Antigravity.app/Contents/Resources/bin",
    "bin",
]


def is_binary_executable(candidate: Path) -> bool:
    """Verifies that candidate path is a valid existing executable file."""
    if not candidate.is_file():
        return False
    if sys.platform == "win32":
        return candidate.suffix.lower() in (".exe", ".cmd", ".bat") or os.access(candidate, os.X_OK)
    return os.access(candidate, os.X_OK) or candidate.name.startswith("language_server")


def search_dir_for_language_server(directory: Path) -> Optional[Path]:
    """
    Searches an installation or editor directory for language_server binary.
    Checks direct filenames, known subpaths, and performs a bounded recursive search.
    """
    if not directory.is_dir():
        return None

    # 1. Direct match in directory
    for bname in KNOWN_BIN_NAMES:
        candidate = directory / bname
        if is_binary_executable(candidate):
            return candidate
        real = directory / f"{bname}.real"
        if is_binary_executable(real):
            return real

    # 2. Known subpaths within directory
    for sub in KNOWN_SUBPATHS:
        cand_sub = directory / sub
        if cand_sub.is_dir():
            for bname in KNOWN_BIN_NAMES:
                candidate = cand_sub / bname
                if is_binary_executable(candidate):
                    return candidate
                real = cand_sub / f"{bname}.real"
                if is_binary_executable(real):
                    return real

    # 3. Recursive search up to depth 6
    try:
        dir_depth = len(directory.resolve().parts)
        for root, dirs, files in os.walk(directory):
            cur_depth = len(Path(root).parts) - dir_depth
            if cur_depth > 6:
                dirs.clear()
                continue
            for f in files:
                fname = f[:-5] if f.endswith(".real") else f
                if fname in KNOWN_BIN_NAMES or (fname.startswith("language_server") and not fname.endswith((".log", ".txt", ".md", ".py", ".sh", ".json", ".yml", ".png"))):
                    candidate = Path(root) / f
                    if is_binary_executable(candidate):
                        return candidate
    except Exception as e:
        logger.debug(f"Error during recursive search in {directory}: {e}")

    return None


def detect_platform_key() -> Optional[str]:
    """
    Returns a platform key matching DOWNLOAD_URLS keys:
      linux-x64 | linux-arm | darwin-arm | darwin-x64 | windows-x64 | windows-arm
    Returns None for unsupported platforms.
    """
    system = platform.system().lower()
    machine = platform.machine().lower()
    # Normalize machine names
    if machine in ("x86_64", "amd64"):
        arch = "x64"
    elif machine in ("aarch64", "arm64", "armv8l"):
        arch = "arm"
    elif machine.startswith("arm"):
        arch = "arm"
    else:
        arch = machine

    if system == "linux":
        return f"linux-{arch}"
    elif system == "darwin":
        return f"darwin-{arch}"
    elif system == "windows":
        return f"windows-{arch}"
    return None


def _find_7z() -> Optional[str]:
    """Finds 7z / p7zip executable across Linux, macOS, and Windows."""
    for c in ("7z", "7za", "7zr"):
        found = shutil.which(c)
        if found:
            return found
    if sys.platform == "win32":
        for p in (
            r"C:\Program Files\7-Zip\7z.exe",
            r"C:\Program Files (x86)\7-Zip\7z.exe",
        ):
            if os.path.isfile(p):
                return p
    return None


def patch_webm_encoder(binary_path: Optional[Path | str] = None) -> bool:
    """
    Checks if resources/bin/webm_encoder (or candidate binary) exists and patches
    Google's internal GRTE dynamic loader interpreter (/usr/grte/v5/lib64/ld-linux-x86-64.so.2)
    to standard Linux interpreter (/lib64/ld-linux-x86-64.so.2).
    This fixes 'cannot execute: required file not found' on generic Linux distros.
    """
    candidates: list[Path] = []
    if binary_path:
        p = Path(binary_path)
        candidates.append(p if p.name == "webm_encoder" else p / "webm_encoder")
        if p.is_file():
            candidates.append(p.parent / "webm_encoder")
            candidates.append(p.parent.parent / "resources" / "bin" / "webm_encoder")

    # Also search common paths
    candidates.extend([
        Path.home() / ".gemini" / "antigravity" / "bin" / "webm_encoder",
        DEFAULT_BIN_DIR / "webm_encoder",
        Path.home() / "Antigravity" / "Antigravity-x64" / "resources" / "bin" / "webm_encoder",
        Path("/opt/Antigravity/resources/bin/webm_encoder"),
        Path("/opt/antigravity/resources/bin/webm_encoder"),
    ])

    old_interp = b"/usr/grte/v5/lib64/ld-linux-x86-64.so.2\x00"
    new_interp = b"/lib64/ld-linux-x86-64.so.2\x00"

    patched_any = False
    seen = set()
    for cand in candidates:
        try:
            cand = cand.resolve()
            if cand in seen or not cand.is_file():
                continue
            seen.add(cand)

            with open(cand, "rb") as f:
                data = bytearray(f.read())

            idx = data.find(old_interp)
            if idx != -1:
                replacement = new_interp + b"\x00" * (len(old_interp) - len(new_interp))
                data[idx : idx + len(old_interp)] = replacement
                with open(cand, "wb") as f:
                    f.write(data)
                try:
                    os.chmod(cand, 0o755)
                except Exception:
                    pass
                logger.info(f"Successfully patched webm_encoder GRTE interpreter to standard glibc: {cand}")
                patched_any = True
        except Exception as e:
            logger.debug(f"Failed to inspect/patch webm_encoder at {cand}: {e}")

    return patched_any


def _extract_language_server_from_tar(archive_path: Path, dest_dir: Path) -> Optional[Path]:
    """
    Extracts the language_server binary from a .tar.gz archive produced by the
    Antigravity Hub release pipeline.
    Searches for files matching KNOWN_BIN_NAMES inside the archive.
    """
    dest_file: Optional[Path] = None
    try:
        with tarfile.open(archive_path, "r:gz") as tar:
            for member in tar.getmembers():
                bname = os.path.basename(member.name)
                # Strip .real suffix for matching
                clean_bname = bname[:-5] if bname.endswith(".real") else bname
                if clean_bname in KNOWN_BIN_NAMES or clean_bname == "language_server":
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest_file = dest_dir / "language_server"
                    f_in = tar.extractfile(member)
                    if f_in is not None:
                        with open(dest_file, "wb") as f_out:
                            shutil.copyfileobj(f_in, f_out)
                        os.chmod(dest_file, 0o755)
                        logger.info(f"Extracted language_server → {dest_file}")
                elif clean_bname == "webm_encoder":
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    encoder_file = dest_dir / "webm_encoder"
                    f_in = tar.extractfile(member)
                    if f_in is not None:
                        with open(encoder_file, "wb") as f_out:
                            shutil.copyfileobj(f_in, f_out)
                        os.chmod(encoder_file, 0o755)
                        patch_webm_encoder(encoder_file)
                        logger.info(f"Extracted and patched webm_encoder → {encoder_file}")
    except Exception as e:
        logger.warning(f"Failed to extract language_server from tar: {e}")
    return dest_file


def _extract_language_server_from_dmg(archive_path: Path, dest_dir: Path) -> Optional[Path]:
    """
    Extracts language_server from a macOS .dmg file.
    Supports 7z (cross-platform on Linux, macOS, Windows) and native macOS hdiutil.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_file = dest_dir / "language_server"

    # 1. Cross-platform extraction with 7z
    seven_zip = _find_7z()
    if seven_zip:
        try:
            with tempfile.TemporaryDirectory() as td:
                cmd = [seven_zip, "e", "-y", "-r", f"-o{td}", str(archive_path), "*language_server*"]
                res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if res.returncode == 0:
                    for f in Path(td).glob("*language_server*"):
                        if f.is_file() and not f.name.endswith((".txt", ".md", ".json", ".log")):
                            shutil.copy2(f, dest_file)
                            os.chmod(dest_file, 0o755)
                            logger.info(f"Extracted language_server from DMG via 7z → {dest_file}")
                            return dest_file
        except Exception as e:
            logger.debug(f"7z DMG extraction failed: {e}")

    # 2. Native macOS hdiutil mounting (macOS only)
    if sys.platform == "darwin" and shutil.which("hdiutil"):
        try:
            with tempfile.TemporaryDirectory() as mnt:
                attach_cmd = ["hdiutil", "attach", "-nobrowse", "-readonly", "-mountpoint", mnt, str(archive_path)]
                res = subprocess.run(attach_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if res.returncode == 0:
                    try:
                        found = search_dir_for_language_server(Path(mnt))
                        if found and found.is_file():
                            shutil.copy2(found, dest_file)
                            os.chmod(dest_file, 0o755)
                            logger.info(f"Extracted language_server from DMG via hdiutil → {dest_file}")
                            return dest_file
                    finally:
                        subprocess.run(["hdiutil", "detach", mnt, "-force"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            logger.debug(f"hdiutil DMG extraction failed: {e}")

    return None


def _extract_language_server_from_exe(archive_path: Path, dest_dir: Path) -> Optional[Path]:
    """
    Extracts language_server.exe from a Windows NSIS installer .exe file.
    NSIS installers contain an inner app-*.7z archive containing resources/bin/language_server.exe.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_file = dest_dir / "language_server.exe"

    seven_zip = _find_7z()
    if seven_zip:
        try:
            with tempfile.TemporaryDirectory() as td:
                tpath = Path(td)
                sub_dir = tpath / "sub"
                sub_dir.mkdir(parents=True, exist_ok=True)

                # Step 1: Extract inner .7z archive from NSIS installer
                cmd1 = [seven_zip, "e", "-y", "-r", f"-o{sub_dir}", str(archive_path), "*.7z"]
                subprocess.run(cmd1, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

                inner_7z = list(sub_dir.glob("*.7z"))
                if inner_7z:
                    # Step 2: Extract language_server.exe from inner .7z
                    cmd2 = [seven_zip, "e", "-y", "-r", f"-o{td}", str(inner_7z[0]), "*language_server*"]
                    subprocess.run(cmd2, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                else:
                    # Direct attempt
                    cmd_direct = [seven_zip, "e", "-y", "-r", f"-o{td}", str(archive_path), "*language_server*"]
                    subprocess.run(cmd_direct, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

                for f in tpath.glob("*language_server*.exe"):
                    shutil.copy2(f, dest_file)
                    os.chmod(dest_file, 0o755)
                    logger.info(f"Extracted language_server.exe via 7z → {dest_file}")
                    return dest_file
        except Exception as e:
            logger.debug(f"7z EXE extraction failed: {e}")

    return None


def download_language_server(
    dest_dir: Optional[Path] = None,
    interactive: bool = True,
    platform_key: Optional[str] = None,
) -> Optional[Path]:
    """
    Downloads the Antigravity Hub standalone binary for the current platform.

    Downloads to dest_dir (default: ~/.config/agy-proxy/bin/).
    Returns the path to the extracted language_server binary, or None on failure.

    Supports:
      - Linux (.tar.gz): extracted via pure Python tarfile
      - macOS (.dmg): extracted via 7z or native hdiutil
      - Windows (.exe): extracted via 7z from NSIS installer container
    """
    dest_dir = dest_dir or DEFAULT_BIN_DIR
    pkey = platform_key or detect_platform_key()

    if pkey is None:
        console.print("[bold red]❌ Unsupported platform. Cannot auto-download Antigravity Hub.[/bold red]")
        return None

    if pkey not in DOWNLOAD_URLS:
        console.print(f"[bold red]❌ No download URL for platform: {pkey}[/bold red]")
        return None

    url, archive_type = DOWNLOAD_URLS[pkey]

    # Ask user confirmation when interactive
    if interactive and sys.stdin and sys.stdin.isatty():
        console.print("\n[bold yellow]📦 Antigravity language_server not found on this system.[/bold yellow]")
        console.print(f"   Platform detected: [bold cyan]{pkey}[/bold cyan]")
        console.print(f"   Download URL: [dim]{url}[/dim]")
        ls_target_name = "language_server.exe" if archive_type == "exe" else "language_server"
        console.print(f"   Install target: [bold cyan]{dest_dir / ls_target_name}[/bold cyan]")
        try:
            answer = input("\nDownload and install automatically? [Y/n]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return None
        if answer not in ("", "y", "yes"):
            console.print("[dim]Download skipped.[/dim]")
            return None

    dest_dir.mkdir(parents=True, exist_ok=True)
    ls_name = "language_server.exe" if archive_type == "exe" else "language_server"
    final_path = dest_dir / ls_name

    # 1. Fast path for Linux: direct download of pre-built unsigned ELF without archive overhead
    if pkey in ("linux-x64", "linux-arm"):
        tag = get_hub_build_tag()
        arch_suffix = "x64" if pkey == "linux-x64" else "arm64"
        direct_url = f"https://storage.googleapis.com/antigravity-public/antigravity-hub/{tag}/unsigned/language_server-linux-{arch_suffix}"
        try:
            console.print(f"[bold green]⬇️  Downloading standalone language_server binary directly ({pkey})...[/bold green]")
            with tempfile.NamedTemporaryFile(suffix=".tmp", delete=False) as tmp_file:
                direct_tmp = Path(tmp_file.name)
            _download_with_progress(direct_url, direct_tmp)
            if direct_tmp.exists() and direct_tmp.stat().st_size > 50 * 1024 * 1024:
                shutil.move(str(direct_tmp), str(final_path))
                os.chmod(final_path, 0o755)
                console.print(f"[bold green]✅ Antigravity language_server installed directly:[/bold green] [cyan]{final_path}[/cyan]")
                return final_path
            else:
                if direct_tmp.exists():
                    direct_tmp.unlink()
        except Exception as direct_err:
            logger.debug(f"Direct unsigned download failed, falling back to full archive: {direct_err}")

    console.print(f"[bold green]⬇️  Downloading Antigravity Hub archive ({pkey})...[/bold green]")

    try:
        with tempfile.NamedTemporaryFile(
            suffix=f".{archive_type}" if archive_type != "tar.gz" else ".tar.gz",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)

        _download_with_progress(url, tmp_path)

        console.print(f"[bold cyan]📦 Extracting language_server from {archive_type}...[/bold cyan]")
        if archive_type == "tar.gz":
            result = _extract_language_server_from_tar(tmp_path, dest_dir)
            if result is None:
                console.print("[bold red]❌ Could not find language_server binary inside the .tar.gz archive.[/bold red]")
                return None
            final_path = result
        elif archive_type == "dmg":
            result = _extract_language_server_from_dmg(tmp_path, dest_dir)
            if result is None:
                console.print("[bold red]❌ Could not extract language_server from DMG archive.[/bold red]")
                if not _find_7z() and sys.platform != "darwin":
                    console.print("[dim]Hint: Install 7-Zip (`sudo apt install p7zip-full` on Linux) to unpack DMG files directly.[/dim]")
                return None
            final_path = result
        elif archive_type == "exe":
            result = _extract_language_server_from_exe(tmp_path, dest_dir)
            if result is None:
                console.print("[bold red]❌ Could not extract language_server.exe from Windows installer.[/bold red]")
                if not _find_7z():
                    console.print("[dim]Hint: Install 7-Zip (`sudo apt install p7zip-full` on Linux or 7-Zip on Windows) to extract NSIS archives.[/dim]")
                return None
            final_path = result
        else:
            shutil.move(str(tmp_path), str(final_path))
            os.chmod(final_path, 0o755)

        # Clean up temp file if it still exists
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass

        console.print(f"[bold green]✅ Antigravity language_server installed:[/bold green] [cyan]{final_path}[/cyan]")
        return final_path

    except Exception as e:
        console.print(f"[bold red]❌ Download failed: {e}[/bold red]")
        logger.exception("download_language_server error")
        return None


def fetch_latest_cli_release(
    platform_key: Optional[str] = None,
    timeout: float = 5.0,
) -> Optional[dict]:
    """
    Fetches the latest official Antigravity CLI (`agy`) release manifest from Google's
    Cloud Run auto-updater (`antigravity-cli-auto-updater`).
    Returns dict with 'version', 'url', and optional 'sha512'/'sha256'.
    """
    pkey = platform_key or detect_platform_key()
    manifest_key = _CLI_PLATFORM_MAP.get(pkey or "")
    if not manifest_key:
        return None
    manifest_url = f"{CLI_MANIFEST_BASE_URL}/{manifest_key}.json"
    try:
        import json
        req = urllib.request.Request(
            manifest_url,
            headers={"User-Agent": "Antigravity-AutoUpdater/2.0"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, dict) and data.get("version") and data.get("url"):
                    return data
    except Exception as e:
        logger.debug(f"Failed to fetch dynamic agy CLI release manifest: {e}")
    return None


def _extract_agy_from_archive(archive_path: Path, dest_dir: Path) -> Optional[Path]:
    """Safely extracts the `agy` (or `agy.exe`) binary from a .tar.gz or .zip archive."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    name_lower = archive_path.name.lower()
    if name_lower.endswith(".zip"):
        import zipfile
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                bname = Path(info.filename).name
                if bname.lower() in ("agy", "agy.exe"):
                    target = dest_dir / bname
                    tmp_out = dest_dir / f".{bname}.tmp.{os.getpid()}"
                    with zf.open(info) as src, open(tmp_out, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    os.chmod(tmp_out, 0o755)
                    os.replace(tmp_out, target)
                    return target
        return None

    with tarfile.open(archive_path, "r:*") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            bname = Path(member.name).name
            if bname.lower() in ("agy", "agy.exe"):
                src = tf.extractfile(member)
                if src is None:
                    continue
                target = dest_dir / bname
                tmp_out = dest_dir / f".{bname}.tmp.{os.getpid()}"
                with src, open(tmp_out, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                os.chmod(tmp_out, 0o755)
                os.replace(tmp_out, target)
                return target
    return None


def download_agy_cli(
    dest_dir: Optional[Path] = None,
    interactive: bool = True,
    platform_key: Optional[str] = None,
) -> Optional[Path]:
    """
    Downloads the standalone Antigravity CLI (`agy`) binary from Google's official
    `antigravity-cli-auto-updater` manifest (without Electron/Chromium overhead),
    verifies its SHA-512/SHA-256 checksum, and installs it into dest_dir
    (default: ~/.gemini/bin/ so both agy-proxy and Antigravity IDE v2.9.0 share it).
    """
    import hashlib

    dest_dir = Path(dest_dir) if dest_dir else (Path.home() / ".gemini" / "bin")
    pkey = platform_key or detect_platform_key()
    if pkey not in _CLI_PLATFORM_MAP:
        console.print(f"[bold red]❌ Unsupported platform for agy CLI download: {pkey}[/bold red]")
        return None

    manifest = fetch_latest_cli_release(platform_key=pkey)
    if not manifest:
        console.print("[bold red]❌ Could not fetch Antigravity CLI release manifest.[/bold red]")
        return None

    version = str(manifest["version"])
    url = str(manifest["url"])
    expected_sha512 = str(manifest.get("sha512") or "").strip().lower()
    expected_sha256 = str(manifest.get("sha256") or "").strip().lower()
    bin_name = "agy.exe" if pkey.startswith("windows-") else "agy"

    if interactive and sys.stdin and sys.stdin.isatty():
        console.print(f"\n[bold yellow]📦 Antigravity CLI (`agy` v{version}) not found on this system.[/bold yellow]")
        console.print(f"   Platform detected: [bold cyan]{pkey}[/bold cyan]")
        console.print(f"   Download URL: [dim]{url}[/dim]")
        console.print(f"   Install target: [bold cyan]{dest_dir / bin_name}[/bold cyan]")
        try:
            answer = input("\nDownload and install automatically? [Y/n]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return None
        if answer not in ("", "y", "yes"):
            console.print("[dim]Download skipped.[/dim]")
            return None

    suffix = ".zip" if url.lower().endswith(".zip") else ".tar.gz"
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp_file:
            tmp_path = Path(tmp_file.name)

        console.print(f"[bold green]⬇️  Downloading Antigravity CLI v{version} ({pkey})...[/bold green]")
        _download_with_progress(url, tmp_path)

        if expected_sha512 or expected_sha256:
            algo = "sha512" if expected_sha512 else "sha256"
            expected = expected_sha512 or expected_sha256
            h = hashlib.new(algo)
            with open(tmp_path, "rb") as f:
                for chunk in iter(lambda: f.read(65536), b""):
                    h.update(chunk)
            actual = h.hexdigest().lower()
            if actual != expected:
                console.print(f"[bold red]❌ Checksum mismatch ({algo}) for agy CLI archive![/bold red]")
                logger.error("download_agy_cli %s mismatch: expected=%s actual=%s", algo, expected, actual)
                return None

        console.print("[bold cyan]📦 Extracting agy binary...[/bold cyan]")
        extracted = _extract_agy_from_archive(tmp_path, dest_dir)
        if not extracted or not extracted.is_file():
            console.print("[bold red]❌ Could not locate `agy` binary inside downloaded archive.[/bold red]")
            return None

        console.print(f"[bold green]✅ Antigravity CLI v{version} installed:[/bold green] [cyan]{extracted}[/cyan]")
        return extracted
    except Exception as e:
        console.print(f"[bold red]❌ agy CLI download failed: {e}[/bold red]")
        logger.exception("download_agy_cli error")
        return None
    finally:
        if tmp_path and tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass


def _download_with_progress(url: str, dest: Path) -> None:
    """
    Downloads a file from url to dest, showing a Rich progress bar.
    Falls back to silent download if Rich progress is unavailable.
    """
    try:
        from rich.progress import Progress, DownloadColumn, TransferSpeedColumn, TimeRemainingColumn, BarColumn, TextColumn
        with urllib.request.urlopen(url) as response:
            total = int(response.headers.get("Content-Length", 0))
            with Progress(
                TextColumn("[bold cyan]{task.description}"),
                BarColumn(),
                DownloadColumn(),
                TransferSpeedColumn(),
                TimeRemainingColumn(),
            ) as progress:
                task = progress.add_task("Downloading...", total=total or None)
                with open(dest, "wb") as f:
                    while True:
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)
                        progress.advance(task, len(chunk))
    except ImportError:
        # Fallback: silent download
        urllib.request.urlretrieve(url, str(dest))


def discover_candidate_language_servers() -> list[Path]:
    """
    Scans known installation directories, ~/Antigravity/Antigravity-x64-*, and PATH
    for existing language_server binaries without modifying user configuration.
    """
    found: list[Path] = []
    seen: set[str] = set()

    def _add(cand: Optional[Path]) -> None:
        if not cand:
            return
        try:
            resolved = cand.resolve()
        except Exception:
            return
        if not resolved.is_file():
            return
        key = str(resolved)
        if key not in seen:
            seen.add(key)
            found.append(resolved)

    try:
        user_agy = Path.home() / "Antigravity"
        if user_agy.is_dir():
            versioned_dirs = sorted(
                user_agy.glob("Antigravity-x64-*"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for vdir in versioned_dirs:
                _add(search_dir_for_language_server(vdir))
    except Exception:
        pass

    for d_str in KNOWN_CANDIDATE_DIRS:
        if not d_str or "%" in d_str:
            continue
        try:
            d = Path(d_str).expanduser().resolve()
            if not d.exists():
                continue
            if d.is_file() and d.name.startswith("language_server"):
                _add(d)
            elif d.is_dir():
                _add(search_dir_for_language_server(d))
        except Exception:
            continue

    for bname in ("language_server", "language_server.exe"):
        which_ls = shutil.which(bname)
        if which_ls:
            _add(Path(which_ls))

    return found


def find_language_server(
    custom_path: Optional[str | Path] = None,
    interactive: bool = False,
    persist: bool = True,
) -> Optional[Path]:
    """
    Locates the Antigravity language_server binary across platforms (Linux, macOS, Windows).
    Search hierarchy:
      1. Custom path (CLI argument / function param), file or directory
      2. Environment variables (ANTIGRAVITY_LS_PATH, ANTIGRAVITY_EDITOR_PATH, etc.)
      3. Persistent user config (~/.config/agy-proxy/config.json)
      4. Interactive prompt when interactive=True and running in a TTY:
         lists detected local installations as numbered choices or accepts a custom path.
         Never auto-downloads Google's binary.
      5. Non-interactive fallback: first detected local installation or None.
    """
    # 1. Custom path if explicitly provided
    if custom_path:
        p = Path(custom_path).expanduser().resolve()
        if p.is_file():
            if persist:
                try:
                    set_configured_ls_path(str(p))
                except Exception:
                    pass
            return p
        if p.is_dir():
            found = search_dir_for_language_server(p)
            if found:
                if persist:
                    try:
                        set_configured_editor_path(str(p))
                        set_configured_ls_path(str(found))
                    except Exception:
                        pass
                return found

    # 2. Environment variables
    for env_var in ("ANTIGRAVITY_LS_PATH", "ANTIGRAVITY_EDITOR_PATH", "ANTIGRAVITY_FILE", "ANTIGRAVITY_BIN_DIR", "ANTIGRAVITY_PATH"):
        env_val = os.environ.get(env_var)
        if env_val:
            p = Path(env_val).expanduser().resolve()
            if p.is_file():
                return p
            if p.is_dir():
                found = search_dir_for_language_server(p)
                if found:
                    return found

    # 3. Persistent user configuration (always respect user's explicit saved choice)
    try:
        cfg_ls = get_configured_ls_path()
        if cfg_ls:
            p_cfg = Path(cfg_ls).resolve()
            if p_cfg.is_file():
                return p_cfg
        cfg_ed = get_configured_editor_path()
        if cfg_ed and Path(cfg_ed).is_dir():
            found = search_dir_for_language_server(Path(cfg_ed))
            if found:
                return found
    except Exception:
        pass

    # 4. Discover local installations without silently choosing one in interactive mode
    candidates = discover_candidate_language_servers()

    if interactive and sys.stdin and sys.stdin.isatty():
        if candidates:
            console.print("\n[bold yellow]Select your Antigravity language_server binary:[/bold yellow]")
            for idx, cand in enumerate(candidates, start=1):
                console.print(f"  [bold cyan][{idx}][/bold cyan] {cand}")
            prompt_text = "Select a number, enter a custom path to your Antigravity folder or language_server binary, or press Enter to skip: "
        else:
            console.print("[bold yellow]No local Antigravity installation was selected or found.[/bold yellow]")
            console.print("[dim]Download official Antigravity from https://antigravity.google/download[/dim]")
            prompt_text = "Enter path to Antigravity directory or language_server binary (or press Enter to skip): "

        try:
            user_input = input(prompt_text).strip()
        except (EOFError, KeyboardInterrupt):
            return None

        if not user_input:
            return None

        if candidates and user_input.isdigit():
            choice = int(user_input)
            if 1 <= choice <= len(candidates):
                selected = candidates[choice - 1]
                if persist:
                    try:
                        set_configured_ls_path(str(selected))
                    except Exception:
                        pass
                console.print(f"[bold green]✓ Selected and saved binary:[/bold green] [cyan]{selected}[/cyan]")
                return selected

        clean_input = user_input.strip("'\"")
        resolved = find_language_server(custom_path=clean_input, interactive=False, persist=persist)
        if resolved:
            console.print(f"[bold green]✓ Found and saved binary:[/bold green] [cyan]{resolved}[/cyan]")
            return resolved
        console.print(f"[bold red]❌ Could not locate valid language_server in:[/bold red] {clean_input}")
        return None

    # 5. Non-interactive fallback: return first discovered local binary (never auto-download Google binaries)
    if candidates:
        return candidates[0]
    return None


def resolve_real_language_server(ls_path: Path | str) -> Path:
    """
    If ls_path points to an agy-proxy shell wrapper script (installed by `agy-proxy patch`),
    resolves it to the underlying original binary (`language_server.real`).
    Web UI / standalone launcher should always invoke the real binary directly rather than
    going through the Desktop IDE wrapper script and its watchdog.
    """
    p = Path(ls_path)
    try:
        from agy_proxy.patcher import is_lite_ls_binary, is_wrapper_script

        if is_wrapper_script(p) or is_lite_ls_binary(p):
            real_cand = p.parent / f"{p.name}.real"
            if real_cand.is_file() and not is_wrapper_script(real_cand) and not is_lite_ls_binary(real_cand):
                logger.info(f"Resolved patched binary {p} → real binary {real_cand}")
                return real_cand
    except Exception:
        pass
    return p


def find_agy_cli_binary(custom_path: Optional[str | Path] = None) -> Optional[Path]:
    """
    Locates the Antigravity CLI v2+ (`agy`) binary capable of running `--hub` Web Hub mode.
    Checks custom_path, AGY_CLI_BIN env var, ~/.gemini/bin/agy, ~/.gemini/antigravity-cli/agy, and PATH.
    """
    bin_names = ["agy.exe", "agy"] if sys.platform == "win32" else ["agy"]

    def _check_path(candidate: Path) -> Optional[Path]:
        try:
            if candidate.is_file() and candidate.name.lower() in ("agy", "agy.exe"):
                if is_binary_executable(candidate):
                    return candidate.resolve()
            elif candidate.is_dir():
                for bn in bin_names:
                    sub = candidate / bn
                    if sub.is_file() and is_binary_executable(sub):
                        return sub.resolve()
        except Exception:
            pass
        return None

    if custom_path:
        res = _check_path(Path(custom_path).expanduser())
        if res:
            return res

    env_bin = os.environ.get("AGY_CLI_BIN")
    if env_bin:
        res = _check_path(Path(env_bin).expanduser())
        if res:
            return res

    home = Path.home()
    candidates = [
        home / ".gemini" / "bin" / bn for bn in bin_names
    ] + [
        home / ".gemini" / "antigravity-cli" / bn for bn in bin_names
    ] + [
        home / ".local" / "bin" / bn for bn in bin_names
    ] + [
        DEFAULT_BIN_DIR / bn for bn in bin_names
    ]
    found_candidates: List[tuple[int, float, Path]] = []
    seen_resolved: set[Path] = set()
    for idx, cand in enumerate(candidates):
        res = _check_path(cand)
        if res and res not in seen_resolved:
            seen_resolved.add(res)
            try:
                mtime = res.stat().st_mtime
            except OSError:
                mtime = 0.0
            found_candidates.append((idx, mtime, res))
    if found_candidates:
        # Prefer the most recently updated binary (whether updated via IDE auto-updater
        # in ~/.gemini/bin/agy or via `agy update` in ~/.local/bin/agy); tie-break by priority order.
        found_candidates.sort(key=lambda item: (-item[1], item[0]))
        return found_candidates[0][2]

    which_agy = shutil.which("agy")
    if which_agy:
        res = _check_path(Path(which_agy))
        if res:
            return res
    return None


def get_agy_cli_version(bin_path: Optional[str | Path] = None) -> Optional[str]:
    """Retrieves the version string of the agy CLI binary (e.g. '1.5.5')."""
    resolved = Path(bin_path) if bin_path else find_agy_cli_binary()
    if not resolved or not resolved.is_file():
        return None
    try:
        proc = subprocess.run(
            [str(resolved), "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=2.5,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip().splitlines()[0].strip()
    except Exception:
        pass
    return None


def is_port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    """Checks if a local TCP port is already open/listening, accounting for socket reuse."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.settimeout(0.5)
            return s.connect_ex((host, port)) == 0
    except Exception:
        return False


def get_running_instances() -> Dict[str, Any]:
    """
    Inspects running system processes for:
    - Electron Antigravity GUI processes
    - Language server processes (identifying standalone web vs IDE mode)
    """
    my_pid = os.getpid()
    electron_pids: List[int] = []
    electron_details: List[Dict[str, Any]] = []
    ls_pids: List[int] = []
    ls_details: List[Dict[str, Any]] = []

    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            pid = p.info.get("pid")
            if not pid or pid == my_pid:
                continue
            cmd = p.info.get("cmdline") or []
            cmd_str = " ".join(cmd)
            name = (p.info.get("name") or "").lower()

            # Check for language_server or agy --hub
            bin_name = os.path.basename(cmd[0]).lower() if cmd else ""
            is_ls = (
                "language_server" in name
                or "language-server" in name
                or any("language_server" in os.path.basename(arg) for arg in cmd)
            )
            is_hub = (
                bin_name in ("agy", "agy.exe")
                and "--hub" in cmd
            )

            # Ignore proxy itself (unless it's language_server or agy --hub)
            if not is_ls and not is_hub and ("agy_proxy" in cmd_str or "agy-proxy" in cmd_str or "test_web_launcher" in cmd_str):
                continue

            # Check for Electron Antigravity
            is_electron = False
            if (
                name in ("antigravity", "antigravity-ide")
                or bin_name in ("antigravity", "antigravity-ide")
            ) and "language_server" not in cmd_str and not is_hub:
                is_electron = True
            elif (
                "/opt/antigravity/antigravity" in cmd_str.lower()
                or "/opt/antigravity ide/antigravity" in cmd_str.lower()
            ) and "language_server" not in cmd_str and not is_hub:
                is_electron = True

            if is_electron:
                electron_pids.append(pid)
                electron_details.append({"pid": pid, "cmd": cmd_str[:120]})
                continue

            # Check for agy --hub
            if is_hub:
                hub_port = None
                hub_scheme = "http"
                for i, arg in enumerate(cmd):
                    if arg in ("--hub-port", "--https_server_port", "--http_server_port") and i + 1 < len(cmd):
                        try:
                            val = int(cmd[i + 1])
                            if val > 0:
                                hub_port = val
                                if arg == "--https_server_port":
                                    hub_scheme = "https"
                                elif arg == "--http_server_port":
                                    hub_scheme = "http"
                        except ValueError:
                            pass
                    elif arg.startswith(("--hub-port=", "--https_server_port=", "--http_server_port=")):
                        try:
                            k, v = arg.split("=", 1)
                            val = int(v)
                            if val > 0:
                                hub_port = val
                                if k == "--https_server_port":
                                    hub_scheme = "https"
                                elif k == "--http_server_port":
                                    hub_scheme = "http"
                        except ValueError:
                            pass
                ls_pids.append(pid)
                ls_details.append({
                    "pid": pid,
                    "standalone": True,
                    "hub_mode": True,
                    "web_port": hub_port,
                    "web_scheme": hub_scheme,
                    "cmd": cmd_str[:160],
                })
                continue

            # Check for language_server
            if is_ls:
                is_standalone = "--standalone" in cmd
                https_port = None
                http_port = None
                for i, arg in enumerate(cmd):
                    if arg == "--https_server_port" and i + 1 < len(cmd):
                        try:
                            val = int(cmd[i + 1])
                            if val > 0:
                                https_port = val
                        except ValueError:
                            pass
                    elif arg.startswith("--https_server_port="):
                        try:
                            val = int(arg.split("=", 1)[1])
                            if val > 0:
                                https_port = val
                        except ValueError:
                            pass
                    elif arg == "--http_server_port" and i + 1 < len(cmd):
                        try:
                            val = int(cmd[i + 1])
                            if val > 0:
                                http_port = val
                        except ValueError:
                            pass
                    elif arg.startswith("--http_server_port="):
                        try:
                            val = int(arg.split("=", 1)[1])
                            if val > 0:
                                http_port = val
                        except ValueError:
                            pass

                if https_port:
                    web_port = https_port
                    web_scheme = "https"
                elif http_port:
                    web_port = http_port
                    web_scheme = "http"
                else:
                    web_port = None
                    web_scheme = "http"

                ls_pids.append(pid)
                ls_details.append({
                    "pid": pid,
                    "standalone": is_standalone,
                    "hub_mode": False,
                    "web_port": web_port,
                    "web_scheme": web_scheme,
                    "cmd": cmd_str[:160],
                })
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass

    return {
        "electron_running": len(electron_pids) > 0,
        "electron_pids": electron_pids,
        "electron_details": electron_details,
        "language_server_running": len(ls_pids) > 0,
        "language_server_pids": ls_pids,
        "language_server_details": ls_details,
    }


def kill_electron_instances(force: bool = False) -> List[int]:
    """
    Terminates running Electron Antigravity GUI instances to free RAM and ports.
    Sends SIGTERM, then SIGKILL if still alive after timeout.
    """
    instances = get_running_instances()
    pids_to_kill = instances.get("electron_pids", [])
    killed_pids: List[int] = []

    for pid in pids_to_kill:
        try:
            p = psutil.Process(pid)
            p.terminate()
            killed_pids.append(pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    if killed_pids:
        # Wait up to 3 seconds for graceful exit
        time.sleep(1.0)
        for pid in killed_pids:
            try:
                p = psutil.Process(pid)
                if p.is_running():
                    p.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

    return killed_pids


def kill_standalone_instances(port: Optional[int] = None) -> List[int]:
    """
    Terminates running standalone language_server instances to allow clean restart.
    Sends SIGTERM, then SIGKILL if still alive after timeout.
    """
    instances = get_running_instances()
    pids_to_kill: List[int] = []
    my_pid = os.getpid()

    for ls in instances.get("language_server_details", []):
        if ls.get("standalone"):
            pid = ls.get("pid")
            if not pid or pid == my_pid or pid in pids_to_kill:
                continue
            if port is not None:
                # Only kill standalone instances bound to the target port so we never
                # kill Electron Desktop's own language_server running on a dynamic port.
                ls_web_port = ls.get("web_port")
                cmdline_str = " ".join(str(x) for x in (ls.get("cmdline") or [])) or str(ls.get("cmd") or "")
                port_matches = (
                    ls_web_port == port
                    or f"--https_server_port {port}" in cmdline_str
                    or f"--https_server_port={port}" in cmdline_str
                    or f"--http_server_port {port}" in cmdline_str
                    or f"--http_server_port={port}" in cmdline_str
                    or f"--server_port={port}" in cmdline_str
                    or f"--server_port {port}" in cmdline_str
                    or str(port) in cmdline_str
                )
                if not port_matches:
                    continue
            pids_to_kill.append(pid)

    # Also check if any process is listening on the specific web port
    if port:
        try:
            for conn in psutil.net_connections(kind="tcp"):
                if conn.laddr and conn.laddr.port == port and conn.pid:
                    if conn.pid != my_pid and conn.pid not in pids_to_kill:
                        pids_to_kill.append(conn.pid)
        except Exception:
            pass

    killed_pids: List[int] = []
    for pid in pids_to_kill:
        try:
            p = psutil.Process(pid)
            p.terminate()
            killed_pids.append(pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    if killed_pids:
        time.sleep(0.8)
        for pid in killed_pids:
            try:
                p = psutil.Process(pid)
                if p.is_running():
                    p.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        time.sleep(0.3)

    return killed_pids


def get_csrf_token() -> str:
    """Generates or retrieves a CSRF token for the language_server."""
    token = os.environ.get("CSRF_TOKEN")
    if token and len(token) > 8:
        return token

    # Check Linux kernel random UUID
    if os.path.exists("/proc/sys/kernel/random/uuid"):
        try:
            with open("/proc/sys/kernel/random/uuid", "r", encoding="utf-8") as f:
                val = f.read().strip()
                if val:
                    return val
        except Exception:
            pass

    return str(uuid.uuid4())


PROXY_RUNTIME_FILE = Path.home() / ".config" / "agy-proxy" / "runtime.json"


def _normalize_local_host(host: str) -> str:
    h = (host or "127.0.0.1").strip()
    if h in ("0.0.0.0", "::", "[::]", ""):
        return "127.0.0.1"
    return h


def write_proxy_runtime_state(host: str, port: int) -> None:
    """Persists active agy-proxy host/port/url so `agy-proxy web` auto-discovers custom ports."""
    try:
        norm_host = _normalize_local_host(host)
        url = f"http://{norm_host}:{int(port)}"
        PROXY_RUNTIME_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "host": norm_host,
            "port": int(port),
            "url": url,
            "pid": os.getpid(),
            "started_at": time.time(),
        }
        tmp = PROXY_RUNTIME_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(PROXY_RUNTIME_FILE)
    except Exception as exc:
        logger.debug("Could not write proxy runtime state: %s", exc)


def read_proxy_runtime_state() -> Optional[dict]:
    """Reads the last persisted agy-proxy runtime state if present."""
    try:
        if not PROXY_RUNTIME_FILE.is_file():
            return None
        data = json.loads(PROXY_RUNTIME_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("url"):
            return data
    except Exception:
        pass
    return None


def clear_proxy_runtime_state(pid: Optional[int] = None) -> None:
    """Removes runtime.json on graceful shutdown (only if owned by current PID)."""
    try:
        if not PROXY_RUNTIME_FILE.is_file():
            return
        if pid is not None:
            data = read_proxy_runtime_state()
            if data and data.get("pid") not in (None, pid):
                return
        PROXY_RUNTIME_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def _discover_proxy_ports_from_processes() -> list[int]:
    """Inspects running agy-proxy processes for explicit --port / -p arguments."""
    ports: list[int] = []
    try:
        if platform.system() in ("Linux", "Darwin"):
            out = subprocess.check_output(
                ["ps", "-eo", "args"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
            )
            for line in out.splitlines():
                low = line.lower()
                if "agy-proxy" not in low and "agy_proxy" not in low:
                    continue
                # Skip subcommands like `agy-proxy web --port 44741` (but NOT flags like `--web`)
                if re.search(r"\bagy[-_]proxy\b.*(?<!-)\b(web|antigravity-web|web-mode|doctor|patch|claude|codex|tunnel)\b", low):
                    continue
                m = re.search(r"(?:--port|-p)(?:=|\s+)(\d{2,5})\b", line)
                if m:
                    p = int(m.group(1))
                    if 1 <= p <= 65535 and p not in ports:
                        ports.append(p)
                elif DEFAULT_PROXY_PORT not in ports:
                    ports.append(DEFAULT_PROXY_PORT)
    except Exception:
        pass
    return ports


def _is_agy_proxy_health_payload(data: object) -> bool:
    """Verifies that a /health JSON payload actually belongs to agy-proxy."""
    return (
        isinstance(data, dict)
        and data.get("status") == "ok"
        and (data.get("service") == "agy-proxy" or "accounts_count" in data)
    )


def _is_agy_proxy_info_payload(data: object) -> bool:
    """Verifies that a /api/info JSON payload actually belongs to agy-proxy."""
    return (
        isinstance(data, dict)
        and "total_accounts" in data
        and "routing_strategy" in data
    )


def check_proxy_alive(proxy_url: str = DEFAULT_PROXY_URL, timeout: float = 1.0) -> bool:
    """Checks if an actual agy-proxy instance (not another service) is reachable at the given URL."""
    base = proxy_url.rstrip("/")
    try:
        import httpx
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(f"{base}/health")
            if resp.status_code == 200:
                try:
                    if _is_agy_proxy_health_payload(resp.json()):
                        return True
                except Exception:
                    pass
            resp2 = client.get(f"{base}/api/info")
            if resp2.status_code == 200:
                try:
                    return _is_agy_proxy_info_payload(resp2.json())
                except Exception:
                    return False
            return False
    except Exception:
        # Fallback using urllib
        try:
            import urllib.request
            req = urllib.request.Request(f"{base}/health")
            with urllib.request.urlopen(req, timeout=timeout) as response:
                if response.status == 200:
                    data = json.loads(response.read().decode("utf-8", errors="ignore"))
                    if _is_agy_proxy_health_payload(data):
                        return True
        except Exception:
            pass
        try:
            import urllib.request
            req2 = urllib.request.Request(f"{base}/api/info")
            with urllib.request.urlopen(req2, timeout=timeout) as response2:
                if response2.status == 200:
                    data2 = json.loads(response2.read().decode("utf-8", errors="ignore"))
                    return _is_agy_proxy_info_payload(data2)
        except Exception:
            pass
        return False


def discover_running_proxy_url(
    preferred_url: Optional[str] = None,
    timeout: float = 0.6,
) -> Optional[str]:
    """
    Auto-discovers a live agy-proxy instance across custom ports.
    Order:
      1. Explicit non-default preferred_url (if provided)
      2. AGY_PROXY_URL environment variable
      3. Persisted ~/.config/agy-proxy/runtime.json (handles any custom port, e.g. 8082)
      4. Running agy-proxy process `--port` flags
      5. Default http://127.0.0.1:8000 and common local ports (8001-8010)
    """
    candidates: list[str] = []

    def _add(url: Optional[str]) -> None:
        if not url:
            return
        u = url.strip().rstrip("/")
        if not u:
            return
        if not u.startswith(("http://", "https://")):
            u = f"http://{u}"
        if u not in candidates:
            candidates.append(u)

    explicit_non_default = bool(
        preferred_url and preferred_url.strip().rstrip("/") != DEFAULT_PROXY_URL.rstrip("/")
    )

    # If user explicitly requested a non-default URL, test it first; if alive return immediately
    if explicit_non_default:
        _add(preferred_url)
        if check_proxy_alive(candidates[0], timeout=timeout):
            return candidates[0]
        return None

    _add(os.environ.get("AGY_PROXY_URL"))

    rt = read_proxy_runtime_state()
    if rt and isinstance(rt.get("url"), str):
        _add(rt["url"])

    for p in _discover_proxy_ports_from_processes():
        _add(f"http://127.0.0.1:{p}")

    _add(DEFAULT_PROXY_URL)
    for p in range(8001, 8011):
        _add(f"http://127.0.0.1:{p}")

    for cand in candidates:
        if check_proxy_alive(cand, timeout=timeout):
            return cand
    return None


DEFAULT_GOOGLE_API_URL = "https://generativelanguage.googleapis.com"
DEFAULT_GOOGLE_CC_ENDPOINT = "https://daily-cloudcode-pa.googleapis.com"


# ==============================================================================
# Web Hub Bundle Extraction & React Feature Patching
# ==============================================================================

def extract_web_bundle(binary_path: Path, out_dir: Path) -> bool:
    """
    Scans the language_server binary for the embedded Web UI zip archive and extracts it.
    """
    real_bin = resolve_real_language_server(binary_path)

    if not real_bin.is_file():
        logger.error(f"Cannot extract web bundle: binary not found at {real_bin}")
        return False

    out_dir.mkdir(parents=True, exist_ok=True)
    logger.info(f"Scanning binary for embedded Web UI zip: {real_bin}")

    with open(real_bin, "rb") as f:
        data = f.read()

    eocd_sig = b"PK\x05\x06"
    pos = 0
    web_zip_data = None

    while True:
        idx = data.find(eocd_sig, pos)
        if idx == -1:
            break
        eocd_data = data[idx : idx + 22]
        if len(eocd_data) == 22:
            sig, disk1, disk2, count1, count2, cd_size, cd_offset = struct.unpack("<IHHHHII", eocd_data[:20])
            calc_start = idx - cd_size - cd_offset
            if 0 <= calc_start < idx:
                try:
                    candidate = data[calc_start : idx + 22]
                    z = zipfile.ZipFile(io.BytesIO(candidate))
                    names = z.namelist()
                    if "main.js" in names and "index.html" in names:
                        web_zip_data = candidate
                        logger.info(f"Found embedded Web UI zip ({len(names)} files)")
                        break
                except Exception:
                    pass
        pos = idx + 4

    if not web_zip_data:
        logger.error(f"Failed to locate Web UI zip archive inside {real_bin}")
        return False

    with zipfile.ZipFile(io.BytesIO(web_zip_data)) as z:
        z.extractall(out_dir)

    return True


def patch_web_bundle(bundle_dir: Path, ls_bin: Optional[Path] = None) -> bool:
    """
    Applies non-destructive feature patches to extracted Web UI assets:
    - Unlocks Terminal domain restriction (allows Jetbox Terminal on local/custom hosts)
    - Fixes and expands model selection menus with grouped categories
    - Unlocks developer features, Thought Editing, Split View, Battle Mode, Autonomous Mode
    - Disables broken Google3 Piper/blaze dependencies
    """
    main_js_path = bundle_dir / "main.js"
    index_html_path = bundle_dir / "index.html"

    if not main_js_path.is_file() or not index_html_path.is_file():
        logger.error(f"main.js or index.html missing in {bundle_dir}")
        return False

    # 1. Patch main.js
    with open(main_js_path, "r", encoding="utf-8") as f:
        js = f.read()

    # 1.1 Unlock Terminal domain restriction
    js = re.sub(r"restrictToCorpDomain:!0", "restrictToCorpDomain:!1", js)
    js = re.sub(r"showCorpPasswordWarning:!0", "showCorpPasswordWarning:!1", js)
    js = re.sub(
        r'return\s+c\?\.restrictToCorpDomain&&typeof window!=="undefined"&&window\.location\.hostname!=="jetski\.corp\.google\.com"\?A\.createElement\(\w+,null\):A\.createElement\("div",\{"data-testid":"terminal-tab-surface"',
        'return A.createElement("div",{"data-testid":"terminal-tab-surface"',
        js,
    )

    # 1.2 Disable Google3 Chat Migration warning card
    js = re.sub(
        r'projectV5Migration:\{feature:\{enabled:!1,regroupCard:null\},applyFirst:\[\{runtimeGating:\{userCohort:\["google"\]\},feature:\w+\}\]\}',
        "projectV5Migration:{feature:{enabled:!1,regroupCard:null}}",
        js,
    )
    js = re.sub(r'(\b\w+=\["App","Jetski Chat"),"Regroup Google3 Chats"(\])', r"\1\2", js)

    # 1.4 Guard state/Zustand hooks against non-store arguments
    m_hook = re.search(r"=\s*a\s*=>\s*(\w+)\(a\?\?(\w+),\{selector:\w+\}\)", js)
    if m_hook:
        hook_fn = m_hook.group(1)
        dummy_store = m_hook.group(2)
        target_hook = f"var {hook_fn}=(a,b,...c)=>{{var e=b.selector,f=b.equalityFn"
        replacement_hook = f"var {hook_fn}=(a,b,...c)=>{{a=a&&typeof a.getState===\"function\"?a:{dummy_store};var e=b.selector,f=b.equalityFn"
        js = js.replace(target_hook, replacement_hook)
    else:
        js = re.sub(
            r"var\s+(\w+)=\(a,b,\.\.\.c\)=>\{var e=b\.selector,f=b\.equalityFn",
            r"var \1=(a,b,...c)=>{a=a&&typeof a.getState===\"function\"?a:(typeof Bi!==\"undefined\"?Bi:Ai);var e=b.selector,f=b.equalityFn",
            js,
            count=1,
        )

    # 1.5 Remove broken Concierge / Chief of Staff archive
    js = re.sub(
        r'conciergeAgent:\{label:"Chief of Staff",description:[^}]+settingKey:\w+\.CONCIERGE_AGENT_ENABLED,customFlag:"labs-concierge-agent",visibilityCustomFlag:"enable-concierge-agent"\},',
        "",
        js,
    )
    js = re.sub(
        r"conciergeAgent:\{feature:\{enabled:!1\},applyAll:\[.*?\}\]\}",
        "conciergeAgent:{feature:{enabled:!1}}",
        js,
        flags=re.DOTALL,
    )

    # 1.6 Inject real proxied models and fix model selection (dynamic converter matching with static fallback)
    converter_pat = re.compile(
        r'var\s+([A-Za-z0-9_$]+)\s*=\s*([A-Za-z0-9_$]+)\s*=>\s*\2\.modelOrAlias\?\{label:\s*\2\.label,\s*value:\s*\2\.modelOrAlias\.choice\.case\s*===\s*"model"\?\s*\2\.modelOrAlias\.choice\.value:\s*([A-Za-z0-9_$]+)\.Model\.UNSPECIFIED,\s*modelAlias:\s*\2\.modelOrAlias\.choice\.case\s*===\s*"alias"\?\s*\2\.modelOrAlias\.choice\.value:\s*void 0'
    )
    converter_repl = (
        r'var \g<1>=\g<2>=>\g<2>.modelOrAlias?{label:\g<2>.label,value:\g<2>.value??(\g<2>.modelOrAlias.choice.case==="model"?\g<2>.modelOrAlias.choice.value:(typeof MODEL_ENUM_MAP!=="undefined"&&MODEL_ENUM_MAP[\g<2>.modelId||\g<2>.label]?MODEL_ENUM_MAP[\g<2>.modelId||\g<2>.label]:\g<3>.Model.UNSPECIFIED)),modelAlias:\g<2>.modelOrAlias.choice.case==="alias"?\g<2>.modelOrAlias.choice.value:void 0'
    )
    js, conv_count = converter_pat.subn(converter_repl, js)
    if conv_count == 0:
        # Fallback to static tk/Ck pattern
        old_tk_pat = r'var\s+(tk|Ck)=a=>a\.modelOrAlias\?\{label:a\.label,value:a\.modelOrAlias\.choice\.case==="model"\?a\.modelOrAlias\.choice\.value:I\.Model\.UNSPECIFIED,modelAlias:a\.modelOrAlias\.choice\.case==="alias"\?a\.modelOrAlias\.choice\.value:void 0'
        new_tk_repl = r'var \1=a=>a.modelOrAlias?{label:a.label,value:a.value??(a.modelOrAlias.choice.case==="model"?a.modelOrAlias.choice.value:(typeof MODEL_ENUM_MAP!=="undefined"&&MODEL_ENUM_MAP[a.modelId||a.label]?MODEL_ENUM_MAP[a.modelId||a.label]:I.Model.UNSPECIFIED)),modelAlias:a.modelOrAlias.choice.case==="alias"?a.modelOrAlias.choice.value:void 0'
        js = re.sub(old_tk_pat, new_tk_repl, js)

    # Fallback: guarantee planModel in WX hook is never void 0 if enum value (r) is present
    js = js.replace('planModel:w.choice?.case==="model"?w.choice.value:void 0', 'planModel:(w.choice?.case==="model"?w.choice.value:void 0)??r')

    # 1.7 Render clean section headers in V3b (dynamic item renderer discovery with zM/WM fallback)
    if "cleanTitle=a.label.replace" in js:
        js = js.replace(
            'if(t&&typeof a.label==="string"&&(a.label.startsWith("──")||a.label.includes("────")))',
            'if(typeof a.label==="string"&&(a.label.startsWith("──")||a.label.includes("────")))',
        )
    else:
        item_pat = re.compile(r'return\s+([A-Za-z0-9_$]+)\.createElement\(([A-Za-z0-9_$]+),\{(?:\s*"data-testid"\s*:\s*"model-selector-item")')
        m_item = item_pat.search(js)
        if m_item:
            react_id = m_item.group(1)
            item_comp = m_item.group(2)
            replacement_v3b_ret = (
                f'if(typeof a.label==="string"&&(a.label.startsWith("──")||a.label.includes("────"))){{'
                f'var cleanTitle=a.label.replace(/^[─\\s]+|[─\\s]+$/g,"");'
                f'var icon=cleanTitle==="Default"?"★ ":(cleanTitle==="Antigravity"?"⚡ ":(cleanTitle==="Web"?"✦ ":(cleanTitle.includes("External")?"🧠 ":(cleanTitle.includes("Fast")?"⚡ ":(cleanTitle.includes("Image")?"🎨 ":"")))));'
                f'return {react_id}.createElement("div",{{key:a.label,className:"px-2 pt-2.5 pb-1 text-[11px] font-semibold text-muted-foreground uppercase tracking-wider select-none flex items-center gap-2 opacity-85"}},'
                f'cleanTitle?{react_id}.createElement("span",{{className:"shrink-0 font-medium flex items-center gap-1"}},icon+cleanTitle):null,'
                f'{react_id}.createElement("div",{{className:"h-px flex-1 bg-border/60"}}))}}'
                f'return {react_id}.createElement({item_comp},{{"data-testid":"model-selector-item"'
            )
            js = js[:m_item.start()] + replacement_v3b_ret + js[m_item.end():]
        else:
            for item_comp in ["zM", "WM"]:
                target_v3b_ret = f'return A.createElement({item_comp},{{"data-testid":"model-selector-item"'
                replacement_v3b_ret = f'if(typeof a.label==="string"&&(a.label.startsWith("──")||a.label.includes("────"))){{var cleanTitle=a.label.replace(/^[─\\s]+|[─\\s]+$/g,"");var icon=cleanTitle==="Default"?"★ ":(cleanTitle==="Antigravity"?"⚡ ":(cleanTitle==="Web"?"✦ ":(cleanTitle.includes("External")?"🧠 ":(cleanTitle.includes("Fast")?"⚡ ":(cleanTitle.includes("Image")?"🎨 ":"")))));return A.createElement("div",{{key:a.label,className:"px-2 pt-2.5 pb-1 text-[11px] font-semibold text-muted-foreground uppercase tracking-wider select-none flex items-center gap-2 opacity-85"}},cleanTitle?A.createElement("span",{{className:"shrink-0 font-medium flex items-center gap-1"}},icon+cleanTitle):null,A.createElement("div",{{className:"h-px flex-1 bg-border/60"}}))}}return A.createElement({item_comp},{{"data-testid":"model-selector-item"'
                if target_v3b_ret in js:
                    js = js.replace(target_v3b_ret, replacement_v3b_ret, 1)
                    break

    # 1.8 Inject Model Enum Map, __enhanceUserStatus and state provider (dynamic structural matching + static fallback)
    if "_sep_ordered_v35" not in js or "agy.selectedModelLabel" not in js:
        enhancer_common = '''var MODEL_ENUM_MAP={
"gemini-4-neon":1533,"gemini-4-neon-medium":1533,"gemini-4-neon-high":1532,"gemini-4-neon-low":1534,"gemini-4-neon-xhigh":1535,"gemini-4-neon-disabled":1533,
"Gemini 4 Neon":1533,"Gemini 4 Neon (Medium)":1533,"Gemini 4 Neon (High)":1532,"Gemini 4 Neon (Low)":1534,"Gemini 4 Neon (XHigh)":1535,
"gemini-pro-orchestrator-neon":1537,"Orchestrator (Neon)":1537,"gemini-orchestrator-neon":1537,
"gemini-pro-orchestrator":1667,"Orchestrator (Carbon)":1667,
"gemini-pro-orchestrator-argon":1681,"gemini-pro-orchestrator-g1-pro":1668,"Orchestrator (Argon)":1681,"gemini-orchestrator-argon":1681,
"gemini-flash-worker-agy":1669,"Gemini Flash":1669,"Gemini Flash (Execution Worker)":1669,"Gemini 4 Hydrogen (Orchestrator)":1669,
"gemini-4-carbon":1670,"gemini-4-carbon-disabled":1670,"Gemini 4 Carbon":1670,
"gemini-4-carbon-high":1427,"gemini-4-carbon-medium":1437,"gemini-4-carbon-low":1438,
"Gemini 4 Carbon (High)":1427,"Gemini 4 Carbon (Medium)":1437,"Gemini 4 Carbon (Low)":1438,
"gemini-4-argon":1417,"gemini-4-argon-high":1417,"gemini-4-argon-medium":1418,"gemini-4-argon-low":1419,"gemini-4-argon-disabled":1418,
"Gemini 4 Argon":1418,"Gemini 4 Argon (High)":1417,"Gemini 4 Argon (Medium)":1418,"Gemini 4 Argon (Low)":1419,
"gemini-4-hydrogen":1526,"gemini-4-hydrogen-high":1525,"gemini-4-hydrogen-medium":1526,"gemini-4-hydrogen-low":1527,"gemini-4-hydrogen-xhigh":1528,"gemini-4-hydrogen-disabled":1526,
"Gemini 4 Hydrogen":1526,"Gemini 4 Hydrogen (High)":1525,"Gemini 4 Hydrogen (Medium)":1526,"Gemini 4 Hydrogen (Low)":1527,"Gemini 4 Hydrogen (XHigh)":1528,"Gemini 4 Hydrogen (Extra-High)":1528,
"gemini-4-hydrogen-sonar":1578,"gemini-4-hydrogen-tiered-sonar":1578,"Gemini 4 Hydrogen (Sonar)":1578,"Gemini 4 Hydrogen (Tiered) (Sonar)":1578,
"gemini-4-hydrogen-tiered-high":1530,"Gemini 4 Hydrogen (Tiered) (High)":1530,"Gemini 4 Hydrogen (Tiered High)":1530,
"gemini-4-hydrogen-tiered-xhigh":1531,"Gemini 4 Hydrogen (Tiered) (XHigh)":1531,"Gemini 4 Hydrogen (Tiered XHigh)":1531,
"gemini-helium":1556,"gemini-helium-high":1556,"gemini-helium-medium":1557,"gemini-helium-low":1558,"gemini-helium-xhigh":1559,
"Gemini Helium":1556,"Gemini Helium (High)":1556,"Gemini Helium (Medium)":1557,"Gemini Helium (Low)":1558,"Gemini Helium (XHigh)":1559,
"gemini-helium-tiered-high":1561,"Gemini Helium (Tiered) (High)":1561,"Gemini Helium (High) (Tiered)":1561,
"gemini-helium-tiered-xhigh":1562,"Gemini Helium (Tiered) (XHigh)":1562,"Gemini Helium (XHigh) (Tiered)":1562,
"gemini-4-hydrogen-web-high":1551,"gemini-4-hydrogen-web-medium":1552,"gemini-4-hydrogen-web-low":1553,"gemini-4-hydrogen-web-xhigh":1554,"gemini-4-hydrogen-web-spark":1555,"gemini-4-hydrogen-web-task":1555,
"Gemini 4 Hydrogen (Web) (High)":1551,"Gemini 4 Hydrogen (Web) (Medium)":1552,"Gemini 4 Hydrogen (Web) (Low)":1553,"Gemini 4 Hydrogen (Web) (XHigh)":1554,"Gemini 4 Hydrogen (Web) (Spark Agent)":1555,
"gemini-4-neon-web-low":1600,"gemini-4-neon-web-medium":1601,"gemini-4-neon-web-high":1602,"gemini-4-neon-web-xhigh":1603,"gemini-4-neon-web-spark":1604,"gemini-4-neon-web-task":1604,
"Gemini 4 Neon (Web) (Low)":1600,"Gemini 4 Neon (Web) (Medium)":1601,"Gemini 4 Neon (Web) (High)":1602,"Gemini 4 Neon (Web) (XHigh)":1603,"Gemini 4 Neon (Web) (Spark Agent)":1604,
"gemini-4-carbon-web-low":1605,"gemini-4-carbon-web-medium":1606,"gemini-4-carbon-web-high":1607,"gemini-4-carbon-web-spark":1608,"gemini-4-carbon-web-task":1608,
"Gemini 4 Carbon (Web) (Low)":1605,"Gemini 4 Carbon (Web) (Medium)":1606,"Gemini 4 Carbon (Web) (High)":1607,"Gemini 4 Carbon (Web) (Spark Agent)":1608,
"gemini-helium-web-low":1609,"gemini-helium-web-medium":1610,"gemini-helium-web-high":1611,"gemini-helium-web-xhigh":1612,"gemini-helium-web-spark":1613,"gemini-helium-web-task":1613,
"Gemini Helium (Web) (Low)":1609,"Gemini Helium (Web) (Medium)":1610,"Gemini Helium (Web) (High)":1611,"Gemini Helium (Web) (XHigh)":1612,"Gemini Helium (Web) (Spark Agent)":1613,
"gemini-3.8-flash-high":1318,"gemini-3.8-flash-medium":1319,"gemini-3.8-flash-low":1320,"gemini-3.8-flash-tiered":1322,"gemini-3.8-flash-deepagent":1522,
"Gemini 3.8 Flash (High)":1318,"Gemini 3.8 Flash (Medium)":1319,"Gemini 3.8 Flash (Low)":1320,"Gemini 3.8 Flash (Tiered)":1322,"Gemini 3.8 Flash (DeepAgent)":1522,
"gemini-3.7-flash":1315,"gemini-3.7-flash-high":1315,"gemini-3.7-flash-medium":1316,"gemini-3.7-flash-low":1317,"gemini-3.7-flash-tiered":1523,
"Gemini 3.7 Flash":1315,"Gemini 3.7 Flash (High)":1315,"Gemini 3.7 Flash (Medium)":1316,"Gemini 3.7 Flash (Low)":1317,"Gemini 3.7 Flash (Tiered)":1523,
"gemini-3.6-flash-high":1524,"gemini-3.6-flash-medium":1541,"gemini-3.6-flash-low":1542,
"Gemini 3.6 Flash (High)":1524,"Gemini 3.6 Flash (Medium)":1541,"Gemini 3.6 Flash (Low)":1542,
"gemini-3-flash-agent":1084,"gemini-3.5-flash-low":1020,"gemini-3.5-flash-extra-low":1187,"gemini-3.5-flash-lite":1198,
"Gemini 3.5 Flash (High)":1084,"Gemini 3.5 Flash (Medium)":1020,"Gemini 3.5 Flash (Low)":1187,"Gemini 3.5 Flash Lite":1198,
"gemini-3.1-pro":1531,"gemini-3.1-pro-high":1531,"gemini-3.1-pro-medium":1532,"gemini-3.1-pro-low":1533,
"Gemini 3.1 Pro (High)":1531,"Gemini 3.1 Pro (Medium)":1532,"Gemini 3.1 Pro (Low)":1533,
"gemini-3.1-flash-lite":1050,"Gemini 3.1 Flash Lite":1050,
"gemini-3 Flash":1018,"gemini-3-flash":1018,"Gemini 3 Flash":1018,
"gemini-2.5-pro":246,"gemini-2.5-flash":312,"gemini-2.5-flash-lite":330,"gemini-2.5-flash-thinking":313,
"Gemini 2.5 Pro":246,"Gemini 2.5 Flash":312,"Gemini 2.5 Flash Lite":330,"Gemini 2.5 Flash (Thinking)":313,
"claude-sonnet-4-6":1035,"claude-opus-4-6-thinking":1026,
"Claude Sonnet 4.6 (Thinking)":1035,"Claude Opus 4.6 (Thinking)":1026,
"claude-haiku-4-5":340,"Claude 4.5 Haiku":340,"claude-haiku-4-5-thinking":341,"Claude 4.5 Haiku (Thinking)":341,
"gemini-horizondawn":336,"Gemini HorizonDawn":336,"gemini-pureprism":337,"Gemini PurePrism":337,"gemini-gentleisland":338,"Gemini GentleIsland":338,
"gemini-rainsong":339,"Gemini RainSong":339,
"gemini-riftrunner":348,"Gemini Riftrunner":348,"gemini-infinityjet":350,"Gemini InfinityJet":350,"gemini-infinitybloom":351,"Gemini InfinityBloom":351,
"claude-sonnet-4-6-deepagent":1575,"claude-opus-4-6-deepagent":1576,
"Claude Sonnet 4.6 (DeepAgent)":1575,"Claude Opus 4.6 (DeepAgent)":1576,
"claude-sonnet-5-5-low":1403,"claude-sonnet-5-5-medium":1404,"claude-sonnet-5-5-high":1405,
"Claude Sonnet 5.5 (Low)":1403,"Claude Sonnet 5.5 (Medium)":1404,"Claude Sonnet 5.5 (High)":1405,
"claude-opus-5-5-low":1400,"claude-opus-5-5-medium":1401,"claude-opus-5-5-high":1402,
"Claude Opus 5.5 (Low)":1400,"Claude Opus 5.5 (Medium)":1401,"Claude Opus 5.5 (High)":1402,
"gpt-oss-120b-medium":342,"gpt-oss-120b":342,"GPT-OSS 120B":342,"GPT-OSS 120B (Medium)":342,
"gemini-4-argon-web-high":1501,"gemini-4-argon-web-medium":1502,"gemini-4-argon-web-low":1503,"gemini-4-argon-web-task":1504,"gemini-4-argon-web-spark":1504,
"gemini-3.8-flash-web-high":1505,"gemini-3.8-flash-web-medium":1506,"gemini-3.8-flash-web-low":1507,"gemini-3.8-flash-web-task":1508,"gemini-3.8-flash-web-spark":1508,
"gemini-3.1-pro-web-high":1509,"gemini-3.1-pro-web-medium":1510,"gemini-3.1-pro-web-low":1511,
"gemini-3.5-flash-lite-web-high":1512,"gemini-3.5-flash-lite-web-medium":1513,"gemini-3.5-flash-lite-web-low":1514,
"Gemini 4 Argon (Web) (High)":1501,"Gemini 4 Argon (Web) (Medium)":1502,"Gemini 4 Argon (Web) (Low)":1503,"Gemini 4 Argon (Web) (Agent)":1504,"Gemini 4 Argon (Web) (Spark Agent)":1504,
"Gemini 3.8 Flash (Web) (High)":1505,"Gemini 3.8 Flash (Web) (Medium)":1506,"Gemini 3.8 Flash (Web) (Low)":1507,"Gemini 3.8 Flash (Web) (Agent)":1508,"Gemini 3.8 Flash (Web) (Spark Agent)":1508,
"Gemini 3.1 Pro (Web) (High)":1509,"Gemini 3.1 Pro (Web) (Medium)":1510,"Gemini 3.1 Pro (Web) (Low)":1511,
"Gemini 3.5 Flash-Lite (Web) (High)":1512,"Gemini 3.5 Flash-Lite (Web) (Medium)":1513,"Gemini 3.5 Flash-Lite (Web) (Low)":1514,
"gemini-pro-agent":1547,"Gemini Pro Agent":1547,
"gemini-3.6-flash-tiered":1543,"Gemini 3.6 Flash (Tiered)":1543,
"gemini-3.5-flash-lite-high":1544,"Gemini 3.5 Flash-Lite (High)":1544,
"gemini-3.5-flash-lite-medium":1545,"Gemini 3.5 Flash-Lite (Medium)":1545,
"gemini-3.5-flash-lite-low":1546,"Gemini 3.5 Flash-Lite (Low)":1546,
"gemini-3.1-flash-image":1021,"Gemini 3.1 Flash (Image)":1021,
"gemini-nano-banana-3":1470,"Nano Banana 3 (Image)":1470,"Nano Banana 3":1470,
"tab_flash_lite_preview":1019,"tab_jump_flash_lite_preview":1028,
"Tab Flash Lite Preview [Unlimited]":1019,"Tab Jump Prediction [Unlimited]":1028,
"aistudio/gemini-helium":1580,"aistudio/gemini-helium-high":1580,"aistudio/gemini-helium-medium":1581,"aistudio/gemini-helium-low":1582,"aistudio/gemini-helium-xhigh":1583,
"Gemini Helium (AI Studio)":1580,"Gemini Helium (AI Studio) (High)":1580,"Gemini Helium (AI Studio) (Medium)":1581,"Gemini Helium (AI Studio) (Low)":1582,"Gemini Helium (AI Studio) (XHigh)":1583,
"aistudio/gemini-4-hydrogen":1584,"aistudio/gemini-4-hydrogen-high":1584,"aistudio/gemini-4-hydrogen-medium":1585,"aistudio/gemini-4-hydrogen-low":1586,"aistudio/gemini-4-hydrogen-xhigh":1587,
"Gemini 4 Hydrogen (AI Studio)":1584,"Gemini 4 Hydrogen (AI Studio) (High)":1584,"Gemini 4 Hydrogen (AI Studio) (Medium)":1585,"Gemini 4 Hydrogen (AI Studio) (Low)":1586,"Gemini 4 Hydrogen (AI Studio) (XHigh)":1587,
"aistudio/gemini-4-neon":1588,"aistudio/gemini-4-neon-high":1588,"aistudio/gemini-4-neon-medium":1589,"aistudio/gemini-4-neon-low":1590,"aistudio/gemini-4-neon-xhigh":1591,
"Gemini 4 Neon (AI Studio)":1588,"Gemini 4 Neon (AI Studio) (High)":1588,"Gemini 4 Neon (AI Studio) (Medium)":1589,"Gemini 4 Neon (AI Studio) (Low)":1590,"Gemini 4 Neon (AI Studio) (XHigh)":1591,
"aistudio/gemini-3.1-pro-preview":1592,"aistudio/gemini-3.1-pro-preview-high":1592,"aistudio/gemini-3.1-pro-preview-medium":1593,"aistudio/gemini-3.1-pro-preview-low":1594,
"Gemini 3.1 Pro Preview (AI Studio)":1592,"Gemini 3.1 Pro Preview (AI Studio) (High)":1592,"Gemini 3.1 Pro Preview (AI Studio) (Medium)":1593,"Gemini 3.1 Pro Preview (AI Studio) (Low)":1594,
"aistudio/gemini-3.1-flash-lite":1595,"aistudio/gemini-3.1-flash-lite-high":1595,"aistudio/gemini-3.1-flash-lite-medium":1596,"aistudio/gemini-3.1-flash-lite-low":1597,"aistudio/gemini-3.1-flash-lite-off":1598,
"Gemini 3.1 Flash Lite (AI Studio)":1595,"Gemini 3.1 Flash Lite (AI Studio) (High)":1595,"Gemini 3.1 Flash Lite (AI Studio) (Medium)":1596,"Gemini 3.1 Flash Lite (AI Studio) (Low)":1597,"Gemini 3.1 Flash Lite (AI Studio) (Off)":1598,
"chatgpt-web/gpt-4o":2000,"chatgpt-web/gpt-4o-mini":2001,"chatgpt-web/o3-mini":2002,"chatgpt-web/chatgpt-4o-latest":2003,
"deepseek-web/deepseek-chat":2004,"deepseek-web/deepseek-reasoner":2005,
"DeepSeek V3 (Web Free)":2004,"DeepSeek R1 (Web Free Thinking)":2005,
"gemini-web-guest/gemini-2.0-flash-lite":2006,"gemini-web-guest/gemini-flash-lite":2007,
"chatgpt-web-guest/gpt-4o":2008,"chatgpt-web-guest/gpt-4o-mini":2009,"chatgpt-web-guest/o3-mini":2010,"chatgpt-web-guest/chatgpt-4o-latest":2011
};
var _dynEnumCounter=2012;
var _dynEnumMap={};
var _getDynEnum=function(alias,label){
  if(typeof window!=="undefined"&&window.__AGY_MODEL_ENUM_MAP__){
    if(alias&&window.__AGY_MODEL_ENUM_MAP__[alias])return window.__AGY_MODEL_ENUM_MAP__[alias];
    if(label&&window.__AGY_MODEL_ENUM_MAP__[label])return window.__AGY_MODEL_ENUM_MAP__[label];
  }
  if(alias&&MODEL_ENUM_MAP[alias])return MODEL_ENUM_MAP[alias];
  if(label&&MODEL_ENUM_MAP[label])return MODEL_ENUM_MAP[label];
  var key=alias||label;
  if(!_dynEnumMap[key]){_dynEnumMap[key]=_dynEnumCounter++}
  var val=_dynEnumMap[key];
  if(alias)MODEL_ENUM_MAP[alias]=val;
  if(label)MODEL_ENUM_MAP[label]=val;
  return val;
};
var __enhanceUserStatus=function(b){if(!b||!b.cascadeModelConfigData)return b;try{var isProxyActive=false;try{if(typeof window!=="undefined"&&window.__AGY_PROXY_ACTIVE__!==undefined){isProxyActive=Boolean(window.__AGY_PROXY_ACTIVE__)}else if(typeof localStorage!=="undefined"&&localStorage.getItem("agy.proxyActive")!==null){isProxyActive=localStorage.getItem("agy.proxyActive")==="true"}}catch(e){}var _rawExt=(typeof window!=="undefined"&&Array.isArray(window.__AGY_EXTERNAL_MODELS__))?window.__AGY_EXTERNAL_MODELS__:[],_rawWeb=(typeof window!=="undefined"&&Array.isArray(window.__AGY_WEB_MODELS__))?window.__AGY_WEB_MODELS__:[],_rawAi=(typeof window!=="undefined"&&Array.isArray(window.__AGY_AISTUDIO_MODELS__))?window.__AGY_AISTUDIO_MODELS__:null,_rawAiLen=_rawAi?_rawAi.length:-1;if(b._agyEnhanced&&b._proxyActive===isProxyActive&&b._agyExtRef===_rawExt&&b._agyExtLen===_rawExt.length&&b._agyWebRef===_rawWeb&&b._agyWebLen===_rawWeb.length&&b._agyAiRef===_rawAi&&b._agyAiLen===_rawAiLen)return b;var d=b.cascadeModelConfigData,origConfigs=d.clientModelConfigs||[],origSorts=d.clientModelSorts||[];try{origConfigs.forEach(m=>{if(m&&m.modelId&&m.value){MODEL_ENUM_MAP[m.modelId]=m.value;if(m.label)MODEL_ENUM_MAP[m.label]=m.value}})}catch(e){}var REMOVED_MODEL_IDS=new Set(["gemini-flash-worker-agy","claude-haiku-4-5","claude-haiku-4-5-thinking","gemini-4-argon","gemini-4-argon-high","gemini-4-argon-medium","gemini-4-argon-low","gemini-4-argon-disabled","gemini-3.8-flash","gemini-3.8-flash-high","gemini-3.8-flash-medium","gemini-3.8-flash-low","gpt-oss-120b-medium","gpt-oss-120b","gemini-pro-agent","claude-sonnet-4-6","claude-opus-4-6-thinking","gemini-2.5-pro"]);var REMOVED_LABELS=new Set(["Gemini Flash (Execution Worker)","Gemini 4 Argon","Gemini 4 Argon (High)","Gemini 4 Argon (Medium)","Gemini 4 Argon (Low)","Gemini 3.8 Flash","Gemini 3.8 Flash (High)","Gemini 3.8 Flash (Medium)","Gemini 3.8 Flash (Low)","GPT-OSS 120B (Medium)","GPT-OSS 120B","Gemini Pro Agent","Claude Sonnet 4.6 (Thinking)","Claude Opus 4.6 (Thinking)","Gemini 2.5 Pro"]);var newConfigs=origConfigs.filter(m=>m&&!REMOVED_MODEL_IDS.has(m.modelId)&&m.value!==1669&&!(m.label&&REMOVED_LABELS.has(m.label))&&!(m.label&&m.label.toLowerCase().includes("haiku"))&&!(m.modelId&&String(m.modelId).startsWith("sep-"))&&!(m.label&&/^[\s─—━]{2,}/.test(m.label))).map(m=>{var c=Object.assign({},m);if(c.tagTitle==="Notice"||c.tagTitle==="Unavailable"||c.tagTitle==="Leaving Soon"||c.tagTitle==="Paid plan"||(c.tagDescription&&(c.tagDescription.includes("no longer")||c.tagDescription.includes("removed")||c.tagDescription.includes("retired")))){delete c.tagTitle;delete c.tagDescription};if(c.modelId==="gemini-4-carbon"||c.modelId==="gemini-4-carbon-disabled"||c.label==="Gemini 4 Carbon"){c.label="Gemini 4 Carbon (Medium)";c.modelId="gemini-4-carbon-medium";c.value=1437;c.tagTitle="New";c.disabled=!1}else{c.disabled=!1};if(!c.quotaInfo||c.quotaInfo.remainingFraction<=0||c.quotaInfo.resetTime){c.quotaInfo={"$typeName":"exa.codeium_common_pb.QuotaInfo",remainingFraction:1}};if(!Array.isArray(c.contextWindowOptions))c.contextWindowOptions=[];delete c.betaWarningMessage;if(c.modelId&&c.modelId.includes("/")){var dynEnum=_getDynEnum(c.modelId,c.label);c.value=dynEnum;c.modelOrAlias={"$typeName":"exa.codeium_common_pb.ModelOrAlias",choice:{case:"model",value:dynEnum}}}return c}),existingLabels=new Set(newConfigs.map(m=>m.label)),template=newConfigs.find(m=>!m.disabled)||newConfigs[0]||{},cleanTemplate=Object.assign({},template);if(!cleanTemplate.$typeName)cleanTemplate.$typeName="exa.codeium_common_pb.ClientModelConfig";if(!Array.isArray(cleanTemplate.contextWindowOptions))cleanTemplate.contextWindowOptions=[];delete cleanTemplate.iconDetails;delete cleanTemplate.quotaInfo;delete cleanTemplate.tagTitle;delete cleanTemplate.tagDescription;delete cleanTemplate.modelAlias;delete cleanTemplate.betaWarningMessage;var newSorts=JSON.parse(JSON.stringify(origSorts)),recGroup=newSorts.find(s=>s.name&&s.name.toLowerCase()==="recommended")?.groups?.[0];!recGroup&&newSorts.length>0&&newSorts[0].groups&&(recGroup=newSorts[0].groups[0]);var defaultModels=[{label:"Gemini 4 Neon (High)",alias:"gemini-4-neon-high",tagTitle:"New"},{label:"Gemini 4 Neon (Medium)",alias:"gemini-4-neon-medium",tagTitle:"New"},{label:"Gemini 4 Neon (Low)",alias:"gemini-4-neon-low",tagTitle:"New"},{label:"Gemini 4 Neon (XHigh)",alias:"gemini-4-neon-xhigh",tagTitle:"New"},{label:"Gemini 4 Carbon (Medium)",alias:"gemini-4-carbon-medium",tagTitle:"New"},{label:"Gemini 4 Carbon (High)",alias:"gemini-4-carbon-high",tagTitle:"New"},{label:"Gemini 4 Carbon (Low)",alias:"gemini-4-carbon-low",tagTitle:"New"},{label:"Gemini 4 Hydrogen (Medium)",alias:"gemini-4-hydrogen-medium",tagTitle:"New"},{label:"Gemini 4 Hydrogen (High)",alias:"gemini-4-hydrogen-high",tagTitle:"New"},{label:"Gemini 4 Hydrogen (XHigh)",alias:"gemini-4-hydrogen-xhigh",tagTitle:"New"},{label:"Gemini 4 Hydrogen (Low)",alias:"gemini-4-hydrogen-low",tagTitle:"New"},{label:"Orchestrator (Neon)",alias:"gemini-pro-orchestrator-neon",tagTitle:"New",tagDescription:"Plan and execute agent using Gemini 4 Neon."},{label:"Orchestrator (Carbon)",alias:"gemini-pro-orchestrator",tagTitle:"New",tagDescription:"Plan and execute agent using Gemini 4 Carbon."},{label:"Orchestrator (Argon)",alias:"gemini-pro-orchestrator-argon",tagTitle:"New",tagDescription:"Gemini Argon tuned for multi-agent reasoning & orchestration."},{label:"Claude Opus 5.5 (Medium)",alias:"claude-opus-5-5-medium",tagTitle:"New"},{label:"Claude Opus 5.5 (High)",alias:"claude-opus-5-5-high",tagTitle:"New"},{label:"Claude Opus 5.5 (Low)",alias:"claude-opus-5-5-low",tagTitle:"New"},{label:"Claude Sonnet 5.5 (Medium)",alias:"claude-sonnet-5-5-medium",tagTitle:"New"},{label:"Claude Sonnet 5.5 (High)",alias:"claude-sonnet-5-5-high",tagTitle:"New"},{label:"Claude Sonnet 5.5 (Low)",alias:"claude-sonnet-5-5-low",tagTitle:"New"}],agyModels=[{label:"Gemini 4 Hydrogen (Tiered) (Sonar)",alias:"gemini-4-hydrogen-tiered-sonar",tagTitle:"New"},{label:"Gemini 4 Hydrogen (Tiered) (High)",alias:"gemini-4-hydrogen-tiered-high"},{label:"Gemini 4 Hydrogen (Tiered) (XHigh)",alias:"gemini-4-hydrogen-tiered-xhigh"},{label:"Gemini Helium (Tiered) (High)",alias:"gemini-helium-tiered-high"},{label:"Gemini Helium (Tiered) (XHigh)",alias:"gemini-helium-tiered-xhigh"},{label:"Gemini 3.8 Flash (Tiered)",alias:"gemini-3.8-flash-tiered"},{label:"Gemini 3.5 Flash Lite",alias:"gemini-3.5-flash-lite"},{label:"Gemini 3.1 Flash Lite",alias:"gemini-3.1-flash-lite"},{label:"Gemini 3 Flash",alias:"gemini-3-flash"},{label:"Gemini 2.5 Flash",alias:"gemini-2.5-flash"},{label:"Gemini 2.5 Flash Lite",alias:"gemini-2.5-flash-lite"},{label:"Gemini 2.5 Flash (Thinking)",alias:"gemini-2.5-flash-thinking"}],baseWebModels=[{label:"Gemini 4 Neon (Web) (High)",alias:"gemini-4-neon-web-high"},{label:"Gemini 4 Neon (Web) (Medium)",alias:"gemini-4-neon-web-medium"},{label:"Gemini 4 Neon (Web) (Low)",alias:"gemini-4-neon-web-low"},{label:"Gemini 4 Neon (Web) (XHigh)",alias:"gemini-4-neon-web-xhigh"},{label:"Gemini 4 Neon (Web) (Spark Agent)",alias:"gemini-4-neon-web-spark"},{label:"Gemini 4 Carbon (Web) (High)",alias:"gemini-4-carbon-web-high"},{label:"Gemini 4 Carbon (Web) (Medium)",alias:"gemini-4-carbon-web-medium"},{label:"Gemini 4 Carbon (Web) (Low)",alias:"gemini-4-carbon-web-low"},{label:"Gemini 4 Carbon (Web) (Spark Agent)",alias:"gemini-4-carbon-web-spark"},{label:"Gemini 4 Hydrogen (Web) (High)",alias:"gemini-4-hydrogen-web-high"},{label:"Gemini 4 Hydrogen (Web) (Medium)",alias:"gemini-4-hydrogen-web-medium"},{label:"Gemini 4 Hydrogen (Web) (Low)",alias:"gemini-4-hydrogen-web-low"},{label:"Gemini 4 Hydrogen (Web) (XHigh)",alias:"gemini-4-hydrogen-web-xhigh"},{label:"Gemini 4 Hydrogen (Web) (Spark Agent)",alias:"gemini-4-hydrogen-web-spark"},{label:"Gemini Helium (Web) (High)",alias:"gemini-helium-web-high"},{label:"Gemini Helium (Web) (Medium)",alias:"gemini-helium-web-medium"},{label:"Gemini Helium (Web) (Low)",alias:"gemini-helium-web-low"},{label:"Gemini Helium (Web) (XHigh)",alias:"gemini-helium-web-xhigh"},{label:"Gemini Helium (Web) (Spark Agent)",alias:"gemini-helium-web-spark"},{label:"Gemini 3.8 Flash (Web) (High)",alias:"gemini-3.8-flash-web-high"},{label:"Gemini 3.8 Flash (Web) (Medium)",alias:"gemini-3.8-flash-web-medium"},{label:"Gemini 3.8 Flash (Web) (Low)",alias:"gemini-3.8-flash-web-low"},{label:"Gemini 3.8 Flash (Web) (Spark Agent)",alias:"gemini-3.8-flash-web-spark"},{label:"Gemini 3.1 Pro (Web) (High)",alias:"gemini-3.1-pro-web-high"},{label:"Gemini 3.1 Pro (Web) (Medium)",alias:"gemini-3.1-pro-web-medium"},{label:"Gemini 3.1 Pro (Web) (Low)",alias:"gemini-3.1-pro-web-low"},{label:"Gemini 3.5 Flash-Lite (Web) (High)",alias:"gemini-3.5-flash-lite-web-high"},{label:"Gemini 3.5 Flash-Lite (Web) (Medium)",alias:"gemini-3.5-flash-lite-web-medium"},{label:"Gemini 3.5 Flash-Lite (Web) (Low)",alias:"gemini-3.5-flash-lite-web-low"}],_dupWebBases=new Set(["gemini-4-neon-web","gemini-helium-web","gemini-4-carbon-web","gemini-4-hydrogen-web","gemini-3.8-flash-web","gemini-3.1-pro-web","gemini-3.5-flash-lite-web","gemini-4-argon-web","gemini-auto"]),_webRank=function(a){var s=(a||"").toLowerCase();if(s.startsWith("gemini-4-neon-web"))return 0;if(s.startsWith("gemini-helium-web"))return 1;if(s.startsWith("gemini-4-carbon-web"))return 2;if(s.startsWith("gemini-4-hydrogen-web"))return 3;if(s.startsWith("gemini-3.8-flash-web"))return 4;if(s.startsWith("gemini-3.1-pro-web"))return 5;if(s.startsWith("gemini-3.5-flash-lite-web"))return 6;if(s.startsWith("gemini-auto"))return 7;return 8},dynWeb=_rawWeb.filter(wm=>wm&&wm.alias&&wm.alias.startsWith("gemini-")&&!wm.alias.includes("/")&&!_dupWebBases.has(wm.alias)),webModels=[...baseWebModels],existingWebAliases=new Set(webModels.map(m=>m.alias));dynWeb.forEach(wm=>{if(wm&&wm.alias&&!existingWebAliases.has(wm.alias)){webModels.push(wm);existingWebAliases.add(wm.alias)}});webModels.sort((a,b)=>{var ra=_webRank(a.alias),rb=_webRank(b.alias);return ra!==rb?ra-rb:String(a.alias||"").localeCompare(String(b.alias||""))});var _effOrdAi=["off","minimal","low","medium","high","xhigh"],_effLblAi={off:"Off",minimal:"Minimal",low:"Low",medium:"Medium",high:"High",xhigh:"XHigh"},_stripEffAi=function(id){for(var i=0;i<_effOrdAi.length;i++){var t="-"+_effOrdAi[i];if(id.endsWith(t)&&id.length>t.length)return[id.slice(0,-t.length),_effOrdAi[i]]}return[id,null]},_cleanAiBaseLabel=function(lbl){return String(lbl||"").replace(/\s*[—–-]\s*(?:Thinking\s+(?:Off|Minimal|Low|Medium|High|XHigh)|No Thinking)/gi,"").replace(/\s*\((?:Off|Minimal|Low|Medium|High|XHigh|No Thinking)\)\s*$/i,"").trim()},_fallbackAiStudioModels=[{label:"Gemini Helium (AI Studio) (High)",alias:"aistudio/gemini-helium-high"},{label:"Gemini Helium (AI Studio) (Medium)",alias:"aistudio/gemini-helium-medium"},{label:"Gemini Helium (AI Studio) (Low)",alias:"aistudio/gemini-helium-low"},{label:"Gemini Helium (AI Studio) (XHigh)",alias:"aistudio/gemini-helium-xhigh"},{label:"Gemini 4 Hydrogen (AI Studio) (High)",alias:"aistudio/gemini-4-hydrogen-high"},{label:"Gemini 4 Hydrogen (AI Studio) (Medium)",alias:"aistudio/gemini-4-hydrogen-medium"},{label:"Gemini 4 Hydrogen (AI Studio) (Low)",alias:"aistudio/gemini-4-hydrogen-low"},{label:"Gemini 4 Hydrogen (AI Studio) (XHigh)",alias:"aistudio/gemini-4-hydrogen-xhigh"},{label:"Gemini 4 Neon (AI Studio) (High)",alias:"aistudio/gemini-4-neon-high"},{label:"Gemini 4 Neon (AI Studio) (Medium)",alias:"aistudio/gemini-4-neon-medium"},{label:"Gemini 4 Neon (AI Studio) (Low)",alias:"aistudio/gemini-4-neon-low"},{label:"Gemini 4 Neon (AI Studio) (XHigh)",alias:"aistudio/gemini-4-neon-xhigh"},{label:"Gemini 3.1 Pro Preview (AI Studio) (High)",alias:"aistudio/gemini-3.1-pro-preview-high"},{label:"Gemini 3.1 Pro Preview (AI Studio) (Medium)",alias:"aistudio/gemini-3.1-pro-preview-medium"},{label:"Gemini 3.1 Pro Preview (AI Studio) (Low)",alias:"aistudio/gemini-3.1-pro-preview-low"},{label:"Gemini 3.1 Flash Lite (AI Studio) (High)",alias:"aistudio/gemini-3.1-flash-lite-high"},{label:"Gemini 3.1 Flash Lite (AI Studio) (Medium)",alias:"aistudio/gemini-3.1-flash-lite-medium"},{label:"Gemini 3.1 Flash Lite (AI Studio) (Low)",alias:"aistudio/gemini-3.1-flash-lite-low"},{label:"Gemini 3.1 Flash Lite (AI Studio) (Off)",alias:"aistudio/gemini-3.1-flash-lite-off"}],_aiHasVar=new Set();if(_rawAi&&_rawAi.length>0){_rawAi.forEach(function(m){if(!m||!m.alias)return;var id=String(m.alias),base=m.base_model_id||null,eff=m.thinking_effort||null;if(!base||!eff){var sp=_stripEffAi(id);base=sp[0];eff=sp[1]}if(base&&eff)_aiHasVar.add(base)})}var aiStudioModels=(_rawAi&&_rawAi.length>0)?_rawAi.filter(function(m){if(!m||!m.alias)return false;var id=String(m.alias);if(_aiHasVar.has(id))return false;return true}).map(function(m){var id=String(m.alias),base=m.base_model_id||null,eff=m.thinking_effort||null;if(!base||!eff){var sp=_stripEffAi(id);base=sp[0];eff=sp[1]}if(base&&eff){var cb=_cleanAiBaseLabel(m.label||base);return Object.assign({},m,{label:cb+" ("+(_effLblAi[eff]||eff)+")",base_model_id:base,thinking_effort:eff})}return Object.assign({},m,{label:_cleanAiBaseLabel(m.label||id)})}):_fallbackAiStudioModels;var _hasChatGptWeb=_rawExt.some(x=>x&&String(x.alias||"").startsWith("chatgpt-web/")),_fmtExt=function(x){var id=String(x.alias||""),prov="",rest=id;if(id.startsWith("chatgpt-web-guest/")){prov="ChatGPT Guest";rest=id.slice(18)}else if(id.startsWith("chatgpt-web/")){prov="ChatGPT Web";rest=id.slice(12)}else if(id.startsWith("deepseek-web/")){prov="DeepSeek Web";rest=id.slice(13)}else if(id.startsWith("mistral-web/")){prov="Mistral Web";rest=id.slice(12)}else if(id.startsWith("groq/")){prov="Groq";rest=id.slice(5)}else if(id.startsWith("nvidia/")){prov="NVIDIA NIM";rest=id.slice(7)}else if(id.startsWith("openrouter/")){prov="OpenRouter";rest=id.slice(11)}else if(id.startsWith("together/")){prov="Together";rest=id.slice(9)}if(!prov)return x;if(prov!=="NVIDIA NIM"&&prov!=="Groq"&&prov!=="OpenRouter"&&prov!=="Together"){if(rest.includes("/"))rest=rest.slice(rest.lastIndexOf("/")+1);rest=rest.split("-").map(p=>p?p[0].toUpperCase()+p.slice(1):"").join(" ").replace(/\\bGpt /g,"GPT-").replace(/\\bGlm /g,"GLM-").replace(/\\bDeepseek /g,"DeepSeek ").replace(/5 3/g,"5.3").replace(/3 8/g,"3.8").replace(/4 1/g,"4.1")}return Object.assign({},x,{label:rest+" ["+prov+"]"})},_extHasVar=new Set();_rawExt.forEach(function(m){if(!m||!m.alias)return;var id=String(m.alias),base=m.base_model_id||null,eff=m.thinking_effort||null;if(!base||!eff){var sp=_stripEffAi(id);base=sp[0];eff=sp[1]}if(base&&eff)_extHasVar.add(base)});var _extProvRank=function(l){var s=String(l||"");if(s.endsWith("[ChatGPT Web]"))return 0;if(s.endsWith("[DeepSeek Web]"))return 1;if(s.endsWith("[Groq]"))return 2;if(s.endsWith("[Mistral Web]"))return 3;if(s.endsWith("[NVIDIA NIM]"))return 4;if(s.endsWith("[OpenRouter]"))return 5;if(s.endsWith("[Together]"))return 6;if(s.endsWith("[ChatGPT Guest]"))return 7;return 8},extModels=_rawExt.filter(x=>{if(!x||!x.alias)return false;var id=String(x.alias);if(_hasChatGptWeb&&id.startsWith("chatgpt-web-guest/"))return false;if(_extHasVar.has(id))return false;return true}).map(function(x){var id=String(x.alias),base=x.base_model_id||null,eff=x.thinking_effort||null;if(!base||!eff){var sp=_stripEffAi(id);base=sp[0];eff=sp[1]}if(base&&eff){var cb=_fmtExt({alias:base,label:x.label}).label;return Object.assign({},x,{label:cb+" ("+(_effLblAi[eff]||eff)+")",base_model_id:base,thinking_effort:eff})}return _fmtExt(x)}).sort((a,b)=>{var ra=_extProvRank(a.label),rb=_extProvRank(b.label);return ra!==rb?ra-rb:String(a.label||"").localeCompare(String(b.label||""))}),tabModels=[{label:"Tab Flash Lite Preview [Unlimited]",alias:"tab_flash_lite_preview"},{label:"Tab Jump Prediction [Unlimited]",alias:"tab_jump_flash_lite_preview"}],imageModels=[{label:"Gemini 3.1 Flash (Image)",alias:"gemini-3.1-flash-image"},{label:"Nano Banana 3 (Image)",alias:"gemini-nano-banana-3"}];var addSep=function(secLabel,secId){if(!existingLabels.has(secLabel)){var sepEntry=Object.assign({},cleanTemplate,{label:secLabel,disabled:!0,isRecommended:!1,modelId:secId,modelOrAlias:{"$typeName":"exa.codeium_common_pb.ModelOrAlias",choice:{case:"alias",value:secId}},supportedMimeTypes:{}});delete sepEntry.tagTitle;delete sepEntry.tagDescription;delete sepEntry.quotaInfo;delete sepEntry.betaWarningMessage;newConfigs.push(sepEntry);existingLabels.add(secLabel)}};var addModels=function(items){for(var item of items){var enumVal=_getDynEnum(item.alias,item.label);var existing=newConfigs.find(m=>m.modelId===item.alias);if(existing){existing.label=item.label;existing.value=enumVal;existing.modelOrAlias={"$typeName":"exa.codeium_common_pb.ModelOrAlias",choice:{case:"model",value:enumVal}};if(item.tagTitle)existing.tagTitle=item.tagTitle;if(item.tagDescription)existing.tagDescription=item.tagDescription;if(item.disabled!==undefined)existing.disabled=item.disabled;existingLabels.add(item.label)}else if(!existingLabels.has(item.label)){var isImg=item.alias.includes("image")||item.alias.includes("claude")||item.alias.includes("gemini")||item.alias.includes("gpt");var mimes=isImg?Object.assign({},(cleanTemplate.supportedMimeTypes||{}),{"image/jpeg":!0,"image/png":!0,"image/webp":!0,"image/heic":!0,"image/heif":!0,"image/gif":!0}):{};var entry=Object.assign({},cleanTemplate,{label:item.label,disabled:item.disabled??!1,isRecommended:!0,modelId:item.alias,value:enumVal,modelOrAlias:{"$typeName":"exa.codeium_common_pb.ModelOrAlias",choice:{case:"model",value:enumVal}},supportedMimeTypes:mimes,quotaInfo:{"$typeName":"exa.codeium_common_pb.QuotaInfo",remainingFraction:1}});delete entry.modelAlias;if(item.tagTitle){entry.tagTitle=item.tagTitle}else{delete entry.tagTitle};if(item.tagDescription){entry.tagDescription=item.tagDescription}else{delete entry.tagDescription};delete entry.betaWarningMessage;newConfigs.push(entry);existingLabels.add(item.label)}}};addSep("── Default ──────────────────","sep_default");addModels(defaultModels);addSep("── Antigravity ───────────","sep_agy");addModels(agyModels);if(isProxyActive){addSep("── Web ──────────────────","sep_web");addModels(webModels);addSep("── Google AI Studio ─────────","sep_aistudio");addModels(aiStudioModels);if(extModels.length>0){addSep("── External AI ──────────────","sep_ext");addModels(extModels)}};addSep("── Fast Completion (Unlimited) ───","sep_tab");addModels(tabModels);addSep("── Image Generation ─────────","sep_img");addModels(imageModels);if(recGroup){var ordered=[];ordered.push("── Default ──────────────────");var otherSectionLabels=new Set([...agyModels.map(m=>m.label),...webModels.map(m=>m.label),...aiStudioModels.map(m=>m.label),...extModels.map(m=>m.label),...tabModels.map(m=>m.label),...imageModels.map(m=>m.label)]);var origDefaultLabels=(origSorts.find(s=>s.name&&s.name.toLowerCase()==="recommended")?.groups?.[0]?.modelLabels||[]);var skipFreeDupes=new Set(["Gemini Neon","Claude Opus 5.5","Claude Sonnet 5.5"]);var _isNonDefaultLabel=function(l){if(!l)return true;if(l.startsWith("──")||otherSectionLabels.has(l)||REMOVED_LABELS.has(l)||skipFreeDupes.has(l))return true;var ll=l.toLowerCase();return ll.includes("(web")||ll.includes("(ai studio")||ll.includes("(api)")||ll.includes("adapts to your needs")||ll.includes("[chatgpt web")||ll.includes("[deepseek")||ll.includes("[claude web")};origDefaultLabels.forEach(lbl=>{if(existingLabels.has(lbl)&&!ordered.includes(lbl)&&!_isNonDefaultLabel(lbl)){ordered.push(lbl)}});var defaultBaseLabels=defaultModels.map(m=>m.label);defaultBaseLabels.forEach(lbl=>{if(existingLabels.has(lbl)&&!ordered.includes(lbl)){ordered.push(lbl)}});ordered.push("── Antigravity ───────────");agyModels.forEach(m=>{!ordered.includes(m.label)&&ordered.push(m.label)});if(isProxyActive){ordered.push("── Web ──────────────────");webModels.forEach(m=>{!ordered.includes(m.label)&&ordered.push(m.label)});ordered.push("── Google AI Studio ─────────");aiStudioModels.forEach(m=>{!ordered.includes(m.label)&&ordered.push(m.label)});if(extModels.length>0){ordered.push("── External AI ──────────────");extModels.forEach(m=>{!ordered.includes(m.label)&&ordered.push(m.label)})}};ordered.push("── Fast Completion (Unlimited) ───");tabModels.forEach(m=>{!ordered.includes(m.label)&&ordered.push(m.label)});ordered.push("── Image Generation ─────────");imageModels.forEach(m=>{!ordered.includes(m.label)&&ordered.push(m.label)});recGroup.modelLabels=ordered}var newGroupedModels=Object.assign({},d.groupedModels||{});if(isProxyActive){var _mkLvl=function(s,l){return{"$typeName":"exa.codeium_common_pb.SupportedThinkingLevel",thinkingSuffix:s,thinkingDisplayName:l}},_mkGrp=function(n,lvls){return{"$typeName":"exa.codeium_common_pb.ModelVariantList",displayName:n,defaultThinkingSuffix:"medium",supportedThinkingLevels:lvls}},_lvl4=[_mkLvl("low","Low"),_mkLvl("medium","Medium"),_mkLvl("high","High"),_mkLvl("xhigh","XHigh")],_lvl4Spark=[_mkLvl("low","Low"),_mkLvl("medium","Medium"),_mkLvl("high","High"),_mkLvl("xhigh","XHigh"),_mkLvl("spark","Spark")],_lvl3=[_mkLvl("low","Low"),_mkLvl("medium","Medium"),_mkLvl("high","High")],_lvl3Spark=[_mkLvl("low","Low"),_mkLvl("medium","Medium"),_mkLvl("high","High"),_mkLvl("spark","Spark")],_lvlLite=[_mkLvl("off","Off"),_mkLvl("low","Low"),_mkLvl("medium","Medium"),_mkLvl("high","High")],_lvlTiered=[_mkLvl("high","High"),_mkLvl("xhigh","XHigh")],_lvlHydrogenTiered=[_mkLvl("sonar","Sonar"),_mkLvl("high","High"),_mkLvl("xhigh","XHigh")],_mkGrpHigh=function(n,lvls){return{"$typeName":"exa.codeium_common_pb.ModelVariantList",displayName:n,defaultThinkingSuffix:"high",supportedThinkingLevels:lvls}};newGroupedModels["gemini-4-hydrogen-tiered"]=_mkGrpHigh("Gemini 4 Hydrogen (Tiered)",_lvlHydrogenTiered);newGroupedModels["gemini-helium-tiered"]=_mkGrpHigh("Gemini Helium (Tiered)",_lvlTiered);if(_rawAi&&_rawAi.length>0){var _grpMap={};aiStudioModels.forEach(function(m){var id=String(m.alias||""),base=m.base_model_id||null,eff=m.thinking_effort||null;if(!base||!eff){var sp=_stripEffAi(id);base=sp[0];eff=sp[1]}if(base&&eff){if(!_grpMap[base])_grpMap[base]={label:_cleanAiBaseLabel(m.label||base),lvls:{}};if(!_grpMap[base].lvls[eff])_grpMap[base].lvls[eff]=_mkLvl(eff,_effLblAi[eff]||eff)}});Object.keys(_grpMap).forEach(function(bk){var g=_grpMap[bk],lvls=[];_effOrdAi.forEach(function(e){if(g.lvls[e])lvls.push(g.lvls[e])});if(lvls.length>0){var defSuf=g.lvls.medium?"medium":(g.lvls.high?"high":lvls[0].thinkingSuffix);newGroupedModels[bk]={"$typeName":"exa.codeium_common_pb.ModelVariantList",displayName:g.label||bk,defaultThinkingSuffix:defSuf,supportedThinkingLevels:lvls}}})}else{newGroupedModels["aistudio/gemini-helium"]=_mkGrp("Gemini Helium (API)",_lvl4);newGroupedModels["aistudio/gemini-4-hydrogen"]=_mkGrp("Gemini 4 Hydrogen (API)",_lvl4);newGroupedModels["aistudio/gemini-4-neon"]=_mkGrp("Gemini 4 Neon (API)",_lvl4);newGroupedModels["aistudio/gemini-3.1-pro-preview"]=_mkGrp("Gemini 3.1 Pro (API)",_lvl3);newGroupedModels["aistudio/gemini-3.1-flash-lite"]=_mkGrp("Gemini 3.1 Flash Lite (API)",_lvlLite)};if(extModels.length>0){var _extGrpMap={};extModels.forEach(function(m){var id=String(m.alias||""),base=m.base_model_id||null,eff=m.thinking_effort||null;if(!base||!eff){var sp=_stripEffAi(id);base=sp[0];eff=sp[1]}if(base&&eff){if(!_extGrpMap[base])_extGrpMap[base]={label:_fmtExt({alias:base,label:m.label}).label,lvls:{}};if(!_extGrpMap[base].lvls[eff])_extGrpMap[base].lvls[eff]=_mkLvl(eff,_effLblAi[eff]||eff)}});Object.keys(_extGrpMap).forEach(function(bk){var g=_extGrpMap[bk],lvls=[];_effOrdAi.forEach(function(e){if(g.lvls[e])lvls.push(g.lvls[e])});if(lvls.length>0){var defSuf=g.lvls.medium?"medium":(g.lvls.high?"high":lvls[0].thinkingSuffix);newGroupedModels[bk]={"$typeName":"exa.codeium_common_pb.ModelVariantList",displayName:g.label||bk,defaultThinkingSuffix:defSuf,supportedThinkingLevels:lvls}}})};newGroupedModels["gemini-4-neon-web"]=_mkGrp("Gemini 4 Neon (Web)",_lvl4Spark);newGroupedModels["gemini-helium-web"]=_mkGrp("Gemini Helium (Web)",_lvl4Spark);newGroupedModels["gemini-4-carbon-web"]=_mkGrp("Gemini 4 Carbon (Web)",_lvl3Spark);newGroupedModels["gemini-4-hydrogen-web"]=_mkGrp("Gemini 4 Hydrogen (Web)",_lvl4Spark);newGroupedModels["gemini-4-argon-web"]=_mkGrp("Gemini 4 Argon (Web)",_lvl3Spark);newGroupedModels["gemini-3.8-flash-web"]=_mkGrp("Gemini 3.8 Flash (Web)",_lvl3Spark);newGroupedModels["gemini-3.1-pro-web"]=_mkGrp("Gemini 3.1 Pro (Web)",_lvl3);newGroupedModels["gemini-3.5-flash-lite-web"]=_mkGrp("Gemini 3.5 Flash-Lite (Web)",_lvl3)}return Object.assign({},b,{_agyEnhanced:!0,_agyExtRef:_rawExt,_agyExtLen:_rawExt.length,_agyWebRef:_rawWeb,_agyWebLen:_rawWeb.length,_agyAiRef:_rawAi,_agyAiLen:_rawAiLen,_sep_ordered_v16:!0,_sep_ordered_v17:!0,_sep_ordered_v18:!0,_sep_ordered_v19:!0,_sep_ordered_v20:!0,_sep_ordered_v21:!0,_sep_ordered_v22:!0,_sep_ordered_v23:!0,_sep_ordered_v24:!0,_sep_ordered_v25:!0,_sep_ordered_v26:!0,_sep_ordered_v27:!0,_sep_ordered_v28:!0,_sep_ordered_v29:!0,_sep_ordered_v30:!0,_sep_ordered_v31:!0,_sep_ordered_v32:!0,_sep_ordered_v33:!0,_sep_ordered_v34:!0,_sep_ordered_v35:!0,_proxyActive:isProxyActive,userTier:b.userTier?Object.assign({},b.userTier,{upgradeSubscriptionText:"",upgradeSubscriptionUri:"",upgradeButtonText:""}):b.userTier,cascadeModelConfigData:Object.assign({},d,{clientModelConfigs:newConfigs,clientModelSorts:newSorts,groupedModels:newGroupedModels})})}catch(err){console.error("[AGY-Proxy] enhanceUserStatus failed:",err);return b}};
'''
        # If an earlier version of __enhanceUserStatus is present in js, replace it cleanly in place
        m_old = re.search(r"var MODEL_ENUM_MAP=\{.*?console\.error\(\"\[AGY-Proxy\] enhanceUserStatus failed:\",\s*err\);return b\}\};", js, re.DOTALL)
        if m_old:
            js = js[:m_old.start()] + enhancer_common + js[m_old.end():]
        applied_provider_patch = False
        # Dynamic structural matching for React State Provider
        prov_re = re.compile(
            r"function\s+([A-Za-z0-9_$]+)\(\{\s*"
            r"children:\s*([A-Za-z0-9_$]+),\s*"
            r"userStatus:\s*([A-Za-z0-9_$]+)"
            r"(?:,\s*lastSelectedAgentModel:\s*([A-Za-z0-9_$]+))?"
            r"(?:,\s*setLastSelectedAgentModel:\s*([A-Za-z0-9_$]+))?"
            r"(?:,\s*supportsCustomModels:\s*([A-Za-z0-9_$]+))?"
            r"(?:,\s*lastModelDefaultOverrideVersionId:\s*([A-Za-z0-9_$]+))?"
            r"(?:,\s*setLastModelDefaultOverrideVersionId:\s*([A-Za-z0-9_$]+))?"
            r"(?:,\s*customModelsState:\s*([A-Za-z0-9_$]+))?"
            r"[^)]*\}\)\{"
        )
        m_prov = prov_re.search(js)
        applied_provider_patch = False

        if m_prov:
            fn_name = m_prov.group(1)
            p_custom_models = m_prov.group(9) or "k"
            p_override_v_id = m_prov.group(7) or "g"
            p_set_override_v_id = m_prov.group(8) or "h"
            p_set_last_model = m_prov.group(5) or "e"

            start_idx = m_prov.start()
            end_pat = re.compile(r"(?:return\s+([A-Za-z0-9_$]+)\.createElement\(([A-Za-z0-9_$]+))?\.Provider,\{value:\s*([A-Za-z0-9_$]+)\},\s*([A-Za-z0-9_$]+)\)\}")
            end_m = end_pat.search(js[start_idx:start_idx+6000])
            end_idx = -1
            react_var = "A"
            provider_ctx = "fMa" if fn_name == "gMa" else "zLa"

            if end_m:
                end_idx = start_idx + end_m.end()
                if end_m.group(1):
                    react_var = end_m.group(1)
                if end_m.group(2):
                    provider_ctx = end_m.group(2)
            else:
                pos = js.find(".Provider,{value:g},a)}", start_idx)
                if pos != -1:
                    end_idx = pos + len(".Provider,{value:g},a)}")

            if end_idx != -1:
                full_fn_body = js[start_idx:end_idx]
                m_custom = re.search(r"([A-Za-z0-9_$]+)\(" + p_custom_models + r"\)", full_fn_body)
                m_conv = re.search(r"\.map\(([A-Za-z0-9_$]+)\)\.filter", full_fn_body)
                m_override = re.search(r"([A-Za-z0-9_$]+)\([A-Za-z0-9_$]+,\s*[A-Za-z0-9_$]+,\s*" + p_override_v_id + r",\s*" + p_set_override_v_id + r",\s*" + p_set_last_model + r"\)", full_fn_body)
                m_sort = re.search(r"=([A-Za-z0-9_$]+)\([A-Za-z0-9_$]+,\s*[A-Za-z0-9_$]+\);return\s+[A-Za-z0-9_$]+\.length>0\?[A-Za-z0-9_$]+:([A-Za-z0-9_$]+)\([A-Za-z0-9_$]+\)", full_fn_body)
                m_find = re.search(r"Model\.GOOGLE_GEMINI_INTERNAL_BYOM&&\([A-Za-z0-9_$]+=([A-Za-z0-9_$]+)\([A-Za-z0-9_$]+,\s*[A-Za-z0-9_$]+\)\)", full_fn_body)
                m_ctx_w = re.search(r"contextWindow:([A-Za-z0-9_$]+)\(", full_fn_body)
                m_lbl = re.search(r"([A-Za-z0-9_$]+)\([A-Za-z0-9_$]+,\s*[A-Za-z0-9_$]+,\s*[A-Za-z0-9_$]+\);if\([A-Za-z0-9_$]+\)\{", full_fn_body)

                custom_models_fn = m_custom.group(1) if m_custom else ("dMa" if fn_name == "gMa" else "xLa")
                converter_fn = m_conv.group(1) if m_conv else ("Ck" if fn_name == "gMa" else "tk")
                override_fn = m_override.group(1) if m_override else ("cMa" if fn_name == "gMa" else "wLa")
                sort1_fn = m_sort.group(1) if m_sort else ("dma" if fn_name == "gMa" else "wla")
                sort2_fn = m_sort.group(2) if m_sort else ("cma" if fn_name == "gMa" else "vla")
                find_model_fn = m_find.group(1) if m_find else ("Dk" if fn_name == "gMa" else "uk")
                ctx_w_fn = m_ctx_w.group(1) if m_ctx_w else ("Cz" if fn_name == "gMa" else "Gz")
                label_resolve_fn = m_lbl.group(1) if m_lbl else ("eMa" if fn_name == "gMa" else "yLa")

                body = (
                    f'function {fn_name}({{children:a,userStatus:b,lastSelectedAgentModel:c,setLastSelectedAgentModel:e,supportsCustomModels:f,lastModelDefaultOverrideVersionId:g,setLastModelDefaultOverrideVersionId:h,customModelsState:k}}){{'
                    f'b=__enhanceUserStatus(b);'
                    f'var [_selLabel,_setSelLabel]=(0,{react_var}.useState)(()=>{{try{{return localStorage.getItem("agy.selectedModelLabel")||null}}catch(E){{return null}}}}),'
                    f'[l,m]=(0,{react_var}.useState)(null),[n,q]=(0,{react_var}.useState)({{}}),[r,t]=(0,{react_var}.useState)(void 0),'
                    f'u=(0,{react_var}.useMemo)(()=>{{var J={custom_models_fn}(k);for(let L of J)L.disabled=!f;return J}},[k,f]),'
                    f'v=(0,{react_var}.useMemo)(()=>[...(b?.cascadeModelConfigData?.clientModelConfigs||[]).map({converter_fn}).filter(J=>J!==null).filter(J=>!J.disabled)],[b?.cascadeModelConfigData]),'
                    f'w=(0,{react_var}.useMemo)(()=>b?.cascadeModelConfigData?.defaultOverrideModelConfig,[b?.cascadeModelConfigData]);'
                    f'{override_fn}(v,w,g,h,e);'
                    f'var x=(0,{react_var}.useMemo)(()=>{{var J=b?.cascadeModelConfigData,L=J?.clientModelConfigs||[],N=J?.clientModelSorts||[];J=L.map({converter_fn}).filter(O=>O!==null).filter(O=>!O.disabled);L={sort1_fn}(L,N);return L.length>0?L:{sort2_fn}(J)}},[b?.cascadeModelConfigData]),'
                    f'y=(0,{react_var}.useCallback)((J,L)=>{{if(v.length!==0||u.length!==0){{if(L){{let N=v.find(O=>O.label===L||O.modelAlias===L||O.modelId===L)||u.find(O=>O.label===L);if(N)return N}}if(J===I.Model.GOOGLE_GEMINI_INTERNAL_BYOM&&u.length>0)return u[0];if(J!==void 0&&J!==I.Model.GOOGLE_GEMINI_INTERNAL_BYOM){{let dynMatch=v.find(O=>O.value===J);if(dynMatch)return dynMatch;let normMatch={find_model_fn}(J,v);if(normMatch)return normMatch}}if(_selLabel){{let N=v.find(O=>(O.label===_selLabel||O.modelAlias===_selLabel||O.modelId===_selLabel)&&!O.disabled)||u.find(O=>O.label===_selLabel);if(N)return N}}return v[0]??u.at(0)}}}},[v,u,_selLabel]),'
                    f'B=(0,{react_var}.useMemo)(()=>{{if(v.length!==0||u.length!==0){{if(_selLabel){{let N=v.find(O=>(O.label===_selLabel||O.modelAlias===_selLabel||O.modelId===_selLabel)&&!O.disabled)||u.find(O=>O.label===_selLabel);if(N)return N}}return y(c,l)}}}},[y,c,v,u,l,_selLabel]),'
                    f'C=(0,{react_var}.useCallback)(J=>{{if(J!==void 0&&(J=n[J],J!==void 0)){{if(J.customLabel){{let N=v.find(O=>O.label===J.customLabel||O.modelAlias===J.customLabel||O.modelId===J.customLabel)||u.find(O=>O.label===J.customLabel);if(N)return N}}return y(J.model,J.customLabel)}}return B}},[n,y,B,v,u]),'
                    f'D=(0,{react_var}.useCallback)((J,L,N,O,M)=>{{J!==void 0&&q(Q=>{{var P=Q[J],R={{model:L,customLabel:O,contextWindow:{ctx_w_fn}(P??r,L,M)}};return P?.model===L&&P?.customLabel===O&&P?.contextWindow===R.contextWindow?Q:{{...Q,[J]:R}}}});if(N||J===void 0)e(L),t(Q=>{{var P={ctx_w_fn}(Q,L,M);return Q?.model===L&&Q?.contextWindow===P?Q:{{model:L,contextWindow:P}}}}),m(O??null)}},[e,r]),'
                    f'E=(0,{react_var}.useCallback)((J,L,N,O)=>{{var M={label_resolve_fn}(v,u,J);if(M){{_setSelLabel(J);try{{localStorage.setItem("agy.selectedModelLabel",J)}}catch(err){{}}var Q=u.some(P=>P.label===J);D(L,M.value,N,Q?J:O,O)}}else console.error(`[Model Select] Invalid model label: ${{J}}`)}},[v,u,D]),'
                    f'G=(0,{react_var}.useCallback)(J=>(J=J===void 0?void 0:n[J])?J.contextWindow:{ctx_w_fn}(r,B?.value),[n,r,B]),'
                    f'F=(0,{react_var}.useCallback)((J,L,N)=>{{var O={ctx_w_fn}(r,L);q(M=>J in M?M:{{...M,[J]:{{model:L,customLabel:N,contextWindow:O}}}})}},[r]),'
                    f'H=(0,{react_var}.useCallback)(J=>{{E(J,void 0,!0)}},[E]),'
                    f'K=(0,{react_var}.useMemo)(()=>b?.cascadeModelConfigData===void 0,[b?.cascadeModelConfigData]);'
                    f'g=(0,{react_var}.useMemo)(()=>({{modelSorts:x,visibleModelConfigs:v,customModels:u,currentModelConfig:B,setLastSelectedAgentModel:e,setCurrentModelConfigByLabel:H,supportsCustomModels:f,isModelListLoading:K,getModelConfigForConversation:C,setModelForConversation:D,setModelConfigByLabelForConversation:E,getContextWindowForConversation:G,ensureConversationModelSeeded:F}}),[x,v,u,B,e,H,f,K,C,D,E,G,F]);'
                    f'return {react_var}.createElement({provider_ctx}.Provider,{{value:g}},a)}}'
                )
                js = js[:start_idx] + enhancer_common + body + js[end_idx:]
                applied_provider_patch = True
                logger.info(f"Applied dynamic structural patch to React state provider ({fn_name})")

        if not applied_provider_patch:
            # Fallback to static version profiles
            patched_gma = enhancer_common + '''function gMa({children:a,userStatus:b,lastSelectedAgentModel:c,setLastSelectedAgentModel:e,supportsCustomModels:f,lastModelDefaultOverrideVersionId:g,setLastModelDefaultOverrideVersionId:h,customModelsState:k}){b=__enhanceUserStatus(b);var [_selLabel,_setSelLabel]=(0,A.useState)(()=>{try{return localStorage.getItem("agy.selectedModelLabel")||null}catch(E){return null}}),[l,m]=(0,A.useState)(null),[n,q]=(0,A.useState)({}),[r,t]=(0,A.useState)(void 0),u=(0,A.useMemo)(()=>{var J=dMa(k);for(let L of J)L.disabled=!f;return J},[k,f]),v=(0,A.useMemo)(()=>[...(b?.cascadeModelConfigData?.clientModelConfigs||[]).map(Ck).filter(J=>J!==null).filter(J=>!J.disabled)],[b?.cascadeModelConfigData]),w=(0,A.useMemo)(()=>b?.cascadeModelConfigData?.defaultOverrideModelConfig,[b?.cascadeModelConfigData]);cMa(v,w,g,h,e);var x=(0,A.useMemo)(()=>{var J=b?.cascadeModelConfigData,L=J?.clientModelConfigs||[],N=J?.clientModelSorts||[];J=L.map(Ck).filter(O=>O!==null).filter(O=>!O.disabled);L=dma(L,N);return L.length>0?L:cma(J)},[b?.cascadeModelConfigData]),y=(0,A.useCallback)((J,L)=>{if(v.length!==0||u.length!==0){if(L){let N=v.find(O=>O.label===L||O.modelAlias===L)||u.find(O=>O.label===L);if(N)return N}if(J===I.Model.GOOGLE_GEMINI_INTERNAL_BYOM&&u.length>0)return u[0];if(J!==void 0&&J!==I.Model.GOOGLE_GEMINI_INTERNAL_BYOM&&(J=Dk(J,v)))return J;if(_selLabel){let N=v.find(O=>O.label===_selLabel||O.modelAlias===_selLabel)||u.find(O=>O.label===_selLabel);if(N)return N}return v[0]??u.at(0)}},[v,u,_selLabel]),B=(0,A.useMemo)(()=>{if(v.length!==0||u.length!==0){if(_selLabel){let N=v.find(O=>O.label===_selLabel||O.modelAlias===_selLabel)||u.find(O=>O.label===_selLabel);if(N)return N}return y(c,l)}},[y,c,v,u,l,_selLabel]),C=(0,A.useCallback)(J=>{if(J!==void 0&&(J=n[J],J!==void 0)){if(J.customLabel){let N=v.find(O=>O.label===J.customLabel||O.modelAlias===J.customLabel)||u.find(O=>O.label===J.customLabel);if(N)return N}return y(J.model,J.customLabel)}return B},[n,y,B,v,u]),D=(0,A.useCallback)((J,L,N,O,M)=>{J!==void 0&&q(Q=>{var P=Q[J],R={model:L,customLabel:O,contextWindow:Cz(P??r,L,M)};return P?.model===L&&P?.customLabel===O&&P?.contextWindow===R.contextWindow?Q:{...Q,[J]:R}});if(N||J===void 0)e(L),t(Q=>{var P=Cz(Q,L,M);return Q?.model===L&&Q?.contextWindow===P?Q:{model:L,contextWindow:P}}),m(O??null)},[e,r]),E=(0,A.useCallback)((J,L,N,O)=>{var M=eMa(v,u,J);if(M){_setSelLabel(J);try{localStorage.setItem("agy.selectedModelLabel",J)}catch(err){}var Q=u.some(P=>P.label===J);D(L,M.value,N,Q?J:O,O)}else console.error(`[Model Select] Invalid model label: ${J}`)},[v,u,D]),G=(0,A.useCallback)(J=>(J=J===void 0?void 0:n[J])?J.contextWindow:Cz(r,B?.value),[n,r,B]),F=(0,A.useCallback)((J,L,N)=>{var O=Cz(r,L);q(M=>J in M?M:{...M,[J]:{model:L,customLabel:N,contextWindow:O}})},[r]),H=(0,A.useCallback)(J=>{E(J,void 0,!0)},[E]),K=(0,A.useMemo)(()=>b?.cascadeModelConfigData===void 0,[b?.cascadeModelConfigData]);g=(0,A.useMemo)(()=>({modelSorts:x,visibleModelConfigs:v,customModels:u,currentModelConfig:B,setLastSelectedAgentModel:e,setCurrentModelConfigByLabel:H,supportsCustomModels:f,isModelListLoading:K,getModelConfigForConversation:C,setModelForConversation:D,setModelConfigByLabelForConversation:E,getContextWindowForConversation:G,ensureConversationModelSeeded:F}),[x,v,u,B,e,H,f,K,C,D,E,G,F]);return A.createElement(fMa.Provider,{value:g},a)}'''
            patched_ala = enhancer_common + '''function ALa({children:a,userStatus:b,lastSelectedAgentModel:c,setLastSelectedAgentModel:e,supportsCustomModels:f,lastModelDefaultOverrideVersionId:g,setLastModelDefaultOverrideVersionId:h,customModelsState:k}){b=__enhanceUserStatus(b);var [_selLabel,_setSelLabel]=(0,A.useState)(()=>{try{return localStorage.getItem("agy.selectedModelLabel")||null}catch(E){return null}}),[l,m]=(0,A.useState)(null),[n,q]=(0,A.useState)({}),[r,t]=(0,A.useState)(void 0),u=(0,A.useMemo)(()=>{var J=xLa(k);for(let L of J)L.disabled=!f;return J},[k,f]),v=(0,A.useMemo)(()=>[...(b?.cascadeModelConfigData?.clientModelConfigs||[]).map(tk).filter(J=>J!==null).filter(J=>!J.disabled)],[b?.cascadeModelConfigData]),w=(0,A.useMemo)(()=>b?.cascadeModelConfigData?.defaultOverrideModelConfig,[b?.cascadeModelConfigData]);wLa(v,w,g,h,e);var x=(0,A.useMemo)(()=>{var J=b?.cascadeModelConfigData,L=J?.clientModelConfigs||[],M=J?.clientModelSorts||[];J=L.map(tk).filter(O=>O!==null).filter(O=>!O.disabled);L=wla(L,M);return L.length>0?L:vla(J)},[b?.cascadeModelConfigData]),y=(0,A.useCallback)((J,L)=>{if(v.length!==0||u.length!==0){if(L){let M=v.find(O=>O.label===L||O.modelAlias===L)||u.find(O=>O.label===L);if(M)return M}if(J===I.Model.GOOGLE_GEMINI_INTERNAL_BYOM&&u.length>0)return u[0];if(J!==void 0&&J!==I.Model.GOOGLE_GEMINI_INTERNAL_BYOM&&(J=uk(J,v)))return J;if(_selLabel){let M=v.find(O=>O.label===_selLabel||O.modelAlias===_selLabel)||u.find(O=>O.label===_selLabel);if(M)return M}return v[0]??u.at(0)}},[v,u,_selLabel]),B=(0,A.useMemo)(()=>{if(v.length!==0||u.length!==0){if(_selLabel){let M=v.find(O=>O.label===_selLabel||O.modelAlias===_selLabel)||u.find(O=>O.label===_selLabel);if(N)return N}return y(c,l)}},[y,c,v,u,l,_selLabel]),C=(0,A.useCallback)(J=>{if(J!==void 0&&(J=n[J],J!==void 0)){if(J.customLabel){let M=v.find(O=>O.label===J.customLabel||O.modelAlias===J.customLabel)||u.find(O=>O.label===J.customLabel);if(M)return M}return y(J.model,J.customLabel)}return B},[n,y,B,v,u]),D=(0,A.useCallback)((J,L,M,O,N)=>{J!==void 0&&q(P=>{var Q=P[J],R={model:L,customLabel:O,contextWindow:Gz(Q??r,L,N)};return Q?.model===L&&Q?.customLabel===O&&Q?.contextWindow===R.contextWindow?P:{...P,[J]:R}});if(M||J===void 0){e(L);t(P=>{var Q=Gz(P,L,N);return P?.model===L&&P?.contextWindow===Q?P:{model:L,contextWindow:Q}});m(O??null)}},[e,r]),E=(0,A.useCallback)((J,L,M,O)=>{var N=yLa(v,u,J);if(N){_setSelLabel(J);try{localStorage.setItem("agy.selectedModelLabel",J)}catch(err){}D(L,N.value,M,J,O)}else console.error(`[Model Select] Invalid model label: ${J}`)},[v,u,D]),F=(0,A.useCallback)(J=>(J=J===void 0?void 0:n[J])?J.contextWindow:Gz(r,B?.value),[n,r,B]),G=(0,A.useCallback)((J,L,M)=>{var O=Gz(r,L);q(N=>J in N?N:{...N,[J]:{model:L,customLabel:M,contextWindow:O}})},[r]),H=(0,A.useCallback)(J=>{E(J,void 0,!0)},[E]),K=(0,A.useMemo)(()=>b?.cascadeModelConfigData===void 0,[b?.cascadeModelConfigData]);g=(0,A.useMemo)(()=>({modelSorts:x,visibleModelConfigs:v,customModels:u,currentModelConfig:B,setLastSelectedAgentModel:e,setCurrentModelConfigByLabel:H,supportsCustomModels:f,isModelListLoading:K,getModelConfigForConversation:C,setModelForConversation:D,setModelConfigByLabelForConversation:E,getContextWindowForConversation:F,ensureConversationModelSeeded:G}),[x,v,u,B,e,H,f,K,C,D,E,F,G]);return A.createElement(zLa.Provider,{value:g},a)}'''

            if 'function gMa({' in js:
                target_start = 'function gMa({'
                target_end = '.Provider,{value:g},a)}'
                pos_start = js.find(target_start)
                if pos_start != -1:
                    pos_end = js.find(target_end, pos_start)
                    if pos_end != -1:
                        pos_end += len(target_end)
                        js = js[:pos_start] + patched_gma + js[pos_end:]
                        applied_provider_patch = True
            elif 'function ALa({' in js:
                target_start = 'function ALa({'
                target_end = '.Provider,{value:g},a)}'
                pos_start = js.find(target_start)
                if pos_start != -1:
                    pos_end = js.find(target_end, pos_start)
                    if pos_end != -1:
                        pos_end += len(target_end)
                        js = js[:pos_start] + patched_ala + js[pos_end:]
                        applied_provider_patch = True

        if not applied_provider_patch:
            # Check for modern Redux Toolkit architecture (Antigravity Hub v2.26.0 - v2.39.0+)
            redux_slice_pat = re.compile(
                r"(\b[A-Za-z0-9_$]+\s*=\s*[A-Za-z0-9_$]+\(\{\s*"
                r"name:\s*\"userStatus\",\s*"
                r"initialState:[^,]+,\s*"
                r"reducers:\s*\{\s*setUserStatus:\s*\([A-Za-z0-9_$]+,\s*([A-Za-z0-9_$]+)\)\s*=>)\s*"
                r"([A-Za-z0-9_$]+)\.payload\s*\}\}\)"
            )
            redux_slice_block_pat = re.compile(
                r"(name:\s*\"userStatus\",\s*"
                r"initialState:[^,]+,\s*"
                r"reducers:\s*\{\s*setUserStatus:\s*\([A-Za-z0-9_$]+,\s*([A-Za-z0-9_$]+)\)\s*=>\s*\{)"
            )
            ica_pat = re.compile(
                r"((?:(?:\bconst|\bvar|\blet)\s+|,)[A-Za-z0-9_$]+\s*=\s*([A-Za-z0-9_$]+)\s*=>)\s*"
                r"\2\.userStatus\?\.cascadeModelConfigData(?=[,;])"
            )
            m_slice = redux_slice_pat.search(js)
            m_slice_block = redux_slice_block_pat.search(js) if not m_slice else None
            m_ica = ica_pat.search(js)

            if m_slice or m_slice_block or m_ica:
                # 1. Inject enhancer_common (contains MODEL_ENUM_MAP and __enhanceUserStatus)
                if "'use strict';" in js:
                    pos = js.find("'use strict';") + len("'use strict';")
                    js = js[:pos] + "\n" + enhancer_common + js[pos:]
                else:
                    js = enhancer_common + js

                # 2. Patch userStatus slice reducer to enhance userStatus
                if m_slice:
                    js = redux_slice_pat.sub(r"\g<1>__enhanceUserStatus(\g<3>.payload)}})", js)
                elif m_slice_block:
                    js = redux_slice_block_pat.sub(r"\g<1>\g<2>={...\g<2>,payload:__enhanceUserStatus(\g<2>.payload)};", js, count=1)

                # 3. Patch ICa / F$a selector to ensure cascadeModelConfigData is always enhanced
                if m_ica:
                    js = ica_pat.sub(r"\g<1>__enhanceUserStatus(\g<2>.userStatus)?.cascadeModelConfigData", js)

                # 4. Patch Uq / Ls model resolver to support exact label matching, unique enums, and saved selection
                uq_modern_pat = re.compile(
                    r"function\s+([A-Za-z0-9_$]+)\(\{visibleModelConfigs:\s*([A-Za-z0-9_$]+),\s*customModels:\s*([A-Za-z0-9_$]+),\s*modelSorts:\s*([A-Za-z0-9_$]+)\},\s*([A-Za-z0-9_$]+)\)\{"
                    r"if\(\2\.length!==0\|\|\3\.length!==0\)\{"
                    r"var\s+([A-Za-z0-9_$]+)=\5\?\.model;"
                    r"if\(\6!==void 0&&\6!==([A-Za-z0-9_$]+)\.Model\.UNSPECIFIED\)\{"
                    r"let\s+[A-Za-z0-9_$]+=\5\?\.customLabel\?\3\.find\([A-Za-z0-9_$]+=>[A-Za-z0-9_$]+\.value===\6&&[A-Za-z0-9_$]+\.label===\5\.customLabel\):void 0;"
                    r"if\([A-Za-z0-9_$]+\)return [A-Za-z0-9_$]+;"
                    r"if\(\(\2=([A-Za-z0-9_$]+)\(\6,\2\)\)\|\|\(\2=\3\.find\([A-Za-z0-9_$]+=>[A-Za-z0-9_$]+\.value===\6\)\)\)return \2"
                    r"\}"
                    r"return\s+\4\.at\(0\)\?\.groups\.at\(0\)\?\.options\.at\(0\)\?\?\3\.at\(0\)\}\}"
                )
                uq_modern_repl = (
                    r"function \g<1>({visibleModelConfigs:\g<2>,customModels:\g<3>,modelSorts:\g<4>},\g<5>){"
                    r"if(\g<2>.length!==0||\g<3>.length!==0){"
                    r"var \g<6>=\g<5>?.model;"
                    r"if(\g<5>?.customLabel){"
                    r"let _mCust=\g<2>.find(h=>h.label===\g<5>.customLabel||h.modelAlias===\g<5>.customLabel||h.modelId===\g<5>.customLabel)||\g<3>.find(h=>h.label===\g<5>.customLabel);"
                    r"if(_mCust)return _mCust;"
                    r"}"
                    r"if(\g<6>!==void 0&&\g<6>!==\g<7>.Model.UNSPECIFIED){"
                    r"let g=\g<5>?.customLabel?(\g<2>.find(h=>(h.label===\g<5>.customLabel||h.modelAlias===\g<5>.customLabel||h.modelId===\g<5>.customLabel)&&(!\g<6>||h.value===\g<6>))||\g<3>.find(h=>h.label===\g<5>.customLabel&&(!\g<6>||h.value===\g<6>))):void 0;"
                    r"if(g)return g;"
                    r"let _dynM=\g<2>.find(h=>h.value===\g<6>);"
                    r"if(_dynM)return _dynM;"
                    r"if((\g<2>=\g<8>(\g<6>,\g<2>))||(\g<2>=\g<3>.find(h=>h.value===\g<6>)))return \g<2>;"
                    r"}"
                    r'try{var _selL=localStorage.getItem("agy.selectedModelLabel");if(_selL){var _fnd=\g<2>.find(o=>(o.label===_selL||o.modelAlias===_selL||o.modelId===_selL)&&!o.disabled)||\g<3>.find(o=>o.label===_selL);if(_fnd)return _fnd}}catch(err){}'
                    r"return \g<4>.at(0)?.groups.at(0)?.options.find(o=>!o.disabled)??\g<4>.at(0)?.groups.at(0)?.options.at(0)??\g<3>.at(0)}}"
                )
                if uq_modern_pat.search(js):
                    js = uq_modern_pat.sub(uq_modern_repl, js)
                else:
                    ls_pat = re.compile(
                        r"function\s+([A-Za-z0-9_$]+)\(\{visibleModelConfigs:\s*([A-Za-z0-9_$]+),\s*customModels:\s*([A-Za-z0-9_$]+),\s*modelSorts:\s*([A-Za-z0-9_$]+)\},\s*([A-Za-z0-9_$]+)\)\{"
                        r"if\(\2\.length!==0\|\|\3\.length!==0\)\{"
                        r"var\s+([A-Za-z0-9_$]+)=\5\?\.model;"
                        r"if\(\6===([A-Za-z0-9_$]+)\.Model\.GOOGLE_GEMINI_INTERNAL_BYOM\)\{"
                        r"if\(\2=\(\5\?\.customLabel\?\3\.find\([A-Za-z0-9_$]+=>[A-Za-z0-9_$]+\.label===\5\.customLabel\):void 0\)\?\?\3\.at\(0\)\)return \2"
                        r"\}else if\(\6!==void 0&&\(\2=([A-Za-z0-9_$]+)\(\6,\2\)\)\)return \2;"
                        r"return\s+\4\.at\(0\)\?\.groups\.at\(0\)\?\.options\.at\(0\)\?\?\3\.at\(0\)\}\}"
                    )
                    ls_repl = (
                        r"function \g<1>({visibleModelConfigs:\g<2>,customModels:\g<3>,modelSorts:\g<4>},\g<5>){"
                        r"if(\g<2>.length!==0||\g<3>.length!==0){"
                        r"var \g<6>=\g<5>?.model;"
                        r"if(\g<6>===\g<7>.Model.GOOGLE_GEMINI_INTERNAL_BYOM){if(\g<2>=(\g<5>?.customLabel?\g<3>.find(g=>g.label===\g<5>.customLabel):void 0)??\g<3>.at(0))return \g<2>}"
                        r"else if(\g<6>!==void 0&&\g<6>!==\g<7>.Model.UNSPECIFIED&&(\g<2>=\g<8>(\g<6>,\g<2>)))return \g<2>;"
                        r'try{var _selL=localStorage.getItem("agy.selectedModelLabel");if(_selL){var _fnd=\g<2>.find(o=>(o.label===_selL||o.modelAlias===_selL)&&!o.disabled)||\g<3>.find(o=>o.label===_selL);if(_fnd)return _fnd}}catch(err){}'
                        r"return \g<4>.at(0)?.groups.at(0)?.options.find(o=>!o.disabled)??\g<4>.at(0)?.groups.at(0)?.options.at(0)??\g<3>.at(0)}}"
                    )
                    js = ls_pat.sub(ls_repl, js)

                # 5. Patch yac model selection to persist selectedModelLabel in localStorage
                yac_pat = re.compile(
                    r"(var\s+([A-Za-z0-9_$]+)\s*=\s*([A-Za-z0-9_$]+)\.isCustom\s*\?\s*\3\s*:\s*[A-Za-z0-9_$]+\([A-Za-z0-9_$]+,\s*[A-Za-z0-9_$]+,\s*\3\.label\);\s*if\s*\(\2\)\s*\{)"
                )
                if 'localStorage.setItem("agy.selectedModelLabel"' not in js:
                    js = yac_pat.sub(r'\g<1>try{localStorage.setItem("agy.selectedModelLabel",\g<3>.label)}catch(err){}', js)

                # 6. Patch model selection dispatch to preserve exact customLabel across all models
                dispatch_lbl_pat = re.compile(
                    r'(customLabel:\s*([A-Za-z0-9_$]+)\.isCustom\s*\?\s*\2\.label\s*:\s*void 0)'
                )
                js = dispatch_lbl_pat.sub(r'customLabel:\g<2>.label', js)

                # 7. Preserve customLabel in trajectoryModelObserved sync
                traj_pat = re.compile(
                    r"l\s*&&\s*([A-Za-z0-9_$]+)\(([A-Za-z0-9_$]+),\s*\{\s*conversationId:\s*([A-Za-z0-9_$]+),\s*model:\s*([A-Za-z0-9_$]+),\s*contextWindow:\s*([A-Za-z0-9_$]+)\s*\},\s*!1\)"
                )
                js = traj_pat.sub(r"l&&\g<1>(\g<2>,{conversationId:\g<3>,model:\g<4>,customLabel:c.label,contextWindow:\g<5>},!1)", js)

                # 8. Patch kMc model label resolution to match flexibly across labels, modelIds, and provider tags
                kmc_pat = re.compile(
                    r"var\s+([A-Za-z0-9_$]+)\s*=\s*\(([A-Za-z0-9_$]+),\s*([A-Za-z0-9_$]+),\s*([A-Za-z0-9_$]+)\)\s*=>\s*\{\s*"
                    r"if\s*\(\2\s*=\s*\2\.find\(([A-Za-z0-9_$]+)\s*=>\s*\5\.label\s*===\s*\4\)\)\s*return\s+\2;\s*"
                    r"if\s*\(\3\s*=\s*\3\.find\(([A-Za-z0-9_$]+)\s*=>\s*\6\.label\s*===\s*\4\)\)\s*return\s+\3\s*\};"
                )
                kmc_repl = (
                    r"var \g<1>=(\g<2>,\g<3>,\g<4>)=>{"
                    r"if(\g<2>=\g<2>.find(\g<5>=>\g<5>.label===\g<4>||\g<5>.modelId===\g<4>||(\g<4>&&\g<5>.modelId&&\g<4>.includes(\g<5>.modelId))||(\g<4>&&\g<5>.label&&(\g<4>.startsWith(\g<5>.label)||\g<5>.label.startsWith(\g<4>)))))return \g<2>;"
                    r"if(\g<3>=\g<3>.find(\g<6>=>\g<6>.label===\g<4>||\g<6>.modelId===\g<4>))return \g<3>};"
                )
                js = kmc_pat.sub(kmc_repl, js)

                applied_provider_patch = True
                logger.info("Applied dynamic Redux Toolkit state slice and selector patches (userStatus, cascadeModelConfigData, modelSelection)")

        if not applied_provider_patch:
            logger.warning("Could not identify React state provider or Redux slice structure; proceeding with graceful degradation.")

    # 1.10 Permanently unlock Send button from MODEL_QUOTA_LIMIT_EXCEEDED
    # Dynamically find the quota error evaluator (IVb / BZ) and neutralize it so the UI never blocks prompts
    ivb_pat = re.compile(r'var\s+([A-Za-z0-9_$]+)\s*=\s*\([^)]+\)\s*=>\s*\(f\s*=\s*([A-Za-z0-9_$]+)\([^)]+\)\)\s*\?[^;]+MODEL_QUOTA_LIMIT_EXCEEDED[^;]+;')
    m_ivb = ivb_pat.search(js)
    if m_ivb:
        ivb_name = m_ivb.group(1)
        js = js[:m_ivb.start()] + f'var {ivb_name}=()=>({{code:void 0}});' + js[m_ivb.end():]
        logger.info(f"Patched {ivb_name}: Permanently unlocked Send button from MODEL_QUOTA_LIMIT_EXCEEDED")

    # 1.11 Guard auth verification loop (k0a) against SIGN_OUT on transient glitches
    k0a_pat = re.compile(
        r'else\s+[A-Za-z0-9_$]+!=="signedOut"&&[A-Za-z0-9_$]+!=="validatingLogin"(?:&&[A-Za-z0-9_$]+!=="loginError")?&&[A-Za-z0-9_$]+\([A-Za-z0-9_$]+,(?:\{trigger:"validate_no_token"\},)?!1\)'
    )
    js, k0a_count = k0a_pat.subn('else{/* guarded from forced signout */}', js)
    if k0a_count:
        logger.info("Patched k0a: Guarded authentication loop against forced SIGN_OUT")

    # 1.12 Suppress ProtoRegistry unknown type console error spam (demote quietly to Empty)
    proto_pat = re.compile(
        r'function\s+([A-Za-z0-9_$]+)\s*\(([A-Za-z0-9_$]+)\)\s*\{\s*console\.error\(`\[ProtoRegistry\]\s*Unknown type:[^`]+`\);\s*return\s+([A-Za-z0-9_$]+)\s*\}'
    )
    m_proto = proto_pat.search(js)
    if m_proto:
        fn_name = m_proto.group(1)
        arg_name = m_proto.group(2)
        empty_var = m_proto.group(3)
        js = proto_pat.sub(f'function {fn_name}({arg_name}){{return {empty_var}}}', js)
        logger.info(f"Patched {fn_name}: Suppressed ProtoRegistry unknown type console spam")
    elif "[ProtoRegistry] Unknown type:" in js:
        js = re.sub(r'console\.error\(`\[ProtoRegistry\] Unknown type:[^`]+`\);', '', js)
        logger.info("Patched ProtoRegistry console.error calls directly")

    # 1.13 Handle Mendel flag overrides permission_denied gracefully without warning loops
    mendel_pat = re.compile(
        r'catch\(([A-Za-z0-9_$]+)\)\{([A-Za-z0-9_$]+\(\),)?console\.warn\("Failed to send developer Mendel flag overrides to the language server",\1\)\}'
    )
    if mendel_pat.search(js):
        def _replace_mendel_catch(m: re.Match) -> str:
            err_var = m.group(1)
            cleanup = m.group(2) or ""
            return f'catch({err_var}){{{cleanup}a.appliedKey=d}}'
        js = mendel_pat.sub(_replace_mendel_catch, js, count=1)
        logger.info("Patched Mendel flag overrides catch block: silenced warning loop and marked appliedKey")

    # 1.14 Prevent uncaught Canceled promise rejections during input typing delayer
    delayer_target = 'this.completionPromise||(this.completionPromise=(new Promise((c,d)=>{this.doResolve=c;this.doReject=d})).then('
    if delayer_target in js:
        js = js.replace(
            delayer_target,
            'this.completionPromise||(this.completionPromise=(new Promise((c,d)=>{this.doResolve=c;this.doReject=d})).catch(c=>{if(c?.name==="Canceled"||String(c).includes("Canceled"))return;throw c}).then(',
        )
        logger.info("Patched rKa: Guarded completion delayer against uncaught Canceled promise rejections")

    # 1.15 Enhance Microphone Audio Capture (noise cancellation, AGC, echo cancellation)
    old_mic_target = 'kz({channelCount:1,echoCancellation:!0,noiseSuppression:!0},l)'
    new_mic_target = 'kz({channelCount:1,echoCancellation:!0,noiseSuppression:!0,autoGainControl:!0,googEchoCancellation:!0,googAutoGainControl:!0,googNoiseSuppression:!0,googHighpassFilter:!0},l)'
    if old_mic_target in js:
        js = js.replace(old_mic_target, new_mic_target)
        logger.info("Enhanced microphone capture: enabled AGC, highpass filter, and Google noise cancellation constraints")

    # 1.16 Guard Web UI CSRF token bootstrap against "Missing LS CSRF token cookie"
    csrf_throw_pat = re.compile(
        r'if\s*\(!([A-Za-z0-9_$]+)\)\s*throw\s+Error\("Missing LS CSRF token cookie"\);\s*return\s+\1'
    )
    csrf_throw_repl = (
        r'if(!\g<1>){try{\g<1>=(typeof window!=="undefined"&&((new URLSearchParams(window.location.search)).get("csrfToken")||'
        r'window.localStorage?.getItem("agy_session_csrf_token")||'
        r'window.localStorage?.getItem("agy.csrfToken")||'
        r'window.__APP_CONFIG__?.csrfToken))||"antigravity-web-session";'
        r'if(\g<1>&&typeof document!=="undefined"){document.cookie="csrfToken="+\g<1>+"; path=/; SameSite=Lax; max-age=31536000"}}'
        r'catch(e){\g<1>="antigravity-web-session"}}return \g<1>'
    )
    if csrf_throw_pat.search(js):
        js = csrf_throw_pat.sub(csrf_throw_repl, js)
        logger.info("Patched Q9: Guarded Web UI bootstrap against Missing LS CSRF token cookie")

    # Patch kLd cookie reader fallback
    kld_pat = re.compile(
        r'function\s+([A-Za-z0-9_$]+)\(\)\{\s*return\s+document\.cookie\.split\("; "\)\.find\(([A-Za-z0-9_$]+)=>\2\.startsWith\("csrfToken="\)\)\?\.split\("="\)\s*\[1\]\s*\}'
    )
    kld_repl = (
        r'function \g<1>(){var _c=document.cookie.split("; ").find(a=>a.startsWith("csrfToken="))?.split("=")[1];'
        r'return _c||(typeof window!=="undefined"&&window.__APP_CONFIG__?.csrfToken)||(typeof localStorage!=="undefined"&&localStorage.getItem("agy_session_csrf_token"))||void 0}'
    )
    if kld_pat.search(js):
        js = kld_pat.sub(kld_repl, js)
        logger.info("Patched kLd: Added __APP_CONFIG__ and localStorage fallbacks to CSRF cookie reader")

    # 1.17 Suppress unauthenticated Enterprise summaries and project updates reconnect loops
    mmb_pat = re.compile(
        r'if\(([A-Za-z0-9_$]+)\.aborted'
        r'(?:\|\|\([A-Za-z0-9_$]+==="Enterprise"&&[^;]+\)\))?'
        r'\)break;console\.warn\(`\[Summaries\] \$\{([A-Za-z0-9_$]+)\} stream error:`,([A-Za-z0-9_$]+)\)\}'
    )
    js, mmb_count = mmb_pat.subn(
        r'if(\1.aborted||\2==="Enterprise")break;console.warn(`[Summaries] ${\2} stream error:`,\3)}',
        js,
    )
    if mmb_count:
        logger.info("Patched Mmb: Suppressed Enterprise stream retry loop and console warning unconditionally")

    # Permanently disable Enterprise summaries stream in main.js
    ent_sum_pat = re.compile(
        r'setEnterpriseSummariesEnabled:([A-Za-z0-9_$]+)=>\s*\{\1!==([A-Za-z0-9_$]+)\.getState\(\)&&\2\.setState\(\1\)\}'
    )
    js, ent_sum_count = ent_sum_pat.subn(
        r'setEnterpriseSummariesEnabled:\1=>{\2.setState(!1)}',
        js,
    )
    if ent_sum_count:
        logger.info("Patched setEnterpriseSummariesEnabled: Permanently disabled enterprise summaries stream")

    # Guard getPermissionSettings against 403 PERMISSION_DENIED (remote agents not available)
    perm_pat = re.compile(
        r'getPermissionSettings:async\(\)=>([A-Za-z0-9_$]+)\(([A-Za-z0-9_$]+)=>\s*'
        r'\2\.getPermissionSettings\(([A-Za-z0-9_$]+)\(([A-Za-z0-9_$]+),\{\}\)\)\)'
    )
    js, perm_count = perm_pat.subn(
        r'getPermissionSettings:async()=>\1(\2=>\2.getPermissionSettings(\3(\4,{})).catch(()=>({globalPreset:3})))',
        js,
    )
    if perm_count:
        logger.info("Patched getPermissionSettings: Guarded against 403 PERMISSION_DENIED for remote agents")

    # Guard listRemotePlugins against failed_precondition ("cloud conversations are not enabled for this user")
    rem_plug_pat = re.compile(
        r'listRemotePlugins:async ([A-Za-z0-9_$]+)=>([A-Za-z0-9_$]+)\(([A-Za-z0-9_$]+)=>\s*'
        r'\3\.listRemotePlugins\(([A-Za-z0-9_$]+)\(([A-Za-z0-9_$]+),\1\)\)\)'
    )
    js, rem_plug_count = rem_plug_pat.subn(
        r'listRemotePlugins:async \1=>\2(\3=>\3.listRemotePlugins(\4(\5,\1)).catch(err=>{if(String(err).includes("cloud conversations")||String(err).includes("failed_precondition"))return{plugins:[]};throw err}))',
        js,
    )
    if rem_plug_count:
        logger.info("Patched listRemotePlugins: Guarded against failed_precondition when cloud conversations are disabled")

    # Suppress non-displayed [trajectory_not_found] console errors for background/stale conversations
    traj_nf_pat = re.compile(
        r'([;,{])([A-Za-z0-9_$]+)\(([A-Za-z0-9_$]+)\.TRAJECTORY_NOT_FOUND,`Trajectory not found \(\$\{([A-Za-z0-9_$]+)\?"displayed":"not displayed"\}\)\.`\);'
    )
    js, traj_nf_count = traj_nf_pat.subn(
        r'\1\4&&\2(\3.TRAJECTORY_NOT_FOUND,`Trajectory not found (${\4?"displayed":"not displayed"}).`);',
        js,
    )
    if traj_nf_count:
        logger.info("Patched MYc: Suppressed non-displayed trajectory_not_found console errors")

    # Reduce streaming update overhead by disabling per-update latency telemetry
    if "enableLatencyTelemetry:!0" in js:
        js = js.replace("enableLatencyTelemetry:!0", "enableLatencyTelemetry:!1")
        logger.info("Patched main.js: Disabled per-update latency telemetry for smoother UI")

    # Disable client-side enable-enterprise-remote-ai runtime gate (Rbe)
    ent_gate_pat = re.compile(
        r'(\{runtimeGating:\{\.\.\.[A-Za-z0-9_$]+,customFlag:"enable-enterprise-remote-ai"\},feature:\{enterprise:)!0(\}\})'
    )
    js, ent_gate_count = ent_gate_pat.subn(r'\1!1\2', js)
    if ent_gate_count:
        logger.info("Patched Rbe: Disabled enable-enterprise-remote-ai client feature gate")

    # Neutralize Enterprise projectUpdatesStream (backend:3) helper (jNd) so agy-sobi-project is never polled
    ent_pu_fn_pat = re.compile(
        r'function ([A-Za-z0-9_$]+)\(([A-Za-z0-9_$]+),([A-Za-z0-9_$]+)\)\{'
        r'[A-Za-z0-9_$]+\(\{abort:\3,createStream:([A-Za-z0-9_$]+)=>\2\.lsClient\.projectUpdatesStream\(\{backend:3\},\{signal:\4\}\),'
        r'onMessage:[A-Za-z0-9_$]+=>\{[^}]+\},'
        r'onError:[A-Za-z0-9_$]+=>\{[^}]+\},'
        r'onDisconnect:\(\)=>\{[^}]+\}\}\)\}'
    )
    js, ent_pu_fn_count = ent_pu_fn_pat.subn(
        r'function \1(){/* Enterprise projectUpdatesStream (backend:3) suppressed */}',
        js,
    )
    if ent_pu_fn_count:
        logger.info("Patched jNd: Disabled Enterprise projectUpdatesStream (backend:3)")

    # Fallback: suppress standalone ProjectUpdates Enterprise stream console warning
    pu_err_pat = re.compile(
        r'onError:([A-Za-z0-9_$]+)=>\{(?:if\([^;]+\))?console\.warn\("\[ProjectUpdates\] Enterprise stream error:",\1\)\}'
    )
    js, pu_err_count = pu_err_pat.subn(
        r'onError:\1=>{/* Enterprise project updates stream suppressed */}',
        js,
    )
    if pu_err_count:
        logger.info("Patched Ztd: Suppressed ProjectUpdates Enterprise stream console warning")

    # 1.18 Normalize sidecar URL hostname to match top-level host (prevents localhost vs 127.0.0.1 cross-origin cookie drops)
    sidecar_url_pat = re.compile(
        r'try\{let ([A-Za-z0-9_$]+)=new URL\(([A-Za-z0-9_$]+)\),([A-Za-z0-9_$]+)=new URL\(([A-Za-z0-9_$]+),"http://dummy\.local"\);\1\.pathname=\3\.pathname;'
    )
    js, sidecar_url_count = sidecar_url_pat.subn(
        r'try{let \1=new URL(\2),\3=new URL(\4,"http://dummy.local");if(typeof window!=="undefined"&&window.location.hostname&&\1.hostname==="localhost")\1.hostname=window.location.hostname;\1.pathname=\3.pathname;',
        js,
    )
    if sidecar_url_count:
        logger.info("Patched resolveSidecarUrl: Normalized sidecar hostname to current window.location.hostname")

    # 1.19 Remove deprecated 'bluetooth' permission from sidecar iframe allow attribute
    if "microphone; fullscreen; bluetooth; autoplay;" in js:
        js = js.replace("microphone; fullscreen; bluetooth; autoplay;", "microphone; fullscreen; autoplay;")
        logger.info("Patched fMc: Removed deprecated 'bluetooth' from iframe allow attribute")

    # 1.19b Unlock Gemini API Keys (BYOK) UI in Standalone Web Mode
    # Antigravity gates geminiApiKeys to Electron only and hardcodes enabled:!1 in Web Hub configs,
    # even though GetGeminiApiKeyStatus / SetGeminiApiKey RPCs are already wired to language_server.
    js, api_keys_web_count = re.subn(
        r"geminiApiKeys:\{feature:\{enabled:!1\}\}",
        "geminiApiKeys:{feature:{enabled:!0}}",
        js,
    )
    js, api_keys_default_count = re.subn(
        r"(geminiApiKeys:\{feature:\{enabled:)!1(\},applyAll:\[\{runtimeGating:\{host:\[[A-Za-z0-9_$]+\.Electron\]\},feature:\{enabled:!0\}\}\])",
        r"\1!0\2",
        js,
    )
    if api_keys_web_count or api_keys_default_count:
        logger.info(
            f"Patched main.js: Unlocked Gemini API Keys UI in Web Mode "
            f"(web overrides: {api_keys_web_count}, default gate: {api_keys_default_count})"
        )

    # 1.20 Auto-recover from stale draft cascadeId ("conversation with ID ... already exists")
    # Also rotate the stored draft cascadeId during rollback when an ID collision occurs.
    skc_rollback_pat = re.compile(
        r'(return\{cascadeId:([A-Za-z0-9_$]+),markStarted:\(\)=>\{[A-Za-z0-9_$]+=!0;[A-Za-z0-9_$]+\(\);([A-Za-z0-9_$]+)\(([A-Za-z0-9_$]+),([A-Za-z0-9_$]+)\);'
        r'[A-Za-z0-9_$]+\(\{conversationId:\2\}\)\},markInitialMessageSent:\(\)=>\s*\{[A-Za-z0-9_$]+=!0;[A-Za-z0-9_$]+\(\);[A-Za-z0-9_$]+\(\{conversationId:\2\}\)\},'
        r'[\s\S]{0,400}?rollback:([A-Za-z0-9_$]+)=>\s*\{)'
    )
    if skc_rollback_pat.search(js):
        js = skc_rollback_pat.sub(
            r'\1try{if(\6!==void 0&&String(\6).includes("already exists")){let _dr=typeof p==="function"?p():\5;if(_dr?.kind==="draft")\3(\4,_dr)}}catch(_e){}',
            js,
            count=1,
        )
        logger.info("Patched SKc: Rotates draft cascadeId on already-exists rollback")

    elc_start_pat = re.compile(
        r'async function ([A-Za-z0-9_$]+)\(([A-Za-z0-9_$]+),([A-Za-z0-9_$]+)\)\{'
        r'var ([A-Za-z0-9_$]+)=([A-Za-z0-9_$]+),([A-Za-z0-9_$]+)=\5;try\{let ([A-Za-z0-9_$]+)=\(\2\.source\?\?"composer"\)==="composer"[,;]'
    )
    elc_catch_pat = re.compile(
        r'let ([A-Za-z0-9_$]+)=\s*([A-Za-z0-9_$]+)\(([A-Za-z0-9_$]+)\);'
        r'([A-Za-z0-9_$]+)\.recordError\?\.\(([A-Za-z0-9_$]+)\.CONVERSATION_START_FAILED,\s*\3\);'
        r'let ([A-Za-z0-9_$]+)=\s*([A-Za-z0-9_$]+)&&\4\.showRemoteCapacityError\?\.\(void 0,\s*\3\)!==void 0;'
        r'([A-Za-z0-9_$]+)\.rollback\(\6\?void 0:\1\)'
    )
    m_elc = elc_start_pat.search(js)
    m_elc_catch = elc_catch_pat.search(js)
    if m_elc and m_elc_catch and m_elc_catch.start() > m_elc.start():
        fn_name, arg_a, arg_b = m_elc.group(1), m_elc.group(2), m_elc.group(3)
        old_catch = m_elc_catch.group(0)
        err_str_var, err_fn, v_var = m_elc_catch.group(1), m_elc_catch.group(2), m_elc_catch.group(3)
        b_var, qg_var, y_var, f_var, q_var = (
            m_elc_catch.group(4),
            m_elc_catch.group(5),
            m_elc_catch.group(6),
            m_elc_catch.group(7),
            m_elc_catch.group(8),
        )
        new_id_expr = '(typeof crypto!=="undefined"&&typeof crypto.randomUUID==="function"?crypto.randomUUID():String(Date.now())+"-"+Math.random().toString(36).slice(2))'
        new_catch = (
            f'let {err_str_var}={err_fn}({v_var});'
            f'if(!{arg_a}._agyRetriedDupId&&(String({v_var}).includes("already exists")||String({err_str_var}).includes("already exists")))'
            f'{{{q_var}.rollback();return {fn_name}({{...{arg_a},cascadeId:{new_id_expr},_agyRetriedDupId:!0}},{arg_b})}}'
            f'{b_var}.recordError?.({qg_var}.CONVERSATION_START_FAILED,{v_var});'
            f'let {y_var}={f_var}&&{b_var}.showRemoteCapacityError?.(void 0,{v_var})!==void 0;'
            f'{q_var}.rollback({y_var}?void 0:{err_str_var})'
        )
        js = js[:m_elc_catch.start()] + new_catch + js[m_elc_catch.end():]
        logger.info(f"Patched {fn_name}: Auto-retries with fresh cascadeId on already-exists collision")

    # 1.21 Disable Google-internal Magic Workspace (CreateMagicProject RPC is unimplemented in external builds).
    # Setting userCohort="google" activates projectsCustomizations' Google-internal override (magicWorkspaceEnabled:!0),
    # which automatically turns on Magic Workspace on new conversations and fails with:
    #   ConnectError: [unimplemented] unimplemented: CreateMagicProject is not available in external builds
    magic_proj_pat = re.compile(
        r'(magicWorkspaceEnabled:!1,[^{}]+\},applyFirst:\[)'
        r'\{runtimeGating:\{userCohort:\["google"\],host:\[[A-Za-z0-9_$]+\.Extension\]\},feature:[A-Za-z0-9_$]+\},'
        r'\{runtimeGating:\{userCohort:\["google"\]\},feature:[A-Za-z0-9_$]+\},'
    )
    js, magic_proj_count = magic_proj_pat.subn(r"\1", js)
    if magic_proj_count:
        logger.info("Patched projectsCustomizations: Removed Google-internal Magic Workspace cohort override")

    if "magicWorkspaceEnabled:!0" in js:
        js = js.replace("magicWorkspaceEnabled:!0", "magicWorkspaceEnabled:!1")
        logger.info("Patched main.js: Forced magicWorkspaceEnabled:!1 for external builds")

    magic_reducer_pat = re.compile(
        r'setMagicWorkspaceSelected:\(([A-Za-z0-9_$]+),([A-Za-z0-9_$]+)\)=>\{'
        r'if\(\1\.isMagicWorkspaceSelected=\2\.payload\)\1\.isPseudoProjectSelected=\s*!1,\1\.lastSelectedProjectId=void 0\}'
    )
    js, magic_reducer_count = magic_reducer_pat.subn(
        r'setMagicWorkspaceSelected:(\1,\2)=>{\1.isMagicWorkspaceSelected=!1}',
        js,
    )
    if magic_reducer_count:
        logger.info("Patched setMagicWorkspaceSelected: Blocked Magic Workspace selection in external builds")

    _magic_key_anchor = '.get("new-convo-magic-workspace-selected")==="true"?'
    _magic_key_idx = js.find(_magic_key_anchor)
    if _magic_key_idx != -1:
        _win_start = max(0, _magic_key_idx - 32)
        _win_end = min(len(js), _magic_key_idx + len(_magic_key_anchor) + 64)
        _window = js[_win_start:_win_end]
        _magic_restore_pat = re.compile(
            r'([A-Za-z0-9_$]+)\.get\("new-convo-magic-workspace-selected"\)==="true"\?'
            r'([A-Za-z0-9_$]+)\(([A-Za-z0-9_$]+)\(!0\)\):'
        )
        _patched_window, magic_restore_count = _magic_restore_pat.subn(r'!1?\2(\3(!0)):', _window, count=1)
        if magic_restore_count:
            js = js[:_win_start] + _patched_window + js[_win_end:]
            logger.info("Patched resource selector restore: Ignored persisted Magic Workspace flag")

    # 1z. Increase cold-start RPC timeouts for workflows/rules/skills (15s -> 60s)
    # and WebSocket liveness probe tolerance (7s -> 30s) so heavy cold starts with
    # multiple MCP servers & workspaces don't fail with deadline_exceeded or socket reset.
    _cust_timeout_pat = re.compile(
        r'(\.(?:getAllWorkflows|getAllRules|getAllSkills)\([^;]{0,200}?\{timeoutMs:)(?:15E3|15000)(\})'
    )
    js, cust_timeout_count = _cust_timeout_pat.subn(r'\g<1>6E4\g<2>', js)
    if cust_timeout_count:
        logger.info(f"Patched {cust_timeout_count} customization RPC timeout(s) (15s → 60s)")

    # Keep healthy localhost WebSockets open when tab is idle/hidden instead of forcibly
    # closing on unanswered liveness pings (OS TCP onclose handles real disconnects).
    _ws_probe_anchor = js.find("liveness probe timed out")
    if _ws_probe_anchor != -1:
        _ws_win_start = max(0, _ws_probe_anchor - 250)
        _ws_win_end = min(len(js), _ws_probe_anchor + 700)
        _ws_win = js[_ws_win_start:_ws_win_end]
        _ws_probe_pat = re.compile(
            r'([A-Za-z0-9_$]+\.inboundFrameSeq!==[A-Za-z0-9_$]+\?)([A-Za-z0-9_$]+\([A-Za-z0-9_$]+,[A-Za-z0-9_$]+\)):\([A-Za-z0-9_$]+\([A-Za-z0-9_$]+\),[A-Za-z0-9_$]+\.close\(\),[A-Za-z0-9_$]+\([A-Za-z0-9_$]+,[A-Za-z0-9_$]+,"liveness probe timed out"\),[A-Za-z0-9_$]+\.options\.recordError\?\.\([^)]+Error\("no frames for \d+ms and ping unanswered; closing socket"\)\)\)\},(?:5E3|5000|9E4|90000)(\)\}else [A-Za-z0-9_$]+\([A-Za-z0-9_$]+\)\},)(?:2E3|2000|3E4|30000)(\)\})'
        )
        _ws_win_new, ws_probe_count = _ws_probe_pat.subn(r'\g<1>\g<2>:\g<2>},9E4\g<3>3E4\g<4>', _ws_win, count=1)
        if not ws_probe_count:
            # Newer Closure/esbuild if/else layout (v2.43+):
            # if(a.inboundFrameSeq!==c)bcc(a,b)?ccc(a,b):OP(a);else{...close()..."liveness probe timed out"...}},\n5E3)
            _ws_probe_if_pat = re.compile(
                r'(if\([A-Za-z0-9_$]+\.inboundFrameSeq!==[A-Za-z0-9_$]+\))'
                r'([A-Za-z0-9_$]+\([A-Za-z0-9_$]+,[A-Za-z0-9_$]+\)\?[A-Za-z0-9_$]+\([A-Za-z0-9_$]+,[A-Za-z0-9_$]+\):[A-Za-z0-9_$]+\([A-Za-z0-9_$]+\);)'
                r'else\{[^}]*"liveness probe timed out"[^}]*\}\}\s*,\s*(?:5E3|5000)\)'
            )
            _ws_win_new, ws_probe_count = _ws_probe_if_pat.subn(r'\g<1>\g<2>else \g<2>},9E4)', _ws_win, count=1)
            if ws_probe_count:
                _ws_win_new = re.sub(r'(\},)(?:2E3|2000)(\)\})', r'\g<1>3E4\g<2>', _ws_win_new, count=1)
        if ws_probe_count:
            js = js[:_ws_win_start] + _ws_win_new + js[_ws_win_end:]
            logger.info("Patched WebSocket liveness probe: kept open localhost sockets alive when idle/hidden")

    # Raise WebSocket dial timeouts (4s/7s -> 30s/30s) so cold-start main-thread JS parsing
    # on low-core machines doesn't abort and retry WS handshakes multiple times.
    _dial_pat = re.compile(r'dialTimeoutMs:(?:4E3|4000),initialDialTimeoutMs:(?:7E3|7000)')
    js, _dial_count = _dial_pat.subn('dialTimeoutMs:3E4,initialDialTimeoutMs:3E4', js, count=2)
    if _dial_count:
        logger.info("Patched WebSocket dial timeouts (4s/7s → 30s/30s)")

    # Disable Google-internal CitC depot customization polling (file:///google/src/files/head/depot/)
    if "showHeadCustomizationsInMainScreen:!0" in js:
        _head_cnt = js.count("showHeadCustomizationsInMainScreen:!0")
        js = js.replace("showHeadCustomizationsInMainScreen:!0", "showHeadCustomizationsInMainScreen:!1")
        logger.info(f"Patched showHeadCustomizationsInMainScreen: disabled {_head_cnt} Google3 depot lookup(s)")

    # Subagent actual-model badges (multi-layout r40/r41/r42, zero Electron IPC)
    try:
        from agy_proxy.subagent_badges import apply_model_badges
        js, _badge_status = apply_model_badges(js)
        logger.info(f"Subagent model badges status: {_badge_status}")
    except Exception as _badge_err:
        logger.warning(f"Subagent model badges patch skipped: {_badge_err}")

    with open(main_js_path, "w", encoding="utf-8") as f:
        f.write(js)

    # 2. Patch index.html
    with open(index_html_path, "r", encoding="utf-8") as f:
        html = f.read()

    auto_script = '''    <script>
      // Antigravity Web Hub: Auto-unlock Developer & Google-internal capabilities
      try {
        if (window.__AGY_PROXY_ACTIVE__ === undefined) {
          window.__AGY_PROXY_ACTIVE__ = true;
        }
        try {
          localStorage.setItem("agy.proxyActive", window.__AGY_PROXY_ACTIVE__ ? "true" : "false");
          if (!window.electronAPI && !window.acquireVsCodeApi && !window.vscode) {
            var _eo = localStorage.getItem("jetski.developer.featureEnvironmentOverride");
            if (_eo) {
              var _o = JSON.parse(_eo);
              if (_o && _o.enabled && _o.host && !String(_o.host).toLowerCase().startsWith("web")) {
                delete _o.host;
                if (!_o.os && !_o.userCohort) _o.enabled = false;
                localStorage.setItem("jetski.developer.featureEnvironmentOverride", JSON.stringify(_o));
              }
            }
          }
          var _sl = localStorage.getItem("agy.selectedModelLabel");
          if (_sl && (_sl.startsWith("──") || _sl.startsWith("——") || _sl.startsWith("━━") || _sl.indexOf("────") >= 0)) {
            localStorage.removeItem("agy.selectedModelLabel");
          }
        } catch (e) {}

        // Ensure CSRF token and APP_CONFIG are never missing or empty in standalone Web UI
        try {
          window.__APP_CONFIG__ = window.__APP_CONFIG__ || {};
          var _uCsrf = new URLSearchParams(window.location.search).get("csrfToken");
          var _hMatch = (window.location.hash || "").match(/[#&]t=([^&]+)/);
          var _hToken = _hMatch ? decodeURIComponent(_hMatch[1]) : null;
          var _storedCsrf = null;
          try {
            _storedCsrf = localStorage.getItem("agy_session_csrf_token") || localStorage.getItem("agy.csrfToken");
          } catch (e) {}

          var _effectiveCsrf = _uCsrf || (window.__APP_CONFIG__.csrfToken && window.__APP_CONFIG__.csrfToken.length > 0 ? window.__APP_CONFIG__.csrfToken : null) || _storedCsrf || _hToken || "antigravity-web-session";

          if (!window.__APP_CONFIG__.csrfToken) {
            window.__APP_CONFIG__.csrfToken = _effectiveCsrf;
          }
          try {
            localStorage.setItem("agy_session_csrf_token", _effectiveCsrf);
            localStorage.setItem("agy.csrfToken", _effectiveCsrf);
          } catch (e) {}
          try {
            document.cookie = "csrfToken=" + _effectiveCsrf + "; path=/; SameSite=Lax; max-age=31536000";
          } catch (e) {}
        } catch (e) {
          console.warn("CSRF bootstrap sync failed:", e);
        }

        if (window.__APP_CONFIG__) {
          window.__APP_CONFIG__.devMode = true;
        }
        var curEnv = JSON.parse(localStorage.getItem("jetski.developer.featureEnvironmentOverride") || "{}");
        if (!curEnv.enabled || curEnv.userCohort !== "google") {
          localStorage.setItem("jetski.developer.featureEnvironmentOverride", JSON.stringify({
            enabled: true,
            userCohort: "google"
          }));
        }
        // Clear any persisted Magic Workspace selection (CreateMagicProject is unavailable in external builds)
        try {
          localStorage.removeItem("new-convo-magic-workspace-selected");
        } catch (e) {}
        var curFlags = JSON.parse(localStorage.getItem("jetski.developer.customFlagOverrides") || "{}");
        var flagsToSet = {
          "enable-deepagent": true,
          "enable-subagent-hub": true,
          "enable-subagent-user-messaging": true,
          "enable-teamwork-subagents": true,
          "enable-swarm": true,
          "enable-native-swarm": true,
          "enable-swarm-monitor": true,
          "enable-swarm-narrator": true,
          "enable-swarm-overview": true,
          "enable-swarm-graph-tab": true,
          "enable-citc-workspace-hygiene-rule": false,
          "enable-auto-permission-preset": true,
          "enable-aux-pane-redesign": true,
          "enable-list-plugin-accounts-tool": true,
          "enable-notifications-settings": true,
          "enable-permissions-selector": true,
          "enable-project-4k": true,
          "enable-role-onboarding": false,
          "remote-control-setting-enabled": false,
          "remote-control-webrtc-mesh": false,
          "enable-browser-subagent-v2": true,
          "enable-browser-subagent-auto-invoke": true,
          "enable-browser-subagent-tab": true,
          "enable-plugin-card-auto-resume": true,
          "enable-developer-action-deepagent": true,
          "enable-deepagent-v2": true,
          "enable-jetbox-terminal-v2": true,
          "enable-hub-builtin-browser": false,
          "enable-file-explorer-tab": true,
          "enable-battle-mode": false,
          "enable-thought-editing": true,
          "enable-thought-steering-from-selection": true,
          "enable-conversation-forking": true,
          "labs-autonomous-mode": true,
          "jetski-autonomous-mode": true,
          "labs-inline-actions": true,
          "enable-developer-mode": true,
          "enable-split-view": true,
          "enable-conversation-search-v2": true,
          "enable-pdf-viewer": true,
          "enable-plugins": true,
          "enable-plugin-updates-menu": true,
          "enable-context-usage-indicator": true,
          "enable-new-themes": true,
          "enable-pane-selection-actions": true,
          "enable-paste-text-as-snippet": true,
          "enable-sidecar-pill-auto-open": true,
          "enable-user-message-bubbles": true,
          "enable-github-decorator": true,
          "enable-trajectory-debug-tools": true,
          "jetski-generative-ui": true,
          "jetski-generative-ui-prompt": true,
          "markdown-virtualize-long-documents": true,
          "enable-lazy-loaded-projects": true,
          "sidecar-iframe-prewarm": false,
          "enable-customization-kind-flow": true,
          "enable-advanced-builtin-workflow": true,
          "enable-swarm-raw-tab": true,
          "native-swarm-channels-local": true,
          "enable-browser-subagent-webmcp": true,
          "enable-browser-element-picker": true,
          "enable-agent-omnitrace": false,
          "enable-review": true,
          "enable-side-question-rework": true,
          "enable-thumbs-down-reroll": true,
          "enable-help-slash-command": true,
          "enable-enhanced-file-viewer": true,
          "show_memory_operation_diffs": true,
          "configure-artifact-width": true,
          "cortex-snapshot-recording": true,
          "cortex-snapshot-revert": true,
          "enable-composer-connectors": true,
          "enable-bottom-terminal-panel": true,
          "enable-code-search-palette": true,
          "enable-unified-search": true,
          "enable-native-memory": true,
          "enable-queued-messages-redesign": true,
          "enable-response-language": true,
          "context-window-selector": true,
          "enable-add-marketplace": true,
          "enable-customizations-header-add-menu": true,
          "markdown-external-image-autoload": true,
          "enable-i18n": true,
          "enable-sidebar-redesign": true,
          "enable-conversation-groups": true,
          "enable-conversation-navigator-chapter-titles": true,
          "enable-settings-search": true,
          "enable-keybinding-customization": true,
          "enable-file-viewer-keyboard-navigation": true,
          "enable-notebook-rendering": true,
          "enable-context-menu-system": true,
          "enable-input-autocomplete": true,
          "enable-input-draft-persistence": true,
          "enable-text-transitions": true,
          "enable-image-gen-delight": true,
          "enable-orchestrator-model-selection": true,
          "enable-fork-at-historical-step": true,
          "enable-fork-in-new-worktree": true,
          "enable-git-vcs-ui": true,
          "enable-move-conversation-to-project": true,
          "enable-resume-conversations-from-restart": true,
          "enable-sidecars": true,
          "enable-ui-sidecars": true,
          "enable-resource-manager": true,
          "enable-ssh-remote": false,
          "enable-workspace-trust": true,
          "enable-plugin-sidebar-section": true,
          "enable-plugin-themes": true,
          "enable-plugin-bundles": true,
          "enable-plugin-context-providers": true,
          "enable-plugin-auth": true,
          "enable-mcp-plugin-auth": true,
          "enable-mcp-oauth-redirect": true,
          "enable-marketplace-card-status": true,
          "enable-audio-transcription": true,
          "enable-dictation-rework": true,
          "enable-browser-subagent-inline-pdf": true,
          "enable-browser-subagent-url-binding": true,
          "enable-browser-site-data-controls": true,
          "enable-unified-approved-sites": true,
          "enable-gil-logging": false,
          "enable-model-selector-upgrade-prompts": false,
          "enable-feedback-slash-command": false,
          "enable-holiday-hat": false,
          "enable-holiday-frost": false,
          "enable-hats-survey": false,
          "enable-proactive": false,
          "enable-jetski-chat": false,
          "enable-chatski-connect-page": false,
          "enable-fork-in-new-citc-workspace": false,
          "enable-fork-in-new-abfs-workspace": false,
          "enable-abfs-workspace-ui": false,
          "enable-critique-preview": false,
          "enable-upload-html-artifact-to-drive": false,
          "enable-remote-plugin-sync": false,
          "enable-remote-skill-upload": false,
          "shadow-call-aicode-model-quota": false,
          "enable-remote-conversation-sidecars": false,
          "enable-enterprise-remote-ai": false,
          "enable-remote-ai": false,
          "enable-conversation-scoped-permissions": false
        };
        var changed = false;
        if ("enable-concierge-agent" in curFlags) {
          delete curFlags["enable-concierge-agent"];
          changed = true;
        }
        if ("labs-concierge-agent" in curFlags) {
          delete curFlags["labs-concierge-agent"];
          changed = true;
        }
        localStorage.removeItem("jetski.settings.conciergeAgentEnabled");
        localStorage.removeItem("jetski.settings.conciergeAgent");
        localStorage.setItem("jetski.seasonalTouches.enabled", "false");
        for (var k in flagsToSet) {
          if (curFlags[k] !== flagsToSet[k]) {
            curFlags[k] = flagsToSet[k];
            changed = true;
          }
        }
        if (changed) {
          localStorage.setItem("jetski.developer.customFlagOverrides", JSON.stringify(curFlags));
        }

        // Plugin scheme compatibility for Web Hub
        try {
          var origFetch = window.fetch;
          if (origFetch) {
            window.fetch = function(input, init) {
              if (typeof input === "string" && input.startsWith("plugin://")) {
                input = "/plugin/" + input.slice(9);
              } else if (input && typeof input === "object" && input.url && input.url.startsWith("plugin://")) {
                input = new Request("/plugin/" + input.url.slice(9), input);
              }
              return origFetch.call(this, input, init);
            };
          }
          if (typeof XMLHttpRequest !== "undefined") {
            var origOpen = XMLHttpRequest.prototype.open;
            XMLHttpRequest.prototype.open = function(method, url) {
              if (typeof url === "string" && url.startsWith("plugin://")) {
                url = "/plugin/" + url.slice(9);
              }
              return origOpen.apply(this, arguments);
            };
          }
        } catch (e) {}
      } catch (e) {
        console.warn("Auto-provision flags failed:", e);
      }
    </script>
    <style id="agy-perf-lite">
      [data-testid="holiday-frost-overlay"] { display: none !important; }
      [class*="backdrop-blur"] { backdrop-filter: none !important; -webkit-backdrop-filter: none !important; }
      *, *::before, *::after { scroll-behavior: auto !important; }
    </style>
  </head>'''

    existing_script_pat = re.compile(
        r"\s*<script>\s*// Antigravity Web Hub: Auto-unlock Developer[\s\S]*?</script>(?:\s*<style id=\"agy-perf-lite\">[\s\S]*?</style>)?\s*</head>",
        re.IGNORECASE,
    )
    if existing_script_pat.search(html):
        html = existing_script_pat.sub("\n" + auto_script, html)
    elif "  </head>" in html:
        html = html.replace("  </head>", auto_script)
    elif "</head>" in html:
        html = html.replace("</head>", auto_script.strip() + "\n  </head>")
    with open(index_html_path, "w", encoding="utf-8") as f:
        f.write(html)

    # 3. Write .patched completion marker with O(1) fast-path metadata (including language_server stat)
    st = main_js_path.stat()
    marker_lines = [
        "patched=true",
        f"patch_version={WEB_BUNDLE_PATCH_VERSION}",
        f"main_js_size={st.st_size}",
        f"main_js_mtime_ns={st.st_mtime_ns}",
    ]
    if ls_bin is not None:
        try:
            ls_st = resolve_real_language_server(Path(ls_bin)).stat()
            marker_lines.append(f"ls_size={ls_st.st_size}")
            marker_lines.append(f"ls_mtime_ns={ls_st.st_mtime_ns}")
        except Exception:
            pass
    with open(bundle_dir / ".patched", "w", encoding="utf-8") as f:
        f.write("\n".join(marker_lines) + "\n")

    return True


WEB_BUNDLE_PATCH_VERSION = "2026-12-27-ext-grouping-v31"


def is_bundle_patched(bundle_dir: Path, ls_bin: Optional[Path] = None) -> bool:
    """Checks whether the extracted bundle is present, up-to-date with ls_bin, and fully patched."""
    if not bundle_dir.is_dir():
        return False
    marker = bundle_dir / ".patched"
    main_js = bundle_dir / "main.js"
    index_html = bundle_dir / "index.html"
    if not (marker.is_file() and main_js.is_file() and index_html.is_file()):
        return False
    try:
        # O(1) fast-path: avoid reading the 13+ MB main.js when marker version, main.js stat, and ls_bin stat match
        marker_text = marker.read_text(encoding="utf-8", errors="ignore")
        if ls_bin is not None:
            try:
                ls_st = resolve_real_language_server(Path(ls_bin)).stat()
                if (
                    f"ls_size={ls_st.st_size}" not in marker_text
                    or f"ls_mtime_ns={ls_st.st_mtime_ns}" not in marker_text
                ):
                    return False
            except Exception:
                pass
        if f"patch_version={WEB_BUNDLE_PATCH_VERSION}" in marker_text:
            st = main_js.stat()
            if (
                f"main_js_size={st.st_size}" in marker_text
                and f"main_js_mtime_ns={st.st_mtime_ns}" in marker_text
            ):
                return True
        content = main_js.read_text(encoding="utf-8", errors="ignore")
        return (
            "restrictToCorpDomain:!1" in content
            and "MODEL_ENUM_MAP" in content
            and "_sep_ordered_v35" in content
            and "tab_flash_lite_preview" in content
            and "gemini-3.1-flash-image" in content
            and "agy.selectedModelLabel" in content
            and "Missing LS CSRF token cookie" not in content
            and 'customFlag:"enable-enterprise-remote-ai"},feature:{enterprise:!0}' not in content
            and "projectUpdatesStream({backend:3}" not in content
            and "geminiApiKeys:{feature:{enabled:!1}}" not in content
            and not re.search(
                r'listRemotePlugins:async ([A-Za-z0-9_$]+)=>[A-Za-z0-9_$]+\(([A-Za-z0-9_$]+)=>\s*'
                r'\2\.listRemotePlugins\([A-Za-z0-9_$]+\([A-Za-z0-9_$]+,\1\)\)\)',
                content,
            )
            and not re.search(
                r'[;,{][A-Za-z0-9_$]+\([A-Za-z0-9_$]+\.TRAJECTORY_NOT_FOUND,`Trajectory not found \(\$\{[A-Za-z0-9_$]+\?"displayed":"not displayed"\}\)\.`\);',
                content,
            )
        )
    except Exception:
        return False


def patch_sidecar_html(html: str) -> str:
    """
    Rewrites root-relative <link rel="stylesheet"> and <script src="/..."> tags in an
    Antigravity sidecar index.html (e.g. Swarm / Hive board) so they propagate ?token=
    from window.location.search instead of relying on SameSite=Lax cookies blocked by
    Chromium inside https://127.0.0.1 -> http://localhost iframes.
    """
    if "<!-- agy-sidecar-token-auth-v2 -->" in html:
        return html

    import json as _json

    css_hrefs: list[str] = []
    script_srcs: list[str] = []

    # Upgrade v1 patch blocks cleanly back to v2 if already applied
    v1_head_pat = re.compile(
        r'[ \t]*<!-- agy-sidecar-token-auth -->\s*<script>[\s\S]*?(\[[^\]]+\])\.forEach[\s\S]*?</script>\r?\n?',
        re.IGNORECASE,
    )
    v1_body_pat = re.compile(
        r'[ \t]*<!-- agy-sidecar-scripts -->\s*<script>[\s\S]*?(\[[^\]]+\])\.forEach[\s\S]*?</script>\r?\n?',
        re.IGNORECASE,
    )
    v1_head_m = v1_head_pat.search(html)
    if v1_head_m:
        try:
            for h in _json.loads(v1_head_m.group(1)):
                if isinstance(h, str) and h not in css_hrefs:
                    css_hrefs.append(h)
        except Exception:
            pass
        html = v1_head_pat.sub("", html)

    v1_body_m = v1_body_pat.search(html)
    if v1_body_m:
        try:
            for s in _json.loads(v1_body_m.group(1)):
                if isinstance(s, str) and s not in script_srcs:
                    script_srcs.append(s)
        except Exception:
            pass
        html = v1_body_pat.sub("", html)

    link_pat = re.compile(
        r'[ \t]*<link\b[^>]*?\brel=["\']stylesheet["\'][^>]*?\bhref=["\'](/(?!/|http)[^"\']+)["\'][^>]*>\r?\n?',
        re.IGNORECASE,
    )
    link_pat_rev = re.compile(
        r'[ \t]*<link\b[^>]*?\bhref=["\'](/(?!/|http)[^"\']+)["\'][^>]*?\brel=["\']stylesheet["\'][^>]*>\r?\n?',
        re.IGNORECASE,
    )
    script_pat = re.compile(
        r'[ \t]*<script\b[^>]*?\bsrc=["\'](/(?!/|http)[^"\']+)["\'][^>]*>\s*</script>\r?\n?',
        re.IGNORECASE,
    )

    for m in link_pat.finditer(html):
        if m.group(1) not in css_hrefs:
            css_hrefs.append(m.group(1))
    html = link_pat.sub("", html)

    for m in link_pat_rev.finditer(html):
        if m.group(1) not in css_hrefs:
            css_hrefs.append(m.group(1))
    html = link_pat_rev.sub("", html)

    for m in script_pat.finditer(html):
        if m.group(1) not in script_srcs:
            script_srcs.append(m.group(1))
    html = script_pat.sub("", html)

    if not css_hrefs and not script_srcs:
        return html

    head_inject = (
        "  <!-- agy-sidecar-token-auth-v2 -->\n"
        "  <script>\n"
        "  (function() {\n"
        '    if (window.location.protocol === "about:") return;\n'
        '    var tok = new URLSearchParams(window.location.search).get("token") || "";\n'
        "    function withTok(u) {\n"
        '      if (!tok || typeof u !== "string" || u.charAt(0) !== "/" || u.charAt(1) === "/") return u;\n'
        "      if (/[?&]token=/.test(u)) return u;\n"
        '      return u + (u.indexOf("?") === -1 ? "?" : "&") + "token=" + encodeURIComponent(tok);\n'
        "    }\n"
        "    var _f = window.fetch;\n"
        "    if (_f) {\n"
        "      window.fetch = function(input, init) {\n"
        '        if (typeof input === "string") input = withTok(input);\n'
        '        else if (input && typeof input === "object" && typeof input.url === "string" && input.url.indexOf(location.origin + "/") === 0) {\n'
        "          var rel = input.url.slice(location.origin.length);\n"
        "          var next = withTok(rel);\n"
        "          if (next !== rel) input = new Request(location.origin + next, input);\n"
        "        }\n"
        "        return _f.call(this, input, init);\n"
        "      };\n"
        "    }\n"
        '    if (typeof XMLHttpRequest !== "undefined") {\n'
        "      var _xo = XMLHttpRequest.prototype.open;\n"
        "      XMLHttpRequest.prototype.open = function(m, u) {\n"
        '        if (typeof u === "string") arguments[1] = withTok(u);\n'
        "        return _xo.apply(this, arguments);\n"
        "      };\n"
        "    }\n"
        '    if (typeof EventSource !== "undefined") {\n'
        "      var _ES = window.EventSource;\n"
        "      window.EventSource = function(u, c) { return new _ES(withTok(u), c); };\n"
        "      window.EventSource.prototype = _ES.prototype;\n"
        "    }\n"
        f"    {_json.dumps(css_hrefs)}.forEach(function(href) {{\n"
        '      var l = document.createElement("link");\n'
        '      l.rel = "stylesheet";\n'
        "      l.href = withTok(href);\n"
        "      document.head.appendChild(l);\n"
        "    });\n"
        "  })();\n"
        "  </script>\n"
    )

    body_inject = (
        "  <!-- agy-sidecar-scripts -->\n"
        "  <script>\n"
        "  (function() {\n"
        '    if (window.location.protocol === "about:") return;\n'
        '    var tok = new URLSearchParams(window.location.search).get("token") || "";\n'
        "    function withTok(u) {\n"
        "      if (!tok || /[?&]token=/.test(u)) return u;\n"
        '      return u + (u.indexOf("?") === -1 ? "?" : "&") + "token=" + encodeURIComponent(tok);\n'
        "    }\n"
        f"    {_json.dumps(script_srcs)}.forEach(function(src) {{\n"
        '      var s = document.createElement("script");\n'
        "      s.async = false;\n"
        "      s.src = withTok(src);\n"
        "      (document.body || document.head).appendChild(s);\n"
        "    });\n"
        "  })();\n"
        "  </script>\n"
    )

    if "</head>" in html:
        html = html.replace("</head>", head_inject + "</head>", 1)
    else:
        html = head_inject + html

    if script_srcs:
        if "</body>" in html:
            html = html.replace("</body>", body_inject + "</body>", 1)
        else:
            html = html + "\n" + body_inject

    return html


def patch_builtin_sidecars(agy_data_dir: Optional[Path] = None) -> int:
    """
    Patches installed Antigravity sidecar index.html files (e.g. ~/.gemini/antigravity/builtin/plugins/*/sidecars/*/index.html)
    so Web Hub iframes authenticate all static scripts/CSS/API calls via ?token= without third-party cookies.
    """
    base = agy_data_dir or (Path.home() / ".gemini" / "antigravity")
    patched_count = 0
    for pattern in ("builtin/plugins/*/sidecars/*/index.html", "plugins/*/sidecars/*/index.html"):
        for idx_file in base.glob(pattern):
            try:
                orig = idx_file.read_text(encoding="utf-8")
                updated = patch_sidecar_html(orig)
                if updated != orig:
                    idx_file.write_text(updated, encoding="utf-8")
                    patched_count += 1
                    logger.info("Patched sidecar Web Hub token auth: %s", idx_file)
            except Exception as exc:
                logger.debug("Could not patch sidecar %s: %s", idx_file, exc)
    return patched_count


def _collect_active_aistudio_models_for_web() -> list[dict]:
    """Builds the dynamic AI Studio model list (including thinking variants) from enabled api_keys.json accounts."""
    out: list[dict] = []
    seen: set[str] = set()
    effort_labels = {
        "off": "Off",
        "minimal": "Minimal",
        "low": "Low",
        "medium": "Medium",
        "high": "High",
        "xhigh": "XHigh",
    }
    try:
        import json
        from agy_proxy.auth.constants import DEFAULT_API_KEYS_FILE
        from agy_proxy.models import (
            EXACT_MODEL_METADATA,
            get_aistudio_thinking_suffixes,
            is_thinking_capable_aistudio_model,
        )
        if not DEFAULT_API_KEYS_FILE.is_file():
            return out
        raw = json.loads(DEFAULT_API_KEYS_FILE.read_text(encoding="utf-8"))
        accounts = raw if isinstance(raw, list) else raw.get("accounts", [])
        for acc in accounts:
            if not isinstance(acc, dict) or not acc.get("enabled", True):
                continue
            overrides = acc.get("model_thinking_overrides") or {}
            for m in acc.get("available_models") or []:
                mid = str(m).strip() if not isinstance(m, dict) else str(m.get("id") or "").strip()
                if not mid:
                    continue
                if isinstance(m, dict) and m.get("enabled") is False:
                    continue
                raw_id = mid[len("aistudio/"):] if mid.startswith("aistudio/") else mid
                base_id = f"aistudio/{raw_id}"
                meta = EXACT_MODEL_METADATA.get(raw_id) or {}
                base_disp = meta.get("displayName") or raw_id.replace("-", " ").title()
                if "(API)" not in base_disp and "(AI Studio)" not in base_disp:
                    base_disp = f"{base_disp} (API)"
                if raw_id in overrides:
                    can_think = bool(overrides[raw_id])
                else:
                    can_think = is_thinking_capable_aistudio_model(raw_id)
                if can_think:
                    for suf in get_aistudio_thinking_suffixes(raw_id):
                        vid = f"{base_id}-{suf}"
                        if vid in seen:
                            continue
                        seen.add(vid)
                        out.append({
                            "label": f"{base_disp} ({effort_labels.get(suf, suf.title())})",
                            "alias": vid,
                            "base_model_id": base_id,
                            "thinking_effort": suf,
                        })
                else:
                    if base_id in seen:
                        continue
                    seen.add(base_id)
                    out.append({
                        "label": base_disp,
                        "alias": base_id,
                        "base_model_id": None,
                        "thinking_effort": None,
                    })
    except Exception:
        pass
    return out


def sync_bundle_proxy_mode(
    bundle_dir: Optional[Path] = None,
    proxy_active: bool = True,
    proxy_url: Optional[str] = None,
) -> None:
    """
    Updates the runtime proxy mode state and dynamic model lists in index.html so the UI
    instantly displays Web models, External AI models, and provides background auto-sync.
    """
    target_dir = bundle_dir or DEFAULT_BUNDLE_DIR
    index_html_path = target_dir / "index.html"
    if not index_html_path.is_file():
        return
    try:
        html = index_html_path.read_text(encoding="utf-8")
        val_str = "true" if proxy_active else "false"
        resolved_proxy_url = proxy_url
        if not resolved_proxy_url:
            rt = read_proxy_runtime_state()
            if isinstance(rt, dict) and rt.get("url"):
                resolved_proxy_url = str(rt["url"])
        if not resolved_proxy_url:
            resolved_proxy_url = os.environ.get("AGY_PROXY_URL")
        if not resolved_proxy_url and proxy_active:
            resolved_proxy_url = discover_running_proxy_url(preferred_url=None)
        effective_proxy_url = (resolved_proxy_url or DEFAULT_PROXY_URL).rstrip("/")

        ext_json = "[]"
        try:
            from agy_proxy.providers import external_provider_manager
            import json
            active_ext = external_provider_manager.get_all_active_models(include_thinking_variants=True)
            ext_list = [
                {
                    "label": f"{m['display_name']} [{m['provider_name']}]",
                    "alias": m["id"],
                    "base_model_id": m.get("base_model_id"),
                    "thinking_effort": m.get("thinking_effort"),
                }
                for m in active_ext
            ]
            ext_json = json.dumps(ext_list)
        except Exception:
            pass

        aistudio_json = "[]"
        try:
            import json
            aistudio_json = json.dumps(_collect_active_aistudio_models_for_web())
        except Exception:
            pass

        web_json = "[]"
        try:
            from agy_proxy.models import EXACT_MODEL_METADATA
            import json
            web_models_list = []
            for m_id, meta in EXACT_MODEL_METADATA.items():
                if m_id.startswith("gemini-") and ("-web" in m_id or "web-" in m_id) and "/" not in m_id:
                    disp = meta.get("displayName") or m_id
                    web_models_list.append({"label": disp, "alias": m_id})
            web_json = json.dumps(web_models_list)
        except Exception:
            pass

        enum_map_json = "{}"
        try:
            from agy_proxy.models import sync_all_external_model_placeholders
            enum_map_json = json.dumps(sync_all_external_model_placeholders())
        except Exception:
            pass

        new_stmt = (
            f'/* AGY_PROXY_STATE_START */ '
            f'window.__AGY_PROXY_ACTIVE__ = {val_str}; '
            f'window.__AGY_PROXY_URL__ = "{effective_proxy_url}"; '
            f'window.__AGY_EXTERNAL_MODELS__ = {ext_json}; '
            f'window.__AGY_AISTUDIO_MODELS__ = {aistudio_json}; '
            f'window.__AGY_WEB_MODELS__ = {web_json}; '
            f'window.__AGY_MODEL_ENUM_MAP__ = {enum_map_json}; '
            f'try {{ localStorage.setItem("agy.proxyActive", "{val_str}"); '
            f'var _cExt = localStorage.getItem("agy.externalModels"); '
            f'if (_cExt) {{ var _pe = JSON.parse(_cExt); if (Array.isArray(_pe) && _pe.length > 0) window.__AGY_EXTERNAL_MODELS__ = _pe; }} '
            f'if (Array.isArray(window.__AGY_AISTUDIO_MODELS__) && window.__AGY_AISTUDIO_MODELS__.length > 0) {{ localStorage.setItem("agy.aiStudioModels", JSON.stringify(window.__AGY_AISTUDIO_MODELS__)); }} '
            f'else {{ var _cAi = localStorage.getItem("agy.aiStudioModels"); if (_cAi) {{ var _pa = JSON.parse(_cAi); if (Array.isArray(_pa) && _pa.length > 0) window.__AGY_AISTUDIO_MODELS__ = _pa; }} }} '
            f'var _cEnum = localStorage.getItem("agy.modelEnumMap"); '
            f'if (_cEnum) {{ try {{ window.__AGY_MODEL_ENUM_MAP__ = Object.assign(window.__AGY_MODEL_ENUM_MAP__ || {{}}, JSON.parse(_cEnum)); }} catch(e) {{}} }} '
            f'var _cWeb = localStorage.getItem("agy.webModels"); '
            f'if (_cWeb) {{ '
            f'  var _pw = JSON.parse(_cWeb); '
            f'  if (Array.isArray(_pw)) {{ '
            f'    _pw = _pw.filter(function(m) {{ return m && m.alias && m.alias.startsWith("gemini-") && !m.alias.includes("/"); }}); '
            f'    window.__AGY_WEB_MODELS__ = _pw.length > 0 ? _pw : window.__AGY_WEB_MODELS__; '
            f'    localStorage.setItem("agy.webModels", JSON.stringify(_pw)); '
            f'  }} '
            f'}} '
            f'}} catch (e) {{}} '
            f'/* AGY_PROXY_STATE_END */'
        )

        bg_sync_script = (
            f'<script id="agy-dynamic-sync">\n'
            f'  (function() {{\n'
            f'    // Prevent Chromium Page Freezing / Back-Forward Cache from killing the local WebSocket when tab is hidden\n'
            f'    try {{\n'
            f'      if (typeof navigator !== "undefined" && navigator.locks && typeof navigator.locks.request === "function") {{\n'
            f'        navigator.locks.request("agy-ws-keepalive-" + Math.random().toString(36).slice(2), function() {{ return new Promise(function() {{}}); }}).catch(function() {{}});\n'
            f'      }}\n'
            f'    }} catch(e) {{}}\n'
            f'    var _syncFailCount = 0;\n'
            f'    function _syncModels() {{\n'
            f'      var pUrl = window.__AGY_PROXY_URL__ || "{effective_proxy_url}";\n'
            f'      if (!window.__AGY_PROXY_ACTIVE__ || _syncFailCount >= 3) return;\n'
            f'      fetch(pUrl + "/api/providers").then(function(r) {{ if (!r.ok) throw new Error(r.status); _syncFailCount = 0; return r.json(); }}).then(function(d) {{\n'
            f'        if (d && Array.isArray(d.active_models)) {{\n'
            f'          var em = d.active_models.map(function(m) {{ return {{ label: m.display_name + " [" + m.provider_name + "]", alias: m.id, base_model_id: m.base_model_id || null, thinking_effort: m.thinking_effort || null }}; }});\n'
            f'          window.__AGY_EXTERNAL_MODELS__ = em;\n'
            f'          try {{ localStorage.setItem("agy.externalModels", JSON.stringify(em)); }} catch(e) {{}}\n'
            f'        }}\n'
            f'        if (d && d.model_enum_map) {{\n'
            f'          window.__AGY_MODEL_ENUM_MAP__ = Object.assign(window.__AGY_MODEL_ENUM_MAP__ || {{}}, d.model_enum_map);\n'
            f'          try {{ localStorage.setItem("agy.modelEnumMap", JSON.stringify(window.__AGY_MODEL_ENUM_MAP__)); }} catch(e) {{}}\n'
            f'        }}\n'
            f'      }}).catch(function() {{ _syncFailCount++; }});\n'
            f'      fetch(pUrl + "/api/models").then(function(r) {{ if (!r.ok) throw new Error(r.status); _syncFailCount = 0; return r.json(); }}).then(function(d) {{\n'
            f'        if (d && d.model_enum_map) {{\n'
            f'          window.__AGY_MODEL_ENUM_MAP__ = Object.assign(window.__AGY_MODEL_ENUM_MAP__ || {{}}, d.model_enum_map);\n'
            f'          try {{ localStorage.setItem("agy.modelEnumMap", JSON.stringify(window.__AGY_MODEL_ENUM_MAP__)); }} catch(e) {{}}\n'
            f'        }}\n'
            f'        if (d && d.models) {{\n'
            f'          var wm = [];\n'
            f'          var am = [];\n'
            f'          for (var id in d.models) {{\n'
            f'            var mi = d.models[id];\n'
            f'            if (id.startsWith("gemini-") && (id.includes("-web") || id.includes("web-")) && !id.includes("/")) {{\n'
            f'              wm.push({{ label: (mi && mi.displayName) || id, alias: id }});\n'
            f'            }} else if (id.startsWith("aistudio/") && !(mi && mi.disabled)) {{\n'
            f'              am.push({{ label: (mi && mi.displayName) || id, alias: id, base_model_id: (mi && mi.base_model_id) || null, thinking_effort: (mi && mi.thinking_effort) || null }});\n'
            f'            }}\n'
            f'          }}\n'
            f'          if (wm.length > 0) {{\n'
            f'            window.__AGY_WEB_MODELS__ = wm;\n'
            f'            try {{ localStorage.setItem("agy.webModels", JSON.stringify(wm)); }} catch(e) {{}}\n'
            f'          }}\n'
            f'          if (am.length > 0) {{\n'
            f'            window.__AGY_AISTUDIO_MODELS__ = am;\n'
            f'            try {{ localStorage.setItem("agy.aiStudioModels", JSON.stringify(am)); }} catch(e) {{}}\n'
            f'          }}\n'
            f'        }}\n'
            f'      }}).catch(function() {{ _syncFailCount++; }});\n'
            f'    }}\n'
            f'    try {{\n'
            f'      var _lastSync = 0;\n'
            f'      function _debouncedSync(resetBackoff) {{\n'
            f'        if (resetBackoff) _syncFailCount = 0;\n'
            f'        var now = Date.now();\n'
            f'        if (now - _lastSync < 60000) return;\n'
            f'        _lastSync = now;\n'
            f'        _syncModels();\n'
            f'      }}\n'
            f'      _debouncedSync(true);\n'
            f'      window.addEventListener("focus", function() {{ _debouncedSync(true); }});\n'
            f'      setInterval(function() {{ _debouncedSync(false); }}, 300000);\n'
            f'    }} catch(e) {{}}\n'
            f'  }})();\n'
            f'</script>'
        )

        marker_pattern = re.compile(
            r'/\*\s*AGY_PROXY_STATE_START\s*\*/[\s\S]*?/\*\s*AGY_PROXY_STATE_END\s*\*/'
        )
        legacy_line_pattern = re.compile(
            r'window\.__AGY_PROXY_ACTIVE__\s*=\s*(?:true|false);[^\n]*'
        )
        if marker_pattern.search(html):
            html = marker_pattern.sub(lambda _m: new_stmt, html, count=1)
        elif legacy_line_pattern.search(html):
            html = legacy_line_pattern.sub(lambda _m: new_stmt, html, count=1)
        elif "</head>" in html:
            html = html.replace("</head>", f"    <script>{new_stmt}</script>\n  </head>")

        # Inject or update background sync script
        if '<script id="agy-dynamic-sync">' in html:
            html = re.sub(r'<script id="agy-dynamic-sync">[\s\S]*?</script>', lambda _m: bg_sync_script, html)
        elif "</head>" in html:
            html = html.replace("</head>", f"  {bg_sync_script}\n  </head>")

        # Strip any legacy status bar injection or hide styles so official status bar remains visible
        if "<!-- agy-proxy Native Status Bar Integration -->" in html:
            html = re.sub(r"\s*<!-- agy-proxy Native Status Bar Integration -->[\s\S]*?</script>", "", html)
        if '<style id="agy-hide-status-bar">' in html:
            html = re.sub(r'\s*<style id="agy-hide-status-bar">[\s\S]*?</style>', "", html)

        index_html_path.write_text(html, encoding="utf-8")
        patch_builtin_sidecars()
    except Exception as e:
        logger.debug(f"Could not sync bundle proxy mode in index.html: {e}")


def prepare_patched_web_bundle(
    ls_bin: Path,
    bundle_dir: Optional[Path] = None,
    force: bool = False,
    direct: bool = False,
    proxy_active: bool = True,
    proxy_url: Optional[str] = None,
) -> Path:
    """
    Ensures a patched Web UI bundle exists at bundle_dir, extracting and patching if necessary.
    Synchronizes runtime proxy mode (direct vs proxy) so only available models are shown.
    """
    target_dir = bundle_dir or DEFAULT_BUNDLE_DIR
    real_ls = resolve_real_language_server(ls_bin)

    if force or not is_bundle_patched(target_dir, ls_bin=real_ls):
        logger.info(f"Extracting and patching Web UI bundle to: {target_dir}")
        if not extract_web_bundle(real_ls, target_dir):
            raise RuntimeError(f"Failed to extract web bundle from {real_ls}")
        if not patch_web_bundle(target_dir, ls_bin=real_ls):
            raise RuntimeError(f"Failed to apply patches to web bundle in {target_dir}")
        logger.info("Web UI bundle successfully prepared and patched.")
    else:
        logger.debug(f"Using existing patched web bundle at: {target_dir}")

    # Synchronize runtime proxy mode flag & active proxy URL in index.html
    sync_bundle_proxy_mode(
        target_dir,
        proxy_active=proxy_active and not direct,
        proxy_url=proxy_url,
    )

    return target_dir


def binary_supports_web_bundle(ls_bin: Path) -> bool:
    """Checks if the language_server binary supports the -web_bundle_path flag."""
    try:
        real_bin = resolve_real_language_server(ls_bin)
        if not real_bin.is_file():
            return True
        with open(real_bin, "rb") as f:
            data = f.read(120 * 1024 * 1024)
            return b"web_bundle_path" in data
    except Exception:
        return True


def mint_bootstrap_token(port: int, csrf_token: str, use_https: bool = False) -> Optional[str]:
    """
    Mints single-use UI bootstrap token via POST http(s)://127.0.0.1:<port>/auth/mint.
    Required for modern Antigravity Web bundles (AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP=1).
    """
    import ssl
    import urllib.request
    scheme = "https" if use_https else "http"
    ctx = None
    if use_https:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    try:
        req = urllib.request.Request(
            f"{scheme}://127.0.0.1:{port}/auth/mint",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "x-codeium-csrf-token": csrf_token,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, context=ctx, timeout=3.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data.get("bootstrapToken") or data.get("token")
    except Exception as e:
        logger.debug("Failed minting UI bootstrap token: %s", e)
        return None


def build_web_args(
    ls_path: Path,
    port: int = DEFAULT_WEB_PORT,
    csrf_token: Optional[str] = None,
    proxy_url: Optional[str] = DEFAULT_PROXY_URL,
    ide_version: str = DEFAULT_IDE_VERSION,
    direct: bool = False,
    web_bundle_path: Optional[Path | str] = None,
    exit_on_stdin_close: bool = False,
    use_https: bool = False,
) -> List[str]:
    """Constructs command line arguments for running language_server in standalone Web mode."""
    token = csrf_token or get_csrf_token()
    effective_ls = resolve_real_language_server(ls_path)
    port_args = (
        ["--https_server_port", str(port)]
        if use_https
        else ["--http_server_port", str(port), "--https_server_port", "0"]
    )
    args = [
        str(effective_ls),
        "--standalone",
        "--override_ide_name", "antigravity",
        "--subclient_type", "hub",
        "--override_ide_version", ide_version,
        "--override_user_agent_name", "antigravity",
        *port_args,
        "--csrf_token", token,
        "--app_data_dir", "antigravity",
        "--enable_sidecars",
        "--disable_telemetry=true",
        "--persistent_mode=true",
        f"--exit_on_stdin_close={'true' if exit_on_stdin_close else 'false'}",
        "--limit_go_max_procs=4",
        "--browser_eval_env=true",
    ]

    # Connect to agy-proxy if active and direct mode is not forced, otherwise fallback to official Google backend
    if proxy_url and not direct:
        clean_url = proxy_url.rstrip("/")
        args.extend(["--api_server_url", clean_url, "--cloud_code_endpoint", clean_url])
    else:
        args.extend([
            "--api_server_url", DEFAULT_GOOGLE_API_URL,
            "--cloud_code_endpoint", DEFAULT_GOOGLE_CC_ENDPOINT,
        ])

    if web_bundle_path:
        if binary_supports_web_bundle(effective_ls):
            args.extend(["--web_bundle_path", str(web_bundle_path)])
        else:
            logger.warning(f"Language server binary at {effective_ls} does not support --web_bundle_path; skipping custom web bundle.")

    return args


def build_hub_args(
    agy_path: Path,
    port: int = DEFAULT_WEB_PORT,
    csrf_token: Optional[str] = None,
    proxy_url: Optional[str] = DEFAULT_PROXY_URL,
    direct: bool = False,
    extra_args: Optional[List[str]] = None,
) -> List[str]:
    """Constructs command line arguments for launching Antigravity CLI v2+ in Web Hub mode (`agy --hub`)."""
    token = csrf_token or get_csrf_token()
    args = [
        str(agy_path),
        "--hub",
        f"--hub-port={port}",
        "--app_data_dir=antigravity",
        f"--csrf_token={token}",
        "--disable_telemetry=true",
    ]
    if proxy_url and not direct:
        clean_url = proxy_url.rstrip("/")
        args.extend([f"--api_server_url={clean_url}", f"--cloud_code_endpoint={clean_url}"])
    else:
        args.extend([
            f"--api_server_url={DEFAULT_GOOGLE_API_URL}",
            f"--cloud_code_endpoint={DEFAULT_GOOGLE_CC_ENDPOINT}",
        ])
    if extra_args:
        args.extend(extra_args)
    return args


BROWSER_OPEN_COOLDOWN_SECONDS: float = 10.0


def can_open_browser(cooldown: float = BROWSER_OPEN_COOLDOWN_SECONDS) -> bool:
    """
    Checks if enough time has elapsed since the last browser opening to prevent tab spam.
    Uses a timestamp file in ~/.config/agy-proxy/.browser_open_ts for cross-process synchronization.
    Returns True if allowed to open, False if suppressed.
    """
    ts_file = Path.home() / ".config" / "agy-proxy" / ".browser_open_ts"
    now = time.time()
    try:
        if ts_file.is_file():
            try:
                last_ts = float(ts_file.read_text(encoding="utf-8").strip())
                if (now - last_ts) < cooldown:
                    return False
            except Exception:
                pass
        ts_file.parent.mkdir(parents=True, exist_ok=True)
        ts_file.write_text(str(now), encoding="utf-8")
        return True
    except Exception:
        return True


def open_browser_async(
    url: str,
    browser_name: Optional[str] = None,
    delay: float = 2.5,
    force: bool = False,
    port: Optional[int] = None,
    csrf_token: Optional[str] = None,
    use_https: Optional[bool] = None,
):
    """Opens the specified URL in a web browser in a background daemon thread with tab spam protection and token minting."""
    env_browser = (os.environ.get("AGY_BROWSER") or "").strip()
    if browser_name is None and env_browser:
        if env_browser.lower() in ("0", "false", "off", "none", "disabled", "no"):
            logger.info("Skipping browser open: disabled via AGY_BROWSER=%s", env_browser)
            return
        browser_name = env_browser

    if not force and not can_open_browser():
        logger.info("Skipping browser open: another browser instance was opened recently (tab spam protection).")
        console.print("[dim]🌐 Browser was opened recently. Skipping auto-open to prevent tab spam.[/dim]")
        return

    def _open():
        time.sleep(delay)
        target_url = url
        effective_https = url.startswith("https://") if use_https is None else bool(use_https)
        if csrf_token:
            tok = None
            if port:
                for _ in range(6):
                    tok = mint_bootstrap_token(port, csrf_token, use_https=effective_https)
                    if tok:
                        break
                    time.sleep(0.5)
            sep = "&" if "?" in target_url else "?"
            clean_url = target_url.rstrip("/")
            if tok:
                target_url = f"{clean_url}{sep}csrfToken={csrf_token}#t={tok}"
            else:
                target_url = f"{clean_url}{sep}csrfToken={csrf_token}"

        try:
            if browser_name:
                browser_bin = browser_name if (os.path.isfile(browser_name) and os.access(browser_name, os.X_OK)) else shutil.which(browser_name)
                if browser_bin:
                    subprocess.Popen([browser_bin, target_url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return
            # Check for xdg-open on Linux
            if sys.platform.startswith("linux") and shutil.which("xdg-open"):
                subprocess.Popen(["xdg-open", target_url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            # Standard Python fallback
            webbrowser.open(target_url)
        except Exception as e:
            logger.debug(f"Could not open browser automatically: {e}")

    t = threading.Thread(target=_open, daemon=True)
    t.start()


def get_web_status(port: int = DEFAULT_WEB_PORT, use_https: Optional[bool] = None) -> Dict[str, Any]:
    """Returns complete real-time status of Antigravity Web Mode."""
    instances = get_running_instances()
    port_busy = is_port_in_use(port)
    web_pid = None
    detected_scheme: Optional[str] = None

    for ls in instances.get("language_server_details", []):
        if ls.get("web_port") == port:
            web_pid = ls.get("pid")
            detected_scheme = ls.get("web_scheme")
            break
        elif ls.get("standalone") and port_busy and web_pid is None:
            web_pid = ls.get("pid")
            detected_scheme = ls.get("web_scheme")

    is_running = port_busy
    if is_running and detected_scheme in ("http", "https"):
        scheme = detected_scheme
    else:
        scheme = "https" if use_https else "http"

    return {
        "status": "running" if is_running else "stopped",
        "port": port,
        "scheme": scheme,
        "url": f"{scheme}://127.0.0.1:{port}/",
        "pid": web_pid if is_running else None,
        "electron_running": instances.get("electron_running", False),
        "electron_pids": instances.get("electron_pids", []),
        "port_in_use": port_busy,
        "estimated_ram_saved_mb": 1600 if is_running and not instances.get("electron_running") else 0,
    }


def print_web_banner(
    url: str,
    port: int,
    csrf_token: str,
    proxy_url: Optional[str],
    proxy_active: bool,
    ls_path: Path,
    killed_electron: bool = False,
    log_path: Optional[Path] = None,
    direct: bool = False,
    web_bundle_path: Optional[Path | str] = None,
):
    """Renders a beautiful Rich banner for Antigravity Web Mode."""
    try:
        term_cols, _ = shutil.get_terminal_size(fallback=(80, 24))
    except Exception:
        term_cols = 80

    c_w = getattr(console, "width", None)
    term_width = c_w if (c_w is not None and c_w > 0) else term_cols
    is_compact = term_width < 90

    table = Table(show_header=False, box=None, padding=(0, 1), expand=True)
    table.add_column("Key", style="bold cyan", no_wrap=True)
    table.add_column("Value", ratio=1, overflow="fold")

    table.add_row("🌐 Antigravity Web UI:", f"[bold green]{url}[/bold green]")
    table.add_row("⚡ Performance Mode:", "[bold yellow]Standalone Web (No Electron)[/bold yellow]")
    table.add_row("💾 Memory Saved:", "[bold green]RAM Saved[/bold green] [dim](Electron GUI skipped)[/dim]")

    if web_bundle_path:
        bundle_str = str(web_bundle_path)
        if len(bundle_str) > 35 and is_compact:
            bundle_str = Path(bundle_str).name
        table.add_row("🧩 Web UI Bundle:", f"[bold magenta]Patched Web Hub[/bold magenta] [dim]({bundle_str})[/dim]")

    if direct:
        proxy_display = "[bold green]Standalone Direct Mode[/bold green] [dim](Official Google Backend)[/dim]"
    elif proxy_active and proxy_url:
        mode_note = f"({proxy_url} · Multi-Account Active)" if not is_compact else f"({proxy_url})"
        proxy_display = f"[bold green]Proxy Mode (Connected)[/bold green] [dim]{mode_note}[/dim]"
    elif proxy_url:
        proxy_display = "[bold green]Standalone Direct Mode[/bold green] [dim](Official Google Backend)[/dim]"
    else:
        proxy_display = "[bold green]Standalone Direct Mode[/bold green] [dim](Official Google Backend)[/dim]"
    table.add_row("🔄 Antigravity Mode:", proxy_display)

    table.add_row("🔑 CSRF Token:", f"[dim]{csrf_token}[/dim]")

    try:
        ls_str = str(Path(ls_path).resolve())
    except Exception:
        ls_str = str(ls_path)
    table.add_row("📦 Server Binary:", f"[dim]{ls_str}[/dim]")

    if log_path:
        try:
            log_str = str(Path(log_path).resolve())
        except Exception:
            log_str = str(log_path)
        table.add_row("📄 Server Logs:", f"[dim]{log_str}[/dim]")

    if killed_electron:
        table.add_row("🧹 Electron Cleanup:", "[bold green]Closed old Electron window to free memory[/bold green]")

    ssl_hint = (
        "[dim]Browser will ask to accept self-signed SSL certificate for local HTTPS. Click Advanced -> Proceed.[/dim]"
        if not is_compact
        else "[dim]Local HTTPS SSL: Click Advanced -> Proceed in browser.[/dim]"
    )
    table.add_row("ℹ️  SSL Notice:", ssl_hint)

    panel = Panel(
        table,
        title="[bold white]🚀 Google Antigravity Web Mode [dim](Zero Electron Overhead)[/dim][/bold white]",
        border_style="cyan",
        subtitle="[dim]Press Ctrl+C to stop server[/dim]",
        padding=(0, 1),
    )
    console.print(panel)


def extract_auth_urls_from_log(log_path: Path, start_offset: int = 0) -> tuple[list[str], int]:
    """
    Reads log starting at start_offset and extracts new ANTIGRAVITY_OPEN_URL links.
    Returns (new_urls, new_offset).
    """
    urls: list[str] = []
    new_offset = start_offset
    if not log_path or not log_path.is_file():
        return urls, new_offset

    try:
        size = log_path.stat().st_size
        if size < start_offset:
            start_offset = 0
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            f.seek(start_offset)
            for line in f:
                if "ANTIGRAVITY_OPEN_URL:" in line:
                    auth_link = line.split("ANTIGRAVITY_OPEN_URL:", 1)[1].strip()
                    if auth_link and auth_link not in urls:
                        urls.append(auth_link)
            new_offset = f.tell()
    except Exception:
        pass
    return urls, new_offset


def _resolve_web_cwd(workdir: Optional[str | Path] = None) -> str:
    """
    Resolves the working directory for the launched Antigravity Web process.
    Honors explicit workdir, AGY_WEB_CWD, or AGY_CALLER_CWD (exported by start_proxy.sh),
    and falls back to the user's home directory when started from the agy-proxy repo or '/'.
    """
    for candidate in (workdir, os.environ.get("AGY_WEB_CWD"), os.environ.get("AGY_CALLER_CWD")):
        if candidate:
            try:
                p = Path(candidate).expanduser().resolve()
                if p.is_dir():
                    return str(p)
            except Exception:
                pass

    repo_root = Path(__file__).resolve().parent.parent
    try:
        cur_cwd = Path.cwd().resolve()
    except Exception:
        return str(Path.home())

    if cur_cwd == repo_root or cur_cwd == Path("/"):
        return str(Path.home())
    return str(cur_cwd)


def launch_antigravity_web(
    port: int = DEFAULT_WEB_PORT,
    host: str = "127.0.0.1",
    proxy_url: Optional[str] = None,
    proxy_port: Optional[int] = None,
    open_browser: bool = False,
    no_open: Optional[bool] = None,
    browser: Optional[str] = None,
    kill_electron: bool = False,
    ls_path: Optional[str | Path] = None,
    editor_path: Optional[str | Path] = None,
    detach: bool = False,
    ide_version: str = DEFAULT_IDE_VERSION,
    verbose: bool = False,
    log_path: Optional[str | Path] = None,
    direct: bool = False,
    restart: bool = False,
    patched: bool = False,
    force_patch: bool = False,
    bundle_dir: Optional[str | Path] = None,
    use_hub: bool = False,
    workdir: Optional[str | Path] = None,
    quiet: bool = False,
    use_https: bool = False,
) -> int:
    """
    Main entry point for starting Antigravity in browser Web Mode.
    Handles discovery (language_server --standalone or `agy --hub`), Electron cleanup,
    proxy detection, browser opening, and process lifecycle.
    """
    hub_mode = bool(use_hub)
    if hub_mode:
        resolved_ls = find_agy_cli_binary(custom_path=ls_path or editor_path)
        if (not resolved_ls or not resolved_ls.is_file()) and not (ls_path or editor_path) and sys.stdin and sys.stdin.isatty():
            resolved_ls = download_agy_cli(interactive=True)
        if not resolved_ls or not resolved_ls.is_file():
            console.print("[bold red]❌ Error: Could not locate `agy` CLI binary for --hub mode.[/bold red]")
            console.print("Expected `~/.gemini/bin/agy` or specify via `AGY_CLI_BIN=/path/to/agy`.")
            return 1
    else:
        resolved_ls = find_language_server(custom_path=ls_path or editor_path, interactive=True)
        if not resolved_ls or not resolved_ls.is_file():
            console.print("[bold red]❌ Error: Could not locate Antigravity language_server binary.[/bold red]")
            console.print("Please install Antigravity or specify the path via [bold cyan]--ls-path /path/to/binary[/bold cyan] or [bold cyan]-e /path/to/editor[/bold cyan].")
            console.print("You can also configure it permanently with: [bold cyan]agy-proxy config set ls-path <PATH>[/bold cyan]")
            return 1
        resolved_ls = resolve_real_language_server(resolved_ls)
        os.environ["ANTIGRAVITY_HARNESS_PATH"] = str(resolved_ls)
        patch_webm_encoder(resolved_ls)

    # Prepare log path
    effective_log_path = Path(log_path) if log_path else Path.home() / ".config" / "Antigravity" / "logs" / "language_server.log"
    try:
        effective_log_path.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

    # Check running instances
    instances = get_running_instances()
    killed_any = False

    if instances.get("electron_running"):
        if kill_electron:
            console.print("[bold yellow]🧹 Terminating existing Electron Antigravity processes to free RAM...[/bold yellow]")
            killed = kill_electron_instances()
            killed_any = len(killed) > 0
            console.print(f"[bold green]✓ Stopped {len(killed)} Electron process(es).[/bold green]")
        elif not quiet:
            console.print("[bold yellow]⚠️  Notice: Running Electron Antigravity instance detected.[/bold yellow]")
            console.print("Closing the Electron window will free RAM. You can use [bold cyan]--kill-electron[/bold cyan] to do this automatically.")

    # Determine whether to auto-open browser (default: strictly False to prevent tab spam)
    should_open = bool(open_browser)
    if no_open:
        should_open = False

    # Check proxy status first (auto-discovering custom ports like 8002 if not explicitly overridden)
    if direct:
        effective_proxy_url = None
        proxy_alive = False
    else:
        candidate_url = proxy_url
        if not candidate_url and proxy_port and proxy_port != DEFAULT_PROXY_PORT:
            candidate_url = f"http://127.0.0.1:{proxy_port}"
        if candidate_url and not candidate_url.startswith(("http://", "https://")):
            candidate_url = f"http://{candidate_url}"
        discovered = discover_running_proxy_url(preferred_url=candidate_url)
        if discovered:
            effective_proxy_url = discovered
            proxy_alive = True
        else:
            effective_proxy_url = candidate_url or DEFAULT_PROXY_URL
            proxy_alive = False

    # Check if a running standalone instance is in a mismatched mode or pointing to a different proxy port
    running_standalone_details = [
        ls for ls in instances.get("language_server_details", []) if ls.get("standalone")
    ]
    scheme = "https" if use_https else "http"
    should_restart_for_mode_switch = False
    if running_standalone_details and is_port_in_use(port, host):
        cmd_str = running_standalone_details[0].get("cmd", "")
        existing_scheme = running_standalone_details[0].get("web_scheme")
        m_ep = re.search(r"--?cloud_code_endpoint(?:=|\s+)(\S+)", cmd_str)
        existing_ep = m_ep.group(1).rstrip("/") if m_ep else ""
        existing_points_to_local_proxy = bool(
            existing_ep and ("127.0.0.1" in existing_ep or "localhost" in existing_ep)
        )
        desired_points_to_proxy = proxy_alive and not direct
        desired_ep = (effective_proxy_url or "").rstrip("/")

        if existing_scheme and existing_scheme != scheme:
            console.print(f"[bold yellow]🔄 Web protocol changed ({existing_scheme.upper()} → {scheme.upper()}). Auto-restarting Antigravity Web...[/bold yellow]")
            should_restart_for_mode_switch = True
        elif existing_points_to_local_proxy and not desired_points_to_proxy:
            console.print("[bold yellow]🔄 Stale instance detected (pointing to offline proxy). Auto-restarting in Direct Google Mode...[/bold yellow]")
            should_restart_for_mode_switch = True
        elif not existing_points_to_local_proxy and desired_points_to_proxy:
            console.print(f"[bold yellow]🔄 Detected running instance in Direct mode while proxy is online at {desired_ep}. Auto-restarting in Proxy Mode...[/bold yellow]")
            should_restart_for_mode_switch = True
        elif existing_points_to_local_proxy and desired_points_to_proxy and existing_ep != desired_ep:
            console.print(f"[bold yellow]🔄 Proxy endpoint changed ({existing_ep} → {desired_ep}). Auto-restarting Antigravity Web...[/bold yellow]")
            should_restart_for_mode_switch = True

    if restart or should_restart_for_mode_switch:
        killed = kill_standalone_instances(port=port)
        if killed:
            console.print(f"[bold green]✓ Stopped {len(killed)} previous Antigravity Web process(es).[/bold green]")
        for _ in range(25):
            if not is_port_in_use(port, host):
                break
            time.sleep(0.1)
        instances = get_running_instances()

    # Check if port is already in use
    url = f"{scheme}://{host}:{port}/"
    if is_port_in_use(port, host):
        console.print(f"[bold yellow]⚠️  Port {port} is already in use.[/bold yellow]")
        if instances.get("language_server_running"):
            console.print(f"[bold green]✓ Antigravity Web is already running at:[/bold green] [bold cyan]{url}[/bold cyan]")
            if should_open:
                console.print("🌐 Opening web browser...")
                open_browser_async(url, browser_name=browser, delay=0.5, port=port, csrf_token=get_csrf_token(), use_https=use_https)
            return 0
        else:
            console.print(f"[bold red]❌ Port {port} is occupied by another process. Please choose a different port with --port <number> or use --restart.[/bold red]")
            return 1

    token = get_csrf_token()
    target_bundle: Optional[Path] = None
    if patched:
        try:
            target_bundle = prepare_patched_web_bundle(
                resolved_ls,
                bundle_dir=Path(bundle_dir) if bundle_dir else None,
                force=force_patch,
                direct=direct,
                proxy_active=proxy_alive,
                proxy_url=effective_proxy_url if proxy_alive else None,
            )
        except Exception as e:
            console.print(f"[bold red]❌ Failed to prepare patched web bundle: {e}[/bold red]")
            return 1

    if hub_mode:
        cmd = build_hub_args(
            agy_path=resolved_ls,
            port=port,
            csrf_token=token,
            proxy_url=effective_proxy_url if proxy_alive else None,
            direct=direct,
        )
    else:
        cmd = build_web_args(
            ls_path=resolved_ls,
            port=port,
            csrf_token=token,
            proxy_url=effective_proxy_url if proxy_alive else None,
            ide_version=ide_version,
            direct=direct,
            web_bundle_path=target_bundle,
            exit_on_stdin_close=not detach,
            use_https=use_https,
        )

    if not quiet:
        print_web_banner(
            url=url,
            port=port,
            csrf_token=token,
            proxy_url=effective_proxy_url,
            proxy_active=proxy_alive,
            ls_path=resolved_ls,
            killed_electron=killed_any,
            log_path=effective_log_path if not verbose else None,
            direct=direct,
            web_bundle_path=target_bundle,
        )

    # Launch browser after delay only if requested
    if should_open:
        open_browser_async(url, browser_name=browser, delay=2.5, port=port, csrf_token=token, use_https=use_https)

    # Proactively sync active primary OAuth session to standalone web token if missing or invalid
    try:
        from agy_proxy.auth import AccountPool
        from agy_proxy.switcher import activate_account_in_antigravity, resolve_antigravity_destinations

        standalone_token_files = resolve_antigravity_destinations("standalone")
        if standalone_token_files:
            standalone_token_file = standalone_token_files[0]
            needs_sync = not standalone_token_file.is_file() or standalone_token_file.stat().st_size == 0
            if not needs_sync:
                try:
                    import json

                    tok_data = json.loads(standalone_token_file.read_text(encoding="utf-8"))
                    tok_inner = tok_data.get("token", {})
                    if not tok_inner.get("access_token") and not tok_inner.get("refresh_token"):
                        needs_sync = True
                except Exception:
                    needs_sync = True

            if needs_sync:
                from agy_proxy.auth.constants import GCP_TOS_CLIENT_ID

                pool = AccountPool()
                pool.load_accounts()
                primary = pool.get_primary_account()
                sync_candidate = None
                if standalone_token_file.name.endswith("-unified"):
                    if primary and primary.auth_method == "consumer" and getattr(primary, "client_id", None) == GCP_TOS_CLIENT_ID:
                        sync_candidate = primary
                    else:
                        sync_candidate = next(
                            (
                                a for a in pool.accounts.values()
                                if getattr(a, "enabled", True)
                                and a.auth_method == "consumer"
                                and getattr(a, "client_id", None) == GCP_TOS_CLIENT_ID
                            ),
                            None,
                        )
                    if sync_candidate is None:
                        logger.warning(
                            "Skipping proactive sync to %s: no pool OAuth account uses Antigravity v2.42+ "
                            "unified client_id (%s). Writing a legacy client token would trigger "
                            "oauth2 unauthorized_client on refresh (~1h).",
                            standalone_token_file,
                            GCP_TOS_CLIENT_ID,
                        )
                elif primary and primary.auth_method == "consumer":
                    sync_candidate = primary

                if sync_candidate is not None:
                    import asyncio

                    try:
                        loop = asyncio.get_running_loop()
                    except RuntimeError:
                        loop = None

                    if loop and loop.is_running():
                        import concurrent.futures

                        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                            executor.submit(
                                asyncio.run,
                                activate_account_in_antigravity(
                                    sync_candidate,
                                    target_paths=[standalone_token_file],
                                    allow_overwrite=True,
                                ),
                            ).result()
                    else:
                        asyncio.run(
                            activate_account_in_antigravity(
                                sync_candidate,
                                target_paths=[standalone_token_file],
                                allow_overwrite=True,
                            )
                        )
                    logger.info("Automatically synchronized active OAuth session to standalone web token: %s", standalone_token_file)
    except Exception as e:
        logger.debug("Could not verify/sync standalone token: %s", e)

    # Launch server process
    log_out = None
    proc_cwd = _resolve_web_cwd(workdir)
    proc_env = os.environ.copy()
    proc_env["ANTIGRAVITY_SERVER_CSRF_TOKEN"] = token
    if os.environ.get("AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP"):
        proc_env["AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP"] = os.environ["AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP"]
    if effective_proxy_url and proxy_alive and not direct:
        clean_proxy = effective_proxy_url.rstrip("/")
        proc_env["CLOUD_CODE_URL"] = clean_proxy
        proc_env.pop("AICODE_ENDPOINT_URL", None)
        proc_env["USER_INFO_OVERRIDE_URL"] = f"{clean_proxy}/oauth2/v2/userinfo"
    if hub_mode:
        proc_env["AGY_ENABLE_HUB"] = "1"
        proc_env["AGY_CLI_DISABLE_SAFETY_FILTERING"] = "1"
    proc_env["ANTIGRAVITY_VSCODE_HOST"] = "1"

    initial_log_offset = 0
    if effective_log_path.is_file():
        try:
            initial_log_offset = effective_log_path.stat().st_size
        except Exception:
            initial_log_offset = 0

    def _monitor_auth_urls(start_offset: int = 0):
        seen_urls = set()
        current_offset = start_offset
        for _ in range(120):
            if effective_log_path.is_file():
                try:
                    new_urls, current_offset = extract_auth_urls_from_log(effective_log_path, current_offset)
                    for auth_link in new_urls:
                        if auth_link not in seen_urls:
                            seen_urls.add(auth_link)
                            console.print(f"\n[bold yellow]🔑 Antigravity Authentication URL:[/bold yellow]\n[bold underline cyan]{auth_link}[/bold underline cyan]\n")
                except Exception:
                    pass
            time.sleep(0.5)

    threading.Thread(target=_monitor_auth_urls, args=(initial_log_offset,), daemon=True).start()

    try:
        if detach:
            if not quiet:
                console.print("[bold green]🚀 Running Antigravity Web in background daemon mode...[/bold green]")
            if not verbose:
                log_out = open(effective_log_path, "a", encoding="utf-8")
                target_out = log_out
                target_err = subprocess.STDOUT
            else:
                target_out = subprocess.DEVNULL
                target_err = subprocess.DEVNULL

            proc = subprocess.Popen(
                cmd,
                stdout=target_out,
                stderr=target_err,
                start_new_session=True,
                env=proc_env,
                cwd=proc_cwd,
            )
            if not quiet:
                console.print(f"Server started with PID: [bold cyan]{proc.pid}[/bold cyan]")
            return 0

        # Foreground mode: forward signals gracefully
        if not verbose:
            log_out = open(effective_log_path, "a", encoding="utf-8")
            proc = subprocess.Popen(cmd, stdout=log_out, stderr=subprocess.STDOUT, env=proc_env, cwd=proc_cwd)
        else:
            proc = subprocess.Popen(cmd, env=proc_env, cwd=proc_cwd)

        def _signal_handler(signum, frame):
            try:
                proc.terminate()
            except Exception:
                pass

        signal.signal(signal.SIGINT, _signal_handler)
        signal.signal(signal.SIGTERM, _signal_handler)

        # Health check: verify process didn't terminate immediately at startup
        try:
            exit_code = proc.wait(timeout=1.2)
            console.print(f"[bold red]❌ Antigravity Web process stopped immediately (exit code {exit_code}).[/bold red]")
            if effective_log_path.is_file():
                try:
                    log_lines = effective_log_path.read_text(encoding="utf-8").splitlines()[-15:]
                    if log_lines:
                        console.print("[bold yellow]Recent server log output:[/bold yellow]")
                        for line in log_lines:
                            console.print(f"[dim]{line}[/dim]")
                except Exception:
                    pass
            return exit_code
        except subprocess.TimeoutExpired:
            # Process started successfully and is still running normally
            pass

        return proc.wait()
    except KeyboardInterrupt:
        console.print("\n[dim]Stopping Antigravity Web Server...[/dim]")
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            pass
        return 0
    except Exception as e:
        console.print(f"[bold red]❌ Failed to start Antigravity Web Server:[/bold red] {e}")
        return 1
    finally:
        if log_out and not log_out.closed:
            try:
                log_out.flush()
                log_out.close()
            except Exception:
                pass

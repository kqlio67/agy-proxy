"""Lightweight async Git/VCS status and mutation helper (stdlib only)."""

from __future__ import annotations

import asyncio
import json
import os
from typing import AsyncIterator

_DEFAULT_STATUS_TIMEOUT = 3.0
_DEFAULT_MUTATION_TIMEOUT = 15.0


def _empty_vcs_state() -> dict:
    return {
        "vcsType": 0,
        "root": "",
        "branch": "",
        "staged": [],
        "unstaged": [],
        "untracked": [],
        "ahead": 0,
        "behind": 0,
    }


async def _run_git(
    cwd: str,
    args: list[str],
    timeout: float = _DEFAULT_STATUS_TIMEOUT,
) -> tuple[int, str, str]:
    """Execute a git command safely without blocking the event loop."""
    if not cwd or not os.path.isdir(cwd):
        return (-1, "", f"Workspace directory does not exist: {cwd}")

    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-c",
            "core.quotepath=false",
            *args,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return (-1, "", "git executable not found")
    except OSError as exc:
        return (-1, "", str(exc))

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.communicate()
        except Exception:
            pass
        return (-1, "", "git command timed out")

    return (
        proc.returncode if proc.returncode is not None else -1,
        stdout_bytes.decode("utf-8", errors="replace"),
        stderr_bytes.decode("utf-8", errors="replace"),
    )


def _parse_porcelain_v2(output: str, root: str) -> dict:
    """Parse `git status --porcelain=v2 --branch` output into our state dict."""
    branch = ""
    ahead = 0
    behind = 0
    staged: list[str] = []
    unstaged: list[str] = []
    untracked: list[str] = []

    for raw_line in output.splitlines():
        if not raw_line:
            continue
        if raw_line.startswith("# branch.head "):
            branch = raw_line[len("# branch.head ") :].strip()
        elif raw_line.startswith("# branch.ab "):
            parts = raw_line.split()
            for token in parts[2:]:
                if token.startswith("+"):
                    try:
                        ahead = int(token[1:])
                    except ValueError:
                        pass
                elif token.startswith("-"):
                    try:
                        behind = int(token[1:])
                    except ValueError:
                        pass
        elif raw_line.startswith("1 "):
            parts = raw_line.split(" ", 8)
            if len(parts) >= 9:
                xy = parts[1]
                path = parts[8]
                if len(xy) >= 2:
                    if xy[0] != ".":
                        staged.append(path)
                    if xy[1] != ".":
                        unstaged.append(path)
        elif raw_line.startswith("2 "):
            parts = raw_line.split(" ", 9)
            if len(parts) >= 10:
                xy = parts[1]
                path = parts[9].split("\t", 1)[0]
                if len(xy) >= 2:
                    if xy[0] != ".":
                        staged.append(path)
                    if xy[1] != ".":
                        unstaged.append(path)
        elif raw_line.startswith("u "):
            parts = raw_line.split(" ", 10)
            if len(parts) >= 11:
                xy = parts[1]
                path = parts[10]
                if len(xy) >= 2 and xy[0] != ".":
                    staged.append(path)
                unstaged.append(path)
        elif raw_line.startswith("? "):
            untracked.append(raw_line[2:])

    return {
        "vcsType": 1,
        "root": root,
        "branch": branch,
        "staged": staged,
        "unstaged": unstaged,
        "untracked": untracked,
        "ahead": ahead,
        "behind": behind,
    }


async def get_vcs_state(workspace: str) -> dict:
    """Return current VCS state for a workspace directory."""
    if not workspace or not os.path.isdir(workspace):
        return _empty_vcs_state()

    (status_rc, status_out, _), (root_rc, root_out, _) = await asyncio.gather(
        _run_git(workspace, ["status", "--porcelain=v2", "--branch"], timeout=_DEFAULT_STATUS_TIMEOUT),
        _run_git(workspace, ["rev-parse", "--show-toplevel"], timeout=_DEFAULT_STATUS_TIMEOUT),
    )
    if status_rc != 0:
        return _empty_vcs_state()

    root = root_out.strip() if root_rc == 0 else os.path.abspath(workspace)
    return _parse_porcelain_v2(status_out, root)


async def _mutation_result(workspace: str, rc: int, stdout: str, stderr: str) -> dict:
    state = await get_vcs_state(workspace)
    return {
        "ok": rc == 0,
        "error": "" if rc == 0 else (stderr.strip() or stdout.strip() or "git command failed"),
        "stdout": stdout.strip(),
        "stderr": stderr.strip(),
        "state": state,
    }


async def git_stage(workspace: str, paths: list[str] | None = None) -> dict:
    """Stage specific paths, or all changes when paths is omitted/empty."""
    args = ["add", "--", *paths] if paths else ["add", "-A"]
    rc, stdout, stderr = await _run_git(workspace, args, timeout=_DEFAULT_MUTATION_TIMEOUT)
    return await _mutation_result(workspace, rc, stdout, stderr)


async def git_unstage(workspace: str, paths: list[str] | None = None) -> dict:
    """Unstage specific paths, or all staged changes when paths is omitted/empty."""
    if paths:
        rc, stdout, stderr = await _run_git(
            workspace, ["restore", "--staged", "--", *paths], timeout=_DEFAULT_MUTATION_TIMEOUT
        )
        if rc != 0:
            rc2, stdout2, stderr2 = await _run_git(
                workspace, ["reset", "HEAD", "--", *paths], timeout=_DEFAULT_MUTATION_TIMEOUT
            )
            if rc2 == 0:
                return await _mutation_result(workspace, rc2, stdout2, stderr2)
            rc3, stdout3, stderr3 = await _run_git(
                workspace, ["rm", "--cached", "--", *paths], timeout=_DEFAULT_MUTATION_TIMEOUT
            )
            if rc3 == 0:
                return await _mutation_result(workspace, rc3, stdout3, stderr3)
            return await _mutation_result(workspace, rc, stdout, stderr)
        return await _mutation_result(workspace, rc, stdout, stderr)

    rc, stdout, stderr = await _run_git(workspace, ["reset"], timeout=_DEFAULT_MUTATION_TIMEOUT)
    return await _mutation_result(workspace, rc, stdout, stderr)


async def git_commit(workspace: str, message: str) -> dict:
    """Create a git commit with the provided message."""
    if not message or not message.strip():
        return {
            "ok": False,
            "error": "Commit message is required",
            "stdout": "",
            "stderr": "",
            "state": await get_vcs_state(workspace),
        }
    rc, stdout, stderr = await _run_git(
        workspace, ["commit", "-m", message], timeout=_DEFAULT_MUTATION_TIMEOUT
    )
    return await _mutation_result(workspace, rc, stdout, stderr)


async def git_discard(workspace: str, paths: list[str]) -> dict:
    """Discard unstaged working-tree changes for the specified paths."""
    if not paths:
        return {
            "ok": False,
            "error": "No paths specified",
            "stdout": "",
            "stderr": "",
            "state": await get_vcs_state(workspace),
        }
    rc, stdout, stderr = await _run_git(
        workspace, ["restore", "--", *paths], timeout=_DEFAULT_MUTATION_TIMEOUT
    )
    if rc != 0:
        rc2, stdout2, stderr2 = await _run_git(
            workspace, ["checkout", "--", *paths], timeout=_DEFAULT_MUTATION_TIMEOUT
        )
        if rc2 == 0:
            return await _mutation_result(workspace, rc2, stdout2, stderr2)
    return await _mutation_result(workspace, rc, stdout, stderr)


async def watch_vcs_state(
    workspace: str,
    interval_sec: float = 2.0,
) -> AsyncIterator[dict]:
    """Yield VCS state snapshots only when the serialized state changes."""
    sleep_sec = max(0.2, float(interval_sec))
    last_snapshot: str | None = None
    while True:
        state = await get_vcs_state(workspace)
        snapshot = json.dumps(state, sort_keys=True, separators=(",", ":"))
        if snapshot != last_snapshot:
            last_snapshot = snapshot
            yield state
        await asyncio.sleep(sleep_sec)

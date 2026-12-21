"""Lightweight workspace search, directory watching, and file snapshot/revert helpers.

Stdlib-only module. Uses ``rg`` (ripgrep) when available on ``PATH``, with clean
pure-Python fallbacks.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import os
import re
import shutil
from collections.abc import AsyncIterator
from typing import Any

IGNORE_DIRS: frozenset[str] = frozenset(
    {".git", "node_modules", ".venv", "__pycache__"}
)
DEFAULT_SEARCH_TIMEOUT: float = 10.0
MAX_LINE_LENGTH: int = 500
MAX_FALLBACK_FILE_BYTES: int = 2 * 1024 * 1024
MAX_SNAPSHOT_BYTES: int = 2 * 1024 * 1024
MIN_WATCH_INTERVAL: float = 0.3


def _rg_ignore_args() -> list[str]:
    args: list[str] = []
    for name in sorted(IGNORE_DIRS):
        args.extend(["--glob", f"!{name}"])
        args.extend(["--glob", f"!**/{name}/**"])
    return args


def _to_posix_rel(path: str) -> str:
    return path.replace(os.sep, "/").lstrip("./") or path


def _truncate_line(text: str, limit: int = MAX_LINE_LENGTH) -> str:
    cleaned = text.strip()
    if len(cleaned) > limit:
        return cleaned[:limit]
    return cleaned


def _search_files_python(root: str, query: str, max_results: int) -> list[str]:
    needle = query.lower()
    results: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORE_DIRS)
        for filename in sorted(filenames):
            full = os.path.join(dirpath, filename)
            rel = _to_posix_rel(os.path.relpath(full, root))
            if needle and needle not in rel.lower():
                continue
            results.append(rel)
            if len(results) >= max_results:
                return results
    return results


async def _run_rg_lines(
    args: list[str],
    cwd: str,
    timeout: float = DEFAULT_SEARCH_TIMEOUT,
) -> tuple[int, list[str]]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return -1, []
    return proc.returncode or 0, stdout.decode("utf-8", errors="replace").splitlines()


async def search_files(
    root: str,
    query: str = "",
    max_results: int = 200,
    timeout: float = DEFAULT_SEARCH_TIMEOUT,
) -> list[str]:
    """Return relative workspace file paths matching ``query`` (substring, case-insensitive)."""
    if max_results <= 0 or not root or not os.path.isdir(root):
        return []

    rg = shutil.which("rg")
    if rg:
        args = [rg, "--files", "--hidden", "--no-messages", "--color=never"]
        args.extend(_rg_ignore_args())
        try:
            rc, lines = await _run_rg_lines(args, cwd=root, timeout=timeout)
        except OSError:
            rc, lines = -2, []

        if rc in (0, 1):
            needle = query.lower()
            out: list[str] = []
            for line in lines:
                rel = _to_posix_rel(line)
                if not rel:
                    continue
                if needle and needle not in rel.lower():
                    continue
                out.append(rel)
                if len(out) >= max_results:
                    break
            return out
        if rc == -1:
            return []

    return await asyncio.to_thread(_search_files_python, root, query, max_results)


def _is_binary_sample(sample: bytes) -> bool:
    return b"\x00" in sample


def _search_code_python(
    root: str,
    query: str,
    max_results: int,
    case_sensitive: bool,
    is_regex: bool,
) -> list[dict[str, Any]]:
    pattern: re.Pattern[str] | None = None
    needle = query if case_sensitive else query.lower()
    if is_regex:
        try:
            pattern = re.compile(query, 0 if case_sensitive else re.IGNORECASE)
        except re.error:
            return []

    results: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORE_DIRS)
        for filename in sorted(filenames):
            full = os.path.join(dirpath, filename)
            try:
                if os.path.getsize(full) > MAX_FALLBACK_FILE_BYTES:
                    continue
                with open(full, "rb") as fh:
                    raw = fh.read()
            except OSError:
                continue
            if _is_binary_sample(raw[:4096]):
                continue
            text = raw.decode("utf-8", errors="replace")
            rel = _to_posix_rel(os.path.relpath(full, root))
            for lineno, line in enumerate(text.splitlines(), start=1):
                matched = (
                    bool(pattern.search(line))
                    if pattern is not None
                    else (needle in (line if case_sensitive else line.lower()))
                )
                if matched:
                    results.append(
                        {
                            "path": rel,
                            "line": lineno,
                            "text": _truncate_line(line),
                        }
                    )
                    if len(results) >= max_results:
                        return results
    return results


async def search_code(
    root: str,
    query: str,
    max_results: int = 200,
    case_sensitive: bool = False,
    is_regex: bool = False,
    timeout: float = DEFAULT_SEARCH_TIMEOUT,
) -> list[dict[str, Any]]:
    """Search file contents under ``root``. Returns ``[{path, line, text}]``."""
    if not query or max_results <= 0 or not root or not os.path.isdir(root):
        return []

    rg = shutil.which("rg")
    if rg:
        args = [
            rg,
            "--json",
            "--no-messages",
            "--hidden",
            "--max-count",
            str(max_results),
            "-s" if case_sensitive else "-i",
        ]
        if not is_regex:
            args.append("-F")
        args.extend(_rg_ignore_args())
        args.extend(["--", query])

        try:
            rc, lines = await _run_rg_lines(args, cwd=root, timeout=timeout)
        except OSError:
            rc, lines = -2, []

        if rc in (0, 1):
            results: list[dict[str, Any]] = []
            for raw_line in lines:
                try:
                    event = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if event.get("type") != "match":
                    continue
                data = event.get("data") or {}
                path_text = (data.get("path") or {}).get("text")
                line_num = data.get("line_number")
                line_text = (data.get("lines") or {}).get("text", "")
                if not path_text or not isinstance(line_num, int):
                    continue
                results.append(
                    {
                        "path": _to_posix_rel(path_text),
                        "line": line_num,
                        "text": _truncate_line(line_text),
                    }
                )
                if len(results) >= max_results:
                    break
            return results
        if rc in (-1, 2):
            return []

    return await asyncio.to_thread(
        _search_code_python, root, query, max_results, case_sensitive, is_regex
    )


def _scan_fingerprint(root: str, max_entries: int) -> dict[str, tuple[int, int]]:
    snapshot: dict[str, tuple[int, int]] = {}
    if not os.path.isdir(root) or max_entries <= 0:
        return snapshot

    stack = [root]
    while stack and len(snapshot) < max_entries:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    if len(snapshot) >= max_entries:
                        break
                    name = entry.name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if name in IGNORE_DIRS:
                                continue
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            rel = _to_posix_rel(os.path.relpath(entry.path, root))
                            snapshot[rel] = (st.st_mtime_ns, st.st_size)
                    except OSError:
                        continue
        except OSError:
            continue
    return snapshot


async def watch_directory(
    root: str,
    interval_sec: float = 1.5,
    max_entries: int = 10000,
) -> AsyncIterator[dict[str, Any]]:
    """Yield change events when ``root``'s mtime/size fingerprint changes."""
    interval = max(MIN_WATCH_INTERVAL, float(interval_sec))
    prev = await asyncio.to_thread(_scan_fingerprint, root, max_entries)

    while True:
        await asyncio.sleep(interval)
        curr = await asyncio.to_thread(_scan_fingerprint, root, max_entries)
        added = sorted(p for p in curr if p not in prev)
        deleted = sorted(p for p in prev if p not in curr)
        modified = sorted(p for p in curr if p in prev and curr[p] != prev[p])
        if added or modified or deleted:
            prev = curr
            yield {
                "root": root,
                "changed": True,
                "added": added,
                "modified": modified,
                "deleted": deleted,
            }


def _read_text_or_binary(data: bytes | None) -> tuple[str | None, bool]:
    if data is None:
        return "", False
    if _is_binary_sample(data[:4096]):
        return None, True
    return data.decode("utf-8", errors="replace"), False


def _unified_diff(path: str, current: bytes | None, target: bytes | None) -> str:
    curr_text, curr_bin = _read_text_or_binary(current)
    tgt_text, tgt_bin = _read_text_or_binary(target)
    if curr_bin or tgt_bin:
        return f"Binary file {path} differs"
    assert curr_text is not None and tgt_text is not None
    diff_lines = difflib.unified_diff(
        curr_text.splitlines(),
        tgt_text.splitlines(),
        fromfile=f"a/{os.path.basename(path)}",
        tofile=f"b/{os.path.basename(path)}",
        lineterm="",
    )
    return "\n".join(diff_lines)


class FileSnapshotStore:
    """In-memory per-cascade file snapshot store supporting preview and revert."""

    def __init__(self, max_file_bytes: int = MAX_SNAPSHOT_BYTES) -> None:
        self.max_file_bytes = max_file_bytes
        # cascade_id -> {(step_index, abs_path): original_bytes_or_None}
        self._records: dict[str, dict[tuple[int, str], bytes | None]] = {}

    def capture_before_write(
        self,
        cascade_id: str,
        step_index: int,
        path: str,
    ) -> None:
        """Capture original file bytes (or ``None`` if non-existent) before a write.

        Idempotent per ``(cascade_id, step_index, path)``. Skips files larger than
        ``max_file_bytes``.
        """
        norm_path = os.path.abspath(path)
        cascade_map = self._records.setdefault(cascade_id, {})
        key = (int(step_index), norm_path)
        if key in cascade_map:
            return

        if not os.path.exists(norm_path):
            cascade_map[key] = None
            return

        if not os.path.isfile(norm_path):
            return

        try:
            if os.path.getsize(norm_path) > self.max_file_bytes:
                return
            with open(norm_path, "rb") as fh:
                cascade_map[key] = fh.read()
        except OSError:
            return

    def _earliest_after(
        self,
        cascade_id: str,
        target_step_index: int,
    ) -> dict[str, tuple[int, bytes | None]]:
        cascade_map = self._records.get(cascade_id)
        if not cascade_map:
            return {}
        chosen: dict[str, tuple[int, bytes | None]] = {}
        for (step_idx, norm_path), original in cascade_map.items():
            if step_idx <= target_step_index:
                continue
            prev = chosen.get(norm_path)
            if prev is None or step_idx < prev[0]:
                chosen[norm_path] = (step_idx, original)
        return chosen

    def preview_revert(self, cascade_id: str, target_step_index: int) -> dict[str, Any]:
        """Preview restoring all snapshots strictly after ``target_step_index``."""
        chosen = self._earliest_after(cascade_id, target_step_index)
        files: list[dict[str, str]] = []
        for norm_path in sorted(chosen):
            _, original = chosen[norm_path]
            current: bytes | None = None
            if os.path.isfile(norm_path):
                try:
                    if os.path.getsize(norm_path) <= self.max_file_bytes:
                        with open(norm_path, "rb") as fh:
                            current = fh.read()
                except OSError:
                    current = None
            action = "delete" if original is None else "restore"
            files.append(
                {
                    "path": norm_path,
                    "action": action,
                    "diff": _unified_diff(norm_path, current, original),
                }
            )
        return {
            "cascadeId": cascade_id,
            "targetStepIndex": target_step_index,
            "files": files,
        }

    def revert(self, cascade_id: str, target_step_index: int) -> dict[str, Any]:
        """Restore earliest snapshot > ``target_step_index`` for each touched file."""
        chosen = self._earliest_after(cascade_id, target_step_index)
        reverted_files: list[str] = []
        deleted_files: list[str] = []
        errors: list[str] = []
        succeeded_paths: set[str] = set()

        for norm_path in sorted(chosen):
            _, original = chosen[norm_path]
            try:
                if original is None:
                    if os.path.exists(norm_path):
                        os.remove(norm_path)
                        deleted_files.append(norm_path)
                else:
                    parent = os.path.dirname(norm_path)
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    with open(norm_path, "wb") as fh:
                        fh.write(original)
                    reverted_files.append(norm_path)
                succeeded_paths.add(norm_path)
            except OSError as exc:
                errors.append(f"{norm_path}: {exc}")

        cascade_map = self._records.get(cascade_id)
        if cascade_map is not None:
            to_remove = [
                key
                for key in cascade_map
                if key[0] > target_step_index and key[1] in succeeded_paths
            ]
            for key in to_remove:
                del cascade_map[key]
            if not cascade_map:
                del self._records[cascade_id]

        return {
            "cascadeId": cascade_id,
            "targetStepIndex": target_step_index,
            "revertedFiles": reverted_files,
            "deletedFiles": deleted_files,
            "errors": errors,
        }

    def clear_cascade(self, cascade_id: str) -> None:
        """Drop all recorded snapshots for ``cascade_id``."""
        self._records.pop(cascade_id, None)

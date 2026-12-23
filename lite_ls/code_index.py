"""Lightweight SQLite FTS5 code index for fast workspace search (stdlib only)."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

_IGNORE_DIRS = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".next",
    ".cache",
})
_MAX_FILE_BYTES = 512 * 1024  # 512 KiB per indexed text file
_MAX_INDEX_FILES = 15_000


def _is_probably_binary(sample: bytes) -> bool:
    return b"\x00" in sample[:4096]


class CodeIndex:
    """Thread-safe incremental SQLite FTS5 full-text index for a workspace."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._fts_available = False
        self._indexed_root: str = ""
        self._last_indexed_at: float = 0.0
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS index_files (
                    path TEXT PRIMARY KEY,
                    mtime_ns INTEGER NOT NULL,
                    size INTEGER NOT NULL
                )
                """
            )
            try:
                self._conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS code_fts USING fts5(
                        path UNINDEXED,
                        content,
                        tokenize='unicode61'
                    )
                    """
                )
                self._fts_available = True
            except sqlite3.OperationalError:
                self._fts_available = False
            self._conn.commit()

    @property
    def fts_available(self) -> bool:
        return self._fts_available

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def status(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM index_files").fetchone()
            count = int(row["cnt"]) if row else 0
        return {
            "ftsAvailable": self._fts_available,
            "root": self._indexed_root,
            "indexedFiles": count,
            "lastIndexedAt": self._last_indexed_at,
        }

    def index_workspace(self, root: str | Path, *, max_files: int = _MAX_INDEX_FILES) -> dict[str, Any]:
        """Incrementally index text files under ``root`` using mtime+size fingerprints."""
        root_path = Path(root).expanduser().resolve()
        if not root_path.is_dir() or not self._fts_available:
            return self.status()

        seen: set[str] = set()
        added = 0
        updated = 0
        removed = 0

        with self._lock:
            existing_rows = self._conn.execute("SELECT path, mtime_ns, size FROM index_files").fetchall()
            existing: dict[str, tuple[int, int]] = {
                str(r["path"]): (int(r["mtime_ns"]), int(r["size"])) for r in existing_rows
            }

            stack: list[Path] = [root_path]
            scanned = 0
            while stack and scanned < max_files:
                current = stack.pop()
                try:
                    with os.scandir(current) as it:
                        for entry in it:
                            if scanned >= max_files:
                                break
                            name = entry.name
                            if entry.is_dir(follow_symlinks=False):
                                if name not in _IGNORE_DIRS:
                                    stack.append(Path(entry.path))
                                continue
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            scanned += 1
                            try:
                                st = entry.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            if st.st_size > _MAX_FILE_BYTES:
                                continue
                            rel = Path(entry.path).relative_to(root_path).as_posix()
                            seen.add(rel)
                            prev = existing.get(rel)
                            if prev == (st.st_mtime_ns, st.st_size):
                                continue
                            try:
                                raw = Path(entry.path).read_bytes()
                            except OSError:
                                continue
                            if _is_probably_binary(raw):
                                continue
                            text = raw.decode("utf-8", errors="ignore")
                            self._conn.execute("DELETE FROM code_fts WHERE path = ?", (rel,))
                            self._conn.execute(
                                "INSERT INTO code_fts (path, content) VALUES (?, ?)",
                                (rel, text),
                            )
                            self._conn.execute(
                                "INSERT OR REPLACE INTO index_files (path, mtime_ns, size) VALUES (?, ?, ?)",
                                (rel, st.st_mtime_ns, st.st_size),
                            )
                            if prev is None:
                                added += 1
                            else:
                                updated += 1
                except OSError:
                    continue

            stale = [p for p in existing if p not in seen]
            for rel in stale:
                self._conn.execute("DELETE FROM code_fts WHERE path = ?", (rel,))
                self._conn.execute("DELETE FROM index_files WHERE path = ?", (rel,))
                removed += 1

            self._conn.commit()
            self._indexed_root = str(root_path)
            self._last_indexed_at = time.time()

        st_out = self.status()
        st_out.update({"added": added, "updated": updated, "removed": removed})
        return st_out

    def search(self, query: str, *, max_results: int = 50) -> list[dict[str, Any]]:
        """Query the FTS5 index and return matching file paths with line-level snippets."""
        q = str(query or "").strip()
        if not q or not self._fts_available:
            return []

        # Escape double quotes to build a safe FTS5 phrase query.
        safe_q = '"' + q.replace('"', '""') + '"'
        limit = max(1, min(int(max_results or 50), 200))

        with self._lock:
            try:
                rows = self._conn.execute(
                    """
                    SELECT path, content
                    FROM code_fts
                    WHERE code_fts MATCH ?
                    ORDER BY rank
                    LIMIT ?
                    """,
                    (safe_q, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                return []

        q_low = q.lower()
        hits: list[dict[str, Any]] = []
        for row in rows:
            rel = str(row["path"])
            content = str(row["content"])
            matched_line = False
            for idx, line in enumerate(content.splitlines(), 1):
                if q_low in line.lower():
                    hits.append({
                        "path": rel,
                        "line": idx,
                        "text": line.strip()[:500],
                    })
                    matched_line = True
                    if len(hits) >= limit:
                        return hits
                    break
            if not matched_line:
                hits.append({"path": rel, "line": 1, "text": content.splitlines()[0][:500] if content else ""})
                if len(hits) >= limit:
                    return hits
        return hits

"""Lightweight SQLite store for trajectories/conversations (inspired by localharness/steps)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any


class TrajectoryStore:
    """Thread-safe minimal SQLite storage for Cascade conversations and steps."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS trajectories (
                    cascade_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    model TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'IDLE',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS steps (
                    step_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cascade_id TEXT NOT NULL,
                    step_index INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    step_type TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    FOREIGN KEY (cascade_id) REFERENCES trajectories(cascade_id)
                        ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_steps_cascade
                    ON steps(cascade_id, step_index);

                CREATE TABLE IF NOT EXISTS sidecars (
                    sidecar_id TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    project_id TEXT NOT NULL DEFAULT '',
                    all_projects INTEGER NOT NULL DEFAULT 0,
                    config_json TEXT NOT NULL DEFAULT '{}',
                    args_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'IDLE',
                    last_error TEXT NOT NULL DEFAULT '',
                    last_run_at REAL,
                    last_conversation_id TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sidecar_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sidecar_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    message TEXT NOT NULL,
                    conversation_id TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    FOREIGN KEY (sidecar_id) REFERENCES sidecars(sidecar_id)
                        ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_sidecar_events
                    ON sidecar_events(sidecar_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS kv_store (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.commit()

    def create_trajectory(
        self,
        *,
        title: str = "New conversation",
        model: str = "gemini-2.5-flash",
        cascade_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cid = cascade_id or str(uuid.uuid4())
        now = time.time()
        meta_str = json.dumps(metadata or {})
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO trajectories (cascade_id, title, model, status, created_at, updated_at, metadata_json)
                VALUES (?, ?, ?, 'IDLE', ?, ?, ?)
                """,
                (cid, title, model, now, now, meta_str),
            )
            self._conn.commit()
        return self.get_trajectory(cid) or {}

    def list_trajectories(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT t.*, COUNT(s.step_id) AS step_count
                FROM trajectories t
                LEFT JOIN steps s ON s.cascade_id = t.cascade_id
                GROUP BY t.cascade_id
                ORDER BY t.updated_at DESC
                """
            ).fetchall()
        return [self._row_to_trajectory(r) for r in rows]

    def get_trajectory(self, cascade_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT t.*, COUNT(s.step_id) AS step_count
                FROM trajectories t
                LEFT JOIN steps s ON s.cascade_id = t.cascade_id
                WHERE t.cascade_id = ?
                GROUP BY t.cascade_id
                """,
                (cascade_id,),
            ).fetchone()
        return self._row_to_trajectory(row) if row else None

    def set_status(self, cascade_id: str, status: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE trajectories SET status = ?, updated_at = ? WHERE cascade_id = ?",
                (status, time.time(), cascade_id),
            )
            self._conn.commit()

    def update_annotations(
        self,
        cascade_id: str,
        annotations: dict[str, Any],
        *,
        merge: bool = True,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT metadata_json FROM trajectories WHERE cascade_id = ?",
                (cascade_id,),
            ).fetchone()
            if not row:
                return None
            meta = json.loads(row["metadata_json"] or "{}")
            existing = meta.get("annotations") if isinstance(meta.get("annotations"), dict) else {}
            if merge:
                merged = {**existing, **annotations}
            else:
                merged = dict(annotations)
            meta["annotations"] = merged
            self._conn.execute(
                "UPDATE trajectories SET metadata_json = ? WHERE cascade_id = ?",
                (json.dumps(meta), cascade_id),
            )
            self._conn.commit()
            return merged

    def update_title(self, cascade_id: str, title: str) -> None:
        snippet = " ".join(title.strip().split())[:120]
        if not snippet:
            return
        with self._lock:
            self._conn.execute(
                """
                UPDATE trajectories
                SET title = ?, updated_at = ?
                WHERE cascade_id = ?
                """,
                (snippet, time.time(), cascade_id),
            )
            self._conn.commit()

    def update_title_if_default(self, cascade_id: str, text: str) -> None:
        snippet = " ".join(text.strip().split())[:64]
        if not snippet:
            return
        with self._lock:
            self._conn.execute(
                """
                UPDATE trajectories
                SET title = ?, updated_at = ?
                WHERE cascade_id = ? AND title IN ('New conversation', 'Untitled Conversation', '')
                """,
                (snippet, time.time(), cascade_id),
            )
            self._conn.commit()

    def append_step(
        self,
        cascade_id: str,
        *,
        role: str,
        step_type: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        meta_str = json.dumps(metadata or {})
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(step_index), -1) AS max_idx FROM steps WHERE cascade_id = ?",
                (cascade_id,),
            ).fetchone()
            next_idx = int(row["max_idx"]) + 1 if row else 0
            cur = self._conn.execute(
                """
                INSERT INTO steps (cascade_id, step_index, role, step_type, content, created_at, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (cascade_id, next_idx, role, step_type, content, now, meta_str),
            )
            self._conn.execute(
                "UPDATE trajectories SET updated_at = ? WHERE cascade_id = ?",
                (now, cascade_id),
            )
            self._conn.commit()
            step_id = cur.lastrowid
        return {
            "stepId": step_id,
            "cascadeId": cascade_id,
            "stepIndex": next_idx,
            "role": role,
            "stepType": step_type,
            "content": content,
            "createdAt": now,
            "metadata": metadata or {},
        }

    def get_steps(self, cascade_id: str, *, offset: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM steps
                WHERE cascade_id = ?
                ORDER BY step_index ASC
                LIMIT ? OFFSET ?
                """,
                (cascade_id, limit, offset),
            ).fetchall()
        return [
            {
                "stepId": r["step_id"],
                "cascadeId": r["cascade_id"],
                "stepIndex": r["step_index"],
                "role": r["role"],
                "stepType": r["step_type"],
                "content": r["content"],
                "createdAt": r["created_at"],
                "metadata": json.loads(r["metadata_json"] or "{}"),
            }
            for r in rows
        ]

    def delete_trajectory(self, cascade_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM trajectories WHERE cascade_id = ?", (cascade_id,)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def delete_steps_after(self, cascade_id: str, step_index: int) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM steps WHERE cascade_id = ? AND step_index > ?",
                (cascade_id, step_index),
            )
            self._conn.execute(
                "UPDATE trajectories SET updated_at = ? WHERE cascade_id = ?",
                (time.time(), cascade_id),
            )
            self._conn.commit()
            return cur.rowcount

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute(
                "SELECT value_json FROM kv_store WHERE key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value_json"])
        except (TypeError, json.JSONDecodeError):
            return default

    def set_kv(self, key: str, value: Any) -> None:
        now = time.time()
        raw = json.dumps(value)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kv_store (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (key, raw, now),
            )
            self._conn.commit()

    def delete_kv(self, key: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM kv_store WHERE key = ?", (key,))
            self._conn.commit()
            return cur.rowcount > 0

    def upsert_sidecar(
        self,
        sidecar_id: str,
        *,
        config: dict[str, Any] | None = None,
        enabled: bool | None = None,
        project_id: str | None = None,
        all_projects: bool | None = None,
        argument_values: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        existing = self.get_sidecar(sidecar_id)
        if existing is None:
            cfg = config if isinstance(config, dict) else {}
            en = True if enabled is None else bool(enabled)
            pid = str(project_id or "")
            ap = bool(all_projects) if all_projects is not None else False
            args = argument_values if isinstance(argument_values, dict) else {}
            with self._lock:
                self._conn.execute(
                    """
                    INSERT INTO sidecars (
                        sidecar_id, enabled, project_id, all_projects,
                        config_json, args_json, status, last_error,
                        last_run_at, last_conversation_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'IDLE', '', NULL, '', ?, ?)
                    """,
                    (
                        sidecar_id,
                        1 if en else 0,
                        pid,
                        1 if ap else 0,
                        json.dumps(cfg),
                        json.dumps(args),
                        now,
                        now,
                    ),
                )
                self._conn.commit()
        else:
            cfg = config if isinstance(config, dict) else existing["config"]
            en = existing["userConfig"]["enabled"] if enabled is None else bool(enabled)
            pid = existing["projectId"] if project_id is None else str(project_id)
            ap = existing["allProjects"] if all_projects is None else bool(all_projects)
            args = argument_values if isinstance(argument_values, dict) else existing["argumentValues"]
            with self._lock:
                self._conn.execute(
                    """
                    UPDATE sidecars
                    SET enabled = ?, project_id = ?, all_projects = ?,
                        config_json = ?, args_json = ?, updated_at = ?
                    WHERE sidecar_id = ?
                    """,
                    (
                        1 if en else 0,
                        pid,
                        1 if ap else 0,
                        json.dumps(cfg),
                        json.dumps(args),
                        now,
                        sidecar_id,
                    ),
                )
                self._conn.commit()
        return self.get_sidecar(sidecar_id) or {}

    def get_sidecar(self, sidecar_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sidecars WHERE sidecar_id = ?", (sidecar_id,)
            ).fetchone()
        return self._row_to_sidecar(row) if row else None

    def list_sidecars(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sidecars ORDER BY created_at ASC"
            ).fetchall()
        return [self._row_to_sidecar(r) for r in rows]

    def set_sidecar_status(
        self,
        sidecar_id: str,
        status: str,
        *,
        last_error: str = "",
        last_run_at: float | None = None,
        last_conversation_id: str | None = None,
    ) -> None:
        now = time.time()
        with self._lock:
            if last_run_at is not None:
                self._conn.execute(
                    """
                    UPDATE sidecars
                    SET status = ?, last_error = ?, last_run_at = ?,
                        last_conversation_id = COALESCE(?, last_conversation_id), updated_at = ?
                    WHERE sidecar_id = ?
                    """,
                    (status, last_error, last_run_at, last_conversation_id, now, sidecar_id),
                )
            else:
                self._conn.execute(
                    "UPDATE sidecars SET status = ?, last_error = ?, updated_at = ? WHERE sidecar_id = ?",
                    (status, last_error, now, sidecar_id),
                )
            self._conn.commit()

    def delete_sidecar(self, sidecar_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM sidecars WHERE sidecar_id = ?", (sidecar_id,)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def append_sidecar_event(
        self,
        sidecar_id: str,
        *,
        kind: str,
        message: str,
        conversation_id: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO sidecar_events (sidecar_id, kind, message, conversation_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (sidecar_id, kind, message, conversation_id, now),
            )
            self._conn.commit()
            event_id = cur.lastrowid
        return {
            "eventId": str(event_id),
            "sidecarId": sidecar_id,
            "kind": kind,
            "message": message,
            "conversationId": conversation_id,
            "timestamp": now,
        }

    def list_sidecar_events(self, sidecar_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM sidecar_events
                WHERE sidecar_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (sidecar_id, limit),
            ).fetchall()
        return [
            {
                "eventId": str(r["event_id"]),
                "sidecarId": r["sidecar_id"],
                "kind": r["kind"],
                "message": r["message"],
                "conversationId": r["conversation_id"],
                "timestamp": r["created_at"],
            }
            for r in rows
        ]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_sidecar(row: sqlite3.Row) -> dict[str, Any]:
        status = str(row["status"] or "IDLE")
        # Map to Antigravity SidecarStatus enum integers (1=STOPPED, 2=STARTING, 3=RUNNING, 4=ERRORED)
        status_enum = {
            "STOPPED": 1,
            "STARTING": 2,
            "RUNNING": 3,
            "ERRORED": 4,
            "IDLE": 3 if row["enabled"] else 1,
        }.get(status, 1)
        return {
            "sidecarId": row["sidecar_id"],
            "config": json.loads(row["config_json"] or "{}"),
            "userConfig": {"enabled": bool(row["enabled"])},
            "projectId": row["project_id"],
            "allProjects": bool(row["all_projects"]),
            "argumentValues": json.loads(row["args_json"] or "{}"),
            "status": status_enum,
            "lastError": row["last_error"] or "",
            "lastRunAt": row["last_run_at"],
            "lastConversationId": row["last_conversation_id"] or "",
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    @staticmethod
    def _row_to_trajectory(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "cascadeId": row["cascade_id"],
            "title": row["title"],
            "model": row["model"],
            "status": row["status"],
            "stepCount": int(row["step_count"]) if "step_count" in row.keys() else 0,
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "metadata": json.loads(row["metadata_json"] or "{}"),
        }

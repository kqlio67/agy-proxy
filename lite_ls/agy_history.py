"""Read-only browser and importer for local Antigravity conversations (stdlib only).

Reads ``~/.gemini/antigravity/conversation_summaries.db`` strictly in read-only mode
(``?mode=ro``) and imports readable messages from
``~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl`` into
``lite_ls``'s own SQLite store without ever modifying Antigravity's files.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import quote

DEFAULT_AGY_DATA_DIR = Path.home() / ".gemini" / "antigravity"
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)


def _clean_user_content(raw: str) -> str:
    text = str(raw or "")
    m = _USER_REQ_RE.search(text)
    if m:
        return m.group(1).strip()
    return text.strip()


def _safe_conv_id(conv_id: str) -> str:
    cleaned = str(conv_id or "").strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        return ""
    return cleaned


class AntigravityHistoryReader:
    """Strictly read-only reader for Antigravity's local conversation history."""

    def __init__(self, data_dir: str | Path | None = None) -> None:
        self.data_dir = Path(data_dir).expanduser() if data_dir else DEFAULT_AGY_DATA_DIR

    @property
    def summaries_db(self) -> Path:
        return self.data_dir / "conversation_summaries.db"

    def list_conversations(self, *, limit: int = 100, query: str = "") -> list[dict[str, Any]]:
        """List conversation summaries from Antigravity's SQLite index (read-only)."""
        db_path = self.summaries_db
        if not db_path.is_file():
            return []

        lim = max(1, min(int(limit or 100), 500))
        q = str(query or "").strip().lower()
        uri = f"file:{quote(str(db_path.resolve()))}?mode=ro"

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            if q:
                like = f"%{q}%"
                rows = conn.execute(
                    """
                    SELECT conversation_id, title, preview, step_count, last_modified_time, workspace_uris
                    FROM conversation_summaries
                    WHERE LOWER(title) LIKE ? OR LOWER(preview) LIKE ? OR LOWER(conversation_id) LIKE ?
                    ORDER BY last_modified_time DESC
                    LIMIT ?
                    """,
                    (like, like, like, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT conversation_id, title, preview, step_count, last_modified_time, workspace_uris
                    FROM conversation_summaries
                    ORDER BY last_modified_time DESC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
        except sqlite3.Error:
            return []
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        results: list[dict[str, Any]] = []
        for row in rows:
            cid = str(row["conversation_id"] or "")
            if not cid:
                continue
            transcript = self._transcript_path(cid)
            results.append({
                "conversationId": cid,
                "title": str(row["title"] or ""),
                "preview": str(row["preview"] or ""),
                "stepCount": int(row["step_count"] or 0),
                "lastModifiedTime": str(row["last_modified_time"] or ""),
                "workspaceUris": str(row["workspace_uris"] or ""),
                "hasTranscript": transcript.is_file(),
            })
        return results

    def _transcript_path(self, conversation_id: str) -> Path:
        return (
            self.data_dir
            / "brain"
            / conversation_id
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )

    def read_messages(self, conversation_id: str, *, max_messages: int = 200) -> list[dict[str, Any]]:
        """Extract clean user/assistant text messages from a conversation's transcript.jsonl."""
        cid = _safe_conv_id(conversation_id)
        if not cid:
            return []
        path = self._transcript_path(cid)
        if not path.is_file():
            return []

        cap = max(1, min(int(max_messages or 200), 1000))
        messages: list[dict[str, Any]] = []
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    rec_type = str(obj.get("type") or "").upper()
                    content = obj.get("content")
                    if not isinstance(content, str) or not content.strip():
                        continue
                    if rec_type == "USER_INPUT":
                        cleaned = _clean_user_content(content)
                        if cleaned:
                            messages.append({
                                "role": "user",
                                "content": cleaned,
                                "createdAt": str(obj.get("created_at") or ""),
                                "sourceStepIndex": obj.get("step_index"),
                            })
                    elif rec_type == "PLANNER_RESPONSE":
                        messages.append({
                            "role": "assistant",
                            "content": content.strip(),
                            "createdAt": str(obj.get("created_at") or ""),
                            "model": str(obj.get("model") or ""),
                            "sourceStepIndex": obj.get("step_index"),
                        })
                    if len(messages) >= cap:
                        break
        except OSError:
            return []
        return messages

    def import_into_store(
        self,
        conversation_id: str,
        store: Any,
        *,
        model: str = "gemini-2.5-flash",
        max_messages: int = 200,
    ) -> dict[str, Any]:
        """Import a read-only Antigravity conversation into lite_ls's TrajectoryStore."""
        cid = _safe_conv_id(conversation_id)
        if not cid:
            return {"ok": False, "error": "Invalid conversation ID"}

        messages = self.read_messages(cid, max_messages=max_messages)
        if not messages:
            return {"ok": False, "error": "No readable transcript messages found for conversation"}

        title = f"Imported: {cid[:8]}"
        for item in self.list_conversations(limit=200, query=cid):
            if item["conversationId"] == cid and item.get("title"):
                title = item["title"]
                break

        traj = store.create_trajectory(title=title, model=model)
        new_cid = traj["cascadeId"]
        for msg in messages:
            meta: dict[str, Any] = {"importedFrom": cid}
            if msg.get("model"):
                meta["model"] = msg["model"]
            step_type = (
                "CORTEX_STEP_TYPE_USER_INPUT"
                if msg["role"] == "user"
                else "CORTEX_STEP_TYPE_PLANNER_RESPONSE"
            )
            store.append_step(
                new_cid,
                role=msg["role"],
                step_type=step_type,
                content=msg["content"],
                metadata=meta,
            )

        return {
            "ok": True,
            "sourceConversationId": cid,
            "cascadeId": new_cid,
            "title": title,
            "importedMessages": len(messages),
        }

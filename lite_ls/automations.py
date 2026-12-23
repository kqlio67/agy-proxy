"""Local Automations (Sidecars) scheduler for lite_ls.

Zero cloud-sync, zero telemetry — pure local SQLite + asyncio cron loop.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from .store import TrajectoryStore


def _field_matches(expr: str, value: int) -> bool:
    expr = expr.strip()
    if expr == "*":
        return True
    for part in expr.split(","):
        part = part.strip()
        if not part:
            continue
        if part.startswith("*/"):
            try:
                step = int(part[2:])
                if step > 0 and value % step == 0:
                    return True
            except ValueError:
                return False
        elif "-" in part:
            lo_s, hi_s = part.split("-", 1)
            try:
                lo, hi = int(lo_s), int(hi_s)
                if lo <= value <= hi:
                    return True
            except ValueError:
                return False
        else:
            try:
                if int(part) == value:
                    return True
            except ValueError:
                return False
    return False


def cron_matches(expr: str, dt: datetime) -> bool:
    """Match a standard 5-field cron expression (min hour dom month dow) against dt."""
    parts = expr.strip().split()
    if len(parts) != 5:
        return False
    minute, hour, dom, month, dow = parts
    # Standard cron: 0 or 7 is Sunday; Python weekday(): Monday=0..Sunday=6
    cron_dow = (dt.weekday() + 1) % 7
    return (
        _field_matches(minute, dt.minute)
        and _field_matches(hour, dt.hour)
        and _field_matches(dom, dt.day)
        and _field_matches(month, dt.month)
        and (_field_matches(dow, cron_dow) or (cron_dow == 0 and _field_matches(dow, 7)))
    )


def _extract_cron(config: dict[str, Any]) -> str:
    if not isinstance(config, dict):
        return ""
    for key in ("cronExpression", "cron", "schedule"):
        val = config.get(key)
        if isinstance(val, str) and len(val.strip().split()) == 5:
            return val.strip()
        if isinstance(val, dict):
            inner = val.get("cronExpression") or val.get("cron") or val.get("expression")
            if isinstance(inner, str) and len(inner.strip().split()) == 5:
                return inner.strip()
    sched_task = config.get("scheduledTask")
    if isinstance(sched_task, dict):
        for key in ("cronExpression", "cron", "schedule"):
            val = sched_task.get(key)
            if isinstance(val, str) and len(val.strip().split()) == 5:
                return val.strip()
    return ""


def _extract_prompt(config: dict[str, Any], sidecar_id: str) -> str:
    if isinstance(config, dict):
        for key in ("prompt", "instruction", "command"):
            val = config.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        sched_task = config.get("scheduledTask")
        if isinstance(sched_task, dict):
            for key in ("prompt", "instruction"):
                val = sched_task.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        disp = config.get("displayName") or config.get("description")
        if isinstance(disp, str) and disp.strip():
            return f"Run scheduled automation: {disp.strip()}"
    return f"Run scheduled automation: {sidecar_id}"


class AutomationManager:
    """Manages local sidecars/automations and triggers scheduled runs via asyncio."""

    def __init__(
        self,
        store: TrajectoryStore,
        run_prompt: Callable[[str, str], Awaitable[str]],
    ) -> None:
        self.store = store
        self._run_prompt = run_prompt
        self.subscribers: list[asyncio.Queue[dict[str, Any]]] = []
        self._running_tasks: dict[str, asyncio.Task[Any]] = {}
        self._last_fired_minute: dict[str, str] = {}
        self._scheduler_task: asyncio.Task[None] | None = None

    def list_sidecars(self) -> list[dict[str, Any]]:
        return self.store.list_sidecars()

    async def _broadcast(self) -> None:
        payload = {"sidecars": self.list_sidecars()}
        for q in list(self.subscribers):
            await q.put(payload)

    def start(self) -> None:
        if self._scheduler_task is None or self._scheduler_task.done():
            self._scheduler_task = asyncio.create_task(self._scheduler_loop())

    async def stop(self) -> None:
        if self._scheduler_task and not self._scheduler_task.done():
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
        for t in list(self._running_tasks.values()):
            if not t.done():
                t.cancel()
        self._running_tasks.clear()

    async def _scheduler_loop(self) -> None:
        while True:
            try:
                now_dt = datetime.now(timezone.utc)
                minute_key = now_dt.strftime("%Y-%m-%d %H:%M")
                for sc in self.list_sidecars():
                    sid = sc["sidecarId"]
                    if not sc["userConfig"]["enabled"]:
                        continue
                    cron_expr = _extract_cron(sc["config"])
                    if not cron_expr:
                        continue
                    if self._last_fired_minute.get(sid) == minute_key:
                        continue
                    if cron_matches(cron_expr, now_dt):
                        self._last_fired_minute[sid] = minute_key
                        await self.trigger_now(sid, reason="schedule")
            except asyncio.CancelledError:
                return
            except Exception:
                pass
            await asyncio.sleep(20)

    async def trigger_now(self, sidecar_id: str, *, reason: str = "manual") -> dict[str, Any]:
        sc = self.store.get_sidecar(sidecar_id)
        if sc is None:
            return {"ok": False, "error": f"Unknown sidecarId: {sidecar_id}"}

        existing = self._running_tasks.get(sidecar_id)
        if existing and not existing.done():
            return {"ok": True, "alreadyRunning": True, "sidecarId": sidecar_id}

        prompt = _extract_prompt(sc["config"], sidecar_id)
        self.store.set_sidecar_status(sidecar_id, "RUNNING")
        self.store.append_sidecar_event(
            sidecar_id,
            kind="started",
            message=f"Triggered ({reason}): {prompt[:160]}",
        )
        await self._broadcast()

        async def _exec() -> None:
            try:
                cid = await self._run_prompt(sidecar_id, prompt)
                self.store.set_sidecar_status(
                    sidecar_id,
                    "IDLE",
                    last_error="",
                    last_run_at=time.time(),
                    last_conversation_id=cid,
                )
                self.store.append_sidecar_event(
                    sidecar_id,
                    kind="completed",
                    message="Run completed",
                    conversation_id=cid,
                )
            except asyncio.CancelledError:
                self.store.set_sidecar_status(sidecar_id, "STOPPED", last_error="Cancelled")
                self.store.append_sidecar_event(sidecar_id, kind="cancelled", message="Run cancelled")
                raise
            except Exception as exc:
                err = f"{type(exc).__name__}: {exc}"
                self.store.set_sidecar_status(
                    sidecar_id,
                    "ERRORED",
                    last_error=err,
                    last_run_at=time.time(),
                )
                self.store.append_sidecar_event(sidecar_id, kind="error", message=err)
            finally:
                self._running_tasks.pop(sidecar_id, None)
                await self._broadcast()

        self._running_tasks[sidecar_id] = asyncio.create_task(_exec())
        return {"ok": True, "sidecarId": sidecar_id}

    async def handle_manage(self, body: dict[str, Any]) -> dict[str, Any]:
        sidecar_id = str(body.get("sidecarId") or "").strip()
        raw_action = body.get("action")
        action = int(raw_action) if isinstance(raw_action, (int, float)) else str(raw_action or "")

        if not sidecar_id:
            return {"ok": False, "error": "Missing sidecarId"}

        # 1 = disable, 2 = enable, 3 = delete, 4 = restart, 5 = create,
        # 6 = setProject, 7 = update, 8 = setAllProjects, 9 = updateArgs, 10 = runNow
        if action in (5, "SIDECAR_ACTION_CREATE"):
            cfg = body.get("config") if isinstance(body.get("config"), dict) else {}
            sc = self.store.upsert_sidecar(
                sidecar_id,
                config=cfg,
                enabled=True,
                project_id=str(body.get("projectId") or ""),
            )
            self.store.append_sidecar_event(sidecar_id, kind="created", message="Automation created")
            await self._broadcast()
            return {"sidecar": sc}

        if action in (7, "SIDECAR_ACTION_UPDATE"):
            cfg = body.get("config") if isinstance(body.get("config"), dict) else {}
            sc = self.store.upsert_sidecar(sidecar_id, config=cfg)
            self.store.append_sidecar_event(sidecar_id, kind="updated", message="Automation updated")
            await self._broadcast()
            return {"sidecar": sc}

        if action in (1, "SIDECAR_ACTION_DISABLE"):
            sc = self.store.upsert_sidecar(sidecar_id, enabled=False)
            self.store.set_sidecar_status(sidecar_id, "STOPPED")
            task = self._running_tasks.pop(sidecar_id, None)
            if task and not task.done():
                task.cancel()
            await self._broadcast()
            return {"sidecar": sc}

        if action in (2, "SIDECAR_ACTION_ENABLE"):
            sc = self.store.upsert_sidecar(sidecar_id, enabled=True)
            self.store.set_sidecar_status(sidecar_id, "IDLE")
            await self._broadcast()
            return {"sidecar": sc}

        if action in (3, "SIDECAR_ACTION_DELETE"):
            task = self._running_tasks.pop(sidecar_id, None)
            if task and not task.done():
                task.cancel()
            deleted = self.store.delete_sidecar(sidecar_id)
            await self._broadcast()
            return {"deleted": deleted, "sidecarId": sidecar_id}

        if action in (4, "SIDECAR_ACTION_RESTART"):
            task = self._running_tasks.pop(sidecar_id, None)
            if task and not task.done():
                task.cancel()
            self.store.set_sidecar_status(sidecar_id, "IDLE", last_error="")
            self.store.append_sidecar_event(sidecar_id, kind="restarted", message="Automation restarted")
            await self._broadcast()
            return {"ok": True, "sidecarId": sidecar_id}

        if action in (6, "SIDECAR_ACTION_SET_PROJECT"):
            sc = self.store.upsert_sidecar(sidecar_id, project_id=str(body.get("projectId") or ""))
            await self._broadcast()
            return {"sidecar": sc}

        if action in (8, "SIDECAR_ACTION_SET_ALL_PROJECTS"):
            sc = self.store.upsert_sidecar(sidecar_id, all_projects=bool(body.get("allProjects")))
            await self._broadcast()
            return {"sidecar": sc}

        if action in (9, "SIDECAR_ACTION_UPDATE_ARGS"):
            vals = body.get("argumentValues") if isinstance(body.get("argumentValues"), dict) else {}
            sc = self.store.upsert_sidecar(sidecar_id, argument_values=vals)
            await self._broadcast()
            return {"sidecar": sc}

        if action in (10, "SIDECAR_ACTION_RUN_NOW"):
            return await self.trigger_now(sidecar_id, reason="manual")

        return {"ok": False, "error": f"Unsupported action: {raw_action}"}

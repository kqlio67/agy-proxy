"""Lightweight, defensive MCP (Model Context Protocol) client manager.

Supports both stdio (newline-delimited JSON-RPC 2.0 over subprocess pipes) and
HTTP (JSON-RPC 2.0 POST via stdlib ``urllib.request``) MCP servers using only
the Python standard library.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from typing import Any
import urllib.error
import urllib.request

DEFAULT_MCP_CONFIG_PATH = "~/.gemini/antigravity/mcp_config.json"
DEFAULT_TIMEOUT_SEC = 10.0
DEFAULT_TERMINATE_TIMEOUT_SEC = 2.0
SUBPROCESS_STREAM_LIMIT = 4 * 1024 * 1024  # 4 MiB per JSON-RPC line
STDERR_MAX_LINES = 100
PROTOCOL_VERSION = "2024-11-05"
SUBSCRIBER_QUEUE_MAXSIZE = 32


class McpRpcError(RuntimeError):
    """Raised when an MCP server returns a JSON-RPC error object."""

    def __init__(self, code: int | None, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def _detect_transport(cfg: dict[str, Any]) -> str:
    if isinstance(cfg.get("url"), str) and cfg["url"].strip():
        return "http"
    if isinstance(cfg.get("command"), str) and cfg["command"].strip():
        return "stdio"
    return "unknown"


class _StdioMcpClient:
    """Newline-delimited JSON-RPC 2.0 client over subprocess stdio."""

    def __init__(
        self,
        name: str,
        command: str,
        args: list[str],
        env: dict[str, str] | None = None,
        *,
        connect_timeout: float = DEFAULT_TIMEOUT_SEC,
        request_timeout: float = DEFAULT_TIMEOUT_SEC,
    ) -> None:
        self.name = name
        self.command = os.path.expanduser(command)
        self.args = list(args)
        self.env = env
        self.connect_timeout = connect_timeout
        self.request_timeout = request_timeout

        self._proc: asyncio.subprocess.Process | None = None
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._stderr: deque[str] = deque(maxlen=STDERR_MAX_LINES)
        self._closed = False

    @property
    def connected(self) -> bool:
        return (
            not self._closed
            and self._proc is not None
            and self._proc.returncode is None
        )

    def stderr_tail(self, lines: int = 5) -> str:
        if not self._stderr:
            return ""
        tail = list(self._stderr)[-lines:]
        return " | ".join(tail)

    async def connect(self) -> dict[str, Any]:
        merged_env = os.environ.copy()
        if self.env:
            for k, v in self.env.items():
                merged_env[str(k)] = str(v)

        self._proc = await asyncio.create_subprocess_exec(
            self.command,
            *self.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=merged_env,
            limit=SUBPROCESS_STREAM_LIMIT,
        )
        self._closed = False
        self._stdout_task = asyncio.create_task(self._read_stdout(), name=f"mcp-stdout:{self.name}")
        self._stderr_task = asyncio.create_task(self._read_stderr(), name=f"mcp-stderr:{self.name}")

        try:
            init_res = await self.request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "lite-ls", "version": "1.0.0"},
                },
                timeout=self.connect_timeout,
            )
            await self.notify("notifications/initialized", {})
            return init_res
        except Exception:
            detail = self.stderr_tail()
            await self.close()
            if detail:
                raise RuntimeError(f"MCP '{self.name}' initialize failed ({detail})")
            raise

    async def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                raw = await self._proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                msg_id = msg.get("id")
                if isinstance(msg_id, int) and msg_id in self._pending:
                    fut = self._pending.pop(msg_id)
                    if not fut.done():
                        fut.set_result(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._fail_pending(ConnectionError(f"MCP '{self.name}' stdout read failed: {exc}"))
        finally:
            if not self._closed:
                tail = self.stderr_tail()
                suffix = f" ({tail})" if tail else ""
                self._fail_pending(ConnectionError(f"MCP '{self.name}' closed stdout{suffix}"))

    async def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            while True:
                raw = await self._proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    self._stderr.append(line)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    def _fail_pending(self, exc: BaseException) -> None:
        while self._pending:
            _, fut = self._pending.popitem()
            if not fut.done():
                fut.set_exception(exc)

    async def _write_json(self, payload: dict[str, Any]) -> None:
        if not self.connected or self._proc is None or self._proc.stdin is None:
            raise ConnectionError(f"MCP '{self.name}' is not connected")
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(data)
            await self._proc.stdin.drain()

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        await self._write_json(payload)

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut

        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
        }
        if params is not None:
            payload["params"] = params

        try:
            await self._write_json(payload)
            msg = await asyncio.wait_for(fut, timeout=timeout or self.request_timeout)
        except Exception:
            self._pending.pop(req_id, None)
            raise

        err = msg.get("error")
        if isinstance(err, dict):
            raise McpRpcError(
                err.get("code"),
                str(err.get("message") or "MCP RPC error"),
                err.get("data"),
            )
        result = msg.get("result")
        return result if isinstance(result, dict) else {"value": result}

    async def close(self) -> None:
        if self._closed and self._proc is None:
            return
        self._closed = True
        self._fail_pending(ConnectionError(f"MCP '{self.name}' closed"))

        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            if proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=DEFAULT_TERMINATE_TIMEOUT_SEC)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=DEFAULT_TERMINATE_TIMEOUT_SEC)
                    except (asyncio.TimeoutError, ProcessLookupError):
                        pass

        for task in (self._stdout_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        for task in (self._stdout_task, self._stderr_task):
            if task is not None:
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._stdout_task = None
        self._stderr_task = None


class _HttpMcpClient:
    """JSON-RPC 2.0 POST client over HTTP/HTTPS using stdlib urllib."""

    def __init__(
        self,
        name: str,
        url: str,
        headers: dict[str, str] | None = None,
        *,
        connect_timeout: float = DEFAULT_TIMEOUT_SEC,
        request_timeout: float = DEFAULT_TIMEOUT_SEC,
    ) -> None:
        self.name = name
        self.url = url.strip()
        self.headers = {str(k): str(v) for k, v in (headers or {}).items()}
        self.connect_timeout = connect_timeout
        self.request_timeout = request_timeout
        self._next_id = 0
        self._session_id: str | None = None
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected

    def _post_sync(self, payload: dict[str, Any], timeout: float, is_notification: bool = False) -> dict[str, Any] | None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        req_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self.headers,
        }
        if self._session_id:
            req_headers["Mcp-Session-Id"] = self._session_id

        req = urllib.request.Request(self.url, data=body, headers=req_headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self._session_id = sid
                content_type = (resp.headers.get("Content-Type") or "").lower()
                raw = resp.read().decode("utf-8", errors="replace").strip()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            if is_notification and exc.code in (202, 204, 404, 405):
                return None
            raise RuntimeError(f"HTTP {exc.code} from MCP '{self.name}': {detail or exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"HTTP request failed for MCP '{self.name}': {exc.reason}") from exc

        if not raw or is_notification:
            return None

        if "text/event-stream" in content_type:
            last_obj: dict[str, Any] | None = None
            for line in raw.splitlines():
                if line.startswith("data:"):
                    data_str = line[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        parsed = json.loads(data_str)
                        if isinstance(parsed, dict):
                            last_obj = parsed
                    except json.JSONDecodeError:
                        continue
            if last_obj is None:
                raise RuntimeError(f"Empty SSE response from MCP '{self.name}'")
            return last_obj

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Invalid JSON from MCP '{self.name}': {exc}") from exc
        if not isinstance(parsed, dict):
            return {"result": {"value": parsed}}
        return parsed

    async def connect(self) -> dict[str, Any]:
        self._connected = False
        res = await self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "lite-ls", "version": "1.0.0"},
            },
            timeout=self.connect_timeout,
        )
        self._connected = True
        try:
            await self.notify("notifications/initialized", {})
        except Exception:
            # Some stateless HTTP MCP servers omit notification handling.
            pass
        return res

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        await asyncio.to_thread(self._post_sync, payload, self.request_timeout, True)

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
        }
        if params is not None:
            payload["params"] = params
        msg = await asyncio.to_thread(self._post_sync, payload, timeout or self.request_timeout, False)
        if not isinstance(msg, dict):
            return {}
        err = msg.get("error")
        if isinstance(err, dict):
            raise McpRpcError(
                err.get("code"),
                str(err.get("message") or "MCP RPC error"),
                err.get("data"),
            )
        result = msg.get("result")
        return result if isinstance(result, dict) else {"value": result}

    async def close(self) -> None:
        self._connected = False
        self._session_id = None


@dataclass
class _ServerEntry:
    name: str
    config: dict[str, Any]
    transport: str
    disabled: bool = False
    status: str = "disconnected"
    error: str | None = None
    tools: list[dict[str, Any]] = field(default_factory=list)
    prompts: list[dict[str, Any]] = field(default_factory=list)
    resources: list[dict[str, Any]] = field(default_factory=list)
    client: _StdioMcpClient | _HttpMcpClient | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def to_state_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "transport": self.transport,
            "status": self.status,
            "error": self.error,
            "disabled": self.disabled,
            "toolCount": len(self.tools),
            "tools": [dict(t) for t in self.tools],
            "prompts": [dict(p) for p in self.prompts],
            "resources": [dict(r) for r in self.resources],
        }


class McpManager:
    """Manages lifecycle, discovery, tool/prompt/resource calls, and live state push for MCP servers."""

    def __init__(
        self,
        config_path: str | None = None,
        *,
        connect_timeout: float = DEFAULT_TIMEOUT_SEC,
        request_timeout: float = DEFAULT_TIMEOUT_SEC,
    ) -> None:
        raw_path = config_path if config_path is not None else DEFAULT_MCP_CONFIG_PATH
        self.config_path = Path(os.path.expanduser(raw_path))
        self.connect_timeout = connect_timeout
        self.request_timeout = request_timeout

        self._configs: dict[str, dict[str, Any]] = {}
        self._entries: dict[str, _ServerEntry] = {}
        self._disabled_overrides: dict[str, bool] = {}
        self._subscribers: set[asyncio.Queue[list[dict[str, Any]]]] = set()

    def load_config(self) -> dict[str, dict[str, Any]]:
        """Read MCP server config from disk. Missing or malformed files yield zero servers."""
        parsed: dict[str, dict[str, Any]] = {}
        try:
            if not self.config_path.is_file():
                self._configs = {}
                return {}
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            self._configs = {}
            return {}

        if not isinstance(data, dict):
            self._configs = {}
            return {}

        servers = data.get("mcpServers")
        if not isinstance(servers, dict):
            self._configs = {}
            return {}

        for raw_name, raw_cfg in servers.items():
            name = str(raw_name).strip()
            if not name or not isinstance(raw_cfg, dict):
                continue
            args = raw_cfg.get("args")
            env = raw_cfg.get("env")
            headers = raw_cfg.get("headers")
            norm: dict[str, Any] = {
                "command": raw_cfg.get("command") if isinstance(raw_cfg.get("command"), str) else None,
                "args": [str(a) for a in args] if isinstance(args, list) else [],
                "env": {str(k): str(v) for k, v in env.items()} if isinstance(env, dict) else {},
                "url": raw_cfg.get("url") if isinstance(raw_cfg.get("url"), str) else None,
                "headers": {str(k): str(v) for k, v in headers.items()} if isinstance(headers, dict) else {},
                "disabled": bool(raw_cfg.get("disabled", False)),
            }
            if name in self._disabled_overrides:
                norm["disabled"] = self._disabled_overrides[name]
            parsed[name] = norm

        self._configs = parsed
        self._sync_entries_with_configs()
        return {k: dict(v) for k, v in parsed.items()}

    def _sync_entries_with_configs(self) -> None:
        for name, cfg in self._configs.items():
            transport = _detect_transport(cfg)
            disabled = bool(cfg.get("disabled", False))
            if name not in self._entries:
                self._entries[name] = _ServerEntry(
                    name=name,
                    config=dict(cfg),
                    transport=transport,
                    disabled=disabled,
                    status="disabled" if disabled else "disconnected",
                )
            else:
                entry = self._entries[name]
                entry.config = dict(cfg)
                entry.transport = transport
                entry.disabled = disabled
                if disabled and entry.client is None:
                    entry.status = "disabled"

    def _build_client(self, entry: _ServerEntry) -> _StdioMcpClient | _HttpMcpClient:
        cfg = entry.config
        if entry.transport == "http":
            return _HttpMcpClient(
                entry.name,
                str(cfg["url"]),
                headers=cfg.get("headers") or {},
                connect_timeout=self.connect_timeout,
                request_timeout=self.request_timeout,
            )
        if entry.transport == "stdio":
            return _StdioMcpClient(
                entry.name,
                str(cfg["command"]),
                args=cfg.get("args") or [],
                env=cfg.get("env") or {},
                connect_timeout=self.connect_timeout,
                request_timeout=self.request_timeout,
            )
        raise ValueError(f"MCP server '{entry.name}' has neither 'command' nor 'url'")

    async def _disconnect_entry(self, entry: _ServerEntry, *, new_status: str) -> None:
        client = entry.client
        entry.client = None
        if client is not None:
            try:
                await client.close()
            except Exception:
                pass
        entry.tools = []
        entry.prompts = []
        entry.resources = []
        entry.status = new_status
        if new_status != "error":
            entry.error = None

    async def _connect_and_discover_entry(self, entry: _ServerEntry) -> None:
        async with entry.lock:
            if entry.disabled:
                await self._disconnect_entry(entry, new_status="disabled")
                return

            await self._disconnect_entry(entry, new_status="disconnected")
            try:
                client = self._build_client(entry)
                await client.connect()
                entry.client = client
            except Exception as exc:
                entry.client = None
                entry.status = "error"
                entry.error = str(exc)
                entry.tools = []
                entry.prompts = []
                entry.resources = []
                return

            tools: list[dict[str, Any]] = []
            prompts: list[dict[str, Any]] = []
            resources: list[dict[str, Any]] = []

            try:
                res = await client.request("tools/list", {})
                raw_tools = res.get("tools") if isinstance(res, dict) else None
                if isinstance(raw_tools, list):
                    for t in raw_tools:
                        if isinstance(t, dict) and t.get("name"):
                            tools.append(
                                {
                                    "server": entry.name,
                                    "name": str(t["name"]),
                                    "description": str(t.get("description") or ""),
                                    "inputSchema": (
                                        t.get("inputSchema")
                                        if isinstance(t.get("inputSchema"), dict)
                                        else {"type": "object", "properties": {}}
                                    ),
                                }
                            )
            except Exception:
                pass

            try:
                res = await client.request("prompts/list", {})
                raw_prompts = res.get("prompts") if isinstance(res, dict) else None
                if isinstance(raw_prompts, list):
                    for p in raw_prompts:
                        if isinstance(p, dict) and p.get("name"):
                            prompts.append(
                                {
                                    "server": entry.name,
                                    "name": str(p["name"]),
                                    "description": str(p.get("description") or ""),
                                    "arguments": p.get("arguments") if isinstance(p.get("arguments"), list) else [],
                                }
                            )
            except Exception:
                pass

            try:
                res = await client.request("resources/list", {})
                raw_resources = res.get("resources") if isinstance(res, dict) else None
                if isinstance(raw_resources, list):
                    for r in raw_resources:
                        if isinstance(r, dict) and r.get("uri"):
                            resources.append(
                                {
                                    "server": entry.name,
                                    "uri": str(r["uri"]),
                                    "name": str(r.get("name") or r["uri"]),
                                    "description": str(r.get("description") or ""),
                                    "mimeType": str(r.get("mimeType") or ""),
                                }
                            )
            except Exception:
                pass

            entry.tools = tools
            entry.prompts = prompts
            entry.resources = resources
            entry.status = "connected"
            entry.error = None

    async def refresh_all(self) -> list[dict[str, Any]]:
        """Reload config, connect all enabled servers, and discover capabilities."""
        self.load_config()

        removed = [name for name in list(self._entries.keys()) if name not in self._configs]
        for name in removed:
            entry = self._entries.pop(name)
            async with entry.lock:
                await self._disconnect_entry(entry, new_status="disconnected")

        tasks = [
            asyncio.create_task(self._connect_and_discover_entry(entry))
            for entry in list(self._entries.values())
        ]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        states = self.list_states()
        self._notify(states)
        return states

    def list_states(self) -> list[dict[str, Any]]:
        """Return snapshot of all known MCP server states."""
        return [
            self._entries[name].to_state_dict()
            for name in sorted(self._entries.keys())
        ]

    async def toggle_server(self, name: str, enabled: bool) -> dict[str, Any]:
        """Enable or disable a server in memory, start/stop it, and notify subscribers."""
        if name not in self._entries:
            self.load_config()
        entry = self._entries.get(name)
        if entry is None:
            return {
                "name": name,
                "transport": "unknown",
                "status": "error",
                "error": f"Unknown MCP server: {name}",
                "disabled": not enabled,
                "toolCount": 0,
                "tools": [],
                "prompts": [],
                "resources": [],
            }

        self._disabled_overrides[name] = not enabled
        entry.disabled = not enabled
        if name in self._configs:
            self._configs[name]["disabled"] = not enabled

        if enabled:
            await self._connect_and_discover_entry(entry)
        else:
            async with entry.lock:
                await self._disconnect_entry(entry, new_status="disabled")

        self._notify(self.list_states())
        return entry.to_state_dict()

    def get_all_tools(self) -> list[dict[str, Any]]:
        """Return tool definitions from all connected, enabled MCP servers."""
        out: list[dict[str, Any]] = []
        for name in sorted(self._entries.keys()):
            entry = self._entries[name]
            if not entry.disabled and entry.status == "connected":
                out.extend(dict(t) for t in entry.tools)
        return out

    async def _get_connected_client(self, server_name: str) -> _StdioMcpClient | _HttpMcpClient:
        entry = self._entries.get(server_name)
        if entry is None:
            raise RuntimeError(f"Unknown MCP server: {server_name}")
        if entry.disabled:
            raise RuntimeError(f"MCP server '{server_name}' is disabled")
        if entry.client is None or not entry.client.connected:
            raise RuntimeError(f"MCP server '{server_name}' is not connected (status={entry.status})")
        return entry.client

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Invoke a tool on a connected MCP server."""
        try:
            client = await self._get_connected_client(server_name)
            res = await client.request(
                "tools/call",
                {"name": tool_name, "arguments": arguments or {}},
            )
            return res
        except Exception as exc:
            msg = str(exc)
            return {
                "isError": True,
                "error": msg,
                "content": [{"type": "text", "text": msg}],
            }

    def list_prompts(self) -> list[dict[str, Any]]:
        """Return prompts from all connected, enabled MCP servers."""
        out: list[dict[str, Any]] = []
        for name in sorted(self._entries.keys()):
            entry = self._entries[name]
            if not entry.disabled and entry.status == "connected":
                out.extend(dict(p) for p in entry.prompts)
        return out

    async def get_prompt(
        self,
        server_name: str,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fetch a prompt from a connected MCP server."""
        try:
            client = await self._get_connected_client(server_name)
            return await client.request(
                "prompts/get",
                {"name": name, "arguments": arguments or {}},
            )
        except Exception as exc:
            return {"error": str(exc), "messages": []}

    def list_resources(self) -> list[dict[str, Any]]:
        """Return resources from all connected, enabled MCP servers."""
        out: list[dict[str, Any]] = []
        for name in sorted(self._entries.keys()):
            entry = self._entries[name]
            if not entry.disabled and entry.status == "connected":
                out.extend(dict(r) for r in entry.resources)
        return out

    async def read_resource(self, server_name: str, uri: str) -> dict[str, Any]:
        """Read a resource URI from a connected MCP server."""
        try:
            client = await self._get_connected_client(server_name)
            return await client.request("resources/read", {"uri": uri})
        except Exception as exc:
            return {"error": str(exc), "contents": []}

    def subscribe(self) -> asyncio.Queue[list[dict[str, Any]]]:
        """Register a subscriber queue for live MCP server state updates."""
        q: asyncio.Queue[list[dict[str, Any]]] = asyncio.Queue(maxsize=SUBSCRIBER_QUEUE_MAXSIZE)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[list[dict[str, Any]]]) -> None:
        """Remove a previously registered subscriber queue."""
        self._subscribers.discard(q)

    def _notify(self, states: list[dict[str, Any]]) -> None:
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait([dict(s) for s in states])
            except asyncio.QueueFull:
                pass

    async def close_all(self) -> None:
        """Idempotently close all active MCP server connections and subprocesses."""
        entries = list(self._entries.values())
        for entry in entries:
            async with entry.lock:
                target_status = "disabled" if entry.disabled else "disconnected"
                await self._disconnect_entry(entry, new_status=target_status)
        if entries:
            self._notify(self.list_states())

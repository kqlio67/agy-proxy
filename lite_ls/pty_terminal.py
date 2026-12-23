"""Lightweight real PTY terminal manager using only the Python standard library."""

from __future__ import annotations

import asyncio
import codecs
from dataclasses import dataclass, field
import fcntl
import os
import pty
import select
import signal
import struct
import subprocess
import termios
import threading
import time
from typing import AsyncIterator
import uuid

_MAX_PRE_BUFFER_BYTES = 64 * 1024
_READ_CHUNK_BYTES = 4096


def _set_winsize(fd: int, cols: int, rows: int) -> None:
    """Apply terminal window dimensions (rows, cols) to a PTY fd."""
    winsize = struct.pack("HHHH", rows, cols, 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)


def _resolve_shell(shell: str | None) -> str:
    """Resolve the shell binary to launch."""
    candidates = [shell, os.environ.get("SHELL"), "/bin/bash", "/bin/sh"]
    for candidate in candidates:
        if not candidate:
            continue
        if os.path.isabs(candidate) and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return "/bin/sh"


def _resolve_cwd(cwd: str | None) -> str:
    """Resolve a valid working directory for the terminal."""
    if cwd and os.path.isdir(cwd):
        return os.path.abspath(cwd)
    return os.getcwd()


def _make_preexec_set_ctty(slave_fd: int):
    """Return a preexec_fn that attaches slave_fd as the controlling tty."""

    def _preexec() -> None:
        try:
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
        except OSError:
            pass

    return _preexec


@dataclass
class _TerminalSession:
    terminal_id: str
    pid: int
    master_fd: int
    proc: subprocess.Popen[bytes]
    cwd: str
    shell: str
    cols: int
    rows: int
    status: str = "running"
    exit_code: int | None = None
    created_at: float = field(default_factory=time.time)
    lock: threading.Lock = field(default_factory=threading.Lock)
    fd_closed: bool = False
    subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[str | None]]] = field(
        default_factory=list
    )
    pre_buffer: list[str] = field(default_factory=list)
    pre_buffer_bytes: int = 0
    had_subscriber: bool = False
    reader_thread: threading.Thread | None = None

    def refresh_status(self) -> str:
        """Poll process state and update status if it exited."""
        if self.status == "running":
            rc = self.proc.poll()
            if rc is not None:
                self.exit_code = rc
                self.status = "exited"
        return self.status

    def to_dict(self) -> dict:
        self.refresh_status()
        data = {
            "terminalId": self.terminal_id,
            "pid": self.pid,
            "cwd": self.cwd,
            "cols": self.cols,
            "rows": self.rows,
            "shell": self.shell,
            "status": self.status,
        }
        if self.exit_code is not None:
            data["exitCode"] = self.exit_code
        return data

    def close_fd(self) -> None:
        with self.lock:
            if self.fd_closed:
                return
            self.fd_closed = True
            fd = self.master_fd
        try:
            os.close(fd)
        except OSError:
            pass

    def broadcast(self, item: str | None) -> None:
        """Push an output chunk (or None EOF sentinel) to all subscribers."""
        with self.lock:
            if item is not None and not self.subscribers and not self.had_subscriber:
                encoded_len = len(item.encode("utf-8", errors="ignore"))
                self.pre_buffer.append(item)
                self.pre_buffer_bytes += encoded_len
                while self.pre_buffer_bytes > _MAX_PRE_BUFFER_BYTES and self.pre_buffer:
                    dropped = self.pre_buffer.pop(0)
                    self.pre_buffer_bytes -= len(dropped.encode("utf-8", errors="ignore"))
            targets = list(self.subscribers)

        for loop, queue in targets:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, item)
            except RuntimeError:
                # Event loop already closed; ignore.
                pass


class PtyTerminalManager:
    """Manages interactive PTY shell sessions backed by stdlib subprocess + pty."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, _TerminalSession] = {}

    def create_terminal(
        self,
        cwd: str | None = None,
        shell: str | None = None,
        cols: int = 80,
        rows: int = 24,
        env: dict | None = None,
    ) -> dict:
        """Spawn a new PTY terminal session and return its descriptor dict."""
        resolved_cols = max(1, int(cols or 80))
        resolved_rows = max(1, int(rows or 24))
        resolved_cwd = _resolve_cwd(cwd)
        resolved_shell = _resolve_shell(shell)

        child_env = dict(os.environ)
        child_env.setdefault("TERM", "xterm-256color")
        if env:
            for key, value in env.items():
                child_env[str(key)] = str(value)

        master_fd, slave_fd = pty.openpty()
        try:
            _set_winsize(slave_fd, resolved_cols, resolved_rows)
        except OSError:
            pass

        try:
            proc = subprocess.Popen(
                [resolved_shell],
                cwd=resolved_cwd,
                env=child_env,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                start_new_session=True,
                close_fds=True,
                preexec_fn=_make_preexec_set_ctty(slave_fd),
            )
        except Exception:
            os.close(slave_fd)
            os.close(master_fd)
            raise
        finally:
            try:
                os.close(slave_fd)
            except OSError:
                pass

        terminal_id = f"term-{uuid.uuid4().hex[:12]}"
        session = _TerminalSession(
            terminal_id=terminal_id,
            pid=proc.pid,
            master_fd=master_fd,
            proc=proc,
            cwd=resolved_cwd,
            shell=resolved_shell,
            cols=resolved_cols,
            rows=resolved_rows,
        )

        reader = threading.Thread(
            target=self._reader_loop,
            args=(session,),
            name=f"pty-reader-{terminal_id}",
            daemon=True,
        )
        session.reader_thread = reader

        with self._lock:
            self._sessions[terminal_id] = session

        reader.start()
        return session.to_dict()

    def _reader_loop(self, session: _TerminalSession) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            while True:
                try:
                    raw = os.read(session.master_fd, _READ_CHUNK_BYTES)
                except InterruptedError:
                    continue
                except OSError:
                    # EIO on Linux is the normal signal that the slave closed.
                    break
                if not raw:
                    break
                text = decoder.decode(raw, final=False)
                if text:
                    session.broadcast(text)
            tail = decoder.decode(b"", final=True)
            if tail:
                session.broadcast(tail)
        finally:
            session.close_fd()
            if session.status != "closed":
                rc = session.proc.poll()
                if rc is not None:
                    session.exit_code = rc
                session.status = "exited"
            session.broadcast(None)

    def list_terminals(self) -> list[dict]:
        """Return metadata dicts for all tracked terminals."""
        with self._lock:
            sessions = list(self._sessions.values())
        return [s.to_dict() for s in sessions]

    def send_input_bytes(self, terminal_id: str, payload: bytes, timeout: float = 0.5) -> bool:
        """Write raw bytes to the terminal PTY master fd without blocking forever."""
        with self._lock:
            session = self._sessions.get(terminal_id)
        if session is None or session.status == "closed":
            return False
        if not payload:
            return True

        view = memoryview(payload)
        written = 0
        with session.lock:
            if session.fd_closed:
                return False
            fd = session.master_fd
        try:
            while written < len(view):
                _, writable, _ = select.select([], [fd], [], timeout)
                if not writable:
                    return False
                try:
                    n = os.write(fd, view[written:])
                except InterruptedError:
                    continue
                if n <= 0:
                    return False
                written += n
            return True
        except (OSError, ValueError):
            return False

    def send_input(self, terminal_id: str, data: str) -> bool:
        """Write UTF-8 text input to the terminal PTY master fd."""
        return self.send_input_bytes(terminal_id, data.encode("utf-8", errors="replace"))

    def resize_terminal(self, terminal_id: str, cols: int, rows: int) -> bool:
        """Resize a running terminal PTY using TIOCSWINSZ."""
        with self._lock:
            session = self._sessions.get(terminal_id)
        if session is None or session.status == "closed":
            return False

        new_cols = max(1, int(cols))
        new_rows = max(1, int(rows))
        with session.lock:
            if session.fd_closed:
                return False
            fd = session.master_fd
        try:
            _set_winsize(fd, new_cols, new_rows)
        except OSError:
            return False

        session.cols = new_cols
        session.rows = new_rows
        return True

    async def stream_output(self, terminal_id: str) -> AsyncIterator[str]:
        """Yield live output chunks for a terminal until it exits or is closed."""
        with self._lock:
            session = self._sessions.get(terminal_id)
        if session is None:
            return

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[str | None] = asyncio.Queue()

        with session.lock:
            buffered = session.pre_buffer
            session.pre_buffer = []
            session.pre_buffer_bytes = 0
            session.had_subscriber = True
            already_done = session.fd_closed and session.status != "running"
            if not already_done:
                session.subscribers.append((loop, queue))

        try:
            for chunk in buffered:
                yield chunk
            if already_done:
                return
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            with session.lock:
                session.subscribers = [
                    (l, q) for (l, q) in session.subscribers if q is not queue
                ]

    def _signal_process(self, pid: int, sig: int) -> None:
        try:
            os.killpg(pid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def close_terminal(self, terminal_id: str, kill: bool = False) -> bool:
        """Close a terminal session, terminate its process group, and free its fd."""
        with self._lock:
            session = self._sessions.pop(terminal_id, None)
        if session is None:
            return False

        session.status = "closed"
        session.close_fd()

        proc = session.proc
        if proc.poll() is None:
            if kill:
                self._signal_process(session.pid, signal.SIGKILL)
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
            else:
                for sig, wait_sec in (
                    (signal.SIGHUP, 0.3),
                    (signal.SIGTERM, 0.5),
                    (signal.SIGKILL, 0.5),
                ):
                    if proc.poll() is not None:
                        break
                    self._signal_process(session.pid, sig)
                    try:
                        proc.wait(timeout=wait_sec)
                        break
                    except subprocess.TimeoutExpired:
                        continue

        session.exit_code = proc.poll()
        session.broadcast(None)

        if session.reader_thread is not None and session.reader_thread is not threading.current_thread():
            session.reader_thread.join(timeout=0.5)

        return True

    def close_all(self) -> None:
        """Terminate and clean up all tracked PTY terminal sessions."""
        with self._lock:
            ids = list(self._sessions.keys())
        for terminal_id in ids:
            self.close_terminal(terminal_id, kill=False)

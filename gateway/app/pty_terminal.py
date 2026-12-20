from __future__ import annotations

import base64
import collections
import os
import queue
import select
import shutil
import signal
import struct
import subprocess
import threading
from pathlib import Path
from typing import Iterator

_IS_POSIX = os.name != "nt"
if _IS_POSIX:
    import fcntl
    import pty
    import termios
else:
    fcntl = None  # type: ignore[assignment]
    pty = None  # type: ignore[assignment]
    termios = None  # type: ignore[assignment]


def _scrub_pty_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if ku.startswith("MYKOS_") and any(s in ku for s in ("TOKEN", "SECRET", "KEY", "HMAC")):
            continue
        if any(s in ku for s in ("API_KEY", "SECRET_KEY", "ACCESS_TOKEN", "CLIENT_SECRET", "PASSWORD")) and ku not in {"SSH_AUTH_SOCK", "GPG_AGENT_INFO"}:
            continue
        env[k] = v
    return env


class LocalPtySession:
    """Sesión PTY real de Linux (/bin/bash interactivo) para la terminal del Super Panel."""

    def __init__(self, cwd: str | None = None, cols: int = 96, rows: int = 28) -> None:
        self._lock = threading.Lock()
        self._cwd = cwd or str(Path.home())
        self._cols = max(20, min(300, int(cols)))
        self._rows = max(6, min(120, int(rows)))
        self._master_fd: int | None = None
        self._pid: int | None = None
        self._win_proc: subprocess.Popen[bytes] | None = None
        self._reader_thread: threading.Thread | None = None
        self._ring: collections.deque[bytes] = collections.deque(maxlen=256)
        self._ring_bytes = 0
        self._subscribers: set[queue.Queue[bytes | None]] = set()
        self._running = False

    def _is_alive_unlocked(self) -> bool:
        if not _IS_POSIX:
            if not self._running or self._win_proc is None:
                return False
            if self._win_proc.poll() is not None:
                self._running = False
                self._win_proc = None
                self._pid = None
                return False
            return True
        if not self._running or self._pid is None or self._master_fd is None:
            return False
        try:
            pid, _ = os.waitpid(self._pid, os.WNOHANG)
            if pid == self._pid:
                self._running = False
                self._pid = None
                return False
            return True
        except ChildProcessError:
            self._running = False
            self._pid = None
            return False

    def ensure_started(self, cols: int | None = None, rows: int | None = None) -> dict:
        with self._lock:
            if cols and rows:
                self._cols = max(20, min(300, int(cols)))
                self._rows = max(6, min(120, int(rows)))
            if self._is_alive_unlocked():
                self._apply_winsize_unlocked(self._cols, self._rows)
                hist = b"".join(self._ring)
                return {
                    "ok": True,
                    "pid": self._pid,
                    "cols": self._cols,
                    "rows": self._rows,
                    "buffer_b64": base64.b64encode(hist).decode("ascii"),
                }
            self._spawn_unlocked()
            return {
                "ok": True,
                "pid": self._pid,
                "cols": self._cols,
                "rows": self._rows,
                "buffer_b64": "",
            }

    def _spawn_unlocked(self) -> None:
        self._close_unlocked()
        self._ring.clear()
        self._ring_bytes = 0
        if not _IS_POSIX:
            shell = shutil.which("powershell.exe") or shutil.which("cmd.exe") or "cmd.exe"
            args = [shell, "-NoLogo", "-NoExit"] if "powershell" in shell.lower() else [shell]
            proc = subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=self._cwd if os.path.isdir(self._cwd) else str(Path.home()),
                env=_scrub_pty_env(),
                bufsize=0,
            )
            self._win_proc = proc
            self._pid = proc.pid
            self._running = True
            t = threading.Thread(target=self._win_reader_loop, args=(proc,), daemon=True, name="mykos-pty-win-reader")
            self._reader_thread = t
            t.start()
            return
        master_fd, slave_fd = pty.openpty()
        winsize = struct.pack("HHHH", self._rows, self._cols, 0, 0)
        try:
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, winsize)
        except OSError:
            pass

        pid = os.fork()
        if pid == 0:
            try:
                os.setsid()
                fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
                os.dup2(slave_fd, 0)
                os.dup2(slave_fd, 1)
                os.dup2(slave_fd, 2)
                if slave_fd > 2:
                    os.close(slave_fd)
                os.close(master_fd)
                try:
                    os.chdir(self._cwd if os.path.isdir(self._cwd) else str(Path.home()))
                except OSError:
                    pass
                env = _scrub_pty_env()
                env["TERM"] = "xterm-256color"
                env["COLORTERM"] = "truecolor"
                env.setdefault("LANG", "es_ES.UTF-8")
                env["PS1"] = r"\[\e[1;36m\]\u@mykos\[\e[0m\]:\[\e[1;34m\]\w\[\e[0m\]\$ "
                shell = env.get("SHELL") or "/bin/bash"
                if not os.path.isfile(shell):
                    shell = "/bin/bash"
                os.execvpe(shell, [shell, "-i"], env)
            finally:
                os._exit(1)

        os.close(slave_fd)
        os.set_blocking(master_fd, False)
        self._master_fd = master_fd
        self._pid = pid
        self._running = True
        t = threading.Thread(target=self._reader_loop, args=(master_fd, pid), daemon=True, name="mykos-pty-reader")
        self._reader_thread = t
        t.start()

    def _reader_loop(self, fd: int, pid: int) -> None:
        while True:
            try:
                rlist, _, _ = select.select([fd], [], [], 0.25)
            except (OSError, ValueError):
                break
            if not rlist:
                with self._lock:
                    if self._master_fd != fd or not self._running:
                        break
                continue
            try:
                chunk = os.read(fd, 8192)
            except BlockingIOError:
                continue
            except OSError:
                break
            if not chunk:
                break
            with self._lock:
                self._ring.append(chunk)
                self._ring_bytes += len(chunk)
                while self._ring_bytes > 65536 and len(self._ring) > 1:
                    removed = self._ring.popleft()
                    self._ring_bytes -= len(removed)
                subs = list(self._subscribers)
            for q in subs:
                try:
                    q.put_nowait(chunk)
                except queue.Full:
                    pass

        with self._lock:
            if self._pid == pid:
                self._running = False
                subs = list(self._subscribers)
            else:
                subs = []
        for q in subs:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass

    def _win_reader_loop(self, proc: subprocess.Popen[bytes]) -> None:
        stream = proc.stdout
        if stream is None:
            return
        while True:
            try:
                chunk = stream.read(1024)
            except OSError:
                break
            if not chunk:
                break
            with self._lock:
                self._ring.append(chunk)
                self._ring_bytes += len(chunk)
                while self._ring_bytes > 65536 and len(self._ring) > 1:
                    removed = self._ring.popleft()
                    self._ring_bytes -= len(removed)
                subs = list(self._subscribers)
            for q in subs:
                try:
                    q.put_nowait(chunk)
                except queue.Full:
                    pass
        with self._lock:
            if self._win_proc is proc:
                self._running = False
                subs = list(self._subscribers)
            else:
                subs = []
        for q in subs:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass

    def _apply_winsize_unlocked(self, cols: int, rows: int) -> None:
        if not _IS_POSIX or self._master_fd is None:
            return
        winsize = struct.pack("HHHH", rows, cols, 0, 0)
        try:
            fcntl.ioctl(self._master_fd, termios.TIOCSWINSZ, winsize)
        except OSError:
            pass
        if self._pid:
            try:
                os.killpg(os.getpgid(self._pid), signal.SIGWINCH)
            except OSError:
                try:
                    os.kill(self._pid, signal.SIGWINCH)
                except OSError:
                    pass

    def write(self, data: str) -> bool:
        if not data:
            return True
        raw = data.encode("utf-8", errors="ignore")
        with self._lock:
            if not self._is_alive_unlocked():
                self._spawn_unlocked()
            if not _IS_POSIX:
                proc = self._win_proc
                if proc is None or proc.stdin is None:
                    return False
                try:
                    proc.stdin.write(raw.replace(b"\r", b"\r\n"))
                    proc.stdin.flush()
                    return True
                except OSError:
                    return False
            fd = self._master_fd
        if fd is None:
            return False
        try:
            os.write(fd, raw)
            return True
        except OSError:
            return False

    def resize(self, cols: int, rows: int) -> dict:
        with self._lock:
            self._cols = max(20, min(300, int(cols)))
            self._rows = max(6, min(120, int(rows)))
            if self._is_alive_unlocked():
                self._apply_winsize_unlocked(self._cols, self._rows)
            return {"ok": True, "cols": self._cols, "rows": self._rows}

    def restart(self, cols: int | None = None, rows: int | None = None) -> dict:
        with self._lock:
            if cols and rows:
                self._cols = max(20, min(300, int(cols)))
                self._rows = max(6, min(120, int(rows)))
            self._spawn_unlocked()
            return {"ok": True, "pid": self._pid, "cols": self._cols, "rows": self._rows}

    def _close_unlocked(self) -> None:
        self._running = False
        if not _IS_POSIX:
            if self._win_proc is not None:
                try:
                    self._win_proc.terminate()
                    self._win_proc.wait(timeout=2)
                except Exception:
                    try:
                        self._win_proc.kill()
                    except Exception:
                        pass
                self._win_proc = None
            self._pid = None
            return
        if self._pid is not None:
            try:
                os.killpg(os.getpgid(self._pid), signal.SIGHUP)
            except OSError:
                try:
                    os.kill(self._pid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                os.waitpid(self._pid, os.WNOHANG)
            except ChildProcessError:
                pass
            self._pid = None
        if self._master_fd is not None:
            try:
                os.close(self._master_fd)
            except OSError:
                pass
            self._master_fd = None

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass

    def subscribe(self) -> Iterator[bytes | None]:
        q: queue.Queue[bytes | None] = queue.Queue(maxsize=256)
        with self._lock:
            if not self._is_alive_unlocked():
                self._spawn_unlocked()
            self._subscribers.add(q)
        try:
            while True:
                try:
                    item = q.get(timeout=15.0)
                    yield item
                    if item is None:
                        break
                except queue.Empty:
                    yield b""  # keepalive ping
        finally:
            with self._lock:
                self._subscribers.discard(q)


_GLOBAL_PTY: LocalPtySession | None = None
_GLOBAL_PTY_LOCK = threading.Lock()


def get_pty_session() -> LocalPtySession:
    global _GLOBAL_PTY
    with _GLOBAL_PTY_LOCK:
        if _GLOBAL_PTY is None:
            _GLOBAL_PTY = LocalPtySession(cwd=str(Path.home()))
        return _GLOBAL_PTY

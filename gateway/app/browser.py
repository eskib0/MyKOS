"""Navegador local aislado para MyKOS.

Usa Chrome/Edge en un perfil temporal y habla con el Chrome DevTools Protocol
por localhost. No reutiliza el perfil, cookies, sesiones ni credenciales de
MyKOS. Esta primera versión solo expone navegación y lectura de páginas.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


class BrowserError(Exception):
    """Error controlado del navegador local."""


MAX_BROWSER_TEXT_CHARS = 30_000
MAX_BROWSER_LINKS = 80
BROWSER_TIMEOUT_SECONDS = 20
BROWSER_USER_AGENT = "MyKOS/1.0 (isolated browser)"


_PROTECTED_LOCAL_PORTS = {3210, 3211, 8796, 8797, 8798}


def _is_loopback_host(host: str) -> bool:
    h = (host or "").rstrip(".").lower().strip("[]")
    return h in {"localhost", "127.0.0.1", "::1"}


def _validate_panel_url(value: Any, allowed_local_origin: str = "", cdp_port: int = 0) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BrowserError("Debes indicar una URL http o https.")
    url = value.strip()
    if len(url) > 2_000:
        raise BrowserError("La URL es demasiado larga.")
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        raise BrowserError("Solo se permiten URLs http o https.")
    if parsed.username or parsed.password:
        raise BrowserError("No se permiten URLs con credenciales incorporadas.")
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as error:
        raise BrowserError("Puerto no válido en la URL.") from error
    if _is_loopback_host(parsed.hostname):
        if port in _PROTECTED_LOCAL_PORTS or (cdp_port and port == cdp_port):
            raise BrowserError("Acceso bloqueado a puertos internos de control de MyKOS.")
        origin = f"{scheme}://{parsed.hostname.lower()}:{port}"
        if allowed_local_origin and origin == allowed_local_origin:
            return parsed.geturl()
        raise BrowserError("Redirección o subrecurso local bloqueado por seguridad.")
    return _validate_public_url(url)


def _validate_public_url(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BrowserError("Debes indicar una URL pública http o https.")
    url = value.strip()
    if len(url) > 2_000:
        raise BrowserError("La URL es demasiado larga.")
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise BrowserError("Solo se permiten URLs http o https con un host público.")
    if parsed.username or parsed.password:
        raise BrowserError("No se permiten URLs con usuario o contraseña incorporados.")
    try:
        port = parsed.port
    except ValueError as error:
        raise BrowserError("La URL contiene un puerto no válido.") from error
    host = parsed.hostname.rstrip(".").lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".localhost", ".local", ".internal")):
        raise BrowserError("Por seguridad, no se permiten hosts locales o internos.")
    try:
        addresses = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            resolved = socket.getaddrinfo(
                host,
                port or (443 if parsed.scheme.lower() == "https" else 80),
                type=socket.SOCK_STREAM,
            )
            addresses = {ipaddress.ip_address(item[4][0]) for item in resolved}
        except (OSError, ValueError) as error:
            raise BrowserError("No se pudo resolver el host de la URL.") from error
    if not addresses or any(not address.is_global for address in addresses):
        raise BrowserError("Por seguridad, la URL apunta a una red local, privada o no enrutable.")
    return parsed.geturl()


def _read_json(url: str) -> Any:
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": BROWSER_USER_AGENT},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return json.loads(response.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, urllib.error.HTTPError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BrowserError("No se pudo conectar con el navegador local.") from error


class _WebSocket:
    """Cliente WebSocket mínimo para el endpoint CDP local."""

    def __init__(self, ws_url: str) -> None:
        parsed = urlparse(ws_url)
        if parsed.scheme != "ws" or parsed.hostname not in {"127.0.0.1", "localhost"}:
            raise BrowserError("El navegador devolvió un endpoint CDP no local.")
        self.socket = socket.create_connection((parsed.hostname, parsed.port or 80), timeout=BROWSER_TIMEOUT_SECONDS)
        self.socket.settimeout(BROWSER_TIMEOUT_SECONDS)
        self.send_lock = threading.Lock()
        self.closed = False
        self.pending: dict[int, dict[str, Any]] = {}
        self.pending_cond = threading.Condition()
        self.next_id = 1
        self.console_errors: list[str] = []
        self.network_failures: list[str] = []
        self.dialogs: list[str] = []
        self._req_urls: dict[str, str] = {}
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {parsed.hostname}:{parsed.port or 80}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self.socket.sendall(request)
        response = self._read_until(b"\r\n\r\n")
        if not response.startswith(b"HTTP/1.1 101"):
            self.close()
            raise BrowserError("El navegador rechazó la conexión CDP.")
        self.socket.settimeout(1.0)
        self.reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self.reader_thread.start()

    def _read_until(self, marker: bytes) -> bytes:
        data = bytearray()
        while marker not in data:
            chunk = self.socket.recv(4096)
            if not chunk:
                raise BrowserError("La conexión con el navegador se cerró prematuramente.")
            data.extend(chunk)
            if len(data) > 64_000:
                raise BrowserError("La respuesta del navegador es demasiado grande.")
        return bytes(data)

    def _recv_exact(self, length: int) -> bytes:
        data = bytearray()
        while len(data) < length:
            chunk = self.socket.recv(length - len(data))
            if not chunk:
                raise BrowserError("La conexión con el navegador se cerró.")
            data.extend(chunk)
        return bytes(data)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        first = 0x80 | (opcode & 0x0F)
        length = len(payload)
        if length < 126:
            header = bytes([first, 0x80 | length])
        elif length < 65_536:
            header = bytes([first, 0x80 | 126]) + struct.pack("!H", length)
        else:
            header = bytes([first, 0x80 | 127]) + struct.pack("!Q", length)
        mask = os.urandom(4)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        lock = getattr(self, "send_lock", None)
        if lock is not None:
            with lock:
                self.socket.sendall(header + mask + masked)
        else:
            self.socket.sendall(header + mask + masked)

    def _recv_frame(self) -> tuple[int, bytes]:
        first, second = self._recv_exact(2)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(8))[0]
        if length > 8 * 1024 * 1024:
            raise BrowserError("El mensaje del navegador supera el límite permitido.")
        mask = self._recv_exact(4) if masked else b""
        payload = self._recv_exact(length)
        if masked:
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        return opcode, payload

    def _reader_loop(self) -> None:
        while not self.closed:
            try:
                opcode, payload = self._recv_frame()
            except TimeoutError:
                continue
            except (OSError, BrowserError):
                with self.pending_cond:
                    self.closed = True
                    self.pending_cond.notify_all()
                break
            if opcode == 0x9:
                try:
                    self._send_frame(0xA, payload)
                except OSError:
                    pass
                continue
            if opcode == 0x8:
                with self.pending_cond:
                    self.closed = True
                    self.pending_cond.notify_all()
                break
            if opcode != 0x1:
                continue
            try:
                message = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if message.get("method") in {"Network.requestIntercepted", "Fetch.requestPaused"}:
                try:
                    self._handle_intercepted_request(message)
                except Exception:
                    pass
                continue
            method_name = str(message.get("method") or "")
            if method_name:
                try:
                    self._handle_cdp_event(method_name, message.get("params") if isinstance(message.get("params"), dict) else {})
                except Exception:
                    pass
                continue
            msg_id = message.get("id")
            if isinstance(msg_id, int):
                with self.pending_cond:
                    self.pending[msg_id] = message
                    self.pending_cond.notify_all()

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.pending_cond:
            if getattr(self, "closed", False):
                raise BrowserError("El navegador cerró la página.")
            call_id = self.next_id
            self.next_id += 1
        self._send_frame(1, json.dumps({"id": call_id, "method": method, "params": params or {}}).encode("utf-8"))
        deadline = time.monotonic() + BROWSER_TIMEOUT_SECONDS
        with self.pending_cond:
            while call_id not in self.pending:
                if getattr(self, "closed", False):
                    raise BrowserError("El navegador cerró la página.")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BrowserError("El navegador aislado tardó demasiado en responder.")
                self.pending_cond.wait(timeout=remaining)
            message = self.pending.pop(call_id)
        if "error" in message:
            detail = message.get("error", {}).get("message", "error CDP")
            raise BrowserError(str(detail))
        return message.get("result", {}) if isinstance(message.get("result", {}), dict) else {}

    def _handle_intercepted_request(self, message: dict[str, Any]) -> None:
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        fetch_paused = message.get("method") == "Fetch.requestPaused"
        interception_id = str(params.get("requestId" if fetch_paused else "interceptionId", "")).strip()
        request = params.get("request") if isinstance(params.get("request"), dict) else {}
        request_url = str(request.get("url", "")).strip()
        if not interception_id:
            return
        allowed = False
        try:
            parsed = urlparse(request_url)
            if parsed.scheme.lower() in {"data", "blob"}:
                allowed = True
            elif getattr(self, "panel_mode", False):
                _validate_panel_url(
                    request_url,
                    allowed_local_origin=getattr(self, "allowed_local_origin", ""),
                    cdp_port=getattr(self, "cdp_port", 0),
                )
                allowed = True
            else:
                _validate_public_url(request_url)
                allowed = True
        except BrowserError:
            allowed = False
        command_method = "Fetch.continueRequest" if fetch_paused else "Network.continueInterceptedRequest"
        command: dict[str, Any] = {
            "id": self.next_id,
            "method": command_method,
            "params": {"requestId" if fetch_paused else "interceptionId": interception_id},
        }
        session_id = str(message.get("sessionId", "")).strip()
        if session_id:
            command["sessionId"] = session_id
        self.next_id += 1
        if not allowed:
            if fetch_paused:
                command["method"] = "Fetch.failRequest"
                command["params"] = {"requestId": interception_id, "errorReason": "BlockedByClient"}
            else:
                command["params"]["errorReason"] = "BlockedByClient"
        self._send_frame(1, json.dumps(command).encode("utf-8"))

    def _record_capped(self, bucket: list[str], item: str, limit: int = 40) -> None:
        clean = (item or "").strip()
        if not clean:
            return
        if clean not in bucket:
            bucket.append(clean[:400])
            if len(bucket) > limit:
                del bucket[: len(bucket) - limit]

    def clear_telemetry(self) -> None:
        self.console_errors.clear()
        self.network_failures.clear()
        self.dialogs.clear()
        self._req_urls.clear()

    def _handle_cdp_event(self, method: str, params: dict[str, Any]) -> None:
        if method == "Page.javascriptDialogOpening":
            dlg_type = str(params.get("type") or "dialog")
            dlg_msg = str(params.get("message") or "").strip()
            self._record_capped(self.dialogs, f"[{dlg_type}] {dlg_msg}")
            with self.pending_cond:
                cid = self.next_id
                self.next_id += 1
            cmd = {"id": cid, "method": "Page.handleJavaScriptDialog", "params": {"accept": True}}
            self._send_frame(1, json.dumps(cmd).encode("utf-8"))
            return
        if method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") if isinstance(params.get("exceptionDetails"), dict) else {}
            exc = details.get("exception") if isinstance(details.get("exception"), dict) else {}
            desc = str(exc.get("description") or details.get("text") or "JS Exception").strip()
            url = str(details.get("url") or "").strip()
            line = details.get("lineNumber")
            loc = f" ({url}:{line + 1})" if url and isinstance(line, int) else (f" ({url})" if url else "")
            self._record_capped(self.console_errors, f"{desc}{loc}")
            return
        if method == "Runtime.consoleAPICalled":
            ctype = str(params.get("type") or "").lower()
            if ctype in {"error", "assert"}:
                args = params.get("args") if isinstance(params.get("args"), list) else []
                parts = [str(a.get("value") if "value" in a else (a.get("description") or "")) for a in args if isinstance(a, dict)]
                txt = " ".join(p for p in parts if p).strip()
                if txt:
                    self._record_capped(self.console_errors, f"console.{ctype}: {txt}")
            return
        if method == "Log.entryAdded":
            entry = params.get("entry") if isinstance(params.get("entry"), dict) else {}
            if str(entry.get("level") or "").lower() == "error":
                txt = str(entry.get("text") or "").strip()
                url = str(entry.get("url") or "").strip()
                if txt and "BlockedByClient" not in txt:
                    self._record_capped(self.console_errors, f"{txt}" + (f" [{url}]" if url else ""))
            return
        if method == "Network.requestWillBeSent":
            req_id = str(params.get("requestId") or "")
            req = params.get("request") if isinstance(params.get("request"), dict) else {}
            url = str(req.get("url") or "")
            if req_id and url:
                if len(self._req_urls) > 200:
                    self._req_urls.clear()
                self._req_urls[req_id] = url
            return
        if method == "Network.responseReceived":
            resp = params.get("response") if isinstance(params.get("response"), dict) else {}
            status = int(resp.get("status") or 0)
            url = str(resp.get("url") or "")
            if status >= 400 and url and not url.endswith("/favicon.ico"):
                self._record_capped(self.network_failures, f"HTTP {status} {url}")
            return
        if method == "Network.loadingFailed":
            err_txt = str(params.get("errorText") or "").strip()
            req_id = str(params.get("requestId") or "")
            url = self._req_urls.get(req_id, "")
            if err_txt and err_txt not in {"net::ERR_ABORTED", "net::ERR_BLOCKED_BY_CLIENT"} and not url.endswith("/favicon.ico"):
                self._record_capped(self.network_failures, f"{err_txt}" + (f" {url}" if url else ""))

    def close(self) -> None:
        self.closed = True
        cond = getattr(self, "pending_cond", None)
        if cond is not None:
            with cond:
                cond.notify_all()
        try:
            self.socket.close()
        except OSError:
            pass


class _BrowserController:
    def __init__(self, *, allow_panel_loopback: bool = False) -> None:
        self.allow_panel_loopback = bool(allow_panel_loopback)
        self.lock = threading.RLock()
        self.process: subprocess.Popen[Any] | None = None
        self.port = 0
        self.profile: Path | None = None
        self.target_url = ""
        self.ws: _WebSocket | None = None
        self.frame_seq = 0
        self.last_frame: dict[str, Any] = {}
        self.agent_driven = False

    def _find_executable(self) -> str:
        candidates = [
            os.environ.get("MYKOS_BROWSER_EXECUTABLE", ""),
            "/var/lib/flatpak/exports/bin/org.chromium.Chromium",
            shutil.which("google-chrome") or "",
            shutil.which("google-chrome-stable") or "",
            shutil.which("chromium") or "",
            shutil.which("chromium-browser") or "",
            shutil.which("brave-browser") or "",
            shutil.which("microsoft-edge") or "",
            shutil.which("msedge") or "",
            shutil.which("chrome") or "",
        ]
        if os.name == "nt":
            pf = os.environ.get("ProgramFiles", r"C:\Program Files")
            pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
            local_app = os.environ.get("LOCALAPPDATA", "")
            candidates.extend([
                os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
                os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
                os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(local_app, "Google", "Chrome", "Application", "chrome.exe") if local_app else "",
                os.path.join(pf, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
                os.path.join(local_app, "BraveSoftware", "Brave-Browser", "Application", "brave.exe") if local_app else "",
            ])
        for candidate in candidates:
            if candidate and Path(candidate).is_file():
                return candidate
        raise BrowserError("No se encontró Chrome, Chromium, Brave ni Edge para el navegador aislado.")

    def _free_port(self) -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def _targets(self) -> list[dict[str, Any]]:
        result = _read_json(f"http://127.0.0.1:{self.port}/json/list")
        return [item for item in result if isinstance(item, dict)] if isinstance(result, list) else []

    def _ensure(self) -> None:
        if self.process is not None and self.process.poll() is None:
            return
        self.close()
        executable = self._find_executable()
        self.port = self._free_port()
        self.profile = Path(tempfile.mkdtemp(prefix="mykos-browser-"))
        rule_items = [
            "MAP 10.* ~NOTFOUND",
            "MAP 192.168.* ~NOTFOUND",
            "MAP 172.16.* ~NOTFOUND",
            "MAP 172.17.* ~NOTFOUND",
            "MAP 172.18.* ~NOTFOUND",
            "MAP 172.19.* ~NOTFOUND",
            "MAP 172.20.* ~NOTFOUND",
            "MAP 172.21.* ~NOTFOUND",
            "MAP 172.22.* ~NOTFOUND",
            "MAP 172.23.* ~NOTFOUND",
            "MAP 172.24.* ~NOTFOUND",
            "MAP 172.25.* ~NOTFOUND",
            "MAP 172.26.* ~NOTFOUND",
            "MAP 172.27.* ~NOTFOUND",
            "MAP 172.28.* ~NOTFOUND",
            "MAP 172.29.* ~NOTFOUND",
            "MAP 172.30.* ~NOTFOUND",
            "MAP 172.31.* ~NOTFOUND",
            "MAP 169.254.* ~NOTFOUND",
            "MAP 0.0.0.0 ~NOTFOUND",
            "MAP [fe80:*] ~NOTFOUND",
            "MAP [fc*] ~NOTFOUND",
            "MAP [fd*] ~NOTFOUND",
            "MAP [::ffff:*] ~NOTFOUND",
            "MAP *.local ~NOTFOUND",
            "MAP *.internal ~NOTFOUND",
        ]
        if not self.allow_panel_loopback:
            rule_items = [
                "MAP localhost ~NOTFOUND",
                "MAP *.localhost ~NOTFOUND",
                "MAP 127.* ~NOTFOUND",
                "MAP [::1] ~NOTFOUND",
            ] + rule_items
        host_rules = ", ".join(rule_items)
        command = [
            executable,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-features=ServiceWorker,SharedWorker",
            "--disable-service-workers",
            "--disable-shared-workers",
            f"--host-resolver-rules={host_rules}",
            f"--host-rules={host_rules}",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile}",
            "about:blank",
        ]
        try:
            self.process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as error:
            self.close()
            raise BrowserError(f"No se pudo iniciar el navegador aislado: {error}") from error
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise BrowserError("El navegador aislado se cerró al iniciarse.")
            try:
                if self._targets():
                    return
            except BrowserError:
                time.sleep(0.2)
        self.close()
        raise BrowserError("El navegador aislado no estuvo disponible a tiempo.")

    def _page_socket(self) -> _WebSocket:
        targets = [item for item in self._targets() if item.get("type") == "page" and item.get("webSocketDebuggerUrl")]
        if not targets:
            raise BrowserError("No hay ninguna página disponible en el navegador aislado.")
        return _WebSocket(str(targets[0]["webSocketDebuggerUrl"]))

    @staticmethod
    def _extract(ws: _WebSocket, max_chars: int) -> dict[str, Any]:
        expression = """
(() => {
  const body = document.body;
  const links = Array.from(document.querySelectorAll('a[href]')).slice(0, 80).map(a => ({
    text: (a.innerText || a.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 240),
    url: a.href
  })).filter(item => item.url);
  return JSON.stringify({
    title: document.title || '',
    url: location.href,
    ready_state: document.readyState,
    text: (body ? (body.innerText || body.textContent || '') : '').replace(/\\s+/g, ' ').trim(),
    links
  });
})()
"""
        result = ws.call("Runtime.evaluate", {"expression": expression, "returnByValue": True})
        remote = result.get("result", {})
        value = remote.get("value") if isinstance(remote, dict) else None
        if not isinstance(value, str):
            raise BrowserError("La página no devolvió texto legible.")
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as error:
            raise BrowserError("No se pudo interpretar el contenido de la página.") from error
        if not isinstance(parsed, dict):
            raise BrowserError("El contenido de la página no tiene un formato válido.")
        text = str(parsed.get("text", ""))
        parsed["text"] = text[:max_chars] + ("…" if len(text) > max_chars else "")
        parsed["truncated"] = len(text) > max_chars
        links = parsed.get("links")
        parsed["links"] = links[:MAX_BROWSER_LINKS] if isinstance(links, list) else []
        return parsed

    def open(self, url: str, max_chars: int) -> dict[str, Any]:
        with self.lock:
            self._ensure()
            if self.ws is not None:
                self.ws.close()
                self.ws = None
            ws = self._page_socket()
            self.ws = ws
            try:
                ws.call("Page.enable")
                ws.call("Runtime.enable")
                try:
                    ws.call("Network.enable")
                except Exception:
                    pass
                try:
                    ws.call("Log.enable")
                except Exception:
                    pass
                ws.call("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True})
                ws.call("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})
                ws.call("Page.addScriptToEvaluateOnNewDocument", {
                    "source": """
(() => {
  const OriginalWS = window.WebSocket;
  if (!OriginalWS) return;
  function isPrivate(h) {
    if (!h) return true;
    const clean = h.toLowerCase().replace(/:\\d+$/, '');
    if (clean === 'localhost' || clean.endsWith('.localhost') || clean.endsWith('.local') || clean.endsWith('.internal')) return true;
    if (/^(127\\.|10\\.|192\\.168\\.|172\\.(1[6-9]|2\\d|3[01])\\.|169\\.254\\.|0\\.)/.test(clean)) return true;
    if (clean === '::1' || clean.startsWith('fe80:') || clean.startsWith('fc') || clean.startsWith('fd')) return true;
    return false;
  }
  window.WebSocket = function(url, protocols) {
    try {
      const parsed = new URL(url);
      if (isPrivate(parsed.hostname)) {
        throw new DOMException("BlockedByClient: Access to internal network is restricted", "SecurityError");
      }
    } catch(e) {
      if (e.name === "SecurityError") throw e;
      throw new DOMException("Invalid or restricted URL", "SecurityError");
    }
    return new OriginalWS(url, protocols);
  };
  window.WebSocket.prototype = OriginalWS.prototype;
})();
"""
                })
                ws.call("Page.navigate", {"url": url})
                deadline = time.monotonic() + 12
                while time.monotonic() < deadline:
                    state = ws.call("Runtime.evaluate", {"expression": "document.readyState", "returnByValue": True})
                    value = (state.get("result") or {}).get("result", {}).get("value")
                    if value == "complete":
                        break
                    time.sleep(0.25)
                result = self._extract(ws, max_chars)
                final_url = _validate_public_url(str(result.get("url", "")))
                self.target_url = final_url
                result["url"] = final_url
                return result
            except Exception:
                self.close()
                raise

    def snapshot(self, max_chars: int) -> dict[str, Any]:
        with self.lock:
            if not self.target_url or self.ws is None:
                raise BrowserError("Todavía no hay una página abierta en el navegador aislado.")
            self._ensure()
            try:
                result = self._extract(self.ws, max_chars)
                final_url = _validate_public_url(str(result.get("url", "")))
                self.target_url = final_url
                result["url"] = final_url
                return result
            except Exception:
                self.close()
                raise

    def _panel_meta(self, ws: _WebSocket) -> tuple[str, str]:
        try:
            res = ws.call(
                "Runtime.evaluate",
                {"expression": "JSON.stringify({url: location.href, title: document.title || ''})", "returnByValue": True},
            )
            inner = res.get("result") if isinstance(res, dict) else None
            raw = (inner.get("value") if isinstance(inner, dict) else None) or "{}"
            parsed = json.loads(raw)
            return str(parsed.get("url") or self.target_url), str(parsed.get("title") or "")
        except Exception:
            return self.target_url, ""

    def _panel_capture_unlocked(self, ws: _WebSocket, width: int = 1024, height: int = 768, quality: int = 72) -> dict[str, Any]:
        w = max(360, min(1600, int(width or 1024)))
        h = max(320, min(1200, int(height or 768)))
        if getattr(self, "_panel_size", None) != (w, h):
            try:
                ws.call("Emulation.setDeviceMetricsOverride", {
                    "width": w,
                    "height": h,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                })
                self._panel_size = (w, h)
            except Exception:
                pass
        shot = ws.call("Page.captureScreenshot", {"format": "jpeg", "quality": quality})
        img_b64 = str((shot.get("data") if isinstance(shot, dict) else "") or "")
        url, title = self._panel_meta(ws)
        self.target_url = url
        self.frame_seq += 1
        frame = {
            "ok": True,
            "url": url,
            "title": title,
            "width": w,
            "height": h,
            "image_b64": img_b64,
            "seq": self.frame_seq,
            "agent_driven": self.agent_driven,
        }
        self.last_frame = frame
        return frame

    def panel_open(self, url: str, width: int = 1024, height: int = 768) -> dict[str, Any]:
        clean = str(url or "").strip()
        if not clean:
            raise BrowserError("Indica una URL.")
        parsed = urlparse(clean)
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"} or not parsed.hostname:
            raise BrowserError("La URL debe empezar por http:// o https://.")
        try:
            port = parsed.port or (443 if scheme == "https" else 80)
        except ValueError as error:
            raise BrowserError("Puerto no válido en la URL.") from error
        explicit_local_origin = (
            f"{scheme}://{parsed.hostname.lower()}:{port}"
            if _is_loopback_host(parsed.hostname)
            else ""
        )
        with self.lock:
            self._ensure()
            validated = _validate_panel_url(clean, allowed_local_origin=explicit_local_origin, cdp_port=self.port)
            if self.ws is None:
                ws = self._page_socket()
                ws.panel_mode = True
                ws.cdp_port = self.port
                self.ws = ws
                ws.call("Page.enable")
                ws.call("Runtime.enable")
                try:
                    ws.call("Network.enable")
                except Exception:
                    pass
                try:
                    ws.call("Log.enable")
                except Exception:
                    pass
                ws.call("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True})
                ws.call("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})
                ws.call("Page.addScriptToEvaluateOnNewDocument", {
                    "source": """
(() => {
  const OriginalWS = window.WebSocket;
  if (!OriginalWS) return;
  function isRestricted(u) {
    try {
      const p = new URL(u);
      const h = p.hostname.toLowerCase();
      if (p.origin === window.location.origin) return false;
      if (h === 'localhost' || h.endsWith('.localhost') || h.endsWith('.local') || h.endsWith('.internal')) return true;
      if (/^(127\\.|10\\.|192\\.168\\.|172\\.(1[6-9]|2\\d|3[01])\\.|169\\.254\\.|0\\.)/.test(h)) return true;
      if (h === '::1' || h === '[::1]' || h.startsWith('fe80:') || h.startsWith('fc') || h.startsWith('fd')) return true;
      return false;
    } catch { return true; }
  }
  window.WebSocket = function(url, protocols) {
    if (isRestricted(url)) {
      throw new DOMException("BlockedByClient: Access to internal network is restricted", "SecurityError");
    }
    return new OriginalWS(url, protocols);
  };
  window.WebSocket.prototype = OriginalWS.prototype;
})();
"""
                })
            ws = self.ws
            ws.panel_mode = True
            ws.cdp_port = self.port
            ws.allowed_local_origin = explicit_local_origin
            ws.clear_telemetry()
            self._panel_size = None
            w = max(360, min(1600, int(width or 1024)))
            h = max(320, min(1200, int(height or 768)))
            try:
                ws.call("Emulation.setDeviceMetricsOverride", {
                    "width": w, "height": h, "deviceScaleFactor": 1, "mobile": False,
                })
                self._panel_size = (w, h)
            except Exception:
                pass
            ws.call("Page.navigate", {"url": validated})
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                try:
                    st = ws.call("Runtime.evaluate", {"expression": "document.readyState", "returnByValue": True})
                    inner = st.get("result") if isinstance(st, dict) else None
                    val = inner.get("value") if isinstance(inner, dict) else None
                    if val in {"interactive", "complete"}:
                        time.sleep(0.35)
                        break
                except Exception:
                    break
                time.sleep(0.2)
            return self._panel_capture_unlocked(ws, w, h)

    def panel_frame(self, width: int = 1024, height: int = 768) -> dict[str, Any]:
        with self.lock:
            if self.ws is None:
                raise BrowserError("No hay ninguna página abierta.")
            return self._panel_capture_unlocked(self.ws, width, height)

    def panel_click(self, x: float, y: float, width: int = 1024, height: int = 768) -> dict[str, Any]:
        with self.lock:
            if self.ws is None:
                raise BrowserError("No hay ninguna página abierta.")
            ws = self.ws
            px, py = float(x), float(y)
            ws.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": px, "y": py})
            ws.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": px, "y": py, "button": "left", "clickCount": 1})
            ws.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": px, "y": py, "button": "left", "clickCount": 1})
            time.sleep(0.28)
            return self._panel_capture_unlocked(ws, width, height)

    def panel_scroll(self, x: float, y: float, delta_y: float, width: int = 1024, height: int = 768) -> dict[str, Any]:
        with self.lock:
            if self.ws is None:
                raise BrowserError("No hay ninguna página abierta.")
            ws = self.ws
            ws.call("Input.dispatchMouseEvent", {
                "type": "mouseWheel",
                "x": float(x),
                "y": float(y),
                "deltaX": 0,
                "deltaY": float(delta_y),
            })
            time.sleep(0.14)
            return self._panel_capture_unlocked(ws, width, height)

    def panel_type(self, text: str, width: int = 1024, height: int = 768) -> dict[str, Any]:
        with self.lock:
            if self.ws is None:
                raise BrowserError("No hay ninguna página abierta.")
            ws = self.ws
            if text:
                ws.call("Input.insertText", {"text": str(text)})
            time.sleep(0.12)
            return self._panel_capture_unlocked(ws, width, height)

    def panel_key(self, key: str, width: int = 1024, height: int = 768) -> dict[str, Any]:
        _KEY_MAP = {
            "Enter": ("Enter", "Enter", 13, "\r"),
            "Backspace": ("Backspace", "Backspace", 8, ""),
            "Tab": ("Tab", "Tab", 9, ""),
            "Escape": ("Escape", "Escape", 27, ""),
            "ArrowDown": ("ArrowDown", "ArrowDown", 40, ""),
            "ArrowUp": ("ArrowUp", "ArrowUp", 38, ""),
            "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37, ""),
            "ArrowRight": ("ArrowRight", "ArrowRight", 39, ""),
            "PageDown": ("PageDown", "PageDown", 34, ""),
            "PageUp": ("PageUp", "PageUp", 33, ""),
        }
        with self.lock:
            if self.ws is None:
                raise BrowserError("No hay ninguna página abierta.")
            ws = self.ws
            k, code, vk, txt = _KEY_MAP.get(str(key), (str(key), str(key), 0, ""))
            params = {"type": "rawKeyDown", "key": k, "code": code}
            if vk:
                params["windowsVirtualKeyCode"] = vk
                params["nativeVirtualKeyCode"] = vk
            if txt:
                params["text"] = txt
            ws.call("Input.dispatchKeyEvent", params)
            ws.call("Input.dispatchKeyEvent", {**params, "type": "keyUp"})
            time.sleep(0.25)
            return self._panel_capture_unlocked(ws, width, height)

    def panel_back(self, width: int = 1024, height: int = 768) -> dict[str, Any]:
        with self.lock:
            if self.ws is None:
                raise BrowserError("No hay ninguna página abierta.")
            ws = self.ws
            hist = ws.call("Page.getNavigationHistory") or {}
            idx = int(hist.get("currentIndex") or 0)
            entries = hist.get("entries") or []
            if idx > 0 and idx - 1 < len(entries):
                ws.call("Page.navigateToHistoryEntry", {"entryId": entries[idx - 1]["id"]})
                time.sleep(0.45)
            return self._panel_capture_unlocked(ws, width, height)

    def panel_reload(self, width: int = 1024, height: int = 768) -> dict[str, Any]:
        with self.lock:
            if self.ws is None:
                raise BrowserError("No hay ninguna página abierta.")
            ws = self.ws
            ws.clear_telemetry()
            ws.call("Page.reload")
            time.sleep(0.55)
            return self._panel_capture_unlocked(ws, width, height)

    def panel_peek(self, since_seq: int = 0) -> dict[str, Any]:
        with self.lock:
            if self.ws is None or not self.last_frame:
                return {"ok": True, "open": False, "seq": self.frame_seq, "agent_driven": False}
            if int(since_seq or 0) >= self.frame_seq:
                return {
                    "ok": True,
                    "open": True,
                    "seq": self.frame_seq,
                    "url": self.target_url,
                    "agent_driven": self.agent_driven,
                    "unchanged": True,
                }
            return {**self.last_frame, "open": True, "unchanged": False}

    def panel_inspect(self, max_chars: int = 8000) -> dict[str, Any]:
        limit = max(500, min(int(max_chars or 8000), MAX_BROWSER_TEXT_CHARS))
        expr = """
(() => {
  function cssSel(el) {
    if (el.id && /^[A-Za-z][A-Za-z0-9_:\\-.]*$/.test(el.id)) return '#' + CSS.escape(el.id);
    const tag = el.tagName.toLowerCase();
    const name = el.getAttribute('name');
    if (name && document.querySelectorAll(tag + '[name="' + CSS.escape(name) + '"]').length === 1) {
      return tag + '[name="' + CSS.escape(name) + '"]';
    }
    const parts = [];
    let cur = el;
    while (cur && cur.nodeType === 1 && parts.length < 5) {
      let part = cur.tagName.toLowerCase();
      if (cur.id && /^[A-Za-z][A-Za-z0-9_:\\-.]*$/.test(cur.id)) {
        parts.unshift('#' + CSS.escape(cur.id));
        break;
      }
      const parent = cur.parentElement;
      if (parent) {
        const sibs = Array.from(parent.children).filter(c => c.tagName === cur.tagName);
        if (sibs.length > 1) part += ':nth-of-type(' + (sibs.indexOf(cur) + 1) + ')';
      }
      parts.unshift(part);
      cur = parent;
    }
    return parts.join(' > ');
  }
  const nodes = Array.from(document.querySelectorAll('button, a[href], input, select, textarea, [role="button"]'));
  const items = [];
  for (const el of nodes) {
    if (items.length >= 60) break;
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') continue;
    const r = el.getBoundingClientRect();
    if (r.width < 2 && r.height < 2) continue;
    const tag = el.tagName.toLowerCase();
    let label = el.getAttribute('aria-label') || el.getAttribute('title') || '';
    if (!label && el.id) {
      const lb = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (lb) label = (lb.innerText || lb.textContent || '').trim();
    }
    if (!label) {
      const parentLb = el.closest('label');
      if (parentLb) label = (parentLb.innerText || parentLb.textContent || '').trim();
    }
    const text = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 120);
    items.push({
      tag,
      type: el.getAttribute('type') || '',
      selector: cssSel(el),
      text,
      label: label.replace(/\\s+/g, ' ').trim().slice(0, 100),
      placeholder: (el.getAttribute('placeholder') || '').slice(0, 80),
      value: ('value' in el && el.value !== undefined) ? String(el.value).slice(0, 120) : '',
      disabled: Boolean(el.disabled),
      x: Math.round(r.left + r.width / 2),
      y: Math.round(r.top + r.height / 2)
    });
  }
  const bodyText = (document.body ? (document.body.innerText || document.body.textContent || '') : '')
    .replace(/[ \\t]+/g, ' ')
    .replace(/\\n{3,}/g, '\\n\\n')
    .trim();
  return JSON.stringify({
    url: location.href,
    title: document.title || '',
    ready_state: document.readyState,
    text: bodyText,
    interactive_elements: items
  });
})()
"""
        with self.lock:
            if self.ws is None:
                raise BrowserError("No hay ninguna página abierta en el navegador del panel. Usa primero operation='open'.")
            ws = self.ws
            res = ws.call("Runtime.evaluate", {"expression": expr, "returnByValue": True})
            val = (res.get("result") or {}).get("value") if isinstance(res, dict) else None
            if not isinstance(val, str):
                raise BrowserError("No se pudo inspeccionar el DOM de la página.")
            data = json.loads(val)
            txt = str(data.get("text") or "")
            return {
                "ok": True,
                "operation": "inspect",
                "url": str(data.get("url") or self.target_url),
                "title": str(data.get("title") or ""),
                "ready_state": str(data.get("ready_state") or ""),
                "text": txt[:limit] + ("…" if len(txt) > limit else ""),
                "truncated": len(txt) > limit,
                "interactive_elements": data.get("interactive_elements") or [],
                "console_errors": list(ws.console_errors),
                "network_failures": list(ws.network_failures),
                "dialogs": list(ws.dialogs),
            }

    def panel_click_selector(self, selector: str, width: int = 1024, height: int = 768) -> dict[str, Any]:
        sel_json = json.dumps(str(selector or "").strip())
        expr = f"""
(() => {{
  const el = document.querySelector({sel_json});
  if (!el) return JSON.stringify({{ok: false, error: 'No se encontró ningún elemento para selector: ' + {sel_json}}});
  el.scrollIntoView({{block: 'center', inline: 'center'}});
  const r = el.getBoundingClientRect();
  if (r.width < 2 || r.height < 2) {{
    el.click();
    return JSON.stringify({{ok: true, direct: true, x: 0, y: 0, text: (el.innerText || el.value || '').trim().slice(0, 80)}});
  }}
  return JSON.stringify({{
    ok: true,
    direct: false,
    x: Math.round(r.left + r.width / 2),
    y: Math.round(r.top + r.height / 2),
    text: (el.innerText || el.value || '').trim().slice(0, 80)
  }});
}})()
"""
        with self.lock:
            if self.ws is None:
                raise BrowserError("No hay ninguna página abierta en el navegador del panel.")
            ws = self.ws
            res = ws.call("Runtime.evaluate", {"expression": expr, "returnByValue": True})
            val = (res.get("result") or {}).get("value") if isinstance(res, dict) else None
            info = json.loads(val) if isinstance(val, str) else {"ok": False, "error": "Fallo evaluando selector."}
            if not info.get("ok"):
                raise BrowserError(str(info.get("error") or "Elemento no encontrado."))
            if not info.get("direct"):
                px, py = float(info.get("x") or 0), float(info.get("y") or 0)
                ws.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": px, "y": py})
                ws.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": px, "y": py, "button": "left", "clickCount": 1})
                ws.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": px, "y": py, "button": "left", "clickCount": 1})
            time.sleep(0.32)
            frame = self._panel_capture_unlocked(ws, width, height)
            return {
                "ok": True,
                "url": frame["url"],
                "title": frame["title"],
                "clicked_selector": selector,
                "x": info.get("x", 0),
                "y": info.get("y", 0),
                "element_text": info.get("text", ""),
                "image_b64": frame["image_b64"],
            }

    def panel_fill(self, selector: str, value: str, width: int = 1024, height: int = 768) -> dict[str, Any]:
        sel_json = json.dumps(str(selector or "").strip())
        val_json = json.dumps("" if value is None else str(value))
        expr = f"""
(() => {{
  const el = document.querySelector({sel_json});
  if (!el) return JSON.stringify({{ok: false, error: 'No se encontró ningún campo para selector: ' + {sel_json}}});
  el.scrollIntoView({{block: 'center', inline: 'center'}});
  el.focus();
  const tag = el.tagName.toLowerCase();
  const v = {val_json};
  if (tag === 'select') {{
    const opts = Array.from(el.options || []);
    let match = opts.find(o => o.value === v)
      || opts.find(o => o.value.toLowerCase() === v.toLowerCase())
      || opts.find(o => (o.textContent || '').trim().toLowerCase() === v.toLowerCase())
      || opts.find(o => (o.textContent || '').trim().toLowerCase().includes(v.toLowerCase()));
    if (!match) return JSON.stringify({{ok: false, error: 'Opción no encontrada en <select>: ' + v}});
    el.value = match.value;
    el.dispatchEvent(new Event('input', {{bubbles: true}}));
    el.dispatchEvent(new Event('change', {{bubbles: true}}));
    return JSON.stringify({{ok: true, value: el.value}});
  }}
  if (el.type === 'checkbox') {{
    el.checked = ['true', '1', 'yes', 'on', 'si', 'sí'].includes(v.trim().toLowerCase());
    el.dispatchEvent(new Event('input', {{bubbles: true}}));
    el.dispatchEvent(new Event('change', {{bubbles: true}}));
    return JSON.stringify({{ok: true, value: String(el.checked)}});
  }}
  const proto = tag === 'textarea' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
  if (setter) setter.call(el, v);
  else el.value = v;
  el.dispatchEvent(new Event('input', {{bubbles: true}}));
  el.dispatchEvent(new Event('change', {{bubbles: true}}));
  return JSON.stringify({{ok: true, value: String(el.value)}});
}})()
"""
        with self.lock:
            if self.ws is None:
                raise BrowserError("No hay ninguna página abierta en el navegador del panel.")
            ws = self.ws
            res = ws.call("Runtime.evaluate", {"expression": expr, "returnByValue": True})
            val = (res.get("result") or {}).get("value") if isinstance(res, dict) else None
            info = json.loads(val) if isinstance(val, str) else {"ok": False, "error": "Fallo al rellenar campo."}
            if not info.get("ok"):
                raise BrowserError(str(info.get("error") or "No se pudo rellenar el campo."))
            time.sleep(0.2)
            frame = self._panel_capture_unlocked(ws, width, height)
            return {
                "ok": True,
                "url": frame["url"],
                "title": frame["title"],
                "filled_selector": selector,
                "value": info.get("value", ""),
                "image_b64": frame["image_b64"],
            }

    def close(self) -> None:
        self.last_frame = {}
        self.agent_driven = False
        if self.ws is not None:
            self.ws.close()
            self.ws = None
        process = self.process
        profile = self.profile
        self.process = None
        self.profile = None
        self.port = 0
        self.target_url = ""
        if process is not None and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    process.kill()
                except OSError:
                    pass
        if profile is not None:
            shutil.rmtree(profile, ignore_errors=True)


_CONTROLLER = _BrowserController()


def _max_chars(arguments: dict[str, Any]) -> int:
    try:
        value = int(arguments.get("max_chars", MAX_BROWSER_TEXT_CHARS))
    except (TypeError, ValueError) as error:
        raise BrowserError("max_chars debe ser un número entero.") from error
    return max(1_000, min(value, MAX_BROWSER_TEXT_CHARS))


def browser_open(arguments: dict[str, Any]) -> dict[str, Any]:
    url = _validate_public_url(arguments.get("url"))
    result = _CONTROLLER.open(url, _max_chars(arguments))
    return {
        "ok": True,
        "action": "browser_open",
        "isolated": True,
        "title": result.get("title", ""),
        "url": result.get("url", url),
        "ready_state": result.get("ready_state", ""),
        "text": result.get("text", ""),
        "truncated": bool(result.get("truncated", False)),
        "links": result.get("links", []),
    }


def browser_snapshot(arguments: dict[str, Any]) -> dict[str, Any]:
    result = _CONTROLLER.snapshot(_max_chars(arguments))
    return {
        "ok": True,
        "action": "browser_snapshot",
        "isolated": True,
        "title": result.get("title", ""),
        "url": result.get("url", ""),
        "ready_state": result.get("ready_state", ""),
        "text": result.get("text", ""),
        "truncated": bool(result.get("truncated", False)),
        "links": result.get("links", []),
    }


def browser_close() -> dict[str, Any]:
    _CONTROLLER.close()
    return {"ok": True, "action": "browser_close", "closed": True}


_PANEL_BROWSER = _BrowserController(allow_panel_loopback=True)


def panel_browser_action(payload: dict[str, Any]) -> dict[str, Any]:
    op = str(payload.get("op") or "").strip().lower()
    if op == "peek":
        return _PANEL_BROWSER.panel_peek(int(payload.get("since_seq") or 0))
    w = int(payload.get("width") or 1024)
    h = int(payload.get("height") or 768)
    if op == "open":
        return _PANEL_BROWSER.panel_open(str(payload.get("url") or ""), w, h)
    if op == "frame":
        return _PANEL_BROWSER.panel_frame(w, h)
    if op == "click":
        return _PANEL_BROWSER.panel_click(float(payload.get("x") or 0), float(payload.get("y") or 0), w, h)
    if op == "scroll":
        return _PANEL_BROWSER.panel_scroll(
            float(payload.get("x") or w / 2),
            float(payload.get("y") or h / 2),
            float(payload.get("delta_y") or 0),
            w,
            h,
        )
    if op == "type":
        return _PANEL_BROWSER.panel_type(str(payload.get("text") or ""), w, h)
    if op == "key":
        return _PANEL_BROWSER.panel_key(str(payload.get("key") or ""), w, h)
    if op == "back":
        return _PANEL_BROWSER.panel_back(w, h)
    if op == "reload":
        return _PANEL_BROWSER.panel_reload(w, h)
    if op == "close":
        _PANEL_BROWSER.close()
        return {"ok": True, "closed": True}
    raise BrowserError("Acción de navegador no reconocida.")


def panel_browser_tool_execute(action: dict[str, Any]) -> dict[str, Any]:
    """Ejecuta una acción interactiva del agente sobre el navegador del Super Panel."""
    op = str(action.get("operation") or "").strip().lower()
    w, h = 1024, 768
    _PANEL_BROWSER.agent_driven = True

    def _telemetry() -> dict[str, Any]:
        ws = _PANEL_BROWSER.ws
        if ws is None:
            return {"console_errors": [], "network_failures": [], "dialogs": []}
        return {
            "console_errors": list(ws.console_errors),
            "network_failures": list(ws.network_failures),
            "dialogs": list(ws.dialogs),
        }

    if op == "open":
        frame = _PANEL_BROWSER.panel_open(str(action.get("url") or ""), w, h)
        insp = _PANEL_BROWSER.panel_inspect(int(action.get("max_chars") or 6000))
        return {
            "ok": True,
            "action": "panel_browser",
            "operation": "open",
            "url": frame["url"],
            "title": frame["title"],
            "text": insp["text"],
            "truncated": insp["truncated"],
            "interactive_elements": insp["interactive_elements"],
            **_telemetry(),
        }
    if op == "inspect":
        res = _PANEL_BROWSER.panel_inspect(int(action.get("max_chars") or 8000))
        return {"action": "panel_browser", **res}
    if op == "click":
        selector = str(action.get("selector") or "").strip()
        if selector:
            res = _PANEL_BROWSER.panel_click_selector(selector, w, h)
            return {
                "ok": True,
                "action": "panel_browser",
                "operation": "click",
                "url": res["url"],
                "title": res["title"],
                "selector": selector,
                "x": res["x"],
                "y": res["y"],
                "element_text": res["element_text"],
                **_telemetry(),
            }
        frame = _PANEL_BROWSER.panel_click(float(action.get("x") or 0), float(action.get("y") or 0), w, h)
        return {
            "ok": True,
            "action": "panel_browser",
            "operation": "click",
            "url": frame["url"],
            "title": frame["title"],
            "x": float(action.get("x") or 0),
            "y": float(action.get("y") or 0),
            **_telemetry(),
        }
    if op == "fill":
        raw_val = str(action.get("value") or "")
        res = _PANEL_BROWSER.panel_fill(str(action.get("selector") or ""), raw_val, w, h)
        return {
            "ok": True,
            "action": "panel_browser",
            "operation": "fill",
            "url": res["url"],
            "title": res["title"],
            "selector": res["filled_selector"],
            "value_length": len(str(res.get("value") or "")),
            **_telemetry(),
        }
    if op == "type":
        frame = _PANEL_BROWSER.panel_type(str(action.get("text") or ""), w, h)
        return {
            "ok": True,
            "action": "panel_browser",
            "operation": "type",
            "url": frame["url"],
            "title": frame["title"],
            **_telemetry(),
        }
    if op == "key":
        frame = _PANEL_BROWSER.panel_key(str(action.get("key") or "Enter"), w, h)
        return {
            "ok": True,
            "action": "panel_browser",
            "operation": "key",
            "key": str(action.get("key") or "Enter"),
            "url": frame["url"],
            "title": frame["title"],
            **_telemetry(),
        }
    if op == "scroll":
        frame = _PANEL_BROWSER.panel_scroll(
            float(action.get("x") if action.get("x") is not None else w / 2),
            float(action.get("y") if action.get("y") is not None else h / 2),
            float(action.get("delta_y") if action.get("delta_y") is not None else 400),
            w,
            h,
        )
        return {
            "ok": True,
            "action": "panel_browser",
            "operation": "scroll",
            "url": frame["url"],
            "title": frame["title"],
            **_telemetry(),
        }
    if op == "back":
        frame = _PANEL_BROWSER.panel_back(w, h)
        return {"ok": True, "action": "panel_browser", "operation": "back", "url": frame["url"], "title": frame["title"], **_telemetry()}
    if op == "reload":
        frame = _PANEL_BROWSER.panel_reload(w, h)
        return {"ok": True, "action": "panel_browser", "operation": "reload", "url": frame["url"], "title": frame["title"], **_telemetry()}
    if op == "screenshot":
        frame = _PANEL_BROWSER.panel_frame(w, h)
        return {
            "ok": True,
            "action": "panel_browser",
            "operation": "screenshot",
            "url": frame["url"],
            "title": frame["title"],
            "width": frame["width"],
            "height": frame["height"],
            "_image_base64": frame["image_b64"],
            "_image_mime_type": "image/jpeg",
            **_telemetry(),
        }
    if op == "close":
        _PANEL_BROWSER.close()
        return {"ok": True, "action": "panel_browser", "operation": "close", "closed": True}
    raise BrowserError(f"Operación de panel_browser no soportada: {op}")

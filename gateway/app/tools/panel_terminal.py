#!/usr/bin/env python3
"""
Herramienta para ejecutar comandos en la terminal PTY del panel de MyKOS.

Esta herramienta se conecta al backend del gateway y ejecuta comandos en la
sesión bash interactiva que se muestra en el panel derecho. Captura la salida
en tiempo real vía SSE y devuelve el código de salida real del comando.

Uso:
    python3 panel_terminal.py "comando a ejecutar"
    python3 panel_terminal.py ls -la --timeout 60
    python3 panel_terminal.py --interactive  # Modo interactivo (lee de stdin)
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

# Regex para limpiar códigos ANSI (colores, cursor, etc.)
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b[@-Z\\-_]")


def _state_dir() -> Path:
    """Devuelve el directorio de estado del gateway."""
    raw = os.environ.get("MYKOS_GATEWAY_STATE_DIR", "").strip()
    return Path(raw) if raw else (Path.home() / ".mykos" / "gateway-state")


def _config_file() -> Path:
    """Devuelve la ruta del archivo de configuración del gateway."""
    raw = os.environ.get("MYKOS_GATEWAY_CONFIG", "").strip()
    return Path(raw) if raw else (_state_dir() / "mykos-gateway.json")


def _real_user_home() -> Path | None:
    """Devuelve el home real del usuario (para sudo/su)."""
    try:
        import pwd
        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
        if pw_dir:
            return Path(pw_dir)
    except Exception:
        pass
    return None


def _load_control_target() -> tuple[str, str]:
    """
    Carga la URL del backend y el token de control.

    Returns:
        (backend_url, token)
    """
    backend_url = os.environ.get("MYKOS_CONTROL_URL", "").strip()
    token = os.environ.get("MYKOS_CONTROL_TOKEN", "").strip()

    # El plano /mykos-control/pty/* solo existe en el worker interno (server.py).
    # Si este modulo se ejecuta dentro del worker, MYKOS_CONTROL_URL puede apuntar
    # a la URL publica del gateway (3210), que responde 404 en esas rutas:
    # en ese caso usar siempre el worker propio (MYKOS_HOST:MYKOS_PORT).
    _worker_port = os.environ.get("MYKOS_PORT", "").strip()
    if _worker_port and (os.environ.get("MYKOS_BACKEND_ONLY") or os.environ.get("MYKOS_WORKER_GUARD")):
        _worker_host = os.environ.get("MYKOS_HOST", "").strip() or "127.0.0.1"
        backend_url = f"http://{_worker_host}:{_worker_port}"
    explicit_state = bool(os.environ.get("MYKOS_GATEWAY_STATE_DIR", "").strip())
    explicit_cfg = bool(os.environ.get("MYKOS_GATEWAY_CONFIG", "").strip())
    real_home = _real_user_home() if not explicit_state else None

    # Candidatos para el archivo de configuración
    cfg_candidates = [_config_file()]
    if not explicit_cfg and not explicit_state and real_home is not None:
        cfg_candidates.append(real_home / ".mykos" / "gateway-state" / "mykos-gateway.json")

    for cfg_path in cfg_candidates:
        if not cfg_path.is_file():
            continue
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            plugin_cfg = (
                cfg.get("plugins", {})
                .get("entries", {})
                .get("mykos-ui", {})
                .get("config", {})
            )
            if not backend_url:
                url = str((plugin_cfg.get("backend") or {}).get("url") or "").strip()
                if url:
                    backend_url = url
            if not token:
                tok = str((plugin_cfg.get("control") or {}).get("token") or "").strip()
                if tok:
                    token = tok
            if backend_url and token:
                break
        except Exception:
            pass

    # Si no se encontró el token, buscar en archivos candidatos
    if not token:
        candidates = [_state_dir() / "control.token"]
        if not explicit_state:
            candidates.extend([
                Path.home() / ".mykos" / "gateway-state" / "control.token",
                Path.home() / ".mykos" / "control.token",
            ])
            if real_home is not None:
                candidates.extend([
                    real_home / ".mykos" / "gateway-state" / "control.token",
                    real_home / ".mykos" / "control.token",
                ])
        for candidate in candidates:
            try:
                if candidate.is_file():
                    tok = candidate.read_text(encoding="utf-8").strip()
                    if tok:
                        token = tok
                        break
            except Exception:
                pass

    return (backend_url or "http://127.0.0.1:3211").rstrip("/"), token


def _control_headers() -> dict[str, str]:
    """Cabecera HTTP con el token de control."""
    _, token = _load_control_target()
    if not token:
        raise RuntimeError("No se encontró el token de control del gateway.")
    return {
        "Accept": "application/json",
        "X-MyKOS-Control-Token": token,
        "Content-Type": "application/json",
    }


def _control_request(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> tuple[bool, dict[str, Any] | None, str]:
    """
    Realiza una petición al backend de control del gateway.

    Args:
        method: Método HTTP (GET, POST)
        path: Ruta del endpoint (ej: /mykos-control/pty/start)
        payload: Datos JSON a enviar (para POST)
        timeout: Timeout en segundos

    Returns:
        (success, response_data, error_message)
    """
    backend_url, _ = _load_control_target()
    try:
        headers = _control_headers()
    except RuntimeError as e:
        return False, None, str(e)

    url = f"{backend_url}{path}"

    try:
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            if not body.strip():
                return True, {}, ""
            return True, json.loads(body), ""

    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8", errors="ignore")
        try:
            error_json = json.loads(error_body)
            error_msg = error_json.get("error", error_body)
        except Exception:
            error_msg = error_body
        return False, None, f"HTTP {e.code}: {error_msg}"

    except urllib.error.URLError as e:
        return False, None, f"Error de conexión: {e.reason}"

    except Exception as e:
        return False, None, f"Error inesperado: {e}"


def ensure_pty_started(cols: int = 96, rows: int = 28) -> bool:
    """
    Asegura que la sesión PTY está iniciada.

    Args:
        cols: Columnas de la terminal
        rows: Filas de la terminal

    Returns:
        True si la sesión está activa, False si falló.
    """
    success, data, error = _control_request(
        "POST",
        "/mykos-control/pty/start",
        {"cols": cols, "rows": rows},
        timeout=10.0,
    )
    if not success:
        print(f"Error al iniciar PTY: {error}", file=sys.stderr)
        return False

    if data and data.get("ok"):
        return True

    print(f"Respuesta inesperada del PTY: {data}", file=sys.stderr)
    return False


class _SSEReader:
    """
    Lector del stream SSE del PTY en un hilo separado.

    Abre la conexión al stream y pone los chunks decodificados en una cola.
    """

    def __init__(self, timeout: float = 30.0):
        self.timeout = timeout
        self.queue: queue.Queue[str] = queue.Queue()
        self.thread: threading.Thread | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        """Inicia el hilo lector del stream SSE."""
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        """Ejecuta el lector del stream SSE."""
        backend_url, _ = _load_control_target()
        url = f"{backend_url}/mykos-control/pty/stream"

        try:
            headers = _control_headers()
            req = urllib.request.Request(url, headers=headers, method="GET")
            resp = urllib.request.urlopen(req, timeout=self.timeout)
            # Desactivar el timeout del socket para lectura en streaming
            sock = resp.fp.raw._sock if hasattr(resp.fp, "raw") else None
            if sock:
                sock.settimeout(None)

            while not self._stop.is_set():
                line = resp.fp.readline()
                if not line:
                    break
                line = line.decode("utf-8", errors="ignore").rstrip("\r\n")
                if line.startswith("data:"):
                    payload = line[5:].strip()
                    if payload:
                        try:
                            decoded = base64.b64decode(payload).decode("utf-8", errors="ignore")
                            self.queue.put(decoded)
                        except Exception:
                            self.queue.put(payload)
            resp.close()
        except Exception as e:
            if not self._stop.is_set():
                self.queue.put(f"__SSE_ERROR__:{e}")

    def get(self, timeout: float = 1.0) -> str | None:
        """Obtiene un chunk del stream. Devuelve None si no hay datos."""
        try:
            return self.queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def stop(self) -> None:
        """Detiene el lector del stream."""
        self._stop.set()
        if self.thread:
            self.thread.join(timeout=2.0)


def run_command(command: str, timeout: float = 30.0) -> tuple[int, str]:
    """
    Ejecuta un comando en el PTY del panel capturando la salida real por SSE.

    Abre la conexión al stream ANTES de enviar el comando, envía el comando
    seguido de un marcador único con el código de retorno ($?), y detiene la
    lectura en cuanto aparece ese marcador. Devuelve el código de salida real.

    Args:
        command: Comando a ejecutar.
        timeout: Tiempo máximo de espera en segundos.

    Returns:
        (exit_code, output) — output ya limpio de códigos ANSI y del marcador.
    """
    marker_id = f"{os.getpid()}-{int(time.time() * 1000)}"
    marker = f"__MYKOS_DONE_{marker_id}__"
    # El marcador imprime su propio código de retorno; se ejecuta tras el comando.
    marker_cmd = f'echo "{marker}$?"'

    # 1. Asegurar sesión PTY
    if not ensure_pty_started():
        return (1, "No se pudo iniciar la sesión PTY.")

    # 2. Abrir la conexión SSE en un hilo antes de enviar el comando
    sse_reader = _SSEReader(timeout=timeout + 5.0)
    sse_reader.start()

    # Dar un pequeño margen para que la conexión SSE se establezca
    time.sleep(0.3)

    # 3. Enviar el comando seguido del marcador (envuelto en bloque para soportar
    #    saltos de línea o comentarios '#' al final sin romper la captura de $?)
    full_line = f"{{\n{command}\n}}\n{marker_cmd}\n"
    success, data, error = _control_request(
        "POST",
        "/mykos-control/pty/input",
        {"data": full_line},
        timeout=10.0,
    )
    if not success:
        sse_reader.stop()
        return (1, f"Error al enviar comando: {error}")

    # 4. Leer el stream en tiempo real hasta detectar el marcador
    collected: list[str] = []
    exit_code = -1
    start_time = time.time()
    found = False

    while time.time() - start_time < timeout:
        chunk = sse_reader.get(timeout=0.5)
        if chunk is None:
            continue

        # Verificar error del SSE
        if chunk.startswith("__SSE_ERROR__:"):
            sse_reader.stop()
            return (1, f"Error en el stream SSE: {chunk[14:]}")

        collected.append(chunk)

        # Buscar el marcador con el código de salida
        m = re.search(rf"{marker}(\d+)", chunk)
        if m:
            exit_code = int(m.group(1))
            found = True
            break

    sse_reader.stop()

    if not found:
        return (124, "Timeout: el comando no terminó a tiempo (marcador no detectado).")

    # 5. Limpiar la salida: quitar códigos ANSI, el marcador y líneas vacías
    raw = "".join(collected)
    raw = ANSI_ESCAPE_RE.sub("", raw)
    # Eliminar cualquier ocurrencia del marcador (con o sin código)
    raw = re.sub(rf"{marker}\d*", "", raw)
    # Quitar el eco de la línea del comando con el marcador
    raw = re.sub(rf".*;\s*echo\s+\"{marker}[^\"]*\".*\n?", "", raw)

    # Limpiar líneas vacías repetidas al inicio/final
    lines = [ln.rstrip() for ln in raw.splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()

    return (exit_code, "\n".join(lines))


def main() -> int:
    """Punto de entrada principal."""
    parser = argparse.ArgumentParser(
        description="Ejecuta comandos en la terminal PTY del panel de MyKOS.",
    )
    parser.add_argument(
        "command",
        nargs="+",
        help="Comando a ejecutar (con o sin comillas).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="Tiempo máximo de espera en segundos (por defecto 30).",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="Modo interactivo: lee comandos de stdin.",
    )
    # Parsear solo hasta el primer argumento que no sea --timeout o --interactive
    args, unknown = parser.parse_known_args()
    
    # Si hay argumentos desconocidos, añadirlos al comando
    command_parts = args.command + unknown

    # Modo interactivo
    if args.interactive:
        print("Modo interactivo. Escribe comandos (Ctrl+D para salir):")
        try:
            while True:
                cmd = input("mykos> ")
                if not cmd.strip():
                    continue
                code, output = run_command(cmd, timeout=args.timeout)
                if output:
                    print(output)
                print(f"[exit {code}]")
        except (KeyboardInterrupt, EOFError):
            print("\nSaliendo...")
        return 0

    # Modo de un solo comando: une los argumentos (funciona con y sin comillas)
    command = " ".join(command_parts)
    exit_code, output = run_command(command, timeout=args.timeout)

    # Imprimir la salida limpia por stdout
    if output:
        print(output)

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
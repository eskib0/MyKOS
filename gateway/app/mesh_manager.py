"""
Gestor ligero de mykos-mesh (bloque Rust aislado en /mesh) para MyKOS.
Lanza y supervisa el binario mykos-mesh en modo Servidor o Modo Espejo,
lee su identidad/telemetría y expone los modelos remotos (mesh/<modelo>)
cuando el Modo Espejo está conectado.
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

logger = logging.getLogger("mykos.mesh")

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_IDENTITY_PATH = Path.home() / ".mykos" / "mesh" / "identity.json"
DEFAULT_SERVER_BIND = "0.0.0.0:19420"
DEFAULT_MIRROR_LISTEN = "127.0.0.1:19421"
DEFAULT_UPSTREAM = "http://127.0.0.1:11434"
MESH_URL = os.environ.get("MYKOS_MESH_URL", f"http://{DEFAULT_MIRROR_LISTEN}").rstrip("/")

ALLOWED_UPSTREAM_RE = re.compile(r"^https?://(?:127\.0\.0\.1|localhost)(?::\d{2,5})?/?$")
SOCKET_ADDR_RE = re.compile(r"^[A-Za-z0-9.\[\]:_-]{3,80}$")

_LOCK = threading.RLock()
_SERVER_PROC: subprocess.Popen[bytes] | None = None
_SERVER_LOG: Any = None
_SERVER_META: dict[str, Any] = {"bind": DEFAULT_SERVER_BIND, "upstream": DEFAULT_UPSTREAM}
_MIRROR_PROC: subprocess.Popen[bytes] | None = None
_MIRROR_LOG: Any = None
_MIRROR_META: dict[str, Any] = {"listen": DEFAULT_MIRROR_LISTEN, "peer": ""}
_LAST_ERROR: str = ""


def _mesh_log_path(role: str) -> Path:
    data_dir = Path(__file__).resolve().parent / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / f"mykos-mesh-{role}.log"


def _close_log(handle: Any) -> None:
    if handle is not None:
        try:
            handle.close()
        except Exception:
            pass


def _tail_log(path: Path, max_bytes: int = 800) -> str:
    try:
        if not path.is_file():
            return ""
        raw = path.read_bytes()
        return raw[-max_bytes:].decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


def _find_mesh_binary() -> Path | None:
    env_bin = os.environ.get("MYKOS_MESH_BIN", "").strip()
    if env_bin:
        p = Path(env_bin)
        if p.is_file() and os.access(p, os.X_OK):
            return p
    exe = "mykos-mesh.exe" if os.name == "nt" else "mykos-mesh"
    candidates = [
        REPO_ROOT / "mesh" / "target" / "release" / exe,
        REPO_ROOT / "mesh" / "target" / "debug" / exe,
        Path.home() / ".local" / "bin" / exe,
    ]
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return c
    which = shutil.which(exe)
    return Path(which) if which else None


def _identity_path() -> Path:
    custom = os.environ.get("MYKOS_MESH_IDENTITY", "").strip()
    return Path(custom) if custom else DEFAULT_IDENTITY_PATH


def _read_identity_summary() -> dict[str, Any]:
    path = _identity_path()
    if not path.is_file():
        return {"exists": False, "path": str(path)}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        psk = str(raw.get("psk") or "")
        pub = str(raw.get("public_key") or "")
        node_name = str(raw.get("node_name") or "mykos-node")
        # Calcular mesh_tag y fingerprint igual que en Rust (BLAKE2b512)
        import base64
        import hashlib

        def _b64dec(val: str) -> bytes:
            pad = "=" * (-len(val) % 4)
            return base64.urlsafe_b64decode(val + pad)

        mesh_tag = ""
        public_fp = ""
        if psk:
            h = hashlib.blake2b(digest_size=64)
            h.update(b"mykos-mesh-tag-v1:")
            h.update(_b64dec(psk))
            mesh_tag = h.digest()[:8].hex()
        if pub:
            h = hashlib.blake2b(digest_size=64)
            h.update(b"mykos-node-fp-v1:")
            h.update(_b64dec(pub))
            public_fp = h.digest()[:8].hex()
        return {
            "exists": True,
            "path": str(path),
            "node_name": node_name,
            "mesh_tag": mesh_tag,
            "public_fingerprint": public_fp,
            "invite_code": f"mykos-mesh1{psk}" if psk else "",
        }
    except Exception as err:
        return {"exists": False, "path": str(path), "error": str(err)}


def _http_get_json(url: str, timeout: float = 1.5) -> dict[str, Any] | None:
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return json.loads(body) if body else {}
    except Exception:
        return None


def _is_alive(proc: subprocess.Popen[bytes] | None) -> bool:
    return proc is not None and proc.poll() is None


def _terminate_proc(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _cleanup_all() -> None:
    global _SERVER_PROC, _MIRROR_PROC, _SERVER_LOG, _MIRROR_LOG
    with _LOCK:
        _terminate_proc(_MIRROR_PROC)
        _MIRROR_PROC = None
        _close_log(_MIRROR_LOG)
        _MIRROR_LOG = None
        _terminate_proc(_SERVER_PROC)
        _SERVER_PROC = None
        _close_log(_SERVER_LOG)
        _SERVER_LOG = None


atexit.register(_cleanup_all)


def _ensure_identity_exists(bin_path: Path, node_name: str = "") -> None:
    if _identity_path().is_file():
        return
    cmd = [str(bin_path), "init"]
    if node_name.strip():
        cmd.extend(["--name", node_name.strip()])
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or res.stdout.strip() or "No se pudo inicializar identidad mykos-mesh.")


def mesh_status() -> dict[str, Any]:
    with _LOCK:
        bin_path = _find_mesh_binary()
        server_alive = _is_alive(_SERVER_PROC)
        mirror_alive = _is_alive(_MIRROR_PROC)
        live_mirror = _http_get_json(f"{MESH_URL}/mesh/status", timeout=1.0)
        mirror_online = bool(live_mirror and live_mirror.get("ok"))
        return {
            "ok": True,
            "binary_available": bin_path is not None,
            "binary_path": str(bin_path) if bin_path else "",
            "identity": _read_identity_summary(),
            "server": {
                "running": server_alive,
                "pid": _SERVER_PROC.pid if server_alive and _SERVER_PROC else None,
                "bind": _SERVER_META.get("bind", DEFAULT_SERVER_BIND),
                "upstream": _SERVER_META.get("upstream", DEFAULT_UPSTREAM),
            },
            "mirror": {
                "running": mirror_alive or mirror_online,
                "managed": mirror_alive,
                "pid": _MIRROR_PROC.pid if mirror_alive and _MIRROR_PROC else None,
                "listen": _MIRROR_META.get("listen", DEFAULT_MIRROR_LISTEN),
                "peer": (live_mirror or {}).get("peer") or _MIRROR_META.get("peer", ""),
                "endpoint": MESH_URL,
                "telemetry": live_mirror or None,
            },
            "last_error": _LAST_ERROR,
        }


def mesh_init(payload: dict[str, Any]) -> dict[str, Any]:
    global _LAST_ERROR
    bin_path = _find_mesh_binary()
    if not bin_path:
        raise RuntimeError("Binario mykos-mesh no encontrado. Compílalo en mesh/ con cargo build --release.")
    name = str(payload.get("name") or "").strip()
    join_code = str(payload.get("join_code") or "").strip()
    force = bool(payload.get("force", False))
    cmd = [str(bin_path), "init"]
    if name:
        cmd.extend(["--name", name])
    if join_code:
        cmd.extend(["--join", join_code])
    if force or join_code:
        cmd.append("--force")

    with _LOCK:
        # Si cambiamos de malla, detener procesos activos para que recarguen la nueva identidad
        _terminate_proc(_MIRROR_PROC)
        _terminate_proc(_SERVER_PROC)
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if res.returncode != 0:
            err = res.stderr.strip() or res.stdout.strip() or "Error inicializando mykos-mesh."
            _LAST_ERROR = err
            raise RuntimeError(err)
        _LAST_ERROR = ""
    return mesh_status()


def mesh_start_server(payload: dict[str, Any]) -> dict[str, Any]:
    global _SERVER_PROC, _SERVER_META, _SERVER_LOG, _LAST_ERROR
    bin_path = _find_mesh_binary()
    if not bin_path:
        raise RuntimeError("Binario mykos-mesh no encontrado. Compílalo en mesh/ con cargo build --release.")

    upstream = str(payload.get("upstream") or DEFAULT_UPSTREAM).strip().rstrip("/")
    bind = str(payload.get("bind") or DEFAULT_SERVER_BIND).strip()
    if not ALLOWED_UPSTREAM_RE.match(upstream):
        raise RuntimeError("Upstream inválido: solo se permiten motores locales en 127.0.0.1 o localhost.")
    if not SOCKET_ADDR_RE.match(bind):
        raise RuntimeError("Dirección de escucha inválida.")

    with _LOCK:
        _ensure_identity_exists(bin_path)
        if _is_alive(_SERVER_PROC):
            _terminate_proc(_SERVER_PROC)
            _SERVER_PROC = None
        _close_log(_SERVER_LOG)
        _SERVER_LOG = None

        log_path = _mesh_log_path("server")
        log_handle = open(log_path, "wb")
        cmd = [str(bin_path), "server", "--bind", bind, "--upstream", upstream]
        proc = subprocess.Popen(
            cmd,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        time.sleep(0.5)
        if proc.poll() is not None:
            _close_log(log_handle)
            err_out = _tail_log(log_path)
            _LAST_ERROR = err_out or f"El servidor mykos-mesh terminó con código {proc.returncode}."
            raise RuntimeError(_LAST_ERROR)

        _SERVER_PROC = proc
        _SERVER_LOG = log_handle
        _SERVER_META = {"bind": bind, "upstream": upstream}
        _LAST_ERROR = ""
    return mesh_status()


def mesh_stop_server() -> dict[str, Any]:
    global _SERVER_PROC, _SERVER_LOG
    with _LOCK:
        _terminate_proc(_SERVER_PROC)
        _SERVER_PROC = None
        _close_log(_SERVER_LOG)
        _SERVER_LOG = None
    return mesh_status()


def mesh_start_mirror(payload: dict[str, Any]) -> dict[str, Any]:
    global _MIRROR_PROC, _MIRROR_META, _MIRROR_LOG, _LAST_ERROR
    bin_path = _find_mesh_binary()
    if not bin_path:
        raise RuntimeError("Binario mykos-mesh no encontrado. Compílalo en mesh/ con cargo build --release.")

    peer = str(payload.get("peer") or "").strip()
    listen = str(payload.get("listen") or DEFAULT_MIRROR_LISTEN).strip()
    timeout_secs = max(2, min(int(payload.get("timeout") or 4), 10))
    if peer and not SOCKET_ADDR_RE.match(peer):
        raise RuntimeError("Dirección del servidor (--peer) inválida.")
    if not listen.startswith("127.0.0.1:") and not listen.startswith("localhost:"):
        raise RuntimeError("El proxy espejo solo puede escuchar en 127.0.0.1.")

    with _LOCK:
        _ensure_identity_exists(bin_path)
        if _is_alive(_MIRROR_PROC):
            _terminate_proc(_MIRROR_PROC)
            _MIRROR_PROC = None
        _close_log(_MIRROR_LOG)
        _MIRROR_LOG = None

        log_path = _mesh_log_path("mirror")
        log_handle = open(log_path, "wb")
        cmd = [str(bin_path), "mirror", "--listen", listen, "--timeout", str(timeout_secs)]
        if peer:
            cmd.extend(["--peer", peer])

        proc = subprocess.Popen(
            cmd,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )

        # Esperar hasta timeout + 2s a que /mesh/status responda o el proceso falle
        deadline = time.monotonic() + timeout_secs + 2.0
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            st = _http_get_json(f"http://{listen}/mesh/status", timeout=0.5)
            if st and st.get("ok"):
                ready = True
                break
            time.sleep(0.25)

        if not ready:
            _terminate_proc(proc)
            _close_log(log_handle)
            err_out = _tail_log(log_path)
            _LAST_ERROR = err_out or "No se encontró ningún servidor mykos-mesh compatible en la LAN."
            raise RuntimeError(_LAST_ERROR)

        _MIRROR_PROC = proc
        _MIRROR_LOG = log_handle
        _MIRROR_META = {"listen": listen, "peer": peer}
        _LAST_ERROR = ""
    return mesh_status()


def mesh_stop_mirror() -> dict[str, Any]:
    global _MIRROR_PROC, _MIRROR_LOG
    with _LOCK:
        _terminate_proc(_MIRROR_PROC)
        _MIRROR_PROC = None
        _close_log(_MIRROR_LOG)
        _MIRROR_LOG = None
    return mesh_status()


def mesh_discover(payload: dict[str, Any]) -> dict[str, Any]:
    bin_path = _find_mesh_binary()
    if not bin_path:
        raise RuntimeError("Binario mykos-mesh no encontrado.")
    timeout_secs = max(1, min(int(payload.get("timeout") or 3), 8))
    res = subprocess.run(
        [str(bin_path), "discover", "--timeout", str(timeout_secs)],
        capture_output=True,
        text=True,
        timeout=timeout_secs + 5,
    )
    peers: list[dict[str, Any]] = []
    # Parsear líneas: "• torre-rtx5060 [server] -> 192.168.1.33:19420 (mesh_tag=d8e3... · ✅ tu malla)"
    line_re = re.compile(
        r"^•\s+(?P<node>\S+)\s+\[(?P<role>[^\]]+)\]\s+->\s+(?P<addr>\S+)\s+\(mesh_tag=(?P<tag>[0-9a-fA-F]*)\s+·\s+(?P<badge>.+)\)$"
    )
    for raw_line in (res.stdout or "").splitlines():
        m = line_re.match(raw_line.strip())
        if m:
            peers.append({
                "node_name": m.group("node"),
                "role": m.group("role"),
                "addr": m.group("addr"),
                "mesh_tag": m.group("tag"),
                "matches_mesh": "tu malla" in m.group("badge"),
            })
    return {"ok": True, "peers": peers}


def mesh_model_catalog() -> list[dict[str, Any]]:
    """Devuelve los modelos del equipo remoto cuando el Modo Espejo está conectado."""
    st = _http_get_json(f"{MESH_URL}/mesh/status", timeout=0.6)
    if not st or not st.get("ok"):
        return []
    peer_label = str(st.get("peer") or "LAN")
    models_data = _http_get_json(f"{MESH_URL}/v1/models", timeout=2.0)
    raw_list = (models_data or {}).get("data")
    if not isinstance(raw_list, list):
        return []

    catalog: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if not model_id:
            continue
        catalog.append({
            "name": f"mesh/{model_id}",
            "display_name": f"🕸️ Red MyKOS ({peer_label}) · {model_id}",
            "provider": "mesh",
            "local": True,
            "chat_capable": True,
            "supports_tools": True,
            "context_length": 131072,
            "size": 0,
            "details": {"family": "mykos-mesh", "peer": peer_label},
        })
    return catalog

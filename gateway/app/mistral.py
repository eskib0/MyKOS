"""Proveedor directo Mistral AI / Vibe API.
La clave se resuelve automáticamente desde el keyring del sistema de Vibe (ai.mistral.vibe -> MISTRAL_API_KEY)
o desde las credenciales protegidas de MyKOS.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from nvidia import _decode_key, _encode_key

ROOT = Path(__file__).resolve().parent
MISTRAL_CREDENTIALS_DIR = Path(os.environ.get("MYKOS_CREDENTIALS_DIR", str(ROOT / "data" / "oauth"))).expanduser() / "mistral"
MISTRAL_CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
try:
    os.chmod(MISTRAL_CREDENTIALS_DIR, 0o700)
except OSError:
    pass
FILE = MISTRAL_CREDENTIALS_DIR / "credentials.json"
BASE = os.environ.get("MYKOS_MISTRAL_API_URL", "https://api.mistral.ai/v1").rstrip("/")
_AUTH_LOCK = threading.RLock()
_AUTH_CACHE: dict[str, Any] = {"key_hash": "", "base": "", "checked_at": 0.0, "ttl": 60.0, "status": None}
_NON_CHAT_MISTRAL_MARKERS = (
    "embed",
    "moderation",
    "ocr",
    "voxtral",
    "transcribe",
    "tts",
    "speech",
    "whisper",
    "audio",
)


def _ensure_dbus_session_bus() -> None:
    if "DBUS_SESSION_BUS_ADDRESS" not in os.environ:
        try:
            uid = os.getuid()
            bus_path = Path(f"/run/user/{uid}/bus")
            if bus_path.exists():
                os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"
        except Exception:
            pass


def _saved_key() -> str:
    try:
        data = json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    return _decode_key(data) if isinstance(data, dict) else ""


def _vibe_keyring_key() -> str:
    _ensure_dbus_session_bus()
    try:
        import keyring
        key = keyring.get_password("ai.mistral.vibe", "MISTRAL_API_KEY")
        if key:
            return str(key).strip()
    except Exception:
        pass
    # Fallback con el python del entorno uv de vibe
    real_user_home = Path.home()
    candidate_pythons = [
        real_user_home / ".local/share/uv/tools/mistral-vibe/bin/python",
    ]
    for vibe_python in candidate_pythons:
        if vibe_python.exists():
            try:
                env = dict(os.environ)
                env["HOME"] = str(real_user_home)
                if "DBUS_SESSION_BUS_ADDRESS" not in env:
                    uid = os.getuid()
                    bus_path = Path(f"/run/user/{uid}/bus")
                    if bus_path.exists():
                        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"
                res = subprocess.run(
                    [
                        str(vibe_python),
                        "-c",
                        "import keyring; print(keyring.get_password('ai.mistral.vibe', 'MISTRAL_API_KEY') or '')",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                val = res.stdout.strip()
                if val:
                    return val
            except Exception:
                pass
    return ""


def get_mistral_api_key() -> str:
    key = _saved_key() or os.environ.get("MISTRAL_API_KEY", "").strip()
    return key


def save_mistral_api_key(key: str) -> None:
    key = str(key).strip()
    if not key:
        raise RuntimeError("Introduce una clave válida de Mistral.")
    temp = FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(_encode_key(key), ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(temp, 0o600)
    except OSError:
        pass
    temp.replace(FILE)
    with _AUTH_LOCK:
        _AUTH_CACHE.update(key_hash="", base="", checked_at=0.0, ttl=60.0, status=None)


def link_vibe_keyring() -> str:
    key = _vibe_keyring_key()
    if not key:
        raise RuntimeError("No se encontró ninguna clave de Mistral en la sesión de Vibe del sistema.")
    save_mistral_api_key(key)
    return key


def clear_mistral_auth_cache() -> None:
    with _AUTH_LOCK:
        _AUTH_CACHE.update(key_hash="", base="", checked_at=0.0, ttl=60.0, status=None)


def clear_mistral_api_key() -> None:
    try:
        if FILE.exists():
            FILE.unlink()
    except OSError:
        pass
    clear_mistral_auth_cache()


def mistral_auth_status(*, force: bool = False) -> dict[str, Any]:
    key = get_mistral_api_key()
    if not key:
        with _AUTH_LOCK:
            _AUTH_CACHE.update(key_hash="", base="", checked_at=0.0, ttl=60.0, status=None)
        return {
            "available": True,
            "authenticated": False,
            "auth_method": "",
            "error": "Mistral todavía no está conectado en MyKOS.",
        }
    key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()
    now = time.monotonic()
    with _AUTH_LOCK:
        cached = _AUTH_CACHE.get("status")
        if (
            not force
            and isinstance(cached, dict)
            and _AUTH_CACHE.get("key_hash") == key_hash
            and _AUTH_CACHE.get("base") == BASE
            and now - float(_AUTH_CACHE.get("checked_at", 0.0)) < float(_AUTH_CACHE.get("ttl", 60.0))
        ):
            return dict(cached)
        try:
            _request("models", key=key, timeout=6)
            status = {
                "available": True,
                "authenticated": True,
                "auth_method": "Mistral API / Vibe",
                "error": "",
            }
            ttl = 60.0
        except RuntimeError as exc:
            msg = str(exc)
            if "HTTP 401" in msg or "HTTP 403" in msg:
                status = {
                    "available": True,
                    "authenticated": False,
                    "auth_method": "",
                    "error": msg,
                }
                ttl = 60.0
            else:
                # Si la API no responde temporalmente, conservar el respaldo local indicando validación pendiente.
                status = {
                    "available": True,
                    "authenticated": True,
                    "auth_method": "Mistral API / Vibe (verificación pendiente)",
                    "error": "",
                    "warning": msg,
                }
                ttl = 15.0
        _AUTH_CACHE.update(key_hash=key_hash, base=BASE, checked_at=now, ttl=ttl, status=dict(status))
        return status


def _request(path: str, *, key: str = "", payload: dict[str, Any] | None = None, timeout: int = 60) -> dict[str, Any]:
    token = key or get_mistral_api_key()
    if not token:
        raise RuntimeError("MyKOS todavía no tiene una clave de Mistral.")
    req = urllib.request.Request(
        f"{BASE}/{path.lstrip('/')}",
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        method="POST" if payload is not None else "GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"Mistral rechazó la solicitud (HTTP {exc.code}): {exc.read().decode('utf-8', errors='replace')[:400]}"
        ) from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"No se pudo consultar Mistral: {exc}") from exc
    if not isinstance(result, dict):
        raise RuntimeError("Mistral devolvió un formato inesperado.")
    return result


def is_mistral_chat_model(row: dict[str, Any]) -> bool:
    """Devuelve True si el modelo Mistral es apto para conversación de chat."""
    if not isinstance(row, dict):
        return False
    model_id = str(row.get("id", "")).strip()
    if not model_id:
        return False
    caps = row.get("capabilities") or {}
    if isinstance(caps, dict) and caps.get("completion_chat") is False:
        return False
    lowered = model_id.lower()
    if any(marker in lowered for marker in _NON_CHAT_MISTRAL_MARKERS):
        return False
    if isinstance(caps, dict) and caps.get("audio") and not caps.get("completion_chat"):
        return False
    return True


VIBE_HOME = Path(os.environ.get("VIBE_HOME", str(Path.home() / ".vibe"))).expanduser()
_VIBE_CATALOG_LOCK = threading.RLock()
_VIBE_CATALOG_CACHE: dict[str, Any] = {"key_hash": "", "checked_at": 0.0, "rows": None}
_VIBE_CATALOG_TTL = 300.0


def _vibe_catalog_from_disk() -> list[dict[str, Any]]:
    """Catálogo que el propio Vibe CLI guardó en ~/.vibe/model_catalog_cache.json."""
    try:
        data = json.loads((VIBE_HOME / "model_catalog_cache.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    best: list[dict[str, Any]] = []
    best_ts = -1.0
    for entry in data.values() if isinstance(data, dict) else []:
        if not isinstance(entry, dict):
            continue
        models = (entry.get("payload") or {}).get("models") if isinstance(entry.get("payload"), dict) else None
        ts = float(entry.get("stored_at_timestamp") or 0)
        if isinstance(models, list) and ts > best_ts:
            best, best_ts = models, ts
    return best


def mistral_vibe_catalog(key: str = "", *, force: bool = False) -> list[dict[str, Any]]:
    """Catálogo de modelos de Vibe para la cuenta (marca los modelos bloqueados por plan con `requires`)."""
    eff_key = str(key or get_mistral_api_key() or "").strip()
    key_hash = hashlib.sha256(eff_key.encode("utf-8")).hexdigest() if eff_key else ""
    now = time.monotonic()
    with _VIBE_CATALOG_LOCK:
        cached = _VIBE_CATALOG_CACHE.get("rows")
        if (
            not force
            and isinstance(cached, list)
            and _VIBE_CATALOG_CACHE.get("key_hash") == key_hash
            and now - float(_VIBE_CATALOG_CACHE["checked_at"]) < _VIBE_CATALOG_TTL
        ):
            return list(cached)
        rows: list[dict[str, Any]] = []
        try:
            rows = _request("model-catalog?surface=vibe-code", key=key, timeout=8).get("models") or []
        except RuntimeError:
            rows = []
        if not rows and not str(key or "").strip():
            rows = _vibe_catalog_from_disk()
        rows = [r for r in rows if isinstance(r, dict) and str(r.get("id", "")).strip()]
        _VIBE_CATALOG_CACHE.update(key_hash=key_hash, checked_at=now, rows=rows)
        return list(rows)


def vibe_unlocked_model_ids(key: str = "") -> set[str]:
    return {str(r["id"]).strip() for r in mistral_vibe_catalog(key) if r.get("requires") is None}


def mistral_models(key: str = "") -> list[dict[str, Any]]:
    """Modelos utilizables por la cuenta, con respaldo al catálogo general `/models`."""
    catalog = mistral_vibe_catalog(key)
    if catalog:
        valid = [row for row in catalog if row.get("requires") is None and is_mistral_chat_model(row)]
        if valid:
            return valid
    try:
        rows = _request("models", key=key).get("data", [])
    except RuntimeError:
        if catalog:
            raise RuntimeError("Tu plan de Mistral no tiene ningún modelo disponible ahora mismo.") from None
        raise
    valid = [row for row in rows if is_mistral_chat_model(row)]
    if not valid:
        if catalog:
            raise RuntimeError("Tu plan de Mistral no tiene ningún modelo disponible ahora mismo.")
        raise RuntimeError("Mistral aceptó la conexión, pero no devolvió modelos disponibles.")
    return valid


def _vibe_binary() -> str:
    import shutil
    found = shutil.which("vibe")
    if found:
        return found
    fallback = Path.home() / ".local/bin/vibe"
    if fallback.exists():
        return str(fallback)
    raise RuntimeError("No se encontró el CLI de Mistral Vibe (vibe). Instálalo para usar los modelos del plan gratuito.")


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("type") == "text")
    return str(content or "")


def _vibe_cli_completion(model_id: str, messages: list[dict[str, Any]], *, timeout: int = 180) -> str:
    """Ejecuta el turno a través del CLI oficial de Vibe (modo headless), que usa la cuota del plan de la cuenta."""
    import tempfile
    system = "\n\n".join(_content_text(m.get("content")) for m in messages if m.get("role") == "system").strip()
    labels = {"user": "Usuario", "assistant": "Asistente", "tool": "Resultado de herramienta"}
    convo = [m for m in messages if m.get("role") != "system"]
    if len(convo) == 1 and convo[0].get("role") == "user":
        prompt = _content_text(convo[0].get("content"))
    else:
        lines = [f"{labels.get(str(m.get('role')), str(m.get('role')))}: {_content_text(m.get('content'))}" for m in convo]
        closing = (
            "Responde al último turno cumpliendo estrictamente el formato JSON exigido en las instrucciones del sistema."
            if '"tool_call"' in system or '"kind"' in system
            else "Responde al último mensaje del usuario."
        )
        prompt = "Conversación hasta ahora:\n\n" + "\n\n".join(lines) + f"\n\n{closing}"
    with tempfile.TemporaryDirectory(prefix="mykos-vibe-") as workdir:
        prompt_file = Path(workdir) / "prompt.txt"
        prompt_file.write_text(prompt or "Hola", encoding="utf-8")
        cmd = [
            _vibe_binary(), "--workdir", workdir,
            "--prompt-file", str(prompt_file),
            "--model", model_id,
            "--max-turns", "1",
            "--max-price", "0",          # nunca generar coste: solo cuota gratuita
            "--enabled-tools", "mykos_no_tools",  # sin herramientas de Vibe; MyKOS gestiona las suyas
            "--output", "text",
        ]
        if system:
            sys_file = Path(workdir) / "system.txt"
            sys_file.write_text(system, encoding="utf-8")
            cmd += ["--system-prompt-file", str(sys_file)]
        env = dict(os.environ)
        env["HOME"] = str(Path.home())
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Mistral Vibe tardó demasiado en responder.") from exc
    noise = ("Reading API keys from the system keyring", "Settings for model")
    text = "\n".join(l for l in res.stdout.splitlines() if not l.startswith(noise)).strip()
    if res.returncode != 0 or not text:
        err = "\n".join(l for l in res.stderr.splitlines() if not l.startswith(noise)).strip()
        raise RuntimeError(_friendly_mistral_error(f"Mistral Vibe falló (código {res.returncode}): {err[:400] or 'sin respuesta'}"))
    return text


def _friendly_mistral_error(msg: str) -> str:
    if "HTTP 402" in msg or "billing_no_api_budget" in msg or "subscription" in msg.lower():
        return ("Este modelo de Mistral necesita un plan de pago o presupuesto de API. "
                "Con el plan gratuito solo puedes usar los modelos de Vibe marcados como disponibles "
                "(p. ej. GLM 5.3 Flash). Elige uno de esos en el selector de modelos.")
    return msg


def mistral_chat_completion(
    model: str,
    messages: list[dict[str, Any]],
    *,
    max_tokens: int = 4096,
    temperature: float = 0.2,
    key: str = "",
) -> str:
    model_id = model.removeprefix("mistral/")
    valid_messages = list(messages)
    while valid_messages and valid_messages[-1].get("role") == "assistant":
        valid_messages.pop()
    if not valid_messages:
        valid_messages = [{"role": "user", "content": "Hola"}]

    # Modelos del plan de Vibe: van por el CLI oficial cuando se usa la sesión local de Vibe.
    explicit_key = str(key or "").strip()
    if not explicit_key:
        try:
            via_vibe = model_id in vibe_unlocked_model_ids(key)
        except Exception:
            via_vibe = model_id.endswith("-vibe-free")
    else:
        via_vibe = False
    if via_vibe:
        try:
            return _vibe_cli_completion(model_id, valid_messages)
        except RuntimeError:
            if model_id.endswith("-vibe-free"):
                raise
            # p. ej. mistral-medium: si Vibe falla, probar la API directa.

    try:
        data = _request(
            "chat/completions",
            key=key,
            payload={
                "model": model_id,
                "messages": valid_messages,
                "max_tokens": max(1, min(8192, int(max_tokens))),
                "temperature": max(0.0, min(1.5, float(temperature))),
                "stream": False,
            },
            timeout=180,
        )
    except RuntimeError as exc:
        raise RuntimeError(_friendly_mistral_error(str(exc))) from exc
    choices = data.get("choices") if isinstance(data.get("choices"), list) else []
    msg = choices[0].get("message", {}) if choices and isinstance(choices[0], dict) else {}

    # 1. Si Mistral devolvió una llamada nativa a herramienta (tool_calls),
    # transformarla al formato JSON esperado por el bucle de herramientas de MyKOS.
    tool_calls = msg.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        first = tool_calls[0] if isinstance(tool_calls[0], dict) else {}
        fn = first.get("function") if isinstance(first.get("function"), dict) else {}
        tool_name = str(fn.get("name", "")).strip()
        raw_args = fn.get("arguments", "{}")
        args = {}
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args)
            except Exception:
                args = {}
        elif isinstance(raw_args, dict):
            args = raw_args
        if isinstance(args, dict) and "arguments" in args and len(args) == 1 and isinstance(args["arguments"], dict):
            args = args["arguments"]
        if tool_name:
            return json.dumps({
                "kind": "tool_call",
                "tool_name": tool_name,
                "arguments": args,
            }, ensure_ascii=False)

    # 2. Extraer texto y razonamiento del contenido
    raw_content = msg.get("content", "")
    text_parts: list[str] = []
    thinking_parts: list[str] = []
    if isinstance(raw_content, str):
        text_parts.append(raw_content)
    elif isinstance(raw_content, list):
        for part in raw_content:
            if isinstance(part, dict):
                ptype = part.get("type")
                if ptype == "text":
                    text_parts.append(str(part.get("text", "")))
                elif ptype == "thinking":
                    th = part.get("thinking")
                    if isinstance(th, list):
                        for sub in th:
                            if isinstance(sub, dict) and sub.get("type") == "text":
                                thinking_parts.append(str(sub.get("text", "")))
                    elif isinstance(th, str):
                        thinking_parts.append(th)
                elif "text" in part:
                    text_parts.append(str(part.get("text", "")))
            elif isinstance(part, str):
                text_parts.append(part)

    text = "".join(text_parts).strip()
    if not text and thinking_parts:
        text = "".join(thinking_parts).strip()

    if not text:
        raise RuntimeError(str(data.get("error") or "Mistral no devolvió texto."))
    return text

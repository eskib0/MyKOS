"""Proveedor Amazon Bedrock para MyKOS con autenticación dual:
1. Inicio de sesión con correo / cuenta de AWS en el navegador (`aws login` + credenciales renovables 90 días + SigV4).
2. Clave de API de Amazon Bedrock opcional (`Authorization: Bearer ABSK…` o `AWS_BEARER_TOKEN_BEDROCK`).

Incluye selección de región AWS (por defecto `eu-north-1`), descubrimiento dinámico de perfiles de
inferencia (`inference-profiles`) y modelos base (`foundation-models`), e invocación unificada vía
Bedrock Converse API con respaldo automático al endpoint compatible OpenAI (`/openai/v1/chat/completions`).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from nvidia import _decode_key, _encode_key

ROOT = Path(__file__).resolve().parent
_GATEWAY_CREDS = Path.home() / ".mykos" / "gateway-state" / "mykos" / "credentials"
_CREDS_BASE = os.environ.get("MYKOS_CREDENTIALS_DIR", "").strip()
if _CREDS_BASE:
    BEDROCK_HOME = Path(_CREDS_BASE).expanduser() / "bedrock"
elif _GATEWAY_CREDS.exists():
    BEDROCK_HOME = _GATEWAY_CREDS / "bedrock"
else:
    BEDROCK_HOME = ROOT / "data" / "oauth" / "bedrock"
BEDROCK_HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
try:
    os.chmod(BEDROCK_HOME, 0o700)
except OSError:
    pass
CREDENTIALS_FILE = BEDROCK_HOME / "credentials.json"

DEFAULT_BEDROCK_REGION = (
    os.environ.get("MYKOS_BEDROCK_REGION", "").strip()
    or os.environ.get("AWS_REGION", "").strip()
    or os.environ.get("AWS_DEFAULT_REGION", "").strip()
    or "eu-north-1"
)
DEFAULT_BEDROCK_PROFILE = os.environ.get("MYKOS_BEDROCK_PROFILE", "mykos-bedrock").strip() or "mykos-bedrock"
_REGION_RE = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-\d+$")
_REGION_PREFIX_KEY_RE = re.compile(r"^([a-z]{2}(?:-[a-z]+)+-\d+):(.+)$")
_URL_RE = re.compile(r"https://[^\s\"'<>]+")

_NON_CHAT_BEDROCK_MARKERS = (
    "embed",
    "rerank",
    "canvas",
    "reel",
    "titan-image",
    "stable-",
    "stability.",
    "sdxl",
    "upscale",
    "inpaint",
    "outpaint",
    "pegasus",
    "marengo",
    "ray-v",
    "luma.",
    "twelvelabs.",
    "sonic",
    "speech",
    "whisper",
)

_LOCK = threading.RLock()
_DISCOVERY_CACHE: dict[str, Any] = {"cache_key": "", "checked_at": 0.0, "rows": []}
_CACHE_TTL_SECONDS = 180.0

_EXPORTED_CREDS_CACHE: dict[str, Any] = {
    "profile": "",
    "access_key": "",
    "secret_key": "",
    "session_token": "",
    "expires_epoch": 0.0,
}

_LOGIN_STATE: dict[str, Any] = {
    "status": "idle",  # idle | running | completed | error
    "started_at": 0.0,
    "login_url": "",
    "region": DEFAULT_BEDROCK_REGION,
    "profile": DEFAULT_BEDROCK_PROFILE,
    "error": "",
}
_LOGIN_PROC: subprocess.Popen[str] | None = None


def _aws_binary() -> str:
    found = shutil.which("aws")
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "aws",
        Path("/usr/local/bin/aws"),
        Path("/usr/bin/aws"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise RuntimeError(
        "No se encontró AWS CLI v2 (`aws`). Instálalo con: curl -fsSL 'https://awscli.amazonaws.com/v2/install.sh' | bash"
    )


def _aws_env() -> dict[str, str]:
    env = {
        "HOME": str(Path.home()),
        "PATH": f"{Path.home() / '.local' / 'bin'}:{os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin')}",
        "AWS_PAGER": "",
    }
    for passthrough in (
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XDG_RUNTIME_DIR",
        "XDG_SESSION_TYPE",
        "DBUS_SESSION_BUS_ADDRESS",
        "BROWSER",
        "LANG",
        "LC_ALL",
        "AWS_CONFIG_FILE",
        "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_LOGIN_CACHE_DIRECTORY",
    ):
        if passthrough in os.environ:
            env[passthrough] = os.environ[passthrough]
    return env


def normalize_bedrock_region(region: str | None = None) -> str:
    cand = str(region or "").strip().lower()
    if not cand:
        cand = DEFAULT_BEDROCK_REGION.lower()
    if not _REGION_RE.fullmatch(cand):
        raise RuntimeError(f"Región de AWS no válida: «{region}» (ejemplo: eu-north-1, eu-central-1, us-east-1).")
    return cand


def _geo_prefix(region: str) -> str:
    if region.startswith("eu-"):
        return "eu"
    if region.startswith("ap-"):
        return "apac"
    return "us"


def curated_bedrock_models(region: str) -> list[dict[str, Any]]:
    """Catálogo curado de perfiles de inferencia multirregión y modelos principales para la región activa."""
    geo = _geo_prefix(region)
    return [
        {
            "id": f"{geo}.anthropic.claude-sonnet-4-5-20250929-v1:0",
            "label": f"Claude Sonnet 4.5 ({geo.upper()} · Bedrock)",
            "family": "Anthropic Claude",
            "context_length": 200_000,
            "vision_capable": True,
            "thinking_capable": True,
        },
        {
            "id": f"{geo}.anthropic.claude-sonnet-4-20250514-v1:0",
            "label": f"Claude Sonnet 4 ({geo.upper()} · Bedrock)",
            "family": "Anthropic Claude",
            "context_length": 200_000,
            "vision_capable": True,
            "thinking_capable": True,
        },
        {
            "id": f"{geo}.anthropic.claude-3-7-sonnet-20250219-v1:0",
            "label": f"Claude 3.7 Sonnet ({geo.upper()} · Bedrock)",
            "family": "Anthropic Claude",
            "context_length": 200_000,
            "vision_capable": True,
            "thinking_capable": True,
        },
        {
            "id": f"{geo}.anthropic.claude-3-5-haiku-20241022-v1:0",
            "label": f"Claude 3.5 Haiku ({geo.upper()} · Bedrock)",
            "family": "Anthropic Claude",
            "context_length": 200_000,
            "vision_capable": True,
            "thinking_capable": False,
        },
        {
            "id": f"{geo}.amazon.nova-pro-v1:0",
            "label": f"Amazon Nova Pro ({geo.upper()} · Bedrock)",
            "family": "Amazon Nova",
            "context_length": 300_000,
            "vision_capable": True,
            "thinking_capable": False,
        },
        {
            "id": f"{geo}.amazon.nova-lite-v1:0",
            "label": f"Amazon Nova Lite ({geo.upper()} · Bedrock)",
            "family": "Amazon Nova",
            "context_length": 300_000,
            "vision_capable": True,
            "thinking_capable": False,
        },
        {
            "id": f"{geo}.amazon.nova-micro-v1:0",
            "label": f"Amazon Nova Micro ({geo.upper()} · Bedrock)",
            "family": "Amazon Nova",
            "context_length": 128_000,
            "vision_capable": False,
            "thinking_capable": False,
        },
        {
            "id": f"{geo}.meta.llama3-3-70b-instruct-v1:0",
            "label": f"Llama 3.3 70B Instruct ({geo.upper()} · Bedrock)",
            "family": "Meta Llama",
            "context_length": 128_000,
            "vision_capable": False,
            "thinking_capable": False,
        },
        {
            "id": f"{geo}.deepseek.r1-v1:0",
            "label": f"DeepSeek R1 ({geo.upper()} · Bedrock)",
            "family": "DeepSeek",
            "context_length": 128_000,
            "vision_capable": False,
            "thinking_capable": True,
        },
    ]


def _split_inline_region_and_key(raw_key: str, explicit_region: str | None = None) -> tuple[str, str]:
    cleaned = str(raw_key or "").strip()
    m = _REGION_PREFIX_KEY_RE.match(cleaned)
    if m and not (explicit_region and str(explicit_region).strip()):
        return normalize_bedrock_region(m.group(1)), m.group(2).strip()
    return normalize_bedrock_region(explicit_region), cleaned


def _save_session_config(config: dict[str, Any]) -> None:
    BEDROCK_HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
    sealed = _encode_key(json.dumps(config, ensure_ascii=False))
    temporary = CREDENTIALS_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(sealed, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    temporary.replace(CREDENTIALS_FILE)


def _load_session_config() -> dict[str, Any]:
    try:
        raw = json.loads(CREDENTIALS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = None
    if isinstance(raw, dict):
        decoded = _decode_key(raw)
        if decoded:
            try:
                parsed = json.loads(decoded)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                # Compatibilidad con clave plana cifrada + campo region externo
                return {
                    "mode": "api_key",
                    "api_key": decoded,
                    "region": str(raw.get("region") or DEFAULT_BEDROCK_REGION),
                }
    env_key = os.environ.get("AWS_BEARER_TOKEN_BEDROCK", "").strip()
    if env_key:
        return {"mode": "api_key", "api_key": env_key, "region": normalize_bedrock_region(None)}
    return {}


def _parse_iso_epoch(iso_str: str) -> float:
    val = str(iso_str or "").strip()
    if not val:
        return time.time() + 600.0
    try:
        if val.endswith("Z"):
            val = val[:-1] + "+00:00"
        return datetime.fromisoformat(val).timestamp()
    except Exception:
        return time.time() + 600.0


def _export_aws_profile_credentials(profile: str, *, force: bool = False) -> dict[str, str] | None:
    now = time.time()
    with _LOCK:
        if (
            not force
            and _EXPORTED_CREDS_CACHE.get("profile") == profile
            and _EXPORTED_CREDS_CACHE.get("access_key")
            and float(_EXPORTED_CREDS_CACHE.get("expires_epoch") or 0.0) - now > 90.0
        ):
            return {
                "access_key": str(_EXPORTED_CREDS_CACHE["access_key"]),
                "secret_key": str(_EXPORTED_CREDS_CACHE["secret_key"]),
                "session_token": str(_EXPORTED_CREDS_CACHE["session_token"]),
            }
    try:
        aws_bin = _aws_binary()
    except RuntimeError:
        return None
    try:
        completed = subprocess.run(
            [aws_bin, "configure", "export-credentials", "--profile", profile, "--format", "process"],
            capture_output=True,
            text=True,
            timeout=15,
            env=_aws_env(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0 or not completed.stdout.strip():
        return None
    try:
        data = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return None
    access_key = str(data.get("AccessKeyId") or "").strip()
    secret_key = str(data.get("SecretAccessKey") or "").strip()
    session_token = str(data.get("SessionToken") or "").strip()
    if not access_key or not secret_key:
        return None
    expires_epoch = _parse_iso_epoch(str(data.get("Expiration") or ""))
    with _LOCK:
        _EXPORTED_CREDS_CACHE.update(
            profile=profile,
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            expires_epoch=expires_epoch,
        )
    return {"access_key": access_key, "secret_key": secret_key, "session_token": session_token}


def start_bedrock_aws_login(region: str | None = None, *, open_browser: bool = True) -> dict[str, Any]:
    """Inicia `aws login` para autenticar Amazon Bedrock con el correo / cuenta de AWS en el navegador."""
    global _LOGIN_PROC
    resolved_region = normalize_bedrock_region(region)
    profile = DEFAULT_BEDROCK_PROFILE
    aws_bin = _aws_binary()

    # Configurar región del perfil antes de abrir sesión
    subprocess.run(
        [aws_bin, "configure", "set", "region", resolved_region, "--profile", profile],
        capture_output=True,
        text=True,
        timeout=10,
        env=_aws_env(),
        check=False,
    )

    with _LOCK:
        if _LOGIN_PROC is not None and _LOGIN_PROC.poll() is None:
            try:
                _LOGIN_PROC.terminate()
            except Exception:
                pass
        _LOGIN_STATE.update(
            status="running",
            started_at=time.time(),
            login_url="",
            region=resolved_region,
            profile=profile,
            error="",
        )

    url_ready = threading.Event()
    env = _aws_env()
    if not open_browser:
        env["BROWSER"] = "/bin/true"

    try:
        proc = subprocess.Popen(
            [aws_bin, "login", "--region", resolved_region, "--profile", profile],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            env=env,
        )
    except OSError as exc:
        with _LOCK:
            _LOGIN_STATE.update(status="error", error=f"No se pudo lanzar `aws login`: {exc}")
        raise RuntimeError(f"No se pudo iniciar el login de AWS: {exc}") from exc

    with _LOCK:
        _LOGIN_PROC = proc

    def _watch_login() -> None:
        lines: list[str] = []
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                clean = line.strip()
                if clean:
                    lines.append(clean)
                    m = _URL_RE.search(clean)
                    if m:
                        with _LOCK:
                            if not _LOGIN_STATE.get("login_url"):
                                _LOGIN_STATE["login_url"] = m.group(0)
                        url_ready.set()
            rc = proc.wait(timeout=300)
        except Exception as exc:
            with _LOCK:
                _LOGIN_STATE.update(status="error", error=f"Inicio de sesión interrumpido: {exc}")
            url_ready.set()
            return

        if rc == 0:
            _save_session_config({"mode": "aws_login", "profile": profile, "region": resolved_region})
            with _LOCK:
                _EXPORTED_CREDS_CACHE.update(profile="", access_key="", secret_key="", session_token="", expires_epoch=0.0)
                _DISCOVERY_CACHE.update(cache_key="", checked_at=0.0, rows=[])
                _LOGIN_STATE.update(status="completed", error="")
        else:
            tail = " ".join(lines[-3:])[:300] if lines else f"código {rc}"
            with _LOCK:
                _LOGIN_STATE.update(status="error", error=f"No se completó el inicio de sesión en AWS ({tail}).")
        url_ready.set()

    threading.Thread(target=_watch_login, daemon=True, name="mykos-bedrock-aws-login").start()
    url_ready.wait(timeout=2.5)

    with _LOCK:
        state_copy = dict(_LOGIN_STATE)
    if state_copy.get("status") == "error":
        raise RuntimeError(str(state_copy.get("error") or "Error al iniciar `aws login`."))
    return {
        "ok": True,
        "provider": "bedrock_api",
        "status": state_copy.get("status", "running"),
        "region": resolved_region,
        "profile": profile,
        "login_url": state_copy.get("login_url", ""),
        "message": "Se ha abierto el navegador para iniciar sesión con tu correo/cuenta de AWS.",
    }


def get_bedrock_api_key() -> str:
    cfg = _load_session_config()
    if cfg.get("mode") == "api_key":
        return str(cfg.get("api_key") or "").strip()
    return ""


def get_bedrock_region() -> str:
    cfg = _load_session_config()
    raw_region = str(cfg.get("region") or "").strip()
    if raw_region:
        try:
            return normalize_bedrock_region(raw_region)
        except RuntimeError:
            pass
    with _LOCK:
        login_reg = str(_LOGIN_STATE.get("region") or "").strip()
    if login_reg:
        try:
            return normalize_bedrock_region(login_reg)
        except RuntimeError:
            pass
    return normalize_bedrock_region(None)


def _resolve_auth_material(*, explicit_key: str = "", explicit_region: str | None = None) -> dict[str, str]:
    if str(explicit_key or "").strip():
        resolved_region, clean_key = _split_inline_region_and_key(explicit_key, explicit_region)
        return {"mode": "api_key", "api_key": clean_key, "region": resolved_region}

    cfg = _load_session_config()
    region = normalize_bedrock_region(explicit_region or cfg.get("region"))
    mode = str(cfg.get("mode") or "").strip()

    if mode == "aws_login":
        profile = str(cfg.get("profile") or DEFAULT_BEDROCK_PROFILE).strip() or DEFAULT_BEDROCK_PROFILE
        creds = _export_aws_profile_credentials(profile)
        if creds:
            return {"mode": "sigv4", "region": region, "profile": profile, **creds}
        raise RuntimeError(
            f"La sesión de AWS (`{profile}`) ha caducado o requiere volver a iniciar sesión con tu correo en MyKOS."
        )

    if mode == "api_key" and str(cfg.get("api_key") or "").strip():
        return {"mode": "api_key", "api_key": str(cfg["api_key"]).strip(), "region": region}

    # Auto-detección si el usuario ya ejecutó `aws login --profile mykos-bedrock` por terminal
    creds = _export_aws_profile_credentials(DEFAULT_BEDROCK_PROFILE)
    if creds:
        _save_session_config({"mode": "aws_login", "profile": DEFAULT_BEDROCK_PROFILE, "region": region})
        return {"mode": "sigv4", "region": region, "profile": DEFAULT_BEDROCK_PROFILE, **creds}

    raise RuntimeError("MyKOS todavía no tiene una sesión de AWS ni clave de Amazon Bedrock.")


def save_bedrock_api_key(key: str, region: str | None = None) -> None:
    resolved_region, clean_key = _split_inline_region_and_key(key, region)
    if not clean_key:
        raise RuntimeError("Introduce una clave de API de Amazon Bedrock (ABSK…).")
    _save_session_config({"mode": "api_key", "api_key": clean_key, "region": resolved_region})
    with _LOCK:
        _DISCOVERY_CACHE.update(cache_key="", checked_at=0.0, rows=[])
        _LOGIN_STATE.update(status="idle", error="", region=resolved_region)


def clear_bedrock_api_key() -> None:
    global _LOGIN_PROC
    with _LOCK:
        if _LOGIN_PROC is not None and _LOGIN_PROC.poll() is None:
            try:
                _LOGIN_PROC.terminate()
            except Exception:
                pass
        _LOGIN_PROC = None
        _EXPORTED_CREDS_CACHE.update(profile="", access_key="", secret_key="", session_token="", expires_epoch=0.0)
        _DISCOVERY_CACHE.update(cache_key="", checked_at=0.0, rows=[])
        _LOGIN_STATE.update(status="idle", started_at=0.0, login_url="", error="")

    cfg = _load_session_config()
    profile = str(cfg.get("profile") or DEFAULT_BEDROCK_PROFILE).strip()
    try:
        CREDENTIALS_FILE.unlink(missing_ok=True)
    except OSError as exc:
        raise RuntimeError(f"No se pudo eliminar la credencial de Amazon Bedrock: {exc}") from exc

    if cfg.get("mode") == "aws_login" and profile:
        try:
            aws_bin = _aws_binary()
            subprocess.run(
                [aws_bin, "logout", "--profile", profile],
                capture_output=True,
                text=True,
                timeout=10,
                env=_aws_env(),
                check=False,
            )
        except Exception:
            pass


def bedrock_auth_status() -> dict[str, Any]:
    cfg = _load_session_config()
    region = get_bedrock_region()
    with _LOCK:
        login_state = dict(_LOGIN_STATE)
        if login_state.get("status") == "running" and time.time() - float(login_state.get("started_at") or 0.0) > 300.0:
            _LOGIN_STATE.update(status="idle", error="Tiempo de espera agotado para iniciar sesión en AWS.")
            login_state = dict(_LOGIN_STATE)

    mode = str(cfg.get("mode") or "").strip()
    if mode == "aws_login":
        profile = str(cfg.get("profile") or DEFAULT_BEDROCK_PROFILE)
        creds = _export_aws_profile_credentials(profile)
        if creds:
            return {
                "available": True,
                "authenticated": True,
                "mode": "aws_login",
                "region": region,
                "profile": profile,
                "login_status": login_state.get("status", "idle"),
                "login_url": login_state.get("login_url", ""),
                "auth_method": f"Cuenta AWS · Correo ({region})",
                "error": "",
            }
        return {
            "available": True,
            "authenticated": False,
            "mode": "aws_login",
            "region": region,
            "profile": profile,
            "login_status": login_state.get("status", "idle"),
            "login_url": login_state.get("login_url", ""),
            "auth_method": "",
            "error": str(login_state.get("error") or "La sesión de AWS ha caducado; vuelve a iniciar sesión con tu correo."),
        }

    if mode == "api_key" and str(cfg.get("api_key") or "").strip():
        return {
            "available": True,
            "authenticated": True,
            "mode": "api_key",
            "region": region,
            "login_status": login_state.get("status", "idle"),
            "login_url": login_state.get("login_url", ""),
            "auth_method": f"Amazon Bedrock API Key ({region})",
            "error": "",
        }

    # Auto-descubrir sesión `aws login` recién completada
    auto_creds = _export_aws_profile_credentials(DEFAULT_BEDROCK_PROFILE)
    if auto_creds:
        _save_session_config({"mode": "aws_login", "profile": DEFAULT_BEDROCK_PROFILE, "region": region})
        return {
            "available": True,
            "authenticated": True,
            "mode": "aws_login",
            "region": region,
            "profile": DEFAULT_BEDROCK_PROFILE,
            "login_status": "completed",
            "login_url": "",
            "auth_method": f"Cuenta AWS · Correo ({region})",
            "error": "",
        }

    return {
        "available": True,
        "authenticated": False,
        "mode": "",
        "region": region,
        "login_status": login_state.get("status", "idle"),
        "login_url": login_state.get("login_url", ""),
        "auth_method": "",
        "error": str(login_state.get("error") or "Conecta tu cuenta de AWS con tu correo o usa una clave de Bedrock."),
    }


def _control_base_url(region: str) -> str:
    override = os.environ.get("MYKOS_BEDROCK_CONTROL_URL", "").strip()
    if override:
        return override.rstrip("/")
    return f"https://bedrock.{region}.amazonaws.com"


def _runtime_base_url(region: str) -> str:
    override = os.environ.get("MYKOS_BEDROCK_RUNTIME_URL", "").strip()
    if override:
        return override.rstrip("/")
    return f"https://bedrock-runtime.{region}.amazonaws.com"


def _sigv4_sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _build_sigv4_headers(
    url: str,
    *,
    method: str,
    body: bytes,
    region: str,
    access_key: str,
    secret_key: str,
    session_token: str = "",
    content_type: str = "",
) -> dict[str, str]:
    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc
    now = datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")

    # AWS SigV4 (no-S3) codifica cada segmento sobre la ruta ya codificada en wire (%3A -> %253A)
    canonical_uri = urllib.parse.quote(parsed.path or "/", safe="/-_.~")
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    query_pairs.sort(key=lambda kv: (kv[0], kv[1]))
    canonical_querystring = "&".join(
        f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
        for k, v in query_pairs
    )

    payload_hash = hashlib.sha256(body).hexdigest()
    sign_headers: dict[str, str] = {
        "host": host,
        "x-amz-date": amz_date,
    }
    if content_type:
        sign_headers["content-type"] = content_type
    if session_token:
        sign_headers["x-amz-security-token"] = session_token

    sorted_keys = sorted(sign_headers.keys())
    canonical_headers = "".join(f"{k}:{sign_headers[k].strip()}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)
    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            canonical_querystring,
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )

    credential_scope = f"{date_stamp}/{region}/bedrock/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    k_date = _sigv4_sign(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _sigv4_sign(k_date, region)
    k_service = _sigv4_sign(k_region, "bedrock")
    k_signing = _sigv4_sign(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    out_headers = {
        "Accept": "application/json",
        "User-Agent": "MyKOS-Gateway/2.1",
        "X-Amz-Date": amz_date,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
    if content_type:
        out_headers["Content-Type"] = content_type
    if session_token:
        out_headers["X-Amz-Security-Token"] = session_token
    return out_headers


def _friendly_bedrock_error(code: int, detail: str, region: str) -> str:
    low = detail.casefold()
    if code in (401, 403) and any(
        tok in low
        for tok in (
            "unrecognizedclient",
            "invalidsignature",
            "invalid api key",
            "security token included in the request is invalid",
            "expiredtoken",
            "token has expired",
        )
    ):
        return (
            f"Amazon Bedrock rechazó o consideró caducada la credencial en {region} (HTTP {code}). "
            "Vuelve a iniciar sesión con tu correo de AWS o renueva tu clave."
        )
    if code == 403 and "accessdenied" in low:
        return (
            f"Acceso denegado en Amazon Bedrock ({region}): comprueba que el modelo esté habilitado en tu proyecto de AWS "
            f"y que tu cuenta tenga permisos sobre Bedrock. Detalle: {detail[:280]}"
        )
    if code == 400 and ("on-demand throughput" in low or "inference profile" in low):
        return (
            f"Este modelo de Bedrock requiere invocarse mediante un perfil de inferencia multirregión "
            f"(ej. {_geo_prefix(region)}.anthropic... o {_geo_prefix(region)}.amazon...). Detalle: {detail[:260]}"
        )
    if code == 429 or "throttling" in low or "too many requests" in low:
        return f"Límite de cuota o peticiones alcanzado en Amazon Bedrock ({region}): {detail[:260]}"
    return f"Amazon Bedrock rechazó la solicitud en {region} (HTTP {code}): {detail[:360]}"


def _http_json(
    url: str,
    *,
    auth: dict[str, str],
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: int = 45,
) -> dict[str, Any]:
    region = auth["region"]
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
    content_type = "application/json" if payload is not None else ""

    if auth.get("mode") == "sigv4":
        headers = _build_sigv4_headers(
            url,
            method=method,
            body=body,
            region=region,
            access_key=auth["access_key"],
            secret_key=auth["secret_key"],
            session_token=auth.get("session_token", ""),
            content_type=content_type,
        )
    else:
        headers = {
            "Authorization": f"Bearer {auth['api_key']}",
            "Accept": "application/json",
            "User-Agent": "MyKOS-Gateway/2.1",
        }
        if content_type:
            headers["Content-Type"] = content_type

    req = urllib.request.Request(url, data=body if payload is not None else None, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:600]
        err = RuntimeError(_friendly_bedrock_error(exc.code, detail, region))
        setattr(err, "http_code", exc.code)
        setattr(err, "raw_detail", detail)
        raise err from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"No se pudo conectar con Amazon Bedrock ({region}): {exc}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("Amazon Bedrock devolvió un formato inesperado.")
    return parsed


def is_bedrock_chat_model(row: dict[str, Any]) -> bool:
    if not isinstance(row, dict):
        return False
    model_id = str(row.get("id") or "").strip()
    if not model_id:
        return False
    low = model_id.casefold()
    if any(marker in low for marker in _NON_CHAT_BEDROCK_MARKERS):
        return False
    out_mods = row.get("output_modalities")
    if isinstance(out_mods, list) and out_mods:
        if "TEXT" not in {str(m).upper() for m in out_mods}:
            return False
    return True


def _infer_metadata(model_id: str, raw_name: str = "", provider_name: str = "", input_mods: list[str] | None = None) -> dict[str, Any]:
    low = model_id.casefold()
    mods = {str(m).upper() for m in (input_mods or [])}
    vision = "IMAGE" in mods or any(
        k in low
        for k in (
            "claude-3",
            "claude-4",
            "claude-sonnet",
            "claude-opus",
            "nova-pro",
            "nova-lite",
            "nova-premier",
            "pixtral",
            "llama3-2-11b",
            "llama3-2-90b",
            "llama4",
        )
    )
    thinking = any(
        k in low
        for k in (
            "claude-3-7",
            "claude-4",
            "claude-sonnet-4",
            "claude-opus-4",
            "claude-fable",
            "deepseek.r1",
            "deepseek-r1",
            "qwen3",
            "gpt-oss",
            "ergo",
        )
    )
    if "anthropic" in low or "claude" in low:
        family = "Anthropic Claude"
        ctx = 200_000
    elif "nova" in low:
        family = "Amazon Nova"
        ctx = 300_000 if ("pro" in low or "lite" in low or "premier" in low) else 128_000
    elif "deepseek" in low:
        family = "DeepSeek"
        ctx = 128_000
    elif "llama" in low:
        family = "Meta Llama"
        ctx = 128_000
    elif "mistral" in low or "pixtral" in low or "codestral" in low:
        family = "Mistral AI"
        ctx = 128_000
    elif "qwen" in low:
        family = "Qwen"
        ctx = 128_000
    elif "openai" in low:
        family = "OpenAI (Bedrock)"
        ctx = 128_000
    else:
        family = provider_name or "Amazon Bedrock"
        ctx = 128_000

    prefix_tag = ""
    for geo in ("eu.", "us.", "apac.", "global."):
        if low.startswith(geo):
            prefix_tag = f" ({geo.rstrip('.').upper()})"
            break
    clean_label = str(raw_name or model_id).strip()
    if prefix_tag and prefix_tag.lower() not in clean_label.lower():
        clean_label = f"{clean_label}{prefix_tag}"
    return {
        "id": model_id,
        "label": clean_label,
        "family": family,
        "context_length": ctx,
        "vision_capable": vision,
        "thinking_capable": thinking,
    }


def _discover_bedrock_models(auth: dict[str, str]) -> list[dict[str, Any]]:
    region = auth["region"]
    base = _control_base_url(region)
    discovered: list[dict[str, Any]] = []
    seen: set[str] = set()
    list_permission_restricted = False

    # 1. Perfiles de inferencia multirregión activos
    try:
        prof_data = _http_json(f"{base}/inference-profiles?maxResults=200", auth=auth, timeout=15)
        summaries = prof_data.get("inferenceProfileSummaries") if isinstance(prof_data.get("inferenceProfileSummaries"), list) else []
        for item in summaries:
            if not isinstance(item, dict):
                continue
            if str(item.get("status") or "ACTIVE").upper() != "ACTIVE":
                continue
            pid = str(item.get("inferenceProfileId") or "").strip()
            if not pid or pid in seen:
                continue
            pname = str(item.get("inferenceProfileName") or pid).strip()
            meta = _infer_metadata(pid, raw_name=pname)
            if not is_bedrock_chat_model(meta):
                continue
            seen.add(pid)
            discovered.append(meta)
    except RuntimeError as exc:
        code = getattr(exc, "http_code", 0)
        raw_detail = str(getattr(exc, "raw_detail", "") or str(exc)).casefold()
        if code in (401, 403) and "not authorized to perform" not in raw_detail and "accessdenied" not in raw_detail:
            raise
        if code == 403 and ("not authorized to perform" in raw_detail or "accessdenied" in raw_detail):
            list_permission_restricted = True

    # 2. Modelos base ON_DEMAND en la región
    try:
        fm_data = _http_json(f"{base}/foundation-models?byOutputModality=TEXT", auth=auth, timeout=15)
        summaries = fm_data.get("modelSummaries") if isinstance(fm_data.get("modelSummaries"), list) else []
        for item in summaries:
            if not isinstance(item, dict):
                continue
            lifecycle = item.get("modelLifecycle") if isinstance(item.get("modelLifecycle"), dict) else {}
            if str(lifecycle.get("status") or "ACTIVE").upper() != "ACTIVE":
                continue
            inference_types = [str(t).upper() for t in (item.get("inferenceTypesSupported") or [])]
            if inference_types and "ON_DEMAND" not in inference_types:
                continue
            mid = str(item.get("modelId") or "").strip()
            if not mid or mid in seen:
                continue
            mname = str(item.get("modelName") or mid).strip()
            prov = str(item.get("providerName") or "").strip()
            in_mods = item.get("inputModalities") if isinstance(item.get("inputModalities"), list) else []
            out_mods = item.get("outputModalities") if isinstance(item.get("outputModalities"), list) else ["TEXT"]
            meta = _infer_metadata(mid, raw_name=mname, provider_name=prov, input_mods=in_mods)
            meta["output_modalities"] = out_mods
            if not is_bedrock_chat_model(meta):
                continue
            seen.add(mid)
            discovered.append(meta)
    except RuntimeError as exc:
        code = getattr(exc, "http_code", 0)
        raw_detail = str(getattr(exc, "raw_detail", "") or str(exc)).casefold()
        if code in (401, 403) and "not authorized to perform" not in raw_detail and "accessdenied" not in raw_detail:
            raise
        if code == 403 and ("not authorized to perform" in raw_detail or "accessdenied" in raw_detail):
            list_permission_restricted = True
        elif not discovered:
            raise

    for cur in curated_bedrock_models(region):
        if cur["id"] not in seen:
            seen.add(cur["id"])
            discovered.append(dict(cur))

    if not discovered and list_permission_restricted:
        return curated_bedrock_models(region)
    return discovered


def _auth_cache_key(auth: dict[str, str]) -> str:
    ident = auth.get("access_key") or auth.get("api_key") or ""
    return hashlib.sha256(f"{auth.get('mode')}:{auth.get('region')}:{ident}".encode("utf-8")).hexdigest()


def validate_bedrock_api_key(key: str, region: str | None = None) -> list[dict[str, Any]]:
    auth = _resolve_auth_material(explicit_key=key, explicit_region=region)
    rows = _discover_bedrock_models(auth)
    if not rows:
        raise RuntimeError(
            f"Amazon Bedrock aceptó la conexión en {auth['region']}, pero no devolvió modelos disponibles."
        )
    with _LOCK:
        _DISCOVERY_CACHE.update(cache_key=_auth_cache_key(auth), checked_at=time.monotonic(), rows=list(rows))
    return rows


def bedrock_models(*, force: bool = False) -> list[dict[str, Any]]:
    auth = _resolve_auth_material()
    cid = _auth_cache_key(auth)
    now = time.monotonic()
    with _LOCK:
        if (
            not force
            and _DISCOVERY_CACHE.get("cache_key") == cid
            and _DISCOVERY_CACHE.get("rows")
            and now - float(_DISCOVERY_CACHE.get("checked_at", 0.0)) < _CACHE_TTL_SECONDS
        ):
            return list(_DISCOVERY_CACHE["rows"])
    rows = _discover_bedrock_models(auth)
    with _LOCK:
        _DISCOVERY_CACHE.update(cache_key=cid, checked_at=now, rows=list(rows))
    return rows


def _to_converse_payload(
    messages: list[dict[str, Any]],
    *,
    max_tokens: int,
    temperature: float,
) -> dict[str, Any]:
    system_blocks: list[dict[str, str]] = []
    converse_msgs: list[dict[str, Any]] = []

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().casefold()
        raw_content = msg.get("content", "")
        if role == "system":
            text = str(raw_content or "").strip()
            if text:
                system_blocks.append({"text": text})
            continue
        conv_role = "assistant" if role == "assistant" else "user"
        blocks: list[dict[str, Any]] = []
        if isinstance(raw_content, list):
            for part in raw_content:
                if isinstance(part, dict):
                    ptype = str(part.get("type") or "").casefold()
                    if ptype == "text":
                        txt = str(part.get("text") or "").strip()
                        if txt:
                            blocks.append({"text": txt})
                    elif ptype == "image_url":
                        url = str((part.get("image_url") or {}).get("url") or "").strip()
                        if url.startswith("data:image/") and ";base64," in url:
                            header, b64_data = url.split(";base64,", 1)
                            mime = header.removeprefix("data:image/").split(";")[0].lower()
                            fmt = "jpeg" if mime in {"jpg", "jpeg"} else (mime if mime in {"png", "webp", "gif"} else "png")
                            if b64_data.strip():
                                blocks.append({"image": {"format": fmt, "source": {"bytes": b64_data.strip()}}})
                elif part is not None:
                    txt = str(part).strip()
                    if txt:
                        blocks.append({"text": txt})
        else:
            txt = "" if raw_content is None else str(raw_content).strip()
            if txt:
                blocks.append({"text": txt})

        if not blocks:
            continue
        if converse_msgs and converse_msgs[-1]["role"] == conv_role:
            converse_msgs[-1]["content"].extend(blocks)
        elif not converse_msgs and conv_role == "assistant":
            converse_msgs.append({"role": "user", "content": [{"text": "Continúa."}]})
            converse_msgs.append({"role": "assistant", "content": blocks})
        else:
            converse_msgs.append({"role": conv_role, "content": blocks})

    if not converse_msgs:
        converse_msgs = [{"role": "user", "content": [{"text": "Hola"}]}]
    while len(converse_msgs) > 1 and converse_msgs[-1]["role"] == "assistant":
        converse_msgs.pop()

    payload: dict[str, Any] = {
        "messages": converse_msgs,
        "inferenceConfig": {
            "maxTokens": max(1, min(8192, int(max_tokens))),
            "temperature": max(0.0, min(1.0, float(temperature))),
        },
    }
    if system_blocks:
        payload["system"] = system_blocks
    return payload


def _extract_converse_text(result: dict[str, Any]) -> str:
    output = result.get("output") if isinstance(result.get("output"), dict) else {}
    message = output.get("message") if isinstance(output.get("message"), dict) else {}
    content_blocks = message.get("content") if isinstance(message.get("content"), list) else []
    texts: list[str] = []
    for block in content_blocks:
        if not isinstance(block, dict):
            continue
        if isinstance(block.get("text"), str) and block["text"].strip():
            texts.append(block["text"])
    return "\n".join(texts).strip()


def _openai_compat_completion(
    runtime_base: str,
    *,
    auth: dict[str, str],
    model_id: str,
    messages: list[dict[str, Any]],
    max_tokens: int,
    temperature: float,
    timeout: int,
) -> str:
    result = _http_json(
        f"{runtime_base}/openai/v1/chat/completions",
        auth=auth,
        method="POST",
        payload={
            "model": model_id,
            "messages": messages,
            "max_tokens": max(1, min(8192, int(max_tokens))),
            "temperature": max(0.0, min(1.5, float(temperature))),
            "stream": False,
        },
        timeout=timeout,
    )
    choices = result.get("choices") if isinstance(result.get("choices"), list) else []
    first = choices[0] if choices and isinstance(choices[0], dict) else {}
    msg = first.get("message") if isinstance(first.get("message"), dict) else {}
    raw_content = msg.get("content")
    if raw_content is None:
        text = ""
    elif isinstance(raw_content, list):
        text = "".join(
            str(p.get("text") or "") if isinstance(p, dict) else str(p or "")
            for p in raw_content
        )
    else:
        text = str(raw_content)
    return text.strip()


def bedrock_chat_completion(
    model: str,
    messages: list[dict[str, Any]],
    *,
    max_tokens: int = 4096,
    temperature: float = 0.2,
    timeout: int = 180,
) -> str:
    auth = _resolve_auth_material()
    region = auth["region"]
    model_id = str(model or "").strip()
    if model_id.startswith("bedrock/"):
        model_id = model_id.removeprefix("bedrock/")
    if not model_id:
        raise RuntimeError("Debes seleccionar un modelo válido de Amazon Bedrock.")

    runtime_base = _runtime_base_url(region)
    low_id = model_id.casefold()
    prefer_openai_compat = low_id.startswith(("openai.", "us.openai.", "eu.openai."))

    if prefer_openai_compat:
        text = _openai_compat_completion(
            runtime_base,
            auth=auth,
            model_id=model_id,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            timeout=timeout,
        )
        if not text:
            raise RuntimeError("Amazon Bedrock no devolvió texto de respuesta.")
        return text

    encoded_model = urllib.parse.quote(model_id, safe="")
    converse_payload = _to_converse_payload(messages, max_tokens=max_tokens, temperature=temperature)
    try:
        result = _http_json(
            f"{runtime_base}/model/{encoded_model}/converse",
            auth=auth,
            method="POST",
            payload=converse_payload,
            timeout=timeout,
        )
        text = _extract_converse_text(result)
    except RuntimeError as exc:
        code = getattr(exc, "http_code", 0)
        raw_detail = str(getattr(exc, "raw_detail", "") or "").casefold()
        if code in (400, 404) and ("converse" in raw_detail or "unknownoperation" in raw_detail or "openai." in low_id):
            text = _openai_compat_completion(
                runtime_base,
                auth=auth,
                model_id=model_id,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                timeout=timeout,
            )
        else:
            raise
    if not text:
        raise RuntimeError("Amazon Bedrock no devolvió texto de respuesta.")
    return text

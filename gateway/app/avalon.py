"""
Módulo de integración con Avalon CUDA para MyKOS.
Conecta con el motor local Avalon (llama-server CUDA con caché LRU de expertos MoE y arena O_DIRECT)
en http://127.0.0.1:18081 (API OpenAI /v1/chat/completions, /v1/models y /health).
"""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from typing import Any

logger = logging.getLogger("mykos.avalon")

AVALON_URL = os.environ.get("MYKOS_AVALON_URL", "http://127.0.0.1:18081").rstrip("/")
AVALON_TIMEOUT_SECONDS = int(os.environ.get("MYKOS_AVALON_TIMEOUT", "600"))


def avalon_request(path: str, payload: dict[str, Any] | None = None, timeout: int = 5) -> dict[str, Any]:
    """Realiza una petición HTTP al servidor local de Avalon."""
    url = f"{AVALON_URL}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            body = response.read().decode("utf-8")
            return json.loads(body) if body else {}
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        raise RuntimeError(f"Avalon no responde en {AVALON_URL}: {err}") from err


def avalon_status() -> dict[str, Any]:
    """Comprueba si el servidor local de Avalon está en línea y qué modelo tiene cargado."""
    try:
        data = avalon_request("/health", timeout=1)
        health_status = str(data.get("status") or "").strip()
        if health_status in {"ok", "loading model"}:
            models_list: list[dict[str, Any]] = []
            loaded_id = ""
            try:
                models_data = avalon_request("/v1/models", timeout=2)
                raw_list = models_data.get("data", [])
                if isinstance(raw_list, list):
                    models_list = [m for m in raw_list if isinstance(m, dict)]
                    for item in models_list:
                        st = item.get("status") if isinstance(item.get("status"), dict) else {}
                        if st.get("value") == "loaded":
                            loaded_id = str(item.get("id") or "")
                            break
                    if not loaded_id and models_list:
                        first_st = models_list[0].get("status") if isinstance(models_list[0].get("status"), dict) else {}
                        if not first_st or (first_st.get("value") not in {"unloaded", "failed"} and not first_st.get("failed")):
                            loaded_id = str(models_list[0].get("id") or "")
            except Exception:
                pass
            return {"online": True, "loaded_model": loaded_id, "status": health_status, "models": models_list}
    except Exception:
        pass
    return {"online": False, "loaded_model": "", "status": "offline", "models": []}


def _avalon_catalog_entry(model_key: str, info: dict[str, Any], active: bool) -> dict[str, Any]:
    """Construye una entrada homogénea del catálogo de Avalon."""
    param_size = str(info.get("parameter_size") or "")
    short_tag = param_size.split(" ", 1)[0] if param_size else model_key
    return {
        "name": f"avalon/{model_key}",
        "label": str(info.get("label") or f"Avalon · {model_key}"),
        "provider": "avalon",
        "provider_label": "Avalon · GPU CUDA",
        "size": int(info.get("size") or 0),
        "parameter_size": param_size,
        "family": str(info.get("family") or "Avalon CUDA MoE"),
        "quantization": str(info.get("quantization") or ""),
        "modified_at": "",
        "capabilities": list(info.get("capabilities") or ["chat", "completion", "thinking", "tools"]),
        "chat_capable": True,
        "vision_capable": bool(info.get("vision_capable", False)),
        "thinking_capable": bool(info.get("thinking_capable", True)),
        "tools_capable": bool(info.get("tools_capable", True)),
        "context_length": int(info.get("context_length") or 131072),
        "remote": False,
        "remote_host": "",
        "benchmark_capable": True,
        "engine": f"Avalon {short_tag} (En línea)" if active else f"Avalon {short_tag} (Local en reposo)",
        "status": "online" if active else "standby",
    }


def avalon_model_catalog() -> list[dict[str, Any]]:
    """Devuelve los modelos activos de Avalon para el catálogo /api/models de MyKOS."""
    status = avalon_status()
    if not status["online"]:
        return []

    loaded = str(status.get("loaded_model") or "").strip()
    if loaded.startswith("avalon/"):
        loaded = loaded[len("avalon/"):]

    catalog: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for item in status.get("models") or []:
        st = item.get("status") if isinstance(item.get("status"), dict) else {}
        if st.get("failed") or str(st.get("value") or "").lower() == "failed":
            continue
        raw_id = str(item.get("id") or "").strip()
        clean_id = raw_id[len("avalon/"):] if raw_id.startswith("avalon/") else raw_id
        if not clean_id or clean_id in seen_keys:
            continue
        arch = item.get("architecture") if isinstance(item.get("architecture"), dict) else {}
        input_mods = [str(x).lower() for x in (arch.get("input_modalities") or [])]
        meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
        vision = (
            "image" in input_mods
            or "vision" in clean_id.lower()
            or bool(meta.get("has_vision"))
            or "mmproj" in json.dumps(item).lower()
        )
        caps = ["chat", "completion", "thinking", "tools"] + (["vision"] if vision else [])
        ctx = int(meta.get("n_ctx_train") or meta.get("n_ctx") or item.get("context_length") or 131072)
        active = bool(not loaded or loaded == clean_id)
        catalog.append(
            _avalon_catalog_entry(
                clean_id,
                {
                    "label": f"Avalon · {clean_id}",
                    "parameter_size": str(meta.get("n_params_label") or ""),
                    "family": "Avalon CUDA MoE",
                    "quantization": str(meta.get("ftype") or ""),
                    "context_length": ctx,
                    "capabilities": caps,
                    "vision_capable": vision,
                    "thinking_capable": True,
                    "tools_capable": True,
                    "size": int(meta.get("size") or 0),
                },
                active,
            )
        )
        seen_keys.add(clean_id)

    return catalog


def avalon_chat_request(
    messages: list[dict[str, Any]],
    generation: dict[str, Any],
    tool_schemas: list[dict[str, Any]] | None = None,
    model_name: str = "",
    gateway_requester: Any = None,
) -> dict[str, Any]:
    """Envía la petición de chat a Avalon y devuelve la respuesta OpenAI-compatible."""
    options = generation.get("options") if isinstance(generation, dict) else {}
    options = options if isinstance(options, dict) else {}

    clean_model = model_name
    if clean_model.startswith("avalon/"):
        clean_model = clean_model[len("avalon/"):]

    raw_temp = options.get("temperature")

    payload: dict[str, Any] = {
        "model": clean_model,
        "messages": [
            {
                key: value
                for key, value in item.items()
                if key in {"role", "content", "images", "tool_calls", "tool_call_id"}
            }
            for item in messages
        ],
        "stream": False,
        "max_tokens": int(options.get("num_predict", 2048) or 2048),
        "temperature": float(raw_temp) if raw_temp is not None else 0.5,
    }

    effort = str(generation.get("effort", "")).strip().casefold()
    if effort == "off":
        payload["reasoning_effort"] = "none"
    elif effort in {"low", "medium", "high"}:
        payload["reasoning_effort"] = effort

    if tool_schemas:
        payload["tools"] = tool_schemas
        payload["tool_choice"] = "auto"

    if gateway_requester is not None:
        return gateway_requester("avalon", payload)

    return avalon_request("/v1/chat/completions", payload, timeout=AVALON_TIMEOUT_SECONDS)

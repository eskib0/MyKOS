"""Descubrimiento y lectura bajo demanda de Skills de MyKOS (~/.mykos/skills/*/SKILL.md).

Carga progresiva: solo se inyecta nombre + descripción corta en el índice y el cuerpo
completo de SKILL.md se lee bajo demanda cuando la tarea lo requiere.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from .base import ToolError

_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
_MAX_SKILL_BYTES = 128 * 1024
_MAX_INDEX_SKILLS = 30
_MAX_DESC_CHARS = 220


def skills_root_dir() -> Path:
    custom = os.environ.get("MYKOS_SKILLS_DIR", "").strip()
    if custom:
        return Path(custom).expanduser().resolve()
    return (Path.home() / ".mykos" / "skills").resolve()


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Extrae name y description del frontmatter YAML sin depender de PyYAML."""
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    end_idx = None
    for idx in range(1, min(len(lines), 80)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text

    meta: dict[str, str] = {}
    for line in lines[1:end_idx]:
        if ":" not in line or line.startswith((" ", "\t")):
            continue
        key, raw_val = line.split(":", 1)
        key = key.strip().lower()
        if key in {"name", "description"}:
            val = raw_val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
                val = val[1:-1]
            meta[key] = val.strip()
    body = "\n".join(lines[end_idx + 1 :]).strip()
    return meta, body


def discover_skills(root: Path | None = None) -> list[dict[str, str]]:
    """Escanea ~/.mykos/skills/*/SKILL.md en caliente (sin necesidad de reiniciar MyKOS)."""
    base = (root or skills_root_dir()).resolve()
    if not base.is_dir():
        return []

    found: list[dict[str, str]] = []
    seen_names: set[str] = set()
    try:
        entries = sorted(base.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []

    for entry in entries:
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        skill_file = entry / "SKILL.md"
        if not skill_file.is_file():
            continue
        try:
            resolved = skill_file.resolve()
            resolved.relative_to(base)
            if resolved.stat().st_size > _MAX_SKILL_BYTES:
                continue
            raw = resolved.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue

        meta, _ = _parse_frontmatter(raw)
        name = meta.get("name") or entry.name
        if not _SKILL_NAME_RE.match(name):
            name = entry.name
        if not _SKILL_NAME_RE.match(name) or name.lower() in seen_names:
            continue
        seen_names.add(name.lower())

        desc = meta.get("description", "").strip()
        if len(desc) > _MAX_DESC_CHARS:
            desc = desc[: _MAX_DESC_CHARS - 1].rstrip() + "…"
        found.append(
            {
                "name": name,
                "folder": entry.name,
                "description": desc or f"Skill local {name}.",
                "path": str(resolved),
            }
        )
    return found


def format_skills_index(root: Path | None = None) -> str:
    """Construye un bloque ultracompacto de skills disponibles bajo demanda."""
    skills = discover_skills(root=root)
    if not skills:
        return ""
    lines = [
        "## Skills locales disponibles bajo demanda (`read_skill`)",
        "Si la petición encaja con una de estas skills, llama primero a `read_skill(name)` para cargar sus instrucciones antes de actuar:",
    ]
    for sk in skills[:_MAX_INDEX_SKILLS]:
        lines.append(f"- `{sk['name']}`: {sk['description']}")
    if len(skills) > _MAX_INDEX_SKILLS:
        lines.append(f"- ... (+{len(skills) - _MAX_INDEX_SKILLS} skills más; usa `list_skills`)")
    return "\n".join(lines)


def _list_skills(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    skills = discover_skills()
    return {
        "ok": True,
        "skills_dir": str(skills_root_dir()),
        "count": len(skills),
        "skills": [
            {"name": s["name"], "description": s["description"]}
            for s in skills
        ],
    }


def _read_skill(arguments: dict[str, Any]) -> dict[str, Any]:
    raw_name = str(arguments.get("name", "")).strip()
    if not raw_name:
        raise ToolError("Indica el nombre de la skill que quieres leer (ej: 'cortex-higiene').")
    if not _SKILL_NAME_RE.match(raw_name) or ".." in raw_name or "/" in raw_name or "\\" in raw_name:
        raise ToolError(f"Nombre de skill no válido: '{raw_name}'.")

    base = skills_root_dir()
    skills = discover_skills(root=base)
    match = next(
        (s for s in skills if s["name"].lower() == raw_name.lower() or s["folder"].lower() == raw_name.lower()),
        None,
    )
    if match is None:
        avail = ", ".join(s["name"] for s in skills) or "(ninguna)"
        raise ToolError(f"No existe la skill '{raw_name}'. Disponibles: {avail}.")

    skill_path = Path(match["path"]).resolve()
    try:
        skill_path.relative_to(base)
    except ValueError as err:
        raise ToolError("Ruta de skill fuera del directorio autorizado.") from err

    try:
        content = skill_path.read_text(encoding="utf-8", errors="replace")
    except OSError as err:
        raise ToolError(f"No se pudo leer la skill '{match['name']}': {err}") from err

    return {
        "ok": True,
        "name": match["name"],
        "description": match["description"],
        "path": str(skill_path),
        "content": content,
    }

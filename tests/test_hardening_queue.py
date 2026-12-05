"""Pruebas de regresión para la cola de hardening P2-A, P2-B y P3-A."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTTP_HELPERS_JS = ROOT / "gateway" / "app" / "gateway-plugin" / "mykos-ui" / "http-helpers.js"
PERMISSIONS_JS = ROOT / "gateway" / "app" / "gateway-plugin" / "mykos-ui" / "permissions.js"
SERVER_PY = ROOT / "gateway" / "app" / "server.py"


class TestHardeningQueue(unittest.TestCase):
    def test_control_audit_rotates_and_enforces_0600(self) -> None:
        """P2-A + P2-B: controlAudit rota a .1 al superar el límite y usa permisos 0600."""
        with tempfile.TemporaryDirectory(prefix="mykos_audit_test_") as tmp:
            journal = Path(tmp) / "sub" / "control-journal.jsonl"
            script = (
                f"import {{ controlAudit }} from {json.dumps(HTTP_HELPERS_JS.as_uri())};"
                f"const f = {json.dumps(str(journal))};"
                "for (let i = 0; i < 6; i++) controlAudit(f, { idx: i, pad: 'x'.repeat(80) }, 220);"
            )
            proc = subprocess.run(
                ["node", "--input-type=module", "-e", script],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            rotated = Path(f"{journal}.1")
            self.assertTrue(journal.is_file(), "Debe existir el journal activo")
            self.assertTrue(rotated.is_file(), "Debe generarse control-journal.jsonl.1 al rotar")
            for path in (journal, rotated):
                lines = [ln for ln in path.read_text("utf-8").splitlines() if ln.strip()]
                self.assertGreater(len(lines), 0)
                for ln in lines:
                    self.assertIsInstance(json.loads(ln), dict)
                if os.name == "posix":
                    mode = stat.S_IMODE(path.stat().st_mode)
                    self.assertEqual(mode, 0o600, f"Permisos esperados 0600 en {path}, obtenido {oct(mode)}")

    def _run_audit_writes(self, journal: Path, count: int, max_bytes: int) -> list[int]:
        """Escribe `count` entradas y devuelve los idx conservados (activo + rotados), de antiguo a nuevo."""
        script = (
            f"import {{ controlAudit }} from {json.dumps(HTTP_HELPERS_JS.as_uri())};"
            f"const f = {json.dumps(str(journal))};"
            f"for (let i = 0; i < {count}; i++) controlAudit(f, {{ idx: i, pad: 'x'.repeat(80) }}, {max_bytes});"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        kept: list[int] = []
        # .5 (más antiguo) ... .1 (más reciente) y por último el activo
        for suffix in (".5", ".4", ".3", ".2", ".1", ""):
            path = Path(f"{journal}{suffix}")
            if not path.is_file():
                continue
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, f"permisos de {path}")
            kept.extend(json.loads(ln)["idx"] for ln in path.read_text("utf-8").splitlines() if ln.strip())
        return kept

    def test_control_audit_rotation_does_not_lose_entries_within_capacity(self) -> None:
        """Regresión: la rotación no debe pisar generaciones previas (antes .1 se sobrescribía y se perdía auditoría)."""
        with tempfile.TemporaryDirectory(prefix="mykos_audit_keep_") as tmp:
            journal = Path(tmp) / "control-journal.jsonl"
            kept = self._run_audit_writes(journal, count=20, max_bytes=500)
            self.assertEqual(kept, list(range(20)), "Con capacidad de sobra no puede perderse ninguna entrada, ni cambiar el orden")
            self.assertTrue(Path(f"{journal}.2").is_file(), "Debe existir más de una generación rotada")

    def test_control_audit_rotation_drops_only_oldest_generation(self) -> None:
        """Al rebasar la capacidad solo se descarta lo más antiguo: lo conservado es un sufijo contiguo y ordenado."""
        with tempfile.TemporaryDirectory(prefix="mykos_audit_cap_") as tmp:
            journal = Path(tmp) / "control-journal.jsonl"
            total = 80
            kept = self._run_audit_writes(journal, count=total, max_bytes=500)
            self.assertFalse(Path(f"{journal}.6").exists(), "No debe haber más de 5 generaciones rotadas")
            self.assertEqual(kept[-1], total - 1, "La última entrada siempre se conserva")
            self.assertEqual(kept, list(range(kept[0], total)), "Debe conservarse un sufijo contiguo, sin huecos intermedios")
            self.assertLess(kept[0], total - 20, "Debe retenerse bastante más que la generación activa y .1")

    def test_approval_ttl_aligned_between_js_and_python(self) -> None:
        """P3-A: APPROVAL_TTL_MS (JS) y APPROVAL_TTL_SECONDS (Python) deben coincidir."""
        js_src = PERMISSIONS_JS.read_text("utf-8")
        py_src = SERVER_PY.read_text("utf-8")
        js_match = re.search(r"APPROVAL_TTL_MS\s*=\s*(\d+)\s*\*\s*60\s*\*\s*1000", js_src)
        py_match = re.search(r"APPROVAL_TTL_SECONDS\s*=\s*(\d+)\s*\*\s*60", py_src)
        self.assertIsNotNone(js_match, "No se encontró APPROVAL_TTL_MS en permissions.js")
        self.assertIsNotNone(py_match, "No se encontró APPROVAL_TTL_SECONDS en server.py")
        assert js_match is not None and py_match is not None
        self.assertEqual(int(js_match.group(1)), int(py_match.group(1)))
        self.assertEqual(int(py_match.group(1)), 10)

    def test_tool_call_parser_recovers_tool_name_in_kind(self) -> None:
        """Modelos como Mistral a veces ponen el nombre de la herramienta en `kind`."""
        import sys
        app_dir = str(ROOT / "gateway" / "app")
        if app_dir not in sys.path:
            sys.path.insert(0, app_dir)
        from core.runners import parse_gemini_response

        raw_both = json.dumps({
            "kind": "swarm_read_board",
            "content": "",
            "tool_name": "swarm_read_board",
            "arguments": {"since_seq": 15, "limit": 10},
        })
        parsed = parse_gemini_response(raw_both)
        self.assertEqual(parsed["kind"], "tool_call")
        self.assertEqual(parsed["tool_name"], "swarm_read_board")
        self.assertEqual(parsed["arguments"], {"since_seq": 15, "limit": 10})

        raw_kind_only = json.dumps({
            "kind": "swarm_read_board",
            "arguments": {"limit": 5},
        })
        parsed2 = parse_gemini_response(raw_kind_only)
        self.assertEqual(parsed2["kind"], "tool_call")
        self.assertEqual(parsed2["tool_name"], "swarm_read_board")
        self.assertEqual(parsed2["arguments"], {"limit": 5})

        raw_unknown = json.dumps({"kind": "not_a_tool", "content": "Hola"})
        parsed3 = parse_gemini_response(raw_unknown)
        self.assertEqual(parsed3, {"kind": "answer", "content": "Hola"})

    def test_local_permissions_parity_between_js_and_python(self) -> None:
        """JS (permissions.js) y Python (permissions.py) deben coincidir en allowedModes y proteger solo el núcleo MyKOS."""
        import sys
        app_dir = str(ROOT / "gateway" / "app")
        if app_dir not in sys.path:
            sys.path.insert(0, app_dir)
        import permissions as py_perms

        cases = [
            ("write_project_file", {"kind": "write_file", "root": "mykos", "path": "server.py"}, ["once"]),
            ("edit_project_file", {"kind": "edit_file", "root": "mykos", "path": "gateway/app/static/app.js"}, ["once"]),
            ("run_powershell", {"kind": "run_powershell", "cwd_root": "mykos", "cwd_path": ".", "command": "ls"}, ["once"]),
            ("run_powershell", {"kind": "run_powershell", "cwd_root": "workspace", "cwd_path": ".", "command": "rm -rf /tmp/x"}, ["once"]),
            ("run_powershell", {"kind": "run_powershell", "cwd_root": "workspace", "cwd_path": ".", "command": "sudo apt update"}, ["once"]),
            ("run_powershell", {"kind": "run_powershell", "cwd_root": "workspace", "cwd_path": ".", "command": "echo x > /dev/sda"}, ["once"]),
            ("run_powershell", {"kind": "run_powershell", "cwd_root": "workspace", "cwd_path": ".", "command": "ls -la ~/.mykos/workspace 2>/dev/null | head -20"}, ["once", "permanent"]),
            ("run_powershell", {"kind": "run_powershell", "cwd_root": "workspace", "cwd_path": ".", "command": "python3 -m unittest"}, ["once", "permanent"]),
            ("write_project_file", {"kind": "write_file", "root": "workspace", "path": "mi_app/server.py"}, ["once", "permanent"]),
            ("write_project_file", {"kind": "write_file", "root": "workspace", "path": "mi_app/static/app.js"}, ["once", "permanent"]),
            ("write_project_file", {"kind": "write_file", "root": "workspace", "path": "mi_app/index.html"}, ["once", "permanent"]),
        ]
        script = (
            f"import {{ permissionDescriptor, allowedModes }} from {json.dumps(PERMISSIONS_JS.as_uri())};"
            f"const cases = {json.dumps([[t, a] for t, a, _ in cases])};"
            "console.log(JSON.stringify(cases.map(([t, a]) => allowedModes(permissionDescriptor(t, a)))));"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        js_results = json.loads(proc.stdout.strip())
        for idx, (tool_name, action, expected) in enumerate(cases):
            py_res = py_perms.allowed_modes(py_perms.permission_descriptor(tool_name, action))
            js_res = js_results[idx]
            self.assertEqual(py_res, expected, f"Python mismatch en {tool_name} {action}")
            self.assertEqual(js_res, expected, f"JS mismatch en {tool_name} {action}")


if __name__ == "__main__":
    unittest.main()

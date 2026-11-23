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


if __name__ == "__main__":
    unittest.main()

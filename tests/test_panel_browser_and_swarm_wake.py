"""Tests unitarios y E2E reales para panel_browser interactivo y reanudación de workers Swarm."""

from __future__ import annotations

import http.server
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

APP_DIR = Path(__file__).resolve().parent.parent / "gateway" / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import browser  # noqa: E402
import permissions  # noqa: E402
import swarm_engine  # noqa: E402
from tools import execute_approved_action, execute_tool, prepare_approval_action  # noqa: E402
from tools.schemas import SENSITIVE_TOOL_NAMES, TOOL_SCHEMAS  # noqa: E402


_TEST_HTML = """<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <title>App Prueba Panel Browser</title>
  <link rel="stylesheet" href="/missing.css">
</head>
<body>
  <h1>Contabilidad Test</h1>
  <input id="concepto" name="concepto" placeholder="Concepto" value="">
  <select id="tipo" name="tipo">
    <option value="ingreso">Ingreso</option>
    <option value="gasto">Gasto</option>
  </select>
  <button id="save" type="button" onclick="guardar()">Guardar</button>
  <button id="del" type="button" onclick="borrar()">Borrar</button>
  <div id="out">vacio</div>
  <script>
    console.error("TestConsoleErr42");
    function guardar() {
      const c = document.getElementById('concepto').value;
      const t = document.getElementById('tipo').value;
      document.getElementById('out').textContent = c + ':' + t;
    }
    function borrar() {
      if (window.confirm('¿Confirmar borrado?')) {
        document.getElementById('out').textContent = 'borrado';
      }
    }
  </script>
</body>
</html>
"""


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path in {"/", "/index.html"}:
            body = _TEST_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, fmt: str, *args) -> None:
        return


class PanelBrowserAndSwarmWakeTests(unittest.TestCase):
    def tearDown(self) -> None:
        browser._PANEL_BROWSER.close()

    def test_schema_and_sensitive_registration(self) -> None:
        self.assertIn("panel_browser", SENSITIVE_TOOL_NAMES)
        names = {s["function"]["name"] for s in TOOL_SCHEMAS if isinstance(s, dict) and "function" in s}
        self.assertIn("panel_browser", names)
        direct = execute_tool("panel_browser", {"operation": "open", "url": "http://127.0.0.1:8101"})
        self.assertFalse(direct["ok"])
        self.assertTrue(direct.get("requires_approval"))

    def test_ssrf_blocks_protected_mykos_ports_and_lan(self) -> None:
        for bad_url in (
            "http://127.0.0.1:3210/",
            "http://localhost:3211/mykos-control/status",
            "http://192.168.1.10:8080/",
            "http://10.0.0.5/",
            "file:///etc/passwd",
        ):
            prep = prepare_approval_action("panel_browser", {"operation": "open", "url": bad_url})
            self.assertFalse(prep["ok"], f"Debió bloquearse: {bad_url}")

        ok_local = prepare_approval_action("panel_browser", {"operation": "open", "url": "http://127.0.0.1:8101/"})
        self.assertTrue(ok_local["ok"])
        self.assertEqual(ok_local["action"]["risk_level"], "normal")

    def test_permissions_parity_python_and_node(self) -> None:
        prep = prepare_approval_action("panel_browser", {"operation": "open", "url": "http://127.0.0.1:8101/"})
        self.assertTrue(prep["ok"])
        action = prep["action"]
        py_desc = permissions.permission_descriptor("panel_browser", action)
        self.assertEqual(py_desc["category"], "browser")
        self.assertEqual(py_desc["resource"], "panel_browser")
        self.assertEqual(permissions.allowed_modes(py_desc), ["once", "permanent"])

        perm_js = APP_DIR / "gateway-plugin" / "mykos-ui" / "permissions.js"
        node_script = (
            f"import {{ permissionDescriptor, allowedModes }} from {json.dumps(perm_js.as_uri())};"
            f"const d = permissionDescriptor('panel_browser', {json.dumps(action)});"
            "console.log(JSON.stringify({ category: d.category, resource: d.resource, modes: allowedModes(d), scope_key: d.scope_key }));"
        )
        completed = subprocess.run(["node", "--input-type=module", "-e", node_script], capture_output=True, text=True, check=True)
        js_desc = json.loads(completed.stdout.strip())
        self.assertEqual(js_desc["category"], py_desc["category"])
        self.assertEqual(js_desc["resource"], py_desc["resource"])
        self.assertEqual(js_desc["modes"], ["once", "permanent"])
        self.assertEqual(js_desc["scope_key"], py_desc["scope_key"])

    def test_live_panel_browser_e2e_local_app(self) -> None:
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        port = srv.server_address[1]
        thr = threading.Thread(target=srv.serve_forever, daemon=True)
        thr.start()
        try:
            url = f"http://127.0.0.1:{port}/"
            r_open = execute_approved_action(prepare_approval_action("panel_browser", {"operation": "open", "url": url})["action"])
            self.assertTrue(r_open["ok"], str(r_open))
            self.assertEqual(r_open["title"], "App Prueba Panel Browser")
            selectors = {el["selector"] for el in r_open["interactive_elements"]}
            self.assertIn("#concepto", selectors)
            self.assertIn("#tipo", selectors)
            self.assertIn("#save", selectors)
            self.assertTrue(any("TestConsoleErr42" in e for e in r_open["console_errors"]), str(r_open["console_errors"]))
            self.assertTrue(any("404" in e and "missing.css" in e for e in r_open["network_failures"]), str(r_open["network_failures"]))

            # Fill input + select, then click save
            r_f1 = execute_approved_action(prepare_approval_action("panel_browser", {"operation": "fill", "selector": "#concepto", "value": "Compra Pan"})["action"])
            self.assertTrue(r_f1["ok"], str(r_f1))
            r_f2 = execute_approved_action(prepare_approval_action("panel_browser", {"operation": "fill", "selector": "#tipo", "value": "Gasto"})["action"])
            self.assertTrue(r_f2["ok"], str(r_f2))
            r_clk = execute_approved_action(prepare_approval_action("panel_browser", {"operation": "click", "selector": "#save"})["action"])
            self.assertTrue(r_clk["ok"], str(r_clk))

            r_insp = execute_approved_action(prepare_approval_action("panel_browser", {"operation": "inspect"})["action"])
            self.assertIn("Compra Pan:gasto", r_insp["text"])

            # Click button with window.confirm -> auto-accepted without deadlock
            r_del = execute_approved_action(prepare_approval_action("panel_browser", {"operation": "click", "selector": "#del"})["action"])
            self.assertTrue(r_del["ok"], str(r_del))
            r_insp2 = execute_approved_action(prepare_approval_action("panel_browser", {"operation": "inspect"})["action"])
            self.assertIn("borrado", r_insp2["text"])
            self.assertTrue(any("Confirmar borrado" in d for d in r_insp2["dialogs"]), str(r_insp2["dialogs"]))

            # Peek + screenshot
            peek = browser.panel_browser_action({"op": "peek", "since_seq": 0})
            self.assertTrue(peek["open"])
            self.assertTrue(peek["agent_driven"])
            self.assertGreater(peek["seq"], 0)
            self.assertTrue(len(peek.get("image_b64", "")) > 100)

            r_shot = execute_approved_action(prepare_approval_action("panel_browser", {"operation": "screenshot"})["action"])
            self.assertTrue(r_shot["ok"])
            self.assertTrue(len(r_shot.get("_image_base64", "")) > 100)

            r_close = execute_approved_action(prepare_approval_action("panel_browser", {"operation": "close"})["action"])
            self.assertTrue(r_close["ok"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_swarm_worker_transient_state_on_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sf_path = Path(tmp) / "swarm.json"

            def _fake_load(name, legacy_file=None, default=None):
                if sf_path.is_file():
                    return json.loads(sf_path.read_text(encoding="utf-8"))
                return json.loads(json.dumps(default)) if default is not None else {}

            def _fake_save(name, data, legacy_file=None, indent=2, source=""):
                sf_path.write_text(json.dumps(data, ensure_ascii=False, indent=indent), encoding="utf-8")

            with patch.object(swarm_engine, "load_document", side_effect=_fake_load), patch.object(
                swarm_engine, "save_document", side_effect=_fake_save
            ):
                swarm_engine.reset_swarm("Test Wake")
                swarm_engine.add_worker("frontend", role="UI", brief="", model="qwen3:8b")
                r1 = swarm_engine.set_worker_transient_state("frontend", True)
                self.assertTrue(r1["ok"])
                self.assertEqual(swarm_engine.get_swarm_status()["members"]["frontend"]["state"], "working")

                r2 = swarm_engine.set_worker_transient_state("frontend", False, tools_added=2)
                self.assertTrue(r2["ok"])
                m_after = swarm_engine.get_swarm_status()["members"]["frontend"]
                self.assertEqual(m_after["state"], "waiting")
                self.assertEqual(m_after["tools_used_count"], 2)


if __name__ == "__main__":
    unittest.main()

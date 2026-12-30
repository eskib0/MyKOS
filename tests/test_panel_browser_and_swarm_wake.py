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
        cases = [
            ({"operation": "open", "url": "http://127.0.0.1:8101/"}, "panel_browser:open:http://127.0.0.1:8101", ["once", "permanent"]),
            ({"operation": "open", "url": "http://127.0.0.1:8101/facturas?x=1"}, "panel_browser:open:http://127.0.0.1:8101", ["once", "permanent"]),
            ({"operation": "open", "url": "http://127.0.0.1:8200/"}, "panel_browser:open:http://127.0.0.1:8200", ["once", "permanent"]),
            ({"operation": "open", "url": "http://127.0.0.1:80/"}, "panel_browser:open:http://127.0.0.1", ["once", "permanent"]),
            ({"operation": "inspect"}, "panel_browser:inspect", ["once", "permanent"]),
            ({"operation": "screenshot"}, "panel_browser:screenshot", ["once", "permanent"]),
            ({"operation": "scroll", "delta_y": 300}, "panel_browser:scroll", ["once", "permanent"]),
            ({"operation": "back"}, "panel_browser:back", ["once", "permanent"]),
            ({"operation": "reload"}, "panel_browser:reload", ["once", "permanent"]),
            ({"operation": "close"}, "panel_browser:close", ["once", "permanent"]),
            ({"operation": "click", "selector": "#del"}, "panel_browser:click", ["once"]),
            ({"operation": "click", "x": 120, "y": 240}, "panel_browser:click", ["once"]),
            ({"operation": "click", "x": 120.5, "y": 240.25}, "panel_browser:click", ["once"]),
            ({"operation": "fill", "selector": "#pwd", "value": "SuperSecreta123!"}, "panel_browser:fill", ["once"]),
            ({"operation": "type", "text": "TokenPrivado999"}, "panel_browser:type", ["once"]),
            ({"operation": "key", "key": "Enter"}, "panel_browser:key", ["once"]),
        ]

        prepared_actions = []
        py_results = []
        for raw_args, expected_resource, expected_modes in cases:
            prep = prepare_approval_action("panel_browser", raw_args)
            self.assertTrue(prep["ok"], f"Falló prepare para {raw_args}: {prep}")
            action = prep["action"]
            prepared_actions.append(action)
            py_desc = permissions.permission_descriptor("panel_browser", action)
            self.assertEqual(py_desc["category"], "browser")
            self.assertEqual(py_desc["resource"], expected_resource)
            self.assertEqual(permissions.allowed_modes(py_desc), expected_modes)
            py_results.append(py_desc)

        # Mismo origen en distintas rutas comparte scope_key; distinto puerto u operación NO lo comparte
        self.assertEqual(py_results[0]["scope_key"], py_results[1]["scope_key"])
        self.assertNotEqual(py_results[0]["scope_key"], py_results[2]["scope_key"])
        self.assertNotEqual(py_results[0]["scope_key"], py_results[4]["scope_key"])  # open != inspect
        self.assertNotEqual(py_results[4]["scope_key"], py_results[10]["scope_key"])  # inspect != click

        # Los resúmenes de fill y type no deben filtrar el valor/texto en claro
        fill_action = prepared_actions[13]
        type_action = prepared_actions[14]
        self.assertNotIn("SuperSecreta123!", fill_action["summary"])
        self.assertIn("16 caracteres", fill_action["summary"])
        self.assertNotIn("TokenPrivado999", type_action["summary"])
        self.assertIn("15 caracteres", type_action["summary"])

        perm_js = APP_DIR / "gateway-plugin" / "mykos-ui" / "permissions.js"
        node_script = (
            f"import {{ permissionDescriptor, allowedModes, PermissionAuthority }} from {json.dumps(perm_js.as_uri())};"
            f"const actions = {json.dumps(prepared_actions)};"
            "const out = actions.map((a) => {"
            "  const d = permissionDescriptor('panel_browser', a);"
            "  return { category: d.category, resource: d.resource, modes: allowedModes(d), scope_key: d.scope_key };"
            "});"
            "const mem = { approvals: { data: { approvals: [] } }, permissions: { data: { grants: [], audit: [] } } };"
            "const store = { get: (k) => mem[k], put: (k, v) => { mem[k] = { data: v }; } };"
            "const auth = new PermissionAuthority(store, null);"
            "const created = auth.createApproval({ conversation_id: 'c1', tool_name: 'panel_browser', action: actions[13] });"
            "console.log(JSON.stringify({ out, publicApproval: created.approval }));"
        )
        completed = subprocess.run(["node", "--input-type=module", "-e", node_script], capture_output=True, text=True, check=True)
        payload = json.loads(completed.stdout.strip())
        js_list = payload["out"]
        for idx, py_desc in enumerate(py_results):
            js_desc = js_list[idx]
            self.assertEqual(js_desc["category"], py_desc["category"], f"idx={idx}")
            self.assertEqual(js_desc["resource"], py_desc["resource"], f"idx={idx}")
            self.assertEqual(js_desc["modes"], permissions.allowed_modes(py_desc), f"idx={idx}")
            self.assertEqual(js_desc["scope_key"], py_desc["scope_key"], f"idx={idx}")

        # publicApproval de Node tampoco debe exponer action.value en claro al frontend
        pub = payload["publicApproval"]
        self.assertNotIn("value", pub)
        self.assertEqual(pub.get("value_length"), len("SuperSecreta123!"))
        self.assertNotIn("SuperSecreta123!", json.dumps(pub))

    def test_permanent_grant_isolation_blocks_mutations_and_other_origins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            perm_path = Path(tmp) / "permissions.json"

            def _fake_load(name, legacy_file=None, default=None):
                if perm_path.is_file():
                    return json.loads(perm_path.read_text(encoding="utf-8"))
                return json.loads(json.dumps(default)) if default is not None else {}

            def _fake_save(name, data, legacy_file=None, indent=2, source=""):
                perm_path.write_text(json.dumps(data, ensure_ascii=False, indent=indent), encoding="utf-8")

            with patch.object(permissions.gateway_store, "load_document", side_effect=_fake_load), patch.object(
                permissions.gateway_store, "save_document", side_effect=_fake_save
            ):
                insp_action = prepare_approval_action("panel_browser", {"operation": "inspect"})["action"]
                insp_desc = permissions.permission_descriptor("panel_browser", insp_action)
                grant = permissions.grant_permission(insp_desc, "permanent", "sess-1")
                self.assertIsNotNone(grant)
                self.assertIsNotNone(permissions.find_grant(insp_desc, "sess-1"))

                # Un permanente en inspect NO autoriza open ni click ni fill
                open_8101 = permissions.permission_descriptor(
                    "panel_browser",
                    prepare_approval_action("panel_browser", {"operation": "open", "url": "http://127.0.0.1:8101/"})["action"],
                )
                open_8200 = permissions.permission_descriptor(
                    "panel_browser",
                    prepare_approval_action("panel_browser", {"operation": "open", "url": "http://127.0.0.1:8200/"})["action"],
                )
                click_desc = permissions.permission_descriptor(
                    "panel_browser",
                    prepare_approval_action("panel_browser", {"operation": "click", "selector": "#del"})["action"],
                )
                self.assertIsNone(permissions.find_grant(open_8101, "sess-1"))
                self.assertIsNone(permissions.find_grant(click_desc, "sess-1"))

                # Conceder permanente a open en :8101 cubre otras rutas de :8101, pero NO :8200 ni click
                permissions.grant_permission(open_8101, "permanent", "sess-1")
                open_8101_sub = permissions.permission_descriptor(
                    "panel_browser",
                    prepare_approval_action("panel_browser", {"operation": "open", "url": "http://127.0.0.1:8101/otra"})["action"],
                )
                self.assertIsNotNone(permissions.find_grant(open_8101_sub, "sess-1"))
                self.assertIsNone(permissions.find_grant(open_8200, "sess-1"))
                self.assertIsNone(permissions.find_grant(click_desc, "sess-1"))

                # Y las mutaciones rechazan explícitamente grant_permission("permanent")
                for mut_args in (
                    {"operation": "click", "selector": "#del"},
                    {"operation": "fill", "selector": "#c", "value": "x"},
                    {"operation": "type", "text": "hola"},
                    {"operation": "key", "key": "Enter"},
                ):
                    mut_desc = permissions.permission_descriptor(
                        "panel_browser", prepare_approval_action("panel_browser", mut_args)["action"]
                    )
                    with self.assertRaises(ValueError):
                        permissions.grant_permission(mut_desc, "permanent", "sess-1")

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

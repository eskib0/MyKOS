"""Tests de Visión Turbo, RapidOCR local, captura de pantalla gobernada y nuevos formatos
(PPTX, EPUB, OpenDocument ODT/ODS, PDF visual e inspector SQLite de solo lectura).
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

APP_DIR = Path(__file__).resolve().parents[1] / "gateway" / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import tools  # noqa: E402
from tools.schemas import SENSITIVE_TOOL_NAMES, TOOL_SCHEMAS  # noqa: E402


class NexoVisionAndFormatsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="mykos-test-formats-")
        self.ws = Path(self._tmp.name)
        self._patcher = patch(
            "tools.base._load_allowed_roots",
            return_value=[{"name": "workspace", "path": self.ws}],
        )
        self._patcher.start()

    def tearDown(self) -> None:
        self._patcher.stop()
        self._tmp.cleanup()

    def test_schemas_and_capture_screen_governance(self) -> None:
        names = {s["function"]["name"] for s in TOOL_SCHEMAS}
        self.assertIn("inspect_sqlite", names)
        self.assertIn("capture_screen", names)
        self.assertIn("capture_screen", SENSITIVE_TOOL_NAMES)
        self.assertNotIn("inspect_sqlite", SENSITIVE_TOOL_NAMES)

        direct = tools.execute_tool("capture_screen", {})
        self.assertFalse(direct["ok"])
        self.assertTrue(direct.get("requires_approval"))

        prep = tools.prepare_approval_action("capture_screen", {"delay_seconds": 1.5, "max_vision_px": 768})
        self.assertTrue(prep["ok"])
        self.assertEqual(prep["action"]["kind"], "capture_screen")
        self.assertEqual(prep["action"]["max_vision_px"], 768)

    def test_turbo_vision_and_rapidocr_on_large_image(self) -> None:
        from PIL import Image, ImageDraw

        img_path = self.ws / "grande.webp"
        im = Image.new("RGBA", (1800, 1200), (255, 255, 255, 255))
        d = ImageDraw.Draw(im)
        d.text((40, 80), "PRUEBA VISION TURBO NEXO 2026", fill=(0, 0, 0, 255))
        im.save(img_path, format="WEBP")

        res = tools.execute_tool("read_image", {"root": "workspace", "path": "grande.webp", "max_vision_px": 768})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["width"], 1800)
        self.assertEqual(res["height"], 1200)
        self.assertTrue(res["vision_turbo"])
        self.assertEqual(res["vision_width"], 768)
        self.assertEqual(res["vision_height"], 512)
        self.assertEqual(res["_image_mime_type"], "image/jpeg")
        self.assertTrue(res["ocr"]["available"])
        self.assertTrue(res["ocr"]["performed"])
        self.assertIn("TURBO", res["ocr"]["text"].upper())

    def test_read_pptx_epub_and_odt(self) -> None:
        # 1) PPTX
        pptx_path = self.ws / "demo.pptx"
        with zipfile.ZipFile(pptx_path, "w") as zf:
            zf.writestr(
                "ppt/slides/slide1.xml",
                '<?xml version="1.0"?><p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                "<a:p><a:t>Arquitectura Soberana MyKOS</a:t></a:p></p:sld>",
            )
            zf.writestr(
                "ppt/notesSlides/notesSlide1.xml",
                '<?xml version="1.0"?><p:notes xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                "<a:p><a:t>Explicar motor 0 VRAM</a:t></a:p></p:notes>",
            )
        res_pptx = tools.execute_tool("read_document", {"root": "workspace", "path": "demo.pptx"})
        self.assertTrue(res_pptx["ok"], res_pptx)
        self.assertEqual(res_pptx["format"], "pptx")
        self.assertIn("Arquitectura Soberana MyKOS", res_pptx["text"])
        self.assertIn("Explicar motor 0 VRAM", res_pptx["text"])

        # 2) EPUB
        epub_path = self.ws / "libro.epub"
        with zipfile.ZipFile(epub_path, "w") as zf:
            zf.writestr(
                "META-INF/container.xml",
                '<?xml version="1.0"?><container version="1.0"><rootfiles>'
                '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
                "</rootfiles></container>",
            )
            zf.writestr(
                "OEBPS/content.opf",
                '<?xml version="1.0"?><package xmlns:dc="http://purl.org/dc/elements/1.1/">'
                "<metadata><dc:title>Manual de Taller Nexo</dc:title></metadata>"
                '<manifest><item id="c1" href="cap1.xhtml" media-type="application/xhtml+xml"/></manifest>'
                '<spine><itemref idref="c1"/></spine></package>',
            )
            zf.writestr("OEBPS/cap1.xhtml", "<html><body><h1>Capítulo Uno</h1><p>Tu máquina, tus reglas.</p></body></html>")
        res_epub = tools.execute_tool("read_document", {"root": "workspace", "path": "libro.epub"})
        self.assertTrue(res_epub["ok"], res_epub)
        self.assertIn("Manual de Taller Nexo", res_epub["text"])
        self.assertIn("Tu máquina, tus reglas.", res_epub["text"])

        # 3) ODT
        odt_path = self.ws / "nota.odt"
        with zipfile.ZipFile(odt_path, "w") as zf:
            zf.writestr(
                "content.xml",
                '<?xml version="1.0"?><office:document-content '
                'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
                'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
                "<text:h>Informe Local</text:h><text:p>Sin dependencias de nube.</text:p></office:document-content>",
            )
        res_odt = tools.execute_tool("read_document", {"root": "workspace", "path": "nota.odt"})
        self.assertTrue(res_odt["ok"], res_odt)
        self.assertIn("Informe Local", res_odt["text"])
        self.assertIn("Sin dependencias de nube.", res_odt["text"])

    def test_inspect_sqlite_readonly_and_authorizer_blocks_writes(self) -> None:
        db_path = self.ws / "contabilidad.db"
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE movimientos (id INTEGER PRIMARY KEY, concepto TEXT, importe REAL);")
        conn.executemany(
            "INSERT INTO movimientos (concepto, importe) VALUES (?, ?);",
            [("Nómina", 1850.0), ("Supermercado", -92.1)],
        )
        conn.commit()
        conn.close()

        # Esquema + muestra de tabla
        info = tools.execute_tool("inspect_sqlite", {"root": "workspace", "path": "contabilidad.db", "table": "movimientos"})
        self.assertTrue(info["ok"], info)
        self.assertEqual(info["tables_count"], 1)
        self.assertEqual(info["tables"][0]["row_count"], 2)
        self.assertEqual(len(info["sample"]["rows"]), 2)

        # Consulta SELECT agregada
        q_ok = tools.execute_tool(
            "inspect_sqlite",
            {"root": "workspace", "path": "contabilidad.db", "query": "SELECT ROUND(SUM(importe), 2) AS total FROM movimientos"},
        )
        self.assertTrue(q_ok["ok"], q_ok)
        self.assertEqual(q_ok["query_result"]["rows"][0][0], 1757.9)

        # Bloqueo estricto de escritura / ATTACH
        for bad_sql in [
            "DELETE FROM movimientos",
            "SELECT * FROM movimientos; DROP TABLE movimientos",
            "WITH x AS (SELECT 1) INSERT INTO movimientos VALUES (3, 'hack', 99)",
        ]:
            bad = tools.execute_tool("inspect_sqlite", {"root": "workspace", "path": "contabilidad.db", "query": bad_sql})
            self.assertFalse(bad["ok"], f"Debería bloquearse: {bad_sql}")

        # Directorio en modo solo lectura (fallback automático a mode=ro&immutable=1 en bases WAL)
        ro_dir = self.ws / "ro_vault"
        ro_dir.mkdir()
        wal_db = ro_dir / "wal_test.db"
        wconn = sqlite3.connect(wal_db)
        wconn.execute("PRAGMA journal_mode=WAL;")
        wconn.execute("CREATE TABLE notas (id INTEGER PRIMARY KEY, txt TEXT);")
        wconn.execute("INSERT INTO notas (txt) VALUES ('inmutable ok');")
        wconn.commit()
        wconn.close()
        ro_dir.chmod(0o555)
        try:
            ro_res = tools.execute_tool("inspect_sqlite", {"root": "workspace", "path": "ro_vault/wal_test.db", "table": "notas"})
            self.assertTrue(ro_res["ok"], ro_res)
            self.assertEqual(ro_res["sample"]["rows"][0][1], "inmutable ok")
        finally:
            ro_dir.chmod(0o755)


if __name__ == "__main__":
    unittest.main()

"""Tests para el cargador dinámico de skills bajo demanda (tools.skills_tools)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "gateway" / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from tools.base import ToolError
from tools.skills_tools import (
    _list_skills,
    _read_skill,
    discover_skills,
    format_skills_index,
)


class TestSkillsTools(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        s1 = self.root / "cortex-higiene"
        s1.mkdir()
        (s1 / "SKILL.md").write_text(
            "---\nname: cortex-higiene\ndescription: Protocolo compacto de Cortex.\n---\n\n# Reglas\n- Regla 1\n",
            encoding="utf-8",
        )
        s2 = self.root / "demo-skill"
        s2.mkdir()
        (s2 / "SKILL.md").write_text(
            "---\nname: demo-skill\ndescription: \"Skill de prueba\"\n---\n\nContenido demo.\n",
            encoding="utf-8",
        )
        # Carpeta oculta o sin SKILL.md debe ignorarse
        (self.root / ".hidden").mkdir()
        (self.root / ".hidden" / "SKILL.md").write_text("---\nname: hidden\n---\n", encoding="utf-8")
        (self.root / "empty-dir").mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_discover_and_format_index(self) -> None:
        skills = discover_skills(root=self.root)
        names = [s["name"] for s in skills]
        self.assertEqual(names, ["cortex-higiene", "demo-skill"])
        idx = format_skills_index(root=self.root)
        self.assertIn("`cortex-higiene`: Protocolo compacto de Cortex.", idx)
        self.assertIn("`demo-skill`: Skill de prueba", idx)
        self.assertNotIn("hidden", idx)

    def test_list_and_read_skill_via_env(self) -> None:
        with mock.patch.dict(os.environ, {"MYKOS_SKILLS_DIR": str(self.root)}):
            listed = _list_skills({})
            self.assertTrue(listed["ok"])
            self.assertEqual(listed["count"], 2)

            res = _read_skill({"name": "cortex-higiene"})
            self.assertTrue(res["ok"])
            self.assertEqual(res["name"], "cortex-higiene")
            self.assertIn("# Reglas", res["content"])

    def test_rejects_traversal_and_unknown_skill(self) -> None:
        with mock.patch.dict(os.environ, {"MYKOS_SKILLS_DIR": str(self.root)}):
            with self.assertRaises(ToolError):
                _read_skill({"name": "../etc/passwd"})
            with self.assertRaises(ToolError):
                _read_skill({"name": "no-existe"})
            with self.assertRaises(ToolError):
                _read_skill({"name": ""})


if __name__ == "__main__":
    unittest.main()

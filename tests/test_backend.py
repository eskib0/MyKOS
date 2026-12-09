"""test_backend.py — Pruebas unitarias del backend real de mykos-bla.

Estos tests verifican la API REAL (db.py y tools_alexa.py), no stubs.
"""
import unittest
import sys
import os
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import db
import tools_alexa as tools
from tools_alexa import calculate as safe_calc


class TestDatabase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        self.tmp.close()
        # Parchear DB_PATH real usado por db.get_conn()
        self._orig = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name)
        db.init_db()

    def tearDown(self):
        config.DB_PATH = self._orig
        for suf in ("", "-wal", "-shm"):
            p = self.tmp.name + suf
            if os.path.exists(p):
                os.unlink(p)

    def test_init_db(self):
        conn = db.get_conn()
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        conn.close()
        for t in ("notes", "tasks", "timers", "settings", "history"):
            self.assertIn(t, tables)

    def test_settings_crud(self):
        db.set_settings({"test_key": "test_value"})
        self.assertEqual(db.get_setting("test_key"), "test_value")
        self.assertEqual(db.get_setting("nonexistent", "default"), "default")

    def test_note_crud(self):
        note = db.create_note("Test note", "contenido", ["tag1"])
        self.assertIn("id", note)
        notes = db.list_notes()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["title"], "Test note")
        db.update_note(note["id"], content="editado")
        self.assertEqual(db.get_note(note["id"])["content"], "editado")
        db.delete_note(note["id"])
        self.assertEqual(len(db.list_notes()), 0)

    def test_task_crud(self):
        task = db.create_task("Tarea test", "high")
        self.assertEqual(len(db.list_tasks()), 1)
        db.toggle_task(task["id"])
        self.assertTrue(db.get_task(task["id"])["completed"])
        db.delete_task(task["id"])
        self.assertEqual(len(db.list_tasks()), 0)

    def test_timer_crud(self):
        timer = db.create_timer("Test", 60)
        self.assertEqual(len(db.list_timers()), 1)
        self.assertEqual(timer["label"], "Test")
        self.assertEqual(timer["duration_seconds"], 60)
        db.delete_timer(timer["id"])
        self.assertEqual(len(db.list_timers()), 0)


class TestToolsAlexa(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        self.tmp.close()
        self._orig = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name)
        db.init_db()

    def tearDown(self):
        config.DB_PATH = self._orig
        for suf in ("", "-wal", "-shm"):
            p = self.tmp.name + suf
            if os.path.exists(p):
                os.unlink(p)

    def test_get_time_es(self):
        result = tools.get_time()
        self.assertIn("formatted", result)
        self.assertIn("datetime", result)
        self.assertIsInstance(result["formatted"], str)

    def test_safe_calc_basic(self):
        self.assertEqual(safe_calc("2 + 2"), 4)
        self.assertEqual(safe_calc("10 * 5"), 50)
        self.assertEqual(safe_calc("100 / 4"), 25.0)
        self.assertEqual(safe_calc("2 ** 3"), 8)
        self.assertEqual(safe_calc("10 % 3"), 1)

    def test_safe_calc_complex(self):
        self.assertEqual(safe_calc("2 + 2 * 10"), 22)
        self.assertEqual(safe_calc("(2 + 2) * 10"), 40)
        self.assertEqual(safe_calc("-5 + 10"), 5)

    def test_safe_calc_malicious(self):
        for expr in ('__import__("os").system("ls")',
                     'open("/etc/passwd").read()',
                     'eval("1+1")'):
            with self.assertRaises(ValueError):
                safe_calc(expr)

    def test_create_timer(self):
        timer = tools.create_timer("Test timer", 60)
        self.assertIn("id", timer)
        timers = tools.list_timers()
        self.assertEqual(len(timers), 1)
        self.assertEqual(timers[0]["label"], "Test timer")

    def test_create_timer_invalid(self):
        for bad in (0, -10, "not an int", 86401):
            with self.assertRaises(ValueError):
                tools.create_timer("Invalid", bad)

    def test_add_note(self):
        note = tools.add_note("Test note", "contenido")
        self.assertIn("id", note)
        self.assertEqual(len(tools.list_notes()), 1)

    def test_add_note_invalid(self):
        with self.assertRaises(ValueError):
            tools.add_note("")
        with self.assertRaises(ValueError):
            tools.add_note("   ")

    def test_add_task_priority(self):
        task = tools.add_task("Tarea", "high")
        self.assertEqual(task["priority"], "high")
        with self.assertRaises(ValueError):
            tools.add_task("Tarea", "invalid_priority")


if __name__ == "__main__":
    unittest.main(verbosity=2)
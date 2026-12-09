"""Tests unitarios para verificar que la skill swarm-factoria-local
se inyecta EXCLUSIVAMENTE en la plantilla Factoría de Software + modelos locales.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "gateway" / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import swarm_engine as se


def _factoria_state() -> dict:
    return {
        "title": "Demo Factoría",
        "permission_mode": "supervisado",
        "members": {
            "coordinator": {"name": "coordinator", "role": "Coordinador", "model": "inherit", "state": "waiting", "last_read_seq": 0},
            "arquitecto": {"name": "arquitecto", "role": "Arquitecto", "model": "llama_cpp/qwen4-35b-a3b", "state": "waiting", "last_read_seq": 0},
            "backend": {"name": "backend", "role": "Backend", "model": "llama_cpp/qwen4-35b-a3b", "state": "waiting", "last_read_seq": 0},
            "frontend": {"name": "frontend", "role": "Frontend", "model": "llama_cpp/qwen4-35b-a3b", "state": "working", "last_read_seq": 0},
            "qa-verificador": {"name": "qa-verificador", "role": "QA", "model": "llama_cpp/qwen4-35b-a3b", "state": "waiting", "last_read_seq": 0},
        },
        "messages": [
            {"seq": 1, "agent": "coordinator", "role": "Coordinador", "text": 'Misión "Demo" (Factoría de Software (4 Agentes)).'},
        ],
    }


def _dialectica_state() -> dict:
    return {
        "title": "Debate Filosófico",
        "permission_mode": "supervisado",
        "members": {
            "coordinator": {"name": "coordinator", "role": "Coordinador", "model": "inherit", "state": "waiting", "last_read_seq": 0},
            "tesis": {"name": "tesis", "role": "Tesis", "model": "llama_cpp/qwen4-35b-a3b", "state": "working", "last_read_seq": 0},
            "antitesis": {"name": "antitesis", "role": "Antítesis", "model": "llama_cpp/qwen4-35b-a3b", "state": "waiting", "last_read_seq": 0},
            "sintesis": {"name": "sintesis", "role": "Síntesis", "model": "llama_cpp/qwen4-35b-a3b", "state": "waiting", "last_read_seq": 0},
        },
        "messages": [
            {"seq": 1, "agent": "coordinator", "role": "Coordinador", "text": 'Misión "Debate" (Enjambre Dialéctico).'},
        ],
    }


class TestSwarmFactoriaLocalSkill(unittest.TestCase):
    def test_skill_file_loads_without_frontmatter(self):
        body = se._load_factoria_local_skill()
        self.assertIn("Disciplina Anti-Timeout", body)
        self.assertIn("Cero Humo y Cero Stubs Simulados", body)
        self.assertFalse(body.startswith("---"))

    def test_factoria_plus_local_injects_skill(self):
        prompt, msgs = se._format_worker_context(_factoria_state(), "frontend", 1, is_local=True)
        self.assertIn("Skill Activa (Factoría de Software · Modelo Local)", prompt)
        self.assertIn("Disciplina Anti-Timeout", prompt)
        self.assertEqual(msgs[0]["content"], prompt)

    def test_factoria_plus_cloud_also_injects_skill(self):
        prompt, _ = se._format_worker_context(_factoria_state(), "frontend", 1, is_local=False)
        self.assertIn("Skill Activa (Factoría de Software · Modelo Remoto)", prompt)
        self.assertIn("Disciplina Anti-Timeout", prompt)

    def test_other_template_does_NOT_inject_skill(self):
        prompt_local, _ = se._format_worker_context(_dialectica_state(), "tesis", 1, is_local=True)
        prompt_cloud, _ = se._format_worker_context(_dialectica_state(), "tesis", 1, is_local=False)
        self.assertNotIn("Skill Activa (Factoría de Software", prompt_local)
        self.assertNotIn("Skill Activa (Factoría de Software", prompt_cloud)

    def test_default_is_local_backwards_compat(self):
        prompt, _ = se._format_worker_context(_factoria_state(), "backend", 1)
        self.assertIn("Skill Activa (Factoría de Software", prompt)

    def test_is_local_model_detection(self):
        self.assertTrue(se._is_local_model("llama_cpp/qwen4-35b-a3b"))
        self.assertTrue(se._is_local_model("ollama/qwen4:35b-a3b"))
        self.assertFalse(se._is_local_model("gemini/gemini-3.8", {"provider": "gemini"}))
        self.assertFalse(se._is_local_model("anthropic/claude-sonnet", {"provider": "anthropic"}))


if __name__ == "__main__":
    unittest.main()

"""Tests para la herramienta de solo lectura github_repo_stats."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "gateway" / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from tools.base import ToolError
from tools.git_tools import _github_repo_stats


class TestGitHubRepoStats(unittest.TestCase):
    def test_aggregates_stats_cleanly(self) -> None:
        responses = {
            "user": {"login": "demo-user"},
            "users/demo-user/repos?per_page=100&sort=updated": [
                {"full_name": "demo-user/MyKOS", "stargazers_count": 5, "forks_count": 1, "private": False},
                {"full_name": "demo-user/secret", "stargazers_count": 0, "forks_count": 0, "private": True},
            ],
            "repos/demo-user/MyKOS/traffic/clones": {"count": 42, "uniques": 19},
            "repos/demo-user/MyKOS/traffic/views": {"count": 100, "uniques": 25},
            "repos/demo-user/MyKOS/releases?per_page=30": [
                {
                    "tag_name": "v3.1.0",
                    "assets": [
                        {"name": "mykos.deb", "download_count": 7},
                        {"name": "mykos.exe", "download_count": 3},
                    ],
                }
            ],
        }

        def fake_gh_get(endpoint: str, *, timeout: int = 15):
            return responses.get(endpoint)

        with mock.patch("tools.git_tools._gh_api_get", side_effect=fake_gh_get):
            res = _github_repo_stats({})

        self.assertTrue(res["ok"])
        self.assertEqual(res["owner"], "demo-user")
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["totals"]["stars"], 5)
        self.assertEqual(res["totals"]["clones_14d"], 42)
        self.assertEqual(res["totals"]["views_uniques_14d"], 25)
        self.assertEqual(res["totals"]["release_downloads"], 10)

    def test_rejects_invalid_owner_or_repo(self) -> None:
        with self.assertRaises(ToolError):
            _github_repo_stats({"owner": "bad;rm -rf /"})
        with self.assertRaises(ToolError):
            _github_repo_stats({"repo": "../evil"})


if __name__ == "__main__":
    unittest.main()

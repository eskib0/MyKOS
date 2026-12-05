"""Pruebas unitarias para la integración de Amazon Bedrock (aws login SigV4 + API Key + Converse)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

APP_DIR = Path(__file__).resolve().parent.parent / "gateway" / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import bedrock  # noqa: E402
import server  # noqa: E402
from core import providers  # noqa: E402


class TestAmazonBedrockProvider(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.orig_file = bedrock.CREDENTIALS_FILE
        self.orig_home = bedrock.BEDROCK_HOME
        bedrock.BEDROCK_HOME = Path(self.tmpdir.name) / "bedrock"
        bedrock.BEDROCK_HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
        bedrock.CREDENTIALS_FILE = bedrock.BEDROCK_HOME / "credentials.json"
        bedrock.clear_bedrock_api_key()

    def tearDown(self) -> None:
        bedrock.clear_bedrock_api_key()
        bedrock.CREDENTIALS_FILE = self.orig_file
        bedrock.BEDROCK_HOME = self.orig_home
        self.tmpdir.cleanup()

    def test_region_validation_blocks_injection(self) -> None:
        self.assertEqual(bedrock.normalize_bedrock_region("eu-north-1"), "eu-north-1")
        self.assertEqual(bedrock.normalize_bedrock_region("  US-EAST-1 "), "us-east-1")
        for bad in ("eu-north-1@evil.com", "https://evil.com", "../etc", "eu-north", "eu_north_1"):
            with self.assertRaises(RuntimeError):
                bedrock.normalize_bedrock_region(bad)

    def test_sigv4_headers_double_encodes_colon_and_includes_session_token(self) -> None:
        url = "https://bedrock-runtime.eu-north-1.amazonaws.com/model/eu.anthropic.claude-sonnet-4-5-20250929-v1%3A0/converse"
        headers = bedrock._build_sigv4_headers(
            url,
            method="POST",
            body=b'{"messages":[]}',
            region="eu-north-1",
            access_key="ASIAEXAMPLE123",
            secret_key="secretExampleKey456",
            session_token="IQoJb3JpZ2luX2VjExampleToken",
            content_type="application/json",
        )
        self.assertIn("AWS4-HMAC-SHA256 Credential=ASIAEXAMPLE123/", headers["Authorization"])
        self.assertIn("/eu-north-1/bedrock/aws4_request", headers["Authorization"])
        self.assertIn("SignedHeaders=content-type;host;x-amz-date;x-amz-security-token", headers["Authorization"])
        self.assertEqual(headers["X-Amz-Security-Token"], "IQoJb3JpZ2luX2VjExampleToken")

    def test_aws_login_session_discovery_and_converse_tool_loop(self) -> None:
        bedrock._save_session_config({"mode": "aws_login", "profile": "mykos-bedrock", "region": "eu-north-1"})

        fake_creds = {
            "access_key": "ASIA_TEST_KEY",
            "secret_key": "SECRET_TEST_KEY",
            "session_token": "SESSION_TOKEN_TEST",
        }
        seen_urls: list[str] = []

        def fake_http_json(url, *, auth, method="GET", payload=None, timeout=45):
            seen_urls.append(url)
            self.assertEqual(auth["mode"], "sigv4")
            self.assertEqual(auth["region"], "eu-north-1")
            if "inference-profiles" in url:
                return {
                    "inferenceProfileSummaries": [
                        {
                            "inferenceProfileId": "eu.anthropic.claude-sonnet-4-5-20250929-v1:0",
                            "inferenceProfileName": "EU Claude Sonnet 4.5",
                            "status": "ACTIVE",
                        }
                    ]
                }
            if "foundation-models" in url:
                return {"modelSummaries": []}
            if "/converse" in url:
                return {
                    "output": {
                        "message": {
                            "role": "assistant",
                            "content": [
                                {
                                    "text": '{"kind":"answer","content":"Hola desde Bedrock con correo AWS.","tool_name":"","arguments":{}}'
                                }
                            ],
                        }
                    }
                }
            raise AssertionError(f"URL inesperada: {url}")

        with (
            patch.object(bedrock, "_export_aws_profile_credentials", return_value=fake_creds),
            patch.object(bedrock, "_http_json", side_effect=fake_http_json),
            patch.object(server, "update_activity", lambda *a, **k: None),
            patch.object(server, "save_assistant_message", lambda *a, **k: None),
        ):
            status = bedrock.bedrock_auth_status()
            self.assertTrue(status["authenticated"])
            self.assertIn("Cuenta AWS · Correo (eu-north-1)", status["auth_method"])

            catalog, authed, err = providers.bedrock_model_catalog(force=True)
            self.assertTrue(authed)
            self.assertEqual(err, "")
            self.assertTrue(any(m["name"] == "bedrock/eu.anthropic.claude-sonnet-4-5-20250929-v1:0" for m in catalog))

            res = server.run_model_until_result(
                "bedrock/eu.anthropic.claude-sonnet-4-5-20250929-v1:0",
                [{"role": "user", "content": "Saluda"}],
                "conv-bedrock-test",
                remote_worker=True,
            )
            self.assertTrue(res["done"])
            self.assertEqual(res["message"]["content"], "Hola desde Bedrock con correo AWS.")
            self.assertTrue(any("/model/eu.anthropic.claude-sonnet-4-5-20250929-v1%3A0/converse" in u for u in seen_urls))


if __name__ == "__main__":
    unittest.main()

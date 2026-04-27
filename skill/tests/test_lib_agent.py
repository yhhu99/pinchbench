from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib_agent import (  # noqa: E402
    _has_successful_assistant_turn,
    call_judge_api,
    ensure_agent_exists,
    mark_task_workspace_bootstrap_complete,
)


class AgentCustomProviderTests(unittest.TestCase):
    def test_custom_provider_uses_top_level_schema_and_auth_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            store_dir = tmp / "agents" / "bench-test"
            workspace = tmp / "workspace"
            captured: list[list[str]] = []

            def fake_run(command, *args, **kwargs):
                captured.append(list(command))
                if command[:3] == ["openclaw", "agents", "list"]:
                    return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
                if command[:3] == ["openclaw", "agents", "add"]:
                    return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

            with patch("lib_agent.subprocess.run", side_effect=fake_run), patch(
                "lib_agent._get_agent_store_dir", return_value=store_dir
            ):
                created = ensure_agent_exists(
                    "bench-test",
                    "gpt-5-mini",
                    workspace,
                    base_url="https://models.example/v1",
                    api_key="secret-key",
                )

            self.assertTrue(created)
            add_command = next(cmd for cmd in captured if cmd[:3] == ["openclaw", "agents", "add"])
            self.assertIn("custom/gpt-5-mini", add_command)

            models = json.loads((store_dir / "agent" / "models.json").read_text())
            self.assertIn("providers", models)
            self.assertNotIn("models", models)
            provider = models["providers"]["custom"]
            self.assertEqual(provider["baseUrl"], "https://models.example/v1")
            self.assertEqual(provider["apiKey"], "OPENAI_API_KEY")
            self.assertEqual(provider["models"][0]["id"], "gpt-5-mini")

            auth = json.loads((store_dir / "agent" / "auth-profiles.json").read_text())
            self.assertEqual(auth["profiles"]["custom:default"]["key"], "secret-key")


class BootstrapStateTests(unittest.TestCase):
    def test_mark_task_workspace_bootstrap_complete_writes_state_and_removes_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            (workspace / "BOOTSTRAP.md").write_text("onboarding", encoding="utf-8")

            mark_task_workspace_bootstrap_complete(workspace)

            self.assertFalse((workspace / "BOOTSTRAP.md").exists())
            state = json.loads((workspace / ".openclaw" / "workspace-state.json").read_text())
            self.assertEqual(state["version"], 1)
            self.assertIn("setupCompletedAt", state)
            for name in ["AGENTS.md", "SOUL.md", "TOOLS.md", "IDENTITY.md", "USER.md", "HEARTBEAT.md"]:
                self.assertTrue((workspace / name).exists())


class TranscriptStatusTests(unittest.TestCase):
    def test_successful_assistant_turn_requires_non_error_content(self) -> None:
        self.assertFalse(_has_successful_assistant_turn([]))
        self.assertFalse(
            _has_successful_assistant_turn(
                [
                    {
                        "type": "message",
                        "message": {
                            "role": "assistant",
                            "stopReason": "error",
                            "content": [{"type": "text", "text": "failed"}],
                        },
                    }
                ]
            )
        )
        self.assertTrue(
            _has_successful_assistant_turn(
                [
                    {
                        "type": "message",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "toolCall", "name": "Read", "arguments": {}}],
                        },
                    }
                ]
            )
        )


class JudgeEndpointTests(unittest.TestCase):
    def test_call_judge_api_custom_base_url_uses_openai_compat_endpoint(self) -> None:
        with patch(
            "lib_agent._judge_via_openai_compat",
            return_value={"status": "success", "text": "{}"},
        ) as mock_call:
            result = call_judge_api(
                prompt="grade this",
                model="openrouter/vendor/model",
                timeout_seconds=7,
                base_url="https://judge.example/v1/",
                api_key="judge-secret",
            )

        self.assertEqual(result["status"], "success")
        args = mock_call.call_args.args
        self.assertEqual(args[1], "vendor/model")
        self.assertEqual(args[2], "https://judge.example/v1/chat/completions")
        self.assertEqual(args[3], "judge-secret")
        self.assertEqual(args[4], 7)


if __name__ == "__main__":
    unittest.main()

"""Default-model and CLI-effort regressions without launching an LLM request."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pydantic import ValidationError

from app.config import Settings
from app.services import copilot, higgsfield_gateway


ROOT = Path(__file__).resolve().parents[2]


class DefaultSettingsTests(unittest.TestCase):
    def test_default_is_copilot_fusion_at_max_effort(self):
        with patch.dict(os.environ, {}, clear=True):
            settings = Settings(_env_file=None)
        self.assertEqual(settings.copilot_model, "hydrafusion-max")
        self.assertEqual(settings.copilot_reasoning_effort, "high")
        self.assertEqual(
            copilot._resolve_model_args(settings.copilot_model),
            ["--model", "hydrafusion-max", "--experimental"],
        )

    def test_environment_can_override_model_and_effort(self):
        with patch.dict(os.environ, {
            "COPILOT_MODEL": "claude-sonnet-5.5",
            "COPILOT_REASONING_EFFORT": "medium",
        }, clear=True):
            settings = Settings(_env_file=None)
        self.assertEqual(settings.copilot_model, "claude-sonnet-5.5")
        self.assertEqual(settings.copilot_reasoning_effort, "medium")

    def test_empty_effort_leaves_the_cli_setting_untouched(self):
        with patch.dict(os.environ, {"COPILOT_REASONING_EFFORT": ""}, clear=True):
            settings = Settings(_env_file=None)
        self.assertEqual(settings.copilot_reasoning_effort, "")

    def test_invalid_effort_is_rejected_before_launch(self):
        with patch.dict(os.environ, {"COPILOT_REASONING_EFFORT": "typo"}, clear=True):
            with self.assertRaises(ValidationError):
                Settings(_env_file=None)

    def test_deployment_scripts_use_the_same_defaults(self):
        for filename in ("deploy.sh", "update.sh"):
            source = (ROOT / filename).read_text(encoding="utf-8")
            with self.subTest(script=filename):
                self.assertIn('COPILOT_MODEL="hydrafusion-max"', source)
                self.assertIn('COPILOT_REASONING_EFFORT="high"', source)
                self.assertIn('"COPILOT_MODEL=$COPILOT_MODEL"', source)
                self.assertIn('"COPILOT_REASONING_EFFORT=$COPILOT_REASONING_EFFORT"', source)

    def test_container_pins_the_current_cli(self):
        self.assertIn("ARG COPILOT_CLI_VERSION=1.0.117", (ROOT / "Dockerfile").read_text())


class CliDefaultArgumentsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"COPILOT_HOME": home}))
        self.enterContext(patch.object(copilot.settings, "copilot_model", "hydrafusion-max"))
        self.enterContext(patch.object(copilot.settings, "copilot_reasoning_effort", "high"))
        self.enterContext(patch.object(copilot, "_find_cli", return_value="/mock/copilot"))
        self.enterContext(patch("app.services.blob_storage.restore_data_from_storage", return_value=0))
        self.calls = []

        async def fake_stream(args):
            self.calls.append(args)
            yield "test response"

        self.enterContext(patch.object(copilot, "_run_jsonl_stream", fake_stream))

    async def collect(self, runner, **kwargs):
        chunks = [chunk async for chunk in runner("test prompt", **kwargs)]
        self.assertEqual(chunks, ["test response"])
        return self.calls[-1]

    def assert_default_arguments(self, args):
        self.assertEqual(args[args.index("--model") + 1], "hydrafusion-max")
        self.assertIn("--experimental", args)
        self.assertNotIn("--context", args)
        self.assertNotIn("--reasoning-effort", args)

    async def test_code_chat_uses_the_default(self):
        args = await self.collect(copilot.run_code_chat)
        self.assert_default_arguments(args)

    async def test_plan_mode_uses_the_default(self):
        args = await self.collect(copilot.run_plan_mode, agent_name="test-agent")
        self.assert_default_arguments(args)
        self.assertEqual(args[args.index("--agent") + 1], "test-agent")

    async def test_headless_runs_disable_higgsfield(self):
        for runner in (copilot.run_code_chat, copilot.run_plan_mode):
            with self.subTest(runner=runner.__name__):
                args = await self.collect(runner, agent_name="story-video-generator")
                self.assertEqual(args[args.index("--disable-mcp-server") + 1], "higgsfield")

    async def test_a_run_its_owner_can_approve_reaches_higgsfield_through_the_gateway(self):
        run = higgsfield_gateway.Run(ask=None, session=None)
        args = await self.collect(copilot.run_code_chat, higgsfield=run)
        self.assertNotIn("--disable-mcp-server", args)
        server = json.loads(args[args.index("--additional-mcp-config") + 1])["mcpServers"]["higgsfield"]
        self.assertTrue(server["url"].startswith("http://127.0.0.1:"))
        self.assertGreater(server["timeout"], copilot.settings.approval_timeout * 1000)

    async def test_explicit_model_override_still_wins(self):
        args = await self.collect(copilot.run_code_chat, model_name="gpt-6.3-astra")
        self.assertEqual(args[args.index("--model") + 1], "gpt-6.3-astra")
        self.assertNotIn("--context", args)
        self.assertNotIn("--experimental", args)
        self.assertEqual(args[args.index("--reasoning-effort") + 1], "high")
        args = await self.collect(copilot.run_code_chat, model_name="claude-opus-5.6-1m")
        self.assertEqual(args[args.index("--model") + 1], "claude-opus-5.6")
        self.assertEqual(args[args.index("--context") + 1], "long_context")
        self.assertEqual(args[args.index("--reasoning-effort") + 1], "high")

    async def test_effort_override_applies_in_both_modes(self):
        with patch.object(copilot.settings, "copilot_reasoning_effort", "medium"):
            for runner in (copilot.run_code_chat, copilot.run_plan_mode):
                args = await self.collect(runner, model_name="claude-opus-5.6")
                self.assertEqual(args[args.index("--reasoning-effort") + 1], "medium")

    async def test_empty_effort_omits_the_flag_in_both_modes(self):
        with patch.object(copilot.settings, "copilot_reasoning_effort", ""):
            for runner in (copilot.run_code_chat, copilot.run_plan_mode):
                args = await self.collect(runner, model_name="claude-opus-5.6")
                self.assertNotIn("--reasoning-effort", args)

    async def test_non_reasoning_choices_omit_effort_and_report_the_effective_setting(self):
        for model in ("claude-haiku-4.5", "auto", "hydrafusion-max"):
            for runner in (copilot.run_code_chat, copilot.run_plan_mode):
                with patch.object(copilot, "_emit_log") as emit, self.assertLogs(copilot.logger, level="INFO"):
                    args = await self.collect(runner, model_name=model)
                self.assertEqual(args[args.index("--model") + 1], model)
                self.assertNotIn("--reasoning-effort", args)
                start = next(call.args[0] for call in emit.call_args_list if call.args[0]["type"] == "process_start")
                self.assertEqual(start["reasoning_effort"], "")

    async def test_fusion_does_not_leave_experimental_mode_on(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"COPILOT_HOME": home}):
            settings = Path(home, "settings.json")

            async def cli(args):
                saved = json.loads(settings.read_text()) if settings.exists() else {}
                if "--experimental" in args:
                    saved["experimental"] = True
                settings.write_text(json.dumps(saved))
                yield "test response"

            for before in ({"theme": "dark"}, {"experimental": False}):
                with self.subTest(before=before), patch.object(copilot, "_run_jsonl_stream", cli):
                    settings.write_text(json.dumps(before))
                    self.assertEqual(
                        [chunk async for chunk in copilot.run_code_chat("hi", model_name="hydrafusion-max")],
                        ["test response"],
                    )
                    self.assertEqual(json.loads(settings.read_text()), before)

            settings.write_text("{}")
            with patch.object(copilot, "_run_jsonl_stream", cli):
                first, second = copilot.run_code_chat("a"), copilot.run_code_chat("b")
                await anext(first)
                await anext(second)
                await first.aclose()
                await second.aclose()
            self.assertEqual(json.loads(settings.read_text()), {})


if __name__ == "__main__":
    unittest.main()
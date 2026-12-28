"""Reading an agent run's output, against a stand-in for the Copilot CLI."""

import json
import os
import sys
import unittest
from unittest.mock import patch

from app.services import copilot


def delta(text):
    return {"type": "assistant.message_delta", "data": {"deltaContent": text}}


def tool(name):
    return {"type": "tool.execution_start", "data": {"toolName": name, "arguments": {}}}


def complete(summary):
    return {"type": "session.task_complete", "data": {"summary": summary}}


class AgentStreamTests(unittest.IsolatedAsyncioTestCase):
    async def run_cli(self, script: str) -> str:
        with patch.object(copilot.settings, "workspace_dir", os.getcwd()):
            chunks = [chunk async for chunk in copilot._run_jsonl_stream([sys.executable, "-c", script])]
        return "".join(chunk for chunk in chunks if not chunk.startswith(copilot.TOOL_EVENT_PREFIX))

    async def reply(self, *events) -> str:
        return await self.run_cli(f"print({chr(10).join(json.dumps(event) for event in events)!r})")

    async def test_an_answer_given_only_on_completion_is_shown(self):
        self.assertIn("Plan: 12 credits", await self.reply(tool("task_complete"), complete("Plan: 12 credits")))
        shown = await self.reply(delta("Checking."), tool("bash"), tool("task_complete"), complete("Plan: 12 credits"))
        self.assertIn("Plan: 12 credits", shown)

    async def test_an_answer_already_written_is_not_repeated(self):
        shown = await self.reply(tool("bash"), delta("Plan: 12 credits"), tool("task_complete"), complete("Done."))
        self.assertEqual(shown, "Plan: 12 credits")

    async def test_a_fusion_draft_is_replaced_by_the_chosen_answer(self):
        def text(kind, message, content, **fusion):
            key = "deltaContent" if kind == "assistant.message_delta" else "content"
            return {"type": kind, "data": {"messageId": message, key: content, "fusion": {"fusionId": "f", **fusion}}}

        draft = text("assistant.message_delta", "m1", "Draft: 10 credits", phaseKind="primary")
        chosen = text("assistant.message", "m2", "Final: 12 credits", commitId="c")
        self.assertEqual(await self.reply(draft, tool("task_complete"), chosen, complete("Done.")), "Final: 12 credits")

        streamed = text("assistant.message_delta", "m2", "Final: 12 credits", commitId="c")
        self.assertEqual(await self.reply(draft, streamed, chosen), "Final: 12 credits")

    async def test_agents_do_not_receive_the_apps_own_secrets(self):
        script = (
            "import json, os; names = [n for n in ('TELEGRAM_WEBHOOK_SECRET', 'CRON_SECRET', 'GH_TOKEN') if n in os.environ]; "
            "print(json.dumps({'type': 'assistant.message_delta', 'data': {'deltaContent': ','.join(names)}}))"
        )
        secrets = {"TELEGRAM_WEBHOOK_SECRET": "a", "CRON_SECRET": "b", "GH_TOKEN": "c"}
        with patch.dict(os.environ, secrets):
            self.assertEqual(await self.run_cli(script), "GH_TOKEN")


if __name__ == "__main__":
    unittest.main()

"""Approvals, next-step buttons and replies that reach the right agent."""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.error import BadRequest, TimedOut

from app.services import telegram_approvals, telegram_bot, telegram_chat
from app.services.higgsfield_gateway import Answer

CHAT = 42
STICKY = "---\nname: story-designer\ntools: [read, higgsfield/*]\ncontinues-in-chat: true\n---\nDesign."
PLAIN = "---\nname: stocks\ntools: [read]\n---\nStocks."


def message(text: str, username: str = "Owner") -> dict:
    return {"update_id": 1, "message": {
        "message_id": 5, "date": int(time.time()), "chat": {"id": CHAT, "type": "private"},
        "from": {"id": 9, "is_bot": False, "first_name": "O", "username": username}, "text": text,
    }}


def tap(data: str, username: str = "Owner") -> dict:
    return {"update_id": 2, "callback_query": {
        "id": "q", "chat_instance": "c", "data": data, "message": message("")["message"],
        "from": {"id": 9, "is_bot": False, "first_name": "O", "username": username},
    }}


class BotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.workspace = Path(folder.name)
        agents = self.workspace / ".github/agents"
        agents.mkdir(parents=True)
        (agents / "story-designer.agent.md").write_text(STICKY)
        (agents / "stocks.agent.md").write_text(PLAIN)
        self.bot = AsyncMock()
        self.bot.send_message.return_value = SimpleNamespace(message_id=77)
        self.bot.get_webhook_info.return_value = SimpleNamespace(url="")
        self.runs: list[dict] = []
        self.reply = "Shall I make these 6 pictures for 12 credits?"

        async def run(prompt, agent_name=None, *, model_name=None, history=None, higgsfield=None):
            self.runs.append({
                "prompt": prompt, "agent": agent_name, "model": model_name,
                "history": history, "higgsfield": higgsfield,
            })
            yield self.reply

        for target, name, value in (
            (telegram_bot, "Bot", lambda *_: self.bot),
            (telegram_bot.Update, "de_json", self.parse),
            (telegram_bot.copilot, "run_code_chat", run),
            (telegram_bot.settings, "workspace_dir", folder.name),
            (telegram_bot.settings, "telegram_allowed_users", ["@owner"]),
            (telegram_bot.settings, "telegram_webhook_secret", "secret"),
            (telegram_bot.settings, "approval_timeout", 5),
            (telegram_bot, "_MIN_SEND_GAP_SEC", 0),
            (telegram_chat, "_chats", {}),
            (telegram_bot, "_chat_locks", {}),
            (telegram_bot.higgsfield, "is_connected", lambda: False),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def parse(data, _bot, real=telegram_bot.Update.de_json):
        return real(data, None)

    def texts(self) -> str:
        return "\n".join(str(call.kwargs.get("text")) for call in self.bot.send_message.await_args_list)

    async def send(self, update: dict) -> None:
        await telegram_bot._handle_telegram_message_inner(update)

    def forget_process(self) -> None:
        """As after a scale to zero: only stored state is left."""
        telegram_chat._chats.clear()

    async def test_a_reply_goes_back_to_the_agent_that_asked_even_after_a_restart(self):
        await self.send(message("/agent story-designer --model hydrafusion-max Krishna lifts Govardhan"))
        self.forget_process()
        await self.send(message("yes, make them"))
        reply = self.runs[-1]
        self.assertEqual((reply["agent"], reply["model"]), ("story-designer", "hydrafusion-max"))
        self.assertIn("6 pictures for 12 credits", reply["history"])

    async def test_other_agents_and_clear_do_not_keep_the_chat(self):
        for first in ("/agent stocks AAPL", "/clear"):
            with self.subTest(first=first):
                await self.send(message("/agent story-designer Krishna"))
                await self.send(message(first))
                await self.send(message("hello"))
                self.assertIsNone(self.runs[-1]["agent"])

    async def test_a_reply_streamed_into_a_message_is_not_called_missing(self):
        async def run(*_args, **_kwargs):
            yield "Here is "
            await asyncio.sleep(0.01)
            yield "the plan."

        with (
            patch.object(telegram_bot.copilot, "run_code_chat", run),
            patch.object(telegram_bot, "EDIT_INTERVAL_SEC", 0),
        ):
            await self.send(message("/agent stocks AAPL"))
        self.assertIn("Here is", self.texts())
        self.assertNotIn("No response", self.texts())

    async def test_a_long_formatted_reply_is_kept_up_to_date_as_it_is_written(self):
        chat: dict[int, tuple] = {}

        async def send_message(text, entities=(), **_kwargs):
            chat[len(chat)] = text, [entity.type.value for entity in entities or ()]
            return SimpleNamespace(message_id=len(chat) - 1)

        async def edit_message_text(message_id, text, entities=(), **_kwargs):
            if next(failures, None):
                raise TimedOut()
            chat[message_id] = text, [entity.type.value for entity in entities or ()]

        async def run(*_args, **_kwargs):
            yield "**Pla"
            yield "n**\n\n" + "word " * 700
            yield f"{telegram_bot.TOOL_EVENT_PREFIX}create|Creating a_b_c.md\n"
            yield "```\n" + "code\n" * 300 + "```\n**End**"

        failures = iter([True, True])
        self.bot.send_message, self.bot.edit_message_text = send_message, edit_message_text
        with (
            patch.object(telegram_bot.copilot, "run_code_chat", run),
            patch.object(telegram_bot, "EDIT_INTERVAL_SEC", 0),
        ):
            await self.send(message("/agent stocks AAPL"))
        (first, first_formats), (second, second_formats) = chat.values()
        self.assertTrue(first.startswith("Plan\n\nword word"))
        self.assertTrue(first.endswith("⚡ Creating a_b_c.md"))
        self.assertTrue(second.startswith("code\ncode") and second.endswith("End"))
        self.assertEqual((first_formats, second_formats), (["bold"], ["pre", "bold"]))

    async def test_a_message_whose_formatting_is_refused_is_sent_plain(self):
        self.bot.send_message.side_effect = [BadRequest("Entity_bounds_invalid"), SimpleNamespace(message_id=1)]
        self.assertIsNotNone(await telegram_bot.send_markdown(self.bot, CHAT, "**Plan**"))
        sent = self.bot.send_message.await_args.kwargs
        self.assertEqual((sent["text"], "entities" in sent), ("Plan", False))

    async def test_history_keeps_the_end_of_a_long_reply(self):
        self.reply = "research " * 2000 + "Total: 12 credits. Go ahead?"
        await self.send(message("/agent story-designer Krishna"))
        await self.send(message("yes"))
        self.assertIn("Total: 12 credits. Go ahead?", self.runs[-1]["history"])

    async def test_a_run_block_becomes_a_button_that_works_once(self):
        self.reply = "Step 1 is done.\n```run\n/agent story-designer Book: krishna\n```"
        await self.send(message("/agent stocks AAPL"))
        reply, offer = (call.kwargs for call in self.bot.send_message.await_args_list)
        self.assertEqual(reply["text"], "Step 1 is done.")
        self.assertIn("/agent story-designer Book: krishna", offer["text"])
        button = offer["reply_markup"].inline_keyboard[0][0]
        self.assertIn("story-designer", button.text)
        self.forget_process()
        await self.send(tap(button.callback_data, "stranger"))
        self.assertEqual(len(self.runs), 1)
        await self.send(tap(button.callback_data))
        await self.send(tap(button.callback_data))
        run, = self.runs[1:]
        self.assertEqual((run["prompt"].splitlines()[0], run["history"]), ("Book: krishna", ""))

    async def test_review_files_from_this_run_are_sent_into_the_chat(self):
        review = self.workspace / "output/childrens-books/krishna/review"
        review.mkdir(parents=True)
        (review / "old.jpg").write_bytes(b"x")
        import os
        os.utime(review / "old.jpg", (1, 1))

        async def run(*_args, **_kwargs):
            (review / "pages.jpg").write_bytes(b"x")
            (review / "scene-01.mp4").write_bytes(b"x")
            yield "Review these."

        with patch.object(telegram_bot.copilot, "run_code_chat", run):
            await self.send(message("/agent story-designer Krishna"))
        self.assertEqual(self.bot.send_photo.await_count, 1)
        self.assertIn("pages.jpg", self.bot.send_photo.await_args.kwargs["caption"])
        self.assertEqual(self.bot.send_video.await_count, 1)

    async def test_higgsfield_is_offered_only_to_its_agents_when_connected(self):
        with patch.object(telegram_bot.higgsfield, "is_connected", lambda: True):
            await self.send(message("/agent story-designer Krishna"))
            self.assertFalse(self.runs[-1]["higgsfield"].replying)
            await self.send(message("yes, make them"))
            self.assertTrue(self.runs[-1]["higgsfield"].replying)
            await self.send(message("/agent stocks AAPL"))
            self.assertIsNone(self.runs[-1]["higgsfield"])
            with patch.object(telegram_bot.settings, "telegram_allowed_users", []):
                await self.send(message("/agent story-designer Krishna"))
                self.assertIsNone(self.runs[-1]["higgsfield"])
                self.assertIn("isn't connected", self.texts())

    async def approve(self, *taps: dict) -> Answer:
        pending = asyncio.create_task(telegram_approvals.ask(self.bot, CHAT, "Story video guard: page 2, 2 credits."))
        await asyncio.sleep(0.01)
        self.token = next(iter(telegram_approvals._waiting))
        for update in taps:
            update["callback_query"]["data"] += self.token
            await self.send(update)
        return await pending

    async def test_only_the_owners_tap_answers_a_paid_request(self):
        self.assertIs(await self.approve(tap("approve:")), Answer.APPROVED)
        self.assertIn("Page 2, 2 credits.", self.texts())
        self.assertIs(await self.approve(tap("decline:")), Answer.DECLINED)
        self.assertIs(await self.approve(tap("approve:", "stranger"), tap("decline:")), Answer.DECLINED)

    async def test_an_unanswered_request_expires_and_a_late_tap_does_nothing(self):
        with patch.object(telegram_bot.settings, "approval_timeout", 0.05):
            self.assertIs(await self.approve(), Answer.EXPIRED)
        await self.send(tap(f"approve:{self.token}"))
        self.assertIn("no longer waiting", self.bot.answer_callback_query.await_args.kwargs["text"])

    async def test_a_request_that_cannot_be_shown_is_not_approved(self):
        self.bot.send_message.side_effect = RuntimeError("Telegram is down")
        self.assertIs(await telegram_approvals.ask(self.bot, CHAT, "page 2"), Answer.UNSENT)


if __name__ == "__main__":
    unittest.main()

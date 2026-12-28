"""Asks the owner, in Telegram, to approve each paid request."""

import asyncio
import logging
import secrets
from dataclasses import dataclass

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup

from app.config import settings
from app.services.higgsfield_gateway import Answer
from app.services.telegram_format import escape

logger = logging.getLogger(__name__)

APPROVE, DECLINE = "approve", "decline"
_PREFIX = "Story video guard: "
_OUTCOMES = {
    Answer.APPROVED: "✅ Approved",
    Answer.DECLINED: "✖️ Declined. Nothing was sent or charged.",
    Answer.EXPIRED: "⌛ No answer in time. Nothing was sent or charged.",
    None: "⏹ No longer needed: the agent stopped waiting. Nothing was sent or charged.",
}


@dataclass
class _Waiting:
    chat_id: int
    answer: asyncio.Future


_waiting: dict[str, _Waiting] = {}
# Strong references, so message updates aren't garbage collected midway.
_updates: set[asyncio.Task] = set()


def missing_setup() -> str | None:
    """What still leaves the bot open to other people, if anything.

    Without the allow-list anyone could approve spending, and without the
    webhook secret anyone could forge an approval.
    """
    if not settings.telegram_allowed_users:
        return "TELEGRAM_ALLOWED_USERS"
    if not settings.telegram_webhook_secret:
        return "TELEGRAM_WEBHOOK_SECRET"
    return None


async def ask(bot: Bot, chat_id: int, request: str) -> Answer:
    """Show one paid request with Approve and Decline, and wait for the tap."""
    text = request.removeprefix(_PREFIX)
    text = f"{text[:1].upper()}{text[1:]}"[:3500]
    token = secrets.token_urlsafe(12)
    waiting = _Waiting(chat_id, asyncio.get_running_loop().create_future())
    _waiting[token] = waiting
    outcome: Answer | None = None
    message = None
    try:
        message = await _send(bot, chat_id, f"💳 **Paid Higgsfield request**\n\n{escape(text)}", InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Approve", callback_data=f"{APPROVE}:{token}"),
            InlineKeyboardButton("✖️ Decline", callback_data=f"{DECLINE}:{token}"),
        ]]))
        if message is None:
            return Answer.UNSENT
        try:
            outcome = await asyncio.wait_for(waiting.answer, settings.approval_timeout)
        except TimeoutError:
            outcome = Answer.EXPIRED
        return outcome
    finally:
        _waiting.pop(token, None)
        if message is not None:
            # A separate task, because this request may be being cancelled.
            update = asyncio.create_task(_show_outcome(bot, chat_id, message.message_id, text, outcome))
            _updates.add(update)
            update.add_done_callback(_updates.discard)


async def _send(bot: Bot, chat_id: int, markdown: str, keyboard: InlineKeyboardMarkup):
    from app.services.telegram_bot import send_markdown
    return await send_markdown(bot, chat_id, markdown, reply_markup=keyboard)


async def _show_outcome(bot: Bot, chat_id: int, message_id: int, text: str, outcome: Answer | None) -> None:
    from app.services.telegram_bot import edit_markdown
    await edit_markdown(bot, chat_id, message_id, f"**{_OUTCOMES[outcome]}**\n\n{escape(text)}")


def answer(action: str, token: str, chat_id: int) -> str:
    """Record a tap; returns the short notice Telegram shows for it."""
    waiting = _waiting.get(token)
    if waiting is None or waiting.chat_id != chat_id or waiting.answer.done():
        return "This request is no longer waiting. Nothing was sent."
    approved = action == APPROVE
    waiting.answer.set_result(Answer.APPROVED if approved else Answer.DECLINED)
    return "Approved" if approved else "Declined"

"""What the bot remembers about each chat, kept in storage.

The app scales to zero minutes after a run, so a reply such as "yes, make them"
often reaches a new process.
"""

import json
import logging
import secrets
from dataclasses import asdict, dataclass, field

from app.services import blob_storage

logger = logging.getLogger(__name__)

MAX_TURNS = 10            # user + assistant pairs kept
MAX_MESSAGE_CHARS = 6000  # kept from the end of a message, where plans and questions are
MAX_HISTORY_CHARS = 12000
_MAX_COMMANDS = 20


@dataclass
class Chat:
    history: list[list[str]] = field(default_factory=list)  # [role, text]
    # The agent and model a plain reply continues with, if any.
    agent: str | None = None
    model: str | None = None
    # Commands behind buttons, by button id.
    commands: dict[str, str] = field(default_factory=dict)

    def record(self, role: str, text: str) -> None:
        self.history.append([role, text[-MAX_MESSAGE_CHARS:]])
        del self.history[: -MAX_TURNS * 2]

    def transcript(self) -> str:
        """Recent messages, oldest first, within the size limit."""
        lines: list[str] = []
        total = 0
        for role, text in reversed(self.history):
            line = f"{'User' if role == 'user' else 'Assistant'}: {text}"
            total += len(line)
            if total > MAX_HISTORY_CHARS:
                break
            lines.append(line)
        return "\n".join(reversed(lines))

    def add_command(self, text: str) -> str:
        token = secrets.token_urlsafe(9)
        self.commands[token] = text
        for old in list(self.commands)[:-_MAX_COMMANDS]:
            del self.commands[old]
        return token


_chats: dict[int, Chat] = {}


def _blob(chat_id: int) -> str:
    return f"sessions/telegram/{chat_id}.json"


def get(chat_id: int) -> Chat:
    if chat_id not in _chats:
        try:
            _chats[chat_id] = Chat(**json.loads(blob_storage.get_blob_content(_blob(chat_id))))
        except Exception as exc:
            # A chat's first message, or storage is unavailable.
            logger.debug("Starting chat %s without a saved history (%s)", chat_id, type(exc).__name__)
            _chats[chat_id] = Chat()
    return _chats[chat_id]


def save(chat_id: int) -> None:
    try:
        blob_storage.upload_blob(
            _blob(chat_id), json.dumps(asdict(get(chat_id))).encode(), "application/json",
        )
    except Exception:
        logger.exception("Couldn't save the history of chat %s", chat_id)


def clear(chat_id: int) -> None:
    _chats[chat_id] = Chat()
    save(chat_id)

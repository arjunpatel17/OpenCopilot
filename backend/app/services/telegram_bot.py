import asyncio
import logging
import re
import time
import httpx
from contextlib import AsyncExitStack
from functools import partial
from pathlib import Path
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, Bot
from telegram.constants import ChatAction
from telegram.error import RetryAfter, TimedOut, NetworkError
from app.models.agent import AgentDetail
from app.services import (
    agent_parser, copilot, higgsfield, higgsfield_gateway, replica_lease, telegram_approvals, telegram_chat,
)
from app.services.copilot import TOOL_EVENT_PREFIX
from app.config import settings

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

AGENT_CMD_PREFIX = "/agent "
MODEL_FLAG_RE = re.compile(r'--model\s+(\S+)')

# An agent offers a next command as a ```run block; the bot turns it into a button.
RUN_BLOCK_RE = re.compile(r"```run[ \t]*\n(/.+?)\n?```", re.DOTALL)
RUN_ACTION = "run"
MAX_RUN_BUTTONS = 3
MAX_COMMAND_CHARS = 3500

# Files an agent leaves in output/<collection>/<item>/review/ are sent into the
# chat, so pictures and clips can be judged before anything more is paid for.
REVIEW_GLOB = "*/*/review/*"
REVIEW_SENDERS = {
    ".jpg": "photo", ".jpeg": "photo", ".png": "photo", ".mp4": "video", ".mp3": "audio", ".m4a": "audio",
}
MAX_REVIEW_FILES = 10
MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_UPLOAD_BYTES = 50 * 1024 * 1024

# ---------------------------------------------------------------------------
#  Telegram flood-control protection
# ---------------------------------------------------------------------------
#
# Long agent runs (esp. the stocks-social-media agent running across 10+
# tickers with nested sub-agents) emit hundreds of tool events. Each time
# the streamed response_text overflows Telegram's 4096-char limit, the
# streaming loop creates a NEW message via bot.send_message(...). Many
# back-to-back send_message calls trip Telegram's per-chat rate limit
# (~1 msg/sec sustained) and the API returns RetryAfter.
#
# To stay below the limit and to recover gracefully when we hit it anyway,
# every send and edit inside the long-running streaming path goes through
# the two helpers below. They:
#   1. Enforce a minimum gap between new-message creations per chat.
#   2. Catch RetryAfter (and the transient TimedOut/NetworkError), sleep
#      `e.retry_after + 1` seconds, retry once, and swallow on second
#      failure so a single missed update never kills the agent stream.
# ---------------------------------------------------------------------------

_chat_last_send_ts: dict[int, float] = {}
# 0.5s gap keeps us well under Telegram's ~1 msg/sec sustained limit while
# still feeling responsive to the user.
_MIN_SEND_GAP_SEC = 0.5
# Seconds between edits of the message being streamed.
EDIT_INTERVAL_SEC = 2
# Cap retries so a persistently-throttled chat doesn't queue forever.
_MAX_RETRY_WAIT_SEC = 60

# Tool events shown in chat when telegram_tool_verbosity == "brief".
# Everything else is dropped from the chat (still kept in history + logs).
# Pick high-signal events that map to user-visible progress.
_BRIEF_TOOL_NAMES = {
    "task",          # sub-agent invocation
    "report_intent", # high-level action description from the agent
    "create",        # new file created
    "agent",         # nested agent run
    "edit",          # existing file modified
}


def _should_show_tool_event(tool_name: str) -> bool:
    """Decide whether a `⚡ {tool_name}` line should be rendered in the chat."""
    verbosity = (settings.telegram_tool_verbosity or "brief").lower()
    if verbosity == "verbose":
        return True
    if verbosity == "silent":
        return False
    # Default "brief".
    return tool_name in _BRIEF_TOOL_NAMES


async def _send_safe(
    bot: Bot,
    chat_id: int,
    text: str,
    **kwargs,
):
    """Throttled bot.send_message with RetryAfter handling.

    Enforces _MIN_SEND_GAP_SEC between new messages to the same chat and
    transparently waits + retries once on RetryAfter. Returns the Telegram
    Message object on success, None on any failure (failures are logged,
    never re-raised).
    """
    # Throttle: wait until at least _MIN_SEND_GAP_SEC has elapsed since the
    # last successful send to this chat.
    last = _chat_last_send_ts.get(chat_id, 0.0)
    gap = time.monotonic() - last
    if gap < _MIN_SEND_GAP_SEC:
        await asyncio.sleep(_MIN_SEND_GAP_SEC - gap)

    try:
        msg = await bot.send_message(chat_id=chat_id, text=text, **kwargs)
        _chat_last_send_ts[chat_id] = time.monotonic()
        return msg
    except RetryAfter as e:
        wait = min(float(e.retry_after) + 1.0, _MAX_RETRY_WAIT_SEC)
        logger.warning(
            "Telegram RetryAfter %.1fs on send to chat %s; pausing",
            wait, chat_id,
        )
        await asyncio.sleep(wait)
        try:
            msg = await bot.send_message(chat_id=chat_id, text=text, **kwargs)
            _chat_last_send_ts[chat_id] = time.monotonic()
            return msg
        except Exception as e2:
            logger.error(
                "Telegram send_message still failing after RetryAfter retry: %s", e2
            )
            return None
    except (TimedOut, NetworkError) as e:
        logger.warning("Telegram network error on send to chat %s: %s", chat_id, e)
        return None
    except Exception as e:
        logger.warning("Telegram send_message unexpected error for chat %s: %s", chat_id, e)
        return None


async def _edit_safe(
    bot: Bot,
    chat_id: int,
    message_id: int,
    text: str,
    **kwargs,
) -> None:
    """bot.edit_message_text with RetryAfter handling.

    Failures (including the common "message is not modified" no-op edit
    error) are logged at debug and never re-raised, so the streaming loop
    cannot be killed by a transient Telegram error.
    """
    try:
        await bot.edit_message_text(
            chat_id=chat_id, message_id=message_id, text=text, **kwargs
        )
        return
    except RetryAfter as e:
        wait = min(float(e.retry_after) + 1.0, _MAX_RETRY_WAIT_SEC)
        logger.warning(
            "Telegram RetryAfter %.1fs on edit in chat %s; pausing",
            wait, chat_id,
        )
        await asyncio.sleep(wait)
        try:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=message_id, text=text, **kwargs
            )
        except Exception:
            pass
    except (TimedOut, NetworkError) as e:
        logger.debug("Telegram network error on edit in chat %s: %s", chat_id, e)
    except Exception:
        # edit_message_text raises 'message is not modified' when the text
        # hasn't changed; that's an expected no-op for our streaming loop.
        pass


def _escape_md(text: str) -> str:
    """Escape Telegram Markdown v1 special characters in plain text."""
    for ch in ('_', '*', '`', '['):
        text = text.replace(ch, f'\\{ch}')
    return text

# ========== Per-chat concurrency locks ==========

_chat_locks: dict[int, asyncio.Lock] = {}


def _get_chat_lock(chat_id: int) -> asyncio.Lock:
    """Get or create an asyncio.Lock for a Telegram chat.

    Ensures only one copilot invocation runs per chat at a time.
    """
    if chat_id not in _chat_locks:
        _chat_locks[chat_id] = asyncio.Lock()
    return _chat_locks[chat_id]


def _is_user_allowed(username: str | None) -> bool:
    if not settings.telegram_allowed_users:
        return True
    # Telegram usernames ignore letter case.
    allowed = {name.lstrip("@").lower() for name in settings.telegram_allowed_users}
    return (username or "").lower() in allowed


async def _send_typing_loop(bot: Bot, chat_id: int, stop_event: asyncio.Event):
    """Send typing indicator every 5 seconds until stopped."""
    while not stop_event.is_set():
        try:
            await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
            pass
        await asyncio.sleep(5)


# ========== Command handlers ==========

HELP_TEXT = (
    "⚡ *OpenCopilot Bot*\n\n"
    "Send any message to chat with GitHub Copilot\\.\n\n"
    "*Modes:*\n"
    "`/agent <name> <prompt>` — Run an agent \\(full tools\\)\n"
    "`/plan <prompt>` — Plan mode \\(read\\-only, no edits\\)\n"
    "`/plan <agent> <prompt>` — Plan with an agent\n\n"
    "*Email Reports:*\n"
    "Add `\\-\\-email <addr>` to any agent/plan command to email the full report:\n"
    "`/agent stock\\-analysis AAPL \\-\\-email me@co\\.com`\n\n"
    "*Scheduled Jobs:*\n"
    "`/cron <schedule> <agent> <prompt> [\\-\\-email <addr>]` — Schedule a recurring agent run\n"
    "`/cron \\.\\.\\. \\-\\-time HH:MM` — Set a specific run time \\(UTC\\)\n"
    "`/crons` — List your scheduled jobs\n"
    "`/uncron <id>` — Delete a scheduled job\n"
    "Schedules: `every 1h`, `every 6h`, `daily`, `weekly`, `weekdays`\n\n"
    "*Introspection:*\n"
    "`/agents` — List available agents\n"
    "`/skills` — List available skills\n"
    "`/models` — List available AI models\n"
    "`/mcps` — List MCP servers\n"
    "`/files` — List workspace files\n"
    "`/version` — Show CLI version\n"
    "`/higgsfield` — Connect Higgsfield for pictures and videos\n"
    "`/clear` — Clear conversation history\n"
    "`/help` — Show this help\n\n"
    "*CLI pass\\-through:*\n"
    "`/explain <prompt>` — Explain code or concepts\n"
    "`/suggest <prompt>` — Suggest a shell command\n\n"
    "*Examples:*\n"
    "• Hello, help me write a Python script\n"
    "• /agent stock\\-analysis\\-pro AAPL at \\$242\\.50\n"
    "• /plan Analyze the codebase and propose refactoring\n"
    "• /cron daily stock\\-analysis AAPL\n"
    "• /cron daily stock\\-analysis AAPL \\-\\-email me@co\\.com\n"
    "• /cron daily stock\\-analysis AAPL \\-\\-email me@co\\.com \\-\\-time 08:00\n"
    "• /mcps\n"
    "• /explain What does asyncio\\.gather do?\n\n"
    "*Model selection:*\n"
    "Add `\\-\\-model <id>` to any message:\n"
    "• \\-\\-model claude\\-opus\\-5\\.5\\-1m explain quantum computing\n"
    "• /agent stock\\-analysis \\-\\-model gpt\\-6\\.1\\-sol AAPL"
)


async def _handle_cmd_help(bot: Bot, chat_id: int) -> None:
    await bot.send_message(chat_id=chat_id, text=HELP_TEXT, parse_mode="MarkdownV2")


async def _handle_cmd_agents(bot: Bot, chat_id: int) -> None:
    from app.services.agent_parser import list_agents
    agents_dir = Path(settings.agents_path)
    agents = list_agents(agents_dir)
    if not agents:
        await bot.send_message(chat_id=chat_id, text="No agents configured. Create agents in the web app or add .agent.md files.")
        return
    lines = ["🤖 *Available Agents:*\n"]
    for a in agents:
        desc = f" — {_escape_md(a.description)}" if a.description else ""
        skills_info = f" ({a.skills_count} skills)" if a.skills_count else ""
        lines.append(f"• `{a.name}`{desc}{skills_info}")
    lines.append(f"\nUse: /agent <name> <prompt>")
    text = "\n".join(lines)
    for chunk in _split_message(text):
        await bot.send_message(chat_id=chat_id, text=chunk, parse_mode="Markdown")


async def _handle_cmd_skills(bot: Bot, chat_id: int) -> None:
    skills_dir = Path(settings.skills_path)
    skills = []
    if skills_dir.exists():
        for f in sorted(skills_dir.glob("*.skill.md")):
            try:
                from app.services.agent_parser import parse_markdown_file
                raw = f.read_text(encoding="utf-8")
                fm, _ = parse_markdown_file(raw)
                name = fm.get("name", f.stem.removesuffix(".skill"))
                desc = fm.get("description", "")
                skills.append((name, _escape_md(desc) if desc else ""))
            except Exception:
                continue

    if not skills:
        await bot.send_message(chat_id=chat_id, text="No skills configured. Create skills in the web app or add .skill.md files.")
        return
    lines = ["🧩 *Available Skills:*\n"]
    for name, desc in skills:
        desc_text = f" — {desc}" if desc else ""
        lines.append(f"• `{name}`{desc_text}")
    text = "\n".join(lines)
    for chunk in _split_message(text):
        await bot.send_message(chat_id=chat_id, text=chunk, parse_mode="Markdown")


async def _handle_cmd_mcps(bot: Bot, chat_id: int) -> None:
    servers = copilot.get_mcp_servers()
    if not servers:
        await bot.send_message(chat_id=chat_id, text="No MCP servers configured.")
        return
    lines = ["🔌 *MCP Servers:*\n"]
    for s in servers:
        cmd = s.get("command", "")
        source = s.get("source", "")
        type_str = s.get("type", "stdio")
        args = " ".join(s.get("args", []))
        line = f"• *{s['name']}*"
        if source:
            line += f" [{source}]"
        if cmd and cmd != "(bundled with Copilot CLI)":
            line += f"\n  `{cmd} {args}`".rstrip()
        elif type_str == "built-in":
            line += " (built-in)"
        lines.append(line)
    await bot.send_message(chat_id=chat_id, text="\n".join(lines), parse_mode="Markdown")


async def _handle_cmd_files(bot: Bot, chat_id: int) -> None:
    from app.services import blob_storage
    tree = blob_storage.get_file_tree("")
    if not tree:
        await bot.send_message(chat_id=chat_id, text="📁 Workspace is empty.")
        return

    # Derive app base URL from webhook
    app_base_url = ""
    try:
        webhook_info = await bot.get_webhook_info()
        if webhook_info.url:
            app_base_url = webhook_info.url.replace("/api/telegram/webhook", "")
    except Exception:
        pass

    lines = ["📁 *Workspace Files:*\n"]

    def _render_tree(nodes, prefix="", depth=0):
        for node in nodes:
            indent = "  " * depth
            path = f"{prefix}/{node.name}" if prefix else node.name
            if node.is_folder:
                lines.append(f"{indent}📁 {node.name}")
                if node.children:
                    _render_tree(node.children, path, depth + 1)
            else:
                icon = "📄"
                if app_base_url:
                    lines.append(f"{indent}{icon} [{node.name}]({app_base_url}/api/files/content/{path})")
                else:
                    lines.append(f"{indent}{icon} {node.name}")

    _render_tree(tree)
    if app_base_url:
        lines.append(f"\n[Open File Explorer]({app_base_url})")
    text = "\n".join(lines)
    for chunk in _split_message(text):
        await bot.send_message(chat_id=chat_id, text=chunk, parse_mode="Markdown", disable_web_page_preview=True)


async def _handle_cmd_version(bot: Bot, chat_id: int) -> None:
    version = await copilot.get_cli_version()
    await bot.send_message(chat_id=chat_id, text=f"⚡ {version}")


async def _handle_cmd_models(bot: Bot, chat_id: int) -> None:
    model_groups = await copilot.discover_models()
    lines = ["🧠 *Available Models:*\n"]
    for group in model_groups:
        lines.append(f"*{group['group']}:*")
        for m in group["models"]:
            lines.append(f"  • `{m['id']}` — {_escape_md(m['name'])}")
        lines.append("")
    lines.append("Use with: /agent <name> --model <id> <prompt>")
    for chunk in _split_message("\n".join(lines)):
        await bot.send_message(chat_id=chat_id, text=chunk, parse_mode="Markdown")


async def _app_base_url(bot: Bot) -> str:
    """This app's public address, from the webhook Telegram uses."""
    info = await bot.get_webhook_info()
    return (info.url or "").removesuffix("/api/telegram/webhook")


async def _handle_cmd_higgsfield(bot: Bot, chat_id: int, text: str) -> None:
    """Connect, check or disconnect the owner's Higgsfield account."""
    missing = telegram_approvals.missing_setup()
    if missing:
        await bot.send_message(chat_id=chat_id, text=(
            f"🔒 Lock this bot to your account first: {missing} isn't set, so other people could approve "
            "spending. Run ./setup-telegram.sh, then try again."
        ))
        return
    if text.split()[1:2] == ["disconnect"]:
        higgsfield.disconnect()
        await bot.send_message(chat_id=chat_id, text="Higgsfield is disconnected.")
        return
    try:
        if higgsfield.is_connected():
            await announce_higgsfield(chat_id)
            return
        url = await higgsfield.begin_sign_in(await _app_base_url(bot), chat_id)
    except (higgsfield.HiggsfieldError, httpx.HTTPError) as exc:
        logger.warning("Higgsfield sign-in couldn't start: %s", exc or type(exc).__name__)
        await bot.send_message(chat_id=chat_id, text=f"❌ Higgsfield sign-in couldn't start: {exc or type(exc).__name__}")
        return
    await bot.send_message(
        chat_id=chat_id,
        text=(
            "Sign in to Higgsfield so agents can make pictures and videos with your credits. "
            "I'll still ask you to approve every paid request. The link works for 10 minutes."
        ),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Sign in to Higgsfield", url=url)]]),
    )


async def announce_higgsfield(chat_id: int) -> None:
    """Tell the owner that Higgsfield works, by showing the balance (a free call)."""
    bot = Bot(settings.telegram_bot_token)
    session = higgsfield.McpSession()
    try:
        reply = await session.request("tools/call", {"name": "balance", "arguments": {}})
        balance = higgsfield_gateway.result_text(reply.get("result"))[:400]
        text = f"✅ Higgsfield is connected.\n{balance}\n\nDisconnect with /higgsfield disconnect."
    except higgsfield.NotConnected as exc:
        text = f"⚠️ {exc}"
    except (higgsfield.HiggsfieldError, httpx.HTTPError) as exc:
        text = f"⚠️ Signed in, but Higgsfield didn't answer: {exc or type(exc).__name__}"
    finally:
        await session.close()
    await bot.send_message(chat_id=chat_id, text=text)


def _load_agent(name: str) -> AgentDetail | None:
    agents_dir = Path(settings.agents_path)
    path = agents_dir / f"{name}.agent.md"
    if path.parent != agents_dir or not path.exists():
        return None
    return agent_parser.load_agent(path)


async def _open_higgsfield(
    resources: AsyncExitStack, bot: Bot, chat_id: int, *, replying: bool,
) -> higgsfield_gateway.Run | None:
    """Give a run access to Higgsfield, with every paid request asked in this chat."""
    if telegram_approvals.missing_setup() or not higgsfield.is_connected():
        await bot.send_message(chat_id=chat_id, text=(
            "ℹ️ Higgsfield isn't connected, so this run can plan but not make pictures, voices or videos. "
            "Send /higgsfield to connect it."
        ))
        return None
    return await resources.enter_async_context(
        higgsfield_gateway.open_run(ask=partial(telegram_approvals.ask, bot, chat_id), replying=replying)
    )


def _command_label(command: str) -> str:
    words = command.split()
    return words[1] if words[0] == AGENT_CMD_PREFIX.strip() and len(words) > 1 else words[0]


async def _offer_commands(bot: Bot, chat_id: int, reply: str) -> None:
    """Turn the ```run blocks in an agent's reply, where they show in full, into buttons."""
    chat = telegram_chat.get(chat_id)
    for command in RUN_BLOCK_RE.findall(reply)[:MAX_RUN_BUTTONS]:
        command = command.strip()[:MAX_COMMAND_CHARS]
        label = _command_label(command)
        token = chat.add_command(command)
        await _send_safe(
            bot, chat_id, f"Next step: {label}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(f"▶️ Start {label}", callback_data=f"{RUN_ACTION}:{token}"),
            ]]),
        )


async def _send_review_files(bot: Bot, chat_id: int, since: float) -> None:
    """Send the pictures and clips this run left for review."""
    root = Path(settings.workspace_dir) / "output"
    files = sorted(
        path for path in root.glob(REVIEW_GLOB)
        if path.suffix.lower() in REVIEW_SENDERS and path.stat().st_mtime >= since
    )
    for path in files[:MAX_REVIEW_FILES]:
        size = path.stat().st_size
        kind = REVIEW_SENDERS[path.suffix.lower()]
        if kind == "photo" and size > MAX_PHOTO_BYTES:
            kind = "document"
        if size > MAX_UPLOAD_BYTES:
            logger.info("Not sending %s to Telegram: %d bytes is over its limit", path.name, size)
            continue
        try:
            with path.open("rb") as content:
                await getattr(bot, f"send_{kind}")(
                    chat_id=chat_id, caption=f"{path.parent.parent.name}: {path.name}", write_timeout=120,
                    **{kind: content},
                )
        except Exception:
            logger.exception("Couldn't send %s to chat %s", path.name, chat_id)


async def _handle_cmd_sync(bot: Bot, chat_id: int) -> None:
    from app.services.github_sync import sync_agents_from_github
    await bot.send_message(chat_id=chat_id, text="🔄 Syncing agents and skills from GitHub...")
    try:
        result = await sync_agents_from_github()
        if result.get("synced"):
            await bot.send_message(
                chat_id=chat_id,
                text=(
                    f"✅ Sync complete from `{result['repo']}`\n\n"
                    f"• {result['agents']} agent(s)\n"
                    f"• {result['skills']} skill(s)"
                ),
                parse_mode="Markdown",
            )
        else:
            await bot.send_message(chat_id=chat_id, text=f"⚠️ {result.get('reason', 'Sync failed')}")
    except Exception as e:
        await bot.send_message(chat_id=chat_id, text=f"❌ Sync failed: {e}")


# ========== Cron job commands ==========

EMAIL_FLAG_RE = re.compile(r'--email\s+(\S+)')
TIME_FLAG_RE = re.compile(r'--time\s+(\d{1,2}:\d{2})')

SCHEDULE_KEYWORDS: dict[str, str] = {
    "every": "",       # "every 1h", "every 6h"
    "daily": "daily",
    "weekly": "weekly",
    "weekdays": "weekdays",
}


def _parse_cron_command(text: str) -> tuple[str | None, str | None, str | None, str | None, str | None, str | None]:
    """Parse /cron <schedule> <agent> <prompt> --email <addr> [--time HH:MM].

    Returns (schedule, agent_name, prompt, email, run_at, error).
    """
    from app.services.cron_store import ALL_SCHEDULES

    # Normalize em/en dashes to double hyphens (Telegram clients often auto-convert -- to —)
    text = text.replace("—", "--").replace("–", "--")

    # Extract --email flag (optional)
    email_match = EMAIL_FLAG_RE.search(text)
    email = None
    if email_match:
        email = email_match.group(1)
        text = EMAIL_FLAG_RE.sub("", text).strip()

    # Extract --time flag (optional)
    run_at = None
    time_match = TIME_FLAG_RE.search(text)
    if time_match:
        run_at = time_match.group(1)
        # Validate HH:MM format
        try:
            h, m = map(int, run_at.split(":"))
            if not (0 <= h <= 23 and 0 <= m <= 59):
                return None, None, None, None, None, f"Invalid time: {run_at}. Use HH:MM in 24h UTC format (e.g., 08:00, 14:30)."
            run_at = f"{h:02d}:{m:02d}"  # Normalize
        except ValueError:
            return None, None, None, None, None, f"Invalid time: {run_at}. Use HH:MM format."
        text = TIME_FLAG_RE.sub("", text).strip()

    # Remove /cron prefix
    rest = text[len("/cron"):].strip()
    if not rest:
        return None, None, None, None, None, "Missing schedule. Usage: /cron <schedule> <agent> <prompt> [--email user@example.com]"

    # Parse schedule (may be one or two words like "every 6h")
    words = rest.split()
    schedule = None
    consumed = 0

    if words[0] == "every" and len(words) > 1:
        candidate = f"every {words[1]}"
        if candidate in ALL_SCHEDULES:
            schedule = candidate
            consumed = 2
    if schedule is None and words[0] in ALL_SCHEDULES:
        schedule = words[0]
        consumed = 1

    if schedule is None:
        presets = ", ".join(f"`{s}`" for s in sorted(ALL_SCHEDULES))
        return None, None, None, None, None, f"Unknown schedule `{words[0]}`. Available: {presets}"

    remaining = words[consumed:]
    if len(remaining) < 2:
        return None, None, None, None, None, "Missing agent name and/or prompt."

    agent_name = remaining[0]
    prompt = " ".join(remaining[1:])

    # Basic email validation (only if provided)
    if email and ("@" not in email or "." not in email):
        return None, None, None, None, None, f"Invalid email address: {email}"

    return schedule, agent_name, prompt, email, run_at, None


async def _handle_cmd_cron(bot: Bot, chat_id: int, text: str, model_name: str | None = None) -> None:
    """Handle /cron command — create a scheduled job."""
    from app.services import cron_store

    schedule, agent_name, prompt, email, run_at, error = _parse_cron_command(text)
    if error:
        await bot.send_message(chat_id=chat_id, text=f"⚠️ {error}")
        return

    job = cron_store.add_job(
        chat_id=chat_id,
        agent_name=agent_name,
        prompt=prompt,
        schedule=schedule,
        email=email,
        model_name=model_name,
        run_at=run_at,
    )

    time_info = f"\n• Time: `{job.run_at}` UTC" if job.run_at else ""
    email_info = f"\n• Email: {job.email}" if job.email else "\n• Email: _(none — Telegram only)_"
    await bot.send_message(
        chat_id=chat_id,
        text=(
            f"✅ Cron job created (ID: `{job.id}`)\n\n"
            f"• Agent: `{job.agent_name}`\n"
            f"• Schedule: `{job.schedule}`{time_info}{email_info}\n"
            f"• Prompt: {job.prompt[:100]}{'...' if len(job.prompt) > 100 else ''}\n\n"
            f"Use /crons to list jobs, /uncron {job.id} to delete."
        ),
        parse_mode="Markdown",
    )


async def _handle_cmd_crons(bot: Bot, chat_id: int) -> None:
    """Handle /crons command — list scheduled jobs for this chat."""
    from app.services import cron_store
    import datetime

    jobs = cron_store.list_jobs(chat_id)
    if not jobs:
        await bot.send_message(chat_id=chat_id, text="No scheduled jobs. Create one with /cron.")
        return

    lines = ["📋 *Your Scheduled Jobs:*\n"]
    for j in jobs:
        last = "never"
        if j.last_run:
            dt = datetime.datetime.fromtimestamp(j.last_run, tz=datetime.timezone.utc)
            last = dt.strftime("%Y-%m-%d %H:%M UTC")
        status = "✅" if j.enabled else "⏸"
        email_line = f"   📧 {j.email} | " if j.email else "   "
        lines.append(
            f"{status} `{j.id}` — `{j.agent_name}` ({j.schedule})\n"
            f"{email_line}Last run: {last}\n"
            f"   Prompt: {j.prompt[:60]}{'...' if len(j.prompt) > 60 else ''}"
        )

    lines.append(f"\nDelete with: /uncron <id>")
    await bot.send_message(chat_id=chat_id, text="\n".join(lines), parse_mode="Markdown")


async def _handle_cmd_uncron(bot: Bot, chat_id: int, text: str) -> None:
    """Handle /uncron <id> — delete a scheduled job."""
    from app.services import cron_store

    parts = text.split()
    if len(parts) < 2:
        await bot.send_message(chat_id=chat_id, text="Usage: /uncron <job_id>\nUse /crons to see your job IDs.")
        return

    job_id = parts[1]
    removed = cron_store.remove_job(job_id, chat_id)
    if removed:
        await bot.send_message(chat_id=chat_id, text=f"✅ Cron job `{job_id}` deleted.", parse_mode="Markdown")
    else:
        await bot.send_message(chat_id=chat_id, text=f"⚠️ Job `{job_id}` not found. Use /crons to see your jobs.", parse_mode="Markdown")


# ========== Main message handler ==========

async def handle_telegram_message(update_data: dict) -> None:
    """Process an incoming Telegram update from the webhook."""
    try:
        await _handle_telegram_message_inner(update_data)
    except Exception:
        logger.exception("Unhandled error in telegram handler",
                         extra={"chat_id": update_data.get("message", {}).get("chat", {}).get("id")})


async def _handle_tap(update: Update) -> None:
    """A tap on one of the bot's buttons.

    Handled outside the chat lock: the run waiting for an approval holds it.
    """
    query = update.callback_query
    bot = Bot(settings.telegram_bot_token)
    if not query.message or not _is_user_allowed(query.from_user.username):
        await bot.answer_callback_query(query.id, text="You are not authorized to use this bot.")
        return
    chat_id = query.message.chat.id
    action, _, token = (query.data or "").partition(":")
    if action in (telegram_approvals.APPROVE, telegram_approvals.DECLINE):
        await bot.answer_callback_query(query.id, text=telegram_approvals.answer(action, token, chat_id))
        return
    chat = telegram_chat.get(chat_id)
    command = chat.commands.pop(token, None) if action == RUN_ACTION else None
    if command is None:
        await bot.answer_callback_query(query.id, text="This button has already been used or has expired.")
        return
    # A new session: an earlier step's "yes" must not read as approval of this one.
    chat.history.clear()
    telegram_chat.save(chat_id)
    await bot.answer_callback_query(query.id, text="Starting")
    await _edit_safe(bot, chat_id, query.message.message_id, f"▶️ Started {_command_label(command)}")
    await _handle_telegram_message_inner({
        "update_id": update.update_id,
        "message": {
            "message_id": query.message.message_id,
            "date": int(time.time()),
            "chat": query.message.chat.to_dict(),
            "from": query.from_user.to_dict(),
            "text": command,
        },
    })


async def _handle_telegram_message_inner(update_data: dict) -> None:
    update = Update.de_json(update_data, Bot(settings.telegram_bot_token))

    if update and update.callback_query:
        await _handle_tap(update)
        return
    if not update or not update.message:
        return

    message = update.message
    chat_id = message.chat_id
    username = message.from_user.username if message.from_user else None

    if not _is_user_allowed(username):
        bot = Bot(settings.telegram_bot_token)
        await bot.send_message(chat_id=chat_id, text="⛔ You are not authorized to use this bot.")
        return

    # Acquire per-chat lock so requests are processed one at a time
    lock = _get_chat_lock(chat_id)
    if lock.locked():
        bot = Bot(settings.telegram_bot_token)
        await bot.send_message(chat_id=chat_id, text="⏳ A command is already running. Your request is queued and will start when it finishes.")

    async with lock:
        await _handle_telegram_message_locked(update_data, chat_id)


async def _handle_telegram_message_locked(update_data: dict, chat_id: int) -> None:
    update = Update.de_json(update_data, Bot(settings.telegram_bot_token))

    if not update or not update.message:
        return

    message = update.message
    username = message.from_user.username if message.from_user else None

    bot = Bot(settings.telegram_bot_token)

    # Handle voice messages
    if message.voice or message.audio:
        voice = message.voice or message.audio
        text = await _transcribe_voice(bot, voice.file_id)
        if text is None:
            await bot.send_message(chat_id=chat_id, text="❌ Could not transcribe voice message. Set AZURE_SPEECH_KEY for voice support.")
            return
        await bot.send_message(chat_id=chat_id, text=f"🎤 _{text}_", parse_mode="Markdown")
    elif message.photo or (message.document and message.document.mime_type and message.document.mime_type.startswith("image/")):
        # Handle image messages — download and reference in prompt
        image_path = await _save_telegram_image(bot, message)
        if image_path is None:
            await bot.send_message(chat_id=chat_id, text="❌ Could not download the image.")
            return
        caption = message.caption.strip() if message.caption else "Analyze this image"
        text = f"Look at the image file at {image_path} using the view tool. {caption}"
    elif message.text:
        text = message.text.strip()
    else:
        return

    if not text:
        return

    # Normalize em/en dashes to double hyphens (Telegram clients often auto-convert -- to —)
    text = text.replace("—", "--").replace("–", "--")

    # ---- Dispatch /cron early (before global --email extraction, since cron parses its own flags) ----
    cmd = text.split()[0].lower() if text.startswith("/") else None

    if cmd == "/cron":
        # Extract --model flag if present
        model_name = None
        model_match = MODEL_FLAG_RE.search(text)
        if model_match:
            model_name = model_match.group(1)
        await _handle_cmd_cron(bot, chat_id, text, model_name=model_name)
        return

    # ---- Extract --email flag if present ----
    email_addr = None
    email_match = EMAIL_FLAG_RE.search(text)
    if email_match:
        email_addr = email_match.group(1)
        text = EMAIL_FLAG_RE.sub('', text).strip()

    # ---- Extract --model flag if present ----
    model_name = None
    model_match = MODEL_FLAG_RE.search(text)
    if model_match:
        model_name = model_match.group(1)
        text = MODEL_FLAG_RE.sub('', text).strip()

    # ---- Dispatch commands ----

    cmd = text.split()[0].lower() if text.startswith("/") else None

    # Instant commands (no copilot invocation)
    if cmd in ("/start", "/help"):
        await _handle_cmd_help(bot, chat_id)
        return
    if cmd == "/clear":
        telegram_chat.clear(chat_id)
        await bot.send_message(chat_id=chat_id, text="🗑 Chat history cleared.")
        return
    if cmd == "/agents":
        await _handle_cmd_agents(bot, chat_id)
        return
    if cmd == "/skills":
        await _handle_cmd_skills(bot, chat_id)
        return
    if cmd == "/mcps":
        await _handle_cmd_mcps(bot, chat_id)
        return
    if cmd == "/files":
        await _handle_cmd_files(bot, chat_id)
        return
    if cmd == "/version":
        await _handle_cmd_version(bot, chat_id)
        return
    if cmd == "/higgsfield":
        await _handle_cmd_higgsfield(bot, chat_id, text)
        return
    if cmd == "/models":
        await _handle_cmd_models(bot, chat_id)
        return

    # Cron job commands (note: /cron is dispatched earlier, before --email extraction)
    if cmd == "/crons":
        await _handle_cmd_crons(bot, chat_id)
        return
    if cmd == "/uncron":
        await _handle_cmd_uncron(bot, chat_id, text)
        return

    # Determine mode & parse prompt
    chat = telegram_chat.get(chat_id)
    replying = False
    agent_name = None
    prompt = text
    mode = "agent"  # default: full agent mode

    if cmd == "/plan":
        # /plan [agent-name] prompt
        mode = "plan"
        rest = text[len("/plan"):].strip()
        if rest:
            parts = rest.split(" ", 1)
            # Check if first word is an agent name
            from app.services.agent_parser import list_agents
            agents_dir = Path(settings.agents_path)
            agent_names = [a.name for a in list_agents(agents_dir)]
            if parts[0] in agent_names:
                agent_name = parts[0]
                prompt = parts[1] if len(parts) > 1 else ""
            else:
                prompt = rest
        else:
            prompt = ""

    elif cmd == "/explain":
        prompt = text[len("/explain"):].strip()
        # Wrap prompt to request explanation
        if prompt:
            prompt = f"Explain the following:\n\n{prompt}"

    elif cmd == "/suggest":
        prompt = text[len("/suggest"):].strip()
        if prompt:
            prompt = f"Suggest a shell command for the following task. Only output the command and a brief explanation:\n\n{prompt}"

    elif text.startswith(AGENT_CMD_PREFIX):
        parts = text[len(AGENT_CMD_PREFIX):].strip().split(" ", 1)
        agent_name = parts[0]
        prompt = parts[1] if len(parts) > 1 else ""

    elif text.startswith("/") and cmd not in ("/start", "/help"):
        # Parse /agent-name prompt (same as web UI slash commands)
        parts = text[1:].split(" ", 1)
        agent_name = parts[0]
        prompt = parts[1] if len(parts) > 1 else ""

    elif chat.agent:
        # A plain reply, such as "yes, make them", goes back to the agent that asked.
        replying = True
        agent_name = chat.agent
        model_name = model_name or chat.model
        await bot.send_message(chat_id=chat_id, text=f"↩️ Continuing with {agent_name}. Send /clear to start fresh.")

    if not prompt:
        await bot.send_message(chat_id=chat_id, text="Please provide a message or prompt.")
        return

    agent = _load_agent(agent_name) if agent_name else None
    if mode == "agent" and agent_name:
        chat.agent, chat.model = (agent_name, model_name) if agent and agent.continues_in_chat else (None, None)

    # Keep typing indicator alive while processing
    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(_send_typing_loop(bot, chat_id, stop_typing))

    # Ensure workspace directories exist
    copilot.ensure_workspace_dirs()

    # Snapshot existing workspace files before the run
    from app.services import blob_storage
    await blob_storage.wait_until_restored()
    existing_files = _snapshot_workspace_files()
    started = time.time()

    full_response = ""
    spoken = ""
    resources = AsyncExitStack()

    # Stream output from Copilot — edit a single message in-place
    try:
        # This runs in a background task, so no open HTTP request keeps the replica
        # alive. Without a lease, KEDA scales to zero and kills the run mid-stream.
        await resources.enter_async_context(replica_lease.hold(f"telegram:{chat_id}"))

        full_response_parts = []  # everything, tool events included
        spoken_parts = []         # the agent's own words, for history
        last_edit_time = asyncio.get_event_loop().time()

        # The response message we'll keep editing (created on first text)
        response_msg = None
        response_text = ""       # full text of current response message
        TG_MSG_LIMIT = 4096
        overflow_msgs = []       # any prior messages that overflowed

        # Build conversation history prefix
        history_text = chat.transcript()

        # Record user message in history
        chat.record("user", prompt)

        if mode == "plan":
            stream = copilot.run_plan_mode(prompt, agent_name, model_name=model_name, history=history_text)
        else:
            access = None
            if agent and "higgsfield/*" in agent.tools:
                access = await _open_higgsfield(resources, bot, chat_id, replying=replying)
            stream = copilot.run_code_chat(
                prompt, agent_name, model_name=model_name, history=history_text, higgsfield=access,
            )

        logger.warning("Starting copilot stream (%s mode) for chat %s", mode, chat_id,
                       extra={"chat_id": chat_id, "agent_name": agent_name, "model": model_name})

        async for chunk in stream:
            # Convert tool event markers into readable lines
            if chunk.strip().startswith(TOOL_EVENT_PREFIX):
                marker = chunk.strip()[len(TOOL_EVENT_PREFIX):]
                parts = marker.split("|", 1)
                tool_name = parts[0]
                desc = parts[1] if len(parts) > 1 else parts[0]
                tool_line = f"⚡ {desc}\n"
                # Always keep tool events in the in-memory transcript and
                # outbound history so logs / sessions / debugging stay complete.
                full_response_parts.append(tool_line)
                # Only stream the event back to the user if it survives the
                # verbosity filter — dropping low-signal events is the single
                # biggest reduction in Telegram message volume for long runs
                # and the primary defense against "Flood control exceeded".
                if _should_show_tool_event(tool_name):
                    response_text += tool_line
                else:
                    continue
            else:
                # A new turn starts a new paragraph
                if chunk.strip() == '---':
                    if response_text:
                        response_text = f"{response_text.rstrip()}\n\n"
                    spoken_parts.append("\n\n")
                    continue

                full_response_parts.append(chunk)
                spoken_parts.append(chunk)
                response_text += chunk

            # If we'd exceed the Telegram limit, finalize current message
            # and start a new one
            if len(response_text) > TG_MSG_LIMIT - 100:
                cleaned = _clean_output(response_text[:TG_MSG_LIMIT])
                if response_msg and cleaned.strip():
                    await _edit_safe(
                        bot,
                        chat_id,
                        response_msg.message_id,
                        cleaned[:TG_MSG_LIMIT],
                    )
                    overflow_msgs.append(response_msg)
                # Start fresh message for the overflow
                response_msg = None
                response_text = response_text[TG_MSG_LIMIT:]

            now = asyncio.get_event_loop().time()
            if now - last_edit_time >= EDIT_INTERVAL_SEC and response_text.strip():
                cleaned = _clean_output(response_text)
                if cleaned.strip():
                    if response_msg is None:
                        # Create the first response message (throttled + RetryAfter-safe).
                        response_msg = await _send_safe(
                            bot, chat_id, cleaned[:TG_MSG_LIMIT]
                        )
                    else:
                        await _edit_safe(
                            bot,
                            chat_id,
                            response_msg.message_id,
                            cleaned[:TG_MSG_LIMIT],
                        )
                    last_edit_time = now

        logger.warning("Copilot stream ended for chat %s", chat_id,
                       extra={"chat_id": chat_id})

        # Final edit with complete remaining text
        delivered = bool(overflow_msgs)
        if response_text.strip():
            cleaned = _clean_output(response_text)
            if cleaned.strip():
                delivered = True
                for msg_chunk in _split_message(cleaned):
                    if response_msg is None:
                        response_msg = await _send_safe(
                            bot, chat_id, msg_chunk
                        )
                    else:
                        await _edit_safe(
                            bot,
                            chat_id,
                            response_msg.message_id,
                            msg_chunk,
                        )
                        # If there are more chunks after this, we need new messages
                        response_msg = None

        if not delivered:
            await _send_safe(bot, chat_id, "_(No response from Copilot)_")

        # Record assistant response in history
        full_response = _clean_output("".join(full_response_parts)).strip()
        spoken = _clean_output("".join(spoken_parts))
        if spoken:
            chat.record("assistant", spoken)

    except Exception as e:
        logger.exception("Copilot execution failed for chat %s", chat_id,
                         extra={"chat_id": chat_id, "agent_name": agent_name})
        await _send_safe(bot, chat_id, f"❌ Error: {e}")
    finally:
        stop_typing.set()
        typing_task.cancel()
        await resources.aclose()

    await _send_review_files(bot, chat_id, started)
    await _offer_commands(bot, chat_id, spoken)
    telegram_chat.save(chat_id)

    # Sync any files created by copilot to blob storage
    await asyncio.to_thread(blob_storage.sync_workspace_to_storage)

    # Determine which files are new (not in the pre-run snapshot)
    current_files = _snapshot_workspace_files()
    new_files = sorted(current_files - existing_files)

    # Send email report if --email was specified
    if email_addr:
        await _send_email_report(
            bot, chat_id, email_addr, agent_name, prompt, full_response, new_files
        )

    # Notify about generated files
    if new_files:
        # Derive app base URL from webhook info
        app_base_url = ""
        try:
            webhook_info = await bot.get_webhook_info()
            if webhook_info.url:
                # Strip /api/telegram/webhook to get base URL
                app_base_url = webhook_info.url.replace("/api/telegram/webhook", "")
        except Exception:
            pass

        try:
            # Collect files from all output directories
            generated = new_files
            if generated:
                display = generated[:15]
                if app_base_url:
                    file_list = "\n".join(
                        f"• [{f}]({app_base_url}/api/files/content/{f})" for f in display
                    )
                else:
                    file_list = "\n".join(f"• {f}" for f in display)
                extra = f"\n  _...and {len(generated) - 15} more_" if len(generated) > 15 else ""
                view_link = f"\n\n[Open File Explorer]({app_base_url})" if app_base_url else "\n\nView in the web app's File Explorer."
                await bot.send_message(
                    chat_id=chat_id,
                    text=f"📁 *{len(generated)} file(s) generated:*\n{file_list}{extra}{view_link}",
                    parse_mode="Markdown",
                    disable_web_page_preview=True,
                )
            else:
                view_link = f" [Open File Explorer]({app_base_url})" if app_base_url else ""
                await bot.send_message(
                    chat_id=chat_id,
                    text=f"📁 {len(new_files)} file(s) were generated.{view_link}",
                    parse_mode="Markdown",
                    disable_web_page_preview=True,
                )
        except Exception:
            await bot.send_message(
                chat_id=chat_id,
                text=f"📁 {len(new_files)} file(s) were generated.",
            )


async def _send_email_report(
    bot: Bot,
    chat_id: int,
    email: str,
    agent_name: str | None,
    prompt: str,
    output: str,
    new_files: list[str],
) -> None:
    """Build and send an email report for a Telegram agent run, similar to cron job emails."""
    from app.services import email_service

    workspace = Path(settings.workspace_dir)
    label = agent_name or "chat"

    subject = f"[OpenCopilot] {label} — Telegram report"
    parts = [
        f"Agent run '{label}' completed via Telegram.\n",
        f"Prompt: {prompt}\n",
        f"{'=' * 60}\n",
        output,
    ]

    # Collect generated files as email attachments
    attachments: list[tuple[str, str | bytes]] = []
    if new_files:
        for rel_path in new_files:
            fp = workspace / rel_path
            try:
                content = fp.read_text(encoding="utf-8", errors="replace")
                attachments.append((rel_path, content))
            except Exception:
                try:
                    attachments.append((rel_path, fp.read_bytes()))
                except Exception:
                    logger.warning("Could not read generated file for attachment: %s", rel_path)

        parts.append(f"\n\n(See {len(attachments)} attached report file(s).)")

    body = "\n".join(parts)
    sent = email_service.send_result_email(email, subject, body, attachments=attachments)

    if sent:
        await bot.send_message(
            chat_id=chat_id,
            text=f"📧 Report emailed to {email}.",
        )
    else:
        await bot.send_message(
            chat_id=chat_id,
            text=f"⚠️ Failed to email report to {email}. Check server logs.",
        )


def _snapshot_workspace_files() -> set[str]:
    """Return a set of relative file paths currently in the workspace."""
    from app.services import blob_storage
    workspace = Path(settings.workspace_dir)
    if not workspace.exists():
        return set()
    return {
        str(rel) for rel in blob_storage.iter_syncable_files(workspace)
        if rel.parts[0] != ".copilot"
    }


def _collect_files(nodes, prefix: str, result: list, depth: int = 0):
    """Recursively collect file paths from a tree for display."""
    for node in nodes:
        path = f"{prefix}/{node.name}" if prefix else node.name
        if node.is_folder:
            if node.children:
                _collect_files(node.children, path, result, depth + 1)
        else:
            result.append(path)


async def _transcribe_voice(bot: Bot, file_id: str) -> str | None:
    """Download a Telegram voice message and transcribe it via Azure Speech-to-Text."""
    if not settings.azure_speech_key:
        logger.warning("AZURE_SPEECH_KEY not set — cannot transcribe voice messages")
        return None

    try:
        tg_file = await bot.get_file(file_id)
        file_bytes = await tg_file.download_as_bytearray()

        url = (
            f"https://{settings.azure_speech_region}.stt.speech.microsoft.com"
            f"/speech/recognition/conversation/cognitiveservices/v1"
            f"?language=en-US"
        )
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                url,
                headers={
                    "Ocp-Apim-Subscription-Key": settings.azure_speech_key,
                    "Content-Type": "audio/ogg; codecs=opus",
                },
                content=bytes(file_bytes),
            )
            resp.raise_for_status()
            result = resp.json()
            if result.get("RecognitionStatus") == "Success":
                return result.get("DisplayText", "").strip()
            logger.warning("Speech recognition status: %s", result.get("RecognitionStatus"))
            return None
    except Exception:
        logger.exception("Voice transcription failed")
        return None


async def _save_telegram_image(bot: Bot, message) -> str | None:
    """Download an image from a Telegram message and save it to the workspace uploads directory.
    Returns the absolute file path, or None on failure."""
    try:
        if message.photo:
            # Photos come as an array of sizes — take the largest
            photo = message.photo[-1]
            file_id = photo.file_id
            ext = "jpg"
        elif message.document:
            file_id = message.document.file_id
            name = message.document.file_name or "image"
            ext = name.rsplit(".", 1)[-1] if "." in name else "png"
        else:
            return None

        tg_file = await bot.get_file(file_id)
        file_bytes = await tg_file.download_as_bytearray()

        # Save to workspace/uploads/
        import uuid
        uploads_dir = Path(settings.workspace_dir) / "uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        filename = f"{uuid.uuid4().hex[:12]}.{ext}"
        filepath = uploads_dir / filename
        filepath.write_bytes(bytes(file_bytes))

        logger.info("Saved Telegram image to %s (%d bytes)", filepath, len(file_bytes))
        return str(filepath)
    except Exception:
        logger.exception("Failed to save Telegram image")
        return None


def _build_status_text(agent_name: str | None, mode: str, tool_history: list[str]) -> str:
    """Build a status message showing current activity with descriptions."""
    mode_label = "📋 Plan" if mode == "plan" else "⚡ Agent"
    header = f"{mode_label} mode"
    if agent_name:
        header += f" — {agent_name}"

    # Show recent activity steps (last 8 to keep message compact)
    recent = tool_history[-8:]
    steps = "\n".join(f"  ✓ {s}" for s in recent[:-1])
    current = recent[-1] if recent else "Starting"
    progress = f"{steps}\n  ⏳ {current}..." if steps else f"  ⏳ {current}..."

    return f"{header}\n\n{progress}"


def _clean_output(text: str) -> str:
    """Remove tool markers, turn separators, and usage stats from output."""
    import re
    lines = text.split("\n")
    cleaned = []
    skip_section = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("Total usage est:") or stripped.startswith("API time spent:"):
            skip_section = True
        if skip_section:
            continue
        # Skip structured tool markers
        if stripped.startswith(TOOL_EVENT_PREFIX):
            continue
        # Skip legacy tool indicator lines (e.g. 🔧 _bash_)
        if re.match(r'^🔧\s*_.*_\s*$', stripped):
            continue
        if stripped == '---':
            continue
        cleaned.append(line)
    result = "\n".join(cleaned).strip()
    result = re.sub(r'\n{3,}', '\n\n', result)
    return result


def _split_message(text: str, max_len: int = 4096) -> list[str]:
    """Split a long message into chunks that fit Telegram's limit."""
    if len(text) <= max_len:
        return [text]

    chunks = []
    while text:
        if len(text) <= max_len:
            chunks.append(text)
            break

        # Try to split at a newline near the limit
        split_at = text.rfind("\n", 0, max_len)
        if split_at == -1 or split_at < max_len // 2:
            split_at = max_len

        chunks.append(text[:split_at])
        text = text[split_at:].lstrip("\n")

    return chunks


async def setup_webhook(webhook_url: str) -> dict:
    """Set the Telegram webhook URL."""
    bot = Bot(settings.telegram_bot_token)
    result = await bot.set_webhook(
        url=webhook_url,
        secret_token=settings.telegram_webhook_secret or None,
    )
    info = await bot.get_webhook_info()
    return {
        "ok": result,
        "webhook_url": info.url,
        "pending_updates": info.pending_update_count,
    }


async def remove_webhook() -> dict:
    """Remove the Telegram webhook."""
    bot = Bot(settings.telegram_bot_token)
    result = await bot.delete_webhook()
    return {"ok": result}

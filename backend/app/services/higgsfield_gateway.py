"""Lets an agent run use Higgsfield without being able to spend credits alone.

The agent's CLI connects here instead of to Higgsfield. Every tool call goes
through the book engine's guard, which refuses anything outside the approved
plan, and a call that could cost credits is forwarded only after the owner has
replied to the agent's plan and then taps Approve in Telegram.

This is enforced here rather than by the CLI's hooks because the app runs the
CLI with ``--allow-all``: it then skips repository hooks in folders it doesn't
trust, and lets a call through when a hook times out.
"""

import asyncio
import enum
import hmac
import json
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from app.config import settings
from app.services import blob_storage, higgsfield

logger = logging.getLogger(__name__)

MCP_PATH = "/api/higgsfield/mcp"
_ENGINE = "tools/childrens-books"
_GUARD_SECONDS = 60
# The CLI abandons a tool call after about 200 seconds unless told otherwise.
_CLI_WAIT_MARGIN_SECONDS = 300
_LAST_REPLY_SECONDS = 180


class Answer(enum.Enum):
    APPROVED = "approved"
    DECLINED = "declined"
    EXPIRED = "expired"
    UNSENT = "unsent"


_NOT_APPROVED = {
    Answer.DECLINED: "The user declined this request in Telegram.",
    Answer.EXPIRED: "The user didn't answer in Telegram in time.",
    Answer.UNSENT: "The user couldn't be asked, because the Telegram message failed to send.",
}


_NO_PLAN_YET = (
    "The user hasn't answered a plan yet: this session began with a new command, not with a reply to you. "
    "Release this request with the workflow's release command, show the user what would be made and the total "
    "cost, and end your reply by asking for a yes. Their reply starts the session that can send it."
)


@dataclass
class Run:
    """One agent run's access to Higgsfield."""

    ask: Callable[[str], Awaitable[Answer]]
    session: higgsfield.McpSession
    # Whether the user is replying to this agent, and so has seen its plan.
    replying: bool = False
    key: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    calls: dict[Any, asyncio.Task] = field(default_factory=dict)
    # Approved requests that have left and aren't answered yet.
    sent: set[asyncio.Future] = field(default_factory=set)

    def mcp_config(self) -> str:
        """The CLI's ``--additional-mcp-config`` value for this run."""
        return json.dumps({"mcpServers": {"higgsfield": {
            "type": "http",
            "url": f"http://127.0.0.1:{settings.server_port}{MCP_PATH}",
            "headers": {"Authorization": f"Bearer {self.key}"},
            "tools": ["*"],
            "timeout": (settings.approval_timeout + _CLI_WAIT_MARGIN_SECONDS) * 1000,
        }}})


_runs: list[Run] = []
# The guard updates each book's records, one call at a time.
_guard_lock = asyncio.Lock()


@asynccontextmanager
async def open_run(ask: Callable[[str], Awaitable[Answer]], *, replying: bool) -> AsyncIterator[Run]:
    run = Run(ask=ask, session=higgsfield.McpSession(), replying=replying)
    _runs.append(run)
    try:
        yield run
    finally:
        _runs.remove(run)
        for call in list(run.calls.values()):
            call.cancel()
        try:
            # Closing the session would lose the reply that names a paid job.
            if run.sent:
                await asyncio.wait(run.sent, timeout=_LAST_REPLY_SECONDS)
        finally:
            await run.session.close()


def find_run(authorization: str) -> Run | None:
    given = authorization.encode()
    return next((run for run in _runs if hmac.compare_digest(given, f"Bearer {run.key}".encode())), None)


# ========== MCP server side ==========

async def handle(run: Run, message: dict[str, Any]) -> dict[str, Any] | None:
    """Answer one JSON-RPC message from the CLI; None for a notification."""
    method, params = message.get("method"), message.get("params") or {}
    if "id" not in message:
        if method == "notifications/cancelled":
            call = run.calls.get(params.get("requestId"))
            if call:
                call.cancel()
        return None
    reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
    try:
        if method == "initialize":
            upstream = await run.session.start()
            return {**reply, "result": {
                "protocolVersion": params.get("protocolVersion") or upstream.get("protocolVersion"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "higgsfield", "version": "1"},
                "instructions": upstream.get("instructions") or "",
            }}
        if method == "ping":
            return {**reply, "result": {}}
        if method == "tools/list":
            return {**reply, **_outcome(await run.session.request(method, params))}
        if method == "tools/call":
            return {**reply, **await _track(run, message["id"], params)}
    except (higgsfield.HiggsfieldError, httpx.HTTPError) as exc:
        logger.warning("Higgsfield %s failed: %s", method, exc or type(exc).__name__)
        return {**reply, "error": {"code": -32000, "message": str(exc) or type(exc).__name__}}
    return {**reply, "error": {"code": -32601, "message": f"Unsupported method {method}"}}


def _outcome(reply: dict[str, Any]) -> dict[str, Any]:
    return {key: reply[key] for key in ("result", "error") if key in reply}


def _refused(reason: str) -> dict[str, Any]:
    return {"result": {"content": [{"type": "text", "text": reason}], "isError": True}}


async def _track(run: Run, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
    """Run a tool call so that a cancellation from the CLI withdraws it."""
    call = asyncio.ensure_future(_call_tool(run, str(params.get("name")), params.get("arguments") or {}))
    run.calls[request_id] = call
    try:
        return await call
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
        return _refused("The agent stopped waiting, so this request was withdrawn.")
    finally:
        call.cancel()
        run.calls.pop(request_id, None)


async def _call_tool(run: Run, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    decision, reason = await _guard(name, arguments)
    if decision == "ask" and not run.replying:
        return _refused(_NO_PLAN_YET)
    if decision == "ask":
        answer = await run.ask(reason)
        if answer is not Answer.APPROVED:
            return _refused(
                f"{_NOT_APPROVED[answer]} Nothing was sent to Higgsfield and nothing was charged. "
                "Release this request with the workflow's release command, giving this as the reason, "
                "and don't send it again unless the user asks."
            )
        try:
            await asyncio.to_thread(blob_storage.save_agent_edits)
        except Exception:
            logger.exception("Couldn't store the record of an approved %s request, so it wasn't sent", name)
            return _refused(
                "The user approved this, but the app couldn't store its record of the request. Nothing was sent to "
                "Higgsfield and nothing was charged. Release this request with the workflow's release command, "
                "giving this as the reason, and tell the user."
            )
    elif decision is not None:
        return _refused(reason)
    reply = await _forward(run, name, arguments, paid=decision == "ask")
    if name == "estimate_image_cost" and "result" in reply:
        await _note_quote(name, arguments, reply["result"])
    return reply


async def _forward(run: Run, name: str, arguments: dict[str, Any], *, paid: bool) -> dict[str, Any]:
    request = asyncio.ensure_future(run.session.request("tools/call", {"name": name, "arguments": arguments}))
    if paid:
        run.sent.add(request)
        request.add_done_callback(run.sent.discard)
    try:
        # An approved request that has left can't be recalled, so let it finish.
        reply = await (asyncio.shield(request) if paid else request)
    except asyncio.CancelledError:
        if paid:
            request.add_done_callback(lambda done: _log_orphan(name, done))
        raise
    except (httpx.HTTPError, higgsfield.HiggsfieldError) as exc:
        if not paid or isinstance(exc, (higgsfield.NotConnected, httpx.ConnectError)):
            raise
        logger.error("Higgsfield didn't confirm an approved %s request: %s", name, exc or type(exc).__name__)
        return _refused(
            f"Higgsfield didn't confirm this approved request ({exc or type(exc).__name__}), so a job may or "
            "may not have started. Never send it again to find out: look for the job with show_generations "
            "(free), record it if it is there, and only release the request if it isn't."
        )
    if paid:
        logger.info("Higgsfield answered an approved %s request: %s", name, result_text(reply.get("result"))[:500])
    return _outcome(reply)


def _log_orphan(name: str, done: asyncio.Future) -> None:
    detail = "cancelled" if done.cancelled() else done.exception() or result_text(done.result().get("result"))[:500]
    logger.error("An approved %s request finished after its agent stopped listening: %s", name, detail)


def result_text(result: dict[str, Any] | None) -> str:
    return "\n".join(
        item.get("text", "") for item in (result or {}).get("content") or [] if item.get("type") == "text"
    )


# ========== The book engine's guard ==========

async def _run_script(script: str, event: dict[str, Any]) -> bytes:
    engine = Path(settings.workspace_dir) / _ENGINE
    process = await asyncio.create_subprocess_exec(
        "node", f"scripts/{script}",
        cwd=engine,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(json.dumps(event).encode()), _GUARD_SECONDS,
        )
    except BaseException:
        if process.returncode is None:
            process.kill()
        raise
    if process.returncode != 0:
        raise RuntimeError(stderr.decode(errors="replace")[-300:] or f"exit code {process.returncode}")
    return stdout


async def _guard(name: str, arguments: dict[str, Any]) -> tuple[str | None, str]:
    """The guard's decision on a call: None (free), "ask" or "deny", with its reason."""
    if not blob_storage.workspace_restored:
        return "deny", "The app couldn't load its saved records, so Higgsfield is off until it restarts."
    try:
        async with _guard_lock:
            output = await asyncio.shield(_run_script(
                "story-video-guard.mjs", {"toolName": f"higgsfield-{name}", "toolArgs": arguments},
            ))
        verdict = json.loads(output)
        decision = verdict.get("permissionDecision")
        reason = str(verdict.get("permissionDecisionReason") or "")
    except Exception as exc:
        logger.exception("The Higgsfield guard failed on %s", name)
        return "deny", f"The guard couldn't check this call, so it is blocked: {exc or type(exc).__name__}"
    if decision is None and verdict == {}:
        return None, ""
    return ("ask" if decision == "ask" else "deny"), reason or "The guard refused this call."


async def _note_quote(name: str, arguments: dict[str, Any], result: dict[str, Any]) -> None:
    """Record a picture's price quote, as the engine's postToolUse hook does."""
    if result.get("isError"):
        return
    event = {
        "toolName": f"higgsfield-{name}",
        "toolArgs": arguments,
        "toolResult": {
            "resultType": "success",
            "textResultForLlm": result_text(result),
            "structuredContent": result.get("structuredContent"),
        },
    }
    try:
        async with _guard_lock:
            await _run_script("book-image-quote.mjs", event)
    except Exception:
        # The workflow checks that the quote was captured before it relies on it.
        logger.exception("Couldn't record a Higgsfield picture quote")

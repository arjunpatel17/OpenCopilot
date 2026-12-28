"""Higgsfield endpoints: the gateway agent runs connect to, and the sign-in callback."""

import asyncio
import html
import logging

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from app.services import higgsfield, higgsfield_gateway, telegram_bot

logger = logging.getLogger(__name__)

router = APIRouter(tags=["higgsfield"])


@router.post(higgsfield_gateway.MCP_PATH, include_in_schema=False)
async def mcp(request: Request):
    """One MCP message from an agent run's CLI, authenticated by that run's key."""
    run = higgsfield_gateway.find_run(request.headers.get("authorization", ""))
    if run is None:
        raise HTTPException(status_code=401, detail="Unknown agent run")
    message = await request.json()
    if not isinstance(message, dict):
        raise HTTPException(status_code=400, detail="Send one message at a time")
    # An approval can wait for minutes; withdraw it if the CLI goes away.
    reply = asyncio.ensure_future(higgsfield_gateway.handle(run, message))
    gone = asyncio.ensure_future(_disconnected(request))
    try:
        await asyncio.wait({reply, gone}, return_when=asyncio.FIRST_COMPLETED)
        if not reply.done():
            return Response(status_code=499)
        result = reply.result()
    finally:
        reply.cancel()
        gone.cancel()
    return Response(status_code=202) if result is None else JSONResponse(result)


async def _disconnected(request: Request) -> None:
    # request.is_disconnected() never notices behind BaseHTTPMiddleware.
    while (await request.receive())["type"] != "http.disconnect":
        pass


@router.get(higgsfield.CALLBACK_PATH, include_in_schema=False)
async def callback(state: str = "", code: str = "", error: str = "", error_description: str = ""):
    """Where Higgsfield returns the browser after a sign-in started in Telegram.

    Reachable without the app's own sign-in: ``state`` is a single-use secret.
    """
    try:
        if error:
            raise higgsfield.HiggsfieldError(f"Higgsfield didn't complete the sign-in: {error_description or error}")
        chat_id = await higgsfield.finish_sign_in(state, code)
    except higgsfield.HiggsfieldError as exc:
        return _page("Not connected", str(exc), 400)
    await telegram_bot.announce_higgsfield(chat_id)
    return _page("Higgsfield is connected", "You can close this page and go back to Telegram.", 200)


def _page(title: str, text: str, status_code: int) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>{html.escape(title)}</title>"
        f"<body style='font:18px/1.5 system-ui;max-width:32rem;margin:20vh auto;padding:0 1.5rem'>"
        f"<h1 style='font-size:1.5rem'>{html.escape(title)}</h1><p>{html.escape(text)}</p>",
        status_code=status_code,
    )

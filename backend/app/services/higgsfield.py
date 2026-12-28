"""The app's own connection to Higgsfield: signing in, and calling its MCP server.

Tokens stay in this process and, encrypted, in storage. Agents never receive
one; they reach Higgsfield only through ``higgsfield_gateway``.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken

from app.config import settings
from app.services import blob_storage

logger = logging.getLogger(__name__)

MCP_URL = "https://mcp.higgsfield.ai/mcp"
CALLBACK_PATH = "/api/higgsfield/callback"
_SCOPE = "openid email offline_access"
_STATE_BLOB = "private/higgsfield.json"
_SIGN_IN_SECONDS = 600
_REFRESH_MARGIN_SECONDS = 60
_PROTOCOL_VERSION = "2025-06-18"


class HiggsfieldError(Exception):
    """A problem worth showing to the user."""


class NotConnected(HiggsfieldError):
    def __init__(self, detail: str = "Higgsfield isn't connected."):
        super().__init__(f"{detail} Send /higgsfield in Telegram to connect it.")


# ========== Stored sign-in ==========

def _cipher() -> Fernet:
    secret = settings.telegram_webhook_secret or settings.telegram_bot_token
    if not secret:
        raise HiggsfieldError("Set up the Telegram bot first; it protects the Higgsfield sign-in.")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"higgsfield:" + secret.encode()).digest()))


_cached: dict[str, Any] | None = None


def _load(*, fresh: bool = False) -> dict[str, Any]:
    global _cached
    if not _cached or fresh:
        _cached = _read_stored()
    return _cached


def _read_stored() -> dict[str, Any]:
    try:
        return json.loads(_cipher().decrypt(blob_storage.get_blob_content(_STATE_BLOB)))
    except InvalidToken:
        logger.warning("The stored Higgsfield sign-in can't be read with this bot's secret; sign in again")
    except HiggsfieldError:
        pass
    except Exception as exc:
        # No sign-in yet, or storage is unavailable.
        logger.debug("No stored Higgsfield sign-in (%s)", type(exc).__name__)
    return {}


def _save(state: dict[str, Any]) -> None:
    global _cached
    blob_storage.upload_blob(_STATE_BLOB, _cipher().encrypt(json.dumps(state).encode()))
    _cached = state


def is_connected() -> bool:
    return bool(_load().get("refresh_token"))


# ========== Sign-in (OAuth 2.1 authorization code with PKCE) ==========

_token_lock = asyncio.Lock()


def _http() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(30, connect=10))


async def _endpoints(client: httpx.AsyncClient) -> dict[str, str]:
    """Find the sign-in endpoints the MCP server names, as any MCP client does."""
    server = urlsplit(MCP_URL)
    resource = await client.get(f"https://{server.netloc}/.well-known/oauth-protected-resource{server.path}")
    resource.raise_for_status()
    issuer = urlsplit(resource.json()["authorization_servers"][0])
    metadata = await client.get(f"https://{issuer.netloc}/.well-known/oauth-authorization-server{issuer.path}")
    metadata.raise_for_status()
    found = {
        name: metadata.json()[name]
        for name in ("authorization_endpoint", "token_endpoint", "registration_endpoint")
    }
    for url in found.values():
        host = urlsplit(url)
        if host.scheme != "https" or not f".{host.hostname}".endswith(".higgsfield.ai"):
            raise HiggsfieldError(f"Higgsfield named an unexpected sign-in address: {host.netloc}")
    return found


async def begin_sign_in(base_url: str, chat_id: int) -> str:
    """Start a sign-in and return the Higgsfield page to open."""
    redirect_uri = f"{base_url.rstrip('/')}{CALLBACK_PATH}"
    _cipher()
    async with _http() as client:
        endpoints = await _endpoints(client)
        registered = _load().get("client") or {}
        if registered.get("redirect_uri") != redirect_uri:
            response = await client.post(endpoints["registration_endpoint"], json={
                "client_name": "OpenCopilot",
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
                "scope": _SCOPE,
            })
            response.raise_for_status()
            registered = {"client_id": response.json()["client_id"], "redirect_uri": redirect_uri}
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    # Stored, because the app may scale to zero while the user signs in.
    _save({**_load(), "client": registered, "sign_in": {
        "state": state, "verifier": verifier, "chat_id": chat_id,
        "token_endpoint": endpoints["token_endpoint"], "expires_at": time.time() + _SIGN_IN_SECONDS,
    }})
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return f"{endpoints['authorization_endpoint']}?" + urlencode({
        "response_type": "code",
        "client_id": registered["client_id"],
        "redirect_uri": redirect_uri,
        "scope": _SCOPE,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": MCP_URL,
    })


async def finish_sign_in(state: str, code: str) -> int:
    """Trade the code from Higgsfield's redirect for tokens; returns the chat that asked.

    ``state`` is single-use and unguessable, so only the browser that opened
    the link from Telegram can finish the sign-in.
    """
    async with _token_lock:
        stored = dict(_load(fresh=True))
        pending = stored.pop("sign_in", None)
        if (
            not pending
            or not hmac.compare_digest(pending["state"].encode(), state.encode())
            or pending["expires_at"] < time.time()
        ):
            raise HiggsfieldError("This sign-in link has expired. Send /higgsfield in Telegram for a new one.")
        _save(stored)
        async with _http() as client:
            response = await client.post(pending["token_endpoint"], data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": stored["client"]["redirect_uri"],
                "client_id": stored["client"]["client_id"],
                "code_verifier": pending["verifier"],
                "resource": MCP_URL,
            })
        if response.status_code != 200:
            logger.error("Higgsfield refused the sign-in code (HTTP %s)", response.status_code)
            raise HiggsfieldError("Higgsfield didn't accept the sign-in. Send /higgsfield to try again.")
        _store_tokens(stored, response.json(), pending["token_endpoint"])
    return pending["chat_id"]


def _store_tokens(state: dict[str, Any], tokens: dict[str, Any], token_endpoint: str) -> dict[str, Any]:
    state = {
        **state,
        "access_token": tokens["access_token"],
        # A server that rotates refresh tokens sends a new one each time.
        "refresh_token": tokens.get("refresh_token") or state.get("refresh_token"),
        "expires_at": time.time() + float(tokens.get("expires_in") or 3600),
        "token_endpoint": token_endpoint,
    }
    _save(state)
    return state


async def access_token(*, rejected: str | None = None) -> str:
    """A current access token, refreshed when it is about to expire.

    Pass the token Higgsfield ``rejected`` to have it replaced; parallel calls
    that failed with the same one share a single refresh.
    """
    async with _token_lock:
        state = _load()
        if not state.get("refresh_token"):
            raise NotConnected()
        current = state["access_token"]
        if current != rejected and state.get("expires_at", 0) - time.time() > _REFRESH_MARGIN_SECONDS:
            return current
        response = await _refresh(state)
        if response.status_code in (400, 401):
            # Another copy of the app may have refreshed it (during a deploy).
            stored = _load(fresh=True)
            if stored.get("refresh_token") not in (None, state["refresh_token"]):
                state, response = stored, await _refresh(stored)
        if response.status_code in (400, 401):
            _save({"client": state["client"]})
            raise NotConnected("The Higgsfield sign-in has expired.")
        response.raise_for_status()
        return _store_tokens(state, response.json(), state["token_endpoint"])["access_token"]


async def _refresh(state: dict[str, Any]) -> httpx.Response:
    async with _http() as client:
        return await client.post(state["token_endpoint"], data={
            "grant_type": "refresh_token",
            "refresh_token": state["refresh_token"],
            "client_id": state["client"]["client_id"],
            "resource": MCP_URL,
        })


def disconnect() -> None:
    """Forget the sign-in. The app's registration is kept for the next one."""
    client = _load().get("client")
    if client:
        _save({"client": client})


# ========== MCP client ==========

class McpSession:
    """One session with Higgsfield's MCP server (Streamable HTTP)."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        # Tool calls such as jobs_wait and uploads can take a while to answer.
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(180, connect=15), transport=transport)
        self._session_id: str | None = None
        self._protocol = _PROTOCOL_VERSION
        self._next_id = 0
        self._started: dict[str, Any] | None = None
        self._start_lock = asyncio.Lock()

    async def close(self) -> None:
        await self._client.aclose()

    async def start(self) -> dict[str, Any]:
        async with self._start_lock:
            if self._started is None:
                reply = await self._send("initialize", {
                    "protocolVersion": _PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "OpenCopilot", "version": "1"},
                })
                if "result" not in reply:
                    raise HiggsfieldError(f"Higgsfield refused the connection: {reply.get('error')}")
                self._protocol = reply["result"].get("protocolVersion", _PROTOCOL_VERSION)
                await self._send("notifications/initialized", None)
                self._started = reply["result"]
            return self._started

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send one request; returns the JSON-RPC reply, holding ``result`` or ``error``."""
        await self.start()
        try:
            return await self._send(method, params or {})
        except _SessionLost:
            self._started = self._session_id = None
            await self.start()
            return await self._send(method, params or {})

    async def _send(self, method: str, params: dict[str, Any] | None) -> dict[str, Any]:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if not method.startswith("notifications/"):
            self._next_id += 1
            message["id"] = self._next_id
        # Only refusals that mean "not processed" lead to a second attempt, so
        # a paid request is never sent twice.
        token = await access_token()
        reply = await self._post(message, token)
        if reply is None:
            reply = await self._post(message, await access_token(rejected=token))
        if reply is None:
            raise NotConnected("Higgsfield no longer accepts this sign-in.")
        return reply

    async def _post(self, message: dict[str, Any], token: str) -> dict[str, Any] | None:
        """Post one message; None when Higgsfield rejected the token."""
        headers = {
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token}",
            "MCP-Protocol-Version": self._protocol,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        async with self._client.stream("POST", MCP_URL, json=message, headers=headers) as response:
            if response.status_code == 401:
                return None
            if response.status_code == 404 and self._session_id:
                raise _SessionLost()
            if response.status_code >= 400:
                raise HiggsfieldError(f"Higgsfield answered HTTP {response.status_code}.")
            self._session_id = response.headers.get("mcp-session-id") or self._session_id
            return await _read_reply(response, message["id"]) if "id" in message else {}


class _SessionLost(Exception):
    """The server no longer knows this session, so it didn't process the request."""


async def _read_reply(response: httpx.Response, request_id: int) -> dict[str, Any]:
    """The reply to one request, from a JSON body or an event stream."""
    if "text/event-stream" not in response.headers.get("content-type", ""):
        return json.loads(await response.aread())
    data: list[str] = []
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
        elif not line and data:
            message = json.loads("\n".join(data))
            data = []
            if message.get("id") == request_id and ("result" in message or "error" in message):
                return message
    if data:
        message = json.loads("\n".join(data))
        if message.get("id") == request_id:
            return message
    raise HiggsfieldError("Higgsfield closed the connection without answering.")

"""Paid Higgsfield requests need the owner's tap, and are never sent twice."""

import asyncio
import base64
import hashlib
import json
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import httpx

from app.services import blob_storage, higgsfield, higgsfield_gateway as gateway
from app.services.higgsfield_gateway import Answer


class MemoryStorage:
    """Stands in for blob storage."""

    def __init__(self):
        self.blobs: dict[str, bytes] = {}

    def __enter__(self):
        self._patches = [
            patch.object(blob_storage, "upload_blob", lambda path, data, *_: self.blobs.__setitem__(path, data)),
            patch.object(blob_storage, "get_blob_content", lambda path: self.blobs[path]),
            patch.object(higgsfield, "_cached", None),
            patch.object(higgsfield.settings, "telegram_webhook_secret", "webhook-secret"),
        ]
        for item in self._patches:
            item.start()
        return self

    def __exit__(self, *_):
        for item in self._patches:
            item.stop()


def sign_in(expires_in: float = 3600, **extra) -> None:
    higgsfield._save({
        "client": {"client_id": "app", "redirect_uri": "https://app/callback"},
        "access_token": "token-1", "refresh_token": "refresh-1", "expires_at": time.time() + expires_in,
        "token_endpoint": "https://higgsfield.ai/token", **extra,
    })


def token_reply(status: int, **body) -> httpx.Response:
    return httpx.Response(status, json=body, request=httpx.Request("POST", "https://higgsfield.ai/token"))


class FakeSession:
    """Higgsfield, recording what reaches it."""

    def __init__(self, error: Exception | None = None):
        self.sent: list[str] = []
        self.error = error

    async def request(self, _method, params):
        self.sent.append(params["name"])
        if self.error:
            raise self.error
        return {"result": {"content": [{"type": "text", "text": f"job for {params['name']}"}]}}

    async def close(self):
        pass


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def call(self, tool: str, verdict: dict | Exception, answer=Answer.APPROVED, session=None, replying=True):
        self.session = session or FakeSession()
        self.asked: list[str] = []

        async def ask(reason):
            self.asked.append(reason)
            return answer

        async def guard(_script, _event):
            if isinstance(verdict, Exception):
                raise verdict
            return json.dumps(verdict).encode()

        with patch.object(gateway, "_run_script", guard):
            reply = await gateway.handle(
                gateway.Run(ask=ask, session=self.session, replying=replying),
                {"id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {}}},
            )
        return reply["result"]

    async def test_free_calls_go_through_without_asking(self):
        await self.call("balance", {})
        self.assertEqual((self.session.sent, self.asked), (["balance"], []))

    async def test_an_approved_paid_call_is_sent_once(self):
        result = await self.call("generate_image", {"permissionDecision": "ask", "permissionDecisionReason": "page 2"})
        self.assertEqual((self.session.sent, self.asked), (["generate_image"], ["page 2"]))
        self.assertNotIn("isError", result)

    async def test_nothing_is_sent_unless_the_owner_approves(self):
        for answer in (Answer.DECLINED, Answer.EXPIRED, Answer.UNSENT):
            with self.subTest(answer=answer):
                result = await self.call("generate_image", {"permissionDecision": "ask"}, answer)
                self.assertEqual(self.session.sent, [])
                self.assertTrue(result["isError"])

    async def test_a_new_command_cannot_spend_before_the_user_answers_a_plan(self):
        result = await self.call("generate_image", {"permissionDecision": "ask"}, replying=False)
        self.assertEqual((self.session.sent, self.asked), ([], []))
        self.assertTrue(result["isError"])
        await self.call("balance", {}, replying=False)
        self.assertEqual(self.session.sent, ["balance"])

    async def test_refused_broken_or_unknown_verdicts_block_the_call(self):
        for verdict in (
            {"permissionDecision": "deny", "permissionDecisionReason": "not in the plan"},
            {"permissionDecision": "allow"}, {"unexpected": True}, RuntimeError("guard crashed"),
        ):
            with self.subTest(verdict=verdict):
                result = await self.call("generate_image", verdict)
                self.assertEqual((self.session.sent, self.asked), ([], []))
                self.assertTrue(result["isError"])

    async def test_records_that_failed_to_load_turn_higgsfield_off(self):
        with patch.object(blob_storage, "workspace_restored", False):
            result = await self.call("balance", {})
        self.assertEqual(self.session.sent, [])
        self.assertTrue(result["isError"])

    async def test_an_unconfirmed_paid_call_is_not_resent(self):
        result = await self.call(
            "generate_image", {"permissionDecision": "ask"}, session=FakeSession(httpx.ReadTimeout("slow")),
        )
        self.assertEqual(self.session.sent, ["generate_image"])
        self.assertIn("Never send it again", result["content"][0]["text"])

    async def test_the_record_of_a_paid_call_is_stored_before_it_is_sent(self):
        session = FakeSession()
        sent_when_stored = []
        with patch.object(blob_storage, "save_agent_edits", lambda: sent_when_stored.append(list(session.sent))):
            await self.call("generate_image", {"permissionDecision": "ask"}, session=session)
        self.assertEqual((sent_when_stored, session.sent), ([[]], ["generate_image"]))

        with patch.object(blob_storage, "save_agent_edits", side_effect=OSError("storage is down")):
            result = await self.call("generate_image", {"permissionDecision": "ask"})
        self.assertEqual(self.session.sent, [])
        self.assertTrue(result["isError"])

    async def test_a_call_the_agent_abandons_is_withdrawn(self):
        for how in ("cancelled", "disconnected"):
            with self.subTest(how=how):
                asked = asyncio.Event()
                withdrawn = []

                async def ask(_reason):
                    asked.set()
                    try:
                        await asyncio.sleep(60)
                    except asyncio.CancelledError:
                        withdrawn.append(True)
                        raise

                async def guard(_script, _event):
                    return b'{"permissionDecision": "ask"}'

                message = {"id": 7, "method": "tools/call", "params": {"name": "generate_image"}}
                with patch.object(gateway, "_run_script", guard):
                    async with gateway.open_run(ask, replying=True) as run:
                        run.session = FakeSession()
                        if how == "cancelled":
                            call = asyncio.create_task(gateway.handle(run, message))
                            await asyncio.wait_for(asked.wait(), 5)
                            await gateway.handle(run, {"method": "notifications/cancelled", "params": {"requestId": 7}})
                            self.assertTrue((await asyncio.wait_for(call, 5))["result"]["isError"])
                        else:
                            await asyncio.wait_for(self.post_then_hang_up(run, message, asked), 5)
                        self.assertEqual((withdrawn, run.session.sent), ([True], []))

    @staticmethod
    async def post_then_hang_up(run, message, when: asyncio.Event) -> None:
        """The CLI's request, through the whole app, on a connection that then drops."""
        from app.main import app
        body = [{"type": "http.request", "body": json.dumps(message).encode()}]

        async def receive():
            if body:
                return body.pop()
            await when.wait()
            return {"type": "http.disconnect"}

        async def send(_message):
            pass

        await app({
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": gateway.MCP_PATH, "raw_path": gateway.MCP_PATH.encode(), "query_string": b"", "root_path": "",
            "headers": [(b"authorization", f"Bearer {run.key}".encode())],
            "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80),
        }, receive, send)

    async def test_a_run_that_ends_still_hears_back_about_a_sent_paid_call(self):
        sent, events = asyncio.Event(), []

        class SlowSession(FakeSession):
            async def request(self, method, params):
                sent.set()
                await asyncio.sleep(0.05)
                events.append("answered")
                return await super().request(method, params)

            async def close(self):
                events.append("closed")

        async def ask(_reason):
            return Answer.APPROVED

        async def guard(_script, _event):
            return b'{"permissionDecision": "ask"}'

        with patch.object(gateway, "_run_script", guard), self.assertLogs(gateway.logger, "ERROR") as logs:
            async with gateway.open_run(ask, replying=True) as run:
                run.session = SlowSession()
                call = asyncio.create_task(gateway.handle(
                    run, {"id": 1, "method": "tools/call", "params": {"name": "generate_image"}},
                ))
                await asyncio.wait_for(sent.wait(), 5)
            await asyncio.wait([call])
        self.assertEqual(events, ["answered", "closed"])
        self.assertIn("job for generate_image", logs.output[0])

    async def test_only_an_open_run_has_access(self):
        async def ask(_reason):
            return Answer.APPROVED

        async with gateway.open_run(ask, replying=True) as run:
            self.assertIs(gateway.find_run(f"Bearer {run.key}"), run)
            self.assertIsNone(gateway.find_run("Bearer wrong"))
        self.assertIsNone(gateway.find_run(f"Bearer {run.key}"))


class SessionTests(unittest.IsolatedAsyncioTestCase):
    def session(self, reply):
        self.calls: list[tuple[str, str]] = []

        def respond(request: httpx.Request) -> httpx.Response:
            message = json.loads(request.content)
            token = request.headers["authorization"].removeprefix("Bearer ")
            self.calls.append((message["method"], token))
            if "id" not in message:
                return httpx.Response(202)
            if message["method"] == "initialize":
                return httpx.Response(200, json={"id": message["id"], "result": {}}, headers={"mcp-session-id": "s"})
            return reply(message, token)

        return higgsfield.McpSession(httpx.MockTransport(respond))

    def tool_calls(self) -> list[str]:
        return [token for method, token in self.calls if method == "tools/call"]

    async def test_replies_arrive_as_json_or_as_an_event_stream(self):
        def as_events(message, _token):
            events = [{"method": "notifications/progress"}, {"id": message["id"], "result": {"ok": 1}}]
            body = "".join(f"event: message\ndata: {json.dumps(event)}\n\n" for event in events)
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

        def as_json(message, _token):
            return httpx.Response(200, json={"id": message["id"], "result": {"ok": 1}})

        for reply in (as_events, as_json):
            with self.subTest(reply=reply.__name__), MemoryStorage():
                sign_in()
                result = await self.session(reply).request("tools/call", {})
                self.assertEqual(result["result"], {"ok": 1})

    async def test_a_rejected_token_is_renewed_and_the_call_repeated_once(self):
        async def refresh(_state):
            return token_reply(200, access_token="token-2", expires_in=60_000)

        def reply(message, token):
            ok = token == "token-2"
            return httpx.Response(200, json={"id": message["id"], "result": {}}) if ok else httpx.Response(401)

        with MemoryStorage(), patch.object(higgsfield, "_refresh", refresh):
            sign_in()
            await self.session(reply).request("tools/call", {})
        self.assertEqual(self.tool_calls(), ["token-1", "token-2"])

    async def test_a_call_that_may_have_been_processed_is_not_repeated(self):
        def server_error(_message, _token):
            return httpx.Response(502)

        def timeout(_message, _token):
            raise httpx.ReadTimeout("no answer")

        for reply in (server_error, timeout):
            with self.subTest(reply=reply.__name__), MemoryStorage():
                sign_in()
                with self.assertRaises((higgsfield.HiggsfieldError, httpx.HTTPError)):
                    await self.session(reply).request("tools/call", {})
                self.assertEqual(len(self.tool_calls()), 1)


class SignInTests(unittest.IsolatedAsyncioTestCase):
    async def test_tokens_are_encrypted_in_storage(self):
        with MemoryStorage() as storage:
            sign_in()
            stored = storage.blobs["private/higgsfield.json"]
            self.assertNotIn(b"refresh-1", stored)
            higgsfield._cached = None
            self.assertTrue(higgsfield.is_connected())
            with patch.object(higgsfield.settings, "telegram_webhook_secret", "another"):
                higgsfield._cached = None
                self.assertFalse(higgsfield.is_connected())

    async def test_parallel_calls_share_one_refresh_and_keep_the_new_refresh_token(self):
        refreshed = []

        async def refresh(state):
            refreshed.append(state["refresh_token"])
            return token_reply(200, access_token="token-2", refresh_token="refresh-2", expires_in=3600)

        with MemoryStorage(), patch.object(higgsfield, "_refresh", refresh):
            sign_in(expires_in=0)
            tokens = await asyncio.gather(*(higgsfield.access_token() for _ in range(8)))
            self.assertEqual((set(tokens), refreshed), ({"token-2"}, ["refresh-1"]))
            self.assertEqual(higgsfield._load(fresh=True)["refresh_token"], "refresh-2")

    async def test_an_expired_sign_in_asks_for_a_new_one(self):
        async def refresh(_state):
            return token_reply(400, error="invalid_grant")

        with MemoryStorage(), patch.object(higgsfield, "_refresh", refresh):
            sign_in(expires_in=0)
            with self.assertRaises(higgsfield.NotConnected):
                await higgsfield.access_token()
            self.assertFalse(higgsfield.is_connected())

    async def test_a_sign_in_link_survives_a_restart_works_once_and_expires(self):
        def higgsfield_ai(request):
            if request.url.path == "/.well-known/oauth-protected-resource/mcp":
                return httpx.Response(200, json={"authorization_servers": ["https://higgsfield.ai/_clerk"]})
            if request.url.path == "/.well-known/oauth-authorization-server/_clerk":
                return httpx.Response(200, json={
                    f"{name}_endpoint": f"https://higgsfield.ai/{name}"
                    for name in ("authorization", "token", "registration")
                })
            if request.url.path == "/registration":
                return httpx.Response(201, json={"client_id": "app"})
            form = dict(parse_qsl(request.content.decode()))
            challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest())
            self.assertEqual(challenge.rstrip(b"=").decode(), link["code_challenge"])
            self.assertEqual((form["code"], form["redirect_uri"]), ("code", link["redirect_uri"]))
            return httpx.Response(200, json={"access_token": "a", "refresh_token": "r", "expires_in": 60})

        def client():
            return httpx.AsyncClient(transport=httpx.MockTransport(higgsfield_ai))

        async def start() -> dict[str, str]:
            url = await higgsfield.begin_sign_in("https://app", 5)
            higgsfield._cached = None  # the app restarted
            return dict(parse_qsl(urlsplit(url).query))

        with MemoryStorage(), patch.object(higgsfield, "_http", client):
            link = await start()
            for wrong in ("", "gu\u00e9ss"):
                with self.assertRaises(higgsfield.HiggsfieldError):
                    await higgsfield.finish_sign_in(wrong, "code")
            self.assertEqual(await higgsfield.finish_sign_in(link["state"], "code"), 5)
            self.assertTrue(higgsfield.is_connected())
            with self.assertRaises(higgsfield.HiggsfieldError):
                await higgsfield.finish_sign_in(link["state"], "code")

            with patch.object(higgsfield, "_SIGN_IN_SECONDS", -1):
                link = await start()
            with self.assertRaises(higgsfield.HiggsfieldError):
                await higgsfield.finish_sign_in(link["state"], "code")


if __name__ == "__main__":
    unittest.main()

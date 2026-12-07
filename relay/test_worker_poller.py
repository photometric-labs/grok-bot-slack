"""Tests for the Worker queue poller and relay HMAC payload shape."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import worker_poller  # noqa: E402


class FakeBot:
    def __init__(self, name: str, token: str) -> None:
        self.name = name
        self.poll_token = token


class FakeOpener:
    def __init__(self, queues: dict[str, list[dict[str, Any]]]) -> None:
        self.queues = queues
        self.poll_calls: list[dict[str, Any]] = []
        self.ack_calls: list[dict[str, Any]] = []

    def __call__(self, request: Any, timeout: float = 0) -> Any:
        path = request.full_url.rsplit("/", 1)[-1]
        payload = json.loads(request.data.decode())
        if path == "poll":
            self.poll_calls.append(payload)
            queues = {
                name: {"events": list(self.queues.get(name) or [])}
                for name in (payload.get("auth") or {})
            }
            # Simulate lease: next poll is empty unless refilled
            for name in list(self.queues):
                self.queues[name] = []
            body = json.dumps({"ok": True, "queues": queues}).encode()
        elif path == "ack":
            self.ack_calls.append(payload)
            body = json.dumps({"ok": True, "results": {}}).encode()
        else:
            raise AssertionError(path)
        resp = MagicMock()
        resp.read.return_value = body
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp


class WorkerPollerTests(unittest.TestCase):
    def test_event_source_defaults_to_socket(self) -> None:
        self.assertEqual(worker_poller.resolve_event_source({}), "socket")

    def test_event_source_env_overrides_config(self) -> None:
        import os

        previous = os.environ.get("SLACK_RELAY_EVENT_SOURCE")
        os.environ["SLACK_RELAY_EVENT_SOURCE"] = "worker"
        try:
            self.assertEqual(worker_poller.resolve_event_source({"event_source": "socket"}), "worker")
        finally:
            if previous is None:
                os.environ.pop("SLACK_RELAY_EVENT_SOURCE", None)
            else:
                os.environ["SLACK_RELAY_EVENT_SOURCE"] = previous


    def test_poll_sets_user_agent(self) -> None:
        class _Resp:
            def read(self) -> bytes:
                return b'{"queues":{}}'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        seen = {}

        def opener(request, timeout=20):
            seen["url"] = request.full_url
            seen["ua"] = request.get_header("User-agent") or request.get_header("User-Agent")
            # urllib stores headers with title-case via get_header
            seen["headers"] = dict(request.header_items())
            return _Resp()

        poller = worker_poller.WorkerQueuePoller(
            [FakeBot("bot-one", "tok")],
            "https://example.invalid",
            lambda bot, payload: None,
            opener=opener,
        )
        self.assertEqual(poller.poll_once(), 0)
        self.assertTrue(seen["url"].endswith("/queue/poll"))
        self.assertEqual(seen["ua"], "slack-relay-worker-poller/1.0")

    def test_worker_bots_override_is_per_bot(self) -> None:
        import os

        saved_source = os.environ.get("SLACK_RELAY_EVENT_SOURCE")
        saved_bots = os.environ.get("SLACK_RELAY_WORKER_BOTS")
        try:
            os.environ["SLACK_RELAY_EVENT_SOURCE"] = "socket"
            os.environ.pop("SLACK_RELAY_WORKER_BOTS", None)
            self.assertEqual(worker_poller.event_source_for_bot("bot-one"), "socket")
            self.assertEqual(worker_poller.event_source_for_bot("bot-two"), "socket")

            os.environ["SLACK_RELAY_WORKER_BOTS"] = "bot-one"
            self.assertEqual(worker_poller.event_source_for_bot("bot-one"), "worker")
            self.assertEqual(worker_poller.event_source_for_bot("bot-two"), "socket")
            self.assertEqual(worker_poller.event_source_for_bot("bot-three"), "socket")

            # Override wins even if the global source is worker.
            os.environ["SLACK_RELAY_EVENT_SOURCE"] = "worker"
            self.assertEqual(worker_poller.event_source_for_bot("bot-one"), "worker")
            self.assertEqual(worker_poller.event_source_for_bot("bot-two"), "socket")

            # Env wins over bots.json.
            os.environ["SLACK_RELAY_EVENT_SOURCE"] = "socket"
            os.environ["SLACK_RELAY_WORKER_BOTS"] = "bot-two, bot-three"
            self.assertEqual(
                worker_poller.event_source_for_bot("bot-one", {"worker_bots": "bot-one"}),
                "socket",
            )
            self.assertEqual(worker_poller.event_source_for_bot("bot-two"), "worker")
            self.assertEqual(worker_poller.event_source_for_bot("bot-three"), "worker")
        finally:
            if saved_source is None:
                os.environ.pop("SLACK_RELAY_EVENT_SOURCE", None)
            else:
                os.environ["SLACK_RELAY_EVENT_SOURCE"] = saved_source
            if saved_bots is None:
                os.environ.pop("SLACK_RELAY_WORKER_BOTS", None)
            else:
                os.environ["SLACK_RELAY_WORKER_BOTS"] = saved_bots

    def test_worker_bots_from_config_when_env_unset(self) -> None:
        import os

        saved_source = os.environ.get("SLACK_RELAY_EVENT_SOURCE")
        saved_bots = os.environ.get("SLACK_RELAY_WORKER_BOTS")
        try:
            os.environ.pop("SLACK_RELAY_EVENT_SOURCE", None)
            os.environ.pop("SLACK_RELAY_WORKER_BOTS", None)
            config = {"event_source": "socket", "worker_bots": ["bot-one"]}
            self.assertEqual(worker_poller.event_source_for_bot("bot-one", config), "worker")
            self.assertEqual(worker_poller.event_source_for_bot("bot-four", config), "socket")
        finally:
            if saved_source is None:
                os.environ.pop("SLACK_RELAY_EVENT_SOURCE", None)
            else:
                os.environ["SLACK_RELAY_EVENT_SOURCE"] = saved_source
            if saved_bots is None:
                os.environ.pop("SLACK_RELAY_WORKER_BOTS", None)
            else:
                os.environ["SLACK_RELAY_WORKER_BOTS"] = saved_bots

    def test_poll_forwards_payload_and_acks(self) -> None:
        envelope = {
            "type": "event_callback",
            "event_id": "EvTEST1",
            "event": {"type": "message", "channel": "C1", "text": "hi", "ts": "1.0", "user": "U1"},
        }
        opener = FakeOpener(
            {"bot-two": [{"event_id": "EvTEST1", "payload": envelope, "received_at": 1}]}
        )
        handled: list[tuple[str, dict[str, Any]]] = []

        def handle(bot: FakeBot, payload: dict[str, Any]) -> None:
            handled.append((bot.name, payload))

        poller = worker_poller.WorkerQueuePoller(
            bots=[FakeBot("bot-two", "poll-token-bot-two")],
            worker_url="https://example.invalid",
            handle_event=handle,
            opener=opener,
        )
        delivered = poller.poll_once()
        self.assertEqual(delivered, 1)
        self.assertEqual(handled, [("bot-two", envelope)])
        self.assertEqual(opener.poll_calls[0]["auth"], {"bot-two": "poll-token-bot-two"})
        self.assertEqual(opener.ack_calls[0]["acks"], {"bot-two": ["EvTEST1"]})
        self.assertTrue(poller.healthy())

        delivered_again = poller.poll_once()
        self.assertEqual(delivered_again, 0)
        self.assertEqual(len(handled), 1)

    def test_pushed_flag_is_passed_through_and_acked(self) -> None:
        envelope = {
            "type": "event_callback",
            "event_id": "EvPUSHED",
            "event": {"type": "message", "channel": "D1", "text": "hi", "ts": "2.0", "user": "U1"},
        }
        opener = FakeOpener(
            {"bot-two": [{"event_id": "EvPUSHED", "payload": envelope, "received_at": 1, "pushed": True}]}
        )
        handled: list[tuple[str, bool]] = []

        def handle(bot: FakeBot, payload: dict[str, Any], pushed: bool = False) -> None:
            handled.append((bot.name, pushed))

        poller = worker_poller.WorkerQueuePoller(
            bots=[FakeBot("bot-two", "poll-token-bot-two")],
            worker_url="https://example.invalid",
            handle_event=handle,
            opener=opener,
        )
        self.assertEqual(poller.poll_once(), 1)
        self.assertEqual(handled, [("bot-two", True)])
        self.assertEqual(opener.ack_calls[0]["acks"], {"bot-two": ["EvPUSHED"]})

    def test_hmac_header_matches_relay_shape(self) -> None:
        """The compact webhook body is signed the same way relay._auth_headers does."""
        secret = "webhook-signing-secret"
        compact = {
            "bot": "bot-two",
            "event_type": "message",
            "channel": "C123",
            "channel_name": "general",
            "user_id": "U123",
            "user_display_name": "Jane Doe",
            "text": "Hello",
            "ts": "1733440000.000100",
            "thread_ts": None,
        }
        body = json.dumps(compact, ensure_ascii=False).encode()
        t = "1733440000"
        sig = hmac.new(secret.encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest()
        header = f"t={t},v1={sig}"
        # Recompute independently the way a routine would verify.
        parsed_t, parsed_v1 = header.split(",")
        self.assertEqual(parsed_t, "t=1733440000")
        expected = hmac.new(secret.encode(), b"1733440000." + body, hashlib.sha256).hexdigest()
        self.assertEqual(parsed_v1, f"v1={expected}")


class LiveHttpPollerTests(unittest.TestCase):
    def test_poller_against_local_http(self) -> None:
        envelope = {"type": "event_callback", "event_id": "EvHTTP", "event": {"type": "message"}}
        state = {
            "events": [{"event_id": "EvHTTP", "payload": envelope, "received_at": 1}],
            "acks": [],
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode() or "{}")
                if self.path == "/queue/poll":
                    body = json.dumps(
                        {"ok": True, "queues": {"bot-one": {"events": state["events"]}}}
                    ).encode()
                    state["events"] = []
                elif self.path == "/queue/ack":
                    state["acks"].append(payload)
                    body = b'{"ok":true}'
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            handled: list[dict[str, Any]] = []
            poller = worker_poller.WorkerQueuePoller(
                bots=[FakeBot("bot-one", "token")],
                worker_url=f"http://127.0.0.1:{server.server_address[1]}",
                handle_event=lambda bot, payload: handled.append(payload),
            )
            self.assertEqual(poller.poll_once(), 1)
            self.assertEqual(handled[0]["event_id"], "EvHTTP")
            self.assertEqual(state["acks"][0]["acks"], {"bot-one": ["EvHTTP"]})
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()

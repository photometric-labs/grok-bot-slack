#!/usr/bin/env python3
"""Offline unit tests for /react and /post_as_admin with mocked Slack calls."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from slack_sdk.errors import SlackApiError

import relay


def _err(code: str) -> SlackApiError:
    return SlackApiError(code, {"ok": False, "error": code})


class FakeWeb:
    def __init__(self, token: str = "", fail: dict[str, str] | None = None, user_id: str = "U0BOT") -> None:
        self.token = token
        self.fail = fail or {}
        self.user_id = user_id
        self.calls: list[tuple[str, dict]] = []

    def _call(self, method: str, **kw):
        self.calls.append((method, kw))
        if method in self.fail:
            raise _err(self.fail[method])

    def reactions_add(self, **kw):
        self._call("reactions_add", **kw)
        return {"ok": True}

    def reactions_remove(self, **kw):
        self._call("reactions_remove", **kw)
        return {"ok": True}

    def auth_test(self):
        self._call("auth_test")
        return {"ok": True, "user_id": self.user_id}

    def conversations_open(self, **kw):
        self._call("conversations_open", **kw)
        return {"ok": True, "channel": {"id": "D0ADMINBOT"}}

    def chat_postMessage(self, **kw):
        self._call("chat_postMessage", **kw)
        return {"ok": True, "channel": kw["channel"], "ts": "1765000000.000100"}


class ReactTest(unittest.TestCase):
    def test_add(self):
        web = FakeWeb()
        code, out = relay.react_message(web, {"channel": "C1", "ts": "1.2", "name": ":eyes:"})
        self.assertEqual((code, out["ok"]), (200, True))
        self.assertEqual(web.calls, [("reactions_add", {"channel": "C1", "timestamp": "1.2", "name": "eyes"})])

    def test_remove(self):
        web = FakeWeb()
        code, out = relay.react_message(web, {"channel": "C1", "ts": "1.2", "name": "eyes", "remove": True})
        self.assertTrue(out["ok"])
        self.assertEqual(web.calls[0][0], "reactions_remove")

    def test_already_reacted_and_no_reaction_ok(self):
        code, out = relay.react_message(FakeWeb(fail={"reactions_add": "already_reacted"}),
                                        {"channel": "C1", "ts": "1.2", "name": "eyes"})
        self.assertEqual((code, out["ok"]), (200, True))
        code, out = relay.react_message(FakeWeb(fail={"reactions_remove": "no_reaction"}),
                                        {"channel": "C1", "ts": "1.2", "name": "eyes", "remove": True})
        self.assertEqual((code, out["ok"]), (200, True))

    def test_other_error(self):
        code, out = relay.react_message(FakeWeb(fail={"reactions_add": "missing_scope"}),
                                        {"channel": "C1", "ts": "1.2", "name": "eyes"})
        self.assertEqual((code, out), (502, {"ok": False, "error": "missing_scope"}))

    def test_missing_fields(self):
        code, out = relay.react_message(FakeWeb(), {"channel": "C1", "name": "eyes"})
        self.assertEqual(code, 400)
        self.assertFalse(out["ok"])


class PostAsAdminTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.token_path = Path(self.tmp.name) / "admin_user.token"
        self.token_path.write_text("fake-user-token\n")
        os.chmod(self.token_path, 0o600)
        self.clients: list[FakeWeb] = []

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, fail=None):
        def factory(token: str):
            c = FakeWeb(token=token, fail=fail, user_id="U0ELBOT")
            self.clients.append(c)
            return c
        return factory

    def test_missing_token_file(self):
        code, out = relay.post_as_admin({"channel": "C1", "text": "hi"}, {}, self.make(),
                                        Path(self.tmp.name) / "nope.token")
        self.assertEqual(code, 503)
        self.assertIn("admin_user.token", out["error"])
        self.assertEqual(self.clients, [])

    def test_channel_post(self):
        code, out = relay.post_as_admin({"channel": "C1", "text": "hi", "thread_ts": "9.9"}, {},
                                        self.make(), self.token_path)
        self.assertEqual(out, {"ok": True, "channel": "C1", "ts": "1765000000.000100"})
        self.assertEqual(self.clients[0].token, "fake-user-token")
        self.assertEqual(self.clients[0].calls, [("chat_postMessage", {"channel": "C1", "text": "hi", "thread_ts": "9.9"})])

    def test_to_bot_resolves_via_auth_test(self):
        bots = {"bot-one": SimpleNamespace(user_id=None, bot_token="fake-bot-token")}
        code, out = relay.post_as_admin({"to_bot": "bot-one", "text": "ping"}, bots,
                                        self.make(), self.token_path)
        self.assertEqual((code, out["channel"]), (200, "D0ADMINBOT"))
        user_client, bot_client = self.clients
        self.assertEqual(bot_client.token, "fake-bot-token")
        self.assertEqual(bot_client.calls, [("auth_test", {})])
        self.assertEqual(user_client.calls[0], ("conversations_open", {"users": "U0ELBOT"}))
        self.assertEqual(user_client.calls[1][1]["channel"], "D0ADMINBOT")

    def test_to_bot_uses_cached_user_id(self):
        bots = {"bot-one": SimpleNamespace(user_id="U0CACHED", bot_token="x")}
        code, out = relay.post_as_admin({"to_bot": "bot-one", "text": "ping"}, bots,
                                        self.make(), self.token_path)
        self.assertTrue(out["ok"])
        self.assertEqual(len(self.clients), 1)
        self.assertEqual(self.clients[0].calls[0], ("conversations_open", {"users": "U0CACHED"}))

    def test_unknown_bot_and_validation(self):
        code, _ = relay.post_as_admin({"to_bot": "nobody", "text": "x"}, {}, self.make(), self.token_path)
        self.assertEqual(code, 404)
        code, _ = relay.post_as_admin({"text": "x"}, {}, self.make(), self.token_path)
        self.assertEqual(code, 400)
        code, _ = relay.post_as_admin({"channel": "C1"}, {}, self.make(), self.token_path)
        self.assertEqual(code, 400)

    def test_slack_error(self):
        code, out = relay.post_as_admin({"channel": "C1", "text": "x"}, {},
                                        self.make(fail={"chat_postMessage": "not_in_channel"}), self.token_path)
        self.assertEqual((code, out), (502, {"ok": False, "error": "not_in_channel"}))


if __name__ == "__main__":
    unittest.main()

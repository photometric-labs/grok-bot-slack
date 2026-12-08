#!/usr/bin/env python3
"""Offline unit tests for POST /status (Agent experience "working" line) with mocked Slack calls."""

from __future__ import annotations

import unittest

from slack_sdk.errors import SlackApiError

import relay


def _err(code: str) -> SlackApiError:
    return SlackApiError(code, {"ok": False, "error": code})


class FakeWeb:
    def __init__(self, fail: dict[str, str] | None = None) -> None:
        self.fail = fail or {}
        self.calls: list[tuple[str, dict]] = []

    def api_call(self, method: str, *, json=None, **kw):
        self.calls.append((method, dict(json or {})))
        if method in self.fail:
            raise _err(self.fail[method])
        return {"ok": True}


class StatusTest(unittest.TestCase):
    def test_default_working_uses_assistant(self):
        web = FakeWeb()
        code, out = relay.set_working_status(web, {"channel": "D1", "thread_ts": "1.2"})
        self.assertEqual(code, 200)
        self.assertTrue(out["ok"])
        self.assertEqual(out["used"], "assistant.threads.setStatus")
        self.assertEqual(
            web.calls,
            [("assistant.threads.setStatus", {"channel_id": "D1", "thread_ts": "1.2", "status": relay.DEFAULT_WORKING_STATUS})],
        )

    def test_ts_alias_and_custom_text(self):
        web = FakeWeb()
        code, out = relay.set_working_status(web, {"channel": "D1", "ts": "3.4", "status": "is thinking..."})
        self.assertEqual(code, 200)
        self.assertEqual(out["thread_ts"], "3.4")
        self.assertEqual(web.calls[0][1]["status"], "is thinking...")

    def test_clear_sends_empty_status(self):
        web = FakeWeb()
        code, out = relay.set_working_status(web, {"channel": "D1", "thread_ts": "1.2", "clear": True})
        self.assertEqual(code, 200)
        self.assertTrue(out["clear"])
        self.assertEqual(web.calls[0][1]["status"], "")

    def test_empty_status_string_clears(self):
        web = FakeWeb()
        code, out = relay.set_working_status(web, {"channel": "D1", "thread_ts": "1.2", "status": ""})
        self.assertEqual(code, 200)
        self.assertTrue(out["clear"])
        self.assertEqual(web.calls[0][1]["status"], "")

    def test_fallback_to_agents_when_assistant_fails(self):
        web = FakeWeb(fail={"assistant.threads.setStatus": "missing_scope"})
        code, out = relay.set_working_status(web, {"channel": "D1", "thread_ts": "1.2"})
        self.assertEqual(code, 200)
        self.assertEqual(out["used"], "agents.sessions.setStatus")
        self.assertEqual([c[0] for c in web.calls], ["assistant.threads.setStatus", "agents.sessions.setStatus"])
        self.assertEqual(web.calls[1][1], {"channel_id": "D1", "thread_ts": "1.2", "status": "processing"})
        self.assertEqual(out["attempts"][0]["error"], "missing_scope")

    def test_clear_fallback_sets_agents_active(self):
        web = FakeWeb(fail={"assistant.threads.setStatus": "missing_scope"})
        code, out = relay.set_working_status(web, {"channel": "D1", "thread_ts": "1.2", "clear": True})
        self.assertEqual(code, 200)
        self.assertEqual(web.calls[1][1]["status"], "active")

    def test_method_agents_only(self):
        web = FakeWeb()
        code, out = relay.set_working_status(web, {"channel": "D1", "thread_ts": "1.2", "method": "agents"})
        self.assertEqual(code, 200)
        self.assertEqual([c[0] for c in web.calls], ["agents.sessions.setStatus"])

    def test_method_assistant_only_no_fallback(self):
        web = FakeWeb(fail={"assistant.threads.setStatus": "missing_scope"})
        code, out = relay.set_working_status(web, {"channel": "D1", "thread_ts": "1.2", "method": "assistant"})
        self.assertEqual(code, 502)
        self.assertFalse(out["ok"])
        self.assertEqual([c[0] for c in web.calls], ["assistant.threads.setStatus"])

    def test_both_fail(self):
        web = FakeWeb(fail={"assistant.threads.setStatus": "missing_scope", "agents.sessions.setStatus": "not_authorized"})
        code, out = relay.set_working_status(web, {"channel": "D1", "thread_ts": "1.2"})
        self.assertEqual(code, 502)
        self.assertIn("not_authorized", out["error"])

    def test_validation(self):
        web = FakeWeb()
        self.assertEqual(relay.set_working_status(web, {"thread_ts": "1.2"})[0], 400)
        self.assertEqual(relay.set_working_status(web, {"channel": "D1"})[0], 400)
        self.assertEqual(relay.set_working_status(web, {"channel": "D1", "thread_ts": "1", "method": "x"})[0], 400)
        self.assertEqual(relay.set_working_status(web, {"channel": "D1", "thread_ts": "1", "agent_status": "busy"})[0], 400)
        self.assertEqual(web.calls, [])


if __name__ == "__main__":
    unittest.main()

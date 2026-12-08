#!/usr/bin/env python3
"""Offline unit tests for POST /status (Agent experience "working" line) with mocked Slack calls."""

from __future__ import annotations

import unittest

from slack_sdk.errors import SlackApiError

import relay


def _err(code: str) -> SlackApiError:
    return SlackApiError(code, {"ok": False, "error": code})


class FakeWeb:
    def __init__(self, fail: dict[str, str] | None = None, messages: dict[str, dict] | None = None) -> None:
        # messages: ts -> message dict returned by conversations.replies / conversations.history
        self.messages = messages or {}
        self.fail = fail or {}
        self.calls: list[tuple[str, dict]] = []

    def api_call(self, method: str, *, json=None, params=None, **kw):
        if method in ("conversations.replies", "conversations.history"):
            if json is not None or kw.get("http_verb") != "GET":
                raise _err("invalid_arguments")  # Slack rejects JSON bodies on these read methods
            json = params
        self.calls.append((method, dict(json or {})))
        if method in self.fail:
            raise _err(self.fail[method])
        if method in ("conversations.replies", "conversations.history"):
            ts = str((json or {}).get("ts") or (json or {}).get("latest"))
            m = self.messages.get(ts)
            return {"ok": True, "messages": [m] if m else []}
        return {"ok": True}

    def status_calls(self):
        return [(m, p) for m, p in self.calls if not m.startswith("conversations.")]


class StatusTest(unittest.TestCase):
    def test_default_working_uses_assistant(self):
        web = FakeWeb()
        code, out = relay.set_working_status(web, {"channel": "D1", "thread_ts": "1.2"})
        self.assertEqual(code, 200)
        self.assertTrue(out["ok"])
        self.assertEqual(out["used"], "assistant.threads.setStatus")
        self.assertEqual(
            web.status_calls(),
            [("assistant.threads.setStatus", {"channel_id": "D1", "thread_ts": "1.2", "status": relay.DEFAULT_WORKING_STATUS})],
        )

    def test_ts_alias_and_custom_text(self):
        web = FakeWeb()
        code, out = relay.set_working_status(web, {"channel": "D1", "ts": "3.4", "status": "is thinking..."})
        self.assertEqual(code, 200)
        self.assertEqual(out["thread_ts"], "3.4")
        self.assertEqual(web.status_calls()[0][1]["status"], "is thinking...")

    def test_clear_sends_empty_status(self):
        web = FakeWeb()
        code, out = relay.set_working_status(web, {"channel": "D1", "thread_ts": "1.2", "clear": True})
        self.assertEqual(code, 200)
        self.assertTrue(out["clear"])
        self.assertEqual(web.status_calls()[0][1]["status"], "")

    def test_empty_status_string_clears(self):
        web = FakeWeb()
        code, out = relay.set_working_status(web, {"channel": "D1", "thread_ts": "1.2", "status": ""})
        self.assertEqual(code, 200)
        self.assertTrue(out["clear"])
        self.assertEqual(web.status_calls()[0][1]["status"], "")

    def test_fallback_to_agents_when_assistant_fails(self):
        web = FakeWeb(fail={"assistant.threads.setStatus": "missing_scope"})
        code, out = relay.set_working_status(web, {"channel": "D1", "thread_ts": "1.2"})
        self.assertEqual(code, 200)
        self.assertEqual(out["used"], "agents.sessions.setStatus")
        self.assertEqual([c[0] for c in web.status_calls()], ["assistant.threads.setStatus", "agents.sessions.setStatus"])
        self.assertEqual(web.status_calls()[1][1], {"channel_id": "D1", "thread_ts": "1.2", "status": "processing"})
        self.assertEqual(out["attempts"][0]["error"], "missing_scope")

    def test_clear_fallback_sets_agents_active(self):
        web = FakeWeb(fail={"assistant.threads.setStatus": "missing_scope"})
        code, out = relay.set_working_status(web, {"channel": "D1", "thread_ts": "1.2", "clear": True})
        self.assertEqual(code, 200)
        self.assertEqual(web.status_calls()[1][1]["status"], "active")

    def test_method_agents_only(self):
        web = FakeWeb()
        code, out = relay.set_working_status(web, {"channel": "D1", "thread_ts": "1.2", "method": "agents"})
        self.assertEqual(code, 200)
        self.assertEqual([c[0] for c in web.status_calls()], ["agents.sessions.setStatus"])

    def test_method_assistant_only_no_fallback(self):
        web = FakeWeb(fail={"assistant.threads.setStatus": "missing_scope"})
        code, out = relay.set_working_status(web, {"channel": "D1", "thread_ts": "1.2", "method": "assistant"})
        self.assertEqual(code, 502)
        self.assertFalse(out["ok"])
        self.assertEqual([c[0] for c in web.status_calls()], ["assistant.threads.setStatus"])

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
        self.assertEqual(web.status_calls(), [])

class ThreadRootResolutionTest(unittest.TestCase):
    """POST /status resolves a reply ts to the thread's first message ts."""

    def setUp(self):
        relay._thread_root_cache.clear()

    def _web(self, **kw):
        return FakeWeb(messages={
            "100.1": {"ts": "100.1", "text": "root"},                      # thread root (top-level)
            "102.3": {"ts": "102.3", "thread_ts": "100.1", "text": "reply"},  # reply in that thread
            "50.0": {"ts": "50.0", "thread_ts": "50.0", "text": "top-level DM"},
        }, **kw)

    def test_reply_ts_resolved_to_root(self):
        web = self._web()
        code, out = relay.set_working_status(web, {"channel": "C1", "ts": "102.3"})
        self.assertEqual(code, 200)
        self.assertEqual(out["thread_ts"], "100.1")
        self.assertEqual(out["requested_ts"], "102.3")
        self.assertEqual(out["root_resolution"], "reply_resolved_to_root")
        self.assertEqual(web.status_calls(), [("assistant.threads.setStatus", {"channel_id": "C1", "thread_ts": "100.1", "status": relay.DEFAULT_WORKING_STATUS})])

    def test_reply_ts_clear_uses_root(self):
        web = self._web()
        code, out = relay.set_working_status(web, {"channel": "C1", "thread_ts": "102.3", "clear": True})
        self.assertEqual(code, 200)
        self.assertTrue(out["clear"])
        self.assertEqual(web.status_calls(), [("assistant.threads.setStatus", {"channel_id": "C1", "thread_ts": "100.1", "status": ""})])

    def test_root_and_top_level_keep_own_ts(self):
        for ts in ("100.1", "50.0"):
            web = self._web()
            code, out = relay.set_working_status(web, {"channel": "C1", "thread_ts": ts})
            self.assertEqual(code, 200)
            self.assertEqual(out["thread_ts"], ts)
            self.assertEqual(out["root_resolution"], "top_level")

    def test_lookup_is_cached(self):
        web = self._web()
        relay.set_working_status(web, {"channel": "C1", "ts": "102.3"})
        code, out = relay.set_working_status(web, {"channel": "C1", "ts": "102.3", "clear": True})
        self.assertEqual(out["root_resolution"], "cache")
        self.assertEqual(out["thread_ts"], "100.1")
        lookups = [m for m, _ in web.calls if m.startswith("conversations.")]
        self.assertEqual(lookups, ["conversations.replies"])

    def test_history_fallback_when_replies_fails(self):
        web = self._web(fail={"conversations.replies": "thread_not_found"})
        code, out = relay.set_working_status(web, {"channel": "C1", "ts": "102.3"})
        self.assertEqual(code, 200)
        self.assertEqual(out["thread_ts"], "100.1")
        self.assertEqual([m for m, _ in web.calls][:2], ["conversations.replies", "conversations.history"])

    def test_lookup_failure_keeps_given_ts(self):
        web = self._web(fail={"conversations.replies": "missing_scope", "conversations.history": "missing_scope"})
        code, out = relay.set_working_status(web, {"channel": "C1", "ts": "102.3"})
        self.assertEqual(code, 200)
        self.assertEqual(out["thread_ts"], "102.3")
        self.assertEqual(out["root_resolution"], "lookup_failed")

    def test_resolve_root_false_skips_lookup(self):
        web = self._web()
        code, out = relay.set_working_status(web, {"channel": "C1", "ts": "102.3", "resolve_root": False})
        self.assertEqual(code, 200)
        self.assertEqual(out["thread_ts"], "102.3")
        self.assertEqual(out["root_resolution"], "disabled")
        self.assertEqual([m for m, _ in web.calls], ["assistant.threads.setStatus"])

    def test_agents_fallback_uses_resolved_root(self):
        web = self._web(fail={"assistant.threads.setStatus": "invalid_thread_ts"})
        code, out = relay.set_working_status(web, {"channel": "C1", "ts": "102.3"})
        self.assertEqual(code, 200)
        self.assertEqual(out["used"], "agents.sessions.setStatus")
        self.assertEqual(web.status_calls()[-1], ("agents.sessions.setStatus", {"channel_id": "C1", "thread_ts": "100.1", "status": "processing"}))


if __name__ == "__main__":
    unittest.main()

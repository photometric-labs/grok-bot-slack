#!/usr/bin/env python3
"""Offline unit tests for POST /post Block Kit blocks and attachments pass-through."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

import relay


BLOCKS = [
    {
        "type": "section",
        "text": {"type": "mrkdwn", "text": "Hello from *Block Kit*"},
    }
]
ATTACHMENTS = [{"color": "#36a64f", "text": "legacy attachment"}]


class FakeWeb:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def chat_postMessage(self, **kwargs):
        self.calls.append(dict(kwargs))
        return SimpleNamespace(
            data={
                "ok": True,
                "channel": kwargs["channel"],
                "ts": "1765000000.000100",
            }
        )


def _post(web: FakeWeb, body: dict) -> tuple[int, dict]:
    """Mirror _handle_post: validate, then forward kwargs to chat_postMessage."""
    kwargs, err = relay.prepare_chat_post_kwargs(body)
    if err:
        return 400, err
    assert kwargs is not None
    resp = web.chat_postMessage(**kwargs)
    return 200, {"ok": True, **dict(resp.data)}


class PostBlocksTest(unittest.TestCase):
    def test_plain_post_still_requires_text_and_omits_blocks(self) -> None:
        web = FakeWeb()
        code, out = _post(web, {"channel": "C1", "text": "Hello"})
        self.assertEqual(code, 200)
        self.assertTrue(out["ok"])
        self.assertEqual(web.calls, [{"channel": "C1", "text": "Hello"}])

    def test_forwards_blocks_and_keeps_text(self) -> None:
        web = FakeWeb()
        code, out = _post(
            web,
            {
                "channel": "C1",
                "text": "Hello fallback",
                "blocks": BLOCKS,
                "thread_ts": "9.9",
            },
        )
        self.assertEqual(code, 200)
        self.assertTrue(out["ok"])
        self.assertEqual(
            web.calls,
            [
                {
                    "channel": "C1",
                    "text": "Hello fallback",
                    "thread_ts": "9.9",
                    "blocks": BLOCKS,
                }
            ],
        )

    def test_forwards_attachments(self) -> None:
        web = FakeWeb()
        code, out = _post(
            web,
            {
                "channel": "C1",
                "text": "Hello fallback",
                "attachments": ATTACHMENTS,
            },
        )
        self.assertEqual(code, 200)
        self.assertTrue(out["ok"])
        self.assertEqual(
            web.calls,
            [{"channel": "C1", "text": "Hello fallback", "attachments": ATTACHMENTS}],
        )

    def test_forwards_blocks_and_attachments_together(self) -> None:
        web = FakeWeb()
        code, out = _post(
            web,
            {
                "channel": "C1",
                "text": "Hello fallback",
                "blocks": BLOCKS,
                "attachments": ATTACHMENTS,
            },
        )
        self.assertEqual(code, 200)
        self.assertTrue(out["ok"])
        self.assertEqual(web.calls[0]["blocks"], BLOCKS)
        self.assertEqual(web.calls[0]["attachments"], ATTACHMENTS)
        self.assertEqual(web.calls[0]["text"], "Hello fallback")

    def test_null_blocks_and_attachments_are_ignored(self) -> None:
        web = FakeWeb()
        code, out = _post(
            web,
            {
                "channel": "C1",
                "text": "Hello",
                "blocks": None,
                "attachments": None,
            },
        )
        self.assertEqual(code, 200)
        self.assertTrue(out["ok"])
        self.assertEqual(web.calls, [{"channel": "C1", "text": "Hello"}])

    def test_non_list_blocks_returns_400(self) -> None:
        web = FakeWeb()
        code, out = _post(
            web,
            {"channel": "C1", "text": "Hello", "blocks": {"type": "section"}},
        )
        self.assertEqual(code, 400)
        self.assertEqual(out, {"ok": False, "error": "blocks must be a list"})
        self.assertEqual(web.calls, [])

    def test_non_list_attachments_returns_400(self) -> None:
        web = FakeWeb()
        code, out = _post(
            web,
            {"channel": "C1", "text": "Hello", "attachments": "nope"},
        )
        self.assertEqual(code, 400)
        self.assertEqual(out, {"ok": False, "error": "attachments must be a list"})
        self.assertEqual(web.calls, [])

    def test_missing_text_still_400(self) -> None:
        web = FakeWeb()
        code, out = _post(web, {"channel": "C1", "blocks": BLOCKS})
        self.assertEqual(code, 400)
        self.assertEqual(out, {"ok": False, "error": "channel and text are required"})
        self.assertEqual(web.calls, [])

    def test_empty_lists_are_forwarded(self) -> None:
        kwargs, err = relay.prepare_chat_post_kwargs(
            {"channel": "C1", "text": "Hello", "blocks": [], "attachments": []}
        )
        self.assertIsNone(err)
        self.assertEqual(kwargs["blocks"], [])
        self.assertEqual(kwargs["attachments"], [])


if __name__ == "__main__":
    unittest.main()

"""Per-bot token switch in tools/slack_read.py (no network, fake tokens)."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
import slack_read  # noqa: E402


class TokenSwitch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "bots.json").write_text(
            '{"bots":[{"name":"bot-one","bot_token_env":"SLACK_ONE_BOT_TOKEN"},'
            '{"name":"bot-two","bot_token_env":"SLACK_BOT_TWO_BOT_TOKEN"}]}'
        )
        (self.root / ".env").write_text(
            "SLACK_ONE_BOT_TOKEN=fake-one\nexport SLACK_BOT_TWO_BOT_TOKEN='fake-two'\n"
        )

    def tearDown(self):
        self.tmp.cleanup()

    def env(self, **kw):
        base = {"SLACK_TOOLS_ENV": str(self.root / ".env")}
        base.update(kw)
        return mock.patch.dict(os.environ, base, clear=True)

    def test_default(self):
        with self.env():
            self.assertEqual(slack_read.token_env_name(self.root / ".env"), "SLACK_BOT_ONE_BOT_TOKEN")

    def test_read_as_bots_json_name(self):
        with self.env(SLACK_READ_AS="bot-one"):
            self.assertEqual(slack_read.load_token(), "fake-one")

    def test_read_as_short_key(self):
        with self.env(SLACK_READ_AS="bot-two"):
            self.assertEqual(slack_read.load_token(), "fake-two")
        with self.env(SLACK_READ_AS="BOT_TWO"):
            self.assertEqual(slack_read.token_env_name(self.root / ".env"), "SLACK_BOT_TWO_BOT_TOKEN")

    def test_explicit_env_name_wins(self):
        with self.env(SLACK_READ_AS="bot-two", SLACK_TOOLS_TOKEN_ENV="SLACK_ONE_BOT_TOKEN"):
            self.assertEqual(slack_read.load_token(), "fake-one")


if __name__ == "__main__":
    unittest.main()

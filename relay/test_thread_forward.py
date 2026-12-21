#!/usr/bin/env python3
"""Offline unit tests for thread-forward filtering and upload path checks."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import relay


BOT = "U123BOT"
CHANNEL = "C123CHANNEL"
THREAD = "1733440000.000100"
FOLLOW = "1733440100.000200"


class MentionsDmsFilterTest(unittest.TestCase):
    def test_dm_is_forwarded(self) -> None:
        self.assertTrue(
            relay.should_forward_mentions_dms("D123456789", "hello", None, BOT, {})
        )

    def test_channel_mention_is_forwarded(self) -> None:
        self.assertTrue(
            relay.should_forward_mentions_dms(CHANNEL, f"hey <@{BOT}>", None, BOT, {})
        )

    def test_plain_channel_message_is_not_forwarded(self) -> None:
        self.assertFalse(
            relay.should_forward_mentions_dms(CHANNEL, "hello everyone", None, BOT, {})
        )

    def test_untracked_thread_reply_is_not_forwarded(self) -> None:
        self.assertFalse(
            relay.should_forward_mentions_dms(CHANNEL, "follow up", THREAD, BOT, {})
        )

    def test_parent_user_id_matching_bot_forwards_when_threads_empty(self) -> None:
        self.assertTrue(
            relay.should_forward_mentions_dms(
                CHANNEL, "follow up", THREAD, BOT, {}, parent_user_id=BOT
            )
        )

    def test_other_bots_parent_user_id_does_not_forward(self) -> None:
        self.assertFalse(
            relay.should_forward_mentions_dms(
                CHANNEL, "follow up", THREAD, BOT, {}, parent_user_id="UOTHERBOT"
            )
        )

    def test_tracked_thread_reply_is_forwarded(self) -> None:
        tracked = {CHANNEL: {THREAD}}
        self.assertTrue(
            relay.should_forward_mentions_dms(CHANNEL, "follow up", THREAD, BOT, tracked)
        )

    def test_tracked_thread_in_other_channel_is_not_forwarded(self) -> None:
        tracked = {"C999OTHER": {THREAD}}
        self.assertFalse(
            relay.should_forward_mentions_dms(CHANNEL, "follow up", THREAD, BOT, tracked)
        )

    def test_loop_guard_still_blocks_bot_own_message(self) -> None:
        class LoopRelay(relay.Relay):
            def __init__(self) -> None:  # noqa: D107
                self.bots = []

        bot = relay.BotRuntime(
            {
                "name": "test-bot",
                "app_token_env": "MISSING_APP",
                "bot_token_env": "MISSING_BOT",
            }
        )
        bot.user_id = BOT
        bot.bot_id = "B123BOT"
        r = LoopRelay()
        self.assertTrue(r._is_loop(bot, {"user": BOT, "text": "i posted this", "thread_ts": THREAD}))
        self.assertTrue(r._is_loop(bot, {"bot_id": "B123BOT", "subtype": "bot_message"}))
        self.assertFalse(r._is_loop(bot, {"user": "U999OTHER", "text": "follow up", "thread_ts": THREAD}))
        # Human admin post via this app's user token: distinct human user, bot_id, no bot_profile.
        self.assertFalse(
            relay.is_loop_event(
                {"user": "UADMIN", "bot_id": "B123BOT", "app_id": "A123APP", "text": "admin ping"},
                BOT,
                "B123BOT",
                {"B123BOT"},
            )
        )

    def test_real_other_relay_bot_message_without_subtype_is_a_loop(self) -> None:
        other = {
            "user": "U0OTHERBOT",
            "bot_id": "B0OTHERBOT",
            "app_id": "A0OTHERAPP",
            "bot_profile": {"id": "B0OTHERBOT", "app_id": "A0OTHERAPP", "name": "Other Bot"},
            "text": "bot follow-up",
            "thread_ts": THREAD,
            "parent_user_id": BOT,
        }
        self.assertTrue(relay.is_bot_message(other))
        self.assertTrue(
            relay.is_loop_event(other, BOT, "B123BOT", {"B123BOT", "B0OTHERBOT"})
        )
        self.assertFalse(
            relay.should_forward_mentions_dms(
                CHANNEL, other["text"], THREAD, BOT, {}, parent_user_id=None
            )
        )

    def test_participation_and_root(self) -> None:
        self.assertTrue(relay.event_participates(BOT, BOT, "own post"))
        self.assertTrue(relay.event_participates(BOT, "U999OTHER", f"ping <@{BOT}>"))
        self.assertFalse(relay.event_participates(BOT, "U999OTHER", "no mention"))
        self.assertEqual(relay.thread_root(THREAD, FOLLOW), THREAD)
        self.assertEqual(relay.thread_root(None, FOLLOW), FOLLOW)


class ThreadTrackerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.patcher = patch.object(relay, "ROOT", self.root)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_persists_and_reloads(self) -> None:
        tracker = relay.ThreadTracker("bot-two")
        tracker.add(CHANNEL, THREAD)
        path = self.root / "threads-bot-two.json"
        self.assertTrue(path.is_file())
        data = json.loads(path.read_text())
        self.assertEqual(data[CHANNEL], [THREAD])
        reloaded = relay.ThreadTracker("bot-two")
        self.assertTrue(reloaded.contains(CHANNEL, THREAD))
        self.assertFalse(reloaded.contains(CHANNEL, FOLLOW))

    def test_seed_from_events_jsonl(self) -> None:
        events = self.root / "events-bot-two.jsonl"
        events.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "user_id": "U999OTHER",
                            "channel": CHANNEL,
                            "text": f"hey <@{BOT}> please look",
                            "ts": THREAD,
                        }
                    ),
                    json.dumps(
                        {
                            "user": BOT,
                            "channel": CHANNEL,
                            "text": "my reply",
                            "ts": FOLLOW,
                            "thread_ts": THREAD,
                        }
                    ),
                    json.dumps(
                        {
                            "user_id": "U999OTHER",
                            "channel": CHANNEL,
                            "text": "unrelated",
                            "ts": "1733440200.000300",
                        }
                    ),
                    "{not json",
                ]
            )
            + "\n"
        )
        tracker = relay.ThreadTracker("bot-two")
        added = relay.seed_threads_from_events(tracker, events, BOT)
        self.assertGreaterEqual(added, 1)
        self.assertTrue(tracker.contains(CHANNEL, THREAD))

    def test_track_event_then_follow_up_forwards(self) -> None:
        bot = relay.BotRuntime(
            {
                "name": "bot-two",
                "app_token_env": "MISSING_APP",
                "bot_token_env": "MISSING_BOT",
            }
        )
        bot.user_id = BOT
        # Mention in a thread (or as the thread root) records participation.
        r = object.__new__(relay.Relay)
        r._track_event(
            bot,
            {
                "user": "U999OTHER",
                "text": f"<@{BOT}> can you check this",
                "channel": CHANNEL,
                "ts": THREAD,
            },
        )
        self.assertTrue(bot.threads.contains(CHANNEL, THREAD))
        self.assertTrue(
            relay.should_forward_mentions_dms(
                CHANNEL, "ok and one more thing", THREAD, BOT, bot.threads.snapshot()
            )
        )
        # The bot's own later message still fails the loop guard.
        self.assertTrue(
            relay.Relay({"bots": []})._is_loop(bot, {"user": BOT, "channel": CHANNEL, "thread_ts": THREAD})
        )

    def test_handle_payload_parent_user_id_tracks_thread_when_empty(self) -> None:
        bot = relay.BotRuntime(
            {
                "name": "bot-two",
                "app_token_env": "MISSING_APP",
                "bot_token_env": "MISSING_BOT",
                "forward": "mentions_dms",
            }
        )
        bot.user_id = BOT
        bot.bot_id = "B123BOT"
        r = relay.Relay({"bots": []})
        r.bots = [bot]
        r.by_name = {bot.name: bot}
        self.assertFalse(bot.threads.contains(CHANNEL, THREAD))
        r._handle_payload(
            bot,
            {
                "type": "event_callback",
                "event": {
                    "type": "message",
                    "user": "U999OTHER",
                    "text": "follow up on your post",
                    "channel": CHANNEL,
                    "ts": FOLLOW,
                    "thread_ts": THREAD,
                    "parent_user_id": BOT,
                },
            },
        )
        self.assertTrue(bot.threads.contains(CHANNEL, THREAD))
        # A later reply stays tracked even without parent_user_id.
        self.assertTrue(
            relay.should_forward_mentions_dms(
                CHANNEL, "and another thing", THREAD, BOT, bot.threads.snapshot()
            )
        )

    def test_real_other_bot_reply_does_not_track_or_forward_on_parent_user_id(self) -> None:
        bot = relay.BotRuntime(
            {
                "name": "bot-two",
                "app_token_env": "MISSING_APP",
                "bot_token_env": "MISSING_BOT",
                "forward": "mentions_dms",
            }
        )
        bot.user_id = BOT
        bot.bot_id = "B123BOT"
        other_bot = relay.BotRuntime(
            {
                "name": "bot-other",
                "app_token_env": "MISSING_APP",
                "bot_token_env": "MISSING_BOT",
            }
        )
        other_bot.bot_id = "B0OTHERBOT"
        r = relay.Relay({"bots": []})
        r.bots = [bot, other_bot]
        r.by_name = {bot.name: bot, other_bot.name: other_bot}
        real_bot_reply = {
            "type": "message",
            "user": "U0OTHERBOT",
            "bot_id": "B0OTHERBOT",
            "app_id": "A0OTHERAPP",
            "bot_profile": {"id": "B0OTHERBOT", "app_id": "A0OTHERAPP", "name": "Other Bot"},
            "text": "bot follow-up",
            "channel": CHANNEL,
            "ts": FOLLOW,
            "thread_ts": THREAD,
            "parent_user_id": BOT,
        }
        r._handle_payload(bot, {"type": "event_callback", "event": real_bot_reply})
        self.assertFalse(bot.threads.contains(CHANNEL, THREAD))
        no_parent = dict(real_bot_reply)
        no_parent["ts"] = "1733440200.000300"
        no_parent.pop("parent_user_id")
        r._handle_payload(bot, {"type": "event_callback", "event": no_parent})
        self.assertFalse(bot.threads.contains(CHANNEL, THREAD))
        tracked: dict[str, set[str]] = {}
        to_fwd, _, _ = relay.select_catchup_forwards(
            [{**real_bot_reply, "channel": CHANNEL}],
            user_id=BOT,
            bot_id="B123BOT",
            relay_bot_ids={"B123BOT", "B0OTHERBOT"},
            forward_only="mentions_dms",
            tracked=tracked,
            already=set(),
            last_seen={},
        )
        self.assertEqual(to_fwd, [])
        self.assertNotIn(THREAD, tracked.get(CHANNEL, set()))

    def test_other_bot_file_upload_does_not_track_or_forward_on_parent_user_id(self) -> None:
        bot = relay.BotRuntime(
            {
                "name": "bot-two",
                "app_token_env": "MISSING_APP",
                "bot_token_env": "MISSING_BOT",
                "forward": "mentions_dms",
            }
        )
        bot.user_id = BOT
        bot.bot_id = "B123BOT"
        other_bot = relay.BotRuntime(
            {
                "name": "bot-other",
                "app_token_env": "MISSING_APP",
                "bot_token_env": "MISSING_BOT",
            }
        )
        other_bot.bot_id = "B0OTHERBOT"
        r = relay.Relay({"bots": []})
        r.bots = [bot, other_bot]
        r.by_name = {bot.name: bot, other_bot.name: other_bot}
        upload = {
            "type": "message",
            "user": "U0OTHERBOT",
            "bot_id": "B0OTHERBOT",
            "app_id": "A0OTHERAPP",
            "upload": True,
            "subtype": "file_share",
            "text": "",
            "channel": CHANNEL,
            "ts": FOLLOW,
            "thread_ts": THREAD,
            "parent_user_id": BOT,
        }
        self.assertNotIn("bot_profile", upload)
        self.assertTrue(relay.is_bot_message(upload, {"B123BOT", "B0OTHERBOT"}, "B123BOT"))
        self.assertTrue(
            relay.is_loop_event(upload, BOT, "B123BOT", {"B123BOT", "B0OTHERBOT"})
        )
        r._handle_payload(bot, {"type": "event_callback", "event": upload})
        self.assertFalse(bot.threads.contains(CHANNEL, THREAD))
        tracked: dict[str, set[str]] = {}
        to_fwd, _, _ = relay.select_catchup_forwards(
            [{**upload, "channel": CHANNEL}],
            user_id=BOT,
            bot_id="B123BOT",
            relay_bot_ids={"B123BOT", "B0OTHERBOT"},
            forward_only="mentions_dms",
            tracked=tracked,
            already=set(),
            last_seen={},
        )
        self.assertEqual(to_fwd, [])
        self.assertNotIn(THREAD, tracked.get(CHANNEL, set()))
        # Human admin user-token posts still count as human.
        self.assertFalse(
            relay.is_bot_message(
                {"user": "UADMIN", "bot_id": "B123BOT", "app_id": "A123APP", "text": "admin ping"},
                {"B123BOT", "B0OTHERBOT"},
                "B123BOT",
            )
        )

    def test_remember_outgoing_from_post_and_upload(self) -> None:
        bot = relay.BotRuntime(
            {
                "name": "bot-two",
                "app_token_env": "MISSING_APP",
                "bot_token_env": "MISSING_BOT",
            }
        )
        r = object.__new__(relay.Relay)
        r._remember_outgoing(bot, CHANNEL, {"ts": THREAD, "ok": True}, None)
        self.assertTrue(bot.threads.contains(CHANNEL, THREAD))
        r._remember_outgoing(
            bot,
            CHANNEL,
            {
                "ok": True,
                "files": [
                    {
                        "shares": {
                            "public": {
                                CHANNEL: [{"ts": "1733440300.000400", "thread_ts": THREAD}]
                            }
                        }
                    }
                ],
            },
            THREAD,
        )
        self.assertTrue(bot.threads.contains(CHANNEL, THREAD))
        roots = relay.extract_outgoing_roots(
            CHANNEL, {"ts": FOLLOW, "thread_ts": THREAD}, THREAD
        )
        self.assertEqual(roots, [(CHANNEL, THREAD)])


class UploadPathTest(unittest.TestCase):
    def test_disallowed_paths_are_refused(self) -> None:
        for path in ("/etc/passwd", "/tmp/secret.png", str(relay.ROOT / ".." / ".." / "etc" / "passwd")):
            real, err = relay.validate_upload_path(path)
            self.assertIsNone(real, path)
            self.assertEqual(err, "path not allowed", path)

    def test_missing_path(self) -> None:
        real, err = relay.validate_upload_path("")
        self.assertIsNone(real)
        self.assertEqual(err, "path is required")

    def test_allowed_existing_file(self) -> None:
        path = Path("/tmp/test_thread_forward_allowed.txt")
        try:
            # Place a real file under an allowed root via a temp dir under the relay directory.
            allowed_dir = relay.ROOT
            f = allowed_dir / "._upload_path_test.txt"
            f.write_text("ok\n")
            real, err = relay.validate_upload_path(str(f))
            self.assertIsNone(err)
            self.assertEqual(real, str(f.resolve()))
        finally:
            f = relay.ROOT / "._upload_path_test.txt"
            if f.exists():
                f.unlink()

    def test_allowed_root_missing_file(self) -> None:
        missing = str(relay.ROOT / "no-such-upload-file.png")
        real, err = relay.validate_upload_path(missing)
        self.assertIsNone(real)
        self.assertEqual(err, "file not found")




class ClockJumpTest(unittest.TestCase):
    def test_normal_interval_is_not_a_jump(self) -> None:
        self.assertFalse(relay.clock_jumped(100.0, 10.0, 105.0, 15.0, threshold=30))

    def test_wall_clock_jump_is_detected(self) -> None:
        # ~70 minute freeze, as seen on the box this morning
        self.assertTrue(relay.clock_jumped(100.0, 10.0, 100.0 + 4223, 15.0, threshold=30))

    def test_monotonic_stall_is_detected(self) -> None:
        self.assertTrue(relay.clock_jumped(100.0, 10.0, 105.0, 10.0 + 90, threshold=30))

    def test_small_delay_under_threshold_is_ok(self) -> None:
        self.assertFalse(relay.clock_jumped(100.0, 10.0, 125.0, 35.0, threshold=30))




class FakeFetcher(relay.CatchupFetcher):
    def __init__(
        self,
        channels: list[dict],
        history: dict[str, list[dict]],
        replies: dict[tuple[str, str], list[dict]] | None = None,
    ) -> None:
        self.channels = channels
        self._history = history
        self._replies = replies or {}
        self.history_calls: list[tuple[str, str]] = []
        self.replies_calls: list[tuple[str, str]] = []

    def list_channels(self) -> list[dict]:
        return list(self.channels)

    def history(self, channel: str, oldest: str) -> list[dict]:
        self.history_calls.append((channel, oldest))
        out = []
        for msg in self._history.get(channel, []):
            if relay.slack_ts_gt(str(msg.get("ts")), oldest):
                out.append(dict(msg))
        return out

    def replies(self, channel: str, thread_ts: str) -> list[dict]:
        self.replies_calls.append((channel, thread_ts))
        return [dict(m) for m in self._replies.get((channel, thread_ts), [])]


def _msg(ts: str, text: str, user: str = "U999OTHER", **extra) -> dict:
    data = {"ts": ts, "text": text, "user": user, "type": "message"}
    data.update(extra)
    return data


class CatchupTest(unittest.TestCase):
    def test_slack_ts_gt_and_oldest(self) -> None:
        self.assertTrue(relay.slack_ts_gt("100.2", "100.1"))
        self.assertFalse(relay.slack_ts_gt("100.1", "100.2"))
        self.assertFalse(relay.slack_ts_gt("100.1", "100.1"))
        self.assertTrue(relay.slack_ts_gt("100.1", None))
        self.assertFalse(relay.slack_ts_gt(None, "100.1"))
        self.assertEqual(relay.oldest_for_catchup("200.0", now=250.0, lookback=100), "200.0")
        self.assertEqual(relay.oldest_for_catchup(None, now=250.0, lookback=100), f"{150.0:.6f}")
        # A very old last-seen is clamped to the lookback floor.
        self.assertEqual(relay.oldest_for_catchup("10.0", now=250.0, lookback=100), f"{150.0:.6f}")

    def test_last_seen_persists_and_seeds(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        with patch.object(relay, "ROOT", root):
            store = relay.LastSeenStore("bot-two")
            store.bump(CHANNEL, "100.1")
            store.bump(CHANNEL, "100.0")  # older, ignored
            store.bump("D1", "90.0")
            path = root / "last-seen-bot-two.json"
            self.assertTrue(path.is_file())
            reloaded = relay.LastSeenStore("bot-two")
            self.assertEqual(reloaded.get(CHANNEL), "100.1")
            self.assertEqual(reloaded.get("D1"), "90.0")
            events = root / "events-bot-two.jsonl"
            events.write_text(
                json.dumps({"channel": CHANNEL, "ts": "200.5", "text": "later"}) + "\n"
                + json.dumps({"channel": CHANNEL, "ts": "150.0", "text": "mid"}) + "\n"
            )
            added = relay.seed_last_seen_from_events(reloaded, events)
            self.assertGreaterEqual(added, 0)
            self.assertEqual(reloaded.get(CHANNEL), "200.5")

    def test_select_skips_already_seen_plain_and_loop(self) -> None:
        mention = _msg("200.0", f"hey <@{BOT}>", user="UEXAMPLE1")
        mention["channel"] = CHANNEL
        already = _msg("100.0", f"old <@{BOT}>", user="UEXAMPLE1")
        already["channel"] = CHANNEL
        plain = _msg("210.0", "no mention", user="UEXAMPLE1")
        plain["channel"] = CHANNEL
        own = _msg("240.0", "i posted this", user=BOT)
        own["channel"] = CHANNEL
        other = _msg("220.0", "<@UOTHERBOT> hi", user="UEXAMPLE1")
        other["channel"] = CHANNEL
        tracked: dict[str, set[str]] = {}
        last_seen = {CHANNEL: "50.0"}
        already_set = {(CHANNEL, "100.0")}
        to_fwd, to_log, bumps = relay.select_catchup_forwards(
            [already, mention, plain, other, own],
            user_id=BOT,
            bot_id="B123BOT",
            relay_bot_ids={"B123BOT"},
            forward_only="mentions_dms",
            tracked=tracked,
            already=already_set,
            last_seen=last_seen,
        )
        fwd_ts = [m["ts"] for m in to_fwd]
        log_ts = [m["ts"] for m in to_log]
        self.assertEqual(fwd_ts, ["200.0"])
        self.assertNotIn("100.0", log_ts)
        self.assertIn("200.0", log_ts)
        self.assertIn("210.0", log_ts)
        self.assertIn("220.0", log_ts)
        self.assertNotIn("240.0", log_ts)  # loop, not logged
        self.assertEqual(bumps[CHANNEL], "240.0")
        self.assertIn(THREAD if False else "200.0", tracked.get(CHANNEL, set()))

    def test_thread_followup_unlocked_by_mention_in_same_batch(self) -> None:
        mention = _msg("200.0", f"<@{BOT}> please look", user="UEXAMPLE1")
        mention["channel"] = CHANNEL
        follow = _msg("230.0", "and one more thing", user="UEXAMPLE1", thread_ts="200.0")
        follow["channel"] = CHANNEL
        tracked: dict[str, set[str]] = {}
        to_fwd, to_log, _ = relay.select_catchup_forwards(
            [mention, follow],
            user_id=BOT,
            bot_id="B123BOT",
            relay_bot_ids=set(),
            forward_only="mentions_dms",
            tracked=tracked,
            already=set(),
            last_seen={},
        )
        self.assertEqual([m["ts"] for m in to_fwd], ["200.0", "230.0"])
        self.assertIn("200.0", tracked.get(CHANNEL, set()))

    def test_dm_is_forwarded_and_other_bot_is_not(self) -> None:
        el = "UBOTONE"
        bot_two = "UBOTTWO"
        dm = _msg("250.0", "yo", user="UEXAMPLE1")
        dm["channel"] = "DDM1"
        bot_two_mention = _msg("260.0", f"<@{bot_two}> nice", user="UEXAMPLE1")
        bot_two_mention["channel"] = CHANNEL
        for user_id, expected in ((el, ["250.0"]), (bot_two, ["250.0", "260.0"])):
            to_fwd, _, _ = relay.select_catchup_forwards(
                [dm, bot_two_mention],
                user_id=user_id,
                bot_id=None,
                relay_bot_ids=set(),
                forward_only="mentions_dms",
                tracked={},
                already=set(),
                last_seen={},
            )
            self.assertEqual([m["ts"] for m in to_fwd], expected, user_id)

    def test_simulated_pause_replays_only_unforwarded(self) -> None:
        """Set last-seen back after a 'pause' and confirm only new items forward, once."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        with patch.object(relay, "ROOT", root):
            store = relay.LastSeenStore("bot-one")
            seen = relay.SeenIndex("bot-one")
            # Before the pause we had already processed a mention at 100.0
            store.bump(CHANNEL, "100.0")
            store.bump("DDM1", "80.0")
            seen.add(CHANNEL, "100.0")
            old_mention = _msg("100.0", f"<@{BOT}> already forwarded", user="UEXAMPLE1")
            new_mention = _msg("200.0", f"<@{BOT}> after the pause", user="UEXAMPLE1", reply_count=1, latest_reply="230.0")
            plain = _msg("210.0", "hallway chat", user="UEXAMPLE1")
            follow = _msg("230.0", "follow-up in that thread", user="UEXAMPLE1", thread_ts="200.0")
            own = _msg("240.0", "bot reply", user=BOT)
            dm = _msg("250.0", "ping", user="UEXAMPLE1")
            # Parent of a tracked thread that started before the pause
            old_thread_parent = _msg("90.0", f"<@{BOT}> earlier thread", user="UEXAMPLE1")
            old_thread_reply = _msg("205.0", "reply during pause", user="UEXAMPLE1", thread_ts="90.0")

            fetcher = FakeFetcher(
                channels=[
                    {"id": CHANNEL, "is_member": True, "is_im": False},
                    {"id": "DDM1", "is_im": True},
                ],
                history={
                    CHANNEL: [old_mention, new_mention, plain, own],
                    "DDM1": [dm],
                },
                replies={
                    (CHANNEL, "200.0"): [new_mention, follow],
                    (CHANNEL, "90.0"): [old_thread_parent, old_thread_reply],
                },
            )
            # Simulate the pause: last-seen is rolled back, as if the box froze
            # before the new messages. already-forwarded ts 100.0 stays in SeenIndex.
            store.bump = store.bump  # keep method
            # Roll back only the channel cursor (the pause gap).
            store._seen[CHANNEL] = "90.0"
            store._dump()

            tracked = {CHANNEL: {"90.0"}}
            last_seen = store.snapshot()
            messages = relay.gather_catchup_messages(
                fetcher, last_seen, tracked, now=300.0, lookback=1000
            )
            to_fwd, to_log, bumps = relay.select_catchup_forwards(
                messages,
                user_id=BOT,
                bot_id="B123BOT",
                relay_bot_ids={"B123BOT"},
                forward_only="mentions_dms",
                tracked=tracked,
                already=seen.snapshot(),
                last_seen=last_seen,
            )
            fwd_ts = [m["ts"] for m in to_fwd]
            self.assertEqual(fwd_ts, ["200.0", "205.0", "230.0", "250.0"])
            self.assertNotIn("100.0", fwd_ts)
            self.assertNotIn("210.0", fwd_ts)
            self.assertNotIn("240.0", [m["ts"] for m in to_fwd])
            # Mark as if we logged and forwarded, then catch up again.
            for msg in to_log:
                seen.add(msg.get("channel"), msg.get("ts"))
            store.bump_many(bumps)

            messages2 = relay.gather_catchup_messages(
                fetcher, store.snapshot(), tracked, now=300.0, lookback=1000
            )
            to_fwd2, to_log2, _ = relay.select_catchup_forwards(
                messages2,
                user_id=BOT,
                bot_id="B123BOT",
                relay_bot_ids={"B123BOT"},
                forward_only="mentions_dms",
                tracked=tracked,
                already=seen.snapshot(),
                last_seen=store.snapshot(),
            )
            self.assertEqual(to_fwd2, [])
            self.assertEqual(to_log2, [])

    def test_seen_index_loads_events_jsonl(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        events = root / "events-bot-two.jsonl"
        events.write_text(
            json.dumps({"bot": "bot-two", "channel": CHANNEL, "ts": "111.0", "text": "x"}) + "\n"
        )
        with patch.object(relay, "ROOT", root):
            idx = relay.SeenIndex("bot-two")
            self.assertTrue(idx.has(CHANNEL, "111.0"))
            self.assertFalse(idx.has(CHANNEL, "222.0"))
            idx.add(CHANNEL, "222.0")
            self.assertTrue(idx.has(CHANNEL, "222.0"))


class ForwardOnceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.patcher = patch.object(relay, "ROOT", self.root)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_claim_is_once_and_persists(self) -> None:
        store = relay.ForwardedStore("bot-two")
        self.assertTrue(store.claim(CHANNEL, "100.0"))
        self.assertFalse(store.claim(CHANNEL, "100.0"))
        self.assertTrue(store.has(CHANNEL, "100.0"))
        path = self.root / "forwarded-bot-two.jsonl"
        self.assertTrue(path.is_file())
        reloaded = relay.ForwardedStore("bot-two")
        self.assertTrue(reloaded.has(CHANNEL, "100.0"))
        self.assertFalse(reloaded.claim(CHANNEL, "100.0"))
        self.assertTrue(reloaded.claim(CHANNEL, "100.1"))

    def test_seed_from_events_blocks_rerun(self) -> None:
        events = self.root / "events-bot-two.jsonl"
        events.write_text(
            json.dumps({"channel": CHANNEL, "ts": "111.0", "text": "already logged"}) + "\n"
        )
        store = relay.ForwardedStore("bot-two")
        added = store.seed_from_events(events)
        self.assertEqual(added, 1)
        self.assertFalse(store.claim(CHANNEL, "111.0"))

    def test_concurrent_claims_only_one_wins(self) -> None:
        store = relay.ForwardedStore("bot-two")
        results: list[bool] = []

        def worker() -> None:
            results.append(store.claim(CHANNEL, "300.0"))

        threads = [__import__("threading").Thread(target=worker) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(results), 1)
        self.assertEqual(sum(1 for _ in (self.root / "forwarded-bot-two.jsonl").read_text().splitlines() if _), 1)

    def test_same_ts_from_history_and_thread_is_one_forward(self) -> None:
        mention = _msg("200.0", f"<@{BOT}> look", user="UEXAMPLE1")
        mention["channel"] = CHANNEL
        mention["reply_count"] = 1
        follow = _msg("230.0", "follow-up", user="UEXAMPLE1", thread_ts="200.0")
        follow["channel"] = CHANNEL
        fetcher = FakeFetcher(
            channels=[{"id": CHANNEL, "is_member": True}],
            history={CHANNEL: [mention]},
            replies={(CHANNEL, "200.0"): [mention, follow]},
        )
        messages = relay.gather_catchup_messages(fetcher, {}, {}, now=300.0, lookback=1000)
        to_fwd, to_log, _ = relay.select_catchup_forwards(
            messages,
            user_id=BOT,
            bot_id="B123BOT",
            relay_bot_ids=set(),
            forward_only="mentions_dms",
            tracked={},
            already=set(),
            last_seen={},
        )
        self.assertEqual([m["ts"] for m in to_fwd], ["200.0", "230.0"])
        self.assertEqual([m["ts"] for m in to_log], ["200.0", "230.0"])

    def test_bundle_payload_keeps_single_event_unchanged(self) -> None:
        one = {"bot": "bot-two", "event_type": "message", "channel": CHANNEL, "text": "hi", "ts": "1.0", "thread_ts": None}
        self.assertEqual(relay.build_forward_payload([one]), one)

    def test_bundle_payload_joins_a_thread_burst(self) -> None:
        first = {
            "bot": "bot-two",
            "event_type": "message",
            "channel": CHANNEL,
            "text": "one",
            "ts": "200.0",
            "thread_ts": None,
        }
        second = {
            "bot": "bot-two",
            "event_type": "message",
            "channel": CHANNEL,
            "text": "two",
            "ts": "201.0",
            "thread_ts": "200.0",
        }
        third = {
            "bot": "bot-two",
            "event_type": "message",
            "channel": CHANNEL,
            "text": "three",
            "ts": "202.0",
            "thread_ts": "200.0",
        }
        payload = relay.build_forward_payload([third, first, second])
        self.assertEqual(payload["bundled_count"], 3)
        self.assertEqual(payload["bundled_ts"], ["200.0", "201.0", "202.0"])
        self.assertEqual(payload["text"], "one\n\ntwo\n\nthree")
        self.assertEqual(payload["ts"], "202.0")
        self.assertEqual(payload["thread_ts"], "200.0")
        groups = relay.group_compacts_by_thread([first, second, third, {
            "channel": "DDM1", "text": "dm", "ts": "300.0", "thread_ts": None,
        }])
        self.assertEqual(len(groups), 2)
        self.assertEqual([c["ts"] for c in groups[0]], ["200.0", "201.0", "202.0"])

    def _relay_bot(self) -> tuple[relay.Relay, relay.BotRuntime, list]:
        bot = relay.BotRuntime(
            {
                "name": "bot-one",
                "app_token_env": "MISSING_APP",
                "bot_token_env": "MISSING_BOT",
                "webhook_url": "http://example.invalid/hook",
                "webhook_secret_file": str(self.root / "hook.secret"),
                "forward": "mentions_dms",
            }
        )
        (self.root / "hook.secret").write_text("unit-test-secret\n")
        bot.user_id = BOT
        bot.bot_id = "B123BOT"
        bot.threads.add(CHANNEL, THREAD)
        posts: list = []
        r = relay.Relay({"listen": "127.0.0.1", "port": 0, "bots": []})
        r.bots = [bot]
        r.by_name = {bot.name: bot}
        r._post_webhook = lambda b, compact, secret: posts.append(dict(compact))  # type: ignore[method-assign]
        return r, bot, posts

    def test_catchup_then_live_forwards_once_and_bundles_thread(self) -> None:
        r, bot, posts = self._relay_bot()
        msgs = [
            _msg("1796573139.213719", "first", user="UEXAMPLE1", thread_ts=THREAD),
            _msg("1796573173.443019", "second", user="UEXAMPLE1", thread_ts=THREAD),
            _msg("1796573187.574769", "third", user="UEXAMPLE1", thread_ts=THREAD),
        ]
        for msg in msgs:
            msg["channel"] = CHANNEL
        to_fwd, to_log, _ = relay.select_catchup_forwards(
            msgs,
            user_id=BOT,
            bot_id="B123BOT",
            relay_bot_ids=set(),
            forward_only="mentions_dms",
            tracked={CHANNEL: {THREAD}},
            already=set(),
            last_seen={},
        )
        self.assertEqual(len(to_fwd), 3)
        secret = "unit-test-secret"
        pending = []
        for msg in to_fwd:
            compact = r._compact(bot, "message", msg)
            r._append_event(bot, compact)
            pending.append(compact)
        forwarded = 0
        for group in relay.group_compacts_by_thread(pending):
            forwarded += r._forward_batch(bot, group, secret)
        self.assertEqual(forwarded, 3)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["bundled_count"], 3)
        # Live socket then delivers the same three (the 11:11 bug).
        for msg in msgs:
            r._handle_payload(bot, {"event": msg, "type": "event_callback"})
        self.assertEqual(len(posts), 1)
        # Restart: a new process must still refuse to forward them.
        r2, bot2, posts2 = self._relay_bot()
        for group in relay.group_compacts_by_thread(
            [r2._compact(bot2, "message", msg) for msg in msgs]
        ):
            self.assertEqual(r2._forward_batch(bot2, group, secret), 0)
        self.assertEqual(posts2, [])


    def test_synthetic_test_channel_is_detected(self) -> None:
        self.assertTrue(relay.is_synthetic_test_channel("CTEST0000"))
        self.assertTrue(relay.is_synthetic_test_channel("CTESTEL131"))
        self.assertTrue(relay.is_synthetic_test_channel("DTEST0000"))
        self.assertFalse(relay.is_synthetic_test_channel("CEXAMPLE99"))
        self.assertFalse(relay.is_synthetic_test_channel(None))

    def test_synthetic_test_channel_is_not_forwarded_to_webhook(self) -> None:
        r, bot, posts = self._relay_bot()
        ev = {
            "type": "message",
            "user": "UEXAMPLE1",
            "text": f"<@{BOT}> EL131-E2E-unit",
            "ts": "500.0",
            "channel": "CTEST0000",
        }
        r._handle_payload(bot, {"type": "event_callback", "event": ev})
        self.assertEqual(posts, [])
        self.assertTrue(bot.seen.has("CTEST0000", "500.0"))
        self.assertTrue(bot.forwarded.has("CTEST0000", "500.0"))

    def test_worker_pushed_event_is_logged_and_claimed_not_forwarded(self) -> None:
        r, bot, posts = self._relay_bot()
        ev = {
            "type": "message",
            "user": "UEXAMPLE1",
            "text": f"<@{BOT}> woken by the Worker",
            "ts": "600.0",
            "channel": CHANNEL,
        }
        envelope = {"type": "event_callback", "event": ev}
        r._handle_worker_event(bot, envelope, pushed=True)
        self.assertEqual(posts, [])
        self.assertTrue(bot.seen.has(CHANNEL, "600.0"))
        self.assertTrue(bot.forwarded.has(CHANNEL, "600.0"))
        # A later catch-up or unpushed redelivery of the same message must stay silent too.
        r._handle_worker_event(bot, envelope)
        self.assertEqual(posts, [])

    def test_unpushed_worker_event_still_forwards(self) -> None:
        r, bot, posts = self._relay_bot()
        ev = {
            "type": "message",
            "user": "UEXAMPLE1",
            "text": f"<@{BOT}> Worker push failed",
            "ts": "601.0",
            "channel": CHANNEL,
        }
        r._handle_worker_event(bot, {"type": "event_callback", "event": ev})
        r.coalescer.flush_all()
        self.assertEqual(len(posts), 1)

    def test_live_and_catchup_race_only_one_webhook(self) -> None:
        r, bot, posts = self._relay_bot()
        msg = _msg("400.0", f"<@{BOT}> after reconnect", user="UEXAMPLE1")
        msg["channel"] = CHANNEL
        compact = r._compact(bot, "message", msg)
        # Both paths try to forward at once; claim lets only one through.
        import threading

        def catchup() -> None:
            r._forward_batch(bot, [compact], "unit-test-secret")

        def live() -> None:
            r._forward_batch(bot, [compact], "unit-test-secret")

        threads = [threading.Thread(target=catchup), threading.Thread(target=live)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(posts), 1)
        self.assertNotIn("bundled_count", posts[0])


if __name__ == "__main__":
    unittest.main()

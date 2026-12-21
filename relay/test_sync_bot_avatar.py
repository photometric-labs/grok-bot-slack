#!/usr/bin/env python3
"""Offline unit tests for Slack bot avatar discovery and PNG prep."""

from __future__ import annotations

import io
import json
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request

TOOLS = Path(__file__).resolve().parent / "tools"
sys.path.insert(0, str(TOOLS))

import sync_bot_avatar as sba  # noqa: E402

AUTH_OK = {
    "ok": True,
    "url": "https://example.slack.com/",
    "team": "Example",
    "user": "bot-one",
    "team_id": "T111",
    "user_id": "U222",
    "bot_id": "B333",
}

USERS_INFO_OK = {
    "ok": True,
    "user": {
        "id": "U222",
        "name": "bot-one",
        "is_bot": True,
        "profile": {
            "bot_id": "B333",
            "api_app_id": "A444APP",
            "avatar_hash": "abc123hash",
            "real_name": "Bot One",
            "display_name": "bot-one",
            "image_512": "https://avatars.slack-edge.com/bot-one_512.png",
            "image_original": "https://avatars.slack-edge.com/bot-one_original.png",
        },
    },
}

FAKE_TOKEN = "xoxb-test-token-do-not-print"


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def write_rgb_png(path: Path, width: int, height: int, rgb: tuple[int, int, int] = (10, 20, 30)) -> None:
    raw = b"".join(b"\x00" + (bytes(rgb) * width) for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    path.write_bytes(
        sba.PNG_SIG
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(raw, 9))
        + _png_chunk(b"IEND", b"")
    )


class FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode()

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class FakeSlack:
    def __init__(self, responses: dict[str, dict] | None = None) -> None:
        self.responses = responses or {"auth.test": AUTH_OK, "users.info": USERS_INFO_OK}
        self.calls: list[dict] = []

    def __call__(self, req: Request, timeout: int = 30) -> FakeResponse:
        url = req.full_url
        method = url.rsplit("/", 1)[-1].split("?", 1)[0]
        auth = req.get_header("Authorization") or ""
        self.calls.append(
            {
                "method": method,
                "http": req.get_method(),
                "url": url,
                "auth_present": auth.startswith("Bearer "),
                "token_in_url": FAKE_TOKEN in url,
                "body": req.data.decode() if req.data else "",
            }
        )
        if method not in self.responses:
            return FakeResponse({"ok": False, "error": "unknown_method"})
        return FakeResponse(self.responses[method])


class SlackDiscoveryTest(unittest.TestCase):
    def test_auth_test_and_users_info_parsing(self) -> None:
        auth = sba.parse_auth_test(AUTH_OK)
        self.assertEqual(auth["user_id"], "U222")
        self.assertEqual(auth["bot_id"], "B333")
        info = sba.parse_users_info(USERS_INFO_OK)
        self.assertEqual(info["app_id"], "A444APP")
        self.assertEqual(info["avatar_hash"], "abc123hash")
        self.assertEqual(info["image_512"], "https://avatars.slack-edge.com/bot-one_512.png")
        self.assertEqual(info["image_original"], "https://avatars.slack-edge.com/bot-one_original.png")

    def test_upload_url_construction(self) -> None:
        self.assertEqual(
            sba.slack_app_settings_url("A444APP"),
            "https://api.slack.com/apps/A444APP/general",
        )

    def test_discover_uses_mocked_http_and_builds_upload_url(self) -> None:
        slack = FakeSlack()
        report = sba.discover_bot_avatar(FAKE_TOKEN, opener=slack)
        self.assertEqual(report["user_id"], "U222")
        self.assertEqual(report["bot_id"], "B333")
        self.assertEqual(report["app_id"], "A444APP")
        self.assertEqual(report["avatar_hash"], "abc123hash")
        self.assertEqual(report["upload_url"], "https://api.slack.com/apps/A444APP/general")
        self.assertEqual([c["method"] for c in slack.calls], ["auth.test", "users.info"])
        self.assertEqual(slack.calls[0]["http"], "POST")
        self.assertEqual(slack.calls[1]["http"], "GET")
        self.assertIn("user=U222", slack.calls[1]["url"])
        self.assertTrue(all(c["auth_present"] for c in slack.calls))
        self.assertFalse(any(c["token_in_url"] for c in slack.calls))

    def test_slack_error_does_not_include_token(self) -> None:
        slack = FakeSlack({"auth.test": {"ok": False, "error": "invalid_auth"}})
        with self.assertRaises(sba.AvatarError) as ctx:
            sba.discover_bot_avatar(FAKE_TOKEN, opener=slack)
        self.assertIn("invalid_auth", str(ctx.exception))
        self.assertNotIn(FAKE_TOKEN, str(ctx.exception))


class TokenAndConfigTest(unittest.TestCase):
    def test_bot_name_resolves_bot_token_env_from_example_config(self) -> None:
        config = Path(__file__).resolve().parent / "bots.example.json"
        self.assertEqual(
            sba.bot_token_env_from_config("bot-one", config),
            "SLACK_BOT_ONE_BOT_TOKEN",
        )

    def test_missing_bot_lists_known_names(self) -> None:
        config = Path(__file__).resolve().parent / "bots.example.json"
        with self.assertRaises(sba.AvatarError) as ctx:
            sba.bot_token_env_from_config("no-such-bot", config)
        self.assertIn("bot-one", str(ctx.exception))

    def test_load_token_from_env_file(self) -> None:
        import os

        saved = os.environ.pop("SLACK_BOT_ONE_BOT_TOKEN", None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                env_path = Path(tmp) / ".env"
                env_path.write_text("SLACK_BOT_ONE_BOT_TOKEN=xoxb-from-file\n")
                token, name = sba.resolve_token(
                    bot="bot-one",
                    token_env=None,
                    bots_config=Path(__file__).resolve().parent / "bots.example.json",
                    env_path=env_path,
                )
        finally:
            if saved is not None:
                os.environ["SLACK_BOT_ONE_BOT_TOKEN"] = saved
        self.assertEqual(name, "SLACK_BOT_ONE_BOT_TOKEN")
        self.assertEqual(token, "xoxb-from-file")


class PngHelperTest(unittest.TestCase):
    def test_read_png_info_rgb(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "icon.png"
            write_rgb_png(path, 1024, 1024)
            info = sba.read_png_info(path)
            self.assertEqual(info["width"], 1024)
            self.assertEqual(info["height"], 1024)
            self.assertEqual(info["mode"], "RGB")
            validated = sba.validate_prepared_png(path, 1024)
            self.assertEqual(validated["color_type"], 2)

    def test_validate_rejects_wrong_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "small.png"
            write_rgb_png(path, 64, 64)
            with self.assertRaises(sba.AvatarError):
                sba.validate_prepared_png(path, 1024)

    def test_icon_size_bounds(self) -> None:
        self.assertEqual(sba.validate_icon_size(1024), 1024)
        with self.assertRaises(sba.AvatarError):
            sba.validate_icon_size(256)
        with self.assertRaises(sba.AvatarError):
            sba.validate_icon_size(2048)

    def test_bg_color_parsing(self) -> None:
        self.assertEqual(sba.parse_bg_color("#000000"), (0, 0, 0))
        self.assertEqual(sba.parse_bg_color("112233"), (0x11, 0x22, 0x33))
        with self.assertRaises(sba.AvatarError):
            sba.parse_bg_color("black")

    def test_missing_pillow_error_mentions_install(self) -> None:
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "PIL" or name.startswith("PIL."):
                raise ImportError("No module named PIL")
            return real_import(name, *args, **kwargs)

        saved = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "PIL" or k.startswith("PIL.")}
        try:
            with patch("builtins.__import__", side_effect=fake_import):
                with self.assertRaises(sba.AvatarError) as ctx:
                    sba.require_pillow()
        finally:
            sys.modules.update(saved)
        self.assertIn("pip install Pillow", str(ctx.exception))


@unittest.skipUnless(
    __import__("importlib").util.find_spec("PIL") is not None,
    "Pillow is not installed",
)
class PillowPrepTest(unittest.TestCase):
    def test_rgba_composited_onto_black_and_resized(self) -> None:
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.png"
            dest = Path(tmp) / "out.png"
            img = Image.new("RGBA", (640, 800), (0, 0, 0, 0))
            # Opaque red square in the center so the crop keeps it.
            for x in range(220, 420):
                for y in range(300, 500):
                    img.putpixel((x, y), (255, 0, 0, 255))
            img.save(src)
            info = sba.prepare_avatar_png(src, dest, size=1024, bg="#000000")
            self.assertEqual(info["width"], 1024)
            self.assertEqual(info["height"], 1024)
            self.assertEqual(info["mode"], "RGB")
            out = Image.open(dest)
            self.assertEqual(out.mode, "RGB")
            self.assertEqual(out.size, (1024, 1024))
            # Corner came from transparent padding, composited onto black.
            self.assertEqual(out.getpixel((0, 0)), (0, 0, 0))
            # Center stays red after crop + resize.
            self.assertEqual(out.getpixel((512, 512)), (255, 0, 0))

    def test_custom_background_color(self) -> None:
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.png"
            dest = Path(tmp) / "out.png"
            Image.new("RGBA", (512, 512), (255, 255, 255, 0)).save(src)
            sba.prepare_avatar_png(src, dest, size=512, bg="#112233")
            out = Image.open(dest)
            self.assertEqual(out.getpixel((10, 10)), (0x11, 0x22, 0x33))


class CliTest(unittest.TestCase):
    def test_inspect_only_prints_upload_url_without_source(self) -> None:
        slack = FakeSlack()
        env = {"SLACK_BOT_ONE_BOT_TOKEN": FAKE_TOKEN}
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("")
            argv = [
                "--bot",
                "bot-one",
                "--bots-config",
                str(Path(__file__).resolve().parent / "bots.example.json"),
                "--env",
                str(env_path),
                "--inspect-only",
                "--json",
            ]
            buf = io.StringIO()
            with patch.dict("os.environ", env, clear=False), patch("sys.stdout", buf):
                code = sba.main(argv, opener=slack)
        self.assertEqual(code, 0)
        out = buf.getvalue()
        self.assertNotIn(FAKE_TOKEN, out)
        report = json.loads(out)
        self.assertTrue(report["ok"])
        self.assertTrue(report["inspect_only"])
        self.assertEqual(report["app_id"], "A444APP")
        self.assertEqual(report["avatar_hash"], "abc123hash")
        self.assertEqual(report["upload_url"], "https://api.slack.com/apps/A444APP/general")
        self.assertNotIn("prepared_path", report)

    def test_prepare_cli_writes_png_when_pillow_available(self) -> None:
        if __import__("importlib").util.find_spec("PIL") is None:
            self.skipTest("Pillow is not installed")
        from PIL import Image

        slack = FakeSlack()
        env = {"SLACK_BOT_ONE_BOT_TOKEN": FAKE_TOKEN}
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "export.png"
            dest = Path(tmp) / "bot-one-avatar-1024.png"
            Image.new("RGB", (800, 800), (1, 2, 3)).save(src)
            env_path = Path(tmp) / ".env"
            env_path.write_text("")
            argv = [
                "--bot",
                "bot-one",
                "--bots-config",
                str(Path(__file__).resolve().parent / "bots.example.json"),
                "--env",
                str(env_path),
                "--source",
                str(src),
                "--out",
                str(dest),
                "--json",
            ]
            buf = io.StringIO()
            with patch.dict("os.environ", env, clear=False), patch("sys.stdout", buf):
                code = sba.main(argv, opener=slack)
            self.assertEqual(code, 0)
            out = buf.getvalue()
            self.assertNotIn(FAKE_TOKEN, out)
            report = json.loads(out)
            self.assertEqual(report["prepared_path"], str(dest))
            self.assertEqual(report["prepared_width"], 1024)
            self.assertEqual(report["prepared_height"], 1024)
            self.assertTrue(dest.is_file())
            info = sba.validate_prepared_png(dest, 1024)
            self.assertEqual(info["mode"], "RGB")

    def test_missing_source_without_inspect_fails(self) -> None:
        err = io.StringIO()
        with patch("sys.stderr", err):
            code = sba.main(["--token-env", "SLACK_BOT_ONE_BOT_TOKEN"])
        self.assertEqual(code, 1)
        self.assertIn("--source", err.getvalue())
        self.assertNotIn(FAKE_TOKEN, err.getvalue())


if __name__ == "__main__":
    unittest.main()

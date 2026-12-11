#!/usr/bin/env python3
"""Small read-only helpers for reading Slack threads, DM history and message files.

The bot token is read from the relay's .env (git-ignored) and never printed.
Set SLACK_TOOLS_ENV to the .env path (default: ../.env next to this tools folder).
Which bot's token is used (the per-bot switch):
  SLACK_READ_AS=<bot>        bot name from bots.json (its "bot_token_env" is used), or a short
                             key: SLACK_READ_AS=bot-two or bot_two -> SLACK_BOT_TWO_BOT_TOKEN
  SLACK_TOOLS_TOKEN_ENV=NAME exact variable name (overrides SLACK_READ_AS)
  default                    SLACK_BOT_ONE_BOT_TOKEN
Each bot should read as itself, so it only sees the channels it is in.

Usage:
  python3 slack_read.py thread <channel> <thread_ts> [last_n=20] [chars=300]
  python3 slack_read.py history <channel> [limit=20] [chars=300]
  python3 slack_read.py files <channel> <thread_ts> <message_ts> [<message_ts> ...]
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from slack_sdk import WebClient

DEFAULT_ENV = Path(__file__).resolve().parent.parent / ".env"


def _read_env_file(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if env_path.is_file():
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[7:]
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def token_env_name(env_path: Path = DEFAULT_ENV) -> str:
    """Name of the .env variable holding the token of the bot we read as."""
    explicit = os.environ.get("SLACK_TOOLS_TOKEN_ENV", "").strip()
    if explicit:
        return explicit
    read_as = os.environ.get("SLACK_READ_AS", "").strip()
    if not read_as:
        return "SLACK_BOT_ONE_BOT_TOKEN"
    bots_path = env_path.parent / "bots.json"
    if not bots_path.is_file():
        bots_path = env_path.parent / "bots.example.json"
    if bots_path.is_file():
        try:
            for bot in json.loads(bots_path.read_text()).get("bots", []):
                if str(bot.get("name", "")).lower() == read_as.lower() and bot.get("bot_token_env"):
                    return str(bot["bot_token_env"])
        except (ValueError, AttributeError):
            pass
    key = "".join(ch if ch.isalnum() else "_" for ch in read_as.upper())
    return f"SLACK_{key}_BOT_TOKEN"


def load_token() -> str:
    env_path = Path(os.environ.get("SLACK_TOOLS_ENV", str(DEFAULT_ENV)))
    name = token_env_name(env_path)
    token = os.environ.get(name, "") or _read_env_file(env_path).get(name, "")
    if not token:
        sys.exit(f"no {name} in environment or {env_path}")
    return token


def short(text: str | None, chars: int) -> str:
    return (text or "").replace("\n", " ")[:chars]


def cmd_thread(c: WebClient, args: list[str]) -> None:
    channel, thread_ts = args[0], args[1]
    last_n = int(args[2]) if len(args) > 2 else 20
    chars = int(args[3]) if len(args) > 3 else 300
    r = c.conversations_replies(channel=channel, ts=thread_ts, limit=200)
    for m in r["messages"][-last_n:]:
        print(m["ts"], m.get("user") or m.get("bot_id"), short(m.get("text"), chars))


def cmd_history(c: WebClient, args: list[str]) -> None:
    channel = args[0]
    limit = int(args[1]) if len(args) > 1 else 20
    chars = int(args[2]) if len(args) > 2 else 300
    r = c.conversations_history(channel=channel, limit=limit)
    for m in reversed(r["messages"]):
        print(m["ts"], m.get("user") or m.get("bot_id"), short(m.get("text"), chars))


def cmd_files(c: WebClient, args: list[str]) -> None:
    channel, thread_ts, wanted = args[0], args[1], set(args[2:])
    r = c.conversations_replies(channel=channel, ts=thread_ts, limit=200)
    for m in r["messages"]:
        if m["ts"] in wanted:
            for f in m.get("files", []):
                info = {k: f.get(k) for k in ["id", "name", "mimetype", "filetype", "subtype", "duration_ms"]}
                print(json.dumps(info))
                t = f.get("transcription") or {}
                if t:
                    print("TRANSCRIPTION", json.dumps(t)[:3000])
                pv = f.get("preview") or f.get("plain_text")
                if pv:
                    print("PREVIEW", str(pv)[:2000])


COMMANDS = {"thread": (cmd_thread, 2), "history": (cmd_history, 1), "files": (cmd_files, 3)}


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        return 2
    fn, need = COMMANDS[sys.argv[1]]
    if len(sys.argv) - 2 < need:
        print(__doc__)
        return 2
    fn(WebClient(token=load_token()), sys.argv[2:])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

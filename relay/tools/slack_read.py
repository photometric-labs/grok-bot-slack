#!/usr/bin/env python3
"""Small read-only helpers for reading Slack threads, DM history and message files.

The bot token is read from the relay's .env (git-ignored) and never printed.
Set SLACK_TOOLS_ENV to the .env path (default: ../.env next to this tools folder)
and SLACK_TOOLS_TOKEN_ENV to the variable name in it (default: SLACK_BOT_ONE_BOT_TOKEN).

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


def load_token() -> str:
    env_path = Path(os.environ.get("SLACK_TOOLS_ENV", str(DEFAULT_ENV)))
    name = os.environ.get("SLACK_TOOLS_TOKEN_ENV", "SLACK_BOT_ONE_BOT_TOKEN")
    token = os.environ.get(name, "")
    if not token and env_path.is_file():
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                if k.strip() == name:
                    token = v.strip().strip('"').strip("'")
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

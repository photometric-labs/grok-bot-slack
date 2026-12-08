#!/usr/bin/env python3
"""Back-off test: admin DMs the bot-one bot a ping and waits for "pong <id>".

Run with the relay venv:  venv/bin/python tools/backoff_test.py
Posts via the local relay (/post_as_admin), then polls conversations.history and
reactions.get with the admin user token (secrets/admin_user.token, never printed).
Appends one row to backoff_log.csv and prints a one-line JSON summary.
Exit 0 on pass (reply seen), 1 on fail.
"""

from __future__ import annotations

import argparse
import csv
import json
import secrets as pysecrets
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from slack_sdk import WebClient  # noqa: E402
from slack_sdk.errors import SlackApiError  # noqa: E402

RELAY = "http://127.0.0.1:8787"
TOKEN_PATH = ROOT / "secrets" / "admin_user.token"
LOG_CSV = ROOT / "backoff_log.csv"
FIELDS = ["started_iso", "test_id", "test_ts", "post_ok", "reply_seen", "reply_latency_s",
          "eyes_seen", "eyes_removed", "error"]


def relay_json(method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = Request(RELAY + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode() or "{}")
    except Exception as exc:  # HTTPError bodies carry relay JSON
        try:
            return json.loads(exc.read().decode())  # type: ignore[attr-defined]
        except Exception:
            return {"ok": False, "error": f"relay unreachable: {type(exc).__name__}"}


def append_row(row: dict) -> None:
    new = not LOG_CSV.exists()
    with LOG_CSV.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in FIELDS})


def eyes_state(web: WebClient, channel: str, ts: str, bot_user: str) -> bool | None:
    try:
        resp = web.reactions_get(channel=channel, timestamp=ts, full=True)
    except SlackApiError:
        return None
    for r in (resp.get("message") or {}).get("reactions") or []:
        if r.get("name") == "eyes" and bot_user in (r.get("users") or []):
            return True
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bot", default="bot-one")
    ap.add_argument("--timeout", type=float, default=360)
    ap.add_argument("--interval", type=float, default=15)
    args = ap.parse_args()

    started = datetime.now(timezone.utc)
    started_iso = started.strftime("%Y-%m-%dT%H:%M:%SZ")
    test_id = pysecrets.token_hex(3)
    row: dict = {"started_iso": started_iso, "test_id": test_id, "test_ts": "", "post_ok": False,
                 "reply_seen": False, "reply_latency_s": "", "eyes_seen": "unknown",
                 "eyes_removed": "unknown", "error": ""}

    def finish(code: int) -> int:
        append_row(row)
        print(json.dumps(row))
        return code

    health = relay_json("GET", "/health")
    bot_user = ((health.get("bots") or {}).get(args.bot) or {}).get("user_id")
    if not bot_user:
        row["error"] = "bot user id unknown (relay /health)"
        return finish(1)
    token = TOKEN_PATH.read_text().strip() if TOKEN_PATH.is_file() else ""
    if not token:
        row["error"] = "missing secrets/admin_user.token"
        return finish(1)
    web = WebClient(token=token)

    text = f"backoff-test {started_iso} {test_id}: ping, please reply pong {test_id}"
    posted = relay_json("POST", "/post_as_admin", {"to_bot": args.bot, "text": text})
    if not posted.get("ok"):
        row["error"] = f"post failed: {posted.get('error')}"
        return finish(1)
    channel, ts = posted["channel"], posted["ts"]
    row.update(post_ok=True, test_ts=ts)
    post_time = float(ts)
    needle = f"pong {test_id}".lower()

    eyes_seen = False
    eyes_unknown = True
    deadline = time.monotonic() + args.timeout
    while True:
        state = eyes_state(web, channel, ts, bot_user)
        if state is not None:
            eyes_unknown = False
            eyes_seen = eyes_seen or state
        try:
            hist = web.conversations_history(channel=channel, oldest=ts, inclusive=False, limit=50)
            for m in hist.get("messages") or []:
                if m.get("user") == bot_user and needle in (m.get("text") or "").lower() \
                        and float(m.get("ts", 0)) > post_time:
                    row["reply_seen"] = True
                    row["reply_latency_s"] = round(float(m["ts"]) - post_time, 1)
                    break
        except SlackApiError as exc:
            row["error"] = f"history: {exc.response.get('error', 'slack_error')}"
        if row["reply_seen"] or time.monotonic() >= deadline:
            break
        time.sleep(args.interval)

    if row["reply_seen"]:
        time.sleep(5)  # give the bot a moment to clear :eyes:
    final = eyes_state(web, channel, ts, bot_user)
    if final is not None:
        eyes_unknown = False
        eyes_seen = eyes_seen or final
    if not eyes_unknown:
        row["eyes_seen"] = eyes_seen
        row["eyes_removed"] = (eyes_seen and final is False) if final is not None else "unknown"
    if not row["reply_seen"] and not row["error"]:
        row["error"] = f"no pong within {int(args.timeout)}s"
    return finish(0 if row["reply_seen"] else 1)


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Download the audio file attached to a Slack message (for example a voice note) for transcription.

Needs the files:read bot scope. The bot token is read from the relay's .env (git-ignored)
and never printed; see slack_read.py for SLACK_TOOLS_ENV / SLACK_TOOLS_TOKEN_ENV.

Usage:
  python3 transcribe_voice_note.py <channel> <message_ts> [out_path=/tmp/voice_note.m4a]

Then transcribe the saved file with your speech-to-text tool of choice. If Slack already
transcribed the clip, `slack_read.py files` prints Slack's transcription instead.
"""

from __future__ import annotations

import sys
import urllib.request

from slack_read import load_token
from slack_sdk import WebClient


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    channel, ts = sys.argv[1], sys.argv[2]
    out = sys.argv[3] if len(sys.argv) > 3 else "/tmp/voice_note.m4a"
    token = load_token()
    client = WebClient(token=token)
    r = client.conversations_history(channel=channel, latest=ts, inclusive=True, limit=1)
    messages = r.get("messages") or []
    if not messages or messages[0].get("ts") != ts:
        sys.exit("message not found")
    files = messages[0].get("files") or []
    if not files:
        sys.exit("message has no files")
    url = files[0].get("url_private_download") or files[0].get("url_private")
    if not url:
        sys.exit("file has no download URL")
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
    data = urllib.request.urlopen(req, timeout=60).read()
    with open(out, "wb") as fh:
        fh.write(data)
    print(f"saved {len(data)} bytes to {out} ({files[0].get('mimetype')})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

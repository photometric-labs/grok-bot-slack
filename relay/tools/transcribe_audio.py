#!/usr/bin/env python3
"""Transcribe a downloaded Slack voice note (or any audio file) with faster-whisper, locally.

Usage:
  python3 transcribe_audio.py <audio_file> [model=small]

Install once in a venv: pip install faster-whisper
The first run downloads the model. Prints the detected language, then the transcript.
"""

from __future__ import annotations

import sys


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    from faster_whisper import WhisperModel

    model = WhisperModel(sys.argv[2] if len(sys.argv) > 2 else "small", device="cpu", compute_type="int8")
    segments, info = model.transcribe(sys.argv[1])
    print(info.language)
    print(" ".join(s.text.strip() for s in segments))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

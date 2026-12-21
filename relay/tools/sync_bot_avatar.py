#!/usr/bin/env python3
"""Discover a Slack bot's app id and current avatar, and prepare a Slack-ready PNG.

Slack bot tokens cannot set a bot avatar with users.setPhoto (Slack returns
not_allowed_token_type). apps.icon.set needs an app-configuration token with
app_configurations:write. This helper looks up the bot via auth.test and
users.info, then (unless --dry-run / --inspect-only) writes a square RGB PNG
for upload at https://api.slack.com/apps/<app_id>/general under
Display Information -> App icon.

The bot token is read from the environment or the relay's .env (git-ignored)
and never printed. Set SLACK_TOOLS_ENV to the .env path (default: ../.env next
to this tools folder).

Usage:
  python3 sync_bot_avatar.py --bot bot-one --inspect-only
  python3 sync_bot_avatar.py --bot bot-one --source ./exported-avatar.png
  python3 sync_bot_avatar.py --token-env SLACK_BOT_ONE_BOT_TOKEN --source ./avatar.png --json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import struct
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

RELAY_DIR = Path(__file__).resolve().parent.parent
DEFAULT_ENV = RELAY_DIR / ".env"
DEFAULT_BOTS_CONFIG = RELAY_DIR / "bots.json"
SLACK_API = "https://slack.com/api/"
SLACK_APP_SETTINGS = "https://api.slack.com/apps/{app_id}/general"
MIN_ICON_SIZE = 512
MAX_ICON_SIZE = 2000
DEFAULT_SIZE = 1024
DEFAULT_BG = "#000000"
PNG_SIG = b"\x89PNG\r\n\x1a\n"
TOKEN_RE = re.compile(r"(?:xox[baprs]-|xapp-|xoxe-)[A-Za-z0-9-]+", re.I)
HEX_COLOR_RE = re.compile(r"^#?[0-9A-Fa-f]{6}$")

UrlOpen = Callable[..., Any]


class AvatarError(Exception):
    """User-facing error. Message must never contain a token."""


def scrub_text(value: str) -> str:
    return TOKEN_RE.sub("[redacted]", value)


def slack_app_settings_url(app_id: str) -> str:
    app_id = (app_id or "").strip()
    if not app_id:
        raise AvatarError("missing app_id; cannot build Slack upload URL")
    return SLACK_APP_SETTINGS.format(app_id=app_id)


def parse_bg_color(value: str) -> tuple[int, int, int]:
    raw = (value or "").strip()
    if not HEX_COLOR_RE.match(raw):
        raise AvatarError(f"invalid --bg {value!r}; use a 6-digit hex color such as #000000")
    hex_digits = raw[1:] if raw.startswith("#") else raw
    return int(hex_digits[0:2], 16), int(hex_digits[2:4], 16), int(hex_digits[4:6], 16)


def validate_icon_size(size: int) -> int:
    if size < MIN_ICON_SIZE or size > MAX_ICON_SIZE:
        raise AvatarError(
            f"--size must be between {MIN_ICON_SIZE} and {MAX_ICON_SIZE} (Slack app icon range); got {size}"
        )
    return size


def read_png_info(path: Path) -> dict[str, Any]:
    """Read width, height, bit depth and color type from a PNG IHDR chunk."""
    data = path.read_bytes()
    if len(data) < 33 or not data.startswith(PNG_SIG):
        raise AvatarError(f"{path} is not a PNG")
    length = struct.unpack(">I", data[8:12])[0]
    chunk_type = data[12:16]
    if chunk_type != b"IHDR" or length < 13:
        raise AvatarError(f"{path} is missing a PNG IHDR chunk")
    width, height, bit_depth, color_type = struct.unpack(">IIBB", data[16:26])
    return {
        "path": str(path),
        "width": width,
        "height": height,
        "bit_depth": bit_depth,
        "color_type": color_type,
        "mode": {0: "L", 2: "RGB", 3: "P", 4: "LA", 6: "RGBA"}.get(color_type, f"type-{color_type}"),
        "bytes": len(data),
    }


def validate_prepared_png(path: Path, size: int) -> dict[str, Any]:
    info = read_png_info(path)
    if info["width"] != size or info["height"] != size:
        raise AvatarError(
            f"prepared PNG is {info['width']}x{info['height']}, expected {size}x{size}"
        )
    if info["color_type"] != 2:
        raise AvatarError(
            f"prepared PNG color type is {info['mode']}, expected RGB with no alpha"
        )
    return info


def require_pillow():
    try:
        from PIL import Image  # type: ignore
    except ImportError as exc:
        raise AvatarError(
            "Pillow is required to prepare the avatar PNG. Install it with: python3 -m pip install Pillow"
        ) from exc
    return Image


def prepare_avatar_png(
    source: Path,
    dest: Path,
    *,
    size: int = DEFAULT_SIZE,
    bg: str = DEFAULT_BG,
) -> dict[str, Any]:
    """Write a square RGB PNG, compositing transparency onto bg and center-cropping if needed."""
    validate_icon_size(size)
    rgb_bg = parse_bg_color(bg)
    Image = require_pillow()
    if not source.is_file():
        raise AvatarError(f"source image not found: {source}")
    try:
        img = Image.open(source)
        img.load()
    except Exception as exc:
        raise AvatarError(f"could not read source image {source}: {scrub_text(str(exc))}") from exc

    rgba = img.convert("RGBA")
    background = Image.new("RGBA", rgba.size, rgb_bg + (255,))
    composited = Image.alpha_composite(background, rgba).convert("RGB")

    width, height = composited.size
    if width != height:
        side = min(width, height)
        left = (width - side) // 2
        top = (height - side) // 2
        composited = composited.crop((left, top, left + side, top + side))

    if composited.size != (size, size):
        resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.LANCZOS)
        composited = composited.resize((size, size), resample)

    dest.parent.mkdir(parents=True, exist_ok=True)
    composited.save(dest, format="PNG")
    info = validate_prepared_png(dest, size)
    info["background"] = bg if bg.startswith("#") else f"#{bg}"
    info["source"] = str(source)
    return info


def load_env_value(name: str, env_path: Path) -> str:
    token = os.environ.get(name, "").strip()
    if token:
        return token
    if env_path.is_file():
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                key, value = line.split("=", 1)
                if key.strip() == name:
                    return value.strip().strip('"').strip("'")
    return ""


def resolve_bots_config(path: Path | None) -> Path:
    if path is not None:
        return path
    if DEFAULT_BOTS_CONFIG.is_file():
        return DEFAULT_BOTS_CONFIG
    example = RELAY_DIR / "bots.example.json"
    if example.is_file():
        return example
    raise AvatarError(f"bots config not found: {DEFAULT_BOTS_CONFIG}")


def bot_token_env_from_config(bot_name: str, config_path: Path) -> str:
    if not config_path.is_file():
        raise AvatarError(f"bots config not found: {config_path}")
    try:
        data = json.loads(config_path.read_text())
    except json.JSONDecodeError as exc:
        raise AvatarError(f"invalid JSON in {config_path}: {exc}") from exc
    bots = data.get("bots") if isinstance(data, dict) else None
    if not isinstance(bots, list):
        raise AvatarError(f"{config_path} is missing a bots list")
    for spec in bots:
        if isinstance(spec, dict) and spec.get("name") == bot_name:
            env_name = str(spec.get("bot_token_env") or "").strip()
            if not env_name:
                raise AvatarError(f"bot {bot_name!r} in {config_path} has no bot_token_env")
            return env_name
    names = [str(spec.get("name")) for spec in bots if isinstance(spec, dict) and spec.get("name")]
    known = ", ".join(names) if names else "(none)"
    raise AvatarError(f"bot {bot_name!r} not found in {config_path}; known bots: {known}")


def resolve_token(
    *,
    bot: str | None,
    token_env: str | None,
    bots_config: Path | None,
    env_path: Path,
) -> tuple[str, str]:
    """Return (token, env var name). Never logs the token."""
    env_name = (token_env or "").strip()
    if not env_name:
        if not bot:
            raise AvatarError("pass --bot <name> or --token-env <ENV>")
        env_name = bot_token_env_from_config(bot, resolve_bots_config(bots_config))
    token = load_env_value(env_name, env_path)
    if not token:
        raise AvatarError(f"no {env_name} in environment or {env_path}")
    return token, env_name


def slack_api(
    method: str,
    token: str,
    params: dict[str, str] | None = None,
    *,
    http_get: bool = False,
    opener: UrlOpen | None = None,
) -> dict[str, Any]:
    opener = opener or urllib.request.urlopen
    query = urllib.parse.urlencode(params or {})
    url = SLACK_API + method
    headers = {"Authorization": "Bearer " + token}
    data = None
    if http_get:
        if query:
            url = url + "?" + query
        req = urllib.request.Request(url, headers=headers, method="GET")
    else:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        data = query.encode()
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with opener(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raise AvatarError(f"Slack {method} HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise AvatarError(f"Slack {method} request failed: {scrub_text(str(exc.reason))}") from exc
    except json.JSONDecodeError as exc:
        raise AvatarError(f"Slack {method} returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise AvatarError(f"Slack {method} returned a non-object response")
    if not payload.get("ok"):
        err = str(payload.get("error") or "unknown_error")
        raise AvatarError(f"Slack {method} failed: {err}")
    return payload


def parse_auth_test(payload: dict[str, Any]) -> dict[str, str]:
    user_id = str(payload.get("user_id") or "").strip()
    if not user_id:
        raise AvatarError("auth.test response missing user_id")
    return {
        "user_id": user_id,
        "bot_id": str(payload.get("bot_id") or "").strip(),
        "user": str(payload.get("user") or "").strip(),
        "team_id": str(payload.get("team_id") or "").strip(),
        "app_id": str(payload.get("app_id") or "").strip(),
    }


def parse_users_info(payload: dict[str, Any]) -> dict[str, str]:
    user = payload.get("user")
    if not isinstance(user, dict):
        raise AvatarError("users.info response missing user")
    profile = user.get("profile") if isinstance(user.get("profile"), dict) else {}
    app_id = str(
        profile.get("api_app_id")
        or profile.get("app_id")
        or user.get("api_app_id")
        or ""
    ).strip()
    return {
        "user_id": str(user.get("id") or "").strip(),
        "bot_id": str(profile.get("bot_id") or user.get("bot_id") or "").strip(),
        "app_id": app_id,
        "avatar_hash": str(profile.get("avatar_hash") or "").strip(),
        "image_512": str(profile.get("image_512") or "").strip(),
        "image_original": str(profile.get("image_original") or "").strip(),
        "display_name": str(profile.get("display_name") or profile.get("real_name") or "").strip(),
    }


def discover_bot_avatar(token: str, *, opener: UrlOpen | None = None) -> dict[str, Any]:
    auth = parse_auth_test(slack_api("auth.test", token, opener=opener))
    info = parse_users_info(
        slack_api("users.info", token, {"user": auth["user_id"]}, http_get=True, opener=opener)
    )
    app_id = info["app_id"] or auth["app_id"]
    bot_id = auth["bot_id"] or info["bot_id"]
    report: dict[str, Any] = {
        "user_id": auth["user_id"] or info["user_id"],
        "bot_id": bot_id,
        "app_id": app_id,
        "avatar_hash": info["avatar_hash"],
        "image_512": info["image_512"],
        "image_original": info["image_original"],
        "display_name": info["display_name"] or auth["user"],
        "team_id": auth["team_id"],
        "upload_url": slack_app_settings_url(app_id) if app_id else "",
    }
    if not app_id:
        report["warning"] = "users.info did not return api_app_id; open Slack App Settings and copy the app id from the URL"
    return report


def default_out_path(bot: str | None, size: int) -> Path:
    stem = (bot or "bot").strip() or "bot"
    return Path(f"./{stem}-avatar-{size}.png")


def build_report(
    discovered: dict[str, Any],
    *,
    bot: str | None,
    prepared: dict[str, Any] | None,
    inspect_only: bool,
) -> dict[str, Any]:
    report = {
        "ok": True,
        "bot": bot or "",
        "user_id": discovered.get("user_id") or "",
        "bot_id": discovered.get("bot_id") or "",
        "app_id": discovered.get("app_id") or "",
        "avatar_hash": discovered.get("avatar_hash") or "",
        "image_512": discovered.get("image_512") or "",
        "image_original": discovered.get("image_original") or "",
        "upload_url": discovered.get("upload_url") or "",
        "inspect_only": inspect_only,
    }
    if discovered.get("warning"):
        report["warning"] = discovered["warning"]
    if prepared:
        report["prepared_path"] = prepared["path"]
        report["prepared_width"] = prepared["width"]
        report["prepared_height"] = prepared["height"]
        report["prepared_mode"] = prepared["mode"]
        report["prepared_bytes"] = prepared["bytes"]
    report["note"] = (
        "Bot tokens cannot call users.setPhoto (not_allowed_token_type). "
        "Upload the prepared PNG under Display Information -> App icon."
    )
    return report


def format_human(report: dict[str, Any]) -> str:
    lines = [
        f"bot: {report.get('bot') or '(token)'}",
        f"user_id: {report.get('user_id') or '-'}",
        f"bot_id: {report.get('bot_id') or '-'}",
        f"app_id: {report.get('app_id') or '-'}",
        f"avatar_hash: {report.get('avatar_hash') or '-'}",
        f"image_512: {report.get('image_512') or '-'}",
        f"image_original: {report.get('image_original') or '-'}",
        f"upload_url: {report.get('upload_url') or '-'}",
    ]
    if report.get("prepared_path"):
        lines.append(
            "prepared: {path} ({w}x{h} {mode} PNG)".format(
                path=report["prepared_path"],
                w=report.get("prepared_width"),
                h=report.get("prepared_height"),
                mode=report.get("prepared_mode") or "RGB",
            )
        )
    if report.get("warning"):
        lines.append(f"warning: {report['warning']}")
    lines.append(report.get("note") or "")
    if report.get("upload_url"):
        lines.append(
            "Upload at {url} under Display Information -> App icon.".format(url=report["upload_url"])
        )
    return "\n".join(line for line in lines if line)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Discover a Slack bot app id and prepare a Slack-ready avatar PNG."
    )
    parser.add_argument("--bot", help="Bot name from bots.json (for example bot-one)")
    parser.add_argument("--token-env", help="Environment variable that holds the bot token")
    parser.add_argument(
        "--bots-config",
        type=Path,
        help="Path to bots.json (default: relay/bots.json, else bots.example.json)",
    )
    parser.add_argument("--source", type=Path, help="Exported avatar image to convert")
    parser.add_argument("--out", type=Path, help="Output PNG path (default: ./<bot>-avatar-<size>.png)")
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE, help="Square output size (default: 1024)")
    parser.add_argument("--bg", default=DEFAULT_BG, help="Background hex color for transparency (default: #000000)")
    parser.add_argument(
        "--dry-run",
        "--inspect-only",
        dest="inspect_only",
        action="store_true",
        help="Discover Slack app_id and current avatar metadata without preparing a PNG",
    )
    parser.add_argument("--json", action="store_true", help="Print a JSON report")
    parser.add_argument(
        "--env",
        type=Path,
        default=Path(os.environ.get("SLACK_TOOLS_ENV", str(DEFAULT_ENV))),
        help="Path to .env (default: relay/.env or SLACK_TOOLS_ENV)",
    )
    return parser.parse_args(argv)


def run(args: argparse.Namespace, *, opener: UrlOpen | None = None) -> dict[str, Any]:
    inspect_only = bool(args.inspect_only)
    if not inspect_only and not args.source:
        raise AvatarError("pass --source <path> or --dry-run / --inspect-only")
    size = validate_icon_size(int(args.size))
    parse_bg_color(args.bg)
    token, _env_name = resolve_token(
        bot=args.bot,
        token_env=args.token_env,
        bots_config=args.bots_config,
        env_path=args.env,
    )
    discovered = discover_bot_avatar(token, opener=opener)
    prepared = None
    if not inspect_only:
        out = args.out or default_out_path(args.bot, size)
        prepared = prepare_avatar_png(Path(args.source), Path(out), size=size, bg=args.bg)
    return build_report(discovered, bot=args.bot, prepared=prepared, inspect_only=inspect_only)


def main(argv: list[str] | None = None, *, opener: UrlOpen | None = None) -> int:
    args = parse_args(argv)
    try:
        report = run(args, opener=opener)
    except AvatarError as exc:
        print(scrub_text(str(exc)), file=sys.stderr)
        return 1
    text = json.dumps(report, indent=2) if args.json else format_human(report)
    print(scrub_text(text))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

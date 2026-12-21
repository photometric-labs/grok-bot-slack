#!/usr/bin/env python3
"""Local Slack Socket Mode relay. Tokens come only from the environment."""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode import SocketModeClient
from slack_sdk.socket_mode.request import SocketModeRequest
from slack_sdk.socket_mode.response import SocketModeResponse

from worker_poller import (
    WorkerQueuePoller,
    event_source_for_bot,
    resolve_event_source,
    resolve_worker_url,
)

ROOT = Path(__file__).resolve().parent
TOKEN_KEY = re.compile(r"(token|authorization|secret|password|xoxb|xoxp|xapp)", re.I)
LOG = logging.getLogger("slack-relay")
def _upload_roots() -> tuple[Path, ...]:
    """Directories a bot may upload files from (SLACK_RELAY_UPLOAD_ROOTS, os.pathsep-separated).

    Defaults to this directory only.
    """
    raw = os.environ.get("SLACK_RELAY_UPLOAD_ROOTS", "").strip()
    parts = [x for x in raw.split(os.pathsep) if x] or [str(ROOT)]
    return tuple(Path(x).resolve() for x in parts)


UPLOAD_ROOTS = _upload_roots()


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def load_config() -> dict[str, Any]:
    path = ROOT / "bots.json"
    with path.open() as f:
        return json.load(f)


def read_secret_file(path_str: str) -> str | None:
    if not path_str:
        return None
    path = Path(path_str)
    if not path.is_file():
        return None
    return path.read_text().strip() or None


def scrub(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if TOKEN_KEY.search(str(key)):
                continue
            if isinstance(item, str) and item.startswith(("xoxb-", "xoxp-", "xapp-", "xoxe-")):
                continue
            out[key] = scrub(item)
        return out
    if isinstance(value, list):
        return [scrub(item) for item in value]
    return value


ADMIN_TOKEN_PATH = ROOT / "secrets" / "admin_user.token"
REACTION_OK_ERRORS = {"already_reacted": "add", "no_reaction": "remove"}


def _slack_error(exc: SlackApiError) -> str:
    try:
        return str(exc.response.get("error", "slack_error"))
    except Exception:
        return "slack_error"


def react_message(web: Any, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """reactions.add / reactions.remove. already_reacted / no_reaction count as ok."""
    channel = body.get("channel")
    ts = body.get("ts")
    name = str(body.get("name") or "").strip().strip(":")
    if not channel or not ts or not name:
        return 400, {"ok": False, "error": "channel, ts and name are required"}
    remove = bool(body.get("remove"))
    try:
        if remove:
            web.reactions_remove(channel=channel, timestamp=ts, name=name)
        else:
            web.reactions_add(channel=channel, timestamp=ts, name=name)
        return 200, {"ok": True, "error": None}
    except SlackApiError as exc:
        err = _slack_error(exc)
        if err in REACTION_OK_ERRORS:
            return 200, {"ok": True, "error": None, "note": err}
        return 502, {"ok": False, "error": err}


THREAD_ROOT_CACHE_TTL = 600.0  # seconds
_thread_root_cache: dict[tuple[int, str, str], tuple[float, str]] = {}
_thread_root_lock = threading.Lock()


def _slack_get(web: Any, method: str, params: dict[str, Any]) -> dict[str, Any]:
    resp = web.api_call(method, http_verb="GET", params=params)
    data = getattr(resp, "data", resp)
    return dict(data) if isinstance(data, dict) else {}


def resolve_thread_root(web: Any, channel: str, ts: str) -> tuple[str, str]:
    """Return (root_ts, how) for the thread that contains message `ts`.

    Slack's assistant/agent status applies to a thread, so a reply's ts is rejected
    (invalid_thread_ts). If `ts` is a reply, use its thread_ts (the thread's first message);
    for a top-level message (or a thread root) use its own ts.
    Lookups are cached briefly per (client, channel, ts). If the lookup fails, the given ts
    is used unchanged and how = "lookup_failed".
    """
    key = (id(web), channel, ts)
    now = time.monotonic()
    with _thread_root_lock:
        hit = _thread_root_cache.get(key)
        if hit and now - hit[0] < THREAD_ROOT_CACHE_TTL:
            return hit[1], "cache"
    msg: dict[str, Any] | None = None
    try:
        # conversations.* read methods take query params, not a JSON body (JSON -> invalid_arguments).
        data = _slack_get(web, "conversations.replies", {"channel": channel, "ts": ts, "limit": 1, "inclusive": True})
        for m in data.get("messages") or []:
            if isinstance(m, dict) and str(m.get("ts")) == ts:
                msg = m
                break
    except Exception:
        msg = None
    if msg is None:
        try:
            data = _slack_get(web, "conversations.history", {"channel": channel, "latest": ts, "oldest": ts, "limit": 1, "inclusive": True})
            for m in data.get("messages") or []:
                if isinstance(m, dict) and str(m.get("ts")) == ts:
                    msg = m
                    break
        except Exception:
            msg = None
    if msg is None:
        return ts, "lookup_failed"
    root = str(msg.get("thread_ts") or ts)
    how = "reply_resolved_to_root" if root != ts else "top_level"
    with _thread_root_lock:
        _thread_root_cache[key] = (now, root)
    return root, how


DEFAULT_WORKING_STATUS = "is working…"
AGENT_SESSION_STATUSES = {"active", "processing", "suspended", "closed"}


def _slack_call(web: Any, method: str, payload: dict[str, Any]) -> dict[str, Any]:
    resp = web.api_call(method, json=payload)
    data = getattr(resp, "data", resp)
    return dict(data) if isinstance(data, dict) else {}


def set_working_status(web: Any, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Show or clear the grey "<bot> is working..." line on a message (Agent experience).

    Body: {channel, thread_ts, status?, clear?, method?: auto|assistant|agents, resolve_root?}
    thread_ts = the user's message ts (a reply ts is fine: it is resolved to the thread's first
    message ts, see resolve_thread_root); `ts` is accepted as an alias. status "" or clear=true clears.
    resolve_root=false skips the lookup and uses the given ts as-is.
    method auto (default): assistant.threads.setStatus, falling back to agents.sessions.setStatus.
    """
    channel = body.get("channel")
    thread_ts = body.get("thread_ts") or body.get("ts")
    if not channel or not thread_ts:
        return 400, {"ok": False, "error": "channel and thread_ts are required"}
    requested_ts = str(thread_ts)
    method = str(body.get("method") or "auto").lower()
    if method not in ("auto", "assistant", "agents"):
        return 400, {"ok": False, "error": "method must be auto, assistant or agents"}
    clear = bool(body.get("clear"))
    status = body.get("status")
    if status is not None and not isinstance(status, str):
        return 400, {"ok": False, "error": "status must be a string"}
    if clear or status == "":
        clear = True
        assistant_status = ""
    else:
        assistant_status = status if status is not None else DEFAULT_WORKING_STATUS
    agent_status = "active" if clear else "processing"
    if body.get("agent_status"):
        agent_status = str(body["agent_status"])
        if agent_status not in AGENT_SESSION_STATUSES:
            return 400, {"ok": False, "error": "agent_status must be active, processing, suspended or closed"}
    # Status applies to the thread: always use the thread's first message ts.
    if body.get("resolve_root") is False:
        thread_ts, root_resolution = requested_ts, "disabled"
    else:
        thread_ts, root_resolution = resolve_thread_root(web, str(channel), requested_ts)
    attempts: list[dict[str, Any]] = []

    def try_assistant() -> bool:
        try:
            data = _slack_call(
                web,
                "assistant.threads.setStatus",
                {"channel_id": channel, "thread_ts": thread_ts, "status": assistant_status},
            )
            attempts.append({"method": "assistant.threads.setStatus", "ok": bool(data.get("ok", True)), "error": data.get("error")})
            return bool(data.get("ok", True))
        except SlackApiError as exc:
            attempts.append({"method": "assistant.threads.setStatus", "ok": False, "error": _slack_error(exc)})
            return False

    def try_agents() -> bool:
        payload: dict[str, Any] = {"channel_id": channel, "thread_ts": thread_ts, "status": agent_status}
        try:
            data = _slack_call(web, "agents.sessions.setStatus", payload)
            attempts.append({"method": "agents.sessions.setStatus", "ok": bool(data.get("ok", True)), "error": data.get("error"), "agent_status": agent_status})
            return bool(data.get("ok", True))
        except SlackApiError as exc:
            attempts.append({"method": "agents.sessions.setStatus", "ok": False, "error": _slack_error(exc), "agent_status": agent_status})
            return False

    ok = False
    if method in ("auto", "assistant"):
        ok = try_assistant()
    if not ok and method in ("auto", "agents"):
        ok = try_agents()
    used = next((a["method"] for a in attempts if a["ok"]), None)
    out: dict[str, Any] = {
        "ok": ok,
        "channel": channel,
        "thread_ts": thread_ts,
        "clear": clear,
        "status": assistant_status,
        "requested_ts": requested_ts,
        "root_resolution": root_resolution,
        "used": used,
        "attempts": attempts,
    }
    if not ok:
        out["error"] = "; ".join(f"{a['method']}: {a.get('error')}" for a in attempts) or "no method tried"
        return 502, out
    return 200, out


def load_admin_token(path: Path | None = None) -> str | None:
    path = path or ADMIN_TOKEN_PATH
    try:
        if not path.is_file():
            return None
        return path.read_text().strip() or None
    except OSError:
        return None


def post_as_admin(
    body: dict[str, Any],
    bots_by_name: dict[str, Any],
    make_client: Any = None,
    token_path: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Post as the workspace admin human user (user token file)."""
    text = body.get("text")
    channel = body.get("channel")
    to_bot = body.get("to_bot")
    if text is None or not str(text).strip():
        return 400, {"ok": False, "error": "text is required"}
    if not channel and not to_bot:
        return 400, {"ok": False, "error": "channel or to_bot is required"}
    token = load_admin_token(token_path)
    if not token:
        return 503, {
            "ok": False,
            "error": "admin user token missing: create secrets/admin_user.token (chmod 600)",
        }
    make_client = make_client or WebClient
    user_web = make_client(token=token)
    try:
        if to_bot:
            bot = bots_by_name.get(to_bot)
            if bot is None:
                return 404, {"ok": False, "error": f"unknown bot {to_bot}"}
            bot_user = getattr(bot, "user_id", None)
            if not bot_user:
                if not getattr(bot, "bot_token", ""):
                    return 503, {"ok": False, "error": f"no tokens for {to_bot}"}
                auth = make_client(token=bot.bot_token).auth_test()
                bot_user = auth.get("user_id")
            if not bot_user:
                return 502, {"ok": False, "error": f"could not resolve user id for {to_bot}"}
            opened = user_web.conversations_open(users=bot_user)
            channel = (opened.get("channel") or {}).get("id")
            if not channel:
                return 502, {"ok": False, "error": "conversations.open returned no channel"}
        kwargs: dict[str, Any] = {"channel": channel, "text": text}
        if body.get("thread_ts"):
            kwargs["thread_ts"] = body["thread_ts"]
        resp = user_web.chat_postMessage(**kwargs)
        return 200, {"ok": True, "channel": resp.get("channel") or channel, "ts": resp.get("ts")}
    except SlackApiError as exc:
        return 502, {"ok": False, "error": _slack_error(exc)}


def prepare_chat_post_kwargs(body: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Build chat.postMessage kwargs from a POST /post body.

    `text` stays required as the notification/accessibility fallback. Optional
    `blocks` and `attachments` are forwarded when they are lists. `None` is ignored.
    Returns (kwargs, None) on success, or (None, error payload) on validation failure.
    """
    channel = body.get("channel")
    text = body.get("text")
    if not channel or text is None:
        return None, {"ok": False, "error": "channel and text are required"}
    kwargs: dict[str, Any] = {"channel": channel, "text": text}
    if body.get("thread_ts"):
        kwargs["thread_ts"] = body["thread_ts"]
    blocks = body.get("blocks")
    if blocks is not None:
        if not isinstance(blocks, list):
            return None, {"ok": False, "error": "blocks must be a list"}
        kwargs["blocks"] = blocks
    attachments = body.get("attachments")
    if attachments is not None:
        if not isinstance(attachments, list):
            return None, {"ok": False, "error": "attachments must be a list"}
        kwargs["attachments"] = attachments
    return kwargs, None


def validate_upload_path(path_str: str | None) -> tuple[str | None, str | None]:
    """Return (realpath, None) if the file may be uploaded, else (None, error)."""
    if not path_str or not str(path_str).strip():
        return None, "path is required"
    try:
        real = Path(path_str).expanduser().resolve()
    except OSError:
        return None, "path not allowed"
    if not any(_is_under(real, root) for root in UPLOAD_ROOTS):
        return None, "path not allowed"
    if not real.is_file():
        return None, "file not found"
    return str(real), None


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def event_participates(user_id: str | None, user: str | None, text: str | None) -> bool:
    if not user_id:
        return False
    if user == user_id:
        return True
    return f"<@{user_id}>" in (text or "")


def thread_root(thread_ts: str | None, ts: str | None) -> str | None:
    return thread_ts or ts


def is_synthetic_test_channel(channel: str | None) -> bool:
    """Fake Slack IDs used in Worker tests. Never forward these to a routine."""
    ch = (channel or "").strip()
    return ch.startswith("CTEST") or ch.startswith("DTEST")


CLOCK_JUMP_SECONDS = 30.0
SOCKET_MONITOR_INTERVAL = 5.0


def clock_jumped(
    prev_wall: float,
    prev_mono: float,
    now_wall: float,
    now_mono: float,
    threshold: float = CLOCK_JUMP_SECONDS,
) -> bool:
    """True when wall or monotonic time skipped ahead, e.g. after a box freeze."""
    return (now_wall - prev_wall) > threshold or (now_mono - prev_mono) > threshold


def should_forward_mentions_dms(
    channel: str | None,
    text: str | None,
    thread_ts: str | None,
    user_id: str | None,
    tracked: dict[str, set[str]],
    parent_user_id: str | None = None,
) -> bool:
    ch = channel or ""
    mentioned = bool(user_id) and f"<@{user_id}>" in (text or "")
    if ch.startswith("D") or mentioned:
        return True
    if thread_ts and thread_ts in tracked.get(ch, set()):
        return True
    # Reply in a thread started on this bot's own message (survives restart / empty tracker).
    if thread_ts and user_id and parent_user_id == user_id:
        return True
    return False


def extract_outgoing_roots(
    channel: str | None, data: dict[str, Any], request_thread_ts: str | None
) -> list[tuple[str, str]]:
    """(channel, thread root) pairs to track from a chat.postMessage or files.uploadV2 response."""
    roots: list[tuple[str, str]] = []

    def add(ch: str | None, root: str | None) -> None:
        if ch and root and (ch, root) not in roots:
            roots.append((ch, root))

    message = data.get("message") if isinstance(data.get("message"), dict) else {}
    ts = data.get("ts") or message.get("ts")
    thread_ts = data.get("thread_ts") or message.get("thread_ts") or request_thread_ts
    add(channel, thread_root(thread_ts, ts))

    files: list[dict[str, Any]] = []
    if isinstance(data.get("file"), dict):
        files.append(data["file"])
    if isinstance(data.get("files"), list):
        files.extend(f for f in data["files"] if isinstance(f, dict))
    for info in files:
        shares = info.get("shares") or {}
        if not isinstance(shares, dict):
            continue
        for by_channel in shares.values():
            if not isinstance(by_channel, dict):
                continue
            for ch, entries in by_channel.items():
                for entry in entries or []:
                    if not isinstance(entry, dict):
                        continue
                    add(ch or channel, thread_root(entry.get("thread_ts") or request_thread_ts, entry.get("ts")))
    return roots


class ThreadTracker:
    def __init__(self, name: str) -> None:
        self.path = ROOT / f"threads-{name}.json"
        self._lock = threading.Lock()
        self._threads: dict[str, set[str]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text())
        except (OSError, json.JSONDecodeError):
            LOG.exception("failed to read %s", self.path.name)
            return
        if not isinstance(raw, dict):
            return
        loaded: dict[str, set[str]] = {}
        for channel, stamps in raw.items():
            if isinstance(stamps, list):
                loaded[str(channel)] = {str(ts) for ts in stamps if ts}
            elif isinstance(stamps, str) and stamps:
                loaded[str(channel)] = {stamps}
        self._threads = loaded

    def _dump(self) -> None:
        payload = {ch: sorted(stamps) for ch, stamps in self._threads.items() if stamps}
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n")
        tmp.replace(self.path)

    def snapshot(self) -> dict[str, set[str]]:
        with self._lock:
            return {ch: set(stamps) for ch, stamps in self._threads.items()}

    def add(self, channel: str | None, root: str | None) -> None:
        if not channel or not root:
            return
        with self._lock:
            stamps = self._threads.setdefault(channel, set())
            if root in stamps:
                return
            stamps.add(root)
            self._dump()

    def add_many(self, pairs: list[tuple[str, str]]) -> None:
        changed = False
        with self._lock:
            for channel, root in pairs:
                if not channel or not root:
                    continue
                stamps = self._threads.setdefault(channel, set())
                if root not in stamps:
                    stamps.add(root)
                    changed = True
            if changed:
                self._dump()

    def contains(self, channel: str | None, root: str | None) -> bool:
        if not channel or not root:
            return False
        with self._lock:
            return root in self._threads.get(channel, set())


def seed_threads_from_events(tracker: ThreadTracker, events_path: Path, user_id: str | None) -> int:
    if not user_id or not events_path.is_file():
        return 0
    pairs: list[tuple[str, str]] = []
    try:
        with events_path.open() as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                user = ev.get("user_id") or ev.get("user")
                if not event_participates(user_id, user, ev.get("text") or ""):
                    continue
                root = thread_root(ev.get("thread_ts"), ev.get("ts"))
                channel = ev.get("channel")
                if channel and root:
                    pairs.append((channel, root))
    except OSError:
        LOG.exception("failed to seed threads from %s", events_path.name)
        return 0
    before = sum(len(v) for v in tracker.snapshot().values())
    tracker.add_many(pairs)
    after = sum(len(v) for v in tracker.snapshot().values())
    return max(0, after - before)


CATCHUP_MAX_LOOKBACK = 7 * 24 * 3600
CATCHUP_CALL_GAP = 0.35
CATCHUP_SKIP_SUBTYPES = frozenset(
    {
        "channel_join",
        "channel_leave",
        "channel_topic",
        "channel_purpose",
        "channel_name",
        "channel_archive",
        "channel_unarchive",
        "pinned_item",
        "unpinned_item",
        "ekm_access_denied",
        "group_join",
        "group_leave",
        "group_topic",
        "group_purpose",
        "group_name",
        "group_archive",
        "group_unarchive",
        "message_changed",
        "message_deleted",
        "message_replied",
    }
)


def slack_ts_gt(left: str | None, right: str | None) -> bool:
    """True if left is a strictly later Slack timestamp than right."""
    if not left:
        return False
    if not right:
        return True
    try:
        return float(left) > float(right)
    except (TypeError, ValueError):
        return left > right


def is_bot_message(
    event: dict[str, Any] | None,
    bot_ids: set[str] | None = None,
    own_bot_id: str | None = None,
) -> bool:
    """True for Slack app/bot posts, including chat.postMessage and bot file uploads.

    Bot file uploads often carry bot_id, the bot user id, upload:true and no bot_profile.
    Human admin user-token posts can carry this app's bot_id, but not another relay bot's.
    """
    if not isinstance(event, dict):
        return False
    if event.get("subtype") == "bot_message" or event.get("bot_profile"):
        return True
    incoming = event.get("bot_id")
    if incoming and not event.get("user"):
        return True
    other_bot_ids = set(bot_ids or [])
    if own_bot_id:
        other_bot_ids.discard(own_bot_id)
    if incoming and incoming in other_bot_ids:
        return True
    if incoming and event.get("upload") is True:
        return True
    return False


def is_loop_event(
    event: dict[str, Any],
    user_id: str | None,
    bot_id: str | None,
    relay_bot_ids: set[str],
) -> bool:
    if user_id and event.get("user") == user_id:
        return True
    incoming_bot_id = event.get("bot_id")
    other_bot_ids = set(relay_bot_ids) - ({bot_id} if bot_id else set())
    # Another relay bot's bot_id is a loop even when Slack fills in that bot's user
    # and omits bot_profile (chat.postMessage and file uploads).
    if incoming_bot_id and incoming_bot_id in other_bot_ids:
        return True
    # Human admin posts via this app's user token can carry a bot_id plus a distinct
    # human user and no bot_profile; those must still be forwarded.
    human_user_token = bool(
        event.get("user")
        and event.get("user") != user_id
        and not event.get("bot_profile")
        and event.get("subtype") != "bot_message"
        and event.get("upload") is not True
    )
    if bot_id and incoming_bot_id == bot_id and not human_user_token:
        return True
    if incoming_bot_id and incoming_bot_id in relay_bot_ids and not human_user_token:
        return True
    if is_bot_message(event, relay_bot_ids, bot_id) and incoming_bot_id in relay_bot_ids:
        return True
    return False


def oldest_for_catchup(last_seen: str | None, now: float, lookback: float = CATCHUP_MAX_LOOKBACK) -> str:
    floor = f"{now - lookback:.6f}"
    if last_seen and slack_ts_gt(last_seen, floor):
        return last_seen
    return floor


def tag_channel(messages: list[dict[str, Any]], channel: str) -> list[dict[str, Any]]:
    out = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        item = dict(msg)
        item["channel"] = channel
        out.append(item)
    return out


def select_catchup_forwards(
    messages: list[dict[str, Any]],
    *,
    user_id: str | None,
    bot_id: str | None,
    relay_bot_ids: set[str],
    forward_only: str,
    tracked: dict[str, set[str]],
    already: set[tuple[str, str]],
    last_seen: dict[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    """Walk history in time order.

    Returns (to_forward, to_log, last_seen_bumps). to_log is every non-loop
    message not already processed; to_forward is the subset that passes the
    live forward rules. Participation is applied as we go so a mention in
    the same batch can unlock later thread follow-ups.
    """
    to_forward: list[dict[str, Any]] = []
    to_log: list[dict[str, Any]] = []
    bumps: dict[str, str] = dict(last_seen)
    local_tracked = {ch: set(stamps) for ch, stamps in tracked.items()}
    local_already = set(already)

    def consider_track(msg: dict[str, Any]) -> None:
        participates = event_participates(user_id, msg.get("user"), msg.get("text") or "")
        own_parent = (
            bool(user_id)
            and msg.get("parent_user_id") == user_id
            and not is_bot_message(msg, relay_bot_ids, bot_id)
        )
        if participates or own_parent:
            ch = msg.get("channel") or ""
            root = thread_root(msg.get("thread_ts"), msg.get("ts"))
            if ch and root:
                local_tracked.setdefault(ch, set()).add(root)

    ordered = sorted(
        (m for m in messages if isinstance(m, dict) and m.get("ts") and m.get("channel")),
        key=lambda m: float(m.get("ts") or 0),
    )
    for msg in ordered:
        channel = str(msg.get("channel"))
        ts = str(msg.get("ts"))
        prev = bumps.get(channel)
        if prev and not slack_ts_gt(ts, prev):
            continue
        bumps[channel] = ts
        if msg.get("subtype") in CATCHUP_SKIP_SUBTYPES:
            continue
        consider_track(msg)
        if (channel, ts) in local_already:
            continue
        if is_loop_event(msg, user_id, bot_id, relay_bot_ids):
            continue
        local_already.add((channel, ts))
        to_log.append(msg)
        if forward_only == "mentions_dms" and not should_forward_mentions_dms(
            channel,
            msg.get("text") or "",
            msg.get("thread_ts"),
            user_id,
            local_tracked,
            None if is_bot_message(msg, relay_bot_ids, bot_id) else msg.get("parent_user_id"),
        ):
            continue
        to_forward.append(msg)
    # copy participation back so callers can persist new thread roots
    for ch, stamps in local_tracked.items():
        tracked.setdefault(ch, set()).update(stamps)
    return to_forward, to_log, bumps


class LastSeenStore:
    """Per-bot, per-channel last processed Slack ts, persisted across restarts."""

    def __init__(self, name: str) -> None:
        self.path = ROOT / f"last-seen-{name}.json"
        self._lock = threading.Lock()
        self._seen: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text())
        except (OSError, json.JSONDecodeError):
            LOG.exception("failed to read %s", self.path.name)
            return
        if not isinstance(raw, dict):
            return
        loaded: dict[str, str] = {}
        for channel, ts in raw.items():
            if channel and ts:
                loaded[str(channel)] = str(ts)
        self._seen = loaded

    def _dump(self) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._seen, indent=2, sort_keys=True) + "\n")
        tmp.replace(self.path)

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            return dict(self._seen)

    def get(self, channel: str | None) -> str | None:
        if not channel:
            return None
        with self._lock:
            return self._seen.get(channel)

    def bump(self, channel: str | None, ts: str | None) -> None:
        if not channel or not ts:
            return
        with self._lock:
            current = self._seen.get(channel)
            if current and not slack_ts_gt(ts, current):
                return
            self._seen[channel] = ts
            self._dump()

    def bump_many(self, bumps: dict[str, str]) -> None:
        changed = False
        with self._lock:
            for channel, ts in bumps.items():
                if not channel or not ts:
                    continue
                current = self._seen.get(channel)
                if current and not slack_ts_gt(ts, current):
                    continue
                self._seen[channel] = ts
                changed = True
            if changed:
                self._dump()


def seed_last_seen_from_events(store: LastSeenStore, events_path: Path) -> int:
    if not events_path.is_file():
        return 0
    bumps: dict[str, str] = {}
    try:
        with events_path.open() as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                channel, ts = ev.get("channel"), ev.get("ts")
                if not channel or not ts:
                    continue
                prev = bumps.get(channel)
                if not prev or slack_ts_gt(str(ts), prev):
                    bumps[channel] = str(ts)
    except OSError:
        LOG.exception("failed to seed last-seen from %s", events_path.name)
        return 0
    before = len(store.snapshot())
    store.bump_many(bumps)
    return max(0, len(store.snapshot()) - before)


class SeenIndex:
    """(channel, ts) already written to events-<bot>.jsonl."""

    def __init__(self, name: str) -> None:
        self._lock = threading.Lock()
        self._seen: set[tuple[str, str]] = set()
        self.load(ROOT / f"events-{name}.jsonl")

    def load(self, path: Path) -> None:
        if not path.is_file():
            return
        found: set[tuple[str, str]] = set()
        try:
            with path.open() as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    channel, ts = ev.get("channel"), ev.get("ts")
                    if channel and ts:
                        found.add((str(channel), str(ts)))
        except OSError:
            LOG.exception("failed to read %s", path.name)
            return
        with self._lock:
            self._seen.update(found)

    def has(self, channel: str | None, ts: str | None) -> bool:
        if not channel or not ts:
            return False
        with self._lock:
            return (channel, ts) in self._seen

    def add(self, channel: str | None, ts: str | None) -> None:
        if not channel or not ts:
            return
        with self._lock:
            self._seen.add((channel, ts))

    def snapshot(self) -> set[tuple[str, str]]:
        with self._lock:
            return set(self._seen)


class ForwardedStore:
    """(channel, ts) already sent to a bot's webhook. Persisted across restarts."""

    def __init__(self, name: str) -> None:
        self.path = ROOT / f"forwarded-{name}.jsonl"
        self._lock = threading.Lock()
        self._keys: set[tuple[str, str]] = set()
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        found: set[tuple[str, str]] = set()
        try:
            with self.path.open() as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    channel, ts = row.get("channel"), row.get("ts")
                    if channel and ts:
                        found.add((str(channel), str(ts)))
        except OSError:
            LOG.exception("failed to read %s", self.path.name)
            return
        with self._lock:
            self._keys.update(found)

    def seed_from_events(self, events_path: Path) -> int:
        """Treat (channel, ts) already in the event log as forwarded.

        Historical live forwards have no separate flag, so this is conservative
        and stops a restart from re-sending anything already logged.
        """
        if not events_path.is_file():
            return 0
        added = 0
        try:
            with events_path.open() as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    if self._add_memory(ev.get("channel"), ev.get("ts")):
                        added += 1
        except OSError:
            LOG.exception("failed to seed forwarded from %s", events_path.name)
            return 0
        return added

    def _add_memory(self, channel: str | None, ts: str | None) -> bool:
        if not channel or not ts:
            return False
        key = (str(channel), str(ts))
        with self._lock:
            if key in self._keys:
                return False
            self._keys.add(key)
            return True

    def has(self, channel: str | None, ts: str | None) -> bool:
        if not channel or not ts:
            return False
        with self._lock:
            return (str(channel), str(ts)) in self._keys

    def snapshot(self) -> set[tuple[str, str]]:
        with self._lock:
            return set(self._keys)

    def claim(self, channel: str | None, ts: str | None) -> bool:
        """Record a first-time forward. False if this pair was already claimed."""
        if not channel or not ts:
            return False
        key = (str(channel), str(ts))
        with self._lock:
            if key in self._keys:
                return False
            self._keys.add(key)
            try:
                with self.path.open("a") as f:
                    f.write(json.dumps({"channel": key[0], "ts": key[1]}) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
            except OSError:
                # Keep the in-memory claim so this process still will not
                # double-send; the file may catch up on a later claim.
                LOG.exception("failed to persist forwarded %s %s", key[0], key[1])
            return True


def seed_forwarded_from_events(store: ForwardedStore, events_path: Path) -> int:
    return store.seed_from_events(events_path)


FORWARD_BURST_SECONDS = 1.5


def resolve_burst_seconds() -> float:
    raw = os.environ.get("SLACK_RELAY_BURST_SECONDS", "").strip()
    if not raw:
        return FORWARD_BURST_SECONDS
    try:
        return max(0.0, min(float(raw), 10.0))
    except ValueError:
        return FORWARD_BURST_SECONDS


def group_compacts_by_thread(compacts: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Keep first-seen thread order; messages in the same channel+root stay together."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    order: list[tuple[str, str]] = []
    for compact in compacts:
        channel = str(compact.get("channel") or "")
        root = thread_root(compact.get("thread_ts"), compact.get("ts")) or str(compact.get("ts") or "")
        key = (channel, root)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(compact)
    return [groups[key] for key in order]


def build_forward_payload(compacts: list[dict[str, Any]]) -> dict[str, Any]:
    """One webhook body. A single event stays unchanged; a burst is bundled."""
    ordered = sorted(compacts, key=lambda c: float(c.get("ts") or 0))
    primary = dict(ordered[-1])
    if len(ordered) == 1:
        return primary
    texts = [str(c.get("text") or "") for c in ordered]
    primary["text"] = "\n\n".join(t for t in texts if t)
    primary["bundled"] = ordered
    primary["bundled_count"] = len(ordered)
    primary["bundled_ts"] = [c.get("ts") for c in ordered]
    if not primary.get("thread_ts"):
        primary["thread_ts"] = thread_root(ordered[0].get("thread_ts"), ordered[0].get("ts"))
    return primary


class BurstCoalescer:
    """Hold same-thread forwards briefly so a burst becomes one webhook."""

    def __init__(self, flush: Any, wait: float | None = None) -> None:
        self._flush = flush
        self.wait = resolve_burst_seconds() if wait is None else wait
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str, str], list[tuple[Any, dict[str, Any]]]] = {}
        self._timers: dict[tuple[str, str, str], threading.Timer] = {}
        self._stopped = False

    def _key(self, bot: Any, compact: dict[str, Any]) -> tuple[str, str, str]:
        channel = str(compact.get("channel") or "")
        root = thread_root(compact.get("thread_ts"), compact.get("ts")) or str(compact.get("ts") or "")
        return (bot.name, channel, root)

    def submit(self, bot: Any, compact: dict[str, Any]) -> None:
        key = self._key(bot, compact)
        immediate = False
        with self._lock:
            if self._stopped:
                immediate = True
            else:
                self._buckets.setdefault(key, []).append((bot, compact))
                if self.wait <= 0:
                    immediate = True
                    items = self._buckets.pop(key, [])
                else:
                    existing = self._timers.pop(key, None)
                    if existing is not None:
                        existing.cancel()
                    timer = threading.Timer(self.wait, self._fire, args=(key,))
                    timer.daemon = True
                    self._timers[key] = timer
                    timer.start()
                    return
        if immediate:
            if self.wait <= 0 and not self._stopped:
                self._emit(items)
            else:
                self._emit([(bot, compact)])

    def _fire(self, key: tuple[str, str, str]) -> None:
        with self._lock:
            self._timers.pop(key, None)
            items = self._buckets.pop(key, [])
        self._emit(items)

    def _emit(self, items: list[tuple[Any, dict[str, Any]]]) -> None:
        if not items:
            return
        bot = items[0][0]
        self._flush(bot, [compact for _bot, compact in items])

    def flush_all(self) -> None:
        with self._lock:
            self._stopped = True
            timers = list(self._timers.values())
            self._timers.clear()
            buckets = list(self._buckets.values())
            self._buckets.clear()
        for timer in timers:
            timer.cancel()
        for items in buckets:
            self._emit(items)


class CatchupFetcher:
    """Minimal history surface so catch-up can be tested without Slack."""

    def list_channels(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    def history(self, channel: str, oldest: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    def replies(self, channel: str, thread_ts: str) -> list[dict[str, Any]]:
        raise NotImplementedError


def gather_catchup_messages(
    fetcher: CatchupFetcher,
    last_seen: dict[str, str],
    tracked: dict[str, set[str]],
    now: float,
    lookback: float = CATCHUP_MAX_LOOKBACK,
) -> list[dict[str, Any]]:
    """Collect new top-level messages, their replies, and replies in tracked threads."""
    collected: dict[tuple[str, str], dict[str, Any]] = {}

    def add(msg: dict[str, Any], channel: str) -> None:
        ts = msg.get("ts")
        if not ts:
            return
        if last_seen.get(channel) and not slack_ts_gt(str(ts), last_seen[channel]):
            return
        tagged = dict(msg)
        tagged["channel"] = channel
        collected[(channel, str(ts))] = tagged

    channels = fetcher.list_channels() or []
    fetched_threads: set[tuple[str, str]] = set()
    for ch in channels:
        cid = ch.get("id")
        if not cid:
            continue
        oldest = oldest_for_catchup(last_seen.get(cid), now, lookback)
        try:
            hist = fetcher.history(cid, oldest) or []
        except Exception:
            LOG.exception("catch-up history failed for %s", cid)
            hist = []
        for msg in hist:
            add(msg, cid)
            thread_ts = msg.get("thread_ts") or msg.get("ts")
            if msg.get("reply_count") or msg.get("latest_reply") or msg.get("thread_ts"):
                if thread_ts and (cid, str(thread_ts)) not in fetched_threads:
                    fetched_threads.add((cid, str(thread_ts)))
                    try:
                        for reply in fetcher.replies(cid, str(thread_ts)) or []:
                            add(reply, cid)
                    except Exception:
                        LOG.exception("catch-up replies failed for %s %s", cid, thread_ts)
        for thread_ts in tracked.get(cid, set()):
            key = (cid, str(thread_ts))
            if key in fetched_threads:
                continue
            fetched_threads.add(key)
            try:
                for reply in fetcher.replies(cid, str(thread_ts)) or []:
                    add(reply, cid)
            except Exception:
                LOG.exception("catch-up tracked-thread replies failed for %s", cid)
    return sorted(collected.values(), key=lambda m: float(m.get("ts") or 0))


class BotRuntime:
    def __init__(self, spec: dict[str, Any]) -> None:
        self.name: str = spec["name"]
        self.app_token_env: str = spec["app_token_env"]
        self.bot_token_env: str = spec["bot_token_env"]
        self.webhook_url: str = (spec.get("webhook_url") or "").strip()
        self.webhook_secret_file: str = (spec.get("webhook_secret_file") or "").strip()
        url_file = (spec.get("webhook_url_file") or "").strip()
        if not self.webhook_url and url_file:
            self.webhook_url = (read_secret_file(url_file) or "").strip()
        self.webhook_auth: str = (spec.get("webhook_auth") or "bearer").strip()
        self.signature_header: str = (spec.get("signature_header") or "X-Relay-Signature").strip()
        self.forward_only: str = (spec.get("forward") or "all").strip()
        self.poll_token_env: str = (spec.get("poll_token_env") or "").strip()
        self.app_token = os.environ.get(self.app_token_env, "").strip()
        self.bot_token = os.environ.get(self.bot_token_env, "").strip()
        self.poll_token = (
            os.environ.get(self.poll_token_env, "").strip() if self.poll_token_env else ""
        )
        self.web: WebClient | None = None
        self.socket: SocketModeClient | None = None
        self.user_id: str | None = None
        self.bot_id: str | None = None
        self.threads = ThreadTracker(self.name)
        self.last_seen = LastSeenStore(self.name)
        self.seen = SeenIndex(self.name)
        self.forwarded = ForwardedStore(self.name)
        seed_forwarded_from_events(self.forwarded, ROOT / f"events-{self.name}.jsonl")
        self._catchup_lock = threading.Lock()
        self._users: dict[str, str] = {}
        self._channels: dict[str, str] = {}
        self._users_lock = threading.Lock()
        self._channels_lock = threading.Lock()

    def has_bot_token(self) -> bool:
        return bool(self.bot_token)

    def has_socket_tokens(self) -> bool:
        return bool(self.app_token and self.bot_token)

    def has_tokens(self) -> bool:
        # Used by the HTTP API. Bot token is enough for /post, /upload, /history.
        return self.has_bot_token()


class Relay:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.listen = config.get("listen") or "127.0.0.1"
        self.port = int(config.get("port") or 8787)
        self.bots = [BotRuntime(spec) for spec in config.get("bots") or []]
        self.by_name = {bot.name: bot for bot in self.bots}
        self.event_source = resolve_event_source(config)
        self.worker_url = resolve_worker_url(config)
        self.poller: WorkerQueuePoller | None = None
        self._http: ThreadingHTTPServer | None = None
        self._stop_monitor = threading.Event()
        self._monitor_thread: threading.Thread | None = None
        self._reconnect_lock = threading.Lock()
        self._reconnecting_until = 0.0
        self._catchup_global = threading.Lock()
        self.coalescer = BurstCoalescer(self._flush_forward_burst)

    def relay_bot_ids(self) -> set[str]:
        return {bot.bot_id for bot in self.bots if bot.bot_id}

    def bot_event_source(self, bot: BotRuntime) -> str:
        return event_source_for_bot(bot.name, self.config)

    def event_source_label(self) -> str:
        sources = {self.bot_event_source(bot) for bot in self.bots}
        if sources == {"worker"}:
            return "worker"
        if sources == {"socket"}:
            return "socket"
        return "mixed"

    def start(self) -> None:
        worker_bots = 0
        socket_bots = 0
        for bot in self.bots:
            source = self.bot_event_source(bot)
            if source == "worker":
                if not bot.has_bot_token():
                    LOG.info("no bot token for %s, skipping", bot.name)
                    continue
                self._setup_bot_web(bot)
                worker_bots += 1
            else:
                if not bot.has_socket_tokens():
                    LOG.info("no tokens for %s, skipping", bot.name)
                    continue
                self._connect_bot(bot)
                socket_bots += 1
        if worker_bots:
            self._start_worker_poller()
        if socket_bots:
            self._stop_monitor.clear()
            self._monitor_thread = threading.Thread(
                target=self._monitor_sockets, name="socket-monitor", daemon=True
            )
            self._monitor_thread.start()
        LOG.info(
            "event sources: %s (worker=%s socket=%s)",
            self.event_source_label(),
            worker_bots,
            socket_bots,
        )
        self._serve_http()

    def stop(self) -> None:
        self._stop_monitor.set()
        self.coalescer.flush_all()
        if self.poller is not None:
            self.poller.stop()
        for bot in self.bots:
            if bot.socket is not None:
                try:
                    bot.socket.close()
                except Exception:
                    LOG.exception("error closing socket for %s", bot.name)
                bot.socket = None
        if self._http is not None:
            self._http.shutdown()

    def _monitor_sockets(self) -> None:
        prev_wall = time.time()
        prev_mono = time.monotonic()
        while not self._stop_monitor.wait(SOCKET_MONITOR_INTERVAL):
            now_wall = time.time()
            now_mono = time.monotonic()
            jumped = clock_jumped(prev_wall, prev_mono, now_wall, now_mono)
            prev_wall, prev_mono = now_wall, now_mono
            if jumped:
                LOG.warning("clock jump or process stall detected; reconnecting all sockets")
                for bot in self.bots:
                    if self.bot_event_source(bot) != "socket":
                        continue
                    if bot.has_socket_tokens():
                        self._reconnect_bot(bot, "clock jump or stall")
                continue
            for bot in self.bots:
                if self.bot_event_source(bot) != "socket":
                    continue
                if not bot.has_socket_tokens():
                    continue
                if bot.socket is None or not bot.socket.is_connected():
                    self._reconnect_bot(bot, "socket not connected")

    def _reconnect_bot(self, bot: BotRuntime, reason: str) -> None:
        with self._reconnect_lock:
            self._reconnecting_until = max(self._reconnecting_until, time.time() + 60)
            LOG.info("reconnecting socket for %s (%s)", bot.name, reason)
            reconnected = False
            try:
                if bot.socket is not None:
                    bot.socket.connect_to_new_endpoint(force=True)
                    LOG.info("socket mode reconnected for %s", bot.name)
                    reconnected = True
            except Exception:
                LOG.exception("forced reconnect failed for %s; rebuilding client", bot.name)
                try:
                    if bot.socket is not None:
                        bot.socket.close()
                except Exception:
                    LOG.exception("error closing socket for %s", bot.name)
                bot.socket = None
            if not reconnected:
                self._connect_bot(bot)
                return
        self._schedule_catchup(bot, reason)

    def _setup_bot_web(self, bot: BotRuntime) -> None:
        bot.web = WebClient(token=bot.bot_token)
        try:
            auth = bot.web.auth_test()
        except SlackApiError as exc:
            LOG.error("auth.test failed for %s: %s", bot.name, exc.response.get("error", "unknown"))
            bot.web = None
            return
        bot.user_id = auth.get("user_id")
        bot.bot_id = auth.get("bot_id")
        added = seed_threads_from_events(bot.threads, ROOT / f"events-{bot.name}.jsonl", bot.user_id)
        if added:
            LOG.info("seeded %s tracked threads for %s from events", added, bot.name)
        seeded = seed_last_seen_from_events(bot.last_seen, ROOT / f"events-{bot.name}.jsonl")
        if seeded:
            LOG.info("seeded last-seen for %s from events (%s channels)", bot.name, seeded)

    def _start_worker_poller(self) -> None:
        if not self.worker_url:
            LOG.error("SLACK_WORKER_URL is not set; not polling the Worker queue")
            return
        eligible = [
            bot
            for bot in self.bots
            if self.bot_event_source(bot) == "worker" and bot.poll_token and bot.web is not None
        ]
        if not eligible:
            LOG.error("no poll tokens; not polling the Worker queue")
            return
        self.poller = WorkerQueuePoller(
            eligible,
            self.worker_url,
            self._handle_worker_event,
        )
        self.poller.start()
        LOG.info("event source=worker for %s", ",".join(bot.name for bot in eligible))

    def _handle_worker_event(
        self, bot: BotRuntime, payload: dict[str, Any], pushed: bool = False
    ) -> None:
        self._handle_payload(bot, payload, req_type="event_callback", pushed=pushed)

    def _connect_bot(self, bot: BotRuntime) -> None:
        self._setup_bot_web(bot)
        if bot.web is None:
            return
        bot.socket = SocketModeClient(app_token=bot.app_token, web_client=bot.web)
        bot.socket.socket_mode_request_listeners.append(
            lambda client, req, b=bot: self._on_socket_request(b, client, req)
        )
        bot.socket.connect()
        LOG.info("socket mode connected for %s", bot.name)
        self._schedule_catchup(bot, "connect")

    def _schedule_catchup(self, bot: BotRuntime, reason: str) -> None:
        thread = threading.Thread(
            target=self._catch_up_bot,
            args=(bot, reason),
            name=f"catchup-{bot.name}",
            daemon=True,
        )
        thread.start()

    def _catch_up_bot(self, bot: BotRuntime, reason: str) -> None:
        with bot._catchup_lock:
            with self._catchup_global:
                try:
                    forwarded, logged = self._run_catchup(bot)
                    LOG.info(
                        "catch-up for %s (%s) forwarded=%s logged=%s",
                        bot.name,
                        reason,
                        forwarded,
                        logged,
                    )
                except Exception:
                    LOG.exception("catch-up failed for %s", bot.name)

    def _run_catchup(self, bot: BotRuntime) -> tuple[int, int]:
        if bot.web is None:
            return 0, 0
        fetcher = SlackCatchupFetcher(bot.web)
        tracked = bot.threads.snapshot()
        last_seen = bot.last_seen.snapshot()
        messages = gather_catchup_messages(fetcher, last_seen, tracked, time.time())
        to_forward, to_log, bumps = select_catchup_forwards(
            messages,
            user_id=bot.user_id,
            bot_id=bot.bot_id,
            relay_bot_ids=self.relay_bot_ids(),
            forward_only=bot.forward_only,
            tracked=tracked,
            already=bot.seen.snapshot(),
            last_seen=last_seen,
        )
        for ch, stamps in tracked.items():
            for root in stamps:
                bot.threads.add(ch, root)
        bot.last_seen.bump_many(bumps)
        secret = read_secret_file(bot.webhook_secret_file) if bot.webhook_url else None
        logged = 0
        forwarded = 0
        # Log first (and mark seen) so a retry cannot double-send.
        logged_ts: set[tuple[str, str]] = set()
        fwd_keys = {(str(m.get("channel")), str(m.get("ts"))) for m in to_forward}
        def _event_from(msg: dict) -> dict:
            return {
                "type": "message",
                "channel": msg.get("channel"),
                "user": msg.get("user"),
                "text": msg.get("text") or "",
                "ts": msg.get("ts"),
                "thread_ts": msg.get("thread_ts"),
                "bot_id": msg.get("bot_id"),
                "subtype": msg.get("subtype"),
            }

        def _tag(compact: dict, key: tuple[str, str]) -> dict:
            compact["catchup"] = True
            if key in fwd_keys:
                compact["replayed"] = True
                compact["replay_reason"] = "missed_during_pause"
            return compact

        for msg in to_log:
            key = (str(msg.get("channel")), str(msg.get("ts")))
            compact = _tag(self._compact(bot, "message", _event_from(msg)), key)
            self._append_event(bot, compact)
            logged_ts.add(key)
            logged += 1
        if not bot.webhook_url or not secret:
            if to_forward:
                LOG.info("catch-up for %s has %s forwards but no webhook", bot.name, len(to_forward))
            return 0, logged
        pending: list[dict[str, Any]] = []
        for msg in to_forward:
            key = (str(msg.get("channel")), str(msg.get("ts")))
            compact = _tag(self._compact(bot, "message", _event_from(msg)), key)
            if key not in logged_ts:
                self._append_event(bot, compact)
                logged_ts.add(key)
            pending.append(compact)
        for group in group_compacts_by_thread(pending):
            forwarded += self._forward_batch(bot, group, secret)
        return forwarded, logged

    def _on_socket_request(
        self, bot: BotRuntime, client: SocketModeClient, req: SocketModeRequest
    ) -> None:
        client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
        try:
            self._handle_payload(bot, req.payload or {}, req_type=req.type)
        except Exception:
            LOG.exception("error handling event for %s", bot.name)

    def _handle_payload(
        self,
        bot: BotRuntime,
        payload: dict[str, Any] | None,
        req_type: str | None = None,
        pushed: bool = False,
    ) -> None:
        payload = payload or {}
        event = payload.get("event") if isinstance(payload, dict) else None
        if not isinstance(event, dict):
            LOG.info("acked non-event payload type=%s bot=%s", req_type or payload.get("type"), bot.name)
            return
        event_type = event.get("type") or "unknown"
        if event_type == "app_mention":
            # message events already cover mentions in subscribed channels
            LOG.info("acked app_mention for %s (forwarded as message)", bot.name)
            return
        self._track_event(bot, event)
        channel = event.get("channel") or (event.get("item") or {}).get("channel")
        ts = event.get("ts") or event.get("event_ts")
        if self._is_loop(bot, event):
            bot.last_seen.bump(channel, ts)
            LOG.info("ignored loop event type=%s bot=%s", event_type, bot.name)
            return
        compact = self._compact(bot, event_type, event)
        if is_synthetic_test_channel(compact.get("channel")):
            if not bot.seen.has(compact.get("channel"), compact.get("ts")):
                self._append_event(bot, compact)
            bot.forwarded.claim(compact.get("channel"), compact.get("ts"))
            LOG.info(
                "dropped synthetic test event type=%s bot=%s channel=%s ts=%s",
                event_type,
                bot.name,
                compact.get("channel"),
                compact.get("ts"),
            )
            return
        if bot.seen.has(compact.get("channel"), compact.get("ts")) or bot.forwarded.has(
            compact.get("channel"), compact.get("ts")
        ):
            bot.last_seen.bump(channel, ts)
            LOG.info(
                "skipped duplicate event type=%s bot=%s ts=%s",
                event_type,
                bot.name,
                compact.get("ts"),
            )
            return
        if pushed:
            # The Worker already posted this event to the routine webhook while the box
            # may have been frozen. Log it and claim it so catch-up never re-sends it.
            self._append_event(bot, compact)
            bot.forwarded.claim(compact.get("channel"), compact.get("ts"))
            LOG.info(
                "logged event for %s already delivered by the Worker (ts=%s)", bot.name, compact.get("ts")
            )
            return
        if bot.forward_only == "mentions_dms":
            parent_user_id = (
                None
                if is_bot_message(event, self.relay_bot_ids(), bot.bot_id)
                else event.get("parent_user_id")
            )
            if not should_forward_mentions_dms(
                compact.get("channel"),
                compact.get("text") or "",
                compact.get("thread_ts"),
                bot.user_id,
                bot.threads.snapshot(),
                parent_user_id,
            ):
                self._append_event(bot, compact)
                LOG.info("logged %s event for %s (not DM, mention, or tracked thread)", event_type, bot.name)
                return
            if compact.get("thread_ts") and bot.user_id and parent_user_id == bot.user_id:
                bot.threads.add(compact.get("channel"), compact.get("thread_ts"))
        if not bot.webhook_url:
            self._append_event(bot, compact)
            LOG.info("logged %s event for %s (no webhook)", event_type, bot.name)
            return
        secret = read_secret_file(bot.webhook_secret_file)
        if not secret:
            self._append_event(bot, compact)
            LOG.info("no webhook secret for %s, skipping forward", bot.name)
            return
        # Log and last-seen bump happen when the burst is flushed, so a crash
        # during the short wait can still be retried from catch-up.
        self.coalescer.submit(bot, compact)

    def _track_event(self, bot: BotRuntime, event: dict[str, Any]) -> None:
        user = event.get("user")
        if event_participates(bot.user_id, user, event.get("text") or ""):
            channel = event.get("channel") or (event.get("item") or {}).get("channel")
            root = thread_root(event.get("thread_ts"), event.get("ts") or event.get("event_ts"))
            bot.threads.add(channel, root)

    def _remember_outgoing(
        self, bot: BotRuntime, channel: str | None, data: dict[str, Any], request_thread_ts: str | None
    ) -> None:
        bot.threads.add_many(extract_outgoing_roots(channel, data, request_thread_ts))

    def _is_loop(self, bot: BotRuntime, event: dict[str, Any]) -> bool:
        return is_loop_event(event, bot.user_id, bot.bot_id, self.relay_bot_ids())

    def _compact(self, bot: BotRuntime, event_type: str, event: dict[str, Any]) -> dict[str, Any]:
        channel = event.get("channel") or event.get("item", {}).get("channel")
        user_id = event.get("user")
        return {
            "bot": bot.name,
            "event_type": event_type,
            "channel": channel,
            "channel_name": self._channel_name(bot, channel) if channel else None,
            "user_id": user_id,
            "user_display_name": self._user_name(bot, user_id) if user_id else None,
            "text": event.get("text") or "",
            "ts": event.get("ts") or event.get("event_ts"),
            "thread_ts": event.get("thread_ts"),
        }

    def _channel_name(self, bot: BotRuntime, channel: str) -> str | None:
        if bot.web is None:
            return None
        with bot._channels_lock:
            if channel in bot._channels:
                return bot._channels[channel]
        try:
            info = bot.web.conversations_info(channel=channel)
            name = (info.get("channel") or {}).get("name") or channel
        except SlackApiError:
            name = channel
        with bot._channels_lock:
            bot._channels[channel] = name
        return name

    def _user_name(self, bot: BotRuntime, user_id: str) -> str | None:
        if bot.web is None:
            return None
        with bot._users_lock:
            if user_id in bot._users:
                return bot._users[user_id]
        try:
            info = bot.web.users_info(user=user_id)
            profile = (info.get("user") or {}).get("profile") or {}
            user = info.get("user") or {}
            name = (
                profile.get("display_name")
                or profile.get("real_name")
                or user.get("real_name")
                or user.get("name")
                or user_id
            )
        except SlackApiError:
            name = user_id
        with bot._users_lock:
            bot._users[user_id] = name
        return name

    def _append_event(self, bot: BotRuntime, compact: dict[str, Any]) -> None:
        path = ROOT / f"events-{bot.name}.jsonl"
        with path.open("a") as f:
            f.write(json.dumps(compact, ensure_ascii=False) + "\n")
        bot.seen.add(compact.get("channel"), compact.get("ts"))
        bot.last_seen.bump(compact.get("channel"), compact.get("ts"))

    def _auth_headers(self, bot: BotRuntime, body: bytes, secret: str) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if bot.webhook_auth == "hmac":
            import hashlib, hmac, time
            t = str(int(time.time()))
            sig = hmac.new(secret.encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest()
            headers[bot.signature_header] = f"t={t},v1={sig}"
        else:
            headers["Authorization"] = f"Bearer {secret}"
        return headers

    def _flush_forward_burst(self, bot: BotRuntime, compacts: list[dict[str, Any]]) -> None:
        if not compacts:
            return
        secret = read_secret_file(bot.webhook_secret_file) if bot.webhook_url else None
        if not bot.webhook_url or not secret:
            for compact in compacts:
                if not bot.seen.has(compact.get("channel"), compact.get("ts")):
                    self._append_event(bot, compact)
            return
        self._forward_batch(bot, compacts, secret)

    def _forward_batch(self, bot: BotRuntime, compacts: list[dict[str, Any]], secret: str) -> int:
        """Claim each (channel, ts) once and post one webhook for the group.

        Returns the number of events actually included in the wake.
        """
        claimed: list[dict[str, Any]] = []
        for compact in compacts:
            channel, ts = compact.get("channel"), compact.get("ts")
            if not bot.seen.has(channel, ts):
                self._append_event(bot, compact)
            if is_synthetic_test_channel(channel):
                bot.forwarded.claim(channel, ts)
                LOG.info("dropped synthetic test event bot=%s channel=%s ts=%s", bot.name, channel, ts)
                continue
            if not bot.forwarded.claim(channel, ts):
                LOG.info("skipped already-forwarded event bot=%s ts=%s", bot.name, ts)
                continue
            claimed.append(compact)
        if not claimed:
            return 0
        payload = build_forward_payload(claimed)
        self._post_webhook(bot, payload, secret)
        return len(claimed)

    def _post_webhook(self, bot: BotRuntime, compact: dict[str, Any], secret: str) -> None:
        body = json.dumps(compact, ensure_ascii=False).encode()
        request = Request(
            bot.webhook_url,
            data=body,
            method="POST",
            headers=self._auth_headers(bot, body, secret),
        )
        try:
            with urlopen(request, timeout=10) as resp:
                LOG.info("forwarded %s event for %s status=%s", compact.get("event_type"), bot.name, resp.status)
        except HTTPError as exc:
            LOG.error("webhook POST for %s failed status=%s", bot.name, exc.code)
        except URLError as exc:
            LOG.error("webhook POST for %s failed: %s", bot.name, exc.reason)

    def _serve_http(self) -> None:
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                LOG.info("http " + fmt, *args)

            def _json(self, code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(scrub(payload), ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _query(self) -> dict[str, str]:
                from urllib.parse import parse_qs, urlparse

                parts = urlparse(self.path)
                return {k: v[0] for k, v in parse_qs(parts.query).items()}

            def _read_json(self) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw.decode() or "{}")
                except json.JSONDecodeError:
                    return None, {"ok": False, "error": "invalid json"}
                if not isinstance(body, dict):
                    return None, {"ok": False, "error": "invalid json"}
                return body, None

            def _bot(self, name: str | None) -> tuple[BotRuntime | None, dict[str, Any] | None, int]:
                if not name:
                    return None, {"ok": False, "error": "missing bot"}, 400
                bot = relay.by_name.get(name)
                if bot is None:
                    return None, {"ok": False, "error": f"unknown bot {name}"}, 404
                if not bot.has_tokens() or bot.web is None:
                    return None, {"ok": False, "error": f"no tokens for {name}"}, 503
                return bot, None, 200

            def do_GET(self) -> None:  # noqa: N802
                from urllib.parse import urlparse

                path = urlparse(self.path).path
                query = self._query()
                if path == "/channels":
                    bot, err, code = self._bot(query.get("bot"))
                    if err:
                        self._json(code, err)
                        return
                    assert bot is not None and bot.web is not None
                    try:
                        self._json(200, _list_channels(bot.web))
                    except SlackApiError as exc:
                        self._json(502, {"ok": False, "error": exc.response.get("error", "slack_error")})
                    return
                if path == "/history":
                    bot, err, code = self._bot(query.get("bot"))
                    if err:
                        self._json(code, err)
                        return
                    channel = query.get("channel")
                    if not channel:
                        self._json(400, {"ok": False, "error": "missing channel"})
                        return
                    limit = query.get("limit") or "20"
                    try:
                        limit_n = max(1, min(int(limit), 100))
                    except ValueError:
                        self._json(400, {"ok": False, "error": "invalid limit"})
                        return
                    assert bot is not None and bot.web is not None
                    try:
                        resp = bot.web.conversations_history(channel=channel, limit=limit_n)
                        self._json(200, {"ok": True, "messages": resp.get("messages") or []})
                    except SlackApiError as exc:
                        self._json(502, {"ok": False, "error": exc.response.get("error", "slack_error")})
                    return
                if path == "/health":
                    bots = {}
                    worker_ok = bool(relay.poller is not None and relay.poller.healthy())
                    for b in relay.bots:
                        source = relay.bot_event_source(b)
                        if source == "worker":
                            configured = bool(b.has_bot_token() and b.poll_token)
                            connected = bool(configured and b.web is not None and worker_ok)
                        else:
                            configured = b.has_socket_tokens()
                            connected = bool(b.socket is not None and b.socket.is_connected())
                        bots[b.name] = {
                            "configured": configured,
                            "connected": connected,
                            "event_source": source,
                            "user_id": b.user_id,
                        }
                    needed = [name for name, info in bots.items() if info["configured"]]
                    ok = bool(needed) and all(bots[name]["connected"] for name in needed)
                    reconnecting = time.time() < relay._reconnecting_until
                    # Always 200 if the HTTP server is up. A 503 during a
                    # reconnect made the watchdog kill a healthy process.
                    self._json(
                        200,
                        {
                            "ok": ok,
                            "reconnecting": reconnecting,
                            "event_source": relay.event_source_label(),
                            "bots": bots,
                        },
                    )
                    return
                self._json(404, {"ok": False, "error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                from urllib.parse import urlparse

                path = urlparse(self.path).path
                if path not in ("/post", "/upload", "/react", "/post_as_admin", "/status"):
                    self._json(404, {"ok": False, "error": "not found"})
                    return
                body, err = self._read_json()
                if err:
                    self._json(400, err)
                    return
                assert body is not None
                if path == "/post_as_admin":
                    code, payload = post_as_admin(body, relay.by_name)
                    self._json(code, payload)
                    return
                bot, bot_err, code = self._bot(body.get("bot"))
                if bot_err:
                    self._json(code, bot_err)
                    return
                assert bot is not None and bot.web is not None
                if path == "/post":
                    self._handle_post(bot, body)
                elif path == "/react":
                    code, payload = react_message(bot.web, body)
                    self._json(code, payload)
                elif path == "/status":
                    code, payload = set_working_status(bot.web, body)
                    self._json(code, payload)
                else:
                    self._handle_upload(bot, body)

            def _handle_post(self, bot: BotRuntime, body: dict[str, Any]) -> None:
                kwargs, err = prepare_chat_post_kwargs(body)
                if err:
                    self._json(400, err)
                    return
                assert kwargs is not None
                channel = kwargs["channel"]
                try:
                    resp = bot.web.chat_postMessage(**kwargs)
                    data = dict(resp.data)
                    relay._remember_outgoing(bot, channel, data, body.get("thread_ts"))
                    self._json(200, {"ok": True, **data})
                except SlackApiError as exc:
                    self._json(502, {"ok": False, "error": exc.response.get("error", "slack_error")})

            def _handle_upload(self, bot: BotRuntime, body: dict[str, Any]) -> None:
                channel = body.get("channel")
                file_path = body.get("path")
                if not channel or not file_path:
                    self._json(400, {"ok": False, "error": "channel and path are required"})
                    return
                real, path_err = validate_upload_path(file_path)
                if path_err:
                    self._json(400, {"ok": False, "error": path_err})
                    return
                assert real is not None
                kwargs: dict[str, Any] = {"channel": channel, "file": real}
                if body.get("comment"):
                    kwargs["initial_comment"] = body["comment"]
                if body.get("thread_ts"):
                    kwargs["thread_ts"] = body["thread_ts"]
                if body.get("title"):
                    kwargs["title"] = body["title"]
                try:
                    resp = bot.web.files_upload_v2(**kwargs)
                    data = dict(resp.data)
                    relay._remember_outgoing(bot, channel, data, body.get("thread_ts"))
                    self._json(200, {"ok": True, **data})
                except SlackApiError as exc:
                    self._json(502, {"ok": False, "error": exc.response.get("error", "slack_error")})

        # Bind loopback only.
        self._http = ThreadingHTTPServer((self.listen, self.port), Handler)
        LOG.info("http listening on %s:%s", self.listen, self.port)
        self._http.serve_forever()


class SlackCatchupFetcher(CatchupFetcher):
    def __init__(self, web: WebClient) -> None:
        self.web = web

    def _call(self, method: Any, **kwargs: Any) -> Any:
        for attempt in range(6):
            try:
                resp = method(**kwargs)
                time.sleep(CATCHUP_CALL_GAP)
                return resp
            except SlackApiError as exc:
                if exc.response.get("error") != "ratelimited":
                    raise
                retry = exc.response.headers.get("Retry-After") if exc.response.headers else None
                try:
                    wait = float(retry) if retry else 2 ** attempt
                except (TypeError, ValueError):
                    wait = 2 ** attempt
                LOG.info("Slack rate limited during catch-up; sleeping %.1fs", wait)
                time.sleep(min(max(wait, 1.0), 30.0))
        raise SlackApiError("ratelimited", {"error": "ratelimited"})

    def list_channels(self) -> list[dict[str, Any]]:
        channels: list[dict[str, Any]] = []
        cursor: str | None = None
        types = "public_channel,private_channel,im,mpim"
        while True:
            kwargs: dict[str, Any] = {"types": types, "limit": 200, "exclude_archived": True}
            if cursor:
                kwargs["cursor"] = cursor
            resp = self._call(self.web.conversations_list, **kwargs)
            for ch in resp.get("channels") or []:
                if ch.get("is_im") or ch.get("is_mpim") or ch.get("is_member"):
                    channels.append(ch)
            cursor = (resp.get("response_metadata") or {}).get("next_cursor") or None
            if not cursor:
                break
        return channels

    def history(self, channel: str, oldest: str) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            kwargs: dict[str, Any] = {"channel": channel, "limit": 200, "oldest": oldest, "inclusive": False}
            if cursor:
                kwargs["cursor"] = cursor
            resp = self._call(self.web.conversations_history, **kwargs)
            messages.extend(resp.get("messages") or [])
            cursor = (resp.get("response_metadata") or {}).get("next_cursor") or None
            if not cursor:
                break
        return messages

    def replies(self, channel: str, thread_ts: str) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            kwargs: dict[str, Any] = {"channel": channel, "ts": thread_ts, "limit": 200, "inclusive": True}
            if cursor:
                kwargs["cursor"] = cursor
            resp = self._call(self.web.conversations_replies, **kwargs)
            messages.extend(resp.get("messages") or [])
            cursor = (resp.get("response_metadata") or {}).get("next_cursor") or None
            if not cursor:
                break
        return messages


def _list_channels(web: WebClient) -> dict[str, Any]:
    channels: list[dict[str, Any]] = []
    cursor: str | None = None
    types = "public_channel,private_channel,im,mpim"
    while True:
        kwargs: dict[str, Any] = {"types": types, "limit": 200, "exclude_archived": True}
        if cursor:
            kwargs["cursor"] = cursor
        resp = web.conversations_list(**kwargs)
        for ch in resp.get("channels") or []:
            channels.append(
                {
                    "id": ch.get("id"),
                    "name": ch.get("name"),
                    "is_channel": ch.get("is_channel"),
                    "is_group": ch.get("is_group"),
                    "is_im": ch.get("is_im"),
                    "is_mpim": ch.get("is_mpim"),
                    "is_member": ch.get("is_member"),
                    "is_private": ch.get("is_private"),
                }
            )
        cursor = (resp.get("response_metadata") or {}).get("next_cursor") or None
        if not cursor:
            break
    return {"ok": True, "channels": channels}


def main() -> int:
    configure_logging()
    relay = Relay(load_config())

    def _handle_stop(signum: int, _frame: Any) -> None:
        LOG.info("shutting down on signal %s", signum)
        threading.Thread(target=relay.stop, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    try:
        relay.start()
    except KeyboardInterrupt:
        relay.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

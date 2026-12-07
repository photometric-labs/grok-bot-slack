"""Pull Slack events from the Cloudflare Worker queue and hand them to the relay.

Enabled when SLACK_RELAY_EVENT_SOURCE=worker, or for a subset of bots listed
in SLACK_RELAY_WORKER_BOTS (comma-separated). Default remains Socket Mode.
Tokens come from the environment; never log them.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

LOG = logging.getLogger("slack-relay")

DEFAULT_POLL_INTERVAL = 8.0
DEFAULT_POLL_LIMIT = 20

HandleEvent = Callable[[Any, dict[str, Any]], None]


def resolve_event_source(config: dict[str, Any] | None = None) -> str:
    """Return 'worker' or 'socket'. Environment wins over bots.json. Default socket."""
    raw = os.environ.get("SLACK_RELAY_EVENT_SOURCE", "").strip().lower()
    if raw in {"worker", "http", "events_api"}:
        return "worker"
    if raw in {"socket", "socket_mode"}:
        return "socket"
    configured = (config or {}).get("event_source")
    if configured in {"worker", "socket"}:
        return configured
    return "socket"


def resolve_worker_bot_names(config: dict[str, Any] | None = None) -> set[str] | None:
    """Explicit Worker-bot set, or None to follow the global event source.

    SLACK_RELAY_WORKER_BOTS (comma-separated) wins over bots.json worker_bots.
    When set, only those bots use the Worker queue; the rest stay on Socket Mode
    even if the global source is worker.
    """
    raw = os.environ.get("SLACK_RELAY_WORKER_BOTS", "").strip()
    if raw:
        return {part.strip() for part in raw.split(",") if part.strip()}
    configured = (config or {}).get("worker_bots")
    if isinstance(configured, str) and configured.strip():
        return {part.strip() for part in configured.split(",") if part.strip()}
    if isinstance(configured, list):
        return {str(part).strip() for part in configured if str(part).strip()}
    return None


def event_source_for_bot(name: str, config: dict[str, Any] | None = None) -> str:
    override = resolve_worker_bot_names(config)
    if override is not None:
        return "worker" if name in override else "socket"
    return resolve_event_source(config)


def resolve_worker_url(config: dict[str, Any] | None = None) -> str:
    url = os.environ.get("SLACK_WORKER_URL", "").strip()
    if not url:
        url = str((config or {}).get("worker_url") or "").strip()
    return url.rstrip("/")


def resolve_poll_interval() -> float:
    raw = os.environ.get("SLACK_WORKER_POLL_INTERVAL", "").strip()
    if not raw:
        return DEFAULT_POLL_INTERVAL
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_POLL_INTERVAL
    return max(2.0, min(value, 60.0))


class WorkerQueuePoller:
    """One loop for all bots: a single POST /queue/poll, then /queue/ack."""

    def __init__(
        self,
        bots: list[Any],
        worker_url: str,
        handle_event: HandleEvent,
        interval: float | None = None,
        limit: int = DEFAULT_POLL_LIMIT,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.bots = bots
        self.worker_url = worker_url.rstrip("/")
        self.handle_event = handle_event
        self.interval = interval if interval is not None else resolve_poll_interval()
        self.limit = limit
        self._open = opener or urlopen
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_ok_at: float | None = None
        self.last_error: str | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="worker-queue-poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def healthy(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            if self.last_ok_at is None:
                return False
            return (now - self.last_ok_at) <= max(self.interval * 3, 30.0)

    def _auth_map(self) -> dict[str, str]:
        auth: dict[str, str] = {}
        for bot in self.bots:
            token = getattr(bot, "poll_token", "") or ""
            if token:
                auth[bot.name] = token
        return auth

    def _run(self) -> None:
        LOG.info("worker queue poller started url=%s interval=%.1fs", self.worker_url, self.interval)
        while not self._stop.is_set():
            try:
                delivered = self.poll_once()
            except Exception:
                LOG.exception("worker queue poll failed")
                with self._lock:
                    self.last_error = "poll_failed"
                delivered = 0
            wait = 0.05 if delivered else self.interval
            self._stop.wait(wait)

    def poll_once(self) -> int:
        auth = self._auth_map()
        if not auth:
            with self._lock:
                self.last_error = "no_poll_tokens"
            LOG.info("worker queue poller has no poll tokens; skipping")
            return 0
        payload = {"limit": self.limit, "auth": auth}
        body = self._post("/queue/poll", payload)
        queues = body.get("queues") or {}
        acks: dict[str, list[str]] = {}
        delivered = 0
        bots_by_name = {bot.name: bot for bot in self.bots}
        for name, bucket in queues.items():
            bot = bots_by_name.get(name)
            if bot is None:
                continue
            events = (bucket or {}).get("events") or []
            for item in events:
                event_id = item.get("event_id")
                envelope = item.get("payload")
                if not event_id or not isinstance(envelope, dict):
                    continue
                try:
                    if item.get("pushed"):
                        # The Worker already woke the routine; the relay only logs it.
                        self.handle_event(bot, envelope, pushed=True)
                    else:
                        self.handle_event(bot, envelope)
                except Exception:
                    LOG.exception("failed handling queued event for %s", name)
                    continue
                acks.setdefault(name, []).append(event_id)
                delivered += 1
        if acks:
            self._post("/queue/ack", {"auth": auth, "acks": acks})
        with self._lock:
            self.last_ok_at = time.time()
            self.last_error = None
        if delivered:
            LOG.info(
                "worker queue poll delivered=%s bots=%s",
                delivered,
                ",".join(sorted(acks)),
            )
        return delivered

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        raw = json.dumps(payload).encode()
        request = Request(
            self.worker_url + path,
            data=raw,
            method="POST",
            headers={
                "Content-Type": "application/json",
                # workers.dev returns 403 to Python-urllib's default User-Agent.
                "User-Agent": "slack-relay-worker-poller/1.0",
            },
        )
        try:
            with self._open(request, timeout=20) as resp:
                text = resp.read().decode()
                if not text:
                    return {}
                parsed = json.loads(text)
                return parsed if isinstance(parsed, dict) else {}
        except HTTPError as exc:
            with self._lock:
                self.last_error = f"http_{exc.code}"
            raise
        except URLError as exc:
            with self._lock:
                self.last_error = "url_error"
            raise

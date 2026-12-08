# grok-bot-slack

Connect Slack to Grok Bot routines. A Slack message that mentions your bot (or DMs it) becomes a signed webhook call that wakes a Grok Bot routine, and the bot replies through a small local relay that holds your Slack tokens so the bot never sees them.

This project is deliberately coupled to the public webhook URLs that Grok Bot routines expose. You paste a routine's "POST to" URL and sender key into configuration, and everything else is generic Slack plumbing.

> Status: extracted from a working setup. Names, IDs and domains have been replaced with placeholders. Read the security notes before deploying.

## Architecture

```mermaid
flowchart LR
    S[Slack Events API] -->|"POST /slack/&lt;bot&gt;<br/>v0 HMAC signed"| W[Cloudflare Worker<br/>slack-events-forwarder]
    W -->|"url_verification<br/>challenge reply"| S
    W -->|"POST compact JSON<br/>X-Relay-Signature: t=..,v1=HMAC"| R[Grok Bot routine webhook]
    R --> B[Grok Bot]
    B -->|"POST /post (loopback)"| L[Local relay<br/>relay.py]
    L -->|"chat.postMessage<br/>bot token"| S
    Q[Optional queue Worker] -.->|"poll / ack"| P[worker_poller.py]
    P -.-> L
    L -.->|"signed webhook<br/>(Socket Mode or poller path)"| R
```

1. **Slack Events API.** Slack sends `app_mention`, `message.*` and `reaction_added` events to `https://<your-worker>/slack/<bot>`, one URL per Slack app.
2. **Cloudflare Worker (`worker/`).** Stateless. It verifies Slack's `v0` HMAC-SHA256 signature (`v0:<timestamp>:<body>`, five-minute window, constant-time compare), answers `url_verification` challenges, drops Slack retries, the bot's own messages and reactions, and edits/deletes, and forwards a compact JSON payload. What gets forwarded:
   - every DM (`channel_type` `im`);
   - @mentions of the bot (`app_mention`);
   - a reply inside a thread in a public channel, private channel or group DM (`mpim`) **only if this bot is @mentioned somewhere in that thread**. The Worker answers Slack right away and checks the thread in the background with `conversations.replies` (needs the `SLACK_BOT_TOKEN_<B>` secret and `SLACK_BOT_USER_ID_<B>`). If the check can't run, the reply is not forwarded.
   - `reaction_added`: every emoji reaction a person adds to a message in any DM, channel or group DM the bot is in. The bot's own reactions are skipped.

   Plain top-level messages in channels and group DMs are not forwarded. When a message is both an `app_mention` and a `message`, only the `app_mention` copy is forwarded. Agent experience events (`assistant_thread_started`, `assistant_thread_context_changed`, `app_home_opened`, `agent_session_stopped`) are acknowledged with 200 but never forwarded, so they don't wake the routine. Messages with attached files (for example Slack voice clips) get a note per file appended to `text`, plus a `files` list. Subscribe the Slack app to `app_mention`, `message.channels`, `message.groups`, `message.im`, `message.mpim` and `reaction_added`.
3. **Grok Bot routine webhook.** The Worker POSTs the compact payload with `X-Relay-Signature: t=<unix>,v1=<hex>` where `v1 = HMAC-SHA256(key, "<t>.<body>")`. The key is the routine's sender key.
4. **Local relay (`relay/relay.py`, optional but needed for replies).** A localhost-only HTTP API (`/post`, `/upload`, `/history`, `/channels`, `/health`, `/react`, `/status`, `/post_as_admin`). The bot posts replies with `POST http://127.0.0.1:8787/post`; the relay adds the Slack bot token. It can also receive events itself over Socket Mode, with catch-up of messages missed while disconnected, thread tracking and once-only forwarding.
5. **Poller fallback (`relay/worker_poller.py`, optional).** Instead of Socket Mode, the relay can pull events from a queue Worker (`POST /queue/poll`, then `/queue/ack`). The queue Worker is not part of this repo (only the stateless forwarder is), so treat the poller as a reference for that protocol.

Event payload sent to the routine:

```json
{
  "bot": "bot-one",
  "event_type": "message",
  "channel": "CXXXXXXXXX",
  "channel_name": null,
  "user_id": "UXXXXXXXXX",
  "user_display_name": null,
  "text": "hello",
  "ts": "1733440000.000100",
  "thread_ts": null
}
```

A voice note (or other file-only message) arrives with a note in `text` and a `files` list:

```json
{
  "bot": "bot-one",
  "event_type": "message",
  "channel": "DXXXXXXXXX",
  "text": "[voice note file FXXXXXXXXX audio_message.m4a]",
  "ts": "1733440000.000200",
  "thread_ts": null,
  "files": [
    { "id": "FXXXXXXXXX", "name": "audio_message.m4a", "mimetype": "audio/mp4", "filetype": "m4a", "kind": "voice_note", "duration_ms": 41920 }
  ]
}
```

A reaction:

```json
{
  "bot": "bot-one",
  "event_type": "reaction_added",
  "channel": "CXXXXXXXXX",
  "user_id": "UXXXXXXXXX",
  "text": ":eyes:",
  "ts": "1733440000.000100",
  "thread_ts": null,
  "reaction": "eyes",
  "event_ts": "1733440005.000300",
  "item_user": "UBOTXXXXXX"
}
```

`ts` is the message that was reacted to; `event_ts` is when the reaction was added; `user_id` is who reacted; `item_user` is who wrote the message.

## Repository layout

```
worker/                      Cloudflare Worker (events forwarder), tests, wrangler.toml.example
relay/relay.py               local relay: Slack Web API proxy + optional Socket Mode
relay/worker_poller.py       queue poller fallback
relay/run_relay.sh           start/stop/status
relay/watch_relay*.sh        watchdog (restarts the relay if it is down or wedged)
relay/bots.example.json      per-bot configuration template
relay/.env.example           token environment template
relay/manifests/             Slack app manifest template
relay/test_*.py              relay tests
relay/tools/                 small helpers: read threads/history/files, download voice notes, back-off delivery test
```

## Setup

### 1. Create a Grok Bot routine per bot

Give each routine a webhook trigger (`{ "type": "webhook" }`). Copy its **POST to** URL and its sender **key**. Treat both as secrets.

### 2. Create a Slack app per bot

Create the app from `relay/manifests/manifest.example.yaml`. Install it to your workspace and note the **signing secret** (Basic Information) and the **bot token** (`xoxb-...`). For Socket Mode also create an app-level token (`xapp-...`, scope `connections:write`).

### 3. Deploy the Worker

```bash
cd worker
npm install
npm test
cp wrangler.toml.example wrangler.toml
# For a bot named bot-one, the secret suffix is BOT_ONE (upper-case, non-alphanumerics become "_"):
npx wrangler secret put SLACK_SIGNING_SECRET_BOT_ONE
npx wrangler secret put ROUTINE_WEBHOOK_URL_BOT_ONE
npx wrangler secret put ROUTINE_WEBHOOK_KEY_BOT_ONE
npx wrangler secret put SLACK_BOT_TOKEN_BOT_ONE   # only for the thread-mention check
npx wrangler deploy
```

Enter secret values on stdin when prompted; do not put them on the command line or in files you commit. In the Slack app, set **Event Subscriptions -> Request URL** to `https://<worker>.<your-subdomain>.workers.dev/slack/bot-one`. Slack sends a `url_verification` request and the Worker answers it; wait for **Verified**. Subscribe to bot events `app_mention`, `message.im`, `message.channels`, `message.groups`, `message.mpim` and `reaction_added` (`reaction_added` also needs the `reactions:read` bot scope).

A request to `/slack/<bot>` for a bot with no configured signing secret returns 404, a bad signature returns 401.

### 4. Run the local relay (for replies)

```bash
cd relay
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
cp bots.example.json bots.json     # edit bot names and env var names
cp .env.example .env               # fill in tokens (git-ignored)
mkdir -p secrets                   # webhook URL and key files named in bots.json
./run_relay.sh start
curl -sS http://127.0.0.1:8787/health
```

Post a reply (the relay supplies the token):

```bash
curl -sS -X POST http://127.0.0.1:8787/post \
  -H 'Content-Type: application/json' \
  -d '{"bot":"bot-one","channel":"<channel-or-DM-id>","text":"Hello"}'
```

Add `"thread_ts":"<ts>"` to reply in a thread. File uploads (`POST /upload`) are limited to the directories in `SLACK_RELAY_UPLOAD_ROOTS` (default: the relay folder) and need the `files:write` scope.

### Reactions, the working line and voice notes

Add or remove a reaction as the bot (`POST /react`, needs `reactions:write`; `already_reacted` / `no_reaction` count as ok). A common pattern is :eyes: when a message is picked up and removing it when the reply is posted.

```bash
curl -sS -X POST http://127.0.0.1:8787/react -H 'Content-Type: application/json' \
  -d '{"bot":"bot-one","channel":"<channel-or-DM-id>","ts":"1733440000.000100","name":"eyes","remove":false}'
```

Show the grey "<bot> is working…" line (Agent experience) on the user's message (`POST /status`). The relay calls `assistant.threads.setStatus` with the bot token (needs `assistant:write`) and, if that fails and `method` is `auto` (the default), falls back to `agents.sessions.setStatus` (`processing` to show, `active` to clear). `thread_ts` is the user's message ts; `ts` is accepted as an alias. Slack applies the status to a thread, so a reply's ts is rejected (`invalid_thread_ts`). The relay therefore looks the message up (`conversations.replies`, falling back to `conversations.history`) and always sends the thread's first message ts: a reply resolves to its `thread_ts`, a top-level message keeps its own ts. Lookups are cached for 10 minutes per message; if the lookup fails, the given ts is sent unchanged. The response reports `requested_ts` and `root_resolution` (`reply_resolved_to_root`, `top_level`, `cache`, `lookup_failed` or `disabled`). `resolve_root: false` skips the lookup. `clear: true` or `status: ""` clears the line. Slack clears the status by itself after about two minutes, so re-send it for long work.

```bash
curl -sS -X POST http://127.0.0.1:8787/status -H 'Content-Type: application/json' \
  -d '{"bot":"bot-one","channel":"<DM-id>","thread_ts":"1733440000.000100"}'
curl -sS -X POST http://127.0.0.1:8787/status -H 'Content-Type: application/json' \
  -d '{"bot":"bot-one","channel":"<DM-id>","thread_ts":"1733440000.000100","clear":true}'
```

Post as a human workspace admin (`POST /post_as_admin`), for example to test that a bot answers. It uses a user token stored in `secrets/admin_user.token` (chmod 600, git-ignored) and returns 503 if the file is missing. Give `channel`, or `to_bot` (a `bots.json` name) to post in the admin's DM with that bot.

```bash
curl -sS -X POST http://127.0.0.1:8787/post_as_admin -H 'Content-Type: application/json' \
  -d '{"to_bot":"bot-one","text":"ping"}'
```

Voice notes: the event carries a `[voice note file …]` note and a `files` list (see above). Helpers in `relay/tools/` read them (bot scope `files:read`):

- `python3 tools/slack_read.py thread <channel> <thread_ts>` and `... history <channel>` print messages.
- `python3 tools/slack_read.py files <channel> <thread_ts> <message_ts>` prints file details and Slack's own transcription of a clip, if there is one.
- `python3 tools/transcribe_voice_note.py <channel> <message_ts> [out.m4a]` downloads the audio so you can transcribe it with a speech-to-text tool.
- `python3 tools/backoff_test.py` is a delivery test: the admin DMs the bot "ping", and the script waits up to 6 minutes for "pong <id>" and records whether :eyes: appeared. One row per run goes to `backoff_log.csv` (git-ignored).

The helpers read the bot token from the relay's `.env` and never print it.

If you use the Worker for events, leave the relay's Socket Mode tokens unset for that bot (or turn Socket Mode off in the app) so events are not delivered twice. `SLACK_RELAY_EVENT_SOURCE` and `SLACK_RELAY_WORKER_BOTS` choose the event source per bot; see `.env.example`.

### 5. Tests

```bash
cd worker && npm test
cd relay && python3 -m unittest discover -p 'test_*.py'
```

## Security notes

- Never commit `.env`, `secrets/`, `bots.json` (it can contain webhook URLs), `wrangler.toml`, or any `events-*`, `forwarded-*`, `threads-*` or `last-seen-*` files. The included `.gitignore` excludes them.
- The routine webhook URL and key, the Slack signing secret and the Slack tokens are all credentials. Store the Worker's copies with `wrangler secret put` only.
- The Worker rejects requests with a stale timestamp (over five minutes), a wrong signature, or no configured bot. It never logs bodies, only ids, status and message timestamps.
- The relay binds to `127.0.0.1` and has no authentication of its own. Anyone who can reach that port can post as your bots. Do not expose it, and run it on a machine you trust.
- Rotate any credential that has ever appeared in a log, chat or commit.
- Event text is untrusted user input and is handed to an AI agent. Scope your bots' permissions accordingly.

## License

MIT, see [LICENSE](LICENSE).

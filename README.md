# grok-bot-slack

Connect Slack to Grok Bot routines. A Slack message that mentions your bot (or DMs it) becomes a signed webhook call that wakes a Grok Bot routine, and the bot replies through a small local relay that holds your Slack tokens so the bot never sees them.

This project is deliberately coupled to the public webhook URLs that Grok Bot routines expose. You paste a routine's "POST to" URL and sender key into configuration, and everything else is generic Slack plumbing.

> Status: v1, extracted from a working setup. Names, IDs and domains have been replaced with placeholders. Read the security notes before deploying.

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

1. **Slack Events API.** Slack sends `app_mention` and `message.im` events to `https://<your-worker>/slack/<bot>`, one URL per Slack app.
2. **Cloudflare Worker (`worker/`).** Stateless. It verifies Slack's `v0` HMAC-SHA256 signature (`v0:<timestamp>:<body>`, five-minute window, constant-time compare), answers `url_verification` challenges, drops Slack retries, own-bot messages, edits and `bot_message` events, and forwards a compact JSON payload.
3. **Grok Bot routine webhook.** The Worker POSTs the compact payload with `X-Relay-Signature: t=<unix>,v1=<hex>` where `v1 = HMAC-SHA256(key, "<t>.<body>")`. The key is the routine's sender key.
4. **Local relay (`relay/relay.py`, optional but needed for replies).** A localhost-only HTTP API (`/post`, `/upload`, `/history`, `/channels`, `/health`). The bot posts replies with `POST http://127.0.0.1:8787/post`; the relay adds the Slack bot token. It can also receive events itself over Socket Mode, with catch-up of messages missed while disconnected, thread tracking and once-only forwarding.
5. **Poller fallback (`relay/worker_poller.py`, optional).** Instead of Socket Mode, the relay can pull events from a queue Worker (`POST /queue/poll`, then `/queue/ack`). The queue Worker is not part of this repo (v1 ships only the stateless forwarder), so treat the poller as a reference for that protocol.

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
npx wrangler deploy
```

Enter secret values on stdin when prompted; do not put them on the command line or in files you commit. In the Slack app, set **Event Subscriptions -> Request URL** to `https://<worker>.<your-subdomain>.workers.dev/slack/bot-one`. Slack sends a `url_verification` request and the Worker answers it; wait for **Verified**. Subscribe to bot events `app_mention` and `message.im`.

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

If you use the Worker for events, leave the relay's Socket Mode tokens unset for that bot (or turn Socket Mode off in the app) so events are not delivered twice. `SLACK_RELAY_EVENT_SOURCE` and `SLACK_RELAY_WORKER_BOTS` choose the event source per bot; see `.env.example`.

### 5. Tests

```bash
cd worker && npm test
cd relay && python3 -m unittest discover -p 'test_*.py'
```

## Security notes

- Never commit `.env`, `secrets/`, `bots.json` (it can contain webhook URLs), `wrangler.toml`, or any `events-*`, `forwarded-*`, `threads-*` or `last-seen-*` files. The included `.gitignore` excludes them.
- The routine webhook URL and key, the Slack signing secret and the Slack tokens are all credentials. Store the Worker's copies with `wrangler secret put` only.
- The Worker rejects requests with a stale timestamp (over five minutes), a wrong signature, or no configured bot. It never logs bodies, only status and message timestamps.
- The relay binds to `127.0.0.1` and has no authentication of its own. Anyone who can reach that port can post as your bots. Do not expose it, and run it on a machine you trust.
- Rotate any credential that has ever appeared in a log, chat or commit.
- Event text is untrusted user input and is handed to an AI agent. Scope your bots' permissions accordingly.

## Roadmap

- **v2: Slack reactions.** Bots add emoji reactions (for example 👀 when a message is picked up and ✅ when it's done), and reaction events get forwarded too.

## License

MIT, see [LICENSE](LICENSE).

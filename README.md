# grok-bot-slack

Connect Slack to a Grok Bot routine. A DM or @mention of your Slack app wakes the routine, and the bot replies through a small local relay that keeps the Slack tokens.

```
Slack -> Cloudflare Worker (worker/) -> Grok Bot routine webhook
Grok Bot -> local relay (relay/, 127.0.0.1:8787) -> Slack
```

- **Worker** checks Slack's signature and forwards DMs, @mentions, replies in threads where the bot was mentioned, and reactions as a small signed JSON payload.
- **Relay** lets the bot post (`/post`), react (`/react`), show the grey "is working…" line (`/status`) and read history, without ever seeing a token.

## Setup

1. **Routine:** give a Grok Bot routine a webhook trigger and copy its POST URL and key.
2. **Slack app:** create it from `relay/manifests/manifest.example.yaml`, install it, and note the signing secret and bot token.

   The example manifest turns on Slack's **Agent messaging experience** (`features.agent_view`). Subscribe to
   `app_home_opened` instead of `assistant_thread_started`: in agent mode, `app_home_opened` with `tab` = `"messages"`
   tells you a user opened a DM with the app. The Worker acknowledges both events and does not forward them.
   Switching an app from `assistant_view` to `agent_view` cannot be undone.
3. **Worker:**
   ```bash
   cd worker && npm install && cp wrangler.toml.example wrangler.toml
   npx wrangler secret put SLACK_SIGNING_SECRET_BOT_ONE
   npx wrangler secret put ROUTINE_WEBHOOK_URL_BOT_ONE
   npx wrangler secret put ROUTINE_WEBHOOK_KEY_BOT_ONE
   npx wrangler secret put SLACK_BOT_TOKEN_BOT_ONE
   npx wrangler deploy
   ```
   Point the Slack app's Event Subscriptions URL at `https://<worker>/slack/bot-one`.

   **Renamed bot:** to keep an old Request URL working after a rename, set the plain Worker var
   `SLACK_BOT_ALIASES` to comma-separated `old=new` pairs (for example `bot-old=bot-one`). `/slack/bot-old`
   then uses bot-one's secrets and forwards with `"bot":"bot-one"`.
4. **Relay:**
   ```bash
   cd relay && python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
   cp bots.example.json bots.json && cp .env.example .env   # fill these in
   ./run_relay.sh start
   ```

## Use

```bash
curl -X POST http://127.0.0.1:8787/post -H 'Content-Type: application/json' \
  -d '{"bot":"bot-one","channel":"<id>","text":"Hello"}'
```

Add `"thread_ts"` to reply in a thread. `/status` takes the same `bot`, `channel` and `thread_ts`, plus `"clear":true` to remove it.

`/post` also accepts optional `"blocks"` (Slack Block Kit) and `"attachments"` lists, forwarded as-is to `chat.postMessage`. Keep `"text"` as the notification/accessibility fallback. Non-list `blocks` or `attachments` return HTTP 400.

## Tests

```bash
cd worker && npm test
cd relay && python3 -m unittest discover -p 'test_*.py'
```

Keep the relay on localhost: it has no login of its own.

MIT licence.

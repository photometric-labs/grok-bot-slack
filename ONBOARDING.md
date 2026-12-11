# Onboarding a new bot to Slack

Do these in order. Keep tokens, signing secrets and webhook URLs/keys in local files or Worker
secrets only; never commit or paste them in chat.

1. **Slack app.** Create it at api.slack.com/apps from `relay/manifests/manifest-template.yaml`
   (replace `<BOT_NAME>`, `<BOT_SLUG>`, `<FORWARDER_URL>`). Install it to the workspace. Check
   **Event Subscriptions** is on, the Request URL is `<FORWARDER_URL>/slack/<BOT_SLUG>` and shows
   *Verified*, and Socket Mode is off. Note the signing secret and the bot token (`xoxb-`).
   Invite the bot to the channels it should hear.

2. **Relay and forwarder entries.**
   - Relay: add a block for `<BOT_SLUG>` to `relay/bots.json` (copy from `bots.example.json`) and
     put its bot token in `relay/.env` as that block's `bot_token_env`. Restart: `./run_relay.sh stop` then `./run_relay.sh start`.
   - Forwarder: set the per-bot secrets, then redeploy:
     ```bash
     cd worker
     npx wrangler secret put SLACK_SIGNING_SECRET_<BOT_SLUG_UPPER>
     npx wrangler secret put SLACK_BOT_TOKEN_<BOT_SLUG_UPPER>
     ```

3. **Routine.** Create a Grok Bot routine with a webhook trigger and paste
   `routines/slack-routine-prompt-template.md` with the placeholders filled in. Register the
   routine's webhook URL and key on the forwarder:
   ```bash
   npx wrangler secret put ROUTINE_WEBHOOK_URL_<BOT_SLUG_UPPER>
   npx wrangler secret put ROUTINE_WEBHOOK_KEY_<BOT_SLUG_UPPER>
   npx wrangler deploy
   ```

4. **Reply policy.** Make sure the bot's own rules allow it to reply in Slack directly. A routine
   that only reports to its owner will receive messages and stay silent.

5. **Smoke test.** Send the bot a DM, then @mention it inside a channel thread. Each time check:
   the grey "is working..." line appears, the bot reads the thread/DM, one reply is posted (in the
   DM itself, or in the thread for a channel), and the working line clears. If nothing arrives,
   check the Worker's logs (`npx wrangler tail`) for the route and the webhook status.

import test from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import worker from "../src/index.js";

const SECRET = "test-signing-secret";
const KEY = "test-routine-key";
const URL_ = "https://routine.example/hook";
const env = { SLACK_SIGNING_SECRET_BOT_ONE: SECRET, ROUTINE_WEBHOOK_URL_BOT_ONE: URL_, ROUTINE_WEBHOOK_KEY_BOT_ONE: KEY };

function signed(body, { ts = Math.floor(Date.now() / 1000), secret = SECRET, retry } = {}) {
  const sig = "v0=" + createHmac("sha256", secret).update(`v0:${ts}:${body}`).digest("hex");
  const headers = { "x-slack-request-timestamp": String(ts), "x-slack-signature": sig, "content-type": "application/json" };
  if (retry) headers["x-slack-retry-num"] = "1";
  return new Request("https://w.example/slack/bot-one", { method: "POST", headers, body });
}
function run(req, e = env) {
  const waits = [];
  return worker.fetch(req, e, { waitUntil: (p) => waits.push(p) }).then(async (r) => { await Promise.all(waits); return r; });
}
const mention = { type: "event_callback", authorizations: [{ user_id: "UBOT" }], event: { type: "app_mention", user: "UH", channel: "C1", ts: "1.1", text: "<@UBOT> hi" } };

test("bad signature -> 401", async () => {
  assert.equal((await run(signed(JSON.stringify(mention), { secret: "nope" }))).status, 401);
});
test("old timestamp -> 401", async () => {
  assert.equal((await run(signed(JSON.stringify(mention), { ts: Math.floor(Date.now() / 1000) - 400 }))).status, 401);
});
test("url_verification echoes challenge", async () => {
  const r = await run(signed(JSON.stringify({ type: "url_verification", challenge: "abc123" })));
  assert.equal(r.status, 200); assert.equal(await r.text(), "abc123");
});
test("unknown bot -> 404", async () => {
  const r = await worker.fetch(new Request("https://w.example/slack/other", { method: "POST", body: "{}" }), env, {});
  assert.equal(r.status, 404);
});
function withFetch(fn) {
  const calls = []; const orig = globalThis.fetch;
  globalThis.fetch = async (u, init) => { calls.push({ u, init }); return new Response("ok", { status: 200 }); };
  return fn(calls).finally(() => { globalThis.fetch = orig; });
}
test("app_mention forwarded with relay HMAC format", () => withFetch(async (calls) => {
  const r = await run(signed(JSON.stringify(mention)));
  assert.equal(r.status, 200); assert.equal(calls.length, 1);
  const { u, init } = calls[0]; assert.equal(u, URL_);
  const m = init.headers["X-Relay-Signature"].match(/^t=(\d+),v1=([0-9a-f]{64})$/); assert.ok(m);
  assert.equal(m[2], createHmac("sha256", KEY).update(`${m[1]}.${init.body}`).digest("hex"));
  const p = JSON.parse(init.body);
  assert.deepEqual(Object.keys(p), ["bot","event_type","channel","channel_name","user_id","user_display_name","text","ts","thread_ts"]);
  assert.equal(p.bot, "bot-one");
}));
test("retry dropped", () => withFetch(async (calls) => {
  assert.equal((await run(signed(JSON.stringify(mention), { retry: true }))).status, 200); assert.equal(calls.length, 0);
}));
test("own message, channel message, bot_message subtype skipped; DM forwarded", () => withFetch(async (calls) => {
  const ev = (o) => ({ type: "event_callback", authorizations: [{ user_id: "UBOT" }], event: { type: "message", channel: "C1", ts: "2.2", text: "x", user: "UH", ...o } });
  for (const e of [ev({ user: "UBOT", channel: "D1" }), ev({}), ev({ subtype: "bot_message", channel: "D1" }), ev({ subtype: "message_changed", channel: "D1" })])
    await run(signed(JSON.stringify(e)));
  assert.equal(calls.length, 0);
  await run(signed(JSON.stringify(ev({ channel: "D1", channel_type: "im" }))));
  assert.equal(calls.length, 1);
}));

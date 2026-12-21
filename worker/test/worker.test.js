import test from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import worker, { parseAliases, resolveBot } from "../src/index.js";

const SECRET = "test-signing-secret";
const KEY = "test-routine-key";
const URL_ = "https://routine.example/hook";
const env = {
  SLACK_SIGNING_SECRET_BOT_ONE: SECRET, ROUTINE_WEBHOOK_URL_BOT_ONE: URL_, ROUTINE_WEBHOOK_KEY_BOT_ONE: KEY,
  SLACK_SIGNING_SECRET_BOT_TWO: SECRET, ROUTINE_WEBHOOK_URL_BOT_TWO: URL_, ROUTINE_WEBHOOK_KEY_BOT_TWO: KEY,
  SLACK_BOT_ID_BOT_ONE: "BBOT", SLACK_APP_ID_BOT_ONE: "AAPP",
  SLACK_BOT_TOKEN_BOT_ONE: "xoxb-test-bot-one", SLACK_BOT_TOKEN_BOT_TWO: "xoxb-test-bot-two",
  SLACK_BOT_USER_ID_BOT_TWO: "UBTWO",
};

function signed(body, { ts = Math.floor(Date.now() / 1000), secret = SECRET, retry, path = "/slack/bot-one" } = {}) {
  const sig = "v0=" + createHmac("sha256", secret).update(`v0:${ts}:${body}`).digest("hex");
  const headers = { "x-slack-request-timestamp": String(ts), "x-slack-signature": sig, "content-type": "application/json" };
  if (retry) headers["x-slack-retry-num"] = "1";
  return new Request("https://w.example" + path, { method: "POST", headers, body });
}
function run(req, e = env) {
  const waits = [];
  return worker.fetch(req, e, { waitUntil: (p) => waits.push(p) }).then(async (r) => { await Promise.all(waits); return r; });
}
// threads: map "channel|root" -> array of message texts or message objects (Slack conversations.replies mock)
function threadMessage(entry, i) {
  if (entry && typeof entry === "object") return { ts: `${i}.0`, text: "", ...entry };
  return { ts: `${i}.0`, text: entry };
}
function withFetch(fn, threads = {}) {
  const calls = []; const slackCalls = []; const orig = globalThis.fetch;
  globalThis.fetch = async (u, init) => {
    const url = String(u);
    if (url.startsWith("https://slack.com/api/conversations.replies")) {
      const q = new URL(url).searchParams; slackCalls.push(q.get("channel") + "|" + q.get("ts"));
      const texts = threads[q.get("channel") + "|" + q.get("ts")];
      if (texts === "error") return Response.json({ ok: false, error: "thread_not_found" });
      return Response.json({ ok: true, messages: (texts || []).map(threadMessage) });
    }
    calls.push({ u: url, init }); return new Response("ok", { status: 200 });
  };
  return fn(calls, slackCalls).finally(() => { globalThis.fetch = orig; });
}
const auth = [{ user_id: "UBOT" }];
const cb = (event, a = auth) => ({ type: "event_callback", authorizations: a, event });
const msg = (o) => cb({ type: "message", channel: "C1", ts: "2.2", text: "x", user: "UH", channel_type: "channel", ...o });
const sent = (calls) => calls.map((c) => JSON.parse(c.init.body));
async function count(events, e = env, opts = {}) {
  let n = 0;
  await withFetch(async (calls) => { for (const ev of events) await run(signed(JSON.stringify(ev), opts), e); n = calls.length; });
  return n;
}

test("bad signature -> 401", async () => {
  assert.equal((await run(signed(JSON.stringify(msg({})), { secret: "nope" }))).status, 401);
});
test("old timestamp -> 401", async () => {
  assert.equal((await run(signed(JSON.stringify(msg({})), { ts: Math.floor(Date.now() / 1000) - 400 }))).status, 401);
});
test("url_verification echoes challenge", async () => {
  const r = await run(signed(JSON.stringify({ type: "url_verification", challenge: "abc123" })));
  assert.equal(r.status, 200); assert.equal(await r.text(), "abc123");
});
test("unknown bot -> 404", async () => {
  const r = await worker.fetch(new Request("https://w.example/slack/other", { method: "POST", body: "{}" }), env, {});
  assert.equal(r.status, 404);
});
test("app_mention forwarded with relay HMAC format and unchanged payload shape", () => withFetch(async (calls) => {
  const r = await run(signed(JSON.stringify(cb({ type: "app_mention", user: "UH", channel: "C1", ts: "1.1", text: "<@UBOT> hi" }))));
  assert.equal(r.status, 200); assert.equal(calls.length, 1);
  const { u, init } = calls[0]; assert.equal(u, URL_);
  const m = init.headers["X-Relay-Signature"].match(/^t=(\d+),v1=([0-9a-f]{64})$/); assert.ok(m);
  assert.equal(m[2], createHmac("sha256", KEY).update(`${m[1]}.${init.body}`).digest("hex"));
  const p = JSON.parse(init.body);
  assert.deepEqual(Object.keys(p), ["bot","event_type","channel","channel_name","user_id","user_display_name","text","ts","thread_ts"]);
  assert.equal(p.bot, "bot-one");
}));
test("Slack retry dropped", async () => {
  assert.equal(await count([msg({ channel: "D1", channel_type: "im" })], env, { retry: true }), 0);
});

test("DM (channel_type im) always forwarded, top-level or thread", async () => {
  assert.equal(await count([msg({ channel: "D1", channel_type: "im" }), msg({ channel: "D1", channel_type: "im", ts: "3.3", thread_ts: "3.0" })]), 2);
});

test("channel thread reply (no mention in the reply) forwarded only if the bot is @mentioned somewhere in the thread", () => withFetch(async (calls, slackCalls) => {
  await run(signed(JSON.stringify(msg({ channel: "C1", channel_type: "channel", ts: "102.3", thread_ts: "100.1", text: "follow-up" }))));
  await run(signed(JSON.stringify(msg({ channel: "G1", channel_type: "group", ts: "202.3", thread_ts: "200.1", text: "private follow-up" }))));
  await run(signed(JSON.stringify(msg({ channel: "C3", channel_type: "channel", ts: "302.3", thread_ts: "300.1", text: "other bots' thread" }))));
  assert.deepEqual(sent(calls).map((p) => [p.ts, p.thread_ts]), [["102.3", "100.1"], ["202.3", "200.1"]]);
  assert.deepEqual(slackCalls, ["C1|100.1", "G1|200.1", "C3|300.1"]);
}, { "C1|100.1": ["<@UBOT> news?", "answer"], "G1|200.1": ["root", "earlier reply <@UBOT|Bot One>"], "C3|300.1": ["<@UBTWO> hi", "reply"] }));

test("plain top-level channel message not forwarded; root with thread_ts == ts not forwarded", async () => {
  assert.equal(await count([msg({}), msg({ ts: "5.5", thread_ts: "5.5", reply_count: 2 })]), 0);
});

test("group DM behaves like a channel: thread reply only if bot mentioned in thread, top-level not, mention via app_mention", async () => {
  const threads = { "G9|9.1": ["<@UBOT> question", "reply"] , "G8|8.1": ["no bots here"] };
  let n = 0;
  await withFetch(async (calls) => { await run(signed(JSON.stringify(msg({ channel: "G9", channel_type: "mpim" })))); n = calls.length; }, threads);
  assert.equal(n, 0);
  await withFetch(async (calls) => { await run(signed(JSON.stringify(msg({ channel: "G9", channel_type: "mpim", ts: "9.2", thread_ts: "9.1" })))); n = calls.length; }, threads);
  assert.equal(n, 1);
  await withFetch(async (calls) => { await run(signed(JSON.stringify(msg({ channel: "G8", channel_type: "mpim", ts: "8.2", thread_ts: "8.1" })))); n = calls.length; }, threads);
  assert.equal(n, 0);
  await withFetch(async (calls) => {
    await run(signed(JSON.stringify(msg({ channel: "G9", channel_type: "mpim", text: "<@UBOT> hi" }))));
    await run(signed(JSON.stringify(cb({ type: "app_mention", user: "UH", channel: "G9", channel_type: "mpim", ts: "2.2", text: "<@UBOT> hi" }))));
    n = calls.length;
  }, threads);
  assert.equal(n, 1);
});

test("thread reply that @mentions the bot forwarded once (app_mention copy only)", () => withFetch(async (calls) => {
  await run(signed(JSON.stringify(msg({ ts: "601.0", thread_ts: "600.0", text: "<@UBOT> ping" }))));
  await run(signed(JSON.stringify(cb({ type: "app_mention", user: "UH", channel: "C1", ts: "601.0", thread_ts: "600.0", text: "<@UBOT> ping" }))));
  assert.equal(calls.length, 1);
}));

test("own messages skipped by user, bot_id or app_id, even in DMs and threads", async () => {
  assert.equal(await count([
    msg({ user: "UBOT", channel: "D1", channel_type: "im" }),
    msg({ user: undefined, bot_id: "BBOT", ts: "7.2", thread_ts: "7.1" }),
    msg({ user: undefined, app_id: "AAPP", ts: "7.3", thread_ts: "7.1" }),
  ]), 0);
});

test("another bot's thread reply is forwarded only if this bot is mentioned in the thread", async () => {
  let n = 0;
  await withFetch(async (calls) => { await run(signed(JSON.stringify(msg({ user: "UOTHER", bot_id: "BOTHER", subtype: "bot_message", ts: "8.2", thread_ts: "8.1" })))); n = calls.length; }, { "C1|8.1": ["<@UBOT> please check"] });
  assert.equal(n, 1);
  await withFetch(async (calls) => { await run(signed(JSON.stringify(msg({ user: "UOTHER", bot_id: "BOTHER", subtype: "bot_message", ts: "8.3", thread_ts: "8.1" })))); n = calls.length; }, { "C1|8.1": ["please check"] });
  assert.equal(n, 0);
});

test("edit and delete subtypes skipped in DMs and threads", async () => {
  assert.equal(await count([
    msg({ subtype: "message_changed", channel: "D1", channel_type: "im" }),
    msg({ subtype: "message_deleted", ts: "4.2", thread_ts: "4.1" }),
    msg({ subtype: "channel_join" }),
  ]), 0);
});

test("thread reply skipped when the Slack thread lookup fails (no guessing)", () => withFetch(async (calls) => {
  await run(signed(JSON.stringify(msg({ ts: "12.2", thread_ts: "12.1" }))));
  assert.equal(calls.length, 0);
}, { "C1|12.1": "error" }));

test("same rules on the Bot Two path: Bot Two gets a thread reply only if Bot Two is mentioned in that thread", () => withFetch(async (calls) => {
  const botTwo = [{ user_id: "UBTWO" }];
  const o = { path: "/slack/bot-two" };
  await run(signed(JSON.stringify(cb({ type: "message", channel: "C1", channel_type: "channel", ts: "11.2", thread_ts: "11.1", user: "UH", text: "x" }, botTwo)), o));
  await run(signed(JSON.stringify(cb({ type: "message", channel: "C2", channel_type: "channel", ts: "21.2", thread_ts: "21.1", user: "UH", text: "x" }, botTwo)), o));
  await run(signed(JSON.stringify(cb({ type: "message", channel: "C1", channel_type: "channel", ts: "12.0", user: "UH", text: "top" }, botTwo)), o));
  await run(signed(JSON.stringify(cb({ type: "message", channel: "D5", channel_type: "im", ts: "13.0", user: "UH", text: "dm" }, botTwo)), o));
  assert.deepEqual(sent(calls).map((p) => [p.bot, p.ts]), [["bot-two", "21.2"], ["bot-two", "13.0"]]);
}, { "C1|11.1": ["<@UBOT> bot-one thread"], "C2|21.1": ["<@UBTWO> bot-two thread"] }));

// --- Admin user posting with this app's user token (backoff test, 7 Dec 2026) ---
const envCfg = { ...env, SLACK_BOT_USER_ID_BOT_ONE: "UBOT" };
const adminAuth = [{ user_id: "UBOT", is_bot: true }, { user_id: "UADMIN", is_bot: false }];

test("human DM posted with this app's user token (carries app bot_id/app_id) is forwarded", async () => {
  const e = msg({ channel: "D9", channel_type: "im", user: "UADMIN", bot_id: "BUSERTOKEN", app_id: "AAPP", text: "backoff-test ping" });
  e.authorizations = adminAuth;
  assert.equal(await count([e], envCfg), 1);
});

test("human DM is forwarded even if the admin user is listed in authorizations/authed_users without is_bot", async () => {
  const e = msg({ channel: "D9", channel_type: "im", user: "UADMIN", text: "hi" });
  e.authorizations = [{ user_id: "UADMIN" }];
  e.authed_users = ["UADMIN"];
  assert.equal(await count([e], envCfg), 1);
});

test("bot's own replies are still skipped: by user, and by bot_id/app_id without a user", async () => {
  const own1 = msg({ channel: "D9", channel_type: "im", user: "UBOT", bot_id: "BBOT", app_id: "AAPP", subtype: "bot_message", text: "pong x" });
  own1.authorizations = adminAuth;
  const own2 = msg({ channel: "D9", channel_type: "im", user: undefined, bot_id: "BBOT", subtype: "bot_message" });
  own2.authorizations = adminAuth;
  const own3 = msg({ channel: "C1", user: "UBOT", ts: "7.5", thread_ts: "7.1" });
  own3.authorizations = adminAuth;
  assert.equal(await count([own1, own2, own3], envCfg), 0);
});

test("human channel thread reply posted with this app's user token is forwarded if the bot is mentioned in the thread", async () => {
  const e = msg({ user: "UADMIN", bot_id: "BUSERTOKEN", app_id: "AAPP", ts: "30.2", thread_ts: "30.1" });
  e.authorizations = adminAuth;
  let n = 0;
  await withFetch(async (calls) => { await run(signed(JSON.stringify(e)), envCfg); n = calls.length; }, { "C1|30.1": ["<@UBOT> look"] });
  assert.equal(n, 1);
});

test("human reply to this bot's own parent is forwarded without conversations.replies", () => withFetch(async (calls, slackCalls) => {
  await run(signed(JSON.stringify(msg({ ts: "40.2", thread_ts: "40.1", text: "follow-up", parent_user_id: "UBOT" }))), envCfg);
  assert.equal(calls.length, 1);
  assert.equal(JSON.parse(calls[0].init.body).ts, "40.2");
  assert.deepEqual(slackCalls, []);
}));

test("human user-token reply to this bot's own parent is forwarded on the fast-path", () => withFetch(async (calls, slackCalls) => {
  const e = msg({ user: "UADMIN", bot_id: "BUSERTOKEN", app_id: "AAPP", ts: "40.3", thread_ts: "40.1", text: "admin follow-up", parent_user_id: "UBOT" });
  e.authorizations = adminAuth;
  await run(signed(JSON.stringify(e)), envCfg);
  assert.equal(calls.length, 1);
  assert.deepEqual(slackCalls, []);
}));

test("human reply without parent_user_id is forwarded when the thread root was posted by this bot", async () => {
  await withFetch(async (calls, slackCalls) => {
    await run(signed(JSON.stringify(msg({ ts: "41.2", thread_ts: "41.1", text: "follow-up" }))), envCfg);
    assert.equal(calls.length, 1);
    assert.deepEqual(slackCalls, ["C1|41.1"]);
  }, { "C1|41.1": [{ user: "UBOT", text: "bot root" }, { user: "UH", text: "follow-up" }] });
  await withFetch(async (calls) => {
    await run(signed(JSON.stringify(msg({ ts: "42.2", thread_ts: "42.1", text: "follow-up" }))), envCfg);
    assert.equal(calls.length, 1);
  }, { "C1|42.1": [{ bot_id: "BBOT", app_id: "AAPP", subtype: "bot_message", text: "bot root via ids" }] });
});

test("multi-bot channel: reply to Bot A wakes Bot A only; @BotB in that thread wakes each bot once", () => withFetch(async (calls) => {
  const botTwo = [{ user_id: "UBTWO" }];
  const two = { path: "/slack/bot-two" };
  const replyA = { type: "message", channel: "C1", channel_type: "channel", ts: "50.2", thread_ts: "50.1", user: "UH", text: "thanks", parent_user_id: "UBOT" };
  await run(signed(JSON.stringify(cb(replyA))), envCfg);
  await run(signed(JSON.stringify(cb(replyA, botTwo)), two), envCfg);
  const mentionB = { channel: "C1", channel_type: "channel", ts: "50.3", thread_ts: "50.1", user: "UH", text: "<@UBTWO> please check", parent_user_id: "UBOT" };
  await run(signed(JSON.stringify(cb({ type: "message", ...mentionB }))), envCfg);
  await run(signed(JSON.stringify(cb({ type: "message", ...mentionB }, botTwo)), two), envCfg);
  await run(signed(JSON.stringify(cb({ type: "app_mention", ...mentionB }, botTwo)), two), envCfg);
  assert.deepEqual(sent(calls).map((p) => [p.bot, p.ts]), [["bot-one", "50.2"], ["bot-one", "50.3"], ["bot-two", "50.3"]]);
}, { "C1|50.1": [{ user: "UBOT", text: "bot-one root" }, { user: "UH", text: "thanks" }] }));

test("another bot replying in this bot's thread without an @mention is skipped", () => withFetch(async (calls, slackCalls) => {
  await run(signed(JSON.stringify(msg({
    user: "UOTHER", bot_id: "BOTHER", subtype: "bot_message", ts: "51.2", thread_ts: "51.1",
    text: "bot follow-up", parent_user_id: "UBOT",
  }))), envCfg);
  assert.equal(calls.length, 0);
  assert.deepEqual(slackCalls, ["C1|51.1"]);
}, { "C1|51.1": [{ user: "UBOT", text: "bot-one root" }, { user: "UOTHER", bot_id: "BOTHER", subtype: "bot_message", text: "bot follow-up" }] }));

// Real chat.postMessage bot events in this workspace: user + bot_id + app_id + bot_profile, no subtype.
const realOtherBot = (o = {}) => msg({
  user: "U0OTHERBOT", bot_id: "B0OTHERBOT", app_id: "A0OTHERAPP",
  bot_profile: { id: "B0OTHERBOT", app_id: "A0OTHERAPP", name: "Other Bot" },
  text: "bot follow-up", ...o,
});

test("real Slack bot reply (bot_id + bot_profile, no subtype) in this bot's thread is skipped", () => withFetch(async (calls, slackCalls) => {
  await run(signed(JSON.stringify(realOtherBot({ ts: "52.2", thread_ts: "52.1", parent_user_id: "UBOT" }))), envCfg);
  await run(signed(JSON.stringify(realOtherBot({ ts: "52.3", thread_ts: "52.1" }))), envCfg);
  assert.equal(calls.length, 0);
  assert.deepEqual(slackCalls, ["C1|52.1", "C1|52.1"]);
}, { "C1|52.1": [{ user: "UBOT", text: "bot-one root" }, { user: "U0OTHERBOT", bot_id: "B0OTHERBOT", app_id: "A0OTHERAPP", bot_profile: { id: "B0OTHERBOT" }, text: "bot follow-up" }] }));

// --- reaction_added (7 Dec 2026) ---
const react = (o = {}, item = {}) => cb({
  type: "reaction_added", user: "UH", reaction: "eyes", item_user: "UBOT", event_ts: "5.5",
  item: { type: "message", channel: "C1", ts: "2.2", ...item }, ...o,
});
const elEnv = { ...env, SLACK_BOT_USER_ID_BOT_ONE: "UBOT" };

test("human reaction in a channel (no mention, top-level message) is forwarded as reaction_added", () => withFetch(async (calls) => {
  await run(signed(JSON.stringify(react())), elEnv);
  assert.equal(calls.length, 1);
  const p = JSON.parse(calls[0].init.body);
  assert.deepEqual(p, {
    bot: "bot-one", event_type: "reaction_added", channel: "C1", channel_name: null,
    user_id: "UH", user_display_name: null, text: ":eyes:", ts: "2.2", thread_ts: null,
    reaction: "eyes", event_ts: "5.5", item_user: "UBOT",
  });
}));
test("human reaction in a DM is forwarded", async () => {
  assert.equal(await count([react({}, { channel: "D1" })], elEnv), 1);
});
test("human reaction posted with this app's user token (admin user in authorizations) is forwarded", async () => {
  const ev = react(); ev.authorizations = [{ user_id: "UBOT", is_bot: true }, { user_id: "UH", is_bot: false }];
  assert.equal(await count([ev], elEnv), 1);
});
test("the bot's own reaction (:eyes: add) is skipped, by configured bot user or bot authorization", async () => {
  const viaCfg = react({ user: "UBOT" });
  const viaAuth = react({ user: "UBOT" }); viaAuth.authorizations = [{ user_id: "UBOT", is_bot: true }];
  assert.equal(await count([viaCfg], elEnv), 0);
  assert.equal(await count([viaAuth], env), 0);
});
test("reaction on a file and reaction without channel/ts are skipped; reaction_removed not forwarded", async () => {
  assert.equal(await count([react({}, { type: "file", channel: undefined, ts: undefined }), react({}, { ts: undefined }), cb({ type: "reaction_removed", user: "UH", reaction: "eyes", item: { type: "message", channel: "C1", ts: "2.2" } })], elEnv), 0);
});

test("Agent experience events (assistant_thread_started, assistant_thread_context_changed, app_home_opened, agent_session_stopped) are acked 200 and not forwarded", () => withFetch(async (calls) => {
  for (const type of ["assistant_thread_started", "assistant_thread_context_changed", "app_home_opened", "agent_session_stopped"]) {
    const ev = cb({ type, user: "UH", channel: "D1", channel_id: "D1", tab: "messages", assistant_thread: { channel_id: "D1", thread_ts: "2.2" } });
    const r = await run(signed(JSON.stringify(ev)), elEnv);
    assert.equal(r.status, 200, type);
    const f = await run(signed(JSON.stringify(ev), { path: "/slack/bot-two" }), elEnv);
    assert.equal(f.status, 200, type + " bot-two");
  }
  assert.equal(calls.length, 0);
}));

const voice = { id: "F0VOICE", name: "audio_message.m4a", mimetype: "audio/mp4", filetype: "m4a", subtype: "slack_audio", duration_ms: 41920 };

test("DM voice note with empty text is forwarded with a file note and files list", () => withFetch(async (calls) => {
  const ev = msg({ channel: "D1", channel_type: "im", ts: "7.7", text: "", subtype: "file_share", files: [voice] });
  await run(signed(JSON.stringify(ev)), elEnv);
  assert.equal(calls.length, 1);
  const p = JSON.parse(calls[0].init.body);
  assert.equal(p.text, "[voice note file F0VOICE audio_message.m4a]");
  assert.deepEqual(p.files, [{ id: "F0VOICE", name: "audio_message.m4a", mimetype: "audio/mp4", filetype: "m4a", kind: "voice_note", duration_ms: 41920 }]);
}));

test("DM file with a caption keeps the caption and appends the file note", () => withFetch(async (calls) => {
  const ev = msg({ channel: "D1", channel_type: "im", ts: "7.8", text: "see drawing", subtype: "file_share", files: [{ id: "F2", name: "plan.pdf", mimetype: "application/pdf", filetype: "pdf" }] });
  await run(signed(JSON.stringify(ev)), elEnv);
  const p = JSON.parse(calls[0].init.body);
  assert.equal(p.text, "see drawing\n[file file F2 plan.pdf]");
}));

test("file_share without a files array still gets a generic note", () => withFetch(async (calls) => {
  const ev = msg({ channel: "D1", channel_type: "im", ts: "7.9", text: "", subtype: "file_share" });
  await run(signed(JSON.stringify(ev)), elEnv);
  const p = JSON.parse(calls[0].init.body);
  assert.equal(p.text, "[file attached]");
  assert.equal(p.files.length, 1);
}));

test("plain text DM payload is unchanged (no files key)", () => withFetch(async (calls) => {
  await run(signed(JSON.stringify(msg({ channel: "D1", channel_type: "im", ts: "8.1", text: "hello" }))), elEnv);
  const p = JSON.parse(calls[0].init.body);
  assert.equal(p.text, "hello");
  assert.equal("files" in p, false);
}));

test("file-only top-level channel upload is still not forwarded; channel thread reply with a file follows thread rules", () => withFetch(async (calls) => {
  const top = msg({ ts: "9.1", text: "", subtype: "file_share", files: [voice] });
  const reply = msg({ ts: "9.3", thread_ts: "9.2", text: "", subtype: "file_share", files: [voice] });
  await run(signed(JSON.stringify(top)), elEnv);
  await run(signed(JSON.stringify(reply)), elEnv);
  assert.equal(calls.length, 1);
  const p = JSON.parse(calls[0].init.body);
  assert.equal(p.ts, "9.3");
  assert.equal(p.text, "[voice note file F0VOICE audio_message.m4a]");
}, { "C1|9.2": ["<@UBOT> please check"] }));

// --- route aliases (renamed bot keeps its old Request URL) ---
const aliasEnv = { ...env, SLACK_BOT_ALIASES: "bot-old=bot-one, bad pair, x=x" };

test("parseAliases reads old=new pairs and ignores malformed or self pairs", () => {
  assert.deepEqual(parseAliases("bot-old=bot-one, bad pair, x=x"), { "bot-old": "bot-one" });
  assert.deepEqual(parseAliases(undefined), {});
  assert.equal(resolveBot("bot-old", aliasEnv), "bot-one");
  assert.equal(resolveBot("bot-two", aliasEnv), "bot-two");
  assert.equal(resolveBot("bot-old", env), "bot-old"); // no aliases configured
});

test("alias route: url_verification echoes challenge on the new route and the old alias", async () => {
  for (const path of ["/slack/bot-one", "/slack/bot-old"]) {
    const r = await run(signed(JSON.stringify({ type: "url_verification", challenge: "ch-alias" }), { path }), aliasEnv);
    assert.equal(r.status, 200);
    assert.equal(await r.text(), "ch-alias");
  }
  const r = await run(signed(JSON.stringify({ type: "url_verification", challenge: "x" }), { path: "/slack/bot-old" }), env);
  assert.equal(r.status, 404); // alias not configured
});

test("alias route: DM, mention and mentioned-thread reply forwarded as the new bot; own message skipped", () => withFetch(async (calls) => {
  const one = [{ user_id: "UBOT" }];
  for (const path of ["/slack/bot-one", "/slack/bot-old"]) {
    const o = { path };
    await run(signed(JSON.stringify(cb({ type: "message", channel: "D9", channel_type: "im", ts: "31.0", user: "UH", text: "hi" }, one)), o), aliasEnv);
    await run(signed(JSON.stringify(cb({ type: "message", channel: "D9", channel_type: "im", ts: "32.0", user: "UBOT", text: "own" }, one)), o), aliasEnv);
    await run(signed(JSON.stringify(cb({ type: "app_mention", channel: "C1", channel_type: "channel", ts: "33.0", user: "UH", text: "<@UBOT> hi" }, one)), o), aliasEnv);
    await run(signed(JSON.stringify(cb({ type: "message", channel: "C1", channel_type: "channel", ts: "34.2", thread_ts: "34.1", user: "UH", text: "x" }, one)), o), aliasEnv);
    await run(signed(JSON.stringify(cb({ type: "message", channel: "C2", channel_type: "channel", ts: "35.2", thread_ts: "35.1", user: "UH", text: "x" }, one)), o), aliasEnv);
  }
  assert.deepEqual(sent(calls).map((p) => [p.bot, p.ts]), [["bot-one", "31.0"], ["bot-one", "33.0"], ["bot-one", "35.2"], ["bot-one", "31.0"], ["bot-one", "33.0"], ["bot-one", "35.2"]]);
}, { "C1|34.1": ["no mention here"], "C2|35.1": ["<@UBOT> bot-one thread"] }));

// Stateless Slack Events API -> routine webhook forwarder. See wrangler.toml.example.
// Forwarding rules (7 Dec 2026, thread-on-own-message 21 Dec 2026):
//   - DMs (channel_type im): every message.
//   - Channels (public/private) and group DMs (mpim): @mentions (app_mention), and thread replies
//     (thread_ts differs from ts) when this bot authored the parent, already participated in the
//     thread, or is @mentioned somewhere in that thread. A human reply whose parent_user_id is this
//     bot is forwarded immediately; otherwise conversations.replies is checked (bot token secret).
//     Another bot's reply without an @mention does not auto-wake this bot (bot-to-bot loop guard).
//   - Plain top-level channel / group-DM messages: not forwarded.
//   - reaction_added: every emoji reaction a person adds to a message in any DM/channel/group DM the bot is
//     in (needs bot event reaction_added + bot scope reactions:read on the Slack app). Own reactions skipped.
// Always skipped: the bot's own messages, edit/delete and other non-message subtypes, Slack retries,
// and the message copy of an @mention (the app_mention copy is forwarded).
const MAX_AGE_S = 300;
const enc = new TextEncoder();

const toHex = (buf) => [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");

async function hmacHex(secret, msg) {
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return toHex(await crypto.subtle.sign("HMAC", key, enc.encode(msg)));
}

function safeEqual(a, b) {
  const x = enc.encode(a), y = enc.encode(b);
  let d = x.length ^ y.length;
  for (let i = 0; i < Math.max(x.length, y.length); i++) d |= (x[i] ?? 0) ^ (y[i] ?? 0);
  return d === 0;
}

// Route aliases: an old route name that now maps to a renamed bot, so Slack can keep calling the old
// Request URL after a rename. Set the plain var SLACK_BOT_ALIASES to comma-separated old=new pairs,
// e.g. "bot-old=bot-one". The alias uses the new bot's secrets and is forwarded with the new bot name.
export function parseAliases(raw) {
  const out = {};
  for (const pair of String(raw || "").split(",")) {
    const [from, to] = pair.split("=").map((x) => (x || "").trim().toLowerCase());
    if (/^[a-z0-9-]+$/.test(from) && /^[a-z0-9-]+$/.test(to || "") && from !== to) out[from] = to;
  }
  return out;
}

export function resolveBot(name, env = {}) {
  return parseAliases(env.SLACK_BOT_ALIASES)[name] || name;
}

export function envKey(bot) {
  return bot.toUpperCase().replace(/[^A-Z0-9]/g, "_");
}

export async function verifySlack(secret, request, body, nowS = Math.floor(Date.now() / 1000)) {
  const ts = request.headers.get("x-slack-request-timestamp") || "";
  const sig = request.headers.get("x-slack-signature") || "";
  if (!secret || !/^\d+$/.test(ts) || !sig.startsWith("v0=")) return false;
  if (Math.abs(nowS - Number(ts)) > MAX_AGE_S) return false;
  const expected = "v0=" + (await hmacHex(secret, `v0:${ts}:${body}`));
  return safeEqual(expected, sig);
}

const str = (v) => (typeof v === "string" && v ? v : null);
const IGNORED_EVENT_TYPES = new Set(["assistant_thread_started", "assistant_thread_context_changed", "app_home_opened", "agent_session_stopped"]);
// bot_message: posts by other bots; this bot's own posts are dropped earlier by user / bot_id / app_id.
const FORWARD_SUBTYPES = new Set(["file_share", "thread_broadcast", "bot_message"]);

// Ids that identify this bot itself. The envelope's authorizations may also list the
// human user whose USER token belongs to this app (after user scopes were added), so
// an authorization only counts as the bot when it says is_bot, unless it matches the
// configured bot user id.
function ownUserIds(envelope, ids = {}) {
  const own = [];
  if (ids.botUserId) own.push(ids.botUserId);
  for (const a of envelope.authorizations || []) {
    if (!a || !a.user_id) continue;
    // Without a configured bot user id, fall back to the legacy behaviour (trust authorizations).
    if (a.is_bot === true || a.user_id === ids.botUserId || (!ids.botUserId && a.is_bot !== false)) own.push(a.user_id);
  }
  if (Array.isArray(envelope.authed_users)) {
    if (ids.botUserId) { if (envelope.authed_users.includes(ids.botUserId)) own.push(ids.botUserId); }
    else own.push(...envelope.authed_users.filter(Boolean));
  }
  return [...new Set(own)];
}

// Own = posted by the bot itself: ev.user is the bot user, or the message carries this app's
// bot_id/app_id and has no (different) human user. A human posting with this app's user token
// carries the app's bot_id/app_id but a different ev.user, and is forwarded like any human DM.
function isOwnMessage(ev, ownUsers, ids) {
  if (ev.user && ownUsers.includes(ev.user)) return true;
  const appMatch = Boolean((ev.bot_id && ids.botId && ev.bot_id === ids.botId) || (ev.app_id && ids.appId && ev.app_id === ids.appId));
  if (!appMatch) return false;
  return !ev.user || ownUsers.includes(ev.user);
}

// Incoming thread reply from another bot (or this bot). Real chat.postMessage bot events carry
// user + bot_id + app_id + bot_profile and often omit subtype "bot_message". A human posting with
// this app's user token may carry bot_id/app_id plus a distinct human user and no bot_profile.
function isNonHumanSender(ev, ownUsers, ids = {}) {
  if (ev.subtype === "bot_message" || ev.bot_profile) return true;
  if (!ev.bot_id) return false;
  const humanUser = Boolean(ev.user && !ownUsers.includes(ev.user));
  if (!humanUser) return true;
  // Another app's ids are a bot even when Slack fills in that bot's user id.
  if (ids.appId && ev.app_id && ev.app_id !== ids.appId) return true;
  // User-token posts in this workspace use a distinct bot_id plus this app's app_id.
  if (ids.botId && ev.bot_id !== ids.botId && !(ids.appId && ev.app_id === ids.appId)) return true;
  return false;
}

// File-only messages (Slack voice clips, uploads with no caption) arrive with text "" and subtype file_share.
// Summarise the attached files so the routine knows there is a file to fetch/transcribe.
function fileSummaries(ev) {
  if (!Array.isArray(ev.files)) return [];
  return ev.files
    .filter((f) => f && typeof f === "object")
    .slice(0, 10)
    .map((f) => ({
      id: f.id || null,
      name: f.name || f.title || null,
      mimetype: f.mimetype || null,
      filetype: f.filetype || null,
      kind: isVoiceNote(f) ? "voice_note" : String(f.mimetype || "").startsWith("audio/") ? "audio" : String(f.mimetype || "").startsWith("image/") ? "image" : "file",
      ...(typeof f.duration_ms === "number" ? { duration_ms: f.duration_ms } : {}),
    }));
}

function isVoiceNote(f) {
  return f.subtype === "slack_audio" || f.media_display_type === "audio";
}

function fileNote(f) {
  const label = f.kind === "voice_note" ? "voice note" : f.kind;
  const parts = [label, f.id ? `file ${f.id}` : "attached", f.name].filter(Boolean);
  return `[${parts.join(" ")}]`;
}

// Append a note per attached file to the message text (after the caption, if any).
function withFileNote(text, files) {
  if (!files.length) return text;
  const notes = files.map(fileNote).join(" ");
  return text.trim() ? `${text}\n${notes}` : notes;
}

/** "dm" for 1:1 DMs; "channel" for public/private channels and group DMs (mpim). */
export function conversationKind(ev) {
  const ct = ev.channel_type;
  if (ct === "im") return "dm";
  if (ct === "mpim" || ct === "channel" || ct === "group") return "channel";
  return (str(ev.channel) || "").startsWith("D") ? "dm" : "channel";
}

/** Return { compact, reason }: compact payload (same shape as the local relay) or null to skip. */
export function decide(envelope, ids = {}) {
  const ev = envelope?.event;
  if (!ev || typeof ev !== "object") return { compact: null, reason: "no_event" };
  const type = ev.type;
  if (type === "reaction_added") return decideReaction(ev, ownUserIds(envelope, ids));
  // Agent experience events (8 Dec 2026): acknowledged with 200 but never forwarded, so they don't wake the routine.
  if (IGNORED_EVENT_TYPES.has(type)) return { compact: null, reason: `ignored_${type}` };
  if (type !== "app_mention" && type !== "message") return { compact: null, reason: "type" };
  const ownUsers = ownUserIds(envelope, ids);
  if (isOwnMessage(ev, ownUsers, ids)) return { compact: null, reason: "own_message" };
  if (ev.subtype && !FORWARD_SUBTYPES.has(ev.subtype)) return { compact: null, reason: `subtype_${ev.subtype}` };
  const channel = str(ev.channel);
  const ts = str(ev.ts) || str(ev.event_ts);
  if (!channel || !ts) return { compact: null, reason: "no_channel_or_ts" };
  const threadTs = str(ev.thread_ts);
  const rawText = typeof ev.text === "string" ? ev.text : "";
  let files = fileSummaries(ev);
  if (!files.length && ev.subtype === "file_share") files = [{ id: null, name: null, mimetype: null, filetype: null, kind: "file" }];
  const compact = {
    event_type: "message",
    channel,
    channel_name: null,
    user_id: ev.user || null,
    user_display_name: null,
    text: withFileNote(rawText, files),
    ts,
    thread_ts: threadTs,
  };
  if (files.length) compact.files = files;
  if (type === "app_mention") return { compact, reason: "app_mention" };
  if (conversationKind(ev) === "dm") return { compact, reason: "dm" };
  // A channel / group-DM message that @mentions the bot also arrives as app_mention; forward only that copy.
  if (ownUsers.some((u) => rawText.includes(`<@${u}>`))) return { compact: null, reason: "mention_duplicate_of_app_mention" };
  if (threadTs && threadTs !== ts) {
    const fromBot = isNonHumanSender(ev, ownUsers, ids);
    // Stateless fast-path: a human reply to this bot's own parent needs no conversations.replies call.
    if (!fromBot && ev.parent_user_id && ownUsers.includes(ev.parent_user_id)) {
      return { compact, reason: "thread_reply_own_parent" };
    }
    // Other bots keep the mention-only check so they cannot auto-wake us just by posting in our thread.
    return { compact, reason: "thread_reply", checkThread: [channel, threadTs], ownUsers, mentionsOnly: fromBot };
  }
  return { compact: null, reason: "top_level_channel_message" };
}

// reaction_added (7 Dec 2026): forward every emoji reaction
// a person adds to a message in any DM, channel or group DM this bot is in, whatever the thread.
// The bot's own reactions (the :eyes: it adds and removes) are skipped so they never wake it.
// item.type must be "message"; reactions on files are skipped. The payload keeps the message keys:
// ts = the reacted message, event_ts = when the reaction was added (unique per reaction event).
function decideReaction(ev, ownUsers) {
  if (ev.user && ownUsers.includes(ev.user)) return { compact: null, reason: "own_reaction" };
  const item = ev.item && typeof ev.item === "object" ? ev.item : {};
  if (item.type && item.type !== "message") return { compact: null, reason: "reaction_not_on_message" };
  const channel = str(item.channel);
  const ts = str(item.ts);
  if (!channel || !ts) return { compact: null, reason: "no_channel_or_ts" };
  const reaction = typeof ev.reaction === "string" ? ev.reaction : "";
  return {
    compact: {
      event_type: "reaction_added",
      channel,
      channel_name: null,
      user_id: ev.user || null,
      user_display_name: null,
      text: reaction ? `:${reaction}:` : "",
      ts,
      thread_ts: null,
      reaction,
      event_ts: str(ev.event_ts),
      item_user: ev.item_user || null,
    },
    reason: "reaction_added",
  };
}

export function classify(envelope, ids = {}) {
  return decide(envelope, ids).compact;
}

/** Does any message in the thread (root or replies) involve this bot? null = could not check.
 *  Involved = this bot authored/participated (isOwnMessage) or a message @mentions one of its user ids.
 *  mentionsOnly skips authorship so another bot's reply cannot auto-wake us without an @mention. */
export async function threadInvolvesBot(token, channel, root, ownUsers, ids = {}, fetchImpl = fetch, { mentionsOnly = false } = {}) {
  if (!token || !ownUsers?.length) return null;
  const tags = ownUsers.map((u) => `<@${u}`);
  let cursor = "";
  for (let page = 0; page < 5; page++) {
    const q = new URLSearchParams({ channel, ts: root, limit: "200" });
    if (cursor) q.set("cursor", cursor);
    const r = await fetchImpl(`https://slack.com/api/conversations.replies?${q}`, { headers: { authorization: `Bearer ${token}` } });
    const data = await r.json().catch(() => ({}));
    if (!data.ok) return null;
    for (const m of data.messages || []) {
      if (!mentionsOnly && isOwnMessage(m, ownUsers, ids)) return true;
      const t = typeof m.text === "string" ? m.text : "";
      if (tags.some((tag) => t.includes(tag))) return true;
    }
    cursor = data.response_metadata?.next_cursor || "";
    if (!cursor) break;
  }
  return false;
}

/** Mention-only scan. Kept as an alias for callers that imported the old name. */
export async function threadMentionsBot(token, channel, root, ownUsers, fetchImpl = fetch) {
  return threadInvolvesBot(token, channel, root, ownUsers, {}, fetchImpl, { mentionsOnly: true });
}

async function forward(bot, compact, url, key, reason) {
  const body = JSON.stringify({ bot, ...compact });
  const t = String(Math.floor(Date.now() / 1000));
  const sig = await hmacHex(key, `${t}.${body}`);
  const resp = await fetch(url, {
    method: "POST",
    headers: { "content-type": "application/json", "X-Relay-Signature": `t=${t},v1=${sig}` },
    body,
  });
  console.log(JSON.stringify({ at: "forward", bot, reason, status: resp.status, channel: compact.channel, ts: compact.ts, thread_ts: compact.thread_ts, ...(compact.event_type === "reaction_added" ? { reaction: compact.reaction, user: compact.user_id, event_ts: compact.event_ts } : {}) }));
  return resp.status;
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const m = url.pathname.match(/^\/slack\/([a-z0-9-]+)\/?$/);
    if (!m) return new Response("not found", { status: 404 });
    if (request.method !== "POST") return new Response("method not allowed", { status: 405 });
    const bot = resolveBot(m[1], env);
    const k = envKey(bot);
    const signing = env[`SLACK_SIGNING_SECRET_${k}`];
    if (!signing) return new Response("not found", { status: 404 });
    const body = await request.text();
    if (!(await verifySlack(signing, request, body))) return new Response("unauthorized", { status: 401 });
    let envelope;
    try { envelope = JSON.parse(body); } catch { return new Response("bad request", { status: 400 }); }
    if (envelope.type === "url_verification") {
      return new Response(String(envelope.challenge ?? ""), { status: 200, headers: { "content-type": "text/plain" } });
    }
    if (envelope.type !== "event_callback") return new Response("ok", { status: 200 });
    if (request.headers.get("x-slack-retry-num")) return new Response("ok", { status: 200 }); // drop retries
    const ids = { botId: env[`SLACK_BOT_ID_${k}`] || null, appId: env[`SLACK_APP_ID_${k}`] || null, botUserId: env[`SLACK_BOT_USER_ID_${k}`] || null };
    const d = decide(envelope, ids);
    let { compact, reason } = d;
    const target = env[`ROUTINE_WEBHOOK_URL_${k}`];
    const key = env[`ROUTINE_WEBHOOK_KEY_${k}`];
    const ev = envelope.event || {};
    const authInfo = (envelope.authorizations || []).map((a) => a && `${a.user_id}${a.is_bot === true ? ":bot" : a.is_bot === false ? ":user" : ""}`).filter(Boolean);
    console.log(JSON.stringify({ at: "event_ids", bot, user: ev.user || null, bot_id: ev.bot_id || null, app_id: ev.app_id || null, subtype: ev.subtype || null, authorizations: authInfo, authed_users: envelope.authed_users || null, event: ev.type || null, channel: ev.channel || (ev.item && ev.item.channel) || null, ts: ev.ts || (ev.item && ev.item.ts) || null, reaction: ev.reaction || null }));
    const evItem = ev.item && typeof ev.item === "object" ? ev.item : {};
    const logSkip = (why) => console.log(JSON.stringify({ at: "skip", bot, reason: why, event: ev.type || null, forwarded: false, configured: !!(target && key), channel: ev.channel || evItem.channel || null, channel_type: ev.channel_type || null, ts: ev.ts || evItem.ts || null, thread_ts: ev.thread_ts || null }));
    if (d.checkThread) {
      // Answer Slack right away; check the thread and forward in the background.
      const ownUsers = [...new Set([...(d.ownUsers || []), env[`SLACK_BOT_USER_ID_${k}`]].filter(Boolean))];
      ctx.waitUntil((async () => {
        const involved = await threadInvolvesBot(
          env[`SLACK_BOT_TOKEN_${k}`], d.checkThread[0], d.checkThread[1], ownUsers, ids, fetch, { mentionsOnly: !!d.mentionsOnly },
        ).catch((e) => { console.log(JSON.stringify({ at: "thread_check_error", bot, error: String(e) })); return null; });
        if (involved === true) {
          if (target && key) await forward(bot, compact, target, key, d.mentionsOnly ? "thread_reply_bot_mentioned_in_thread" : "thread_reply_bot_in_thread");
        } else {
          logSkip(involved === false ? (d.mentionsOnly ? "thread_reply_bot_not_mentioned_in_thread" : "thread_reply_bot_not_in_thread") : "thread_reply_check_failed");
        }
      })().catch((e) => console.log(JSON.stringify({ at: "forward_error", bot, error: String(e) }))));
      return new Response("ok", { status: 200 });
    }
    if (compact && target && key) {
      ctx.waitUntil(forward(bot, compact, target, key, reason).catch((e) => console.log(JSON.stringify({ at: "forward_error", bot, error: String(e) }))));
    } else {
      logSkip(reason);
    }
    return new Response("ok", { status: 200 });
  },
};

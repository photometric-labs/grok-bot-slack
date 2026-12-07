// Stateless Slack Events API -> routine webhook forwarder. See wrangler.jsonc.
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

/** Return a compact payload (same shape as the local relay), or null to skip. */
export function classify(envelope) {
  const ev = envelope?.event;
  if (!ev || typeof ev !== "object") return null;
  const type = ev.type;
  if (type !== "app_mention" && type !== "message") return null;
  if (ev.subtype && ev.subtype !== "file_share" && ev.subtype !== "thread_broadcast") return null;
  const own = (envelope.authorizations || []).map((a) => a.user_id).filter(Boolean);
  if (envelope.authed_users) own.push(...envelope.authed_users);
  if (ev.user && own.includes(ev.user)) return null;
  const channel = ev.channel;
  const ts = ev.ts || ev.event_ts;
  if (!channel || !ts) return null;
  const text = ev.text || "";
  const isDm = ev.channel_type === "im" || channel.startsWith("D");
  const mentioned = own.some((u) => text.includes(`<@${u}>`));
  // app_mention covers channel mentions; message covers DMs. A channel message that
  // mentions the bot arrives as both events, so only the app_mention is forwarded.
  if (type === "app_mention") {
    if (!mentioned && !own.length) return null;
  } else if (!isDm) {
    return null;
  }
  return {
    event_type: "message",
    channel,
    channel_name: null,
    user_id: ev.user || null,
    user_display_name: null,
    text,
    ts,
    thread_ts: ev.thread_ts || null,
  };
}

async function forward(bot, compact, url, key) {
  const body = JSON.stringify({ bot, ...compact });
  const t = String(Math.floor(Date.now() / 1000));
  const sig = await hmacHex(key, `${t}.${body}`);
  const resp = await fetch(url, {
    method: "POST",
    headers: { "content-type": "application/json", "X-Relay-Signature": `t=${t},v1=${sig}` },
    body,
  });
  console.log(JSON.stringify({ at: "forward", bot, status: resp.status, ts: compact.ts }));
  return resp.status;
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const m = url.pathname.match(/^\/slack\/([a-z0-9-]+)\/?$/);
    if (!m) return new Response("not found", { status: 404 });
    if (request.method !== "POST") return new Response("method not allowed", { status: 405 });
    const bot = m[1];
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
    const compact = classify(envelope);
    const target = env[`ROUTINE_WEBHOOK_URL_${k}`];
    const key = env[`ROUTINE_WEBHOOK_KEY_${k}`];
    if (compact && target && key) {
      ctx.waitUntil(forward(bot, compact, target, key).catch((e) => console.log(JSON.stringify({ at: "forward_error", bot, error: String(e) }))));
    } else {
      console.log(JSON.stringify({ at: "skip", bot, forwarded: false, configured: !!(target && key) }));
    }
    return new Response("ok", { status: 200 });
  },
};

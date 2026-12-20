// chat-archive device: the WhatsApp linked device (Baileys, pinned). It keeps the session (auth state on the volume
// /data/auth, never exposed) and forwards everything Baileys gives to the backend's internal ingest
// (http://backend:8081/internal/*, bearer CA_INGEST_TOKEN): messages (live and history sync), chats, contacts and the
// lid <-> phone number mappings. All normalization happens in the backend.
//
// No inbound port is published. Port 8090 (overlay only, same bearer) serves the media download on demand.
// Pairing: the QR (or the pairing code, if CA_PAIRING_PHONE is set) is written only to /run/pairing/current
// (tmpfs), never to the logs: read it with `docker exec` while Raoul links the phone.
// Home Assistant: with CA_HA_EVENTS=on, live messages fire the event new_whatsapp_message with the same body as the
// old add-on ({clientId: "default", type, upsertType, ...message}), so the automations keep working.
import fs from "node:fs";
import http from "node:http";
import path from "node:path";

import * as B from "baileys";
import pino from "pino";

const env = process.env;
const BACKEND = (env.CA_BACKEND_URL || "http://backend:8081").replace(/\/$/, "");
const TOKEN = env.CA_INGEST_TOKEN || "";
const DATA = env.CA_DATA_DIR || "/data";
const AUTH_DIR = path.join(DATA, "auth");
const SPOOL_DIR = path.join(DATA, "spool");
const PAIRING_FILE = env.CA_PAIRING_FILE || "/run/pairing/current";
const PAIRING_PHONE = (env.CA_PAIRING_PHONE || "").replace(/\D/g, "");
const HA_URL = (env.CA_HA_URL || "").replace(/\/$/, "");
const HA_TOKEN = env.CA_HA_TOKEN || "";
const HA_EVENTS = env.CA_HA_EVENTS === "on" && HA_URL && HA_TOKEN;
const PORT = Number(env.CA_DEVICE_PORT || 8090);
const HEARTBEAT_MS = 5 * 60 * 1000;
// "unavailable" at connect and then every minute: a linked device seen online makes WhatsApp stop the push
// notifications on the phone (the HA add-on does the same, every 10 s)
const PRESENCE_MS = 60 * 1000;
const BATCH = 300;

const makeWASocket = B.default?.default || B.default || B.makeWASocket;
const logger = pino({ level: "silent" });
const log = (...a) => console.log(new Date().toISOString(), ...a);

if (!TOKEN || TOKEN.length < 32) {
  console.error("CA_INGEST_TOKEN missing or short");
  process.exit(2);
}
fs.mkdirSync(AUTH_DIR, { recursive: true, mode: 0o700 });
fs.mkdirSync(SPOOL_DIR, { recursive: true, mode: 0o700 });

let sock = null;
let state = "connecting";
let me = {};

// --- backend --------------------------------------------------------------------------------------------------------
const encode = (obj) => JSON.stringify(obj, B.BufferJSON.replacer);

async function post(route, body) {
  const res = await fetch(`${BACKEND}${route}`, {
    method: "POST",
    headers: { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" },
    body: typeof body === "string" ? body : encode(body),
    signal: AbortSignal.timeout(120000),
  });
  if (!res.ok) throw new Error(`backend ${route} ${res.status}`);
  return res.json();
}

// a batch the backend did not take is kept on the volume and sent again: history sync happens once
function spool(body) {
  const f = path.join(SPOOL_DIR, `${Date.now()}-${Math.random().toString(36).slice(2)}.json`);
  fs.writeFileSync(f, body, { mode: 0o600 });
}

async function ingest(kind, items, source, extra = {}) {
  if (!items?.length) return;
  for (let i = 0; i < items.length; i += BATCH) {
    const body = encode({ kind, source, me, items: items.slice(i, i + BATCH), ...extra });
    try {
      const out = await post("/internal/ingest", body);
      log(`ingest ${kind} ${source || ""}: ${JSON.stringify(out)}`);
    } catch (e) {
      log(`ingest ${kind} failed (${e.message}): spooled`);
      spool(body);
    }
  }
}

let flushing = false;
async function flushSpool() {
  if (flushing) return;
  flushing = true;
  try {
    for (const f of fs.readdirSync(SPOOL_DIR).sort()) {
      const p = path.join(SPOOL_DIR, f);
      try {
        await post("/internal/ingest", fs.readFileSync(p, "utf8"));
        fs.rmSync(p);
      } catch (e) {
        log(`spool still pending (${e.message})`);
        break;
      }
    }
  } finally {
    flushing = false;
  }
}

async function setState(s) {
  state = s;
  try {
    await post("/internal/state", { state, me });
  } catch (e) {
    log(`state not sent (${e.message})`);
  }
}

// lids the backend could not map yet: ask the session's mapping store (filled by WhatsApp over time)
async function resolveLids() {
  const store = sock?.signalRepository?.lidMapping;
  if (!store?.getPNForLID) return;
  try {
    const res = await fetch(`${BACKEND}/internal/unresolved-lids`, {
      headers: { Authorization: `Bearer ${TOKEN}` },
      signal: AbortSignal.timeout(30000),
    });
    if (!res.ok) return;
    const { lids } = await res.json();
    const found = [];
    for (const lid of lids || []) {
      try {
        const pn = await store.getPNForLID(lid);
        if (pn) found.push({ lid, pn });
      } catch {
        /* not known */
      }
    }
    log(`lid lookup: ${found.length} of ${(lids || []).length} mapped`);
    await ingest("lid-mappings", found, undefined, { mapping_source: "lid_store" });
  } catch (e) {
    log(`lid lookup failed (${e.message})`);
  }
}

// --- Home Assistant -------------------------------------------------------------------------------------------------
async function haEvent(msg, upsertType) {
  if (!HA_EVENTS || !msg.message) return;
  const copy = JSON.parse(encode(msg));
  delete copy.message.messageContextInfo;
  const type = Object.keys(copy.message)[0];
  if (!type) return;
  try {
    const res = await fetch(`${HA_URL}/api/events/new_whatsapp_message`, {
      method: "POST",
      headers: { Authorization: `Bearer ${HA_TOKEN}`, "Content-Type": "application/json" },
      body: JSON.stringify({ clientId: "default", type, upsertType, ...copy }),
      signal: AbortSignal.timeout(10000),
    });
    if (!res.ok) log(`HA event refused: ${res.status}`);
  } catch (e) {
    log(`HA event failed (${e.message})`);
  }
}

// --- pairing --------------------------------------------------------------------------------------------------------
function writePairing(text) {
  try {
    fs.mkdirSync(path.dirname(PAIRING_FILE), { recursive: true });
    fs.writeFileSync(PAIRING_FILE, text ? `${text}\n` : "", { mode: 0o600 });
  } catch (e) {
    log(`pairing file not written (${e.message})`);
  }
}

// --- socket ---------------------------------------------------------------------------------------------------------
let pairingAsked = false;
let presenceTimer = null;
let presenceState = "";

// Baileys ignores a presence update while the account has no push name yet (it comes with the app state sync), so
// this runs again every minute and logs only when the state changes.
async function stayOffline(auth) {
  let state;
  if (!auth.creds.me?.name) {
    state = "no push name yet, presence not sent (retry in a minute)";
  } else {
    try {
      await sock.sendPresenceUpdate("unavailable");
      state = "unavailable (the phone keeps its notifications)";
    } catch (e) {
      state = `update failed (${e.message})`;
    }
  }
  if (state !== presenceState) log(`presence: ${state}`);
  presenceState = state;
}

async function connect() {
  const { state: auth, saveCreds } = await B.useMultiFileAuthState(AUTH_DIR);
  const { version } = await B.fetchLatestBaileysVersion().catch(() => ({ version: undefined }));
  sock = makeWASocket({
    version,
    auth,
    logger,
    syncFullHistory: true,
    markOnlineOnConnect: false,
    browser: B.Browsers.macOS("Desktop"),
    generateHighQualityLinkPreview: false,
    defaultQueryTimeoutMs: undefined,
  });

  sock.ev.on("creds.update", saveCreds);

  sock.ev.on("connection.update", async (u) => {
    if (u.qr) {
      await setState("waiting_qr");
      if (PAIRING_PHONE && !pairingAsked && !auth.creds.registered) {
        pairingAsked = true;
        try {
          writePairing(`code ${await sock.requestPairingCode(PAIRING_PHONE)}`);
        } catch (e) {
          log(`pairing code failed (${e.message}), QR instead`);
          writePairing(`qr ${u.qr}`);
        }
      } else if (!PAIRING_PHONE) {
        writePairing(`qr ${u.qr}`);
      }
      log("waiting for the phone (pairing data in the pairing file)");
    }
    if (u.connection === "open") {
      writePairing("");
      me = { pn: sock.user?.id || null, lid: sock.user?.lid || null };
      log("connected");
      clearInterval(presenceTimer);
      presenceState = "";
      stayOffline(auth);
      presenceTimer = setInterval(() => stayOffline(auth), PRESENCE_MS);
      await setState("open");
      flushSpool();
      resolveLids();
    } else if (u.connection === "close") {
      clearInterval(presenceTimer);
      const code = u.lastDisconnect?.error?.output?.statusCode;
      log(`connection closed (${code || "?"})`);
      if (code === B.DisconnectReason.loggedOut) {
        // no automatic re-pairing: a new link needs Raoul and the phone (the backend alarms Home Assistant)
        await setState("logged_out");
        return;
      }
      await setState("closed");
      // a pairing code expires with the connection: ask a new one on the next QR event
      if (!auth.creds.registered) pairingAsked = false;
      setTimeout(() => connect().catch((e) => log(`connect failed (${e.message})`)), code === 515 ? 1000 : 15000);
    }
  });

  sock.ev.on("messaging-history.set", async ({ chats, contacts, messages, lidPnMappings, progress, syncType }) => {
    log(`history: ${messages?.length || 0} messages, ${chats?.length || 0} chats, ${contacts?.length || 0} contacts, ` +
        `${lidPnMappings?.length || 0} mappings, progress ${progress ?? "?"}, type ${syncType ?? "?"}`);
    await ingest("lid-mappings", lidPnMappings, undefined, { mapping_source: "history_mapping" });
    await ingest("contacts", contacts);
    await ingest("chats", chats);
    await ingest("messages", messages, "history");
  });
  sock.ev.on("lid-mapping.update", (m) => ingest("lid-mappings", Array.isArray(m) ? m : [m]));
  sock.ev.on("contacts.upsert", (c) => ingest("contacts", c));
  sock.ev.on("contacts.update", (c) => ingest("contacts", c));
  sock.ev.on("chats.upsert", (c) => ingest("chats", c));
  sock.ev.on("chats.update", (c) => ingest("chats", c.filter((x) => x.name)));
  sock.ev.on("groups.upsert", (g) => ingest("chats", g));
  sock.ev.on("groups.update", (g) => ingest("chats", g.filter((x) => x.subject)));
  sock.ev.on("messages.upsert", async ({ messages, type }) => {
    const source = type === "notify" ? "live" : "append";
    await ingest("messages", messages, source);
    if (source === "live") for (const m of messages) await haEvent(m, type);
  });
}

// --- media (overlay only) -------------------------------------------------------------------------------------------
// POST /media with the stored WAMessage (BufferJSON): the decrypted bytes. It NEVER asks the phone: a link WhatsApp no
// longer serves (404/410 from the media server) answers 410 {"error": "expired"}, and the backend queues the message
// for a re-upload. One download at a time.
// POST /reupload {"source": "batch"|"api", "concurrency": n, "messages": [WAMessage, ...]}: asks the phone to upload
// each file again (updateMediaMessage: the phone shows "Finished syncing" for it), n at a time (at most 8), each
// bounded by REUPLOAD_TIMEOUT_MS. Answers {"results": [{"ok": true, "directPath", "url"} | {"ok": false, "error"}]} in the same
// order. The only place of this code that talks to the phone about media: the backend calls it from the night batch
// (python -m chat_archive.reupload) and for a single rate-limited request of the API. Logs counts only.
const REUPLOAD_TIMEOUT_MS = Number(env.CA_REUPLOAD_TIMEOUT_SECONDS || 60) * 1000;
const REUPLOAD_MAX = 50;
let mediaBusy = false;
let reuploadBusy = false;

async function readJson(req, limit) {
  const chunks = [];
  let size = 0;
  for await (const c of req) {
    size += c.length;
    if (size > limit) return null;
    chunks.push(c);
  }
  return JSON.parse(Buffer.concat(chunks).toString("utf8"), B.BufferJSON.reviver);
}

const statusOf = (e) => e?.output?.statusCode ?? e?.status ?? e?.statusCode;

// the answer of the phone (MediaRetryNotification): 404 the file is not on the phone any more, 412 it cannot decrypt
// it; a phone that does not answer in time (off, no network) is "timeout"
function reuploadError(e) {
  if (e?.message === "timeout") return "timeout";
  const s = statusOf(e);
  if (s === 404) return "not_on_phone";
  if (s === 412) return "decryption_error";
  if (s === 400) return "not_media";
  return `failed_${s || "x"}`;
}

async function reuploadOne(msg) {
  let timer;
  try {
    // messages of the old add-on archive keep the media key as base64 text: the retry request needs the bytes
    const content = B.assertMediaContent(msg.message);
    if (typeof content.mediaKey === "string") content.mediaKey = Buffer.from(content.mediaKey, "base64");
    const out = await Promise.race([
      sock.updateMediaMessage(msg),
      new Promise((_, reject) => { timer = setTimeout(() => reject(new Error("timeout")), REUPLOAD_TIMEOUT_MS); }),
    ]);
    const media = B.assertMediaContent(out.message);
    return media.directPath ? { ok: true, directPath: media.directPath, url: media.url || null }
      : { ok: false, error: "no_path" };
  } catch (e) {
    return { ok: false, error: reuploadError(e) };
  } finally {
    clearTimeout(timer);
  }
}

async function reupload(messages, concurrency) {
  const results = new Array(messages.length);
  let next = 0;
  const worker = async () => {
    while (next < messages.length) {
      const i = next++;
      results[i] = await reuploadOne(messages[i]);
    }
  };
  await Promise.all(Array.from({ length: Math.min(concurrency, messages.length) }, worker));
  return results;
}

const server = http.createServer(async (req, res) => {
  const answer = (code, obj) => {
    res.writeHead(code, { "Content-Type": "application/json" });
    res.end(JSON.stringify(obj));
  };
  const deny = (code, msg) => answer(code, { error: msg });
  if (req.headers.authorization !== `Bearer ${TOKEN}`) return deny(401, "unauthorized");
  if (req.method === "GET" && req.url === "/health") return deny(200, state);
  if (req.method !== "POST" || (req.url !== "/media" && req.url !== "/reupload")) return deny(404, "not_found");
  if (state !== "open" || !sock) return deny(503, "device_not_connected");

  if (req.url === "/reupload") {
    if (reuploadBusy) return deny(429, "busy");
    reuploadBusy = true;
    try {
      const body = await readJson(req, 16 * 1024 * 1024);
      const messages = body?.messages;
      if (!Array.isArray(messages) || !messages.length || messages.length > REUPLOAD_MAX) return deny(400, "bad_request");
      const source = body.source === "api" ? "api" : "batch";
      const t0 = Date.now();
      const results = await reupload(messages, Math.min(8, Math.max(1, Number(body.concurrency) || 4)));
      const ok = results.filter((r) => r.ok).length;
      const errors = {};
      for (const r of results) if (!r.ok) errors[r.error] = (errors[r.error] || 0) + 1;
      log(`reupload (${source}): ${messages.length} asked to the phone, ${ok} ok, failed ${JSON.stringify(errors)}, ` +
          `${((Date.now() - t0) / 1000).toFixed(1)} s`);
      return answer(200, { results });
    } catch (e) {
      return deny(400, "bad_request");
    } finally {
      reuploadBusy = false;
    }
  }

  if (mediaBusy) return deny(429, "busy");
  mediaBusy = true;
  try {
    const msg = await readJson(req, 4 * 1024 * 1024);
    if (!msg) return deny(413, "too_big");
    // no reuploadRequest: an expired link fails here instead of asking the phone
    const buf = await B.downloadMediaMessage(msg, "buffer", {});
    res.writeHead(200, { "Content-Type": "application/octet-stream", "Content-Length": buf.length });
    res.end(buf);
  } catch (e) {
    const s = statusOf(e);
    if (s === 404 || s === 410) {
      log("media: link expired, not renewed (no request to the phone)");
      return deny(410, "expired");
    }
    deny(502, `download_failed: ${String(e.message || e).slice(0, 120)}`);
  } finally {
    mediaBusy = false;
  }
});
server.listen(PORT, "0.0.0.0");

setInterval(() => {
  setState(state);
  flushSpool();
}, HEARTBEAT_MS);
setInterval(resolveLids, 60 * 60 * 1000);

connect().catch((e) => {
  log(`connect failed (${e.message})`);
  process.exit(1);
});

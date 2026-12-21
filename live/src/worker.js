import { DurableObject } from "cloudflare:workers";
import { syncSchema, syncDO, syncRecordBlob, syncBlobs } from "./sync.js";

const MAX_ONLINE = 6;
const CHAT_HISTORY = 200;
const MAX_MSG_BYTES = 64 * 1024;
const ROOM_RE = /^[a-z0-9-]{1,32}$/;

const json = (body, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });

const randomToken = (bytes = 24) => {
  const b = crypto.getRandomValues(new Uint8Array(bytes));
  return btoa(String.fromCharCode(...b)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
};

const sha256 = async (s) => {
  const d = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s));
  return [...new Uint8Array(d)].map((x) => x.toString(16).padStart(2, "0")).join("");
};

const timingSafeEqual = (a, b) => {
  const ea = new TextEncoder().encode(a);
  const eb = new TextEncoder().encode(b);
  if (ea.length !== eb.length) return false;
  return crypto.subtle.timingSafeEqual(ea, eb);
};

const isAdmin = (req, env) => {
  const h = req.headers.get("authorization") || "";
  return !!env.ADMIN_KEY && h.startsWith("Bearer ") && timingSafeEqual(h.slice(7), env.ADMIN_KEY);
};

// accounts: the admin hands out a band address, a username and a password (TODO: OAuth / SSO sign-in)
const PBKDF2_ITER = 100000; // the Workers runtime caps PBKDF2 at 100k iterations
const USER_RE = /^[a-z0-9][a-z0-9._-]{0,31}$/;
const MAX_FAILS = 5, LOCK_MS = 5 * 60e3;
const hex = (buf) => [...new Uint8Array(buf)].map((x) => x.toString(16).padStart(2, "0")).join("");
async function pbkdf2(password, saltHex, iter = PBKDF2_ITER) {
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(password), "PBKDF2", false, ["deriveBits"]);
  const salt = new Uint8Array(saltHex.match(/../g).map((h) => parseInt(h, 16)));
  return hex(await crypto.subtle.deriveBits({ name: "PBKDF2", hash: "SHA-256", salt, iterations: iter }, key, 256));
}
async function hashPassword(password) {
  const salt = hex(crypto.getRandomValues(new Uint8Array(16)));
  return `pbkdf2$${PBKDF2_ITER}$${salt}$${await pbkdf2(password, salt)}`;
}
async function checkPassword(password, stored) {
  const [kind, iter, salt, want] = String(stored || "").split("$");
  if (kind !== "pbkdf2" || !salt || !want) return false;
  return timingSafeEqual(await pbkdf2(password, salt, Number(iter)), want);
}
const newPassword = () => randomToken(12); // 16 chars, ~96 bits

// the live listening room (web page, WebSocket signalling, chat, connection stats, TURN) is experimental: off unless
// LIVE_ROOM = "on"; accounts, band sync and the admin API don't depend on it
const liveRoom = (env) => env.LIVE_ROOM === "on";

const bearer = (req, url) => {
  const h = req.headers.get("authorization") || "";
  return h.startsWith("Bearer ") ? h.slice(7) : url.searchParams.get("token") || "";
};

async function iceServers(env) {
  const servers = [{ urls: ["stun:stun.cloudflare.com:3478"] }];
  if (!env.TURN_KEY_ID || !env.TURN_KEY_API_TOKEN) return servers;
  const r = await fetch(
    `https://rtc.live.cloudflare.com/v1/turn/keys/${env.TURN_KEY_ID}/credentials/generate-ice-servers`,
    {
      method: "POST",
      headers: { authorization: `Bearer ${env.TURN_KEY_API_TOKEN}`, "content-type": "application/json" },
      body: JSON.stringify({ ttl: 86400 }),
    },
  );
  if (!r.ok) return servers;
  const data = await r.json();
  const list = Array.isArray(data.iceServers) ? data.iceServers : [data.iceServers];
  for (const s of list) {
    const urls = (Array.isArray(s.urls) ? s.urls : [s.urls]).filter((u) => !/:53(\?|$)/.test(u));
    if (urls.length && s.username) servers.push({ urls, username: s.username, credential: s.credential });
  }
  return servers;
}

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    const p = url.pathname.split("/").filter(Boolean);

    if (p[0] === "admin" && url.pathname === "/admin") return Response.redirect(new URL("/admin/", url), 301);
    if (p[0] === "admin") return env.ASSETS.fetch(req); // the admin panel (its API needs ADMIN_KEY)
    if (!liveRoom(env) && p[0] !== "api") // the experimental room page is off; the API stays up
      return new Response("Hibiki: the live room is off on this server (experimental; LIVE_ROOM=on).\n", {
        status: 503, headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store" },
      });
    if (p[0] === "i" || p[0] === "r") {
      return env.ASSETS.fetch(new Request(new URL("/", url), req));
    }
    if (p[0] !== "api") return env.ASSETS.fetch(req);

    // /api/rooms/:room/... and /api/admin/rooms/:room/...
    const admin = p[1] === "admin";
    const base = admin ? 2 : 1;
    if (p[base] !== "rooms" || !ROOM_RE.test(p[base + 1] || "")) return json({ error: "not found" }, 404);
    if (admin && !isAdmin(req, env)) return json({ error: "unauthorized" }, 401);

    const room = p[base + 1];
    if (p[base + 2] === "internal") return json({ error: "not found" }, 404);
    const stub = env.ROOM.get(env.ROOM.idFromName(room));
    if (!admin && p[base + 2] === "sync" && p[base + 3] === "blobs" && p[base + 4] && p[base + 4] !== "missing") {
      return syncBlobs(req, env, room, p.slice(base + 4), stub, "Bearer " + bearer(req, url));
    }
    const fwd = new URL(req.url);
    fwd.pathname = "/" + (admin ? "admin/" : "") + p.slice(base + 2).join("/");
    fwd.searchParams.set("room", room);
    return stub.fetch(new Request(fwd, req));
  },
};

export class Room extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.sql = ctx.storage.sql;
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS members (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL,
        token_hash TEXT NOT NULL UNIQUE, invite TEXT, created INTEGER NOT NULL,
        last_seen INTEGER, revoked INTEGER NOT NULL DEFAULT 0);
      CREATE TABLE IF NOT EXISTS invites (
        code TEXT PRIMARY KEY, role TEXT NOT NULL, uses_left INTEGER NOT NULL,
        expires INTEGER NOT NULL, created INTEGER NOT NULL, note TEXT);
      CREATE TABLE IF NOT EXISTS chat (
        id INTEGER PRIMARY KEY AUTOINCREMENT, member_id TEXT NOT NULL, name TEXT NOT NULL,
        text TEXT NOT NULL, ts INTEGER NOT NULL);
      CREATE TABLE IF NOT EXISTS stats (
        id INTEGER PRIMARY KEY AUTOINCREMENT, member_id TEXT NOT NULL, name TEXT NOT NULL,
        ts INTEGER NOT NULL, report TEXT NOT NULL);
      CREATE INDEX IF NOT EXISTS stats_ts ON stats(ts);
      CREATE TABLE IF NOT EXISTS tokens (
        hash TEXT PRIMARY KEY, member_id TEXT NOT NULL, created INTEGER NOT NULL, label TEXT);
    `);
    const cols = new Set(this.rows("PRAGMA table_info(members)").map((c) => c.name));
    for (const [c, type] of [["username", "TEXT"], ["pass_hash", "TEXT"], ["fails", "INTEGER NOT NULL DEFAULT 0"],
      ["locked_until", "INTEGER NOT NULL DEFAULT 0"]]) {
      if (!cols.has(c)) this.sql.exec(`ALTER TABLE members ADD COLUMN ${c} ${type}`);
    }
    this.sql.exec("CREATE UNIQUE INDEX IF NOT EXISTS members_username ON members(username) WHERE username IS NOT NULL");
    syncSchema(this.sql);
  }

  rows(q, ...args) {
    return this.sql.exec(q, ...args).toArray();
  }

  async memberByToken(token) {
    if (!token) return null;
    const h = await sha256(token);
    const [m] = this.rows(
      `SELECT * FROM members WHERE revoked = 0 AND (token_hash = ?
         OR id IN (SELECT member_id FROM tokens WHERE hash = ?))`, h, h);
    return m || null;
  }

  async fetch(req) {
    const url = new URL(req.url);
    const path = url.pathname;
    const room = url.searchParams.get("room");
    const now = Date.now();

    if (path.startsWith("/admin/")) return this.admin(req, url, path.slice(7), room, now);

    if (path === "/join" && req.method === "POST") {
      const body = await req.json().catch(() => ({}));
      const name = String(body.name || "").trim().slice(0, 40);
      if (!name) return json({ error: "name required" }, 400);
      const [inv] = this.rows("SELECT * FROM invites WHERE code = ?", String(body.invite || ""));
      if (!inv || inv.uses_left <= 0 || inv.expires < now) return json({ error: "invite invalid or expired" }, 403);
      const id = randomToken(9);
      const token = randomToken(32);
      this.sql.exec(
        "INSERT INTO members (id, name, role, token_hash, invite, created) VALUES (?, ?, ?, ?, ?, ?)",
        id, name, inv.role, await sha256(token), inv.code, now,
      );
      this.sql.exec("UPDATE invites SET uses_left = uses_left - 1 WHERE code = ?", inv.code);
      return json({ room, id, name, role: inv.role, token });
    }

    if (path === "/login" && req.method === "POST") {
      const b = await req.json().catch(() => ({}));
      const username = String(b.username || "").trim().toLowerCase();
      const [m] = this.rows("SELECT * FROM members WHERE username = ? AND revoked = 0", username);
      if (m && m.locked_until > now) return json({ error: "too many wrong passwords: try again in a few minutes" }, 429);
      if (!m || !(await checkPassword(String(b.password || ""), m.pass_hash))) {
        if (m) {
          const fails = m.fails + 1;
          this.sql.exec("UPDATE members SET fails = ?, locked_until = ? WHERE id = ?",
            fails >= MAX_FAILS ? 0 : fails, fails >= MAX_FAILS ? now + LOCK_MS : 0, m.id);
        }
        return json({ error: "wrong username or password" }, 401);
      }
      const token = randomToken(32);
      this.sql.exec("INSERT INTO tokens (hash, member_id, created, label) VALUES (?, ?, ?, ?)",
        await sha256(token), m.id, now, String(b.device || "").slice(0, 80));
      this.sql.exec("UPDATE members SET fails = 0, locked_until = 0, last_seen = ? WHERE id = ?", now, m.id);
      return json({ room, id: m.id, name: m.name, role: m.role, username, token });
    }

    const me = await this.memberByToken(bearer(req, url));
    if (!me) return json({ error: "unauthorized" }, 401);

    if (path === "/me") return json({ room, id: me.id, name: me.name, role: me.role });
    if (path === "/logout" && req.method === "POST") {
      const h = await sha256(bearer(req, url));
      this.sql.exec("DELETE FROM tokens WHERE hash = ?", h);
      // an invite member has one token on the member row: replace it, so this device is signed out too
      this.sql.exec("UPDATE members SET token_hash = ? WHERE id = ? AND token_hash = ?", await sha256(randomToken(32)), me.id, h);
      return json({ ok: true });
    }
    if (path === "/internal/blob" && req.method === "POST") return syncRecordBlob(this, req, me, now);
    if (path.startsWith("/sync/")) return syncDO(this, req, url, path.slice(6), me, room, now);

    if (path === "/ws") {
      if (!liveRoom(this.env)) return json({ error: "the live room is off on this server (experimental)" }, 404);
      if (req.headers.get("upgrade") !== "websocket") return json({ error: "expected websocket" }, 426);
      const others = this.sessions().filter((s) => s.att.id !== me.id);
      if (new Set(others.map((s) => s.att.id)).size >= MAX_ONLINE) return json({ error: "room full" }, 409);
      for (const s of this.sessions()) if (s.att.id === me.id) s.ws.close(4000, "replaced by a newer connection");

      const pair = new WebSocketPair();
      const att = { id: me.id, name: me.name, role: me.role, media: {}, streams: {}, lastStats: 0 };
      this.ctx.acceptWebSocket(pair[1], [me.id]);
      pair[1].serializeAttachment(att);
      this.sql.exec("UPDATE members SET last_seen = ? WHERE id = ?", now, me.id);

      const chat = this.rows(
        "SELECT id, member_id AS memberId, name, text, ts FROM chat ORDER BY id DESC LIMIT ?", CHAT_HISTORY,
      ).reverse();
      pair[1].send(JSON.stringify({
        t: "welcome",
        you: { id: me.id, name: me.name, role: me.role },
        peers: others.map((s) => this.peerInfo(s.att)),
        chat,
        iceServers: await iceServers(this.env),
        maxOnline: MAX_ONLINE,
      }));
      this.broadcast({ t: "join", peer: this.peerInfo(att) }, me.id);
      return new Response(null, { status: 101, webSocket: pair[0] });
    }

    return json({ error: "not found" }, 404);
  }

  async admin(req, url, path, room, now) {
    // accounts: POST accounts {username, name?, password?} (a password is generated when none is given and shown
    // once), POST accounts/<username>/password {password?} (signs out every device), DELETE accounts/<username>
    if (path === "accounts" && req.method === "POST") {
      const b = await req.json().catch(() => ({}));
      const username = String(b.username || "").trim().toLowerCase();
      if (!USER_RE.test(username)) return json({ error: "usernames: a-z 0-9 . _ - (max 32), starting with a letter or digit" }, 400);
      if (this.rows("SELECT 1 FROM members WHERE username = ?", username).length) return json({ error: "that username exists" }, 409);
      const password = b.password ? String(b.password) : newPassword();
      if (password.length < 8) return json({ error: "passwords: at least 8 characters" }, 400);
      const id = randomToken(9);
      const name = String(b.name || username).trim().slice(0, 40) || username;
      this.sql.exec(
        "INSERT INTO members (id, name, role, token_hash, invite, created, username, pass_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        id, name, b.role === "host" ? "host" : "guest", await sha256(randomToken(32)), null, now, username,
        await hashPassword(password),
      );
      return json({ id, name, username, password, server: `${url.origin}/${room}` });
    }
    const acct = path.match(/^accounts\/([a-z0-9._-]+)(\/password)?$/);
    if (acct) {
      const [m] = this.rows("SELECT * FROM members WHERE username = ?", acct[1]);
      if (!m) return json({ error: "no such account" }, 404);
      if (acct[2] && req.method === "POST") {
        const b = await req.json().catch(() => ({}));
        const password = b.password ? String(b.password) : newPassword();
        if (password.length < 8) return json({ error: "passwords: at least 8 characters" }, 400);
        this.sql.exec("UPDATE members SET pass_hash = ?, fails = 0, locked_until = 0, revoked = 0, token_hash = ? WHERE id = ?",
          await hashPassword(password), await sha256(randomToken(32)), m.id);
        this.sql.exec("DELETE FROM tokens WHERE member_id = ?", m.id);
        return json({ username: m.username, password, server: `${url.origin}/${room}` });
      }
      if (!acct[2] && req.method === "DELETE") {
        this.sql.exec("UPDATE members SET revoked = 1 WHERE id = ?", m.id);
        this.sql.exec("DELETE FROM tokens WHERE member_id = ?", m.id);
        for (const s of this.sessions()) if (s.att.id === m.id) s.ws.close(4003, "revoked");
        return json({ ok: true });
      }
    }
    if (path === "songs" && req.method === "GET") return syncDO(this, req, url, "songs", null, room, now);
    if (path === "invites" && req.method === "POST") {
      const b = await req.json().catch(() => ({}));
      const code = randomToken(12);
      const uses = Math.max(1, Math.min(100, Number(b.uses) || 10));
      const hours = Math.max(1, Math.min(24 * 90, Number(b.hours) || 24 * 7));
      const role = b.role === "host" ? "host" : "guest";
      this.sql.exec(
        "INSERT INTO invites (code, role, uses_left, expires, created, note) VALUES (?, ?, ?, ?, ?, ?)",
        code, role, uses, now + hours * 3600e3, now, String(b.note || "").slice(0, 100),
      );
      return json({ code, role, uses, expires: now + hours * 3600e3, url: `${url.origin}/i/${room}/${code}` });
    }
    if (path === "invites") return json(this.rows("SELECT * FROM invites ORDER BY created DESC"));
    if (path.startsWith("invites/") && req.method === "DELETE") {
      this.sql.exec("DELETE FROM invites WHERE code = ?", path.slice(8));
      return json({ ok: true });
    }
    if (path === "members") {
      const online = new Set(this.sessions().map((s) => s.att.id));
      return json(this.rows("SELECT id, name, username, role, invite, created, last_seen, revoked FROM members ORDER BY created")
        .map((m) => ({ ...m, online: online.has(m.id) })));
    }
    if (path.startsWith("members/") && req.method === "DELETE") {
      const id = path.slice(8);
      this.sql.exec("UPDATE members SET revoked = 1 WHERE id = ?", id);
      for (const s of this.sessions()) if (s.att.id === id) s.ws.close(4003, "revoked");
      return json({ ok: true });
    }
    if (path === "online") return json(this.sessions().map((s) => this.peerInfo(s.att)));
    if (path === "chat") return json(this.rows("SELECT * FROM chat ORDER BY id DESC LIMIT 500").reverse());
    if (path === "stats" && req.method === "DELETE") {
      this.sql.exec("DELETE FROM stats");
      return json({ ok: true });
    }
    if (path === "stats") {
      const since = Number(url.searchParams.get("since")) || now - 3600e3;
      const limit = Math.min(5000, Number(url.searchParams.get("limit")) || 2000);
      return json(this.rows("SELECT * FROM stats WHERE ts >= ? ORDER BY ts LIMIT ?", since, limit)
        .map((r) => ({ ...r, report: JSON.parse(r.report) })));
    }
    return json({ error: "not found" }, 404);
  }

  sessions() {
    return this.ctx.getWebSockets().map((ws) => ({ ws, att: ws.deserializeAttachment() || {} }));
  }

  peerInfo(att) {
    return { id: att.id, name: att.name, role: att.role, media: att.media || {}, streams: att.streams || {} };
  }

  broadcast(msg, exceptId) {
    const s = JSON.stringify(msg);
    for (const { ws, att } of this.sessions()) {
      if (att.id === exceptId) continue;
      try { ws.send(s); } catch {}
    }
  }

  sendTo(id, msg) {
    const s = JSON.stringify(msg);
    for (const { ws, att } of this.sessions()) if (att.id === id) { try { ws.send(s); } catch {} }
  }

  async webSocketMessage(ws, raw) {
    if (typeof raw !== "string" || raw.length > MAX_MSG_BYTES) return;
    let m;
    try { m = JSON.parse(raw); } catch { return; }
    const att = ws.deserializeAttachment();
    const now = Date.now();

    switch (m.t) {
      case "signal":
        if (typeof m.to === "string") this.sendTo(m.to, { t: "signal", from: att.id, data: m.data });
        break;
      case "chat": {
        const text = String(m.text || "").trim().slice(0, 4000);
        if (!text) break;
        this.sql.exec("INSERT INTO chat (member_id, name, text, ts) VALUES (?, ?, ?, ?)", att.id, att.name, text, now);
        const [{ id }] = this.rows("SELECT last_insert_rowid() AS id");
        this.broadcast({ t: "chat", msg: { id, memberId: att.id, name: att.name, text, ts: now } });
        break;
      }
      case "media":
        att.media = m.media && typeof m.media === "object" ? m.media : {};
        att.streams = m.streams && typeof m.streams === "object" ? m.streams : {};
        ws.serializeAttachment(att);
        this.broadcast({ t: "media", from: att.id, media: att.media, streams: att.streams }, att.id);
        break;
      case "stats":
        if (now - (att.lastStats || 0) < 2000) break;
        att.lastStats = now;
        ws.serializeAttachment(att);
        this.sql.exec("INSERT INTO stats (member_id, name, ts, report) VALUES (?, ?, ?, ?)",
          att.id, att.name, now, JSON.stringify(m.report ?? null));
        break;
      case "ping":
        ws.send(JSON.stringify({ t: "pong", ts: m.ts }));
        break;
    }
  }

  async webSocketClose(ws, code, reason) {
    const att = ws.deserializeAttachment();
    try { ws.close(code, reason); } catch {}
    if (!att) return;
    this.sql.exec("UPDATE members SET last_seen = ? WHERE id = ?", Date.now(), att.id);
    if (!this.sessions().some((s) => s.ws !== ws && s.att.id === att.id)) this.broadcast({ t: "leave", id: att.id });
  }

  async webSocketError(ws) {
    await this.webSocketClose(ws, 1011, "error");
  }
}

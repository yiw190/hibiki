// Hibiki Sync: band project sharing on top of the Live room's members.
// The Room DO owns locks and the version list (single-threaded, so "base + 1" commits are atomic);
// file bytes go straight from the Worker into R2, content-addressed by SHA-256, one copy per room.

const SONG_RE = /^[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}$/;
const HASH_RE = /^[0-9a-f]{64}$/;
const MAX_FILES = 10000;
const MAX_META_BYTES = 256 * 1024;
export const MAX_SINGLE_PUT = 95 * 1024 * 1024; // Workers cap request bodies at 100 MB
const UPLOAD_ID_RE = /^[A-Za-z0-9._~+/=-]{1,1024}$/;

const json = (body, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });

const blobKey = (room, hash) => `${room}/blobs/${hash}`;
const versionKey = (room, song, n) => `${room}/songs/${song}/versions/${String(n).padStart(6, "0")}.json`;

export function syncSchema(sql) {
  sql.exec(`
    CREATE TABLE IF NOT EXISTS sync_blobs (
      hash TEXT PRIMARY KEY, size INTEGER NOT NULL, member_id TEXT NOT NULL, ts INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS sync_versions (
      song TEXT NOT NULL, n INTEGER NOT NULL, parent INTEGER NOT NULL, member_id TEXT NOT NULL,
      name TEXT NOT NULL, ts INTEGER NOT NULL, message TEXT NOT NULL, bytes INTEGER NOT NULL,
      manifest TEXT NOT NULL, PRIMARY KEY (song, n));
    CREATE TABLE IF NOT EXISTS sync_locks (
      song TEXT PRIMARY KEY, member_id TEXT NOT NULL, name TEXT NOT NULL, since INTEGER NOT NULL,
      note TEXT NOT NULL DEFAULT '');
  `);
}

export function validPath(p) {
  if (typeof p !== "string" || !p || p.length > 512) return false;
  if (p.startsWith("/") || p.includes("\\") || /[\x00-\x1f\x7f]/.test(p)) return false;
  const parts = p.split("/");
  if (/^[A-Za-z]:/.test(parts[0])) return false;
  return parts.every((s) => s && s !== "." && s !== "..");
}

function checkFiles(files) {
  if (!files || typeof files !== "object" || Array.isArray(files)) return "files must be an object";
  const entries = Object.entries(files);
  if (!entries.length) return "files is empty";
  if (entries.length > MAX_FILES) return `more than ${MAX_FILES} files`;
  for (const [path, f] of entries) {
    if (!validPath(path)) return `bad path: ${JSON.stringify(path).slice(0, 200)}`;
    if (!f || !HASH_RE.test(f.sha256 || "") || !Number.isSafeInteger(f.size) || f.size < 0)
      return `bad entry for ${path}`;
  }
  return null;
}

const lockInfo = (l) => (l ? { memberId: l.member_id, name: l.name, since: l.since, note: l.note } : null);

// --- inside the Room DO -------------------------------------------------------------------

function head(room, song) {
  const [r] = room.rows("SELECT MAX(n) AS n FROM sync_versions WHERE song = ?", song);
  return r && r.n != null ? r.n : 0;
}

function getLock(room, song) {
  const [l] = room.rows("SELECT * FROM sync_locks WHERE song = ?", song);
  return l || null;
}

// path: "sync/..." with the leading "/sync/" removed; me: the authenticated member row
export async function syncDO(room, req, url, path, me, roomName, now) {
  const p = path.split("/").filter(Boolean).map(decodeURIComponent);

  if (p[0] === "blobs" && p[1] === "missing" && req.method === "POST") {
    const b = await req.json().catch(() => ({}));
    const hashes = Array.isArray(b.hashes) ? [...new Set(b.hashes)] : null;
    if (!hashes || hashes.length > MAX_FILES || !hashes.every((h) => HASH_RE.test(h)))
      return json({ error: "hashes must be a list of sha256 hex" }, 400);
    const have = new Set();
    for (let i = 0; i < hashes.length; i += 100) {
      const chunk = hashes.slice(i, i + 100);
      for (const r of room.rows(`SELECT hash FROM sync_blobs WHERE hash IN (${chunk.map(() => "?").join(",")})`, ...chunk))
        have.add(r.hash);
    }
    return json({ missing: hashes.filter((h) => !have.has(h)) });
  }

  if (p[0] !== "songs") return json({ error: "not found" }, 404);

  if (p.length === 1) {
    const songs = room.rows(`
      SELECT v.song, v.n AS head, v.ts, v.name, v.message FROM sync_versions v
      JOIN (SELECT song, MAX(n) AS n FROM sync_versions GROUP BY song) m ON m.song = v.song AND m.n = v.n
      ORDER BY v.ts DESC`);
    const locks = new Map(room.rows("SELECT * FROM sync_locks").map((l) => [l.song, l]));
    for (const l of locks.keys()) if (!songs.some((s) => s.song === l)) songs.push({ song: l, head: 0 });
    return json(songs.map((s) => ({ ...s, lock: lockInfo(locks.get(s.song)) })));
  }

  const song = p[1];
  if (!SONG_RE.test(song)) return json({ error: "song names: letters, digits, space, _ . - (max 64)" }, 400);

  if (p.length === 2 && req.method === "GET") {
    const limit = Math.max(1, Math.min(500, Number(url.searchParams.get("limit")) || 50));
    const versions = room.rows(
      "SELECT n, parent, name, member_id AS memberId, ts, message, bytes FROM sync_versions WHERE song = ? ORDER BY n DESC LIMIT ?",
      song, limit,
    );
    return json({ song, head: head(room, song), lock: lockInfo(getLock(room, song)), versions });
  }

  if (p[2] === "versions" && p.length === 4 && req.method === "GET") {
    const n = p[3] === "head" ? head(room, song) : Number(p[3]);
    const [v] = room.rows("SELECT manifest FROM sync_versions WHERE song = ? AND n = ?", song, n);
    if (!v) return json({ error: "no such version" }, 404);
    return new Response(v.manifest, { headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" } });
  }

  if (p[2] === "lock" && p.length === 3) {
    const b = req.method === "GET" ? {} : await req.json().catch(() => ({}));
    const cur = getLock(room, song);
    if (req.method === "GET") return json({ lock: lockInfo(cur) });
    if (req.method === "POST") {
      if (cur && cur.member_id !== me.id && !b.force)
        return json({ error: `locked by ${cur.name}`, lock: lockInfo(cur) }, 409);
      const note = String(b.note || "").slice(0, 200);
      room.sql.exec(
        "INSERT OR REPLACE INTO sync_locks (song, member_id, name, since, note) VALUES (?, ?, ?, ?, ?)",
        song, me.id, me.name, cur && cur.member_id === me.id ? cur.since : now, note,
      );
      return json({ lock: lockInfo(getLock(room, song)), tookFrom: cur && cur.member_id !== me.id ? lockInfo(cur) : null });
    }
    if (req.method === "DELETE") {
      if (!cur) return json({ lock: null });
      if (cur.member_id !== me.id && !b.force) return json({ error: `locked by ${cur.name}`, lock: lockInfo(cur) }, 409);
      room.sql.exec("DELETE FROM sync_locks WHERE song = ?", song);
      return json({ lock: null });
    }
  }

  if (p[2] === "versions" && p.length === 3 && req.method === "POST") {
    const raw = await req.text();
    let b;
    try { b = JSON.parse(raw); } catch { return json({ error: "bad json" }, 400); }
    const err = checkFiles(b.files);
    if (err) return json({ error: err }, 400);
    if (!Number.isSafeInteger(b.base) || b.base < 0) return json({ error: "base (the version you started from) required" }, 400);
    const meta = b.meta && typeof b.meta === "object" ? b.meta : {};
    if (JSON.stringify(meta).length > MAX_META_BYTES) return json({ error: "meta too large" }, 400);
    const message = String(b.message || "").trim().slice(0, 2000);

    // no awaits from here to the INSERT: the DO runs this as one atomic step
    const h = head(room, song);
    if (b.base !== h) return json({ error: `version ${h} exists; you started from ${b.base}. Pull first.`, head: h }, 409);
    const cur = getLock(room, song);
    if (cur && cur.member_id !== me.id) return json({ error: `locked by ${cur.name}`, lock: lockInfo(cur) }, 409);
    const hashes = [...new Set(Object.values(b.files).map((f) => f.sha256))];
    const have = new Set();
    for (let i = 0; i < hashes.length; i += 100) {
      const chunk = hashes.slice(i, i + 100);
      for (const r of room.rows(`SELECT hash FROM sync_blobs WHERE hash IN (${chunk.map(() => "?").join(",")})`, ...chunk))
        have.add(r.hash);
    }
    const missing = hashes.filter((x) => !have.has(x));
    if (missing.length) return json({ error: "upload these files first", missing }, 400);

    const n = h + 1;
    const bytes = Object.values(b.files).reduce((s, f) => s + f.size, 0);
    const manifest = JSON.stringify({
      song, n, parent: h, by: { id: me.id, name: me.name }, ts: now, message, files: b.files, meta,
    });
    room.sql.exec(
      "INSERT INTO sync_versions (song, n, parent, member_id, name, ts, message, bytes, manifest) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
      song, n, h, me.id, me.name, now, message, bytes, manifest,
    );
    if (b.release) room.sql.exec("DELETE FROM sync_locks WHERE song = ? AND member_id = ?", song, me.id);
    if (room.env.SYNC) await room.env.SYNC.put(versionKey(roomName, song, n), manifest, {
      httpMetadata: { contentType: "application/json" },
    });
    room.broadcast({ t: "sync", song, n, by: me.name, message });
    return json({ n, ts: now, lock: lockInfo(getLock(room, song)) });
  }

  return json({ error: "not found" }, 404);
}

// internal (Worker -> DO only): record an uploaded blob
export async function syncRecordBlob(room, req, me, now) {
  const b = await req.json();
  room.sql.exec(
    "INSERT OR IGNORE INTO sync_blobs (hash, size, member_id, ts) VALUES (?, ?, ?, ?)", b.hash, b.size, me.id, now,
  );
  return json({ ok: true });
}

// --- in the Worker: file bytes ----------------------------------------------------------------

// rest: path segments after /api/rooms/:room/sync/blobs/
export async function syncBlobs(req, env, roomName, rest, stub, auth) {
  if (!env.SYNC) return json({ error: "sync storage not configured" }, 503);
  const meRes = await stub.fetch(new Request(`https://room/me?room=${roomName}`, { headers: { authorization: auth } }));
  if (!meRes.ok) return json({ error: "unauthorized" }, 401);

  const hash = rest[0] || "";
  if (!HASH_RE.test(hash)) return json({ error: "not found" }, 404);
  const key = blobKey(roomName, hash);
  const record = (size) =>
    stub.fetch(new Request(`https://room/internal/blob?room=${roomName}`, {
      method: "POST",
      headers: { authorization: auth, "content-type": "application/json" },
      body: JSON.stringify({ hash, size }),
    }));

  if (rest.length === 1) {
    if (req.method === "GET" || req.method === "HEAD") {
      const obj = req.method === "HEAD"
        ? await env.SYNC.head(key)
        : await env.SYNC.get(key, { range: req.headers });
      if (!obj) return json({ error: "no such file" }, 404);
      const h = new Headers({ etag: obj.httpEtag, "cache-control": "private, max-age=31536000, immutable",
        "content-type": "application/octet-stream", "accept-ranges": "bytes" });
      if (req.method === "HEAD" || !obj.body) {
        h.set("content-length", String(obj.size));
        return new Response(null, { headers: h });
      }
      if (obj.range && req.headers.has("range")) {
        const off = obj.range.offset ?? 0;
        const len = obj.range.length ?? obj.size - off;
        h.set("content-range", `bytes ${off}-${off + len - 1}/${obj.size}`);
        h.set("content-length", String(len));
        return new Response(obj.body, { status: 206, headers: h });
      }
      h.set("content-length", String(obj.size));
      return new Response(obj.body, { headers: h });
    }
    if (req.method === "PUT") {
      const len = Number(req.headers.get("content-length"));
      if (!Number.isSafeInteger(len) || len < 0) return json({ error: "content-length required" }, 411);
      if (len > MAX_SINGLE_PUT) return json({ error: "too large for one request; use multipart" }, 413);
      const existing = await env.SYNC.head(key);
      if (existing) {
        await req.body?.cancel();
        await record(existing.size);
        return json({ ok: true, existed: true });
      }
      try {
        // R2 checks the SHA-256 itself and rejects the write on a mismatch
        await env.SYNC.put(key, req.body, { sha256: hash });
      } catch (e) {
        return json({ error: `upload rejected: ${String(e.message || e).slice(0, 200)}` }, 400);
      }
      await record(len);
      return json({ ok: true });
    }
    return json({ error: "method not allowed" }, 405);
  }

  // multipart: POST mpu -> {uploadId}; PUT mpu/<id>/<part>; POST mpu/<id>/complete {parts}; DELETE mpu/<id>
  if (rest[1] !== "mpu") return json({ error: "not found" }, 404);
  if (rest.length === 2 && req.method === "POST") {
    const existing = await env.SYNC.head(key);
    if (existing) {
      await record(existing.size);
      return json({ existed: true });
    }
    const up = await env.SYNC.createMultipartUpload(key);
    return json({ uploadId: up.uploadId });
  }
  const uploadId = rest[2] ? decodeURIComponent(rest[2]) : "";
  if (!UPLOAD_ID_RE.test(uploadId)) return json({ error: "bad upload id" }, 400);
  const up = env.SYNC.resumeMultipartUpload(key, uploadId);
  try {
    if (rest.length === 4 && rest[3] !== "complete" && req.method === "PUT") {
      const part = Number(rest[3]);
      if (!Number.isInteger(part) || part < 1 || part > 10000) return json({ error: "bad part number" }, 400);
      const len = Number(req.headers.get("content-length"));
      if (!Number.isSafeInteger(len) || len > MAX_SINGLE_PUT) return json({ error: "bad part size" }, 413);
      const r = await up.uploadPart(part, req.body);
      return json({ partNumber: r.partNumber, etag: r.etag });
    }
    if (rest.length === 4 && rest[3] === "complete" && req.method === "POST") {
      const b = await req.json().catch(() => ({}));
      if (!Array.isArray(b.parts) || !b.parts.length) return json({ error: "parts required" }, 400);
      const obj = await up.complete(b.parts.map((x) => ({ partNumber: Number(x.partNumber), etag: String(x.etag) })));
      await record(obj.size);
      return json({ ok: true, size: obj.size });
    }
    if (rest.length === 3 && req.method === "DELETE") {
      await up.abort();
      return json({ ok: true });
    }
  } catch (e) {
    return json({ error: String(e.message || e).slice(0, 300) }, 400);
  }
  return json({ error: "not found" }, 404);
}

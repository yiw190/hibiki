# Hibiki band sync: server protocol (v0)

Hibiki's band sync (the cloud button in the panel, `hibiki sync` on the command line) talks to a **sync server**
over the HTTP API below. Any server that implements it works. This repo ships one reference implementation
(`live/`: Cloudflare Workers + Durable Objects + R2), but running a server is up to whoever operates it: domain,
TLS, storage, backups, secrets and accounts are the operator's job. This repo holds no deployment of its own.

Three roles:

| Role | Does |
| --- | --- |
| Operator | Runs a server that speaks this protocol, keeps its admin key |
| Admin | Hands out accounts: a band address, a username and a password per member |
| Member | Signs in from the Hibiki panel (grey cloud → Connect) or `hibiki sync login` |

## The model

- A **band** (`room` in the API) is a group of members sharing songs. Name: `[a-z0-9-]{1,32}`.
- A **song** has one straight list of versions, 1, 2, 3, … No branches, no merges, no lock.
- A **version** is a manifest: the project's files (`.RPP` plus the media it uses, project-relative paths) with
  their SHA-256 and size. File bytes are stored once per band, addressed by their hash.
- **Publishing** sends a new manifest with the version it started from (`base`). The server takes it only if `base`
  is still the latest version, so whoever publishes first wins and the other gets a conflict (the panel then offers
  "get theirs" or "keep mine as a new song").
- **Editing hints** say who has unpublished changes. They are hints for the others, never a lock.
- Members' clients poll for news; nothing is pushed into an open project.

## Band address and sign-in

The admin hands out `https://<server>/<band>`, a username and a password.

```
POST /api/rooms/<band>/login        {"username", "password", "device"?}
  200 {"room", "id", "name", "role", "username", "token"}
  401 {"error": "wrong username or password"}
  429 {"error": …}                  too many wrong passwords (the reference server: 5, then 5 minutes)
GET  /api/rooms/<band>/me           → {"room", "id", "name", "role"}
POST /api/rooms/<band>/logout       → {"ok": true}   this token stops working (other devices stay signed in)
```

- `token` is an opaque bearer token per device: `Authorization: Bearer <token>` on every other call. Signing in on a
  second device must not sign out the first. A password reset or a removed account must invalidate all its tokens.
- Clients keep it in `~/.config/reaper-mcp/sync.json` (mode 0600) with the server URL, band, name and member id.
- A band song is named after its project file when it is shared. Renaming the project later keeps the song: the
  next version carries the new file name (`meta.rpp`) and members get the file under that name.
- A project folder remembers which band (`<server>/<band>`) its song belongs to. Signed in to another band, the
  client shows it as that band's song and refuses to publish or get it there; it can be shared as a new song.
- Passwords are stored hashed (the reference server: PBKDF2-SHA256, 100k iterations, random salt).
- **TODO**: sign-in with OAuth / SSO instead of handed-out passwords.

## Errors

Every error is JSON `{"error": "<message for people>", …}` with an HTTP status. `401` = no valid token. Clients
show `error` as is.

## Songs and versions

All paths below are under `/api/rooms/<band>/sync`. Song names: `^[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}$`
(URL-encoded in paths).

```
GET  /songs
  → [{"song", "head", "ts", "name", "message", "editing": [Editing…]}]          newest first
GET  /songs/<song>?limit=50
  → {"song", "head", "editing": [Editing…], "versions": [{"n", "parent", "name", "memberId", "ts", "message", "bytes"}]}
GET  /songs/<song>/versions/<n | head>
  → {"song", "n", "parent", "by": {"id", "name"}, "ts", "message", "files": {path: {"sha256", "size"}}, "meta": {}}
POST /songs/<song>/versions        {"base", "message", "files": {path: {"sha256", "size"}}, "meta"?}
  200 {"n", "ts", "editing"}
  409 {"error", "head", "by"}       base is not the latest version: someone published first
  400 {"error", "missing": [sha256…]}   files not uploaded yet
POST   /songs/<song>/editing       {"base"}  → {"editing": [Editing…]}     "I have unpublished changes"
DELETE /songs/<song>/editing                 → {"editing": [Editing…]}     "not any more"

Editing = {"memberId", "name", "since", "base"}       times are Unix milliseconds
```

Guarantees a server must keep:

1. **Compare-and-set on the head.** A version lands only as `head + 1` of the `base` it names, atomically. Two
   publishes from the same base: one gets `n`, the other `409`, also when the second was still uploading.
2. **No half versions.** A version is accepted only when every file in its manifest is stored, so a reader sees the
   whole new version or the old one.
3. **Immutable, verified files.** A file is stored under its SHA-256 and the server checks the bytes against it.
4. **Hints are hints.** `editing` never blocks anything. Publishing clears its author's hint.

`meta` is for clients (the Hibiki panel records the `.RPP` name, the platform and which tracks went up frozen as
audio for members without a plugin). Servers store it untouched; the reference server caps it at 256 KB.

File paths in manifests: project-relative, `/` separators, no `..`, no absolute paths, at most 512 characters,
at most 10 000 files per version.

## Files

```
POST /blobs/missing                {"hashes": [sha256…]}  → {"missing": [sha256…]}
PUT  /blobs/<sha256>               body = the bytes (Content-Length required)   → {"ok"}
GET  /blobs/<sha256>               Range requests supported (resumed downloads)
HEAD /blobs/<sha256>
```

Large files go in parts (the reference server takes up to 95 MB per request; the client uses 32 MB parts):

```
POST   /blobs/<sha256>/mpu                          → {"uploadId"} (or {"existed": true})
PUT    /blobs/<sha256>/mpu/<uploadId>/<part 1…>     → {"partNumber", "etag"}
POST   /blobs/<sha256>/mpu/<uploadId>/complete      {"parts": [{"partNumber", "etag"}]}  → {"ok", "size"}
DELETE /blobs/<sha256>/mpu/<uploadId>               abort
```

## Admin API (the reference server)

Clients don't use these. `Authorization: Bearer <ADMIN_KEY>` under `/api/admin/rooms/<band>/`:

```
POST   accounts                    {"username", "name"?, "password"?}  → {"id", "name", "username", "password", "server"}
POST   accounts/<username>/password {"password"?}                       → {"username", "password", "server"}  (signs out every device)
DELETE accounts/<username>                                              removes the account (its versions stay)
GET    members                     GET songs
```

A password left out is generated and returned once. The web admin panel at `https://<server>/admin/` does the same
(create, reset, remove, members, songs). `live/admin.py` is the command-line version.

## Running the reference server

`live/` is a Cloudflare Worker. As the operator:

1. Create an R2 bucket and put its name in `live/wrangler.toml` (`bucket_name`).
2. Give it an address: a route / custom domain of your own in `wrangler.toml`, or a `workers.dev` subdomain.
3. `cd live && npm ci && npx wrangler@4 deploy`, then `npx wrangler@4 secret put ADMIN_KEY` (a long random string).
4. Open `https://<your server>/admin/`, sign in with the band name and the admin key, create the members' accounts and
   send each one their band address, username and password.

Test it with `python3 live/scripts/sync_e2e.py http://127.0.0.1:8799 devkey` against a local
`wrangler dev --local --var ADMIN_KEY:devkey`.

### Experimental: the live listening room

The reference server also has a remote listening room (web page, WebRTC signalling, chat, connection stats, TURN;
invite links). It is **experimental and off by default**; `LIVE_ROOM = "on"` under `[vars]` turns it on. Sync does
not depend on it. See `live/README.md`.

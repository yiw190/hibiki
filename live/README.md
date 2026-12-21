# Hibiki Live

Remote listening room: up to 6 people, peer-to-peer WebRTC, Cloudflare for everything else.

- **Media**: browser to browser (STUN `stun.cloudflare.com`; Cloudflare TURN only when `TURN_KEY_ID` / `TURN_KEY_API_TOKEN` are set). Each person sends up to three tracks on their own `sendonly` transceivers: talk (AEC on, 32 kbps), program (no processing, stereo Opus up to 510 kbps, optional RED), screen (`contentHint=detail`). Program and screen share one MediaStream, so they stay in sync.
- **Per listener**: the listener asks the sender for 510/256/128 kbps and sets its own jitter buffer target (`RTCRtpReceiver.jitterBufferTarget`).
- **Backend**: one Worker + one SQLite Durable Object per room (`src/worker.js`): invite links, members, WebSocket signalling (hibernation), chat history, connection stats.
- **Join**: `https://live.yitian.wang/i/<room>/<invite>` → pick a name → the device keeps a member token in localStorage → `/r/<room>`.

## Deploy

```sh
npx wrangler@4 deploy
npx wrangler@4 secret put ADMIN_KEY
# optional TURN:
npx wrangler@4 secret put TURN_KEY_ID
npx wrangler@4 secret put TURN_KEY_API_TOKEN
```

## Admin

```sh
HIBIKI_LIVE_ADMIN_KEY=… python3 admin.py invite --uses 10 --hours 168
python3 admin.py members | online | chat | invites
python3 admin.py stats --minutes 60      # per sender→receiver: rtt, loss, concealment, buffer, path
```

API (bearer `ADMIN_KEY`): `POST /api/admin/rooms/<room>/invites`, `GET …/invites|members|online|chat|stats?since=`, `DELETE …/invites/<code>|members/<id>|stats`.

## Sync (band project versions)

The room's members also share REAPER projects (`hibiki sync`, the panel's Sync chip). Files live in the R2 bucket
`hibiki-sync` (binding `SYNC`) under `<room>/blobs/<sha256>`, one copy per room; the Room DO keeps the version list and
who has unpublished changes. There is no lock: a publish only lands as `base + 1`, so whoever publishes first wins (two
people publishing from v13: one gets v14, the other gets a conflict).

- `PUT /api/rooms/<room>/sync/blobs/<sha256>` (≤ 95 MB; R2 checks the hash), multipart above that:
  `POST …/blobs/<sha>/mpu` → `PUT …/mpu/<uploadId>/<part>` → `POST …/mpu/<uploadId>/complete`. `GET` supports `Range`.
- `POST …/sync/blobs/missing {hashes}`, `GET …/sync/songs`, `GET …/sync/songs/<song>`, `GET …/versions/<n|head>`,
  `POST|DELETE …/songs/<song>/editing {base}`, `POST …/versions {base, message, files, meta}` (409 `{head, by}` when
  `base` isn't the latest; a version clears its author's editing row).
- Workflow (one straight history per song, no branches): saving stays local; the panel's first change marks
  "<name> is editing" for the others (a hint, never a lock) and Publish uploads a version. Nothing is pulled into an open
  project by itself: Get (or opening an older copy from the song list) pulls. When someone published first, `commit`
  answers `{conflict, head, base, by, changed}` (also when it happens mid-upload) and the panel offers "get theirs"
  (pull; local files go to `.hibiki/backup`) or "keep mine as a new song" (`hibiki sync fork <rpp> --song NAME`).
- Notifications: the agent gateway polls `GET …/sync/songs` every 15 s, shows a desktop notification for other
  members' new versions and edits, and serves them to the panel at `GET /api/hibiki/sync?after=<seq>`
  (`hibiki sync watch` prints the same events).
- Tests: `python3 scripts/sync_e2e.py http://127.0.0.1:8799 devkey` against `wrangler dev` (two members, 70 MB
  multipart, no lock (both edit, first publish wins, a lost race mid-upload is a conflict), backup on pull, resumed download, watch events, fork).

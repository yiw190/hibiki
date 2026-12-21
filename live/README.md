# Hibiki sync server (reference implementation)

One Cloudflare Worker that implements the band sync protocol in [`docs/sync-protocol.md`](../docs/sync-protocol.md):
accounts (a band address, a username and a password per member), song versions, editing hints and
content-addressed files, plus a web admin panel. Running it (domain, storage, secrets, accounts) is the operator's
job; nothing here points at a particular deployment.

- `src/worker.js`: routing, one SQLite Durable Object per band (`Room`: members, accounts, sign-in tokens, the admin
  API) and the experimental live room.
- `src/sync.js`: songs, versions, editing hints (in the `Room` DO, so `base + 1` publishes are atomic) and files
  (R2 bucket bound as `SYNC`, `<band>/blobs/<sha256>`, one copy per band).
- `public/admin/`: the admin panel at `https://<server>/admin/`.
- `admin.py`: the same admin tasks from the command line.

## Run your own

See [Running the reference server](../docs/sync-protocol.md#running-the-reference-server). In short: create an R2
bucket and set `bucket_name`, give the Worker an address (your own route in `wrangler.toml`, or `workers.dev`),
`npm ci && npx wrangler@4 deploy`, `npx wrangler@4 secret put ADMIN_KEY`, then create accounts at `/admin/`.

## Accounts

```sh
export HIBIKI_SERVER_URL=https://<your server> HIBIKI_LIVE_ADMIN_KEY=…
python3 admin.py --room my-band add-account sam --name Sam     # prints the band address, username, password
python3 admin.py --room my-band reset-password sam             # new password, signs out sam's devices
python3 admin.py --room my-band remove-account sam
python3 admin.py --room my-band members
```

Members sign in from the Hibiki panel (grey cloud → Connect) or with
`hibiki sync login https://<server>/my-band --user sam`; Account → Sign out in the Band window (or
`hibiki sync logout`) signs that computer out. TODO: OAuth / SSO sign-in.

## How sync behaves

- One straight history per song, no branches, no lock: saving stays local; the panel's first change marks
  "<name> is editing" for the others (a hint) and Publish uploads a version. A publish only lands as `base + 1`, so
  whoever publishes first wins; the other gets `{conflict, head, base, by, changed}` (also when it lost the race
  mid-upload) and the panel offers "get theirs" (local files go to `.hibiki/backup` first) or "keep mine as a new
  song" (`hibiki sync fork <rpp> --song NAME`).
- Nothing is pulled into an open project by itself: Get (or opening an older copy from the song list) pulls.
- Notifications: the agent gateway polls `GET …/sync/songs` every 15 s, shows a desktop notification for other
  members' new versions and edits, and serves them to the panel at `GET /api/hibiki/sync?after=<seq>`
  (`hibiki sync watch` prints the same events).
- Tests: `python3 scripts/sync_e2e.py http://127.0.0.1:8799 devkey` against `wrangler dev --local --var
  ADMIN_KEY:devkey` (accounts and sign-in, two members, 70 MB multipart, first publish wins, a lost race mid-upload,
  backup on pull, resumed download, watch events, fork, admin reset / removal, lockout).

## Experimental: live listening room

Off by default; `LIVE_ROOM = "on"` under `[vars]` in `wrangler.toml` turns it on (sync does not need it). A remote
listening room for up to 6 people, peer-to-peer WebRTC:

- **Media**: browser to browser (STUN `stun.cloudflare.com`; Cloudflare TURN only when `TURN_KEY_ID` /
  `TURN_KEY_API_TOKEN` are set). Each person sends up to three tracks on their own `sendonly` transceivers: talk (AEC
  on, 32 kbps), program (no processing, stereo Opus up to 510 kbps, optional RED), screen (`contentHint=detail`).
  Program and screen share one MediaStream, so they stay in sync.
- **Per listener**: the listener asks the sender for 510/256/128 kbps and sets its own jitter buffer target
  (`RTCRtpReceiver.jitterBufferTarget`).
- **Backend**: in the band's `Room` DO: invite links, WebSocket signalling (hibernation), chat history, connection
  stats.
- **Join**: `https://<server>/i/<band>/<invite>` → pick a name → the device keeps a member token in localStorage →
  `/r/<band>`.
- **Admin**: `admin.py invite --uses 10 --hours 168`, `admin.py online | chat | invites`, `admin.py stats --minutes 60`
  (per sender→receiver: rtt, loss, concealment, buffer, path). API (bearer `ADMIN_KEY`):
  `POST /api/admin/rooms/<band>/invites`, `GET …/invites|online|chat|stats?since=`, `DELETE …/invites/<code>|stats`.
- Optional TURN secrets: `npx wrangler@4 secret put TURN_KEY_ID`, `npx wrangler@4 secret put TURN_KEY_API_TOKEN`.

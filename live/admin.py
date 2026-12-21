#!/usr/bin/env python3
"""Hibiki server admin CLI: accounts (username + password per band), members; for the experimental live room also
invites, chat and a connection-stats summary. The web admin panel at https://<server>/admin/ does the account part.
Env: HIBIKI_SERVER_URL (https://<server>), HIBIKI_LIVE_ADMIN_KEY (the server's ADMIN_KEY)."""
import argparse
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request

BASE = (os.environ.get("HIBIKI_SERVER_URL") or os.environ.get("HIBIKI_LIVE_URL") or "").rstrip("/")
KEY = os.environ.get("HIBIKI_LIVE_ADMIN_KEY", "")


def api(method, path, body=None):
    req = urllib.request.Request(
        f"{BASE}/api/admin/rooms/{path}",
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"authorization": f"Bearer {KEY}", "content-type": "application/json", "user-agent": "hibiki-live-admin"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"{e.code} {e.read().decode()[:300]}")


def ts(ms):
    return time.strftime("%m-%d %H:%M:%S", time.localtime(ms / 1000)) if ms else "-"


def pct(xs, q):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    return xs[min(len(xs) - 1, int(q * (len(xs) - 1) + 0.5))]


def summarize(rows):
    # (receiver, sender, track) -> metric lists
    agg = {}
    for r in rows:
        for peer in (r["report"] or {}).get("peers", {}).values():
            key_base = (r["name"], peer.get("name", "?"))
            for track, e in (peer.get("in") or {}).items():
                a = agg.setdefault(key_base + (track,), {"rtt": [], "loss": [], "conceal": [], "buf": [], "kbps": [], "jit": [], "paths": set(), "freeze": []})
                a["rtt"].append(peer.get("rttMs"))
                a["loss"].append(e.get("lossPct"))
                a["conceal"].append(e.get("concealPct"))
                a["buf"].append(e.get("bufMs"))
                a["kbps"].append(e.get("kbps"))
                a["jit"].append(e.get("jitterMs"))
                a["freeze"].append(e.get("freezes"))
                if peer.get("path"):
                    a["paths"].add(peer["path"])
    print(f"{len(rows)} samples, {ts(rows[0]['ts']) if rows else '-'} .. {ts(rows[-1]['ts']) if rows else '-'}")
    fmt = lambda v: "-" if v is None else (f"{v:.2f}" if isinstance(v, float) else str(v))
    for (rx, tx, track), a in sorted(agg.items()):
        n = len(a["kbps"])
        loss_mean = statistics.fmean([x for x in a["loss"] if x is not None] or [0])
        print(f"\n{tx} -> {rx}  [{track}]  n={n}")
        print(f"  rtt ms      p50 {fmt(pct(a['rtt'], .5))}  p95 {fmt(pct(a['rtt'], .95))}  max {fmt(pct(a['rtt'], 1))}")
        print(f"  loss %      mean {loss_mean:.2f}  p95 {fmt(pct(a['loss'], .95))}  max {fmt(pct(a['loss'], 1))}")
        if any(x is not None for x in a["conceal"]):
            print(f"  concealed % p50 {fmt(pct(a['conceal'], .5))}  p95 {fmt(pct(a['conceal'], .95))}  max {fmt(pct(a['conceal'], 1))}")
        print(f"  jitter ms   p50 {fmt(pct(a['jit'], .5))}  p95 {fmt(pct(a['jit'], .95))}   buffer ms p50 {fmt(pct(a['buf'], .5))}  p95 {fmt(pct(a['buf'], .95))}")
        print(f"  kbps        p50 {fmt(pct(a['kbps'], .5))}  min {fmt(pct(a['kbps'], 0))}")
        if any(x is not None for x in a["freeze"]):
            print(f"  video freezes (cumulative) {fmt(pct(a['freeze'], 1))}")
        print(f"  paths       {' | '.join(sorted(a['paths']))}")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--room", default="studio")
    sub = ap.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add-account", help="create an account; prints the band address, username and password")
    add.add_argument("username")
    add.add_argument("--name", help="display name (default: the username)")
    add.add_argument("--password", help="default: a generated one")
    reset = sub.add_parser("reset-password", help="new password for an account (signs out its devices)")
    reset.add_argument("username")
    reset.add_argument("--password")
    rm_acct = sub.add_parser("remove-account")
    rm_acct.add_argument("username")
    inv = sub.add_parser("invite", help="create an invite link")
    inv.add_argument("--uses", type=int, default=10)
    inv.add_argument("--hours", type=int, default=24 * 7)
    inv.add_argument("--role", choices=["guest", "host"], default="guest")
    inv.add_argument("--note", default="")
    sub.add_parser("invites")
    rm_inv = sub.add_parser("revoke-invite")
    rm_inv.add_argument("code")
    sub.add_parser("members")
    kick = sub.add_parser("revoke-member")
    kick.add_argument("id")
    sub.add_parser("online")
    sub.add_parser("chat")
    st = sub.add_parser("stats", help="summarize connection stats")
    st.add_argument("--minutes", type=int, default=60)
    st.add_argument("--raw", action="store_true")
    sub.add_parser("clear-stats")
    a = ap.parse_args()
    if not KEY:
        sys.exit("HIBIKI_LIVE_ADMIN_KEY is not set")
    if not BASE:
        sys.exit("HIBIKI_SERVER_URL is not set (https://<your server>)")
    r = a.room

    def cred(d):
        print(f"Server:   {d['server']}\nUsername: {d['username']}\nPassword: {d['password']}")

    if a.cmd == "add-account":
        cred(api("POST", f"{r}/accounts", {"username": a.username, "name": a.name, "password": a.password}))
    elif a.cmd == "reset-password":
        cred(api("POST", f"{r}/accounts/{a.username}/password", {"password": a.password}))
    elif a.cmd == "remove-account":
        print(api("DELETE", f"{r}/accounts/{a.username}"))
    elif a.cmd == "invite":
        d = api("POST", f"{r}/invites", {"uses": a.uses, "hours": a.hours, "role": a.role, "note": a.note})
        print(d["url"])
        print(f"{d['role']}, {d['uses']} uses, expires {ts(d['expires'])}")
    elif a.cmd == "invites":
        for i in api("GET", f"{r}/invites"):
            print(f"{i['code']}  {i['role']}  uses_left {i['uses_left']}  expires {ts(i['expires'])}  {i['note'] or ''}")
    elif a.cmd == "revoke-invite":
        print(api("DELETE", f"{r}/invites/{a.code}"))
    elif a.cmd == "members":
        for m in api("GET", f"{r}/members"):
            print(f"{m['id']}  {m['name']:<16} {m.get('username') or '(invite)':<12} {m['role']:<5} {'ONLINE' if m['online'] else '      '}  last {ts(m['last_seen'])}{'  REVOKED' if m['revoked'] else ''}")
    elif a.cmd == "revoke-member":
        print(api("DELETE", f"{r}/members/{a.id}"))
    elif a.cmd == "online":
        print(json.dumps(api("GET", f"{r}/online"), ensure_ascii=False, indent=1))
    elif a.cmd == "chat":
        for c in api("GET", f"{r}/chat"):
            print(f"{ts(c['ts'])}  {c['name']}: {c['text']}")
    elif a.cmd == "stats":
        since = int(time.time() * 1000) - a.minutes * 60_000
        rows = api("GET", f"{r}/stats?since={since}&limit=5000")
        if a.raw:
            print(json.dumps(rows, ensure_ascii=False))
        else:
            summarize(rows)
    elif a.cmd == "clear-stats":
        print(api("DELETE", f"{r}/stats"))


if __name__ == "__main__":
    main()

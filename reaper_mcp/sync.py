"""hibiki sync: share a REAPER project with the band through a Hibiki Live room.

The server (live/src/sync.js) keeps per-song versions (base + 1 only, so nobody overwrites a version they
haven't pulled: whoever publishes first wins, there is no lock), who has unpublished changes (a hint
for the others), and content-addressed files in R2. This side hashes, uploads only
what's missing, downloads only what changed, and keeps a local snapshot in <project dir>/.hibiki/sync.json
so it can tell "I changed this" from "they changed this".
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, FIRST_EXCEPTION, wait

WORKERS = 4  # files moved at once: one HTTPS stream rarely fills an uplink (measured 9.5 MB/s alone, 14.5 with 4)
PART = 32 * 1024 * 1024  # upload part / single PUT ceiling (server allows 95 MB; smaller = cheaper retries)
CONFIG = os.environ.get("HIBIKI_SYNC_CONFIG") or os.path.join(os.path.expanduser("~"), ".config", "reaper-mcp", "sync.json")
STATE_DIR = ".hibiki"
STATE = os.path.join(STATE_DIR, "sync.json")
UA = "hibiki-sync"
SKIP_EXT = (".reapeaks", ".rpp-bak", ".rpp-undo", ".tmp", ".part")


class SyncError(Exception):
    def __init__(self, msg, **extra):
        super().__init__(msg)
        self.extra = extra


# ---------------------------------------------------------------- config / http

def load_config() -> dict:
    try:
        with open(CONFIG, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        raise SyncError("not signed in: run `hibiki sync login <band address> --user <name>`")


def save_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


class Client:
    def __init__(self, cfg: dict):
        self.base = cfg["url"].rstrip("/") + "/api/rooms/" + cfg["room"] + "/sync"
        self.token = cfg["token"]

    def req(self, method, path, body=None, data=None, headers=None, raw=False, timeout=60):
        h = {"authorization": "Bearer " + self.token, "user-agent": UA}
        if body is not None:
            data = json.dumps(body).encode()
            h["content-type"] = "application/json"
        h.update(headers or {})
        r = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            resp = urllib.request.urlopen(r, timeout=timeout)
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read().decode())
            except Exception:
                err = {"error": f"HTTP {e.code}"}
            err["status"] = e.code
            return err if not raw else (e.code, err)
        if raw:
            return resp.status, resp
        with resp:
            return json.loads(resp.read().decode() or "null")

    def song_path(self, song: str) -> str:
        return "/songs/" + urllib.parse.quote(song, safe="")


def ok(r):
    if isinstance(r, dict) and "error" in r:
        raise SyncError(r["error"])
    return r


def retry(fn, what, tries=4):
    for i in range(tries):
        try:
            return fn()
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            if i == tries - 1:
                raise SyncError(f"{what}: {e}")
            time.sleep(2 ** i)


# ---------------------------------------------------------------- project files

FILE_RE = re.compile(rb'^(\s*FILE\s+)("([^"]*)"|(\S+))(.*)$')


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def rel_inside(path: str, root: str):
    """Project-relative path with '/' if path is inside root, else None."""
    p = os.path.normcase(os.path.realpath(path))
    r = os.path.normcase(os.path.realpath(root))
    if p != r and not p.startswith(r.rstrip(os.sep) + os.sep):
        return None
    return os.path.relpath(os.path.realpath(path), os.path.realpath(root)).replace(os.sep, "/")


def normalize_rpp(data: bytes, root: str):
    """Rewrite media FILE lines to project-relative '/' paths. Returns (bytes, [rel paths], [outside paths])."""
    out, refs, outside = [], [], []
    for line in data.split(b"\n"):
        m = FILE_RE.match(line.rstrip(b"\r"))
        if not m:
            out.append(line)
            continue
        raw = (m.group(3) if m.group(3) is not None else m.group(4)).decode("utf-8", "surrogateescape")
        p = raw.replace("\\", "/")
        is_abs = p.startswith("/") or re.match(r"^[A-Za-z]:/", p)
        full = p if is_abs else os.path.join(root, *p.split("/"))
        rel = rel_inside(full, root)
        if rel is None:
            outside.append(raw)
            out.append(line)
            continue
        refs.append(rel)
        cr = b"\r" if line.endswith(b"\r") else b""
        out.append(m.group(1) + b'"' + rel.encode("utf-8", "surrogateescape") + b'"' + m.group(5) + cr)
    return b"\n".join(out), refs, outside


def scan(root: str, rpp_rel: str, snapshot: dict | None = None):
    """Files that make up the project: the .RPP plus every media file it references.
    Returns ({rel: {sha256, size, mtime}}, normalized_rpp_bytes, outside_refs, missing_refs)."""
    snapshot = snapshot or {}
    rpp_path = os.path.join(root, *rpp_rel.split("/"))
    with open(rpp_path, "rb") as f:
        data = f.read()
    norm, refs, outside = normalize_rpp(data, root)
    files, missing = {}, []
    files[rpp_rel] = {"sha256": hashlib.sha256(norm).hexdigest(), "size": len(norm), "local": hashlib.sha256(data).hexdigest()}
    for rel in sorted(set(refs)):
        full = os.path.join(root, *rel.split("/"))
        try:
            st = os.stat(full)
        except FileNotFoundError:
            missing.append(rel)
            continue
        old = snapshot.get(rel)
        if old and old.get("size") == st.st_size and old.get("mtime") == st.st_mtime_ns:
            h = old["sha256"]
        else:
            h = sha256_file(full)
        files[rel] = {"sha256": h, "size": st.st_size, "mtime": st.st_mtime_ns}
    return files, norm, outside, missing


def local_snapshot(root: str, files: dict) -> dict:
    """Snapshot of files just written or hashed: their on-disk sha ("local" when the upload was rewritten)."""
    snap = {}
    for rel, f in files.items():
        full = os.path.join(root, *rel.split("/"))
        try:
            st = os.stat(full)
        except FileNotFoundError:
            continue
        h = f.get("local") or f["sha256"]
        snap[rel] = {"sha256": h, "size": st.st_size, "mtime": st.st_mtime_ns}
    return snap


def changed_paths(root: str, snap: dict) -> list:
    """Paths whose bytes on disk differ from the snapshot (missing counts as changed)."""
    out = []
    for rel, s in snap.items():
        full = os.path.join(root, *rel.split("/"))
        try:
            st = os.stat(full)
        except FileNotFoundError:
            out.append(rel)
            continue
        if st.st_size == s["size"] and st.st_mtime_ns == s["mtime"]:
            continue
        if st.st_size != s["size"] or sha256_file(full) != s["sha256"]:
            out.append(rel)
    return out


# ---------------------------------------------------------------- binding (per project dir)

def find_project(arg: str):
    path = os.path.abspath(os.path.expanduser(arg))
    if os.path.isdir(path):
        st = os.path.join(path, STATE)
        if os.path.exists(st):
            with open(st, encoding="utf-8") as f:
                return path, json.load(f)
        rpps = [n for n in os.listdir(path) if n.lower().endswith(".rpp")]
        if len(rpps) != 1:
            raise SyncError(f"{path}: give the .RPP file (found {len(rpps)} .RPP files)")
        path = os.path.join(path, rpps[0])
    root = os.path.dirname(path)
    st = os.path.join(root, STATE)
    state = {}
    if os.path.exists(st):
        with open(st, encoding="utf-8") as f:
            state = json.load(f)
    state.setdefault("rpp", os.path.basename(path))
    name = os.path.basename(path)
    if state["rpp"] != name:
        if os.path.exists(os.path.join(root, state["rpp"])):
            raise SyncError(f"this folder's band song is {state['rpp']}: open that one, or keep {name} in a folder of its own")
        state["rpp"] = name  # the project was renamed (or saved under a new name and the old file removed): follow it
        if state.get("song"):
            write_state(root, state)
    return root, state


def need_bound(state):
    if not state.get("song"):
        raise SyncError("this project isn't bound to a song yet: `hibiki sync bind <project.RPP> --song NAME`")


def band_of(cfg: dict) -> str:
    return cfg["url"].rstrip("/") + "/" + cfg["room"]


def same_band(cli: Client, cfg: dict, root: str, state: dict) -> bool:
    """Is this bound project a song of the band we're signed in to? Projects bound before the band was recorded
    are adopted unless the server's song is behind them (then it's another band's song of the same name)."""
    if state.get("band"):
        return state["band"] == band_of(cfg)
    info = ok(cli.req("GET", cli.song_path(state["song"]) + "?limit=1"))
    if info["head"] < state.get("base", 0):
        return False
    state["band"] = band_of(cfg)
    write_state(root, state)
    return True


def need_band(cli, cfg, root, state):
    if not same_band(cli, cfg, root, state):
        where = state.get("band") or "another band"
        raise SyncError(f"this project belongs to {where}, and you're signed in to {band_of(cfg)}: sign in to that "
                        "band, or share the project with this one as a new song")


def write_state(root, state):
    save_json(os.path.join(root, STATE), state)


# ---------------------------------------------------------------- transfer

class Progress:
    """Bytes moved so far, for the panel's progress bar: {phase, done, total, files_done, files} as JSON in a file,
    replaced atomically, at most five times a second."""

    def __init__(self, path, phase, total, files):
        self.path, self.phase, self.total, self.files = path, phase, total, files
        self.done = self.files_done = 0
        self.at = 0.0
        self.lock = threading.Lock()
        self.write(True)

    def add(self, n=0, file_done=False):
        with self.lock:
            self.done = min(self.total, self.done + n)
            self.files_done += 1 if file_done else 0
            self.write(file_done)

    def write(self, force=False):
        if not self.path or (not force and time.time() - self.at < 0.2):
            return
        self.at = time.time()
        try:
            save_json(self.path, {"phase": self.phase, "done": self.done, "total": self.total,
                                  "files_done": self.files_done, "files": self.files})
        except OSError:
            pass


def run_parallel(jobs):
    """Run the callables WORKERS at a time; the first error stops the ones not started yet and is raised."""
    if not jobs:
        return
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = [ex.submit(j) for j in jobs]
        done, rest = wait(futs, return_when=FIRST_EXCEPTION)
        for f in rest:
            f.cancel()
        for f in futs:
            if f.done() and not f.cancelled() and f.exception():
                raise f.exception()


def upload(cli: Client, root: str, rel: str, f: dict, norm_rpp: bytes | None, log, tick=lambda n: None):
    h = f["sha256"]
    if norm_rpp is not None:
        def put():
            return cli.req("PUT", f"/blobs/{h}", data=norm_rpp, headers={"content-length": str(len(norm_rpp))})
        r = ok(retry(put, f"upload {rel}"))
        tick(len(norm_rpp))
        return r
    full = os.path.join(root, *rel.split("/"))
    size = f["size"]
    if size <= PART:
        with open(full, "rb") as fh:
            data = fh.read()
        r = ok(retry(lambda: cli.req("PUT", f"/blobs/{h}", data=data, headers={"content-length": str(len(data))}, timeout=600),
                     f"upload {rel}"))
        tick(len(data))
        return r
    r = ok(retry(lambda: cli.req("POST", f"/blobs/{h}/mpu", body={}), f"start upload {rel}"))
    if r.get("existed"):
        tick(size)
        return r
    uid = urllib.parse.quote(r["uploadId"], safe="")
    parts = []
    try:
        with open(full, "rb") as fh:
            n = 0
            while True:
                chunk = fh.read(PART)
                if not chunk:
                    break
                n += 1
                log(f"  part {n}/{(size + PART - 1) // PART} of {rel}")
                p = ok(retry(lambda: cli.req("PUT", f"/blobs/{h}/mpu/{uid}/{n}", data=chunk,
                                             headers={"content-length": str(len(chunk))}, timeout=600), f"upload {rel} part {n}"))
                parts.append({"partNumber": p["partNumber"], "etag": p["etag"]})
                tick(len(chunk))
        return ok(retry(lambda: cli.req("POST", f"/blobs/{h}/mpu/{uid}/complete", body={"parts": parts}), f"finish {rel}"))
    except Exception:
        try:
            cli.req("DELETE", f"/blobs/{h}/mpu/{uid}")
        except Exception:
            pass
        raise


def download(cli: Client, h: str, size: int, dest: str, tick=lambda n: None):
    """Fetch blob h into dest (resumes a .part file, verifies the hash, then renames into place)."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    part = dest + ".part"
    counted = 0

    def at(pos):  # report bytes on disk once each, also across retries
        nonlocal counted
        if pos > counted:
            tick(pos - counted)
            counted = pos
    for attempt in range(4):
        have = os.path.getsize(part) if os.path.exists(part) else 0
        if have > size:
            os.remove(part)
            have = 0
        hasher = hashlib.sha256()
        if have:
            with open(part, "rb") as fh:
                for b in iter(lambda: fh.read(1 << 20), b""):
                    hasher.update(b)
        at(have)
        try:
            if have < size:
                hdr = {"range": f"bytes={have}-"} if have else {}
                status, resp = cli.req("GET", f"/blobs/{h}", headers=hdr, raw=True, timeout=120)
                if status not in (200, 206):
                    raise SyncError(f"download {h[:12]}: {resp.get('error')}")
                if status == 200 and have:
                    have, hasher = 0, hashlib.sha256()
                at(have)
                pos = have
                with resp, open(part, "ab" if have else "wb") as out:
                    for b in iter(lambda: resp.read(1 << 20), b""):
                        out.write(b)
                        hasher.update(b)
                        pos += len(b)
                        at(pos)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)
            continue
        if hasher.hexdigest() == h:
            os.replace(part, dest)
            return
        os.remove(part)
    raise SyncError(f"download {h[:12]}: content didn't match its hash after retries")


# ---------------------------------------------------------------- commands

def out(a, data: dict, text: str):
    if a.json:
        print(json.dumps(data, ensure_ascii=False), flush=True)
    else:
        print(text, flush=True)


def log_fn(a):
    return (lambda s: print(s, file=sys.stderr, flush=True)) if not a.json or a.verbose else (lambda s: None)


def cmd_join(a):
    u = urllib.parse.urlparse(a.invite)
    m = re.match(r"^/i/([a-z0-9-]{1,32})/([A-Za-z0-9_-]+)$", u.path)
    if not m:
        raise SyncError("expected an invite link like https://<server>/i/<room>/<code>")
    url = f"{u.scheme}://{u.netloc}"
    req = urllib.request.Request(
        f"{url}/api/rooms/{m.group(1)}/join", method="POST",
        data=json.dumps({"invite": m.group(2), "name": a.name}).encode(),
        headers={"content-type": "application/json", "user-agent": UA},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            res = json.load(r)
    except urllib.error.HTTPError as e:
        raise SyncError(json.loads(e.read().decode() or "{}").get("error", f"HTTP {e.code}"))
    cfg = save_membership(url, res)
    out(a, {"room": cfg["room"], "name": cfg["name"]}, f"joined room {cfg['room']} as {cfg['name']}")
    return 0


def save_membership(url, res):
    cfg = {"url": url, "room": res["room"], "token": res["token"], "name": res["name"], "id": res["id"]}
    if res.get("username"):
        cfg["username"] = res["username"]
    save_json(CONFIG, cfg)
    try:
        os.chmod(CONFIG, 0o600)
    except OSError:
        pass
    return cfg


def cmd_login(a):
    """Sign in with the band address, username and password the band's admin handed out (TODO: OAuth / SSO)."""
    u = urllib.parse.urlparse(a.server.strip())
    parts = [x for x in u.path.split("/") if x]
    if parts[:1] in (["r"], ["i"]):
        parts = parts[1:]
    if u.scheme not in ("http", "https") or not u.netloc or not parts or not re.match(r"^[a-z0-9-]{1,32}$", parts[0]):
        raise SyncError("expected the band address from your admin, like https://<server>/<band>")
    if a.password_file:
        with open(a.password_file, encoding="utf-8") as f:
            password = f.read().rstrip("\r\n")
    elif not sys.stdin.isatty():
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        import getpass
        password = getpass.getpass("password: ")
    url = f"{u.scheme}://{u.netloc}"
    req = urllib.request.Request(
        f"{url}/api/rooms/{parts[0]}/login", method="POST",
        data=json.dumps({"username": a.user.strip().lower(), "password": password,
                         "device": (os.uname().nodename if hasattr(os, "uname") else "")[:80]}).encode(),
        headers={"content-type": "application/json", "user-agent": UA},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            res = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode() or "{}").get("error")
        except ValueError:
            msg = None
        raise SyncError(msg or f"the server answered HTTP {e.code}: is this the band address from your admin?")
    except (urllib.error.URLError, OSError) as e:
        raise SyncError(f"can't reach {url}: {getattr(e, 'reason', e)}")
    cfg = save_membership(url, res)
    out(a, {"room": cfg["room"], "name": cfg["name"], "username": cfg.get("username")},
        f"signed in to {cfg['room']} as {cfg['name']}")
    return 0


def cmd_logout(a):
    """Sign this computer out: the server forgets this device's token, the local sign-in is deleted."""
    if not os.path.exists(CONFIG):
        out(a, {"signed_out": False}, "not signed in")
        return 0
    cfg = load_config()
    warn = None
    try:
        cli = Client(cfg)
        cli.base = cfg["url"].rstrip("/") + "/api/rooms/" + cfg["room"]
        r = cli.req("POST", "/logout", timeout=15)
        if r.get("error") and r.get("status") != 401:
            warn = r["error"]
    except (SyncError, OSError) as e:
        warn = str(e)
    os.remove(CONFIG)
    msg = f"signed out of {cfg.get('room')}"
    if warn:
        msg += f" on this computer (the server didn't confirm: {warn})"
    out(a, {"signed_out": True, "room": cfg.get("room"), "name": cfg.get("name"), "warning": warn}, msg)
    return 0


def cmd_songs(a):
    cli = Client(load_config())
    songs = ok(cli.req("GET", "/songs"))
    lines = [f"{s['song']:<30} v{s['head']:<4} {s.get('name') or '':<12} "
             + ", ".join(e["name"] + " editing" for e in s.get("editing") or []) for s in songs]
    out(a, {"songs": songs}, "\n".join(lines) or "no songs yet")
    return 0


def cmd_bind(a):
    root, state = find_project(a.project)
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}$", a.song):
        raise SyncError("song names: letters, digits, space, _ . - (max 64)")
    cfg = load_config()
    cli = Client(cfg)
    info = ok(cli.req("GET", cli.song_path(a.song)))
    if a.new and info["head"]:
        raise SyncError(f"the band already has a song called {a.song!r}: pick another name")
    same = state.get("song") == a.song and state.get("band") in (None, band_of(cfg))
    state.update(song=a.song, base=state.get("base", 0) if same else 0, band=band_of(cfg))
    if not same:
        state["files"] = {}
    state.setdefault("snapshot", {})
    write_state(root, state)
    msg = f"bound {state['rpp']} to song {a.song!r} (server has v{info['head']})"
    if info["head"] and not state["base"]:
        msg += "; run `hibiki sync pull` to get it (local changes are backed up first)"
    out(a, {"song": a.song, "head": info["head"], "base": state["base"]}, msg)
    return 0


def cmd_status(a):
    root, state = find_project(a.project)
    if not os.path.exists(CONFIG):
        out(a, {"joined": False, "bound": False}, "not signed in: `hibiki sync login <band address> --user <name>`")
        return 0
    cfg = load_config()
    cli = Client(cfg)
    songs = [{"song": s["song"], "head": s.get("head", 0), "by": s.get("name") or "",
              "ts": max([s.get("ts") or 0] + [e.get("since") or 0 for e in s.get("editing") or []]),
              "editing": others(s.get("editing"), cfg.get("id"))}
             for s in ok(cli.req("GET", "/songs"))]
    songs.sort(key=lambda s: -s["ts"])  # most recently touched first: a new version or someone starting to edit
    other = state.get("song") and not same_band(cli, cfg, root, state)
    if not state.get("song") or other:
        data = {"joined": True, "bound": False, "name": cfg.get("name"), "room": cfg.get("room"),
                "server": cfg.get("url"), "username": cfg.get("username"), "songs": songs}
        if other:
            data.update(other_band=state.get("band") or "", other_song=state["song"])
        out(a, data, f"this project is {state['song']!r} of {state.get('band') or 'another band'}, not of "
            f"{band_of(cfg)}: share it here as a new song (`hibiki sync bind <project.RPP> --new --song NAME`)"
            if other else "not bound: `hibiki sync bind <project.RPP> --song NAME`")
        return 0
    info = ok(cli.req("GET", cli.song_path(state["song"]) + "?limit=10"))
    changed = changed_paths(root, state.get("snapshot", {})) if state.get("snapshot") else None
    data = {"joined": True, "bound": True, "song": state["song"], "base": state.get("base", 0), "head": info["head"],
            "editing": others(info.get("editing"), cfg.get("id")), "changed": changed, "versions": info["versions"],
            "mine_editing": any(e.get("memberId") == cfg.get("id") for e in info.get("editing") or []),
            "me": cfg.get("id"), "name": cfg.get("name"), "room": cfg.get("room"), "server": cfg.get("url"),
            "username": cfg.get("username"), "rpp": os.path.join(root, state["rpp"]), "songs": songs}
    text = [f"song {state['song']}: you have v{data['base']}, server v{info['head']}"
            + (" (pull needed)" if info["head"] > data["base"] else "")]
    text += [f"{e['name']} has unpublished changes since {time.strftime('%m-%d %H:%M', time.localtime(e['since'] / 1000))}"
             for e in data["editing"]]
    text += [
            "local changes: " + ("unknown (never synced)" if changed is None else (", ".join(changed) or "none"))]
    for v in info["versions"]:
        text.append(f"  v{v['n']:<4} {time.strftime('%m-%d %H:%M', time.localtime(v['ts'] / 1000))} {v['name']:<12} {v['message']}")
    out(a, data, "\n".join(text))
    return 0


def others(editing, me) -> list:
    return [e for e in editing or [] if e.get("memberId") != me]


def cmd_editing(a):
    """Tell the band you have unpublished changes (--done: not any more). Only a hint: nothing is locked."""
    root, state = find_project(a.project)
    need_bound(state)
    cfg = load_config()
    cli = Client(cfg)
    need_band(cli, cfg, root, state)
    path = cli.song_path(state["song"]) + "/editing"
    r = ok(cli.req("DELETE", path) if a.done else cli.req("POST", path, body={"base": state.get("base", 0)}))
    data = {"editing": others(r.get("editing"), cfg.get("id"))}
    out(a, data, ("cleared" if a.done else "the band sees you editing")
        + "".join(f"; {e['name']} is editing too" for e in data["editing"]))
    return 0


def conflict(root, state, head, by):
    """Someone published first: the panel offers "get theirs (mine backed up)" or "save mine as a new song"."""
    changed = changed_paths(root, state.get("snapshot", {})) if state.get("snapshot") else None
    return SyncError(f"{by or 'someone'} published v{head} first (you started from v{state.get('base', 0)})",
                     conflict=True, head=head, base=state.get("base", 0), by=by, changed=changed)


def cmd_commit(a):
    log = log_fn(a)
    root, state = find_project(a.project)
    need_bound(state)
    cfg = load_config()
    cli = Client(cfg)
    need_band(cli, cfg, root, state)
    song = state["song"]
    info = ok(cli.req("GET", cli.song_path(song) + "?limit=1"))
    base = state.get("base", 0)
    if info["head"] != base:
        raise conflict(root, state, info["head"], (info.get("versions") or [{}])[0].get("name"))

    files, norm, outside, missing = scan(root, state["rpp"], state.get("snapshot"))
    if outside:
        raise SyncError("media outside the project folder (File > Save project as… with 'Copy all media'): "
                        + "; ".join(outside[:10]))
    if missing:
        raise SyncError("the project uses files that aren't on disk: " + "; ".join(missing[:10]))
    want = ok(cli.req("POST", "/blobs/missing", body={"hashes": sorted({f['sha256'] for f in files.values()})}))["missing"]
    todo = [(rel, f) for rel, f in files.items() if f["sha256"] in set(want)]
    seen, uniq = set(), []
    for rel, f in todo:
        if f["sha256"] not in seen:
            seen.add(f["sha256"])
            uniq.append((rel, f))
    sent = sum(f["size"] for _, f in uniq)
    prog = Progress(a.progress, "upload", sent, len(uniq))

    def job(i, rel, f):
        def go():
            log(f"upload {i}/{len(uniq)} {rel} ({f['size'] / 1e6:.1f} MB)")
            upload(cli, root, rel, f, norm if rel == state["rpp"] else None, log, prog.add)
            prog.add(file_done=True)
        return go
    run_parallel([job(i, rel, f) for i, (rel, f) in enumerate(uniq, 1)])
    manifest = {rel: {"sha256": f["sha256"], "size": f["size"]} for rel, f in files.items()}
    if manifest == state.get("files") and not a.allow_empty:
        raise SyncError(f"nothing changed since v{base}")
    meta = {"rpp": state["rpp"], "platform": sys.platform}
    if a.meta:
        meta.update(json.loads(a.meta))
    if a.meta_file:
        with open(a.meta_file, encoding="utf-8") as fh:
            meta.update(json.load(fh))
    r = cli.req("POST", cli.song_path(song) + "/versions",
                body={"base": base, "message": a.message or "", "files": manifest, "meta": meta})
    if isinstance(r, dict) and r.get("status") == 409 and "head" in r:  # published while we were uploading
        raise conflict(root, state, r["head"], r.get("by"))
    ok(r)
    state.update(base=r["n"], files=manifest, snapshot=local_snapshot(root, files), band=band_of(cfg))
    write_state(root, state)
    out(a, {"n": r["n"], "uploaded": len(seen), "bytes": sent, "files": len(files)},
        f"published v{r['n']}: {len(files)} files, uploaded {len(seen)} ({sent / 1e6:.1f} MB)")
    return 0


def cmd_pull(a):
    log = log_fn(a)
    root, state = find_project(a.project)
    need_bound(state)
    cfg = load_config()
    cli = Client(cfg)
    need_band(cli, cfg, root, state)
    song = state["song"]
    ver = "head" if a.version is None else str(a.version)
    man = ok(cli.req("GET", cli.song_path(song) + "/versions/" + ver))
    new = man["files"]
    old = state.get("files", {})
    snap = state.get("snapshot", {})
    rpp = (man.get("meta") or {}).get("rpp") or state["rpp"]

    def disk_sha(rel):
        full = os.path.join(root, *rel.split("/"))
        if not os.path.exists(full):
            return None
        s = snap.get(rel)
        st = os.stat(full)
        if s and s["size"] == st.st_size and s["mtime"] == st.st_mtime_ns:
            return s["sha256"]
        return sha256_file(full)

    to_get, to_delete, at_risk = [], [], []
    for rel in sorted(set(new) | set(old)):
        cur = disk_sha(rel)
        if rel in new and cur == new[rel]["sha256"]:
            continue
        if rel in new:
            to_get.append((rel, new[rel]))
        elif cur is not None:
            to_delete.append(rel)
        else:
            continue
        if cur is not None and (rel not in snap or snap[rel]["sha256"] != cur):
            at_risk.append(rel)  # local bytes that no version on the server has
    backup = None
    if at_risk:
        backup = os.path.join(root, STATE_DIR, "backup", time.strftime("%Y%m%d-%H%M%S"))
        for rel in at_risk:
            dst = os.path.join(backup, *rel.split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(os.path.join(root, *rel.split("/")), dst)
        log(f"backed up {len(at_risk)} local files to {backup}")

    have = {}  # reuse identical bytes already on disk instead of downloading
    for rel, s in snap.items():
        have.setdefault(s["sha256"], rel)
    total = sum(f["size"] for _, f in to_get)
    fetch = []
    for rel, f in to_get:
        dest = os.path.join(root, *rel.split("/"))
        src = have.get(f["sha256"])
        srcp = os.path.join(root, *src.split("/")) if src else None
        if srcp and srcp != dest and os.path.exists(srcp) and sha256_file(srcp) == f["sha256"]:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copy2(srcp, dest)
            continue
        fetch.append((rel, f, dest))
    prog = Progress(getattr(a, "progress", None), "download", sum(f["size"] for _, f, _ in fetch), len(fetch))

    def job(i, rel, f, dest):
        def go():
            log(f"download {i}/{len(fetch)} {rel} ({f['size'] / 1e6:.1f} MB)")
            download(cli, f["sha256"], f["size"], dest, prog.add)
            prog.add(file_done=True)
        return go
    run_parallel([job(i, *x) for i, x in enumerate(fetch, 1)])
    for rel in to_delete:
        os.remove(os.path.join(root, *rel.split("/")))

    state.update(base=man["n"], files=new, rpp=rpp, band=band_of(cfg))
    state["snapshot"] = local_snapshot(root, new)
    write_state(root, state)
    if a.version is None:  # at the latest with no changes of our own left: no longer editing
        cli.req("DELETE", cli.song_path(song) + "/editing")
    out(a, {"n": man["n"], "by": man["by"]["name"], "message": man.get("message", ""), "downloaded": len(to_get),
            "bytes": total, "deleted": to_delete, "backup": backup, "rpp": os.path.join(root, rpp), "meta": man.get("meta", {})},
        f"now at v{man['n']} ({man['by']['name']}: {man.get('message', '')}); downloaded {len(to_get)} files "
        f"({total / 1e6:.1f} MB)" + (f"; your previous files are in {backup}" if backup else ""))
    return 0


def cmd_clone(a):
    cfg = load_config()
    cli = Client(cfg)
    man = ok(cli.req("GET", cli.song_path(a.song) + "/versions/head"))
    root = os.path.abspath(os.path.expanduser(a.dir))
    if os.path.exists(root) and os.listdir(root):
        raise SyncError(f"{root} isn't empty")
    os.makedirs(root, exist_ok=True)
    rpp = (man.get("meta") or {}).get("rpp")
    if not rpp:
        raise SyncError("that version has no project file")
    write_state(root, {"rpp": rpp, "song": a.song, "base": 0, "files": {}, "snapshot": {}, "band": band_of(cfg)})
    a.project, a.version = root, None
    return cmd_pull(a)


SONGS_DIR = os.path.join(os.path.expanduser("~"), "Documents", "Hibiki Songs")


def cmd_open(a):
    """The folder for a band song: an existing copy of it is reused as is (the panel pulls it if it's behind and
    untouched), otherwise the song is cloned into a new folder under ~/Documents/Hibiki Songs."""
    base = os.path.join(os.path.abspath(os.path.expanduser(a.dir or SONGS_DIR)), a.song)
    band = band_of(load_config())
    for i in range(1, 100):
        root = base if i == 1 else f"{base} {i}"
        st = os.path.join(root, STATE)
        if os.path.exists(st):
            with open(st, encoding="utf-8") as f:
                state = json.load(f)
            if (state.get("song") == a.song and state.get("band") == band
                    and os.path.exists(os.path.join(root, state.get("rpp", "")))):
                out(a, {"rpp": os.path.join(root, state["rpp"]), "cloned": False}, os.path.join(root, state["rpp"]))
                return 0
        if not os.path.exists(root) or not os.listdir(root):
            break
    else:
        raise SyncError(f"no free folder for {a.song!r} in {os.path.dirname(base)}")
    a.dir, a.version = root, None
    return cmd_clone(a)


def cmd_baseline(a):
    """The panel restored live tracks (or thawed frozen ones) right after a commit/pull: the .RPP on disk now
    stands for the synced version, so it mustn't count as a local change."""
    root, state = find_project(a.project)
    need_bound(state)
    rpp = state["rpp"]
    full = os.path.join(root, *rpp.split("/"))
    st = os.stat(full)
    state.setdefault("snapshot", {})[rpp] = {"sha256": sha256_file(full), "size": st.st_size, "mtime": st.st_mtime_ns}
    write_state(root, state)
    out(a, {"ok": True}, "the saved project counts as v%d" % state.get("base", 0))
    return 0


def cmd_fork(a):
    """Save this project as a new song (the way out when someone else published first): the folder is
    rebound to the new name and committed as its v1; the old song keeps its own history."""
    root, state = find_project(a.project)
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}$", a.song):
        raise SyncError("song names: letters, digits, space, _ . - (max 64)")
    cfg = load_config()
    cli = Client(cfg)
    info = ok(cli.req("GET", cli.song_path(a.song) + "?limit=1"))
    if info["head"]:
        raise SyncError(f"a song called {a.song!r} already exists: pick another name")
    before = dict(state)
    state.update(song=a.song, base=0, files={}, band=band_of(cfg))
    write_state(root, state)
    a.allow_empty = True
    try:
        return cmd_commit(a)
    except Exception:
        write_state(root, before)
        raise


def room_songs(cli: Client) -> dict:
    """{song: {"head", "name", "message", "ts", "editing"}} for the whole room (one cheap request)."""
    return {s["song"]: s for s in ok(cli.req("GET", "/songs", timeout=20))}


def song_events(prev: dict, cur: dict, me: str, my_name: str = "") -> list:
    """What other members did between two room_songs() readings: new versions, someone starting to edit."""
    ev = []
    for song, s in cur.items():
        p = prev.get(song) or {}
        if (s.get("head") or 0) > (p.get("head") or 0) and s.get("name") != my_name:
            ev.append({"kind": "version", "song": song, "n": s["head"], "by": s.get("name"), "message": s.get("message") or ""})
        was = {e.get("memberId") for e in p.get("editing") or []}
        for e in others(s.get("editing"), me):
            if e.get("memberId") not in was:
                ev.append({"kind": "editing", "song": song, "by": e.get("name")})
    return ev


def cmd_watch(a):
    """Print other members' activity as JSON lines (the gateway runs the same loop and shows notifications)."""
    cfg = load_config()
    cli = Client(cfg)
    prev = room_songs(cli)
    out(a, {"songs": prev}, f"watching room {cfg['room']} ({len(prev)} songs)")
    while True:
        time.sleep(a.every)
        try:
            cur = room_songs(cli)
        except (SyncError, OSError) as e:
            print(json.dumps({"error": str(e)}), flush=True)
            continue
        for e in song_events(prev, cur, cfg.get("id"), cfg.get("name", "")):
            print(json.dumps(e, ensure_ascii=False), flush=True)
        prev = cur
        if a.once:
            return 0


def parser():
    ap = argparse.ArgumentParser(prog="hibiki sync", description="share a REAPER project with your band")
    ap.add_argument("--json", action="store_true", help="machine-readable output (for the panel)")
    ap.add_argument("-v", "--verbose", action="store_true", help="progress on stderr even with --json")
    ap.add_argument("--progress", metavar="FILE", help="keep upload / download progress in this JSON file (for the panel)")
    sub = ap.add_subparsers(dest="cmd")
    lg = sub.add_parser("login", help="sign in with the band address, username and password from your admin")
    lg.add_argument("server", help="band address, e.g. https://<server>/<band>")
    lg.add_argument("--user", required=True)
    lg.add_argument("--password-file", help="read the password from this file (else stdin, else a prompt)")
    lg.set_defaults(fn=cmd_login)
    lo = sub.add_parser("logout", help="sign this computer out of the band")
    lo.set_defaults(fn=cmd_logout)
    j = sub.add_parser("join", help="join a room with an invite link (live room invites)")
    j.add_argument("invite")
    j.add_argument("--name", required=True)
    j.set_defaults(fn=cmd_join)
    s = sub.add_parser("songs", help="list the room's songs")
    s.set_defaults(fn=cmd_songs)
    b = sub.add_parser("bind", help="tie a project (.RPP) to a song name")
    b.add_argument("project")
    b.add_argument("--song", required=True)
    b.add_argument("--new", action="store_true", help="refuse a song name the room already has")
    b.set_defaults(fn=cmd_bind)
    cl = sub.add_parser("clone", help="download a song into a new empty folder")
    cl.add_argument("song")
    cl.add_argument("dir")
    cl.set_defaults(fn=cmd_clone)
    op = sub.add_parser("open", help="get a band song into its own folder (reuses an existing copy)")
    op.add_argument("song")
    op.add_argument("--dir", help="parent folder (default ~/Documents/Hibiki Songs)")
    op.set_defaults(fn=cmd_open)
    st = sub.add_parser("status", help="versions, who is editing, local changes")
    st.add_argument("project")
    st.set_defaults(fn=cmd_status)
    ed = sub.add_parser("editing", help="tell the band you have unpublished changes (--done: not any more)")
    ed.add_argument("project")
    ed.add_argument("--done", action="store_true")
    ed.set_defaults(fn=cmd_editing)
    c = sub.add_parser("commit", help="publish the saved project as the next version (first to publish wins)")
    c.add_argument("project")
    c.add_argument("-m", "--message", default="")
    c.add_argument("--allow-empty", action="store_true")
    c.add_argument("--meta", help=argparse.SUPPRESS)  # JSON merged into the version's meta (panel: frozen tracks)
    c.add_argument("--meta-file", help=argparse.SUPPRESS)
    c.set_defaults(fn=cmd_commit)
    fk = sub.add_parser("fork", help="save the project as a new song (when someone else got there first)")
    fk.add_argument("project")
    fk.add_argument("--song", required=True)
    fk.add_argument("-m", "--message", default="")
    fk.add_argument("--meta", help=argparse.SUPPRESS)
    fk.add_argument("--meta-file", help=argparse.SUPPRESS)
    fk.set_defaults(fn=cmd_fork)
    w = sub.add_parser("watch", help="print other members' new versions and edits as they happen")
    w.add_argument("--every", type=float, default=15)
    w.add_argument("--once", action="store_true", help=argparse.SUPPRESS)
    w.set_defaults(fn=cmd_watch)
    bl = sub.add_parser("baseline", help=argparse.SUPPRESS)
    bl.add_argument("project")
    bl.set_defaults(fn=cmd_baseline)
    p = sub.add_parser("pull", help="get the latest version (your changed files are backed up first)")
    p.add_argument("project")
    p.add_argument("--version", type=int)
    p.set_defaults(fn=cmd_pull)
    return ap


def main(argv: list) -> int:
    ap = parser()
    a = ap.parse_args(argv)
    if not getattr(a, "fn", None):
        ap.print_help()
        return 2
    try:
        return a.fn(a)
    except SyncError as e:
        if a.json:
            print(json.dumps({"error": str(e), **e.extra}, ensure_ascii=False))
        else:
            print(f"hibiki sync: {e}", file=sys.stderr)
        return 1

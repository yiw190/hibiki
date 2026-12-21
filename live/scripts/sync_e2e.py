"""Two-member end-to-end test of `hibiki sync` (accounts, login, versions, editing hints, conflicts) against a local
`wrangler dev` (or a deployed server with a throwaway room).
usage: python3 live/scripts/sync_e2e.py http://127.0.0.1:8799 <admin key> [room]"""
import hashlib, json, os, shutil, subprocess, sys, tempfile, urllib.error, urllib.request

BASE, KEY = sys.argv[1], sys.argv[2]
ROOM = sys.argv[3] if len(sys.argv) > 3 else "synctest"
REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TMP = tempfile.mkdtemp(prefix="hsync-")
SONG = "E2E Song %d" % os.getpid()


def http(method, path, body=None, token=None):
    h = {"user-agent": "hibiki-sync-e2e"}
    if body is not None:
        h["content-type"] = "application/json"
    if token:
        h["authorization"] = f"Bearer {token}"
    r = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body is not None else None, method=method, headers=h)
    try:
        with urllib.request.urlopen(r) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw.startswith(("{", "[")) else raw)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        return e.code, (json.loads(raw) if raw.startswith(("{", "[")) else raw)


def admin(path, body=None, method="POST"):
    code, r = http(method, f"/api/admin/rooms/{ROOM}/{path}", body, KEY)
    if code >= 400:
        raise SystemExit(f"admin {path}: {code} {r}")
    return r


def run(who, *args, ok=True, stdin=None):
    env = dict(os.environ, HOME=os.path.join(TMP, who), PYTHONPATH=REPO)
    env.pop("HIBIKI_SYNC_CONFIG", None)
    p = subprocess.run([sys.executable, "-m", "reaper_mcp.cli", "sync", "--json", *args], env=env,
                       capture_output=True, text=True, input=stdin)
    res = json.loads(p.stdout.strip().splitlines()[-1]) if p.stdout.strip() else {}
    if ok and p.returncode:
        raise SystemExit(f"{who} {args} failed: {res} {p.stderr[-500:]}")
    if not ok and not p.returncode:
        raise SystemExit(f"{who} {args} should have failed: {res}")
    print(f"{who:5} {' '.join(args[:1])}: {res}")
    return res


def sha(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def check(cond, msg):
    if not cond:
        raise SystemExit("FAIL: " + msg)
    print("  ok:", msg)


# accounts: the admin hands out the band address, a username and a password; members sign in with them
creds = {}
for who in ("alice", "bob"):
    os.makedirs(os.path.join(TMP, who))
    c = admin("accounts", {"username": f"{who}{os.getpid()}", "name": who.title()})
    check(c["server"].endswith("/" + ROOM) and len(c["password"]) >= 16, f"account for {who}: band address + generated password")
    creds[who] = c
    run(who, "login", BASE + "/" + ROOM, "--user", c["username"], stdin=c["password"] + "\n")
code, r = http("POST", f"/api/admin/rooms/{ROOM}/accounts", {"username": creds["bob"]["username"]}, KEY)
check(code == 409, "a username can't be taken twice")
r = run("bob", "login", BASE + "/" + ROOM, "--user", creds["bob"]["username"], ok=False, stdin="wrong-password\n")
check("wrong username or password" in r["error"], "a wrong password is refused")
code, me = http("GET", f"/api/rooms/{ROOM}/me", token=json.load(open(os.path.join(TMP, "bob", ".config", "reaper-mcp", "sync.json")))["token"])
check(code == 200 and me["name"] == "Bob", "a refused login leaves the earlier sign-in alone")
code, r = http("GET", f"/api/rooms/{ROOM}/ws", token=json.load(open(os.path.join(TMP, "bob", ".config", "reaper-mcp", "sync.json")))["token"])
check(code == 404, "the live room (experimental) is off by default")
code, page = http("GET", "/admin/")
check(code == 200 and "Hibiki admin" in page, "the admin panel is served")
code, page = http("GET", "/")
check(code == 503, "no room page while the live room is off")

A = os.path.join(TMP, "alice", "proj")
os.makedirs(os.path.join(A, "Audio"))
open(os.path.join(A, "Audio", "a.wav"), "wb").write(os.urandom(1000))
big = os.path.join(A, "Audio", "big take.wav")
with open(big, "wb") as f:
    for _ in range(70):
        f.write(os.urandom(1 << 20))
rpp = os.path.join(A, "Song.RPP")
open(rpp, "w").write(f'''<REAPER_PROJECT 0.1 "7.0"
  TITLE "{SONG}"
  <TRACK
    <ITEM
      <SOURCE WAVE
        FILE "Audio/a.wav"
      >
    >
    <ITEM
      <SOURCE WAVE
        FILE "{big}"
      >
    >
  >
>
''')
open(os.path.join(A, "Song.RPP-bak"), "w").write("junk")
open(os.path.join(A, "render.mp3"), "w").write("not part of the project")

run("alice", "bind", rpp, "--song", SONG)
pg = os.path.join(TMP, "progress.json")
r = run("alice", "--progress", pg, "commit", rpp, "-m", "first")
check(r["n"] == 1 and r["files"] == 3, "v1 has the RPP + 2 media files (no backups/renders)")
pr = json.load(open(pg))
check(pr["phase"] == "upload" and pr["done"] == pr["total"] == r["bytes"] and pr["files_done"] == pr["files"] == 3,
      "the progress file ends at every byte and file sent (4 files at once)")
run("alice", "commit", rpp, "-m", "again", ok=False)

B = os.path.join(TMP, "bob", "proj")
pg2 = os.path.join(TMP, "progress2.json")
r = run("bob", "--progress", pg2, "clone", SONG, B)
check(sha(os.path.join(B, "Audio", "big take.wav")) == sha(big), "70 MB multipart file arrives intact")
pr = json.load(open(pg2))
check(pr["phase"] == "download" and pr["done"] == pr["total"] == r["bytes"] and pr["files_done"] == pr["files"] == 3,
      "download progress ends at every byte and file")
text = open(os.path.join(B, "Song.RPP")).read()
check('FILE "Audio/big take.wav"' in text and TMP not in text, "absolute media path became project-relative")
check(not os.path.exists(os.path.join(B, "render.mp3")), "unreferenced files stay local")

run("bob", "editing", B)
r = run("alice", "editing", rpp)
check([e["name"] for e in r["editing"]] == ["Bob"], "no lock: both can be editing, and each sees the other")
r = run("alice", "status", rpp)
check(r["mine_editing"] is True and [e["name"] for e in r["editing"]] == ["Bob"], "status: who else edits, and me")
run("alice", "editing", rpp, "--done")
open(os.path.join(B, "Audio", "c.wav"), "wb").write(os.urandom(5000))
open(os.path.join(B, "Song.RPP"), "w").write(text.replace('FILE "Audio/a.wav"', 'FILE "Audio/c.wav"'))
r = run("bob", "commit", B, "-m", "swap a for c")
check(r["n"] == 2 and r["uploaded"] == 2, "v2 uploads only the new RPP and c.wav")
r = run("alice", "status", rpp)
check(r["editing"] == [], "publishing clears Bob's editing hint")

open(rpp, "a").write("# alice's unsynced edit\n")
r = run("alice", "commit", rpp, "-m", "stale", ok=False)
check(r.get("conflict") and r["head"] == 2 and r["base"] == 1 and r["by"] == "Bob" and r["changed"] == ["Song.RPP"],
      "stale commit is a conflict with who/what (panel: discard mine or save as new song)")
r = run("alice", "pull", rpp)
check(r["n"] == 2 and r["backup"] and os.path.exists(os.path.join(r["backup"], "Song.RPP")), "Alice's unsynced RPP backed up")
check(not os.path.exists(os.path.join(A, "Audio", "a.wav")), "a.wav (dropped in v2, unchanged locally) deleted")
check(sha(os.path.join(A, "Audio", "c.wav")) == sha(os.path.join(B, "Audio", "c.wav")), "c.wav arrived")
r = run("alice", "status", rpp)
check(r["base"] == 2 and r["head"] == 2 and r["changed"] == [] and r["editing"] == [] and r["mine_editing"] is False,
      "clean status after pull")

# resume: leave half a file as .part and pull again
os.remove(os.path.join(A, "Audio", "big take.wav"))
data = open(big if os.path.exists(big) else os.path.join(B, "Audio", "big take.wav"), "rb").read()
open(os.path.join(A, "Audio", "big take.wav.part"), "wb").write(data[: 30 << 20])
r = run("alice", "pull", rpp)
check(r["downloaded"] == 1 and sha(os.path.join(A, "Audio", "big take.wav")) == hashlib.sha256(data).hexdigest(), "resumed download")
r = run("bob", "pull", B)
check(r["downloaded"] == 0 and not r["backup"], "Bob is already current")

# watch: Bob hears Alice's new version; his own commits stay quiet
w = subprocess.Popen([sys.executable, "-m", "reaper_mcp.cli", "sync", "--json", "watch", "--every", "4", "--once"],
                     env=dict(os.environ, HOME=os.path.join(TMP, "bob"), PYTHONPATH=REPO), stdout=subprocess.PIPE, text=True)
first = w.stdout.readline()
open(rpp, "a").write("# alice v3\n")
run("alice", "commit", rpp, "-m", "alice v3")
run("bob", "pull", B)
run("bob", "editing", B)
events = [json.loads(x) for x in w.communicate(timeout=30)[0].splitlines() if x.strip()]
print("  watch:", events)
check({"kind": "version", "song": SONG, "n": 3, "by": "Alice", "message": "alice v3"} in events, "watch reports Alice's v3 to Bob")
check(not any(e.get("by") == "Bob" for e in events), "watch doesn't report Bob's own editing")

# race: both edit v3, Bob publishes first; Alice's publish is a conflict and goes out as a new song instead
open(rpp, "a").write("# alice's idea\n")
open(os.path.join(B, "Song.RPP"), "a").write("# bob v4\n")
run("bob", "commit", B, "-m", "bob v4")
r = run("alice", "commit", rpp, "-m", "idea", ok=False)
check(r.get("conflict") and r["head"] == 4 and r["by"] == "Bob", "the later publish is a conflict naming Bob")
sys.path.insert(0, REPO)
os.environ["HIBIKI_SYNC_CONFIG"] = os.path.join(TMP, "alice", ".config", "reaper-mcp", "sync.json")
from reaper_mcp import sync as S  # noqa: E402
cli = S.Client(S.load_config())
man = cli.req("GET", cli.song_path(SONG) + "/versions/3")
r = cli.req("POST", cli.song_path(SONG) + "/versions", body={"base": 3, "message": "late", "files": man["files"]})
check(r.get("status") == 409 and r.get("head") == 4 and r.get("by") == "Bob",
      "a publish that loses the race mid-upload is refused with who won (the CLI turns it into a conflict)")
r = run("alice", "fork", rpp, "--song", SONG + " alt", "-m", "idea")
check(r["n"] == 1, "fork publishes v1 of the new song")
r = run("alice", "status", rpp)
check(r["song"] == SONG + " alt" and r["base"] == 1 and r["changed"] == [], "Alice's folder now follows the new song")
r = run("alice", "fork", rpp, "--song", SONG, ok=False)
check("already exists" in r["error"], "fork refuses an existing song name")
r = run("alice", "status", rpp)
check(r["song"] == SONG + " alt", "a refused fork leaves the binding alone")

# share-as-new never takes over an existing song; open reuses a copy or clones into ~/Documents/Hibiki Songs
C = os.path.join(TMP, "alice", "other")
os.makedirs(C)
open(os.path.join(C, "Other.RPP"), "w").write("<REAPER_PROJECT\n>\n")
r = run("alice", "bind", C, "--new", "--song", SONG, ok=False)
check("already has a song" in r["error"], "bind --new refuses an existing song name")
r = run("alice", "status", C)
check(r["bound"] is False and any(x["song"] == SONG and x["head"] >= 3 for x in r["songs"]),
      "status lists the room's songs with their version")
ts = [x["ts"] for x in r["songs"]]
check(ts == sorted(ts, reverse=True) and r["songs"][0]["song"] == SONG + " alt",
      "songs come most recently touched first")
r = run("bob", "open", SONG)
check(r["rpp"] == os.path.join(B, "Song.RPP") or r["rpp"].endswith("Song.RPP"), "open answers a project file")
first = r["rpp"]
check(os.path.join(TMP, "bob", "Documents", "Hibiki Songs") in first and r.get("n") == 4, "open clones into Hibiki Songs")
r = run("bob", "open", SONG)
check(r["rpp"] == first and r["cloned"] is False, "open again reuses that copy")

# a project remembers its band: signed in to another band, it isn't passed off as that band's song
ROOM2 = ROOM + "-b"
code, c2 = http("POST", f"/api/admin/rooms/{ROOM2}/accounts", {"username": "alice2", "name": "Alice"}, KEY)
cfgp = os.path.join(TMP, "alice", ".config", "reaper-mcp", "sync.json")
saved = open(cfgp).read()
run("alice", "login", BASE + "/" + ROOM2, "--user", "alice2", stdin=c2["password"] + "\n")
r = run("alice", "status", rpp)
check(r["bound"] is False and r["other_band"].endswith("/" + ROOM) and r["other_song"] == SONG + " alt",
      "after switching bands the project shows as another band's song")
check("belongs to" in run("alice", "commit", rpp, "-m", "x", ok=False)["error"]
      and "belongs to" in run("alice", "pull", rpp, ok=False)["error"], "publish / get refuse another band's song")
run("alice", "bind", rpp, "--new", "--song", SONG)
r = run("alice", "commit", rpp, "-m", "in the other band")
check(r["n"] == 1, "shared with the new band: v1 of its own song (same name, other band)")
stp = os.path.join(A, ".hibiki", "sync.json")
st = json.load(open(stp))
st.pop("band")
st["base"] = 4
json.dump(st, open(stp, "w"))
r = run("alice", "status", rpp)
check(r["bound"] is False and r["other_band"] == "", "an old binding (no band) ahead of this band's song: another band's")
st["base"] = 1
json.dump(st, open(stp, "w"))
r = run("alice", "status", rpp)
check(r["bound"] is True and json.load(open(stp))["band"].endswith("/" + ROOM2), "an old binding that fits is adopted")
open(cfgp, "w").write(saved)
r = run("alice", "status", rpp)
check(r["bound"] is False and r["other_band"].endswith("/" + ROOM2), "and back in the first band it's the other band's")

# renaming the project file keeps its song; the band gets the new name; a second .RPP next to it is refused
F = os.path.dirname(first)
os.rename(first, os.path.join(F, "Renamed.RPP"))
r = run("bob", "status", os.path.join(F, "Renamed.RPP"))
check(r["bound"] and r["song"] == SONG and r["rpp"].endswith("Renamed.RPP"), "a renamed project still follows its song")
r = run("bob", "commit", os.path.join(F, "Renamed.RPP"), "-m", "renamed")
G = os.path.join(TMP, "bob", "renamed-clone")
run("bob", "clone", SONG, G)
check(os.path.exists(os.path.join(G, "Renamed.RPP")) and not os.path.exists(os.path.join(G, "Song.RPP")),
      "the band gets the project under its new name")
shutil.copy(os.path.join(F, "Renamed.RPP"), os.path.join(F, "Copy.RPP"))
r = run("bob", "status", os.path.join(F, "Copy.RPP"), ok=False)
check("open that one" in r["error"], "a second .RPP in a band song's folder is refused, not adopted")
os.remove(os.path.join(F, "Copy.RPP"))

# admin side: the songs overview, a second device, password reset and removal
songs = admin("songs", method="GET")
check(any(s["song"] == SONG and s["head"] >= 4 for s in songs), "the admin panel's songs list")
tok = lambda who: json.load(open(os.path.join(TMP, who, ".config", "reaper-mcp", "sync.json")))["token"]
old = tok("bob")
code, second = http("POST", f"/api/rooms/{ROOM}/login", {"username": creds["bob"]["username"], "password": creds["bob"]["password"]})
check(code == 200 and http("GET", f"/api/rooms/{ROOM}/me", token=old)[0] == 200, "a second device signs in, the first stays signed in")
r = run("bob", "logout")
check(r.get("signed_out") and not r.get("warning") and http("GET", f"/api/rooms/{ROOM}/me", token=old)[0] == 401
      and http("GET", f"/api/rooms/{ROOM}/me", token=second["token"])[0] == 200
      and not os.path.exists(os.path.join(TMP, "bob", ".config", "reaper-mcp", "sync.json")),
      "sign out forgets this device only (the other device stays signed in)")
check(run("bob", "logout").get("signed_out") is False, "sign out twice: nothing to do")
inv = admin("invites", {"uses": 1})
code, j = http("POST", f"/api/rooms/{ROOM}/join", {"name": "Old", "invite": inv["code"]})
code2, _ = http("POST", f"/api/rooms/{ROOM}/logout", {}, token=j["token"])
check(code == 200 and code2 == 200 and http("GET", f"/api/rooms/{ROOM}/me", token=j["token"])[0] == 401,
      "sign out also works for an invite-link member")
new = admin(f"accounts/{creds['bob']['username']}/password", {})
check(http("GET", f"/api/rooms/{ROOM}/me", token=second["token"])[0] == 401,
      "a password reset signs out every device")
run("bob", "login", BASE + "/" + ROOM, "--user", creds["bob"]["username"], stdin=new["password"] + "\n")
admin(f"accounts/{creds['bob']['username']}", method="DELETE")
r = run("bob", "songs", ok=False)
check("unauthorized" in r["error"], "a removed account can't sync any more")
for i in range(5):
    http("POST", f"/api/rooms/{ROOM}/login", {"username": creds["alice"]["username"], "password": "nope-nope"})
code, r = http("POST", f"/api/rooms/{ROOM}/login", {"username": creds["alice"]["username"], "password": creds["alice"]["password"]})
check(code == 429, "five wrong passwords lock the account for a few minutes")

shutil.rmtree(TMP)
print("ALL PASS")

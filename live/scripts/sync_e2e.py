"""Two-member end-to-end test of `hibiki sync` against a local `wrangler dev` (or prod with a test room).
usage: python3 live/scripts/sync_e2e.py http://127.0.0.1:8799 <admin key> [room]"""
import hashlib, json, os, shutil, subprocess, sys, tempfile, urllib.request

BASE, KEY = sys.argv[1], sys.argv[2]
ROOM = sys.argv[3] if len(sys.argv) > 3 else "synctest"
REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TMP = tempfile.mkdtemp(prefix="hsync-")
SONG = "E2E Song %d" % os.getpid()


def admin(path, body):
    r = urllib.request.Request(f"{BASE}/api/admin/rooms/{ROOM}/{path}", data=json.dumps(body).encode(), method="POST",
                               headers={"authorization": f"Bearer {KEY}", "content-type": "application/json", "user-agent": "hibiki-sync-e2e"})
    return json.load(urllib.request.urlopen(r))


def run(who, *args, ok=True):
    env = dict(os.environ, HOME=os.path.join(TMP, who), PYTHONPATH=REPO)
    p = subprocess.run([sys.executable, "-m", "reaper_mcp.cli", "sync", "--json", *args], env=env,
                       capture_output=True, text=True)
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


inv = admin("invites", {"uses": 2})["url"].replace("http://live.yitian.wang", BASE).replace("https://live.yitian.wang", BASE)
for who in ("alice", "bob"):
    os.makedirs(os.path.join(TMP, who))
    run(who, "join", inv, "--name", who.title())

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
r = run("alice", "commit", rpp, "-m", "first")
check(r["n"] == 1 and r["files"] == 3, "v1 has the RPP + 2 media files (no backups/renders)")
run("alice", "commit", rpp, "-m", "again", ok=False)

B = os.path.join(TMP, "bob", "proj")
r = run("bob", "clone", SONG, B)
check(sha(os.path.join(B, "Audio", "big take.wav")) == sha(big), "70 MB multipart file arrives intact")
text = open(os.path.join(B, "Song.RPP")).read()
check('FILE "Audio/big take.wav"' in text and TMP not in text, "absolute media path became project-relative")
check(not os.path.exists(os.path.join(B, "render.mp3")), "unreferenced files stay local")

run("bob", "lock", B)
run("alice", "lock", A, ok=False)
open(os.path.join(B, "Audio", "c.wav"), "wb").write(os.urandom(5000))
open(os.path.join(B, "Song.RPP"), "w").write(text.replace('FILE "Audio/a.wav"', 'FILE "Audio/c.wav"'))
r = run("bob", "commit", B, "-m", "swap a for c")
check(r["n"] == 2 and r["uploaded"] == 2, "v2 uploads only the new RPP and c.wav")

open(rpp, "a").write("# alice's unsynced edit\n")
run("alice", "commit", rpp, "-m", "stale", ok=False)
r = run("alice", "pull", rpp)
check(r["n"] == 2 and r["backup"] and os.path.exists(os.path.join(r["backup"], "Song.RPP")), "Alice's unsynced RPP backed up")
check(not os.path.exists(os.path.join(A, "Audio", "a.wav")), "a.wav (dropped in v2, unchanged locally) deleted")
check(sha(os.path.join(A, "Audio", "c.wav")) == sha(os.path.join(B, "Audio", "c.wav")), "c.wav arrived")
r = run("alice", "status", rpp)
check(r["base"] == 2 and r["head"] == 2 and r["changed"] == [] and r["lock"] is None, "clean status after pull")

# resume: leave half a file as .part and pull again
os.remove(os.path.join(A, "Audio", "big take.wav"))
data = open(big if os.path.exists(big) else os.path.join(B, "Audio", "big take.wav"), "rb").read()
open(os.path.join(A, "Audio", "big take.wav.part"), "wb").write(data[: 30 << 20])
r = run("alice", "pull", rpp)
check(r["downloaded"] == 1 and sha(os.path.join(A, "Audio", "big take.wav")) == hashlib.sha256(data).hexdigest(), "resumed download")
r = run("bob", "pull", B)
check(r["downloaded"] == 0 and not r["backup"], "Bob is already current")

shutil.rmtree(TMP)
print("ALL PASS")

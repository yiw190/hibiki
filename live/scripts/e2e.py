import asyncio, json, sys, urllib.request
from playwright.async_api import async_playwright
B, ADMIN = sys.argv[1], sys.argv[2]
PIN = sys.argv[3] if len(sys.argv) > 3 else None  # optional IP to bypass a stale local DNS cache
if PIN:
    import socket
    _gai = socket.getaddrinfo
    host = B.split("//")[1].split("/")[0]
    socket.getaddrinfo = lambda h, *a, **k: _gai(PIN if h == host else h, *a, **k)
EXE = "/opt/playwright-browsers/chromium-current"
def api(path, body=None):
    req = urllib.request.Request(B + path, data=json.dumps(body).encode() if body is not None else None,
        headers={"content-type": "application/json", "authorization": "Bearer " + ADMIN, "user-agent": "hibiki-e2e"},
        method="POST" if body is not None else "GET")
    return json.load(urllib.request.urlopen(req))
async def main():
    inv = api("/api/admin/rooms/e2e/invites", {"uses": 2, "hours": 1})
    async with async_playwright() as p:
        br = await p.chromium.launch(executable_path=EXE, args=["--autoplay-policy=no-user-gesture-required", "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"] + ([f"--host-resolver-rules=MAP {B.split('//')[1].split('/')[0]} {PIN}"] if PIN else []))
        pages = []
        for name in ["Engineer", "Listener"]:
            ctx = await br.new_context(); pg = await ctx.new_page()
            pg.on("console", lambda m, n=name: print(n, "console:", m.text) if m.type in ("error", "warning") else None)
            pg.on("pageerror", lambda e, n=name: print(n, "pageerror:", e, getattr(e, "stack", "")))
            pg.on("dialog", lambda d, n=name: (print(n, "dialog:", d.message), asyncio.ensure_future(d.dismiss())))
            await pg.goto(B + "/i/e2e/" + inv["code"])
            await pg.fill("#nameInput", name); await pg.click("#joinForm button")
            await pg.wait_for_selector("#enterBtn:not([hidden])"); await pg.click("#enterBtn")
            pages.append(pg)
        eng, lis = pages
        await asyncio.sleep(2)
        await eng.select_option("#progSrc", "tone"); await eng.click("#progBtn")
        await eng.click("#talkBtn"); await lis.click("#talkBtn")
        await eng.fill("#chatInput", "check 1 2"); await eng.press("#chatInput", "Enter")
        await asyncio.sleep(12)
        print("ENG local:\n" + await eng.inner_text("#localState"))
        print("ENG stats:\n" + await eng.inner_text(".pstats"))
        print("LIS stats:\n" + await lis.inner_text(".pstats"))
        print("LIS chat:", await lis.inner_text("#chatLog"))
        await lis.select_option(".pq", "256"); await lis.select_option(".pbuf", "200")
        await asyncio.sleep(8)
        print("LIS after ask 256k + buffer 200:\n" + await lis.inner_text(".pstats"))
        await eng.check("#redChk"); await asyncio.sleep(6)
        print("LIS after RED:\n" + await lis.inner_text(".pstats"))
        print("ENG program m-line:", await eng.evaluate("""() => { const p=[...hibikiLive.peers.values()][0]; const sdp=p.pc.localDescription.sdp; const mid=p.tx.program.mid; const sec=sdp.split('m=').find(x=>x.includes('a=mid:'+mid+'\\r')); return sec.split('\\r\\n')[0] + ' | ' + (sec.match(/a=rtpmap:\\d+ [^\\r]+/g)||[]).slice(0,3).join(' ; ') + ' | ' + (sec.match(/a=fmtp:\\d+ [^\\r]*stereo[^\\r]*/)||[''])[0] }"""))
        print("LIS state chip:", await lis.inner_text(".pstate"))
        print("ICE:", await lis.inner_text("#iceInfo"))
        await lis.check("#relayChk"); await asyncio.sleep(10)
        print("LIS forced relay:\n" + await lis.inner_text(".pstats"))
        await br.close()
    rows = api("/api/admin/rooms/e2e/stats")
    print("stored stats rows:", len(rows), json.dumps(rows[-1]["report"])[:300] if rows else "")
asyncio.run(main())

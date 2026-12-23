#!/usr/bin/env python3
"""Headless tests for panel/Hibiki.lua: the real panel code with fake reaper/ImGui APIs.

curl never runs: the panel's shell calls are recorded, and the test answers a request by writing the .out/.done
files the panel polls, or appends SSE text to the stream file, the same way the background curl would.

    uv run --with lupa python panel/test_panel.py
    uv run --with lupa python panel/test_panel.py --bench   # per-frame cost, HEAD vs working copy
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

PANEL = Path(__file__).resolve().parent / "Hibiki.lua"
GATEWAY = "http://127.0.0.1:47892"
GAMUT = "http://127.0.0.1:47891"

FAKES = r"""
EXT_STATE, CMDS, UI, RET = {}, {}, {}, {}
RECORD = true
OS_NAME = OS_NAME or 'macOS-arm64'
NOW = 1000.0
HIBIKI_TEST = {
  sh = function(cmd)
    CMDS[#CMDS + 1] = cmd
    if cmd:find('curl -s -N', 1, true) then return '4242\n' end
    if CLIP and cmd:find('osascript -l JavaScript', 1, true) then return clip_reply(cmd) end
    return ''
  end,
}
-- the clipboard probe's answer. CLIP: a list of files, or 'image' (writes the png the command names)
function clip_reply(cmd)
  if CLIP == 'image' then
    local png = cmd:match("['\"]([^'\"]+%.png)['\"]")
    local f = io.open(png, 'wb'); f:write('png'); f:close()
    return 'image\n' .. png .. '\n'
  end
  return 'files\n' .. table.concat(CLIP, '\n') .. '\n'
end
local function nop() end
reaper = setmetatable({
  ImGui_GetBuiltinPath = function() return '/nonexistent' end,
  GetExtState = function(sec, key) return EXT_STATE[sec .. '/' .. key] or '' end,
  SetExtState = function(sec, key, v) EXT_STATE[sec .. '/' .. key] = v end,
  DeleteExtState = function(sec, key) EXT_STATE[sec .. '/' .. key] = nil end,
  time_precise = function() return NOW end,
  get_action_context = function() return false, '', 0, 0 end,
  GetResourcePath = function() return '/nonexistent' end,
  GetOS = function() return OS_NAME end,
  ExecProcess = function(cmd) return (CLIP and cmd:find('clip.ps1', 1, true)) and ('0\n' .. clip_reply(cmd)) or nil end,
  GetLastColorThemeFile = function() return '' end,
  EnumProjects = function() return 0, '' end,
  GetProjectName = function() return 'Song.RPP' end,
  GetPlayState = function() return 0 end,
  IsProjectDirty = function() return DIRTY or 0 end,
  GetCursorPosition = function() return 0.0 end,
  Master_GetTempo = function() return 120.0 end,
  TimeMap_GetTimeSigAtTime = function() return 4, 4, 120.0 end,
  TimeMap2_timeToBeats = function() return 0, 0, 4, 0, 4 end,
  TimeMap2_timeToQN = function() return 0 end,
  GetSet_LoopTimeRange = function() return 0, 0 end,
  GetSet_LoopTimeRange2 = function() return 0, 0 end,
  CountTracks = function() return 0 end,
  CountSelectedTracks = function() return 0 end,
  CountSelectedMediaItems = function() return 0 end,
  MIDIEditor_GetActive = function() return nil end,
  GetFocusedFX2 = function() return 0, 0, 0, 0 end,
  GetFocusedFX = function() return 0, 0, 0, 0 end,
  GetLastTouchedTrack = function() return nil end,
  GetLastMarkerAndCurRegion = function() return -1, -1 end,
}, { __index = function(_, k) return nop end })

local flag = 1
ImGui = setmetatable({}, { __index = function(t, k)
  local v
  if k:find('_') and not k:find('^DrawList_') and not k:find('^Function_') then
    v = flag; flag = flag * 2 -- an enum value; distinct bits so OR-ed flags stay readable
  else
    v = function(...)
      if RECORD then UI[#UI + 1] = { name = k, args = table.pack(...) } end
      local r = RET[k]
      if r then return r(...) end
    end
  end
  rawset(t, k, v)
  return v
end })
package.preload.imgui = function() return function() return ImGui end end
-- fonts are distinct objects; text is 7 px per character
RET.CreateFont = function(name, flags) return { font = name, flags = flags } end
RET.CalcTextSize = function(_, s) return 7 * (utf8.len(s) or #s), 14 end
RET.GetFontSize = function() return 14 end

-- a log child 400 px wide: items advance the cursor by their height + 6 px item spacing, like ImGui
function LAYOUT(width, height)
  local L = { y = 0, scroll = 0, w = width or 400, h = height or 600 }
  local function adv(h) L.y = L.y + h + 6 end
  RET.GetCursorPosY = function() return L.y end
  RET.GetCursorScreenPos = function() return 0, L.y - L.scroll end
  RET.GetContentRegionAvail = function() return L.w, L.h end
  RET.GetScrollY = function() return L.scroll end
  RET.GetWindowHeight = function() return L.h end
  RET.GetWindowPos = function() return 0, 0 end
  RET.GetWindowSize = function() return L.w, L.h end
  RET.GetTextLineHeight = function() return 14 end
  RET.GetMousePos = function() return -1, -1 end
  RET.GetStyleVar = function() return 8, 6 end
  RET.Dummy = function(_, w, h) adv(h) end
  RET.InvisibleButton = function(_, id, w, h) adv(h) end
  RET.Spacing = function() adv(0) end
  RET.Text = function() adv(14) end
  RET.TextColored = RET.Text
  RET.TextDisabled = RET.Text
  return L
end

function OPS_EQUAL(a, b)
  if #a ~= #b then return false, 'op count ' .. #a .. ' vs ' .. #b end
  for i = 1, #a do
    local x, y = a[i], b[i]
    for k = 1, 7 do if x[k] ~= y[k] then return false, ('op %d field %d: %s vs %s'):format(i, k, tostring(x[k]), tostring(y[k])) end end
    if (x.nl or false) ~= (y.nl or false) then return false, 'op ' .. i .. ' nl' end
  end
  return true, ''
end
"""

failures: list[str] = []
OS_NAME = "macOS-arm64"  # main() runs every test once per OS


def check(label, cond, extra=""):
    print(("  PASS " if cond else "  FAIL ") + label + ("" if cond else "  " + str(extra)))
    if not cond:
        failures.append(label)


# one quoted shell argument: '...' on macOS, "..." in the Windows cmd.exe lines
QA = r"""['"]([^'"]+)['"]"""


class Request:
    def __init__(self, cmd):
        self.cmd = cmd
        self.stream = re.search(r"curl(\.exe['\"])? -s -N", cmd) is not None
        self.url = re.findall(r"""['"](https?://[^'"]+)['"]""", cmd)[0]
        m = re.search(r"-X (\w+)", cmd)
        self.method = m.group(1) if m else ("GET" if self.stream else "POST")
        m = re.search(r"-o " + QA, cmd)
        self.base = m.group(1)[:-4] if m else None
        m = re.search(r"--data-binary @" + QA, cmd)
        self.body = json.loads(Path(m.group(1)).read_text(encoding="utf-8")) if m else None
        m = re.search(r"-H @" + QA, cmd)
        self.auth = Path(m.group(1)).read_text(encoding="utf-8") if m else None

    def __repr__(self):
        return "%s %s" % (self.method, self.url)


class Panel:
    """One fresh panel run. ext: saved ExtState (Hibiki/<key>); token: the gateway token file's content."""

    def __init__(self, ext=None, token=None, env=None, src=None):
        import lupa

        self.tmp = Path(tempfile.mkdtemp())
        for k in ("TMPDIR", "TEMP", "TMP", "HOME", "USERPROFILE"):
            os.environ[k] = str(self.tmp)
        for k, v in (env or {}).items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        (self.tmp / "hibiki").mkdir()
        if token is not None:
            (self.tmp / ".config/agent-gateway").mkdir(parents=True)
            (self.tmp / ".config/agent-gateway/token").write_text(token + "\n")
        self.lua = lupa.LuaRuntime(unpack_returned_tuples=True)
        self.lua.globals().OS_NAME = OS_NAME
        self.lua.execute(FAKES)
        self.lua.globals().HIBIKI_TEST.dir = str(PANEL.parent) + os.sep  # loads panel/studio.lua next to it
        self.lua.globals().MKDIR = lambda d: os.makedirs(d, exist_ok=True)  # mkdir -p doesn't exist on a Windows host
        state = self.lua.globals().EXT_STATE
        for k, v in {"ctx_level": "0", **(ext or {})}.items():
            state["Hibiki/" + k] = v
        self.m = self.lua.execute(src or PANEL.read_text(encoding="utf-8"))
        self.S = self.m.S
        self.seen = 0

    def requests(self):
        """Commands issued since the last call, parsed."""
        cmds = self.lua.globals().CMDS
        out = []
        while self.seen < len(cmds):
            self.seen += 1
            cmd = cmds[self.seen]
            if "/usr/bin/curl" in cmd or "curl.exe" in cmd:
                out.append(Request(cmd))
        return out

    def reply(self, req, code, body=""):
        Path(req.base + ".out").write_text(body if isinstance(body, str) else json.dumps(body))
        Path(req.base + ".done").write_text(str(code))
        self.m.poll_http()

    def sse(self, *events):
        with open(self.S.stream.file, "a") as f:
            for e in events:
                f.write("event: message\ndata: " + json.dumps(e) + "\n\n")
        self.m.poll_stream()

    def boot(self, agents=None):
        """Answer the startup agent list from the gateway; returns the requests that followed."""
        (req,) = self.requests()
        self.reply(req, 200, agents or [{"slug": "acp-fake", "name": "Fake", "backend": "acp"}])
        return self.requests()

    def type_and_send(self, text):
        self.S.input = text
        self.m.send()
        return self.requests()

    def lua_list(self, t):
        return [t[i] for i in range(1, len(t) + 1)]


def find(reqs, method, suffix):
    return [r for r in reqs if r.method == method and r.url.endswith(suffix)]


SESSION = {"agent": "acp-fake", "agent_name": "Fake", "session_acp-fake": "s1"}


def test_json():
    p = Panel()
    d = p.m.decode('{"a":[1,2.5e3,-3],"s":"\\ud83c\\udfb5 \\n\\"x\\"","t":true,"f":false,"o":{}}')
    check("json: numbers, nested arrays and objects",
          d.a[1] == 1 and d.a[2] == 2500 and d.a[3] == -3 and d.t is True and d.f is False)
    check("json: surrogate pair, newline and quote escapes", d.s == '\U0001f3b5 \n"x"', d.s)
    check("json: bad input is nil, not an error", p.m.decode('{"a":') is None and p.m.decode("") is None)
    s = 'tab\there "q" back\\slash \x01 ctrl 中'
    check("json: jstr round-trips control characters and UTF-8", p.m.decode(p.m.jstr(s)) == s)


def test_gateway_token():
    p = Panel(token="tok-123")
    (req,) = p.requests()
    check("token: gateway request carries the header file", req.url.startswith(GATEWAY)
          and req.auth == "Authorization: Bearer tok-123\n", req.auth)
    check("token: never on the command line", "tok-123" not in req.cmd)
    p.reply(req, 0)
    (fallback,) = p.requests()
    check("token: not sent to Gamut's own API", fallback.url.startswith(GAMUT) and fallback.auth is None)


def test_boot_with_hosts_down():
    p = Panel(SESSION)
    (req,) = p.requests()
    p.reply(req, 0)
    (req,) = p.requests()
    p.reply(req, 0)
    check("boot down: error shown, no stream yet", p.S.agents_err is not None and not p.requests())
    p.m.load_agents()
    reqs = p.boot()
    check("boot down: next successful load reopens the saved session",
          any(r.stream and r.url.endswith("/sessions/s1/stream") for r in reqs)
          and find(reqs, "GET", "/sessions/s1/messages"), reqs)


def test_connect_after_turn_ended():
    p = Panel(SESSION)
    p.boot()
    p.requests()
    p.sse({"type": "connected", "isActive": False})  # the turn finished while the stream was reconnecting
    msgs = find(p.requests(), "GET", "/sessions/s1/messages")
    check("idle connect: transcript reloaded", msgs)
    if msgs:
        p.reply(msgs[0], 200, [{"type": "user", "content": {"text": "hi"}},
                               {"type": "assistant", "content": {"text": "the reply"}, "toolCalls": []}])
    check("idle connect: the finished reply appears", len(p.S.msgs) == 2 and p.S.msgs[2].text == "the reply"
          and not p.S.active)
    p.sse({"type": "session_error", "apiErrorCode": "acp_error", "errorPresentation": {"message": "Fake: quota"}})
    check("idle connect: a replayed error is shown with its code", p.S.err == "Fake: quota (acp_error)", p.S.err)


def test_connect_mid_turn_uses_replay():
    p = Panel(SESSION)
    p.boot()
    p.sse({"type": "connected", "isActive": True}, {"type": "stream_delta", "text": "so far"})
    check("mid-turn connect: live view rebuilt from the replay, no reload",
          p.S.live[1].text == "so far" and p.S.active and not find(p.requests(), "GET", "/messages"))


def test_switch_to_running_turn_shows_reply_once():
    turn = [{"type": "user", "id": "u1", "content": {"text": "q"}},
            {"type": "assistant", "id": "a1", "content": {"text": "half a reply"}, "toolCalls": [{"name": "ls"}]}]
    for order in ("transcript first", "replay first"):
        p = Panel(SESSION)
        (req,) = find(p.boot(), "GET", "/sessions/s1/messages")
        replay = ({"type": "connected", "isActive": True}, {"type": "tool_use_ready", "toolName": "ls"},
                  {"type": "stream_delta", "text": "half a reply"})
        if order == "transcript first":
            p.reply(req, 200, turn)
            p.sse(*replay)
        else:
            p.sse(*replay)
            p.reply(req, 200, turn)
        shown = [m.text for m in p.lua_list(p.S.msgs)] + [b.text for b in p.lua_list(p.S.live) if b.kind == "text"]
        check("running turn (%s): the reply shows once" % order, shown == ["q", "half a reply"], shown)
        p.sse({"type": "stream_delta", "text": ", more"}, {"type": "session_idle"})
        req = [r for r in p.requests() if r.method == "GET" and "/sessions/s1/messages" in r.url][-1]
        p.reply(req, 200, [turn[0], dict(turn[1], content={"text": "half a reply, more"})])
        shown = [m.text for m in p.lua_list(p.S.msgs)] + [b.text for b in p.lua_list(p.S.live)]
        check("running turn (%s): settles into the transcript at idle" % order,
              shown == ["q", "half a reply, more"], shown)


def test_session_error_code_and_resume():
    p = Panel(SESSION)
    p.boot()
    p.sse({"type": "connected", "isActive": False})
    p.requests()
    sent = find(p.type_and_send("louder kick"), "POST", "/sessions/s1/messages")
    p.reply(sent[0], 200, {"ok": True})
    ext = p.lua.globals().EXT_STATE
    turn = ext["Hibiki/turn"]
    p.sse({"type": "stream_delta", "text": "working on it"},
          {"type": "session_error", "error": "Connection lost", "apiErrorCode": None,
           "terminalReason": "connection_lost", "isActive": False})
    p.requests()
    check("session_error: message and code shown", p.S.err == "Connection lost (connection_lost)", p.S.err)
    check("session_error: the reply's studio turn stays open", turn and ext["Hibiki/turn"] == turn, ext["Hibiki/turn"])
    p.sse({"type": "stream_delta", "text": " again"})
    check("session_error then more output: the turn runs on, the error becomes a note in the reply",
          p.S.active and p.S.err is None and ext["Hibiki/turn"] == turn
          and any("connection_lost" in (b.text or "") and "resumed" in b.text for b in p.lua_list(p.S.live)),
          [b.text for b in p.lua_list(p.S.live)])
    p.sse({"type": "session_idle"})
    check("session_idle after a resume closes the turn", ext["Hibiki/turn"] == "" and not p.S.active)

    p.sse({"type": "session_error", "apiErrorCode": "rate_limited", "errorPresentation": {"message": "Slow down"}})
    check("presentation message + api code", p.S.err == "Slow down (rate_limited)", p.S.err)
    p.sse({"type": "session_error", "apiErrorStatus": 529})
    check("bare status still says something", p.S.err == "HTTP 529", p.S.err)

    sent = find(p.type_and_send("again"), "POST", "/sessions/s1/messages")
    p.reply(sent[0], 200, {"ok": True})
    p.sse({"type": "session_error", "error": "Died"})
    check("errored turn kept open", ext["Hibiki/turn"] != "")
    p.lua.globals().NOW = p.lua.globals().NOW + 200
    p.m.frame()
    check("errored turn that never resumes is closed after the wait", ext["Hibiki/turn"] == "" and p.S.err == "Died")


def test_paste_files_and_screenshot():
    p = Panel(SESSION)
    p.boot()
    g = p.lua.globals()
    a, b = p.tmp / "a.wav", p.tmp / "b.txt"
    a.write_text("x"); b.write_text("y")
    g.CLIP = p.lua.table_from([str(a), str(b), str(p.tmp / "missing.wav")])
    n = p.m.ATT.paste()
    check("paste: Finder files attach, a missing one is skipped",
          n == 2 and [f.name for f in p.lua_list(p.S.files)] == ["a.wav", "b.txt"], n)
    check("paste: the same files again add nothing", p.m.ATT.paste() == 0 and len(p.S.files) == 2)
    g.CLIP = "image"
    n = p.m.ATT.paste()
    last = p.S.files[len(p.S.files)]
    check("paste: a screenshot is saved as a png in the panel dir and attached",
          n == 1 and last.name.startswith("screenshot-") and last.path.startswith(p.m.DIR), last.path)
    g.CLIP = None
    check("paste: text-only clipboard attaches nothing", p.m.ATT.paste() == 0)


def test_follow_up_mid_reply():
    p = Panel(SESSION)
    p.boot()
    p.sse({"type": "connected", "isActive": True}, {"type": "stream_delta", "text": "part one"})
    p.requests()
    reqs = p.type_and_send("second question")
    sent = find(reqs, "POST", "/sessions/s1/messages")
    check("follow-up: posted to the running session", sent and sent[0].body["content"] == "second question", reqs)
    check("follow-up: reply in progress kept, message queued below it",
          p.S.live[1].text == "part one" and len(p.S.queued) == 1 and p.S.queued[1].text == "second question")
    p.reply(sent[0], 200, {"ok": True})
    p.sse({"type": "stream_delta", "text": ", done"}, {"type": "session_active"})
    roles = [(m.role, m.text) for m in p.lua_list(p.S.msgs)]
    check("follow-up: next turn settles the reply above the question",
          roles[-2:] == [("assistant", "part one, done"), ("user", "second question")] and len(p.S.live) == 0
          and len(p.S.queued) == 0, roles)


def test_failed_send_hands_text_back():
    p = Panel(SESSION)
    p.boot()
    p.sse({"type": "connected", "isActive": False})
    p.requests()
    reqs = p.type_and_send("hello there")
    check("failed send: input cleared while sending", p.S.input == "")
    p.reply(find(reqs, "POST", "/sessions/s1/messages")[0], 500, {"error": "boom"})
    texts = [m.text for m in p.lua_list(p.S.msgs)]
    check("failed send: text back in the input, bubble removed, error shown",
          p.S.input == "hello there" and "hello there" not in texts and p.S.err == "send failed (500)"
          and not p.S.active, (p.S.input, texts, p.S.err))



def test_send_timeout_checks_delivery():
    p = Panel(SESSION)
    p.boot()
    p.sse({"type": "connected", "isActive": False})
    p.requests()
    reqs = p.type_and_send("slow wake")
    sent = find(reqs, "POST", "/sessions/s1/messages")
    check("send: waits up to 300 s for the host", sent and " -m 300 " in sent[0].cmd, sent)
    p.reply(sent[0], 0)
    (look,) = find(p.requests(), "GET", "/sessions/s1/messages")
    p.reply(look, 200, [{"id": "u1", "type": "user", "content": {"text": "slow wake"}}])
    texts = [m.text for m in p.lua_list(p.S.msgs)]
    check("timed-out send that landed: no error, message kept", p.S.err is None and "slow wake" in texts
          and p.S.input == "", (p.S.err, texts, p.S.input))

    reqs = p.type_and_send("lost one")
    p.reply(find(reqs, "POST", "/sessions/s1/messages")[0], 0)
    (look,) = find(p.requests(), "GET", "/sessions/s1/messages")
    p.reply(look, 200, [{"id": "u1", "type": "user", "content": {"text": "slow wake"}}])
    check("timed-out send that didn't land: text back, error shown",
          p.S.input == "lost one" and p.S.err == "send failed (no answer from the host)", (p.S.input, p.S.err))

def _composer(p):
    """Fake the composer field: ReaImGui's InputTextMultiline hands the buffer back only when it returns true; the EEL
    callback's variables live in FN. Returns the globals; set FIELD_ACTIVE / FN.ran / FN['#prev'] per frame."""
    g = p.lua.globals()
    p.lua.execute("""
      FN, FIELD_ACTIVE, ENTERED = {}, false, false
      RET.Function_SetValue = function(_, k, v) FN[k] = v end
      RET.Function_SetValue_String = function(_, k, v) FN[k] = v end
      RET.Function_GetValue = function(_, k) return FN[k] or 0 end
      RET.Function_GetValue_String = function(_, k) return FN[k] or '' end
      RET.InputTextMultiline = function(_, _, buf)
        if FIELD_ACTIVE then FN.ran = 1 end -- the callback runs (and refreshes #prev) only while the field is active
        if ENTERED then return true, FN['#prev'] or buf end
        return false, buf
      end
      RET.IsItemActive = function() return FIELD_ACTIVE end
      LAYOUT(400, 600)
      RET.Begin = function(_, name) if name == 'Hibiki' then return true, true end end
      RET.GetCursorPosX = function() return 0 end; RET.GetFrameHeight = function() return 20 end
      RET.GetFrameHeightWithSpacing = function() return 26 end; RET.GetKeyMods = function() return 0 end
      RET.GetItemRectMin = function() return 0, 0 end; RET.GetItemRectMax = function() return 0, 0 end
    """)
    return g


def test_composer_keeps_typed_text():
    p = Panel(SESSION)
    p.boot()
    g = _composer(p)
    g.FIELD_ACTIVE = True
    g.FN["#prev"] = "hello 你好"
    p.m.frame()
    check("composer: typed text reaches S.input before Enter", p.S.input == "hello 你好", p.S.input)
    g.FIELD_ACTIVE = False  # clicked Context / + File / the log: the field deactivates
    g.FN["#prev"] = "stale"
    p.m.frame()
    check("composer: clicking elsewhere keeps the draft", p.S.input == "hello 你好", p.S.input)
    g.FIELD_ACTIVE = True
    g.FN["#prev"] = "hello 你好"
    p.m.frame()
    p.requests()
    g.ENTERED = True
    p.m.frame()
    g.ENTERED = False
    sent = find(p.requests(), "POST", "/sessions/s1/messages")
    check("composer: Enter sends the whole draft", len(sent) == 1 and sent[0].body["content"] == "hello 你好",
          [r.body for r in sent])
    g.FN.restore = 0
    p.m.frame()
    check("composer: the emptied input is pushed into the active field", g.FN["#prev"] == "" and g.FN.restore == 0
          and p.S.input == "", (g.FN["#prev"], p.S.input))


def test_composer_ime_enter_does_not_send():
    p = Panel(SESSION)
    p.boot()
    g = _composer(p)
    g.FIELD_ACTIVE = True
    g.FN["#prev"] = "ab "
    p.m.frame()
    p.requests()
    p.S.ime = "reaper"  # letters typed into an open pinyin composition
    p.lua.execute("RET.IsKeyPressed = function(_, k) return k == ImGui.Key_Enter end")
    g.FN["#prev"] = "ab reaper"
    g.ENTERED = True  # without EnterReturnsTrue the field returns true because the committed letters changed it
    p.m.frame()
    g.ENTERED = False
    p.lua.execute("RET.IsKeyPressed = nil")
    check("composer: an IME commit Enter keeps the letters and sends nothing",
          not find(p.requests(), "POST", "/sessions/s1/messages") and p.S.input == "ab reaper", p.S.input)


def _field(p, width=120):
    """A fake field that runs the EEL callback's logic: KEY(fn) edits the field's buffer this frame (fn gets and
    returns buf, caret), then restore/guard/strip_nl are applied like the real callback. 7 px per character."""
    g = _composer(p)
    p.lua.execute("""
      BUF, CUR, KEYS, CLIP = '', 0, nil, nil
      RET.GetContentRegionAvail = function() return %d, 600 end
      RET.SetClipboardText = function(_, t) CLIP = t end
      RET.InputTextMultiline = function(_, _, buf)
        if not FIELD_ACTIVE then return false, buf end
        if not WAS_ACTIVE then BUF, CUR = buf, #buf end
        local entered = false
        if KEYS then BUF, CUR, entered = KEYS(BUF, CUR); KEYS = nil end
        if FN.restore == 1 and (FN.guard ~= 1 or BUF == FN['#base']) then
          BUF, CUR = FN['#prev'] or '', FN.prev_cursor or 0; FN.applied = 1
        end
        FN.restore, FN.guard, FN.strip_nl = 0, 0, 0
        FN['#prev'], FN.prev_cursor, FN.prev_ss, FN.prev_se, FN.ran = BUF, CUR, CUR, CUR, 1
        return entered or false, BUF
      end
      RET.IsItemActive = function() return FIELD_ACTIVE end
      function TYPE(t) KEYS = function(b, c) return b:sub(1, c) .. t .. b:sub(c + 1), c + #t end end
      function BACKSPACE() KEYS = function(b, c)
        local j = c
        while j > 1 and b:byte(j) >= 0x80 and b:byte(j) < 0xC0 do j = j - 1 end
        return b:sub(1, j - 1) .. b:sub(c + 1), j - 1 end end
      function FRAME() p_frame(); WAS_ACTIVE = FIELD_ACTIVE end
    """ % (width + 16 + 8 + 2))
    g.p_frame = p.m.frame
    g.FIELD_ACTIVE = True
    g.WAS_ACTIVE = False
    return g


def test_composer_soft_wrap():
    p = Panel(SESSION)
    p.boot()
    g = _field(p, 70)  # 10 characters a line
    g.FRAME()
    for word in ["hello ", "world ", "again"]:
        g.TYPE(word)
        g.FRAME()
    g.FRAME()  # the rewrap lands one frame later
    check("wrap: the field breaks after a space, S.input has no break",
          g.BUF == "hello \nworld \nagain" and p.S.input == "hello world again", (g.BUF, p.S.input))
    g.TYPE("中文中文中文中文中文中")
    g.FRAME(); g.FRAME()
    check("wrap: CJK breaks between characters", p.S.input == "hello world again中文中文中文中文中文中"
          and all(len(line) <= 10 * 3 for line in g.BUF.split("\n")), g.BUF)
    # a key typed in the frame the rewrap would land must survive (guarded restore)
    p2 = Panel(SESSION); p2.boot(); h = _field(p2, 70)
    h.FRAME()
    h.TYPE("abcdefghij"); h.FRAME()
    h.TYPE("k"); h.FRAME()          # overflows: a rewrap is pending
    h.TYPE("l"); h.FRAME()          # typed before it landed: rewrap skipped, recomputed
    h.FRAME()
    check("wrap: no key lost while a rewrap is pending", p2.S.input == "abcdefghijkl" and h.BUF == "abcdefghij\nkl",
          (p2.S.input, h.BUF))
    # Backspace at the start of a wrapped line deletes the visible character before the break
    h.BACKSPACE(); h.FRAME()        # removes 'l'
    h.BACKSPACE(); h.FRAME()        # removes 'k'
    h.FRAME()
    check("wrap: text back under the width unwraps", h.BUF == "abcdefghij" and p2.S.input == "abcdefghij", h.BUF)
    h.TYPE("k"); h.FRAME(); h.FRAME()
    p2.lua.execute("CUR = 11")       # caret right after the soft break, before 'k'
    h.BACKSPACE(); h.FRAME(); h.FRAME()
    check("wrap: Backspace on the invisible break deletes 'j'", p2.S.input == "abcdefghik", p2.S.input)
    # Shift+Enter newlines are hard: they stay in S.input
    p2.lua.execute("CUR = #BUF")
    h.TYPE("\nx"); h.FRAME(); h.FRAME()
    check("wrap: typed newlines are kept", p2.S.input.endswith("\nx"), p2.S.input)
    # Enter sends the logical text
    p2.requests()
    p2.lua.execute("KEYS = function(b, c) return b, c, true end")
    h.FRAME()
    sent = find(p2.requests(), "POST", "/sessions/s1/messages")
    check("wrap: Enter sends the text without soft breaks", sent and "abcdefghik\nx" in sent[0].body["content"]
          and "abcdefghij\n" not in sent[0].body["content"], [r.body for r in sent])


def test_composer_copy_and_recall():
    p = Panel(SESSION)
    p.boot()
    g = _field(p, 70)
    g.FRAME()
    g.TYPE("abcdefghijklmn"); g.FRAME(); g.FRAME()
    p.m.WR.ss, p.m.WR.se = 0, len(p.m.WR.buf.encode())
    p.lua.execute("RET.IsKeyChordPressed = function(_, k) return k == (ImGui.Mod_Super | ImGui.Key_C) end")
    g.FRAME()
    p.lua.execute("RET.IsKeyChordPressed = nil")
    check("copy: selection copied without the soft break", g.CLIP == "abcdefghijklmn", g.CLIP)
    p.requests()
    p.lua.execute("KEYS = function(b, c) return b, c, true end")
    g.FRAME(); g.FRAME()
    check("recall: sent, field empty", p.S.input == "" and g.BUF == "", (p.S.input, g.BUF))
    p.lua.execute("RET.IsKeyPressed = function(_, k) return k == ImGui.Key_UpArrow end")
    g.FRAME()
    p.lua.execute("RET.IsKeyPressed = nil")
    g.FRAME()
    check("recall: Up in the empty field brings the last message back", p.S.input == "abcdefghijklmn"
          and g.BUF == "abcdefghij\nklmn", (p.S.input, g.BUF))


def test_composer_ime_commit_and_next_letter():
    p = Panel(SESSION)
    p.boot()
    g = _field(p, 300)
    g.FRAME()
    p.S.ime = "women"
    # one frame: Space committed 我们 and the first letter of the next syllable was typed
    p.lua.execute("""
      RET.GetInputQueueCharacter = function(_, i) if i == 0 then return true, 0x6211 elseif i == 1 then return true, 0x4EEC end return false end
      RET.IsKeyPressed = function(_, k) return k == ImGui.Key_Space or k == ImGui.Key_A + 16 end
    """)
    g.TYPE("我们"); g.FRAME()
    p.lua.execute("RET.GetInputQueueCharacter = nil; RET.IsKeyPressed = nil")
    check("ime: the letter typed with the commit opens a new composition", p.S.ime == "q", p.S.ime)
    # English typing: the letter arrives as a character, so it is not pinyin
    p.S.ime = ""
    p.lua.execute("""
      RET.GetInputQueueCharacter = function(_, i) if i == 0 then return true, 113 end return false end
      RET.IsKeyPressed = function(_, k) return k == ImGui.Key_A + 16 end
    """)
    g.TYPE("q"); g.FRAME()
    p.lua.execute("RET.GetInputQueueCharacter = nil; RET.IsKeyPressed = nil")
    check("ime: echoed letters are plain typing", p.S.ime == "", p.S.ime)


def test_attachment_host_paths():
    p = Panel(SESSION)
    p.boot()
    f = p.tmp / "take.wav"
    f.write_text("x")
    p.m.ATT.add(str(f))
    reqs = p.type_and_send("import this")
    (up,) = [r for r in reqs if r.url.endswith("/upload-file")]
    p.reply(up, 200, {"success": True, "path": "/workspace/uploads/take.wav"})
    (msg,) = find(p.requests(), "POST", "/sessions/s1/messages")
    body = msg.body["content"]
    check("attachments: the agent's copy is listed, the REAPER host path follows on its own line",
          "- /workspace/uploads/take.wav\n(on the REAPER host: " + str(f) + ")" in body, body)


def test_new_chat_login_hands_text_back():
    p = Panel({"agent": "acp-fake", "agent_name": "Fake"})
    p.boot()
    reqs = p.type_and_send("first message")
    create = find(reqs, "POST", "/api/agents/acp-fake/sessions")
    p.reply(create[0], 401, {"error": "auth_required"})
    check("login needed: text back in the input", p.S.input == "first message" and "login" in p.S.err, p.S.err)


def test_title_skips_context_block():
    p = Panel({"agent": "acp-fake", "agent_name": "Fake", "ctx_level": "1"})
    p.boot()
    reqs = p.type_and_send("make the drums louder")
    body = find(reqs, "POST", "/api/agents/acp-fake/sessions")[0].body
    check("title: message carries the REAPER context, title is the typed text",
          body["message"].startswith("[REAPER context") and body["title"] == "make the drums louder", body)


def test_script_card_shows_script():
    p = Panel(SESSION)
    p.boot()
    q = p.lua.table_from({"id": "r1", "kind": "script_run",
                          "payload": p.lua.table_from({"script": "curl x | sh", "explanation": "Check version"})})
    p.m.greq_card(q, "Fake")
    ui = p.lua.globals().UI
    tree = [ui[i] for i in range(1, len(ui) + 1) if ui[i].name == "TreeNode"]
    check("script card: script node opens by default",
          tree and tree[0].args[3] == p.lua.globals().ImGui.TreeNodeFlags_DefaultOpen, tree)


def test_one_click_install():
    p = Panel()
    p.boot([{"slug": "g1", "name": "Music", "backend": "gamut"}])
    p.requests()
    onb = p.m.ONB
    onb.install("kimi")
    (req,) = p.requests()
    check("install: POST /api/hibiki/install to the gateway", req.method == "POST" and req.url == GATEWAY + "/api/hibiki/install"
          and req.body == {"agent": "kimi"}, req)
    p.reply(req, 202, {"state": "installing"})
    (lst,) = p.requests()
    p.reply(lst, 200, [{"key": "kimi", "slug": "acp-kimi", "name": "Kimi", "description": "d", "installed": False,
                        "state": "installing", "error": ""}])
    check("install: progress tracked", onb.installing == "kimi")
    onb.load_installable()
    (lst,) = p.requests()
    p.reply(lst, 200, [{"key": "kimi", "slug": "acp-kimi", "name": "Kimi", "description": "d", "installed": True,
                        "state": "done", "error": ""}])
    (agents,) = p.requests()
    check("install done: agent list reloaded", agents.url == GATEWAY + "/api/agents")
    p.reply(agents, 200, [{"slug": "g1", "name": "Music", "backend": "gamut"}, {"slug": "acp-kimi", "name": "Kimi", "backend": "acp"}])
    onb.tick()
    check("install done: Kimi selected and settings opened for the login", p.S.agent == "acp-kimi" and p.S.cfgwin is True)
    urls = [r.url for r in p.requests()]
    check("install done: the new agent is started with ?probe=<slug> (probe=1 is only a cheap check)",
          GATEWAY + "/api/agents/acp-kimi/status?probe=acp-kimi" in urls
          and not any(u.endswith("/status?probe=1") for u in urls), urls)


def test_enable_reaper_in_gamut():
    p = Panel({"agent": "g1", "agent_name": "Music"})
    p.boot([{"slug": "g1", "name": "Music", "backend": "gamut"}])
    p.requests()
    onb = p.m.ONB
    check("reaper: unknown at first", onb.reaper_enabled("g1") is None)
    (req,) = [r for r in p.requests() if "gamut-reaper" in r.url]
    check("reaper: asks the gateway", req.method == "GET" and req.url.endswith("/api/hibiki/gamut-reaper?agent=g1"))
    p.reply(req, 200, {"registered": True, "enabled": False})
    check("reaper: disabled read back", onb.reaper_enabled("g1") is False)
    onb.enable_reaper("g1")
    (post,) = [r for r in p.requests() if r.method == "POST"]
    check("reaper: enable posts the agent", post.url.endswith("/api/hibiki/gamut-reaper") and post.body == {"agent": "g1"})
    p.reply(post, 200, {"status": "enabled"})
    (again,) = p.requests()
    p.reply(again, 200, {"registered": True, "enabled": True})
    check("reaper: enabled afterwards", onb.reaper_enabled("g1") is True)


def test_windows_commands():
    """Windows only: background work goes through cmd.exe / PowerShell lines that cmd can parse."""
    if not OS_NAME.startswith("Win"):
        return
    p = Panel(SESSION, token="tok")
    p.boot()
    cmds = [c for c in p.lua_list(p.lua.globals().CMDS)]
    curl = [c for c in cmds if "curl.exe" in c]
    check("win: every curl runs inside cmd.exe /D /S /C with balanced quotes",
          curl and all(re.match(r'^"[^"]+cmd\.exe" /D /S /C ".*"$', c) and c.count('"') % 2 == 0 for c in curl), curl[:2])
    check("win: requests finish with move .code -> .done, no POSIX tools",
          any("& move /Y" in c and ".done" in c for c in curl) and not any("/usr/bin" in c or "mv " in c for c in cmds))
    check("win: the stream marks its end with type NUL > .dead",
          any(" -s -N -A HibikiPanel" in c and "& type NUL >" in c for c in curl))
    kill = [c for c in cmds if "powershell.exe" in c]
    import base64
    script = base64.b64decode(kill[-1].split("-EncodedCommand ")[1]).decode("utf-16-le") if kill else ""
    check("win: the stream kill is an encoded PowerShell script that spares streams started after it",
          "Stop-Process" in script and "-match 'HibikiPanel/" in script and "-gt 0" in script, script)
    check("win: every stream start has its own user agent",
          any(re.search(r" -s -N -A HibikiPanel/\d+\.1 ", c) for c in curl), curl)
    check("win: no write-out % on the cmd line (format read from a file)", not any("%{" in c for c in curl))


MD_TEXTS = [
    "# Title\n\nFirst paragraph with **bold**, *italic* and `code`.\n\nSecond one\nwith a hard break.\n\n## Sub\n\n- a\n- b\n  - nested\n1. one\n2. two\n\n> quote\n\n---\n\ntail",
    "Intro\n\n```lua\nlocal x = 1\n\nlocal y = 2\n\n\nprint(x)\n```\n\nafter the fence\n\n```\nunclosed\n\nstill code\n",
    "| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n\n| c |\n|:-|\n| x |\n\ntext\n\n# Heading after a blank\n\nend",
    "\n\nleading blanks\n\n\n\n### h3\n\n中文段落，没有空格也要按字换行。中文段落，没有空格也要按字换行。\n\n[link](http://x.y) words",
    "Windows\r\nline ends\r\n\r\n- item\r\n\r\n```\r\ncode\r\n\r\n```\r\n\r\nlast",
    "```\nfence at the start\n\n```\n|not a table\n\n| h |\n|--|\n| r |\n",
]


def test_md_incremental_matches_full():
    p = Panel()
    m, lua = p.m, p.lua
    eq = lua.globals().OPS_EQUAL
    bad = []
    for t_i, text in enumerate(MD_TEXTS):
        for width in (300, 120):
            L = None
            steps = sorted(set(list(range(1, len(text) + 1, 3)) + [len(text)]))
            for n in steps:
                t = text[:n]
                L = m.md_layout(L, t, width)
                ops, h = m.layout_md(t, width, 14)
                ok, why = eq(L.ops, ops)
                if not ok or L.h != h:
                    bad.append((t_i, width, n, why, L.h, h))
                    break
            fresh = m.md_layout(None, text, width)  # one-shot (completed message) path
            ok, why = eq(fresh.ops, m.layout_md(text, width, 14)[0])
            if not ok:
                bad.append((t_i, width, "fresh", why))
    check("H1: incremental layout = full layout at every streamed length (fences, tables, lists, CRLF)", not bad, bad[:3])
    L = None
    big = "".join("Paragraph %d with some words in it.\n\n" % i for i in range(400))
    for n in (len(big) // 2, len(big)):
        L = m.md_layout(L, big[:n], 300)
    check("H1: a long reply keeps its prefix (only the tail is laid out again)", L.cut > len(big) - 80, L.cut)


def _chat(p, n):
    msgs = []
    for i in range(n):
        msgs.append({"type": "user", "id": "u%d" % i, "content": {"text": "question %d" % i}})
        msgs.append({"type": "assistant", "id": "a%d" % i, "content": {"text": "answer %d\n\nwith **two** paragraphs" % i},
                     "toolCalls": [{"name": "mcp__reaper__status"}, {"name": "Bash"}] if i % 2 else []})
    return msgs


def test_offscreen_messages_are_dummies():
    p = Panel(SESSION)
    p.boot()
    p.sse({"type": "connected", "isActive": False})
    (req,) = find(p.requests(), "GET", "/sessions/s1/messages")
    p.reply(req, 200, _chat(p, 60))
    p.S.win_from = 1  # the whole transcript in the window, as after scrolling up to the first message
    g, ui = p.lua.globals(), p.lua.globals().UI
    lay = g.LAYOUT(400, 600)
    p.m.draw_log()
    total = lay.y
    lay.y, lay.scroll = 0, total / 2
    g.UI = p.lua.table()
    p.m.draw_log()
    calls = [g.UI[i] for i in range(1, len(g.UI) + 1)]
    texts = [c for c in calls if c.name == "DrawList_AddTextEx"]
    ys = [c.args[5] for c in texts]
    check("H2: content height unchanged when off-screen messages are skipped", lay.y == total, (lay.y, total))
    check("H2: only messages near the visible window draw text",
          texts and all(-260 <= y <= 600 + 260 for y in ys), (len(texts), min(ys or [0]), max(ys or [0])))
    dummies = [c for c in calls if c.name == "Dummy"]
    check("H2: off-screen messages emit a Dummy and nothing else",
          len(dummies) > 100 and len(calls) < 6 * len(dummies) + 400, (len(dummies), len(calls)))
    lay.w, lay.y = 300, 0  # width change: every height is measured again
    p.m.draw_log()
    widths = {(m._h.w if m._h else None) for m in p.lua_list(p.S.msgs)}
    check("H2: a width change re-measures every message", widths == {300}, widths)
    h300 = lay.y
    lay.y = 0
    p.m.draw_log()
    check("H2: and then culls again with the new heights", lay.y == h300, (lay.y, h300))


WIN = 60


def _loaded(n_rounds, msgs=None, src=None):
    p = Panel(SESSION, src=src)
    p.boot()
    p.sse({"type": "connected", "isActive": False})
    (req,) = find(p.requests(), "GET", "/sessions/s1/messages")
    p.reply(req, 200, msgs if msgs is not None else _chat(p, n_rounds))
    return p


def _frame(p, lay, scroll=None):
    """One log frame: returns (calls, texts {text: screen y}); applies the frame's last SetScrollY afterwards, the way
    ImGui does on the next Begin."""
    g = p.lua.globals()
    lay.y = 0
    if scroll is not None:
        lay.scroll = scroll
    g.UI = p.lua.table()
    p.m.draw_log()
    calls = [g.UI[i] for i in range(1, len(g.UI) + 1)]
    texts = {}
    for c in calls:
        if c.name == "DrawList_AddTextEx" and 0 <= c.args[5] <= lay.h:
            texts.setdefault(c.args[7], c.args[5])
    sets = [c.args[2] for c in calls if c.name == "SetScrollY"]
    p.S.sy_last = sets[-1] if sets else lay.scroll
    lay.scroll = p.S.sy_last
    return calls, texts


def _bottom(p, lay):
    _frame(p, lay)
    _frame(p, lay, max(0, lay.y - lay.h))
    return _frame(p, lay, max(0, lay.y - lay.h))


def test_window_cost_is_constant():
    counts = {}
    for rounds in (50, 1500):
        p = _loaded(rounds)
        p.S.follow = True
        lay = p.lua.globals().LAYOUT(400, 600)
        calls, _ = _bottom(p, lay)
        counts[rounds * 2] = len(calls)
        walked = sum(1 for m in p.lua_list(p.S.msgs) if m._h)
        if rounds == 1500:
            check("W1: 3000 messages: only the last %d are laid out" % WIN, walked <= WIN + 2, walked)
            check("W1: window starts %d from the end" % WIN, p.S.win_from == 3000 - WIN + 1, p.S.win_from)
    check("W1: a frame costs the same ImGui calls for 3000 messages as for 100 (O(window), not O(total))",
          counts[3000] <= counts[100] + 10, counts)


def test_context_tag_ignores_height():
    p = _loaded(1)
    p.S.msgs[1]._had, p.S.msgs[1]._ctx, p.S.msgs[1]._body = True, "\nproject: Song\n", "question 0"
    lay = p.lua.globals().LAYOUT(400, 600)
    p.lua.execute("RET.GetContentRegionAvail = function() return 400, 0 end")  # the log is filled to the last pixel
    calls, _ = _frame(p, lay)
    widths = [c.args[3] for c in calls if c.name == "InvisibleButton" and "##ctxtag_" in c.args[2]]
    # 10 px LED + "REAPER context" + "Song" + 8 px gap, 7 px per character
    check("context tag: as wide as its text when no height is left (ImGui asserts on 0)", widths == [10 + 98 + 28 + 8], widths)


def test_window_grows_at_top_and_keeps_position():
    p = _loaded(1500)
    lay = p.lua.globals().LAYOUT(400, 600)
    p.S.follow = True
    _bottom(p, lay)
    p.S.follow = False
    _, before = _frame(p, lay, 0)
    p.S.sy_last = 0
    start = p.S.win_from
    calls, during = _frame(p, lay, 0)
    check("W2: reaching the top grows the window by %d" % WIN, p.S.win_from == start - WIN, (start, p.S.win_from))
    check("W2: the top of the window shows text", len(before) >= 5, before)
    check("W2: the growing frame looks the same (older messages laid out out of sight)", during == before,
          (sorted(before.items())[:3], sorted(during.items())[:3]))
    check("W2: the scroll moves down by the inserted height", lay.scroll > 600, lay.scroll)
    _, after = _frame(p, lay)
    check("W2: next frame the same text sits at the same screen y", after == before,
          (sorted(before.items())[:3], sorted(after.items())[:3]))
    _, again = _frame(p, lay)
    check("W2: and stays there (no growth away from the top)", again == before and p.S.win_from == start - WIN)
    check("W2: the hint line is drawn while older messages exist",
          any(c.name == "TextDisabled" and c.args[2] == "Load earlier messages" for c in calls))


def test_window_click_hint_and_first_message():
    p = _loaded(40)  # 80 messages: one growth reaches the first message and the hint goes away
    lay = p.lua.globals().LAYOUT(400, 600)
    p.S.follow = False
    g = p.lua.globals()
    _frame(p, lay, 300)
    _, before = _frame(p, lay, 300)
    g.RET.IsItemClicked = p.lua.eval("function() return true end")
    _frame(p, lay)
    g.RET.IsItemClicked = None
    check("W3: clicking the hint loads the rest", p.S.win_from == 1, p.S.win_from)
    calls, after = _frame(p, lay)
    check("W3: no hint once the first message is in", not any(c.name == "TextDisabled" and c.args[2] == "Load earlier messages"
                                                              for c in calls))
    check("W3: text on screen", len(before) >= 5, before)
    check("W3: the view stays put even though the hint line went away", after == before,
          (sorted(before.items())[:2], sorted(after.items())[:2]))


def test_window_shrinks_when_following():
    p = _loaded(1500)
    lay = p.lua.globals().LAYOUT(400, 600)
    p.S.follow = True
    _bottom(p, lay)
    p.S.follow = False
    for _ in range(4):
        p.S.sy_last = 0
        _frame(p, lay, 0)
    grown = 3001 - p.S.win_from
    check("W4: scrolled up past %d messages" % (3 * WIN), grown > 3 * WIN, grown)
    p.S.follow = False
    _bottom(p, lay)
    check("W4: at the bottom but not following: the window is left alone", 3001 - p.S.win_from == grown)
    p.S.follow = True
    _, before = _frame(p, lay, max(0, lay.y - lay.h))
    _, after = _frame(p, lay)
    check("W4: following again cuts back to the last %d" % WIN, p.S.win_from == 3000 - WIN + 1, p.S.win_from)
    check("W4: the bottom shows text", len(before) >= 5, before)
    check("W4: the cut keeps the bottom in place", after == before and lay.scroll <= lay.y - lay.h + 1,
          (sorted(before.items())[:2], sorted(after.items())[:2], lay.scroll, lay.y))


def test_window_new_messages():
    p = _loaded(200)
    lay = p.lua.globals().LAYOUT(400, 600)
    p.S.follow = True
    _bottom(p, lay)
    lua = p.lua
    msgs = p.S.msgs
    for k in range(4):
        msgs[len(msgs) + 1] = lua.table_from({"role": "user", "text": "new %d" % k})
    _frame(p, lay)
    check("W5: following: the window start advances with new messages", p.S.win_from == len(msgs) - WIN + 1,
          (p.S.win_from, len(msgs)))
    p.S.follow = False
    start = p.S.win_from
    _, before = _frame(p, lay, 200)
    for k in range(4):
        msgs[len(msgs) + 1] = lua.table_from({"role": "user", "text": "more %d" % k})
    _, after = _frame(p, lay, 200)
    check("W5: reading scrolled up: new messages don't move the window or the view",
          p.S.win_from == start and after == before, (start, p.S.win_from))


def test_window_resets_on_session_switch():
    p = _loaded(1500)
    lay = p.lua.globals().LAYOUT(400, 600)
    p.S.win_from = 7
    p.lua.globals().EXT_STATE["Hibiki/demo_new"] = "1"
    p.m.demo_tick(p.lua.globals().NOW)
    check("W6: new chat / session switch drops the window", p.S.win_from is None, p.S.win_from)
    p.S.sid = "s1"
    p.m.refresh_messages(True)
    (req,) = find(p.requests(), "GET", "/sessions/s1/messages")
    p.reply(req, 200, _chat(p, 1500))
    _frame(p, lay)
    check("W6: a fresh load shows the last %d" % WIN, p.S.win_from == 3000 - WIN + 1, p.S.win_from)


def test_window_tool_run_boundary():
    msgs = []
    for i in range(100):
        msgs.append({"type": "user", "id": "u%d" % i, "content": {"text": "q %d" % i}})
        msgs.append({"type": "assistant", "id": "a%d" % i, "content": {"text": "a %d" % i}})
    run = [{"type": "assistant", "id": "t%d" % i, "content": {"text": ""}, "toolCalls": [{"name": "Bash"}]}
           for i in range(30)]
    msgs = msgs[:150] + run + msgs[150:]  # the run covers 151..180; n = 230, so n - 59 = 171 falls inside it
    p = _loaded(0, msgs)
    lay = p.lua.globals().LAYOUT(400, 600)
    p.S.follow = True
    _bottom(p, lay)
    check("W7: the window starts at the first message of a tool-only run, not inside it", p.S.win_from == 151,
          p.S.win_from)
    first = p.S.msgs[151]
    check("W7: the whole run is one lane held by its first message", first._hl and first._hl.key == 30,
          first._hl and first._hl.key)
    check("W7: no lane cache on messages inside the run",
          all(not p.S.msgs[i]._hl for i in range(152, 181)))


def test_tool_label_one_line():
    cmd = "cd \"/Volumes/SSD/REAPER project\" && python3 -I -c '\np=\"a.RPP\"\nfor ln in open(p):\n  s=ln.strip()'"
    msgs = [{"type": "user", "id": "u1", "content": {"text": "q"}},
            {"type": "assistant", "id": "a1", "content": {"text": "done"},
             "toolCalls": [{"name": "mcp__reaper_mcp__run_lua"}, {"name": cmd}]}]
    p = _loaded(0, msgs)
    lay = p.lua.globals().LAYOUT(400, 600)
    p.S.follow = True
    _bottom(p, lay)
    tl = list(p.S.msgs[2]._tl.values())
    check("tool lane: a multi-line command title becomes one line", tl[0] == "run_lua" and tl[1].startswith("cd ")
          and not any("\n" in x for x in tl), tl)


def bench():
    """Per-frame Lua time and ImGui call count, HEAD panel vs this one (mock ImGui; Lua cost includes the mocks)."""
    import subprocess
    import time
    old = subprocess.run(["git", "show", "HEAD:panel/Hibiki.lua"], cwd=PANEL.parent.parent, capture_output=True,
                         text=True).stdout
    print("%-8s %6s %16s %16s" % ("version", "msgs", "lua ms/frame", "ImGui calls"))
    for label, src in (("before", old), ("after", None)):
        for rounds in (50, 500, 1500):
            p = _loaded(rounds, src=src)
            p.S.follow = True
            lay = p.lua.globals().LAYOUT(400, 600)
            calls, _ = _bottom(p, lay)
            g = p.lua.globals()
            g.RECORD = False
            frames = 60
            t = time.perf_counter()
            for _ in range(frames):
                lay.y = 0
                p.m.draw_log()
            ms = (time.perf_counter() - t) / frames * 1000
            print("%-8s %6d %16.3f %16d" % (label, rounds * 2, ms, len(calls)))


def test_truncate_binary_search():
    p = Panel()
    tr = p.m.truncate
    check("truncate: fits unchanged", tr("short", 100) == "short")
    out = tr("abcdefghijklmnopqrstuvwxyz", 70)  # 7 px per char: 9 chars + "…" = 70
    check("truncate: longest prefix + ellipsis that fits", out == "abcdefghi…", out)
    out = tr("中文标题很长很长", 30)
    check("truncate: cuts on UTF-8 character boundaries", out == "中文标…", out)


def test_sse_backlog_crlf():
    p = Panel(SESSION)
    p.boot()
    p.sse({"type": "connected", "isActive": True})
    events = "".join("event: message\r\ndata: " + json.dumps({"type": "stream_delta", "text": "%d," % i}) + "\r\n\r\n"
                     for i in range(1000))
    cut = events.index("\r\n\r\n", len(events) // 3) + 1  # the chunk ends between \r and \n
    with open(p.S.stream.file, "ab") as f:
        f.write(events[:cut].encode())
    p.m.poll_stream()
    with open(p.S.stream.file, "ab") as f:
        f.write(events[cut:].encode())
    first = p.S.live[1].text.count(",") if len(p.S.live) else 0
    for _ in range(10):
        p.m.poll_stream()
    want = "".join("%d," % i for i in range(1000))
    check("M4: at most 400 events per frame", 0 < first <= 400, first)
    check("M4: a 1000-event CRLF backlog split mid-\\r\\n parses completely and in order",
          len(p.S.live) == 1 and p.S.live[1].text == want, p.S.live[1].text[-40:] if len(p.S.live) else None)


def test_incremental_transcript():
    p = Panel(SESSION)
    p.boot()
    p.sse({"type": "connected", "isActive": False})
    (req,) = find(p.requests(), "GET", "/sessions/s1/messages")
    check("M5: reconnect fetches the full transcript", "?" not in req.url, req.url)
    p.reply(req, 200, _chat(p, 2))
    first = p.S.msgs[1]
    first.marker = "kept"
    p.type_and_send("third question")
    p.sse({"type": "session_idle"})
    (req,) = find(p.requests(), "GET", "/messages?after=u1")
    check("M5: turn end asks only for messages after the one before the last reply", req is not None)
    p.reply(req, 200, {"after": "u1", "messages": [
        {"type": "assistant", "id": "a1", "content": {"text": "answer 1 (final)"}},
        {"type": "user", "id": "u2", "content": {"text": "third question"}},
        {"type": "assistant", "id": "a2", "content": {"text": "third answer"}}]})
    texts = [m.text for m in p.lua_list(p.S.msgs)]
    check("M5: merge keeps earlier messages (and their caches) and replaces the tail",
          texts == ["question 0", "answer 0\n\nwith **two** paragraphs", "question 1", "answer 1 (final)",
                    "third question", "third answer"] and p.S.msgs[1].marker == "kept", texts)
    p.sse({"type": "session_idle"})
    (req,) = find(p.requests(), "GET", "/messages?after=u2")
    p.reply(req, 200, _chat(p, 1))  # Gamut's own API: plain array = the whole transcript
    texts = [m.text for m in p.lua_list(p.S.msgs)]
    check("M5: an array answer replaces everything", len(texts) == 2 and p.S.msgs[1].marker is None, texts)
    p.sse({"type": "session_idle"})
    (req,) = find(p.requests(), "GET", "/messages?after=u0")
    p.reply(req, 200, {"full": True, "messages": _chat(p, 3)})
    check("M5: {full: true} replaces everything", len(p.S.msgs) == 6)
    p.sse({"type": "session_idle"})
    (req,) = find(p.requests(), "GET", "/messages?after=u2")
    p.S.msgs = p.lua.table()  # the anchor vanished locally (session switch race): fall back to a full fetch
    p.reply(req, 200, {"after": "u2", "messages": []})
    check("M5: unknown local anchor refetches in full", find(p.requests(), "GET", "/sessions/s1/messages"))


def test_private_dir():
    home = tempfile.mkdtemp()
    if OS_NAME.startswith("Win"):
        p = Panel(env={"TEMP": None, "TMP": None, "LOCALAPPDATA": home})
        check("#4 win: no TEMP -> %LOCALAPPDATA%\\Hibiki", p.m.DIR == home + "\\Hibiki\\", p.m.DIR)
        check("#4 win: q() closes % out of the quotes and refuses a double quote",
              p.m.q("a%PATH%b") == '"a"%"PATH"%"b"' and p.lua.eval("pcall")(p.m.q, 'x"y')[0] is False)
        return
    for tmp in (None, "/tmp", "/tmp/"):
        p = Panel(env={"TMPDIR": tmp})
        check("#4: TMPDIR=%r -> ~/Library/Caches/Hibiki, never /tmp" % tmp,
              p.m.DIR == str(p.tmp) + "/Library/Caches/Hibiki/", p.m.DIR)
    cmds = p.lua_list(p.lua.globals().CMDS)
    check("#4: the dir is created mode 700", any("mkdir -p -m 700" in c and "chmod 700" in c for c in cmds), cmds[:2])
    p = Panel(token="secret")
    cmds = p.lua_list(p.lua.globals().CMDS)
    i = next((n for n, c in enumerate(cmds) if "umask 077" in c and "chmod 600" in c and "gateway-auth" in c), None)
    j = next((n for n, c in enumerate(cmds) if "/usr/bin/curl" in c), None)
    check("#4: the auth header file is made 600 before the token is written", i is not None and j is not None and i < j)


def test_ids_validated():
    p = Panel({"agent": "acp-fake", "agent_name": "Fake", "session_acp-fake": "../../etc"})
    check("#9: a bad saved session id is dropped", p.S.sid == "")
    p.boot([{"slug": "ok-1", "name": "A", "backend": "acp"}, {"slug": "x;rm -rf ~", "name": "B", "backend": "acp"},
            {"slug": "..", "name": "C", "backend": "acp"}])
    check("#9: agents with unsafe slugs are ignored", [a.slug for a in p.lua_list(p.S.agents)] == ["ok-1"])
    p.S.agent, p.S.sid = "a b", "s1"  # set behind the validation: the URL still gets an encoded segment
    p.m.refresh_messages(True)
    cmds = [r.cmd.replace('"%"', "%") for r in p.requests()]
    check("#9: an unsafe slug never reaches a URL raw", cmds and all("a b" not in c for c in cmds)
          and any("/api/agents/a%20b/sessions/s1/messages" in c for c in cmds), cmds)


def _recover_job(p):
    cmds = p.lua_list(p.lua.globals().CMDS)
    job = [c for c in cmds if "recover --json" in c]
    out = re.search(r"""> ['"]([^'"]+recover[^'"]+)\.out['"]""", job[-1]).group(1) if job else None
    return job, out


def test_demo_typing():
    p = Panel(SESSION)
    p.boot()
    p.requests()
    text = "Make the pizz brighter, 中文 ok."
    p.lua.globals().EXT_STATE["Hibiki/demo_type"] = text
    t, partial, sent = 100.0, [], []
    for _ in range(400):
        p.m.demo_tick(t)
        partial.append(p.S.input)
        sent += [r for r in p.requests() if r.method == "POST" and "/messages" in r.url]
        if sent:
            break
        t += 0.05
    typed = [x for x in partial if x]
    check("demo: types the text gradually (valid UTF-8 prefixes) and then sends it once",
          len(set(typed)) > 10 and all(text.startswith(x) for x in typed) and len(sent) == 1
          and "Hibiki/demo_type" not in dict(p.lua.globals().EXT_STATE), (len(set(typed)), len(sent)))


def test_title_follows_gamut_rename():
    p = Panel({"agent": "ag1", "agent_name": "Music", "session_ag1": "s1", "title_ag1": "Make the pizz brighter"})
    p.boot([{"slug": "ag1", "name": "Music"}])
    p.requests()
    p.sse({"type": "session_updated"})
    p.m.frame()
    lists = [r for r in p.requests() if r.method == "GET" and r.url.endswith("/sessions")]
    if lists:
        p.reply(lists[-1], 200, [{"id": "s1", "name": "Brighter pizz in the kick sidechain"}, {"id": "s2", "name": "Other"}])
    check("title: Gamut's session_updated refetches the list and the header takes the new name (and persists it)",
          len(lists) == 1 and p.S.title == "Brighter pizz in the kick sidechain"
          and dict(p.lua.globals().EXT_STATE).get("Hibiki/title_ag1") == "Brighter pizz in the kick sidechain",
          (len(lists), p.S.title))


def test_recover():
    for case in ("ok", "bad", "missing"):
        p = Panel(SESSION)
        p.boot()
        p.sse({"type": "connected", "isActive": True}, {"type": "stream_delta", "text": "stuck"})
        p.requests()
        p.lua.execute("HIBIKI_TEST.sh('noop')")
        p.m.REC.start()
        job, base = _recover_job(p)
        reqs = p.requests()
        check("recover(%s): interrupts the running turn and starts the CLI in the background" % case,
              job and find(reqs, "POST", "/sessions/s1/interrupt") and p.m.REC.running is True
              and (job[-1].endswith("&") or "cmd.exe" in job[-1]), job)
        if not base:
            continue
        if case == "ok":
            body, code = json.dumps({"ok": True, "steps": [{"name": "gateway", "ok": True, "detail": "restarted"},
                                                          {"name": "bridge", "ok": False, "detail": "REAPER not running"}]}), 0
        elif case == "bad":
            body, code = "Traceback: boom", 1
        else:
            body, code = "", 127
        Path(base + ".out").write_text(body)
        Path(base + ".done").write_text(str(code))
        p.m.poll_http()
        lines = [l.text for l in p.lua_list(p.m.REC.lines)] if p.m.REC.lines else []
        if case == "ok":
            check("recover(ok): one line per step", lines == ["✓ gateway — restarted", "✗ bridge — REAPER not running"], lines)
        else:
            check("recover(%s): says to run hibiki recover in Terminal" % case,
                  len(lines) == 1 and "hibiki recover" in lines[0] and "Terminal" in lines[0], lines)
        check("recover(%s): not running any more" % case, p.m.REC.running is False)
        reqs = p.requests()
        (agents,) = [r for r in reqs if r.url.endswith("/api/agents")]
        p.reply(agents, 200, [{"slug": "acp-fake", "name": "Fake", "backend": "acp"}])
        reqs = p.requests()
        check("recover(%s): hosts re-resolved, chat reloaded in full and the stream restarted" % case,
              any(r.stream and r.url.endswith("/sessions/s1/stream") for r in reqs)
              and find(reqs, "GET", "/sessions/s1/messages"), reqs)


def _update_jobs(p):
    return [c for c in p.lua_list(p.lua.globals().CMDS) if " update --" in c]


def _finish_update(p, cmd, body, code=0):
    base = re.search(r"""> ['"]([^'"]+update[^'"]+)\.out['"]""", cmd).group(1)
    Path(base + ".out").write_text(body if isinstance(body, str) else json.dumps(body))
    Path(base + ".done").write_text(str(code))
    p.m.poll_http()


def _settings(p, click=None):
    """Draw one frame with the settings window open; click: the id of a light/LED button to press."""
    g = p.lua.globals()
    g.LAYOUT(400, 600)
    p.lua.execute("UI = {}; RET.Begin = function(_, name) if name:find('hibiki_cfg', 1, true) then return true, true end end; "
                  "RET.GetCursorPosX = function() return 0 end; RET.GetFrameHeight = function() return 20 end; "
                  "RET.GetItemRectMin = function() return 0, 0 end; RET.GetItemRectMax = function() return 0, 0 end")
    if click:
        p.lua.execute("RET.InvisibleButton = function(_, id, w, h) return id == %r end" % click)
    p.S.cfgwin = True
    try:
        p.m.frame()
    finally:
        p.lua.execute("RET.Begin, RET.InvisibleButton, RET.GetCursorPosX, RET.GetFrameHeight = nil, nil, nil, nil; "
                      "RET.GetItemRectMin, RET.GetItemRectMax = nil, nil")
        g.LAYOUT(400, 600)
    texts = []
    ui = p.lua.globals().UI
    for i in range(1, len(ui) + 1):
        e = ui[i]
        if e.name in ("Text", "TextColored", "TextDisabled"):
            args = [e.args[k] for k in range(1, e.args.n + 1)]
            texts.append(str(args[-1]))
    return texts


CODEX_CONFIG = [  # codex-acp 2.14.1 session/new on the Mac (2026-12-13), in its order
    {"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": "gpt-6.3-astra",
     "options": [{"value": "gpt-6.3-astra", "name": "6.3 Astra"}]},
    {"id": "reasoning_effort", "name": "Reasoning effort", "category": "thought_level", "type": "select",
     "currentValue": "medium", "options": [{"value": "medium", "name": "Medium"}, {"value": "high", "name": "High"}]},
    {"id": "fast-mode", "name": "Fast mode", "category": "speed", "type": "select", "currentValue": "off",
     "options": [{"value": "off", "name": "Off"}, {"value": "on", "name": "On"}]},
    {"id": "mode", "name": "Mode", "category": "mode", "type": "select", "currentValue": "agent",
     "options": [{"value": "read-only", "name": "Read-only"}, {"value": "workspace-write", "name": "Workspace access"},
                 {"value": "agent", "name": "Auto review"}, {"value": "agent-full-access", "name": "Full access"}]},
    {"id": "collaboration_mode", "name": "Collaboration mode", "category": "collaboration_mode", "type": "select",
     "currentValue": "default", "options": [{"value": "default", "name": "Default"}, {"value": "plan", "name": "Plan"}]},
]


def test_settings_show_every_agent_option():
    p = Panel(SESSION)
    reqs = p.boot()
    (cfg,) = find(reqs, "GET", "/config")
    p.reply(cfg, 200, json.dumps({"configOptions": CODEX_CONFIG}))
    texts = _settings(p)
    ui = p.lua.globals().UI
    combos = {}
    for i in range(1, len(ui) + 1):
        e = ui[i]
        if e.name == "BeginCombo":
            combos[str(e.args[2])] = str(e.args[3])
    check("settings: Model / Effort / Mode, then Collaboration mode and Fast mode under their own names",
          all(t in texts for t in ("Model:", "Effort:", "Mode:", "Collaboration mode:", "Fast mode:")), texts)
    check("settings: Effort is the thought_level option, not Fast mode",
          combos.get("##cfg_effort") == "Medium" and combos.get("##cfg_mode") == "Auto review"
          and combos.get("##cfg_x1") == "Off" and combos.get("##cfg_x2") == "Default", combos)
    check("header: model label is model + reasoning effort", p.m.model_label() == "6.3 Astra · Medium", p.m.model_label())
    p.lua.execute("RET.BeginCombo = function(_, id) return id == '##cfg_x2' end; "
                  "RET.Selectable = function(_, label) return label == 'Plan##x2plan' end")
    try:
        _settings(p)
    finally:
        p.lua.execute("RET.BeginCombo, RET.Selectable = nil, nil")
    check("settings: picking Plan stores collaboration_mode=plan for the next message",
          p.S.cfg_sel["collaboration_mode"] == "plan", dict(p.S.cfg_sel))
    older = [dict(o, category="model_config") if o["id"] == "fast-mode" else o  # codex-acp 2.2.2 shape
             for o in CODEX_CONFIG if o["id"] != "reasoning_effort"]
    p.S.cfg_opts = p.lua.table_from([p.lua.table_from(dict(o, options=p.lua.table_from(
        [p.lua.table_from(x) for x in o["options"]]))) for o in older])
    texts = _settings(p)
    check("settings: with no thought_level option, a model_config option stands in as Effort",
          "Effort:" in texts and "Fast mode:" not in texts and "Collaboration mode:" in texts, texts)


UPDATE_OK = {"current": "0.5.1-dev.4", "latest": "0.5.1-dev.4", "tag": "v0.5.1-dev.4", "url": "https://x",
             "published": "2026-10-20T10:00:00Z", "update_available": False, "channel": "dev", "notes": ""}
UPDATE_NEW = dict(UPDATE_OK, latest="0.5.1-dev.5", tag="v0.5.1-dev.5", published="2026-10-23T10:00:00Z",
                  update_available=True)


def test_update_check():
    import time
    for case in ("up-to-date", "available", "error", "missing"):
        p = Panel(dict(SESSION, upd_at=str(int(time.time()))))
        p.boot()
        texts = _settings(p, "##lb_updcheck")
        jobs = _update_jobs(p)
        check("update(%s): Check for updates starts `hibiki update --check --json` in the background" % case,
              len(jobs) == 1 and " update --check --json" in jobs[0] and p.m.UPD.running == "check"
              and (jobs[0].endswith("&") or "cmd.exe" in jobs[0]) and "--install" not in jobs[0], jobs)
        if not jobs:
            continue
        if case == "up-to-date":
            _finish_update(p, jobs[0], UPDATE_OK)
        elif case == "available":
            _finish_update(p, jobs[0], UPDATE_NEW)
        elif case == "error":
            _finish_update(p, jobs[0], {"current": "0.5.1-dev.4", "error": "<urlopen error offline>"}, 1)
        else:
            _finish_update(p, jobs[0], "", 127)
        texts = _settings(p)
        ext = dict(p.lua.globals().EXT_STATE)
        check("update(%s): no longer running" % case, p.m.UPD.running is None)
        if case == "up-to-date":
            check("update(up-to-date): 'Version 0.5.1-dev.4' + 'Up to date'; check time saved",
                  "Version 0.5.1-dev.4" in texts and "Up to date" in texts and ext.get("Hibiki/upd_at", "") != "", texts)
        elif case == "available":
            check("update(available): '0.5.1-dev.5 available (Oct 23)' with an Install button",
                  "0.5.1-dev.5 available (Oct 23)" in texts and p.m.UPD.available is True, texts)
        elif case == "error":
            check("update(error): the CLI's error is shown", "<urlopen error offline>" in texts and p.m.UPD.err, texts)
        else:
            check("update(missing): says the hibiki command was not found",
                  any("not found" in t for t in texts), texts)


def test_update_install():
    import time
    p = Panel(dict(SESSION, upd_at=str(int(time.time())), upd_current="0.5.1-dev.4", upd_latest="0.5.1-dev.5",
                   upd_available="1", upd_published="2026-10-23T10:00:00Z"))
    p.boot()
    texts = _settings(p)
    check("install: cached result shows the available version", "0.5.1-dev.5 available (Oct 23)" in texts
          and not _update_jobs(p), texts)
    _settings(p, "##lb_updinstall")
    jobs = _update_jobs(p)
    check("install: Install runs `hibiki update --install --json` in the background",
          len(jobs) == 1 and " update --install --json" in jobs[0] and p.m.UPD.running == "install", jobs)
    if not jobs:
        return
    texts = _settings(p)
    check("install: shows Downloading…", "Downloading…" in texts, texts)
    _finish_update(p, jobs[0], dict(UPDATE_NEW, installer="/tmp/x.pkg", launched=["open", "/tmp/x.pkg"],
                                     message="installer opened"))
    texts = _settings(p)
    check("install: tells the user to finish the installer and restart REAPER",
          any(t.startswith("Installer opened") and "restart REAPER" in t for t in texts), texts)
    p2 = Panel(dict(SESSION, upd_at=str(int(time.time())), upd_current="0.5.1-dev.4", upd_latest="0.5.1-dev.5",
                    upd_available="1"))
    p2.boot()
    _settings(p2, "##lb_updinstall")
    _finish_update(p2, _update_jobs(p2)[0], {"current": "0.5.1-dev.4", "error": "sha256 mismatch; nothing was installed"}, 1)
    texts = _settings(p2)
    check("install: the CLI's refusal is shown", "sha256 mismatch; nothing was installed" in texts, texts)


def test_update_auto_check():
    import time
    p = Panel(dict(SESSION, upd_at=str(int(time.time()) - 25 * 3600), upd_current="0.5.1-dev.4"))
    p.boot()
    p.S.cfgwin_was = False
    _settings(p)
    jobs = _update_jobs(p)
    check("auto: opening settings with a check older than 24 h checks once, never installs",
          len(jobs) == 1 and "--check" in jobs[0] and "--install" not in jobs[0], jobs)
    _settings(p)
    check("auto: not again while the window stays open", len(_update_jobs(p)) == 1)
    p = Panel(dict(SESSION, upd_at=str(int(time.time()) - 3600)))
    p.boot()
    p.S.cfgwin_was = False
    _settings(p)
    check("auto: a check under 24 h old is not repeated", not _update_jobs(p), _update_jobs(p))
    _settings(p, "##cb_upddev")
    jobs = _update_jobs(p)
    ext = dict(p.lua.globals().EXT_STATE)
    check("release candidates checkbox: persisted and re-checks with --channel dev",
          ext.get("Hibiki/upd_dev") == "1" and len(jobs) == 1 and "--channel dev" in jobs[0], (ext.get("Hibiki/upd_dev"), jobs))


# ---------------------------------------------------------------- studio.lua

STUDIO_FAKES = r"""
UNDO, REDO = {}, {}
reaper.Undo_CanUndo2 = function() return UNDO[#UNDO] end
reaper.Undo_CanRedo2 = function() return REDO[#REDO] end
reaper.Undo_DoUndo2 = function() REDO[#REDO + 1] = table.remove(UNDO) end
reaper.Undo_DoRedo2 = function() UNDO[#UNDO + 1] = table.remove(REDO) end
-- 120 BPM 4/4: 2 s per bar
reaper.TimeMap2_timeToBeats = function(_, t) local qn = t * 2; return qn % 4, math.floor(qn / 4), 4, qn, 4 end
GMEM = {}
reaper.gmem_read = function(i) return GMEM[i] or 0 end
function METER_FRAMES(from, n, t0, fn)
  GMEM[0], GMEM[2], GMEM[3] = 1, 1200, 16
  for k = 0, n - 1 do
    local i = from + k
    local o = 8 + (i % 1200) * 16
    local f = fn(k)
    GMEM[o] = t0 + k * 0.1
    GMEM[o + 2], GMEM[o + 3], GMEM[o + 4], GMEM[o + 5] = f.m, f.s, f.tp, f.tp - 0.3
    GMEM[o + 6], GMEM[o + 7] = f.corr or 0.8, -12
    for b = 0, 7 do GMEM[o + 8 + b] = -20 - b * 2 end
  end
  GMEM[1] = from + n
end
TRACKS = {}
reaper.CountTracks = function() return #TRACKS end
reaper.GetTrack = function(_, i) return TRACKS[i + 1] end
reaper.GetMasterTrack = function() return MASTER end
MASTER = { name = 'MASTER', ext = {}, mute = 0 }
reaper.GetTrackName = function(t) return true, t.name end
reaper.GetSetMediaTrackInfo_String = function(t, key, v, set)
  if not t then return false, '' end
  local k = key:gsub('^P_EXT:', '')
  if set then t.ext[k] = v end
  return t.ext[k] ~= nil, t.ext[k] or ''
end
reaper.GetMediaTrackInfo_Value = function(t, key) if key == 'B_MUTE' then return t.mute end return 0 end
reaper.SetMediaTrackInfo_Value = function(t, key, v) if key == 'B_MUTE' then t.mute = v end end
LAYOUT(400, 600)
RET.GetFrameHeight = function() return 24 end
RET.GetFrameHeightWithSpacing = function() return 30 end
RET.GetItemRectMin = function() return 0, 0 end
"""


def studio_panel(ext=None):
    p = Panel(dict(SESSION, **(ext or {})))
    p.lua.execute(STUDIO_FAKES)
    p.boot()
    p.requests()
    return p


def test_studio_loads():
    p = Panel(SESSION)
    check("studio: loaded next to the panel, no load error", p.m.studio is not None
          and p.lua.globals().EXT_STATE["Hibiki/error"] is None, p.lua.globals().EXT_STATE["Hibiki/error"])


def test_receipts_turn_and_title():
    p = studio_panel()
    st = p.lua.globals().EXT_STATE
    p.type_and_send("give the pizz another sound")
    turn = st["Hibiki/turn"]
    check("receipts: a sent message tags the bridge's changes with this reply's id", bool(turn) and "." in turn, turn)
    st["Hibiki/receipts"] = json.dumps([{"id": turn, "at": 1, "n": 2, "points": 1, "proj": "",
                                         "lines": ["#11 Pizz: add ReaEQ", "script: local x = 1"]}])
    st["Hibiki/receipts_seq"] = "1"
    p.sse({"type": "stream_delta", "text": "好的。\n\n## 结论\n**Pizz 换成 Celesta，做了 3 个版本。** 细节如下"},
          {"type": "session_idle"})
    p.requests()
    check("receipts: the reply's end clears the turn id", st["Hibiki/turn"] == "")
    check("version history: the reply is titled with its first real sentence (no 'OK', no heading)",
          p.m.studio._R.summary[turn] == "Pizz 换成 Celesta，做了 3 个版本", p.m.studio._R.summary[turn])


def test_meter_context():
    p = studio_panel({"ctx_level": "1"})
    p.lua.execute("METER_FRAMES(0, 0, 0, function() end)")
    p.m.studio.tick(2000)
    # 8 s of playback from bar 3 (t = 4 s): loud at bar 5, an inter-sample peak at bar 6
    p.lua.execute("""METER_FRAMES(0, 80, 4.0, function(k)
      local t = 4 + k * 0.1
      return { m = (t >= 8 and t < 10) and -7 or -10, s = (t >= 8 and t < 10) and -7.5 or -10.5,
               tp = (t >= 10.5 and t < 10.6) and 0.4 or -2, corr = (t >= 6 and t < 6.1) and -0.2 or 0.8 }
    end)""")
    p.m.studio.tick(2001)
    reqs = p.type_and_send("too loud?")
    (post,) = find(reqs, "POST", "/sessions/s1/messages")
    body = post.body["content"]
    line = [l for l in body.split("\n") if l.startswith("meter (")]
    check("meter: the last playback is summarised in the context", len(line) == 1 and "bars 3.1-6.4" in line[0]
          and "LUFS-S max -7.5 @ 5.1" in line[0] and "true peak max 0.4 dBTP @ 6.2" in line[0]
          and "correlation min -0.20 @ 4.1" in line[0], line)
    check("meter: integrated loudness is gated over the playback", "LUFS-I -9." in line[0], line)
    check("meter: band and per-bar lines", "meter bands (mid" in body and "meter per bar (max LUFS-M / max dBTP): 3 -10.0/-2.0 · 4"
          in body, body[-600:])


def test_rack_switch_and_context():
    p = studio_panel({"ctx_level": "1"})
    p.lua.execute("""
      RACK_CMDS = {}
      reaper.Main_OnCommand = function(id) RACK_CMDS[#RACK_CMDS + 1] = id end
      TRACKS = { { name = 'Bass A', ext = { hibiki_var = 'Bass/1' }, mute = 0 },
                 { name = 'Bass B', ext = { hibiki_var = 'Bass/2' }, mute = 1 },
                 { name = 'Keys', ext = {}, mute = 0 } }""")
    p.m.studio.tick(5000)
    groups = p.lua_list(p.m.studio._RK.groups)
    check("rack: tagged sibling tracks form one group, active = the unmuted one",
          len(groups) == 1 and groups[0].name == "Bass" and groups[0].active == 1)
    p.lua.execute("RET.InvisibleButton = function(_, id) return id == '##led_rk1_2' end")
    p.m.studio.rack_row()
    t = p.lua.globals().TRACKS
    check("rack: clicking 2 plays Bass B and mutes Bass A", t[1].mute == 1 and t[2].mute == 0 and t[3].mute == 0)
    check("rack: a click while stopped starts playback (a listen, not just a switch)", 1007 in p.lua_list(p.lua.globals().RACK_CMDS))
    p.lua.execute("RET.InvisibleButton = nil")
    reqs = p.type_and_send("which bass?")
    body = find(reqs, "POST", "/sessions/s1/messages")[0].body["content"]
    check("rack: the context says which variant is playing", 'audition rack "Bass": 2 variants, playing #2 (#2 Bass B)' in body, body[-400:])


def test_rack_keep():
    p = studio_panel()
    p.lua.execute("""
      TRACKS = { { name = 'Bass A', ext = { hibiki_var = 'Bass/1' }, mute = 1 },
                 { name = 'Bass B', ext = { hibiki_var = 'Bass/2' }, mute = 0 },
                 { name = 'Keys', ext = {}, mute = 0 } }
      reaper.DeleteTrack = function(t) for i, x in ipairs(TRACKS) do if x == t then table.remove(TRACKS, i) end end end
      RET.InvisibleButton = function(_, id) return id == '##chip_rkkeep1' end""")
    p.m.studio.tick(5000)
    p.m.studio.rack_row()
    p.lua.execute("RET.InvisibleButton = nil")
    t = p.lua_list(p.lua.globals().TRACKS)
    check("rack: Keep 2 deletes the other variant and clears the tag, in the panel",
          [x.name for x in t] == ["Bass B", "Keys"] and (t[0].ext.hibiki_var or "") == "" and t[0].mute == 0)
    p.m.studio.tick(5002)
    check("rack: the row is gone after Keep", len(p.lua_list(p.m.studio._RK.groups)) == 0)


def test_rack_keep_layered_variant():
    p = studio_panel()
    p.lua.execute("""
      TRACKS = { { name = 'Synths', ext = { hibiki_var = 'Synth/1' }, mute = 1 },
                 { name = 'Synth Body', ext = { hibiki_var = 'Synth/3' }, mute = 0 },
                 { name = 'Synth Air', ext = { hibiki_var = 'Synth/3' }, mute = 0 },
                 { name = 'Synth Bell', ext = { hibiki_var = 'Synth/3' }, mute = 0 },
                 { name = 'Synth Imit', ext = { hibiki_var = 'Synth/2' }, mute = 1 } }
      reaper.DeleteTrack = function(t) for i, x in ipairs(TRACKS) do if x == t then table.remove(TRACKS, i) end end end
      RET.InvisibleButton = function(_, id) return id == '##chip_rkkeep1' end""")
    p.m.studio.tick(5000)
    p.m.studio.rack_row()
    p.lua.execute("RET.InvisibleButton = nil")
    t = p.lua_list(p.lua.globals().TRACKS)
    check("rack: Keep 3 of a 3-track stack keeps every layer, untagged and playing",
          [x.name for x in t] == ["Synth Body", "Synth Air", "Synth Bell"]
          and all((x.ext.hibiki_var or "") == "" and x.mute == 0 for x in t),
          [(x.name, x.ext.hibiki_var, x.mute) for x in t])


def test_rack_lanes():
    p = studio_panel()
    p.lua.execute("""
      LANE_ITEMS = {}
      TRACKS = { { name = 'Pizz', ext = { hibiki_lanes = 'Pizz level' }, mute = 0, freemode = 2, lanes = 3,
                   plays = { [0] = 1, [1] = 0, [2] = 0 }, names = { [0] = '+0 dB', [1] = '-3 dB', [2] = '+3 dB' } } }
      for k = 0, 2 do LANE_ITEMS[#LANE_ITEMS + 1] = { lane = k } end
      local get, set, gets = reaper.GetMediaTrackInfo_Value, reaper.SetMediaTrackInfo_Value, reaper.GetSetMediaTrackInfo_String
      reaper.GetMediaTrackInfo_Value = function(t, k)
        if k == 'I_FREEMODE' then return t.freemode or 0 end
        if k == 'I_NUMFIXEDLANES' then return t.lanes or 1 end
        local l = k:match('^C_LANEPLAYS:(%d+)$')
        if l then return t.plays[tonumber(l)] end
        return get(t, k)
      end
      reaper.SetMediaTrackInfo_Value = function(t, k, v)
        if k == 'I_FREEMODE' then t.freemode = v; return end
        local l = k:match('^C_LANEPLAYS:(%d+)$')
        if l then t.plays[tonumber(l)] = v; return end
        return set(t, k, v)
      end
      reaper.GetSetMediaTrackInfo_String = function(t, k, v, s)
        local l = k:match('^P_LANENAME:(%d+)$')
        if l then return true, t.names[tonumber(l)] end
        return gets(t, k, v, s)
      end
      reaper.CountTrackMediaItems = function() return #LANE_ITEMS end
      reaper.GetTrackMediaItem = function(_, j) return LANE_ITEMS[j + 1] end
      reaper.GetMediaItemInfo_Value = function(it, k) if k == 'I_FIXEDLANE' then return it.lane end return 0 end
      reaper.DeleteTrackMediaItem = function(_, it) for i, x in ipairs(LANE_ITEMS) do if x == it then table.remove(LANE_ITEMS, i) end end end
    """)
    p.m.studio.tick(6000)
    g = p.lua_list(p.m.studio._RK.groups)
    check("rack lanes: a tagged fixed-lane track is a group, the playing lane is active",
          len(g) == 1 and g[0].name == "Pizz level" and g[0].count == 3 and g[0].active == 1)
    p.lua.execute("RET.InvisibleButton = function(_, id) return id == '##led_rk1_2' end")
    p.m.studio.rack_row()
    t = p.lua.globals().TRACKS[1]
    check("rack lanes: 2 plays lane 2 alone", t.plays[0] == 0 and t.plays[1] == 1 and t.plays[2] == 0)
    p.lua.execute("RET.InvisibleButton = function(_, id) return id == '##chip_rkkeep1' end")
    p.m.studio.rack_row()
    p.lua.execute("RET.InvisibleButton = nil")
    items = p.lua_list(p.lua.globals().LANE_ITEMS)
    check("rack lanes: Keep 2 keeps lane 2's items, one lane again, tag cleared",
          [x.lane for x in items] == [1] and t.freemode == 0 and (t.ext.hibiki_lanes or "") == "")


def test_remember_command():
    p = studio_panel()
    reqs = p.type_and_send("/remember example rule three")
    brain = find(reqs, "POST", "/api/hibiki/brain")
    check("remember: goes to the gateway's rules, not to the chat", len(brain) == 1
          and brain[0].body == {"add": "example rule three"}
          and not find(reqs, "POST", "/sessions/s1/messages") and p.S.input == "")
    p.reply(brain[0], 200, {"added": True, "count": 3, "path": "/x/rules.md"})
    check("remember: confirms in the hint line", "(3)" in (p.m.studio.hint() or ""), p.m.studio.hint())
    reqs = p.type_and_send("/remember off: no-such-rule")
    brain = find(reqs, "POST", "/api/hibiki/brain")
    p.reply(brain[0], 400, {"error": "no default rule 'no-such-rule'"})
    check("remember: the gateway's refusal is shown", "no default rule" in (p.m.studio.hint() or ""), p.m.studio.hint())
    t = p.lua.table_from
    line = p.m.studio.rules_line
    check("rules line: defaults, off and yours", line(t({"count": 3, "defaults": 10, "off": t(["a"])}))
          == "10 defaults (1 off) \u00b7 3 yours", line(t({"count": 3, "defaults": 10, "off": t(["a"])})))
    check("rules line: none off", line(t({"count": 0, "defaults": 10, "off": t([])})) == "10 defaults \u00b7 0 yours")
    check("rules line: an older gateway (count only)", line(t({"count": 2})) == "2 yours")
    p.requests()
    p.m.studio.rules_edit()
    ens = find(p.requests(), "POST", "/api/hibiki/brain")
    check("rules Edit: asks the gateway to create the files", len(ens) == 1 and ens[0].body == {"ensure": True})
    p.reply(ens[0], 200, {"path": "/x/brain/rules.md", "defaults_path": "/x/brain/defaults.md", "count": 0})
    cmds = p.lua_list(p.lua.globals().CMDS)
    opened = [c for c in cmds if "notepad" in c or "open -t" in c]
    check("rules Edit: opens defaults.md and rules.md",
          (len(opened) == 2 and "defaults.md" in opened[0] and "rules.md" in opened[1]) if OS_NAME == "Win64"
          else (len(opened) == 1 and "defaults.md" in opened[0] and "rules.md" in opened[0]), opened)


# ---------------------------------------------------------------- sync.lua

def sync_panel(tmp_proj=True):
    p = studio_panel()
    proj_dir = p.tmp / "Band Song"
    proj_dir.mkdir()
    proj = str(proj_dir / "Song.RPP")
    Path(proj).write_text("<REAPER_PROJECT\n>\n")
    p.lua.globals().PROJ_PATH = proj
    p.lua.execute(r"""
      reaper.EnumProjects = function() return 0, PROJ_PATH end
      SAVED, OPENED = 0, {}
      reaper.Main_SaveProject = function() SAVED = SAVED + 1 end
      reaper.Main_openProject = function(path) OPENED[#OPENED + 1] = path end
      RET.GetCursorPosX = function() return 0 end
      RET.GetItemRectMin = function() return 0, 0 end; RET.GetItemRectMax = function() return 0, 0 end
      RET.GetCursorScreenPos = function() return 0, 0 end; RET.GetWindowPos = function() return 0, 0 end
    """)
    return p, proj


def sync_cmds(p):
    return [c for c in p.lua_list(p.lua.globals().CMDS) if " sync --json " in c]


def sync_answer(p, cmd, body):
    base = re.search(r"""> '([^']+sync[^']+)\.out'""", cmd).group(1)
    Path(base + ".out").write_text(json.dumps(body) + "\n")
    Path(base + ".done").write_text("0")
    p.m.poll_http()


def test_sync_chip_and_get():
    if OS_NAME.startswith("Win"):
        return  # same logic; the background command line differs (covered by the recover test)
    p, proj = sync_panel()
    check("sync: loaded next to the panel", p.m.bandsync is not None
          and p.lua.globals().EXT_STATE["Hibiki/error"] is None, p.lua.globals().EXT_STATE["Hibiki/error"])
    bs = p.m.bandsync
    bs.tick()
    check("sync: an unshared project starts no background process", sync_cmds(p) == [])
    p.lua.execute("RET.InvisibleButton = function(_, id) return id == '##chip_sync' end")
    bs.chip()
    p.lua.execute("RET.InvisibleButton = nil")
    cmds = sync_cmds(p)
    check("sync: the chip checks the song's status for this project", len(cmds) == 1
          and ("status '%s'" % proj) in cmds[0], cmds)
    sync_answer(p, cmds[0], {"joined": True, "bound": True, "song": "Band Song", "base": 3, "head": 4,
                             "editing": [], "changed": [], "versions": [], "me": "m1", "rpp": proj})
    check("sync: status lands", bs.SY.st.head == 4)
    check("sync: a newer version is never pulled into the open project by itself",
          len(sync_cmds(p)) == 1 and p.lua.globals().SAVED == 0, sync_cmds(p))
    p.lua.execute("RET.BeginChild = function() return true end; RET.InvisibleButton = function(_, id) return id == '##lb_sync_get' end")
    bs.body(p.m.band_kit(None, 20, 360))
    p.lua.execute("RET.BeginChild, RET.InvisibleButton = nil, nil")
    cmds = sync_cmds(p)
    check("sync: Get version 4 saves, then pulls", p.lua.globals().SAVED == 1 and ("pull '%s'" % proj) in cmds[-1], cmds[-1:])
    sync_answer(p, cmds[-1], {"n": 4, "by": "Bob", "message": "bass", "downloaded": 2, "bytes": 10,
                              "deleted": [], "backup": None, "rpp": proj, "meta": {}})
    opened = p.lua_list(p.lua.globals().OPENED)
    check("sync: the pulled project is reopened without a save prompt", opened == ["noprompt:" + proj], opened)
    check("sync: then the status is checked again", "status" in sync_cmds(p)[-1])
    Path(proj).unlink()
    sync_answer(p, sync_cmds(p)[-1], {"joined": True, "bound": True, "song": "Band Song", "base": 3, "head": 4,
                                      "editing": [], "changed": [], "versions": [], "me": "m1", "rpp": proj})
    p.lua.execute("RET.BeginChild = function() return true end; RET.InvisibleButton = function(_, id) return id == '##lb_sync_get' end")
    bs.body(p.m.band_kit(None, 20, 360))
    p.lua.execute("RET.BeginChild, RET.InvisibleButton = nil, nil")
    sync_answer(p, sync_cmds(p)[-1], {"n": 4, "by": "Bob", "message": "", "downloaded": 0, "bytes": 0,
                                      "deleted": [], "backup": None, "rpp": proj, "meta": {}})
    check("sync: a pulled project file that isn't on disk is not opened (REAPER's error dialog would block)",
          len(p.lua_list(p.lua.globals().OPENED)) == 1 and "missing" in (bs.SY.err or ""), bs.SY.err)


def _status(p, **kw):
    st = {"joined": True, "bound": True, "song": "Band Song", "base": 4, "head": 4, "editing": [], "changed": [],
          "versions": [], "me": "m1", "name": "Sam", "mine_editing": False}
    st.update(kw)
    p.m.bandsync.SY.view = False  # the click below opens the view, which re-reads the status
    p.lua.execute("RET.InvisibleButton = function(_, id) return id == '##chip_sync' end")
    p.m.bandsync.chip()
    p.lua.execute("RET.InvisibleButton = nil")
    sync_answer(p, sync_cmds(p)[-1], st)


def _click(p, bid):
    p.lua.execute("RET.BeginChild = function() return true end; RET.InvisibleButton = function(_, id) return id == '%s' end" % bid)
    p.m.bandsync.body(p.m.band_kit(None, 20, 360))
    p.lua.execute("RET.BeginChild, RET.InvisibleButton = nil, nil")


def test_sync_editing_publish_and_conflict():
    if OS_NAME.startswith("Win"):
        return
    p, proj = sync_panel()
    bs = p.m.bandsync
    _status(p)
    n = len(sync_cmds(p))
    bs.tick()
    check("sync: an untouched current song tells the band nothing", len(sync_cmds(p)) == n)
    p.lua.globals().DIRTY = 1
    bs.tick()
    cmds = sync_cmds(p)
    check("sync: the first change tells the band I'm editing (a hint, no lock)",
          ("editing '%s'" % proj) in cmds[-1] and "--done" not in cmds[-1], cmds[-1:])
    sync_answer(p, cmds[-1], {"editing": [{"memberId": "m2", "name": "Bob", "since": 0}]})
    n = len(sync_cmds(p))
    bs.tick()
    check("sync: further edits ask for nothing", len(sync_cmds(p)) == n)
    p.lua.execute("UI = {}")
    _click(p, "none")
    texts = [str(u.args[3]) for u in p.lua_list(p.lua.globals().UI) if u.name == "TextColored" and u.args.n >= 3]
    check("sync: someone else editing is shown with the race rule", any("Bob" in t and "publishes first wins" in t for t in texts),
          texts)

    _click(p, "##lb_sync_commit")
    cmds = sync_cmds(p)
    check("sync: Publish runs `hibiki sync commit`", ("commit '%s'" % proj) in cmds[-1], cmds[-1:])
    sync_answer(p, cmds[-1], {"error": "Bob published v5 first (you started from v4)", "conflict": True, "head": 5,
                              "base": 4, "by": "Bob", "changed": ["Song.RPP"]})
    check("sync: a conflict is kept as a choice, not an error", bs.SY.conflict is not None and bs.SY.err is None, bs.SY.err)
    sync_answer(p, sync_cmds(p)[-1], {"joined": True, "bound": True, "song": "Band Song", "base": 4, "head": 5,
                                      "editing": [], "changed": ["Song.RPP"], "versions": [], "me": "m1", "name": "Sam",
                                      "mine_editing": True})
    check("sync: an edited project that is behind is not pulled", "pull" not in sync_cmds(p)[-1])
    _click(p, "##lb_sync_fork")
    cmds = sync_cmds(p)
    check("sync: Keep as new song forks under a suggested name", ("fork '%s' --song 'Band Song Sam'" % proj) in cmds[-1],
          cmds[-1:])
    sync_answer(p, cmds[-1], {"n": 1, "uploaded": 1, "bytes": 10, "files": 1})
    check("sync: the fork clears the conflict", bs.SY.conflict is None and "Band Song Sam" in (bs.SY.note or ""),
          bs.SY.note)
    sync_answer(p, sync_cmds(p)[-1], {"joined": True, "bound": True, "song": "Band Song", "base": 4, "head": 5,
                                      "editing": [], "changed": ["Song.RPP"], "versions": [], "me": "m1", "name": "Sam",
                                      "mine_editing": True})
    _click(p, "##lb_sync_get")
    check("sync: in a conflict, Get takes the band's version", ("pull '%s'" % proj) in sync_cmds(p)[-1], sync_cmds(p)[-1:])

    p.lua.globals().DIRTY = 0
    _status(p, mine_editing=True)
    cmds = sync_cmds(p)
    check("sync: nothing left unpublished here clears my editing hint", ("editing '%s' --done" % proj) in cmds[-1], cmds[-1:])
    p.lua.globals().DIRTY = 1
    _status(p, changed=["Song.RPP"], mine_editing=True)
    _click(p, "##lb_sync_discard")
    check("sync: Discard goes back to my version (backed up)", ("pull '%s'" % proj) in sync_cmds(p)[-1], sync_cmds(p)[-1:])


def test_sync_share_open_and_popup_place():
    if OS_NAME.startswith("Win"):
        return
    p, proj = sync_panel()
    bs = p.m.bandsync
    p.lua.execute("RET.GetCursorPosX = function() return 0 end")
    p.lua.execute("RET.InvisibleButton = function(_, id) return id == '##chip_sync' end;"
                  "RET.GetItemRectMin = function() return 30, 500 end; RET.GetItemRectMax = function() return 60, 520 end;"
                  "RET.GetWindowPos = function() return 0, 100 end; RET.GetWindowSize = function() return 400, 600 end")
    bs.chip()
    p.lua.execute("RET.InvisibleButton = nil; RET.GetItemRectMax = function() return 60, 520 end")
    sync_answer(p, sync_cmds(p)[-1], {"joined": True, "bound": False, "name": "Sam", "room": "r",
                                      "songs": [{"song": "Band Song", "head": 4, "by": "Bob", "ts": 0, "editing": []},
                                                {"song": "Other", "head": 1, "by": "Ann", "ts": 0,
                                                 "editing": [{"memberId": "m2", "name": "Ann", "since": 0}]}]})
    p.lua.execute("UI = {}; RET.BeginChild = function() return true end;"
                  "RET.InvisibleButton = function(_, id) return id == '##lb_sync_submit' end")
    bs.body(p.m.band_kit(None, 20, 360))
    p.lua.execute("RET.BeginChild, RET.InvisibleButton = nil, nil")
    check("sync: the grey cloud opens the share setup window (not a popup)",
          bs.SY.view is True and bs.title() == "Share this project")
    texts = [u.args[2] for u in p.lua_list(p.lua.globals().UI) if u.name in ("Text", "TextColored") and u.args.n >= 2]
    check("sync view: a local project lists the band's songs, last changed first",
          "Band Song" in texts and "Other" in texts and texts.index("Band Song") < texts.index("Other"), texts)
    cmds = sync_cmds(p)
    check("sync: Share binds under a new name only", ("bind '%s' --new --song 'Song'" % proj) in cmds[-1], cmds[-1:])
    sync_answer(p, cmds[-1], {"song": "Song", "head": 0, "base": 0})
    check("sync: Submit binds and commits version 1", ("commit '%s'" % proj) in sync_cmds(p)[-1], sync_cmds(p)[-1:])
    sync_answer(p, sync_cmds(p)[-1], {"n": 1, "uploaded": 1, "bytes": 1, "files": 1})
    sync_answer(p, sync_cmds(p)[-1], {"joined": True, "bound": True, "song": "Song", "base": 1, "head": 1, "editing": [],
                                      "changed": [], "versions": [], "me": "m1", "name": "Sam",
                                      "songs": [{"song": "Band Song", "head": 4, "by": "Bob", "ts": 0, "editing": []},
                                                {"song": "Song", "head": 1, "by": "Sam", "ts": 0, "editing": []}]})

    other = p.tmp / "Hibiki Songs" / "Band Song"
    other.mkdir(parents=True)
    (other / "Band.RPP").write_text("<REAPER_PROJECT\n>\n")
    p.lua.execute("CMD_IDS = {}; reaper.Main_OnCommand = function(id) CMD_IDS[#CMD_IDS + 1] = id end;"
                  "RET.BeginChild = function() return true end;"
                  "RET.InvisibleButton = function(_, id) return id == '##lb_syncopen1' end")
    bs.body(p.m.band_kit(None, 20, 360))
    p.lua.execute("RET.BeginChild, RET.InvisibleButton = nil, nil")
    cmds = sync_cmds(p)
    check("sync: Open asks the CLI for the song's folder", " open 'Band Song'" in cmds[-1] and "sync --json " in cmds[-1], cmds[-1:])
    sync_answer(p, cmds[-1], {"rpp": str(other / "Band.RPP"), "cloned": False})
    check("sync: the song opens in a new tab", p.lua_list(p.lua.globals().CMD_IDS) == [40859]
          and p.lua_list(p.lua.globals().OPENED)[-1] == "noprompt:" + str(other / "Band.RPP"),
          p.lua_list(p.lua.globals().OPENED))
    (other / ".hibiki").mkdir()
    (other / ".hibiki" / "sync.json").write_text("{}")
    p.lua.globals().PROJ_PATH = str(other / "Band.RPP")
    bs.tick()
    cmds = sync_cmds(p)
    check("sync: the opened older copy checks its status", ("status '%s'" % (other / "Band.RPP")) in cmds[-1], cmds[-1:])
    sync_answer(p, cmds[-1], {"joined": True, "bound": True, "song": "Band Song", "base": 2, "head": 4, "editing": [],
                              "changed": [], "versions": [], "me": "m1", "name": "Sam"})
    check("sync: opened from the list and untouched, it catches up once",
          ("pull '%s'" % (other / "Band.RPP")) in sync_cmds(p)[-1], sync_cmds(p)[-1:])
    sync_answer(p, sync_cmds(p)[-1], {"n": 4, "by": "Bob", "rpp": str(other / "Band.RPP"), "meta": {}, "downloaded": 1})
    sync_answer(p, sync_cmds(p)[-1], {"joined": True, "bound": True, "song": "Band Song", "base": 2, "head": 4,
                                      "editing": [], "changed": [], "versions": [], "me": "m1", "name": "Sam"})
    check("sync: but only once", "status" in sync_cmds(p)[-1] or "editing" in sync_cmds(p)[-1], sync_cmds(p)[-1:])
    p.lua.globals().PROJ_PATH = proj
    bs.tick()
    p.lua.execute("UI = {}; RET.Begin = function() return true, true end")
    p.m.frame()
    p.lua.execute("RET.Begin = nil")
    wins = [u.args[2] for u in p.lua_list(p.lua.globals().UI) if u.name == "Begin" and u.args.n >= 2]
    check("sync window: drawn as its own window beside the panel, like Agent settings", any(w.endswith("###hibiki_band") for w in wins), wins)
    p.lua.execute("RET.InvisibleButton = function(_, id) return id == '##chip_sync' end")
    bs.chip()
    p.lua.execute("RET.InvisibleButton = nil")
    check("sync window: the chip closes it again", bs.SY.view is False)
    _, before = None, [u.args[5] for u in p.lua_list(p.lua.globals().UI) if u.name == "DrawList_AddCircleFilled"]
    p.lua.globals().EXT_STATE["Hibiki/open"] = "band"
    p.lua.execute("UI = {}; RET.Begin = function() return true, true end")
    p.m.frame()
    p.m.frame()
    p.lua.execute("RET.Begin = nil")
    check("sync window: ExtState open=band opens it (for agents and tests)",
          bs.SY.view is True and p.lua.globals().EXT_STATE["Hibiki/open"] is None)
    p.lua.execute("UI = {}")
    bs.chip()
    after = [u.args[5] for u in p.lua_list(p.lua.globals().UI) if u.name == "DrawList_AddCircleFilled"]
    check("sync window: its light colours don't leak into the panel", after[:1] == before[:1], (before, after))


def test_sync_local_or_band_chip():
    if OS_NAME.startswith("Win"):
        return
    p, proj = sync_panel()
    bs = p.m.bandsync

    def drawn():
        p.lua.execute("UI = {}")
        bs.chip()
        ui = p.lua_list(p.lua.globals().UI)
        return ([u.args[5] for u in ui if u.name == "DrawList_AddText" and u.args.n >= 5],
                {u.args[5] for u in ui if u.name == "DrawList_AddCircleFilled"})
    texts, local_col = drawn()
    check("sync chip: just a cloud, no text", texts == [] and len(local_col) == 1, texts)
    _status(p)
    texts, band_col = drawn()
    check("sync chip: a band project's cloud is another colour (green), still no text",
          texts == [] and len(band_col) == 1 and band_col != local_col, (texts, band_col, local_col))
    check("sync chip: no dot while nothing needs you", len(band_col) == 1)
    _status(p, head=5, changed=["Song.RPP"])
    _, col = drawn()
    check("sync chip: still green, plus a red dot when a newer version is out", band_col < col and len(col) == 2, col)
    _status(p, editing=[{"memberId": "m2", "name": "Bob", "since": 0}])
    _, col = drawn()
    check("sync chip: the dot also shows someone else editing", len(col) == 2, col)
    _status(p, mine_editing=True, changed=["Song.RPP"])
    _, col = drawn()
    check("sync chip: my own editing is no notification", col == band_col, col)
    check("sync chip: green is the theme's ok colour", list(band_col)[0] in (0x3FB950FF, 0x1A7F37FF), hex(list(band_col)[0]))


def test_sync_watch():
    if OS_NAME.startswith("Win"):
        return
    p, proj = sync_panel()
    bs = p.m.bandsync
    _status(p)
    p.requests()
    bs.tick()
    (req,) = [r for r in p.requests() if "/api/hibiki/sync" in r.url]
    check("sync watch: asks the gateway from the start", req.url.endswith("/api/hibiki/sync?after=0"), req.url)
    p.reply(req, 200, {"joined": True, "seq": 7, "songs": {}, "error": "",
                       "events": [{"seq": 7, "kind": "version", "song": "Band Song", "n": 3, "by": "Bob"}]})
    n = len(sync_cmds(p))
    check("sync watch: old events only set the cursor", len(sync_cmds(p)) == n and bs.SY.wseq == 7)
    p.lua.globals().NOW = p.lua.globals().NOW + 4
    bs.tick()
    (req,) = [r for r in p.requests() if "/api/hibiki/sync" in r.url]
    check("sync watch: then asks for what is newer", req.url.endswith("after=7"), req.url)
    p.reply(req, 200, {"joined": True, "seq": 9, "songs": {}, "error": "",
                       "events": [{"seq": 8, "kind": "editing", "song": "Other Song", "by": "Bob"},
                                  {"seq": 9, "kind": "version", "song": "Band Song", "n": 5, "by": "Bob",
                                   "message": "drums"}]})
    check("sync watch: this song's new version is shown and the status re-read",
          bs.SY.note == "Bob published version 5: drums" and "status" in sync_cmds(p)[-1], bs.SY.note)


def test_sync_login():
    if OS_NAME.startswith("Win"):
        return
    p, proj = sync_panel()
    bs = p.m.bandsync
    _status(p, joined=False, bound=False)
    check("sync login: not signed in, the window asks to connect", bs.title() == "Connect to your band")
    bs.SY.server, bs.SY.user, bs.SY.password = "https://sync.example.com/band", "sam", "s3cret pass"
    _click(p, "##lb_sync_login")
    cmd = sync_cmds(p)[-1]
    pf = re.search(r"--password-file '([^']+)'", cmd)
    check("sync login: `hibiki sync login <address> --user`, the password only in a file",
          "login 'https://sync.example.com/band' --user 'sam'" in cmd and "s3cret" not in cmd and pf
          and Path(pf.group(1)).read_text() == "s3cret pass", cmd)
    sync_answer(p, cmd, {"room": "band", "name": "Sam", "username": "sam"})
    check("sync login: the file is gone, the password cleared, the status re-read",
          not Path(pf.group(1)).exists() and bs.SY.password == "" and "status" in sync_cmds(p)[-1]
          and "Sam" in (bs.SY.note or ""), bs.SY.note)


def test_sync_logout():
    if OS_NAME.startswith("Win"):
        return
    p, proj = sync_panel()
    bs = p.m.bandsync
    _status(p, room="band", server="https://sync.example.com", username=None)
    p.lua.execute("TEXTS = {}; OLD_TEXT = RET.Text; RET.Text = function(_, t) TEXTS[#TEXTS + 1] = t; OLD_TEXT() end")
    _click(p, "##none")
    p.lua.execute("RET.Text = OLD_TEXT")
    texts = p.lua_list(p.lua.globals().TEXTS)
    check("sync account: an invite member (username null) shows just the name", "Sam" in texts
          and not any("table" in str(t) for t in texts), texts[-3:])
    n = len(sync_cmds(p))
    _click(p, "##lb_sync_signout")
    check("sync logout: the first click only asks", bs.SY.confirm_out and len(sync_cmds(p)) == n)
    _click(p, "##lb_sync_signout_no")
    check("sync logout: Cancel keeps you signed in", not bs.SY.confirm_out and len(sync_cmds(p)) == n)
    _click(p, "##lb_sync_signout")
    _click(p, "##lb_sync_signout_yes")
    cmd = sync_cmds(p)[-1]
    check("sync logout: Sign out runs `hibiki sync logout`", "sync --json logout >" in cmd, cmd)
    sync_answer(p, cmd, {"signed_out": True, "room": "band", "name": "Sam"})
    check("sync logout: the status is re-read (the window then asks to connect)",
          "status" in sync_cmds(p)[-1] and bs.SY.st is None and bs.SY.note == "Signed out", bs.SY.note)


def test_sync_other_band():
    if OS_NAME.startswith("Win"):
        return
    p, proj = sync_panel()
    bs = p.m.bandsync
    _status(p, bound=False, room="new-band", server="https://sync.example.com", other_band="https://sync.example.com/old",
            other_song="Panel Test", songs=[])
    p.lua.execute("TEXTS = {}; OLD_TC = RET.TextColored; RET.TextColored = function(_, c, t) TEXTS[#TEXTS + 1] = t; OLD_TC() end")
    _click(p, "##none")
    p.lua.execute("RET.TextColored = OLD_TC")
    texts = [str(t) for t in p.lua_list(p.lua.globals().TEXTS)]
    check("sync: a project of another band says so and offers to share it here",
          bs.title() == "Share this project" and any('"Panel Test" of sync.example.com/old' in t for t in texts), texts)


def test_sync_progress():
    if OS_NAME.startswith("Win"):
        return
    p, proj = sync_panel()
    bs = p.m.bandsync
    _status(p, head=4, base=4, changed=["Song.RPP"])
    bs.SY.busy = "status"  # a background re-check is running: the click must still go through
    _click(p, "##lb_sync_commit")
    cmd = sync_cmds(p)[-1]
    pf = re.search(r"--progress '([^']+)'", cmd)
    check("sync progress: a background re-check doesn't swallow Publish; it asks the CLI for progress",
          " commit " in cmd and pf and bs.SY.busy == "commit", cmd)
    Path(pf.group(1)).write_text(json.dumps({"phase": "upload", "done": 40_000_000, "total": 100_000_000,
                                             "files_done": 3, "files": 12}))
    p.lua.execute("BARS = {}; OLD_PB = RET.ProgressBar; RET.ProgressBar = function(_, f, w, h, o) BARS[#BARS + 1] = {f, o} end")
    bs.SY.prog_at = -1e9
    _click(p, "##none")
    p.lua.execute("RET.ProgressBar = OLD_PB")
    bars = p.lua_list(p.lua.globals().BARS)
    check("sync progress: a bar with bytes and files", bars and abs(bars[-1][1] - 0.4) < 1e-9
          and "40 MB of 100 MB" in bars[-1][2] and "3 / 12 files" in bars[-1][2], [list(b.values()) for b in bars])


def test_sync_song_is_project_name():
    if OS_NAME.startswith("Win"):
        return
    p, proj = sync_panel()
    bs = p.m.bandsync
    _status(p, bound=False, songs=[])
    p.lua.execute("UI = {}")
    _click(p, "##none")
    ui = p.lua_list(p.lua.globals().UI)
    check("sync share: the song takes the project's name, no name field",
          bs.SY.song == "Song" and not any(u.name == "InputTextWithHint" for u in ui))
    p.lua.globals().PROJ_PATH = str(Path(proj).parent / "梅林.RPP")
    _status(p, bound=False, songs=[])
    n = len(sync_cmds(p))
    _click(p, "##lb_sync_submit")
    check("sync share: a name the server can't take asks for a rename; Submit stays off",
          bs.SY.song == "" and len(sync_cmds(p)) == n)


def test_sync_error_shown():
    if OS_NAME.startswith("Win"):
        return
    p, proj = sync_panel()
    bs = p.m.bandsync
    p.lua.execute("RET.InvisibleButton = function(_, id) return id == '##chip_sync' end")
    bs.chip()
    p.lua.execute("RET.InvisibleButton = nil")
    sync_answer(p, sync_cmds(p)[-1], {"error": "not joined yet"})
    check("sync: a CLI error is kept for the popup", bs.SY.err == "not joined yet" and bs.SY.busy is None, bs.SY.err)


def test_saved_versions():
    if OS_NAME.startswith("Win"):
        return  # the paths use \\ there, which this host's filesystem can't take; the logic is the same
    p = studio_panel()
    st = p.lua.globals().EXT_STATE
    proj_dir = p.tmp / "Song"
    proj_dir.mkdir()
    proj = str(proj_dir / "Song.RPP")
    p.lua.globals().PROJ_PATH = proj
    p.lua.execute(r"""
      reaper.EnumProjects = function() return 0, PROJ_PATH end
      SAVED, OPENED, CHANGES = {}, {}, 5
      reaper.GetProjectStateChangeCount = function() return CHANGES end
      reaper.IsProjectDirty = function() return 1 end
      reaper.Main_SaveProjectEx = function(_, path) SAVED[#SAVED + 1] = path; local f = io.open(path, 'wb'); f:write('<REAPER_PROJECT\n>'); f:close() end
      reaper.Main_openProject = function(path) OPENED[#OPENED + 1] = path end
      reaper.RecursiveCreateDirectory = function(d) MKDIR(d) end
    """)
    p.type_and_send("thin the pad")
    turn = st["Hibiki/turn"]
    st["Hibiki/receipts"] = json.dumps([{"id": turn, "proj": proj, "at": 1, "n": 2, "points": 1,
                                         "lines": ["#3 Pad: volume -3.0 dB", "#3 Pad: add ReaEQ"]}])
    st["Hibiki/receipts_seq"] = "s1"
    p.m.studio.tick(3000)
    check("saved versions: nothing while the reply runs", len(p.lua_list(p.lua.globals().SAVED)) == 0)
    p.sse({"type": "stream_delta", "text": "Pad 降了 3 dB，加了 ReaEQ 切低频。"}, {"type": "session_idle"})
    p.requests()
    p.m.studio.tick(3001)
    saved = p.lua_list(p.lua.globals().SAVED)
    hist = proj_dir / ".hibiki/history/Song"
    check("saved versions: one copy of the project in .hibiki/history after the reply",
          len(saved) == 1 and os.path.normpath(saved[0]).startswith(os.path.normpath(str(hist))) and saved[0].endswith(".RPP"), saved)
    e = json.loads((hist / "index.jsonl").read_text(encoding="utf-8").splitlines()[0])
    check("saved versions: titled with the reply's first sentence, the change list kept for the tooltip",
          e["what"] == "Pad 降了 3 dB，加了 ReaEQ 切低频" and e["lines"] == ["#3 Pad: volume -3.0 dB", "#3 Pad: add ReaEQ"], e)
    cmds = [c for c in p.lua_list(p.lua.globals().CMDS) if "gzip -9" in c]
    check("saved versions: compressed and pruned to the newest 200 in the background",
          len(cmds) == 1 and "tail -n +201" in cmds[0] and cmds[0].rstrip().endswith("&"), cmds)
    p.m.studio.tick(3002)
    check("saved versions: once per reply", len(p.lua_list(p.lua.globals().SAVED)) == 1)
    rows = p.lua_list(p.m.studio._rows())
    check("version history: one row per saved version", len(rows) == 1 and rows[0].what == "Pad 降了 3 dB，加了 ReaEQ 切低频")
    import time
    time.sleep(1.1)  # versions are one a second
    p.lua.execute("CHANGES = 9")  # the user edited since: going somewhere saves Current first
    p.m.studio._SV.go(rows[0].e)
    saved = p.lua_list(p.lua.globals().SAVED)
    opened = p.lua_list(p.lua.globals().OPENED)
    check("Go to: Current is saved as a version first, then the version is written over the project and reopened",
          len(saved) == 3 and os.path.normpath(saved[1]).startswith(os.path.normpath(str(hist))) and saved[2] == proj
          and len(opened) == 2 and opened[1] == "noprompt:" + proj, (saved, opened))
    rows = p.lua_list(p.m.studio._rows())
    check("Go to: the saved Current is the newest row", rows[0].what.startswith("Before going to"), [r.what for r in rows])


def test_cli_in_dev_mode():
    if OS_NAME.startswith("Win"):
        return  # Windows has no dev mode yet; its CLI line is covered by the recover test
    p = Panel(SESSION)
    p.boot()
    cfg = p.tmp / ".config/reaper-mcp"
    cfg.mkdir(parents=True)
    checkout = p.tmp / "clone"
    (checkout / "reaper_mcp").mkdir(parents=True)
    (checkout / "reaper_mcp/cli.py").write_text("")
    py = p.tmp / "py3"
    py.write_text("")
    (cfg / "mode.json").write_text(json.dumps({"mode": "dev", "path": str(checkout), "python": str(py)}))
    p.m.REC.cli("update", "update --check --json", lambda *a: None)
    cmds = [c for c in p.lua_list(p.lua.globals().CMDS) if "update --check --json" in c]
    check("dev mode: the panel runs the checkout's CLI with the recorded Python, not /usr/local/bin/hibiki",
          len(cmds) == 1 and ("'%s' -s -E '" % py) in cmds[0] and "reaper_mcp/cli.py' update" in cmds[0]
          and "/usr/local/bin/hibiki" not in cmds[0], cmds)
    (cfg / "mode.json").write_text(json.dumps({"mode": "dev", "path": str(p.tmp / "gone"), "python": str(py)}))
    p.m.REC.cli("update", "update --check --json", lambda *a: None)
    cmds = [c for c in p.lua_list(p.lua.globals().CMDS) if "update --check --json" in c]
    check("dev mode with a missing checkout: back to the installed CLI", "/usr/local/bin/hibiki" in cmds[-1], cmds[-1])

def main():
    global OS_NAME
    try:
        import lupa  # noqa: F401
    except ImportError:
        raise SystemExit("needs lupa: uv run --with lupa python panel/test_panel.py")
    if "--bench" in sys.argv:
        bench()
        return
    for OS_NAME in ("macOS-arm64", "Win64"):
        print("== " + OS_NAME)
        for name, fn in list(globals().items()):
            if name.startswith("test_"):
                print(name)
                try:
                    fn()
                except Exception as e:  # noqa: BLE001 - report and keep going
                    print("  FAIL %s raised %r" % (name, e))
                    failures.append(OS_NAME + ":" + name)
    if failures:
        print("FAILED", failures)
        sys.exit(1)
    print("all passed")


if __name__ == "__main__":
    main()

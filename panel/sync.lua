-- Hibiki sync: share this project with the band through a Hibiki Live room (`hibiki sync`).
-- One straight version history per song and one editor at a time (the lock), so there are no branches to merge:
--   open     a shared project that is behind and untouched pulls itself
--   edit     the first change takes the edit right (lock) when nobody holds it; otherwise the edits are a draft
--   commit   save -> freeze the tracks other members can't play -> upload -> unfreeze -> release the edit right
--   conflict someone shared a newer version or is editing: discard mine (backed up) and pull, or save as a new song
--   watch    the gateway polls the room; other members' versions / edits show up here within seconds
--   pull     save -> download (changed local files are backed up in .hibiki/backup) -> reopen the project
-- Hibiki.lua loads this file with dofile and calls the returned function once with its helpers.
return function(P)
local ImGui, ctx, C = P.ImGui, P.ctx, P.C
local M = {}
local SY = {
  st = nil, at = -math.huge, proj = nil, busy = nil, busy_at = 0, err = nil, note = nil,
  invite = '', name = '', song = '', msg = '', force = false,
  conflict = nil, fork = '', auto_lock_for = nil, auto_pull_for = nil,
  wseq = 0, wready = false, wat = -math.huge, wbusy = false,
}
local STATUS_EVERY, OPEN_EVERY, WATCH_EVERY = 60, 10, 3

local function now() return reaper.time_precise() end
local function exists(path)
  local f = io.open(path, 'rb')
  if f then f:close() end
  return f ~= nil
end
local function project()
  local _, path = reaper.EnumProjects(-1, '')
  return path ~= '' and path or nil
end
local function dir_of(path) return path:match('^(.*)[/\\]') or '.' end
local function clean(s) return (tostring(s or ''):gsub('[%c"]', ' ')) end
local function age(ms)
  ms = tonumber(ms) or 0
  local s = os.time() - math.floor(ms / 1000)
  if s < 90 then return 'just now' end
  if s < 5400 then return math.floor(s / 60 + 0.5) .. ' min ago' end
  if s < 129600 then return math.floor(s / 3600 + 0.5) .. ' h ago' end
  return os.date('%b %d', math.floor(ms / 1000))
end

local function run(what, args, cb)
  SY.busy, SY.busy_at = what, now()
  if what ~= 'status' then SY.err = nil end -- a refresh after a failed pull/commit keeps its message
  P.cli('sync', 'sync --json ' .. args, function(code, out)
    if SY.busy ~= what then return end -- timed out (M.tick) or superseded
    SY.busy = nil
    local r = P.decode((out or ''):match('([^\r\n]+)[\r\n]*$') or '')
    if type(r) ~= 'table' then
      r = { error = code == 127 and 'hibiki is not installed' or ('hibiki sync stopped (exit ' .. tostring(code) .. ')') }
    end
    if r.error ~= nil and type(r.error) ~= 'string' then r.error = nil end
    if r.error then SY.err = r.error end
    cb(r)
  end)
end

local function mine(st) return st and st.lock and st.lock.memberId == st.me end
local function behind(st) return st and st.bound and (st.head or 0) > (st.base or 0) end
local function dirty() return reaper.IsProjectDirty(0) ~= 0 end
local function edited(st) return dirty() or (st and type(st.changed) == 'table' and #st.changed > 0) end
local auto -- defined after pull()

local function refresh()
  local path = project()
  SY.proj, SY.at = path, now()
  if not path then SY.st = nil; return end
  run('status', 'status ' .. P.q(path), function(r)
    if r.error then return end
    if type(r.lock) ~= 'table' or r.lock.memberId == nil then r.lock = nil end -- JSON null decodes to an empty table
    if type(r.versions) ~= 'table' then r.versions = {} end
    if type(r.changed) ~= 'table' then r.changed = nil end
    SY.st = r
    if r.bound == false and SY.song == '' then
      SY.song = clean((path:match('([^/\\]+)%.[Rr][Pp][Pp]$') or ''):gsub('[^%w _.-]', ''))
    end
    if r.bound and SY.conflict and not behind(r) and not (r.lock and not mine(r)) then SY.conflict = nil end
    auto()
  end)
end


-- panel/freeze.lua: freeze what other members can't play before a commit, thaw it after a pull
local FZ
do
  local ok, mod = pcall(dofile, (P.here or '') .. 'freeze.lua')
  if ok and type(mod) == 'table' then FZ = mod end
end
M.FZ = FZ

local function baseline(path)
  P.cli('sync', 'sync --json baseline ' .. P.q(path), function() end)
end

local function names(list)
  local out = {}
  for _, x in ipairs(list or {}) do out[#out + 1] = tostring(x.name or x) end
  return table.concat(out, ', ')
end

local function commit(fork)
  local path = project()
  if not path or path ~= SY.proj then SY.err = 'switch back to the synced project'; return end
  reaper.Main_SaveProject(0, false)
  local restore, meta = nil, { frozen = {}, stale = {} }
  if FZ then
    reaper.PreventUIRefresh(1)
    local ok, a, b = pcall(FZ.prepare_commit)
    reaper.PreventUIRefresh(-1)
    if not ok then SY.err = 'freeze: ' .. tostring(a); return end
    restore, meta = a, b
    if #meta.frozen > 0 then reaper.Main_SaveProject(0, false) end
  end
  local args = (fork and ('fork ' .. P.q(path) .. ' --song ' .. P.q(clean(SY.fork))) or ('commit ' .. P.q(path)))
    .. ' -m ' .. P.q(clean(SY.msg))
  local mf = (P.DIR or '') .. 'sync_meta.json'
  local f = FZ and io.open(mf, 'wb')
  if f then
    f:write(FZ.json(meta))
    f:close()
    args = args .. ' --meta-file ' .. P.q(mf)
  end
  run(fork and 'fork' or 'commit', args, function(r)
    if restore and #meta.frozen > 0 then
      reaper.PreventUIRefresh(1)
      pcall(restore)
      reaper.PreventUIRefresh(-1)
      reaper.Main_SaveProject(0, false)
      if not r.error then baseline(path) end
    end
    if r.conflict then
      if type(r.lock) ~= 'table' or r.lock.memberId == nil then r.lock = nil end
      SY.conflict, SY.err = r, nil
    end
    if not r.error then
      SY.msg, SY.conflict = '', nil
      if fork then SY.note = 'Saved as ' .. clean(SY.fork) .. ', version 1' else SY.note = 'Committed version ' .. tostring(r.n) end
      SY.note = SY.note .. (#meta.frozen > 0 and (' · ' .. #meta.frozen .. ' tracks frozen for others') or '')
      if #meta.stale > 0 then
        SY.err = 'Not rendered (you lack the plugin): ' .. names(meta.stale) .. '. Members without it hear silence there '
          .. 'until someone who has it commits.'
      end
    end
    refresh()
  end)
end

-- open a pulled / cloned project (here, or in a new tab) and thaw what its version froze for members without a plugin
local function open_rpp(r, new_tab)
  if new_tab then reaper.Main_OnCommand(40859, 0) end -- File: New project tab
  reaper.Main_openProject('noprompt:' .. r.rpp)
  local frozen = type(r.meta) == 'table' and type(r.meta.frozen) == 'table' and r.meta.frozen or {}
  if FZ and #frozen > 0 then
    reaper.PreventUIRefresh(1)
    local ok, thawed, kept = pcall(FZ.after_pull, frozen)
    reaper.PreventUIRefresh(-1)
    if ok and thawed > 0 then
      reaper.Main_SaveProject(0, false)
      baseline(r.rpp)
    end
    if ok and #kept > 0 then SY.err = 'Kept frozen (plugin not installed here): ' .. table.concat(kept, ', ') end
  end
end

local function pull()
  local path = project()
  if not path or path ~= SY.proj then SY.err = 'switch back to the synced project'; return end
  reaper.Main_SaveProject(0, false)
  run('pull', 'pull ' .. P.q(path), function(r)
    if r.error then refresh(); return end
    if type(r.rpp) ~= 'string' or not exists(r.rpp) then
      SY.err = 'pulled, but the project file is missing: ' .. tostring(r.rpp) -- opening it would block REAPER on a dialog
    elseif project() == path then
      open_rpp(r)
    else
      SY.err = 'pulled, but another project is active: reopen ' .. path
    end
    SY.conflict = nil
    SY.note = 'Now at version ' .. tostring(r.n) .. (r.backup and ' (your copy is in .hibiki/backup)' or '')
    refresh()
  end)
end

-- a band song in its own folder (reused if it's already here), shown in its own tab
local function open_song(song)
  run('open', 'open ' .. P.q(clean(song)), function(r)
    if r.error then return end
    if type(r.rpp) ~= 'string' or not exists(r.rpp) then SY.err = 'the song\'s project file is missing'; return end
    for i = 0, 99 do
      local pr, path = reaper.EnumProjects(i, '')
      if not pr then break end
      if path == r.rpp then reaper.SelectProjectInstance(pr); return end
    end
    open_rpp(r, true)
    SY.note = 'Opened ' .. song
  end)
end

local function lock(release, force)
  local path = project()
  if not path then return end
  run('lock', 'lock ' .. P.q(path) .. (release and ' --release' or '') .. (force and ' --force' or ''), function(r)
    if not r.error and not release then SY.note = 'You are editing: the band sees it' end
    refresh()
  end)
end

-- pull first: a shared project that is behind and untouched catches up by itself (not while playing or recording)
function auto()
  local st = SY.st
  if not (st and st.bound) or SY.busy or project() ~= SY.proj then return end
  if behind(st) and not edited(st) and not mine(st) and reaper.GetPlayState() & 5 == 0 and SY.auto_pull_for ~= st.head then
    SY.auto_pull_for = st.head
    pull()
  end
end

local function event_text(e)
  if e.kind == 'version' then
    return tostring(e.by) .. ' shared version ' .. tostring(e.n) .. ((e.message or '') ~= '' and (': ' .. e.message) or '')
  elseif e.kind == 'editing' then return tostring(e.by) .. ' started editing' end
  return tostring(e.by) .. ' stopped editing'
end

-- the gateway's room watch: other members' versions and edit rights for this song, a few seconds after they happen
local function watch()
  if not (P.http_url and P.gateway) or SY.wbusy or now() - SY.wat < WATCH_EVERY then return end
  SY.wbusy, SY.wat = true, now()
  P.http_url('GET', P.gateway .. '/api/hibiki/sync?after=' .. math.floor(SY.wseq), nil, function(code, body)
    SY.wbusy = false
    local r = code == 200 and P.decode(body or '')
    if type(r) ~= 'table' or type(r.seq) ~= 'number' then return end
    local fresh = SY.wready and r.seq >= SY.wseq -- the first answer (and a restarted gateway) only sets the cursor
    SY.wseq, SY.wready = r.seq, true
    if not fresh or not SY.st or not SY.st.bound then return end
    local hit
    for _, e in ipairs(type(r.events) == 'table' and r.events or {}) do
      if type(e) == 'table' and e.song == SY.st.song then SY.note, SY.err, hit = event_text(e), nil, true end
    end
    if hit then refresh() end
  end, 5)
end

---------------------------------------------------------------- chip + popup
-- the project's place at a glance: one cloud button next to the agent field, green for a band (synced) project,
-- grey for a local one, a red dot when something needs you. Grey opens the share setup, green the song's info
local function draw_cloud(dl, x, cy, col)
  ImGui.DrawList_AddCircleFilled(dl, x + 4, cy + 1.5, 3, col)
  ImGui.DrawList_AddCircleFilled(dl, x + 8.5, cy - 1, 4.5, col)
  ImGui.DrawList_AddCircleFilled(dl, x + 13, cy + 1.5, 3, col)
  ImGui.DrawList_AddRectFilled(dl, x + 4, cy + 1, x + 13, cy + 4.5, col)
end

function M.attention()
  local st = SY.st
  return st and st.bound and (SY.conflict or behind(st) or (st.lock and not mine(st))) and true or false
end

-- the Band / Share window beside the panel, open until closed (a popup closed on every click outside it)
function M.toggle()
  SY.view = not SY.view
  if SY.view then refresh() end
end

function M.title() return SY.st and SY.st.bound and 'Band' or 'Share this project' end

function M.chip()
  local st = SY.st
  local shared = st and st.bound
  local h = ImGui.GetFrameHeight(ctx) - 2
  local w = h + 8
  local clicked = ImGui.InvisibleButton(ctx, '##chip_sync', w, h)
  local x1, y1 = ImGui.GetItemRectMin(ctx)
  local dl = ImGui.GetWindowDrawList(ctx)
  if ImGui.IsItemHovered(ctx) or SY.view then ImGui.DrawList_AddRectFilled(dl, x1, y1, x1 + w, y1 + h, C.btn_hover, 3) end
  draw_cloud(dl, x1 + (w - 17) / 2, y1 + h / 2, shared and C.ok or C.muted)
  if M.attention() then -- something to act on: a newer version, someone else editing, a conflict
    ImGui.DrawList_AddCircleFilled(dl, x1 + w - 5, y1 + 5, 3.5, C.danger)
  end
  if clicked then M.toggle() end
  if ImGui.IsItemHovered(ctx) then
    local tip = 'Local project (only on this computer): click to share it with the band'
    if shared then
      local state = SY.conflict and 'Conflict: open to choose'
        or behind(st) and ('Version ' .. tostring(st.head) .. ' is available')
        or (st.lock and (mine(st) and 'You are editing' or (tostring(st.lock.name) .. ' is editing')))
        or 'Up to date'
      tip = ('Band project %s, version %d (synced)\n%s'):format(st.song, st.base or 0, state)
    end
    P.show_tip(tip)
  end
end

local function last_by(st)
  local v = type(st.versions) == 'table' and st.versions[1]
  return type(v) == 'table' and v.name or nil
end

-- the window's content, drawn with Hibiki.lua's Agent settings kit (K: section, box, label, light_btn, checkbox, fh,
-- col = content width, text colours). Grey cloud: join / share setup. Green cloud: everything about the song
local function btn(K, id, text, on, off)
  return K.light_btn('sync_' .. id, text, ImGui.CalcTextSize(ctx, text) + 20, on, off)
end

local function input(K, id, hint, v, w)
  ImGui.SetNextItemWidth(ctx, w)
  local _, nv = ImGui.InputTextWithHint(ctx, id, hint, v)
  return type(nv) == 'string' and nv or v
end

local function plugins_box(K)
  K.section('Plugins everyone has', K.col)
  K.box('sync_plugins', K.col, function(w, x0)
    local list = FZ.project_plugins()
    if #list == 0 then ImGui.TextColored(ctx, K.dim, 'Only stock plugins in this project') end
    local set, changed = FZ.shared_list(0), false
    for _, x in ipairs(list) do
      ImGui.SetCursorScreenPos(ctx, x0, select(2, ImGui.GetCursorScreenPos(ctx)))
      if K.checkbox('syncsh' .. x.name, x.name .. (x.have and '' or '  (not installed here)'), x.shared, w) then
        set[x.name] = (not x.shared) or nil
        changed = true
      end
    end
    if changed then FZ.set_shared(0, set) end
    ImGui.SetCursorScreenPos(ctx, x0, select(2, ImGui.GetCursorScreenPos(ctx)))
    ImGui.TextColored(ctx, K.dim, 'Unticked: those tracks go to the band frozen as audio')
  end)
end

local function song_box(K, st, off)
  local lk = st.lock
  K.section('Song', K.col)
  K.box('sync_song', K.col, function(w, x0)
    local lw = 62
    K.label('Name', x0, lw); ImGui.Text(ctx, st.song)
    K.label('Version', x0, lw)
    ImGui.Text(ctx, tostring(st.base or 0) .. (behind(st) and ('   (band is at ' .. tostring(st.head) .. ')') or ''))
    local text, col
    local conflict = SY.conflict or (edited(st) and (behind(st) or (lk and not mine(st))))
    if conflict then
      text, col = behind(st) and ((last_by(st) or 'Someone') .. ' shared version ' .. tostring(st.head) .. ' while you worked')
        or (tostring(lk and lk.name or 'Someone') .. ' is editing: your changes can\'t go in'), K.bad
    elseif behind(st) then text, col = (last_by(st) or 'The band') .. ' shared version ' .. tostring(st.head), K.warn
    elseif mine(st) then text, col = 'You are editing', K.good
    elseif lk then text, col = tostring(lk.name) .. ' is editing (' .. age(lk.since) .. ')', K.warn
    else text, col = 'Up to date', K.good end
    K.label('Status', x0, lw)
    ImGui.PushTextWrapPos(ctx, x0 + w - ImGui.GetWindowPos(ctx))
    ImGui.TextColored(ctx, col, text)
    ImGui.PopTextWrapPos(ctx)
    ImGui.SetCursorScreenPos(ctx, x0, select(2, ImGui.GetCursorScreenPos(ctx)) + 2)
    if conflict then
      if SY.fork == '' then SY.fork = clean(st.song .. ' ' .. tostring(st.name or 'mine')):sub(1, 64) end
      K.label('New song', x0, lw)
      SY.fork = input(K, '##syncfork', 'Name for your version', SY.fork, w - lw)
      ImGui.SetCursorScreenPos(ctx, x0, select(2, ImGui.GetCursorScreenPos(ctx)))
      if btn(K, 'fork', 'Keep mine as new song', true, off or SY.fork == '') then commit(true) end
      ImGui.SameLine(ctx, 0, 6)
      if btn(K, 'drop', behind(st) and ('Drop mine, get ' .. tostring(st.head)) or 'Drop mine', false, off) then
        if behind(st) then pull() else SY.conflict = nil; SY.err = 'Undo your changes (or File > Revert) to drop them' end
      end
      if ImGui.IsItemHovered(ctx) then P.show_tip('Your files are copied to .hibiki/backup first') end
    elseif behind(st) then
      if btn(K, 'get', 'Get version ' .. tostring(st.head), true, off) then pull() end
    elseif mine(st) then
      K.label('Message', x0, lw)
      SY.msg = input(K, '##syncmsg', 'What changed', SY.msg, w - lw)
      ImGui.SetCursorScreenPos(ctx, x0, select(2, ImGui.GetCursorScreenPos(ctx)))
      if btn(K, 'commit', 'Commit version ' .. tostring((st.head or 0) + 1), true, off) then commit() end
      ImGui.SameLine(ctx, 0, 6)
      if btn(K, 'rel', 'Stop editing', false, off) then lock(true) end
      if ImGui.IsItemHovered(ctx) then P.show_tip('Let others edit again without sharing a version') end
    elseif lk then
      if btn(K, 'take', 'Take over', false, off) then lock(false, true) end
      if ImGui.IsItemHovered(ctx) then P.show_tip('Only if ' .. tostring(lk.name) .. ' forgot to stop editing: '
        .. 'their unshared work stays on their computer') end
    else
      ImGui.TextColored(ctx, K.dim, 'Just start working: the band sees that you are editing.')
    end
  end)
end

local function history_box(K, st)
  if type(st.versions) ~= 'table' or #st.versions == 0 then return end
  K.section('History', K.col)
  K.box('sync_hist', K.col, function(w, x0)
    for _, v in ipairs(st.versions) do
      ImGui.SetCursorScreenPos(ctx, x0, select(2, ImGui.GetCursorScreenPos(ctx)))
      local head = ('%d   %s   %s'):format(v.n, tostring(v.name), age(v.ts))
      ImGui.TextColored(ctx, v.n == st.base and K.good or K.text, head)
      if v.message and v.message ~= '' then
        ImGui.SameLine(ctx, 0, 10)
        ImGui.TextColored(ctx, K.dim, P.truncate(v.message, math.max(20, w - ImGui.CalcTextSize(ctx, head) - 14)))
      end
    end
  end)
end

-- the room's other songs, most recently touched first, a page at a time; Open puts one in its own tab
local PAGE = 8
local function songs_box(K, st, off)
  local list = {}
  for _, x in ipairs(type(st.songs) == 'table' and st.songs or {}) do
    if type(x) == 'table' and x.song ~= st.song then list[#list + 1] = x end
  end
  if #list == 0 then return end
  local pages = math.ceil(#list / PAGE)
  SY.page = math.max(1, math.min(SY.page or 1, pages))
  K.section(st.bound and 'Other band songs' or 'Open a band song', K.col)
  K.box('sync_songs', K.col, function(w, x0)
    local bw = ImGui.CalcTextSize(ctx, 'Open') + 20
    for i = (SY.page - 1) * PAGE + 1, math.min(#list, SY.page * PAGE) do
      local x = list[i]
      local who = type(x.lock) == 'table' and x.lock.name and (tostring(x.lock.name) .. ' editing')
        or ((x.by or '') ~= '' and tostring(x.by) or '')
      local room = w - bw - 8
      local name = P.truncate(tostring(x.song), math.max(40, room * 0.5))
      ImGui.SetCursorScreenPos(ctx, x0, select(2, ImGui.GetCursorScreenPos(ctx)))
      ImGui.AlignTextToFramePadding(ctx)
      ImGui.Text(ctx, name)
      ImGui.SameLine(ctx, 0, 8)
      ImGui.TextColored(ctx, K.dim, P.truncate(('%d · %s · %s'):format(x.head or 0, who, age(x.ts)),
        math.max(20, room - ImGui.CalcTextSize(ctx, name) - 8)))
      ImGui.SameLine(ctx)
      ImGui.SetCursorScreenPos(ctx, x0 + w - bw, select(2, ImGui.GetCursorScreenPos(ctx)))
      if K.light_btn('syncopen' .. i, 'Open', bw, false, off) then open_song(x.song) end
    end
    if pages > 1 then
      ImGui.SetCursorScreenPos(ctx, x0, select(2, ImGui.GetCursorScreenPos(ctx)))
      if btn(K, 'prev', 'Prev', false, SY.page == 1) then SY.page = SY.page - 1 end
      ImGui.SameLine(ctx, 0, 6)
      ImGui.AlignTextToFramePadding(ctx)
      ImGui.TextColored(ctx, K.dim, ('page %d of %d'):format(SY.page, pages))
      ImGui.SameLine(ctx, 0, 6)
      if btn(K, 'next', 'Next', false, SY.page == pages) then SY.page = SY.page + 1 end
    end
  end)
end

local function share_box(K, st, off)
  K.section('Share this project', K.col)
  K.box('sync_share', K.col, function(w, x0)
    local lw = 62
    ImGui.PushTextWrapPos(ctx, x0 + w - ImGui.GetWindowPos(ctx))
    ImGui.TextColored(ctx, K.dim, 'Only on this computer. Set it up, then Submit shares it with the band as a new song.')
    ImGui.PopTextWrapPos(ctx)
    K.label('Song', x0, lw)
    SY.song = input(K, '##syncsong', 'Letters, digits, space, _ . -', SY.song, w - lw)
  end)
  if FZ then plugins_box(K) end
  if btn(K, 'submit', 'Submit', true, off or SY.song == '') then
    run('bind', 'bind ' .. P.q(project()) .. ' --new --song ' .. P.q(clean(SY.song)), function(r)
      if r.error then return end
      SY.proj = project()
      commit()
    end)
  end
  ImGui.Dummy(ctx, 0, 4)
end

local function join_box(K, off)
  K.section('Join your band', K.col)
  K.box('sync_join', K.col, function(w, x0)
    local lw = 62
    K.label('Invite', x0, lw)
    SY.invite = input(K, '##syncinv', 'Invite link', SY.invite, w - lw)
    K.label('Name', x0, lw)
    SY.name = input(K, '##syncname', 'Your name', SY.name, w - lw)
    ImGui.SetCursorScreenPos(ctx, x0, select(2, ImGui.GetCursorScreenPos(ctx)))
    if btn(K, 'join', 'Join', true, off or SY.invite == '' or SY.name == '') then
      run('join', 'join ' .. P.q(clean(SY.invite)) .. ' --name ' .. P.q(clean(SY.name)), function() refresh() end)
    end
  end)
end

function M.body(K)
  if not SY.busy and now() - SY.at > OPEN_EVERY then refresh() end
  local st = SY.st
  local off = SY.busy ~= nil
  if not project() then
    ImGui.TextColored(ctx, K.dim, 'Save the project first')
  elseif not st then
    ImGui.TextColored(ctx, K.dim, SY.busy and 'Checking…' or 'Not checked yet')
  elseif not st.joined then
    join_box(K, off)
  elseif st.bound then
    song_box(K, st, off)
    if FZ then plugins_box(K) end
    history_box(K, st)
    songs_box(K, st, off)
  else
    share_box(K, st, off)
    songs_box(K, st, off)
  end
  ImGui.PushTextWrapPos(ctx, 0)
  if SY.busy and SY.busy ~= 'status' then ImGui.TextColored(ctx, K.dim, SY.busy:gsub('^%l', string.upper) .. '…') end
  if SY.err then ImGui.TextColored(ctx, K.bad, SY.err) end
  if SY.note and not SY.err then ImGui.TextColored(ctx, K.good, SY.note) end
  ImGui.PopTextWrapPos(ctx)
end

---------------------------------------------------------------- tick
function M.tick()
  local path = project()
  if SY.busy and now() - SY.busy_at > (SY.busy == 'status' and 60 or 3600) then SY.busy = nil end
  if path ~= SY.proj then
    SY.st, SY.note, SY.err, SY.song = nil, nil, nil, ''
    SY.proj, SY.at = path, -math.huge
  end
  -- poll only projects that were shared (a .hibiki/sync.json next to them): no process per minute otherwise
  if path and not SY.busy and now() - SY.at > STATUS_EVERY and exists(dir_of(path) .. '/.hibiki/sync.json') then refresh() end
  local st = SY.st
  if st and st.bound and path == SY.proj then
    watch()
    -- the first edit of a current song takes the edit right, so nobody commits underneath it
    if not SY.busy and not st.lock and not behind(st) and dirty() and SY.auto_lock_for ~= st.base then
      SY.auto_lock_for = st.base
      lock(false)
    end
  end
end

M.SY = SY
return M
end

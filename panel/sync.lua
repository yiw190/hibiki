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
      if fork then SY.note = 'Saved as ' .. clean(SY.fork) .. ' v1' else SY.note = 'Committed v' .. tostring(r.n) end
      SY.note = SY.note .. (#meta.frozen > 0 and (' · ' .. #meta.frozen .. ' tracks frozen for others') or '')
      if #meta.stale > 0 then
        SY.err = 'Not rendered (you lack the plugin): ' .. names(meta.stale) .. '. Members without it hear silence there '
          .. 'until someone who has it commits.'
      end
    end
    refresh()
  end)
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
    else
      SY.err = 'pulled, but another project is active: reopen ' .. path
    end
    SY.conflict = nil
    SY.note = 'Now at v' .. tostring(r.n) .. (r.backup and ' (your copy is in .hibiki/backup)' or '')
    refresh()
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
    return tostring(e.by) .. ' shared v' .. tostring(e.n) .. ((e.message or '') ~= '' and (': ' .. e.message) or '')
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
function M.chip()
  local st = SY.st
  local label = 'Sync'
  if st and st.bound then
    if SY.conflict then label = 'Conflict'
    elseif behind(st) then label = 'v' .. tostring(st.head) .. ' available'
    elseif mine(st) then label = 'Editing v' .. tostring(st.base or 0)
    elseif st.lock then label = tostring(st.lock.name) .. ' editing'
    else label = 'Band v' .. tostring(st.base or 0) end
  end
  if SY.busy and SY.busy ~= 'status' then label = SY.busy:gsub('^%l', string.upper) .. '…' end
  local attention = SY.conflict or behind(st) or (st and st.bound and st.lock and not mine(st))
  if P.chip('sync', label, attention and C.accent or C.muted, false) then
    refresh()
    ImGui.OpenPopup(ctx, 'syncpop')
  end
  if ImGui.IsItemHovered(ctx) then
    local tip = 'Local project: share it with your band'
    if st and st.bound then
      tip = ('Shared song %s · you v%d · band v%d\n%s'):format(st.song, st.base or 0, st.head or 0,
        st.lock and (mine(st) and 'You are editing' or (tostring(st.lock.name) .. ' is editing')) or 'Nobody is editing')
    end
    P.show_tip(tip)
  end
  M.popup()
end

local function field(id, hint, v)
  local _, nv = ImGui.InputTextWithHint(ctx, id, hint, v)
  return type(nv) == 'string' and nv or v
end

local function line(text, col)
  if col then ImGui.TextColored(ctx, col, text) else ImGui.Text(ctx, text) end
end

function M.popup()
  ImGui.SetNextWindowSizeConstraints(ctx, 300, 0, 480, 520)
  if not ImGui.BeginPopup(ctx, 'syncpop') then return end
  if not SY.busy and now() - SY.at > OPEN_EVERY then refresh() end
  local st = SY.st
  local off = SY.busy ~= nil
  if not project() then
    line('Save the project first', C.muted)
  elseif not st then
    line(SY.busy and 'Checking…' or 'Not checked yet', C.muted)
  elseif not st.joined then
    ImGui.TextDisabled(ctx, 'Join your band')
    SY.invite = field('##syncinv', 'Invite link', SY.invite)
    SY.name = field('##syncname', 'Your name', SY.name)
    if P.primary('Join') and not off and SY.invite ~= '' and SY.name ~= '' then
      run('join', 'join ' .. P.q(clean(SY.invite)) .. ' --name ' .. P.q(clean(SY.name)), function() refresh() end)
    end
  elseif not st.bound then
    ImGui.TextDisabled(ctx, 'Share this project as a song')
    SY.song = field('##syncsong', 'Song name (letters, digits, space, _ . -)', SY.song)
    if type(st.songs) == 'table' and #st.songs > 0 then
      ImGui.TextDisabled(ctx, 'Songs in the room:')
      for _, s in ipairs(st.songs) do
        if ImGui.Selectable(ctx, '  ' .. tostring(s) .. '##syncs' .. tostring(s), SY.song == s) then SY.song = s end
      end
    end
    if P.primary('Share') and not off and SY.song ~= '' then
      run('bind', 'bind ' .. P.q(project()) .. ' --song ' .. P.q(clean(SY.song)), function(r)
        -- a new song goes up as v1 right away; an existing one is pulled by auto() (local files backed up)
        if not r.error and (r.head or 0) == 0 then SY.proj = project(); commit() else refresh() end
      end)
    end
  else
    ImGui.Text(ctx, st.song)
    ImGui.SameLine(ctx)
    line(('shared · you v%d · band v%d'):format(st.base or 0, st.head or 0), behind(st) and C.accent or C.muted)
    local lk = st.lock
    if lk then
      line(mine(st) and ('You are editing (' .. age(lk.since) .. ')')
        or (tostring(lk.name) .. ' is editing (' .. age(lk.since) .. ')'), mine(st) and C.value or C.accent)
    else
      line('Nobody is editing: your first change makes you the editor', C.muted)
    end
    if type(st.changed) == 'table' and #st.changed > 0 then
      line(#st.changed .. ' changed file' .. (#st.changed == 1 and '' or 's') .. ' since v' .. (st.base or 0), C.muted)
    end
    ImGui.Spacing(ctx)
    local cf = SY.conflict
    if cf or (edited(st) and (behind(st) or (lk and not mine(st)))) then
      -- one straight history: someone else's version or edit right wins; mine is either set aside or a new song
      if behind(st) then
        P.wrapped('v' .. tostring(st.head) .. ' was shared while you were working. Keep yours as a new song, '
          .. 'or drop it (a copy stays in .hibiki/backup) and get v' .. tostring(st.head) .. '.', C.accent)
      else
        P.wrapped(tostring(lk and lk.name or (cf and cf.lock and cf.lock.name) or 'Someone') .. ' is editing, so your '
          .. 'changes are a draft. Keep them as a new song, or drop them and wait for their version.', C.accent)
      end
      if SY.fork == '' then SY.fork = clean(st.song .. ' ' .. tostring(st.name or 'mine')):sub(1, 64) end
      SY.fork = field('##syncfork', 'New song name', SY.fork)
      SY.msg = field('##syncmsg', 'What changed', SY.msg)
      if P.primary('Save as new song') and not off and SY.fork ~= '' then commit(true) end
      ImGui.SameLine(ctx, 0, 6)
      if P.chip('syncdrop', behind(st) and ('Drop mine, get v' .. tostring(st.head)) or 'Drop mine', C.muted, false, off) then
        if behind(st) then pull() else SY.conflict = nil; SY.err = 'Use File > Revert (or undo) to drop the draft' end
      end
    elseif behind(st) then
      if P.primary('Get v' .. st.head) and not off then pull() end
    elseif mine(st) then
      SY.msg = field('##syncmsg', 'What changed', SY.msg)
      if P.primary('Commit v' .. tostring((st.head or 0) + 1)) and not off then commit() end
      ImGui.SameLine(ctx, 0, 6)
      if P.chip('syncrel', 'Stop editing', C.muted, false, off) then lock(true) end
      if ImGui.IsItemHovered(ctx) then P.show_tip('Give the edit right back without sharing a version') end
    elseif not lk then
      if P.chip('synctake', 'Edit', C.muted, false, off) then lock(false) end
    else
      if P.chip('synctake', 'Take over from ' .. tostring(lk.name), C.muted, false, off) then lock(false, true) end
      if ImGui.IsItemHovered(ctx) then P.show_tip('Only if ' .. tostring(lk.name) .. ' forgot to stop editing: '
        .. 'their unshared work stays on their computer') end
    end
    if FZ and ImGui.CollapsingHeader(ctx, 'Plugins everyone has') then
      local list = FZ.project_plugins()
      if #list == 0 then line('Only stock plugins in this project', C.muted) end
      local changed = false
      local set = FZ.shared_list(0)
      for _, x in ipairs(list) do
        local _, on = ImGui.Checkbox(ctx, x.name .. (x.have and '' or '  (not installed here)') .. '##syncsh' .. x.name, x.shared)
        if on ~= nil and on ~= x.shared then set[x.name] = on or nil; changed = true end
      end
      if changed then FZ.set_shared(0, set) end
      ImGui.TextDisabled(ctx, 'Unticked: their tracks are committed frozen')
    end
    if type(st.versions) == 'table' and #st.versions > 0 then
      ImGui.Separator(ctx)
      for _, v in ipairs(st.versions) do
        line(('v%d  %s  %s'):format(v.n, tostring(v.name), age(v.ts)), v.n == st.base and C.value or C.muted)
        if v.message and v.message ~= '' then
          ImGui.SameLine(ctx)
          ImGui.Text(ctx, P.truncate(v.message, ImGui.GetContentRegionAvail(ctx) - 4))
        end
      end
    end
  end
  if SY.busy and SY.busy ~= 'status' then line(SY.busy:gsub('^%l', string.upper) .. '…', C.muted) end
  if SY.err then P.wrapped(SY.err, C.accent) end
  if SY.note and not SY.err then line(SY.note, C.value) end
  ImGui.EndPopup(ctx)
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

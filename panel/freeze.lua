-- Band-sync freezing: tracks with plugins not everyone has are committed frozen (Opus, 64 kbps per channel), so
-- members without the plugin hear them; the committer gets the live tracks back right after the upload.
--   special    a track using any plugin outside: Cockos (except ReaSamplOmatic5000: its samples aren't synced),
--              stock JSFX (in a subfolder of Effects), and the project's shared list (ProjExtState hibiki_sync/shared,
--              saved in the .RPP so every member has the same list)
--   reuse      a track whose fingerprint (chunk with plugin state decoded, tempo map, sample rate, receive sources)
--              hasn't changed since its last freeze gets that frozen chunk back: same file, nothing to upload
--   pull       only tracks the committer froze for sync are unfrozen, and only where every plugin is installed
-- No ImGui here: sync.lua uses it; REAPER-side tests can dofile it on its own.
local F = {}
local SEC, SHARED = 'hibiki_sync', 'shared'
local OPUS_KBPS_PER_CH = 64
local FREEZE, UNFREEZE = 41223, 41644 -- Track: Freeze to stereo / Unfreeze

---------------------------------------------------------------- small helpers
local B64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'
local DEC = {}
for i = 1, 64 do DEC[B64:byte(i)] = i - 1 end

function F.b64dec(s)
  local out, bits, n = {}, 0, 0
  for i = 1, #s do
    local v = DEC[s:byte(i)]
    if v then
      bits, n = (bits << 6) | v, n + 6
      if n >= 8 then
        n = n - 8
        out[#out + 1] = string.char((bits >> n) & 0xFF)
        bits = bits & ((1 << n) - 1)
      end
    end
  end
  return table.concat(out)
end

function F.b64enc(s)
  local out = {}
  for i = 1, #s, 3 do
    local a, b, c = s:byte(i, i + 2)
    local v = (a << 16) | ((b or 0) << 8) | (c or 0)
    out[#out + 1] = B64:sub((v >> 18) + 1, (v >> 18) + 1) .. B64:sub(((v >> 12) & 63) + 1, ((v >> 12) & 63) + 1)
      .. (b and B64:sub(((v >> 6) & 63) + 1, ((v >> 6) & 63) + 1) or '=') .. (c and B64:sub((v & 63) + 1, (v & 63) + 1) or '=')
  end
  return table.concat(out)
end

-- FNV-1a 64 (Lua integers wrap); hex
local function fnv(h, s)
  for i = 1, #s do h = (h ~ s:byte(i)) * 0x100000001b3 end
  return h
end
local FNV0 = -3750763034362895579 -- 0xcbf29ce484222325

local VOLATILE = { SEL = true, FLOATPOS = true, FLOAT = true, WNDRECT = true, SHOW = true, LASTSEL = true,
  DOCKED = true, BYPASS = false }

-- the chunk with window/selection noise dropped and plugin state hashed as bytes (REAPER re-wraps its base64)
function F.chunk_hash(chunk, h)
  h = h or FNV0
  local in_fx = 0
  for line in chunk:gmatch('[^\r\n]+') do
    local t = line:match('^%s*(.-)%s*$')
    local word = t:match('^<?(%S+)') or ''
    if t:match('^<VST') or t:match('^<AU') or t:match('^<CLAP') or t:match('^<LV2') or t:match('^<DX') then
      in_fx = 1
      h = fnv(h, t)
    elseif in_fx > 0 and t:match('^[%w+/=]+$') then
      h = fnv(h, F.b64dec(t))
    elseif not VOLATILE[word] then
      if in_fx > 0 and t == '>' then in_fx = 0 end
      h = fnv(h, t .. '\n')
    end
  end
  return h
end

-- every plugin a chunk uses (live chain, take FX, and inside a FREEZE block): { {kind, name, ident} }
function F.plugins(chunk)
  local list, seen = {}, {}
  for line in chunk:gmatch('[^\r\n]+') do
    local kind, rest = line:match('^%s*<(%u+%d*)%s+(.*)$')
    if kind == 'VST' or kind == 'AU' or kind == 'CLAP' or kind == 'LV2' or kind == 'DX' or kind == 'JS' then
      local name, after = rest:match('^"([^"]*)"%s*(.*)$')
      if not name then name, after = rest:match('^(%S+)%s*(.*)$') end
      local ident = after and (after:match('^"([^"]*)"') or after:match('^(%S+)')) or ''
      if kind == 'JS' then name, ident = 'JS: ' .. name, name end
      local key = kind .. '\0' .. name
      if not seen[key] then
        seen[key] = true
        list[#list + 1] = { kind = kind, name = name, ident = ident }
      end
    end
  end
  return list
end

function F.shared_list(proj)
  local _, v = reaper.GetProjExtState(proj or 0, SEC, SHARED)
  local set = {}
  for name in (v or ''):gmatch('[^\n]+') do set[name] = true end
  return set
end

function F.set_shared(proj, set)
  local names = {}
  for k, on in pairs(set) do if on then names[#names + 1] = k end end
  table.sort(names)
  reaper.SetProjExtState(proj or 0, SEC, SHARED, table.concat(names, '\n'))
end

-- plugins everyone is assumed to have: stock Cockos (not RS5K: its samples live outside the project) and stock JSFX
function F.stock(p)
  if p.kind == 'JS' then return p.ident:find('/', 1, true) ~= nil end
  return p.name:find('(Cockos)', 1, true) ~= nil and not p.name:find('ReaSamplOmatic', 1, true)
end

function F.everyone_has(p, shared) return F.stock(p) or shared[p.name] == true end

local installed_cache
function F.installed()
  if installed_cache then return installed_cache end
  local names, files, i = {}, {}, 0
  while true do
    local ok, name, ident = reaper.EnumInstalledFX(i)
    if not ok then break end
    names[name] = true
    if ident and ident ~= '' then
      files[ident] = true
      files[(ident:match('([^/\\]+)$') or ident):lower()] = true
    end
    i = i + 1
  end
  installed_cache = { names = names, files = files }
  return installed_cache
end

function F.have(p)
  local I = F.installed()
  if p.kind == 'JS' then return I.files[p.ident] == true end
  return I.names[p.name] == true or (p.ident ~= '' and I.files[p.ident:lower()] == true)
end

local function guid(tr) return reaper.GetTrackGUID(tr) end
local function track_name(tr)
  local _, n = reaper.GetTrackName(tr)
  return n
end
local function chunk_of(tr)
  local _, c = reaper.GetTrackStateChunk(tr, '', false)
  return c
end
local function is_frozen(chunk) return chunk:find('\n%s*<FREEZE') ~= nil end

local function tempo_hash(h)
  for i = 0, reaper.CountTempoTimeSigMarkers(0) - 1 do
    local v = table.pack(reaper.GetTempoTimeSigMarker(0, i))
    for k = 1, v.n do h = fnv(h, tostring(v[k]) .. ',') end
  end
  return fnv(h, tostring(reaper.GetSetProjectInfo(0, 'PROJECT_SRATE', 0, false)))
end

-- what the frozen audio depends on: this track, its receive sources (one level), tempo, sample rate
function F.fingerprint(tr, chunk)
  local h = F.chunk_hash(chunk or chunk_of(tr))
  for r = 0, reaper.GetTrackNumSends(tr, -1) - 1 do
    local src = reaper.GetTrackSendInfo_Value(tr, -1, r, 'P_SRCTRACK')
    if src then h = F.chunk_hash(chunk_of(src), h) end
  end
  return ('%016x'):format(tempo_hash(h))
end

---------------------------------------------------------------- freeze format (per project, restored afterwards)
local function set_opus()
  local _, fmt = reaper.GetSetProjectInfo_String(0, 'APPLYFX_FORMAT', '', false)
  local _, idx = reaper.GetSetProjectInfo_String(0, 'OPENCOPY_CFGIDX', '', false) -- a string key: the numeric API ignores it
  reaper.GetSetProjectInfo_String(0, 'APPLYFX_FORMAT', 'SggO', true)
  local _, cfg = reaper.GetSetProjectInfo_String(0, 'APPLYFX_FORMAT', '', false)
  local raw = F.b64dec(cfg or '')
  if raw:sub(1, 4) == 'SggO' and #raw >= 8 then -- 'SggO', float32 kbps per channel, ...
    reaper.GetSetProjectInfo_String(0, 'APPLYFX_FORMAT',
      F.b64enc('SggO' .. string.pack('<f', OPUS_KBPS_PER_CH) .. raw:sub(9)), true)
  end
  reaper.GetSetProjectInfo_String(0, 'OPENCOPY_CFGIDX', '1', true)
  return function()
    reaper.GetSetProjectInfo_String(0, 'APPLYFX_FORMAT', fmt or '', true)
    reaper.GetSetProjectInfo_String(0, 'OPENCOPY_CFGIDX', idx ~= '' and idx or '0', true)
  end
end

local function only_selected(tracks)
  local was = {}
  for i = 0, reaper.CountTracks(0) - 1 do
    local tr = reaper.GetTrack(0, i)
    was[tr] = reaper.GetMediaTrackInfo_Value(tr, 'I_SELECTED')
    reaper.SetMediaTrackInfo_Value(tr, 'I_SELECTED', 0)
  end
  for _, tr in ipairs(tracks) do reaper.SetMediaTrackInfo_Value(tr, 'I_SELECTED', 1) end
  return function()
    for tr, v in pairs(was) do
      if reaper.ValidatePtr2(0, tr, 'MediaTrack*') then reaper.SetMediaTrackInfo_Value(tr, 'I_SELECTED', v) end
    end
  end
end

---------------------------------------------------------------- frozen-chunk cache: <project dir>/.hibiki/frozen/<guid>
local function cache_dir()
  local _, path = reaper.EnumProjects(-1, '')
  return (path:match('^(.*)[/\\]') or '.') .. '/.hibiki/frozen/'
end
local function cache_file(g) return cache_dir() .. g:gsub('[{}]', '') end
local function cache_get(g)
  local f = io.open(cache_file(g), 'rb')
  if not f then return nil end
  local fp = f:read('l')
  local chunk = f:read('a')
  f:close()
  return fp, chunk
end
local function cache_put(g, fp, chunk)
  reaper.RecursiveCreateDirectory(cache_dir(), 0)
  local f = io.open(cache_file(g), 'wb')
  if f then f:write(fp, '\n', chunk); f:close() end
end
local function files_exist(chunk, dir)
  for p in chunk:gmatch('\n%s*FILE "([^"]+)"') do
    local full = (p:match('^/') or p:match('^%a:[/\\]')) and p or (dir .. p)
    local f = io.open(full, 'rb')
    if not f then return false end
    f:close()
  end
  return true
end

---------------------------------------------------------------- commit / pull
-- Freeze what others can't play. Returns restore (call after the upload) and meta (JSON for the version).
function F.prepare_commit()
  local shared = F.shared_list(0)
  local todo, plan = {}, {}
  local frozen, stale, reused = {}, {}, {}
  local proj_dir = cache_dir():gsub('%.hibiki/frozen/$', '')
  for i = 0, reaper.CountTracks(0) - 1 do
    local tr = reaper.GetTrack(0, i)
    local chunk = chunk_of(tr)
    local missing, special = {}, false
    for _, p in ipairs(F.plugins(chunk)) do
      if not F.everyone_has(p, shared) then
        special = true
        if not F.have(p) then missing[#missing + 1] = p.name end
      end
    end
    if special and not is_frozen(chunk) then
      if #missing > 0 then
        stale[#stale + 1] = { guid = guid(tr), name = track_name(tr), missing = missing }
      else
        local fp = F.fingerprint(tr, chunk)
        local cfp, cchunk = cache_get(guid(tr))
        plan[#plan + 1] = { tr = tr, chunk = chunk, fp = fp,
          reuse = cfp == fp and cchunk and files_exist(cchunk, proj_dir) and cchunk or nil }
      end
    end
  end
  if #plan == 0 then
    return function() end, { frozen = {}, stale = stale, reused = {} }
  end
  local restore_fmt = set_opus()
  local fresh = {}
  for _, x in ipairs(plan) do
    if x.reuse then reaper.SetTrackStateChunk(x.tr, x.reuse, false) else fresh[#fresh + 1] = x.tr end
  end
  if #fresh > 0 then
    local restore_sel = only_selected(fresh)
    reaper.Main_OnCommand(FREEZE, 0)
    restore_sel()
  end
  restore_fmt()
  for _, x in ipairs(plan) do
    local g = guid(x.tr)
    if not x.reuse then cache_put(g, x.fp, chunk_of(x.tr)) end
    frozen[#frozen + 1] = g
    if x.reuse then reused[#reused + 1] = g end
  end
  local function restore()
    for _, x in ipairs(plan) do
      if reaper.ValidatePtr2(0, x.tr, 'MediaTrack*') then reaper.SetTrackStateChunk(x.tr, x.chunk, false) end
    end
  end
  return restore, { frozen = frozen, stale = stale, reused = reused }
end

-- after a pull: give back live tracks for what the committer froze, where this computer has every plugin
function F.after_pull(frozen_guids)
  local want = {}
  for _, g in ipairs(frozen_guids or {}) do want[g] = true end
  local thaw, frozen_chunk, keep = {}, {}, {}
  for i = 0, reaper.CountTracks(0) - 1 do
    local tr = reaper.GetTrack(0, i)
    if want[guid(tr)] then
      local chunk = chunk_of(tr)
      if is_frozen(chunk) then
        local all = true
        for _, p in ipairs(F.plugins(chunk)) do if not F.have(p) then all = false end end
        if all then
          thaw[#thaw + 1] = tr
          frozen_chunk[tr] = chunk
        else
          keep[#keep + 1] = track_name(tr)
        end
      end
    end
  end
  if #thaw > 0 then
    local restore_sel = only_selected(thaw)
    reaper.Main_OnCommand(UNFREEZE, 0)
    restore_sel()
    -- the pulled audio belongs to exactly this live state: an unchanged track reuses it at the next commit
    for _, tr in ipairs(thaw) do cache_put(guid(tr), F.fingerprint(tr), frozen_chunk[tr]) end
  end
  return #thaw, keep
end

-- plugins in this project that aren't stock: what the shared list is chosen from
function F.project_plugins()
  local shared, seen, list = F.shared_list(0), {}, {}
  for i = 0, reaper.CountTracks(0) - 1 do
    for _, p in ipairs(F.plugins(chunk_of(reaper.GetTrack(0, i)))) do
      if not F.stock(p) and not seen[p.name] then
        seen[p.name] = true
        list[#list + 1] = { name = p.name, shared = shared[p.name] == true, have = F.have(p) }
      end
    end
  end
  table.sort(list, function(a, b) return a.name < b.name end)
  return list
end

function F.json(v)
  local t = type(v)
  if t == 'table' then
    if #v > 0 or next(v) == nil then
      local out = {}
      for i = 1, #v do out[i] = F.json(v[i]) end
      return '[' .. table.concat(out, ',') .. ']'
    end
    local keys, out = {}, {}
    for k in pairs(v) do keys[#keys + 1] = tostring(k) end
    table.sort(keys)
    for _, k in ipairs(keys) do out[#out + 1] = F.json(k) .. ':' .. F.json(v[k]) end
    return '{' .. table.concat(out, ',') .. '}'
  elseif t == 'string' then
    return '"' .. v:gsub('[%c"\\]', function(c) return ('\\u%04x'):format(c:byte()) end) .. '"'
  elseif t == 'number' or t == 'boolean' then
    return tostring(v)
  end
  return 'null'
end

F.reset_installed = function() installed_cache = nil end
return F

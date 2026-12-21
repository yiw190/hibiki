// Hibiki admin panel: accounts (username + password per band), members, songs. Talks to /api/admin/rooms/<room>/…
// with the server's ADMIN_KEY, kept in sessionStorage (this tab only). Everything is rendered with textContent.
// TODO: OAuth / SSO sign-in instead of handed-out passwords.
const $ = (id) => document.getElementById(id);
const S = { room: sessionStorage.getItem("hibiki.room") || new URLSearchParams(location.search).get("room") || "",
  key: sessionStorage.getItem("hibiki.key") || "" };

async function api(method, path, body) {
  const r = await fetch(`/api/admin/rooms/${encodeURIComponent(S.room)}/${path}`, {
    method, headers: { authorization: `Bearer ${S.key}`, ...(body ? { "content-type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(data.error || `HTTP ${r.status}`), { status: r.status });
  return data;
}

function el(tag, text, cls) {
  const e = document.createElement(tag);
  if (text != null) e.textContent = text;
  if (cls) e.className = cls;
  return e;
}
const when = (ms) => (ms ? new Date(ms).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "—");
const ago = (ms) => {
  if (!ms) return "—";
  const s = (Date.now() - ms) / 1000;
  if (s < 90) return "just now";
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  if (s < 129600) return `${Math.round(s / 3600)} h ago`;
  return when(ms);
};

function showCred(title, c) {
  $("credTitle").textContent = title;
  $("credText").textContent = `Server:   ${c.server}\nUsername: ${c.username}\nPassword: ${c.password}`;
  $("cred").hidden = false;
}

async function loadMembers() {
  const tb = $("members");
  tb.replaceChildren();
  for (const m of await api("GET", "members")) {
    const tr = el("tr");
    tr.append(el("td", m.name), el("td", m.username || "(invite)", m.username ? "" : "muted"), el("td", m.role),
      el("td", when(m.created)), el("td", ago(m.last_seen)));
    const st = el("td");
    st.append(el("span", m.revoked ? "removed" : "active", "chip " + (m.revoked ? "bad" : "ok")));
    tr.append(st);
    const act = el("td", null, "actions");
    if (m.username && !m.revoked) {
      const reset = el("button", "Reset password");
      reset.onclick = async () => {
        if (!confirm(`New password for ${m.username}? Their devices are signed out.`)) return;
        try { showCred(`New password for ${m.username}`, await api("POST", `accounts/${m.username}/password`, {})); }
        catch (e) { alert(e.message); }
      };
      const rm = el("button", "Remove", "danger");
      rm.onclick = async () => {
        if (!confirm(`Remove ${m.username}? They can't sign in or sync any more; their published versions stay.`)) return;
        try { await api("DELETE", `accounts/${m.username}`); loadMembers(); } catch (e) { alert(e.message); }
      };
      act.append(reset, rm);
    }
    tr.append(act);
    tb.append(tr);
  }
  if (!tb.children.length) {
    const tr = el("tr");
    const td = el("td", "No members yet: create an account above.", "muted");
    td.colSpan = 7;
    tr.append(td);
    tb.append(tr);
  }
}

async function loadSongs() {
  const tb = $("songs");
  tb.replaceChildren();
  for (const s of await api("GET", "songs")) {
    const tr = el("tr");
    const editing = (s.editing || []).map((e) => e.name).join(", ");
    tr.append(el("td", s.song), el("td", String(s.head)), el("td", s.name || "—"), el("td", ago(s.ts)),
      el("td", s.message || "", "muted"));
    const ed = el("td");
    if (editing) ed.append(el("span", editing, "chip warn"));
    tr.append(ed);
    tb.append(tr);
  }
  if (!tb.children.length) {
    const tr = el("tr");
    const td = el("td", "No songs shared yet.", "muted");
    td.colSpan = 6;
    tr.append(td);
    tb.append(tr);
  }
}

async function enter() {
  $("where").textContent = `${location.host} / ${S.room}`;
  try {
    await loadMembers();
  } catch (e) {
    sessionStorage.removeItem("hibiki.key");
    S.key = "";
    $("gate").hidden = false; $("app").hidden = true; $("signOut").hidden = true;
    $("gateMsg").textContent = e.status === 401 ? "Wrong admin key" : e.message;
    return;
  }
  $("gate").hidden = true; $("app").hidden = false; $("signOut").hidden = false;
  loadSongs().catch((e) => { $("songs").replaceChildren(el("tr", e.message, "bad")); });
}

$("roomInput").value = S.room;
$("gateForm").onsubmit = (ev) => {
  ev.preventDefault();
  const room = $("roomInput").value.trim();
  if (!/^[a-z0-9-]{1,32}$/.test(room)) {
    $("gateMsg").textContent = "Band name: lowercase letters, digits and - only (e.g. my-band).";
    return;
  }
  S.room = room;
  S.key = $("keyInput").value;
  sessionStorage.setItem("hibiki.room", S.room);
  sessionStorage.setItem("hibiki.key", S.key);
  $("keyInput").value = "";
  $("gateMsg").textContent = "";
  enter();
};
$("signOut").onclick = () => { sessionStorage.removeItem("hibiki.key"); location.reload(); };
$("addForm").onsubmit = async (ev) => {
  ev.preventDefault();
  $("addMsg").textContent = "";
  try {
    const c = await api("POST", "accounts", { username: $("addUser").value.trim(), name: $("addName").value.trim(),
      password: $("addPass").value || undefined });
    showCred(`Account for ${c.name}`, c);
    $("addForm").reset();
    loadMembers();
  } catch (e) { $("addMsg").textContent = e.message; }
};
$("credCopy").onclick = () => navigator.clipboard.writeText($("credText").textContent).then(() => { $("credCopy").textContent = "Copied"; });
$("credHide").onclick = () => { $("cred").hidden = true; $("credText").textContent = ""; $("credCopy").textContent = "Copy"; };
$("reload").onclick = () => { loadMembers(); loadSongs(); };
if (S.room && S.key) enter();

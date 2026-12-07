"use strict";

const $ = (s, el = document) => el.querySelector(s);
const parts = location.pathname.split("/").filter(Boolean);
const creds = {
  get: (room) => JSON.parse(localStorage.getItem("hl:" + room) || "null"),
  set: (room, v) => localStorage.setItem("hl:" + room, JSON.stringify(v)),
};

const TALK_KBPS = 32;
const OPUS_FMTP = { stereo: "1", "sprop-stereo": "1", maxaveragebitrate: "510000", useinbandfec: "1", usedtx: "0" };

const state = {
  room: null, token: null, me: null, ws: null, iceServers: [],
  peers: new Map(),
  local: { talk: null, program: null, screen: null },
  talkStream: new MediaStream(),
  progStream: new MediaStream(),
  tone: null,
  talkOpen: true,
  wsRetry: 0,
};

function show(id) {
  $("#gate").hidden = id !== "gate";
  $("#studio").hidden = id !== "studio";
}

async function boot() {
  if (parts[0] === "i" && parts.length === 3) {
    const [, room, code] = parts;
    const c = creds.get(room);
    if (c) return location.replace(`/r/${room}`);
    show("gate");
    $("#gateMsg").textContent = `You're invited to "${room}". Pick a display name.`;
    $("#joinForm").hidden = false;
    $("#joinForm").onsubmit = async (e) => {
      e.preventDefault();
      const r = await fetch(`/api/rooms/${room}/join`, {
        method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ invite: code, name: $("#nameInput").value }),
      });
      const d = await r.json();
      if (!r.ok) { $("#gateMsg").textContent = d.error || "Join failed"; return; }
      creds.set(room, { token: d.token, id: d.id, name: d.name });
      location.replace(`/r/${room}`);
    };
    return;
  }
  const room = parts[0] === "r" ? parts[1] : Object.keys(localStorage).find((k) => k.startsWith("hl:"))?.slice(3);
  const c = room && creds.get(room);
  show("gate");
  if (!c) { $("#gateMsg").textContent = "Open the invite link you were sent."; return; }
  state.room = room;
  state.token = c.token;
  $("#roomLabel").textContent = `${room} · ${c.name}`;
  $("#gateMsg").textContent = `Signed in as ${c.name}.`;
  $("#enterBtn").hidden = false;
  $("#enterBtn").onclick = () => { show("studio"); initStudio(); };
}

// ---------- signalling ----------

function connectWs() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/api/rooms/${state.room}/ws?token=${encodeURIComponent(state.token)}`);
  state.ws = ws;
  setChip("#wsState", "connecting", "");
  ws.onopen = () => { state.wsRetry = 0; };
  ws.onmessage = (e) => onWsMessage(JSON.parse(e.data));
  ws.onclose = (e) => {
    setChip("#wsState", "offline", "bad");
    for (const p of state.peers.values()) p.close();
    state.peers.clear();
    if (e.code === 4000 || e.code === 4003) { $("#localState").textContent = `Disconnected: ${e.reason}`; return; }
    if (e.code === 1006 && state.wsRetry === 0 && !state.me) {
      fetch(`/api/rooms/${state.room}/me?token=${encodeURIComponent(state.token)}`).then((r) => {
        if (r.status === 401) $("#localState").textContent = "This device is not registered anymore. Open the invite link again.";
      });
    }
    const wait = Math.min(15000, 1000 * 2 ** state.wsRetry++);
    setTimeout(connectWs, wait);
  };
}

function send(msg) {
  if (state.ws?.readyState === 1) state.ws.send(JSON.stringify(msg));
}

function signal(to, data) { send({ t: "signal", to, data }); }

function announceMedia() {
  const L = state.local;
  send({
    t: "media",
    media: { talk: !!L.talk, program: !!L.program, screen: !!L.screen },
    streams: { [state.talkStream.id]: "talk", [state.progStream.id]: "program" },
  });
}

function onWsMessage(m) {
  switch (m.t) {
    case "welcome": {
      state.me = m.you;
      state.iceServers = m.iceServers;
      const turn = m.iceServers.some((s) => [].concat(s.urls).some((u) => u.startsWith("turn")));
      $("#iceInfo").textContent = turn ? "STUN + TURN" : "STUN only (no TURN relay)";
      setChip("#wsState", "online", "ok");
      $("#chatLog").innerHTML = "";
      m.chat.forEach(addChat);
      announceMedia();
      for (const info of m.peers) addPeer(info);
      break;
    }
    case "join": addPeer(m.peer); break;
    case "leave": state.peers.get(m.id)?.close(); state.peers.delete(m.id); break;
    case "media": {
      const p = state.peers.get(m.from);
      if (p) { p.media = m.media; p.streams = m.streams; p.renderMedia(); }
      break;
    }
    case "signal": state.peers.get(m.from)?.onSignal(m.data); break;
    case "chat": addChat(m.msg); break;
  }
}

function addPeer(info) {
  state.peers.get(info.id)?.close();
  state.peers.set(info.id, new Peer(info));
}

// ---------- SDP ----------

function mungeSdp(sdp) {
  const m = sdp.match(/a=rtpmap:(\d+) opus\/48000\/2/i);
  if (!m) return sdp;
  const pt = m[1];
  return sdp.replace(new RegExp(`a=fmtp:${pt} (.*)`, "g"), (_, params) => {
    const kv = Object.fromEntries(params.split(";").map((x) => x.trim().split("=")));
    Object.assign(kv, OPUS_FMTP);
    return `a=fmtp:${pt} ` + Object.entries(kv).map(([k, v]) => `${k}=${v}`).join(";");
  });
}

function redFirst(transceiver, on) {
  const caps = RTCRtpReceiver.getCapabilities("audio")?.codecs || [];
  const red = caps.filter((c) => /red/i.test(c.mimeType));
  const opus = caps.filter((c) => /opus/i.test(c.mimeType));
  const rest = caps.filter((c) => !red.includes(c) && !opus.includes(c));
  if (!red.length) return false;
  try { transceiver.setCodecPreferences(on ? [...red, ...opus, ...rest] : [...opus, ...red, ...rest]); return true; } catch { return false; }
}

// ---------- peers ----------

class Peer {
  constructor(info) {
    Object.assign(this, { id: info.id, name: info.name, media: info.media || {}, streams: info.streams || {} });
    this.polite = state.me.id > this.id;
    this.tx = {};
    this.trackLabel = {};
    this.prev = {};
    this.askedKbps = 510;
    this.bufferMs = null;
    this.ui = this.makeUi();
    this.connect();
  }

  makeUi() {
    const el = $("#peerTpl").content.firstElementChild.cloneNode(true);
    $(".pname", el).textContent = this.name;
    $(".pvol", el).oninput = (e) => { $(".pvideo", el).volume = +e.target.value; };
    $(".tvol", el).oninput = (e) => { $(".ptalk", el).volume = +e.target.value; };
    $(".pbuf", el).onchange = (e) => { this.bufferMs = e.target.value === "" ? null : +e.target.value; this.applyBuffer(); };
    $(".pq", el).onchange = (e) => signal(this.id, { quality: { kbps: +e.target.value } });
    $("#peers").append(el);
    return el;
  }

  renderMedia() {
    const m = this.media;
    $(".pmedia", this.ui).textContent = ["talk", "program", "screen"].filter((k) => m[k]).join(" · ") || "no media";
  }

  connect() {
    const pc = new RTCPeerConnection({
      iceServers: state.iceServers,
      iceTransportPolicy: $("#relayChk").checked ? "relay" : "all",
    });
    this.pc = pc;
    this.makingOffer = false;
    this.ignoreOffer = false;
    pc.onicecandidate = (e) => signal(this.id, { candidate: e.candidate });
    pc.onnegotiationneeded = () => this.negotiate();
    pc.ontrack = (e) => this.onTrack(e);
    pc.onconnectionstatechange = () => {
      const s = pc.connectionState;
      setChip(".pstate", s, s === "connected" ? "ok" : s === "failed" ? "bad" : "", this.ui);
      if (s === "failed") pc.restartIce();
    };
    if (!this.polite) pc.createDataChannel("ctl");
    for (const kind of ["talk", "program", "screen"]) if (state.local[kind]) this.addLocal(kind);
    this.renderMedia();
  }

  async negotiate() {
    const pc = this.pc;
    try {
      this.makingOffer = true;
      const offer = await pc.createOffer();
      if (pc.signalingState !== "stable") return;
      await pc.setLocalDescription({ type: "offer", sdp: mungeSdp(offer.sdp) });
      signal(this.id, { description: pc.localDescription });
    } catch (e) {
      console.warn("negotiate", e);
    } finally {
      this.makingOffer = false;
    }
  }

  async onSignal(d) {
    const pc = this.pc;
    try {
      if (d.description) {
        const collision = d.description.type === "offer" && (this.makingOffer || pc.signalingState !== "stable");
        this.ignoreOffer = !this.polite && collision;
        if (this.ignoreOffer) return;
        await pc.setRemoteDescription(d.description);
        if (d.description.type === "offer") {
          const answer = await pc.createAnswer();
          await pc.setLocalDescription({ type: "answer", sdp: mungeSdp(answer.sdp) });
          signal(this.id, { description: pc.localDescription });
        }
        this.applySenderParams();
      } else if (d.candidate !== undefined) {
        try { await pc.addIceCandidate(d.candidate); } catch (e) { if (!this.ignoreOffer) throw e; }
      } else if (d.reset) {
        addPeer({ id: this.id, name: this.name, media: this.media, streams: this.streams });
      } else if (d.quality) {
        this.askedKbps = Math.max(32, Math.min(510, +d.quality.kbps || 510));
        this.applySenderParams();
      }
    } catch (e) {
      console.warn("signal", e);
    }
  }

  addLocal(kind) {
    const track = state.local[kind];
    const stream = kind === "talk" ? state.talkStream : state.progStream;
    let tx = this.tx[kind];
    if (tx) {
      tx.sender.replaceTrack(track);
      tx.sender.setStreams?.(stream);
      tx.direction = "sendonly";
    } else {
      tx = this.pc.addTransceiver(track, { direction: "sendonly", streams: [stream] });
      this.tx[kind] = tx;
      if (kind === "program") redFirst(tx, $("#redChk").checked);
    }
    this.applySenderParams();
  }

  removeLocal(kind) {
    const tx = this.tx[kind];
    if (!tx) return;
    tx.sender.replaceTrack(null);
    tx.direction = "inactive";
  }

  async applySenderParams() {
    const target = {
      talk: { maxBitrate: TALK_KBPS * 1000, priority: "high", networkPriority: "high" },
      program: { maxBitrate: this.askedKbps * 1000, priority: "high", networkPriority: "high" },
      screen: { maxBitrate: +$("#screenKbps").value * 1000, maxFramerate: +$("#screenFps").value, priority: "low" },
    };
    for (const [kind, tx] of Object.entries(this.tx)) {
      const sender = tx.sender;
      if (!sender.track) continue;
      const p = sender.getParameters();
      if (!p.encodings || !p.encodings.length) continue;
      Object.assign(p.encodings[0], target[kind]);
      if (kind === "screen") p.degradationPreference = "maintain-resolution";
      try { await sender.setParameters(p); } catch (e) { console.warn("setParameters", kind, e); }
    }
  }

  setRed(on) {
    const tx = this.tx.program;
    if (tx && redFirst(tx, on)) this.negotiate();
  }

  onTrack(e) {
    const stream = e.streams[0];
    const label = (stream && this.streams[stream.id]) || (e.track.kind === "video" ? "program" : "talk");
    this.trackLabel[e.track.id] = e.track.kind === "video" ? "screen" : label;
    if (label === "program") {
      const v = $(".pvideo", this.ui);
      if (v.srcObject !== stream) v.srcObject = stream;
      v.classList.toggle("has", stream.getVideoTracks().length > 0);
      stream.onremovetrack = stream.onaddtrack = () => v.classList.toggle("has", stream.getVideoTracks().length > 0);
      v.play().catch(() => {});
    } else {
      const a = $(".ptalk", this.ui);
      if (a.srcObject !== stream) a.srcObject = stream;
      a.play().catch(() => {});
    }
    this.applyBuffer();
  }

  applyBuffer() {
    for (const r of this.pc.getReceivers()) {
      if (this.trackLabel[r.track.id] === "talk") continue;
      if ("jitterBufferTarget" in r) r.jitterBufferTarget = this.bufferMs;
    }
  }

  async collectStats() {
    const pc = this.pc;
    if (!pc || pc.connectionState === "closed") return null;
    const rep = await pc.getStats();
    const S = new Map();
    rep.forEach((s) => S.set(s.id, s));
    const now = performance.now();
    const out = { name: this.name, state: pc.connectionState, in: {}, out: {} };

    let pair;
    for (const s of S.values()) if (s.type === "transport" && s.selectedCandidatePairId) pair = S.get(s.selectedCandidatePairId);
    if (!pair) for (const s of S.values()) if (s.type === "candidate-pair" && s.nominated && s.state === "succeeded") pair = s;
    if (pair) {
      const l = S.get(pair.localCandidateId) || {};
      const r = S.get(pair.remoteCandidateId) || {};
      out.rttMs = pair.currentRoundTripTime != null ? Math.round(pair.currentRoundTripTime * 1000) : null;
      out.path = `${l.candidateType}/${l.protocol}${l.relayProtocol ? "(" + l.relayProtocol + ")" : ""}${l.networkType && l.networkType !== "unknown" ? " " + l.networkType : ""} -> ${r.candidateType}/${r.protocol}`;
      out.availOutKbps = pair.availableOutgoingBitrate ? Math.round(pair.availableOutgoingBitrate / 1000) : null;
    }

    const delta = (s, key) => {
      const p = this.prev[s.id];
      return p ? (s[key] ?? 0) - (p[key] ?? 0) : null;
    };
    const dt = (s) => (this.prev[s.id] ? (s.timestamp - this.prev[s.id].timestamp) / 1000 : null);
    const codecOf = (s) => {
      const c = S.get(s.codecId);
      return c ? `${c.mimeType.split("/")[1]}${c.channels ? "/" + c.channels : ""}` : "";
    };

    for (const s of S.values()) {
      if (s.type === "inbound-rtp") {
        const label = this.trackLabel[s.trackIdentifier] || s.kind;
        const t = dt(s);
        const e = { codec: codecOf(s) };
        if (t) {
          e.kbps = Math.round((delta(s, "bytesReceived") * 8) / t / 1000);
          const lost = delta(s, "packetsLost"), got = delta(s, "packetsReceived");
          e.lossPct = lost + got > 0 ? +((100 * lost) / (lost + got)).toFixed(2) : 0;
          const em = delta(s, "jitterBufferEmittedCount");
          if (em > 0) e.bufMs = Math.round((1000 * delta(s, "jitterBufferDelay")) / em);
          if (s.kind === "audio") {
            const tot = delta(s, "totalSamplesReceived");
            if (tot > 0) e.concealPct = +((100 * delta(s, "concealedSamples")) / tot).toFixed(2);
          }
        }
        e.jitterMs = s.jitter != null ? Math.round(s.jitter * 1000) : null;
        if (s.kind === "video") Object.assign(e, { fps: s.framesPerSecond, res: s.frameWidth ? `${s.frameWidth}x${s.frameHeight}` : null, freezes: s.freezeCount, freezeSec: s.totalFreezesDuration });
        out.in[label] = e;
      } else if (s.type === "outbound-rtp") {
        const kind = Object.entries(this.tx).find(([, tx]) => tx.sender.track && S.get(s.mediaSourceId)?.trackIdentifier === tx.sender.track.id)?.[0];
        if (!kind) continue;
        const t = dt(s);
        const e = { codec: codecOf(s) };
        if (t) e.kbps = Math.round((delta(s, "bytesSent") * 8) / t / 1000);
        if (s.kind === "video") Object.assign(e, { fps: s.framesPerSecond, res: s.frameWidth ? `${s.frameWidth}x${s.frameHeight}` : null, limit: s.qualityLimitationReason });
        const ri = [...S.values()].find((x) => x.type === "remote-inbound-rtp" && x.localId === s.id);
        if (ri) Object.assign(e, { remoteLossPct: ri.fractionLost != null ? +(ri.fractionLost * 100).toFixed(2) : null, remoteJitterMs: ri.jitter != null ? Math.round(ri.jitter * 1000) : null });
        out.out[kind] = e;
      }
    }
    for (const s of S.values()) if (s.type === "inbound-rtp" || s.type === "outbound-rtp") this.prev[s.id] = s;
    out.bufferTarget = this.bufferMs;
    out.askedKbps = this.askedKbps;
    $(".pstats", this.ui).textContent = formatStats(out);
    return out;
  }

  close() {
    try { this.pc.close(); } catch {}
    this.ui.remove();
  }
}

function formatStats(s) {
  const lines = [`path ${s.path || "-"}   rtt ${s.rttMs ?? "-"} ms   send budget ${s.availOutKbps ?? "-"} kbps`];
  for (const [k, e] of Object.entries(s.in)) {
    lines.push(`in  ${k.padEnd(7)} ${String(e.kbps ?? "-").padStart(4)} kbps ${e.codec.padEnd(8)} loss ${e.lossPct ?? "-"}%  jitter ${e.jitterMs ?? "-"}ms  buffer ${e.bufMs ?? "-"}ms` +
      (e.concealPct != null ? `  concealed ${e.concealPct}%` : "") + (e.fps != null ? `  ${e.res} ${e.fps ?? 0}fps freezes ${e.freezes ?? 0}` : ""));
  }
  for (const [k, e] of Object.entries(s.out)) {
    lines.push(`out ${k.padEnd(7)} ${String(e.kbps ?? "-").padStart(4)} kbps ${e.codec.padEnd(8)} remote loss ${e.remoteLossPct ?? "-"}%` + (e.limit ? `  ${e.res} ${e.fps ?? 0}fps limit:${e.limit}` : ""));
  }
  return lines.join("\n");
}

// ---------- local media ----------

async function listDevices() {
  const devs = await navigator.mediaDevices.enumerateDevices();
  const inputs = devs.filter((d) => d.kind === "audioinput");
  const talk = $("#talkDev"), prog = $("#progSrc");
  const keepTalk = talk.value, keepProg = prog.value;
  talk.innerHTML = inputs.map((d) => `<option value="${d.deviceId}">${escapeHtml(d.label || "Microphone")}</option>`).join("");
  prog.innerHTML = [
    `<option value="screen">Screen share audio</option>`,
    `<option value="tone">Test tone (stereo)</option>`,
    ...inputs.map((d) => `<option value="dev:${d.deviceId}">${escapeHtml(d.label || "Input")}</option>`),
  ].join("");
  if (keepTalk) talk.value = keepTalk;
  if (keepProg) prog.value = keepProg;
}

function setLocal(kind, track) {
  const old = state.local[kind];
  const stream = kind === "talk" ? state.talkStream : state.progStream;
  if (old) { stream.removeTrack(old); if (old !== track) old.stop(); }
  state.local[kind] = track;
  if (track) {
    stream.addTrack(track);
    track.onended = () => { if (state.local[kind] === track) { setLocal(kind, null); renderLocal(); } };
  }
  for (const p of state.peers.values()) track ? p.addLocal(kind) : p.removeLocal(kind);
  announceMedia();
  renderLocal();
}

function renderLocal() {
  const L = state.local;
  $("#talkBtn").textContent = L.talk ? "Talk off" : "Talk on";
  $("#talkBtn").classList.toggle("on", !!L.talk);
  $("#progBtn").textContent = L.program ? "Stop program" : "Start program";
  $("#progBtn").classList.toggle("on", !!L.program);
  $("#screenBtn").textContent = L.screen ? "Stop screen" : "Share screen";
  $("#screenBtn").classList.toggle("on", !!L.screen);
  const desc = (t) => {
    if (!t) return "off";
    const s = t.getSettings();
    return [t.label, s.sampleRate && `${s.sampleRate} Hz`, s.channelCount && `${s.channelCount} ch`, s.width && `${s.width}x${s.height}`, s.echoCancellation != null && `aec ${s.echoCancellation}`].filter(Boolean).join(", ");
  };
  $("#localState").textContent = `talk: ${desc(L.talk)}${L.talk && $("#pttChk").checked ? (state.talkOpen ? " [open]" : " [ptt closed]") : ""}\nprogram: ${desc(L.program)}\nscreen: ${desc(L.screen)}`;
}

async function toggleTalk() {
  if (state.local.talk) return setLocal("talk", null);
  const s = await navigator.mediaDevices.getUserMedia({
    audio: { deviceId: $("#talkDev").value ? { exact: $("#talkDev").value } : undefined, echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
  });
  const t = s.getAudioTracks()[0];
  t.contentHint = "speech";
  t.enabled = !$("#pttChk").checked;
  state.talkOpen = t.enabled;
  setLocal("talk", t);
  listDevices();
}

const RAW_AUDIO = { echoCancellation: false, noiseSuppression: false, autoGainControl: false, channelCount: 2, sampleRate: 48000 };

async function captureScreen(withAudio) {
  const s = await navigator.mediaDevices.getDisplayMedia({
    video: { frameRate: +$("#screenFps").value },
    audio: withAudio ? { ...RAW_AUDIO, suppressLocalAudioPlayback: false } : false,
    systemAudio: "include",
    windowAudio: "system",
  });
  const v = s.getVideoTracks()[0];
  v.contentHint = "detail";
  setLocal("screen", v);
  return s.getAudioTracks()[0] || null;
}

function makeTone() {
  const ctx = new AudioContext({ sampleRate: 48000 });
  const dst = ctx.createMediaStreamDestination();
  dst.channelCount = 2;
  const merger = ctx.createChannelMerger(2);
  [440, 660].forEach((f, ch) => {
    const o = ctx.createOscillator(), g = ctx.createGain();
    o.frequency.value = f;
    g.gain.value = 0.08;
    o.connect(g).connect(merger, 0, ch);
    o.start();
  });
  merger.connect(dst);
  state.tone = ctx;
  return dst.stream.getAudioTracks()[0];
}

async function toggleProgram() {
  if (state.local.program) {
    setLocal("program", null);
    state.tone?.close(); state.tone = null;
    return;
  }
  const src = $("#progSrc").value;
  let track;
  if (src === "screen") {
    track = await captureScreen(true);
    if (!track) { alert("No audio in that share. In the picker choose a screen or window and turn on audio sharing."); return; }
  } else if (src === "tone") {
    track = makeTone();
  } else {
    const s = await navigator.mediaDevices.getUserMedia({ audio: { ...RAW_AUDIO, deviceId: { exact: src.slice(4) } } });
    track = s.getAudioTracks()[0];
  }
  track.contentHint = "music";
  setLocal("program", track);
}

async function toggleScreen() {
  if (state.local.screen) return setLocal("screen", null);
  await captureScreen(false);
}

// ---------- chat ----------

function addChat(m) {
  const el = document.createElement("div");
  el.className = "msg";
  const t = new Date(m.ts).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  el.innerHTML = `<span class="who"></span><span class="txt"></span><span class="ts">${t}</span>`;
  $(".who", el).textContent = m.name;
  $(".txt", el).textContent = m.text;
  const log = $("#chatLog");
  const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
  log.append(el);
  if (atBottom) log.scrollTop = log.scrollHeight;
}

// ---------- misc ----------

function setChip(sel, text, cls, root = document) {
  const el = $(sel, root);
  el.textContent = text;
  el.classList.toggle("ok", cls === "ok");
  el.classList.toggle("bad", cls === "bad");
}

function escapeHtml(s) {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

const guard = (fn) => async () => { try { await fn(); } catch (e) { alert(e.message || e); } };

async function initStudio() {
  $("#talkBtn").onclick = guard(toggleTalk);
  $("#progBtn").onclick = guard(toggleProgram);
  $("#screenBtn").onclick = guard(toggleScreen);
  $("#devRefresh").onclick = guard(listDevices);
  $("#redChk").onchange = (e) => { for (const p of state.peers.values()) p.setRed(e.target.checked); };
  $("#relayChk").onchange = () => {
    const infos = [...state.peers.values()].map((p) => ({ id: p.id, name: p.name, media: p.media, streams: p.streams }));
    for (const info of infos) { signal(info.id, { reset: true }); addPeer(info); }
  };
  $("#screenFps").onchange = $("#screenKbps").onchange = () => {
    state.local.screen?.applyConstraints({ frameRate: +$("#screenFps").value }).catch(() => {});
    for (const p of state.peers.values()) p.applySenderParams();
  };
  $("#pttChk").onchange = (e) => {
    state.talkOpen = !e.target.checked;
    if (state.local.talk) state.local.talk.enabled = state.talkOpen;
    renderLocal();
  };
  const ptt = (open) => (e) => {
    if (e.code !== "Space" || !$("#pttChk").checked || e.target.tagName === "INPUT" || e.repeat) return;
    e.preventDefault();
    state.talkOpen = open;
    if (state.local.talk) state.local.talk.enabled = open;
    renderLocal();
  };
  addEventListener("keydown", ptt(true));
  addEventListener("keyup", ptt(false));
  $("#chatForm").onsubmit = (e) => {
    e.preventDefault();
    const v = $("#chatInput").value.trim();
    if (v) send({ t: "chat", text: v });
    $("#chatInput").value = "";
  };
  navigator.mediaDevices.ondevicechange = () => listDevices();
  await listDevices();
  renderLocal();
  connectWs();

  setInterval(async () => {
    const peers = {};
    for (const p of state.peers.values()) {
      const s = await p.collectStats().catch(() => null);
      if (s) peers[p.id] = s;
    }
    state.lastStats = peers;
  }, 2000);
  setInterval(() => {
    if (!state.lastStats || !Object.keys(state.lastStats).length) return;
    const L = state.local;
    send({ t: "stats", report: {
      ua: navigator.userAgent.match(/(Chrome|Edg|Firefox|Version)\/[\d.]+/g)?.join(" "),
      sending: { talk: !!L.talk && state.talkOpen, program: !!L.program, screen: !!L.screen },
      peers: state.lastStats,
    } });
  }, 5000);
}

window.hibikiLive = state;
boot();

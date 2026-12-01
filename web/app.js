/* Visualizer portal web app. Plain JS, no build step, no audio anywhere.
 *
 * Works over plain http: only MediaSource, WebSocket and requestVideoFrameCallback
 * (optional) are used. No WebCodecs or other secure-context APIs.
 */
(() => {
'use strict';

const $ = (sel) => document.querySelector(sel);
const video = $('#video');
video.muted = true;
video.defaultMuted = true;
video.volume = 0;

const wsBase = (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host;
// ?room=<room id> watches that TV's stream (the hub starts it); default: the preview room
const ROOM_QUERY = (() => { const r = new URLSearchParams(location.search).get('room'); return r ? '?room=' + encodeURIComponent(r) : ''; })();
const store = {
  get(key, fallback) { try { const v = localStorage.getItem(key); return v === null ? fallback : v; } catch (e) { return fallback; } },
  set(key, value) { try { localStorage.setItem(key, String(value)); } catch (e) { /* private mode */ } },
};

// ---------------------------------------------------------------- clock
// A monotonic client clock in unix seconds, and its offset to the server's clock.
const clientNow = () => (performance.timeOrigin + performance.now()) / 1000;
const clock = { offset: 0, rtt: null, samples: [], ready: false };
const serverNow = () => clientNow() + clock.offset;

function clockSample(t0, serverTs) {
  const t1 = clientNow();
  const rtt = t1 - t0;
  if (!(rtt >= 0) || rtt > 2) return;
  clock.samples.push({ rtt, offset: serverTs - (t0 + t1) / 2, at: t1 });
  // keep the recent past, trust the fastest exchange in it
  clock.samples = clock.samples.filter((s) => t1 - s.at < 120).slice(-24);
  const best = clock.samples.reduce((a, b) => (b.rtt < a.rtt ? b : a));
  clock.offset = best.offset;
  clock.rtt = best.rtt;
  clock.ready = clock.samples.length >= 3;
}

// ---------------------------------------------------------------- control socket
let ctl = null;
let ctlTimer = null;
let state = null;
let sync = null; // {media_time, show_wall, epoch}
let lastStats = null;

function send(msg) {
  if (ctl && ctl.readyState === WebSocket.OPEN) ctl.send(JSON.stringify(msg));
}
function ping() { send({ type: 'ping', t0: clientNow() }); }

function connectControl() {
  ctl = new WebSocket(wsBase + '/ws' + ROOM_QUERY);
  ctl.onopen = () => {
    clock.samples = [];
    for (let i = 0; i < 8; i++) setTimeout(ping, i * 120);
    clearInterval(ctlTimer);
    ctlTimer = setInterval(ping, 5000);
    // the offset is this viewer's TV/soundbar delay: it lives here and is re-sent on connect
    const saved = parseFloat(store.get('viz.offset_ms', 'NaN'));
    if (Number.isFinite(saved)) send({ type: 'set_offset', ms: saved });
    if (typeof vizStats !== 'undefined') send({ type: 'set_quality', mode: vizStats.quality });
  };
  ctl.onmessage = (ev) => {
    let msg;
    try { msg = JSON.parse(ev.data); } catch (e) { return; }
    if (msg.type === 'pong') clockSample(msg.t0, msg.ts);
    else if (msg.type === 'state') { state = msg; render(); }
    else if (msg.type === 'settings') applySettingsStatus(msg);
    else if (msg.type === 'presets') { if (state) { state.presets = msg.presets || []; render(); } }
    else if (msg.type === 'sync') sync = msg;
    else if (msg.type === 'stats') {
      const before = lastStats && lastStats.engine && lastStats.engine.look;
      const beforeWhy = autoReason();
      lastStats = msg; if (state) state.audio = msg.audio || state.audio; renderStats(); renderNow();
      const pinned = state && ((state.control.settings && state.control.settings.preset) || state.control.look);
      if (state && pinned === 'auto' && msg.engine && (msg.engine.look !== before || autoReason() !== beforeWhy)) render();
    }
  };
  ctl.onclose = () => {
    clearInterval(ctlTimer);
    setVeil('Reconnecting');
    setTimeout(connectControl, 1000);
  };
  ctl.onerror = () => ctl.close();
}

// ---------------------------------------------------------------- video
const MS = window.MediaSource || window.ManagedMediaSource;
const stream = {
  ws: null, ms: null, sb: null, queue: [], queuedBytes: 0, epoch: -1, mode: 'media',
  serverCodec: null, activeCodec: null, fps: 30, appended: 0, started: false, lastAppend: 0,
  objectUrl: null, rendition: null, wantLive: false, quota: 0, delay: 400,
  switchInit: null, // init waiting to be appended before any queued media
  switchDrop: 0, // queued chunks from the previous rendition, counted at the switch
};
const vizStats = {
  t0: performance.now(), ttffMs: null, restartMs: null, _restartAt: null,
  stalls: 0, stalledMs: 0, seeks: 0, serverDrops: 0, switches: 0,
  rendition: null, throughputBps: null, bufferAhead: 0, syncErrMs: null, rate: 1,
  decoded: 0, droppedFrames: 0, quality: 'auto', samples: [],
};
window.__vizStats = vizStats;
const byteRate = [];

function savedQuality() {
  const q = store.get('viz.quality', 'auto');
  return ['auto', 'high', 'medium', 'low'].indexOf(q) >= 0 ? q : 'auto';
}
function setQuality(mode) {
  const q = ['auto', 'high', 'medium', 'low'].indexOf(mode) >= 0 ? mode : 'auto';
  vizStats.quality = q;
  store.set('viz.quality', q);
  document.querySelectorAll('#quality-seg button').forEach((b) => b.classList.toggle('on', b.dataset.quality === q));
  send({ type: 'set_quality', mode: q });
  sendVideo({ type: 'quality', mode: q });
}
function sendVideo(msg) {
  if (stream.ws && stream.ws.readyState === WebSocket.OPEN) stream.ws.send(JSON.stringify(msg));
}
function noteBytes(n) {
  const t = performance.now();
  byteRate.push([t, n]);
  while (byteRate.length && t - byteRate[0][0] > 2000) byteRate.shift();
  if (byteRate.length > 1) {
    const span = (t - byteRate[0][0]) / 1000;
    if (span >= 0.4) vizStats.throughputBps = byteRate.reduce((sum, row) => sum + row[1], 0) * 8 / span;
  }
}
function noteErr(ms) {
  vizStats.syncErrMs = ms;
  vizStats.samples.push({ t: performance.now(), err: ms });
  if (vizStats.samples.length > 8000) vizStats.samples.splice(0, vizStats.samples.length - 8000);
}
function markFirst() {
  if (!video.videoWidth) return;
  if (vizStats.ttffMs == null) vizStats.ttffMs = performance.now() - vizStats.t0;
  if (vizStats._restartAt != null) {
    vizStats.restartMs = performance.now() - vizStats._restartAt;
    vizStats._restartAt = null;
  }
}

function avcCodecFromInit(buf) {
  // find the avcC box; profile, compatibility and level are bytes 1..3 of its payload
  const b = new Uint8Array(buf);
  for (let i = 4; i + 8 < b.length; i++) {
    if (b[i] === 0x61 && b[i + 1] === 0x76 && b[i + 2] === 0x63 && b[i + 3] === 0x43) {
      const hex = (n) => n.toString(16).padStart(2, '0');
      return 'avc1.' + hex(b[i + 5]) + hex(b[i + 6]) + hex(b[i + 7]);
    }
  }
  return null;
}
function mimeFor(codec) { return 'video/mp4; codecs="' + codec + '"'; }

function teardownMedia() {
  stream.queue = []; stream.queuedBytes = 0; stream.sb = null; stream.started = false; stream.appended = 0;
  stream.mode = 'media'; stream.activeCodec = null; stream.switchInit = null; stream.switchDrop = 0;
  if (stream.ms) { try { if (stream.ms.readyState === 'open') stream.ms.endOfStream(); } catch (e) { /* ignore */ } }
  stream.ms = null;
  if (stream.objectUrl) { URL.revokeObjectURL(stream.objectUrl); stream.objectUrl = null; }
  video.removeAttribute('src');
  try { video.load(); } catch (e) { /* ignore */ }
  document.body.classList.remove('playing');
  frameErr.reset();
  steerState.filt = 0;
  steerState.waitingSince = 0;
}

function setupMedia(initSegment) {
  // Keep media already queued (the new keyframe) across the rebuild. teardown
  // replaces the array, so the saved reference is the one that survives.
  const pending = stream.queue;
  const pendingBytes = stream.queuedBytes;
  teardownMedia();
  stream.queue = pending;
  stream.queuedBytes = pendingBytes;
  if (!MS) { setVeil('This browser has no MediaSource support'); return; }
  const codec = avcCodecFromInit(initSegment) || stream.serverCodec || 'avc1.640028';
  const mime = mimeFor(codec);
  if (!MS.isTypeSupported(mime)) { setVeil('Codec not supported: ' + codec); return; }
  const ms = new MS();
  stream.ms = ms;
  stream.activeCodec = codec;
  stream.objectUrl = URL.createObjectURL(ms);
  video.src = stream.objectUrl;
  ms.addEventListener('sourceopen', () => {
    if (stream.ms !== ms || stream.sb) return;
    let sb;
    try { sb = ms.addSourceBuffer(mime); } catch (e) { setVeil('Cannot create buffer: ' + e.message); return; }
    try { sb.mode = 'segments'; } catch (e) { /* already segments */ }
    stream.sb = sb;
    sb.addEventListener('updateend', pump);
    sb.addEventListener('error', () => console.warn('[viz] source buffer error'));
    stream.queue.unshift(new Uint8Array(initSegment));
    pump();
  }, { once: true });
  console.log('[viz] media source for', mime);
}

function applySwitchInit() {
  const buf = stream.switchInit;
  const sb = stream.sb;
  if (!buf || !sb || sb.updating) return;
  const codec = avcCodecFromInit(buf) || stream.serverCodec || stream.activeCodec || 'avc1.640028';
  const mime = mimeFor(codec);
  // A new init carries a new decoder config. changeType accepts it in this
  // same buffer; without it a resolution change stalls even when the codec
  // string matches. If the browser has no changeType and the string changed,
  // build a fresh buffer.
  if (typeof sb.changeType !== 'function' && codec !== stream.activeCodec) {
    stream.switchInit = null;
    stream.switchDrop = 0;
    setupMedia(buf);
    return;
  }
  stream.switchInit = null;
  try {
    if (typeof sb.changeType === 'function') sb.changeType(mime);
    sb.appendBuffer(new Uint8Array(buf));
    stream.activeCodec = codec;
    stream.appended += 1;
    stream.quota = 0;
  } catch (e) {
    if (e.name === 'QuotaExceededError') { stream.switchInit = buf; trim(0.4); }
    else {
      console.warn('[viz] switch append failed', e.name);
      stream.switchDrop = 0;
      setupMedia(buf);
    }
  }
}

function appendSwitchInit(buf) {
  const sb = stream.sb;
  if (!sb) { setupMedia(buf); return; }
  // pump is already the first updateend listener. A second listener registered
  // here runs after it, so the new keyframe was appended first and changeType
  // then threw InvalidStateError (buffer still updating). The rebuild threw
  // away that keyframe and the picture waited a whole GOP for the next one.
  // Park the init instead. Chunks already queued are the old rendition and
  // still have to be appended; the new keyframe arrives after this count.
  stream.switchDrop = stream.queue.length;
  stream.switchInit = buf;
  if (!sb.updating) pump();
}

function bufferedAhead() {
  if (!video.buffered.length || !isFinite(video.currentTime)) return 0;
  return Math.max(0, video.buffered.end(video.buffered.length - 1) - video.currentTime);
}
function rangeAfter(t) {
  const b = video.buffered;
  for (let i = 0; i < b.length; i++) {
    if (b.start(i) > t + 0.08 && b.end(i) > b.start(i)) return b.start(i);
  }
  return null;
}

function pump() {
  const sb = stream.sb;
  if (!sb || sb.updating || !stream.ms || stream.ms.readyState !== 'open') return;
  if (document.hidden) {
    stream.queue = []; stream.queuedBytes = 0; stream.switchDrop = 0;
    return;
  }
  // One append per updateend. Old-rendition chunks go out under the current
  // config, then the init, then the new keyframe. changeType throws if an
  // append is still in flight, which used to rebuild the player and lose
  // the keyframe for a whole GOP.
  let held = null;
  if (stream.switchInit) {
    const n = Math.min(stream.switchDrop, stream.queue.length);
    if (n > 0) {
      held = stream.queue.slice(n);
      stream.queue = stream.queue.slice(0, n);
      stream.switchDrop -= n;
    } else {
      stream.switchDrop = 0;
      applySwitchInit();
      return;
    }
  } else if (stream.started && bufferedAhead() > 2.5) {
    if (stream.queue.length > 8) {
      stream.queue = stream.queue.slice(-4);
      stream.queuedBytes = stream.queue.reduce((n, c) => n + c.byteLength, 0);
    }
    trim(2);
    return;
  }
  if (stream.queue.length) {
    let total = 0;
    for (const c of stream.queue) total += c.byteLength;
    const merged = new Uint8Array(total);
    let pos = 0;
    for (const c of stream.queue) { merged.set(c, pos); pos += c.byteLength; }
    stream.queue = []; stream.queuedBytes = 0;
    const restore = (chunks) => {
      stream.queue = chunks;
      stream.queuedBytes = chunks.reduce((sum, c) => sum + c.byteLength, 0);
    };
    try {
      sb.appendBuffer(merged);
      stream.appended += 1;
      stream.lastAppend = performance.now();
      stream.quota = 0;
      if (held && held.length) restore(held);
    } catch (e) {
      if (e.name === 'QuotaExceededError') {
        stream.quota += 1;
        trim(stream.quota > 2 ? 0.25 : 1);
        if (stream.quota > 4 || !sb.updating) {
          stream.quota = 0;
          if (held && held.length) restore(held);
          return;
        }
        // The merged blob is still the previous rendition, so it has to
        // leave before the parked init. The new keyframe stays behind it.
        if (held && held.length && stream.switchInit) stream.switchDrop += 1;
        restore(held && held.length ? [merged, ...held] : [merged]);
      } else { console.warn('[viz] append failed', e.name); resetStream(); }
    }
    return;
  }
  trim(2);
  if (!stream.started || stream.wantLive) steer();
}

function trim(keepBehind) {
  const sb = stream.sb;
  if (!sb || sb.updating || !video.buffered.length) return;
  const start = video.buffered.start(0);
  const cut = video.currentTime - keepBehind;
  if (cut - start > 0.8) { try { sb.remove(0, cut); } catch (e) { /* ignore */ } }
}

function resetStream() {
  teardownMedia();
  if (stream.ws) { try { stream.ws.close(); } catch (e) { /* ignore */ } }
}

function connectVideo() {
  const ws = new WebSocket(wsBase + '/video' + ROOM_QUERY);
  ws.binaryType = 'arraybuffer';
  stream.ws = ws;
  ws.onopen = () => {
    stream.delay = 400;
    sendVideo({ type: 'quality', mode: vizStats.quality });
    if (document.hidden) sendVideo({ type: 'hidden', hidden: true });
  };
  ws.onmessage = (ev) => {
    if (typeof ev.data === 'string') {
      let msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (msg.type === 'init') {
        const live = stream.sb && stream.ms && stream.ms.readyState === 'open' && stream.started;
        const inplace = !!(live && msg.switch && msg.epoch === stream.epoch);
        if (!inplace && stream.sb) teardownMedia();
        stream.epoch = msg.epoch;
        stream.serverCodec = msg.codec || stream.serverCodec;
        stream.fps = msg.fps || 30;
        stream.rendition = { index: msg.index || 0, width: msg.width || 0, height: msg.height || 0, bitrate_k: msg.bitrate_k || null };
        vizStats.rendition = stream.rendition;
        if (msg.switch) vizStats.switches += 1;
        stream.mode = inplace ? 'switch' : 'init';
      } else if (msg.type === 'reset') {
        console.log('[viz] stream reset');
        vizStats._restartAt = performance.now();
        vizStats.restartMs = null;
        teardownMedia();
        setVeil('Engine restarting');
      } else if (msg.type === 'drop') {
        vizStats.serverDrops += msg.count || 1;
      }
      return;
    }
    noteBytes(ev.data.byteLength);
    if (stream.mode === 'init') { stream.mode = 'media'; setupMedia(ev.data); return; }
    if (stream.mode === 'switch') { stream.mode = 'media'; appendSwitchInit(ev.data); return; }
    if (!stream.ms || document.hidden) return;
    stream.queue.push(new Uint8Array(ev.data));
    stream.queuedBytes += ev.data.byteLength;
    if (stream.queuedBytes > 4 * 1024 * 1024) {
      stream.queue = stream.queue.slice(-6);
      stream.queuedBytes = stream.queue.reduce((n, c) => n + c.byteLength, 0);
    }
    pump();
  };
  ws.onclose = () => {
    if (stream.ws !== ws) return;
    if (vizStats._restartAt == null) vizStats._restartAt = performance.now();
    vizStats.restartMs = null;
    teardownMedia();
    setVeil('Reconnecting');
    const wait = stream.delay;
    stream.delay = Math.min(5000, Math.round(stream.delay * 1.7));
    setTimeout(connectVideo, wait);
  };
  ws.onerror = () => ws.close();
}

// ---------------------------------------------------------------- sync
// target(t) = the media time that should be on screen at server time t.
const targetAt = (serverT) => sync.media_time + (serverT - sync.show_wall);

// Per-frame measurement where the browser can tell us when a frame is presented.
const frameErr = {
  values: [], last: 0,
  reset() { this.values = []; this.last = 0; },
  add(v) { this.values.push(v); if (this.values.length > 15) this.values.shift(); this.last = performance.now(); },
  // Presentation is quantised to whole frames and display refreshes, so single values
  // jump by a frame; the mean over half a second resolves well below that.
  mean() {
    if (this.values.length < 8 || performance.now() - this.last > 600) return null;
    return this.values.reduce((a, b) => a + b, 0) / this.values.length;
  },
};
const syncStat = { err: null, rate: 1, seeks: 0, ahead: 0, method: 'clock', trim: 0 };
const steerState = { filt: 0, rate: 1, lastSeek: 0, waitingSince: 0, correcting: false };

if ('requestVideoFrameCallback' in HTMLVideoElement.prototype) {
  const onFrame = (now, md) => {
    if (sync && sync.epoch === stream.epoch && clock.ready && md && md.expectedDisplayTime) {
      const shownAt = (performance.timeOrigin + md.expectedDisplayTime) / 1000 + clock.offset;
      // a frame with media time m should appear at show(m): positive = picture early
      frameErr.add(md.mediaTime - targetAt(shownAt));
    }
    markFirst();
    video.requestVideoFrameCallback(onFrame);
  };
  video.requestVideoFrameCallback(onFrame);
}

function slew(current, target, step) {
  const delta = target - current;
  if (Math.abs(delta) <= step) return target;
  return current + Math.sign(delta) * step;
}

function steer() {
  if (document.hidden) return;
  if (!stream.sb || !video.buffered.length) return;
  const b = video.buffered;
  const start = b.start(0);
  const end = b.end(b.length - 1);
  const nowMs = performance.now();
  if (!stream.started) {
    stream.started = true;
    stream.locked = false;
    stream.wantLive = false;
    const want = (sync && sync.epoch === stream.epoch && clock.ready) ? targetAt(serverNow()) : end - 0.12;
    const at = Math.min(Math.max(start + 0.01, want), Math.max(start, end - 0.04));
    if (Math.abs(video.currentTime - at) > 0.02) video.currentTime = at;
    const p = video.play();
    if (p && p.catch) p.catch((e) => console.warn('[viz] play() refused:', e.name));
    return;
  }
  if (video.paused && !video.seeking) { const p = video.play(); if (p && p.catch) p.catch(() => {}); }
  if (stream.wantLive && end - video.currentTime > 0.15 && nowMs - steerState.lastSeek > 200) {
    video.currentTime = Math.max(start, end - 0.1);
    steerState.lastSeek = nowMs;
    syncStat.seeks += 1;
    vizStats.seeks = syncStat.seeks;
    stream.wantLive = false;
    frameErr.reset();
    steerState.filt = 0;
    return;
  }
  if (!sync || sync.epoch !== stream.epoch || !clock.ready) return;
  const target = targetAt(serverNow());
  syncStat.ahead = end - video.currentTime;
  vizStats.bufferAhead = syncStat.ahead;
  const measured = frameErr.mean();
  const raw = video.currentTime - target;
  steerState.filt = steerState.filt * 0.75 + raw * 0.25;
  const err = steerState.filt + syncStat.trim;
  syncStat.method = measured !== null ? 'frame' : 'clock';
  syncStat.err = measured !== null ? measured : raw;
  noteErr((syncStat.err || 0) * 1000);
  if (video.seeking) return;
  // Only biases larger than about half a frame are worth chasing: below that the
  // nearest achievable presentation slot is already the one in use.
  if (measured !== null && Math.abs(measured) > 0.55 / stream.fps && Math.abs(measured) < 0.08 && Math.abs(raw) < 0.03) {
    syncStat.trim = Math.max(-0.08, Math.min(0.08, syncStat.trim + 0.02 * measured));
  }
  const waitingMs = steerState.waitingSince ? nowMs - steerState.waitingSince : 0;
  if (waitingMs > 350) {
    const hole = rangeAfter(video.currentTime);
    if (hole != null && nowMs - steerState.lastSeek > 500) {
      video.currentTime = hole + 0.02;
      steerState.lastSeek = nowMs;
      syncStat.seeks += 1;
      frameErr.reset();
      steerState.filt = 0;
      setRate(1);
      return;
    }
    // let a short hole fill before jumping toward the live edge
    if (waitingMs > 1200 && end - video.currentTime > 0.25 && nowMs - steerState.lastSeek > 1000) {
      video.currentTime = Math.max(start, end - 0.12);
      steerState.lastSeek = nowMs;
      syncStat.seeks += 1;
      frameErr.reset();
      steerState.filt = 0;
      setRate(1);
      return;
    }
    setRate(1);
    return;
  }
  // the frame we should show is past what we have: sit on the newest media
  const veryFar = Math.abs(raw) > 1.2;
  const cooled = nowMs - steerState.lastSeek > (veryFar ? 400 : 2000);
  if (raw < -0.8 && cooled && end - video.currentTime > 0.25 && nowMs - steerState.lastSeek > 700) {
    video.currentTime = Math.max(start, end - 0.1);
    steerState.lastSeek = nowMs;
    stream.locked = true;
    syncStat.seeks += 1;
    frameErr.reset();
    steerState.filt = 0;
    setRate(1);
    return;
  }
  // one seek to lock on, then only when the picture is far off, and not in a burst
  const needLock = !stream.locked && Math.abs(raw) > 0.08;
  if ((needLock || (Math.abs(raw) > 0.45 && cooled)) && target > start + 0.05 && target < end - 0.05) {
    stream.locked = true;
    video.currentTime = target + 0.02;
    steerState.lastSeek = nowMs;
    syncStat.seeks += 1;
    frameErr.reset();
    steerState.filt = 0;
    setRate(1);
    return;
  }
  if (!needLock) stream.locked = true;
  // Any playbackRate other than 1 makes a 30 fps video drift against the display, so it repeats
  // or skips a frame now and then: that is visible judder. Leave the rate at exactly 1 while the
  // error is under 25 ms (the music plays elsewhere; a few tens of ms are not seen) and only
  // nudge it, by at most 1.5 %, to pull a larger error back to under 8 ms.
  const mag = Math.abs(err);
  if (!steerState.correcting && mag >= 0.025) steerState.correcting = true;
  if (steerState.correcting && mag < 0.008) steerState.correcting = false;
  const desired = steerState.correcting ? 1 - Math.max(-0.015, Math.min(0.015, err * 0.25)) : 1;
  steerState.rate = slew(steerState.rate, desired, 0.005);
  if (!steerState.correcting && Math.abs(steerState.rate - 1) < 0.0015) steerState.rate = 1;
  setRate(steerState.rate);
  vizStats.seeks = syncStat.seeks;
  vizStats.rate = syncStat.rate;
}

function setRate(rate) {
  rate = Math.round(rate * 1000) / 1000;
  if (Math.abs(video.playbackRate - rate) > 0.0005) video.playbackRate = rate;
  syncStat.rate = rate;
}

video.addEventListener('playing', () => {
  document.body.classList.add('playing');
  if (steerState.waitingSince) {
    vizStats.stalledMs += performance.now() - steerState.waitingSince;
    steerState.waitingSince = 0;
  }
  markFirst();
});
video.addEventListener('waiting', () => {
  if (!steerState.waitingSince) {
    steerState.waitingSince = performance.now();
    vizStats.stalls += 1;
  }
});
video.addEventListener('volumechange', () => { if (!video.muted) video.muted = true; });
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    stream.queue = [];
    stream.queuedBytes = 0;
    sendVideo({ type: 'hidden', hidden: true });
  } else {
    frameErr.reset();
    steerState.filt = 0;
    stream.wantLive = true;
    sendVideo({ type: 'hidden', hidden: false });
    const p = video.play();
    if (p && p.catch) p.catch(() => {});
  }
});
setInterval(steer, 200);
setInterval(() => {
  let q = {};
  try { q = video.getVideoPlaybackQuality ? video.getVideoPlaybackQuality() : {}; } catch (e) { q = {}; }
  vizStats.decoded = q.totalVideoFrames || vizStats.decoded || 0;
  vizStats.droppedFrames = q.droppedVideoFrames || 0;
  vizStats.bufferAhead = bufferedAhead();
  vizStats.rate = video.playbackRate;
  vizStats.seeks = syncStat.seeks;
  sendVideo({
    type: 'net', bufferAhead: vizStats.bufferAhead, waiting: !!steerState.waitingSince,
    started: !!(stream.started && !video.paused), decoded: vizStats.decoded, dropped: vizStats.droppedFrames,
  });
}, 1000);

function renderPerf() {
  const el = $('#perf');
  if (!el || el.hidden) return;
  const r = vizStats.rendition || {};
  const size = r.width ? (r.width + '\u00d7' + r.height) : '\u2014';
  const lines = [
    size + (r.bitrate_k ? '  ' + r.bitrate_k + ' kbit/s' : ''),
    'link ' + (vizStats.throughputBps ? (vizStats.throughputBps / 1e6).toFixed(1) + ' Mbit/s' : '\u2014'),
    'buffer ' + (bufferedAhead() * 1000).toFixed(0) + ' ms',
    'sync ' + (vizStats.syncErrMs == null ? '\u2014' : ((vizStats.syncErrMs >= 0 ? '+' : '') + vizStats.syncErrMs.toFixed(0) + ' ms')),
    'rate ' + (Number(video.playbackRate) || 1).toFixed(3),
    'seeks ' + syncStat.seeks + '   drops ' + vizStats.serverDrops,
    'stalls ' + vizStats.stalls + '   ' + Math.round(vizStats.stalledMs) + ' ms',
    'decoded ' + (vizStats.decoded || 0) + '   dropped ' + (vizStats.droppedFrames || 0),
    'first frame ' + (vizStats.ttffMs == null ? '\u2014' : Math.round(vizStats.ttffMs) + ' ms'),
    'quality ' + vizStats.quality,
  ];
  el.textContent = lines.join('\n');
}
function togglePerf() {
  const el = $('#perf');
  if (!el) return;
  el.hidden = !el.hidden;
  if (!el.hidden) renderPerf();
}
setInterval(renderPerf, 250);
setQuality(savedQuality());

// ---------------------------------------------------------------- UI
const PALETTES = [
  { name: 'auto', label: 'Auto', colors: null },
  { name: 'album', label: 'Album art', colors: null, dynamic: true },
  { name: 'ember', label: 'Ember', colors: ['#ff5a36', '#ffb347', '#2b0a3d'] },
  { name: 'lagoon', label: 'Lagoon', colors: ['#00c2b8', '#1d4ed8', '#0b1026'] },
  { name: 'orchid', label: 'Orchid', colors: ['#c77dff', '#ff6ad5', '#240046'] },
  { name: 'moss', label: 'Moss', colors: ['#b5e48c', '#2d6a4f', '#081c15'] },
  { name: 'brass', label: 'Brass', colors: ['#ffd27a', '#b5651d', '#1b1410'] },
  { name: 'mono', label: 'Mono', colors: ['#ffffff', '#8d99ae', '#111111'] },
];
// Ready-made four-colour palettes, in the order P cycles after "the preset's own colours".
const READY = [
  { id: 'warm', name: 'Warm', colors: ['#2b1a0e', '#8c3b1e', '#e07a3a', '#ffd9a0'] },
  { id: 'cool', name: 'Cool', colors: ['#0b1d33', '#1f5f8b', '#4fb3bf', '#d9f4ff'] },
  { id: 'pastel', name: 'Pastel', colors: ['#5b5f97', '#b8b8f3', '#ffc1cf', '#fff4e0'] },
  { id: 'neon', name: 'Neon', colors: ['#0d0221', '#ff00a0', '#00f0ff', '#f9f871'] },
  { id: 'earthy', name: 'Earthy', colors: ['#2e2a1f', '#6b5b3e', '#a68a64', '#e3d5b8'] },
  { id: 'monochrome', name: 'Monochrome', colors: ['#111111', '#555555', '#aaaaaa', '#f5f5f5'] },
  { id: 'contrast', name: 'Complementary high-contrast', colors: ['#0a1f44', '#1d4ed8', '#f59e0b', '#fff7e6'] },
  { id: 'jewel', name: 'Dark jewel', colors: ['#0b0f1a', '#3a0ca3', '#7209b7', '#4cc9f0'] },
];
const IDLE_SWATCHES = ['#5c5346', '#8a8175', '#c4b8a5', '#f3efe6'];
const DIAL_HELP = {
  liquid: 'Hard pops to pouring joins', punch: 'How hard emphasis lands', size: 'Contrast between small and big words',
  mask: 'How much the second visual shows through letters', bleed: 'How much text burns into the picture',
  variety: 'How often the composition changes', presence: 'Overall strength of the lyrics',
};
const esc = (s) => String(s == null ? '' : s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const dismissed = new Set();
let openPane = null;
let dragging = false; // do not overwrite a control the user is holding

function setVeil(text) { $('#veil-text').textContent = text; }

function render() {
  if (!state) return;
  document.body.classList.remove('booting');
  const c = state.control;
  const settings = currentSettings();
  const cat = catalogue();
  const engLook = lastStats && lastStats.engine && lastStats.engine.look;
  const picked = settings.preset === 'auto' && engLook ? cat.find((l) => l.id === engLook) : null;
  renderPresets(cat, settings, picked);
  renderSimple(cat, settings);

  // with Auto, the preset the engine picked for this song is named on the bar
  const cur = cat.find((l) => l.id === settings.preset);
  const barName = cur ? (picked ? 'Auto \u00b7 ' + picked.name : cur.name) : 'Presets';
  $('#look-name').textContent = barName;
  // Auto says why it picked this preset ("slow, warm, sparse lyrics: dim warm glow")
  const why = settings.preset === 'auto' ? autoReason() : '';
  const whyEl = $('#auto-reason');
  if (whyEl) { whyEl.textContent = why; whyEl.hidden = !why; whyEl.title = why; }
  const autoBtn = document.querySelector('#presets .preset[data-preset="auto"] .pd');
  if (autoBtn) {
    const autoEntry = cat.find((l) => l.id === 'auto');
    autoBtn.textContent = why ? 'Now: ' + (picked ? picked.name + ' \u2014 ' : '') + why : ((autoEntry && autoEntry.description) || '');
  }
  const presetsBtn = document.querySelector('#bar [data-open="looks"]');
  if (presetsBtn) presetsBtn.title = barName + '. Keys: 0 or A auto, 1–8, [ ] previous and next';

  // lyrics + offset
  // overlay: lyrics | icons | off
  const ov = overlayOf(c);
  document.querySelectorAll('#overlay-seg button').forEach((b) => b.classList.toggle('on', b.dataset.overlay === ov.mode));
  const simpleMode = modeOfSetting(settings.overlay);
  $('#btn-lyrics').classList.toggle('off', simpleMode === 'off');
  $('#overlay-name').textContent = { auto: 'Auto', lyrics: 'Lyrics', icons: 'Icon', off: 'None' }[simpleMode];
  $('#icon-opts').hidden = ov.mode !== 'icons' && ov.mode !== 'auto';
  const icons = state.icons || [];
  const iconSel = $('#icon');
  const iconKey = icons.map((i) => i.id).join('|');
  if (iconSel.dataset.key !== iconKey) {
    iconSel.innerHTML = icons.map((i) => '<option value="' + esc(i.id) + '">' + esc(i.name) + (i.builtin ? '' : ' (yours)') + '</option>').join('');
    iconSel.dataset.key = iconKey;
  }
  if (document.activeElement !== iconSel && ov.icon) iconSel.value = ov.icon;
  if (document.activeElement !== $('#icon-color')) $('#icon-color').value = ov.color || 'random';
  if (document.activeElement !== $('#icon-corner')) $('#icon-corner').value = ov.corner || 'flood';
  if (!dragging) {
    $('#icon-count').value = ov.count; $('#icon-count-out').textContent = ov.count;
    $('#icon-distort').value = ov.distort; $('#icon-distort-out').textContent = Math.round(ov.distort * 100) + '%';
  }
  $('#calm-toggle').checked = c.calm !== false;
  if (!dragging) { $('#offset').value = c.offset_ms; $('#offset-out').textContent = fmtMs(c.offset_ms); }

  // dials
  const dials = $('#dials');
  if (!dials.childElementCount) {
    dials.innerHTML = (state.dial_names || []).map((n) =>
      '<div class="dial" data-dial="' + n + '" title="' + esc(DIAL_HELP[n] || '') + '"><span class="name">' + n + '</span>' +
      '<input type="range" min="0" max="1" step="0.01" value="0.5"><span class="val">auto</span>' +
      '<label class="auto-toggle"><input type="checkbox" checked>Auto</label></div>').join('');
  }
  const engineDials = (lastStats && lastStats.engine && lastStats.engine.dials) || {};
  dials.querySelectorAll('.dial').forEach((el) => {
    const n = el.dataset.dial;
    const v = c.dials[n];
    const auto = v === null || v === undefined;
    el.classList.toggle('auto', auto);
    el.querySelector('input[type=checkbox]').checked = auto;
    const shown = auto ? engineDials[n] : v;
    if (!dragging && typeof shown === 'number') el.querySelector('input[type=range]').value = shown;
    el.querySelector('.val').textContent = auto ? (typeof shown === 'number' ? '~' + shown.toFixed(2) : 'auto') : v.toFixed(2);
  });

  // palette
  const sw = $('#swatches');
  const album = state.album_palette;
  sw.innerHTML = PALETTES.filter((p) => !p.dynamic || (album && album.length)).map((p) => {
    const colors = p.dynamic ? album : p.colors;
    const bars = colors ? '<div class="bars" style="background:none">' + colors.map((x) => '<i style="background:' + esc(x) + '"></i>').join('') + '</div>' : '<div class="bars"></div>';
    return '<button class="swatch' + (c.palette.name === p.name ? ' on' : '') + '" data-pal="' + p.name + '">' + bars + esc(p.label) + '</button>';
  }).join('');
  if (!dragging) { $('#amount').value = c.palette.amount; $('#amount-out').textContent = Math.round(c.palette.amount * 100) + '%'; }
  if (c.palette.name === 'custom' && c.palette.colors) c.palette.colors.slice(0, 3).forEach((x, i) => { $('#c' + i).value = x; });

  // source + player
  const hasToken = state.ma.status !== 'no_token';
  document.querySelectorAll('#source-seg button').forEach((b) => {
    b.classList.toggle('on', b.dataset.mode === state.source);
    b.disabled = b.dataset.mode === 'live' && !hasToken;
  });
  $('#source-name').textContent = state.source === 'live' ? 'Live' : 'Demo';
  const maText = { no_token: 'No Music Assistant token.', connecting: 'Connecting to Music Assistant.', connected: 'Connected to Music Assistant ' + esc(state.ma.version || '') + '.',
    unreachable: 'Music Assistant is unreachable.', auth_failed: 'Music Assistant rejected the token.', error: 'Music Assistant error.' }[state.ma.status] || state.ma.status;
  $('#source-hint').innerHTML = maText + (state.ma.clock_rtt_ms != null ? ' Clock offset <b>' + state.ma.clock_offset_ms + ' ms</b> (rtt ' + state.ma.clock_rtt_ms + ' ms).' : '');
  const sel = $('#player');
  const opts = '<option value="">Auto (follow what is playing)</option>' + (state.players || []).map((p) =>
    '<option value="' + esc(p.id) + '">' + esc(p.name) + (p.state === 'playing' ? ' (playing)' : p.state === 'paused' ? ' (paused)' : '') + '</option>').join('');
  if (sel.dataset.html !== opts) { sel.innerHTML = opts; sel.dataset.html = opts; }
  if (document.activeElement !== sel) sel.value = c.player_pick || '';
  sel.disabled = !(state.players || []).length;
  const following = (state.players || []).find((p) => p.id === state.player_id);
  $('#player-hint').textContent = following ? 'Following ' + following.name + '.' : (hasToken ? 'No player with a queue yet.' : 'Players appear once a token is configured.');
  const e = state.engine;
  $('#engine-hint').innerHTML = (e.kind === 'fake' ? '<b>Test-pattern engine</b>' : '<b>Render engine</b>') + ' at ' + e.width + '×' + e.height + ', ' + e.fps + ' fps' +
    (e.fallback_reason ? '. ' + esc(e.fallback_reason) + ' <button class="link" id="retry-real">retry</button>' : '') + '.';
  const retry = $('#retry-real');
  if (retry) retry.onclick = () => send({ type: 'engine', kind: 'real' });

  renderNow();
  renderNotices();
  renderStats();
  if (!state.engine.running) setVeil('Engine starting');
}

function fmtMs(v) { v = Math.round(v); return (v > 0 ? '+' : '') + v + ' ms'; }

function renderNow() {
  if (!state) return;
  const t = state.track;
  const title = $('#now-title');
  const sub = $('#now-sub');
  const chips = [];
  if (state.source === 'demo') {
    title.textContent = 'Demo song';
    chips.push('<span>Built-in demo, original text</span>');
  } else if (t) {
    title.textContent = t.title || 'Unknown title';
    chips.push('<span>' + esc([t.artist, t.album].filter(Boolean).join(' · ')) + '</span>');
    if (!state.playing) chips.push('<span class="chip"><span class="dot"></span>Paused</span>');
  } else {
    title.textContent = 'Nothing playing';
    chips.push('<span>' + (state.ma.status === 'connected' ? 'Start something in Music Assistant' : esc(state.ma.status.replace('_', ' '))) + '</span>');
  }
  const ly = Object.assign({}, state.lyrics);
  // In demo mode the tier comes from the engine. The state message is only sent on changes and
  // can carry the tier from before a switch to Demo, so prefer the engine's once-a-second stats.
  const es = lastStats && lastStats.engine;
  if (state.source === 'demo' && es && es.source === 'demo' && es.tier) ly.tier = es.tier;
  const tierText = ly.state === 'searching' ? 'Finding lyrics' : { word: 'Word-timed lyrics', line: 'Line-timed lyrics', none: 'No lyrics' }[ly.tier] || null;
  if (tierText && (state.source === 'demo' ? ly.tier : true)) chips.push('<span class="chip ' + (ly.tier === 'word' ? 'ok' : ly.tier === 'line' ? '' : 'warn') + '"><span class="dot"></span>' + tierText + '</span>');
  const a = state.audio || {};
  if (a.mode) chips.push('<span class="chip ' + (a.mode === 'live' ? 'ok' : a.mode === 'synthetic' ? 'warn' : '') + '" title="' + esc(a.hint || '') + '"><span class="dot"></span>' + esc(a.label) + '</span>');
  sub.innerHTML = chips.join('');
}

function renderNotices() {
  const items = [];
  if (state.ma.help) items.push({ id: 'token', html: '<b>Demo mode.</b> ' + esc(state.ma.help).replace('config/ma_token', '<code>config/ma_token</code>') });
  else if (state.ma.status === 'auth_failed') items.push({ id: 'auth', html: '<b>Music Assistant rejected the token</b> in <code>config/ma_token</code>. Create a new long-lived token and restart the portal.' });
  else if (state.ma.status === 'unreachable') items.push({ id: 'unreach', html: '<b>Music Assistant is unreachable.</b> ' + esc(state.ma.error || '') });
  if (state.source === 'live' && state.audio && state.audio.mode === 'synthetic' && state.audio.hint) items.push({ id: 'audio:' + state.audio.hint.slice(0, 24), html: esc(state.audio.hint) });
  if (state.engine.kind === 'fake' && state.engine.requested === 'real') items.push({ id: 'fake', html: '<b>Showing a test pattern.</b> ' + esc(state.engine.fallback_reason || 'The render engine is not running.') });
  const box = $('#notices');
  const html = items.filter((n) => !dismissed.has(n.id)).map((n) => '<div class="notice"><div>' + n.html + '</div><button data-dismiss="' + esc(n.id) + '">OK</button></div>').join('');
  if (box.dataset.html !== html) { box.innerHTML = html; box.dataset.html = html; }
}

function renderStats() {
  const el = $('#stats');
  const s = lastStats || {};
  const eng = s.engine || {};
  const relay = s.relay || (state && state.engine) || {};
  const lines = [];
  const err = syncStat.err;
  lines.push('<b>' + (eng.fps != null ? Number(eng.fps).toFixed(1) : '--') + '</b> fps   ' + (eng.frame_ms != null ? Number(eng.frame_ms).toFixed(1) : '--') + ' ms/frame');
  lines.push('sync <b>' + (err == null ? '--' : (err >= 0 ? '+' : '') + (err * 1000).toFixed(0)) + '</b> ms (' + syncStat.method + ')  rate ' + syncStat.rate.toFixed(3));
  lines.push('buffer ' + (syncStat.ahead * 1000).toFixed(0) + ' ms   clock rtt ' + (clock.rtt == null ? '--' : (clock.rtt * 1000).toFixed(1)) + ' ms');
  lines.push((relay.bitrate_mbps != null ? relay.bitrate_mbps + ' Mbps  ' : '') + (relay.kind === 'fake' ? 'test pattern' : 'engine') + (eng.preset_a ? '  ' + esc(String(eng.preset_a).slice(0, 28)) : ''));
  el.innerHTML = lines.join('\n');
}
setInterval(renderStats, 500);

// ---------------------------------------------------------------- interactions
function togglePane(name) {
  openPane = openPane === name ? null : name;
  $('#panel').hidden = !openPane;
  document.querySelectorAll('.pane').forEach((p) => p.classList.toggle('show', p.dataset.pane === openPane));
  document.querySelectorAll('#bar [data-open]').forEach((b) => b.classList.toggle('on', b.dataset.open === openPane));
}

function colorsEqual(a, b) {
  if (!a || !b || a.length !== b.length) return false;
  return a.every((c, i) => String(c).toLowerCase() === String(b[i]).toLowerCase());
}
function catalogue() {
  if (!state) return [];
  if (state.presets && state.presets.length) return state.presets;
  return (state.looks || []).map((l) => ({
    id: l.id,
    name: l.name,
    description: l.description || '',
    universal: !!l.universal,
    flash: l.flash || '',
    overlays: Array.isArray(l.overlays) && l.overlays.length ? l.overlays : ['lyrics', 'icon', 'none', 'auto'],
    geometric: !!l.geometric,
  }));
}
function currentSettings() {
  if (!state) return { preset: 'auto', overlay: 'auto', no_lyrics_icon: true, colors: [], brightness: 0.5 };
  const c = state.control;
  const s = c.settings;
  if (s && s.preset) {
    return {
      preset: s.preset,
      overlay: normOverlay(s.overlay),
      no_lyrics_icon: s.no_lyrics_icon !== false,
      colors: Array.isArray(s.colors) ? s.colors.slice() : [],
      brightness: typeof s.brightness === 'number' ? s.brightness : 0.5,
    };
  }
  const mode = overlayOf(c).mode;
  const cols = c.palette && Array.isArray(c.palette.colors) ? c.palette.colors.slice(0, 4) : [];
  return {
    preset: c.look || 'auto',
    overlay: settingOfMode(mode),
    no_lyrics_icon: true,
    colors: cols,
    brightness: 0.5,
  };
}
// settings overlay ids ("auto" | "lyrics" | "icon" | "none") and the engine's modes ("auto" | "lyrics" | "icons" | "off")
function normOverlay(o) { return o === 'auto' || o === 'icon' || o === 'none' ? o : 'lyrics'; }
function modeOfSetting(o) { return { auto: 'auto', icon: 'icons', none: 'off' }[o] || 'lyrics'; }
function settingOfMode(m) { return { auto: 'auto', icons: 'icon', off: 'none' }[m] || 'lyrics'; }
function supportedOf(entry) {
  return (entry && Array.isArray(entry.overlays) && entry.overlays.length) ? entry.overlays : ['lyrics', 'icon', 'none', 'auto'];
}
function brightnessLabel(b) {
  return Math.abs(b - 0.5) < 0.005 ? 'as designed' : Number(b).toFixed(2);
}
function presetBadges(p) {
  const bits = [];
  if (p.universal) bits.push(['universal', '']);
  if (p.flash === 'medium' || p.flash === 'high') bits.push([p.flash, 'Flash']);
  if (p.geometric) bits.push(['geometric', '']);
  (p.overlays || []).filter((o) => o !== 'auto').forEach((o) => bits.push([o === 'icon' ? 'icon' : o === 'none' ? 'none' : 'lyrics', '']));
  return bits.map(([text, title]) => '<span class="badge"' + (title ? ' title="' + esc(title) + '"' : '') + '>' + esc(text) + '</span>').join('');
}
function autoReason() {
  const eng = lastStats && lastStats.engine && lastStats.engine.auto;
  if (eng && eng.reason) return String(eng.reason);
  return (state && state.auto && state.auto.reason) ? String(state.auto.reason) : '';
}
function renderPresets(cat, settings, picked) {
  const wrap = $('#presets');
  if (!wrap) return;
  const sig = cat.map((p) => [p.id, p.name, p.description, p.flash, p.universal ? 1 : 0, p.geometric ? 1 : 0, (p.overlays || []).join(',')].join('\n')).join('\n');
  if (wrap.dataset.sig !== sig) {
    wrap.dataset.sig = sig;
    wrap.innerHTML = cat.map((p) =>
      '<button type="button" class="preset' + (p.id === 'auto' ? ' wide' : '') + '" data-preset="' + esc(p.id) + '" title="' + esc(p.description || p.name) + '">' +
      '<span class="pn">' + esc(p.name) + '</span><span class="badges">' + presetBadges(p) + '</span>' +
      '<span class="pd">' + esc(p.description || '') + '</span></button>').join('') ||
      '<div class="hint">Waiting for the engine to list its presets.</div>';
  }
  wrap.querySelectorAll('.preset').forEach((el) => {
    el.classList.toggle('on', el.dataset.preset === settings.preset);
    el.classList.toggle('picked', !!picked && el.dataset.preset === picked.id);
  });
  if (wrap.dataset.sel !== settings.preset) {
    wrap.dataset.sel = settings.preset;
    const on = wrap.querySelector('.preset.on');
    if (on) on.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }
}
function renderSimple(cat, settings) {
  const entry = cat.find((p) => p.id === settings.preset);
  const sup = supportedOf(entry);
  document.querySelectorAll('#preset-overlay button').forEach((b) => {
    b.disabled = !sup.includes(b.dataset.simpleOverlay);
    b.classList.toggle('on', b.dataset.simpleOverlay === settings.overlay);
  });
  const nl = $('#no-lyrics-row');
  if (nl) nl.hidden = settings.overlay !== 'auto';
  const nlBox = $('#no-lyrics-icon');
  if (nlBox) nlBox.checked = settings.no_lyrics_icon !== false;
  const box = $('#palettes');
  if (box && !box.childElementCount) {
    box.innerHTML = '<button type="button" class="swatch own" data-ready="own"><div class="bars own-bars"></div><span class="pal-name">Preset\'s own colours</span></button>' +
      READY.map((p) => '<button type="button" class="swatch" data-ready="' + p.id + '"><div class="bars">' +
        p.colors.map((c) => '<i style="background:' + esc(c) + '"></i>').join('') +
        '</div><span class="pal-name">' + esc(p.name) + '</span></button>').join('');
  }
  const match = settings.colors.length ? (READY.find((p) => colorsEqual(p.colors, settings.colors)) || {}).id : 'own';
  if (box) box.querySelectorAll('[data-ready]').forEach((b) => b.classList.toggle('on', b.dataset.ready === (match || '')));
  renderSwatches(settings.colors);
  const hint = $('#color-hint');
  if (hint) hint.hidden = settings.colors.length > 0;
  if (!dragging) {
    const slider = $('#brightness');
    if (slider) slider.value = settings.brightness;
  }
  const out = $('#brightness-out');
  if (out) out.textContent = brightnessLabel(settings.brightness);
}
function renderSwatches(colors) {
  const row = $('#color-swatches');
  if (!row) return;
  const active = document.activeElement;
  if (active && row.contains(active)) return;
  const applied = colors.length > 0;
  const sig = (applied ? 'on:' : 'idle:') + colors.join(',');
  if (row.dataset.sig === sig) return;
  row.dataset.sig = sig;
  row.classList.toggle('idle', !applied);
  const shown = applied ? colors : IDLE_SWATCHES;
  let html = shown.map((c, i) => {
    const remove = applied ? '<button type="button" class="x" data-remove="' + i + '" aria-label="Remove colour ' + (i + 1) + '">×</button>' : '';
    return '<span class="swatch-edit"><input type="color" value="' + esc(c) + '" aria-label="Colour ' + (i + 1) + '">' + remove + '</span>';
  }).join('');
  if (applied && shown.length < 4) html += '<button type="button" class="pill" id="add-color">Add</button>';
  row.innerHTML = html;
}
function applySettingsStatus(msg) {
  if (!state) return;
  const cur = state.control.settings || currentSettings();
  const brightness = dragging && cur ? cur.brightness : msg.brightness;
  state.control.settings = {
    preset: msg.preset || cur.preset || 'auto',
    overlay: normOverlay(msg.overlay),
    no_lyrics_icon: typeof msg.no_lyrics_icon === 'boolean' ? msg.no_lyrics_icon : cur.no_lyrics_icon !== false,
    colors: Array.isArray(msg.colors) ? msg.colors.slice() : (cur.colors || []).slice(),
    brightness: typeof brightness === 'number' ? brightness : 0.5,
  };
  if (msg.preset) state.control.look = msg.look || msg.preset;
  const mode = modeOfSetting(state.control.settings.overlay);
  overlayOf(state.control).mode = mode;
  state.control.lyrics = mode === 'lyrics' || mode === 'auto';
  if (Array.isArray(msg.colors)) {
    state.control.palette = Object.assign({}, state.control.palette || { amount: 0.6 }, {
      name: msg.colors.length ? 'custom' : 'auto',
      colors: msg.colors.length ? msg.colors.slice() : null,
    });
  }
  render();
}
function setSettings(patch) {
  if (!state) return;
  const cur = currentSettings();
  const next = {
    preset: patch.preset !== undefined ? patch.preset : cur.preset,
    overlay: patch.overlay !== undefined ? patch.overlay : cur.overlay,
    no_lyrics_icon: patch.no_lyrics_icon !== undefined ? patch.no_lyrics_icon : cur.no_lyrics_icon,
    colors: patch.colors !== undefined ? patch.colors.slice() : cur.colors.slice(),
    brightness: patch.brightness !== undefined ? patch.brightness : cur.brightness,
  };
  state.control.settings = next;
  state.control.look = next.preset;
  const ov = overlayOf(state.control);
  ov.mode = modeOfSetting(next.overlay);
  state.control.lyrics = ov.mode === 'lyrics' || ov.mode === 'auto';
  if (patch.colors !== undefined) {
    state.control.palette = Object.assign({}, state.control.palette || { amount: 0.6 }, {
      name: next.colors.length ? 'custom' : 'auto',
      colors: next.colors.length ? next.colors.slice() : null,
    });
  }
  render();
  send({ type: 'settings', preset: next.preset, overlay: next.overlay, no_lyrics_icon: next.no_lyrics_icon, colors: next.colors, brightness: next.brightness });
}
function choosePreset(id) {
  const entry = catalogue().find((p) => p.id === id);
  const s = currentSettings();
  const sup = supportedOf(entry);
  const overlay = sup.includes(s.overlay) ? s.overlay : (sup.includes('none') ? 'none' : sup[0]);
  setSettings(overlay === s.overlay ? { preset: id } : { preset: id, overlay });
}
function stepPreset(dir) {
  const cat = catalogue();
  if (!cat.length) return;
  let i = cat.findIndex((p) => p.id === currentSettings().preset);
  if (i < 0) i = 0;
  choosePreset(cat[(i + dir + cat.length) % cat.length].id);
}
function cyclePalette() {
  const colors = currentSettings().colors;
  const all = [{ colors: [] }].concat(READY);
  let i = all.findIndex((p) => colorsEqual(p.colors, colors));
  if (i < 0) i = -1;
  const next = all[(i + 1) % all.length];
  setSettings({ colors: next.colors.slice() });
}
function stepBrightness(dir) {
  const b = Math.max(0, Math.min(1, Math.round((currentSettings().brightness + dir * 0.05) * 100) / 100));
  setSettings({ brightness: b });
}
function setLook(id) { choosePreset(id); }
function overlayOf(c) {
  if (!c.overlay) c.overlay = { mode: c.lyrics ? 'lyrics' : 'off', icon: null, count: 1, distort: 0.35, corner: 'flood', color: 'random' };
  return c.overlay;
}
function setOverlay(patch) {
  if (!state) return;
  const ov = Object.assign(overlayOf(state.control), patch);
  state.control.lyrics = ov.mode === 'lyrics' || ov.mode === 'auto';
  if (patch.mode) {
    const mapped = settingOfMode(patch.mode);
    if (!state.control.settings) state.control.settings = currentSettings();
    state.control.settings.overlay = mapped;
  }
  render();
  send(Object.assign({ type: 'set_overlay' }, patch));
}
function toggleLyrics() {
  if (!state) return;
  const s = currentSettings();
  const sup = supportedOf(catalogue().find((p) => p.id === s.preset));
  if (s.overlay === 'lyrics' || s.overlay === 'auto') setSettings({ overlay: sup.includes('none') ? 'none' : (sup.includes('icon') ? 'icon' : s.overlay) });
  else if (sup.includes('lyrics')) setSettings({ overlay: 'lyrics' });
}
function cycleOverlay() {
  if (!state) return;
  const s = currentSettings();
  const order = ['auto', 'lyrics', 'icon', 'none'].filter((m) => supportedOf(catalogue().find((p) => p.id === s.preset)).includes(m));
  if (!order.length) return;
  const i = order.indexOf(s.overlay);
  setSettings({ overlay: order[(i < 0 ? 0 : i + 1) % order.length] });
}
// steers an icon into a corner within a few seconds, to show the corner effect
function cornerTest() { if (state && overlayOf(state.control).mode === 'icons') send({ type: 'icon_test', what: 'corner' }); }
function nextPreset() { send({ type: 'next_preset' }); }
function toggleFullscreen() {
  const d = document;
  const el = d.documentElement;
  if (d.fullscreenElement || d.webkitFullscreenElement) (d.exitFullscreen || d.webkitExitFullscreen).call(d);
  else (el.requestFullscreen || el.webkitRequestFullscreen).call(el);
}

document.addEventListener('click', (ev) => {
  const t = ev.target.closest('button');
  if (!t) {
    if (openPane && !ev.target.closest('#panel') && !ev.target.closest('#bar')) togglePane(openPane);
    return;
  }
  if (t.dataset.open) togglePane(t.dataset.open);
  else if (t.dataset.preset) choosePreset(t.dataset.preset);
  else if (t.dataset.simpleOverlay) { if (!t.disabled) setSettings({ overlay: t.dataset.simpleOverlay }); }
  else if (t.dataset.ready) {
    if (t.dataset.ready === 'own') setSettings({ colors: [] });
    else { const p = READY.find((x) => x.id === t.dataset.ready); if (p) setSettings({ colors: p.colors.slice() }); }
  } else if (t.dataset.remove != null) {
    const colors = currentSettings().colors.slice();
    colors.splice(parseInt(t.dataset.remove, 10), 1);
    setSettings({ colors });
  } else if (t.id === 'add-color') {
    const colors = currentSettings().colors.slice();
    if (colors.length < 4) { colors.push('#ffffff'); setSettings({ colors }); }
  } else if (t.dataset.look) setLook(t.dataset.look);
  else if (t.dataset.pal) {
    const p = PALETTES.find((x) => x.name === t.dataset.pal);
    send({ type: 'set_palette', name: p.name, colors: p.colors, amount: parseFloat($('#amount').value) });
  } else if (t.dataset.mode) send({ type: 'set_source', mode: t.dataset.mode });
  else if (t.dataset.dismiss) { dismissed.add(t.dataset.dismiss); renderNotices(); }
  else if (t.dataset.overlay) setOverlay({ mode: t.dataset.overlay });
  else if (t.id === 'btn-lyrics') cycleOverlay();
  else if (t.id === 'icon-corner-test') cornerTest();
  else if (t.id === 'btn-next') nextPreset();
  else if (t.id === 'btn-full') toggleFullscreen();
  else if (t.id === 'custom-apply') send({ type: 'set_palette', name: 'custom', colors: [$('#c0').value, $('#c1').value, $('#c2').value], amount: parseFloat($('#amount').value) });
  else if (t.id === 'dials-auto') { const values = {}; (state.dial_names || []).forEach((n) => { values[n] = null; }); send({ type: 'set_dials', values }); }
});

document.addEventListener('pointerdown', (ev) => { if (ev.target.matches('input[type=range]')) dragging = true; });
document.addEventListener('pointerup', () => { dragging = false; });

$('#icon').addEventListener('change', (ev) => setOverlay({ icon: ev.target.value }));
$('#icon-color').addEventListener('change', (ev) => setOverlay({ color: ev.target.value }));
$('#icon-corner').addEventListener('change', (ev) => setOverlay({ corner: ev.target.value }));
$('#icon-count').addEventListener('input', (ev) => { const count = parseInt(ev.target.value, 10); $('#icon-count-out').textContent = count; setOverlay({ count }); });
$('#icon-distort').addEventListener('input', (ev) => { const distort = parseFloat(ev.target.value); $('#icon-distort-out').textContent = Math.round(distort * 100) + '%'; setOverlay({ distort }); });
$('#no-lyrics-icon').addEventListener('change', (ev) => setSettings({ no_lyrics_icon: ev.target.checked }));
$('#calm-toggle').addEventListener('change', (ev) => { if (state) state.control.calm = ev.target.checked; send({ type: 'set_calm', enabled: ev.target.checked }); });
$('#offset').addEventListener('input', (ev) => {
  const ms = parseFloat(ev.target.value);
  $('#offset-out').textContent = fmtMs(ms);
  store.set('viz.offset_ms', ms);
  send({ type: 'set_offset', ms });
});
$('#offset').addEventListener('dblclick', (ev) => { ev.target.value = 0; ev.target.dispatchEvent(new Event('input')); });
$('#amount').addEventListener('input', (ev) => {
  const amount = parseFloat(ev.target.value);
  $('#amount-out').textContent = Math.round(amount * 100) + '%';
  if (state) send({ type: 'set_palette', name: state.control.palette.name, colors: state.control.palette.colors, amount });
});
$('#dials').addEventListener('input', (ev) => {
  const row = ev.target.closest('.dial');
  if (!row) return;
  const name = row.dataset.dial;
  const range = row.querySelector('input[type=range]');
  const auto = row.querySelector('input[type=checkbox]');
  if (ev.target === range) auto.checked = false;
  const value = auto.checked ? null : parseFloat(range.value);
  row.classList.toggle('auto', auto.checked);
  row.querySelector('.val').textContent = value === null ? 'auto' : value.toFixed(2);
  send({ type: 'set_dials', values: { [name]: value } });
});
$('#player').addEventListener('change', (ev) => send({ type: 'set_player', id: ev.target.value || null }));
const qualitySeg = $('#quality-seg');
if (qualitySeg) qualitySeg.addEventListener('click', (ev) => {
  const button = ev.target.closest('button');
  if (button && button.dataset.quality) setQuality(button.dataset.quality);
});
$('#brightness').addEventListener('input', (ev) => {
  const brightness = parseFloat(ev.target.value);
  $('#brightness-out').textContent = brightnessLabel(brightness);
  setSettings({ brightness });
});
$('#color-swatches').addEventListener('input', (ev) => {
  if (ev.target.type !== 'color') return;
  const colors = [...$('#color-swatches').querySelectorAll('input[type=color]')].map((el) => el.value);
  setSettings({ colors });
});

document.addEventListener('keydown', (ev) => {
  if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
  const tag = (ev.target.tagName || '').toLowerCase();
  if (tag === 'select' || (tag === 'input' && ev.target.type !== 'range' && ev.target.type !== 'checkbox')) return;
  const k = ev.key;
  if (k === 'f' || k === 'F') toggleFullscreen();
  else if (k === 'l' || k === 'L') toggleLyrics();
  else if (k === 'i' || k === 'I') cycleOverlay();
  else if (k === 'c' || k === 'C') cornerTest();
  else if (k === 'p' || k === 'P') cyclePalette();
  else if (k === ' ') { ev.preventDefault(); nextPreset(); }
  else if (k === '[') { ev.preventDefault(); stepPreset(-1); }
  else if (k === ']') { ev.preventDefault(); stepPreset(1); }
  else if (k === '+' || k === '=') { ev.preventDefault(); stepBrightness(1); }
  else if (k === '-' || k === '_') { ev.preventDefault(); stepBrightness(-1); }
  else if (k === '0' || k === 'a' || k === 'A') { if (catalogue().some((p) => p.id === 'auto')) choosePreset('auto'); }
  else if (k >= '1' && k <= '8') { const preset = catalogue().filter((p) => p.id !== 'auto')[parseInt(k, 10) - 1]; if (preset) choosePreset(preset.id); }
  else if (k === 's' || k === 'S') { ev.preventDefault(); togglePerf(); }
  else if (k === 'Escape' && openPane) togglePane(openPane);
  else return;
  wake();
});

// auto-hide: the chrome goes away when the pointer rests, unless it rests on the chrome
let idleTimer = null;
let overChrome = false;
function wake() {
  document.body.classList.remove('idle');
  clearTimeout(idleTimer);
  idleTimer = setTimeout(() => {
    if (overChrome || dragging || (document.activeElement && document.activeElement.tagName === 'SELECT')) { wake(); return; }
    document.body.classList.add('idle');
  }, openPane ? 8000 : 3000);
}
['pointermove', 'pointerdown', 'touchstart', 'wheel'].forEach((name) => document.addEventListener(name, wake, { passive: true }));
document.querySelectorAll('#bar, #panel, #notices').forEach((el) => {
  el.addEventListener('pointerenter', () => { overChrome = true; });
  el.addEventListener('pointerleave', () => { overChrome = false; });
});
video.addEventListener('dblclick', toggleFullscreen);

// test and debugging hook
window.viz = {
  get state() { return state; },
  status() {
    const b = video.buffered;
    return {
      currentTime: video.currentTime, readyState: video.readyState, paused: video.paused, muted: video.muted,
      width: video.videoWidth, height: video.videoHeight, rate: video.playbackRate,
      buffered: b.length ? [b.start(0), b.end(b.length - 1)] : null,
      syncErrMs: syncStat.err == null ? null : syncStat.err * 1000, syncMethod: syncStat.method, seeks: syncStat.seeks,
      aheadMs: syncStat.ahead * 1000, clockRttMs: clock.rtt == null ? null : clock.rtt * 1000, clockOffsetMs: clock.offset * 1000,
      epoch: stream.epoch, appended: stream.appended, idle: document.body.classList.contains('idle'),
    };
  },
};

connectControl();
connectVideo();
wake();
})();

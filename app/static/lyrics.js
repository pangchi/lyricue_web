/* Lyricue Web: lyrics screen.
 * Polls /api/state, extrapolates the playback position locally between polls
 * (progress + (now - fetchedAt) while playing) and shows the lyrics as a list that
 * keeps the current line in focus. The list can be swiped / scrolled / arrow-keyed:
 * synced lyrics return to the live line after a few idle seconds; unsynced lyrics
 * carry on at their pace from wherever they were left.
 * No credentials ever reach this script: the session cookie is HttpOnly. */
(function () {
  "use strict";

  const C = window.LyricueCore;
  const body = document.body;
  const CFG = {
    pollPlaying: +body.dataset.pollPlaying || 3000,
    pollIdle: +body.dataset.pollIdle || 10000,
    defaultOffset: +body.dataset.offset || 0,
    idleDimMs: (+body.dataset.idleDim || 0) * 60000,
    defaultResumeS: body.dataset.resume !== undefined && body.dataset.resume !== "" ? +body.dataset.resume : 6,
    defaultPaceS: +body.dataset.pace || 0,
    demo: body.dataset.demo === "1",
    version: body.dataset.version || "",
  };
  const BASE = body.dataset.base || "";        // e.g. "/lyricue" when served under a prefix
  const FOCUS_AT = 0.36;                       // focus line sits at 36% of the lyric area's height
  const $ = (id) => document.getElementById(id);
  const el = {
    title: $("title"), titleT: document.querySelector("#title .t"), artist: $("artist"),
    lyrics: $("lyrics"), msg: $("msg"), msgBig: $("msg-big"), msgSmall: $("msg-small"),
    msgRetry: $("msg-retry"), footRetry: $("foot-retry"),
    verBtn: $("ver-btn"), verSheet: $("ver-sheet"), verList: $("ver-list"), verNote: $("ver-note"),
    verClose: $("ver-close"),
    viewport: $("viewport"), lines: $("lines"), pill: $("live-pill"), pillText: $("live-pill-text"),
    srNow: $("sr-now"),
    bar: $("bar"), fill: $("bar-fill"), icon: $("status-icon"), status: $("status-text"), time: $("time"),
  };
  const reduceMotion = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;

  // per-browser settings (setup page), not secret
  function stored(key, fallback) {
    try {
      const v = localStorage.getItem(key);
      if (v !== null && v !== "" && !isNaN(+v)) return +v;
    } catch (e) { /* storage disabled */ }
    return fallback;
  }
  const offsetMs = () => stored("lyricue.offset", CFG.defaultOffset);
  const resumeMs = () => Math.max(1, stored("lyricue.resume", CFG.defaultResumeS)) * 1000;
  const paceS = () => Math.max(0, stored("lyricue.pace", CFG.defaultPaceS));

  // ---- state ---------------------------------------------------------------
  const S = {
    status: "starting", message: "", track: null,
    progress: 0, playing: false, fetchedAt: 0,
    lyricsKey: "", lyricsKind: "loading", lyricsVid: null, lines: [], times: [],
    ver: { count: 0, selected: null, index: 0, hasAuto: true },     // LRCLIB versions of this track
    netFail: 0, nextPollAt: 0, lyricsRetryAt: 0, lastActive: Date.now(), offset: offsetMs(), resumeMs: resumeMs(), paceS: paceS(),
  };
  // browsing: the user has moved the list away from where it would be
  const B = {
    active: false, focus: 0, last: 0, holding: false,
    plainAnchor: null,          // unsynced lyrics: { line, at } after the user moved them
    lastTap: 0,
  };
  let pollTimer = null, lyricsTimer = null, lyricsTries = 0;

  // ---- polling -------------------------------------------------------------
  function schedule(ms) {
    clearTimeout(pollTimer);
    const delay = Math.max(250, ms);
    S.nextPollAt = performance.now() + delay;      // for the "retrying in N s" countdown
    pollTimer = setTimeout(poll, delay);
  }

  async function poll() {
    let next = CFG.pollIdle;
    try {
      const t0 = performance.now();
      const r = await fetch(BASE + "/api/state", { cache: "no-store", credentials: "same-origin" });
      if (!r.ok) throw new Error("HTTP " + r.status);
      const j = await r.json();
      const t1 = performance.now();
      S.netFail = 0;
      apply(j, t1, (t1 - t0) / 2);
      if (j.status === "playing") next = CFG.pollPlaying;
      else if (j.status === "rate_limited") next = (j.retry_after || 5) * 1000;
      // poll right after the track ends so the next one appears promptly
      if (S.playing && S.track && S.track.duration_ms) {
        const left = S.track.duration_ms - position();
        if (left > 0 && left < next) next = left + 400;
      }
    } catch (e) {
      if (!(e instanceof TypeError) && !/^HTTP /.test(e.message)) console.error(e);   // code bug, not network
      S.netFail++;
      next = Math.min(30000, 2000 * S.netFail);
    }
    schedule(next);
  }

  function apply(j, now, halfRtt) {
    S.status = j.status;
    S.message = j.message || "";
    S.signinDays = typeof j.signin_days_left === "number" ? j.signin_days_left : null;
    if (j.status === "playing" || j.status === "paused") {
      const changed = !S.track || S.track.key !== j.track.key;
      S.track = j.track;
      // the snapshot is (age + half the round trip) old when it arrives
      S.progress = j.progress_ms + (j.is_playing ? (j.age_ms || 0) + halfRtt : 0);
      S.playing = !!j.is_playing;
      S.fetchedAt = now;
      S.lastActive = Date.now();
      if (changed) { S.lines = []; S.times = []; S.lyricsKey = ""; resetBrowse(); }
      handleLyrics(j.lyrics);
    } else if (j.status === "idle" || j.status === "signed_out" || j.status === "no_client") {
      S.track = null; S.playing = false;
    } else if (S.track) {
      // error / rate limited with a track on screen: freeze at the extrapolated position
      S.progress = position(); S.fetchedAt = performance.now();
    }
  }

  function handleLyrics(info) {
    if (!info) return;
    S.lyricsRetryAt = info.kind === "error" && info.retry_in ? performance.now() + info.retry_in * 1000 : 0;
    const vid = info.versions ? (info.vid ?? null) : null;
    const selected = info.selected ?? null;
    S.ver = { count: info.versions || 0, selected, index: info.vindex || 0,
              hasAuto: !(selected === null && vid === null) };
    const sameKey = info.key === S.lyricsKey;
    const sameVid = vid === S.lyricsVid;          // another screen may have picked a version
    if (sameKey && S.lyricsKind === info.kind && sameVid) return;
    if (info.kind === "synced" || info.kind === "plain" || info.kind === "loading") {
      if (!sameKey || !sameVid || S.lyricsKind === "loading" || S.lyricsKind === "error") {
        S.lyricsKey = info.key; S.lyricsKind = "loading"; lyricsTries = 0;
        fetchLyrics(info.key);
      }
    } else {
      S.lyricsKey = info.key; S.lyricsKind = info.kind; S.lines = []; S.times = []; S.lyricsVid = vid;
    }
  }

  async function fetchLyrics(key) {
    clearTimeout(lyricsTimer);
    try {
      const r = await fetch(BASE + "/api/lyrics?key=" + encodeURIComponent(key), { cache: "no-store" });
      const j = await r.json();
      if (!S.track || S.track.key !== key) return;            // track changed meanwhile
      if (j.kind === "loading" || j.kind === "unknown") {
        if (++lyricsTries < 40) lyricsTimer = setTimeout(() => fetchLyrics(key), 1000);
        return;
      }
      S.lyricsKey = key;
      S.lyricsKind = j.kind;
      S.lyricsVid = j.versions && j.versions.length ? (j.vid ?? null) : null;
      S.lines = (j.lines || []).map((l) => l[1]);
      S.times = (j.lines || []).map((l) => l[0]);
      resetBrowse();
    } catch (e) {
      if (++lyricsTries < 40) lyricsTimer = setTimeout(() => fetchLyrics(key), 2000);
    }
  }

  // ---- position ------------------------------------------------------------
  function position() {
    if (!S.track) return 0;
    let p = S.progress + (S.playing ? performance.now() - S.fetchedAt : 0);
    if (S.track.duration_ms && p > S.track.duration_ms) p = S.track.duration_ms;
    return Math.max(0, p);
  }

  // ---- drawing: header + footer --------------------------------------------
  const drawn = { mode: "", msg: "", key: "", status: "", time: "", bar: -1 };

  function setText(node, s) { if (node.textContent !== s) node.textContent = s; }

  function setTitle(s) {
    el.title.classList.remove("marquee");
    el.titleT.textContent = s;
    el.titleT.removeAttribute("data-dup");
    requestAnimationFrame(() => {
      if (el.titleT.scrollWidth > el.title.clientWidth + 2) {
        const w = el.titleT.scrollWidth;
        el.titleT.setAttribute("data-dup", s);
        el.title.style.setProperty("--marquee-dur", Math.max(8, w / 40) + "s");
        el.title.classList.add("marquee");
      }
    });
  }

  function showMessage(big, small, keepHeader, retry) {
    setRetry(el.msgRetry, retry);
    const sig = big + "|" + small;
    if (drawn.mode !== "msg" || drawn.msg !== sig) {
      if (!keepHeader) { setTitle(""); setText(el.artist, ""); drawn.key = ""; }
      setText(el.msgBig, big); setText(el.msgSmall, small || "");
      el.msg.hidden = false; el.viewport.hidden = true; el.pill.hidden = true;
      drawn.mode = "msg"; drawn.msg = sig; L.sig = "";
      setText(el.srNow, big);
    }
    if (!keepHeader) {
      el.bar.hidden = true;
      setText(el.time, "");
      el.icon.className = "icon";
      setText(el.status, "Lyricue Web v" + CFG.version + "  ·  " + location.host + (CFG.demo ? "  ·  demo" : ""));
    }
  }

  // ---- retrying -------------------------------------------------------------
  function retryPoll() { S.netFail = Math.min(S.netFail, 1); schedule(0); }
  function retryLyrics() {
    const key = S.lyricsKey;
    S.lyricsKind = "loading"; S.lyricsRetryAt = 0; lyricsTries = 0;
    fetch(BASE + "/api/lyrics?retry=1&key=" + encodeURIComponent(key), { cache: "no-store" })
      .finally(() => { if (S.track && S.track.key === key) fetchLyrics(key); });
  }
  function setRetry(btn, fn) {
    btn.hidden = !fn;
    btn.onclick = fn ? (e) => { e.stopPropagation(); fn(); } : null;
  }
  const pollLabel = () => C.retryLabel(S.nextPollAt, performance.now());
  const cap = (t) => t.charAt(0).toUpperCase() + t.slice(1);

  // ---- drawing: the lyric list ---------------------------------------------
  const L = { sig: "", view: null, kind: "", focus: -1, now: -1, ty: 0, centers: [], browsing: false };

  function buildList(kind) {
    L.view = C.displayLines(S.lines, S.times, kind);
    L.kind = kind;
    const frag = document.createDocumentFragment();
    L.view.texts.forEach((t, i) => {
      const d = document.createElement("div");
      d.className = "ln far";
      d.textContent = t;
      d.dataset.i = i;
      if (kind === "synced") d.dataset.t = C.fmt(L.view.times[i]);
      frag.appendChild(d);
    });
    el.lines.replaceChildren(frag);
    el.lines.classList.toggle("plain", kind === "plain");
    el.lines.classList.add("instant");             // no glide when a new song appears
    L.focus = -1; L.now = -1;
    el.msg.hidden = true; el.viewport.hidden = false;
  }

  function measure() {
    L.centers = Array.from(el.lines.children, (n) => n.offsetTop + n.offsetHeight / 2);
  }

  function anchorY() { return el.viewport.clientHeight * FOCUS_AT; }

  function tyFor(i) {
    measure();
    return anchorY() - (L.centers[i] !== undefined ? L.centers[i] : 0);
  }

  function setTy(ty) {
    L.ty = ty;
    el.lines.style.transform = "translate3d(0," + ty.toFixed(1) + "px,0)";
  }

  /** Style lines by distance from the focus line; mark the live line while browsing. */
  function setFocus(focus, nowLine, browsing, advanced) {
    const kids = el.lines.children;
    if (focus !== L.focus || browsing !== L.browsing) {
      for (let i = 0; i < kids.length; i++) {
        const d = Math.abs(i - focus);
        const cls = d === 0 ? "d0" : d === 1 ? "d1" : d === 2 ? "d2" : "far";
        const n = kids[i];
        if (!n.classList.contains(cls)) {
          n.classList.remove("d0", "d1", "d2", "far");
          n.classList.add(cls);
        }
      }
      if (advanced && !browsing && L.kind === "synced" && !reduceMotion && kids[focus]) {
        const n = kids[focus];
        n.classList.remove("fade"); void n.offsetWidth; n.classList.add("fade");
      }
      if (kids[focus]) setText(el.srNow, kids[focus].textContent);
    }
    if (nowLine !== L.now || browsing !== L.browsing) {
      if (kids[L.now]) kids[L.now].classList.remove("now");
      if (browsing && L.kind === "synced" && kids[nowLine]) kids[nowLine].classList.add("now");
      L.now = nowLine;
    }
    if (focus !== L.focus || browsing !== L.browsing) {
      L.focus = focus;
      L.browsing = browsing;
      el.viewport.classList.toggle("browsing", browsing);
      if (!B.holding) setTy(tyFor(focus));
    }
    if (el.lines.classList.contains("instant")) {
      requestAnimationFrame(() => requestAnimationFrame(() => el.lines.classList.remove("instant")));
    }
  }

  /** Where the list would be without the user: the live synced line, or the paced plain line. */
  function naturalLine(pos) {
    if (L.kind === "synced") return C.syncedIndex(L.view, pos + S.offset);
    const dur = (S.track && S.track.duration_ms) || 0;
    return C.plainIndex(L.view.texts.length, dur, pos, S.paceS, B.plainAnchor);
  }

  // ---- browsing ------------------------------------------------------------
  function resetBrowse() {
    B.active = false; B.holding = false; B.plainAnchor = null;
    L.sig = "";                                   // rebuild the list on the next frame
  }

  function browseTo(i) {
    if (!L.view || !L.view.texts.length) return;
    B.active = true;
    B.last = performance.now();
    B.focus = Math.max(0, Math.min(L.view.texts.length - 1, i));
    L.focus = -1;                                 // force restyle + move
  }

  function backToLive(resetPlain) {
    if (!B.active && !resetPlain) return;
    if (L.kind === "plain") {
      // unsynced: carry on at the chosen pace from where the user left the list
      B.plainAnchor = resetPlain ? null : (B.active ? { line: B.focus, at: position() } : B.plainAnchor);
    }
    B.active = false; B.holding = false;
    L.focus = -1;
  }

  // touch / mouse drag
  let drag = null;
  el.viewport.addEventListener("pointerdown", (e) => {
    if (!L.view || e.button > 0) return;
    el.viewport.setPointerCapture(e.pointerId);
    measure();
    drag = { id: e.pointerId, y0: e.clientY, ty0: L.ty, lastY: e.clientY, lastT: e.timeStamp, v: 0, moved: false };
    B.holding = true;
    el.lines.classList.add("dragging");
  });
  el.viewport.addEventListener("pointermove", (e) => {
    if (!drag || e.pointerId !== drag.id) return;
    const dy = e.clientY - drag.y0;
    if (Math.abs(dy) > 6) drag.moved = true;
    if (!drag.moved) return;
    if (!B.active) { B.active = true; B.focus = L.focus; }
    B.last = performance.now();
    const ay = anchorY();
    const maxTy = ay - L.centers[0], minTy = ay - L.centers[L.centers.length - 1];
    setTy(C.rubberBand(drag.ty0 + dy, minTy, maxTy));
    const dt = Math.max(1, e.timeStamp - drag.lastT);
    drag.v = 0.8 * ((e.clientY - drag.lastY) / dt) + 0.2 * drag.v;
    drag.lastY = e.clientY; drag.lastT = e.timeStamp;
  });
  function endDrag(e) {
    if (!drag || (e && e.pointerId !== drag.id)) return;
    el.lines.classList.remove("dragging");
    const wasDrag = drag.moved;
    const v = e && e.timeStamp - drag.lastT < 80 ? drag.v : 0;   // stopped before lifting: no flick
    drag = null;
    B.holding = false;
    if (wasDrag) {
      browseTo(C.snapIndex(L.centers, anchorY(), L.ty, v));
    } else {
      const t = performance.now();                // double-tap: back to live / song pace
      if (t - B.lastTap < 350) { backToLive(true); B.lastTap = 0; } else B.lastTap = t;
      L.focus = -1;
    }
  }
  el.viewport.addEventListener("pointerup", endDrag);
  el.viewport.addEventListener("pointercancel", endDrag);

  // mouse wheel / trackpad
  let wheelAcc = 0, wheelT = 0;
  el.viewport.addEventListener("wheel", (e) => {
    if (!L.view) return;
    e.preventDefault();
    if (e.timeStamp - wheelT > 250) wheelAcc = 0;
    wheelT = e.timeStamp;
    const r = C.wheelSteps(wheelAcc, e.deltaY, e.deltaMode, 60);
    wheelAcc = r.acc;
    if (r.steps) browseTo((B.active ? B.focus : L.focus) + r.steps);
    else if (B.active) B.last = performance.now();
  }, { passive: false });

  // keyboard
  document.addEventListener("keydown", (e) => {
    if (V.open || e.target.tagName === "INPUT" || e.altKey || e.ctrlKey || e.metaKey || !L.view || el.viewport.hidden) return;
    const cur = B.active ? B.focus : L.focus;
    const step = { ArrowDown: 1, ArrowUp: -1, PageDown: 4, PageUp: -4 }[e.key];
    if (step) { e.preventDefault(); browseTo(cur + step); }
    else if (e.key === "Home") { e.preventDefault(); browseTo(0); }
    else if (e.key === "End") { e.preventDefault(); browseTo(L.view.texts.length - 1); }
    else if ((e.key === "Escape" || e.key === "Enter") && B.active) { e.preventDefault(); backToLive(false); }
  });

  el.pill.addEventListener("click", () => backToLive(false));


  // ---- lyric versions --------------------------------------------------------
  // LRCLIB can hold several entries for one song. The list comes from the Pi (metadata only);
  // a pick is stored on the Pi for that track and every screen follows it.
  const V = { open: false, key: "", busy: false };

  function versionsSwitchable() {
    const v = S.ver;
    return v.count >= 2 || (v.count >= 1 && !v.hasAuto) || v.selected !== null;
  }

  function updateVersionsButton(t) {
    const show = S.lyricsKey === t.key && versionsSwitchable();
    el.verBtn.hidden = !show;
    if (show) {
      const label = C.versionsButton(S.ver.count, S.ver.selected, S.ver.index, S.ver.hasAuto);
      setText(el.verBtn, label);
      el.verBtn.classList.toggle("picked", S.ver.selected !== null);
      el.verBtn.setAttribute("aria-label", "Lyrics versions: " + label);
    }
    if (V.open && V.key !== t.key) closeVersions(false);
  }

  function verRow(main, sub, current, onPick) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "ver-row" + (current ? " current" : "");
    if (current) b.setAttribute("aria-current", "true");
    const m = document.createElement("span"); m.className = "ver-main"; m.textContent = main;
    const d = document.createElement("span"); d.className = "ver-sub"; d.textContent = sub;
    const k = document.createElement("span"); k.className = "ver-check"; k.setAttribute("aria-hidden", "true");
    k.textContent = current ? "✓" : "";
    b.append(k, m, d);
    b.addEventListener("click", onPick);
    return b;
  }

  function renderVersions(j) {
    const list = el.verList;
    list.textContent = "";
    const vs = j.versions || [];
    const title = S.track ? S.track.title : "";
    const autoV = vs.find((v) => v.id === j.auto_id);
    const autoSub = autoV ? "Uses " + (vs.indexOf(autoV) + 1) + ": closest length, synced first"
                          : "No entry matched the track\u2019s length (\u00b1 5 s)";
    list.append(verRow("Automatic (best match)", autoSub, j.selected === null, () => chooseVersion(null)));
    vs.forEach((v, i) => {
      const detail = C.versionDetail(v, title);
      const main = (i + 1) + ". " + C.versionLine(v);
      list.append(verRow(main, detail, j.selected !== null && v.id === j.selected, () => chooseVersion(v.id)));
    });
    setText(el.verNote, vs.length ? "From LRCLIB. Your pick is saved on the Pi for this track and used on every screen."
                                   : "LRCLIB has no other entries for this track.");
    const cur = list.querySelector(".current") || list.firstChild;
    if (cur) cur.focus({ preventScroll: true });
    if (cur && cur.scrollIntoView) cur.scrollIntoView({ block: "nearest" });
  }

  async function openVersions() {
    if (!S.track || V.open) return;
    const key = S.track.key;
    V.open = true; V.key = key;
    el.verList.textContent = "";
    setText(el.verNote, "Loading versions…");
    el.verSheet.hidden = false;
    el.verBtn.setAttribute("aria-expanded", "true");
    el.verClose.focus({ preventScroll: true });
    try {
      const r = await fetch(BASE + "/api/lyrics?key=" + encodeURIComponent(key), { cache: "no-store" });
      const j = await r.json();
      if (V.open && V.key === key) renderVersions(j);
    } catch (e) {
      if (V.open && V.key === key) setText(el.verNote, "Can't reach the Pi. Close and try again.");
    }
  }

  function closeVersions(refocus) {
    V.open = false;
    el.verSheet.hidden = true;
    el.verBtn.setAttribute("aria-expanded", "false");
    if (refocus !== false && !el.verBtn.hidden) el.verBtn.focus({ preventScroll: true });
  }

  async function chooseVersion(id) {
    if (V.busy || !S.track) return;
    const key = S.track.key;
    V.busy = true;
    setText(el.verNote, "Switching…");
    try {
      const r = await fetch(BASE + "/api/lyrics/choose", {
        method: "POST", headers: { "Content-Type": "application/json", "X-Lyricue": "1" },
        body: JSON.stringify({ key, id }),
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok || !j.ok) { setText(el.verNote, j.error || "Couldn't switch (HTTP " + r.status + ")"); return; }
      if (S.track && S.track.key === key) {
        S.lyricsKind = "loading"; S.lyricsVid = undefined; lyricsTries = 0;
        S.ver = Object.assign({}, S.ver, { selected: j.selected ?? null });
        resetBrowse();
        fetchLyrics(key);
      }
      closeVersions();
      schedule(300);                 // footer label (version i of n) from the next poll
    } catch (e) {
      setText(el.verNote, "Can't reach the Pi. Try again.");
    } finally {
      V.busy = false;
    }
  }

  el.verBtn.addEventListener("click", (e) => { e.stopPropagation(); V.open ? closeVersions() : openVersions(); });
  el.verClose.addEventListener("click", () => closeVersions());
  el.verSheet.addEventListener("click", (e) => { if (e.target === el.verSheet) closeVersions(); });
  document.addEventListener("keydown", (e) => {
    if (e.target.tagName === "INPUT" || e.altKey || e.ctrlKey || e.metaKey) return;
    if (V.open && e.key === "Escape") { e.preventDefault(); closeVersions(); }
    else if (V.open && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
      e.preventDefault();
      const rows = [...el.verList.querySelectorAll(".ver-row")];
      const i = rows.indexOf(document.activeElement);
      const n = rows[Math.max(0, Math.min(rows.length - 1, i + (e.key === "ArrowDown" ? 1 : -1)))];
      if (n) n.focus();
    }
    else if (e.key.toLowerCase() === "v" && !el.verBtn.hidden) { e.preventDefault(); V.open ? closeVersions() : openVersions(); }
  });

  // ---- frame ---------------------------------------------------------------
  function render() {
    const st = S.status;
    const trackView = S.track && (st === "playing" || st === "paused" ||
                                  ((st === "error" || st === "rate_limited") || S.netFail > 0));

    if (CFG.idleDimMs > 0) {
      const dim = !trackView && st === "idle" && Date.now() - S.lastActive > CFG.idleDimMs;
      body.classList.toggle("dimmed", dim);
    }

    if (!trackView) {
      resetBrowse();
      setRetry(el.footRetry, null);
      el.verBtn.hidden = true;
      if (V.open) closeVersions(false);
      if (S.netFail > 0 && st !== "starting") return showMessage("Can't reach the Pi", cap(pollLabel()), false, retryPoll);
      switch (st) {
        case "starting": return showMessage("Starting…", "");
        case "no_client": return showMessage("Set up Spotify", "Open Setup (⚙) on this device to add your Spotify client ID");
        case "signed_out": return showMessage("Sign in to Spotify", (S.message ? S.message + "\n" : "") + "Open Setup (⚙) on this device to sign in");
        case "idle": return showMessage("Nothing playing", "Start Spotify on any device");
        case "rate_limited": return showMessage("Spotify is busy", (S.message || "Spotify rate limit") + " · " + pollLabel());
        case "error": return showMessage("Spotify error", (S.message ? S.message + " · " : "") + pollLabel(), false, retryPoll);
        default: return showMessage("Nothing playing", "");
      }
    }
    setRetry(el.msgRetry, null);

    // ---- header + footer ----
    const t = S.track;
    if (drawn.key !== t.key) {
      setTitle(t.title || "");
      setText(el.artist, (t.artists || []).join(", "));
      drawn.key = t.key;
    }
    el.bar.hidden = false;
    const pos = position();
    const dur = t.duration_ms || 0;
    const barW = dur ? Math.round((pos / dur) * 1000) / 10 : 0;
    if (barW !== drawn.bar) { el.fill.style.width = barW + "%"; drawn.bar = barW; }
    const tm = C.fmt(pos) + " / " + C.fmt(dur);
    if (tm !== drawn.time) { setText(el.time, tm); drawn.time = tm; }

    const kind = S.lyricsKey === t.key ? S.lyricsKind : "loading";
    let txt;
    let footRetry = null;
    if (S.netFail > 0) { txt = "Can't reach the Pi · " + pollLabel(); footRetry = retryPoll; }
    else if (st === "error") { txt = (S.message || "Spotify error") + " · " + pollLabel(); footRetry = retryPoll; }
    else if (st === "rate_limited") txt = (S.message || "Spotify rate limit") + " · " + pollLabel();
    else if (kind === "error") { txt = "Lyrics lookup failed · " + C.retryLabel(S.lyricsRetryAt, performance.now()); footRetry = retryLyrics; }
    else txt = ({
      loading: "Looking up lyrics…", synced: "Synced lyrics · LRCLIB", plain: "Lyrics not time-synced",
      instrumental: "Instrumental", not_found: "No lyrics found", error: "Lyrics lookup failed",
    })[kind] || "";
    let full = (S.playing ? "" : "Paused · ") + txt;
    if (S.signinDays !== null && S.signinDays <= 7) {
      full += S.signinDays <= 0 ? " · Spotify sign-in expires today: sign in again in Setup"
                                : " · Spotify sign-in expires in " + S.signinDays + " day" + (S.signinDays === 1 ? "" : "s");
    }
    if (full !== drawn.status) { setText(el.status, full); drawn.status = full; }
    setRetry(el.footRetry, footRetry);
    updateVersionsButton(t);
    el.icon.className = "icon " + (S.playing ? "play" : "pause");

    // ---- lyric area ----
    if (!((kind === "synced" || kind === "plain") && S.lines.length)) {
      resetBrowse();
      if (kind === "loading") return showMessage("", "Looking up lyrics…", true);
      if (kind === "instrumental") return showMessage("Instrumental", "", true);
      if (kind === "error") return showMessage("Couldn't load lyrics",
        "LRCLIB didn't answer · " + C.retryLabel(S.lyricsRetryAt, performance.now()), true, retryLyrics);
      return showMessage("No lyrics found", "for this track on LRCLIB", true);
    }
    const sig = t.key + "|" + kind + "|" + S.lines.length + "|" + S.lyricsVid;
    if (L.sig !== sig) { buildList(kind); L.sig = sig; drawn.mode = "list"; drawn.msg = ""; }

    const nowLine = naturalLine(pos);
    if (B.active && !B.holding) {
      const left = C.resumeLeft(B.last, performance.now(), S.resumeMs, B.holding);
      if (left <= 0) backToLive(false);
      else showPill(left);
    }
    if (!B.active) el.pill.hidden = true;
    else if (B.holding) showPill(S.resumeMs);
    const focus = B.active ? B.focus : nowLine;
    const advanced = L.focus >= 0 && focus === L.focus + 1;
    setFocus(focus, nowLine, B.active, advanced);
  }

  function showPill(leftMs) {
    el.pill.hidden = false;
    const label = L.kind === "plain" ? "Continue from here" : "Back to live";
    setText(el.pillText, label + " · " + Math.ceil(leftMs / 1000) + " s");
    el.pill.style.setProperty("--p", (1 - leftMs / S.resumeMs).toFixed(3));
  }

  // ---- demo controls -------------------------------------------------------
  function demo(action, value) {
    fetch(BASE + "/api/demo/" + action, {
      method: "POST", headers: { "Content-Type": "application/json", "X-Lyricue": "1" },
      body: JSON.stringify({ value: value || 0 }),
    }).then(() => schedule(150));
  }
  if (CFG.demo) {
    document.querySelectorAll("button[data-demo]").forEach((b) =>     // not <body data-demo>
      b.addEventListener("click", () => demo(b.dataset.demo)));
    document.addEventListener("keydown", (e) => {
      if (V.open || e.target.tagName === "INPUT") return;
      const k = e.key.toLowerCase();
      if (k === "arrowright") demo("seek", 5000);
      else if (k === "arrowleft") demo("seek", -5000);
      else if (k === " ") { e.preventDefault(); demo("pause"); }
      else if (k === "n") demo("next");
      else if (k === "p") demo("prev");
      else if (k === "s") demo("stop");
    });
  }

  window.addEventListener("storage", () => {
    S.offset = offsetMs(); S.resumeMs = resumeMs(); S.paceS = paceS();
  });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) schedule(0); });
  window.addEventListener("resize", () => {
    if (S.track) setTitle(S.track.title || "");
    L.focus = -1;                                  // re-measure and re-centre
  });

  setInterval(render, 100);
  render();
  poll();
})();

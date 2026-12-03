/* Lyricue Web: lyrics screen.
 * Polls /api/state, extrapolates the playback position locally between polls
 * (progress + (now - fetchedAt) while playing) and shows a 4-line window.
 * No credentials ever reach this script: the session cookie is HttpOnly. */
(function () {
  "use strict";

  const body = document.body;
  const CFG = {
    pollPlaying: +body.dataset.pollPlaying || 3000,
    pollIdle: +body.dataset.pollIdle || 10000,
    defaultOffset: +body.dataset.offset || 0,
    idleDimMs: (+body.dataset.idleDim || 0) * 60000,
    demo: body.dataset.demo === "1",
    version: body.dataset.version || "",
  };
  const BASE = body.dataset.base || "";        // e.g. "/lyricue" when served under a prefix
  const BREAK = "• • •";
  const $ = (id) => document.getElementById(id);
  const el = {
    title: $("title"), titleT: document.querySelector("#title .t"), artist: $("artist"),
    prev: $("l-prev"), cur: $("l-cur"), next1: $("l-next1"), next2: $("l-next2"),
    bar: $("bar"), fill: $("bar-fill"), icon: $("status-icon"), status: $("status-text"),
    time: $("time"), lyrics: $("lyrics"),
  };

  function offsetMs() {
    try {
      const v = localStorage.getItem("lyricue.offset");
      if (v !== null && v !== "" && !isNaN(+v)) return +v;
    } catch (e) { /* storage disabled */ }
    return CFG.defaultOffset;
  }

  // ---- state ---------------------------------------------------------------
  const S = {
    status: "starting", message: "", track: null,
    progress: 0, playing: false, fetchedAt: 0,
    lyricsKey: "", lyricsKind: "loading", lines: [], times: [],
    netFail: 0, lastActive: Date.now(), offset: offsetMs(),
  };
  let pollTimer = null, lyricsTimer = null, lyricsTries = 0;

  // ---- polling -------------------------------------------------------------
  function schedule(ms) {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(poll, Math.max(250, ms));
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
    if (j.status === "playing" || j.status === "paused") {
      const changed = !S.track || S.track.key !== j.track.key;
      S.track = j.track;
      // the snapshot is (age + half the round trip) old when it arrives
      S.progress = j.progress_ms + (j.is_playing ? (j.age_ms || 0) + halfRtt : 0);
      S.playing = !!j.is_playing;
      S.fetchedAt = now;
      S.lastActive = Date.now();
      if (changed) { S.lines = []; S.times = []; S.lyricsKey = ""; }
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
    const sameKey = info.key === S.lyricsKey;
    if (sameKey && S.lyricsKind === info.kind) return;
    if (info.kind === "synced" || info.kind === "plain" || info.kind === "loading") {
      if (!sameKey || S.lyricsKind === "loading" || S.lyricsKind === "error") {
        S.lyricsKey = info.key; S.lyricsKind = "loading"; lyricsTries = 0;
        fetchLyrics(info.key);
      }
    } else {
      S.lyricsKey = info.key; S.lyricsKind = info.kind; S.lines = []; S.times = [];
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
      S.lines = (j.lines || []).map((l) => l[1]);
      S.times = (j.lines || []).map((l) => l[0]);
      drawn.idx = null;
    } catch (e) {
      if (++lyricsTries < 40) lyricsTimer = setTimeout(() => fetchLyrics(key), 2000);
    }
  }

  // ---- position + lyrics math ---------------------------------------------
  function position() {
    if (!S.track) return 0;
    let p = S.progress + (S.playing ? performance.now() - S.fetchedAt : 0);
    if (S.track.duration_ms && p > S.track.duration_ms) p = S.track.duration_ms;
    return Math.max(0, p);
  }

  // last line with start <= ms, or -1 (same as lrc.active_index)
  function activeIndex(times, ms) {
    let lo = 0, hi = times.length;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (times[mid] <= ms) lo = mid + 1; else hi = mid; }
    return lo - 1;
  }

  function fmt(ms) {
    const s = Math.floor(ms / 1000);
    return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
  }

  // ---- drawing -------------------------------------------------------------
  const drawn = { mode: "", msg: "", key: "", idx: null, kind: "", status: "", time: "", bar: -1 };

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

  function lines4(a, b, c, d) {
    setText(el.prev, a || ""); setText(el.cur, b || "");
    setText(el.next1, c || ""); setText(el.next2, d || "");
  }

  function showMessage(big, small) {
    if (drawn.mode !== "msg" || drawn.msg !== big + "|" + small) {
      setTitle(""); setText(el.artist, "");
      el.lyrics.className = "message";
      lines4("", big, small, "");
      drawn.mode = "msg"; drawn.msg = big + "|" + small; drawn.idx = null; drawn.key = "";
    }
    el.bar.hidden = true;
    setText(el.time, "");
    el.icon.className = "icon";
    setText(el.status, "Lyricue Web v" + CFG.version + "  ·  " + location.host + (CFG.demo ? "  ·  demo" : ""));
  }

  function fadeIn(node) {
    node.classList.remove("fade");
    void node.offsetWidth;          // restart the animation
    node.classList.add("fade");
  }

  function render() {
    const st = S.status;
    const trackView = S.track && (st === "playing" || st === "paused" ||
                                  ((st === "error" || st === "rate_limited") || S.netFail > 0));

    // idle dimming
    if (CFG.idleDimMs > 0) {
      const dim = !trackView && st === "idle" && Date.now() - S.lastActive > CFG.idleDimMs;
      body.classList.toggle("dimmed", dim);
    }

    if (!trackView) {
      if (S.netFail > 0 && st !== "starting") return showMessage("Can't reach the Pi", "Retrying…");
      switch (st) {
        case "starting": return showMessage("Starting…", "");
        case "no_client": return showMessage("Set up Spotify", "Open Setup (⚙) on this device to add your Spotify client ID");
        case "signed_out": return showMessage("Sign in to Spotify", (S.message ? S.message + "\n" : "") + "Open Setup (⚙) on this device to sign in");
        case "idle": return showMessage("Nothing playing", "Start Spotify on any device");
        case "rate_limited": return showMessage("Spotify is busy", S.message);
        case "error": return showMessage("Spotify error", S.message || "Retrying…");
        default: return showMessage("Nothing playing", "");
      }
    }

    // ---- track view ----
    const t = S.track;
    if (drawn.mode !== "track" || drawn.key !== t.key) {
      setTitle(t.title || "");
      setText(el.artist, (t.artists || []).join(", "));
      el.lyrics.className = "";
      drawn.mode = "track"; drawn.key = t.key; drawn.idx = null; drawn.msg = "";
    }
    el.bar.hidden = false;

    const pos = position();
    const dur = t.duration_ms || 0;
    const barW = dur ? Math.round((pos / dur) * 1000) / 10 : 0;
    if (barW !== drawn.bar) { el.fill.style.width = barW + "%"; drawn.bar = barW; }
    const tm = fmt(pos) + " / " + fmt(dur);
    if (tm !== drawn.time) { setText(el.time, tm); drawn.time = tm; }

    // footer status
    const kind = S.lyricsKey === t.key ? S.lyricsKind : "loading";
    let txt;
    if (S.netFail > 0) txt = "Can't reach the Pi, retrying…";
    else if (st === "error" || st === "rate_limited") txt = S.message || "Spotify error";
    else txt = ({
      loading: "Looking up lyrics…", synced: "Synced lyrics · LRCLIB", plain: "Lyrics not time-synced",
      instrumental: "Instrumental", not_found: "No lyrics found", error: "Lyrics lookup failed",
    })[kind] || "";
    const full = (S.playing ? "" : "Paused · ") + txt;
    if (full !== drawn.status) { setText(el.status, full); drawn.status = full; }
    el.icon.className = "icon " + (S.playing ? "play" : "pause");

    // lyric window
    let idx;
    if (kind === "loading") idx = "loading";
    else if (kind === "synced") idx = activeIndex(S.times, pos + S.offset);
    else if (kind === "plain" && dur && S.lines.length) idx = Math.min(S.lines.length - 1, Math.floor(pos * S.lines.length / dur));
    else idx = "k:" + kind;

    if (idx === drawn.idx && kind === drawn.kind) return;
    const advanced = typeof idx === "number" && typeof drawn.idx === "number" && idx > drawn.idx;
    drawn.idx = idx; drawn.kind = kind;
    el.lyrics.className = kind === "plain" ? "plain" : (typeof idx === "number" ? "" : "message");

    if (idx === "loading") return lines4("", "", "Looking up lyrics…", "");
    if (typeof idx === "string") {
      if (kind === "instrumental") return lines4("", "Instrumental", "", "");
      if (kind === "error") return lines4("", "Couldn't load lyrics", "Check the Pi's internet connection", "");
      return lines4("", "No lyrics found", "for this track on LRCLIB", "");
    }
    const L = S.lines;
    if (idx < 0) lines4("", BREAK, L[0], L[1]);            // intro, before the first line
    else lines4(L[idx - 1], L[idx], L[idx + 1], L[idx + 2]);
    if (advanced && kind === "synced") fadeIn(el.cur);
  }

  // ---- demo controls -------------------------------------------------------
  function demo(action, value) {
    fetch(BASE + "/api/demo/" + action, {
      method: "POST", headers: { "Content-Type": "application/json", "X-Lyricue": "1" },
      body: JSON.stringify({ value: value || 0 }),
    }).then(() => schedule(150));
  }
  if (CFG.demo) {
    document.querySelectorAll("[data-demo]").forEach((b) =>
      b.addEventListener("click", () => demo(b.dataset.demo)));
    document.addEventListener("keydown", (e) => {
      if (e.target.tagName === "INPUT") return;
      const k = e.key.toLowerCase();
      if (k === "arrowright") demo("seek", 5000);
      else if (k === "arrowleft") demo("seek", -5000);
      else if (k === " ") { e.preventDefault(); demo("pause"); }
      else if (k === "n") demo("next");
      else if (k === "p") demo("prev");
      else if (k === "s") demo("stop");
      else return;
    });
  }

  window.addEventListener("storage", () => { S.offset = offsetMs(); });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) schedule(0); });
  window.addEventListener("resize", () => { if (S.track) setTitle(S.track.title || ""); });

  setInterval(render, 100);
  render();
  poll();
})();

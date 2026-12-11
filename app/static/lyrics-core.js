/* Lyricue Web: pure lyric-position logic, shared by lyrics.js and the Node tests
 * (tests/js/core.test.js). No DOM access here. */
(function (root) {
  "use strict";

  const BREAK = "• • •";

  /** Last line with start <= ms, or -1 (same as app/lrc.py active_index). */
  function activeIndex(times, ms) {
    let lo = 0, hi = times.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (times[mid] <= ms) lo = mid + 1; else hi = mid;
    }
    return lo - 1;
  }

  /** Lines as shown in the list. Synced lyrics that start after 0:00 get an intro
   *  "• • •" line at 0, so "before the first line" has a place in the list.
   *  Returns { texts, times, shift } where shown index = lyric index + shift. */
  function displayLines(texts, times, kind) {
    if (kind === "synced" && texts.length && times[0] > 0 && texts[0] !== BREAK) {
      return { texts: [BREAK].concat(texts), times: [0].concat(times), shift: 1 };
    }
    return { texts: texts.slice(), times: times.slice(), shift: 0 };
  }

  /** Shown line for synced lyrics at position ms (with the intro line, if any). */
  function syncedIndex(view, ms) {
    return Math.max(0, activeIndex(view.times, ms));
  }

  /** Line for unsynced lyrics.
   *  paceS = 0 → "fit to song": spread the lines over the track (or, after the user
   *  moved, over the rest of the track from where they left it).
   *  paceS > 0 → one line every paceS seconds.
   *  anchor = { line, at } when the user swiped: continue from that line, from that time. */
  function plainIndex(n, durationMs, posMs, paceS, anchor) {
    if (n <= 0) return 0;
    let idx;
    if (anchor) {
      const dt = Math.max(0, posMs - anchor.at);
      if (paceS > 0) {
        idx = anchor.line + dt / 1000 / paceS;
      } else {
        const remainLines = n - anchor.line;
        const remainMs = Math.max(1, (durationMs || 0) - anchor.at);
        idx = anchor.line + dt * remainLines / remainMs;
      }
    } else if (paceS > 0) {
      idx = posMs / 1000 / paceS;
    } else {
      idx = durationMs > 0 ? posMs * n / durationMs : 0;
    }
    return Math.min(n - 1, Math.max(0, Math.floor(idx)));
  }

  /** Nearest line to the focus point after a drag, with a little momentum.
   *  centers: each line's vertical centre in the list (px); anchorY: focus point in
   *  the viewport; ty: current list offset; velocity: px/ms (+ = list moving down). */
  function snapIndex(centers, anchorY, ty, velocity) {
    if (!centers.length) return 0;
    const projected = ty + Math.max(-3, Math.min(3, velocity || 0)) * 220;
    const target = anchorY - projected;               // list coordinate under the focus point
    let best = 0, bestD = Infinity;
    for (let i = 0; i < centers.length; i++) {
      const d = Math.abs(centers[i] - target);
      if (d < bestD) { bestD = d; best = i; }
    }
    return best;
  }

  /** Drag offset with rubber-banding past the first/last line. */
  function rubberBand(ty, minTy, maxTy) {
    if (ty > maxTy) return maxTy + (ty - maxTy) * 0.35;
    if (ty < minTy) return minTy + (ty - minTy) * 0.35;
    return ty;
  }

  /** Milliseconds left before browsing returns to live (0 = return now). */
  function resumeLeft(lastInteraction, now, resumeMs, holding) {
    if (holding) return resumeMs;
    return Math.max(0, resumeMs - (now - lastInteraction));
  }

  /** Wheel/trackpad: turn accumulated deltaY (px) into whole-line steps. */
  function wheelSteps(acc, deltaY, deltaMode, pxPerLine) {
    const px = deltaMode === 1 ? deltaY * 40 : deltaMode === 2 ? deltaY * 400 : deltaY;
    let total = acc + px, steps = 0;
    while (total >= pxPerLine) { steps++; total -= pxPerLine; }
    while (total <= -pxPerLine) { steps--; total += pxPerLine; }
    return { steps, acc: total };
  }

  /** Countdown text for an automatic retry at time ``at`` (same clock as ``now``, in ms). */
  function retryLabel(at, now) {
    if (!at) return "retrying…";
    const left = Math.ceil((at - now) / 1000);
    return left >= 1 ? "retrying in " + left + " s" : "retrying now…";
  }

  function fmt(ms) {
    const s = Math.floor(Math.max(0, ms) / 1000);
    return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
  }

  // ---- lyric versions (several LRCLIB entries for one song) ----
  const KIND_NAMES = { synced: "Synced", plain: "Plain text", instrumental: "Instrumental" };

  /** "+3 s" / "−1 s" / "same length": how far an entry's length is from the track's. */
  function diffLabel(d) {
    const s = Math.round(+d || 0);
    if (s === 0) return "same length";
    return (s > 0 ? "+" : "\u2212") + Math.abs(s) + " s";
  }

  /** Main line of a version row, e.g. "Synced · 3:23 (+3 s)". */
  function versionLine(v) {
    const dur = +v.duration > 0 ? fmt(v.duration * 1000) + " (" + diffLabel(v.diff) + ")" : "length unknown";
    return (KIND_NAMES[v.kind] || v.kind) + " \u00b7 " + dur;
  }

  /** Second line: album, plus the entry's own title when it differs from the track's. */
  function versionDetail(v, trackTitle) {
    const parts = [];
    if (v.track && v.track.toLowerCase() !== String(trackTitle || "").toLowerCase()) parts.push(v.track);
    if (v.album) parts.push(v.album);
    return parts.join(" \u00b7 ");
  }

  /** Footer button text. ``index`` is 1-based (0 = the shown lyrics aren't in the list). */
  function versionsButton(count, selected, index, hasAuto) {
    if (!count) return "";
    if (selected !== null && selected !== undefined) return "Version " + (index || "?") + " of " + count;
    if (!hasAuto) return count + " other version" + (count === 1 ? "" : "s");
    return count + " versions";
  }

  const Core = { BREAK, activeIndex, displayLines, syncedIndex, plainIndex, snapIndex,
                 rubberBand, resumeLeft, wheelSteps, retryLabel, fmt,
                 diffLabel, versionLine, versionDetail, versionsButton };
  if (typeof module !== "undefined" && module.exports) module.exports = Core;
  else root.LyricueCore = Core;
})(typeof window !== "undefined" ? window : globalThis);

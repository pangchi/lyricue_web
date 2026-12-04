/* Lyricue Web: setup page. Credentials never pass through JS-readable storage:
 * the server sets/clears HttpOnly cookies in its responses. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const flash = $("flash");
  const BASE = document.body.dataset.base || "";   // URL prefix, e.g. "/lyricue"

  function show(msg, ok) {
    flash.hidden = false;
    flash.className = "msg " + (ok ? "ok" : "err");
    flash.textContent = msg;
    flash.scrollIntoView({ behavior: "smooth", block: "center" });
  }

  async function post(url, data) {
    const r = await fetch(url, {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-Lyricue": "1" },
      body: JSON.stringify(data || {}),
    });
    let j = {};
    try { j = await r.json(); } catch (e) { /* empty */ }
    if (!r.ok || j.ok === false) throw new Error(j.error || "Request failed (HTTP " + r.status + ")");
    return j;
  }

  // copy buttons
  document.querySelectorAll("[data-copy]").forEach((b) => b.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(b.dataset.copy); b.textContent = "Copied"; }
    catch (e) {
      const range = document.createRange();
      range.selectNodeContents(b.previousElementSibling);
      const sel = getSelection(); sel.removeAllRanges(); sel.addRange(range);
      b.textContent = "Selected";
    }
    setTimeout(() => (b.textContent = "Copy"), 1500);
  }));

  // client ID
  const cidForm = $("cid-form");
  if (cidForm) cidForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const v = $("cid").value.trim();
    if (!v) return show("Paste the client ID from your Spotify app first.", false);
    try {
      await post(BASE + "/api/client-id", { client_id: v });
      location.href = BASE + "/setup?msg=" + encodeURIComponent("Client ID saved. Now sign in.");
    } catch (err) { show(err.message, false); }
  });

  // disabled sign-in link (no client ID yet)
  document.querySelectorAll("a.btn.disabled").forEach((a) => a.addEventListener("click", (e) => {
    e.preventDefault(); show("Save your client ID first.", false);
  }));

  // paste flow
  const pasteForm = $("paste-form");
  if (pasteForm) pasteForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const url = $("paste").value.trim();
    if (!url) return show("Paste the address of the page that failed to load.", false);
    try {
      await post(BASE + "/api/paste", { url });
      $("paste").value = "";
      location.href = BASE + "/setup?ok=1";
    } catch (err) { show(err.message, false); }
  });

  // offset slider (not secret: localStorage)
  const def = +document.body.dataset.defaultOffset || 0;
  const slider = $("offset"), out = $("offset-out");
  function getOffset() {
    try { const v = localStorage.getItem("lyricue.offset"); if (v !== null && !isNaN(+v)) return +v; } catch (e) {}
    return def;
  }
  function paint(v) { out.textContent = (v > 0 ? "+" : "") + v + " ms"; }
  slider.value = getOffset(); paint(+slider.value);
  slider.addEventListener("input", () => {
    paint(+slider.value);
    try { localStorage.setItem("lyricue.offset", slider.value); } catch (e) {}
  });
  $("offset-reset").addEventListener("click", () => {
    try { localStorage.removeItem("lyricue.offset"); } catch (e) {}
    slider.value = def; paint(def);
  });

  // browsing: return-to-live delay + unsynced pace (not secret: localStorage)
  function getNum(key, fallback) {
    try { const v = localStorage.getItem(key); if (v !== null && v !== "" && !isNaN(+v)) return +v; } catch (e) {}
    return fallback;
  }
  function setNum(key, v) { try { localStorage.setItem(key, String(v)); } catch (e) {} }
  const defResume = +document.body.dataset.defaultResume || 6;
  const defPace = +document.body.dataset.defaultPace || 0;
  const resume = $("resume"), resumeOut = $("resume-out");
  resume.value = getNum("lyricue.resume", defResume);
  const paintResume = () => (resumeOut.textContent = resume.value + " s");
  paintResume();
  resume.addEventListener("input", () => { paintResume(); setNum("lyricue.resume", resume.value); });
  $("resume-reset").addEventListener("click", () => {
    try { localStorage.removeItem("lyricue.resume"); } catch (e) {}
    resume.value = defResume; paintResume();
  });
  const paceMode = $("pace-mode"), pace = $("pace"), paceOut = $("pace-out"), paceBox = $("pace-fixed");
  const curPace = getNum("lyricue.pace", defPace);
  paceMode.value = curPace > 0 ? "fixed" : "fit";
  pace.value = curPace > 0 ? curPace : 4;
  function paintPace() {
    paceBox.hidden = paceMode.value !== "fixed";
    paceOut.textContent = pace.value + " s / line";
  }
  function savePace() { setNum("lyricue.pace", paceMode.value === "fixed" ? pace.value : 0); paintPace(); }
  paintPace();
  paceMode.addEventListener("change", savePace);
  pace.addEventListener("input", savePace);

  // clear credentials
  $("clear-btn").addEventListener("click", async () => {
    if (!confirm("Clear the Spotify client ID and sign-in stored in this browser?")) return;
    try {
      await post(BASE + "/api/clear");
      location.href = BASE + "/setup?msg=" + encodeURIComponent("Credentials cleared on this browser.");
    } catch (err) { show(err.message, false); }
  });

  const fa = $("forget-all-btn");
  if (fa) fa.addEventListener("click", async () => {
    if (!confirm("Sign out EVERY browser and device? Each one will need to sign in again.")) return;
    try {
      await post(BASE + "/api/admin/forget-all");
      location.href = BASE + "/setup?msg=" + encodeURIComponent("Server key rotated. Every browser is signed out.");
    } catch (err) { show(err.message, false); }
  });
})();

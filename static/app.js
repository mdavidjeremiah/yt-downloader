(() => {
  "use strict";

  const TERMINAL = new Set(["done", "failed", "cancelled"]);
  const $ = (sel) => document.querySelector(sel);

  const els = {
    banner: $("#banner"),
    form: $("#url-form"),
    input: $("#url-input"),
    fetchBtn: $("#fetch-btn"),
    singleRow: $("#single-only-row"),
    singleOnly: $("#single-only"),
    formError: $("#form-error"),
    result: $("#result"),
    thumb: $("#summary-thumb"),
    title: $("#summary-title"),
    meta: $("#summary-meta"),
    quality: $("#quality"),
    mode: $("#mode"),
    hint: $("#quality-hint"),
    toolbar: $("#list-toolbar"),
    selectAll: $("#select-all"),
    selectNone: $("#select-none"),
    selCount: $("#sel-count"),
    items: $("#items"),
    tpl: $("#item-template"),
    overall: $("#overall"),
    overallLabel: $("#overall-label"),
    overallPct: $("#overall-pct"),
    overallBar: $("#overall-bar"),
    overallFill: $("#overall-fill"),
    overallDetail: $("#overall-detail"),
    jobError: $("#job-error"),
    downloadBtn: $("#download-btn"),
    cancelBtn: $("#cancel-btn"),
    saveLink: $("#save-link"),
    resetBtn: $("#reset-btn"),
    newBtn: $("#new-btn"),
    version: $("#version"),
  };

  const state = {
    ffmpeg: true,
    ttlMinutes: 45,
    info: null,
    selected: new Set(),   // playlist positions (entry.index)
    rows: new Map(),       // entry.index -> { li, check, progressWrap, fill, status }
    jobId: null,
    pollTimer: null,
    pollFailures: 0,
    expiryTimer: null,
    locked: false,
  };

  /* ------------------------------------------------------------ helpers */
  async function api(path, options = {}) {
    let res;
    try {
      res = await fetch(path, {
        headers: options.body ? { "Content-Type": "application/json" } : undefined,
        ...options,
      });
    } catch {
      throw new Error("Can't reach the server. Check that it's running, then try again.");
    }
    let data = null;
    try { data = await res.json(); } catch { /* non-JSON body */ }
    if (!res.ok) {
      const msg = data && typeof data.detail === "string" ? data.detail : `Something went wrong (HTTP ${res.status}).`;
      const err = new Error(msg);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

  function fmtDuration(sec) {
    if (sec == null) return "";
    sec = Math.round(sec);
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    const pad = (v) => String(v).padStart(2, "0");
    return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
  }

  function fmtTotal(sec) {
    if (!sec) return "";
    const mins = Math.round(sec / 60);
    const h = Math.floor(mins / 60), m = mins % 60;
    return h ? `${h}h ${m}m` : `${m}m`;
  }

  function fmtSpeed(bps) {
    if (!bps) return "";
    const mb = bps / 1048576;
    return mb >= 1 ? `${mb.toFixed(1)} MB/s` : `${Math.round(bps / 1024)} KB/s`;
  }

  function fmtSize(bytes) {
    if (!bytes) return "";
    const mb = bytes / 1048576;
    return mb >= 1024 ? `${(mb / 1024).toFixed(2)} GB` : `${mb.toFixed(mb >= 100 ? 0 : 1)} MB`;
  }

  function setText(el, text) { if (el.textContent !== text) el.textContent = text; }

  function looksLikeYouTube(value) {
    try {
      const u = new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(value) ? value : "https://" + value);
      const h = u.hostname.toLowerCase();
      return ["youtube.com", "youtu.be"].some((d) => h === d || h.endsWith("." + d));
    } catch { return false; }
  }

  function hasVideoAndPlaylist(value) {
    try {
      const u = new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(value) ? value : "https://" + value);
      const h = u.hostname.toLowerCase();
      const isShort = h === "youtu.be" || h.endsWith(".youtu.be");
      return u.searchParams.has("list") && (u.searchParams.has("v") || (isShort && u.pathname.length > 1));
    } catch { return false; }
  }

  /* ------------------------------------------------------------- errors */
  function showFormError(msg) { els.formError.textContent = msg; els.formError.hidden = !msg; }
  function showJobError(msg) { els.jobError.textContent = msg; els.jobError.hidden = !msg; }

  /* ------------------------------------------------------------- health */
  async function loadHealth() {
    try {
      const h = await api("/api/health");
      state.ffmpeg = h.ffmpeg;
      state.ttlMinutes = h.ttl_minutes;
      setText(els.version, h.yt_dlp_version);
      if (!h.ffmpeg) {
        els.banner.textContent =
          "FFmpeg isn't installed on this server, so 1080p downloads and MP3/M4A conversion won't work. Install it and restart (see the README).";
        els.banner.hidden = false;
      }
    } catch {
      els.banner.textContent = "Can't reach the server. Is it running?";
      els.banner.hidden = false;
    }
    updateActionState();
  }

  /* -------------------------------------------------------- URL & fetch */
  els.input.addEventListener("input", () => {
    els.singleRow.hidden = !hasVideoAndPlaylist(els.input.value.trim());
    if (!els.formError.hidden) showFormError("");
  });

  els.form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const value = els.input.value.trim();
    showFormError("");
    if (!value) return showFormError("Paste a YouTube video or playlist link first.");
    if (!looksLikeYouTube(value)) return showFormError("That isn't a YouTube link. Use a youtube.com or youtu.be address.");

    els.fetchBtn.disabled = true;
    els.fetchBtn.textContent = "Reading link…";
    try {
      const info = await api("/api/info", {
        method: "POST",
        body: JSON.stringify({ url: value, single_only: !els.singleRow.hidden && els.singleOnly.checked }),
      });
      renderInfo(info);
    } catch (err) {
      showFormError(err.message);
    } finally {
      els.fetchBtn.disabled = false;
      els.fetchBtn.textContent = "Get details";
    }
  });

  /* ------------------------------------------------------------- render */
  function renderInfo(info) {
    stopTimers();
    state.info = info;
    state.jobId = null;
    state.selected = new Set(info.entries.filter((e) => e.available).map((e) => e.index));

    els.thumb.src = info.thumbnail || "";
    els.thumb.onerror = () => { els.thumb.style.visibility = "hidden"; };
    els.thumb.style.visibility = "visible";
    setText(els.title, info.title);

    if (info.kind === "playlist") {
      const parts = ["Playlist", plural(info.count, "video", "videos")];
      if (info.duration) parts.push(`${fmtTotal(info.duration)} total`);
      if (info.uploader) parts.push(info.uploader);
      setText(els.meta, parts.join(" · "));
    } else {
      setText(els.meta, [info.uploader, fmtDuration(info.duration)].filter(Boolean).join(" · "));
    }

    renderItems(info);
    els.toolbar.hidden = info.kind !== "playlist";
    resetJobUI();
    els.result.hidden = false;
    updateSelectionUI();
    updateHint();
    els.result.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function renderItems(info) {
    els.items.replaceChildren();
    state.rows.clear();
    els.items.classList.toggle("single", info.kind === "video");
    const width = Math.max(2, String(info.playlist_size || info.entries.length).length);

    for (const e of info.entries) {
      const li = els.tpl.content.firstElementChild.cloneNode(true);
      const check = li.querySelector(".item-check");
      const img = li.querySelector(".item-thumb");
      li.querySelector(".item-index").textContent = String(e.index).padStart(width, "0");
      li.querySelector(".item-title").textContent = e.title;
      li.querySelector(".item-meta").textContent = e.available
        ? [fmtDuration(e.duration), e.uploader].filter(Boolean).join(" · ")
        : "Unavailable (private or deleted)";
      img.src = e.thumbnail || "";
      img.addEventListener("error", () => { img.style.visibility = "hidden"; });

      check.checked = state.selected.has(e.index);
      check.disabled = !e.available;
      check.setAttribute("aria-label", `Select ${e.title}`);
      check.addEventListener("change", () => {
        if (check.checked) state.selected.add(e.index); else state.selected.delete(e.index);
        updateSelectionUI();
      });
      if (!e.available) li.classList.add("unavailable");

      state.rows.set(e.index, {
        li, check,
        progressWrap: li.querySelector(".item-progress"),
        fill: li.querySelector(".bar-fill"),
        status: li.querySelector(".item-status"),
      });
      els.items.appendChild(li);
    }
    if (info.truncated) {
      const note = document.createElement("li");
      note.className = "hint";
      note.textContent = `Only the first ${info.playlist_size} videos are listed.`;
      els.items.appendChild(note);
    }
  }

  function selectedEntries() {
    return state.info ? state.info.entries.filter((e) => state.selected.has(e.index)) : [];
  }

  function noun(n) {
    return els.mode.value === "video" ? (n === 1 ? "video" : "videos") : (n === 1 ? "audio file" : "audio files");
  }

  function updateSelectionUI() {
    if (!state.info) return;
    const chosen = selectedEntries();
    const available = state.info.entries.filter((e) => e.available).length;
    const total = chosen.reduce((s, e) => s + (e.duration || 0), 0);
    if (state.info.kind === "playlist") {
      setText(els.selCount, `${chosen.length} of ${available} selected${total ? " · " + fmtTotal(total) : ""}`);
    }
    updateActionState();
  }

  function updateActionState() {
    const n = selectedEntries().length;
    els.downloadBtn.textContent = n ? `Download ${n} ${noun(n)}` : "Select at least one video";
    els.downloadBtn.disabled = state.locked || n === 0 || !state.ffmpeg;
    els.downloadBtn.title = state.ffmpeg ? "" : "FFmpeg is not installed on the server";
  }

  function updateHint() {
    const info = state.info;
    if (!info) return;
    const audio = els.mode.value !== "video";
    els.quality.disabled = audio || state.locked;
    let text = "";
    if (audio) {
      text = "Audio-only downloads ignore the resolution setting.";
    } else if (info.kind === "video" && info.heights && info.heights.length) {
      const top = info.heights[0];
      const want = Number(els.quality.value);
      text = want > top
        ? `This video only goes up to ${top}p, so you'll get ${top}p.`
        : "";
    } else if (info.kind === "playlist") {
      text = "If a video has no stream at this resolution, the best lower one is used instead.";
    }
    els.hint.textContent = text;
    els.hint.hidden = !text;
  }

  els.mode.addEventListener("change", () => { updateHint(); updateActionState(); });
  els.quality.addEventListener("change", updateHint);

  els.selectAll.addEventListener("click", () => {
    for (const e of state.info.entries) {
      if (!e.available) continue;
      state.selected.add(e.index);
      state.rows.get(e.index).check.checked = true;
    }
    updateSelectionUI();
  });
  els.selectNone.addEventListener("click", () => {
    state.selected.clear();
    for (const row of state.rows.values()) row.check.checked = false;
    updateSelectionUI();
  });

  /* -------------------------------------------------------- UI locking */
  function setLocked(locked) {
    state.locked = locked;
    els.mode.disabled = locked;
    els.selectAll.disabled = locked;
    els.selectNone.disabled = locked;
    els.fetchBtn.disabled = locked;
    els.input.disabled = locked;
    els.singleOnly.disabled = locked;
    for (const [idx, row] of state.rows) {
      const entry = state.info.entries.find((e) => e.index === idx);
      row.check.disabled = locked || !entry.available;
    }
    updateHint();
    updateActionState();
  }

  function resetJobUI() {
    stopTimers();
    state.jobId = null;
    setLocked(false);
    els.overall.hidden = true;
    els.overallBar.classList.remove("is-done");
    showJobError("");
    els.downloadBtn.hidden = false;
    els.cancelBtn.hidden = true;
    els.cancelBtn.disabled = false;
    els.saveLink.hidden = true;
    els.resetBtn.hidden = true;
    els.newBtn.hidden = true;
    for (const row of state.rows.values()) {
      row.li.classList.remove("skipped", "state-done", "state-failed", "state-downloading", "state-processing",
        "state-pending", "state-cancelled");
      row.progressWrap.hidden = true;
      row.fill.style.width = "0%";
      row.status.textContent = "";
    }
  }

  function stopTimers() {
    clearTimeout(state.pollTimer);
    clearInterval(state.expiryTimer);
    state.pollTimer = null;
    state.expiryTimer = null;
  }

  /* ----------------------------------------------------------- the job */
  els.downloadBtn.addEventListener("click", async () => {
    const chosen = selectedEntries();
    if (!chosen.length) return;
    showJobError("");
    els.downloadBtn.disabled = true;
    try {
      const res = await api("/api/jobs", {
        method: "POST",
        body: JSON.stringify({
          items: chosen.map((e) => ({ id: e.id, index: e.index, title: e.title })),
          quality: Number(els.quality.value),
          mode: els.mode.value,
          label: state.info.title,
          is_playlist: state.info.kind === "playlist",
          playlist_size: state.info.playlist_size || 0,
        }),
      });
      state.jobId = res.job_id;
      state.pollFailures = 0;
      enterJobMode();
      poll();
    } catch (err) {
      showJobError(err.message);
      updateActionState();
    }
  });

  function enterJobMode() {
    setLocked(true);
    els.downloadBtn.hidden = true;
    els.cancelBtn.hidden = false;
    els.overall.hidden = false;
    setText(els.overallLabel, "Waiting to start…");
    setText(els.overallPct, "0%");
    setText(els.overallDetail, "");
    els.overallFill.style.width = "0%";
    els.overallBar.setAttribute("aria-valuenow", "0");
    for (const [idx, row] of state.rows) {
      if (state.selected.has(idx)) {
        row.progressWrap.hidden = false;
        row.status.textContent = "Waiting";
        row.li.classList.add("state-pending");
      } else {
        row.li.classList.add("skipped");
      }
    }
  }

  els.cancelBtn.addEventListener("click", async () => {
    if (!state.jobId) return;
    els.cancelBtn.disabled = true;
    setText(els.overallLabel, "Cancelling…");
    try { await api(`/api/jobs/${state.jobId}`, { method: "DELETE" }); }
    catch (err) { showJobError(err.message); els.cancelBtn.disabled = false; }
  });

  async function poll() {
    if (!state.jobId) return;
    try {
      const snap = await api(`/api/jobs/${state.jobId}`);
      state.pollFailures = 0;
      applySnapshot(snap);
      if (TERMINAL.has(snap.status)) return finishJob(snap);
    } catch (err) {
      if (err.status === 404 || err.status === 410) return failJob("This download expired or was removed from the server.");
      if (++state.pollFailures >= 5) return failJob("Lost contact with the server. Check that it's still running.");
    }
    state.pollTimer = setTimeout(poll, 1000);
  }

  function itemStatusText(s) {
    switch (s.status) {
      case "pending": return "Waiting";
      case "downloading": {
        const bits = [`Downloading ${Math.round(s.progress)}%`];
        if (s.speed) bits.push(fmtSpeed(s.speed));
        if (s.eta != null) bits.push(`${fmtDuration(s.eta)} left`);
        return bits.join(" · ");
      }
      case "processing": return s.message || "Processing…";
      case "done": return "Done";
      case "failed": return `Failed: ${s.error || "unknown error"}`;
      case "cancelled": return "Cancelled";
      default: return s.status;
    }
  }

  function applySnapshot(snap) {
    for (const s of snap.items) {
      const row = state.rows.get(s.index);
      if (!row) continue;
      row.progressWrap.hidden = false;
      row.fill.style.width = `${s.status === "failed" ? 100 : s.progress}%`;
      setText(row.status, itemStatusText(s));
      row.li.className = row.li.className.replace(/\bstate-\w+\b/g, "").trim() + ` state-${s.status}`;
    }

    const pct = Math.round(snap.progress);
    els.overallFill.style.width = `${pct}%`;
    els.overallBar.setAttribute("aria-valuenow", String(pct));
    setText(els.overallPct, `${pct}%`);

    const finished = snap.completed + snap.failed + snap.cancelled;
    let label;
    if (snap.status === "queued") label = "Waiting in the queue…";
    else if (snap.status === "packaging") label = "Zipping your files…";
    else if (snap.total === 1) label = "Downloading…";
    else label = `Downloading ${Math.min(finished + 1, snap.total)} of ${snap.total}`;
    if (!TERMINAL.has(snap.status)) setText(els.overallLabel, label);

    const detail = [];
    if (snap.completed) detail.push(`${snap.completed} done`);
    if (snap.failed) detail.push(`${snap.failed} failed`);
    setText(els.overallDetail, detail.join(" · "));
  }

  function failJob(message) {
    stopTimers();
    setText(els.overallLabel, "Stopped");
    showJobError(message);
    els.cancelBtn.hidden = true;
    els.resetBtn.hidden = false;
    els.newBtn.hidden = false;
  }

  function finishJob(snap) {
    stopTimers();
    els.cancelBtn.hidden = true;
    els.newBtn.hidden = false;

    if (snap.status === "done") {
      els.overallBar.classList.add("is-done");
      const failedNote = snap.failed ? ` ${plural(snap.failed, "item", "items")} failed and ${snap.failed === 1 ? "was" : "were"} skipped.` : "";
      setText(els.overallLabel, snap.failed ? `Ready, with ${plural(snap.failed, "failure", "failures")}` : "Ready to save");
      setText(els.overallDetail, `${plural(snap.completed, "file", "files")} prepared.${failedNote}`);
      const out = snap.output;
      els.saveLink.href = `/api/jobs/${state.jobId}/file`;
      els.saveLink.textContent = `Save ${out.filename}${out.size ? " (" + fmtSize(out.size) + ")" : ""}`;
      els.saveLink.hidden = false;
      els.resetBtn.hidden = true;
      startExpiryTicker(snap.expires_in);
    } else if (snap.status === "cancelled") {
      setText(els.overallLabel, "Cancelled");
      els.resetBtn.hidden = false;
    } else {
      setText(els.overallLabel, "Download failed");
      showJobError(snap.error || "Nothing could be downloaded.");
      els.resetBtn.hidden = false;
    }
  }

  function startExpiryTicker(seconds) {
    if (seconds == null) return;
    const expiresAt = Date.now() + seconds * 1000;
    const tick = () => {
      const left = Math.round((expiresAt - Date.now()) / 1000);
      if (left <= 0) {
        clearInterval(state.expiryTimer);
        els.saveLink.hidden = true;
        setText(els.overallLabel, "Expired");
        setText(els.overallDetail, "The file was removed from the server. Start the download again if you still need it.");
        return;
      }
      const mins = Math.max(1, Math.round(left / 60));
      setText(els.overallPct, "100%");
      els.overallDetail.textContent =
        `${els.overallDetail.textContent.split(" Available")[0]} Available for about ${plural(mins, "minute", "minutes")}; ` +
        "it's removed shortly after you download it.";
    };
    tick();
    state.expiryTimer = setInterval(tick, 30000);
  }

  els.resetBtn.addEventListener("click", resetJobUI);
  els.newBtn.addEventListener("click", () => {
    resetJobUI();
    state.info = null;
    state.rows.clear();
    els.items.replaceChildren();
    els.result.hidden = true;
    els.input.value = "";
    els.singleRow.hidden = true;
    els.singleOnly.checked = false;
    els.input.focus();
    window.scrollTo({ top: 0, behavior: "smooth" });
  });

  loadHealth();
})();

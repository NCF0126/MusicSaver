const $ = (id) => document.getElementById(id);

let _counts = { total: 0, processed: 0, completed: 0, failed: 0 };
let activeJobId = null;
// Which tab the header job pill should open when clicked.
let jobPillTab = "convert";

// Audio quality chooser state: everything the selects offer comes from
// /api/audio/options, which only lists perceptually justified options.
let QUALITY_OPTIONS = null;
let QUALITY_SELECTION = { codec: "", bitrate_kbps: 0, sample_rate: 0 };
// Playback path and the "best audible" lock. The server sends one matrix per
// target; the UI never invents a format or an incompatible combination.
let QUALITY_TARGET = "usb";
let QUALITY_MAX = true;

// Search tab state.
let SEARCH_MODE = "catalogue";
let SEARCH_RESULTS = [];
let SEARCH_SELECTED = new Set();
let SEARCH_OWNED = new Set();
let SEARCH_PLAYING_ID = null;
let SEARCH_COUNTS = { total: 0, processed: 0, completed: 0, failed: 0 };
let activeSearchJobId = null;

function isLibrarySearch() {
  return SEARCH_MODE === "library";
}

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

/* ============================ tabs ============================ */

const TAB_PANELS = {
  convert: "convertPanel",
  search: "searchPanel",
  usb: "usbPanel",
  curate: "curatePanel",
  network: "networkPanel",
};

function switchTab(name) {
  if (!TAB_PANELS[name]) return;
  for (const tab of document.querySelectorAll(".tab")) {
    const active = tab.dataset.tab === name;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", active ? "true" : "false");
  }
  for (const [key, id] of Object.entries(TAB_PANELS)) {
    const panel = $(id);
    if (panel) panel.hidden = key !== name;
  }
  // Re-check VPN availability when returning to Convert so a status that failed
  // while the server was starting never leaves the rotation box looking stale.
  if (name === "convert") loadVpn();
}

/* ============================ header status ============================ */

function setJobPill(text, kind) {
  const el = $("jobPill");
  if (!text) {
    el.hidden = true;
    return;
  }
  el.hidden = false;
  el.textContent = text;
  el.className = "job-pill " + (kind || "");
}

/* ============================ init ============================ */

async function init() {
  try {
    const h = await (await fetch("/api/health")).json();
    const el = $("health");
    el.textContent = h.ffmpeg ? `ready · ffmpeg ok · ${h.presets} presets` : "ffmpeg missing";
    el.className = "health " + (h.ffmpeg ? "ok" : "bad");
  } catch {
    $("health").textContent = "server unreachable";
    $("health").className = "health bad";
  }

  await loadQualityOptions();
  $("qualityTarget").addEventListener("change", onQualityTargetChange);
  $("qualityFormat").addEventListener("change", onQualityFormatChange);
  $("qualityBitrate").addEventListener("change", onQualityBitrateChange);
  $("qualitySampleRate").addEventListener("change", onQualitySampleRateChange);
  $("qualityMax").addEventListener("change", onQualityMaxChange);

  // Tab navigation
  for (const tab of document.querySelectorAll(".tab")) {
    tab.addEventListener("click", () => switchTab(tab.dataset.tab));
  }
  $("jobPill").addEventListener("click", () => switchTab(jobPillTab));

  $("inspectBtn").addEventListener("click", inspectCsv);
  $("startBtn").addEventListener("click", startJob);
  $("cancelBtn").addEventListener("click", cancelJob);

  // Search tab
  $("searchModeCatalogue").addEventListener("click", () => setSearchMode("catalogue"));
  $("searchModeLibrary").addEventListener("click", () => setSearchMode("library"));
  $("searchBtn").addEventListener("click", runSearch);
  $("searchQuery").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      runSearch();
    }
  });
  $("searchSelectAll").addEventListener("click", toggleSelectAllShown);
  $("searchAdd").addEventListener("click", addSelectedToLibrary);
  $("searchCancel").addEventListener("click", cancelSearchJob);
  const previewAudio = $("searchAudio");
  previewAudio.addEventListener("ended", stopSearchPreview);
  previewAudio.addEventListener("error", stopSearchPreview);

  // USB feature
  $("usbRefresh").addEventListener("click", loadUsb);
  $("usbFill").addEventListener("click", fillUsb);
  $("rememberDrives").addEventListener("change", toggleDriveMemory);
  $("drivesRescan").addEventListener("click", rescanDrive);
  $("usbTransfer").addEventListener("click", transferOutputToUsb);
  $("usbDedupe").addEventListener("click", removeDuplicatesOnUsb);
  $("usbCrossDedupe").addEventListener("click", removeCrossDriveSongs);
  $("curateManifest").addEventListener("click", () => runCuration("manifest"));
  $("curateRemaining").addEventListener("click", () => runCuration("remaining"));
  $("curateStrip").addEventListener("click", () => runCuration("strip"));
  $("usbPromptDismiss").addEventListener("click", hideUsbPrompt);
  $("usbPromptFormat").addEventListener("click", () => {
    const device = $("usbPrompt").dataset.device;
    hideUsbPrompt();
    const drive = USB_DRIVES.find((d) => d.device === device);
    if (drive) openUsbModal(drive);
  });
  $("modalCancel").addEventListener("click", closeUsbModal);
  $("modalConfirm").addEventListener("change", () => {
    $("modalFormat").disabled = !$("modalConfirm").checked || !modalDrive;
  });
  $("modalFormat").addEventListener("click", doUsbFormat);

  // VPN / network tab
  $("vpnRefresh").addEventListener("click", loadVpn);
  $("vpnRotate").addEventListener("click", rotateVpn);
  $("vpnImport").addEventListener("click", importVpn);

  loadUsb();
  connectUsbEvents();
  loadVpn();
}

/* ============================ USB drives ============================ */

let USB_DRIVES = [];
let USB_SPEC = null;
let modalDrive = null;

function formatBytes(n) {
  if (!n) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
  return `${n.toFixed(n >= 10 || i === 0 ? 0 : 1)} ${units[i]}`;
}

function badge(text, kind) {
  const el = document.createElement("span");
  el.className = "badge " + (kind || "");
  el.textContent = text;
  return el;
}

function renderUsb(drives) {
  USB_DRIVES = drives || [];
  const list = $("usbList");
  list.innerHTML = "";
  const badgeEl = $("usbTabBadge");
  if (!USB_DRIVES.length) {
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "No USB drive detected — plug one in.";
    list.appendChild(p);
    $("usbState").textContent = "Looking for drives…";
    badgeEl.hidden = true;
    return;
  }
  $("usbState").textContent = `${USB_DRIVES.length} drive(s) detected`;
  const needsAttention = USB_DRIVES.some((d) => !d.tsx_verified);
  badgeEl.hidden = !needsAttention;
  badgeEl.textContent = needsAttention ? "!" : "";
  for (const drive of USB_DRIVES) {
    const row = document.createElement("div");
    row.className = "usb-drive";

    const dev = document.createElement("span");
    dev.className = "dev";
    dev.textContent = drive.device;

    const meta = document.createElement("span");
    meta.className = "meta";
    const part = (drive.partitions || [])[0];
    const fs = part && part.fstype ? part.fstype.toUpperCase() : "unformatted";
    const cluster = part && part.cluster_bytes ? `${part.cluster_bytes} B clusters` : "cluster ?";
    meta.textContent = `${formatBytes(drive.size_bytes)} · ${drive.model || "USB"} · ${fs} · ${cluster}`;

    const grow = document.createElement("span");
    grow.className = "grow";

    const badges = document.createElement("span");
    badges.className = "usb-badges";
    if (drive.tsx_verified) {
      badges.appendChild(badge("Ready for your car", "ok"));
    } else if (drive.tsx_ready) {
      badges.appendChild(badge("Needs formatting", "warn"));
    } else {
      badges.appendChild(badge("Not car-ready", "bad"));
    }
    if (drive.tsx_reasons && drive.tsx_reasons.length) {
      badges.title = drive.tsx_reasons.join("; ");
    }
    if (drive.too_large) badges.appendChild(badge(">32 GB", "warn"));

    const btn = document.createElement("button");
    btn.className = "primary";
    btn.type = "button";
    btn.textContent = "Format this drive";
    btn.addEventListener("click", () => openUsbModal(drive));

    row.append(dev, meta, grow, badges, btn);
    list.appendChild(row);
  }
}

async function loadUsb() {
  try {
    const resp = await fetch("/api/usb");
    const data = await resp.json();
    USB_SPEC = data.spec;
    fillClusterOptions();
    renderUsb(data.drives);
    renderElevation(data.elevation);
    refreshCapacity();
    loadDriveMemory();
  } catch (e) {
    $("usbState").textContent = "USB detection unavailable: " + e;
  }
}

/* ---------------- remembered drives (persistent between sessions) -------- */

async function loadDriveMemory() {
  const list = $("driveHistory");
  try {
    const resp = await fetch("/api/drives");
    const data = await resp.json();
    $("rememberDrives").checked = !!data.remember_previous_drives;
    list.innerHTML = "";
    const drives = data.drives || [];
    if (!drives.length) {
      const li = document.createElement("li");
      li.className = "meta";
      li.textContent = "No drives remembered yet — the next fill records this one.";
      list.appendChild(li);
      return;
    }
    for (const drive of drives) {
      const li = document.createElement("li");

      const label = document.createElement("span");
      label.className = "label";
      label.textContent = drive.label;

      const meta = document.createElement("span");
      meta.className = "meta";
      const when = drive.last_sync
        ? new Date(drive.last_sync * 1000).toLocaleString()
        : "never synced";
      meta.textContent = `${drive.songs} song(s) · ${when}`;

      li.append(label, meta);
      if (drive.current) {
        const current = document.createElement("span");
        current.className = "current";
        current.textContent = "plugged in";
        li.appendChild(current);
      }

      const forget = document.createElement("button");
      forget.className = "secondary forget";
      forget.type = "button";
      forget.textContent = "Forget";
      forget.addEventListener("click", () => forgetDrive(drive.key, drive.label));
      li.appendChild(forget);

      list.appendChild(li);
    }
  } catch (e) {
    list.innerHTML = "";
    const li = document.createElement("li");
    li.className = "meta";
    li.textContent = "Could not read drive memory: " + e;
    list.appendChild(li);
  }
}

async function toggleDriveMemory() {
  const want = $("rememberDrives").checked;
  try {
    const resp = await fetch("/api/drives/preference", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ remember_previous_drives: want }),
    });
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    $("rememberHint").textContent = want
      ? "Songs delivered to another stick are not copied again — so a big playlist can be split across two drives without overlap."
      : "Memory off: each drive is filled from scratch, so the same songs can appear on both sticks.";
    await loadDriveMemory();
    refreshCapacity();
  } catch (e) {
    $("rememberHint").textContent = "Could not save the setting: " + e;
    $("rememberDrives").checked = !want;
  }
}

async function forgetDrive(key, label) {
  if (!window.confirm(`Forget "${label}"? Its songs will no longer be skipped on other drives.`)) {
    return;
  }
  try {
    await fetch("/api/drives?key=" + encodeURIComponent(key), { method: "DELETE" });
    await loadDriveMemory();
    refreshCapacity();
  } catch (e) {
    window.alert("Could not forget the drive: " + e);
  }
}

async function rescanDrive() {
  const btn = $("drivesRescan");
  btn.disabled = true;
  try {
    const resp = await fetch("/api/drives/rescan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    await loadDriveMemory();
    refreshCapacity();
  } catch (e) {
    $("rememberHint").textContent = "Could not update the list: " + e;
  } finally {
    btn.disabled = false;
  }
}

/* ---------------- cross-drive cleanup (songs delivered to another stick) -- */

function formatDriveLabels(owners) {
  const labels = (owners || []).map((owner) => owner && owner.label).filter(Boolean);
  if (!labels.length) return "another drive";
  if (labels.length === 1) return labels[0];
  if (labels.length === 2) return `${labels[0]} and ${labels[1]}`;
  return `${labels.slice(0, -1).join(", ")} and ${labels[labels.length - 1]}`;
}

function renderCrossDrive(data) {
  const state = $("crossDriveState");
  const btn = $("usbCrossDedupe");
  if (!state || !btn) return;
  if (!data || !data.mounted) {
    state.hidden = true;
    btn.disabled = true;
    return;
  }
  const count = data.cross_drive_duplicates || 0;
  const owners = data.cross_drive_owners || [];
  state.hidden = false;
  if (!data.remember_previous_drives) {
    state.textContent =
      "Cross-drive memory is off — turn on “Skip songs already added to my other drive” to compare drives.";
    btn.disabled = true;
    return;
  }
  if (!count) {
    state.textContent = "No songs on this drive are also on another drive.";
    btn.disabled = true;
    return;
  }
  const labels = formatDriveLabels(owners);
  state.textContent =
    `${count} song${count === 1 ? "" : "s"} here ` +
    `${count === 1 ? "is" : "are"} already on ${labels}.`;
  btn.disabled = false;
}

async function removeCrossDriveSongs() {
  const state = $("crossDriveState");
  const btn = $("usbCrossDedupe");
  btn.disabled = true;
  let message = "";
  try {
    const cap = await (await fetch("/api/usb/capacity")).json();
    if (!cap.mounted) {
      message = "No drive mounted — insert the drive and refresh.";
      return;
    }
    const count = cap.cross_drive_duplicates || 0;
    const capOwners = cap.cross_drive_owners || [];
    if (!count) {
      message = "No songs on this drive are also on another drive.";
      return;
    }
    const labels = formatDriveLabels(capOwners);
    const ok = window.confirm(
      `${count} song${count === 1 ? "" : "s"} on this drive ` +
        `${count === 1 ? "is" : "are"} already on ${labels}.\n\n` +
        "Delete them from this drive? They stay on the other drive."
    );
    if (!ok) {
      message = `Nothing removed — ${count} song(s) are still duplicated on ${labels}.`;
      return;
    }
    state.hidden = false;
    state.textContent = `Removing ${count} song(s) already on ${labels}…`;
    const resp = await fetch("/api/usb/dedupe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scope: "all-drives", apply: true }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const detail = data.detail;
      message =
        "Could not remove the songs: " +
        (typeof detail === "string" ? detail : "HTTP " + resp.status);
      return;
    }
    const removed = data.removed || 0;
    const owners = data.owners && data.owners.length ? data.owners : capOwners;
    message = removed
      ? `Removed ${removed} song(s) that were already on ${formatDriveLabels(owners)} — the other drive still has them.`
      : `Nothing was removed — ${data.duplicates || 0} song(s) could not be deleted.`;
  } catch (e) {
    message = "Cross-drive cleanup failed: " + e;
  } finally {
    // Refresh first so the count/button reflect the disk, then keep the report.
    await refreshCapacity();
    if (message) {
      state.hidden = false;
      state.textContent = message;
    }
  }
}

async function refreshCapacity() {
  const el = $("usbCapacity");
  const btn = $("usbFill");
  try {
    const resp = await fetch("/api/usb/capacity");
    const data = await resp.json();
    if (!data.mounted) {
      el.textContent = "No drive mounted — plug it in to add songs.";
      btn.disabled = true;
      renderCrossDrive(data);
      return data;
    }
    const files = data.files || 0;
    const left = data.remaining || 0;
    const limit = (data.limits && data.limits.files) || 700;
    const cap = data.song_capacity != null ? data.song_capacity : limit;
    const other = data.other_files || 0;
    const folders = data.folders || 0;
    const full = data.folders_when_full || folders;
    let text =
      `Drive holds ${files} of ${cap} songs in ${folders} folder${folders === 1 ? "" : "s"}` +
      (full > folders ? ` (${full} once full)` : "") +
      (other ? ` plus ${other} other file${other === 1 ? "" : "s"}` : "") +
      ` — ${left} slot${left === 1 ? "" : "s"} free.`;
    if (data.staged) {
      text += ` ${data.staged} parked song(s) from an interrupted run will be restored first.`;
    }
    if (left <= 0) text += " The drive is full (no more can be added).";
    if (data.entries != null) {
      text += ` That is ${data.entries} of ${limit} files once folders are counted.`;
    }
    if (data.remember_previous_drives && data.skipped_elsewhere) {
      text += ` ${data.skipped_elsewhere} song(s) are already on your other drive and will be skipped.`;
    }
    if (data.known_drive) {
      text += ` Remembered: ${data.recorded_songs} song(s) from earlier sessions.`;
    }
    $("drivesRescan").hidden = !data.record_mismatch;
    el.textContent = text;
    btn.disabled = left <= 0;
    btn.title = left <= 0
      ? "The drive already has the maximum 700 songs."
      : "Add songs from the output folder that are not on the drive yet.";
    renderCrossDrive(data);
    return data;
  } catch (e) {
    el.textContent = "Could not read the drive: " + e;
    btn.disabled = true;
    renderCrossDrive(null);
    return null;
  }
}

function renderElevation(elev) {
  const el = $("usbSetup");
  if (!elev) {
    el.hidden = true;
    return;
  }
  el.hidden = false;
  if (elev.can_format) {
    el.className = "usb-setup ok";
    el.textContent = "Ready to format. " + elev.reason;
  } else {
    el.className = "usb-setup warn";
    el.textContent =
      "Formatting needs setup. " +
      elev.reason +
      (elev.setup_command ? "  One-time setup: " + elev.setup_command : "");
  }
}

function fillClusterOptions() {
  const sel = $("modalCluster");
  if (!USB_SPEC || sel.options.length) return;
  for (const size of USB_SPEC.cluster_options) {
    const opt = document.createElement("option");
    opt.value = String(size);
    opt.textContent = `${size} bytes` + (size === USB_SPEC.cluster_bytes ? " (recommended)" : "");
    if (size === USB_SPEC.cluster_bytes) opt.selected = true;
    sel.appendChild(opt);
  }
}

function showUsbPrompt(drive) {
  $("usbPrompt").dataset.device = drive.device;
  const why = drive.tsx_ready
    ? "its cluster size isn’t confirmed"
    : "it isn’t set up for your car";
  $("usbPromptText").textContent =
    `${drive.device} (${formatBytes(drive.size_bytes)}, ${drive.model || "USB"}) — ${why}. ` +
    "Format it to FAT32 with 4096-byte clusters for your 2011 Acura TSX?";
  $("usbPrompt").hidden = false;
}

function hideUsbPrompt() {
  $("usbPrompt").hidden = true;
}

function connectUsbEvents() {
  const es = new EventSource("/api/usb/events");
  es.onmessage = (e) => {
    let ev;
    try { ev = JSON.parse(e.data); } catch { return; }
    if (ev.type === "snapshot") {
      renderUsb(ev.drives);
    } else if (ev.type === "inserted") {
      loadUsb();
      // Prompt unless the cluster size is actually verified as 4096 B.
      if (ev.drive && !ev.drive.tsx_verified) showUsbPrompt(ev.drive);
    } else if (ev.type === "removed" || ev.type === "changed") {
      loadUsb();
    }
  };
  es.onerror = () => {
    // EventSource auto-reconnects; nothing to do.
  };
}

function openUsbModal(drive) {
  modalDrive = drive;
  $("modalDevice").textContent = drive.device;
  $("modalConfirm").checked = false;
  $("modalFormat").disabled = true;
  $("modalCancel").disabled = false;
  resetFormatUI();
  fillClusterOptions();
  if (USB_SPEC) $("modalLabel").value = USB_SPEC.label || "ACURA_TSX";
  $("usbModal").hidden = false;
}

function closeUsbModal() {
  $("usbModal").hidden = true;
  modalDrive = null;
}

function setModalStatus(text) {
  const el = $("modalStatus");
  el.hidden = false;
  el.textContent = text;
}

/* ============================ VPN / network ============================ */

async function loadVpn() {
  const state = $("vpnState");
  try {
    const resp = await fetch("/api/vpn/status");
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    renderVpn(await resp.json());
  } catch (e) {
    renderVpn({
      available: false,
      backend: "networkmanager",
      config_dir: "/home/john/.config/musicsaver/wireguard",
      config_count: 0,
    });
    state.textContent = "VPN status unavailable until the app is restarted.";
  }
}

function renderVpn(s) {
  if (!s) return;
  const setup = $("vpnSetup");
  const rotate = $("vpnRotate");
  const hint = $("rotateIpHint");
  const toggle = $("rotateIp");
  const dirInput = $("vpnConfigDir");

  if (s.config_dir && !dirInput.value) dirInput.value = s.config_dir;

  const summary = s.available
    ? `WireGuard rotation ready (${s.config_count} connection${s.config_count === 1 ? "" : "s"}).`
    : "No imported WireGuard connections yet — add Proton .conf files and press Import configs.";
  $("vpnStatus").innerHTML = "";
  const summaryEl = document.createElement("p");
  summaryEl.className = "muted";
  summaryEl.textContent = summary;
  $("vpnStatus").appendChild(summaryEl);

  // Never disable the opt-in checkbox: the user may tick it regardless, and the
  // job simply falls back to client retries when no VPN connection is ready.
  toggle.disabled = false;

  if (s.available) {
    $("vpnState").textContent =
      `${s.config_count} connection(s) · current: ${s.current_config || "none"} · IP ${s.egress_ip || "unknown"}`;
    setup.hidden = true;
    rotate.disabled = false;
    hint.textContent = `${s.config_count} WireGuard connection(s) ready.`;
  } else {
    $("vpnState").textContent =
      s.backend === "networkmanager"
        ? "No imported WireGuard connections"
        : "NetworkManager unavailable";
    setup.hidden = false;
    setup.textContent =
      "Import WireGuard configs below — each becomes a NetworkManager tunnel with its own DNS.";
    rotate.disabled = true;
    hint.textContent = "No VPN ready — downloads will still retry with other clients.";
  }
}

async function importVpn() {
  const btn = $("vpnImport");
  const out = $("vpnResult");
  btn.disabled = true;
  out.hidden = false;
  out.textContent = "Importing configs…";
  try {
    const resp = await fetch("/api/vpn/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ dir: $("vpnConfigDir").value.trim() }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      out.textContent = "Import failed: " + (data.detail || resp.status);
      return;
    }
    const r = data.result || {};
    const errs = (r.errors || []).length
      ? ` · ${r.errors.length} error(s): ${r.errors[0]}`
      : "";
    out.textContent = `Imported ${r.imported || 0}, skipped ${r.skipped || 0}${errs}`;
  } catch (e) {
    out.textContent = "Import error: " + e;
  } finally {
    loadVpn();
    btn.disabled = false;
  }
}

async function rotateVpn() {
  const btn = $("vpnRotate");
  const out = $("vpnResult");
  btn.disabled = true;
  out.hidden = false;
  out.textContent = "Rotating IP…";
  try {
    const resp = await fetch("/api/vpn/rotate", { method: "POST" });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      out.textContent = "Rotation failed: " + (data.detail || resp.status);
      return;
    }
    if (data.ok) {
      const st = data.status || {};
      out.textContent = `Rotated to ${st.current_config || "next config"} — IP ${st.egress_ip || "unknown"}.`;
    } else {
      const err = (data.status && data.status.last_error) || "unknown error";
      out.textContent = "Rotation failed: " + err;
    }
  } catch (e) {
    out.textContent = "Rotation error: " + e;
  } finally {
    loadVpn();
  }
}

/* ============================ format progress ============================ */

let FORMAT_TOTAL = 0;
let FORMAT_STEPS_TOTAL = 0;

function resetFormatUI() {
  FORMAT_TOTAL = 0;
  FORMAT_STEPS_TOTAL = 0;
  $("modalProgress").hidden = true;
  $("modalSteps").innerHTML = "";
  $("modalBarFill").style.width = "0%";
  $("modalLog").hidden = true;
  $("modalLog").textContent = "";
  $("modalStatus").hidden = true;
  $("modalStatus").textContent = "";
}

function renderSteps(total) {
  if (FORMAT_STEPS_TOTAL === total) return;
  FORMAT_STEPS_TOTAL = total;
  const ol = $("modalSteps");
  ol.innerHTML = "";
  for (let i = 1; i <= total; i += 1) {
    const li = document.createElement("li");
    li.dataset.step = String(i);
    li.textContent = `Step ${i}`;
    ol.appendChild(li);
  }
  $("modalProgress").hidden = false;
}

function setActiveStep(index, label) {
  for (const li of $("modalSteps").children) {
    const n = Number(li.dataset.step);
    if (n < index) {
      li.classList.add("done");
      li.classList.remove("active");
      li.textContent = "✓ " + li.textContent.replace(/^✓\s*/, "");
    } else if (n === index) {
      li.classList.add("active");
      li.classList.remove("done");
      if (label) li.textContent = label;
    }
  }
  setBarPct(Math.round(((index - 1) / Math.max(1, FORMAT_STEPS_TOTAL)) * 100));
}

function markAllStepsDone() {
  for (const li of $("modalSteps").children) {
    li.classList.remove("active");
    li.classList.add("done");
    li.textContent = "✓ " + li.textContent.replace(/^✓\s*/, "");
  }
}

function setBarPct(pct) {
  $("modalBarFill").style.width = `${Math.max(0, Math.min(100, pct))}%`;
}

function appendLog(line) {
  const el = $("modalLog");
  el.hidden = false;
  el.textContent += line + "\n";
  el.scrollTop = el.scrollHeight;
}

async function consumeNdjson(stream, onEvent) {
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buf.indexOf("\n")) >= 0) {
      const line = buf.slice(0, idx).trim();
      buf = buf.slice(idx + 1);
      if (!line) continue;
      try { onEvent(JSON.parse(line)); } catch { /* ignore malformed line */ }
    }
  }
  const tail = buf.trim();
  if (tail) {
    try { onEvent(JSON.parse(tail)); } catch { /* ignore */ }
  }
}

function handleFormatEvent(ev) {
  switch (ev.type) {
    case "start":
      renderSteps(6);
      setActiveStep(1, "Preparing");
      setModalStatus(`Formatting ${ev.device}…`);
      break;
    case "version":
      break;
    case "total":
      FORMAT_TOTAL = ev.bytes || 0;
      break;
    case "step":
      renderSteps(ev.total || 6);
      setActiveStep(ev.index, ev.label);
      setModalStatus(ev.label || `Step ${ev.index}`);
      break;
    case "progress":
      if (ev.total && ev.total > 0) {
        const pct = Math.round((ev.done / ev.total) * 100);
        setBarPct(pct);
        setModalStatus(`Zeroing… ${pct}% (${formatBytes(ev.done)} / ${formatBytes(ev.total)})`);
      }
      break;
    case "log":
      appendLog(ev.line);
      break;
    case "hint":
      appendLog("⚠ " + ev.message);
      break;
    case "drives":
      renderUsb(ev.drives || []);
      break;
    case "done":
      markAllStepsDone();
      setBarPct(100);
      if (ev.dry_run) {
        setModalStatus("Dry run — no changes were made.");
      } else if (ev.ok) {
        setModalStatus(
          `Done — ${modalDrive ? modalDrive.device : "drive"} is now FAT32 ` +
          `(${ev.plan.cluster_bytes}-byte clusters, label ${ev.plan.label}).`
        );
      } else {
        setModalStatus(`Format failed (exit ${ev.returncode}).`);
        if (ev.stdout) appendLog(ev.stdout);
      }
      break;
    case "error":
      setModalStatus("Format failed: " + ev.message);
      break;
    default:
      break;
  }
}

async function doUsbFormat() {
  if (!modalDrive) return;
  const device = modalDrive.device;
  const payload = {
    device,
    confirm: device,
    cluster_bytes: parseInt($("modalCluster").value, 10),
    label: $("modalLabel").value.trim() || "ACURA_TSX",
    erase: $("modalErase").value,
  };
  $("modalFormat").disabled = true;
  $("modalCancel").disabled = true;
  resetFormatUI();
  renderSteps(6);
  setActiveStep(1, "Starting");
  setModalStatus(`Starting format of ${device}…`);
  try {
    const resp = await fetch("/api/usb/format/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}));
      const detail = data.detail;
      const msg = typeof detail === "string" ? detail : (detail && detail.message) || JSON.stringify(detail);
      setModalStatus("Format failed:\n" + msg);
      return;
    }
    await consumeNdjson(resp.body, handleFormatEvent);
  } catch (e) {
    setModalStatus("Format error: " + e);
  } finally {
    $("modalCancel").disabled = false;
    $("modalFormat").disabled = !($("modalConfirm").checked && modalDrive);
  }
}

/* ============================ audio quality ============================ */

function setQualityStatus(text) {
  const el = $("qualityStatus");
  if (!el) return;
  el.hidden = !text;
  el.textContent = text || "";
}

function qualityTargets() {
  const targets = (QUALITY_OPTIONS && QUALITY_OPTIONS.targets) || [];
  if (targets.length) return targets;
  // Backward-compatible fallback: a server that only returns one matrix.
  if (QUALITY_OPTIONS && Array.isArray(QUALITY_OPTIONS.codecs)) {
    return [{
      id: "usb",
      label: "USB flash drive — 2011 TSX",
      description: "Files on a FAT32 stick, decoded by the car.",
      best: QUALITY_OPTIONS.default || {},
      note: "",
      sync_note: "",
      codecs: QUALITY_OPTIONS.codecs,
      hidden: QUALITY_OPTIONS.hidden || [],
    }];
  }
  return [];
}

function qualityTargetMeta() {
  const targets = qualityTargets();
  return targets.find((target) => target.id === QUALITY_TARGET) || targets[0] || null;
}

function qualityCodecs() {
  const target = qualityTargetMeta();
  return (target && target.codecs) || (QUALITY_OPTIONS && QUALITY_OPTIONS.codecs) || [];
}

function qualityCodec() {
  return qualityCodecs().find((codec) => codec.id === QUALITY_SELECTION.codec) || null;
}

function qualitySampleRateMeta(hz) {
  if (!QUALITY_OPTIONS) return null;
  return (QUALITY_OPTIONS.sample_rates || []).find(
    (rate) => Number(rate.hz) === Number(hz)
  ) || null;
}

function qualityPayload() {
  return {
    target: QUALITY_TARGET,
    codec: QUALITY_SELECTION.codec,
    bitrate_kbps: Number(QUALITY_SELECTION.bitrate_kbps) || 0,
    sample_rate: Number(QUALITY_SELECTION.sample_rate) || 0,
  };
}

/**
 * The target's one-click "best audible" selection. It is the highest tier the
 * target can play that still has a human-distinguishable benefit; the server's
 * hidden list explains why the hardware's numeric maximum (MP3 320, ALAC) is
 * deliberately not offered.
 */
function applyTargetBest() {
  const target = qualityTargetMeta();
  const best = target && target.best;
  if (!best) return;
  const codecs = qualityCodecs();
  if (best.codec && codecs.some((codec) => codec.id === best.codec)) {
    QUALITY_SELECTION.codec = best.codec;
  }
  if (best.bitrate_kbps) {
    QUALITY_SELECTION.bitrate_kbps = Number(best.bitrate_kbps) || 0;
  }
  if (best.sample_rate) {
    QUALITY_SELECTION.sample_rate = Number(best.sample_rate) || 0;
  }
  reconcileQualitySelection();
}

function addOption(select, value, label) {
  const option = document.createElement("option");
  option.value = String(value);
  option.textContent = label;
  select.appendChild(option);
  return option;
}

function bitrateChoices(codec) {
  return (codec.bitrates || []).map((tier) =>
    typeof tier === "object" ? tier : { kbps: Number(tier), label: `${tier} kbps` }
  );
}

function sampleRateChoices(codec) {
  return (codec.sample_rates || []).map((hz) => {
    const meta = qualitySampleRateMeta(hz);
    return { hz: Number(hz), label: meta ? meta.label : `${hz} Hz` };
  });
}

/**
 * Keep the current selection valid for the selected codec. A format switch can
 * drop a bitrate tier or a sample rate (WMA, for example, offers no 48 kHz), so
 * an invalid pairing is corrected before it is ever rendered.
 */
function reconcileQualitySelection() {
  const codecs = qualityCodecs();
  if (!codecs.length) return;
  if (!codecs.some((codec) => codec.id === QUALITY_SELECTION.codec)) {
    QUALITY_SELECTION.codec = codecs[0].id;
  }
  const codec = qualityCodec();
  if (!codec) return;
  const bitrates = bitrateChoices(codec).map((tier) => Number(tier.kbps));
  if (!bitrates.includes(Number(QUALITY_SELECTION.bitrate_kbps))) {
    QUALITY_SELECTION.bitrate_kbps = Number(codec.recommended_bitrate_kbps)
      || bitrates[bitrates.length - 1] || 0;
  }
  const rates = sampleRateChoices(codec).map((rate) => rate.hz);
  const targetBest = (qualityTargetMeta() || {}).best || {};
  const fallback = Number(targetBest.sample_rate)
    || Number((QUALITY_OPTIONS.default || {}).sample_rate) || 0;
  if (!rates.includes(Number(QUALITY_SELECTION.sample_rate))) {
    QUALITY_SELECTION.sample_rate = rates.includes(fallback) ? fallback : rates[0];
  }
}

function renderQualityOptions() {
  const formatSelect = $("qualityFormat");
  const bitrateSelect = $("qualityBitrate");
  const rateSelect = $("qualitySampleRate");
  if (!formatSelect || !bitrateSelect || !rateSelect) return;

  const targets = qualityTargets();
  const targetSelect = $("qualityTarget");
  if (targetSelect) {
    targetSelect.innerHTML = "";
    for (const target of targets) addOption(targetSelect, target.id, target.label);
    if (!targets.some((target) => target.id === QUALITY_TARGET) && targets.length) {
      QUALITY_TARGET = targets[0].id;
    }
    targetSelect.value = QUALITY_TARGET;
    targetSelect.disabled = !targets.length;
  }

  const target = qualityTargetMeta();
  const targetHint = $("qualityTargetHint");
  if (targetHint) targetHint.textContent = target ? target.description || "" : "";
  const targetNote = $("qualityTargetNote");
  if (targetNote) targetNote.textContent = target ? target.note || "" : "";
  const syncNote = $("qualitySyncNote");
  if (syncNote) {
    syncNote.hidden = !(target && target.sync_note);
    syncNote.textContent = target ? target.sync_note || "" : "";
  }

  const maxToggle = $("qualityMax");
  if (maxToggle) maxToggle.checked = QUALITY_MAX;
  if (QUALITY_MAX) applyTargetBest();
  else reconcileQualitySelection();

  const choices = qualityCodecs();
  formatSelect.innerHTML = "";
  for (const codec of choices) addOption(formatSelect, codec.id, codec.label);
  formatSelect.value = QUALITY_SELECTION.codec;
  formatSelect.disabled = QUALITY_MAX || !choices.length;

  const codec = qualityCodec();
  bitrateSelect.innerHTML = "";
  rateSelect.innerHTML = "";
  if (!codec) {
    bitrateSelect.disabled = true;
    rateSelect.disabled = true;
    updateQualityPresentation();
    return;
  }

  const tiers = bitrateChoices(codec);
  const rates = sampleRateChoices(codec);
  bitrateSelect.disabled = QUALITY_MAX || !tiers.length;
  rateSelect.disabled = QUALITY_MAX || !rates.length;

  for (const tier of tiers) {
    addOption(bitrateSelect, tier.kbps, tier.label || `${tier.kbps} kbps`);
  }
  bitrateSelect.value = String(QUALITY_SELECTION.bitrate_kbps);

  for (const rate of rates) {
    addOption(rateSelect, rate.hz, rate.label);
  }
  rateSelect.value = String(QUALITY_SELECTION.sample_rate);

  updateQualityPresentation();
}

function updateQualityPresentation() {
  const codec = qualityCodec();
  if (!codec) return;
  const target = qualityTargetMeta();
  const kbps = Number(QUALITY_SELECTION.bitrate_kbps) || 0;
  const rate = qualitySampleRateMeta(QUALITY_SELECTION.sample_rate);
  const rateLabel = rate ? rate.label : `${QUALITY_SELECTION.sample_rate} Hz`;
  // 4 minutes at a constant bitrate; 1 kbps for 4 min is 0.03 MB.
  const mb = (kbps * 4 * 60) / 8 / 1000;
  const prefix = target ? `${target.label} · ` : "";
  $("qualitySummary").textContent =
    `${prefix}${codec.label} · ${kbps} kbps · ${rateLabel} · stereo · ` +
    `≈${mb.toFixed(1)} MB per 4-minute song`;
  $("qualityFormatHint").textContent = codec.note || "";
  $("qualitySampleRateHint").textContent = rate ? rate.note || "" : "";

  const policy = (QUALITY_OPTIONS && QUALITY_OPTIONS.policy) || {};
  $("qualityPolicyNote").textContent =
    "Only the selected target's playable options are shown; incompatible " +
    "combinations are locked out. " +
    (policy.statement || "");
  renderHiddenQualityOptions();
}

/**
 * Render the server's explanations for the options it deliberately omits.
 * The omitted labels themselves come from the payload — the UI never defines
 * a hidden setting itself, so one can never become selectable.
 */
function renderHiddenQualityOptions() {
  const details = $("qualityHidden");
  const list = $("qualityHiddenList");
  if (!details || !list) return;
  const target = qualityTargetMeta();
  const hidden = (target && target.hidden)
    || (QUALITY_OPTIONS && QUALITY_OPTIONS.hidden)
    || [];
  list.innerHTML = "";
  details.hidden = !hidden.length;
  for (const item of hidden) {
    const li = document.createElement("li");
    const name = document.createElement("strong");
    name.textContent = item.option || "";
    const reason = document.createElement("span");
    reason.textContent = item.reason ? ` — ${item.reason}` : "";
    li.append(name, reason);
    list.appendChild(li);
  }
}

function onQualityFormatChange() {
  QUALITY_SELECTION.codec = $("qualityFormat").value;
  reconcileQualitySelection();
  renderQualityOptions();
}

function onQualityBitrateChange() {
  QUALITY_SELECTION.bitrate_kbps = Number($("qualityBitrate").value) || 0;
  updateQualityPresentation();
}

function onQualitySampleRateChange() {
  QUALITY_SELECTION.sample_rate = Number($("qualitySampleRate").value) || 0;
  updateQualityPresentation();
}

function onQualityTargetChange() {
  QUALITY_TARGET = $("qualityTarget").value;
  if (QUALITY_MAX) applyTargetBest();
  else reconcileQualitySelection();
  renderQualityOptions();
}

function onQualityMaxChange() {
  QUALITY_MAX = $("qualityMax").checked;
  if (QUALITY_MAX) applyTargetBest();
  renderQualityOptions();
}

async function loadQualityOptions() {
  setQualityStatus("Loading audio quality options...");
  try {
    const resp = await fetch("/api/audio/options");
    const data = await resp.json().catch(() => ({}));
    const hasTargets = Array.isArray(data.targets) && data.targets.length;
    const hasCodecs = Array.isArray(data.codecs) && data.codecs.length;
    if (!resp.ok || (!hasTargets && !hasCodecs)) {
      const detail = data && data.detail;
      throw new Error(
        typeof detail === "string" ? detail : `HTTP ${resp.status}`
      );
    }
    QUALITY_OPTIONS = data;
    QUALITY_TARGET = data.default_target
      || (hasTargets ? data.targets[0].id : "usb");
    QUALITY_MAX = true;
    const target = qualityTargetMeta();
    const defaults = (target && target.best) || data.default || {};
    QUALITY_SELECTION = {
      codec: defaults.codec || (qualityCodecs()[0] || {}).id || "",
      bitrate_kbps: Number(defaults.bitrate_kbps) || 0,
      sample_rate: Number(defaults.sample_rate) || 0,
    };
    reconcileQualitySelection();
    renderQualityOptions();
    setQualityStatus("");
  } catch (e) {
    setQualityStatus("Could not load audio quality options: " + e.message);
  }
}

/* ============================ convert ============================ */

function csvFormData() {
  const fd = new FormData();
  const file = $("csvFile").files[0];
  if (file) fd.append("csv", file);
  const path = $("csvPath").value.trim();
  if (path) fd.append("csv_path", path);
  return fd;
}

function showStartError(msg) {
  const el = $("startError");
  if (!msg) {
    el.hidden = true;
    el.textContent = "";
    return;
  }
  el.hidden = false;
  el.textContent = msg;
}

/**
 * Compact, truthful summary of the curation settings the server actually used.
 * With curation off the configured rules are reported as *not applied* — this
 * line must never make an ignored filter look active.
 */
function showCurationState(curation) {
  const el = $("curationState");
  if (!el) return;
  if (!curation || typeof curation !== "object") {
    el.hidden = true;
    el.textContent = "";
    return;
  }
  const blocked = Array.isArray(curation.blocked_genres) ? curation.blocked_genres : [];
  const ignored = Array.isArray(curation.ignored_blocked_genres)
    ? curation.ignored_blocked_genres
    : [];
  let text;
  if (curation.applied === false) {
    const genres = ignored.length
      ? `${ignored.join("/")} genre blocking and keyword/artist rules not applied`
      : "keyword/artist and genre rules not applied";
    text = `Curation off — ${genres}.`;
  } else {
    const dropped = Number(curation.dropped || 0);
    const droppedText = dropped === 1 ? "1 filler row dropped" : `${dropped} filler rows dropped`;
    const genreText = blocked.length
      ? `blocking ${blocked.join(", ")}`
      : "no blocked genres";
    text = `Curation on — ${droppedText} by keyword/artist; ${genreText}.`;
  }
  el.hidden = false;
  el.textContent = text;
}

async function inspectCsv() {
  const out = $("inspectOut");
  out.hidden = false;
  out.textContent = "Inspecting…";
  try {
    const resp = await fetch("/api/inspect", { method: "POST", body: csvFormData() });
    if (!resp.ok) {
      out.textContent = "Error: " + (await resp.text());
      return;
    }
    out.textContent = JSON.stringify(await resp.json(), null, 2);
  } catch (e) {
    out.textContent = "Error: " + e;
  }
}

function showProgress() {
  $("progressBody").hidden = false;
  $("progressEmpty").hidden = true;
}

function hideCancel() {
  $("cancelBtn").hidden = true;
  $("cancelBtn").disabled = false;
}

function resetProgress(total) {
  _counts = { total, processed: 0, completed: 0, failed: 0 };
  $("progressCard").hidden = false;
  $("trackList").innerHTML = "";
  $("reportLink").hidden = true;
  $("cTotal").textContent = total;
  $("jobState").textContent = "starting…";
  $("cancelBtn").hidden = false;
  $("cancelBtn").disabled = false;
  showProgress();
  updateCounters();
}

function updateCounters() {
  $("cProc").textContent = _counts.processed;
  $("cDone").textContent = _counts.completed;
  $("cFail").textContent = _counts.failed;
  const pct = _counts.total ? Math.round((_counts.processed / _counts.total) * 100) : 0;
  $("barFill").style.width = pct + "%";
  return pct;
}

function addTrack(r) {
  const row = document.createElement("div");
  row.className = "track " + (r.status || "");
  row.dataset.index = String(r.row_index);

  const dot = document.createElement("span");
  dot.className = "dot";

  const label = document.createElement("span");
  label.className = "label";
  label.textContent = r.label || "";

  const status = document.createElement("span");
  status.className = "status";
  let line = r.error
    ? `${r.status}: ${r.error}`
    : `${r.status} · ${r.provenance || ""} ${Math.round((r.confidence || 0) * 100)}%`;
  if (r.usb_path) line += " → USB";
  else if (r.usb_error) line += " ⚠ USB: " + r.usb_error;
  status.textContent = line;

  row.append(dot, label, status);
  $("trackList").prepend(row);

  _counts.processed += 1;
  if (r.status === "completed") _counts.completed += 1;
  if (r.status === "failed") _counts.failed += 1;
  updateCounters();
}

function updateTrackUsb(r) {
  const row = $("trackList").querySelector(`.track[data-index="${r.row_index}"]`);
  if (!row) return;
  const status = row.querySelector(".status");
  if (!status) return;
  let line = r.error
    ? `${r.status}: ${r.error}`
    : `${r.status} · ${r.provenance || ""} ${Math.round((r.confidence || 0) * 100)}%`;
  if (r.usb_path) line += " → USB";
  else if (r.usb_error) line += " ⚠ USB: " + r.usb_error;
  status.textContent = line;
}

/**
 * Consume an existing job's SSE stream. Both the Convert and Search tabs use
 * this one function; each supplies display handlers, so the stream handling is
 * never duplicated.
 */
function streamJob(jobId, handlers) {
  const h = handlers || {};
  const es = new EventSource(`/api/jobs/${jobId}/events`);
  es.onmessage = (e) => {
    let ev;
    try {
      ev = JSON.parse(e.data);
    } catch {
      return;
    }
    if (ev.type === "start") {
      if (h.onStart) h.onStart(ev);
    } else if (ev.type === "progress") {
      if (h.onProgress) h.onProgress(ev);
    } else if (ev.type === "transfer") {
      if (h.onTransfer) h.onTransfer(ev);
    } else if (ev.type === "done") {
      if (h.onDone) h.onDone(ev);
      es.close();
    } else if (ev.type === "error") {
      if (h.onError) h.onError(ev);
      es.close();
    }
  };
  es.onerror = () => {
    es.close();
    if (h.onError) h.onError({ error: "event stream closed" });
  };
  return es;
}

function connect(jobId) {
  jobPillTab = "convert";
  streamJob(jobId, {
    onStart(ev) {
      $("jobState").textContent = ev.usb_root
        ? "running... (copying to USB as files finish)"
        : "running... (no USB mounted - copy skipped)";
      $("cTotal").textContent = ev.total;
      setJobPill(`Converting... 0/${ev.total}`, "running");
    },
    onProgress(ev) {
      addTrack(ev.result);
      const pct = updateCounters();
      setJobPill(`Converting ${_counts.processed}/${_counts.total} | ${pct}%`, "running");
      if (ev.queued) $("jobState").textContent = `running... (${ev.queued} queued for USB)`;
    },
    onTransfer(ev) {
      updateTrackUsb(ev.result);
      $("jobState").textContent = ev.queued
        ? `running... (${ev.queued} queued for USB)`
        : "running... (copying to USB as files finish)";
    },
    onDone(ev) {
      activeJobId = null;
      hideCancel();
      let state = ev.halted
        ? "stopped"
        : "completed" + (ev.warning ? " | warning: " + ev.warning : "");
      const vlc = ev.vlc || (ev.summary && ev.summary.vlc);
      if (vlc && vlc.updated) state += ` | VLC +${vlc.added}`;
      $("jobState").textContent = state;
      const link = $("reportLink");
      link.hidden = false;
      link.href = `/api/jobs/${jobId}/report`;
      $("startBtn").disabled = false;
      setJobPill(
        ev.halted ? "Stopped" : `Done - ${_counts.completed} tracks`,
        ev.halted ? "failed" : "done"
      );
    },
    onError(ev) {
      activeJobId = null;
      hideCancel();
      $("jobState").textContent = "failed: " + ((ev && ev.error) || "unknown");
      $("startBtn").disabled = false;
      setJobPill("Conversion failed", "failed");
    },
  });
}

async function cancelJob() {
  if (!activeJobId) return;
  $("cancelBtn").disabled = true;
  try {
    await fetch(`/api/jobs/${activeJobId}/halt`, { method: "POST" });
  } catch (e) {
    /* ignore */
  }
}

async function startJob() {
  showStartError("");
  showCurationState(null);
  if (!QUALITY_OPTIONS) {
    showStartError("Audio quality options are still loading. Try again in a moment.");
    return;
  }
  const fd = csvFormData();
  if (!fd.has("csv") && !fd.has("csv_path")) {
    showStartError("Choose a playlist file or a path on this computer first.");
    return;
  }
  const quality = qualityPayload();
  fd.append("source_dir", $("sourceDir").value.trim());
  fd.append("output_dir", $("outputDir").value.trim());
  fd.append("target", quality.target);
  fd.append("codec", quality.codec);
  fd.append("bitrate_kbps", String(quality.bitrate_kbps));
  fd.append("sample_rate", String(quality.sample_rate));
  fd.append("enable_download", $("enableDownload").checked ? "true" : "false");
  fd.append("transfer_to_usb", $("transferToUsb").checked ? "true" : "false");
  fd.append("rotate_ip", $("rotateIp").checked ? "true" : "false");
  // Curation is one switch on the server: off means no keyword/artist/genre
  // drop at all. The checkbox state only lives while the page is open.
  fd.append("apply_curation", $("applyCuration").checked ? "true" : "false");

  $("startBtn").disabled = true;
  try {
    const resp = await fetch("/api/jobs", { method: "POST", body: fd });
    if (!resp.ok) {
      showStartError("Could not start: " + (await resp.text()));
      $("startBtn").disabled = false;
      return;
    }
    const data = await resp.json();
    showCurationState(data.curation);
    activeJobId = data.job_id;
    resetProgress(data.summary.tracks);
    setJobPill(`Converting... 0/${data.summary.tracks}`, "running");
    connect(data.job_id);
  } catch (e) {
    showStartError("Error: " + e);
    $("startBtn").disabled = false;
  }
}

/* ============================ search ============================ */

function setSearchMode(mode) {
  if (mode !== "catalogue" && mode !== "library") return;
  const changed = mode !== SEARCH_MODE;
  SEARCH_MODE = mode;
  const buttons = {
    catalogue: "searchModeCatalogue",
    library: "searchModeLibrary",
  };
  for (const [key, id] of Object.entries(buttons)) {
    const button = $(id);
    if (!button) continue;
    const active = key === mode;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", active ? "true" : "false");
  }
  $("searchQuery").placeholder = isLibrarySearch()
    ? "Song, artist, album or folder in your library"
    : "Song or artist, e.g. Kendrick Lamar GNX";
  $("searchSourceHint").textContent = isLibrarySearch()
    ? "Searches the Output folder from the Convert tab and plays files straight from disk."
    : "Searches an online catalogue and previews through the server.";
  if (!changed) return;
  stopSearchPreview();
  SEARCH_RESULTS = [];
  SEARCH_SELECTED.clear();
  SEARCH_OWNED.clear();
  renderSearchResults();
  setSearchStatus("");
}

function setSearchStatus(text) {
  const el = $("searchStatus");
  if (!text) {
    el.hidden = true;
    el.textContent = "";
    return;
  }
  el.hidden = false;
  el.textContent = text;
}

function formatSearchDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  const minutes = Math.floor(total / 60);
  const rest = total % 60;
  return `${minutes}:${String(rest).padStart(2, "0")}`;
}

function searchMetaText(row) {
  const parts = [];
  if (row.album) parts.push(row.album);
  if (row.year) parts.push(String(row.year));
  if (row.duration_s) parts.push(formatSearchDuration(row.duration_s));
  return parts.join(" | ");
}

/** Library rows: album | duration | bitrate | size (fields the scan provides). */
function libraryMetaText(row) {
  const parts = [];
  if (row.album) parts.push(row.album);
  if (row.duration_s) parts.push(formatSearchDuration(row.duration_s));
  const bitrate = Number(row.bitrate);
  if (bitrate > 0) parts.push(`${Math.round(bitrate / 1000)} kbps`);
  if (row.size_bytes) parts.push(formatBytes(row.size_bytes));
  return parts.join(" | ");
}

function rowMetaText(row) {
  return isLibrarySearch() ? libraryMetaText(row) : searchMetaText(row);
}

/** True when a row can be played: local files use audio_url, catalogue rows preview_url. */
function previewAvailable(row) {
  return Boolean(row.audio_url || row.preview_url);
}

function rowPreviewSource(row) {
  if (row.audio_url) return row.audio_url;
  if (row.preview_url) {
    // The browser never sees the remote URL: it goes through this server's
    // SSRF-guarded preview proxy.
    return "/api/preview?src=" + encodeURIComponent(row.preview_url);
  }
  return "";
}

function artPlaceholder(text) {
  const span = document.createElement("span");
  span.className = "search-art";
  span.textContent = text;
  return span;
}

function isOwned(row) {
  return SEARCH_OWNED.has(row.id) || row.owned === true;
}

function markOwnedByLabel(label) {
  if (!label) return;
  for (const row of SEARCH_RESULTS) {
    if (`${row.artist} - ${row.title}` === label) SEARCH_OWNED.add(row.id);
  }
}

function updateSearchFooter() {
  const selected = SEARCH_RESULTS.filter((row) => SEARCH_SELECTED.has(row.id));
  const count = selected.length;
  $("searchSelected").textContent = `${count} selected`;
  const add = $("searchAdd");
  add.textContent = count === 1 ? "Add 1 to library" : `Add ${count} to library`;
  add.disabled = count === 0;
  const allShown = SEARCH_RESULTS.length > 0
    && SEARCH_RESULTS.every((row) => SEARCH_SELECTED.has(row.id));
  $("searchSelectAll").textContent = allShown ? "Clear selection" : "Select all shown";
}

function setSearchPlaying(id) {
  SEARCH_PLAYING_ID = id;
  for (const row of document.querySelectorAll(".search-result")) {
    const playing = row.dataset.id === id;
    row.classList.toggle("playing", playing);
    const button = row.querySelector(".preview-toggle");
    if (button && !button.disabled) button.textContent = playing ? "Pause" : "Play";
  }
}

function stopSearchPreview() {
  const audio = $("searchAudio");
  if (!audio.paused) audio.pause();
  audio.removeAttribute("src");
  audio.load();
  audio.hidden = true;
  setSearchPlaying(null);
}

function toggleSearchPreview(row) {
  const source = rowPreviewSource(row);
  if (!source) return;
  const audio = $("searchAudio");
  if (SEARCH_PLAYING_ID === row.id) {
    stopSearchPreview();
    return;
  }
  audio.pause();
  audio.hidden = false;
  audio.src = source;
  setSearchPlaying(row.id);
  audio.play().catch(() => {
    stopSearchPreview();
    setSearchStatus("Could not play that preview.");
  });
}

function renderSearchResults() {
  const list = $("searchResults");
  list.innerHTML = "";
  const footer = $("searchFooter");
  const libraryMode = isLibrarySearch();
  if (!SEARCH_RESULTS.length) {
    footer.hidden = true;
    return;
  }
  for (const row of SEARCH_RESULTS) {
    const item = document.createElement("div");
    item.className = "search-result"
      + (!libraryMode && isOwned(row) ? " owned" : "")
      + (SEARCH_PLAYING_ID === row.id ? " playing" : "");
    item.dataset.id = String(row.id);

    if (row.artwork_url) {
      const image = document.createElement("img");
      image.className = "search-art";
      image.alt = "";
      image.loading = "lazy";
      image.src = row.artwork_url;
      image.addEventListener("error", () => image.replaceWith(artPlaceholder("art")));
      item.appendChild(image);
    } else {
      item.appendChild(artPlaceholder("no art"));
    }

    const info = document.createElement("div");
    info.className = "search-info";
    const title = document.createElement("span");
    title.className = "search-title";
    title.textContent = `${row.artist} - ${row.title}`;
    const meta = document.createElement("span");
    meta.className = "search-meta";
    meta.textContent = rowMetaText(row);
    info.append(title, meta);
    item.appendChild(info);

    if (!libraryMode && isOwned(row)) {
      const owned = document.createElement("span");
      owned.className = "badge ok";
      owned.textContent = "already in library";
      item.appendChild(owned);
    }

    const actions = document.createElement("div");
    actions.className = "search-actions";

    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "secondary small preview-toggle";
    toggle.textContent = SEARCH_PLAYING_ID === row.id ? "Pause" : "Play";
    toggle.disabled = !previewAvailable(row);
    if (toggle.disabled) {
      toggle.title = libraryMode ? "No playable file for this row" : "No preview available";
    }
    toggle.addEventListener("click", () => toggleSearchPreview(row));
    actions.appendChild(toggle);

    // Library rows are already on disk: selection and add-to-library only make
    // sense for catalogue results, so no checkbox is rendered here.
    if (!libraryMode) {
      const check = document.createElement("input");
      check.type = "checkbox";
      check.checked = SEARCH_SELECTED.has(row.id);
      check.setAttribute("aria-label", `Select ${row.artist} - ${row.title}`);
      check.addEventListener("change", () => {
        if (check.checked) SEARCH_SELECTED.add(row.id);
        else SEARCH_SELECTED.delete(row.id);
        updateSearchFooter();
      });
      actions.appendChild(check);
    }

    item.appendChild(actions);
    list.appendChild(item);
  }
  footer.hidden = libraryMode;
  updateSearchFooter();
}

function toggleSelectAllShown() {
  const allShown = SEARCH_RESULTS.length > 0
    && SEARCH_RESULTS.every((row) => SEARCH_SELECTED.has(row.id));
  SEARCH_SELECTED.clear();
  if (!allShown) {
    for (const row of SEARCH_RESULTS) SEARCH_SELECTED.add(row.id);
  }
  renderSearchResults();
}

async function runSearch() {
  const query = $("searchQuery").value.trim();
  const libraryMode = isLibrarySearch();
  if (!query && !libraryMode) {
    setSearchStatus("Type a song or artist to search.");
    return;
  }
  const root = $("outputDir").value.trim();
  stopSearchPreview();
  SEARCH_SELECTED.clear();
  SEARCH_OWNED.clear();
  $("searchResults").innerHTML = "";
  $("searchFooter").hidden = true;
  $("searchBtn").disabled = true;
  setSearchStatus(
    libraryMode
      ? `Searching ${root || "the library folder"}...`
      : "Searching..."
  );
  try {
    const url = libraryMode
      ? `/api/library/search?q=${encodeURIComponent(query)}` +
        `&root=${encodeURIComponent(root)}&limit=50`
      : `/api/search?q=${encodeURIComponent(query)}&limit=20`;
    const resp = await fetch(url);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const detail = data.detail;
      SEARCH_RESULTS = [];
      renderSearchResults();
      const message = typeof detail === "string" ? detail : "HTTP " + resp.status;
      setSearchStatus(
        (libraryMode ? "Library search failed: " : "Search failed: ") + message
      );
      return;
    }
    SEARCH_RESULTS = data.results || [];

    if (libraryMode) {
      renderSearchResults();
      const shown = SEARCH_RESULTS.length;
      const total = Number(data.total) || shown;
      const folder = data.root || root || "the library folder";
      const suffix = data.cached ? " (cached)" : "";
      if (!shown) {
        setSearchStatus(
          query
            ? `No songs in ${folder} match "${query}".`
            : `No audio files found in ${folder}.`
        );
      } else if (query) {
        setSearchStatus(
          `${shown} of ${total} song(s) in ${folder} match "${query}"${suffix}.`
        );
      } else {
        setSearchStatus(`Showing ${shown} of ${total} song(s) in ${folder}${suffix}.`);
      }
      return;
    }

    const sources = data.sources || {};
    const provider = sources.deezer ? "Deezer" : "iTunes";
    const suffix = data.cached ? " (cached)" : "";
    if (!SEARCH_RESULTS.length) {
      setSearchStatus(`No results for "${query}".`);
    } else {
      setSearchStatus(
        `${SEARCH_RESULTS.length} result(s) from ${provider}${suffix}.`
      );
    }
    renderSearchResults();
  } catch (e) {
    SEARCH_RESULTS = [];
    renderSearchResults();
    setSearchStatus("Search error: " + e);
  } finally {
    $("searchBtn").disabled = false;
  }
}

function addSearchProgressLine(status, label, detail, rowIndex) {
  const row = document.createElement("div");
  row.className = "track " + (status || "");
  if (rowIndex !== undefined && rowIndex !== null) {
    row.dataset.index = String(rowIndex);
  }
  const dot = document.createElement("span");
  dot.className = "dot";
  const labelEl = document.createElement("span");
  labelEl.className = "label";
  labelEl.textContent = label || "";
  const statusEl = document.createElement("span");
  statusEl.className = "status";
  statusEl.textContent = detail || status || "";
  row.append(dot, labelEl, statusEl);
  $("searchTrackList").prepend(row);

  SEARCH_COUNTS.processed += 1;
  if (status === "completed") {
    SEARCH_COUNTS.completed += 1;
    markOwnedByLabel(label);
  }
  if (status === "failed") SEARCH_COUNTS.failed += 1;
}

function showSearchSummary(text) {
  const el = $("searchSummary");
  el.hidden = false;
  el.textContent = text;
}

function connectSearchJob(jobId, accepted) {
  jobPillTab = "search";
  streamJob(jobId, {
    onStart(ev) {
      const total = ev.total || accepted || 0;
      SEARCH_COUNTS.total = total;
      $("searchJobState").textContent = `running... 0/${total}`;
      setJobPill(`Adding... 0/${total}`, "running");
    },
    onProgress(ev) {
      const result = ev.result || {};
      addSearchProgressLine(
        result.status || "unknown",
        result.label || "",
        result.error || result.status || "",
        result.row_index
      );
      $("searchJobState").textContent =
        `running... ${ev.index || SEARCH_COUNTS.processed}/${ev.total || SEARCH_COUNTS.total}`;
      setJobPill(
        `Adding ${SEARCH_COUNTS.processed}/${SEARCH_COUNTS.total}`,
        "running"
      );
    },
    onDone(ev) {
      activeSearchJobId = null;
      $("searchCancel").hidden = true;
      const summary = ev.summary || {};
      let text = `Done - ${summary.completed || 0} completed, ${summary.failed || 0} failed`;
      if (summary.duplicates) text += `, ${summary.duplicates} duplicate(s)`;
      if (summary.skipped) text += `, ${summary.skipped} skipped`;
      text += ".";
      const vlc = ev.vlc || summary.vlc;
      if (vlc) {
        text += vlc.updated
          ? ` VLC library updated (+${vlc.added}).`
          : ` VLC library not updated: ${vlc.reason}.`;
      }
      $("searchJobState").textContent = ev.halted ? "stopped" : "completed";
      showSearchSummary(text);
      setJobPill(
        ev.halted ? "Stopped" : `Added ${summary.completed || 0} track(s)`,
        ev.halted ? "failed" : "done"
      );
      renderSearchResults();
    },
    onError(ev) {
      activeSearchJobId = null;
      $("searchCancel").hidden = true;
      $("searchJobState").textContent = "failed";
      showSearchSummary("Job failed: " + ((ev && ev.error) || "unknown error"));
      setJobPill("Add to library failed", "failed");
    },
  });
}

async function addSelectedToLibrary() {
  if (isLibrarySearch()) return;
  if (!QUALITY_OPTIONS) {
    setSearchStatus("Audio quality options are still loading. Try again in a moment.");
    return;
  }
  const items = SEARCH_RESULTS.filter((row) => SEARCH_SELECTED.has(row.id));
  if (!items.length) return;

  const button = $("searchAdd");
  button.disabled = true;
  stopSearchPreview();
  $("searchProgressCard").hidden = false;
  $("searchTrackList").innerHTML = "";
  $("searchSummary").hidden = true;
  $("searchSummary").textContent = "";
  $("searchCancel").hidden = true;
  $("searchJobState").textContent = "starting...";
  SEARCH_COUNTS = { total: items.length, processed: 0, completed: 0, failed: 0 };
  setSearchStatus(`Adding ${items.length} track(s)...`);

  try {
    const resp = await fetch("/api/library/add", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        items,
        quality: qualityPayload(),
        force: false,
      }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const detail = data.detail;
      setSearchStatus(
        "Could not add: " + (typeof detail === "string" ? detail : "HTTP " + resp.status)
      );
      $("searchJobState").textContent = "not started";
      return;
    }

    const skipped = data.skipped || [];
    for (const item of skipped) {
      addSearchProgressLine("skipped", item.label || "", item.reason || "skipped");
      if (item.reason === "already in library") markOwnedByLabel(item.label);
    }

    if (!data.job_id) {
      $("searchJobState").textContent = "nothing to add";
      showSearchSummary(`Nothing added - ${skipped.length} row(s) skipped.`);
      SEARCH_SELECTED.clear();
      renderSearchResults();
      return;
    }

    activeSearchJobId = data.job_id;
    jobPillTab = "search";
    // Skipped rows above are pre-job feedback; the counters track the job only.
    SEARCH_COUNTS = {
      total: data.accepted || items.length,
      processed: 0,
      completed: 0,
      failed: 0,
    };
    $("searchCancel").hidden = false;
    $("searchJobState").textContent = "running...";
    setJobPill(`Adding... 0/${SEARCH_COUNTS.total}`, "running");
    SEARCH_SELECTED.clear();
    renderSearchResults();
    connectSearchJob(data.job_id, data.accepted || items.length);
  } catch (e) {
    setSearchStatus("Add error: " + e);
    $("searchJobState").textContent = "failed";
  } finally {
    updateSearchFooter();
  }
}

async function cancelSearchJob() {
  if (!activeSearchJobId) return;
  $("searchCancel").disabled = true;
  try {
    await fetch(`/api/jobs/${activeSearchJobId}/halt`, { method: "POST" });
  } catch {
    /* ignore */
  } finally {
    $("searchCancel").disabled = false;
  }
}

async function transferOutputToUsb() {
  const btn = $("usbTransfer");
  const state = $("usbTransferState");
  btn.disabled = true;
  state.hidden = false;
  state.textContent = "Copying audio to USB…";
  try {
    const resp = await fetch("/api/usb/transfer", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ output_dir: $("outputDir").value.trim(), layout: "car" }),
    });
    if (!resp.ok) {
      state.textContent = "Transfer failed (HTTP " + resp.status + ").";
      return;
    }
    await consumeNdjson(resp.body, (ev) => {
      if (ev.type === "start") {
        const cap = ev.capacity || {};
        const warn = (cap.violations || []).length
          ? `Over car limits (${cap.violations.join("; ")}) — repacking into Disc folders…`
          : "Copying";
        state.textContent = `${warn} → ${ev.usb_root}`;
      } else if (ev.type === "file") {
        state.textContent = `${ev.folder ? ev.folder + " · " : ""}${ev.index}/${ev.total} · ${ev.status} · ${ev.name}`;
      } else if (ev.type === "done") {
        state.textContent =
          `Done — ${ev.copied} copied, ${ev.skipped} already present` +
          (ev.truncated ? `, ${ev.truncated} over the 700-file cap skipped` : "") +
          (ev.errors && ev.errors.length ? `, ${ev.errors.length} errors` : "") + ".";
      } else if (ev.type === "error") {
        state.textContent = "Transfer failed: " + ev.message;
      } else if (ev.type === "drives") {
        renderUsb(ev.drives || []);
      }
    });
  } catch (e) {
    state.textContent = "Transfer error: " + e;
  } finally {
    btn.disabled = false;
  }
}

async function fillUsb() {
  const btn = $("usbFill");
  const state = $("usbFillState");
  btn.disabled = true;
  state.hidden = false;
  state.textContent = "Checking which songs are already on the drive…";
  try {
    const resp = await fetch("/api/usb/fill", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        output_dir: $("outputDir").value.trim(),
        order: "newest",
      }),
    });
    if (!resp.ok) {
      state.textContent = "Adding songs failed (HTTP " + resp.status + ").";
      return;
    }
    await consumeNdjson(resp.body, (ev) => {
      if (ev.type === "start") {
        const limit = ev.max_files || 700;
        if (!ev.planned) {
          if (ev.remaining === 0) {
            state.textContent = `The drive is already full — ${ev.existing} of ${limit} songs.`;
          } else if (ev.skipped_elsewhere) {
            state.textContent =
              `Nothing to add: ${ev.skipped_elsewhere} song(s) are recorded as already ` +
              "delivered to another drive. If you reformatted this stick, press " +
              '"Forget" on the old entry in the drive list below."';
          } else {
            state.textContent = "Nothing to add: every song in the output folder is already on the drive.";
          }
        } else {
          state.textContent =
            `Adding ${ev.planned} song(s) — ${ev.existing} already on the drive, ${ev.remaining} slot(s) free.`;
        }
      } else if (ev.type === "file") {
        state.textContent =
          `${ev.index}/${ev.total} · ${ev.name} → ${ev.folder}` +
          ` (${ev.on_drive} on drive) · ${ev.status}`;
      } else if (ev.type === "done") {
        const limit = (ev.on_drive || 0) + (ev.remaining || 0);
        state.textContent =
          `Done — ${ev.copied} song(s) added. Drive now holds ${ev.on_drive} of ${limit}` +
          (ev.remaining ? ` (${ev.remaining} slot(s) free)` : " (full)") +
          (ev.errors && ev.errors.length ? `, ${ev.errors.length} error(s)` : "") + ".";
      } else if (ev.type === "error") {
        state.textContent = "Adding songs failed: " + ev.message;
      } else if (ev.type === "drives") {
        renderUsb(ev.drives || []);
      }
    });
  } catch (e) {
    state.textContent = "Add songs error: " + e;
  } finally {
    btn.disabled = false;
    refreshCapacity();
  }
}

async function removeDuplicatesOnUsb() {
  const btn = $("usbDedupe");
  const state = $("usbDedupeState");
  btn.disabled = true;
  state.hidden = false;
  state.textContent = "Scanning the drive for songs that appear more than once…";
  const scanOnly = async (apply) => {
    const resp = await fetch("/api/usb/dedupe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ apply }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      state.textContent =
        "Duplicate scan failed: " + (data.detail || "HTTP " + resp.status);
      return null;
    }
    return data;
  };
  try {
    const scan = await scanOnly(false);
    if (!scan) return;
    if (!scan.duplicates) {
      state.textContent = `No duplicates found — ${scan.unique} song(s) on the drive.`;
      return;
    }
    const ok = window.confirm(
      `Found ${scan.duplicates} duplicate file(s) across ${scan.groups} song(s).\n\n` +
        "Delete the extra copies and keep one of each?"
    );
    if (!ok) {
      state.textContent = `Scan only — ${scan.duplicates} duplicate file(s) still on the drive.`;
      return;
    }
    state.textContent = `Removing ${scan.duplicates} duplicate file(s)…`;
    const res = await scanOnly(true);
    if (res) {
      state.textContent = `Removed ${res.removed} duplicate file(s); ${res.unique} unique song(s) remain.`;
    }
  } catch (e) {
    state.textContent = "Duplicate scan failed: " + e;
  } finally {
    btn.disabled = false;
    refreshCapacity();
  }
}

async function runCuration(stage) {
  const state = $("curateState");
  const buttons = [$("curateManifest"), $("curateRemaining"), $("curateStrip")];
  buttons.forEach((b) => (b.disabled = true));
  state.hidden = false;
  state.textContent = "Running " + stage + "…";
  try {
    const resp = await fetch("/api/curate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        stage,
        csv_path: $("curateCsv").value.trim() || $("csvPath").value.trim(),
        music_dir: $("curateMusic").value.trim(),
        manifest_dir: $("curateManifestDir").value.trim(),
        drop_singles: $("curateDropSingles").checked,
      }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const detail = data.detail;
      state.textContent = "Curation failed: " + (typeof detail === "string" ? detail : JSON.stringify(detail));
      return;
    }
    const r = data.result || {};
    if (stage === "manifest") {
      state.textContent = `Manifest: ${r.kept} kept, ${r.dropped} dropped → ${r.manifest}`;
    } else if (stage === "remaining") {
      state.textContent = `Remaining: ${r.remaining} of ${r.kept} (${r.disk_files} files on disk) → ${r.remaining_file}`;
    } else {
      state.textContent = `Stripped ${r.stripped} of ${r.files} files.`;
    }
  } catch (e) {
    state.textContent = "Curation error: " + e;
  } finally {
    buttons.forEach((b) => (b.disabled = false));
  }
}

document.addEventListener("DOMContentLoaded", init);

/* ============================================================
   FEAMS - field visits, End Day and offline queue
   Employee dashboard only.

   Every action (check-in, check-out, End Day) is first saved in an
   on-phone queue (IndexedDB) and then sent. With a signal it is sent at
   once; without one it waits and is sent automatically when the signal
   returns, oldest first. The server re-checks face, 100 m radius and
   time rules when it receives each item.
   ============================================================ */
(function () {
  const $ = id => document.getElementById(id);
  if (!$("v-checkin")) return;

  const user = (typeof getLoggedInUser === "function" && getLoggedInUser()) || {};
  const UID = String(user.username || user.employee_code || user.id || "me");
  const KEY_ACTIVE = `fems_active_visit_${UID}`;
  const KEY_STATUS = `fems_day_status_${UID}`;
  const KEY_ENDED = `fems_day_ended_local_${UID}`;
  const TRACK_EVERY_MS = 120000;
  const FRESH_MS = 90000;           // newer than this + online => server time is used

  let stream = null, gps = null, status = null, wakeLock = null;
  let trackTimer = null, syncing = false, busy = false;

  /* ---------- small helpers ---------- */

  const store = {
    get(k) { try { return JSON.parse(localStorage.getItem(k)); } catch (_) { return null; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (_) {} },
    del(k) { try { localStorage.removeItem(k); } catch (_) {} }
  };

  function uuid() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    return "id-" + Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
  }

  function esc(t) {
    return String(t ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function today() {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  }

  function hhmm(v) {
    if (!v) return "";
    const t = String(v).replace("T", " ").split(" ")[1] || "";
    return t.slice(0, 5);
  }

  function errText(data) {
    const d = data && data.detail;
    if (!d) return (data && data.message) || "Request failed";
    if (typeof d === "string") return d;
    return d.message || JSON.stringify(d);
  }

  function say(text, kind = "") {
    const el = $("v-msg");
    el.textContent = text || "";
    el.className = "v-msg " + kind;
  }

  function banner(text, kind = "") {
    const el = $("v-banner");
    if (!text) { el.hidden = true; return; }
    el.hidden = false;
    el.textContent = text;
    el.className = "v-banner " + kind;
  }

  /* ---------- IndexedDB queue ---------- */

  let dbPromise = null;
  function db() {
    if (!dbPromise) {
      dbPromise = new Promise((resolve, reject) => {
        const req = indexedDB.open("feams-offline", 1);
        req.onupgradeneeded = () => req.result.createObjectStore("events", { keyPath: "id", autoIncrement: true });
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => reject(req.error);
      });
    }
    return dbPromise;
  }

  async function tx(mode, fn) {
    const d = await db();
    return new Promise((resolve, reject) => {
      const t = d.transaction("events", mode);
      const r = fn(t.objectStore("events"));
      t.oncomplete = () => resolve(r && r.result);
      t.onerror = () => reject(t.error);
    });
  }

  const qAdd = item => tx("readwrite", s => s.add(item));
  const qPut = item => tx("readwrite", s => s.put(item));
  const qDel = id => tx("readwrite", s => s.delete(id));
  async function qAll() {
    const all = (await tx("readonly", s => s.getAll())) || [];
    return all.filter(i => i.uid === UID).sort((a, b) => a.id - b.id);
  }

  /* ---------- GPS and camera ---------- */

  function getPosition(maxAge = 0) {
    return new Promise((resolve, reject) => {
      if (!("geolocation" in navigator)) return reject(new Error("This browser has no GPS support."));
      navigator.geolocation.getCurrentPosition(
        p => {
          gps = { lat: p.coords.latitude, lon: p.coords.longitude, acc: p.coords.accuracy, at: Date.now() };
          showGps();
          resolve(gps);
        },
        e => reject(new Error(
          e.code === 1 ? "Location permission denied. Allow location access and try again."
            : e.code === 3 ? "GPS timed out. Move to open sky and try again."
              : "Your location is unavailable. Check device location settings.")),
        { enableHighAccuracy: true, timeout: 20000, maximumAge: maxAge }
      );
    });
  }

  function showGps() {
    const el = $("geo-status");
    if (!gps) return;
    const poor = gps.acc > 100;
    el.textContent = `GPS ready (accuracy about ${Math.round(gps.acc)} m)` + (poor ? " - weak signal, move to open sky" : "");
    el.style.color = poor ? "#f59e0b" : "#22c55e";
  }

  async function freshGps() {
    try {
      return await getPosition(0);
    } catch (e) {
      if (gps && Date.now() - gps.at < 120000) return gps;   // brief GPS dropout: use last fix (< 2 min)
      throw e;
    }
  }

  async function enableCamera() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw new Error("Camera access needs HTTPS or localhost.");
    }
    stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: "user" }, audio: false });
    const v = $("webcam-feed");
    v.srcObject = stream;
    v.style.display = "block";
    const ph = $("camera-placeholder");
    if (ph) ph.style.display = "none";
    await v.play();
    $("start-camera-btn").style.display = "none";
  }

  function captureFrame() {
    const v = $("webcam-feed"), c = $("capture-canvas");
    if (!stream || !v.videoWidth) throw new Error("Please enable the camera first.");
    c.width = v.videoWidth;
    c.height = v.videoHeight;
    c.getContext("2d").drawImage(v, 0, 0, c.width, c.height);
    return new Promise((res, rej) => c.toBlob(b => (b ? res(b) : rej(new Error("Could not capture the photo."))), "image/jpeg", 0.9));
  }

  async function keepAwake() {
    try {
      if ("wakeLock" in navigator && !wakeLock) {
        wakeLock = await navigator.wakeLock.request("screen");
        wakeLock.addEventListener("release", () => { wakeLock = null; });
      }
    } catch (_) {}
  }

  function releaseAwake() {
    try { if (wakeLock) wakeLock.release(); } catch (_) {}
    wakeLock = null;
  }

  /* ---------- sending ---------- */

  async function post(path, fd) {
    let response;
    try {
      response = await fetch(`${API_BASE_URL}${path}`, { method: "POST", headers: authHeaders(), body: fd });
    } catch (_) {
      const e = new Error("network");
      e.network = true;
      throw e;
    }
    let data = {};
    try { data = await response.json(); } catch (_) {}
    return { ok: response.ok, status: response.status, data };
  }

  function timeField(fd, item) {
    // Fresh + online: let the server use its own clock. Otherwise send the phone's time.
    if (navigator.onLine && Date.now() - item.time_ms < FRESH_MS) return;
    fd.append("client_time_ms", String(item.time_ms));
  }

  function send(item) {
    const fd = new FormData();
    if (item.type === "checkin") {
      fd.append("image", item.blob, "face.jpg");
      fd.append("latitude", item.lat);
      fd.append("longitude", item.lon);
      if (item.acc != null) fd.append("accuracy", item.acc);
      if (item.name) fd.append("visit_name", item.name);
      fd.append("client_visit_id", item.client_id);
      timeField(fd, item);
      return post("/web-attendance", fd);
    }
    if (item.type === "checkout") {
      fd.append("latitude", item.lat);
      fd.append("longitude", item.lon);
      if (item.acc != null) fd.append("accuracy", item.acc);
      timeField(fd, item);
      if (item.attendance_id) return post(`/web-attendance/${encodeURIComponent(item.attendance_id)}/checkout`, fd);
      fd.append("client_visit_id", item.client_id);
      return post("/web-attendance/checkout-by-client", fd);
    }
    fd.append("client_event_id", item.client_id);
    timeField(fd, item);
    return post("/work-day/end", fd);
  }

  async function sync() {
    if (syncing || !navigator.onLine) return;
    syncing = true;
    try {
      const items = (await qAll()).filter(i => i.state === "pending");
      for (const it of items) {
        let res;
        try { res = await send(it); } catch (e) { break; }          // no signal: keep and retry later

        if (res.status === 401) { say("Your session expired. Log in again - saved items will then sync.", "warn"); break; }
        if (res.status >= 500) break;                                 // server problem: retry later

        if (res.ok) {
          await qDel(it.id);
          onSynced(it, res.data);
        } else {
          await qPut({ ...it, blob: it.blob, state: "rejected", error: errText(res.data) });
          onRejected(it);
        }
      }
    } finally {
      syncing = false;
      await refresh();
    }
  }

  function onSynced(it, data) {
    if (it.type === "checkin") {
      const a = store.get(KEY_ACTIVE);
      if (a && a.client_id === it.client_id && data.attendance_id) store.set(KEY_ACTIVE, { ...a, attendance_id: data.attendance_id });
      const f = (data.flags || []).length ? ` (flagged: ${data.flags.join(", ")})` : "";
      say(`Check-in recorded${data.offline ? " (sent from offline)" : ""}${f}.`, f ? "warn" : "ok");
    } else if (it.type === "checkout") {
      if (data.checkout_location && data.checkout_location.within_allowed_radius === false) {
        say("Checked out - but you were outside the 100 m radius of this visit. An alert was raised.", "warn");
      } else {
        say(`Check-out recorded${data.working_hours ? " - " + data.working_hours : ""}.`, "ok");
      }
    } else {
      store.del(KEY_ACTIVE);
      say(`Day ended. Total visits: ${data.total_visits ?? ""}`.trim(), "ok");
    }
  }

  function onRejected(it) {
    if (it.type === "checkin") {
      const a = store.get(KEY_ACTIVE);
      if (a && a.client_id === it.client_id) store.del(KEY_ACTIVE);
    }
    if (it.type === "endday") store.del(KEY_ENDED);
  }

  /* ---------- actions ---------- */

  async function enqueue(item) {
    await qAdd({ uid: UID, state: "pending", time_ms: Date.now(), ...item });
  }

  async function lastOutcome(clientId) {
    return (await qAll()).find(i => i.client_id === clientId);
  }

  async function doCheckIn() {
    if (busy) return;
    busy = true; render();
    try {
      say("Getting your location...");
      const p = await freshGps();
      say("Taking your photo...");
      const blob = await captureFrame();
      const name = ($("v-name").value || "").trim();
      const client_id = uuid();
      store.set(KEY_ACTIVE, { client_id, attendance_id: null });
      await enqueue({ type: "checkin", client_id, blob, lat: p.lat, lon: p.lon, acc: p.acc, name });
      $("v-name").value = "";
      say(navigator.onLine ? "Sending check-in..." : "No signal - check-in saved on your phone and will sync automatically.", navigator.onLine ? "" : "warn");
      await sync();
      const left = await lastOutcome(client_id);
      if (left && left.state === "rejected") say("Check-in rejected: " + left.error, "err");
      else if (left) say("Check-in saved on your phone. It will sync when the signal returns.", "warn");
      await keepAwake();
      startTracking();
    } catch (e) {
      say(e.message || "Check-in failed.", "err");
    } finally {
      busy = false; await refresh();
    }
  }

  async function doCheckOut() {
    if (busy) return;
    const a = store.get(KEY_ACTIVE);
    if (!a) { say("No active visit found.", "err"); return; }
    busy = true; render();
    try {
      say("Getting your location...");
      const p = await freshGps();
      const client_id = a.client_id || uuid();
      store.del(KEY_ACTIVE);
      await enqueue({
        type: "checkout", client_id, attendance_id: a.client_id ? null : a.attendance_id,
        lat: p.lat, lon: p.lon, acc: p.acc
      });
      stopTracking(); releaseAwake();
      say(navigator.onLine ? "Sending check-out..." : "No signal - check-out saved and will sync automatically.", navigator.onLine ? "" : "warn");
      await sync();
      const left = await lastOutcome(client_id);
      if (left && left.type === "checkout" && left.state === "rejected") say("Check-out rejected: " + left.error, "err");
    } catch (e) {
      say(e.message || "Check-out failed.", "err");
    } finally {
      busy = false; await refresh();
    }
  }

  async function doEndDay() {
    if (busy) return;
    if (!confirm("End your day now?\n\nYou will not be able to start any more visits today.")) return;
    busy = true; render();
    try {
      const client_id = uuid();
      store.set(KEY_ENDED, today());
      await enqueue({ type: "endday", client_id });
      say(navigator.onLine ? "Ending your day..." : "No signal - End Day saved and will sync automatically.", navigator.onLine ? "" : "warn");
      await sync();
      const left = await lastOutcome(client_id);
      if (left && left.state === "rejected") say("Could not end the day: " + left.error, "err");
    } catch (e) {
      say(e.message || "Could not end the day.", "err");
    } finally {
      busy = false; await refresh();
    }
  }

  /* ---------- tracking while a visit is open ---------- */

  function startTracking() {
    if (trackTimer) return;
    trackTimer = setInterval(track, TRACK_EVERY_MS);
  }

  function stopTracking() {
    clearInterval(trackTimer);
    trackTimer = null;
  }

  async function track() {
    const a = store.get(KEY_ACTIVE);
    if (!a || !a.attendance_id || !navigator.onLine || busy) return;
    try {
      const p = await getPosition(30000);
      const fd = new FormData();
      fd.append("latitude", p.lat);
      fd.append("longitude", p.lon);
      fd.append("accuracy", p.acc);
      const res = await post(`/web-attendance/${encodeURIComponent(a.attendance_id)}/location`, fd);
      if (res.ok && res.data.within_allowed_radius === false) {
        banner("You are outside the 100 m radius of this visit. Please return, or check out and start a new visit.", "bad");
      } else if (res.ok) {
        updateBanner();
      }
    } catch (_) { /* missed update: the server notices the gap */ }
  }

  /* ---------- status + rendering ---------- */

  async function loadStatus() {
    if (!navigator.onLine) { status = store.get(KEY_STATUS); return; }
    try {
      const r = await fetch(`${API_BASE_URL}/work-day/today`, { headers: authHeaders() });
      if (r.status === 401) return;
      if (r.ok) {
        status = await r.json();
        store.set(KEY_STATUS, status);
        if (status.active_attendance_id && !store.get(KEY_ACTIVE)) {
          store.set(KEY_ACTIVE, { client_id: null, attendance_id: status.active_attendance_id });
        }
        if (status.day_ended) store.del(KEY_ENDED);
      }
    } catch (_) {
      status = store.get(KEY_STATUS);
    }
  }

  let queued = [];

  async function refresh() {
    queued = await qAll();
    await loadStatus();

    // A visit open locally but unknown to the server and not waiting in the queue is stale.
    const a = store.get(KEY_ACTIVE);
    if (a && status && navigator.onLine && !status.active_attendance_id &&
        !queued.some(i => i.type === "checkin" && i.state === "pending")) {
      store.del(KEY_ACTIVE);
    }
    render();
  }

  function isField() { return !!(status && status.is_field); }
  function dayEnded() {
    return !!(status && status.day_ended) || store.get(KEY_ENDED) === today();
  }

  function updateBanner() {
    const pending = queued.filter(i => i.state === "pending").length;
    if (!navigator.onLine) {
      banner(`Offline - check-ins and check-outs are saved on your phone and sent automatically when the signal returns.${pending ? ` (${pending} waiting)` : ""}`, "warn");
    } else if (dayEnded()) {
      const at = status && status.day_ended_at ? " at " + hhmm(status.day_ended_at) : "";
      banner(`Your day has ended${at}. See you tomorrow.`);
    } else if (status && status.earlier_days_not_ended && status.earlier_days_not_ended.length) {
      banner("You did not press End Day on: " + status.earlier_days_not_ended.join(", ") + ". Please remember to end your day after your last visit.", "warn");
    } else {
      banner("");
    }
  }

  function render() {
    const a = store.get(KEY_ACTIVE);
    const ended = dayEnded();
    const camera = !!stream;
    const field = isField();

    $("v-name-wrap").hidden = !field;
    $("v-endday").hidden = !field;
    $("v-title").textContent = field ? "Field Visit" : "Mark Attendance";

    $("v-checkin").textContent = field ? "Check In at this location" : "Check In";
    $("v-checkin").disabled = busy || ended || !!a || !camera;
    $("v-checkout").disabled = busy || ended || !a;

    const hadVisit = (status && status.visits && status.visits.length) ||
      queued.some(i => i.type === "checkin");
    $("v-endday").disabled = busy || ended || !!a || !hadVisit;
    $("v-endday").title = a ? "Check out of the current visit first" : "";

    // Pending / rejected box
    const pend = queued.filter(i => i.state === "pending").length;
    const q = $("v-queue");
    q.hidden = pend === 0;
    q.textContent = pend ? `${pend} item${pend > 1 ? "s" : ""} saved on this phone, waiting to sync.` : "";

    updateBanner();
    renderList();
  }

  function renderList() {
    const rows = [];

    ((status && status.visits) || []).forEach(v => {
      const flags = (v.flags || []).length ? ` · flagged: ${esc(v.flags.join(", "))}` : "";
      rows.push(`<div class="v-row"><div><div class="v-main">${esc(v.name)}${v.visit_name ? " - " + esc(v.visit_name) : ""}</div>
        <div class="v-sub">${esc(hhmm(v.check_in_time))} → ${v.check_out_time ? esc(hhmm(v.check_out_time)) : "in progress"}${flags}</div></div>
        <span class="badge ${v.status === "COMPLETED" ? "badge-success" : "badge-info"}">${esc(v.status.replace("_", " "))}</span></div>`);
    });

    queued.forEach(i => {
      const label = i.type === "checkin" ? "Check-in" : i.type === "checkout" ? "Check-out" : "End Day";
      const at = new Date(i.time_ms).toTimeString().slice(0, 5);
      if (i.state === "pending") {
        rows.push(`<div class="v-row"><div><div class="v-main">${label} at ${at}</div><div class="v-sub">Waiting to sync</div></div><span class="badge badge-warning">Pending</span></div>`);
      } else {
        rows.push(`<div class="v-row rejected"><div><div class="v-main">${label} at ${at} - not accepted</div><div class="v-sub">${esc(i.error)}</div></div>
          <button type="button" data-dismiss="${i.id}">Dismiss</button></div>`);
      }
    });

    $("v-list").innerHTML = rows.length ? rows.join("") : '<p class="v-empty">No visits yet today.</p>';
  }

  /* ---------- wiring ---------- */

  $("start-camera-btn").addEventListener("click", async () => {
    const btn = $("start-camera-btn");
    btn.disabled = true;
    say("Requesting camera and GPS access...");
    getPosition(60000).catch(e => say(e.message, "err"));
    try {
      await enableCamera();
      say("");
    } catch (e) {
      say(e.message || "Could not start the camera.", "err");
    } finally {
      btn.disabled = false;
      render();
    }
  });

  $("v-checkin").addEventListener("click", doCheckIn);
  $("v-checkout").addEventListener("click", doCheckOut);
  $("v-endday").addEventListener("click", doEndDay);

  $("v-list").addEventListener("click", async e => {
    const id = e.target && e.target.getAttribute && e.target.getAttribute("data-dismiss");
    if (!id) return;
    await qDel(Number(id));
    await refresh();
  });

  window.addEventListener("online", () => { say("Back online - syncing...", ""); sync(); });
  window.addEventListener("offline", () => render());
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
      if (store.get(KEY_ACTIVE)) keepAwake();
      sync();
    }
  });
  setInterval(sync, 30000);

  try { if (navigator.storage && navigator.storage.persist) navigator.storage.persist(); } catch (_) {}

  (async function init() {
    await refresh();
    if (store.get(KEY_ACTIVE)) startTracking();
    sync();
  })();
})();

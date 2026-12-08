"use strict";

const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
};

/* Plain text with **bold** and `code` spans, built without innerHTML. */
function rich(tag, text, cls) {
  const n = el(tag, cls);
  for (const part of String(text).split(/(\*\*[^*]+\*\*|`[^`]+`)/)) {
    if (!part) continue;
    if (part.startsWith("**")) n.append(el("strong", "", part.slice(2, -2)));
    else if (part.startsWith("`")) n.append(el("code", "", part.slice(1, -1)));
    else n.append(document.createTextNode(part));
  }
  return n;
}

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Swapper": "1" },
    body: JSON.stringify(body),
  };
  const r = await fetch(path, { credentials: "same-origin", ...opts });
  let data = {};
  try { data = await r.json(); } catch (_) { /* empty */ }
  if (!r.ok) {
    const e = new Error(data.error || `Request failed (${r.status})`);
    e.status = r.status;
    throw e;
  }
  return data;
}

function toast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toast._h);
  toast._h = setTimeout(() => t.classList.remove("show"), 2600);
}

async function copyText(value, node) {
  try { await navigator.clipboard.writeText(value); toast("Copied"); }
  catch (_) {
    if (node) {
      const r = document.createRange(); r.selectNodeContents(node);
      const sel = getSelection(); sel.removeAllRanges(); sel.addRange(r);
    }
    toast("Selected — press ⌘C / Ctrl+C");
  }
}

const fmtCtx = (n) => {
  if (!n) return "?";
  if (n < 1e6) return `${Math.round(n / 1024)}K`;
  const mib = n / 1048576;   // 1,048,576 and 1,000,000 are both "1M" to people
  return Math.abs(mib - Math.round(mib)) < 0.06 ? `${Math.round(mib)}M` : `${+(n / 1e6).toFixed(2)}M`;
};
const fmtDur = (s) => {
  s = Math.max(0, Math.round(s));
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), r = s % 60;
  if (h) return `${h}h ${String(m).padStart(2, "0")}m`;
  return m ? `${m}m ${String(r).padStart(2, "0")}s` : `${r}s`;
};
const fmtWhen = (t) => {
  if (!t) return "never";
  const d = new Date(t * 1000), ago = (Date.now() - d) / 1000;
  if (ago < 90) return "just now";
  if (ago < 3600) return `${Math.round(ago / 60)} min ago`;
  if (ago < 86400) return `${Math.round(ago / 3600)} h ago`;
  return d.toLocaleDateString([], { year: "numeric", month: "short", day: "numeric" });
};
const fmtRate = (n) => n >= 100 ? `${Math.round(n)}` : `${+n.toFixed(1)}`;
// Disk sizes the way docker and Hugging Face print them: decimal GB / TB.
const fmtBytes = (n) => {
  if (n == null) return "?";
  for (const [u, v] of [["TB", 1e12], ["GB", 1e9], ["MB", 1e6], ["KB", 1e3]]) {
    if (n >= v) { const x = n / v; return `${x >= 100 ? Math.round(x) : x >= 10 ? x.toFixed(1) : x.toFixed(2)} ${u}`; }
  }
  return `${n} B`;
};

let me = null;        // {username, role}
let session = {};     // version, edition, platform, platform_label, hostname, demo
// The Windows edition (a Strix Halo PC): the page and the model API are this PC's own, on 127.0.0.1
const isWin = () => session.edition === "windows";
const apiPort = () => (status && status.front && status.front.port) || 8888;
let isDemo = false;
let activeTab = "models";

/* ───────────── version line ───────────── */

const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
  "November", "December"];
// "8 December 2026", in English whatever the browser's language, like the rest of the page
const fmtDay = (d) => `${d.getDate()} ${MONTHS[d.getMonth()]} ${d.getFullYear()}`;
// The release date as the server gives it, "2026-12-08". Built from its parts, as a date where this browser is:
// new Date("2026-12-08") would be midnight UTC, which is still 7 December west of Greenwich.
function fmtReleased(iso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(iso || ""));
  if (!m) return "";
  const d = new Date(+m[1], +m[2] - 1, +m[3]);
  return d.getMonth() === +m[2] - 1 ? fmtDay(d) : "";   // "2026-02-30" isn't a day
}
// When a newer release was published on GitHub (a full time, "2026-12-08T09:30:00Z"): the day that was here
function fmtPublished(t) {
  if (/^\d{4}-\d{2}-\d{2}$/.test(String(t))) return fmtReleased(t);
  const d = t ? new Date(t) : null;
  return d && !isNaN(d) ? fmtDay(d) : "";
}
// "Version 2026.12.8 · Released 8 December 2026"; just "Version 2.8.0" when the version isn't a date
function versionLine(version, released) {
  if (!version) return "";
  const day = fmtReleased(released);
  return `Version ${version}${day ? ` · Released ${day}` : ""}`;
}

/* ───────────── the festive season: 1 December – 6 January ───────────── */
/* By this browser's own calendar, so it starts and ends at midnight where the person is. To see it on another day,
   add ?xmas=1 (or ?xmas=0 to hide it) to the page's address, or set localStorage "swapper.xmas" to "on" or "off" in
   the browser's console (remove it to follow the calendar again). The "Snow" switch beside the version line turns
   just the snow off, remembered in this browser as "swapper.snow". The look is in app.css's festive block. */

const inSeason = (d = new Date()) => d.getMonth() === 11 || (d.getMonth() === 0 && d.getDate() <= 6);
// localStorage can be switched off or full: then the season follows the calendar and the switch lasts this visit
function stored(key) { try { return localStorage.getItem(key); } catch (_) { return null; } }
function remember(key, value) { try { localStorage.setItem(key, value); } catch (_) { /* this visit only */ } }

function festiveSeason() {
  const q = new URLSearchParams(location.search).get("xmas");
  if (q === "1" || q === "0") return q === "1";
  const o = stored("swapper.xmas");
  if (o === "on" || o === "off") return o === "on";
  return inSeason();
}

function applyFestive() {
  const season = festiveSeason();
  const snow = season && stored("swapper.snow") !== "off";
  document.body.classList.toggle("xmas", season);
  document.body.classList.toggle("snowing", snow);
  if (snow && !document.querySelector("body > .snow")) {
    const flakes = el("div", "snow");   // decoration only: hidden from screen readers, and clicks go through it
    flakes.setAttribute("aria-hidden", "true");
    document.body.prepend(flakes);
  }
  $("snow-wrap").hidden = !season;
  $("snow-toggle").checked = snow;
}

$("snow-toggle").addEventListener("change", () => {
  remember("swapper.snow", $("snow-toggle").checked ? "on" : "off");
  applyFestive();
});
// a page left open into December (or past 6 January) catches up the next time it's looked at
document.addEventListener("visibilitychange", () => { if (!document.hidden) applyFestive(); });

// On a phone the section tabs are a strip that scrolls sideways: bring the chosen one into view, without moving
// the page itself.
function revealTab(t) {
  const strip = t.parentElement;
  if (!strip || strip.scrollWidth <= strip.clientWidth) return;
  const pad = 28;   // past the shade at either end
  const lo = t.offsetLeft - pad, hi = t.offsetLeft + t.offsetWidth + pad - strip.clientWidth;
  if (strip.scrollLeft > lo) strip.scrollLeft = Math.max(0, lo);
  else if (strip.scrollLeft < hi) strip.scrollLeft = hi;
}

/* ───────────── gate: one-time setup, then sign-in ───────────── */

let setupMode = false;

async function boot() {
  $("boot-note").hidden = true;
  applyFestive();
  let s;
  try { s = await api("/api/session"); } catch (e) { return showGateError(e.message); }
  session = s;
  isDemo = !!s.demo;
  document.body.classList.toggle("win", isWin());
  if (s.user) { me = { username: s.user, role: s.role }; return showDash(); }
  setupMode = s.setup_needed;
  $("gate").hidden = false;
  $("dash").hidden = true;
  $("gate-title").textContent = setupMode ? `Welcome to your ${s.platform === "amd-strix-halo" ? "Strix Halo" : "Spark"}` : "Spark Swapper";
  $("gate-sub").textContent = setupMode
    ? "Create the admin login. This happens once — this account can add other users later."
    : "Sign in to view and switch models.";
  $("gate-pass2-wrap").hidden = !setupMode;
  $("gate-pass").autocomplete = setupMode ? "new-password" : "current-password";
  $("gate-btn").textContent = setupMode ? "Create admin login" : "Sign in";
  // /api/session answers before signing in too, so the sign-in card can say which version this is
  $("gate-ver").textContent = versionLine(s.version, s.released);
  $("gate-ver").hidden = !s.version;
  $("gate-user").focus();
}

function showGateError(msg) { $("gate").hidden = false; $("gate-err").textContent = msg; }

$("gate-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("gate-err").textContent = "";
  const username = $("gate-user").value.trim();
  const password = $("gate-pass").value;
  if (setupMode && password !== $("gate-pass2").value) {
    $("gate-err").textContent = "The two passwords don't match.";
    return;
  }
  $("gate-btn").disabled = true;
  try {
    const r = await api(setupMode ? "/api/setup" : "/api/login", { username, password });
    me = { username, role: r.role || (setupMode ? "admin" : "user") };
    $("gate-pass").value = $("gate-pass2").value = "";
    showDash();
  } catch (e) {
    $("gate-err").textContent = e.message;
    if (e.status === 409) setTimeout(boot, 800); // someone already created it
  } finally {
    $("gate-btn").disabled = false;
  }
});

/* ───────────── app shell / tabs ───────────── */

const TABS = ["models", "voice", "storage", "connect", "provision", "users", "settings"];
// Sections inside a tab that links may point at: #vision opens the Connect tab there.
const SECTION_TABS = new Map([["vision", "connect"]]);
// Legacy anchors that older guides and bookmarks still use. The Vision apps were called
// DSH before they were renamed, and their section here was #dsh — keep it working.
const LEGACY_ANCHORS = new Map([["dsh", "vision"]]);
const sectionId = (id) => LEGACY_ANCHORS.get(id) || id;

function showDash() {
  $("gate").hidden = true;
  $("dash").hidden = false;
  const admin = me.role === "admin";
  $("who").textContent = `${me.username}${admin ? " · admin" : ""}`;
  $("tab-users").hidden = !admin;
  $("tab-settings").hidden = !admin;
  $("plat").textContent = `${session.platform_label || ""}${isWin() ? " · Windows" : ""}`;
  $("ver").textContent = ["Spark Swapper", versionLine(session.version, session.released), session.hostname]
    .filter(Boolean).join(" · ");
  const wanted = sectionId((location.hash || "").slice(1));
  if (SECTION_TABS.has(wanted)) switchTab(SECTION_TABS.get(wanted), wanted);
  else switchTab(TABS.includes(wanted) && (admin || !["users", "settings"].includes(wanted)) ? wanted : "models");
  if (isDemo) toast("Demo mode — sample data, nothing is actually installed.");
}

function switchTab(name, anchor) {
  activeTab = name;
  for (const t of document.querySelectorAll(".tab")) {
    const on = t.dataset.tab === name;
    t.classList.toggle("on", on);
    if (on) { t.setAttribute("aria-current", "page"); revealTab(t); } else t.removeAttribute("aria-current");
  }
  for (const tab of TABS) $(`pane-${tab === "provision" ? "provision" : tab}`).hidden = name !== tab;
  history.replaceState(null, "", `#${name}`);
  if (name === "models") poll(); else stopPoll();
  if (name === "voice") { vLastLogLen = -1; loadVoice(); } else clearTimeout(voiceTimer);
  if (name === "storage") loadStorage(); else clearTimeout(storageTimer);
  if (name === "connect") loadConnect(anchor);
  if (name === "provision") pollProvisioning();
  if (name === "users" && me.role === "admin") loadUsers();
  if (name === "settings" && me.role === "admin") { loadUpdates(); loadHfToken(); loadNgcKey(); }
}

document.querySelectorAll(".tab").forEach((t) =>
  t.addEventListener("click", () => switchTab(t.dataset.tab)));

document.addEventListener("click", (ev) => {
  const a = ev.target.closest("[data-goto]");
  if (!a) return;
  ev.preventDefault();
  const anchor = (a.getAttribute("href") || "").slice(1);
  switchTab(a.dataset.goto, anchor !== a.dataset.goto ? anchor : null);
});

/* ───────────── models (status + swap + install) ───────────── */

let status = null;
let pollTimer = null;
let credsShown = false;
let lastLogLen = -1;
let lastInstallLogLen = -1;

function stopPoll() { clearTimeout(pollTimer); pollTimer = null; }

async function poll() {
  if (activeTab !== "models") { stopPoll(); return; }
  clearTimeout(pollTimer);
  try {
    status = await api("/api/status");
    render();
  } catch (e) {
    if (e.status === 401) return boot();
    $("now-title").textContent = "Can't reach the box";
    $("now-sub").textContent = e.message;
    $("now-dot").className = "pulse bad";
  }
  const busy = status && (status.busy || status.loading || status.measuring || (status.install_job && status.install_job.state === "running"));
  pollTimer = setTimeout(poll, busy ? 1500 : 5000);
}

function modelTitle(key) {
  const m = status && status.models[key];
  return m ? m.title : key;
}

function perfChips(m) {
  const out = [];
  const p = m.perf;
  if (m.measured && m.measured.decode) {
    const c = el("span", "chip measured", `${fmtRate(m.measured.decode)} tok/s measured here`);
    c.title = `Measured by Spark Swapper on this box ${fmtWhen(m.measured.at)} (one request, thinking off).`;
    out.push(c);
  }
  if (p && p.decode) {
    const text = p.estimate ? `≈${p.range || fmtRate(p.decode)} tok/s (estimate)` : `~${fmtRate(p.decode)} tok/s`;
    const c = el("span", `chip speed${p.estimate ? " est" : ""}`, text);
    c.title = `One request at a time. Source: ${p.source || "the recipe"}.`;
    out.push(c);
    if (p.decode_concurrent && p.concurrency) {
      const c2 = el("span", `chip speed${p.estimate ? " est" : ""}`, `${fmtRate(p.decode_concurrent)} tok/s across ${p.concurrency}`);
      c2.title = `Total throughput with ${p.concurrency} requests at once. Source: ${p.source || "the recipe"}.`;
      out.push(c2);
    }
  }
  return out;
}

// What a model reads besides text: its catalog "inputs", else images and video for an old "vision" card.
const modelInputs = (m) => m.inputs || (m.vision ? ["images", "video"] : []);
function inputsLabel(list) {
  if (!list.length) return "";
  const w = list.map((x, i) => (i === 0 ? x[0].toUpperCase() + x.slice(1) : x));
  return w.length === 1 ? w[0] : `${w.slice(0, -1).join(", ")} & ${w[w.length - 1]}`;
}
// A catalog phrase ("1–2 hours: downloads …") as a sentence: capital first, full stop last.
const sentence = (t) => (t ? `${t[0].toUpperCase()}${t.slice(1)}${/[.!?]$/.test(t) ? "" : "."}` : "");
// "Abliterated" → "abliterated", but "PDF input" keeps its capitals.
const lc1 = (t) => (t && !/^[A-Z]{2}/.test(t) ? t[0].toLowerCase() + t.slice(1) : t);
// The switches set differently from the card's default, in words: ["Abliterated", "Quick answers by default"]. Those
// that only add an input (video, PDFs) are left out: the inputs chip already says so.
function changedSwitches(m) {
  return (m.switches || []).filter((x) => x.on !== x.default && !(x.on && x.adds_input))
    .map((x) => (x.on ? x.label : x.off_label || `${x.label}: off`));
}
// The build (quantization) a card runs, when it offers a choice of them.
const chosenBuild = (m) => (m.builds || []).find((b) => b.chosen) || null;

function render() {
  const s = status;
  if (!s) return;
  const models = Object.values(s.models).sort((a, b) => a.order - b.order);
  const job = s.job;
  const running = job && job.state === "running";
  const installing = s.install_job && s.install_job.state === "running" ? s.install_job : null;

  // update badge + note
  const upd = s.update;
  $("upd-dot").hidden = !(upd && upd.available);
  const note = $("upd-note");
  note.hidden = !(upd && upd.available);
  if (upd && upd.available) {
    note.replaceChildren(document.createTextNode(`Spark Swapper ${upd.latest} is available. `));
    const a = el("a", "", upd.auto_install ? "It installs on Sunday — or update now." : "Update it on the Settings tab.");
    a.href = "#settings"; a.dataset.goto = "settings";
    note.append(a);
  }

  const dot = $("now-dot");
  if (running) {
    dot.className = "pulse busy";
    const restart = job.kind === "context" || job.kind === "settings";
    $("now-eyebrow").textContent = restart ? "Restarting" : "Switching";
    $("now-title").textContent = !restart ? `Moving to ${modelTitle(job.target)}`
      : `${modelTitle(job.target)} → ${job.kind === "settings" ? job.change : fmtCtx(job.context)}`;
    $("now-sub").textContent = "Sit back — this runs on its own. You can close this page.";
  } else if (s.active) {
    const m = s.models[s.active];
    dot.className = "pulse ok";
    $("now-eyebrow").textContent = "Now serving";
    $("now-title").textContent = m.title;
    const rate = m.measured && m.measured.decode ? ` · ${fmtRate(m.measured.decode)} tok/s here` : "";
    const reads = inputsLabel(modelInputs(m));
    const opts = changedSwitches(m).map((x) => ` · ${lc1(x)}`).join("");
    $("now-sub").textContent = `${fmtCtx(m.served_context || m.context)} context · ${m.served_id}${reads ? ` · reads ${lc1(reads)}` : ""}${opts}${rate}`;
  } else if (s.loading) {
    dot.className = "pulse busy";
    $("now-eyebrow").textContent = "Starting up";
    $("now-title").textContent = s.models[s.loading].title;
    $("now-sub").textContent = "Loading weights into memory…";
  } else {
    dot.className = "pulse";
    $("now-eyebrow").textContent = "Idle";
    $("now-title").textContent = "No model is running";
    $("now-sub").textContent = models.some((m) => m.installed) ? "Pick one below to start it." : "Install a model below to get started.";
  }
  // the Windows edition can stop the model outright, to give the PC its GPU memory back
  $("btn-stop-model").hidden = !(isWin() && !running && (s.active || s.loading));

  const cards = $("cards");
  cards.replaceChildren();
  for (const m of models) cards.append(card(m, s, running, installing));

  renderJob($("progress"), job, {
    title: $("progress-title"), time: $("progress-time"), steps: $("steps"), note: $("progress-note"),
    log: $("log"), logWrap: $("log-wrap"),
  }, "swap");
  const cancel = $("progress-cancel");
  cancel.hidden = !running;
  cancel.disabled = !!(job && job.cancel_requested);
  cancel.textContent = job && job.cancel_requested ? "Cancelling…" : "Cancel";
  const ij = s.install_job;
  const modelJob = ij && (ij.target.startsWith("install:model:") || ij.target.startsWith("delete:")) ? ij : null;
  renderJob($("minstall"), modelJob, {
    title: $("minstall-title"), time: $("minstall-time"), steps: $("minstall-steps"), note: $("minstall-note"),
    log: $("minstall-log"), logWrap: $("minstall-log-wrap"),
  }, "install");
  $("models-toolbar").hidden = !(me && me.role === "admin");
  renderTuning(s, running);

  const disk = s.disk;
  $("disk-meter").hidden = !disk;
  if (disk && disk.total) {
    $("disk-bar").style.width = `${Math.round((disk.total - disk.free) / disk.total * 100)}%`;
    $("disk-bar").parentElement.className = `bar${disk.free < 40e9 ? " bad" : disk.free < 120e9 ? " warn" : ""}`;
    $("disk-text").textContent = `${fmtBytes(disk.free)} free of ${fmtBytes(disk.total)}`;
  }

  const mem = s.memory;
  const used = mem.total ? (mem.total - mem.available) / mem.total : 0;
  $("mem-bar").style.width = `${Math.round(used * 100)}%`;
  $("mem-text").textContent = `${(mem.total - mem.available).toFixed(0)} / ${mem.total.toFixed(0)} GiB`;
  const front = s.front || { up: s.nginx, enforces_key: false };
  $("h-nginx").className = `dot ${front.up ? (front.enforces_key ? "ok" : "warn") : "bad"}`;
  $("h-nginx-label").textContent = isWin()
    ? `Model API 127.0.0.1:${front.port || 8888}${front.up ? "" : " (no model serving)"}`
    : front.up && !front.enforces_key ? "HTTPS front :11443 (doesn't check the key)" : "HTTPS front :11443";
  $("h-gw").className = `dot ${s.gateway ? "ok" : "bad"}`;
  // A box whose OpenClaw was replaced by Vision Server shows Vision Server instead of the gateway.
  const retired = s.openclaw_in_use === false;
  $("h-gw-wrap").hidden = retired;
  $("h-oc").textContent = s.openclaw_primary && !retired ? `OpenClaw → ${s.openclaw_primary}` : "";
  const vision = s.vision || { up: false, port: 8443 };
  $("h-vision-wrap").hidden = !vision.up && !retired;
  $("h-vision").className = `dot ${vision.up ? "ok" : "bad"}`;
  $("h-vision-label").textContent = `Vision Server :${vision.port}`;
  $("h-vision-wrap").href = `https://${location.hostname}:${vision.port}/`;
  const gpu = $("h-gpu");
  gpu.hidden = !s.gpu;
  if (s.gpu) gpu.textContent = `GPU may use ${Math.round(s.gpu.total_gib)} GiB`;
}

// ── Pictures & context: the Flash Next window (256K leaves room for Qwen-Image; 512K doesn't) and pictures on/off ──
let tuningLogAt = 0;

function renderTuning(s, running) {
  const pics = s.pictures;
  const m = s.active ? s.models[s.active] : null;
  const contexts = m && m.contexts;
  const switches = m && m.switches;
  const build = m && chosenBuild(m);
  const box = $("tuning");
  box.hidden = !(contexts || switches || build || (pics && pics.installed));
  if (box.hidden) return;
  $("tuning-sub").textContent = m ? m.title : "";

  $("opt-row").hidden = !(switches || build);
  if (switches || build) {
    $("opt-note").textContent = [build ? `${m.builds_label}: ${build.label}` : "",
      ...(switches || []).map((x) => `${x.label}: ${x.on ? "on" : "off"}`)].filter(Boolean).join(" · ");
    $("btn-opts").disabled = running || s.busy;
    $("btn-opts").onclick = () => openOptions(m);
  }

  $("ctx-row").hidden = !contexts;
  if (contexts) {
    const served = m.served_context || m.context;
    const seg = $("ctx-seg");
    seg.replaceChildren();
    for (const c of contexts) {
      const b = el("button", `seg-btn${served === c.tokens ? " on" : ""}`, c.label);
      b.type = "button";
      b.title = c.installed === false ? `${c.detail} — runs ${c.variant_label}, which isn't installed yet (Options… installs it)` : c.detail;
      b.disabled = running || s.busy || served === c.tokens || c.installed === false;
      b.addEventListener("click", () => changeContext(m, c));
      seg.append(b);
    }
    const cur = contexts.find((c) => c.tokens === served);
    $("ctx-note").textContent = cur
      ? `${cur.label}: ${cur.detail}. Changing it restarts the model — ${m.eta || "about 11 minutes"}.`
      : `Serving ${fmtCtx(served)}.`;
  }

  $("pic-row").hidden = !pics;
  if (pics) {
    const t = $("pic-toggle");
    t.checked = !!pics.enabled;
    t.disabled = !pics.installed || running;
    $("pic-note").textContent = pics.summary + (pics.last_used ? ` · last picture ${fmtWhen(pics.last_used)}` : "");
    const ul = $("pic-checks");
    ul.replaceChildren(...(pics.checks || []).map((c) => el("li", c.ok ? "ok" : "bad", c.text)));
  }
  if ($("tuning-log-wrap").open) loadTuningLog();
}

function writeLines(pre, lines) {
  const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
  pre.textContent = lines.length ? lines.join("\n") : "Nothing yet.";
  if (atBottom) pre.scrollTop = pre.scrollHeight;
}

async function loadTuningLog(force) {
  if (!force && Date.now() - tuningLogAt < 10000) return;   // the journal is read at most every 10 s
  tuningLogAt = Date.now();
  try {
    const d = await api("/api/pictures");
    writeLines($("tuning-activity"), d.activity || []);
    writeLines($("tuning-log"), d.log || []);
  } catch (e) {
    $("tuning-log").textContent = e.message;
  }
}

async function changeContext(m, c) {
  const pics = status && status.pictures;
  const off = !c.pictures && pics && pics.enabled ? " Pictures are turned off first: there's no room for them next to it." : "";
  const ok = await ask(`Serve ${m.title} at ${c.label}?`,
    `${c.label}: ${c.detail}. The model restarts with it (${m.eta || "about 11 minutes"}), and Vision can't answer ` +
    `meanwhile.${off} If it won't start at ${c.label}, it comes back as it was.`, `Restart at ${c.label}`);
  if (!ok) return;
  try {
    const r = await api("/api/context", { key: m.key, tokens: c.tokens });
    toast(r.restarting ? `Restarting at ${c.label}…` : `Saved: ${c.label}`);
  } catch (e) {
    toast(e.message);
  }
  poll();
}

/* Options… on a card (and on the panel for the model serving): its build (quantization), its window and its on/off
   settings. A model that is serving restarts with them; any other keeps them for the next time it's switched to. */
let optsFor = null;

function openOptions(m) {
  optsFor = m.key;
  const serving = status.active === m.key;
  $("opts-title").textContent = `${m.title}: options`;
  $("opts-intro").textContent = serving
    ? `It's serving now, so saving restarts it with the new settings (${m.eta || "a few minutes"}); the API can't answer meanwhile. If it won't start, it comes back as it was.`
    : !m.installed && m.builds
      ? `Choose the ${lc1(m.builds_label)} to install, then press Install on the card. Kept for the next time you switch to it.`
      : "Kept for the next time you switch to it — nothing restarts now.";
  const body = $("opts-body");
  body.replaceChildren();
  if (m.builds) {
    const fs = el("fieldset", "opt-group");
    fs.append(el("legend", "", m.builds_label));
    const installing = !!(status.install_job && status.install_job.state === "running");
    for (const b of m.builds) {
      const l = el("label", "check opt");
      const r = el("input");
      r.type = "radio"; r.name = "opt-build"; r.value = b.name; r.checked = b.chosen;
      // another build is chosen once it's installed, so the card never stops being usable (unless nothing is yet)
      r.disabled = !b.installed && !b.chosen && m.installed;
      const txt = el("span");
      txt.append(el("strong", "", b.label), document.createTextNode(` — ${b.detail}`));
      const i = b.install || {};
      const size = i.size_gb ? `~${i.size_gb} GB of disk` : "";
      if (b.installed) txt.append(el("span", "opt-why", "Installed."));
      else {
        txt.append(el("span", "opt-why", `Not installed yet${size ? ` (${size})` : ""}.`));
        // once the card has one, another is installed from here before it's chosen; until then the card's own
        // Install button fetches whichever is chosen
        if (m.installed) {
          const btn = el("button", "btn ghost small opt-install", "Install it");
          btn.type = "button";
          btn.disabled = installing;
          btn.addEventListener("click", (ev) => { ev.preventDefault(); installBuild(m, b); });
          txt.append(btn);
        }
      }
      l.append(r, txt);
      fs.append(l);
    }
    body.append(fs);
  }
  if (m.contexts) {
    const fs = el("fieldset", "opt-group");
    fs.append(el("legend", "", "Context window"));
    for (const c of m.contexts) {
      const l = el("label", "check opt");
      const r = el("input");
      r.type = "radio"; r.name = "opt-ctx"; r.value = String(c.tokens); r.checked = c.tokens === m.context;
      // a window that runs another build (a variant) waits for that build; on a card with nothing installed yet,
      // every window can be chosen before the install
      r.disabled = c.installed === false && c.tokens !== m.context && !!(c.variant || m.variant);
      const txt = el("span");
      txt.append(el("strong", "", c.label), document.createTextNode(` — ${c.detail}`));
      if (c.pictures && status.pictures && status.pictures.installed) txt.append(el("span", "opt-why", "Pictures (Qwen-Image) fit beside this window."));
      if (c.variant && c.installed) txt.append(el("span", "opt-why", `Runs ${c.variant_label} — installed.`));
      if (c.variant && c.installed === false) {
        const i = c.install || {};
        txt.append(el("span", "opt-why", `Runs ${c.variant_label}, which isn't installed yet${i.size_gb ? ` (~${i.size_gb} GB of disk` : ""}${i.time ? `${i.size_gb ? ", " : " ("}${i.time.split(":")[0]})` : i.size_gb ? ")" : ""}.`));
        const b = el("button", "btn ghost small opt-install", "Install it");
        b.type = "button";
        b.disabled = !!(status.install_job && status.install_job.state === "running");
        b.addEventListener("click", (ev) => { ev.preventDefault(); installVariant(m, c); });
        txt.append(b);
      }
      l.append(r, txt);
      fs.append(l);
    }
    body.append(fs);
  }
  if (m.switches) {
    const fs = el("fieldset", "opt-group");
    fs.append(el("legend", "", "Settings"));
    for (const x of m.switches) {
      const l = el("label", "check opt");
      const cb = el("input");
      cb.type = "checkbox"; cb.dataset.sw = x.name; cb.checked = x.on;
      const adminOnly = x.admin_only && me.role !== "admin";
      cb.disabled = (!x.on && (!x.available || adminOnly));
      const txt = el("span");
      txt.append(el("strong", "", x.label));
      if (x.experimental) txt.append(document.createTextNode(" "), el("span", "tag exp", "Experimental"));
      txt.append(document.createTextNode(` — ${x.detail}`));
      if (x.warn) txt.append(el("span", "opt-warn", x.warn));
      if (!x.on && !x.available && x.why) txt.append(el("span", "opt-why", x.why));
      else if (!x.on && adminOnly) txt.append(el("span", "opt-why", "Only an admin can turn this on."));
      if (x.gated_repo) {
        const a = el("a", "opt-link", "Its terms on Hugging Face ↗");
        a.href = `https://huggingface.co/${x.gated_repo}`; a.target = "_blank"; a.rel = "noopener noreferrer";
        txt.append(a);
      }
      l.append(cb, txt);
      fs.append(l);
    }
    body.append(fs);
  }
  $("opts-ok").textContent = serving ? "Save and restart" : "Save";
  $("opts-err").textContent = "";
  $("opts").showModal();
}

async function installBuild(m, b) {
  const i = b.install || {};
  const ok = await ask(`Install ${m.title} ${b.label}?`,
    `${sentence(i.time) || "It downloads that build."}${i.size_gb ? ` It needs about ${i.size_gb} GB of free disk.` : ""} ` +
    `Whatever is serving keeps serving meanwhile; choose ${b.label} in Options… when it has finished.`, "Install");
  if (!ok) return;
  try {
    await api("/api/models/install", { key: m.key, variant: b.name });
    $("opts").close();
    lastInstallLogLen = -1;
    toast(`Installing ${b.label}…`);
    poll();
  } catch (e) { $("opts-err").textContent = e.message; }
}

async function installVariant(m, c) {
  const i = c.install || {};
  const ok = await ask(`Install ${c.variant_label}?`,
    `${c.label} runs ${c.variant_label}: a separate checkout of the recipe with its own engine image and checkpoint. ` +
    `${sentence(i.time) || "It downloads and builds it."}${i.size_gb ? ` It needs about ${i.size_gb} GB of free disk.` : ""} ` +
    `Whatever is serving keeps serving meanwhile; choose ${c.label} in Options… when it has finished.`, "Install");
  if (!ok) return;
  try {
    await api("/api/models/install", { key: m.key, variant: c.variant });
    $("opts").close();
    lastInstallLogLen = -1;
    toast(`Installing ${c.variant_label}…`);
    poll();
  } catch (e) { $("opts-err").textContent = e.message; }
}

$("opts-ok").addEventListener("click", async (ev) => {
  ev.preventDefault();
  const m = status && status.models[optsFor];
  if (!m) { $("opts").close(); return; }
  const body = { key: m.key };
  const rb = $("opts-body").querySelector('input[name="opt-build"]:checked');
  if (rb && rb.value !== m.build) body.build = rb.value;
  const r = $("opts-body").querySelector('input[name="opt-ctx"]:checked');
  if (r && +r.value !== m.context) body.context = +r.value;
  const sw = {};
  for (const cb of $("opts-body").querySelectorAll("input[data-sw]")) {
    const x = (m.switches || []).find((y) => y.name === cb.dataset.sw);
    if (x && cb.checked !== x.on) sw[x.name] = cb.checked;
  }
  if (Object.keys(sw).length) body.switches = sw;
  if (body.context === undefined && !body.switches && body.build === undefined) { $("opts").close(); return; }
  const btn = $("opts-ok");
  btn.disabled = true;
  try {
    const res = await api("/api/settings", body);
    $("opts").close();
    lastLogLen = -1;
    toast(res.restarting ? `Restarting ${m.title}…` : `Saved — ${m.title} uses it the next time you switch to it.`);
  } catch (e) {
    $("opts-err").textContent = e.message;
  } finally {
    btn.disabled = false;
    poll();
  }
});

async function togglePictures(ev) {
  const on = ev.target.checked;
  try {
    await api("/api/pictures", { enabled: on });
    toast(on ? "Pictures are on — ComfyUI starts when one is asked for." : "Pictures are off — ComfyUI is stopped.");
  } catch (e) {
    ev.target.checked = !on;
    toast(e.message);
  }
  tuningLogAt = 0;
  poll();
}

function card(m, s, running, installing) {
  const c = el("article", "card");
  const isActive = s.active === m.key && !running;
  const isLoading = (running && s.job.target === m.key) || (!running && s.loading === m.key);
  const isInstalling = installing && (installing.target === `install:model:${m.key}` || installing.target.startsWith(`install:model:${m.key}@`));
  if (isActive) c.classList.add("active");
  if (isLoading || isInstalling) c.classList.add("loading");
  if (!m.installed) c.classList.add("missing");

  const head = el("div", "head");
  head.append(el("h3", "", m.title));
  const tags = el("div", "tags");
  if (m.recommended) tags.append(el("span", "tag", "Recommended"));
  else if (m.superseded_by) tags.append(el("span", "tag old", "Older recipe"));
  if (m.experimental) tags.append(el("span", "tag exp", "Experimental"));
  if (tags.childNodes.length) head.append(tags);
  c.append(head, el("div", "engine", m.engine), el("p", "muted", m.tagline));

  const chips = el("div", "chips");
  const build = chosenBuild(m);
  if (build) {
    const bc = el("span", "chip", build.label);
    bc.title = `${m.builds_label}: ${build.detail} — Options… chooses another`;
    chips.append(bc);
  }
  const ctxChip = el("span", "chip", `${fmtCtx(m.context)} context`);
  if (m.contexts) ctxChip.title = `Can also be served at ${m.contexts.filter((c) => c.tokens !== m.context).map((c) => c.label).join(" or ")} — Options…`;
  chips.append(ctxChip);
  for (const p of perfChips(m)) chips.append(p);
  const reads = inputsLabel(modelInputs(m));
  if (reads) {
    const r = el("span", "chip", reads);
    r.title = `Takes ${lc1(reads)} as input, besides text.`;
    chips.append(r);
  }
  for (const x of (m.switches || []).filter((y) => y.on !== y.default && !(y.on && y.adds_input))) {
    const o = el("span", `chip opt${x.warn && x.on ? " optwarn" : ""}`, x.on ? x.label : x.off_label || `${x.label}: off`);
    o.title = x.detail;
    chips.append(o);
  }
  if (m.disk_bytes) chips.append(el("span", "chip disk", `${fmtBytes(m.disk_bytes)} on disk`));
  if (isActive) chips.append(el("span", "chip on", "Serving now"));
  if (isLoading) chips.append(el("span", "chip wait", "Loading"));
  if (isInstalling) chips.append(el("span", "chip wait", m.installed ? "Updating" : "Installing"));
  else if (!m.installed) chips.append(el("span", "chip off", "Not installed"));
  c.append(chips);

  const more = el("details");
  more.append(el("summary", "", "Details"));
  const p = m.perf || {};
  const lines = [];
  if (p.prefill) lines.push(`Reads prompts at about ${Math.round(p.prefill).toLocaleString()} tokens/s.`);
  if (p.code) lines.push(`On code it decodes at about ${fmtRate(p.code)} tok/s.`);
  if (p.source) lines.push(`Speeds: ${p.source}.`);
  if (m.eta) lines.push(`Switching to it takes ${m.eta}.`);
  if (!m.installed && m.install && m.install.time) lines.push(`Install: ${m.install.time}${m.install.size_gb ? ` (~${m.install.size_gb} GB of disk)` : ""}.`);
  if (!m.installed && m.install_detail) lines.push(`Missing: ${m.install_detail}.`);
  if (m.anthropic_api) lines.push("Also speaks the Anthropic Messages API (for Claude Code and similar tools).");
  lines.push(...(m.notes || []));
  for (const l of lines) more.append(el("p", "", l));
  if (m.repo) {
    const a = el("a", "", "The recipe ↗");
    a.href = m.repo; a.target = "_blank"; a.rel = "noopener noreferrer";
    const pa = el("p"); pa.append(a); more.append(pa);
  }
  if (m.installed && m.updatable) {
    const u = el("button", "btn ghost small", isInstalling ? "Updating…" : "Update recipe…");
    u.disabled = !!installing || isLoading;
    u.title = "Pull the newest version of its recipe and prepare it.";
    u.addEventListener("click", () => confirmUpdate(m, isActive));
    const pu = el("p"); pu.append(u); more.append(pu);
  }
  c.append(more, el("div", "spacer"));

  const actions = el("div", "actions");
  if (m.installed) {
    const b = el("button", isActive ? "btn ghost" : "btn primary",
      isActive ? "Running" : isLoading ? "Loading…" : "Switch to this");
    b.disabled = isActive || running;
    b.addEventListener("click", () => confirmSwap(m));
    actions.append(b);
    if (isActive) {
      const busy = s.measuring === m.key;
      const ms = el("button", "btn ghost small", busy ? "Measuring…" : "Measure speed");
      ms.disabled = busy || running || !!s.measuring;
      ms.title = "Time one reply from it again (thinking off) — nothing restarts.";
      ms.addEventListener("click", () => measureAgain(m));
      actions.append(ms);
    }
    if (m.contexts || m.switches || m.builds) {
      const o = el("button", "btn ghost small", "Options…");
      o.disabled = running || isLoading;
      o.title = isActive ? "Change its quantization, window or settings (it restarts)." : "Choose its quantization, window and settings for the next time it starts.";
      if (!m.builds) o.title = o.title.replace(/its quantization, /, "its ");
      o.addEventListener("click", () => openOptions(m));
      actions.append(o);
    }
  } else {
    const b = el("button", "btn primary", isInstalling ? "Installing…" : build ? `Install ${build.label}` : "Install");
    b.disabled = !!installing;
    b.addEventListener("click", () => confirmInstall(m));
    actions.append(b);
    if (m.builds) {
      // which quantization to install, and its window and settings: chosen before the download
      const o = el("button", "btn ghost small", "Options…");
      o.disabled = !!installing;
      o.title = `Choose the ${lc1(m.builds_label)} to install, its window and settings.`;
      o.addEventListener("click", () => openOptions(m));
      actions.append(o);
    }
    if (m.install && (m.install.size_gb || m.install.time)) {
      actions.append(el("span", "meta", [m.install.size_gb ? `~${m.install.size_gb} GB` : "", (m.install.time || "").split(":")[0]].filter(Boolean).join(" · ")));
    }
  }
  if (me && me.role === "admin" && (m.installed || m.disk_bytes > 0 || m.custom)) {
    const d = el("button", "btn ghost small danger", m.installed || m.disk_bytes > 0 ? "Delete…" : "Remove…");
    d.disabled = isActive || isLoading || running || !!installing;
    d.title = isActive ? "Switch to another model first." : "Take it off this box and free its disk space.";
    d.addEventListener("click", () => deleteModel(m));
    actions.append(d);
  }
  c.append(actions);
  return c;
}

/* "Installing X", "Deleted X", "Couldn't remove Y": the headline of an install, delete or removal job. */
function jobTitle(job) {
  const t = job.target || "";
  const run = job.state === "running", done = job.state === "done";
  if (t.startsWith("install:model:")) {
    const [k, variant] = t.slice("install:model:".length).split("@");
    const n = variant ? `${modelTitle(k)}'s long-context build` : modelTitle(k);
    if (job.kind === "update") return run ? `Updating ${n}` : done ? `Updated ${n}` : `Couldn't update ${n}`;
    return run ? `Installing ${n}` : done ? `Installed ${n}` : `Couldn't install ${n}`;
  }
  if (t.startsWith("delete:")) {
    const n = modelTitle(t.slice("delete:".length));
    return run ? `Deleting ${n}` : done ? `Deleted ${n}` : `Couldn't delete ${n}`;
  }
  if (t.startsWith("voice-install:") || t.startsWith("voice-remove:")) {
    const n = voiceTitle(t.slice(t.indexOf(":") + 1));
    if (t.startsWith("voice-install:")) return run ? `Installing ${n}` : done ? `Installed ${n}` : `Couldn't install ${n}`;
    return run ? `Removing ${n}` : done ? `Removed ${n}` : `Couldn't remove ${n}`;
  }
  if (t.startsWith("delete-other:")) {
    const [, kind, ...rest] = t.split(":");
    const n = kind === "builder" ? "Docker's build cache" : rest.join(":");
    return run ? `Removing ${n}` : done ? `Removed ${n}` : `Couldn't remove ${n}`;
  }
  const name = t.replace("install:", "").replace("model:", "model ");
  return run ? `Installing ${name}` : done ? `Finished: ${name}` : `Failed: ${name}`;
}

function renderJob(box, job, ids, kind) {
  if (!job) { box.hidden = true; return; }
  box.hidden = false;
  let title;
  if (kind === "swap" && job.kind === "context") {
    const t = modelTitle(job.target), c = fmtCtx(job.context);
    title = job.state === "running" ? `Restarting ${t} at ${c}` : job.state === "done" ? `${t} serves ${c}` : `Couldn't change ${t} to ${c}`;
  } else if (kind === "swap" && job.kind === "settings") {
    const t = modelTitle(job.target), c = job.change || "new settings";
    title = job.state === "running" ? `Restarting ${t}: ${c}` : job.state === "done" ? `${t} restarted: ${c}` : `Couldn't change ${t}: ${c}`;
  } else if (kind === "swap") {
    const t = modelTitle(job.target);
    title = job.state === "running" ? `Switching to ${t}` : job.state === "done" ? `Switched to ${t}` : `Couldn't switch to ${t}`;
  } else {
    title = jobTitle(job);
  }
  ids.title.textContent = title;
  const end = job.finished || Date.now() / 1000;
  const m = status && status.models[job.target];
  ids.time.textContent = (job.state === "running" ? "Elapsed " : "Took ") + fmtDur(end - job.started)
    + (kind === "swap" && job.state === "running" && m && m.eta ? ` · usually ${m.eta}` : "");

  ids.steps.replaceChildren();
  for (const st of job.steps) {
    const li = el("li", st.state);
    li.append(el("span", "ic"));
    const body = el("div");
    body.append(el("div", "", st.label));
    if (st.detail) body.append(el("div", "d", st.detail));
    li.append(body);
    if (st.started) {
      const e = (st.finished || Date.now() / 1000) - st.started;
      if (st.state !== "pending" && e >= 1) li.append(el("span", "t", fmtDur(e)));
    }
    ids.steps.append(li);
  }

  const msg = job.state === "failed" ? [job.error, job.note].filter(Boolean).join(" ") : job.note;
  ids.note.hidden = !msg || (job.state === "running" && !job.note);
  ids.note.className = `note${job.state === "failed" ? " bad" : ""}`;
  ids.note.textContent = msg || "";

  const last = kind === "swap" ? lastLogLen : kind === "storage" ? stLastLogLen : kind === "voice" ? vLastLogLen : lastInstallLogLen;
  if (job.log_total !== last) {
    if (kind === "swap") lastLogLen = job.log_total;
    else if (kind === "storage") stLastLogLen = job.log_total;
    else if (kind === "voice") vLastLogLen = job.log_total;
    else lastInstallLogLen = job.log_total;
    writeLog(ids.log, job.log);
  }
  if (job.state === "failed") ids.logWrap.open = true;
}

function writeLog(pre, log) {
  const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
  pre.textContent = log.map((l) => {
    const d = new Date(l.t * 1000);
    return `${d.toLocaleTimeString([], { hour12: false })}  ${l.m}`;
  }).join("\n");
  if (atBottom) pre.scrollTop = pre.scrollHeight;
}

function ask(title, body, okLabel) {
  return new Promise((resolve) => {
    $("confirm-title").textContent = title;
    $("confirm-body").textContent = body;
    $("confirm-ok").textContent = okLabel || "Confirm";
    const d = $("confirm");
    d.returnValue = "";
    d.showModal();
    d.addEventListener("close", function once() {
      d.removeEventListener("close", once);
      resolve(d.returnValue === "ok");
    });
  });
}

async function confirmSwap(m) {
  const cur = status.active ? status.models[status.active].title : null;
  const opts = changedSwitches(m);
  const build = chosenBuild(m);
  const withOpts = m.contexts || opts.length || build
    ? ` It starts${build ? ` as ${build.label}` : ""} with a ${fmtCtx(m.context)} window${opts.length ? `, ${opts.map(lc1).join(", ")}` : ""} (Options… on its card changes that).` : "";
  const ok = await ask(`Switch to ${m.title}?`,
    (cur ? `${cur} will stop, then ` : "") +
    `${m.title} loads (${m.eta || "a few minutes"}).${withOpts} ` +
    (isWin() ? `The API at http://127.0.0.1:${apiPort()}/v1 keeps the same address and key. `
      : "OpenClaw is repointed automatically, and the API at :11443 keeps the same address and key. ") +
    "If the new model fails to start, the previous one is brought back.", "Switch");
  if (!ok) return;
  try {
    await api("/api/swap", { target: m.key });
    lastLogLen = -1;
    toast(`Switching to ${m.title}…`);
    poll();
  } catch (e) { toast(e.message); }
}

async function confirmInstall(m) {
  const i = m.install || {};
  const build = chosenBuild(m);
  const ok = await ask(`Install ${m.title}${build ? ` ${build.label}` : ""}?`,
    `${sentence(i.time) || "This downloads the model and sets it up."}${i.size_gb ? ` It needs about ${i.size_gb} GB of free disk.` : ""} ` +
    "It runs on the box by itself — you can close this page — and the model that's serving now keeps serving." +
    (i.note ? ` ${i.note}` : ""), "Install");
  if (!ok) return;
  try {
    await api("/api/models/install", { key: m.key });
    lastInstallLogLen = -1;
    toast(`Installing ${m.title}…`);
    poll();
  } catch (e) { toast(e.message); }
}

async function measureAgain(m) {
  try {
    await api("/api/measure", {});
    toast(`Measuring ${m.title}… one reply, about half a minute.`);
  } catch (e) { toast(e.message); }
  poll();
}

$("progress-cancel").addEventListener("click", async () => {
  const job = status && status.job;
  if (!job || job.state !== "running") return;
  const t = modelTitle(job.target);
  const back = job.kind === "swap" ? (job.source && job.source !== job.target ? modelTitle(job.source) : null) : t;
  const ok = await ask(job.kind === "swap" ? `Stop switching to ${t}?` : `Stop restarting ${t}?`,
    "It stops at the next safe point (while it waits for memory or for the model to answer) — a step that is running, " +
    "such as stopping a model, finishes first. " +
    (back ? `Then ${back} is brought back${job.kind === "swap" ? "" : " with its previous settings"}.` : "Then nothing is serving until you switch to a model."),
    "Cancel the switch");
  if (!ok) return;
  try { await api("/api/swap/cancel", {}); toast("Cancelling…"); } catch (e) { toast(e.message); }
  poll();
});

async function confirmUpdate(m, serving) {
  const i = m.install || {};
  const ok = await ask(`Update ${m.title}'s recipe?`,
    "Pulls the newest version of its recipe from GitHub and prepares it — a new engine image is built if the recipe " +
    "changed it, and weights that are already downloaded aren't fetched again. It runs on the box by itself. " +
    (serving ? "The model keeps serving meanwhile and uses the new version the next time it starts (switch to it again, or change an option)."
      : "The new version is used the next time you switch to it.") +
    (i.note ? ` ${i.note}` : ""), "Update");
  if (!ok) return;
  try {
    await api("/api/models/install", { key: m.key });
    lastInstallLogLen = -1;
    toast(`Updating ${m.title}…`);
    poll();
  } catch (e) { toast(e.message); }
}

/* ───────────── voice: the speech models Vision Server talks with ───────────── */

let voiceTimer = null;
let voiceData = null;
let vLastLogLen = -1;

function voiceTitle(key) {
  const x = voiceData && voiceData.engines.find((e) => e.key === key);
  return x ? x.title : key;
}

async function loadVoice() {
  clearTimeout(voiceTimer);
  if (activeTab !== "voice") return;
  let job = null;
  try {
    [voiceData, job] = await Promise.all([api("/api/voice"), api("/api/provisioning/job").then((r) => r.job)]);
  } catch (e) {
    if (e.status === 401) return boot();
    voiceMsg(e.message, true);
    voiceTimer = setTimeout(loadVoice, 10000);
    return;
  }
  const vjob = job && (job.target || "").startsWith("voice-") ? job : null;
  renderVoice(voiceData, vjob, job && job.state === "running");
  const busy = (job && job.state === "running") || voiceData.engines.some((x) => x.state === "starting");
  voiceTimer = setTimeout(loadVoice, busy ? 2000 : 8000);
}

function voiceMsg(text, bad) {
  const n = $("voice-note");
  n.hidden = !text;
  n.className = `note slim${bad ? " bad" : ""}`;
  n.textContent = text || "";
}

const VOICE_STATE = { starting: "Starting", paused: "Paused: no room", stopped: "Off", not_installed: "Not installed" };

function renderVoice(d, job, installerBusy) {
  const mem = d.memory || {};
  $("voice-mem").textContent = mem.total
    ? `${Math.round(mem.available)} GiB of ${Math.round(mem.total)} GiB memory free${d.serving ? ` beside ${d.serving}` : ""}` : "";
  for (const role of ["speak", "hear"]) {
    const list = d.engines.filter((x) => x.role === role).sort((a, b) => a.order - b.order);
    $(`voice-${role}`).replaceChildren(...list.map((x) => voiceCard(x, d, job, installerBusy)));
  }
  const recent = job && (job.state === "running" || Date.now() / 1000 - (job.finished || 0) < 600);
  renderJob($("vjob"), recent ? job : null, {
    title: $("vjob-title"), time: $("vjob-time"), steps: $("vjob-steps"), note: $("vjob-note"),
    log: $("vjob-log"), logWrap: $("vjob-log-wrap"),
  }, "voice");
}

function voiceCard(x, d, job, installerBusy) {
  const c = el("article", "card");
  const running = job && job.state === "running";
  const mine = running && (job.target === `voice-install:${x.key}` || job.target === `voice-remove:${x.key}`);
  if (x.chosen && x.state === "ready") c.classList.add("active");
  if (mine || (x.chosen && x.state === "starting")) c.classList.add("loading");
  if (!x.installed) c.classList.add("missing");

  const head = el("div", "head");
  head.append(el("h3", "", x.title));
  const tags = el("div", "tags");
  if (x.nvidia) tags.append(el("span", "tag nv", "NVIDIA"));
  if (x.kind === "builtin") tags.append(el("span", "tag old", "Built in"));
  if (tags.childNodes.length) head.append(tags);
  c.append(head, el("div", "engine", x.engine), el("p", "muted", x.tagline));

  const chips = el("div", "chips");
  if (x.languages) chips.append(el("span", "chip", x.languages === 1 ? "English" : `${x.languages} languages`));
  if (x.voices) chips.append(el("span", "chip", `${x.voices} voices`));
  if (x.need_gib) {
    const m = el("span", "chip", `~${x.need_gib} GiB while on`);
    m.title = "Memory it holds while it runs, beside the model. It pauses while another model loads, and holds nothing when it's off.";
    chips.append(m);
  }
  if (mine) chips.append(el("span", "chip wait", job.target.startsWith("voice-remove:") ? "Removing" : "Installing"));
  else if (x.chosen && x.state === "ready") chips.append(el("span", "chip on", "Vision uses this"));
  else if (x.chosen) chips.append(el("span", `chip ${x.state === "starting" ? "wait" : "off"}`, VOICE_STATE[x.state] || x.state));
  else if (!x.installed) chips.append(el("span", "chip off", "Not installed"));
  c.append(chips);
  if ((x.chosen && x.state !== "ready") || (x.kind === "nim" && x.installed)) c.append(el("p", "muted small", x.detail));

  const more = el("details");
  more.append(el("summary", "", "Details"));
  const lines = [];
  if (!x.installed && x.install && x.install.time) lines.push(`Install: ${x.install.time}${x.install.size_gb ? ` (~${x.install.size_gb} GB of disk)` : ""}.`);
  lines.push(...(x.notes || []));
  if (x.url) lines.push(`Runs on ${x.url} (this box only).`);
  if (x.folder && x.installed) lines.push(`Files: ${x.folder}`);
  for (const l of lines) more.append(el("p", "", l));
  if (x.log && x.log.length) {
    more.append(el("p", "", `Its last lines (docker logs ${x.container}):`));
    more.append(el("pre", "log", x.log.join("\n")));
  }
  if (x.repo) {
    const a = el("a", "", "The model card ↗");
    a.href = x.repo; a.target = "_blank"; a.rel = "noopener noreferrer";
    const pa = el("p"); pa.append(a); more.append(pa);
  }
  c.append(more, el("div", "spacer"));

  const actions = el("div", "actions");
  const admin = me && me.role === "admin";
  if (!x.installed) {
    if (x.needs_ngc_key && !d.ngc_key) {
      const b = el("button", "btn primary", admin ? "Add an NGC key first" : "Needs an NGC key");
      b.disabled = !admin;
      b.title = "NVIDIA's registry needs a free NGC API key: an admin saves it on the Settings tab.";
      b.addEventListener("click", () => switchTab("settings"));
      actions.append(b);
    } else {
      const b = el("button", "btn primary", mine ? "Installing…" : "Install");
      b.disabled = !!installerBusy;
      b.title = installerBusy ? "Another install or removal is running; this one can start when it's done." : "";
      b.addEventListener("click", () => installVoice(x));
      actions.append(b);
    }
    if (x.install && (x.install.size_gb || x.install.time)) {
      actions.append(el("span", "meta", [x.install.size_gb ? `~${x.install.size_gb} GB` : "", (x.install.time || "").split(":")[0]].filter(Boolean).join(" · ")));
    }
  } else if (!x.chosen) {
    const b = el("button", "btn primary", "Use this");
    b.disabled = !!mine;
    b.addEventListener("click", () => chooseVoice(x));
    actions.append(b);
  } else if (x.kind === "nim" && (x.state === "paused" || x.state === "stopped")) {
    const b = el("button", "btn primary", "Start it");
    b.title = "Start it now, if there's room beside the model that's serving.";
    b.addEventListener("click", () => chooseVoice(x, true));
    actions.append(b);
  } else {
    const b = el("button", "btn ghost", x.state === "starting" ? "Starting…" : "In use");
    b.disabled = true;
    actions.append(b);
  }
  if (admin && x.removable) {
    const r = el("button", "btn ghost small danger", "Remove…");
    r.disabled = !!installerBusy;
    r.title = "Take it off this box and free its disk space.";
    r.addEventListener("click", () => removeVoice(x));
    actions.append(r);
  }
  c.append(actions);
  return c;
}

async function installVoice(x) {
  const i = x.install || {};
  const nim = x.kind === "nim";
  const ok = await ask(`Install ${x.title}?`,
    `${sentence(i.time) || "This downloads it and sets it up."}${i.size_gb ? ` It needs about ${i.size_gb} GB of free disk.` : ""} ` +
    "It runs on the box by itself; you can close this page. " +
    (nim ? `While it's on it holds about ${x.need_gib} GiB of memory beside the model; when you switch models it pauses while the new one loads, and starts again if there's room. ` : "") +
    `When it's ready, Vision ${x.role === "speak" ? "speaks" : "listens"} with it from the next conversation.`, "Install");
  if (!ok) return;
  try {
    await api("/api/voice/install", { key: x.key });
    vLastLogLen = -1;
    voiceMsg("");
    toast(`Installing ${x.title}…`);
  } catch (e) { voiceMsg(e.message, true); }
  loadVoice();
}

async function chooseVoice(x, start) {
  if (x.kind === "nim" && !start) {
    const ok = await ask(`Speak with ${x.title}?`,
      `It starts now and holds about ${x.need_gib} GiB of memory beside the model that's serving; ` +
      "Vision speaks with it from the next conversation once it's ready (a minute or two). Choosing another voice turns it off again.", "Use it");
    if (!ok) return;
  }
  try {
    voiceData = await api("/api/voice", { role: x.role, key: x.key });
    voiceMsg("");
    toast(start ? `Starting ${x.title}…` : `Vision ${x.role === "speak" ? "speaks" : "listens"} with ${x.title} now.`);
  } catch (e) { voiceMsg(e.message, true); }
  loadVoice();
}

async function removeVoice(x) {
  const ok = await ask(`Remove ${x.title}?`,
    (x.kind === "nim" ? "Its container, its image and its downloaded model are deleted" : "Its downloaded files are deleted") +
    (x.install && x.install.size_gb ? ` (about ${x.install.size_gb} GB).` : ".") +
    (x.chosen ? ` Vision goes back to its built-in ${x.role === "speak" ? "voice" : "speech recognition"}.` : "") +
    " You can install it again later.", "Remove");
  if (!ok) return;
  try {
    await api("/api/voice/remove", { key: x.key });
    vLastLogLen = -1;
    toast(`Removing ${x.title}…`);
  } catch (e) { voiceMsg(e.message, true); }
  loadVoice();
}

async function loadNgcKey() {
  try {
    const r = await api("/api/ngc/token");
    $("ngc-key-status").textContent = r.set ? `A key is set (${r.source}).` : "No key is set. Only NVIDIA's speech models need one.";
    $("btn-ngc-key-clear").hidden = r.source !== "settings";
  } catch (e) { if (e.status === 401) boot(); }
}

$("btn-ngc-key").addEventListener("click", async () => {
  try {
    await api("/api/ngc/token", { key: $("ngc-key").value.trim() });
    $("ngc-key").value = "";
    toast("Saved.");
    loadNgcKey();
  } catch (e) { toast(e.message); }
});

$("btn-ngc-key-clear").addEventListener("click", async () => {
  try { await api("/api/ngc/token", { key: "" }); toast("Removed."); loadNgcKey(); }
  catch (e) { toast(e.message); }
});

/* ───────────── storage: disk space, deleting models ───────────── */

let storageTimer = null;
let stLastLogLen = -1;

function showDialog(d) {
  return new Promise((resolve) => {
    d.returnValue = "";
    d.showModal();
    d.addEventListener("close", function once() {
      d.removeEventListener("close", once);
      resolve(d.returnValue === "ok");
    });
  });
}

async function loadStorage(fresh) {
  clearTimeout(storageTimer);
  if (activeTab !== "storage") return;
  let data, job;
  try {
    [data, job] = await Promise.all([api(`/api/storage${fresh ? "?fresh=1" : ""}`), api("/api/provisioning/job").then((r) => r.job)]);
  } catch (e) {
    if (e.status === 401) return boot();
    toast(e.message);
    return;
  }
  renderStorage(data);
  renderStorageJob(job);
  const busy = data.scanning || (job && job.state === "running");
  storageTimer = setTimeout(() => loadStorage(false), busy ? 1500 : 20000);
}

$("btn-rescan").addEventListener("click", () => { toast("Measuring…"); loadStorage(true); });

function renderStorageJob(job) {
  const recent = job && (job.state === "running" || Date.now() / 1000 - (job.finished || 0) < 600);
  renderJob($("st-job"), recent ? job : null, {
    title: $("st-job-title"), time: $("st-job-time"), steps: $("st-job-steps"), note: $("st-job-note"),
    log: $("st-job-log"), logWrap: $("st-job-log-wrap"),
  }, "storage");
}

const PART_KIND = { weights: "Model weights", image: "Docker image", recipe: "Recipe (git checkout)", cache: "Caches and state" };

function renderStorage(d) {
  const adm = me && me.role === "admin";
  const modelsBytes = d.models_total || 0;
  const otherBytes = (d.other || []).filter((o) => o.kind !== "builder").reduce((a, o) => a + (o.bytes || 0), 0);
  const home = Math.max(0, d.disks.findIndex((x) => x.roles.some((r) => r.label.startsWith("Hugging Face"))));

  const box = $("st-disks");
  box.replaceChildren();
  d.disks.forEach((disk, i) => {
    const w = el("div", "st-disk");
    const line = el("div", "st-line");
    line.append(rich("span", `**${disk.mount}** · ${fmtBytes(disk.used)} used of ${fmtBytes(disk.total)}`),
      el("span", disk.free < 40e9 ? "neg" : "muted", `${fmtBytes(disk.free)} free`));
    const models = i === home ? modelsBytes : 0, other = i === home ? otherBytes : 0;
    const system = Math.max(0, disk.used - models - other);
    const bar = el("div", "st-bar");
    for (const [cls, n] of [["seg-models", models], ["seg-other", other], ["seg-system", system]]) {
      const seg = el("i", cls);
      seg.style.width = `${Math.min(100, n / disk.total * 100).toFixed(2)}%`;
      bar.append(seg);
    }
    const legend = el("div", "st-legend");
    legend.append(el("span", "l-models", `Models ${fmtBytes(models)}`),
      el("span", "l-other", `Other model files ${fmtBytes(other)}`),
      el("span", "l-system", `Everything else ${fmtBytes(system)}`));
    w.append(line, bar, legend, el("div", "st-roles", disk.roles.map((r) => `${r.label}: ${r.path}`).join(" · ")));
    box.append(w);
  });
  if (!d.disks.length) box.append(el("p", "muted", "Couldn't read the disks."));

  const dock = d.docker && d.docker.Images
    ? ` Docker images take ${fmtBytes(d.docker.Images.bytes)} (${fmtBytes(d.docker.Images.reclaimable)} of it isn't used by a container).` : "";
  $("st-status").textContent = d.scanning ? "Measuring what each model takes… this can take a minute on a big drive."
    : d.error ? `Couldn't finish measuring: ${d.error}`
      : d.at ? `Measured ${fmtWhen(d.at)}.${dock}` : "";

  const list = $("st-models");
  list.replaceChildren();
  const ms = (d.models || []).filter((m) => m.bytes > 0).sort((a, b) => b.bytes - a.bytes);
  if (!ms.length) list.append(el("p", "muted", d.scanning || !d.at ? "Measuring…" : "No models are installed yet."));
  const max = Math.max(1, ...ms.map((m) => m.bytes));
  for (const m of ms) {
    const row = el("div", "st-model");
    const line = el("div", "line");
    const name = el("div");
    name.append(el("span", "name", m.title));
    if (m.custom) name.append(document.createTextNode(" "), el("span", "chip", "Added by you"));
    line.append(name, el("div", "size", fmtBytes(m.bytes)));
    if (adm) {
      const del = el("button", "btn ghost small danger", m.bytes_freed > 0 ? `Free up ${fmtBytes(m.bytes_freed)}` : "Delete…");
      del.title = "See what would be removed before anything is.";
      del.addEventListener("click", () => deleteModel({ key: m.key, title: m.title, custom: m.custom }));
      line.append(del);
    }
    const mini = el("div", "minibar");
    const fill = el("i");
    fill.style.width = `${(m.bytes / max * 100).toFixed(1)}%`;
    mini.append(fill);
    const more = el("details");
    more.append(el("summary", "", `${m.parts.length} thing${m.parts.length === 1 ? "" : "s"} it uses`));
    const ul = el("ul", "st-parts");
    for (const p of m.parts) {
      const li = el("li");
      const left = el("span", "", `${PART_KIND[p.kind] || p.kind}: ${p.label}`);
      if (p.shared_with.length) left.append(el("span", "share", `also: ${p.shared_with.join(", ")}`));
      li.append(left, el("span", "", fmtBytes(p.bytes)));
      ul.append(li);
    }
    more.append(ul);
    row.append(line, mini, more);
    list.append(row);
  }

  const other = (d.other || []);
  $("st-other-panel").hidden = !other.length;
  const ob = $("st-other");
  ob.replaceChildren();
  for (const o of other) {
    const row = el("div", "st-other-row");
    const name = el("div");
    name.append(el("div", "name", o.label));
    name.append(el("div", "muted small", [o.kind === "hf" ? "Downloaded weights" : o.kind === "image" ? "Docker image" : "Docker", o.note].filter(Boolean).join(" · ")));
    row.append(name, el("div", "size", fmtBytes(o.bytes)));
    if (adm && o.removable) {
      const rm = el("button", "btn ghost small danger", "Remove…");
      rm.addEventListener("click", () => removeOther(o));
      row.append(rm);
    } else row.append(el("span"));
    ob.append(row);
  }
}

function listInto(box, heading, items, keep) {
  box.replaceChildren();
  if (!items.length) return;
  box.append(el("h4", "", heading));
  const ul = el("ul", "del-list");
  for (const p of items) {
    const li = el("li");
    const left = el("span");
    left.append(document.createTextNode(p.label));
    const why = [PART_KIND[p.kind] || p.kind];
    if (keep && p.kept_for && p.kept_for.length) why.push(`also used by ${p.kept_for.join(", ")}`);
    left.append(el("span", "why", why.join(" · ")));
    li.append(left, el("span", "", fmtBytes(p.bytes)));
    ul.append(li);
  }
  box.append(ul);
}

async function deleteModel(m) {
  let plan;
  try { plan = await api(`/api/storage/plan?key=${encodeURIComponent(m.key)}`); }
  catch (e) { return toast(e.message); }
  const files = plan.remove.length > 0;
  $("del-title").textContent = `${files || plan.installed ? "Delete" : "Remove"} ${plan.title}?`;
  $("del-blockers").replaceChildren(...plan.blockers.map((b) => el("p", "note bad slim", b)));
  $("del-intro").textContent = files
    ? `This takes it off the ${isWin() ? "PC" : "box"} and frees about ${fmtBytes(plan.bytes)}. Its measured speed is forgotten${plan.custom ? ", it leaves the list of models," : ""}${isWin() ? "" : " and its entry in OpenClaw's config is tidied"}. You can install it again later.`
    : plan.custom ? "Nothing is downloaded for it; it only leaves the list of models." : "None of its files are on the disk, so there's nothing to free.";
  listInto($("del-remove"), "Will be removed", plan.remove, false);
  listInto($("del-keep"), "Stays, because another installed model uses it", plan.keep, true);
  const ok = $("del-ok");
  ok.disabled = plan.blockers.length > 0;
  ok.textContent = files ? `Delete and free ${fmtBytes(plan.bytes)}` : "Remove";
  if (!await showDialog($("del"))) return;
  try {
    await api("/api/models/delete", { key: m.key });
    toast(`Deleting ${plan.title}…`);
    lastInstallLogLen = stLastLogLen = -1;
    if (activeTab === "storage") loadStorage(true); else poll();
  } catch (e) { toast(e.message); }
}

async function removeOther(o) {
  const what = o.kind === "builder" ? "Docker's build cache" : o.label;
  const why = o.kind === "hf" ? `This deletes the downloaded weights (${fmtBytes(o.bytes)}). You can download them again later.`
    : o.kind === "image" ? `Removes this docker image (${fmtBytes(o.bytes)}).`
      : "Clears the layers docker keeps from earlier image builds. Nothing that's installed is affected; the next build is just slower.";
  if (!await ask(`Remove ${what}?`, why, "Remove")) return;
  try {
    await api("/api/storage/remove", { kind: o.kind, name: o.name });
    toast("Removing…");
    stLastLogLen = -1;
    loadStorage(true);
  } catch (e) { toast(e.message); }
}

/* ───────────── add a model from Hugging Face ───────────── */

let hfInfo = null;
let hfUrl = "";
let hfAction = null;

$("btn-hf").addEventListener("click", () => {
  $("hf-url").value = "";
  $("hf-err").textContent = "";
  $("hf-result").replaceChildren();
  $("hf-add").hidden = true;
  hfInfo = hfAction = null;
  $("hf").showModal();
  $("hf-url").focus();
});
$("hf-look").addEventListener("click", hfLookup);
// Enter in any field of the form must not fall through to its first submit button ("Close").
$("hf-form").addEventListener("keydown", (ev) => {
  if (ev.key !== "Enter" || ev.target.tagName !== "INPUT" || ev.target.type === "checkbox") return;
  ev.preventDefault();
  if (ev.target.id === "hf-url") hfLookup();
});

async function hfLookup() {
  const url = $("hf-url").value.trim();
  $("hf-err").textContent = "";
  $("hf-add").hidden = true;
  $("hf-result").replaceChildren();
  hfInfo = hfAction = null;
  if (!url) return;
  const look = $("hf-look");
  look.disabled = true;
  look.textContent = "Looking…";
  try {
    hfUrl = url;
    hfInfo = await api("/api/hf/inspect", { url });
    renderHf(hfInfo);
  } catch (e) { $("hf-err").textContent = e.message; }
  finally { look.disabled = false; look.textContent = "Look it up"; }
}

function renderHf(r) {
  const box = $("hf-result");
  box.replaceChildren();
  const card = el("div", "hf-card");
  card.append(el("h4", "", r.title));
  const link = el("a", "sub", `huggingface.co/${r.repo}`);
  link.href = `https://huggingface.co/${r.repo}`; link.target = "_blank"; link.rel = "noopener noreferrer";
  card.append(link);
  const kv = el("dl", "kv");
  const row = (k, v) => { if (v) kv.append(el("dt", "", k), el("dd", "", v)); };
  row("Format", [r.quantization || r.format, r.architecture].filter(Boolean).join(" · "));
  row("Size", r.gguf && r.gguf.length
    ? `${fmtBytes(r.size_bytes)} to ${fmtBytes(r.size_max_bytes)}, depending on the quantization you pick`
    : `${fmtBytes(r.size_bytes)} in ${r.files} files`);
  row("Context", r.context_native ? `${fmtCtx(r.context_native)} tokens (the model's own limit)` : "");
  row("License", r.license);
  const small = r.gguf && r.gguf.length ? " at the smallest quantization" : "";
  row("Memory", r.memory_gib ? `about ${r.memory_gib} GiB needed${small}${r.memory_total_gib ? `, this box has ${Math.round(r.memory_total_gib)}` : ""}` : "");
  row("Disk", `${fmtBytes(r.size_bytes)} to download${small}, ${fmtBytes(r.disk_free)} free`);
  row("Runs on", r.profile_label || "no engine here can run it");
  card.append(kv);
  box.append(card);
  for (const w of r.warnings) box.append(el("p", "note warn slim", w));
  for (const p of r.problems) box.append(el("p", "note bad slim", p));

  const add = $("hf-add");
  if (r.catalog_key) {
    box.append(rich("p", `**${r.catalog_title}** in the model list already runs this${r.catalog_installed ? " and it's installed." : "."}`, "note slim"));
    add.textContent = r.catalog_installed ? "Switch to it" : `Install ${r.catalog_title}`;
    add.hidden = false;
    hfAction = { type: r.catalog_installed ? "switch" : "install", key: r.catalog_key };
    return;
  }
  if (!r.supported) return;

  const opts = el("div", "hf-opts");
  const field = (label, input) => { const l = el("label", "", label); l.append(input); return l; };
  const title = el("input"); title.id = "hf-title"; title.value = r.title; title.maxLength = 80;
  opts.append(field("Name on the card", title));
  const ctx = el("input"); ctx.id = "hf-ctx"; ctx.type = "number"; ctx.step = "1024"; ctx.min = "2048";
  ctx.value = r.context_default; if (r.context_native) ctx.max = r.context_native;
  opts.append(field(`Context window (tokens${r.context_native ? `, up to ${r.context_native.toLocaleString()}` : ""}) — bigger uses more memory`, ctx));
  if (r.gguf && r.gguf.length) {
    const sel = el("select"); sel.id = "hf-gguf";
    for (const g of r.gguf) sel.append(Object.assign(el("option", "", `${g.label} — ${fmtBytes(g.bytes)}`), { value: g.id }));
    sel.selectedIndex = Math.floor(r.gguf.length / 2);
    opts.append(field("Which file", sel));
  }
  if (r.profile === "vllm-spark") {
    const adv = el("details");
    adv.append(el("summary", "", "Advanced: more vLLM arguments"));
    const extra = el("input"); extra.id = "hf-extra"; extra.placeholder = "--tool-call-parser hermes --enable-auto-tool-choice";
    extra.spellcheck = false;
    adv.append(field("Extra arguments for vllm serve", extra));
    const trust = el("input"); trust.id = "hf-trust"; trust.type = "checkbox";
    const tl = el("label", "check"); tl.append(trust, document.createTextNode(" Let the model run its own code (trust remote code). Only for repos you trust."));
    adv.append(tl);
    opts.append(adv);
  }
  box.append(opts);
  add.textContent = "Add and install";
  add.hidden = false;
  hfAction = { type: "add" };
}

$("hf-add").addEventListener("click", async (ev) => {
  ev.preventDefault();
  if (!hfAction || !hfInfo) return;
  const btn = $("hf-add");
  btn.disabled = true;
  $("hf-err").textContent = "";
  try {
    if (hfAction.type === "switch") {
      $("hf").close();
      return confirmSwap(status.models[hfAction.key]);
    }
    if (hfAction.type === "install") {
      await api("/api/models/install", { key: hfAction.key });
    } else {
      const body = { url: hfUrl, title: $("hf-title").value.trim(), context: +$("hf-ctx").value || undefined };
      if ($("hf-gguf")) body.gguf = $("hf-gguf").value;
      if ($("hf-extra")) { body.extra_args = $("hf-extra").value; body.trust_remote_code = $("hf-trust").checked; }
      await api("/api/hf/add", body);
    }
    $("hf").close();
    lastInstallLogLen = -1;
    toast("Installing — it runs on the box by itself; you can close this page.");
    switchTab("models");
  } catch (e) {
    $("hf-err").textContent = e.message;
    poll();
  } finally { btn.disabled = false; }
});

async function loadHfToken() {
  try {
    const r = await api("/api/hf/token");
    $("hf-token-status").textContent = r.set ? `A token is set (${r.source}).` : "No token is set. Public models don't need one.";
    $("btn-hf-token-clear").hidden = r.source !== "settings";
    // What on this box needs one: the settings that download something gated (Flash Next's abliterated overlay).
    const st = status || await api("/api/status");
    const needed = [];
    for (const m of Object.values(st.models || {}).sort((a, b) => a.order - b.order)) {
      for (const x of (m.switches || []).filter((y) => y.needs_hf_token)) needed.push({ m, x });
    }
    const ul = $("hf-needed");
    ul.replaceChildren(...needed.map(({ m, x }) => {
      const li = rich("li", `**${m.title} ▸ ${x.label}**${x.on ? " (on)" : ""} — `);
      if (x.gated_repo) {
        const a = el("a", "", `accept its terms on Hugging Face ↗`);
        a.href = `https://huggingface.co/${x.gated_repo}`; a.target = "_blank"; a.rel = "noopener noreferrer";
        li.append(a);
      } else li.append(document.createTextNode("downloads a gated file"));
      return li;
    }));
    ul.hidden = !needed.length;
  } catch (e) { if (e.status === 401) boot(); }
}

$("btn-hf-token").addEventListener("click", async () => {
  try {
    await api("/api/hf/token", { token: $("hf-token").value.trim() });
    $("hf-token").value = "";
    toast("Saved.");
    loadHfToken();
  } catch (e) { toast(e.message); }
});

$("btn-hf-token-clear").addEventListener("click", async () => {
  try { await api("/api/hf/token", { token: "" }); toast("Removed."); loadHfToken(); }
  catch (e) { toast(e.message); }
});

/* ───────────── connect ───────────── */

let connectInfo = null;
let toolKey = "env";

async function loadConnect(anchor) {
  try {
    const [info, toks] = await Promise.all([api("/api/connect"), api("/api/tokens")]);
    connectInfo = info;
    renderApiRows(info);
    renderTools();
    renderTokens(toks.tokens || []);
    $("fp").textContent = info.fingerprint || "(no certificate yet)";
    const target = anchor && $(sectionId(anchor));
    const calm = matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (target) target.scrollIntoView({ behavior: calm ? "auto" : "smooth", block: "start" });
  } catch (e) {
    if (e.status === 401) return boot();
    toast(e.message);
  }
}

function credRow(label, value, { link = false, src = "" } = {}) {
  const row = el("div", "cred");
  row.append(el("div", "k", label));
  const code = el("code", "", value || "—");
  row.append(code);
  const actions = el("div", "row");
  if (value) {
    const copy = el("button", "btn ghost small", "Copy");
    copy.addEventListener("click", () => copyText(value, code));
    actions.append(copy);
    if (link) {
      const a = el("a", "btn ghost small", "Open");
      a.href = value; a.target = "_blank"; a.rel = "noopener noreferrer";
      actions.append(a);
    }
  }
  row.append(actions);
  if (src) row.append(el("div", "src", src));
  return row;
}

function renderApiRows(info) {
  const weak = info.api_key === "vllm-local";
  const warn = el("p", "note slim warn");
  warn.hidden = !weak;
  warn.textContent = isWin()
    ? "This PC uses the default API key, vllm-local, which any web page you open could use. Set your own \"api_key\" in " +
      "%LOCALAPPDATA%\\Spark Swapper\\config\\models.json, quit Spark Swapper (Settings tab) and start it again, then switch models once."
    : "This box uses the default API key, vllm-local, which anyone can guess. Set your own \"api_key\" in " +
      "/etc/spark-swapper/models.json, restart Spark Swapper (sudo systemctl restart spark-swapper), run Provisioning ▸ " +
      "HTTPS front again, then switch models once.";
  $("api-rows").replaceChildren(warn,
    credRow("Base URL", info.api_base, { src: isWin() ? "OpenAI-compatible · this PC only (127.0.0.1), plain HTTP: no certificate to trust" : "OpenAI-compatible · HTTPS with this box's certificate" }),
    credRow("API key", info.api_key, { src: "Required on every request (Authorization: Bearer …)" }),
    credRow("Model ID", info.model || "", { src: info.model ? `Serving now${info.context ? ` · ${fmtCtx(info.context)} context` : ""} — it changes when you switch models` : "No model is serving right now" }),
  );
}

$("btn-test").addEventListener("click", async () => {
  const box = $("test-result");
  box.hidden = false;
  box.className = "note slim";
  box.textContent = "Testing…";
  try {
    const r = await api("/api/connect/test");
    const parts = [];
    if (r.with_key === 200) parts.push(`✓ With the key it answers${r.models.length ? ` (${r.models.join(", ")})` : ""}.`);
    else if (r.with_key === 502 || r.with_key === 503) parts.push("The front answers, but no model is serving right now.");
    else if (r.with_key == null) parts.push(r.local ? `✗ Nothing answers on 127.0.0.1:${r.port}: no model is serving. Switch to one on the Models tab.`
      : `✗ Nothing answers on :${r.port}. Set up the HTTPS front on the Provisioning tab.`);
    else parts.push(`✗ With the key it answered ${r.with_key}.`);
    if (r.without_key === 401) parts.push("✓ Without the key it's refused, as it should be.");
    else if (r.without_key != null) parts.push(r.local ? `⚠ Without the key it answered ${r.without_key} — any program on this PC can use it. Switch models once so it starts with the key.`
      : `⚠ Without the key it answered ${r.without_key} — anyone on your network can use it. Run Provisioning ▸ HTTPS front.`);
    box.className = `note slim${parts.some((p) => p.startsWith("✗") || p.startsWith("⚠")) ? " warn" : ""}`;
    box.textContent = parts.join(" ");
  } catch (e) { box.className = "note slim bad"; box.textContent = e.message; }
});

$("btn-code").addEventListener("click", async () => {
  const label = $("tok-label").value.trim() || "Vision";
  try {
    const r = await api("/api/tokens/create", { label });
    $("code").value = r.code;
    $("code-box").hidden = false;
    $("code").focus(); $("code").select();
    $("tok-label").value = "";
    const toks = await api("/api/tokens");
    renderTokens(toks.tokens || []);
  } catch (e) { toast(e.message); }
});

$("btn-copy-code").addEventListener("click", () => copyText($("code").value, $("code")));

function renderTokens(list) {
  const body = $("tok-body");
  body.replaceChildren();
  $("tok-empty").hidden = list.length > 0;
  $("tok-table").hidden = list.length === 0;
  for (const t of list) {
    const tr = el("tr");
    tr.append(el("td", "", t.label), el("td", "muted", t.user), el("td", "muted", fmtWhen(t.created)), el("td", "muted", fmtWhen(t.last_used)));
    const td = el("td", "row end");
    const rm = el("button", "btn ghost small danger", "Revoke");
    rm.addEventListener("click", async () => {
      if (!await ask(`Revoke “${t.label}”?`, "That app stops working with this box until you give it a new connection code.", "Revoke")) return;
      try { await api("/api/tokens/revoke", { id: t.id }); toast("Revoked."); loadConnect(); }
      catch (e) { toast(e.message); }
    });
    td.append(rm);
    tr.append(td);
    body.append(tr);
  }
}

function snip(code, caption) {
  const wrap = el("div", "snip");
  if (caption) wrap.append(el("div", "cap", caption));
  const pre = el("pre", "", code);
  const b = el("button", "btn ghost small", "Copy");
  b.addEventListener("click", () => copyText(code, pre));
  wrap.append(pre, b);
  return wrap;
}

function steps(items) {
  const ol = el("ol");
  for (const i of items) ol.append(rich("li", i));
  return ol;
}

/* Each tool: label + a function building its instructions from the live values. */
const TOOLS = [
  { key: "env", label: "Any tool (settings)", build: (v) => [
    rich("p", "Most tools ask for the same three things. Paste these where the tool asks for an **OpenAI-compatible** provider:"),
    snip(`Base URL:  ${v.base}\nAPI key:   ${v.key}\nModel:     ${v.model}`),
    rich("p", "Tools that read the standard environment variables pick them up from your shell:"),
    ...(v.win ? [] : [snip(`export OPENAI_BASE_URL="${v.base}"\nexport OPENAI_API_KEY="${v.key}"\nexport OPENAI_MODEL="${v.model}"`, "macOS / Linux")]),
    snip(`setx OPENAI_BASE_URL "${v.base}"\nsetx OPENAI_API_KEY "${v.key}"\nsetx OPENAI_MODEL "${v.model}"`, "Windows (new terminals pick these up)"),
  ] },
  { key: "vision", label: "Vision", build: (v) => [
    rich("p", v.win ? "Vision Server on this PC connects with a **connection code** — no copying of addresses or keys, and it can switch models for you."
      : "Vision for Mac and Vision for Windows connect with a **connection code** — no copying of addresses or keys, and they can switch models on this box for you."),
    (() => { const p = el("p"); const a = el("a", "", "Create a connection code ↑"); a.href = "#vision"; a.dataset.goto = "connect"; p.append(a); return p; })(),
  ] },
  { key: "curl", label: "curl", build: (v) => v.win ? [
    snip(`$body = @{ model = "${v.model}"; messages = @(@{ role = "user"; content = "Hello!" }) } | ConvertTo-Json -Depth 5\n` +
      `Invoke-RestMethod -Method Post -Uri "${v.base}/chat/completions" -ContentType "application/json" \`\n` +
      `  -Headers @{ Authorization = "Bearer ${v.key}" } -Body $body`, "PowerShell"),
    snip(`curl.exe ${v.base}/models -H "Authorization: Bearer ${v.key}"`, "curl.exe (in Windows since Windows 10)"),
  ] : [
    snip(`curl --cacert spark-swapper.crt ${v.base}/chat/completions \\\n  -H "Authorization: Bearer ${v.key}" \\\n  -H "Content-Type: application/json" \\\n  -d '{"model": "${v.model}", "messages": [{"role": "user", "content": "Hello!"}]}'`),
    rich("p", "Download the certificate first (button at the bottom of this page), or leave out `--cacert` once your computer trusts it."),
  ] },
  { key: "python", label: "Python", build: (v) => v.win ? [
    snip("pip install openai", "Install"),
    snip(`from openai import OpenAI\n\nclient = OpenAI(base_url="${v.base}", api_key="${v.key}")\nreply = client.chat.completions.create(\n    model="${v.model}",\n    messages=[{"role": "user", "content": "Hello!"}],\n)\nprint(reply.choices[0].message.content)`),
  ] : [
    snip("pip install openai httpx", "Install"),
    snip(`import httpx\nfrom openai import OpenAI\n\nclient = OpenAI(\n    base_url="${v.base}",\n    api_key="${v.key}",\n    http_client=httpx.Client(verify="spark-swapper.crt"),  # this box's certificate\n)\nreply = client.chat.completions.create(\n    model="${v.model}",\n    messages=[{"role": "user", "content": "Hello!"}],\n)\nprint(reply.choices[0].message.content)`),
  ] },
  { key: "node", label: "JavaScript", build: (v) => [
    snip("npm install openai", "Install"),
    snip(`import OpenAI from "openai";\n\nconst client = new OpenAI({\n  baseURL: "${v.base}",\n  apiKey: "${v.key}",\n});\nconst reply = await client.chat.completions.create({\n  model: "${v.model}",\n  messages: [{ role: "user", content: "Hello!" }],\n});\nconsole.log(reply.choices[0].message.content);`, "app.mjs"),
    v.win ? snip("node app.mjs", "Run it") : snip("NODE_EXTRA_CA_CERTS=./spark-swapper.crt node app.mjs", "Run it (Node keeps its own certificate list)"),
  ] },
  { key: "continue", label: "Continue", build: (v) => [
    rich("p", "In VS Code or JetBrains, open Continue's **config.yaml** (the gear icon ▸ Open configuration file) and add:"),
    snip(`models:\n  - name: ${v.model} on ${v.boxName}\n    provider: openai\n    model: ${v.model}\n    apiBase: ${v.base}\n    apiKey: ${v.key}\n    roles: [chat, edit, apply]${v.win ? "" : "\n    requestOptions:\n      caBundlePath: /path/to/spark-swapper.crt"}`),
  ] },
  { key: "cline", label: "Cline · Roo · Kilo", build: (v) => [
    steps([
      "Open the extension's settings (the gear icon in its panel).",
      "API Provider: **OpenAI Compatible**.",
      `Base URL: \`${v.base}\``,
      `API Key: \`${v.key}\``,
      `Model ID: \`${v.model}\``,
      v.context ? `Context window: \`${v.context}\`` : "Context window: the model's, from the Models tab.",
      ...(v.win ? [] : ["Trust this box's certificate on your computer (below) — VS Code extensions use the system's trusted certificates."]),
    ]),
  ] },
  { key: "aider", label: "Aider", build: (v) => [
    v.win ? snip(`aider --openai-api-base ${v.base} --openai-api-key ${v.key} --model openai/${v.model}`)
      : snip(`export SSL_CERT_FILE="$HOME/spark-swapper.crt"   # or trust it system-wide\naider --openai-api-base ${v.base} \\\n      --openai-api-key ${v.key} \\\n      --model openai/${v.model}`),
  ] },
  { key: "opencode", label: "OpenCode", build: (v) => [
    rich("p", "Add a provider to **opencode.json** (in your project or `~/.config/opencode/`):"),
    snip(JSON.stringify({
      $schema: "https://opencode.ai/config.json",
      provider: { spark: { npm: "@ai-sdk/openai-compatible", name: v.boxName, options: { baseURL: v.base, apiKey: v.key },
        models: { [v.model]: { name: v.model } } } },
    }, null, 2)),
    v.win ? snip("opencode", "Then start it and pick the model with /models")
      : snip(`export NODE_EXTRA_CA_CERTS="$HOME/spark-swapper.crt"\nopencode`, "Then start it and pick the model with /models"),
  ] },
  { key: "qwen", label: "Qwen Code", build: (v) => [
    v.win ? snip(`$env:OPENAI_BASE_URL = "${v.base}"\n$env:OPENAI_API_KEY = "${v.key}"\n$env:OPENAI_MODEL = "${v.model}"\nqwen`, "PowerShell")
      : snip(`export OPENAI_BASE_URL="${v.base}"\nexport OPENAI_API_KEY="${v.key}"\nexport OPENAI_MODEL="${v.model}"\nexport NODE_EXTRA_CA_CERTS="$HOME/spark-swapper.crt"\nqwen`),
  ] },
  { key: "claude", label: "Claude Code", build: (v) => v.anthropic ? [
    rich("p", `The model serving now also speaks the Anthropic Messages API, so Claude Code can use it:`),
    v.win ? snip(`$env:ANTHROPIC_BASE_URL = "${v.base.replace(/\/v1$/, "")}"\n$env:ANTHROPIC_AUTH_TOKEN = "${v.key}"\n$env:ANTHROPIC_MODEL = "${v.model}"\nclaude`, "PowerShell")
      : snip(`export ANTHROPIC_BASE_URL="${v.base.replace(/\/v1$/, "")}"\nexport ANTHROPIC_AUTH_TOKEN="${v.key}"\nexport ANTHROPIC_MODEL="${v.model}"\nexport NODE_EXTRA_CA_CERTS="$HOME/spark-swapper.crt"\nclaude`),
    rich("p", `This works only while a model that speaks that API is serving (${v.anthropicModels.map((t) => `**${t}**`).join(" or ") || "see the Models tab"}). With other models, use an OpenAI-compatible tool.`),
  ] : [
    rich("p", `Claude Code speaks the Anthropic Messages API. Of the models here, ${v.anthropicModels.map((t) => `**${t}**`).join(" and ") || "none"} serve${v.anthropicModels.length === 1 ? "s" : ""} it — switch to ${v.anthropicModels.length === 1 ? "it" : "one of them"} on the Models tab and this shows the settings.`),
  ] },
  { key: "images", label: "Images", build: (v) => v.inputs.includes("images") ? [
    rich("p", `**${v.title}** reads ${lc1(inputsLabel(v.inputs))}. Send a picture as an \`image_url\` part with a base64 \`data:\` URL — every model here takes that, while some refuse links to public images:`),
    snip(`import base64\n${v.win ? "" : "import httpx\n"}from openai import OpenAI\n\nclient = OpenAI(\n    base_url="${v.base}",\n    api_key="${v.key}",\n${v.win ? "" : "    http_client=httpx.Client(verify=\"spark-swapper.crt\"),\n"})\nwith open("photo.jpg", "rb") as f:\n    image = base64.b64encode(f.read()).decode()\nreply = client.chat.completions.create(\n    model="${v.model}",\n    messages=[{"role": "user", "content": [\n        {"type": "text", "text": "What's in this picture?"},\n        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image}"}},\n    ]}],\n)\nprint(reply.choices[0].message.content)`, "Python"),
    ...(v.win ? [] : [snip(`printf '{"model": "${v.model}", "messages": [{"role": "user", "content": [{"type": "text", "text": "What is in this picture?"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,%s"}}]}]}' "$(base64 < photo.jpg | tr -d '\\n')" > body.json\ncurl --cacert spark-swapper.crt ${v.base}/chat/completions \\\n  -H "Authorization: Bearer ${v.key}" -H "Content-Type: application/json" --data @body.json`, "curl (macOS / Linux) — the image goes through a file, since a big one is too long for a command line")]),
    ...(v.inputs.includes("PDFs") ? [rich("p", "PDFs go in the same way, as an `image_url` with a `data:application/pdf;base64,…` URL (up to 16 pages; the pages count as images).")] : []),
    ...(v.inputs.includes("video") ? [rich("p", "Video: a `video_url` part with a `data:video/mp4;base64,…` URL. Frames count against the same image budget, so keep clips short.")] : []),
  ] : [
    rich("p", v.title ? `**${v.title}** reads text only.` : "No model is serving right now."),
    rich("p", v.visionModels.length ? `Installed models that read images: ${v.visionModels.map((t) => `**${t}**`).join(", ")}. Switch to one on the Models tab and this shows how to send a picture.`
      : "None of the installed models reads images. Qwen3.8 Flash Next, Qwen3.8 27B and Inkling 2 Mini do — install one on the Models tab."),
  ] },
  { key: "openclaw", label: "OpenClaw", build: () => [
    rich("p", "Nothing to set up: whenever you switch models, Spark Swapper points OpenClaw at the new one (its primary, image, compaction and memory-flush models) and restarts the gateway."),
    rich("p", "Its dashboard sign-in link is under **Keys & connection** on the Models tab."),
  ] },
];

function renderTools(focus) {
  const info = connectInfo;
  if (!info) return;
  const v = {
    base: info.api_base, key: info.api_key, model: info.model || "<model id>", context: info.context,
    boxName: info.name || "Spark", anthropic: !!info.anthropic_api, title: info.title || "", win: isWin(),
    inputs: info.inputs || [], anthropicModels: info.anthropic_models || [], visionModels: info.vision_models || [],
  };
  const shown = TOOLS.filter((x) => !(v.win && x.key === "openclaw"));
  const tool = shown.find((t) => t.key === toolKey) || shown[0];
  // a set of tabs as screen readers and keyboards expect them: Tab stops on the chosen pill only, and the arrow
  // keys, Home and End move along the row and show that tool
  const pick = (t) => { toolKey = t.key; renderTools(true); };
  const pills = $("tool-pills");
  pills.replaceChildren();
  shown.forEach((t, i) => {
    const on = t === tool;
    const b = el("button", `pill${on ? " on" : ""}`, t.label);
    b.type = "button";
    b.id = `tool-${t.key}`;
    b.tabIndex = on ? 0 : -1;
    b.setAttribute("role", "tab");
    b.setAttribute("aria-selected", on ? "true" : "false");
    b.setAttribute("aria-controls", "tool-body");
    b.addEventListener("click", () => pick(t));
    b.addEventListener("keydown", (ev) => {
      const j = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: shown.length - 1 }[ev.key];
      if (j === undefined) return;
      ev.preventDefault();
      pick(shown[(j + shown.length) % shown.length]);
    });
    pills.append(b);
  });
  const body = el("div", "tool");
  body.append(...tool.build(v));
  const panel = $("tool-body");
  panel.setAttribute("role", "tabpanel");
  panel.setAttribute("aria-labelledby", `tool-${tool.key}`);
  panel.replaceChildren(body);
  if (focus) $(`tool-${tool.key}`).focus();
}

/* ───────────── provisioning ───────────── */

const CONFIRM = {
  docker: "Installs Docker, the NVIDIA Container Toolkit and configures GPU passthrough. This can take a while and may need a reboot.",
  openclaw: "Installs Node.js (if missing) and the openclaw npm package. Afterwards, run `openclaw onboard` once as your user.",
  ssl: "Sets up nginx on :11443 with this page's certificate. It forwards /v1/ to the model and requires the API key, and the rest to the OpenClaw gateway.",
  vulkan: "Installs Mesa's Vulkan driver (RADV), the Vulkan loader and vulkaninfo from Ubuntu's packages.",
  llamacpp: "Downloads the latest llama.cpp Vulkan build from Unsloth's GitHub releases, checks its SHA-256 and installs it under /var/lib/spark-swapper. Running models switch to it the next time they start.",
  gpumem: "Adds ttm.pages_limit to the kernel's boot settings (GRUB) so the GPU may map up to ~108 GiB of the 128 GB. The original file is kept as /etc/default/grub.spark-swapper.bak. It takes effect after you reboot the box.",
};
// the Windows edition's: nothing is installed system-wide, and the GPU's memory is set in AMD's own app
const CONFIRM_WIN = {
  vulkan: "Checks for the Vulkan driver that comes with AMD Software: Adrenalin Edition. If it's missing, it tells you where to get the driver: Windows drivers are installed by AMD's installer, not from here.",
  llamacpp: "Downloads the latest llama.cpp Vulkan build for Windows from Unsloth's GitHub releases, checks its SHA-256 and unpacks it into your AppData folder. Running models switch to it the next time they start.",
  gpumem: "Checks how much memory the GPU may use. On a Strix Halo that's set in AMD Software: Adrenalin Edition (Performance ▸ Tuning ▸ Variable Graphics Memory) and takes effect after a restart; this says what to choose.",
};

let provTimer = null;
let provLastLogLen = -1;

async function pollProvisioning() {
  clearTimeout(provTimer);
  if (activeTab !== "provision") return;
  let rep, job;
  try {
    rep = await api("/api/provisioning");
    job = (await api("/api/provisioning/job")).job;
  } catch (e) {
    if (e.status === 401) return boot();
    return;
  }
  renderProv(rep, job);
  const running = job && job.state === "running";
  provTimer = setTimeout(pollProvisioning, running ? 1200 : 8000);
}

function renderProv(rep, job) {
  const box = $("prov");
  box.replaceChildren();
  const running = job && job.state === "running";
  const items = Object.entries(rep).sort((a, b) => (a[1].order ?? 99) - (b[1].order ?? 99));
  for (const [key, st] of items) {
    const present = !!st.present;
    const row = el("div", "prov-row");
    const left = el("div", "prov-left");
    left.append(el("div", "prov-label", st.label || key));
    left.append(el("div", "muted small", st.desc || ""));
    const chip = el("span", `chip ${present ? "on" : "off"}`, present ? "ready" : st.pending_reboot ? "reboot needed" : "needs install");
    left.append(chip);
    if (st.detail) left.append(el("div", "muted small", st.detail));
    row.append(left);
    // on Windows the driver and the GPU's memory are AMD's to set: those two only check, and say what to do
    const checkOnly = isWin() && (key === "vulkan" || key === "gpumem");
    const btn = el("button", "btn " + (present ? "ghost" : "primary"),
      checkOnly ? (present ? "Check again" : "Check") : present ? (key === "llamacpp" ? "Update" : "Re-run / verify") : "Install");
    btn.disabled = running || me.role !== "admin";
    if (me.role !== "admin") btn.title = "Only an admin can run provisioning.";
    btn.addEventListener("click", () => startInstall(key, st));
    row.append(btn);
    box.append(row);
  }
  renderProvJob(job);
}

async function startInstall(key, st) {
  const win = isWin() && CONFIRM_WIN[key];
  const ok = await ask(`${win && key !== "llamacpp" ? "Check" : st.present ? "Re-run" : "Install"}: ${st.label || key}?`,
    (win ? CONFIRM_WIN[key] : CONFIRM[key]) || "Runs the install steps and streams the log here.",
    key === "gpumem" && !win ? "Change the boot setting" : "Go");
  if (!ok) return;
  try {
    await api("/api/install", { action: key });
    toast(`Starting: ${st.label || key}`);
    provLastLogLen = -1;
    pollProvisioning();
  } catch (e) { toast(e.message); }
}

function renderProvJob(job) {
  const p = $("prov-job");
  if (!job) { p.hidden = true; return; }
  p.hidden = false;
  $("prov-job-title").textContent = jobTitle(job);
  const end = job.finished || Date.now() / 1000;
  $("prov-job-time").textContent = (job.state === "running" ? "Elapsed " : "Took ") + fmtDur(end - job.started);
  const ol = $("prov-steps");
  ol.replaceChildren();
  for (const st of job.steps) {
    const li = el("li", st.state);
    li.append(el("span", "ic"));
    const body = el("div"); body.append(el("div", "", st.label));
    if (st.detail) body.append(el("div", "d", st.detail));
    li.append(body); ol.append(li);
  }
  const note = $("prov-job-note");
  const msg = job.state === "failed" ? job.error : job.note;
  note.hidden = !msg;
  note.className = `note${job.state === "failed" ? " bad" : ""}`;
  note.textContent = msg || "";
  if (job.log_total !== provLastLogLen) {
    provLastLogLen = job.log_total;
    writeLog($("prov-log"), job.log);
  }
  if (job.state === "failed") $("prov-log-wrap").open = true;
}

/* ───────────── settings: updates ───────────── */

let updTimer = null;

async function loadUpdates() {
  clearTimeout(updTimer);
  if (activeTab !== "settings") return;
  let u;
  try { u = await api("/api/updates"); } catch (e) {
    if (e.status === 401) return boot();
    if (e.status) { toast(e.message); return; }
    $("upd-status").textContent = "Spark Swapper is restarting…";
    updTimer = setTimeout(waitForRestart, 2000);
    return;
  }
  renderUpdates(u);
  renderAbout();
  if (u.busy || (u.last_result && u.last_result.state === "running")) updTimer = setTimeout(loadUpdates, 1500);
}

function renderUpdates(u) {
  $("upd-current").textContent = versionLine(u.current, u.released);
  const st = $("upd-status");
  const pub = fmtPublished(u.published);
  if (u.available) st.textContent = `Version ${u.latest} is available${pub ? ` (released ${pub})` : ""}.`;
  else if (u.latest) st.textContent = `Up to date. The latest release is ${u.latest}.`;
  else st.textContent = u.last_error || "Not checked yet.";
  if (u.last_check) st.textContent += ` Last checked ${fmtWhen(u.last_check)}.`;
  $("upd-check").checked = !!u.check;
  $("upd-auto").checked = !!u.auto_install;
  $("upd-auto").disabled = !u.check;
  $("upd-next").textContent = (u.signed_only ? "Only signed releases are installed. " : "") + (!u.can_install ? `Automatic installs are off here: ${u.why_not}`
    : u.check ? `Next check: ${new Date(u.next_check * 1000).toLocaleString([], { weekday: "long", hour: "2-digit", minute: "2-digit" })}${u.auto_install ? " — a newer version installs right away." : " — you'll see it here."}`
      : "Weekly checks are off. Use Check now whenever you like.");
  const inst = $("btn-upd-install");
  inst.hidden = !u.available;
  inst.disabled = u.busy || !u.can_install;
  $("btn-upd-check").disabled = u.busy;
  const res = $("upd-result");
  const r = u.last_result;
  res.hidden = !r;
  if (r) {
    const when = r.finished ? ` ${fmtWhen(r.finished)}` : "";
    res.className = `note slim${r.state === "failed" || r.state === "rolled_back" ? " bad" : ""}`;
    res.textContent = r.state === "ok" ? `Updated from ${r.from} to ${r.to}${when}.`
      : r.state === "running" ? `Updating from ${r.from} to ${r.to}…`
        : r.state === "rolled_back" ? `The update to ${r.to} didn't come up, so ${r.from} was put back${when}. ${r.message || ""}`
          : `The update to ${r.to} failed${when}: ${r.message || "see the log"}.`;
  }
  $("upd-notes-wrap").hidden = !(u.available && u.notes);
  $("upd-notes").textContent = u.notes || "";
  const lines = [...(u.log || []).map((l) => `${new Date(l.t * 1000).toLocaleTimeString([], { hour12: false })}  ${l.m}`), ...(u.last_log || [])];
  $("upd-log").textContent = lines.join("\n") || "Nothing yet.";
  $("upd-dot").hidden = !u.available;
}

function renderAbout() {
  const rows = [
    ["Hardware", session.platform_label || session.platform || "?"],
    ...(isWin() ? [["Edition", "Windows (this PC only, on 127.0.0.1)"]] : []),
    ["Host name", session.hostname || "?"],
    ["Version", versionLine(session.version, session.released).replace(/^Version /, "") || "?"],
    ["Models offered", status ? `${Object.keys(status.models).length} (for this hardware)` : "—"],
  ];
  $("about").replaceChildren(...rows.map(([k, v]) => {
    const r = el("div", "cred"); r.append(el("div", "k", k), el("div", "", v)); return r;
  }));
}

async function saveUpdateSettings() {
  try {
    const u = await api("/api/updates/settings", { check: $("upd-check").checked, auto_install: $("upd-auto").checked });
    renderUpdates(u);
    toast("Saved.");
  } catch (e) { toast(e.message); }
}
$("upd-check").addEventListener("change", saveUpdateSettings);
$("upd-auto").addEventListener("change", saveUpdateSettings);
$("pic-toggle").addEventListener("change", togglePictures);
$("tuning-log-wrap").addEventListener("toggle", () => { if ($("tuning-log-wrap").open) loadTuningLog(true); });

$("btn-upd-check").addEventListener("click", async () => {
  $("btn-upd-check").disabled = true;
  try { renderUpdates(await api("/api/updates/check", {})); }
  catch (e) { toast(e.message); }
  finally { $("btn-upd-check").disabled = false; }
});

$("btn-upd-install").addEventListener("click", async () => {
  const ok = await ask("Update Spark Swapper now?",
    "It downloads the new version, checks it, and restarts this page (about a minute). Models keep serving. If the new version doesn't start, the current one is put back.", "Update");
  if (!ok) return;
  try {
    await api("/api/updates/install", {});
    toast("Updating…");
    loadUpdates();
  } catch (e) { toast(e.message); }
});

async function waitForRestart() {
  try {
    const s = await api("/api/session");
    if (s.version && s.version !== session.version) {
      toast(`Updated to ${s.version}.`);
      setTimeout(() => location.reload(), 1200);
      return;
    }
    session = s;
    loadUpdates();
  } catch (_) {
    updTimer = setTimeout(waitForRestart, 2000);
  }
}

/* ───────────── users (admin) ───────────── */

async function loadUsers() {
  let r;
  try { r = await api("/api/users"); } catch (e) { if (e.status === 401) boot(); return; }
  const body = $("users-body");
  body.replaceChildren();
  for (const u of r.users) {
    const tr = el("tr");
    tr.append(el("td", "", u.username + (u.username === me.username ? " (you)" : "")));
    tr.append(el("td", "", u.role));
    tr.append(el("td", "muted", new Date(u.created * 1000).toLocaleDateString()));
    const seen = el("td", "muted", u.last_login ? fmtWhen(u.last_login) : "not yet");
    if (u.last_login) seen.title = new Date(u.last_login * 1000).toLocaleString();
    tr.append(seen);
    const acts = el("td", "row end");
    const reset = el("button", "btn ghost small", "Reset password");
    reset.addEventListener("click", () => openReset(u.username));
    acts.append(reset);
    if (u.username !== me.username) {
      const rm = el("button", "btn ghost small danger", "Remove");
      rm.addEventListener("click", () => confirmRemove(u));
      acts.append(rm);
    }
    tr.append(acts);
    body.append(tr);
  }
}

$("btn-add-user").addEventListener("click", () => {
  $("au-err").textContent = "";
  $("au-name").value = $("au-pass").value = "";
  $("add-user").showModal();
});

$("au-ok").addEventListener("click", async (ev) => {
  ev.preventDefault();
  try {
    await api("/api/users/add", {
      username: $("au-name").value.trim(),
      password: $("au-pass").value,
      role: $("au-role").value,
    });
    $("add-user").close();
    toast("User created.");
    loadUsers();
  } catch (e) { $("au-err").textContent = e.message; }
});

let resetFor = null;
function openReset(username) {
  resetFor = username;
  $("reset-pw-who").textContent = `New password for ${username}. This signs out their existing sessions and app connections.`;
  $("rp-err").textContent = "";
  $("rp-pass").value = "";
  $("reset-pw").showModal();
}

$("rp-ok").addEventListener("click", async (ev) => {
  ev.preventDefault();
  try {
    await api("/api/users/reset", { username: resetFor, password: $("rp-pass").value });
    $("reset-pw").close();
    toast(`Password reset for ${resetFor}.`);
  } catch (e) { $("rp-err").textContent = e.message; }
});

async function confirmRemove(u) {
  if (!await ask(`Remove ${u.username}?`, "They lose access immediately. Existing sessions and app connections are signed out.", "Remove")) return;
  try {
    await api("/api/users/remove", { username: u.username });
    toast("User removed.");
    loadUsers();
  } catch (e) { toast(e.message); }
}

/* ───────────── the Windows edition: stop the model, quit ───────────── */

$("btn-stop-model").addEventListener("click", async () => {
  const key = status && (status.active || status.loading);
  const m = key && status.models[key];
  if (!m) return;
  const ok = await ask(`Stop ${m.title}?`,
    "The PC gets its GPU memory back, and apps using the model API lose it until you switch to a model again. " +
    "It stays stopped: Spark Swapper won't start it again on its own.", "Stop it");
  if (!ok) return;
  const btn = $("btn-stop-model");
  btn.disabled = true;
  try {
    const r = await api("/api/stop", {});
    toast(`${r.stopped} stopped.`);
  } catch (e) { toast(e.message); }
  btn.disabled = false;
  poll();
});

$("btn-quit").addEventListener("click", async () => {
  const ok = await ask("Quit Spark Swapper?",
    "This page stops answering until you start Spark Swapper again from the Start menu (it also starts when you sign in " +
    "to Windows). The model keeps serving: stop it on the Models tab first to give the PC its GPU memory back.", "Quit");
  if (!ok) return;
  try {
    await api("/api/quit", {});
    stopPoll();
    document.body.replaceChildren(Object.assign(el("p", "note", "Spark Swapper has quit. Start it again from the Start menu."),
      { style: "max-width:520px;margin:15vh auto" }));
  } catch (e) { toast(e.message); }
});

/* ───────────── credentials ───────────── */

$("btn-creds").addEventListener("click", async () => {
  const box = $("creds");
  if (credsShown) {
    box.hidden = true; box.replaceChildren(); credsShown = false;
    $("btn-creds").textContent = "Show"; $("creds-hint").hidden = false;
    return;
  }
  try {
    const c = await api("/api/credentials");
    const win = !!c.windows;
    box.replaceChildren(
      ...(win ? [] : [
        credRow("OpenClaw token", c.openclaw.token, { src: "gateway.auth.token in ~/.openclaw/openclaw.json" }),
        ...(c.openclaw.password ? [credRow("OpenClaw password", c.openclaw.password)] : []),
        credRow("OpenClaw dashboard", c.openclaw.dashboard_url, { link: true, src: "Signs you straight in with the token" }),
      ]),
      credRow("Model API key", c.api.key, {
        src: win ? "Required on every request (Authorization: Bearer …)"
          : c.api.found_in.length ? `Same key in: ${c.api.found_in.join(", ")}` : "Required by the HTTPS front on :11443",
      }),
      credRow("API base URL", c.api.base_url, { src: win ? "OpenAI-compatible · this PC only (127.0.0.1)" : "OpenAI-compatible · self-signed TLS via nginx" }),
      credRow("Model ID", c.api.model || "(no model running)"),
      ...Object.entries(c.api.other_keys || {}).map(([k, files]) =>
        credRow("Other key seen", k, { src: `in ${files.join(", ")}` })),
    );
    box.hidden = false; credsShown = true;
    $("btn-creds").textContent = "Hide"; $("creds-hint").hidden = true;
  } catch (e) { toast(e.message); }
});

/* ───────────── account ───────────── */

$("btn-logout").addEventListener("click", async () => {
  try { await api("/api/logout", {}); } catch (_) { /* ignore */ }
  me = null;
  stopPoll();
  boot();
});

$("btn-password").addEventListener("click", () => {
  $("pw-err").textContent = "";
  $("pw-cur").value = $("pw-new").value = "";
  $("pw").showModal();
});

$("pw-ok").addEventListener("click", async (ev) => {
  ev.preventDefault();
  try {
    await api("/api/password", { current: $("pw-cur").value, new: $("pw-new").value });
    $("pw").close();
    toast("Password changed. Your other sessions and app connections were signed out.");
  } catch (e) { $("pw-err").textContent = e.message; }
});

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && !$("dash").hidden) {
    if (activeTab === "models") poll();
    if (activeTab === "storage") loadStorage();
    if (activeTab === "provision") pollProvisioning();
    if (activeTab === "settings") loadUpdates();
  }
});

boot();

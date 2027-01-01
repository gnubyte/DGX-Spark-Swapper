"use strict";

/* ───────────── theme: first of all, so the page is never drawn in another one ───────────── */
/* The look chosen in this browser (localStorage "swapper.theme") goes on <html data-theme="…">, where app.css has a
   block of custom properties for each. "evergreen" is light or dark as the system is. Settings ▸ This browser and
   the select beside the version line both choose from this list (the pickers are further down). */
const THEMES = [
  { id: "evergreen", name: "Evergreen", note: "Light or dark, as the system is" },
  { id: "evergreen-light", name: "Evergreen light", note: "Always light" },
  { id: "evergreen-dark", name: "Evergreen dark", note: "Always dark" },
  { id: "phosphor", name: "Phosphor", note: "Green phosphor on black" },
  { id: "neon", name: "Neon", note: "Cyan and magenta on indigo" },
  { id: "mono", name: "Mono", note: "White on black" },
  { id: "ice", name: "Ice", note: "A cold blue terminal" },
];
// localStorage can be switched off or full: then a choice here lasts this visit only
function stored(key) { try { return localStorage.getItem(key); } catch (_) { return null; } }
function remember(key, value) { try { localStorage.setItem(key, value); } catch (_) { /* this visit only */ } }
const themeOf = (id) => THEMES.find((t) => t.id === id) || THEMES[0];
function applyTheme(id) { document.documentElement.dataset.theme = themeOf(id).id; }
applyTheme(stored("swapper.theme"));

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
    e.data = data;     // the Images and Video tabs read its "reason" (no_room, busy, demo…) and "instead"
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
// (without localStorage, the season follows the calendar and the Snow switch lasts this visit: see stored() above)

function festiveSeason() {
  const q = new URLSearchParams(location.search).get("xmas");
  if (q === "1" || q === "0") return q === "1";
  const o = stored("swapper.xmas");
  if (o === "on" || o === "off") return o === "on";
  return inSeason();
}

// An SVG element with its attributes (and text): the holly here, the speed chart further down
function svgEl(tag, attrs, text) {
  const n = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, String(v));
  if (text !== undefined) n.textContent = text;
  return n;
}

// A sprig of holly for a brand mark: inline, so the theme colours it (app.css .holly: --holly and --berry)
const HOLLY_LEAF = "M0 0Q1.4-1.2 3-3.6Q3.6-2.3 4.8-2.4Q5.6-3.4 6.6-3.9Q7.2-2.6 8.2-2.3Q9-2.9 9.8-2.6Q10-1.3 11.5 0" +
  "Q10 1.3 9.8 2.6Q9 2.9 8.2 2.3Q7.2 2.6 6.6 3.9Q5.6 3.4 4.8 2.4Q3.6 2.3 3 3.6Q1.4 1.2 0 0Z";
function hollySprig() {
  const svg = svgEl("svg", { class: "holly", viewBox: "0 0 24 24", "aria-hidden": "true", focusable: "false" });
  const leaves = svgEl("g", { class: "leaves" }), berries = svgEl("g", { class: "berries" });
  for (const turn of [-150, -25]) leaves.append(svgEl("path", { transform: `translate(12 15) rotate(${turn})`, d: HOLLY_LEAF }));
  for (const [cx, cy] of [[10.4, 16.6], [14, 16.9], [12.3, 13.9]]) berries.append(svgEl("circle", { cx, cy, r: 2.1 }));
  svg.append(leaves, berries);
  return svg;
}

function applyFestive() {
  const season = festiveSeason();
  const snow = season && stored("swapper.snow") !== "off";
  document.body.classList.toggle("xmas", season);
  document.body.classList.toggle("snowing", snow);
  if (season) for (const m of document.querySelectorAll(".mark")) if (!m.querySelector(".holly")) m.append(hollySprig());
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

/* ───────────── the theme pickers ───────────── */
/* Settings ▸ This browser lists the themes as radio buttons, each with a swatch drawn in its own colours (it carries
   data-theme too); the select beside the version line is the same choice on every tab, for anyone signed in. Both
   show the theme in use, and a choice made in another tab of this page follows here. */
function themePickers() {
  $("theme-foot").replaceChildren(...THEMES.map((t) => Object.assign(el("option", "", t.name), { value: t.id })));
  $("theme-list").replaceChildren(...THEMES.map((t) => {
    const opt = el("label", "theme-opt");
    const radio = Object.assign(el("input"), { type: "radio", name: "theme", value: t.id });
    const sw = el("span", "swatch");
    sw.dataset.theme = t.id;
    sw.setAttribute("aria-hidden", "true");
    const dots = el("span", "sw-dots");     // its up, busy, warning and down colours
    dots.append(el("i"), el("i"), el("i"), el("i"));
    sw.append(el("b", "", "Aa"), el("i", "sw-bar"), dots);
    const words = el("span", "", t.name);
    words.append(" ", el("span", "muted", t.note));   // the space keeps the two apart when read out as one name
    opt.append(radio, sw, words);
    return opt;
  }));
  showTheme();
}

function showTheme() {
  const id = document.documentElement.dataset.theme;
  $("theme-foot").value = id;
  for (const r of $("theme-list").querySelectorAll("input")) r.checked = r.value === id;
}

function chooseTheme(id) {
  applyTheme(id);
  remember("swapper.theme", themeOf(id).id);
  showTheme();
}

$("theme-foot").addEventListener("change", (ev) => chooseTheme(ev.target.value));
$("theme-list").addEventListener("change", (ev) => { if (ev.target.name === "theme") chooseTheme(ev.target.value); });
addEventListener("storage", (ev) => { if (ev.key === "swapper.theme") { applyTheme(ev.newValue); showTheme(); } });
themePickers();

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

// A chat model card's category label, beyond the general models ("medical": MedGemma)
const CATEGORY_LABEL = { medical: "Medical" };
const TABS = ["models", "images", "video", "music", "threed", "voice", "memory", "storage", "connect", "provision", "users", "settings"];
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
  if (MEDIA_TABS[name]) loadMedia(); else stopMedia();
  if (name === "voice") { vLastLogLen = -1; loadVoice(); } else clearTimeout(voiceTimer);
  if (name === "storage") loadStorage(); else clearTimeout(storageTimer);
  if (name === "memory") loadMemory(); else stopMemory();
  if (name === "connect") loadConnect(anchor);
  if (name === "provision") pollProvisioning();
  if (name === "users" && me.role === "admin") loadUsers();
  if (name === "settings" && me.role === "admin") { loadUpdates(); loadHfToken(); loadNgcKey(); loadDiagnostics(); }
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
    $("now-eyebrow").textContent = restart ? "Restarting" : job.kind === "media" ? "Making room" : "Switching";
    $("now-title").textContent = job.kind === "media" ? jobTitle(job) : !restart ? `Moving to ${modelTitle(job.target)}`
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

  // the general chat models first; models of a category (Medical) under a heading of their own below them
  const cards = $("cards"), more = $("cards-cat");
  cards.replaceChildren();
  more.replaceChildren();
  const byCat = new Map();
  for (const m of models) {
    if (!m.category) { cards.append(card(m, s, running, installing)); continue; }
    if (!byCat.has(m.category)) byCat.set(m.category, []);
    byCat.get(m.category).push(m);
  }
  for (const [cat, list] of byCat) {
    const sec = el("section", "mcat");
    const h = el("h3", "eyebrow", CATEGORY_LABEL[cat] || cat);
    h.id = `mcat-${cat}`;
    sec.setAttribute("aria-labelledby", h.id);
    const grid = el("div", "cards");
    for (const m of list) grid.append(card(m, s, running, installing));
    sec.append(h, grid);
    more.append(sec);
  }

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
  renderMemoryUse(s);   // what holds it, when the status says (else the plain bar above)
  insteadBanner($("models-instead"), s);
  crashBanners($("models-crash"), s, s);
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
      txt.append(el("strong", "", b.label), document.createTextNode(` — ${b.detail}`), ...optNeed(m, b.need_gib, b.chosen));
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
      txt.append(el("strong", "", c.label), document.createTextNode(` — ${c.detail}`), ...optNeed(m, c.need_gib, c.tokens === m.context));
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
  if (m.category) tags.append(el("span", `tag cat cat-${m.category}`, CATEGORY_LABEL[m.category] || m.category));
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
  const strip = memoryStrip(m, s);   // the memory it needs, against the box
  if (strip) c.append(strip);

  const more = keepOpen(el("details"), `model:${m.key}`);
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
  more.append(...memorySpeedDetails(m, s));   // its memory in GiB, and its speed against the bandwidth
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
  const media = mediaJobTitle(t, run, done);   // the Images and Video tabs' installs, removals and "instead" runs
  if (media) return media;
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
  } else if (kind === "swap" && job.kind !== "media") {   // a media job's headline is jobTitle's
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

  const last = kind === "swap" ? lastLogLen : kind === "storage" ? stLastLogLen : kind === "voice" ? vLastLogLen
    : mediaLogLen.has(kind) ? mediaLogLen.get(kind) : lastInstallLogLen;
  if (job.log_total !== last) {
    if (kind === "swap") lastLogLen = job.log_total;
    else if (kind === "storage") stLastLogLen = job.log_total;
    else if (kind === "voice") vLastLogLen = job.log_total;
    else if (mediaLogLen.has(kind)) mediaLogLen.set(kind, job.log_total);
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
  const media = job.kind === "media";   // a picture or video model starting instead of the chat model
  const t = media ? mediaJobName(job.target) : modelTitle(job.target);
  const back = job.kind === "swap" || media ? (job.source && job.source !== job.target ? modelTitle(job.source) : null) : t;
  const ok = await ask(media ? `Stop starting ${t}?` : job.kind === "swap" ? `Stop switching to ${t}?` : `Stop restarting ${t}?`,
    "It stops at the next safe point (while it waits for memory or for the model to answer) — a step that is running, " +
    "such as stopping a model, finishes first. " +
    (back ? `Then ${back} is brought back${job.kind === "swap" || media ? "" : " with its previous settings"}.` : "Then nothing is serving until you switch to a model."),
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
  dsv41_host: "Prepares this Spark for DeepSeek V4.1 Flash 1214: selects headless boot, adds kho=off to GRUB, applies its memory sysctls, and installs checksum-verified spark-attic 0.1.9. If the desktop is running, reboot once to finish; attic installs automatically on that boot. The desktop will no longer start by default. This model needs the whole Spark to itself.",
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

/* ───────────── settings: diagnostics (GET /api/diagnostics, crashlog.py) ───────────── */

const DIAG_LEVEL = { critical: "bad", warn: "warn", info: "" };

async function loadDiagnostics() {
  if (activeTab !== "settings" || isWin()) return;
  let d;
  try { d = await api("/api/diagnostics"); } catch (e) {
    if (e.status === 401) return boot();
    $("diag-sub").textContent = e.message;
    return;
  }
  renderDiagnostics(d);
}

function renderDiagnostics(d) {
  const list = $("diag-findings");
  list.replaceChildren();
  const findings = d.health || [];
  $("diag-sub").textContent = findings.some((f) => f.level === "critical") ? "needs attention"
    : findings.some((f) => f.level === "warn") ? "something to look at" : "all clear";
  if (!findings.length) list.append(el("li", "muted small", "Nothing looks wrong: the journal is kept, the fans spin, the GPU runs at full clock and there's memory to spare."));
  for (const f of findings) {
    const li = el("li", `note slim ${DIAG_LEVEL[f.level] || ""}`);
    li.append(el("strong", "", f.title), el("p", "small", f.detail));
    if (f.fix) li.append(el("p", "small crash-fix", f.fix));
    if (f.action === "journald") {
      const b = el("button", "btn ghost small", "Keep the last minutes before a crash");
      b.type = "button";
      b.addEventListener("click", fixJournal);
      li.append(b);
    }
    list.append(li);
  }
  const j = d.journal;
  if (j) {
    const sync = j.sync_s >= 120 ? `${+(j.sync_s / 60).toFixed(1)} minutes` : `${+j.sync_s.toFixed(1)} seconds`;
    $("diag-journal").textContent = `System journal: ${j.persistent ? "kept across reboots" : "lost at every reboot"} ` +
      `(Storage=${j.storage}), written to the disk every ${sync}.`;
    $("btn-diag-journal").hidden = j.persistent && j.sync_s < 60;
  } else {
    $("diag-journal").textContent = "";
    $("btn-diag-journal").hidden = true;
  }
  const r = d.ring || {};
  $("diag-ring").textContent = r.first_t
    ? `Memory samples on disk from ${new Date(r.first_t * 1000).toLocaleString()} to ${fmtClock(r.last_t)} ` +
      `(${r.segments} hour file${r.segments === 1 ? "" : "s"}, ${fmtBytes(r.bytes)}).`
    : "No memory samples on disk yet.";
  const g = d.guard;
  $("diag-guard").textContent = !g ? "" : !g.enabled ? "The low-memory guard is off (low_memory_guard in the site config)."
    : `Low-memory guard: ${g.running ? "on" : d.demo ? "off in the demo" : "not running"} — it stops the serving model when ` +
      `under ${fmtGib(g.gib)} GiB is available, or memory pressure stays at ${Math.round(g.psi_full)}% or more.` +
      (g.last ? ` Last: ${g.last.text || g.last.reason} (${fmtWhen(g.last.t)}).` : "");
  const ex = (d.exports || [])[0];
  const last = $("diag-last-export");
  last.replaceChildren();
  if (ex) {
    last.append(`Last crash log: ${fmtWhen(ex.t)}, ${fmtBytes(ex.bytes)} — `);
    const a = el("a", "", "download it again");
    a.href = `/api/diagnostics/export?name=${encodeURIComponent(ex.name)}`;
    a.setAttribute("download", "");
    last.append(a, ".");
  }
}

$("diag-hours").addEventListener("change", () => {
  $("diag-export").href = `/api/diagnostics/export?hours=${encodeURIComponent($("diag-hours").value)}`;
});

/* The crash log is built and sent by one GET. It's fetched rather than followed as a download link, so a refusal —
   one being made already (409), a build that failed (500), a session that ran out — is said on the page instead of
   lost in the browser's download handling; the file is then saved through an object URL under the server's name. */
async function exportCrashLog(hours, note) {
  const say = (msg) => { if (note) note.textContent = msg; else toast(msg); };   // the banner has no note
  if (exportCrashLog.busy) { toast("A crash log is being made already."); return; }
  exportCrashLog.busy = true;
  say("Collecting the logs — this takes up to a minute; the file is saved when it's ready.");
  try {
    const r = await fetch(`/api/diagnostics/export?hours=${encodeURIComponent(hours)}`, { credentials: "same-origin" });
    if (!r.ok) {
      let msg = `The crash log couldn't be made (HTTP ${r.status}).`;
      try { const d = await r.json(); if (d && d.error) msg = d.error; } catch (_) { /* not JSON */ }
      say(msg);
      if (note) toast(msg);
      return;
    }
    const blob = await r.blob();
    const m = /filename="?([^";]+)"?/i.exec(r.headers.get("Content-Disposition") || "");
    const name = (m ? m[1] : "").replace(/[^A-Za-z0-9._-]/g, "_") || "spark-swapper-crashlog.tar.gz";
    const url = URL.createObjectURL(blob);
    const a = el("a");
    a.href = url;
    a.download = name;
    a.hidden = true;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
    say(`Saved ${name} (${fmtBytes(blob.size)}).`);
  } catch (e) {
    const msg = `The crash log couldn't be fetched: ${e.message}`;
    say(msg);
    if (note) toast(msg);
  } finally {
    exportCrashLog.busy = false;
    loadDiagnostics();
  }
}

$("diag-export").addEventListener("click", (ev) => {
  ev.preventDefault();
  exportCrashLog($("diag-hours").value, $("diag-export-note"));
});

async function fixJournal() {
  const ok = await ask("Keep the last minutes before a crash?",
    "Spark Swapper sets the system journal to be kept on disk across reboots and written every 15 seconds " +
    "(/etc/systemd/journald.conf.d/50-spark-swapper.conf), then restarts the journal service. Nothing else restarts.",
    "Change it");
  if (!ok) return;
  try {
    await api("/api/diagnostics/journal", {});
    toast("The journal now keeps the minutes before a crash.");
  } catch (e) { toast(e.message); }
  loadDiagnostics();
}
$("btn-diag-journal").addEventListener("click", fixJournal);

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

/* ───────────── Images and Video tabs, and the memory and bandwidth views ───────────── */
/* The Images and Video tabs show media.py's picture and video models (GET /api/media): one server per tab, beside the
   chat model when there's room for it, or instead of it. The memory and bandwidth views draw the engine's estimates
   (memplan.py): each model card's "memory" and "speed", and /api/status "bandwidth" and "memory_use". All of this
   comes after the boot() call above, which is fine: boot() waits for /api/session before it shows anything, and by
   then this part has run. */

const MEDIA_TABS = { images: "images", video: "videos", music: "music", threed: "threed" };   // tab → its /api/media section
const MEDIA_TAB_OF = { images: "images", videos: "video", music: "music", threed: "threed" };
const MEDIA_ROLE = { images: "image", videos: "video", music: "music", threed: "threed" };    // its /api/status "media" name
const MEDIA_NOUN = { images: "picture model", videos: "video model", music: "music model", threed: "3D model" };
const MEDIA_TASKS = { "text-to-image": "Text to image", "image-edit": "Edits pictures", "text-to-video": "Text to video",
  "image-to-video": "Picture to video", "text-to-music": "Text to music", "text-to-3d": "Text to 3D",
  "image-to-3d": "Pictures to 3D" };
const MEDIA_STATE = { running: ["on", "Running"], starting: ["wait", "Starting"], installing: ["wait", "Installing"],
  paused: ["off", "Paused"], failed: ["bad", "Stopped by itself"], stopped: ["", "Off"],
  not_installed: ["off", "Not installed"] };
let mediaData = null;          // the last GET /api/media
let mediaTimer = null;
let mediaSeq = 0;              // the newest loadMedia: an older answer that arrives late is dropped
let mediaTitlesAt = 0;         // when /api/media was last read for a job's headline on another tab
const mediaLoadNote = {};      // the note under a tab's intro says a refresh failed (cleared by the next one that works)
// renderJob's log counters for the two job panels on each media tab
const mediaLogLen = new Map(["images", "videos", "music", "threed"].flatMap((s) => [[`media-run:${s}`, -1], [`media-job:${s}`, -1]]));
const openDetails = new Set(); // the cards' Details that are open: every refresh draws the cards again
const mediaDrawn = {};         // what each media tab drew last: a refresh that changes nothing leaves the focus alone
const mediaTry = {             // the Try it panels: what was made this visit (kept in this page only)
  images: { key: null, busy: false, results: [], shown: 0 },
  videos: { key: null, busy: false, results: [], shown: 0, job: null, timer: null, asking: false, ui: null,
    tab: "video", what: "video" },
  music: { key: null, busy: false, results: [], shown: 0, job: null, timer: null, asking: false, ui: null,
    tab: "music", what: "song" },
  threed: { key: null, busy: false, results: [], shown: 0, job: null, timer: null, asking: false, ui: null,
    tab: "threed", what: "3D model" },
};

// A figure from the API (GiB, GB/s, tok/s): a finite number of at least 0, else null
const gibOf = (x) => (typeof x === "number" && isFinite(x) && x >= 0 ? x : null);
// GiB as the memory views print them: whole numbers from 10 up, one decimal below ("97", "2.5")
const fmtGib = (n) => (n >= 10 ? `${Math.round(n)}` : `${+n.toFixed(1)}`);
// "12 s", "36 min", "1 h 5 min": how long a picture or a video takes
function fmtAbout(s) {
  if (s < 90) return `${Math.round(s)} s`;
  const mins = Math.round(s / 60);
  if (mins < 60) return `${mins} min`;
  return mins % 60 ? `${Math.floor(mins / 60)} h ${mins % 60} min` : `${mins / 60} h`;
}
// "8 Dec 2026" from the box's "2026-12-08T18:44:29+0100", by the date it gives (not this browser's time zone)
// The day of an ISO time the server keeps ("2026-12-08T…"), written like the version line's date
function fmtIsoDay(iso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso || "");
  return m ? fmtDay(new Date(+m[1], +m[2] - 1, +m[3])) : String(iso || "");
}
const sizeText = (s) => String(s || "").replace("x", "×");

// A Details that stays open while the card under it is drawn again
function keepOpen(d, id) {
  d.open = openDetails.has(id);
  d.addEventListener("toggle", () => { if (d.open) openDetails.add(id); else openDetails.delete(id); });
  return d;
}

/* A stacked bar: `parts` ([{cls, gib}]) end to end on a scale of `scale` GiB, the track after them standing for
   what's left. Its numbers are in its label (aria-label and tooltip), so it never relies on color alone. */
function stackBar(cls, parts, scale, label) {
  const bar = el("div", cls);
  bar.setAttribute("role", "img");
  bar.setAttribute("aria-label", label);
  bar.title = label;
  for (const p of parts) {
    if (!(p.gib > 0) || !(scale > 0)) continue;
    const i = el("i", p.cls);
    i.style.width = `${Math.min(100, p.gib / scale * 100)}%`;
    bar.append(i);
  }
  return bar;
}

/* ── the memory and bandwidth views of the Models tab ── */

/* What a chat model card's memory is measured against: on a Strix Halo a llama.cpp card has to fit in what the GPU
   may use (its start gate is "gpu"), any other card in all of the memory. */
function memoryScale(plan, s) {
  const use = s.memory_use || {};
  return plan.gate === "gpu" ? gibOf(use.gpu_total_gib) || gibOf(s.gpu && s.gpu.total_gib)
    : gibOf(use.total_gib) || gibOf(s.memory && s.memory.total);
}

/* (a) On a chat model card: the parts of the memory it waits for before it starts (memplan.memory_plan: weights,
   KV cache, …, then the engine's share), against the box, with what's left after it. */
function memoryStrip(m, s) {
  const plan = m.memory;
  if (!plan || !Array.isArray(plan.parts) || !plan.parts.length) return null;
  const need = gibOf(plan.need_gib) || 0;
  const parts = plan.parts.map((p) => ({ cls: `mp-${p.part}`, gib: gibOf(p.gib) || 0, label: p.label || p.part }));
  const sum = parts.reduce((a, p) => a + p.gib, 0);
  const total = memoryScale(plan, s);
  const gpu = plan.gate === "gpu";
  const est = plan.estimate ? "≈" : "";
  const left = total ? total - Math.max(need, sum) : null;
  const label = `${m.title} needs about ${fmtGib(need)} GiB ` +
    (gpu ? `of the ${total ? `${fmtGib(total)} GiB ` : ""}memory the GPU may use` : `free${total ? ` of ${fmtGib(total)} GiB` : ""}`) +
    `: ${parts.filter((p) => p.gib > 0).map((p) => `${p.label} ${fmtGib(p.gib)} GiB`).join(", ")}` +
    (left == null ? "" : left >= 0 ? `; ${fmtGib(left)} GiB left` : `; ${fmtGib(-left)} GiB more than there is`) +
    (plan.estimate ? " (estimates)" : "");
  const box = el("div", `mstrip${left != null && left < 0 ? " over" : ""}`);
  box.append(stackBar("mstrip-bar", parts, Math.max(total || 0, need, sum) || 1, label));
  const cap = el("div", "mstrip-cap");
  cap.setAttribute("aria-hidden", "true");   // the bar's label says all of it
  cap.append(el("span", "", gpu ? `Needs ${est}${fmtGib(need)}${total ? ` of the GPU's ${fmtGib(total)}` : ""} GiB`
    : `Needs ${est}${fmtGib(need)} GiB free${total ? ` of ${fmtGib(total)}` : ""}`));
  if (plan.over) cap.append(el("span", "x", `its parts come to ${est}${fmtGib(sum)}`));
  if (left != null) cap.append(el("span", left < 0 ? "x" : "", left >= 0 ? `${fmtGib(left)} GiB left` : `${fmtGib(-left)} GiB short`));
  box.append(cap);
  return box;
}

/* (b) In a chat model card's Details: its memory in GiB (the strip's legend), then its speed against the box's memory
   bandwidth (memplan.speed_plan). */
function memorySpeedDetails(m, s) {
  const out = [];
  const plan = m.memory;
  if (plan && Array.isArray(plan.parts) && plan.parts.length) {
    out.push(el("h4", "dsub", plan.estimate ? "The memory it needs (estimates)" : "The memory it needs"));
    const t = el("table", "mtable");
    t.append(el("caption", "sr-only", `What ${m.title} needs in memory, in GiB`));
    const body = el("tbody");
    for (const p of plan.parts) {
      const tr = el("tr");
      const th = el("th");
      th.scope = "row";
      const sw = el("i", `sw mp-${p.part}`);
      sw.setAttribute("aria-hidden", "true");
      th.append(sw, document.createTextNode(p.label || p.part));
      tr.append(th, el("td", "", `${(gibOf(p.gib) || 0).toFixed(1)} GiB`));
      body.append(tr);
    }
    const foot = el("tfoot");
    const tr = el("tr");
    const th = el("th", "", plan.gate === "gpu" ? "GPU memory it needs to start" : "Free memory it needs to start");
    th.scope = "row";
    tr.append(th, el("td", "", `${(gibOf(plan.need_gib) || 0).toFixed(1)} GiB`));
    foot.append(tr);
    t.append(body, foot);
    out.push(t);
    if (plan.over) out.push(el("p", "mwarn", "Its parts come to more than that, so it may need more room than it waits for."));
  }
  out.push(...speedView(m, s));
  return out;
}

// GB per token and GB/s as the speed view prints them
const fmtGb = (n) => `${+n.toFixed(n >= 10 ? 1 : 2)}`;

/* The speed view: a bullet chart of the bandwidth (the peak at the end, the effective range as a band) with the
   card's ceiling and the speed measured here as markers, the speed as the chat grows, and what its drafts add. */
function speedView(m, s) {
  const sp = m.speed;
  const spec = sp && gibOf(sp.spec_gbs), read = sp && gibOf(sp.read_gb_per_token);
  if (!spec || !read) return [];
  const eff = gibOf(sp.effective_gbs) || spec;
  const ceil = gibOf(sp.ceiling_tok_s), meas = gibOf(sp.measured_tok_s);
  const peak = spec / read;                      // tok/s if every GB/s of the peak went to reading weights
  const at = (tok) => `${Math.min(100, tok * read / spec * 100)}%`;
  const out = [el("h4", "dsub", "Its speed against the memory bandwidth (estimates)")];

  const chart = el("div", "bw");
  chart.setAttribute("role", "img");
  const said = [`Memory bandwidth ${Math.round(spec)} GB/s at its peak, about ${Math.round(eff)} GB/s in practice`];
  const track = el("div", "bw-track");
  const band = el("i", "bw-band");
  band.style.width = `${Math.min(100, eff / spec * 100)}%`;
  track.append(band);
  const key = el("ul", "bw-key");
  key.setAttribute("aria-hidden", "true");      // the chart's label says the same
  key.append(el("li", "k-band", `In practice: about ${Math.round(eff)} GB/s`));
  if (ceil) {
    const k = el("b", `bw-mark ceil${sp.estimate ? " est" : ""}`);
    k.style.left = at(ceil);
    track.append(k);
    said.push(`its ceiling is about ${fmtRate(ceil)} tok/s at the start of a chat`);
    key.append(el("li", `k-ceil${sp.estimate ? " est" : ""}`, `Ceiling ≈${fmtRate(ceil)} tok/s`));
  }
  if (meas) {
    const k = el("b", "bw-mark meas");
    k.style.left = at(meas);
    track.append(k);
    said.push(`measured here: ${fmtRate(meas)} tok/s`);
    key.append(el("li", "k-meas", `Measured here: ${fmtRate(meas)} tok/s`));
  }
  const scale = el("div", "bw-scale");
  scale.setAttribute("aria-hidden", "true");
  scale.append(el("span", "", "0"), el("span", "", `${Math.round(spec)} GB/s ≈ ${fmtRate(peak)} tok/s`));
  chart.append(track, scale);
  chart.setAttribute("aria-label", `${said.join("; ")}.`);
  out.push(chart, key);

  const lines = [`Each token it writes reads about ${fmtGb(read)} GB of weights, so ${Math.round(spec)} GB/s would allow ` +
    `${fmtRate(peak)} tok/s at most.` + (ceil && sp.efficiency ? ` A plain decode gets about ${Math.round(sp.efficiency * 100)}% ` +
    `of the peak: ≈${fmtRate(ceil)} tok/s at the start of a chat, less as the chat grows (its KV cache is read too).` : "")];
  if (meas) {
    lines.push(`Measured here: ${fmtRate(meas)} tok/s, about ${Math.round(meas * read)} GB/s (${Math.round(meas * read / spec * 100)}% of the peak)` +
      (meas > peak ? ": more than a plain decode can do, because its drafts get more than one token out of each pass." : "."));
  }
  lines.push("Decode is memory-bandwidth bound: tok/s ≈ effective bandwidth ÷ GB read per token.");
  for (const l of lines) out.push(el("p", "", l));

  const curve = (Array.isArray(sp.curve) ? sp.curve : []).filter((p) => Array.isArray(p) && gibOf(p[0]) != null && gibOf(p[1]));
  if (curve.length > 1) {
    out.push(el("p", "", "As the chat grows (tokens already in it):"));
    out.push(speedCurve(curve, `Decode speed as the chat grows: ${curve.map((p) => `${fmtRate(p[1])} tok/s ${p[0] ? `at ${fmtCtx(p[0])}` : "at the start"}`).join(", ")} (estimates).`));
  }
  const dr = sp.drafts;
  if (dr && (gibOf(dr.chat) || gibOf(dr.code))) {
    const ups = [["chat", "in chat"], ["code", "on code"]].filter(([k]) => gibOf(dr[k]))
      .map(([k, w]) => `×${dr[k]} ${w}${ceil ? ` (≈${fmtRate(ceil * dr[k])} tok/s)` : ""}`);
    out.push(el("p", "", `${dr.label || "Its drafts"} ${dr.label ? "are" : "is"} on, which speeds that up about ${ups.join(" and ")}.`));
  }
  const bw = s.bandwidth;
  if (bw && (bw.bus || bw.note)) {
    out.push(el("p", "", [bw.bus ? `This box's memory: ${bw.bus}${bw.source === "site config" ? " (its peak from the site config)" : ""}.` : "",
      bw.note ? sentence(bw.note) : ""].filter(Boolean).join(" ")));
  }
  return out;
}

/* A small chart of the speed as the chat grows (memplan's "curve": [tokens already in the chat, tok/s]), as inline
   SVG drawn with the page's colors. The points sit evenly spaced, as their windows grow about fourfold each time. */
function speedCurve(curve, label) {
  const mk = svgEl;
  const W = 300, H = 76, L = 8, R = 8, T = 16, B = 18;
  const max = Math.max(...curve.map((p) => p[1])) || 1;
  const x = (i) => L + i * (W - L - R) / (curve.length - 1);
  const y = (v) => T + (1 - v / max) * (H - T - B);
  const svg = mk("svg", { viewBox: `0 0 ${W} ${H}`, class: "spark", role: "img", "aria-label": label });
  const line = curve.map((p, i) => `${x(i).toFixed(1)},${y(p[1]).toFixed(1)}`).join(" ");
  svg.append(mk("polygon", { class: "area", points: `${L},${H - B} ${line} ${W - R},${H - B}` }),
    mk("line", { class: "base", x1: L, x2: W - R, y1: H - B, y2: H - B }),
    mk("polyline", { class: "ln", points: line }));
  curve.forEach((p, i) => {
    const anchor = i === 0 ? "start" : i === curve.length - 1 ? "end" : "middle";
    svg.append(mk("circle", { class: "pt", cx: x(i).toFixed(1), cy: y(p[1]).toFixed(1), r: 2.6 }),
      mk("text", { x: x(i).toFixed(1), y: H - 4, "text-anchor": anchor }, p[0] ? fmtCtx(p[0]) : "0"));
  });
  const last = curve[curve.length - 1];
  svg.append(mk("text", { class: "v", x: x(0), y: y(curve[0][1]) - 6, "text-anchor": "start" }, `${fmtRate(curve[0][1])} tok/s`),
    mk("text", { class: "v", x: x(curve.length - 1), y: y(last[1]) - 6, "text-anchor": "end" }, fmtRate(last[1])));
  return svg;
}

/* (c) The footer's memory meter: what holds the memory now (/api/status "memory_use": the chat model, the voice NIM,
   pictures, the image and video servers, the rest) and what's free, with a small legend. Without those figures it
   stays the plain bar render() draws. */
const USE_KIND = { chat: "Chat model", voice: "Voice", pictures: "Pictures", image: "Image", video: "Video", music: "Music",
  threed: "3D", other: "Other" };

function renderMemoryUse(s) {
  const use = s.memory_use, stack = $("mem-stack"), legend = $("mem-legend");
  if (!stack || !legend) return;
  const total = use && gibOf(use.total_gib), free = use && gibOf(use.available_gib);
  const ok = !!(total && free != null && Array.isArray(use.parts));
  for (const i of [...stack.querySelectorAll("i.mu")]) i.remove();
  $("mem-bar").hidden = ok;
  legend.hidden = !ok;
  if (!ok) {
    for (const a of ["role", "aria-label", "title"]) stack.removeAttribute(a);
    return;
  }
  const parts = use.parts.filter((p) => gibOf(p.gib) > 0).map((p) => ({ ...p, kind: USE_KIND[p.kind] ? p.kind : "other" }));
  // each part is what that tenant needs (an estimate), which can add up to more than is in use: the bar then shares
  // out what is in use, so that what's free stays as measured
  const sum = parts.reduce((a, p) => a + p.gib, 0), inUse = Math.max(0, total - free);
  const k = sum > inUse ? inUse / sum : 1;
  for (const p of parts) {
    const i = el("i", `mu mu-${p.kind}`);
    i.style.width = `${Math.min(100, p.gib * k / total * 100)}%`;
    stack.append(i);
  }
  const label = `Memory in use: ${parts.map((p) => `${p.label}${p.kind === "other" ? "" : ` (${USE_KIND[p.kind].toLowerCase()})`} ${fmtGib(p.gib)} GiB`).join(", ")}` +
    `${parts.length ? "; " : ""}${fmtGib(free)} GiB free of ${fmtGib(total)} GiB (estimates)`;
  stack.setAttribute("role", "img");
  stack.setAttribute("aria-label", label);
  stack.title = label;
  const kinds = new Map();         // the legend adds up each kind, in the bar's order
  for (const p of parts) kinds.set(p.kind, (kinds.get(p.kind) || 0) + p.gib);
  legend.replaceChildren(...[...kinds].map(([k, g]) => el("span", `mul mu-${k}`, `${USE_KIND[k]} ${fmtGib(g)}`)),
    el("span", "mul mu-free", `Free ${fmtGib(free)}`));
}

/* (d) In Options…: what the card needs to start with each window or build, and what that adds to what it needs now
   (the engine's "need_gib" on each row; estimates). */
function optNeed(m, need, chosen) {
  need = gibOf(need);
  if (need == null) return [];
  const now = m.memory && gibOf(m.memory.need_gib);
  const what = m.memory && m.memory.gate === "gpu" ? " of GPU memory" : " free";
  const d = chosen || now == null ? null : Math.round((need - now) * 10) / 10;
  const text = chosen ? `Needs ≈${fmtGib(need)} GiB${what} (chosen now)`
    : d == null ? `Needs ≈${fmtGib(need)} GiB${what}`
      : d === 0 ? `Needs ≈${fmtGib(need)} GiB${what}, as now`
        : `${d > 0 ? "+" : "−"}${fmtGib(Math.abs(d))} GiB: needs ≈${fmtGib(need)} GiB${what}`;
  return [el("span", `opt-need${d > 0 ? " more" : ""}`, text)];
}

/* ── the Images and Video tabs ── */

function mediaEntry(section, key) {
  const sec = mediaData && mediaData[section];
  return (sec && sec.entries.find((e) => e.key === key)) || null;
}

/* A picture or video model's title, for job headlines on any tab: from the last GET /api/media, else /api/status
   "media", else the key while /api/media is read once in the background. */
function mediaTitle(section, key) {
  const e = mediaEntry(section, key);
  if (e) return e.title;
  const v = status && status.media && status.media[MEDIA_ROLE[section]];
  if (v && v.key === key && v.title) return v.title;
  if (Date.now() - mediaTitlesAt > 30000) {
    mediaTitlesAt = Date.now();
    api("/api/media").then((d) => {
      mediaData = d;
      if (activeTab === "models" && status) render();
    }).catch(() => { /* the key stands in */ });
  }
  return key;
}

// "media:videos:wan22-ti2v-5b" (an "instead" start), "media-install:…" or "media-remove:…" → that model's title
function mediaJobName(target) {
  const hit = /^media(?:-install|-remove)?:(images|videos|music|threed):(.+)$/.exec(target || "");
  return hit ? mediaTitle(hit[1], hit[2]) : target;
}

// The headline of a media job, for jobTitle: null for any other job
function mediaJobTitle(t, run, done) {
  const hit = /^(media|media-install|media-remove):(images|videos|music|threed):(.+)$/.exec(t || "");
  if (!hit) return null;
  const n = mediaTitle(hit[2], hit[3]);
  if (hit[1] === "media-install") return run ? `Installing ${n}` : done ? `Installed ${n}` : `Couldn't install ${n}`;
  if (hit[1] === "media-remove") return run ? `Removing ${n}` : done ? `Removed ${n}` : `Couldn't remove ${n}`;
  return run ? `Starting ${n} instead of the chat model` : done ? `${n} runs instead of the chat model`
    : `Couldn't run ${n} instead of the chat model`;
}

function stopMedia() {
  clearTimeout(mediaTimer);
  mediaTimer = null;
  mediaSeq++;                    // an answer still on its way is dropped
}

/* The open media tab: GET /api/media and /api/status (its jobs, the chat model to switch back to), every 5 s while
   the page shows, or every 2 s while something installs or starts. Called again after every action. */
async function loadMedia() {
  clearTimeout(mediaTimer);
  const section = MEDIA_TABS[activeTab];
  if (!section) return;
  const seq = ++mediaSeq;
  let d, st;
  try {
    [d, st] = await Promise.all([api("/api/media"), api("/api/status")]);
  } catch (e) {
    if (seq !== mediaSeq) return;
    if (e.status === 401) return boot();
    mediaNote(section, e.status ? e.message : "Couldn't reach Spark Swapper just now; trying again in a few seconds.", true);
    mediaLoadNote[section] = true;
    mediaTimer = setTimeout(loadMedia, 10000);
    return;
  }
  if (seq !== mediaSeq) return;  // a newer one is on its way, or the tab was left
  mediaData = d;
  status = st;
  if (mediaLoadNote[section]) { mediaLoadNote[section] = false; mediaNote(section, ""); }
  renderMedia(section);
  const busy = (st.job && st.job.state === "running") || (st.install_job && st.install_job.state === "running")
    || d[section].entries.some((x) => x.state === "starting" || x.state === "installing");
  // while the page is hidden it rests; showing it again refreshes at once (the visibilitychange listener below)
  if (!document.hidden) mediaTimer = setTimeout(loadMedia, busy ? 2000 : 5000);
}

// The note under a tab's intro: an error (with a way out, `extra`), or nothing
function mediaNote(section, text, bad, extra) {
  const n = $(`${MEDIA_TAB_OF[section]}-note`);
  n.hidden = !text;
  n.className = `note slim${bad ? " bad" : ""}`;
  n.replaceChildren(...(text ? [document.createTextNode(text), ...(extra || [])] : []));
}

const jobIds = (tab, id) => ({
  title: $(`${tab}-${id}-title`), time: $(`${tab}-${id}-time`), steps: $(`${tab}-${id}-steps`),
  note: $(`${tab}-${id}-note`), log: $(`${tab}-${id}-log`), logWrap: $(`${tab}-${id}-log-wrap`),
});

function renderMedia(section) {
  const tab = MEDIA_TAB_OF[section];
  const sec = mediaData[section], st = status || {};
  const mem = mediaData.memory || {};
  const serving = st.active && st.models && st.models[st.active];
  $(`${tab}-mem`).textContent = gibOf(mem.total_gib)
    ? `${fmtGib(mem.available_gib || 0)} GiB of ${fmtGib(mem.total_gib)} GiB free${serving ? ` beside ${serving.title}` : ""}` +
      (gibOf(mem.gpu_total_gib) ? ` · the GPU may use ${fmtGib(mem.gpu_total_gib)} GiB` : "") : "";
  if (Number.isInteger(sec.port)) $(`${tab}-where`).textContent = `127.0.0.1:${sec.port}`;   // the intro's address
  insteadBanner($(`${tab}-instead`), st);

  // its jobs: a start instead of the chat model (the engine's job), and an install or removal (the installer's)
  const job = st.job;
  const run = job && job.kind === "media" && (job.target || "").startsWith(`media:${section}:`)
    && (job.state === "running" || Date.now() / 1000 - (job.finished || 0) < 600) ? job : null;
  renderJob($(`${tab}-run`), run, jobIds(tab, "run"), `media-run:${section}`);
  const cancel = $(`${tab}-run-cancel`);
  cancel.hidden = !(run && run.state === "running");
  cancel.disabled = !!(run && run.cancel_requested);
  cancel.textContent = run && run.cancel_requested ? "Cancelling…" : "Cancel";
  const ij = st.install_job;
  const inst = ij && new RegExp(`^media-(install|remove):${section}:`).test(ij.target || "") ? ij : null;
  renderJob($(`${tab}-job`), inst, jobIds(tab, "job"), `media-job:${section}`);

  renderTry(section);

  // the cards, drawn again only when something on them changed
  const ctx = { admin: !!(me && me.role === "admin"), install: ij && ij.state === "running" ? ij : null,
    run: job && job.state === "running" ? job : null, busy: !!st.busy };
  const sig = JSON.stringify([sec.entries, sec.running, sec.instead, Math.round(mem.available_gib || 0),
    Math.round(mem.total_gib || 0), mem.gpu_total_gib, ctx.admin, ctx.busy, ctx.install && ctx.install.target,
    ctx.run && ctx.run.target]);
  if (mediaDrawn[section] === sig) return;
  mediaDrawn[section] = sig;
  drawMediaCards($(`${tab}-cards`), sec, section, ctx);
}

/* The cards, in catalog order; the versions of one model (a "family", such as MiniMax H3 and its distilled
   HyperFlow) sit together under a heading. */
function drawMediaCards(box, sec, section, ctx) {
  const fams = new Map();
  for (const e of sec.entries) {
    const f = e.family || e.key;
    if (!fams.has(f)) fams.set(f, []);
    fams.get(f).push(e);
  }
  box.replaceChildren();
  let grid = null;
  for (const [fam, list] of fams) {
    if (list.length === 1) {
      if (!grid) box.append(grid = el("div", "cards"));
      grid.append(mediaCard(list[0], section, sec, ctx));
      continue;
    }
    grid = null;
    const group = el("section", "mfam");
    const head = el("div", "vgroup");
    const h = el("h3", "eyebrow", `${list[0].title} family`);
    h.id = `mfam-${section}-${fam}`.replace(/[^\w-]/g, "-");
    group.setAttribute("aria-labelledby", h.id);
    head.append(h, el("span", "muted small", `${list.length} versions of the same model`));
    const cards = el("div", "cards");
    for (const e of list) cards.append(mediaCard(e, section, sec, ctx));
    group.append(head, cards);
    box.append(group);
  }
  if (!sec.entries.length) box.append(el("p", "muted", `There's no ${MEDIA_NOUN[section]} for this box in the catalog.`));
}

/* A picture or video model's memory: what it needs free to start (need_gib) after what's in use now, against all of
   the memory; on a Strix Halo also its share of the memory the GPU may use (gpu_gib). */
function mediaStrip(e) {
  const mem = (mediaData && mediaData.memory) || {};
  const total = gibOf(mem.total_gib), free = gibOf(mem.available_gib), need = gibOf(e.need_gib);
  const box = el("div", "mstrip");
  if (!total || need == null) return box;
  const holds = e.state === "running" || e.state === "starting";
  const used = free != null ? Math.max(0, total - free) : 0;
  const instead = e.mode === "instead" && !holds;              // the chat model (and the voice) stop to make room for it
  const others = instead ? 0 : holds ? Math.max(0, used - need) : used;   // once it runs, what's in use includes it
  const left = total - others - need;
  const big = need > total, tight = !holds && !instead && e.room === false;
  const label = instead
    ? `${e.title} needs about ${fmtGib(need)} of the ${fmtGib(total)} GiB: it runs in the chat model's place, which stops ` +
      "(with the voice) to make room for it (estimates)"
    : `${e.title} ${holds ? "holds" : "needs"} about ${fmtGib(need)} GiB${holds ? "" : " free to start"}; ` +
      `${fmtGib(others)} of the ${fmtGib(total)} GiB ${holds ? "hold everything else" : "are in use now"}` +
      (left >= 0 ? `, so ${fmtGib(left)} GiB ${holds ? "are" : "would be"} left` : `, so ${fmtGib(-left)} GiB are missing`) + " (estimates)";
  box.classList.toggle("over", big);
  box.append(stackBar("mstrip-bar", [{ cls: "ms-used", gib: others }, { cls: `ms-need${big ? " big" : tight ? " tight" : ""}`, gib: need }],
    Math.max(total, others + need), label));
  const cap = el("div", "mstrip-cap");
  cap.setAttribute("aria-hidden", "true");
  cap.append(el("span", "", holds ? `Holds ≈${fmtGib(need)} GiB` : `Needs ≈${fmtGib(need)} GiB free`),
    el("span", big || tight ? "x" : "", big ? "more than this box has" : holds ? `${fmtGib(Math.max(left, 0))} GiB left`
      : instead ? "in the chat model's place" : `${tight ? "only " : ""}${fmtGib(free || 0)} free now`));
  box.append(cap);
  const gpu = gibOf(e.gpu_gib), gtotal = gibOf(mem.gpu_total_gib);
  if (gpu && gtotal) {
    box.append(stackBar("mstrip-bar thin", [{ cls: `ms-gpu${gpu > gtotal ? " big" : ""}`, gib: gpu }], Math.max(gtotal, gpu),
      `${e.title} needs about ${fmtGib(gpu)} GiB of the ${fmtGib(gtotal)} GiB the GPU may use (estimate)`));
    const gc = el("div", "mstrip-cap");
    gc.setAttribute("aria-hidden", "true");
    gc.append(el("span", "", `GPU: ≈${fmtGib(gpu)} of the ${fmtGib(gtotal)} GiB it may use`));
    box.append(gc);
  }
  return box;
}

function mediaCard(e, section, sec, ctx) {
  const c = el("article", "card mcard");
  const mine = (j, op) => !!(j && j.target === `${op}:${section}:${e.key}`);
  const installing = mine(ctx.install, "media-install") || e.state === "installing";
  const removing = mine(ctx.install, "media-remove");
  const starting = mine(ctx.run, "media") || e.state === "starting";
  if (e.state === "running") c.classList.add("active");
  if (installing || removing || starting) c.classList.add("loading");
  if (!e.installed) c.classList.add("missing");

  const head = el("div", "head");
  const h = el("h3", "", e.title);
  if (e.version_label) h.append(" ", el("span", "mver", e.version_label));
  head.append(h);
  if (e.experimental) {
    const tags = el("div", "tags");
    tags.append(el("span", "tag exp", "Experimental"));
    head.append(tags);
  }
  c.append(head, el("div", "engine", e.engine), el("p", "muted", e.tagline));

  const chips = el("div", "chips");
  const chip = (cls, text, title) => {
    const n = el("span", `chip${cls ? ` ${cls}` : ""}`, text);
    if (title) n.title = title;
    chips.append(n);
  };
  for (const t of e.tasks || []) chip("", MEDIA_TASKS[t] || t.replace(/-/g, " "));
  const lic = e.license || {};
  if (!lic.commercial) chip("lic warn", "Non-commercial", lic.notice || "Its license doesn't allow commercial use.");
  if (lic.gated) chip("lic", "Gated download", "Its files are gated on Hugging Face: accept its terms there with your account, and save a token on the Settings tab.");
  if (lic.notice && lic.commercial) chip("lic", /\bnot licensed in\b/i.test(lic.notice) ? "Regional limits" : "License terms", lic.notice);
  const p = e.perf || {};
  if (gibOf(p.seconds)) chip(`speed${p.estimate ? " est" : ""}`, `about ${fmtAbout(p.seconds)}${p.at ? ` at ${p.at}` : ""}${p.estimate ? " (estimate)" : ""}`,
    p.source ? `Source: ${p.source}` : "");
  else if (p.at || p.source) chip("speed est", "Not timed yet", [p.at, p.source].filter(Boolean).join(" · "));
  if (e.mode === "instead" && !(e.instead && e.state === "running")) chip("", "Runs instead of the chat model", "It needs the chat model's memory, so the chat model stops while it runs.");
  const [cls, word] = removing ? ["wait", "Removing"] : installing ? ["wait", "Installing"]
    : starting && e.state !== "running" ? ["wait", "Starting"] : MEDIA_STATE[e.state] || ["", e.state];
  chip(cls, e.instead && e.state === "running" ? "Running instead of the chat model" : word);
  if (!e.tested) chip("untested", "Not yet tested on this hardware", "It's set up from its recipe and published figures; nobody has run it on this kind of box yet.");
  c.append(chips, mediaStrip(e));
  if (e.detail && e.detail !== "Not installed") c.append(el("p", "muted small", e.detail));

  const more = keepOpen(el("details"), `${section}:${e.key}`);
  more.append(el("summary", "", "Details"));
  const lines = [];
  const i = e.install || {};
  if (!e.installed && i.time) lines.push(`Install: ${i.time}${i.size_gb ? ` (~${i.size_gb} GB of disk)` : ""}.`);
  const d = e.defaults || {};
  const dflt = [d.size && sizeText(d.size), d.steps && `${d.steps} steps`, d.seconds && `${d.seconds} s`,
    d.fps && `${d.fps} fps`, d.cfg_scale != null && `CFG ${d.cfg_scale}`].filter(Boolean);
  if (dflt.length) lines.push(`Made by default at ${dflt.join(", ")}.`);
  if ((e.sizes || []).length > 1) lines.push(`Sizes: ${e.sizes.map(sizeText).join(", ")}.`);
  if (gibOf(e.need_gib) != null) {
    lines.push(`Memory: about ${e.need_gib} GiB free to start${gibOf(e.gpu_gib) ? `, ${e.gpu_gib} GiB of it on the GPU` : ""}` +
      `${gibOf(e.peak_gib) ? `; up to about ${e.peak_gib} GiB while it works` : ""} (estimates).`);
  }
  if (p.source) lines.push(`Speed: ${p.source}.`);
  lines.push(...(e.notes || []));
  if (e.url) lines.push(`Runs on ${e.url} as “${e.served_id}” (this box only).`);
  for (const l of lines) more.append(el("p", "", l));
  const lp = el("p", "", "License: ");
  if (lic.url) {
    const a = el("a", "", `${lic.name || "its license"} ↗`);
    a.href = lic.url; a.target = "_blank"; a.rel = "noopener noreferrer";
    lp.append(a, ".");
  } else lp.append(`${lic.name || "not given"}.`);
  lp.append([!lic.commercial ? " Not for commercial use." : "", lic.gated ? " Its files are gated on Hugging Face." : "",
    lic.notice ? ` ${lic.notice}` : "",
    lic.accepted ? ` Accepted by ${lic.accepted_by || "an admin"}${lic.accepted_at ? ` on ${fmtIsoDay(lic.accepted_at)}` : ""}.` : ""].join(""));
  more.append(lp);
  if (e.log && e.log.length) more.append(el("p", "", "Its last lines:"), el("pre", "log", e.log.join("\n")));
  if (e.repo) {
    const a = el("a", "", "The model card ↗");
    a.href = e.repo; a.target = "_blank"; a.rel = "noopener noreferrer";
    const pa = el("p");
    pa.append(a);
    more.append(pa);
  }
  c.append(more, el("div", "spacer"));

  const actions = el("div", "actions");
  const btn = (k, text, fn, title) => {
    const b = el("button", `btn ${k}`, text);
    b.type = "button";
    if (title) b.title = title;
    if (fn) b.addEventListener("click", fn);
    actions.append(b);
    return b;
  };
  const engineBusy = !!ctx.run || ctx.busy;
  if (!e.installed) {
    if (ctx.admin) {
      const b = btn("primary", installing ? "Installing…" : "Install", () => mediaInstall(e, section));
      b.disabled = !!ctx.install || installing;
      if (ctx.install && !installing) b.title = "Another install or removal is running; this one can start when it's done.";
    }
    const meta = [i.size_gb ? `~${i.size_gb} GB` : "", (i.time || "").split(":")[0]].filter(Boolean).join(" · ");
    if (meta) actions.append(el("span", "meta", meta));
    if (!ctx.admin) actions.append(el("span", "meta", "An admin can install it."));
  } else if (e.state === "running") {
    btn("primary", "Try it", () => focusTry(section));
    btn("ghost", "Stop", () => mediaStop(e, section), e.instead ? "Stop it. The chat model stays off until you switch to it."
      : "Stop it: its memory goes back to the chat model.");
  } else if (starting) {
    btn("ghost", "Starting…").disabled = true;
    if (e.state === "starting") btn("ghost small", "Stop", () => mediaStop(e, section));
  } else {
    const other = sec.running && sec.running !== e.key ? mediaTitle(section, sec.running) : null;
    if (e.mode !== "instead") {
      const b = btn("primary", e.state === "failed" ? "Start again" : e.state === "paused" ? "Start now" : "Start",
        () => mediaStart(e, section),
        other ? `${other} stops first: one ${MEDIA_NOUN[section]} runs at a time.` : "Start it beside the chat model.");
      b.disabled = engineBusy || installing || removing;
    }
    if (e.mode === "instead" || (e.mode === "either" && e.room === false)) {
      const b = btn(e.mode === "instead" ? "primary" : "ghost small", "Run instead of the chat model…", () => mediaInstead(e, section),
        "Stop the chat model (and the voice) and run this in its place until you switch back.");
      b.disabled = engineBusy || installing || removing;
    }
    if (e.state === "failed" || e.state === "paused") btn("ghost small", "Keep it off", () => mediaStop(e, section));
  }
  if (ctx.admin && e.removable) {
    const r = btn("ghost small danger", removing ? "Removing…" : "Remove…", () => mediaRemove(e, section),
      "Take it off this box and free its disk space.");
    r.disabled = !!ctx.install || starting;
  }
  c.append(actions);
  return c;
}

/* A banner while a picture or video model runs instead of the chat model, with the way back (POST /api/swap, as a
   switch on the Models tab): on the Models tab and on both media tabs. */
function insteadBanner(box, st) {
  if (!box) return;
  const media = (st && st.media) || {};
  const names = Object.values(MEDIA_ROLE).map((r) => media[r]).filter((v) => v && v.instead).map((v) => v.title || v.key);
  box.hidden = !names.length;
  if (!names.length) { box.dataset.sig = ""; return; }
  // the chat model to go back to: the one last switched to, else the one this run stopped
  const models = st.models || {}, job = st.job;
  const back = models[st.desired] || (job && job.kind === "media" && models[job.source]) || null;
  const busy = !!(job && job.state === "running");
  const sig = JSON.stringify([names, back && back.key, busy]);
  if (box.dataset.sig === sig) return;     // unchanged: its button keeps the focus
  box.dataset.sig = sig;
  const what = names.join(" and ");
  const text = el("div");
  text.append(el("strong", "", `${what} ${names.length > 1 ? "are" : "is"} running instead of the chat model.`),
    back ? ` ${back.title} is off until you switch back.`
      : ` The chat model is off until you switch to one ${box.id === "models-instead" ? "below" : "on the Models tab"}.`);
  box.replaceChildren(text);
  if (back) {
    const b = el("button", "btn primary small", `Switch back to ${back.title}`);
    b.type = "button";
    b.disabled = busy;
    b.addEventListener("click", () => switchBack(back, what));
    box.append(b);
  }
}

async function switchBack(m, what) {
  const ok = await ask(`Switch back to ${m.title}?`,
    `${what} stops, then ${m.title} loads; that takes ${m.eta || "a few minutes"}. The model API answers again once it's ready.`,
    "Switch back");
  if (!ok) return;
  try {
    await api("/api/swap", { target: m.key });
    lastLogLen = -1;
    toast(`Switching back to ${m.title}…`);
    switchTab("models");
  } catch (e) { toast(e.message); }
}

/* ───────────── crash banners: the last boot's hard end, the low-memory guard's stop, a latched GPU ───────────── */
/* From /api/status (the Models tab) or /api/memory (the Memory tab): "last_crash", "guard_stop" and "critical"
   (crashlog.py, lowmem.py). `st` is the latest status, for the model to start again. */
const fmtHm = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

function crashBanners(box, info, st) {
  if (!box || !info) return;
  const crash = info.last_crash, guard = info.guard_stop, critical = info.critical || [];
  const admin = !!(me && me.role === "admin");
  const models = (st && st.models) || {};
  const active = st ? st.active || st.loading : null;
  const busy = !!(st && (st.busy || (st.job && st.job.state === "running")));
  const sig = JSON.stringify([crash && crash.boot_id, guard && guard.t, critical.map((f) => f.code), active, busy,
    Object.keys(models).length > 0]);
  box.hidden = !crash && !guard && !critical.length;
  if (box.dataset.sig === sig) return;     // unchanged: its buttons keep the focus
  box.dataset.sig = sig;
  box.replaceChildren();
  for (const f of critical) {
    const b = el("div", "media-banner crash");
    const text = el("div");
    text.append(el("strong", "", `${f.title}.`), ` ${f.detail} `, el("span", "crash-fix", f.fix));
    b.append(text);
    box.append(b);
  }
  const startBtn = (key, label, ack) => {
    const m = models[key];
    if (!m || !m.installed || active === key) return null;
    const btn = el("button", "btn ghost small", label);
    btn.type = "button";
    btn.disabled = busy;
    btn.addEventListener("click", () => startAfterCrash(m, ack));
    return btn;
  };
  const dismiss = (what) => {
    if (!admin) return null;
    const btn = el("button", "btn ghost small", "Dismiss");
    btn.type = "button";
    btn.addEventListener("click", async () => {
      try { await api("/api/diagnostics/ack", { what }); box.dataset.sig = ""; box.hidden = true; poll(); }
      catch (e) { toast(e.message); }
    });
    return btn;
  };
  if (crash) {
    const b = el("div", "media-banner crash");
    const title = crash.title || (models[crash.key] || {}).title || crash.key;
    const at = crash.t ? ` at ${fmtHm(crash.t)}` : "";
    const facts = [gibOf(crash.available_gib) != null ? `${fmtGib(crash.available_gib)} GiB available` : "",
      crash.temp_c != null ? `hottest ${Math.round(crash.temp_c)} °C` : ""].filter(Boolean).join(", ");
    const text = el("div");
    text.append(el("strong", "", `The box went down${at}${title ? ` while ${title} was serving` : ""}`),
      facts ? ` — ${facts} at the last sample.` : ".",
      el("span", "crash-fix", ` Kernel log: ${crash.kernel || "nothing"}.` +
        (crash.autostart_blocked ? " It wasn't started again by itself." : "")));
    const acts = el("span", "row wrap crash-acts");
    if (admin) {
      const a = el("a", "btn primary small", "Export crash log");
      a.href = "/api/diagnostics/export?hours=6";
      a.addEventListener("click", (ev) => { ev.preventDefault(); exportCrashLog(6, null); });
      acts.append(a);
    }
    for (const x of [crash.key ? startBtn(crash.key, "Start it anyway", "crash") : null, dismiss("crash")]) if (x) acts.append(x);
    b.append(text, acts);
    box.append(b);
  }
  if (guard) {
    const b = el("div", "media-banner crash");
    const text = el("div");
    text.append(el("strong", "", `${guard.text || "Spark Swapper stopped the model"}${guard.t ? ` (${fmtHm(guard.t)})` : ""}.`),
      ` Memory was about to run out — ${guard.reason || "below the low-memory guard's floor"} — so the low-memory guard ` +
      "stopped the model before it could take the box down. It isn't started again by itself.");
    const acts = el("span", "row wrap crash-acts");
    for (const x of [guard.key ? startBtn(guard.key, "Start it again", "guard") : null, dismiss("guard")]) if (x) acts.append(x);
    b.append(text, acts);
    box.append(b);
  }
}

async function startAfterCrash(m, ack) {
  const ok = await ask(`Start ${m.title}?`,
    ack === "guard" ? "It used up the box's memory last time. Serve a smaller window, or stop what runs beside it, if it happens again."
      : "The box went down while it served. If the memory or the heat was the cause it can happen again; export the crash log first if you haven't.",
    "Start it");
  if (!ok) return;
  try {
    await api("/api/swap", { target: m.key });
    if (me && me.role === "admin") { try { await api("/api/diagnostics/ack", { what: ack }); } catch (_) { /* the banner stays */ } }
    lastLogLen = -1;
    toast(`Starting ${m.title}…`);
    switchTab("models");
  } catch (e) { toast(e.message); }
}

// A POST from a card: the answer, or null after the error was said on the tab
async function mediaAct(section, path, body, e) {
  try {
    const r = await api(path, body);
    mediaNote(section, "");
    mediaLoadNote[section] = false;
    return r;
  } catch (err) {
    if (err.status === 401) { boot(); return null; }
    mediaFailed(section, err, e);
    return null;
  }
}

/* A refused request, said on the tab, with the way out it names: run it instead of the chat model when there's no
   room beside it, or the tab where what it's missing is set up. */
function mediaFailed(section, err, e) {
  const d = err.data || {};
  const extra = [];
  if (d.reason === "no_room" && Array.isArray(d.offload) && d.offload.length && e) {
    // the other tabs' models whose unloading makes room: one click unloads them and starts this one
    const b = el("button", "btn small", `Unload ${d.offload.map((o) => o.title).join(" and ")} and start`);
    b.type = "button";
    b.addEventListener("click", () => mediaStart(e, section, true));
    extra.push(" ", b);
  }
  if (d.reason === "no_room" && d.instead && e && e.mode !== "beside") {
    const b = el("button", "btn ghost small", "Run it instead of the chat model…");
    b.type = "button";
    b.addEventListener("click", () => mediaInstead(e, section));
    extra.push(" ", b);
  }
  const goto = d.reason === "hf_token" ? ["settings", "Settings"] : d.reason === "not_installed" && /Provisioning tab/.test(err.message)
    ? ["provision", "Provisioning"] : null;
  if (goto && me && me.role === "admin") {
    const a = el("a", "", `Open the ${goto[1]} tab`);
    a.href = `#${goto[0]}`;
    a.dataset.goto = goto[0];
    extra.push(" ", a);
  }
  mediaNote(section, err.message, true, extra);
  const n = $(`${MEDIA_TAB_OF[section]}-note`), at = n.getBoundingClientRect();
  if (at.top < 0 || at.bottom > innerHeight) n.scrollIntoView({ block: "center", behavior: "smooth" });   // the card was further down
}

async function mediaStart(e, section, makeRoom) {
  const body = { section, key: e.key };
  if (makeRoom) body.make_room = true;
  const r = await mediaAct(section, "/api/media/start", body, e);
  if (r) toast(`${makeRoom ? "Unloaded what was in the way. " : ""}Starting ${e.title}… it's ready in a minute or more.`);
  loadMedia();
}

async function mediaStop(e, section) {
  const instead = e.instead;
  const r = await mediaAct(section, "/api/media/stop", { section }, e);
  if (r) toast(instead ? `Stopped ${e.title}. The chat model stays off until you switch to it on the Models tab.`
    : `Stopped ${e.title}: its memory is free again.`);
  loadMedia();
}

async function mediaInstead(e, section) {
  const cur = status && status.active && status.models[status.active];
  const ok = await ask(`Run ${e.title} instead of the chat model?`,
    `${cur ? `${cur.title} stops` : "The chat model stays off"}, and so do the voice NIM and the other picture or video ` +
    `model, until you switch back (on the Models tab, or with the button this tab shows then). ${e.title} needs about ` +
    `${e.need_gib} GiB, and it's ready in a minute or more. Vision and the model API can't chat meanwhile.`,
    "Run it instead");
  if (!ok) return;
  const r = await mediaAct(section, "/api/media/instead", { section, key: e.key }, e);
  if (r) {
    mediaLogLen.set(`media-run:${section}`, -1);
    toast(`Making room for ${e.title}…`);
  }
  loadMedia();
}

async function mediaInstall(e, section) {
  const lic = e.license || {};
  const i = e.install || {};
  const what = `${sentence(i.time) || "It downloads the model and sets it up."}${i.size_gb ? ` It needs about ${i.size_gb} GB of free disk.` : ""} ` +
    "It runs on the box by itself; you can close this page.";
  const ok = lic.ack ? await licenseDialog(e, what)
    : await ask(`Install ${e.title}?`, `${what}${lic.name ? ` Its license: ${lic.name}.` : ""}${lic.notice ? ` ${lic.notice}` : ""}`, "Install");
  if (!ok) return;
  // the license is accepted with every install (the dialog asked when the model wants it accepted)
  const r = await mediaAct(section, "/api/media/install", { section, key: e.key, accept_license: true }, e);
  if (r) {
    mediaLogLen.set(`media-job:${section}`, -1);
    toast(`Installing ${e.title}…`);
  }
  loadMedia();
}

async function mediaRemove(e, section) {
  const ok = await ask(`Remove ${e.title}?`,
    `${e.kind === "docker" ? "Its container, its image and its downloaded files are" : "Its downloaded files are"} deleted` +
    `${e.size_gb ? ` (about ${e.size_gb} GB)` : ""}, except what another model still uses.` +
    `${e.state === "running" || e.state === "starting" ? " It's stopped first." : ""} You can install it again later.`, "Remove");
  if (!ok) return;
  const r = await mediaAct(section, "/api/media/remove", { section, key: e.key }, e);
  if (r) {
    mediaLogLen.set(`media-job:${section}`, -1);
    toast(`Removing ${e.title}…`);
  }
  loadMedia();
}

/* The license dialog, for a model whose license has to be accepted before it's installed: its name and link, what
   it says, and a box to tick. */
function licenseDialog(e, what) {
  const lic = e.license || {};
  $("ml-title").textContent = `Install ${e.title}?`;
  const name = $("ml-name");
  name.replaceChildren(`${e.title} comes under its own license, which you accept for this box before it's installed: `);
  if (lic.url) {
    const a = el("a", "", `${lic.name || "its license"} ↗`);
    a.href = lic.url; a.target = "_blank"; a.rel = "noopener noreferrer";
    name.append(a, ".");
  } else name.append(`${lic.name || "its license"}.`);
  $("ml-notice").hidden = !lic.notice;
  $("ml-notice").textContent = lic.notice || "";
  $("ml-before").hidden = !lic.accepted;
  $("ml-before").textContent = lic.accepted
    ? `${lic.accepted_by || "An admin"} accepted it${lic.accepted_at ? ` on ${fmtIsoDay(lic.accepted_at)}` : ""}; it's accepted again with this install.` : "";
  $("ml-what").textContent = what;
  $("ml-accept-text").textContent = `I have read the ${lic.name || "license"} and accept it for this box.`;
  $("ml-accept").checked = false;
  $("ml-ok").disabled = true;
  return showDialog($("media-license"));
}

$("ml-accept").addEventListener("change", (ev) => { $("ml-ok").disabled = !ev.target.checked; });

for (const tab of Object.keys(MEDIA_TABS)) {
  $(`${tab}-run-cancel`).addEventListener("click", async () => {
    const job = status && status.job;
    if (!job || job.state !== "running" || job.kind !== "media") return;
    const back = job.source && status.models[job.source] ? status.models[job.source].title : null;
    const ok = await ask(`Stop starting ${mediaJobName(job.target)}?`,
      "It stops at the next safe point (while it waits for memory or for the model to load); a step that is running, " +
      `such as stopping a model, finishes first.${back ? ` Then ${back} is brought back.` : ""}`, "Stop it");
    if (!ok) return;
    try { await api("/api/swap/cancel", {}); toast("Cancelling…"); } catch (e) { toast(e.message); }
    loadMedia();
  });
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && !$("dash").hidden && MEDIA_TABS[activeTab]) loadMedia();
});

/* ── Try it: a picture or a video from the model running on the tab ── */

function renderTry(section) {
  const box = $(`${MEDIA_TAB_OF[section]}-try`);
  const e = mediaData[section].entries.find((x) => x.state === "running");
  const t = mediaTry[section];
  box.hidden = !e;
  if (!e) { t.key = null; return; }
  if (t.key !== e.key || !box.childNodes.length) {   // drawn once for each model: the form keeps what was typed
    t.key = e.key;
    box.replaceChildren(...(section === "images" ? tryImages(e, t) : section === "music" ? tryMusic(e, t) : section === "threed" ? tryThreeD(e, t) : tryVideo(e, t)));
  }
  if (section !== "images" && t.job && !t.timer && !t.asking) followVideo(t);   // back on the tab while one is made
}

function focusTry(section) {
  const box = $(`${MEDIA_TAB_OF[section]}-try`);
  box.scrollIntoView({ behavior: "smooth", block: "start" });
  const p = box.querySelector("textarea");
  if (p) p.focus({ preventScroll: true });
}

// The form's parts: a labelled field, and a number field
function tryField(label, input, cls) {
  const l = el("label", cls || "", label);
  l.append(input);
  return l;
}
function numberInput(min, max, step, value, placeholder) {
  const n = el("input");
  n.type = "number"; n.min = String(min); n.max = String(max); n.step = String(step);
  n.inputMode = Number.isInteger(step) ? "numeric" : "decimal";
  if (value != null && value !== "") n.value = String(value);
  if (placeholder) n.placeholder = placeholder;
  return n;
}
function tryHead(e, text) {
  const head = el("div", "panel-head");
  head.append(el("h2", "", `Try ${e.title}`), el("span", "muted small", text));
  return head;
}

function tryImages(e, t) {
  const d = e.defaults || {}, usual = gibOf((e.perf || {}).seconds);
  const form = el("form", "try-form");
  const prompt = el("textarea");
  prompt.rows = 3; prompt.maxLength = 4000; prompt.required = true;
  prompt.placeholder = "A lighthouse on a cliff at dusk, in oil paint";
  const size = el("select");
  for (const s of e.sizes && e.sizes.length ? e.sizes : [d.size || "1024x1024"]) {
    const o = el("option", "", sizeText(s).replace("×", " × "));
    o.value = s;
    o.selected = s === d.size;
    size.append(o);
  }
  const steps = numberInput(1, 200, 1, d.steps, d.steps ? "" : "auto");
  if (!d.steps) steps.title = "Left empty, the model keeps its own number of steps.";
  const seed = numberInput(0, 4294967295, 1, "", "random");
  const go = el("button", "btn primary", "Make the picture");
  go.type = "submit";
  const row = el("div", "try-row");
  row.append(tryField("Size", size), tryField("Steps", steps), tryField("Seed", seed), go);
  form.append(tryField("What should it show?", prompt, "try-prompt"), row);
  const msg = el("p", "try-msg muted small");
  msg.setAttribute("role", "status");
  const out = el("div", "try-out");
  const hist = el("div", "try-hist");
  hist.setAttribute("role", "group");
  hist.setAttribute("aria-label", "Pictures made this visit");

  const show = () => {
    const r = t.results[t.shown];
    out.replaceChildren();
    if (r) {
      const fig = el("figure", "try-pic");
      const img = el("img");
      img.src = r.image;
      img.alt = r.prompt;
      const [w, hgt] = String(r.size || "").split("x").map(Number);
      if (w && hgt) { img.width = w; img.height = hgt; }   // keeps its shape while it scales down
      const cap = el("figcaption");
      cap.append(el("span", "", `${r.title} · ${r.seconds} s · seed ${r.seed} · ${sizeText(r.size)}`));
      const a = el("a", "btn ghost small", "Download");
      a.href = r.image;
      a.download = `picture-${r.seed}.${(/^data:image\/(png|jpeg|webp)/.exec(r.image) || [, "png"])[1].replace("jpeg", "jpg")}`;
      const again = el("button", "btn ghost small", "Use its seed");
      again.type = "button";
      again.title = "Make it again with this seed (the same prompt and seed give the same picture).";
      again.addEventListener("click", () => { seed.value = String(r.seed); if (!prompt.value) prompt.value = r.prompt; seed.focus(); });
      cap.append(a, again);
      fig.append(img, cap);
      out.append(fig);
    }
    hist.hidden = t.results.length < 2;
    hist.replaceChildren(...t.results.map((x, n) => {
      const b = el("button", n === t.shown ? "on" : "");
      b.type = "button";
      b.setAttribute("aria-label", `Show the picture of: ${x.prompt}`);
      b.setAttribute("aria-pressed", n === t.shown ? "true" : "false");
      const im = el("img");
      im.src = x.image;
      im.alt = "";
      b.append(im);
      b.addEventListener("click", () => { t.shown = n; show(); });
      return b;
    }));
  };

  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const text = prompt.value.trim();
    if (t.busy || !text) { prompt.focus(); return; }
    const body = { section: "images", prompt: text, size: size.value };
    if (steps.value) body.steps = +steps.value;
    if (seed.value !== "") body.seed = +seed.value;
    t.busy = true;
    go.disabled = true;
    const t0 = Date.now();
    const tick = () => {
      msg.className = "try-msg muted small";
      msg.textContent = `Making it… ${fmtDur((Date.now() - t0) / 1000)}${usual ? ` (it usually takes about ${fmtAbout(usual)})` : ""}`;
    };
    tick();
    const timer = setInterval(tick, 1000);
    try {
      const r = await api("/api/media/generate", body);
      t.results.unshift({ ...r, prompt: text, title: e.title });
      t.results.length = Math.min(t.results.length, 8);
      t.shown = 0;
      msg.textContent = "";
      show();
    } catch (err) {
      if (err.status === 401) { clearInterval(timer); t.busy = false; boot(); return; }
      msg.className = "try-msg note slim bad";
      msg.textContent = err.message;
    } finally {
      clearInterval(timer);
      t.busy = false;
      go.disabled = false;
    }
  });
  show();
  return [tryHead(e, "Pictures made here stay in this page until you leave it."), form, msg, out, hist];
}

// A picture chosen to start a video from, as the data URL /api/media/generate takes (24 MB at most as sent)
function readPicture(file) {
  return new Promise((resolve, reject) => {
    if (!["image/png", "image/jpeg", "image/webp"].includes(file.type)) {
      reject(new Error("Use a PNG, JPEG or WebP picture."));
      return;
    }
    if (file.size > 17.5 * 2 ** 20) { reject(new Error("That picture is too big: about 18 MB at most.")); return; }
    const r = new FileReader();
    r.onload = () => resolve(String(r.result));
    r.onerror = () => reject(new Error("Couldn't read that picture."));
    r.readAsDataURL(file);
  });
}

function tryVideo(e, t) {
  const d = e.defaults || {};
  const form = el("form", "try-form");
  const prompt = el("textarea");
  prompt.rows = 3; prompt.maxLength = 4000; prompt.required = true;
  prompt.placeholder = "A red kite flying over a windy beach, slow camera pan";
  const secs = numberInput(0.5, 60, 0.1, d.seconds, "5");
  const row = el("div", "try-row");
  row.append(tryField("Seconds", secs));
  let pic = null;
  if ((e.tasks || []).includes("image-to-video")) {
    pic = el("input");
    pic.type = "file";
    pic.accept = "image/png,image/jpeg,image/webp";
    row.append(tryField("Start from a picture (optional)", pic, "try-file"));
  }
  const go = el("button", "btn primary", "Make the video");
  go.type = "submit";
  go.disabled = !!t.job;
  row.append(go);
  form.append(tryField("What should it show?", prompt, "try-prompt"), row);
  const msg = el("p", "try-msg muted small");
  msg.setAttribute("role", "status");
  const prog = el("div", "vprog");
  prog.setAttribute("role", "progressbar");
  prog.setAttribute("aria-label", "The video being made");
  prog.setAttribute("aria-valuemin", "0");
  prog.setAttribute("aria-valuemax", "100");
  prog.append(el("i"));
  prog.hidden = true;
  const out = el("div", "try-out");
  const hist = el("div", "try-hist list");
  hist.setAttribute("role", "group");
  hist.setAttribute("aria-label", "Videos made this visit");
  const usual = gibOf((e.perf || {}).seconds);

  t.ui = {
    progress(j) {
      const pct = typeof j.progress === "number" ? Math.max(0, Math.min(100, j.progress)) : null;
      prog.hidden = false;
      prog.classList.toggle("indet", pct == null);
      prog.firstChild.style.width = pct == null ? "" : `${pct}%`;
      if (pct == null) prog.removeAttribute("aria-valuenow"); else prog.setAttribute("aria-valuenow", String(pct));
      msg.className = "try-msg muted small";
      msg.textContent = `${j.state === "queued" ? "Waiting for the video server" : "Making it"}${j.stage ? ` (${j.stage})` : ""}` +
        `${pct != null ? `: ${pct}%` : "…"} · ${fmtDur((Date.now() - t.job.started) / 1000)}` +
        `${usual ? ` (it usually takes about ${fmtAbout(usual)})` : ""}`;
    },
    fail(text) {
      prog.hidden = true;
      go.disabled = false;
      msg.className = "try-msg note slim bad";
      msg.textContent = text;
    },
    show() {
      prog.hidden = true;
      go.disabled = !!t.job;
      msg.textContent = "";
      const r = t.results[t.shown];
      out.replaceChildren();
      if (r) {
        const fig = el("figure", "try-pic try-video");
        const v = el("video");
        v.controls = true;
        v.preload = "metadata";
        v.src = r.content;
        v.setAttribute("aria-label", `Video of: ${r.prompt}`);
        const cap = el("figcaption");
        cap.append(el("span", "", `${r.title} · ${r.seconds} s of video · ${sizeText(r.size)} · seed ${r.seed}`));
        const a = el("a", "btn ghost small", "Download");
        a.href = r.content;
        a.download = `video-${r.id}.${(r.mime || "").includes("webm") ? "webm" : "mp4"}`;
        cap.append(a);
        fig.append(v, cap);
        out.append(fig);
      }
      hist.hidden = t.results.length < 2;
      hist.replaceChildren(...t.results.map((x, n) => {
        const b = el("button", `btn ghost small${n === t.shown ? " on" : ""}`, `${x.prompt.slice(0, 48)}${x.prompt.length > 48 ? "…" : ""} (${x.seconds} s)`);
        b.type = "button";
        b.setAttribute("aria-pressed", n === t.shown ? "true" : "false");
        b.addEventListener("click", () => { t.shown = n; t.ui.show(); });
        return b;
      }));
    },
  };

  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const text = prompt.value.trim();
    if (t.busy || t.job || !text) { prompt.focus(); return; }
    const body = { section: "videos", prompt: text };
    if (secs.value) body.seconds = +secs.value;
    t.busy = true;
    go.disabled = true;
    try {
      if (pic && pic.files && pic.files[0]) body.image = await readPicture(pic.files[0]);
      const r = await api("/api/media/generate", body);
      t.job = { id: r.id, started: Date.now(), title: e.title };
      t.ui.progress({ state: "queued", progress: null });
      followVideo(t);
    } catch (err) {
      if (err.status === 401) { t.busy = false; boot(); return; }
      t.ui.fail(err.message);
    } finally {
      t.busy = false;
      go.disabled = !!t.job;
    }
  });
  t.ui.show();
  if (t.job) t.ui.progress({ state: "running", progress: null });
  return [tryHead(e, "Videos are made on the box; the newest 20 are kept there."), form, msg, prog, out, hist];
}

/* The Music tab's Try it: a style, lyrics for a model that sings, and a length; the song is a job like a video. */
function tryMusic(e, t) {
  const d = e.defaults || {};
  const top = gibOf(e.max_seconds) || 600;
  const form = el("form", "try-form");
  const prompt = el("textarea");
  prompt.rows = 2; prompt.maxLength = 4000;
  prompt.placeholder = e.vocals ? "Warm indie pop, female vocals, jangly guitars, 110 BPM" : "Lo-fi hip hop beat, dusty drums, mellow piano";
  const lyrics = el("textarea");
  lyrics.rows = 6; lyrics.maxLength = 12000;
  lyrics.placeholder = "[Verse]\nCity lights are humming low\n\n[Chorus]\nWe keep on moving on";
  const secs = numberInput(1, top, 1, d.seconds, String(Math.min(30, top)));
  const seed = numberInput(0, 2147483647, 1, "", "random");
  const row = el("div", "try-row");
  row.append(tryField(`Seconds (up to ${top})`, secs), tryField("Seed", seed));
  const go = el("button", "btn primary", e.vocals ? "Make the song" : "Make the music");
  go.type = "submit";
  go.disabled = !!t.job;
  row.append(go);
  form.append(tryField("What should it sound like?", prompt, "try-prompt"));
  if (e.vocals) form.append(tryField("Lyrics (optional: none for an instrumental)", lyrics, "try-prompt"));
  form.append(row);
  const msg = el("p", "try-msg muted small");
  msg.setAttribute("role", "status");
  const prog = el("div", "vprog indet");
  prog.setAttribute("role", "progressbar");
  prog.setAttribute("aria-label", "The music being made");
  prog.append(el("i"));
  prog.hidden = true;
  const out = el("div", "try-out");
  const hist = el("div", "try-hist list");
  hist.setAttribute("role", "group");
  hist.setAttribute("aria-label", "Songs made this visit");
  const usual = gibOf((e.perf || {}).seconds);
  t.ui = {
    progress(j) {
      prog.hidden = false;
      msg.className = "try-msg muted small";
      msg.textContent = `${j.state === "queued" ? "Waiting for the music server" : "Making it"}… · ` +
        `${fmtDur((Date.now() - t.job.started) / 1000)}${usual ? ` (about ${fmtAbout(usual)} ${(e.perf || {}).at ? `for ${e.perf.at}` : ""})` : ""}`;
    },
    fail(text) {
      prog.hidden = true;
      go.disabled = false;
      msg.className = "try-msg note slim bad";
      msg.textContent = text;
    },
    show() {
      prog.hidden = true;
      go.disabled = !!t.job;
      msg.textContent = "";
      const r = t.results[t.shown];
      out.replaceChildren();
      if (r) {
        const fig = el("figure", "try-pic try-audio");
        const a = el("audio");
        a.controls = true;
        a.preload = "metadata";
        a.src = r.content;
        a.setAttribute("aria-label", `Music for: ${r.prompt || "the lyrics"}`);
        const cap = el("figcaption");
        cap.append(el("span", "", `${r.title} · ${r.seconds} s · seed ${r.seed}`));
        const dl = el("a", "btn ghost small", "Download");
        dl.href = r.content;
        dl.download = `song-${r.id}.${(r.mime || "").includes("mpeg") ? "mp3" : (r.mime || "").includes("flac") ? "flac" : "wav"}`;
        cap.append(dl);
        fig.append(a, cap);
        if (r.lyrics) fig.append(el("pre", "try-lyrics", r.lyrics));
        out.append(fig);
      }
      hist.hidden = t.results.length < 2;
      hist.replaceChildren(...t.results.map((x, n) => {
        const label = (x.prompt || x.lyrics || "song").slice(0, 48);
        const b = el("button", `btn ghost small${n === t.shown ? " on" : ""}`, `${label} (${x.seconds} s)`);
        b.type = "button";
        b.setAttribute("aria-pressed", n === t.shown ? "true" : "false");
        b.addEventListener("click", () => { t.shown = n; t.ui.show(); });
        return b;
      }));
    },
  };
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const text = prompt.value.trim(), words = e.vocals ? lyrics.value.trim() : "";
    if (t.busy || t.job || (!text && !words)) { prompt.focus(); return; }
    const body = { section: "music", prompt: text };
    if (words) body.lyrics = words;
    if (secs.value) body.seconds = +secs.value;
    if (seed.value) body.seed = +seed.value;
    t.busy = true;
    go.disabled = true;
    try {
      const r = await api("/api/media/generate", body);
      t.job = { id: r.id, started: Date.now(), title: e.title };
      t.ui.progress({ state: "queued" });
      followVideo(t);
    } catch (err) {
      if (err.status === 401) { t.busy = false; boot(); return; }
      t.ui.fail(err.message);
    } finally {
      t.busy = false;
      go.disabled = !!t.job;
    }
  });
  t.ui.show();
  if (t.job) t.ui.progress({ state: "running" });
  return [tryHead(e, "Songs are made on the box; the newest 20 are kept there."), form, msg, prog, out, hist];
}

/* The 3D tab's Try it: words or one to four pictures (scaled to the card's ≤512×512, sides a multiple of 32, on white),
   the form (parts or flat) and a size hint; the GLB is shown turning on a canvas and can be downloaded. */
function tryThreeD(e, t) {
  const form = el("form", "try-form");
  const prompt = el("textarea");
  prompt.rows = 2; prompt.maxLength = 4000;
  prompt.placeholder = "A wooden step stool with two steps and rounded edges";
  const pics = el("input");
  pics.type = "file"; pics.accept = "image/png,image/jpeg,image/webp"; pics.multiple = true;
  const shape = el("select");
  for (const [v, l] of [["parts", "In parts"], ["flat", "One piece"]]) { const o = el("option", "", l); o.value = v; shape.append(o); }
  const size = numberInput(1, 100000, 1, "", "auto");
  const row = el("div", "try-row");
  row.append(tryField("Pictures instead of words (1–4 views)", pics, "try-file"), tryField("Model", shape),
    tryField("Largest side, mm", size));
  const go = el("button", "btn primary", "Make the 3D model");
  go.type = "submit"; go.disabled = !!t.job;
  row.append(go);
  form.append(tryField("Describe the object", prompt, "try-prompt"), row);
  const msg = el("p", "try-msg muted small");
  msg.setAttribute("role", "status");
  const prog = el("div", "vprog indet");
  prog.setAttribute("role", "progressbar");
  prog.setAttribute("aria-label", "The 3D model being made");
  prog.append(el("i"));
  prog.hidden = true;
  const out = el("div", "try-out");
  const hist = el("div", "try-hist list");
  hist.setAttribute("aria-label", "3D models made this visit");
  t.ui = {
    progress(j) {
      prog.hidden = false;
      msg.className = "try-msg muted small";
      msg.textContent = `${j.state === "queued" ? "Waiting for the 3D server" : (j.stage || "Making it")}… · ` +
        `${fmtDur((Date.now() - t.job.started) / 1000)}${j.attempts > 1 ? ` · try ${j.attempts}` : ""}`;
    },
    fail(text) {
      prog.hidden = true; go.disabled = false;
      msg.className = "try-msg note slim bad"; msg.textContent = text;
    },
    show() {
      prog.hidden = true; go.disabled = !!t.job; msg.textContent = "";
      const r = t.results[t.shown];
      out.replaceChildren();
      if (r) {
        const fig = el("figure", "try-pic try-3d");
        const view = el("canvas", "glb-view");
        view.width = 720; view.height = 480;
        view.setAttribute("role", "img");
        view.setAttribute("aria-label", `3D model of: ${r.prompt || "the pictures"} (drag to turn it)`);
        fig.append(view);
        glbView(view, r.content);
        const cap = el("figcaption");
        cap.append(el("span", "", `${r.title} · ${r.form === "flat" ? "one piece" : "in parts"}${r.seconds ? ` · ${fmtAbout(r.seconds)}` : ""}`));
        const dl = el("a", "btn ghost small", "Download GLB");
        dl.href = r.content; dl.download = `model-${r.id}.glb`;
        cap.append(dl);
        fig.append(cap);
        if (r.program) {
          const d = el("details");
          d.append(el("summary", "", "The Sand3D program it wrote"), el("pre", "log", r.program));
          fig.append(d);
        }
        out.append(fig);
      }
      hist.hidden = t.results.length < 2;
      hist.replaceChildren(...t.results.map((x, n) => {
        const b = el("button", `btn ghost small${n === t.shown ? " on" : ""}`, (x.prompt || "from pictures").slice(0, 48));
        b.type = "button";
        b.addEventListener("click", () => { t.shown = n; t.ui.show(); });
        return b;
      }));
    },
  };
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const files = [...(pics.files || [])];
    const text = prompt.value.trim();
    if (t.busy || t.job) return;
    if (files.length > (e.max_images || 4)) { t.ui.fail(`Give ${e.max_images || 4} pictures at most.`); return; }
    if (files.length && text) { t.ui.fail("Dust works from words or from pictures, not both: clear one of them."); return; }
    if (!files.length && !text) { prompt.focus(); return; }
    const body = { section: "threed", form: shape.value };
    if (size.value) body.largest_dimension = +size.value;
    t.busy = true; go.disabled = true;
    try {
      if (files.length) body.images = await Promise.all(files.map(dustPicture));
      else body.prompt = text;
      const r = await api("/api/media/generate", body);
      t.job = { id: r.id, started: Date.now(), title: e.title };
      t.ui.progress({ state: "queued" });
      followVideo(t);
    } catch (err) {
      if (err.status === 401) { t.busy = false; boot(); return; }
      t.ui.fail(err.message);
    } finally {
      t.busy = false; go.disabled = !!t.job;
    }
  });
  t.ui.show();
  if (t.job) t.ui.progress({ state: "running" });
  return [tryHead(e, "Models are built on the box; the newest 20 are kept there."), form, msg, prog, out, hist];
}

// A picture as Dust's card prepares it: flattened onto white, at most 512×512, each side a multiple of 32 (PNG data URL)
async function dustPicture(file) {
  const url = URL.createObjectURL(file);
  try {
    const img = await new Promise((ok, bad) => { const i = new Image(); i.onload = () => ok(i); i.onerror = bad; i.src = url; });
    const scale = Math.min(1, Math.sqrt((512 * 512) / (img.width * img.height)));
    const w = Math.max(32, Math.floor((img.width * scale) / 32) * 32), h = Math.max(32, Math.floor((img.height * scale) / 32) * 32);
    const c = document.createElement("canvas");
    c.width = w; c.height = h;
    const g = c.getContext("2d");
    g.fillStyle = "#fff"; g.fillRect(0, 0, w, h);
    g.drawImage(img, 0, 0, w, h);
    return c.toDataURL("image/png");
  } finally { URL.revokeObjectURL(url); }
}

/* A small GLB viewer: the scene's meshes (positions, indices, node transforms, base colours) drawn as shaded triangles
   on a 2D canvas, turning slowly; drag to turn it. No WebGL or library: enough to see what was made. */
async function glbView(canvas, src) {
  const g = canvas.getContext("2d");
  let tris;
  try { tris = glbTriangles(await (await fetch(src, { credentials: "same-origin" })).arrayBuffer()); }
  catch (err) { g.fillStyle = "#888"; g.fillText(`Can't show this GLB: ${err.message}`, 12, 24); return; }
  if (!tris.length) return;
  let lo = [Infinity, Infinity, Infinity], hi = [-Infinity, -Infinity, -Infinity];
  for (const t of tris) for (const p of t.p) for (let k = 0; k < 3; k++) { lo[k] = Math.min(lo[k], p[k]); hi[k] = Math.max(hi[k], p[k]); }
  // scaled by the bounding box's diagonal, so the model stays in the frame however it turns
  const mid = lo.map((v, k) => (v + hi[k]) / 2), span = Math.hypot(...hi.map((v, k) => v - lo[k])) || 1;
  let yaw = 0.6, pitch = -0.35, drag = null, last = performance.now();
  canvas.addEventListener("pointerdown", (ev) => { drag = [ev.clientX, ev.clientY, yaw, pitch]; canvas.setPointerCapture(ev.pointerId); });
  canvas.addEventListener("pointermove", (ev) => { if (drag) { yaw = drag[2] + (ev.clientX - drag[0]) / 120; pitch = Math.max(-1.5, Math.min(1.5, drag[3] + (ev.clientY - drag[1]) / 120)); } });
  canvas.addEventListener("pointerup", () => { drag = null; });
  const light = [0.4, 0.7, 0.6];
  function frame(now) {
    if (!canvas.isConnected) return;
    if (!canvas.offsetParent || document.hidden) {   // its tab isn't shown: look again in a while, draw nothing
      last = now;
      setTimeout(() => requestAnimationFrame(frame), 500);
      return;
    }
    if (!drag) yaw += (now - last) / 4000;
    last = now;
    const cy = Math.cos(yaw), sy = Math.sin(yaw), cp = Math.cos(pitch), sp = Math.sin(pitch);
    const W = canvas.width, H = canvas.height, s = Math.min(W, H) * 0.9 / span;
    const rot = (p) => {
      const x = p[0] - mid[0], y = p[1] - mid[1], z = p[2] - mid[2];
      const x1 = cy * x + sy * z, z1 = -sy * x + cy * z;
      return [x1, cp * y - sp * z1, sp * y + cp * z1];
    };
    const drawn = [];
    for (const t of tris) {
      const a = rot(t.p[0]), b = rot(t.p[1]), c = rot(t.p[2]);
      const ux = b[0] - a[0], uy = b[1] - a[1], uz = b[2] - a[2], vx = c[0] - a[0], vy = c[1] - a[1], vz = c[2] - a[2];
      const nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
      const nl = Math.hypot(nx, ny, nz) || 1;
      const shade = 0.35 + 0.65 * Math.abs((nx * light[0] + ny * light[1] + nz * light[2]) / nl);
      drawn.push([(a[2] + b[2] + c[2]) / 3, a, b, c, t.c, shade]);
    }
    drawn.sort((p, q) => p[0] - q[0]);
    g.clearRect(0, 0, W, H);
    for (const [, a, b, c, col, sh] of drawn) {
      g.beginPath();
      g.moveTo(W / 2 + a[0] * s, H / 2 - a[1] * s); g.lineTo(W / 2 + b[0] * s, H / 2 - b[1] * s); g.lineTo(W / 2 + c[0] * s, H / 2 - c[1] * s);
      g.closePath();
      g.fillStyle = `rgb(${Math.round(col[0] * 255 * sh)},${Math.round(col[1] * 255 * sh)},${Math.round(col[2] * 255 * sh)})`;
      g.fill();
    }
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
}

// The triangles of a GLB's default scene, in world space: [{p: [[x,y,z]×3], c: [r,g,b]}] (at most 60,000)
function glbTriangles(buf) {
  const dv = new DataView(buf);
  if (dv.getUint32(0, true) !== 0x46546c67) throw new Error("not a GLB");
  let off = 12, json = null, bin = null;
  while (off < buf.byteLength) {
    const len = dv.getUint32(off, true), type = dv.getUint32(off + 4, true);
    if (type === 0x4e4f534a) json = JSON.parse(new TextDecoder().decode(new Uint8Array(buf, off + 8, len)));
    else if (type === 0x004e4942) bin = off + 8;
    off += 8 + len;
  }
  if (!json || bin == null) throw new Error("no JSON or binary chunk");
  const read = (ai) => {
    const a = json.accessors[ai], v = json.bufferViews[a.bufferView];
    const n = { SCALAR: 1, VEC2: 2, VEC3: 3, VEC4: 4 }[a.type];
    const size = { 5120: 1, 5121: 1, 5122: 2, 5123: 2, 5125: 4, 5126: 4 }[a.componentType];
    const stride = v.byteStride || n * size, base = bin + (v.byteOffset || 0) + (a.byteOffset || 0), out = [];
    const get = { 5121: "getUint8", 5123: "getUint16", 5125: "getUint32", 5126: "getFloat32", 5120: "getInt8", 5122: "getInt16" }[a.componentType];
    for (let i = 0; i < a.count; i++) {
      const row = [];
      for (let k = 0; k < n; k++) row.push(dv[get](base + i * stride + k * size, true));
      out.push(n === 1 ? row[0] : row);
    }
    return out;
  };
  const mul = (A, B) => { const C = new Array(16).fill(0); for (let r = 0; r < 4; r++) for (let c = 0; c < 4; c++) for (let k = 0; k < 4; k++) C[c * 4 + r] += A[k * 4 + r] * B[c * 4 + k]; return C; };
  const trs = (nd) => {
    if (nd.matrix) return nd.matrix;
    const [x, y, z, w] = nd.rotation || [0, 0, 0, 1], [sx, sy, sz] = nd.scale || [1, 1, 1], [tx, ty, tz] = nd.translation || [0, 0, 0];
    return [(1 - 2 * (y * y + z * z)) * sx, 2 * (x * y + z * w) * sx, 2 * (x * z - y * w) * sx, 0,
      2 * (x * y - z * w) * sy, (1 - 2 * (x * x + z * z)) * sy, 2 * (y * z + x * w) * sy, 0,
      2 * (x * z + y * w) * sz, 2 * (y * z - x * w) * sz, (1 - 2 * (x * x + y * y)) * sz, 0, tx, ty, tz, 1];
  };
  const tris = [];
  const visit = (ni, parent) => {
    const nd = json.nodes[ni], m = mul(parent, trs(nd));
    if (nd.mesh != null) {
      for (const pr of json.meshes[nd.mesh].primitives) {
        if (pr.mode != null && pr.mode !== 4) continue;
        const pos = read(pr.attributes.POSITION).map((p) => [m[0] * p[0] + m[4] * p[1] + m[8] * p[2] + m[12],
          m[1] * p[0] + m[5] * p[1] + m[9] * p[2] + m[13], m[2] * p[0] + m[6] * p[1] + m[10] * p[2] + m[14]]);
        const idx = pr.indices != null ? read(pr.indices) : pos.map((_, i) => i);
        const mat = pr.material != null ? json.materials[pr.material] : null;
        const col = ((mat && mat.pbrMetallicRoughness && mat.pbrMetallicRoughness.baseColorFactor) || [0.7, 0.7, 0.7]).slice(0, 3);
        for (let i = 0; i + 2 < idx.length && tris.length < 60000; i += 3) tris.push({ p: [pos[idx[i]], pos[idx[i + 1]], pos[idx[i + 2]]], c: col });
      }
    }
    for (const c of nd.children || []) visit(c, m);
  };
  const scene = json.scenes[json.scene || 0];
  for (const ni of scene.nodes) visit(ni, [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]);
  return tris;
}

/* Follow the video being made (GET /api/media/jobs/<id> every 2 s) while the Video tab is open; renderTry picks it
   up again when the tab is shown again. */
async function followVideo(t) {
  clearTimeout(t.timer);
  t.timer = null;
  const job = t.job;
  if (!job || t.asking || activeTab !== (t.tab || "video") || document.hidden) return;
  t.asking = true;
  let j = null, err = null;
  try { j = await api(`/api/media/jobs/${job.id}`); } catch (x) { err = x; }
  t.asking = false;
  if (err) {
    if (err.status === 401) return boot();
    if (err.status === 404) {
      t.job = null;
      if (t.ui) t.ui.fail(`The box doesn't know that ${t.what || "video"} any more (did Spark Swapper restart?).`);
      return;
    }
    t.timer = setTimeout(() => followVideo(t), 4000);
    return;
  }
  if (t.job !== job) return;
  if (j.state === "done") {
    t.job = null;
    t.results.unshift({ ...j, title: job.title });
    t.results.length = Math.min(t.results.length, 6);
    t.shown = 0;
    if (t.ui) t.ui.show();
    toast(`The ${t.what || "video"} is ready.`);
    return;
  }
  if (j.state === "failed") {
    t.job = null;
    if (t.ui) t.ui.fail(j.error || `The ${t.what || "video"} couldn't be made.`);
    return;
  }
  if (t.ui) t.ui.progress(j);
  t.timer = setTimeout(() => followVideo(t), 2000);
}

/* ───────────── the Memory tab: what holds the memory, and how that changed (GET /api/memory) ───────────── */

const MM_KEEP_S = 3600;            // what the server keeps; the chart shows the last 5, 15 or 60 minutes of it
const MM_SERIES_MAX = 7;           // containers drawn on their own in "By container"; the rest are added up
const mm = { points: [], events: [], since: 0, now: null, range: 900, view: "map", timer: null, seq: 0, hoverT: null,
  live: true, boot: "this", prev: null };
const fmtClock = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
const fmtDelta = (d) => `${d > 0 ? "+" : d < 0 ? "−" : "±"}${fmtGib(Math.abs(d))} GiB`;

function stopMemory() {
  clearTimeout(mm.timer);
  mm.timer = null;
  mm.seq++;
}

async function loadMemory() {
  clearTimeout(mm.timer);
  if (activeTab !== "memory") return;
  const seq = ++mm.seq;
  let r;
  try {
    r = await api(`/api/memory?since=${mm.since}`);
  } catch (e) {
    if (seq !== mm.seq) return;
    if (e.status === 401) return boot();
    const n = $("mm-note");
    n.hidden = false;
    n.className = "note slim bad";
    n.textContent = e.status ? e.message : "Couldn't reach Spark Swapper just now; trying again in a few seconds.";
    mm.timer = setTimeout(loadMemory, 6000);
    return;
  }
  if (seq !== mm.seq) return;
  $("mm-note").hidden = true;
  const last = mm.points.length ? mm.points[mm.points.length - 1].t : 0;
  for (const p of r.history || []) if (p.t > last) mm.points.push(p);
  // events from one sample share a time: compare with what was held before this answer, not with each one pushed
  const lastEv = mm.events.length ? mm.events[mm.events.length - 1].t : -Infinity;
  for (const e of r.events || []) if (e.t > lastEv) mm.events.push(e);
  const cut = (mm.points.length ? mm.points[mm.points.length - 1].t : 0) - MM_KEEP_S;
  mm.points = mm.points.filter((p) => p.t >= cut);
  mm.events = mm.events.filter((e) => e.t >= cut).slice(-200);
  if (mm.points.length) mm.since = mm.points[mm.points.length - 1].t;
  mm.now = r.now;
  crashBanners($("memory-crash"), r, status);
  $("mm-boot").hidden = !r.previous_boot;
  renderMemoryTab();
  if (!document.hidden) mm.timer = setTimeout(loadMemory, Math.max(1000, (r.interval || 2) * 1000));
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && !$("dash").hidden && activeTab === "memory") loadMemory();
});

for (const b of document.querySelectorAll("#mm-range .seg-btn")) {
  b.addEventListener("click", () => {
    mm.range = +b.dataset.range;
    for (const x of document.querySelectorAll("#mm-range .seg-btn")) {
      x.classList.toggle("on", x === b);
      x.setAttribute("aria-pressed", x === b ? "true" : "false");
    }
    renderMemoryTab();
  });
}
for (const b of document.querySelectorAll("#mm-view .seg-btn")) {
  b.addEventListener("click", () => {
    mm.view = b.dataset.view;
    for (const x of document.querySelectorAll("#mm-view .seg-btn")) {
      x.classList.toggle("on", x === b);
      x.setAttribute("aria-pressed", x === b ? "true" : "false");
    }
    renderMemoryTab();
  });
}

/* The boot before this one (GET /api/memory?boot=prev): the last hour of the ring on disk, up to its end — the
   minutes before a crash. Drawn as this boot's points are; the map, containers and processes stay this boot's. */
for (const b of document.querySelectorAll("#mm-boot .seg-btn")) {
  b.addEventListener("click", async () => {
    for (const x of document.querySelectorAll("#mm-boot .seg-btn")) {
      x.classList.toggle("on", x === b);
      x.setAttribute("aria-pressed", x === b ? "true" : "false");
    }
    mm.boot = b.dataset.boot;
    const note = $("mm-prev-note");
    if (mm.boot === "prev") {
      try {
        const r = await api("/api/memory?boot=prev");
        mm.prev = r.history || [];
        note.hidden = false;
        note.textContent = !mm.prev.length ? "No samples of the boot before this one are kept (the ring holds 48 hours)."
          : `The last hour before the boot ended${r.end_t ? ` at ${fmtClock(r.end_t)} on ${new Date(r.end_t * 1000).toLocaleDateString()}` : ""}` +
            "." + (r.reason ? ` ${r.reason}` : "");
      } catch (e) { mm.prev = []; note.hidden = false; note.textContent = e.message; }
    } else {
      note.hidden = true;
    }
    renderMemoryTab();
  });
}

// The points the chart and the changes read: this boot's, or the boot before's
const memPoints = () => (mm.boot === "prev" ? mm.prev || [] : mm.points);
const memEvents = () => (mm.boot === "prev" ? [] : mm.events);

function renderMemoryTab() {
  const now = mm.now;
  if (!now) return;
  const total = gibOf(now.total_gib) || 0, avail = gibOf(now.available_gib) || 0;
  $("mm-sub").textContent = total ? `${fmtGib(total - avail)} of ${fmtGib(total)} GiB in use · ${fmtGib(avail)} GiB available` +
    (gibOf(now.swap_gib) ? ` · ${fmtGib(now.swap_gib)} GiB in swap` : "") : "";
  renderMemMap(now, total);
  renderMemTenants(now, total);
  renderMemLoaded(now);
  const win = memWindow();
  renderMemChart(win, total);
  renderMemChanges(win);
  renderMemContainers(now, win);
  renderMemProcesses(now);
}

// The points in the chosen window (at least the last two, so a change can be read)
function memWindow() {
  const pts = memPoints();
  if (!pts.length) return [];
  const end = pts[pts.length - 1].t;
  const w = pts.filter((p) => p.t >= end - mm.range);
  return w.length >= 2 ? w : pts.slice(-2);
}

/* Loaded now: the picture, video, music and 3D servers running, each with an Unload button that frees its memory
   (the chat model is switched on the Models tab). */
function renderMemLoaded(now) {
  const box = $("mm-loaded");
  const list = now.loaded || [];
  const sig = JSON.stringify(list.map((x) => [x.section, x.key, x.instead]));
  if (box.dataset.sig === sig) return;
  box.dataset.sig = sig;
  box.replaceChildren();
  const head = el("div", "mm-cap", "Loaded now besides the chat model");
  box.append(head);
  if (!list.length) {
    box.append(el("p", "muted small", "No picture, video, music or 3D model is loaded: all of the room beside the chat model is free."));
    return;
  }
  const ul = el("ul", "mm-loaded list");
  for (const x of list) {
    const li = el("li", "row");
    li.append(el("span", "", `${x.title}`), el("span", "muted small", `${x.tab} tab · ≈${fmtGib(x.gib)} GiB${x.instead ? " · instead of the chat model" : ""}`));
    const b = el("button", "btn ghost small", "Unload");
    b.type = "button";
    b.addEventListener("click", async () => {
      b.disabled = true;
      try {
        await api("/api/media/stop", { section: x.section });
        toast(x.instead ? `Unloaded ${x.title}. The chat model stays off until you switch to it on the Models tab.`
          : `Unloaded ${x.title}: its memory is free again.`);
      } catch (err) {
        if (err.status === 401) return boot();
        toast(err.message);
      }
      box.dataset.sig = "";
      loadMemory();
    });
    li.append(b);
    ul.append(li);
  }
  box.append(ul);
}

/* The whole of the memory by kind: one bar and its legend (GiB, share, and what the kind is on hover). */
function renderMemMap(now, total) {
  const box = $("mm-map");
  box.replaceChildren();
  const parts = (now.map || []).filter((p) => p.gib > 0);
  if (!parts.length || !total) {
    box.append(el("p", "muted small", "This box gives no memory map (no /proc/meminfo)."));
    return;
  }
  box.append(el("div", "mm-cap", "By kind"));
  const label = parts.map((p) => `${p.label} ${fmtGib(p.gib)} GiB`).join(", ");
  const bar = el("div", "bar mm-stack");
  bar.setAttribute("role", "img");
  bar.setAttribute("aria-label", `The ${fmtGib(total)} GiB by kind: ${label}`);
  const legend = el("div", "mm-legend");
  for (const p of parts) {
    const i = el("i", `mm-k mm-k-${p.key}`);
    i.style.width = `${(p.gib / total) * 100}%`;
    i.title = `${p.label}: ${fmtGib(p.gib)} GiB (${Math.round((p.gib / total) * 100)}%) — ${p.hint}`;
    bar.append(i);
    const item = el("span", `mml mm-k-${p.key}`, `${p.label} ${fmtGib(p.gib)}`);
    item.title = p.hint;
    legend.append(item);
  }
  box.append(bar, legend);
}

/* Who holds it: the memory bar's tenants (the chat model, voice, pictures, video, music, everything else), then free. */
function renderMemTenants(now, total) {
  const box = $("mm-tenants");
  box.replaceChildren();
  const use = now.tenants;
  if (!use || !Array.isArray(use.parts) || !total) return;
  box.append(el("div", "mm-cap", "By who holds it"));
  const bar = el("div", "bar mem-stack mm-stack");
  const legend = el("div", "mm-legend");
  const parts = use.parts.filter((p) => p.gib > 0);
  const free = gibOf(use.available_gib);
  bar.setAttribute("role", "img");
  bar.setAttribute("aria-label", parts.map((p) => `${p.label} ${fmtGib(p.gib)} GiB`).join(", ") +
    (free != null ? `, ${fmtGib(free)} GiB free` : ""));
  for (const p of parts) {
    const i = el("i", `mu mu-${p.kind}`);
    i.style.width = `${(p.gib / total) * 100}%`;
    i.title = `${p.label}: ${p.estimate ? "≈" : ""}${fmtGib(p.gib)} GiB${p.capped ? " (scaled to what is in use)" : ""}`;
    bar.append(i);
    legend.append(el("span", `mml mu-${p.kind}`, `${p.label} ${p.estimate ? "≈" : ""}${fmtGib(p.gib)}`));
  }
  if (free != null) legend.append(el("span", "mml mu-free", `Free ${fmtGib(free)}`));
  box.append(bar, legend);
}

const MM_MAP_KEYS = ["gpu", "anon", "shmem", "kernel", "cache", "parked"];   // drawn bottom up; free is what's left

// The series the chart stacks: the kinds, or the containers (the largest MM_SERIES_MAX, the rest as one)
function memSeries(win) {
  if (mm.view === "map") {
    const labels = Object.fromEntries((mm.now.map || []).map((p) => [p.key, p.label]));
    return MM_MAP_KEYS.map((k) => ({ key: k, label: labels[k] || k, cls: `mm-k-${k}`, at: (p) => (p.map || {})[k] || 0 }));
  }
  const peak = new Map();
  for (const p of win) for (const [n, g] of Object.entries(p.containers || {})) peak.set(n, Math.max(peak.get(n) || 0, g));
  const names = [...peak.entries()].sort((a, b) => b[1] - a[1]).map(([n]) => n);
  const mine = names.slice(0, MM_SERIES_MAX), rest = names.slice(MM_SERIES_MAX);
  const out = mine.map((n, i) => ({ key: n, label: n, cls: `mm-c${i % MM_SERIES_MAX}`, at: (p) => (p.containers || {})[n] || 0 }));
  if (rest.length) {
    out.push({ key: "_rest", label: `${rest.length} more`, cls: "mm-k-cache",
      at: (p) => rest.reduce((s, n) => s + ((p.containers || {})[n] || 0), 0) });
  }
  return out;
}

/* Over time: the series stacked as areas, the memory in use as a line, and the events as marks. */
function renderMemChart(win, total) {
  const box = $("mm-chart"), legend = $("mm-legend");
  box.replaceChildren();
  legend.replaceChildren();
  if (win.length < 2 || !total) {
    box.append(el("p", "muted small", "Collecting — the chart fills in after a few seconds."));
    return;
  }
  const W = 1000, H = 260;
  const t0 = win[0].t, t1 = win[win.length - 1].t, span = Math.max(1, t1 - t0);
  const series = memSeries(win);
  const top = mm.view === "map" ? total
    : Math.max(4, ...win.map((p) => series.reduce((s, x) => s + x.at(p), 0)), ...win.map((p) => p.total - p.available));
  const X = (t) => ((t - t0) / span) * W, Y = (g) => H - (Math.min(g, top) / top) * H;
  const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", class: "mm-svg" });
  for (const f of [0.25, 0.5, 0.75]) svg.append(svgEl("line", { x1: 0, x2: W, y1: H * f, y2: H * f, class: "mm-grid" }));
  const base = win.map(() => 0);
  for (const s of series) {
    const ys = win.map((p, i) => base[i] + s.at(p));
    if (!ys.some((y, i) => y - base[i] > 0.01)) { ys.forEach((y, i) => { base[i] = y; }); continue; }
    const upper = win.map((p, i) => `${X(p.t).toFixed(1)},${Y(ys[i]).toFixed(1)}`);
    const lower = win.map((p, i) => `${X(p.t).toFixed(1)},${Y(base[i]).toFixed(1)}`).reverse();
    const area = svgEl("polygon", { points: [...upper, ...lower].join(" "), class: `mm-area ${s.cls}` });
    const tip = svgEl("title", {});
    tip.textContent = s.label;
    area.append(tip);
    svg.append(area);
    ys.forEach((y, i) => { base[i] = y; });
    const item = el("span", `mml ${s.cls}`, `${s.label} ${fmtGib(s.at(win[win.length - 1]))}`);
    legend.append(item);
  }
  // in use (total less available): what the start gates and the room checks go by
  const used = win.map((p) => `${X(p.t).toFixed(1)},${Y(p.total - p.available).toFixed(1)}`).join(" ");
  svg.append(svgEl("polyline", { points: used, class: "mm-used" }));
  legend.append(el("span", "mml mm-used-key", `In use ${fmtGib(win[win.length - 1].total - win[win.length - 1].available)}`));
  const marks = el("div", "mm-marks");
  for (const e of memEvents().filter((x) => x.t >= t0 && x.t <= t1)) {
    svg.append(svgEl("line", { x1: X(e.t), x2: X(e.t), y1: 0, y2: H, class: `mm-ev mm-ev-${e.kind}` }));
    const m = el("span", `mm-mark mm-ev-${e.kind}`);
    m.style.left = `${(X(e.t) / W) * 100}%`;
    m.title = `${fmtClock(e.t)} — ${e.text}`;
    marks.append(m);
  }
  const cursor = svgEl("line", { x1: 0, x2: 0, y1: 0, y2: H, class: "mm-cursor", visibility: "hidden" });
  svg.append(cursor);
  const yl = el("div", "mm-y");
  yl.append(el("span", "", `${fmtGib(top)} GiB`), el("span", "", `${fmtGib(top / 2)}`), el("span", "", "0"));
  const xl = el("div", "mm-x");
  xl.append(el("span", "", fmtClock(t0)), el("span", "", fmtClock(t0 + span / 2)), el("span", "", fmtClock(t1)));
  const plot = el("div", "mm-plot");
  plot.setAttribute("role", "img");
  plot.setAttribute("aria-label", `Memory from ${fmtClock(t0)} to ${fmtClock(t1)}, ${mm.view === "map" ? "by kind" : "by container"}; ` +
    `${fmtGib(win[0].total - win[0].available)} GiB in use then, ${fmtGib(win[win.length - 1].total - win[win.length - 1].available)} GiB now`);
  plot.append(marks, svg);
  plot.addEventListener("mousemove", (ev) => {
    const r = svg.getBoundingClientRect();
    const t = t0 + ((ev.clientX - r.left) / r.width) * span;
    let best = win[0];
    for (const p of win) if (Math.abs(p.t - t) < Math.abs(best.t - t)) best = p;
    cursor.setAttribute("x1", X(best.t));
    cursor.setAttribute("x2", X(best.t));
    cursor.setAttribute("visibility", "visible");
    const vals = series.map((s) => [s.label, s.at(best)]).filter(([, g]) => g >= 0.05);
    $("mm-hover").textContent = `${fmtClock(best.t)} · in use ${fmtGib(best.total - best.available)} GiB · ` +
      vals.map(([l, g]) => `${l} ${fmtGib(g)}`).join(" · ");
  });
  plot.addEventListener("mouseleave", () => { cursor.setAttribute("visibility", "hidden"); $("mm-hover").textContent = ""; });
  const frame = el("div", "mm-frame");
  frame.append(yl, plot);
  box.append(frame, xl);
}

/* What changed over the window: each kind and container, then and now, the largest change first; and the events. */
function renderMemChanges(win) {
  const tbl = $("mm-delta"), list = $("mm-events");
  tbl.replaceChildren();
  list.replaceChildren();
  if (win.length < 2) return;
  const a = win[0], b = win[win.length - 1];
  $("mm-since").textContent = `since ${fmtClock(a.t)} (${fmtAbout(b.t - a.t)})`;
  const labels = Object.fromEntries((mm.now.map || []).map((p) => [p.key, p.label]));
  const rows = [["Available", a.available, b.available, true]];
  for (const k of [...MM_MAP_KEYS, "free"]) rows.push([labels[k] || k, (a.map || {})[k] || 0, (b.map || {})[k] || 0, false]);
  const names = new Set([...Object.keys(a.containers || {}), ...Object.keys(b.containers || {})]);
  for (const n of names) rows.push([n, (a.containers || {})[n] || 0, (b.containers || {})[n] || 0, false, true]);
  const head = el("tr");
  for (const h of ["", "Then", "Now", "Change"]) head.append(el("th", "", h));
  const thead = el("thead");
  thead.append(head);
  const body = el("tbody");
  rows.sort((x, y) => (y[3] - x[3]) || Math.abs(y[2] - y[1]) - Math.abs(x[2] - x[1]));
  for (const [name, then, nowv, first, box] of rows) {
    const d = nowv - then;
    if (!first && Math.abs(d) < 0.05 && !(box && then === 0)) continue;
    const tr = el("tr", first ? "mm-first" : "");
    const td = el("td", box ? "mono" : "", name);
    tr.append(td, el("td", "num", fmtGib(then)), el("td", "num", fmtGib(nowv)),
      el("td", `num ${Math.abs(d) < 0.05 ? "muted" : (d > 0) !== first ? "mm-up" : "mm-down"}`, fmtDelta(d)));
    body.append(tr);
  }
  tbl.append(thead, body);
  const evs = memEvents().filter((e) => e.t >= a.t).slice(-40).reverse();
  if (!evs.length) list.append(el("li", "muted small", "No events in this window: no switch, no container came or went, no jump."));
  for (const e of evs) {
    const li = el("li", `mm-ev-${e.kind}`);
    li.append(el("time", "muted", fmtClock(e.t)), el("span", "", e.text));
    list.append(li);
  }
}

// A small line of one container's memory over the window
function memSpark(win, name) {
  const vals = win.map((p) => (p.containers || {})[name] || 0);
  const top = Math.max(0.1, ...vals);
  const svg = svgEl("svg", { viewBox: "0 0 100 20", preserveAspectRatio: "none", class: "mm-spark", "aria-hidden": "true" });
  svg.append(svgEl("polyline", { points: vals.map((v, i) => `${((i / Math.max(1, vals.length - 1)) * 100).toFixed(1)},${(19 - (v / top) * 18).toFixed(1)}`).join(" ") }));
  return svg;
}

function renderMemContainers(now, win) {
  const tbl = $("mm-containers");
  tbl.replaceChildren();
  const list = now.containers || [];
  if (!list.length) {
    tbl.append(el("caption", "muted small", "No container is running."));
    return;
  }
  const head = el("tr");
  for (const h of ["Container", "Holds", "Its own pages", "Page cache", "GPU", "Over the window"]) head.append(el("th", "", h));
  const thead = el("thead");
  thead.append(head);
  const body = el("tbody");
  for (const c of list) {
    const tr = el("tr");
    const spark = el("td");
    spark.append(memSpark(win, c.name));
    tr.append(el("td", "mono", c.name), el("td", "num", `${fmtGib(c.gib || 0)} GiB`),
      el("td", "num", fmtGib((c.anon_gib || 0) + (c.shmem_gib || 0))), el("td", "num", fmtGib(c.file_gib || 0)),
      el("td", "num", c.gpu_gib != null ? fmtGib(c.gpu_gib) : "—"), spark);
    body.append(tr);
  }
  tbl.append(thead, body);
  const gpuSaysNothing = list.every((c) => c.gpu_gib == null);
  if (gpuSaysNothing && (now.platform || "").includes("gb10")) {
    tbl.append(el("caption", "muted small", "The GPU doesn't break its memory down by process on a DGX Spark: a model's " +
      "weights and KV cache count as GPU and driver allocations in the map above, not under its container."));
  }
}

function renderMemProcesses(now) {
  const tbl = $("mm-procs");
  tbl.replaceChildren();
  const head = el("tr");
  for (const h of ["Process", "PID", "Container", "Resident", "Own", "File"]) head.append(el("th", h === "Container" ? "l" : "", h));
  const thead = el("thead");
  thead.append(head);
  const body = el("tbody");
  for (const p of now.processes || []) {
    const tr = el("tr");
    tr.append(el("td", "mono", p.name), el("td", "num", String(p.pid)), el("td", "mono", p.container || "—"),
      el("td", "num", `${fmtGib(p.gib)} GiB`), el("td", "num", fmtGib(p.anon_gib || 0)), el("td", "num", fmtGib(p.file_gib || 0)));
    body.append(tr);
  }
  tbl.append(thead, body);
  const gpu = now.gpu || [];
  $("mm-gpu").textContent = gpu.length
    ? `On the GPU: ${gpu.map((g) => `${g.name}${g.container ? ` (${g.container})` : ""} ${g.gib != null ? `${fmtGib(g.gib)} GiB` : "(size not reported)"}`).join(" · ")}`
    : "No process is using the GPU.";
}

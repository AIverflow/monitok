"use strict";
// v4 scope/filter module (needs app.js + filters.css). Server-side filtering: apps / providers / models go to the API as query params,
// state lives in the URL. The page must define renderPage(); it may define pageUrlOut(url) / pageUrlIn(searchParams).
const GROUPS = ["apps", "providers", "models"];

const PAGE_NOW = (SELECT_PAGES.find(x => x[2] === location.pathname) || SELECT_PAGES[0])[0];
$("scope").innerHTML = `<div class="scopebar">
    <select id="pageSel" class="barsel" aria-label="Page" title="Go to another page (keeps the period and filters)">${SELECT_PAGES.map(([k, label]) => `<option value="${k}"${k === PAGE_NOW ? " selected" : ""}>${label}</option>`).join("")}</select>
    <button type="button" class="barbtn" id="perBtn" aria-haspopup="dialog" aria-expanded="false" title="Period and zoom"></button>
    <button type="button" class="barbtn" id="zbar" title="Go back to the window before the last zoom"${zoomStack().length ? "" : " hidden"}>Reset zoom</button>
    <span class="vsep"></span>
    <span class="t">Scope</span>
    <button class="preset" data-preset="all" title="Everything: no scope filter">All</button>
    <button class="preset" data-preset="noanthropic" title="Everything except Anthropic">No Anthropic</button>
    <button class="preset" data-preset="paid" title="Known paid models">Paid</button>
    <button class="preset" data-preset="free" title="Only models whose calls are all verified free (verified free models)">Free</button>
    <span class="vsep"></span>
    <span id="chips"></span>
    <button class="toggle" id="toggleScope">${S.collapsed ? "▾ show filters" : "▴ hide filters"}</button>
  </div>
  <div class="ppop" id="ppop" role="dialog" aria-label="Period and zoom" hidden></div>
  <div class="panel">
    <div class="col" id="col-apps"></div>
    <div class="col" id="col-providers"></div>
    <div class="col" id="col-models"></div>
  </div>`;
$("scope").classList.toggle("collapsed", S.collapsed);

// ---- sticky bar: page select, period popover, Reset zoom ----
// The popover does not copy the header controls: it moves the header's own period / Custom / Reset zoom block (.pwrap) and the time
// navigation (#tnav) in while open and puts them back on close, so ids stay unique and the header handlers are the only ones.
const PERIOD_WORD = { h1: "1h", h3: "3h", day: "Day", week: "Week", month: "Month" };
function syncBarPeriod() {
  const b = $("perBtn"); if (!b) return;
  b.textContent = "Period: " + (S.custom ? customLabel(LAST_META) : PERIOD_WORD[S.period] || S.period) + " \u25BE";
}
const barHome = {};   // header placeholders while the popover holds the controls
function closePeriodPop() {
  const pop = $("ppop"); if (!pop || pop.hidden) return;
  ["pwrap", "tnav"].forEach(k => { const n = barHome[k]; if (n && n.node) { n.mark.replaceWith(n.node); } delete barHome[k]; });
  pop.hidden = true; $("perBtn").setAttribute("aria-expanded", "false");
}
function openPeriodPop() {
  const pop = $("ppop"); if (!pop.hidden) return;
  const parts = [document.querySelector("header .pwrap"), $("tnav")];
  if (parts.some(n => !n)) return;
  ["pwrap", "tnav"].forEach((k, i) => { const mark = document.createComment(k); parts[i].replaceWith(mark); barHome[k] = { mark, node: parts[i] }; pop.appendChild(parts[i]); });
  pop.hidden = false; $("perBtn").setAttribute("aria-expanded", "true");
}
$("perBtn").onclick = () => $("ppop").hidden ? openPeriodPop() : closePeriodPop();
$("zbar").onclick = () => zoomPop();
$("pageSel").onchange = ev => {
  const page = SELECT_PAGES.find(x => x[0] === ev.target.value); if (!page) return;
  const a = [...document.querySelectorAll("header .nav > a, #pstat")].find(x => x.pathname === page[2]);   // header links carry period + filters
  location.href = a ? a.href : page[2] + location.search;
};
$("ppop").addEventListener("click", ev => { if (ev.target.closest("#period button, #zoomreset")) closePeriodPop(); });
document.addEventListener("keydown", ev => { if (ev.key === "Escape" && !$("ppop").hidden && ($("cpop") || { hidden: true }).hidden) { closePeriodPop(); $("perBtn").focus(); } });
document.addEventListener("mousedown", ev => { if (!$("ppop").hidden && !ev.target.closest("#ppop, #perBtn")) closePeriodPop(); });
syncBarPeriod();
// Page select and Period button repeat the header: shown only once the header has scrolled out (bar stuck at the top).
new IntersectionObserver(([e]) => {
  $("scope").classList.toggle("stuck", !e.isIntersecting);
  if (e.isIntersecting) closePeriodPop();
}).observe(document.querySelector("header"));

// ============================ scope logic (v3 semantics) ============================
// null = all, [] = none, array = subset. Models of a deselected provider are never sent.
function universeFrom(p) {
  const by = (a, b) => b.calls - a.calls || a.name.localeCompare(b.name);
  return {
    apps: Object.entries(p.apps || {}).map(([name, e]) => ({ name, calls: e.totals.api_calls || 0, cost: e.totals.cost || 0 })).filter(x => x.calls).sort(by),
    providers: Object.entries(p.providers || {}).map(([name, e]) => ({ name, calls: e.api_calls || 0, cost: e.cost || 0 })).filter(x => x.calls).sort(by),
    models: (p.models || []).filter(m => m.api_calls && m.name).map(m => ({ name: m.name, provider: m.provider, calls: m.api_calls, freeCalls: m.free_calls || 0, knownPaid: !m.unpriced_calls && m.price_source !== "unknown" && [m.in_per_mtok, m.out_per_mtok, m.cache_read_per_mtok, m.cache_write_per_mtok].some(rate => rate > 0), family: family(m.name) })).sort(by),
  };
}
const U = () => UNIVERSE[uniKey()] || { apps: [], providers: [], models: [] };
function effective() {
  const un = U(), norm = (sel, all) => { if (sel === null) return null; const k = sel.filter(n => all.includes(n)); return k.length && k.length === all.length ? null : k; };
  const apps = norm(S.apps, un.apps.map(x => x.name)), providers = norm(S.providers, un.providers.map(x => x.name));
  const visModels = un.models.filter(m => providers === null || providers.includes(m.provider)).map(m => m.name);
  const models = norm(S.models, visModels);
  const none = [apps, providers, models].some(x => x && x.length === 0);
  return { apps, providers, models, visModels, none };
}
function query(filtered = true) {
  const q = winParams(); for (const k in PAGE_PARAMS) q.set(k, PAGE_PARAMS[k]);
  if (!filtered) return q.toString();
  const e = effective();
  if (e.apps) q.set("apps", e.apps.join(",")); if (e.providers) q.set("providers", e.providers.join(",")); if (e.models) q.set("models", e.models.join(","));
  return q.toString();
}
function syncUrl() {
  const u = new URL(location.href);
  writeWindow(u); u.searchParams.delete("measure");
  GROUPS.forEach(g => S[g] === null ? u.searchParams.delete(g) : u.searchParams.set(g, S[g].join(",")));
  if (typeof pageUrlOut === "function") pageUrlOut(u);   // optional page hook: write page-specific params
  history.replaceState(null, "", u);
  syncHeaderLinks();
}
function restoreUrl() {
  const q = new URL(location.href).searchParams;
  restoreWindow(q);
  GROUPS.forEach(g => { if (q.has(g)) S[g] = q.get(g) ? q.get(g).split(",") : []; });
  if (typeof pageUrlIn === "function") pageUrlIn(q);   // optional page hook: read page-specific params
}
function setGroup(g, sel) { S[g] = sel; changed(); }
function toggle(g, name) {
  const e = effective(), vis = g === "models" ? e.visModels : U()[g].map(x => x.name);
  const cur = e[g] === null ? vis.slice() : e[g].slice(), i = cur.indexOf(name);
  i >= 0 ? cur.splice(i, 1) : cur.push(name);
  setGroup(g, cur.length === vis.length ? null : cur);
}
function solo(g, names) { setGroup(g, names.slice()); }
function preset(k) {
  const un = U();
  if (k === "all") { S.apps = S.providers = S.models = null; }
  if (k === "noanthropic") { S.providers = un.providers.map(p => p.name).filter(p => p !== "Anthropic"); S.models = null; }
  if (k === "paid") { S.models = un.models.filter(m => m.knownPaid).map(m => m.name); }
  if (k === "free") { S.models = un.models.filter(m => m.freeCalls === m.calls).map(m => m.name); }
  changed();
}
let debounce;
function changed() { syncUrl(); renderScope(); clearTimeout(debounce); debounce = setTimeout(load, 220); }

// ============================ fetch ============================
async function get(qs, fresh) {
  const c = CACHE.get(qs); if (c && !fresh && Date.now() - c.t < 60000) return c.data;
  const r = await fetch(API + "?" + qs), d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || "HTTP " + r.status);
  CACHE.set(qs, { t: Date.now(), data: d }); return d;
}
// Header "updated HH:MM · last call HH:MM": the capture's newest call in the shown scope (meta.last_call_ts). Amber when older than
// 30 min and the window reaches now; "last call in selection" when pills filter or the window is in the past.
function setUpdated(meta, e) {
  const u = $("upd"); u.textContent = "updated " + fmtTime(new Date());
  if (!meta || meta.last_call_ts === undefined) return;
  const ts = meta.last_call_ts ? new Date(meta.last_call_ts) : null, now = new Date();
  const filtered = !!(e.apps || e.providers || e.models);
  const past = !!meta.window_end && Date.parse(meta.window_end) < now.getTime() - 120000;
  const same = ts && fmtDate(ts, { year: true }) === fmtDate(now, { year: true });
  const when = ts ? (same ? fmtTime(ts) : fmtDate(ts, { time: true })) : "none";
  const span = document.createElement("span"); span.id = "lastcall";
  span.textContent = (filtered || past ? "last call in selection " : "last call ") + when;
  if (ts && !past && now - ts > 30 * 60000) span.style.color = css("--warn");
  u.append(" · ", span);
}
let loadSeq = 0, lastGood = null;   // lastGood = window whose numbers are on screen
const periodName = w => w.custom ? "custom window" : ({ h1: "1 hour", h3: "3 hours", day: "day", week: "week", month: "month" }[w.period] || w.period);
function markShown() {   // tab highlight follows the numbers on screen, not the requested window
  const w = lastGood || { period: S.period, custom: S.custom };
  document.querySelectorAll("#period button").forEach(b => b.classList.toggle("on", !w.custom && b.dataset.p === w.period));
  const c = $("custom"); if (c) c.classList.toggle("on", !!w.custom);
}
function pickPeriod(p) { zoomClear(); S.custom = null; S.period = p; S.offset = 0; delete UNIVERSE[p]; syncUrl(); markPeriod(); renderTimeNav(null); load(); }
async function load(fresh = false) {
  const my = ++loadSeq; $("main").classList.add("busy"); $("upd").classList.add("busy"); $("upd").textContent = "updating…";
  try {
    let meta = null;
    if (!UNIVERSE[uniKey()] || fresh) { const u = await get(query(false), fresh); meta = u.meta; UNIVERSE[uniKey()] = universeFrom(u.periods[u.meta.period || S.period]); }
    renderScope();
    const e = effective();
    if (e.none) { P = null; } else { const d = await get(query(true), fresh); if (my !== loadSeq) return; P = d.periods[d.meta.period || S.period]; meta = d.meta; }
    if (S.custom && meta && meta.period) S.period = meta.period;   // base period picked by the server: axis units follow it
    lastGood = { period: S.period, custom: S.custom }; markPeriod();
    renderTimeNav(meta);
    renderPage();
    setUpdated(e.none ? null : meta, e);
  } catch (err) {
    if (my !== loadSeq) return;
    const u = $("upd");
    if (lastGood) {
      markShown();
      const want = periodName({ period: S.period, custom: S.custom }), had = periodName(lastGood);
      u.textContent = want === had ? `Could not refresh ${want}: showing the last loaded numbers. ` : `Could not load ${want}: showing ${had}. `;
    } else u.textContent = "API error — is the dashboard running on :8487? (" + err.message + ") ";
    const b = document.createElement("button"); b.type = "button"; b.id = "retry"; b.textContent = "Retry"; b.onclick = () => load(true); u.appendChild(b);
  }
  if (my === loadSeq) { $("main").classList.remove("busy"); $("upd").classList.remove("busy"); }
}

// ============================ scope UI ============================
function rowHtml(g, item, on, max, dot) {
  const label = g === "models" ? `${escHtml(disp(item.name))} <span class="q">${escHtml(item.provider || "")}</span>` : escHtml(item.name);
  const title = g === "models" ? identityLabel(item.name) : item.name;
  return `<div class="row ${on ? "on" : ""}" data-g="${g}" data-n="${escHtml(item.name)}" style="--dot:${dot}" title="${escHtml(title)}">
    <span class="box"></span><span class="nm">${label}</span>
    <span class="bar"><div style="width:${Math.max(2, item.calls / max * 100)}%"></div></span><span class="n">${fmtN(item.calls)}</span>
    <button class="only" data-only="1">only</button></div>`;
}
function colHead(g, title, n, extra = "") {
  return `<div class="h"><b>${title}</b><span>${n}</span>${extra}<div class="act"><button data-all="${g}">All</button><button data-none="${g}">None</button></div></div>`;
}
function renderScope() {
  const un = U(), e = effective(), isOn = (g, n) => e[g] === null || e[g].includes(n);
  const maxA = Math.max(1, ...un.apps.map(x => x.calls)), maxP = Math.max(1, ...un.providers.map(x => x.calls));
  $("col-apps").innerHTML = colHead("apps", "Apps", un.apps.length) + `<div class="list">${un.apps.map(a => rowHtml("apps", a, isOn("apps", a.name), maxA, css("--sel-box"))).join("")}</div>`;
  $("col-providers").innerHTML = colHead("providers", "Providers", un.providers.length) + `<div class="list">${un.providers.map(p => rowHtml("providers", p, isOn("providers", p.name), maxP, css("--sel-box"))).join("")}</div>`;
  // models: grouped by family, provider cascade, search
  const vis = un.models.filter(m => e.visModels.includes(m.name));
  const q = S.search.trim().toLowerCase(), shown = q ? vis.filter(m => (m.name + " " + m.family).toLowerCase().includes(q)) : vis;
  const fams = {}; vis.forEach(m => (fams[m.family] = fams[m.family] || []).push(m));
  const famList = Object.entries(fams).sort((a, b) => sum(b[1], m => m.calls) - sum(a[1], m => m.calls));
  const maxM = Math.max(1, ...vis.map(m => m.calls));
  const famState = ms => { const k = ms.filter(m => isOn("models", m.name)).length; return e.models === null ? "" : k === ms.length ? "on" : k ? "part" : ""; };
  const groups = {}; shown.forEach(m => (groups[m.family] = groups[m.family] || []).push(m));
  $("col-models").innerHTML = colHead("models", "Models", vis.length, `<input class="search" id="msearch" placeholder="search  (Enter = keep only matches)" value="${escHtml(S.search)}">`) +
    `<div class="fams">${famList.map(([f, ms]) => `<button class="fam ${famState(ms)}" data-fam="${escHtml(f)}" title="Click: only ${escHtml(f)}. Shift-click: add/remove ${escHtml(f)}.">${escHtml(f)}<span>${ms.length}</span></button>`).join("")}</div>` +
    `<div class="list"><div class="mgrid">${Object.entries(groups).sort((a, b) => sum(b[1], m => m.calls) - sum(a[1], m => m.calls))
      .map(([f, ms]) => `<div class="famh">${escHtml(f)}</div>` + ms.map(m => rowHtml("models", m, isOn("models", m.name), maxM, css("--sel-box"))).join("")).join("")}</div></div>` +
    `<div class="hint">Click = toggle · "only" = just this one · family chip = only that family, shift-click = add it · deselecting a provider hides its models.</div>`;
  const s = $("msearch"); s.oninput = () => { S.search = s.value; const pos = s.selectionStart; renderScope(); const n = $("msearch"); n.focus(); n.setSelectionRange(pos, pos); };
  s.onkeydown = ev => { if (ev.key === "Enter" && shown.length) { S.search = ""; solo("models", shown.map(m => m.name)); } if (ev.key === "Escape") { S.search = ""; renderScope(); } };
  // presets + summary chips
  const PR = { all: !e.apps && !e.providers && !e.models,
    noanthropic: !!e.providers && un.providers.some(p => p.name === "Anthropic") && !e.providers.includes("Anthropic") && e.providers.length === un.providers.length - 1,
    paid: !!e.models && e.models.length === un.models.filter(m => m.knownPaid).length && e.models.every(n => { const m = un.models.find(x => x.name === n); return m && m.knownPaid; }),
    free: !!e.models && e.models.length === un.models.filter(m => m.freeCalls === m.calls).length && e.models.every(n => { const m = un.models.find(x => x.name === n); return m && m.freeCalls === m.calls; }) };
  document.querySelectorAll(".preset").forEach(b => b.classList.toggle("on", !!PR[b.dataset.preset]));
  $("chips").innerHTML = GROUPS.map(g => {
    const sel = e[g]; if (sel === null) return "";
    const all = g === "models" ? e.visModels : un[g].map(x => x.name), name = n => g === "models" ? disp(n) : n;
    const label = { apps: "Apps", providers: "Providers", models: "Models" }[g];
    let txt;
    if (!sel.length) txt = "<b>none</b>";
    else if (all.length - sel.length < sel.length && all.length - sel.length <= 3) txt = "without <b>" + all.filter(n => !sel.includes(n)).map(n => escHtml(name(n))).join(", ") + "</b>";
    else if (g === "models") { const fs = [...new Set(sel.map(family))]; const full = fs.every(f => un.models.filter(m => m.family === f && e.visModels.includes(m.name)).every(m => sel.includes(m.name)));
      txt = full && fs.length <= 3 ? "<b>" + fs.map(escHtml).join(" + ") + "</b> family" : sel.length <= 3 ? "<b>" + sel.map(n => escHtml(name(n))).join(", ") + "</b>" : `<b>${sel.length}</b> of ${all.length}`; }
    else txt = sel.length <= 3 ? "<b>" + sel.map(escHtml).join(", ") + "</b>" : `<b>${sel.length}</b> of ${all.length}`;
    return `<span class="chip">${label}: ${txt}<button data-reset="${g}" title="Reset ${label.toLowerCase()}">×</button></span>`;
  }).join(" ");
}
document.getElementById("scope").addEventListener("click", ev => {
  const t = ev.target.closest("button, .row"); if (!t) return;
  if (t.dataset.preset) return preset(t.dataset.preset);
  if (t.dataset.reset) return setGroup(t.dataset.reset, null);
  if (t.dataset.all) return setGroup(t.dataset.all, null);
  if (t.dataset.none) return setGroup(t.dataset.none, []);
  if (t.dataset.fam) {
    const e = effective(), ms = U().models.filter(m => m.family === t.dataset.fam && e.visModels.includes(m.name)).map(m => m.name);
    if (!ev.shiftKey) return solo("models", ms);
    const cur = e.models === null ? e.visModels.slice() : e.models.slice(), allOn = ms.every(n => cur.includes(n));
    const next = allOn ? cur.filter(n => !ms.includes(n)) : [...new Set(cur.concat(ms))];
    return setGroup("models", next.length === e.visModels.length ? null : next);
  }
  if (t.id === "toggleScope") { S.collapsed = !S.collapsed; $("scope").classList.toggle("collapsed", S.collapsed); t.textContent = S.collapsed ? "▾ show filters" : "▴ hide filters"; try { localStorage.setItem("v4.scopeCollapsed", S.collapsed ? "1" : "0"); } catch (e) {} return; }
  if (t.classList.contains("only")) { const r = t.closest(".row"); return solo(r.dataset.g, [r.dataset.n]); }
  if (t.classList.contains("row")) return toggle(t.dataset.g, t.dataset.n);
});

// start: restore state from the URL, wire period/theme controls, load, refresh every 60 s
function bootScope() {
  restoreUrl();
  seg("period", "p", S.custom ? null : S.period, pickPeriod);
  $("main").addEventListener("click", ev => {
    const r = ev.target.closest("[data-reset-group]"); if (r) return setGroup(r.dataset.resetGroup, null);
    if (ev.target.closest("#lastDay")) pickPeriod("day");
  });

  mountCustomPicker(c => { zoomClear(); S.custom = c; windowChanged(); closePeriodPop(); });
  const nav = d => { S.offset = Math.max(0, S.offset + d); delete UNIVERSE[S.period]; syncUrl(); renderTimeNav(null); load(); };
  $("tprev").onclick = () => nav(1); $("tnext").onclick = () => nav(-1);
  $("tdate").onchange = e => { const o = offsetForDate(e.target.value, S.period); if (o === S.offset) return; S.offset = o; delete UNIVERSE[S.period]; syncUrl(); renderTimeNav(null); load(); };
  renderTimeNav(null);
  bindTheme(() => { renderScope(); if (P) renderPage(); });
  let rz; addEventListener("resize", () => { clearTimeout(rz); rz = setTimeout(() => P && renderPage(), 200); });
  load();
  setInterval(() => load(true), 60000);
}

"use strict";
// v4 app core, shared by every v4 app page: DOM/SVG helpers, formatting, model names, colour registry, tooltip.
// Page state `S` holds only what every page needs; pages add their own fields with Object.assign(S, {...}).
const API = "/api/mitm-dashboard";
const NS = "http://www.w3.org/2000/svg";
const $ = id => document.getElementById(id);
const css = v => getComputedStyle(document.body).getPropertyValue(v).trim();

// ============================ state ============================
const S = { period: "day", offset: 0, custom: null, span: 0, gran: null, measure: "cost",   // measure is fixed (ranking, lineup sort, map size); no UI
  apps: null, providers: null, models: null, search: "", collapsed: (() => { try { return localStorage.getItem("v4.scopeCollapsed") !== "0"; } catch (e) { return true; } })() };   // folded by default; shared across v4 pages
const UNIVERSE = {};       // uniKey() -> {apps, providers, models}   (from an UNFILTERED fetch)
// S.custom = null | {from, to}: free window, strings as sent to the API (local DASHBOARD_TZ "YYYY-MM-DDTHH:MM"). While set, S.period holds the
// base period the server chose (meta.period), so every reader of S.period keeps a coherent axis unit; S.span (ms) / S.gran come from meta.
const uniKey = () => S.custom ? "custom:" + S.custom.from + "|" + S.custom.to : S.period;
const CACHE = new Map();   // query string -> {t, data}
let P = null;              // current scoped period payload

// ============================ formatting ============================
const fmt$ = v => v >= 1000 ? "$" + (v / 1000).toFixed(1) + "k" : v >= 100 ? "$" + v.toFixed(0) : v >= 1 ? "$" + v.toFixed(2) : v > 0 ? "$" + v.toFixed(3) : "$0";
const fmtN = v => v >= 1e9 ? (v / 1e9).toFixed(1) + "B" : v >= 1e6 ? (v / 1e6).toFixed(1) + "M" : v >= 1e3 ? (v / 1e3).toFixed(1) + "K" : Number.isInteger(v) ? String(v) : v.toFixed(1);
const pct = v => v == null || isNaN(v) ? "–" : (v * 100).toFixed(v < 0.1 && v > 0 ? 1 : 0) + "%";
const secs = v => v == null || isNaN(v) ? "–" : v < 10 ? v.toFixed(1) + "s" : Math.round(v) + "s";
const sum = (l, f) => l.reduce((s, x) => s + (f(x) || 0), 0);
const toDate = ts => new Date(ts.replace(" ", "T") + "Z");
// Every displayed date/time goes through fmtDate (DASHBOARD_DATE_FORMAT: eu 17/11/2026 16:34 | us 11/17/2026 4:34 PM | iso 2026-11-17 16:34; DASHBOARD_TZ).
// Options: date (default true), time, weekday ("Mon" prefix), day (false = month only), year (true/false; default: eu hides the current year, us/iso always show it), tz.
const _dfParts = (d, tz) => { const p = {}; for (const x of new Intl.DateTimeFormat("en-GB", { timeZone: tz, weekday: "short", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).formatToParts(d)) p[x.type] = x.value; return p; };
function fmtDate(d, o = {}) {
  const tz = o.tz || DASHBOARD_TZ, f = DASHBOARD_DATE_FORMAT, p = _dfParts(d, tz), out = [];
  if (o.weekday) out.push(p.weekday);
  if (o.date !== false) {
    const year = o.year === undefined ? (f !== "eu" || p.year !== _dfParts(new Date(), tz).year) : o.year, day = o.day !== false;
    const parts = f === "us" ? [p.month, day && p.day, year && p.year] : f === "iso" ? [year && p.year, p.month, day && p.day] : [day && p.day, p.month, year && p.year];
    out.push(parts.filter(Boolean).join(f === "iso" ? "-" : "/"));
  }
  if (o.time) { const h = +p.hour; out.push(f === "us" ? `${h % 12 || 12}:${p.minute} ${h < 12 ? "AM" : "PM"}` : `${p.hour}:${p.minute}`); }
  return out.join(" ");
}
const fmtTime = (d, o = {}) => fmtDate(d, { ...o, date: false, time: true });
// Label of a wall-clock bucket {day:"YYYY-MM-DD", hh, mm} (already in DASHBOARD_TZ): day buckets show the date, others the time.
const wallLabel = (p, unit) => { const d = new Date(`${p.day}T${p.hh}:${unit === "hour" ? "00" : p.mm}:00Z`); return unit === "day" ? fmtDate(d, { tz: "UTC", year: false }) : fmtTime(d, { tz: "UTC" }); };
const tlab = ts => { const d = toDate(ts);
  const dated = S.custom && S.span > 864e5;   // a free window over 24 h: "14:00" alone is ambiguous
  return (dated || S.period === "month") ? fmtDate(d, { time: true, year: false }) : S.period === "week" ? fmtDate(d, { date: false, weekday: true, time: true }) : fmtTime(d); };
const MEAS = {
  cost:   { name: "Spend",  f: m => m.cost || 0, fmt: fmt$ },
  calls:  { name: "Calls",  f: m => m.api_calls || 0, fmt: fmtN },
  tokens: { name: "Tokens", f: m => (m.tokens_in || 0) + (m.tokens_cache_read || 0) + (m.tokens_cache_write || 0) + (m.tokens_out || 0), fmt: fmtN },
};
// A chart that takes whatever height its card has left (cards of one row are as tall as the tallest one), at least minH.
// draw(host, height) fills `host` with one svg; it runs again when the plot's size changes, or on redraw(true) (returned). The svg is out of flow (.fill-plot in
// app.css), so a redraw can never change the height being measured.
function fillPlot(card, minH, draw) {
  card.style.display = "flex"; card.style.flexDirection = "column";
  const host = document.createElement("div"); host.className = "fill-plot"; host.style.flex = `1 0 ${minH}px`; card.appendChild(host);
  let drawn = "";
  const redraw = force => {
    const size = host.clientWidth + "x" + host.clientHeight;
    if ((size === drawn && force !== true) || !host.clientWidth) return;
    drawn = size; host.innerHTML = "";
    draw(host, Math.max(minH, host.clientHeight));
  };
  redraw();
  new ResizeObserver(() => redraw()).observe(host);
  return redraw;
}
const cacheRate = o => { const n = (o.tokens_cache_read || 0) + (o.tokens_cache_hit || 0), d = (o.tokens_in || 0) + (o.tokens_cache_read || 0) + (o.tokens_cache_write || 0); return d ? Math.min(1, n / d) : null; };

// model names: "OR-z-ai/glm-5.3-flash" -> "glm-5.3-flash"; same base on two providers gets the full provider name
const base = n => n.replace(/^[A-Z]{2}-/, "").replace(/-\d{8}$/, "").replace(/^[a-z0-9.-]+\//, "");
function providerFor(n) { const un = UNIVERSE[uniKey()]; return un && un.models.find(m => m.name === n)?.provider || ""; }
function identityLabel(n) { const provider = providerFor(n); return provider ? `${provider} · ${n}` : n; }
function disp(n) { if (GROUP_META.has(n)) return GROUP_META.get(n).label; const un = UNIVERSE[uniKey()], dup = un && un.models.filter(m => base(m.name) === base(n)).length > 1;
  return dup ? `${base(n)} · ${providerFor(n) || n.slice(0, 2)}` : base(n); }
const FAMILIES = [[/claude|opus|sonnet|haiku/, "Claude"], [/deepseek/, "DeepSeek"], [/glm/, "GLM"], [/qwen|qwq/, "Qwen"], [/gpt|^o\d/, "GPT"], [/gemini|gemma/, "Gemini"],
  [/llama/, "Llama"], [/mistral|mixtral|codestral|devstral|magistral/, "Mistral"], [/kimi/, "Kimi"], [/minimax/, "MiniMax"], [/grok/, "Grok"], [/nemotron/, "Nemotron"],
  [/^ling|^ring/, "Ling"], [/solar/, "Solar"], [/mimo/, "MiMo"], [/longcat/, "LongCat"], [/laguna/, "Laguna"], [/space-bunny/, "Space Bunny"], [/mercury/, "Mercury"], [/step-/, "Step"]];
const family = n => { const b = base(n).toLowerCase(); for (const [re, f] of FAMILIES) if (re.test(b)) return f; const t = b.split(/[-_.:]/)[0]; return t ? t[0].toUpperCase() + t.slice(1) : "Other"; };

// ============================ color registry ============================
// Model colour follows its canonical provider×model identity. Top-N ordering is separate.
let ONSCREEN = new Set(), TOP_ORDER = [], PAGE_COLORS = new Map();
// `ranked` = model names in display order (TOP_ORDER, ONSCREEN); `colorRanked` = the order that decides colours (default: same list).
// Colours are per page: pinned models first (rank order), then every other model takes the first palette slot not used yet.
// Past the palette length colours repeat; "Other" is always DEFAULT_COLOR.
function assignColors(ranked, colorRanked = ranked) {
  TOP_ORDER = ranked.slice(0, 8); ONSCREEN = new Set(TOP_ORDER);
  PAGE_COLORS = new Map();
  const pal = typeof COLOR_PALETTE !== "undefined" ? COLOR_PALETTE : [];
  const used = new Set();
  for (const n of colorRanked) {
    const pin = MODEL_COLORS[n] || MODEL_COLORS[base(n)];
    if (pin && !used.has(pin.toLowerCase())) { PAGE_COLORS.set(n, pin); used.add(pin.toLowerCase()); }
  }
  let free = 0;
  for (const n of colorRanked) {
    if (PAGE_COLORS.has(n) || !pal.length) continue;
    while (free < pal.length && used.has(pal[free].toLowerCase())) free++;
    const c = free < pal.length ? pal[free] : pal[PAGE_COLORS.size % pal.length];
    PAGE_COLORS.set(n, c); used.add(c.toLowerCase());
  }
}
const modelColor = n => GROUP_META.get(n)?.color || PAGE_COLORS.get(n) || MODEL_COLORS[n] || MODEL_COLORS[base(n)]
  || (typeof COLOR_PALETTE !== "undefined" && COLOR_PALETTE.length ? paletteFor(n) : DEFAULT_COLOR);
const colorOf = modelColor;
const slotOf = n => { const i = TOP_ORDER.indexOf(n); return i < 0 ? 99 : i; };
// ============================ Top N per chart ============================
// "Top [5|10|20|All] by <measure>" control. State: ONE localStorage key `v4.topN` = {"<page>:<block>": n}, 0 = All; absent = the default, TOPN_DEFAULT (10, button lit). Placeholders `<span class="topn" data-topn="<block>" data-by="cost">` are filled by topNFill().
// The page's renderPage() redraws after a click. The rest is always grouped into "Other", never hidden.
const TOPN_KEY = "v4.topN", TOPN_CHOICES = [5, 10, 20, 0], TOPN_DEFAULT = 10;
const topNPage = () => /money/.test(location.pathname) ? "money" : /cache/.test(location.pathname) ? "cache" : /health/.test(location.pathname) ? "health" : "scope";
const topNState = (() => { try { const m = JSON.parse(localStorage.getItem(TOPN_KEY) || "{}"); return m && typeof m === "object" && !Array.isArray(m) ? m : {}; } catch (e) { return {}; } })();
const topNSave = () => { try { Object.keys(topNState).length ? localStorage.setItem(TOPN_KEY, JSON.stringify(topNState)) : localStorage.removeItem(TOPN_KEY); } catch (e) { /* storage blocked: session only */ } };
const topNChosen = block => { const v = topNState[topNPage() + ":" + block]; return Number.isInteger(v) && v >= 0 ? v : null; };
// how many items to keep for a block: the chosen number, Infinity for All, else the chart's default
// A block may have its own default (4 for "Price per model"): `topN(block, 4)` and `data-default="4"` on the placeholder, which then gets an extra button for that number; `data-choices="8,16"` replaces the whole button list.
const topN = (block, dflt = TOPN_DEFAULT) => { const v = topNChosen(block); return v === null ? dflt : v === 0 ? Infinity : v; };
const topNLabel = block => { const n = topN(block); return n === Infinity ? "all, no Other" : `Top ${n} + Other`; };
// drop one page's choices (back to the default), used by the block settings "Reset this page"
function topNResetPage(page) { Object.keys(topNState).filter(k => k.startsWith(page + ":")).forEach(k => delete topNState[k]); topNSave(); }
// Chart switches kept across reloads: ONE localStorage key `v4.chartPrefs` = {"<chart>": {switch: value}}.
// chartPrefs(chart, defaults, allowed) -> state object; a stored value outside `allowed[switch]` falls back to the default. chartPrefsSave(chart, st) after each click.
const CHART_PREFS_KEY = "v4.chartPrefs";
const chartPrefsAll = () => { try { const m = JSON.parse(localStorage.getItem(CHART_PREFS_KEY) || "{}"); return m && typeof m === "object" && !Array.isArray(m) ? m : {}; } catch (e) { return {}; } };
function chartPrefs(chart, dflt, allowed = {}) {
  const got = chartPrefsAll()[chart] || {}, st = { ...dflt };
  for (const k of Object.keys(dflt)) if (k in got && (!allowed[k] || allowed[k].includes(got[k]))) st[k] = got[k];
  return st;
}
function chartPrefsSave(chart, st) { try { const m = chartPrefsAll(); m[chart] = { ...st }; localStorage.setItem(CHART_PREFS_KEY, JSON.stringify(m)); } catch (e) { /* storage blocked: this page load only */ } }
function topNFill(root = document) {
  root.querySelectorAll(".topn[data-topn]").forEach(box => {
    const dflt = +box.dataset.default || TOPN_DEFAULT, choices = box.dataset.choices ? box.dataset.choices.split(",").map(Number) : TOPN_CHOICES.includes(dflt) ? TOPN_CHOICES : [dflt, ...TOPN_CHOICES];
    const chosen = topNChosen(box.dataset.topn) ?? dflt;
    box.innerHTML = `Top <span class="seg" role="group" aria-label="Number of items shown, the rest is grouped in Other">${choices.map(n =>
      `<button type="button" data-n="${n}" class="${chosen === n ? "on" : ""}" aria-pressed="${chosen === n}">${n || "All"}</button>`).join("")}</span> by ${escHtml(box.dataset.by)}`;
  });
}
document.addEventListener("click", ev => {
  const b = ev.target.closest(".topn[data-topn] .seg button"); if (!b) return;
  topNState[topNPage() + ":" + b.closest(".topn").dataset.topn] = +b.dataset.n; topNSave();
  if (typeof renderPage === "function" && typeof P !== "undefined" && P) renderPage();
});
// Stable colours for non-model entities (colour follows the NAME, not the rank).
// The block below is replaced by the server with config.py constants (PROVIDER_COLORS, APP_COLORS, COLOR_PALETTE, ...).
/*__DASHBOARD_COLORS__*/
const nameHash = n => { let h = 0; for (const ch of String(n)) h = (h * 31 + ch.charCodeAt(0)) >>> 0; return h; };   // == config.color_index
const paletteFor = n => (typeof COLOR_PALETTE !== "undefined" ? COLOR_PALETTE[nameHash(n) % COLOR_PALETTE.length] : css("--c1"));
const providerColor = n => (typeof PROVIDER_COLORS !== "undefined" && PROVIDER_COLORS[n]) || paletteFor(n);
const appColor = n => (typeof APP_COLORS !== "undefined" && APP_COLORS[n]) || paletteFor(n);
// P.series = {cols, rows}: one additive row per non-empty (ts, app, provider, model). The page sums rows
// by any key and by ts (never by array position); means are rebuilt from the sums, never averaged.
const SERIES_ROWS = new WeakMap();
function seriesRows() {
  const s = P && P.series; if (!s) return [];
  if (!SERIES_ROWS.has(s)) SERIES_ROWS.set(s, s.rows.map(row => { const r = {}; s.cols.forEach((c, i) => r[c] = row[i]); return r; }));
  return SERIES_ROWS.get(s);
}
// Tables like cache_breaks name a model by provider + bare model; series rows carry the prefixed name ("AN-claude-..."), the key of colours and labels.
// prefixedModel(provider, model) finds that name in the series (prefix = text before the first "-"), else returns the bare model.
const PREFIXED = new WeakMap();
function prefixedModel(provider, model) {
  const s = P && P.series; if (!s) return model;
  if (!PREFIXED.has(s)) { const m = new Map(); for (const r of seriesRows()) m.set(r.provider + "|" + r.model.slice(r.model.indexOf("-") + 1), r.model); PREFIXED.set(s, m); }
  return PREFIXED.get(s).get(provider + "|" + model) || model;
}
// Map key -> Map ts -> summed value. keyFn(row) picks the group, valueFn(row) the number to add; null key skips the row.
function seriesBy(keyFn, valueFn) {
  const out = new Map();
  for (const r of seriesRows()) {
    const key = keyFn(r); if (key == null) continue;
    if (!out.has(key)) out.set(key, new Map());
    const byTs = out.get(key); byTs.set(r.ts, (byTs.get(r.ts) || 0) + (valueFn(r) || 0));
  }
  return out;
}
// ============================ grouping (App / Provider / Model) ============================
// Group keys of the last groupedModels() call: disp() and colorOf() answer for them, so a chart drawn from grouped
// rows (name = group key) labels and colours them without knowing about grouping. Keys never equal a model name.
const GROUP_META = new Map();
// Run draw(); the cards it adds to `box` get a grey note when the page grouping is not what they can show (`kept` = their own grouping).
function groupIgnored(dims, box, kept, draw) {
  const before = new Set(box.children); draw();
  dims = groupDims(dims); if (isModelView(dims)) return;
  for (const card of box.children) if (!before.has(card) && card.classList.contains("card"))
    card.insertAdjacentHTML("beforeend", `<p class="q group-note">Shown by ${kept}: Group by does not apply to this chart.</p>`);
}
// Run draw() with P.models replaced by the rows grouped by `dims` (provider × model = P.models as is), then restore it.
function withGroupedModels(dims, draw) {
  dims = groupDims(dims);
  if (isModelView(dims) || !P) return draw();
  const keep = P.models, keepDaily = P.daily; P.models = groupedModels(dims); P.daily = groupedDailyModels(dims);
  try { return draw(); } finally { P.models = keep; P.daily = keepDaily; }
}
// P.daily with each bucket's models[] regrouped by `dims`, rebuilt from the series table (additive columns; avg_latency and
// avg_prompt_tokens from their sums). The series carries no percentiles, so p95_latency is absent in a grouped bucket.
function groupedDailyModels(dims) {
  const per = new Map();
  for (const r of seriesRows()) {
    const key = groupOf(dims, r).key;
    if (!per.has(r.ts)) per.set(r.ts, new Map());
    const m = per.get(r.ts);
    if (!m.has(key)) m.set(key, { name: key, provider: r.provider, api_calls: 0, errors: 0, cost: 0, tokens_in: 0, tokens_out: 0, tokens_cache_read: 0, tokens_cache_hit: 0, tokens_cache_write: 0, tokens_reasoning: 0, latency_sum_s: 0, latency_count: 0 });
    const a = m.get(key);
    for (const k of ["api_calls", "errors", "cost", "tokens_in", "tokens_out", "tokens_cache_read", "tokens_cache_hit", "tokens_cache_write", "tokens_reasoning", "latency_sum_s", "latency_count"]) a[k] += r[k] || 0;
  }
  return (P.daily || []).map(b => ({ ...b, models: [...(per.get(b.ts) || new Map()).values()].map(a => ({ ...a,
    avg_latency: a.latency_count ? a.latency_sum_s / a.latency_count : 0,
    avg_prompt_tokens: a.api_calls ? (a.tokens_in + a.tokens_cache_read + a.tokens_cache_write) / a.api_calls : 0 })) }));
}
// A grouping = 1 to 3 of GROUP_DIMS, in that order. ["provider","model"] keys by the prefixed model name (the classic
// per-model view, model colours); ["model"] alone merges one model across providers (base name); every other mix keys
// by the joined parts. Old string dimensions map through GROUP_LEGACY.
const GROUP_DIMS = ["app", "provider", "model"];
const GROUP_LEGACY = { app: ["app"], provider: ["provider"], model: ["provider", "model"] };
const groupDims = g => { const d = Array.isArray(g) ? g : GROUP_LEGACY[g] || GROUP_LEGACY.model; const out = GROUP_DIMS.filter(x => d.includes(x)); return out.length ? out : GROUP_LEGACY.model; };
const isModelView = dims => dims.length === 2 && dims[0] === "provider" && dims[1] === "model";
const groupName = dims => dims.map(d => d === "app" ? "app" : d).join(" × ");
// Row (series row: app, provider, model) -> {key, label, color} under `dims`.
function groupOf(dims, r) {
  if (isModelView(dims)) return { key: r.model, label: `${r.provider || "unknown"} · ${base(r.model)}`, color: colorOf(r.model) };
  if (dims.length === 1 && dims[0] === "app") return { key: r.app, label: r.app, color: appColor(r.app) };
  if (dims.length === 1 && dims[0] === "provider") return { key: r.provider || "unknown", label: r.provider || "unknown", color: providerColor(r.provider || "unknown") };
  const parts = dims.map(d => d === "model" ? base(r.model) : d === "provider" ? (r.provider || "unknown") : r.app);
  const key = parts.join(" · ");
  return { key, label: key, color: dims.length === 1 ? colorOf(r.model) : paletteFor(key) };
}
// Page-level grouping switch: three toggle buttons, at least one stays on. State in localStorage `v4.groupBy.<page>`.
function groupLoad(page, fallback = GROUP_LEGACY.model) {
  try { const v = JSON.parse(localStorage.getItem("v4.groupBy." + page)); if (Array.isArray(v)) return groupDims(v); } catch (e) {}
  return fallback.slice();
}
function groupPicker(host, page, dims, onChange) {
  host.innerHTML = `<span class="gp-lab">Group by</span>` + GROUP_DIMS.map(d => `<button type="button" class="gp-btn" data-dim="${d}" aria-pressed="${dims.includes(d)}">${d[0].toUpperCase() + d.slice(1)}</button>`).join("");
  host.classList.add("group-pick");
  host.querySelectorAll(".gp-btn").forEach(b => b.onclick = () => {
    const d = b.dataset.dim, on = dims.includes(d);
    if (on && dims.length === 1) return;   // at least one dimension
    dims = groupDims(on ? dims.filter(x => x !== d) : [...dims, d]);
    host.querySelectorAll(".gp-btn").forEach(x => x.setAttribute("aria-pressed", dims.includes(x.dataset.dim)));
    try { localStorage.setItem("v4.groupBy." + page, JSON.stringify(dims)); } catch (e) {}
    onChange(dims);
  });
}
// Model-shaped rows grouped by `dims`, for charts that read per-model aggregates (scores, latency, prices).
// Source = periods[p].apps[app].models (one row per app × provider × model). A group of one source row keeps it as is
// (exact); a merged group sums counts, tokens and cost and takes call-weighted means of the rest, so its percentiles,
// medians and list rates are approximate (`merged` = number of source rows). Each row gets {name: key, label, color}.
const GROUP_SUM = ["api_calls", "requests", "errors", "errors_4xx", "errors_5xx", "cost", "cost_in", "cost_out", "cost_cache_read", "cost_cache_write", "cost_unsplit",
  "actual_cost", "estimated_cost", "actual_calls", "estimated_calls", "unpriced_calls", "free_calls", "incomplete_calls", "reasoning_calls", "rate_limited", "outages",
  "tokens", "tokens_in", "tokens_in_uncached", "tokens_out", "tokens_out_reporting", "tokens_reasoning", "tokens_cache_read", "tokens_cache_hit", "tokens_cache_write", "total_dur_s", "total_out"];
const GROUP_MEAN = ["avg_latency", "p95_latency", "lat_avg_ms", "lat_p50_ms", "lat_p90_ms", "lat_p95_ms", "lat_max_ms", "tps_median", "tps_p95", "tps_overall", "throughput_tok_s",
  "slow_rate", "incomplete_rate", "in_per_mtok", "out_per_mtok", "cache_read_per_mtok", "cache_write_per_mtok", "tps_per_dollar", "avg_prompt_tokens", "avg_request_msgs", "context_length"];
function groupedModels(dimension) {
  const dims = groupDims(dimension), groups = new Map();
  for (const [app, entry] of Object.entries(P.apps || {})) for (const m of entry.models || []) {
    const g = groupOf(dims, { app, provider: m.provider, model: m.name });
    if (!groups.has(g.key)) groups.set(g.key, { g, rows: [], id: { app: dims.includes("app") ? app : "", provider: dims.includes("provider") ? m.provider : "", model: dims.includes("model") ? m.name : "" } });
    groups.get(g.key).rows.push(m);
  }
  const out = [];
  for (const { g, rows, id } of groups.values()) {
    let row;
    if (rows.length === 1) row = { ...rows[0] };
    else {
      row = { provider: [...new Set(rows.map(r => r.provider))].join(", "), price_source: rows.some(r => r.price_source === "unknown") ? "unknown" : rows[0].price_source };
      for (const k of GROUP_SUM) row[k] = rows.reduce((a, r) => a + (r[k] || 0), 0);
      for (const k of GROUP_MEAN) { let w = 0, v = 0, any = false;
        for (const r of rows) if (r[k] != null) { any = true; const c = r.api_calls || 0; w += c; v += r[k] * c; }
        row[k] = any ? (w ? v / w : null) : null; }
    }
    // id = the group's own app / provider / model ("" when that dimension is off; model = a prefixed name of the group)
    out.push(Object.assign(row, { name: g.key, label: g.label, color: g.color, merged: rows.length, src: rows, id }));
  }
  const pal = typeof COLOR_PALETTE !== "undefined" ? COLOR_PALETTE : [];
  if (pal.length && (dims.length > 1 && !isModelView(dims) || dims[0] === "model" && dims.length === 1))
    [...out].sort((a, b) => (b.cost || 0) - (a.cost || 0) || b.api_calls - a.api_calls || a.name.localeCompare(b.name)).forEach((e, i) => e.color = pal[i % pal.length]);
  GROUP_META.clear();   // provider × model keys are model names: they keep the page's own model colours and labels
  if (!isModelView(dims)) for (const r of out) GROUP_META.set(r.name, { label: r.label, color: r.color });
  return out;
}
// Build chart series from the series table (one row per ts, app, provider, model), grouped by `dimension`
// (a GROUP_DIMS list or a legacy string). Buckets are aligned by timestamp, never by position.
function groupedDaily(dimension, measure) {
  const dims = groupDims(dimension);
  const byTs = new Map((P.daily || []).map(bucket => [bucket.ts, bucket]));
  const ents = new Map();
  for (const r of seriesRows()) {
    const g = groupOf(dims, r), v = measure.f(r) || 0;
    if (!byTs.has(r.ts)) byTs.set(r.ts, { ts: r.ts });
    if (!ents.has(g.key)) ents.set(g.key, { ...g, total: 0, byTs: new Map() });
    const e = ents.get(g.key); e.total += v; e.byTs.set(r.ts, (e.byTs.get(r.ts) || 0) + v);
  }
  const buckets = [...byTs.values()].sort((a, b) => a.ts.localeCompare(b.ts));
  const entities = [...ents.values()].map(e => ({ key: e.key, total: e.total, label: e.label, color: e.color, values: buckets.map(b => e.byTs.get(b.ts) || 0) }));
  // Mixed keys (not one plain dimension): hash colours collide, so hand out palette slots by size, biggest first.
  const pal = typeof COLOR_PALETTE !== "undefined" ? COLOR_PALETTE : [];
  if (pal.length && (dims.length > 1 && !isModelView(dims) || dims[0] === "model" && dims.length === 1))
    [...entities].sort((a, b) => b.total - a.total || a.key.localeCompare(b.key)).forEach((e, i) => e.color = pal[i % pal.length]);
  return { buckets, total: measure === MEAS.calls ? P.totals.api_calls || 0 : P.totals.cost || 0, entities, dims };
}
// HTTP status codes are semantic: 429 warn, 5xx crit, other 4xx serious, network/timeout/anything else muted.
const statusColor = n => { const c = +n; return c === 429 ? css("--warn") : c >= 500 && c < 600 ? css("--crit") : c >= 400 && c < 500 ? css("--serious") : css("--muted"); };
const SHAPES = ["circle", "square", "triangle"];   // secondary encoding for the 3 picks (radar/scatter are all-pairs forms)

// ============================ svg / tooltip ============================
const el = (tag, a, parent) => { const e = document.createElementNS(NS, tag); for (const k in a) if (a[k] != null) e.setAttribute(k, a[k]); parent && parent.appendChild(e); return e; };
const tip = $("tip");
function hover(node, html, model) {
  node.addEventListener("mousemove", ev => {
    const content = typeof html === "function" ? html() : html;
    tip.innerHTML = model ? `${content}<br><span style="color:var(--muted)">${escHtml(identityLabel(model))}</span>` : content; tip.style.display = "block";
    const x = ev.clientX + 16 + tip.offsetWidth > innerWidth ? ev.clientX - tip.offsetWidth - 16 : ev.clientX + 16;
    tip.style.left = x + "px"; tip.style.top = Math.min(ev.clientY + 12, innerHeight - tip.offsetHeight - 8) + "px";
    if (model) spotlight(model);
  });
  node.addEventListener("mouseleave", () => { tip.style.display = "none"; if (model) spotlight(null); });
}
const escHtml = s => String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
// Small ↗ link from a table row to another page, same time window, filtered on f = {apps, providers, models} (each a name or a list).
// The target page's own pills are replaced by f; a group not in f = all. Clicking it never triggers the row's own click.
function goLink(path, f, title) {
  const u = new URL(location.href); u.pathname = path;
  for (const g of ["apps", "providers", "models", "picks"]) u.searchParams.delete(g);
  for (const [g, v] of Object.entries(f)) if (v != null && v !== "") u.searchParams.set(g, [].concat(v).join(","));
  return `<a class="golink" href="${escHtml(u.pathname + u.search)}" title="${escHtml(title)}" aria-label="${escHtml(title)}" onclick="event.stopPropagation()">↗</a>`;
}
function spotlight(m) { document.querySelectorAll("[data-m]").forEach(e => e.classList.toggle("dim", !!m && e.dataset.m !== m)); }
function marker(svg, shape, x, y, r, fill, ring) {
  const a = { fill, stroke: ring, "stroke-width": 2 };
  if (shape === "square") return el("rect", { ...a, x: x - r, y: y - r, width: 2 * r, height: 2 * r, rx: 1.5 }, svg);
  if (shape === "triangle") return el("path", { ...a, d: `M${x},${y - r * 1.2} L${x + r * 1.1},${y + r * .8} L${x - r * 1.1},${y + r * .8} Z` }, svg);
  return el("circle", { ...a, cx: x, cy: y, r }, svg);
}
const shapeGlyph = (i, c) => i === 1 ? `<span style="display:inline-block;width:9px;height:9px;background:${c};border-radius:1.5px"></span>`
  : i === 2 ? `<span style="display:inline-block;width:0;height:0;border-left:5px solid transparent;border-right:5px solid transparent;border-bottom:9px solid ${c}"></span>`
  : `<span style="display:inline-block;width:9px;height:9px;background:${c};border-radius:50%"></span>`;

// ============================ health / value scores + heat colour (scope studio, app x model table) ============================
const logT = (v, lo, hi) => (v <= 0 ? 0 : Math.max(0, Math.min(1, (Math.log10(v) - Math.log10(lo)) / (Math.log10(hi) - Math.log10(lo)))));
function moneyHealth(o) {   // health score used by the Money and Health charts
  const req = o.requests || o.api_calls || 0, avgLat = o.avg_latency || 0;
  const jitter = (o.jitter !== undefined) ? o.jitter : ((o.p95_latency || 0) - avgLat);
  const tps = o.tps || o.tps_median || o.throughput_tok_s || 0;
  const errRate = req > 0 ? (o.errors || 0) / req * 100 : 0;
  const cached = (o.tokens_cache_read || 0) + (o.tokens_cache_hit || 0);
  const denom = (o.tokens_in || 0) + (o.tokens_cache_read || 0) + (o.tokens_cache_write || 0);
  const cacheHit = denom > 0 ? Math.max(0, Math.min(1, cached / denom)) * 100 : 0;
  const slow = (o.slow_rate || 0) > 1 ? (o.slow_rate || 0) / 100 : (o.slow_rate || 0);
  const abs50 = v => Math.max(0, Math.min(1, v / 50));
  const spokes = [abs50(avgLat)];
  if (o.p95_latency || o.jitter !== undefined) spokes.push(abs50(jitter));
  if (tps) spokes.push(1 - Math.max(0, Math.min(1, tps / 100)));
  spokes.push(abs50(errRate));
  if (cacheHit > 0) spokes.push(1 - Math.max(0, Math.min(1, cacheHit / 100)));
  spokes.push(abs50(slow * 100));
  const mean = spokes.reduce((a, b) => a + b, 0) / spokes.length;
  return { health: 0.5 * mean + 0.5 * Math.max(...spokes), spokes };
}
// Fixed 6-axis view of the same normalisations, for the radar (goodness 0..1, outward = good; null = not measurable)
const HEALTH_AXES = [
  ["Latency", m => 1 - Math.min(1, (m.avg_latency || 0) / 50), m => secs(m.avg_latency) + " avg", "avg latency, 0 … 50 s"],
  ["Steadiness", m => m.p95_latency ? 1 - Math.min(1, Math.max(0, m.p95_latency - (m.avg_latency || 0)) / 50) : null, m => secs(Math.max(0, (m.p95_latency || 0) - (m.avg_latency || 0))) + " p95 − avg", "jitter = p95 − avg, 0 … 50 s"],
  ["Speed", m => (m.tps_median || m.throughput_tok_s) ? Math.min(1, (m.tps_median || m.throughput_tok_s) / 100) : null, m => Math.round(m.tps_median || m.throughput_tok_s || 0) + " tok/s", "median tok/s, 0 … 100"],
  ["No errors", m => 1 - Math.min(1, (m.errors || 0) / Math.max(1, m.api_calls) * 100 / 50), m => pct((m.errors || 0) / Math.max(1, m.api_calls)) + " errors", "error rate, 0 … 50 %"],
  ["Cache", m => cacheRate(m), m => pct(cacheRate(m)) + " cached", "cache read ÷ prompt, 0 … 100 %"],
  ["Not slow", m => 1 - Math.min(1, ((m.slow_rate || 0) > 1 ? m.slow_rate / 100 : (m.slow_rate || 0)) * 100 / 50), m => pct((m.slow_rate || 0) > 1 ? m.slow_rate / 100 : m.slow_rate) + " slow (>15s)", "slow-call rate, 0 … 50 %"],
];
const VALUE_AXES = [
  ["List $ in", m => m.unpriced_calls || m.in_per_mtok == null ? null : m.in_per_mtok ? 1 - logT(m.in_per_mtok, 0.05, 15) : (m.free_calls === m.api_calls ? 1 : null), m => m.unpriced_calls || m.in_per_mtok == null ? "unpriced" : m.in_per_mtok ? "$" + m.in_per_mtok + " / 1M in" : (m.free_calls === m.api_calls ? "free" : "zero observed cost"), "1 − log(0.05 … 15 $/1M); free = 1; unknown rates unavailable"],
  ["List $ out", m => m.unpriced_calls || m.out_per_mtok == null ? null : m.out_per_mtok ? 1 - logT(m.out_per_mtok, 0.1, 75) : (m.free_calls === m.api_calls ? 1 : null), m => m.unpriced_calls || m.out_per_mtok == null ? "unpriced" : m.out_per_mtok ? "$" + m.out_per_mtok + " / 1M out" : (m.free_calls === m.api_calls ? "free" : "zero observed cost"), "1 − log(0.10 … 75 $/1M); free = 1; unknown rates unavailable"],
  ["Paid $/1M", m => { const e = effPrice(m); return e == null ? null : e ? 1 - logT(e, 0.005, 20) : (m.free_calls === m.api_calls ? 1 : null); }, m => { const e = effPrice(m); return e == null ? "unpriced" : e ? "$" + e.toFixed(3) + " / 1M paid" : "zero observed cost"; }, "observed spend incl. cache, 1 − log(0.005 … 20); zero observed cost is not a tariff; unknown rates unavailable"],
  ["Cache hit", m => cacheRate(m) ?? 0, m => pct(cacheRate(m)) + " cached", "linear 0 … 100 %"],
  ["tok/s per $", m => m.unpriced_calls ? null : m.tps_per_dollar ? logT(m.tps_per_dollar, 1e5, 1e9) : (m.free_calls === m.api_calls ? 1 : null), m => m.unpriced_calls ? "unpriced" : m.tps_per_dollar ? fmtN(m.tps_per_dollar) + " tok/s per $" : (m.free_calls === m.api_calls ? "free" : m.price_source === "unknown" ? "unpriced" : "–"), "log(1e5 … 1e9); verified free = 1; unknown unavailable"],
  ["Low waste", m => 1 - Math.min(1, ((m.errors || 0) + (m.incomplete_calls || 0)) / Math.max(1, m.api_calls) / 0.2), m => pct(((m.errors || 0) + (m.incomplete_calls || 0)) / Math.max(1, m.api_calls)) + " wasted", "(errors + incomplete) ÷ calls, 0 … 20 %"],
];
// $ per 1M tokens actually paid: cost over every token (in + out + cache read + cache write); null when there are no tokens
function effPrice(m) { const t = (m.tokens_in || 0) + (m.tokens_cache_read || 0) + (m.tokens_cache_write || 0) + (m.tokens_out || 0); return t && m.price_source !== "unknown" && !(m.unpriced_calls > 0) ? (m.cost || 0) / t * 1e6 : null; }
const healthScore = m => Math.round(100 - moneyHealth(m).health * 100);
function valueScore(m) { const bad = VALUE_AXES.map(a => a[1](m)).filter(v => v != null).map(v => 1 - v); return bad.length ? Math.round(100 - (0.5 * bad.reduce((x, y) => x + y, 0) / bad.length + 0.5 * Math.max(...bad)) * 100) : null; }
const scoreCls = s => s >= 70 ? ["good", "●"] : s >= 50 ? ["warn", "▲"] : ["serious", "✕"];
function glyph(svg, g, score) {
  const c = +svg.getAttribute("width") / 2, R = c - 3, n = g.length, pt = (i, v) => { const a = -Math.PI / 2 + i / n * 2 * Math.PI; return [c + Math.cos(a) * R * v, c + Math.sin(a) * R * v]; };
  el("polygon", { points: g.map((_, i) => pt(i, 1).join(",")).join(" "), fill: "none", stroke: css("--axis") }, svg);
  const col = css("--" + scoreCls(score)[0]);
  if (g.every(v => v != null)) {
    el("polygon", { points: g.map((v, i) => pt(i, Math.max(.06, v)).join(",")).join(" "), fill: col, "fill-opacity": .3, stroke: col, "stroke-width": 1.3 }, svg);
    return;
  }
  // Missing Value axes stay visibly unavailable; do not close a partial shape through the center.
  g.forEach((v, i) => {
    const next = (i + 1) % n;
    if (v != null && g[next] != null) {
      const [x1, y1] = pt(i, Math.max(.06, v)), [x2, y2] = pt(next, Math.max(.06, g[next]));
      el("line", { x1, y1, x2, y2, stroke: col, "stroke-width": 1.5 }, svg);
    }
    if (v == null) {
      const [x1, y1] = pt(i, .76), [x2, y2] = pt(i, 1);
      el("line", { x1, y1, x2, y2, stroke: css("--muted"), "stroke-dasharray": "2 2" }, svg);
      const [x, y] = pt(i, 1);
      const mark = el("text", { x, y: y + 3, "text-anchor": "middle", fill: css("--muted"), "font-size": 8 }, svg);
      mark.textContent = "?";
    } else {
      const [x, y] = pt(i, Math.max(.06, v));
      el("circle", { cx: x, cy: y, r: 1.6, fill: col }, svg);
    }
  });
}
// Heat colour: t 0 = good (green) .. 1 = bad (red), quantised to HEAT_STEPS steps. Tint = see-through (cell background);
// solid = opaque (bars). null / NaN -> "" (no colour).
const HEAT_STEPS = 20;
const heatHue = t => Math.round(135 - 135 * Math.min(HEAT_STEPS - 1, Math.max(0, Math.floor(t * HEAT_STEPS))) / (HEAT_STEPS - 1));
function heatColor(t, solid) {
  if (t == null || isNaN(t)) return "";
  const hue = heatHue(t);
  return solid ? `hsl(${hue} 62% 46%)` : `hsl(${hue} 70% 50% / .3)`;
}
// Text heat colour (same hues and saturation as the bars): the number itself is coloured, no cell background.
// Lightness depends on the hue only, so the text keeps >= 4.8:1 on the page, surface and raise colours in both themes.
// [hue, lightness] anchors, hue ascending, linear in between. Dark: the bar's 46 % except the reds, lighter.
// Light: darker than the bar (yellow at 46 % is 1.7:1 on white); yellow ends up olive-brown there.
const HEAT_TEXT_L_DARK = [[0, 66], [12, 61], [24, 54], [36, 47], [135, 47]];
const HEAT_TEXT_L_LIGHT = [[0, 46], [12, 42], [24, 37], [36, 32], [48, 28], [60, 25], [78, 26], [135, 28]];
function heatTextL(hue, light) {
  const a = light ? HEAT_TEXT_L_LIGHT : HEAT_TEXT_L_DARK;
  for (let i = 1; i < a.length; i++) if (hue <= a[i][0]) { const [h0, l0] = a[i - 1], [h1, l1] = a[i]; return l0 + (l1 - l0) * (hue - h0) / (h1 - h0); }
  return a[a.length - 1][1];
}
function heatText(t) {
  if (t == null || isNaN(t)) return "";
  const light = document.body.dataset.theme === "light", hue = heatHue(t);
  return `hsl(${hue} 62% ${heatTextL(hue, light).toFixed(1)}%)`;
}

// ============================ controls ============================
function seg(id, attr, val, fn) { document.querySelectorAll(`#${id} button`).forEach(b => { b.classList.toggle("on", b.dataset[attr] === val); b.onclick = () => { document.querySelectorAll(`#${id} button`).forEach(x => x.classList.toggle("on", x === b)); fn(b.dataset[attr]); }; }); }

// ============================ time navigation ============================
// Calendar periods (DASHBOARD_TZ) for day/week/month; h1/h3 stay rolling (no arrows, no offset param).
const CAL = ["day", "week", "month"];
function windowLabel(meta, period, offset) {
  if (!meta || !meta.window_start) return "";
  const start = new Date(meta.window_start);
  if (period === "day") return offset === 0 ? "Today" : fmtDate(start, { weekday: true });
  if (period === "week") return offset === 0 ? "This week" : fmtDate(start) + " \u2192 " + fmtDate(new Date(new Date(meta.window_end) - 12 * 3600e3));
  return offset === 0 ? "This month" : fmtDate(start, { day: false, year: true });
}
// Calendar date in DASHBOARD_TZ (YYYY-MM-DD) of an instant; picker value <-> offset conversion is pure calendar arithmetic (UTC midnight of that date).
const localYmd = d => d.toLocaleDateString("sv-SE", { timeZone: DASHBOARD_TZ });
const ymdDays = s => Date.parse(s + "T00:00:00Z") / 864e5;
function offsetForDate(picked, period, today = localYmd(new Date())) {
  if (!picked || picked > today) return 0;
  if (period === "day") return Math.round(ymdDays(today) - ymdDays(picked));
  if (period === "week") { const mon = s => ymdDays(s) - ((new Date(s + "T00:00:00Z").getUTCDay() + 6) % 7); return Math.round((mon(today) - mon(picked)) / 7); }
  return (+today.slice(0, 4) - +picked.slice(0, 4)) * 12 + (+today.slice(5, 7) - +picked.slice(5, 7));
}
// Request params of the current window: from/to in Custom mode, else period (+ offset for calendar periods).
function winParams() {
  const q = new URLSearchParams();
  if (S.custom) { q.set("from", S.custom.from); q.set("to", S.custom.to); return q; }
  q.set("period", S.period); if (CAL.includes(S.period)) q.set("offset", S.offset);
  return q;
}
// Extra request parameters a page adds to every dashboard request (the cache page asks for cache_hits=1): pageParam(name, value); null removes it.
const PAGE_PARAMS = {};
const pageParam = (k, v) => { if (v == null) delete PAGE_PARAMS[k]; else PAGE_PARAMS[k] = String(v); };
const PERIOD_IDS = ["h1", "h3", "day", "week", "month"];
// URL -> state (from/to win over period/offset)
function restoreWindow(q) {
  if (q.get("from") && q.get("to")) { S.custom = { from: q.get("from"), to: q.get("to") }; S.offset = 0; if (PERIOD_IDS.includes(q.get("period"))) S.period = q.get("period"); return; }
  S.custom = null;
  if (q.get("period")) S.period = q.get("period");
  S.offset = CAL.includes(S.period) ? Math.max(0, parseInt(q.get("offset"), 10) || 0) : 0;
}
// state -> URL params
function writeWindow(u) {
  if (S.custom) { u.searchParams.set("from", S.custom.from); u.searchParams.set("to", S.custom.to); u.searchParams.delete("period"); u.searchParams.delete("offset"); return; }
  u.searchParams.delete("from"); u.searchParams.delete("to"); u.searchParams.set("period", S.period);
  if (CAL.includes(S.period) && S.offset > 0) u.searchParams.set("offset", S.offset); else u.searchParams.delete("offset");
}
// Lit the tab of the active period, or the Custom button (no tab) in Custom mode.
function markPeriod() {
  document.querySelectorAll("#period button").forEach(b => b.classList.toggle("on", !S.custom && b.dataset.p === S.period));
  const c = $("custom"); if (c) c.classList.toggle("on", !!S.custom);
}
// Date + time in DASHBOARD_TZ (eu: "12/11 14:00", year added when it is not the current one). `tz` lets a raw local string be shown as typed.
const stampLabel = (d, tz = DASHBOARD_TZ) => fmtDate(d, { time: true, tz });
function customLabel(meta) {
  if (meta && meta.window_start && meta.window_end) return stampLabel(new Date(meta.window_start)) + " \u2192 " + stampLabel(new Date(meta.window_end));
  const part = s => /Z$/.test(s) && !isNaN(Date.parse(s)) ? stampLabel(new Date(s)) : /^\d{4}-\d\d-\d\dT\d\d:\d\d/.test(s) ? stampLabel(new Date(Date.parse(s.slice(0, 16) + "Z")), "UTC") : s;   // not loaded yet: show the typed value
  return part(S.custom.from) + " \u2192 " + part(S.custom.to);
}
// "15m" -> "15 minutes", "1h" -> "hour", "day" -> "day"
const granWord = g => { const m = /^(\d+)([smh])$/.exec(g || ""); if (!m) return g === "day" ? "day" : "bucket";
  const u = { s: "second", m: "minute", h: "hour" }[m[2]]; return m[1] === "1" ? u : m[1] + " " + u + "s"; };
let LAST_META = null;
function renderTimeNav(meta) {
  if (typeof syncBarPeriod === "function") setTimeout(syncBarPeriod, 0);   // sticky bar button text (filters.js), after S is up to date
  if (meta) { LAST_META = meta; S.gran = meta.granularity || null; if (S.custom && meta.window_start) S.span = Date.parse(meta.window_end) - Date.parse(meta.window_start); }
  markPeriod();
  const arrows = ["tprev", "tnext", "tdate"].map($);
  if (S.custom) { $("tnav").hidden = false; arrows.forEach(e => e.hidden = true); $("tlabel").textContent = customLabel(meta); return; }
  arrows.forEach(e => e.hidden = false);
  const on = CAL.includes(S.period); $("tnav").hidden = !on; if (!on) return;
  $("tnext").disabled = S.offset === 0; if (meta) $("tlabel").textContent = windowLabel(meta, S.period, S.offset);
  $("tdate").max = localYmd(new Date()); if (meta && meta.window_start) $("tdate").value = localYmd(new Date(meta.window_start));
}

// ============================ zoom by selection ============================
// Dragging on a time chart sets a Custom window (S.custom, from/to in the URL): the whole page reloads on it, nothing is zoomed visually.
// Each zoom first pushes the state it leaves, {period, offset, custom}, on a stack kept in sessionStorage (survives reload and page changes).
// "Reset zoom" (header) or a double-click on a zoomable chart pops one level; a period tab or the picker's Apply empties the stack.
const ZOOM_KEY = "v4.zoomStack";
let zoomMem = [];   // fallback when sessionStorage is blocked
const zoomStack = () => { try { const a = JSON.parse(sessionStorage.getItem(ZOOM_KEY) || "[]"); return Array.isArray(a) ? a : []; } catch (e) { return zoomMem; } };
function zoomSave(a) {
  zoomMem = a;
  try { a.length ? sessionStorage.setItem(ZOOM_KEY, JSON.stringify(a)) : sessionStorage.removeItem(ZOOM_KEY); } catch (e) { /* storage blocked: this page load only */ }
  const b = $("zseg"); if (b) b.hidden = !a.length;
  const r = $("zbar"); if (r) r.hidden = !a.length;   // Reset zoom in the sticky scope bar (filters.js)
}
const zoomClear = () => zoomSave([]);
// Same steps as picking a Custom window or a period tab: new window -> URL -> reload.
function windowChanged() { delete UNIVERSE[uniKey()]; syncUrl(); renderTimeNav(null); load(); }
function zoomPop() {
  const st = zoomStack(), e = st.pop(); if (!e) return;
  zoomSave(st);
  S.period = PERIOD_IDS.includes(e.period) ? e.period : S.period; S.offset = CAL.includes(S.period) ? Math.max(0, +e.offset || 0) : 0;
  S.custom = e.custom && e.custom.from && e.custom.to ? { from: e.custom.from, to: e.custom.to } : null;
  windowChanged();
}
// ISO UTC with Z of a bucket start ("YYYY-MM-DD HH:MM[:SS]" or "YYYY-MM-DD"), no milliseconds.
const bucketIso = ts => /^\d{4}-\d\d-\d\d$/.test(ts) ? ts + "T00:00:00Z" : toDate(ts).toISOString().replace(/\.\d+Z$/, "Z");
async function zoomTo(buckets, lo, hi) {
  const from = bucketIso(buckets[lo].ts);
  const to = buckets[hi + 1] ? bucketIso(buckets[hi + 1].ts)
    : (LAST_META && LAST_META.window_end ? new Date(LAST_META.window_end) : new Date()).toISOString().replace(/\.\d+Z$/, "Z");
  if (Date.parse(from) >= Date.parse(to)) return;
  const bad = await probeWindow(from, to);   // the server refuses windows under a minute or starting in the future
  if (bad) { $("upd").textContent = "Cannot zoom there: " + bad; return; }
  zoomSave([...zoomStack(), { period: S.period, offset: S.offset, custom: S.custom }]);
  S.custom = { from, to }; S.offset = 0;
  windowChanged();
}
// zoomBrush(svg, hit, buckets, indexAt, xLeftOf, xRightOf, top, ph): makes a time chart zoomable. Call it right after
// crosshairSync.register(...), once the chart is drawn. Arguments: svg = chart svg (the band is drawn in it); hit = the transparent
// rect over the plot area; buckets = the chart's buckets, objects with .ts (UTC bucket start, e.g. P.daily); indexAt(ev) = bucket index
// under the mouse (the crosshair's function); xLeftOf(i) / xRightOf(i) = left / right edge of bucket i in svg px; top, ph = plot top and height.
// A plain click or a drag under 5 px does nothing (tooltip and crosshair keep working); Esc or leaving the chart cancels a drag; double-click resets one level.
function zoomBrush(svg, hit, buckets, indexAt, xLeftOf, xRightOf, top, ph) {
  if (!buckets.length) return;
  hit.style.cursor = "crosshair"; hit.dataset.zoom = "true";
  let start = null, x0 = 0, band = null;
  const onKey = ev => { if (ev.key === "Escape") stop(); };
  const stop = () => { start = null; if (band) { band.forEach(n => n.remove()); band = null; } document.removeEventListener("keydown", onKey); };
  const draw = (a, b) => {
    const xa = xLeftOf(Math.min(a, b)), xb = xRightOf(Math.max(a, b));
    if (!band) band = [el("rect", { y: top, height: ph, fill: css("--ink"), opacity: .08, "pointer-events": "none", "data-zoom-band": "shade" }, svg),
      ...[0, 1].map(() => el("line", { y1: top, y2: top + ph, stroke: css("--ink2"), "pointer-events": "none", "data-zoom-band": "edge" }, svg))];
    band[0].setAttribute("x", xa); band[0].setAttribute("width", Math.max(1, xb - xa));
    [xa, xb].forEach((x, k) => { band[k + 1].setAttribute("x1", x); band[k + 1].setAttribute("x2", x); });
  };
  hit.addEventListener("mousedown", ev => {
    if (ev.button !== 0) return;
    start = indexAt(ev); x0 = ev.clientX; ev.preventDefault();   // no text selection while dragging
    document.addEventListener("keydown", onKey);
  });
  hit.addEventListener("mousemove", ev => { if (start != null && Math.abs(ev.clientX - x0) >= 5) draw(start, indexAt(ev)); });
  hit.addEventListener("mouseup", ev => {
    if (start == null) return;
    const a = start, b = indexAt(ev), moved = Math.abs(ev.clientX - x0) >= 5;
    stop();
    if (moved) zoomTo(buckets, Math.min(a, b), Math.max(a, b));
  });
  hit.addEventListener("mouseleave", stop);
  hit.addEventListener("dblclick", zoomPop);
}

// ============================ custom period picker ============================
// Popover under the Custom button: From / To (datetime-local, DASHBOARD_TZ wall clock) + shortcuts. Apply checks from < to, asks the server
// (a 400 is shown in the panel, state untouched), then hands {from, to} to the page's commit(). Esc / click outside closes without changes.
const CUSTOM_SHORTCUTS = [["24h", "Last 24h"], ["7d", "Last 7 days"], ["30d", "Last 30 days"], ["month", "This month"], ["prev", "Previous month"]];
const localInput = d => d.toLocaleString("sv-SE", { timeZone: DASHBOARD_TZ, hourCycle: "h23" }).slice(0, 16).replace(" ", "T");
function shortcutRange(k, now = new Date()) {
  const end = localInput(new Date(now.getTime() + 60e3)), cur = localInput(now), first = cur.slice(0, 8) + "01T00:00";   // to = next minute: the server clamps it to now
  if (k === "24h" || k === "7d" || k === "30d") return [localInput(new Date(now.getTime() - { "24h": 1, "7d": 7, "30d": 30 }[k] * 864e5)), end];
  if (k === "month") return [first, end];
  let y = +cur.slice(0, 4), m = +cur.slice(5, 7) - 1; if (m < 1) { m = 12; y--; }
  return [`${y}-${String(m).padStart(2, "0")}-01T00:00`, first];
}
async function probeWindow(from, to) {   // null when the server accepts the window, else its message
  try {
    const r = await fetch("/api/prices?" + new URLSearchParams({ from, to }));
    if (r.ok) return null;
    return (await r.json().catch(() => ({}))).error || "Server refused this window (HTTP " + r.status + ").";
  } catch (e) { return "Could not reach the server."; }
}
function rangeSummary(from, to) {   // duration only, e.g. "5 days 9 h"; both strings are wall clock in one zone
  const ok = v => /^\d{4}-\d\d-\d\dT\d\d:\d\d/.test(v || "");
  if (!ok(from) || !ok(to)) return "Pick From and To";
  const ms = v => Date.UTC(+v.slice(0, 4), +v.slice(5, 7) - 1, +v.slice(8, 10), +v.slice(11, 13), +v.slice(14, 16));
  const a = ms(from), b = ms(to);
  if (a >= b) return "Pick From and To";
  const mins = Math.round((b - a) / 60000), d = Math.floor(mins / 1440), h = Math.floor(mins % 1440 / 60), m = mins % 60;
  const dur = d ? `${d} ${d === 1 ? "day" : "days"}${h ? " " + h + " h" : ""}` : h ? `${h} h${m ? " " + m + " min" : ""}` : `${m} min`;
  return dur;
}
function mountCustomPicker(commit) {
  const pop = $("cpop"), btn = $("custom"), err = t => { $("cerr").textContent = t || ""; };
  const sum = () => { $("crange").textContent = rangeSummary($("cfrom").value, $("cto").value); };
  $("cfrom").addEventListener("input", sum); $("cto").addEventListener("input", sum);
  const close = () => { pop.hidden = true; btn.setAttribute("aria-expanded", "false"); };
  const open = () => {
    let from, to;
    const wall = v => /Z$/.test(v) ? localInput(new Date(v)) : v.slice(0, 16);   // a zoomed window is stored as UTC (Z); the inputs show DASHBOARD_TZ
    if (S.custom && [S.custom.from, S.custom.to].every(v => /^\d{4}-\d\d-\d\dT\d\d:\d\d/.test(v))) { from = wall(S.custom.from); to = wall(S.custom.to); }
    else if (LAST_META && LAST_META.window_start) { from = localInput(new Date(LAST_META.window_start)); to = localInput(new Date(Math.min(Date.parse(LAST_META.window_end), Date.now()))); }
    else [from, to] = shortcutRange("24h");
    $("cfrom").value = from; $("cto").value = to; err(""); sum();
    pop.hidden = false; btn.setAttribute("aria-expanded", "true");
  };
  btn.onclick = () => pop.hidden ? open() : close();
  $("ccancel").onclick = close;
  pop.querySelectorAll("[data-short]").forEach(b => b.onclick = () => { [$("cfrom").value, $("cto").value] = shortcutRange(b.dataset.short); err(""); sum(); });
  $("capply").onclick = async () => {
    const from = $("cfrom").value, to = $("cto").value; err("");
    if (!from || !to) return err("Pick both a From and a To.");
    if (from >= to) return err("From must be before To.");
    $("capply").disabled = true; const bad = await probeWindow(from, to); $("capply").disabled = false;
    if (bad) return err(bad);
    close(); commit({ from, to });
  };
  document.addEventListener("keydown", ev => { if (ev.key === "Escape" && !pop.hidden) { close(); btn.focus(); } });
  document.addEventListener("mousedown", ev => { if (!pop.hidden && !ev.target.closest(".pwrap")) close(); });
}

// ============================ theme ============================
// ONE shared mechanism for every v4 page: the choice lives in localStorage `v4.theme` ("dark" | "light"), is applied on <body data-theme>
// as soon as this script runs (before the header and the charts are built), and the Dark/Light switch is wired by bindTheme().
const THEME_KEY = "v4.theme";
function currentTheme() { try { return localStorage.getItem(THEME_KEY) === "light" ? "light" : "dark"; } catch (e) { return "dark"; } }
function setTheme(t) { document.body.dataset.theme = t; try { localStorage.setItem(THEME_KEY, t); } catch (e) { /* storage blocked: this page only */ } }
function bindTheme(after) { seg("theme", "t", currentTheme(), t => { setTheme(t); if (after) after(); }); }
document.body.dataset.theme = currentTheme();

// ============================ header ============================
// Shared header: title, page nav (keeps the query string: period + filters), period tabs, theme switch, "updated" label.
// Call before bootScope(). `active` = "scope" | "money" | "cache" | "health" | "pricing" | "to-improve".
const PAGES = [["scope", "Scope", "/scope"], ["money", "Money", "/money"], ["cache", "Cache", "/cache"], ["health", "Health", "/health"],
  ...(DASHBOARD_EDITION === "full" ? [["to-improve", "To improve", "/to-improve"]] : [])];   // charts still being worked on: full edition only
// Pricing is reached by the header "Prices" link; the filter bar's page select lists it too.
const SELECT_PAGES = [...PAGES, ["pricing", "Pricing", "/pricing"]];
function mountHeader({ active }) {
  const nav = PAGES.map(([k, label, href]) => href
    ? `<a class="${k === active ? "on" : ""}" href="${escHtml(href + location.search)}">${label}</a>`
    : `<span class="soon" title="coming next">${label}</span>`).join("");
  document.querySelector("header").innerHTML = `<h1>Monitok</h1><nav class="nav">${nav}</nav>
    <div class="pwrap"><div class="seg" id="period"><button data-p="h1" title="1 hour" aria-label="1 hour">1H</button><button data-p="h3" title="3 hours" aria-label="3 hours">3H</button><button data-p="day" title="Day" aria-label="Day">D</button><button data-p="week" title="Week" aria-label="Week">W</button><button data-p="month" title="Month" aria-label="Month">M</button></div>
    <div class="seg" id="cseg"><button type="button" id="custom" aria-haspopup="dialog" aria-expanded="false" title="Custom period" aria-label="Custom period"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="vertical-align:-2px"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h0a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51h0a1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v0a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg></button></div>
    <div class="seg" id="zseg" hidden><button type="button" id="zoomreset" title="Go back to the window before the last zoom">Reset zoom</button></div>
    <div class="cpop" id="cpop" role="dialog" aria-label="Custom period" hidden>
      <div class="cshort">${CUSTOM_SHORTCUTS.map(([k, label]) => `<button type="button" data-short="${k}">${label}</button>`).join("")}</div>
      <label>From <input type="datetime-local" id="cfrom"></label>
      <label>To <input type="datetime-local" id="cto"></label>
      <div class="crange" id="crange"></div>
      <div class="cerr" id="cerr" role="alert"></div>
      <div class="cact"><button type="button" id="capply" class="primary">Apply</button><button type="button" id="ccancel">Cancel</button></div>
    </div></div>
    <div class="tnav" id="tnav" hidden><button id="tprev" title="Previous period">&lsaquo;</button><span id="tlabel"></span><button id="tnext" title="Next period">&rsaquo;</button><input type="date" id="tdate" title="Jump to date"></div>
    <div class="seg" id="theme"><button data-t="dark">Dark</button><button data-t="light">Light</button></div>
    ${["scope", "money", "health"].includes(active) ? `<button type="button" class="layoutbtn" id="layoutBtn" aria-haspopup="dialog" title="Saved layouts and resets">Layout</button>` : ""}
    <a class="unp pstat${active === "pricing" ? " on" : ""}" id="pstat" href="/pricing">Prices</a>
    <a class="unp" id="unp" hidden></a>
    <div class="upd" id="upd">loading…</div>`;
  $("zoomreset").onclick = zoomPop; zoomSave(zoomStack());   // shows the button when a zoom is pending (reload / other page)
  syncHeaderLinks();
  watchUnpriced();
}
// Page navigation carries only state shared by the traffic pages. Page-local
// controls (scope picks, search, and Pricing filters) stay on their own page.
function syncHeaderLinks() {
  const source = new URL(location.href).searchParams, q = new URLSearchParams();
  const period = source.get("period") || S.period;
  if (source.get("from") && source.get("to")) { q.set("from", source.get("from")); q.set("to", source.get("to")); }
  else {
    if (PERIOD_IDS.includes(period)) q.set("period", period);
    if (CAL.includes(period) && source.has("offset")) q.set("offset", source.get("offset"));
  }
  for (const key of ["apps", "providers", "models"]) if (source.has(key)) q.set(key, source.get(key));
  const search = q.toString();
  document.querySelectorAll("header .nav > a, #pstat").forEach(a => {
    const path = a.pathname;
    a.href = path + (search ? "?" + search : "");
  });
}
// "Prices" link: neutral; red with the count when a price source failed recently and has not succeeded since;
// amber (no count) when a model's rate differs from the reported cost by more than alert_pct (pricing_status.rate_gaps). Error red wins.
function paintPriceStatus(st) {
  const a = $("pstat"); if (!a || !st) return;
  const n = Number(st.errors_recent) || 0;
  const gaps = st.rate_gaps || {};
  const g = (gaps.rows || []).filter(r => r.alert).length;
  a.classList.toggle("bad", n > 0);
  a.classList.toggle("gap", n === 0 && g > 0);
  a.textContent = n > 0 ? "Prices: " + n : "Prices";
  const gapTip = g > 0 ? g + (g === 1 ? " model differs" : " models differ") + " from real cost by more than " + gaps.alert_pct + " %." : "";
  const base = !st.enabled ? "Auto-pricing is off. Click for price sources."
    : n > 0 ? n + " price update error" + (n === 1 ? "" : "s") + " in the last " + st.recent_hours + " h. Click for details."
    : "Price sources: no recent error. Click for details.";
  a.title = gapTip ? base + " " + gapTip : base;
}
// "N unpriced" badge: calls with no price in the current window (one /api/prices request, ETag-revalidated), links to /pricing with "unpriced only" pre-ticked.
// Re-fetches when period/offset/from/to change (checked every 1.5 s, no event coupling with the pages) and every 60 s.
function watchUnpriced() {
  let key = null, at = 0;
  const run = async () => {
    const q = winParams();
    const k = q.toString(), badge = $("unp"); key = k; at = Date.now();
    try {
      const r = await fetch("/api/prices?" + k); if (!r.ok) return;
      const body = await r.json();
      paintPriceStatus(body.pricing_status);
      const rows = body.prices.filter(x => x.unpriced_calls > 0);
      const n = rows.length, calls = rows.reduce((a, x) => a + x.unpriced_calls, 0);
      if (key !== k) return;   // window changed while waiting
      badge.hidden = !n; if (!n) return;
      q.set("unpriced", "1"); badge.href = "/pricing?" + q;
      badge.textContent = "unpriced : " + n.toLocaleString("en-US") + " model" + (n === 1 ? "" : "s")
        + ", " + calls.toLocaleString("en-US") + " calls";
      badge.title = n + " provider/model pair" + (n === 1 ? " has " : "s have ")
        + calls + " calls without a price in this window. Click to review.";
    } catch (e) { /* header badge is best-effort */ }
  };
  setTimeout(run, 0);
  setInterval(() => { const q = winParams();
    if (q.toString() !== key || Date.now() - at > 60000) run(); }, 1500);
}

// ============================ table export ============================
// exportLinks(host, table, build): appends a small "CSV | JSON" link pair to `host` (replacing a previous pair).
// `table` = short name used in the file name; `build()` runs on click and returns {cols: [[key, label], ...], rows: [[raw value, ...], ...]}
// with the rows and columns the table shows (raw numbers, no units in the cells: put the unit in the label, e.g. "Cost (USD)").
// File name: <page>-<table>-<period>-<YYYY-MM-DD>.csv|json (the date is today in DASHBOARD_TZ; a free window is "custom").
// CSV starts with a UTF-8 BOM so spreadsheets read it as UTF-8; JSON = array of objects keyed by the column key.
function exportLinks(host, table, build) {
  if (!host) return;
  host.querySelectorAll(":scope > .xp").forEach(e => e.remove());
  const box = document.createElement("span");
  box.className = "xp";
  box.innerHTML = `<a href="#" data-fmt="csv" role="button">CSV</a> | <a href="#" data-fmt="json" role="button">JSON</a>`;
  box.querySelectorAll("a").forEach(a => a.addEventListener("click", ev => {
    ev.preventDefault(); ev.stopPropagation();
    downloadTable(a.dataset.fmt, table, build());
  }));
  host.appendChild(box);
}
function downloadTable(fmt, table, data) {
  const page = location.pathname.replace(/^.*\//, "").replace(/^v4-|\.html$/g, "") || "home";
  const day = new Date().toLocaleDateString("sv-SE", { timeZone: DASHBOARD_TZ });
  const name = `${page}-${table}-${S.custom ? "custom" : S.period}-${day}.${fmt}`;
  const cell = v => v == null ? "" : typeof v === "number" && !isFinite(v) ? "" : String(v);
  let text, type;
  if (fmt === "json") {
    text = JSON.stringify(data.rows.map(r => Object.fromEntries(data.cols.map(([k], i) => [k, r[i] == null || (typeof r[i] === "number" && !isFinite(r[i])) ? null : r[i]]))), null, 1);
    type = "application/json";
  } else {
    const q = v => { const s = cell(v); return /[",\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s; };
    text = "﻿" + [data.cols.map(c => c[1]), ...data.rows].map(r => r.map(q).join(",")).join("\r\n") + "\r\n";
    type = "text/csv;charset=utf-8";
  }
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = document.createElement("a");
  a.href = url; a.download = name; document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

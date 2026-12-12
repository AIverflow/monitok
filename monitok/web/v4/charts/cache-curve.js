"use strict";
// "Cache curve": x = cache share of the prompt (read / (in + read + write)), y = $ per 1M prompt tokens (log).
// Per model (top 6 by cost): a straight line from (0%, input rate) to (100%, cache-read rate) = the list price at each cache level;
// dots = its buckets (same time buckets as the other cost charts). A dot above its line = cache writes (rebuilds) cost extra.
// KPI "Saved by cache" = sum over models of read x (rate_in - rate_cache) - write x (rate_write - rate_in).
// Rates per model = cost part / token part, else the token-weighted mean from P.rates (lvFallbackRates, levers.js, loaded first).
const CC_TOP = 6;
// cache discount = input rate / cache-read rate: one decimal under 10 (x1.3, not x1), whole number above (x20)
const ccFactor = (inp, read) => { const x = inp / read; return x >= 9.95 ? String(Math.round(x)) : x.toFixed(1).replace(/\.0$/, ""); };
// models drawn in the cache charts: the top models by cost that have both an input and a cache-read rate (same list for cells and curve)
function ccModels(fb, keep) {
  const out = [];
  for (const m of (P.models || []).filter(m => Number(m.api_calls || 0) > 0).sort((a, b) => (b.cost || 0) - (a.cost || 0))) {
    const { r } = ccRates(m, fb);
    if (r.in > 0 && r.read > 0) out.push(m);
    if (out.length >= keep) break;
  }
  return out;
}

// "Base" rate of each model = the (input, cache read) pair, in USD per 1M, that carries the most tokens over the period's buckets in P.rates.
// A bucket is a token-weighted mean of its calls' rates, so a bucket mixing two tiers is a pair of its own and only wins if it carries the most tokens.
// Limit: where a model sits in several tiers all week (long-prompt tier, peak hours) the base is just the most used one.
function ccBaseRates(t = P && P.rates) {
  const out = new Map();
  if (!t || !t.rows || !t.rows.length) return out;
  const ix = k => t.cols.indexOf(k), acc = new Map();
  for (const row of t.rows) {
    const name = row[ix("model")], key = Number(row[ix("rate_in")]).toFixed(5) + "|" + Number(row[ix("rate_cache_read")]).toFixed(5), w = Number(row[ix("weight")]) || 0;
    const byPair = acc.get(name) || new Map(); acc.set(name, byPair);
    const e = byPair.get(key) || { in: Number(row[ix("rate_in")]), read: Number(row[ix("rate_cache_read")]), w: 0 }; e.w += w; byPair.set(key, e);
  }
  for (const [name, byPair] of acc) { const best = [...byPair.values()].sort((a, b) => b.w - a.w)[0]; if (best && best.in > 0 && best.read > 0) out.set(name, { in: best.in, read: best.read }); }
  return out;
}

function ccRates(m, fb) {
  const tk = { in: Number(m.tokens_in || 0), read: Number(m.tokens_cache_read || 0) + Number(m.tokens_cache_hit || 0), write: Number(m.tokens_cache_write || 0) };
  const cs = { in: Number(m.cost_in || 0), read: Number(m.cost_cache_read || 0), write: Number(m.cost_cache_write || 0) };
  const f = fb.get(m.name), r = {};
  for (const k of ["in", "read", "write"]) r[k] = tk[k] > 0 ? cs[k] / tk[k] * 1e6 : f ? f[k] * 1e6 : null;   // USD per 1M
  return { tk, r };
}

// daily[] -> Map model -> [{label, in, read, write, cost, calls}] per bucket
function ccBuckets(daily, unit) {
  const out = new Map();
  for (const b of daily || []) {
    const p = spLocal(b.ts), k = unit === "day" ? p.day : unit === "hour" ? `${p.day} ${p.hh}:00` : `${p.day} ${p.hh}:${p.mm}`;
    for (const m of b.models || []) {
      const byBucket = out.get(m.name) || new Map(); out.set(m.name, byBucket);
      const e = byBucket.get(k) || { k, in: 0, read: 0, write: 0, cost: 0, calls: 0 }; byBucket.set(k, e);
      e.in += Number(m.tokens_in || 0); e.read += Number(m.tokens_cache_read || 0) + Number(m.tokens_cache_hit || 0); e.write += Number(m.tokens_cache_write || 0);
      e.cost += Number(m.cost_in || 0) + Number(m.cost_cache_read || 0) + Number(m.cost_cache_write || 0); e.calls += Number(m.api_calls || 0);
    }
  }
  return out;
}

// o = {id, title, topBlock, choices, rowsLike}: with topBlock the card has a top-N control (default 8), else the fixed CC_TOP models.
// Left: the model list with its cache discount (input rate / cache-read rate, x10, x50...); right: the chart (log price scale).
function chartCacheCurve(box, o = {}) {
  const card = document.createElement("div"); card.className = "card"; card.id = o.id || "cacheCurve"; box.appendChild(card);
  const keep = o.topBlock ? topN(o.topBlock, 8) : CC_TOP;
  card.innerHTML = `<h3>${o.title || "Cache curve"}${o.topBlock ? `<span class="topn" data-topn="${o.topBlock}" data-by="cost" data-default="8" data-choices="${o.choices || "8,16"}"></span>` : ""}</h3>
    ${o.subtitle ? `<details class="gen-expl"><summary class="q">${o.subtitle}</summary>${CC_HOW_BODY}</details>` : ""}
    <div style="display:flex;gap:12px;align-items:flex-start"><div class="cc-list" style="flex:0 0 auto;min-width:150px;font-size:12px"></div><div class="cc-chart" style="flex:1;min-width:0"></div></div>`;
  const fb = lvFallbackRates(), base = ccBaseRates();
  const host = card.querySelector(".cc-chart"), list = card.querySelector(".cc-list");
  const shown = ccModels(fb, keep).map(m => { const { r } = ccRates(m, fb), b = base.get(m.name);   // curve ends = the base rate when known, else the period's average
    return { m, in: b ? b.in : r.in, read: b ? b.read : r.read, write: r.write }; });
  if (!shown.length) { host.innerHTML = `<div class="empty">No priced model with a cache rate in scope.</div>`; return; }
  const buckets = ccBuckets(P.daily, "bucket"), dots = [];   // the API's own buckets: no regrouping, so no point is merged away
  for (const s of shown) for (const e of (buckets.get(s.m.name) || new Map()).values()) {
    const prompt = e.in + e.read + e.write, price = prompt > 0 ? e.cost / prompt * 1e6 : 0;
    if (prompt > 0 && price > 0) dots.push({ s, e, x: e.read / prompt, y: price, prompt });
  }
  const ys = shown.flatMap(s => [s.in, s.read]).concat(dots.map(d => d.y)), lo = Math.min(...ys) / 1.3, hi = Math.max(...ys) * 1.3;
  const rowsLike = o.rowsLike ? Math.ceil(topN(o.rowsLike, 8) / 4) : 2;   // as many cell rows as the cell card next to it: the two boxes stay as high as each other
  // o.matchHeight = a card id: the chart takes the height of that card's grid, so the two boxes side by side get the same shape
  const twin = o.matchHeight && document.querySelector(`#${o.matchHeight} .cc-grid`), twinH = twin ? twin.getBoundingClientRect().height : 0;
  const W = Math.max(360, host.clientWidth || 560), H = twinH > 120 ? Math.round(twinH) : 300 + (rowsLike - 2) * 139, L = 56, R = 12, T = 10, B = 30, pw = W - L - R, ph = H - T - B;
  const sx = x => L + x * pw, sy = y => T + ph * (1 - (Math.log(y) - Math.log(lo)) / (Math.log(hi) - Math.log(lo)));
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Cost per million prompt tokens against cache share, per model", style: "display:block;width:100%" }, host);
  for (let x = 0; x <= 1; x += 0.25) {
    el("line", { x1: sx(x), x2: sx(x), y1: T, y2: T + ph, stroke: css("--grid") }, svg);
    el("text", { x: sx(x), y: H - 10, "text-anchor": "middle", style: "font-size:11px;fill:var(--muted)" }, svg).textContent = Math.round(x * 100) + "%";
  }
  for (let p = Math.floor(Math.log10(lo)); p <= Math.ceil(Math.log10(hi)); p++) for (const mul of [1, 3]) {
    const v = mul * 10 ** p; if (v < lo || v > hi) continue;
    el("line", { x1: L, x2: L + pw, y1: sy(v), y2: sy(v), stroke: css("--grid") }, svg);
    el("text", { x: L - 6, y: sy(v) + 4, "text-anchor": "end", style: "font-size:11px;fill:var(--muted)" }, svg).textContent = "$" + (v < 0.01 ? Number(v.toPrecision(1)) : v < 1 ? v.toFixed(2) : v);
  }
  const maxCalls = Math.max(...dots.map(d => d.e.calls), 1), maxTok = Math.max(...dots.map(d => d.prompt), 1);
  for (const s of shown) {   // list on the left, by cost, and the curve of the same model
    const color = colorOf(s.m.name), factor = ccFactor(s.in, s.read);
    const row = document.createElement("div"); row.dataset.mm = s.m.name; row.dataset.label = s.m.name; row.style.cssText = "display:flex;justify-content:space-between;gap:10px;padding:2px 0;cursor:default";
    row.title = identityLabel(s.m.name);
    row.innerHTML = `<span style="color:${color}"><span style="color:${color}">■</span> ${escHtml(disp(s.m.name))}</span><b style="color:var(--ink2)">x${factor}</b>`;
    list.appendChild(row);
    // list price at cache share x = in x (1 - x) + read x: a straight line in $, so it bends on the log axis
    const curve = Array.from({ length: 21 }, (_, i) => { const x = i / 20; return [sx(x), sy(s.in + (s.read - s.in) * x)]; });
    const line = el("path", { d: curve.map((q, i) => `${i ? "L" : "M"}${q[0].toFixed(1)},${q[1].toFixed(1)}`).join(""), fill: "none", stroke: color, "stroke-width": 2, "data-mm": s.m.name, "data-model": s.m.name, "data-y0": s.in, "data-y1": s.read, "data-factor": factor }, svg);
    hover(line, () => `<b>${escHtml(disp(s.m.name))}</b><br>list price: $${s.in.toFixed(3)} uncached to $${s.read.toFixed(3)} cached per 1M<br>cache discount x${factor}`);
  }
  list.insertAdjacentHTML("afterbegin", `<div style="color:var(--muted);font-size:11px;margin-bottom:4px;display:flex;justify-content:space-between"><span>Model</span><span title="input price / cache-read price">cache discount</span></div>`);
  for (const d of dots) {
    // same encoding as the cells: size = prompt tokens of the bucket, intensity = its number of calls
    const c = el("circle", { cx: sx(d.x), cy: sy(d.y), r: 2.5 + 6 * Math.sqrt(d.prompt / maxTok), fill: colorOf(d.s.m.name), "fill-opacity": 0.25 + 0.75 * Math.log(1 + d.e.calls) / Math.log(1 + maxCalls), "data-mm": d.s.m.name, "data-dot": d.s.m.name, "data-x": (100 * d.x).toFixed(2), "data-y": d.y }, svg);
    hover(c, () => `<b>${escHtml(disp(d.s.m.name))}</b> · ${escHtml(d.e.k)}<br>cache ${pct(d.x)} · $${d.y.toFixed(3)} per 1M prompt<br>${fmtN(d.prompt)} prompt tokens · ${fmtN(d.e.calls)} calls`);
  }
  svg.querySelectorAll("path[data-model]").forEach(p => svg.appendChild(p));   // curves over the dots
  // hover a model (list row, curve or dot): only its curve and dots stay, the others fade
  const focus = name => card.querySelectorAll("[data-mm]").forEach(n => { n.style.opacity = !name || n.dataset.mm === name ? "" : "0.1"; });
  card.querySelectorAll("[data-mm]").forEach(n => { n.addEventListener("mouseenter", () => focus(n.dataset.mm)); n.addEventListener("mouseleave", () => focus(null)); });
}

// ---- small cache charts: a grid of cells and a one-line version, both from ccMiniData ----
// Curve = list price at each cache level, always the same grey; dots = the model's buckets in its own colour; "% cache" = its share of the prompt served from cache.

// list of P.models-shaped rows -> {read, prompt, lines:[{m,in,read}], dots:[{l,x,y,calls,k}]}
function ccMiniData(list, fb, buckets) {
  const base = ccBaseRates(), out = { read: 0, prompt: 0, lines: [], dots: [] };
  for (const m of list) {
    const { tk, r } = ccRates(m, fb);
    out.read += tk.read; out.prompt += tk.in + tk.read + tk.write;
    const b = base.get(m.name);
    if (r.in > 0 && r.read > 0) out.lines.push({ m, in: b ? b.in : r.in, read: b ? b.read : r.read });
  }
  for (const l of out.lines) for (const e of (buckets.get(l.m.name) || new Map()).values()) {
    const p = e.in + e.read + e.write, y = p > 0 ? e.cost / p * 1e6 : 0;
    if (p > 0 && y > 0) out.dots.push({ l, x: e.read / p, y, calls: e.calls, tok: p, k: e.k });
  }
  return out;
}

// draws the grey curve(s) + dots into an svg of box w x h
function ccMiniSvg(svg, d, w, h, pad, color) {
  const ys = d.lines.flatMap(l => [l.in, l.read]).concat(d.dots.map(q => q.y)), lo = Math.log(Math.min(...ys) / 1.2), hi = Math.log(Math.max(...ys) * 1.2);
  const sx = x => pad + x * (w - 2 * pad), sy = y => pad + (h - 2 * pad) * (1 - (Math.log(y) - lo) / (hi - lo || 1));
  // vertical bar at the cell's overall cache share, lighter than the curve, behind the dots
  if (d.prompt > 0) el("line", { x1: sx(d.read / d.prompt), x2: sx(d.read / d.prompt), y1: pad, y2: h - pad, stroke: css("--muted"), "stroke-opacity": 0.3, "stroke-width": 1, "data-cachebar": (100 * d.read / d.prompt).toFixed(2) }, svg);
  // dot size = prompt tokens of the bucket, colour intensity = its number of calls (both relative to this chart)
  const maxTok = Math.max(...d.dots.map(q => q.tok), 1), maxCalls = Math.max(...d.dots.map(q => q.calls), 1), r0 = h > 30 ? 1.8 : 1.4, r1 = h > 30 ? 4.8 : 3.2;
  for (const q of d.dots) {
    const col = color || colorOf(q.l.m.name), rr = r0 + (r1 - r0) * Math.sqrt(q.tok / maxTok), shade = 0.25 + 0.75 * Math.log(1 + q.calls) / Math.log(1 + maxCalls);
    hover(el("circle", { cx: sx(q.x), cy: sy(q.y), r: rr, fill: col, "fill-opacity": shade, "data-dot": q.l.m.name, "data-tok": q.tok, "data-calls": q.calls }, svg),
      () => `<b>${escHtml(disp(q.l.m.name))}</b> · ${escHtml(q.k)}<br>cache ${pct(q.x)} · $${q.y.toFixed(3)} per 1M<br>${fmtN(q.tok)} prompt tokens · ${fmtN(q.calls)} calls`);
  }
  // curve last, so it runs over the dots
  for (const l of d.lines) {
    const pts = Array.from({ length: 11 }, (_, i) => { const x = i / 10; return [sx(x), sy(l.in + (l.read - l.in) * x)]; });
    hover(el("path", { d: pts.map((q, i) => `${i ? "L" : "M"}${q[0].toFixed(1)},${q[1].toFixed(1)}`).join(""), fill: "none", stroke: css("--muted"), "stroke-opacity": 0.55, "stroke-width": 1.5, "data-curve": l.m.name }, svg),
      () => `<b>${escHtml(disp(l.m.name))}</b><br>list $${l.in.toFixed(3)} to $${l.read.toFixed(3)} per 1M (x${ccFactor(l.in, l.read)})`);
  }
}

// One-line cache chart for grids and tables: ccMini(cellElement, [model, ...], { buckets, fb, name, color }).
// name | curve + dots (60 x 22) | cache %. Numbers beyond the % are in the hover.
function ccMini(host, list, o) {
  const d = ccMiniData(list, o.fb, o.buckets);
  host.style.cssText = "display:flex;align-items:center;gap:8px;font-size:12px";
  host.innerHTML = `<b style="flex:1;min-width:0;color:${o.color || "var(--ink)"};overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escHtml(o.who || o.name)}">${escHtml(o.name)}</b><span class="cc-svg"></span><span style="min-width:44px;text-align:right;color:var(--ink2)" data-cache-pct="${d.prompt ? 100 * d.read / d.prompt : ""}">${d.prompt ? Math.round(100 * d.read / d.prompt) + "%" : "–"}</span>`;
  const svg = el("svg", { viewBox: "0 0 60 22", style: "display:block;width:60px;height:22px" }, host.querySelector(".cc-svg"));
  if (d.lines.length) ccMiniSvg(svg, d, 60, 22, 3, o.color); else el("text", { x: 2, y: 14, style: "font-size:9px;fill:var(--muted)" }, svg).textContent = "no cache rate";
  return d;
}

// One general explanation block for the small cache charts (cells and one line)
// One explanation shared by the cell card and the curve card (same system): rendered once under both (chartCacheDoc).
const CC_HOW_BODY = `<p class="q"><b>How to read the cache charts.</b> Every chart here: x = 0% to 100% of the prompt served from cache, y = price per 1M prompt tokens (log scale). The curve is the model's price at each cache level, drawn at its base rate (the one carrying the most tokens). Dots are the model's time buckets. Dot size = prompt tokens of the bucket, intensity = number of calls. <b>Cells and one line</b>: the pale vertical bar and the number are the model's overall cache share. <b>Cache curve</b>: the list gives each model's cache discount (input price / cache-read price: x10 = cache reads are 10x cheaper); hover a model to isolate it. Only models with a cache price are drawn. A dot above the curve paid a dearer rate (cache writes, peak hours, a long-prompt tier); below it, a cheaper one. Prices are our own estimates from the price tables, not invoices.</p>`;

// Cell card: top 8 | 16 models by cost in 4 columns (8 = 4x2, 16 = 4x4), one chart each, no "All models" cell.
// The chart is tall enough that 4x2 is about as high as the Cache curve card next to it.
function chartCacheMini(box) {
  const card = document.createElement("div"); card.className = "card"; card.id = "cacheMini"; box.appendChild(card);
  const n = topN("cache-cells", 8);
  card.innerHTML = `<h3>Cache discount, per model<span class="topn" data-topn="cache-cells" data-by="cost" data-default="8" data-choices="8,16"></span></h3>
    <details class="gen-expl"><summary class="q">Top ${n} models by cost with a cache price: price against cache share.</summary><p class="q">Top left: input price per 1M. Bottom left: cache price, x20 = 20x cheaper. Top right: share of the prompt from cache.</p>${CC_HOW_BODY}</details><div class="cc-grid" style="display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px 10px;align-content:start"></div>`;
  const grid = card.querySelector(".cc-grid"), fb = lvFallbackRates(), buckets = ccBuckets(P.daily, "bucket");
  for (const m of ccModels(fb, n)) {
    const color = colorOf(m.name), d = ccMiniData([m], fb, buckets), cell = document.createElement("div");
    cell.dataset.cell = m.name; cell.title = identityLabel(m.name); cell.style.minWidth = "0"; grid.appendChild(cell);
    cell.innerHTML = `<div style="font-size:12px;display:flex;justify-content:space-between;gap:6px"><b style="color:${color};min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escHtml(disp(m.name))}</b><span style="color:var(--muted)">${d.prompt ? Math.round(100 * d.read / d.prompt) + "%" : "–"}</span></div>`;
    const svg = el("svg", { viewBox: "0 0 150 78", style: "display:block;width:100%" }, cell);
    if (d.lines.length) {
      ccMiniSvg(svg, d, 150, 78, 5, color);
      // corner notes: top left = input price per 1M (where the curve starts at 0% cache), bottom left = cache-read price and discount (input price / cache-read price)
      const l = d.lines[0], factor = ccFactor(l.in, l.read), halo = "paint-order:stroke;stroke:var(--surface);stroke-width:3px;stroke-linejoin:round";
      cell.dataset.factor = factor; cell.dataset.inputPrice = l.in;
      el("text", { x: 4, y: 11, "data-corner": "price", style: `font-size:9.5px;fill:var(--ink2);${halo}` }, svg).textContent = "$" + Number(l.in.toFixed(3));   // price only, no trailing zeros
      el("text", { x: 4, y: 74, "data-corner": "factor", style: `font-size:9.5px;fill:var(--ink2);${halo}` }, svg).textContent = "$" + Number(l.read.toFixed(3)) + " x" + factor;   // cache-read price, then the discount
    } else el("text", { x: 4, y: 39, style: "font-size:10px;fill:var(--muted)" }, svg).textContent = "no cache rate";
  }
}

// ---- the two glyphs in tables (Spend by app and model, Usage scorecard) ----
// Buckets per app from the series table, priced with P.rates of the same bucket and model: app -> model -> ts -> {k, in, read, write, cost, calls}.
// (P.daily has no app dimension, so an app x model row needs its own buckets.) A bucket with no rate row is left out.
let CC_APP_BUCKETS = null;
function ccAppBuckets() {
  const t = P && P.rates, s = P && P.series;
  if (CC_APP_BUCKETS && CC_APP_BUCKETS.s === s) return CC_APP_BUCKETS.map;
  const ix = k => t.cols.indexOf(k), rate = new Map(), map = new Map();
  for (const row of (t && t.rows) || []) rate.set(row[ix("ts")] + "\u0000" + row[ix("model")], row);
  for (const r of seriesRows()) {
    const rr = rate.get(r.ts + "\u0000" + r.model); if (!rr) continue;
    const byModel = map.get(r.app) || new Map(); map.set(r.app, byModel);
    const byTs = byModel.get(r.model) || new Map(); byModel.set(r.model, byTs);
    const e = byTs.get(r.ts) || { k: fmtDate(new Date(r.ts.replace(" ", "T") + "Z"), { time: true }), in: 0, read: 0, write: 0, cost: 0, calls: 0 }; byTs.set(r.ts, e);
    const tin = Number(r.tokens_in || 0), read = Number(r.tokens_cache_read || 0) + Number(r.tokens_cache_hit || 0), write = Number(r.tokens_cache_write || 0);
    e.in += tin; e.read += read; e.write += write; e.calls += Number(r.api_calls || 0);
    e.cost += (tin * rr[ix("rate_in")] + read * rr[ix("rate_cache_read")] + write * rr[ix("rate_cache_write")]) / 1e6;
  }
  CC_APP_BUCKETS = { s, map };
  return map;
}
// Same buckets with every app merged (model -> ts -> bucket): the model-level cards (report cards) use it; app = null in cacheGlyphs.
let CC_ALL_BUCKETS = null;
function ccAllBuckets() {
  const per = ccAppBuckets();
  if (CC_ALL_BUCKETS && CC_ALL_BUCKETS.per === per) return CC_ALL_BUCKETS.map;
  const map = new Map();
  for (const byModel of per.values()) for (const [model, byTs] of byModel) {
    const dst = map.get(model) || new Map(); map.set(model, dst);
    for (const [ts, e] of byTs) { const d = dst.get(ts); if (!d) dst.set(ts, { ...e }); else for (const k of ["in", "read", "write", "cost", "calls"]) d[k] += e[k]; }
  }
  CC_ALL_BUCKETS = { per, map };
  return map;
}
// One table cell: tokens-to-dollars square + cache line + cache %. list = P.models-shaped rows of ONE app; hover each glyph for its numbers.
function cacheGlyphs(td, app, list, who, color) {
  if (typeof tdMini !== "function" || typeof lvFallbackRates !== "function") return;
  td.innerHTML = `<span style="display:inline-flex;align-items:center;gap:6px;vertical-align:middle"><span class="cg-t2d" style="width:37px"></span><span class="cg-cc"></span></span>`;
  // no value = nothing drawn (both slots keep their width, so the row keeps its height and the glyphs stay aligned)
  if (tdRows(list).some(r => r.tokens > 0 || r.cost > 0)) tdMini(td.querySelector(".cg-t2d"), list, who);
  const d = ccMiniData(list, lvFallbackRates(), (app == null ? ccAllBuckets() : ccAppBuckets().get(app)) || new Map());
  const svg = el("svg", { viewBox: "0 0 60 22", style: "display:block;width:60px;height:22px" }, td.querySelector(".cg-cc"));
  if (d.lines.length && d.dots.length) ccMiniSvg(svg, d, 60, 22, 3, color);
}

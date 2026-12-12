"use strict";
// App x model scorecard: the one sortable app x model table, drawn on /scope and /health (opts.bare = no title, the page has a heading).
// Columns: health glyph, value score, "show all rows".
// Draws from P.apps[app].models (+ the P.series table for Drift and the call sparklines). Verdict = fast/slow (tok/s vs median) x cheap/pricey ($/1k calls vs median), rows with >= 5 calls.
// Heat (green good .. red bad, heatText() in app.js) on the NUMBER of Avg, p95, tok/s, Slow, Cache, Prompt, Cost (text colour, no cell background); rows with < 5 calls or no value stay plain.
// Under the table: legend (colours) + "What these columns mean" (AMT_GLOSSARY, one entry per header).
let AMT_KEY = "calls", AMT_DIR = -1, AMT_SHOWN = 20;
const AMT_MIN_CALLS = 5;
function chartAppModelTable(box, opts = {}) {
  const card = document.createElement("div");
  card.className = "card";
  if (!opts.bare) card.innerHTML = `<h3>App × model scorecard</h3><p class="q">One row per app and model. Click a header to sort.</p>`;
  box.appendChild(card);
  // Rows follow the page's Group by (opts.dims, GROUP_DIMS list); none given = app × provider × model.
  const dims = groupDims(opts.dims || ["app", "provider", "model"]), byApp = dims.length === 1 && dims[0] === "app";
  if (!opts.bare && opts.dims) card.querySelector("h3").textContent = `Scorecard by ${groupName(dims)}`;
  const rows = amtBuildRows(dims);
  if (!rows.length) { card.insertAdjacentHTML("beforeend", `<div class="empty">${byApp ? "No app data in scope." : "No app × model rows in scope."}</div>`); return; }
  const ref = rows.filter(r => r.calls >= AMT_MIN_CALLS), med = xs => { xs = xs.slice().sort((a, b) => a - b); return xs.length ? xs[Math.floor(xs.length / 2)] : 0; };
  const mTps = med(ref.filter(r => r.tps != null && r.tps > 0).map(r => r.tps)), mPrice = med(ref.filter(r => r.per1k != null).map(r => r.per1k));
  rows.forEach(r => {
    const fast = r.tps >= mTps, cheap = r.per1k != null && r.per1k <= mPrice;
    r.verdict = r.calls < AMT_MIN_CALLS || (byApp && !(r.tps > 0)) ? "–" : (fast ? "fast" : "slow") + " · " + (r.per1k == null ? "unpriced" : cheap ? "cheap" : "pricey");
    r.vcls = r.calls < AMT_MIN_CALLS || (byApp && !(r.tps > 0)) ? "" : r.per1k == null ? "" : fast && cheap ? "best" : !fast && !cheap ? "worst" : "";
    r.vrank = r.calls < AMT_MIN_CALLS || (byApp && !(r.tps > 0)) ? 9 : r.per1k == null ? 4 : fast && cheap ? 0 : fast ? 1 : cheap ? 2 : 3;
  });
  amtStyle();
  card.insertAdjacentHTML("beforeend", `<div class="xp-bar"></div><div class="amt-wrap"></div><div class="amt-foot"></div>
  <div class="q amt-legend" style="margin-top:10px"><span class="amt-ramp">${Array.from({ length: HEAT_STEPS }, (_, k) => `<i style="background:${heatText((k + .5) / HEAT_STEPS)}"></i>`).join("")}</span>
  Colour is on the number: green = good, red = bad, per column. Avg, p95, tok/s and Slow run linearly from the best to the worst row; Cache is on a log scale of its miss rate (1 % green .. 30 % red); Prompt and Cost are on a log scale. Rows with fewer than ${AMT_MIN_CALLS} calls stay plain. Bars show size: p95 against the slowest row, $/1k calls and $/1M tok on a log scale.</div>
  ${byApp ? `<p class="q">App scores describe the observed mix of models and workloads. Value omits model list prices and speed per dollar and is unavailable with unpriced calls. Scores and verdict need at least ${AMT_MIN_CALLS} calls; unavailable measurements show as –.</p>` : ""}
  <details class="q amt-gl"><summary class="amt-gl-h">What these columns mean</summary><dl>${AMT_GLOSSARY.filter(([k]) => byApp ? k !== "Provider" : !["App", "Provider", "Model"].includes(k) || dims.includes(k.toLowerCase())).map(([k, v]) => `<dt>${k}</dt><dd>${byApp && k === "Model" ? "Number of models used by this app in the selected period." : byApp && k === "Value" ? "A score based on observed paid price, cache and waste for the app's mix. List prices and speed per dollar are omitted." : byApp && k === "Drift" ? "Change in average latency between the first and second halves of active time buckets; needs at least four active buckets. Includes failed calls." : v}</dd>`).join("")}${opts.allowAppView ? `<dt>Activity</dt><dd>Requests per time bucket for this ${groupName(dims)} row. Each curve uses its own scale.</dd>` : ""}</dl></details>`);
  amtDraw(card, rows, dims, !!opts.allowAppView);
}

// Rows of the scorecard, grouped by `dims` (GROUP_DIMS list; true = ["app"], false = app × provider × model, the old views), from P.apps / P.series;
// also the source of the Spend by … card on /scope. App alone keeps the app scorecard (exact); other groupings come from groupedModels().
function amtBuildRows(dims) {
  dims = groupDims(dims === true ? ["app"] : dims === false || dims == null ? ["app", "provider", "model"] : dims);
  const byApp = dims.length === 1 && dims[0] === "app";
  const rows = [];
  // Per-bucket sums from the series table, keyed by app (By app view) or app + model; aligned by ts on the P.daily timeline.
  const timeline = ((P && P.daily) || []).map(b => b.ts);
  const sKey = r => groupOf(dims, r).key;
  const appLatSum = seriesBy(r => r.app, r => r.latency_sum_s), appLatCnt = seriesBy(r => r.app, r => r.latency_count), appCalls = seriesBy(r => r.app, r => r.api_calls);
  const modLatSum = seriesBy(sKey, r => r.latency_sum_s), modLatCnt = seriesBy(sKey, r => r.latency_count);
  const modCalls = seriesBy(sKey, r => r.api_calls);
  // mean latency per non-empty bucket = sum of latency / sum of calls in that bucket (rebuilt from sums)
  const bucketLat = (sums, counts, key) => timeline.map(ts => ((counts.get(key) || new Map()).get(ts) || 0) > 0 ? (sums.get(key).get(ts) || 0) / counts.get(key).get(ts) : null).filter(v => v != null);
  const callsByTs = (perTs, key) => timeline.map(ts => ({ api_calls: ((perTs.get(key) || new Map()).get(ts)) || 0 }));
  for (const [app, a] of Object.entries((P && P.apps) || {})) {
    if (byApp) {
      const totals = a.totals || {}, stats = a.scorecard || {}, calls = totals.api_calls || 0;
      if (!calls) continue;
      const m = { ...totals, ...stats, price_source: "mixed", in_per_mtok: null, out_per_mtok: null, tps_per_dollar: null };
      const vals = bucketLat(appLatSum, appLatCnt, app).filter(v => v > 0);
      const h = Math.floor(vals.length / 2), mean = xs => xs.reduce((s, x) => s + x, 0) / xs.length;
      const drift = vals.length >= 4 && mean(vals.slice(0, h)) > 0 ? mean(vals.slice(h)) / mean(vals.slice(0, h)) - 1 : null;
      const valueAxes = [VALUE_AXES[2], VALUE_AXES[3], VALUE_AXES[5]].map(axis => axis[1](m)).filter(v => v != null).map(v => 1 - v);
      const appValue = valueAxes.length ? Math.round(100 - (0.5 * mean(valueAxes) + 0.5 * Math.max(...valueAxes)) * 100) : null;
      rows.push({ app, m, model: "", prov: "", key: app, label: app, color: appColor(app), modelCount: (a.models || []).filter(model => model.api_calls).length,
        daily: callsByTs(appCalls, app), calls, err: (totals.errors || 0) / calls,
        lat: stats.lat_avg_ms == null ? null : stats.lat_avg_ms / 1000,
        p95: stats.lat_p95_ms == null ? null : stats.lat_p95_ms / 1000,
        tps: stats.tps_median, slow: stats.slow_rate, drift, cache: cacheRate(m), prompt: totals.avg_prompt_tokens || 0,
        cost: totals.cost || 0, reportedCost: totals.actual_cost || 0, estimatedCost: totals.estimated_cost || 0,
        unpricedCalls: totals.unpriced_calls || 0, freeCalls: totals.free_calls || 0,
        per1k: totals.unpriced_calls ? null : (totals.cost || 0) / calls * 1000, per1m: effPrice(m),
        health: calls >= AMT_MIN_CALLS && stats.measurable ? healthScore(m) : null,
        value: calls >= AMT_MIN_CALLS && !totals.unpriced_calls && (effPrice(m) != null || totals.free_calls === calls) ? appValue : null });
      continue;
    }
  }
  if (!byApp) for (const g of groupedModels(dims)) {
    const m = g;
    if (!m.api_calls) continue;
    const vals = bucketLat(modLatSum, modLatCnt, g.name);
    const h = Math.floor(vals.length / 2), mean = xs => xs.reduce((s, x) => s + x, 0) / xs.length;
    const drift = vals.length >= 4 && mean(vals.slice(0, h)) > 0 ? mean(vals.slice(h)) / mean(vals.slice(0, h)) - 1 : null;
    rows.push({ key: g.name, label: g.label, color: g.color, src: g.src, app: g.id.app, m, model: g.id.model, prov: g.id.provider, calls: m.api_calls, err: (m.errors || 0) / m.api_calls,
      daily: callsByTs(modCalls, g.name),
      lat: (m.lat_avg_ms || 0) / 1000, p95: (m.lat_p95_ms || 0) / 1000, tps: m.tps_median || m.throughput_tok_s || 0,
      slow: (m.slow_rate || 0) > 1 ? m.slow_rate / 100 : (m.slow_rate || 0), drift, cache: cacheRate(m), prompt: m.avg_prompt_tokens || 0,
      cost: m.cost || 0, reportedCost: m.actual_cost || 0, estimatedCost: m.estimated_cost || 0, unpricedCalls: m.unpriced_calls || 0,
      freeCalls: m.free_calls || 0, per1k: m.unpriced_calls ? null : (m.cost || 0) / m.api_calls * 1000, per1m: effPrice(m), health: healthScore(m), value: valueScore(m) });
  }
  return rows;
}

// "What these columns mean" under the table, one entry per header, in header order. Every threshold here is read from the code:
// AMT_MIN_CALLS, slow = call over 15 s (aggregator), drift > +20 % (amtDraw), HEALTH_AXES / VALUE_AXES / healthScore / valueScore / scoreCls (app.js).
const AMT_GLOSSARY = [
  ["App", "The program that sent the calls."],
  ["Provider", "Who served the calls (API or reseller)."],
  ["Model", "Model name; the dot is the row's chart colour."],
  ["Health", "Observed technical health in this selection, 0-100; it does not measure answer quality. Hexagon = six axes, outward is good: latency (avg, 0-50 s), steadiness (p95 minus avg, 0-50 s), speed (median tok/s, 0-100), no errors (0-50 % error rate), cache (0-100 %), not slow (0-50 % slow rate). Score = 100 minus (half the mean + half the worst axis) of the badness, so one bad axis pulls it down. An axis with no data (no p95, no tok/s, no cache) is left out. 70 and up = green ●, 50-69 = amber ▲, below 50 = red ✕. Its latency axes count failed calls too. Performance also depends on workload, including context and output length."],
  ["Calls", `API calls in the period. Under ${AMT_MIN_CALLS} calls: no colour, no verdict.`],
  ["Err", "Share of calls that failed (HTTP 400 and up), not coloured. Avg, p95, tok/s and Slow count only successful calls, so read them next to Err."],
  ["Avg", "Mean latency of a successful call, end to end."],
  ["p95", "95th percentile latency of successful calls: 1 call in 20 is slower. The bar is relative to the slowest p95 in the table."],
  ["tok/s", "Median output tokens per second of latency, per successful call."],
  ["Slow", "Share of successful calls slower than 15 s."],
  ["Drift", "Mean latency of the second half of the period against the first half, per model (needs 4 time buckets with calls, else –). ▲ above +20 % = red, getting slower; ▼ below 0 = green; in between = grey."],
  ["Cache", "Share of prompt tokens served from cache: cache read ÷ (input + cache read + cache write)."],
  ["Mix · cache", "Two small charts, hover each for numbers. Square: share of tokens by type (left) against share of cost (right); a band that widens costs more than its token share (output). Line: price per 1M prompt tokens (y, log) against the share of the prompt served from cache (x, 0 to 100%); grey curve = the model's price at each cache level, dots = time buckets of this row (size = prompt tokens, intensity = calls). Our own estimates from the price tables."],
  ["Prompt", "Average prompt tokens per call, cache included: (input + cache read + cache write) ÷ calls."],
  ["Cost", "Reported charges plus estimated charges (tokens × effective rate). Unpriced calls are excluded from both amounts; hover for the split."],
  ["$/1k calls", "Observed spend per 1,000 calls. A zero is labelled nil unless every call is verified free; unpriced rows are unavailable."],
  ["$/1M tok", "Cost ÷ every token (input + output + cache read + cache write) × 1M: the blended price you really pay. Unlike $/1k calls it ignores call size, so it compares models with different prompts; heavy caching lowers it."],
  ["Value", "0-100, same colours and same mix (half the mean + half the worst axis) as Health. Six axes: list price in and out (log), paid $/1M tok (log, $0.005-20), cache hit (0-100 %), tok/s per $ (log), low waste ((errors + incomplete calls) ÷ calls, 0-20 %). Unknown price axes are left out; a zero observed charge alone is not scored as free."],
  ["Verdict", "Rows with at least " + AMT_MIN_CALLS + " calls only. <b>fast</b> = tok/s at or above the median of those rows; cheap/pricey compare observed $/1k calls. Unknown price rows say unpriced and receive no verdict colour."],
];

function amtStyle() {
  if (document.getElementById("amt-style")) return;
  const st = document.createElement("style"); st.id = "amt-style";
  st.textContent = `
    :is(.amt, .sbmt) { width:100%; border-collapse:collapse; font-size:12px; font-variant-numeric:tabular-nums; }
    :is(.amt, .sbmt) th { text-align:right; color:var(--muted); font-weight:500; padding:4px 7px; border-bottom:1px solid var(--axis); cursor:pointer; white-space:nowrap; }
    :is(.amt, .sbmt) :is(th, td).l { text-align:left; }
    :is(.amt, .sbmt) thead tr.grp th { border-bottom:0; color:var(--ink2); font-size:11px; text-align:center; cursor:default; padding-bottom:0; }
    :is(.amt, .sbmt) thead tr.grp th.g { border-bottom:2px solid var(--axis); }
    :is(.amt, .sbmt) td { padding:4px 7px; border-bottom:1px solid var(--grid); color:var(--ink2); text-align:right; white-space:nowrap; }
    :is(.amt, .sbmt) :is(td, th).sep { border-left:1px solid var(--axis); }
    :is(.amt, .sbmt) tbody tr:hover td { background:var(--grid); }
    :is(.amt, .sbmt) .mini { display:inline-block; height:6px; border-radius:3px; background:var(--c1); vertical-align:middle; margin-left:6px; opacity:.85; }
    :is(.amt, .sbmt) .verdict { display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; background:var(--raise); color:var(--ink2); border:1px solid var(--axis); }
    :is(.amt, .sbmt) .verdict.best { color:var(--ink); background:color-mix(in srgb, var(--good) 28%, var(--raise)); border-color:var(--good); }
    :is(.amt, .sbmt) .verdict.worst { color:var(--ink); background:color-mix(in srgb, var(--serious) 28%, var(--raise)); border-color:var(--serious); }
    :is(.amt, .sbmt) .dot { display:inline-block; width:8px; height:8px; border-radius:2px; margin-right:6px; }
    .amt-wrap { overflow-x:auto; scrollbar-width:thin; scrollbar-color:var(--axis) transparent; }
    .amt-wrap::-webkit-scrollbar { height:8px; }
    .amt-wrap::-webkit-scrollbar-track { background:transparent; }
    .amt-wrap::-webkit-scrollbar-thumb { background:var(--axis); border-radius:4px; }
    .amt-wrap::-webkit-scrollbar-thumb:hover { background:var(--muted); }
    .amt-view { display:flex; align-items:center; gap:6px; margin-bottom:8px; color:var(--muted); font-size:11px; white-space:nowrap; }
    .amt-view .seg button { padding:1px 7px; font-size:11px; }
    .amt-activity { display:block; width:77px; height:26px; }
    .amt-more { margin-top:8px; background:var(--raise); border:0; color:var(--ink2); border-radius:4px; padding:4px 10px; cursor:pointer; font-size:12px; }
    .amt-ramp { display:inline-flex; vertical-align:middle; margin-right:8px; border-radius:3px; overflow:hidden; }
    .amt-gl { margin-top:14px; padding-top:10px; border-top:1px solid var(--grid); }
    .amt-gl-h { font-weight:600; color:var(--ink2); margin-bottom:6px; cursor:pointer; }
    .amt-gl dl { margin:0; display:grid; grid-template-columns:max-content 1fr; gap:4px 16px; }
    .amt-gl dt { font-weight:600; color:var(--ink2); }
    .amt-gl dd { margin:0; color:var(--ink2); line-height:1.4; }
    .amt-gl dd b { font-weight:600; }
    .amt-ramp i { display:block; width:10px; height:8px; }`;
  document.head.appendChild(st);
}


// ---- colour scales. All built from ALL rows (not only the shown ones), so expanding the table or re-sorting never changes a colour. ----
// Linear min..max over the column (rows with enough calls and a value); goodHigh flips the direction. Returns t (0 good .. 1 bad) or null.
function amtLinear(rows, f, goodHigh) {
  const v = rows.filter(r => r.calls >= AMT_MIN_CALLS).map(f).filter(x => x != null && isFinite(x));
  const lo = Math.min(...v), hi = Math.max(...v);
  return r => { const x = f(r); if (r.calls < AMT_MIN_CALLS || x == null || !isFinite(x) || !(hi > lo)) return null; const t = (x - lo) / (hi - lo); return goodHigh ? 1 - t : t; };
}
// Log scale between two bounds (low = good). t(x) = 0 at lo, 1 at hi.
const amtLogT = (x, lo, hi) => (Math.log(Math.max(x, lo)) - Math.log(lo)) / (Math.log(hi) - Math.log(lo));
// Log position t (0 = cheapest .. 1 = dearest) over the positive values of a column; 0 (free) = 0; null = no value. `all` false = only rows with enough calls.
function amtLogPos(rows, f, all) {
  const v = rows.filter(r => all || r.calls >= AMT_MIN_CALLS).map(f).filter(x => x != null && x > 0);
  const lo = Math.min(...v), hi = Math.max(...v);
  return r => { const x = f(r); if (x == null || (!all && r.calls < AMT_MIN_CALLS)) return null; if (x <= 0) return 0; return hi > lo ? amtLogT(x, lo, hi) : .5; };
}
// Cache: log scale on the MISS rate (1 - cache), fixed bounds: miss 1 % = green, ~5 % = middle, >= 30 % = red. Returns t or null.
const amtCacheT = r => r.calls < AMT_MIN_CALLS || r.cache == null ? null : amtLogT(Math.max(0, 1 - r.cache), 0.01, 0.30);

// Activity sparkline (calls per time bucket) of one scorecard row.
function amtActivity(r, byApp) {   // byApp: true = app row; a row with .color/.label (grouped) uses its own
    const values = r.daily.map(b => Number(b.api_calls || 0)), max = Math.max(1, ...values), w = 77, h = 26;
    const points = values.map((v, i) => `${2 + i * (w - 4) / Math.max(1, values.length - 1)},${h - 2 - v / max * (h - 4)}`);
    const label = byApp ? r.app : r.label || `${r.app}, ${identityLabel(r.model)}`;
    return `<svg class="amt-activity" viewBox="0 0 ${w} ${h}" style="color:${byApp ? appColor(r.app) : r.color || colorOf(r.model)}" role="img" aria-label="${escHtml(label)} activity, ${fmtN(r.calls)} calls"><path d="${points.length ? "M" + points.join(" L") : ""}" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" stroke-linecap="round"/></svg>`;
}

// ↗ on a scorecard row: from Health to Scope, from anywhere else to Health, filtered on the row's app (and model)
function amtLink(r) {
  if (!r.app) return "";
  const exact = r.model && r.prov, toScope = /health/.test(location.pathname), f = exact ? { apps: r.app, models: r.model } : { apps: r.app };
  return goLink(toScope ? "/scope" : "/health", f, `Open ${toScope ? "Scope" : "Health"} on ${r.app}${exact ? " · " + identityLabel(r.model) : ""}`);
}
// "Mix · cache" cells (cache-curve.js cacheGlyphs): one app x model row = [its model row], a By app row = every model of the app
function amtGlyphs(wrap, shown, byApp) {
  if (typeof cacheGlyphs !== "function") return;
  shown.forEach((r, i) => { const td = wrap.querySelector(`td[data-glyph="${i}"]`); if (!td) return;
    const list = byApp ? (((P.apps || {})[r.app] || {}).models || []) : r.src || [r.m];
    cacheGlyphs(td, r.app || null, list, byApp ? r.app : r.label || `${r.app} · ${identityLabel(r.model)}`, byApp ? appColor(r.app) : r.color || colorOf(r.model)); });
}

// Identity columns of a grouped row: one per dimension on (App, Provider, Model); Model shows the base name, dot = row colour.
function amtIdHeads(dims, H) {
  return (dims.includes("app") ? H("app", "App", "l") : "") + (dims.includes("provider") ? H("prov", "Provider", "l") : "") + (dims.includes("model") ? H("model", "Model", "l") : "");
}
function amtIdCells(r, dims) {
  const dot = `<span class="dot" style="background:${r.color}"></span>`, first = dims[0];
  return (dims.includes("app") ? `<td class="l">${first === "app" ? dot : ""}${escHtml(r.app)}${amtLink(r)}</td>` : "")
    + (dims.includes("provider") ? `<td class="l">${first === "provider" ? dot : ""}${escHtml(r.prov)}</td>` : "")
    + (dims.includes("model") ? `<td class="l" title="${escHtml(r.label)}">${first === "model" ? dot : ""}${escHtml(base(r.model))}</td>` : "");
}
function amtDraw(card, all, dims, showActivity = false) {
  const byApp = dims.length === 1 && dims[0] === "app", nId = byApp ? 2 : dims.length;
  const wrap = card.querySelector(".amt-wrap"), foot = card.querySelector(".amt-foot");
  const rows = all.slice().sort((a, b) => { const x = a[AMT_KEY] ?? -1e18, y = b[AMT_KEY] ?? -1e18; return (x > y ? 1 : x < y ? -1 : 0) * AMT_DIR; });
  const shown = rows.slice(0, AMT_SHOWN);
  const maxLat = Math.max(...all.map(r => r.p95), 1);
  const tLat = amtLinear(all, r => r.lat > 0 ? r.lat : null, false), tP95 = amtLinear(all, r => r.p95 > 0 ? r.p95 : null, false);
  const tTps = amtLinear(all, r => r.tps > 0 ? r.tps : null, true), tSlow = amtLinear(all, r => r.slow, false);
  const tPrompt = amtLogPos(all, r => r.prompt > 0 ? r.prompt : null, false), posCost = amtLogPos(all, r => r.cost, false);
  const pos1k = amtLogPos(all, r => r.per1k, true), pos1m = amtLogPos(all, r => r.per1m, true);
  const H = (k, t, cls = "") => `<th class="${cls}" data-k="${k}">${t}${AMT_KEY === k ? (AMT_DIR < 0 ? " ▾" : " ▴") : ""}</th>`;
  // heat on the number: text colour, no cell background
  const tc = t => { const c = heatText(t); return c ? ` style="color:${c}"` : ""; };
  // price bar: width and colour both follow the log position among the rows in scope (green = cheap .. red = dear)
  const price = (v, t, r) => {
    const tokens = (r.m.tokens_in || 0) + (r.m.tokens_out || 0) + (r.m.tokens_cache_read || 0) + (r.m.tokens_cache_write || 0);
    const label = r.freeCalls === r.calls ? "Free" : v != null ? (v ? fmt$(v) : "nil")
      : r.unpricedCalls || r.m.price_source === "unknown" ? "unpriced" : !tokens ? "no usage" : r.cost === 0 ? "nil" : "–";
    return `${label}${v && t != null ? `<span class="mini" style="width:${(6 + 34 * t).toFixed(0)}px;background:${heatColor(t, true)}"></span>` : ""}`;
  };
  const activity = r => amtActivity(r, byApp);
  wrap.innerHTML = `<table class="amt"><thead><tr class="grp"><th colspan="${nId + (showActivity ? 4 : 3)}"></th><th colspan="5" class="g sep">Speed</th><th colspan="3" class="g sep">Context</th><th colspan="3" class="g sep">Price</th><th colspan="2" class="g sep">Scores</th></tr>
    <tr>${byApp ? H("app", "App", "l") + H("modelCount", "Models") : amtIdHeads(dims, H)}${showActivity ? '<th class="l">Activity</th>' : ""}${H("health", "Health", "l")}${H("calls", "Calls")}${H("err", "Err")}
    ${H("lat", "Avg", "sep")}${H("p95", "p95")}${H("tps", "tok/s")}${H("slow", "Slow")}${H("drift", "Drift")}
    ${H("cache", "Cache", "sep")}<th class="l">Mix · cache</th>${H("prompt", "Prompt")}${H("cost", "Cost", "sep")}${H("per1k", "$/1k calls")}${H("per1m", "$/1M tok")}${H("value", "Value", "sep")}${H("vrank", "Verdict", "l")}</tr></thead><tbody>` +
    shown.map((r, i) => `<tr ${byApp ? `data-app="${escHtml(r.app)}"` : r.model && r.prov ? `data-m="${escHtml(r.model)}"` : ""}>${byApp ? `<td class="l"><span class="dot" style="background:${appColor(r.app)}"></span>${escHtml(r.app)}${amtLink(r)}</td><td>${r.modelCount}</td>` : amtIdCells(r, dims)}${showActivity ? `<td class="l">${activity(r)}</td>` : ""}
      <td class="l">${r.health == null ? "–" : `<svg width="22" height="22" data-hg="${i}" style="display:inline-block;vertical-align:middle"></svg> <span style="color:var(--${scoreCls(r.health)[0]})">${r.health}</span>`}</td>
      <td>${fmtN(r.calls)}</td><td>${r.err ? pct(r.err) : "–"}</td>
      <td class="sep"${tc(tLat(r))}>${secs(r.lat)}</td><td${tc(tP95(r))}>${secs(r.p95)}${r.p95 != null ? `<span class="mini" style="width:${36 * r.p95 / maxLat}px;background:var(--accent)"></span>` : ""}</td><td${tc(tTps(r))}>${r.tps == null ? "–" : Math.round(r.tps)}</td><td${tc(tSlow(r))}>${r.slow == null ? "–" : pct(r.slow)}</td>
      <td>${r.drift == null ? "–" : `<span style="color:${r.drift > .2 ? "var(--serious)" : r.drift < 0 ? "var(--good)" : "var(--muted)"}">${r.drift > 0 ? "▲" : "▼"} ${Math.abs(r.drift * 100).toFixed(0)}%</span>`}</td>
      <td class="sep"${tc(amtCacheT(r))}>${pct(r.cache)}</td><td class="l" data-glyph="${i}"></td><td${tc(tPrompt(r))}>${fmtN(r.prompt)}</td>
      <td class="sep" title="Reported ${fmt$(r.reportedCost)} · estimated ${fmt$(r.estimatedCost)} · ${fmtN(r.unpricedCalls)} unpriced calls"${tc(posCost(r))}>${fmt$(r.cost)}</td><td>${price(r.per1k, pos1k(r), r)}</td><td>${price(r.per1m, pos1m(r), r)}</td>
      <td class="sep" style="color:var(--${r.value == null ? "muted" : scoreCls(r.value)[0]})">${r.value == null ? "–" : r.value}</td><td class="l"><span class="verdict ${r.vcls}">${r.verdict}</span></td></tr>`).join("") + "</tbody></table>";
  shown.forEach((r, i) => { if (r.health != null) glyph(wrap.querySelector(`[data-hg="${i}"]`), HEALTH_AXES.map(a => a[1](r.m)), r.health); });
  amtGlyphs(wrap, shown, byApp);
  const idCols = byApp ? [["app", "App"], ["models", "Models"]] : [["app", "App"], ["provider", "Provider"], ["model", "Model"]].filter(([k]) => dims.includes(k));
  const idVals = r => byApp ? [r.app, r.modelCount] : [["app", r.app], ["provider", r.prov], ["model", r.model]].filter(([k]) => dims.includes(k)).map(x => x[1]);
  // export = the rows on screen, in screen order; the Activity sparkline has no value column
  exportLinks(card.querySelector(".xp-bar"), "scorecard-by-" + dims.join("-"), () => ({
    cols: [...idCols, ["health", "Health (0-100)"], ["calls", "Calls"], ["error_rate", "Err (0-1)"],
      ["avg_latency_s", "Avg latency (s)"], ["p95_latency_s", "p95 latency (s)"], ["tokens_per_s", "tok/s"], ["slow_rate", "Slow (0-1)"], ["drift", "Drift (ratio)"],
      ["cache_rate", "Cache (0-1)"], ["avg_prompt_tokens", "Prompt (tokens)"], ["cost_usd", "Cost (USD)"], ["usd_per_1k_calls", "$/1k calls (USD)"], ["usd_per_1m_tokens", "$/1M tok (USD)"],
      ["value", "Value (0-100)"], ["verdict", "Verdict"]],
    rows: shown.map(r => [...idVals(r), r.health, r.calls, r.err, r.lat, r.p95, r.tps, r.slow, r.drift, r.cache, r.prompt, r.cost, r.per1k, r.per1m, r.value, r.verdict]) }));
  foot.innerHTML = rows.length > AMT_SHOWN ? `<button class="amt-more">Show all ${rows.length} rows</button>` : "";
  if (foot.firstChild) foot.firstChild.onclick = () => { AMT_SHOWN = 1e9; amtDraw(card, all, dims, showActivity); };
  wrap.querySelectorAll("th[data-k]").forEach(th => th.onclick = () => {
    const k = th.dataset.k; AMT_DIR = AMT_KEY === k ? -AMT_DIR : (k === "vrank" || k === "app" || k === "model" || k === "prov" ? 1 : -1); AMT_KEY = k; amtDraw(card, all, dims, showActivity);
  });
  wrap.querySelectorAll("tr[data-m]").forEach(tr => { tr.onmouseenter = () => spotlight(tr.dataset.m); tr.onmouseleave = () => spotlight(null); });
}

// "Spend by app and model" card on /scope: App x model rows of the scorecard (cost or calls order) in the right half of the Breakdowns row.
// Shows as many rows as fit the height of "Where it goes" (#flowcard) next to it: at least SBM_ROWS, at most all rows.
// One column (narrow screen) or #flowcard moved to another row by the block layout: SBM_ROWS rows, no measuring.
let SBM_ALL = false, SBM_OBS = null;
const SBM_ROWS = 5, SBM_KEY = "v4.sbmSort";
// sort choice (cost or calls, direction) is remembered across visits; default cost, highest first
function sbmSort() {
  try { const v = JSON.parse(localStorage.getItem(SBM_KEY) || "null"); if (v && (v.k === "cost" || v.k === "calls") && (v.d === 1 || v.d === -1)) return v; } catch (e) { /* no storage: default */ }
  return { k: "cost", d: -1 };
}
const sbmHead = (k, t, sort) => `<th data-k="${k}" title="Sort by ${t.toLowerCase()}" style="cursor:pointer">${t}${sort.k === k ? (sort.d < 0 ? " ▾" : " ▴") : ""}</th>`;
// Natural height of a grid card (the grid stretches both cards of the row to the taller one, so offsetHeight would be the row's).
function sbmNaturalHeight(card) {
  const prev = card.style.alignSelf; card.style.alignSelf = "start";
  const h = card.getBoundingClientRect().height; card.style.alignSelf = prev;
  return h;
}
// Rows that fit under the flow card's natural height, from the card as drawn now (shownCount rows). Returns { n, key }: key = what the answer depends on, so a resize that changes nothing redraws nothing.
function sbmFit(card, shownCount, total) {
  const flow = document.getElementById("flowcard"), tbody = card.querySelector("tbody");
  if (!flow || !tbody || !shownCount || shownCount < 1) return { n: SBM_ROWS, key: "none" };
  const fr = flow.getBoundingClientRect(), cr = card.getBoundingClientRect();
  const sideBySide = fr.height > 0 && cr.height > 0 && Math.abs(fr.top - cr.top) < 2 && Math.abs(fr.left - cr.left) > 8;
  if (!sideBySide) return { n: SBM_ROWS, key: "stacked" };
  const flowH = sbmNaturalHeight(flow), rowH = tbody.getBoundingClientRect().height / shownCount;
  if (!(flowH > 0) || !(rowH > 0)) return { n: SBM_ROWS, key: "none" };
  const n = Math.round(shownCount + Math.floor((flowH - sbmNaturalHeight(card)) / rowH));
  return { n: Math.max(SBM_ROWS, Math.min(total, n)), key: Math.round(flowH) + "|" + Math.round(rowH) + "|" + Math.round(fr.width) };
}
function chartSpendByModel(row, dims = typeof S !== "undefined" && S.scopeBy || ["app", "provider", "model"]) {
  dims = groupDims(dims); const byApp = dims.length === 1 && dims[0] === "app", title = `Spend by ${groupName(dims)}`;
  const old = document.getElementById("sbm"); if (old) old.remove();
  if (SBM_OBS) { SBM_OBS.disconnect(); SBM_OBS = null; }
  const card = document.createElement("div");
  card.className = "card"; card.id = "sbm"; card.dataset.block = "spend-by-model"; card.dataset.blockTitle = "Spend by app and model";   // block id and saved title stay; the shown title follows Group by
  const sort = sbmSort();
  card.innerHTML = `<h3>${escHtml(title)}</h3><p class="q">${escHtml(groupName(dims))} rows by ${sort.k === "calls" ? "calls" : "cost"}, ${sort.d < 0 ? "highest" : "lowest"} first. Cost: $ and share of the total. <a href="#mx" class="sbm-link" style="color:var(--accent);text-decoration:none;white-space:nowrap" title="Every row and column in the Usage scorecard">Full scorecard ↓</a></p><div class="amt-wrap"></div><div class="amt-foot"></div>`;
  row.appendChild(card);
  const all = amtBuildRows(dims).sort((a, b) => (a[sort.k] - b[sort.k]) * sort.d || b.cost - a.cost);
  const wrap = card.querySelector(".amt-wrap"), foot = card.querySelector(".amt-foot");
  if (!all.length) { wrap.innerHTML = `<div class="empty">No rows in scope.</div>`; return; }
  amtStyle();
  const totalCost = sum(all, r => r.cost);
  let fitN = SBM_ROWS, lastKey = null;
  const draw = () => {
    const shown = SBM_ALL ? all : all.slice(0, fitN);
    wrap.innerHTML = `<table class="sbmt"><thead><tr>${amtIdHeads(dims, (k, t) => `<th class="l">${t}</th>`)}<th class="l">Activity</th><th class="l">Health</th>${[["calls", "Calls"]].map(([k, t]) => sbmHead(k, t, sort)).join("")}<th>Cache</th><th class="l" title="Tokens to dollars (square) and price against cache share (line); hover each">Mix · cache</th>${sbmHead("cost", "Cost", sort)}</tr></thead><tbody>` + shown.map((r, i) =>
      `<tr ${r.model && r.prov ? `data-m="${escHtml(r.model)}"` : ""}>${amtIdCells(r, dims)}`
      + `<td class="l">${amtActivity(r, false)}</td>`
      + `<td class="l">${r.health == null ? "–" : `<svg width="22" height="22" data-hg="${i}" style="display:inline-block;vertical-align:middle"></svg> <span style="color:var(--${scoreCls(r.health)[0]})">${r.health}</span>`}</td>`
      + `<td>${fmtN(r.calls)}</td><td${(c => c ? ` style="color:${c}"` : "")(heatText(amtCacheT(r)))}>${pct(r.cache)}</td><td class="l" data-glyph="${i}"></td>`
      + `<td data-share="${totalCost > 0 ? r.cost / totalCost : 0}" title="Reported ${fmt$(r.reportedCost)} · estimated ${fmt$(r.estimatedCost)} · ${fmtN(r.unpricedCalls)} unpriced calls">${fmt$(r.cost)} <span style="color:var(--muted)">${totalCost > 0 ? pct(r.cost / totalCost) : ""}</span></td></tr>`).join("") + "</tbody></table>";
    shown.forEach((r, i) => { if (r.health != null) glyph(wrap.querySelector(`[data-hg="${i}"]`), HEALTH_AXES.map(a => a[1](r.m)), r.health); });
    amtGlyphs(wrap, shown, false);
    wrap.querySelectorAll("th[data-k]").forEach(th => th.onclick = () => {
      const k = th.dataset.k, d = sort.k === k ? -sort.d : -1;
      try { localStorage.setItem(SBM_KEY, JSON.stringify({ k, d })); } catch (e) { /* session only */ }
      chartSpendByModel(row, dims);
    });
    wrap.querySelectorAll("tr[data-m]").forEach(tr => { tr.onmouseenter = () => spotlight(tr.dataset.m); tr.onmouseleave = () => spotlight(null); });
    foot.innerHTML = "";
    if (all.length > SBM_ROWS) {
      foot.innerHTML = `<button class="amt-more">${SBM_ALL ? "Show top " + fitN : "Show all (" + all.length + ")"}</button>`;
      foot.firstChild.onclick = () => { SBM_ALL = !SBM_ALL; chartSpendByModel(row, dims); };
    }
  };
  // Draw with the last count, measure, redraw once if the count changes. The measure reads #flowcard's own height (never the row's), so
  // the table growing cannot feed back; a resize only redraws when its inputs (flow height, row height, flow width) changed.
  const fit = () => {
    const f = sbmFit(card, SBM_ALL ? all.length : fitN, all.length);
    if (f.key === lastKey) return;
    lastKey = f.key;
    if (f.n !== fitN) { fitN = f.n; draw(); const g = sbmFit(card, SBM_ALL ? all.length : fitN, all.length); lastKey = g.key; }
    else if (SBM_ALL) draw();
  };
  draw(); fit();
  if (typeof ResizeObserver === "function") {
    const flow = document.getElementById("flowcard");
    if (flow) { SBM_OBS = new ResizeObserver(() => { if (card.isConnected) fit(); else if (SBM_OBS) { SBM_OBS.disconnect(); SBM_OBS = null; } }); SBM_OBS.observe(flow); SBM_OBS.observe(row); }
  }
}

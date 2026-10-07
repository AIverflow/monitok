"use strict";
// Money chart: Health x Value map. x = health score, y = value score (both 0-100), bubble = cost, colour = model.
// Scores: moneyHealth and VALUE_AXES goodness fns (app.js).
// Own helpers are hv-prefixed (no edits to app.js). Name labels: bubbleLabels() from price-volume.js. Scores are not rounded.
const hvLogT = (v, lo, hi) => (v <= 0 ? 0 : Math.max(0, Math.min(1, (Math.log10(v) - Math.log10(lo)) / (Math.log10(hi) - Math.log10(lo)))));
function hvMoneyHealth(o) {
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
function hvEffPrice(m) { const t = (m.tokens_in || 0) + (m.tokens_cache_read || 0) + (m.tokens_cache_write || 0) + (m.tokens_out || 0); return t && m.price_source !== "unknown" && !(m.unpriced_calls > 0) ? (m.cost || 0) / t * 1e6 : null; }
function hvValueGoodness(m) {
  const e = hvEffPrice(m);
  return [
    m.unpriced_calls || m.in_per_mtok == null ? null : m.in_per_mtok ? 1 - hvLogT(m.in_per_mtok, 0.05, 15) : (m.free_calls === m.api_calls ? 1 : null),
    m.unpriced_calls || m.out_per_mtok == null ? null : m.out_per_mtok ? 1 - hvLogT(m.out_per_mtok, 0.1, 75) : (m.free_calls === m.api_calls ? 1 : null),
    e == null ? null : e ? 1 - hvLogT(e, 0.005, 20) : (m.free_calls === m.api_calls ? 1 : null),
    cacheRate(m) ?? 0,
    m.unpriced_calls ? null : m.tps_per_dollar ? hvLogT(m.tps_per_dollar, 1e5, 1e9) : (m.free_calls === m.api_calls ? 1 : null),
    1 - Math.min(1, ((m.errors || 0) + (m.incomplete_calls || 0)) / Math.max(1, m.api_calls) / 0.2),
  ];
}
const hvHealthScore = m => 100 - hvMoneyHealth(m).health * 100;
function hvValueScore(m) { const bad = hvValueGoodness(m).filter(v => v != null).map(v => 1 - v); return bad.length ? 100 - (0.5 * bad.reduce((x, y) => x + y, 0) / bad.length + 0.5 * Math.max(...bad)) * 100 : null; }

function chartHealthValue(box) {
  const card = hvEl("div", "card", box);
  card.innerHTML = `<h3>Health x Value map</h3><details class="gen-expl"><summary class="q">Which models are healthy and good value?</summary><p class="q">Observed technical health and cost value for this selection. Higher scores indicate stronger observed health and value; this does not measure answer quality. Performance also depends on workload, including context and output length. Unknown price axes are left out of Value. Unknown pricing is shown at the neutral midpoint with Value unavailable. Grey dashed = fewer than 3 calls (low data) or unavailable pricing.</p></details>`;
  const models = (P && P.models || []).filter(m => (m.api_calls || 0) > 0);
  if (!models.length) { card.insertAdjacentHTML("beforeend", `<div class="empty">No data in scope.</div>`); return; }
  const tot = P.totals && P.totals.cost || sum(models, m => m.cost) || 1;
  const pts = models.map(m => {
    const low = (m.api_calls || 0) < 3;
    return { m, x: hvHealthScore(m), y: hvValueScore(m), low, r: low ? 4 : 5 + 17 * Math.sqrt((m.cost || 0) / tot) };
  }).sort((a, b) => b.r - a.r);   // big first, small on top
  card.insertAdjacentHTML("beforeend", `<div class="legend"><span style="--c:transparent">Colour = model</span><span style="--c:transparent">Size = observed cost</span><span style="--c:transparent">Grey dashed = low data or unpriced</span></div>`);
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("width", "100%"); svg.setAttribute("height", 340);
  card.appendChild(svg);
  const W = svg.clientWidth || 560, H = 340, L = 44, R = 12, T = 10, B = 38, pw = W - L - R, ph = H - T - B;
  const X = v => L + v / 100 * pw, Y = v => T + (1 - v / 100) * ph;
  [0, 25, 50, 75, 100].forEach(v => {
    el("line", { x1: X(v), x2: X(v), y1: T, y2: T + ph, stroke: css("--grid") }, svg);
    el("line", { x1: L, x2: L + pw, y1: Y(v), y2: Y(v), stroke: css("--grid") }, svg);
    el("text", { x: X(v), y: T + ph + 14, "text-anchor": "middle", fill: css("--muted"), "font-size": 10 }, svg).textContent = v;
    el("text", { x: L - 6, y: Y(v) + 3, "text-anchor": "end", fill: css("--muted"), "font-size": 10 }, svg).textContent = v;
  });
  el("text", { x: L + pw / 2, y: H - 4, "text-anchor": "middle", fill: css("--muted"), "font-size": 11 }, svg).textContent = "health score →";
  const yl = el("text", { x: 12, y: T + ph / 2, "text-anchor": "middle", fill: css("--muted"), "font-size": 11, transform: `rotate(-90 12 ${T + ph / 2})` }, svg); yl.textContent = "value score →";
  // quadrant guides at 50/50
  el("line", { x1: X(50), x2: X(50), y1: T, y2: T + ph, stroke: css("--axis"), "stroke-dasharray": "4 3" }, svg);
  el("line", { x1: L, x2: L + pw, y1: Y(50), y2: Y(50), stroke: css("--axis"), "stroke-dasharray": "4 3" }, svg);
  const ql = (x, y, anchor, txt, strong) => { const t = el("text", { x, y, "text-anchor": anchor, fill: strong ? css("--ink") : css("--muted"), "font-size": strong ? 11 : 10, "font-weight": strong ? 600 : 400, opacity: strong ? 0.9 : 0.75 }, svg); t.textContent = txt; };
  ql(L + pw - 6, T + 14, "end", "higher health · higher value", true);
  ql(L + 6, T + ph - 6, "start", "lower health · lower value", true);
  ql(L + 6, T + 14, "start", "lower health · higher value");
  ql(L + pw - 6, T + ph - 6, "end", "higher health · lower value");
  pts.forEach(p => {
    const fill = p.low ? css("--other") : colorOf(p.m.name);
    const c = el("circle", { cx: X(p.x), cy: Y(p.y == null ? 50 : p.y), r: p.r, fill, "fill-opacity": p.low ? 0.7 : 0.85, stroke: p.low || p.y == null ? css("--muted") : css("--surface"),
      "stroke-width": p.low || p.y == null ? 1.5 : 2, "stroke-dasharray": p.low || p.y == null ? "2 2" : null, "data-m": p.m.name }, svg);
    hover(c, () => `<b>${escHtml(disp(p.m.name))}</b><br>health ${p.x.toFixed(0)} · value ${p.y == null ? "unavailable" : p.y.toFixed(0)}<br>reported ${fmt$(p.m.actual_cost || 0)} · estimated ${fmt$(p.m.estimated_cost || 0)} (${pct((p.m.cost || 0) / tot)} of spend) · ${fmtN(p.m.api_calls)} calls${p.m.unpriced_calls ? `<br>${fmtN(p.m.unpriced_calls)} unpriced calls` : ""}`
      + (p.low ? `<br><span style="color:var(--muted)">low data (&lt; 3 calls): score unreliable</span>` : ""), p.m.name);
  });
  bubbleLabels(svg, pts.filter(p => !p.low && p.y != null).map(p => ({ m: p.m, cx: X(p.x), cy: Y(p.y), r: p.r })), { x0: L, x1: L + pw, y0: T, y1: T + ph });  // pts is sorted big first (needs price-volume.js)
}
function hvEl(tag, cls, parent) { const e = document.createElement(tag); e.className = cls; parent.appendChild(e); return e; }

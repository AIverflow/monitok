"use strict";
// Latency range per model. Bar = p50 -> p95, dot = p50, tick = avg, hollow dot = max.
// Rows: top 12 models by calls with >=5 measurable and tps_median>0, p50>0, sorted fastest p50 first. Linear x axis.
// Percentiles come straight from the server (P.models[].lat_*_ms); never recombined. Own helpers are lr-prefixed.
const lrFmtS = v =>(v == null || isNaN(v)) ? "–" : (v >= 10 ? v.toFixed(0) : v >= 1 ? v.toFixed(1) : v.toFixed(2)) + "s";

function chartLatencyRange(box) {
  const card = document.createElement("div");
  card.className = "card";
  card.innerHTML = `<h3>Latency range per model — p50 to p95 bar, avg and max marks</h3>
    <details class="gen-expl"><summary>How to read this chart</summary><p class="q">p50 to p95 shows the latency range; the tick marks the average and the hollow dot the maximum. Linear scale from zero; a maximum beyond the scale is marked at the edge. Right label = p95 − p50. Top 12 models by calls with at least 5 measurable calls.</p></details>`;
  box.appendChild(card);
  const rows = ((P && P.models) || [])
    .filter(m => (m.measurable || 0) >= 5 && (m.tps_median || 0) > 0)
    .sort((a, b) => b.api_calls - a.api_calls).slice(0, 12)
    .map(m => ({ m, p50: (m.lat_p50_ms || 0) / 1000, p95: (m.lat_p95_ms || 0) / 1000, avg: (m.lat_avg_ms || 0) / 1000, max: (m.lat_max_ms || 0) / 1000 }))
    .filter(o => o.p50 > 0).sort((a, b) => a.p50 - b.p50);
  if (!rows.length) { card.insertAdjacentHTML("beforeend", `<div class="empty">No data in scope.</div>`); return; }
  const accent = css("--accent");
  card.insertAdjacentHTML("beforeend", `<div class="legend">`
    + `<span><span style="display:inline-block;width:18px;height:8px;border-radius:4px;background:${css("--other")};opacity:.6;margin-right:5px"></span>p50 → p95 range</span>`
    + `<span><span style="display:inline-block;width:9px;height:9px;border-radius:50%;background:${css("--ink2")};margin-right:5px"></span>p50</span>`
    + `<span><span style="display:inline-block;width:2px;height:12px;background:${css("--avg")};margin-right:6px;vertical-align:-2px"></span>avg</span>`
    + `<span><span style="display:inline-block;width:8px;height:8px;border-radius:50%;border:1.5px solid ${css("--muted")};margin-right:5px"></span>max</span>`
    + `<span>Colour = model (names are on the axis)</span></div>`);
  const rh = 26, H = 30 + rows.length * rh;
  const svg = el("svg", { width: "100%", height: H }, card);
  const W = svg.clientWidth || 600, L = 130, R = 70, top = 6, ph = H - 30 - top, pw = W - L - R;
  const vals = rows.flatMap(o => [o.p50, o.p95, o.avg]).filter(v => v > 0);
  const max = Math.max(...vals), rawStep = max / 4, magnitude = Math.pow(10, Math.floor(Math.log10(rawStep)));
  const scaled = rawStep / magnitude, step = (scaled <= 1 ? 1 : scaled <= 2 ? 2 : scaled <= 5 ? 5 : 10) * magnitude;
  const count = Math.ceil(max / step), hi = count * step;
  const x = v => L + Math.min(hi, Math.max(0, v)) / hi * pw;
  const grid = css("--grid"), axis = css("--axis"), surface = css("--surface"), avg = css("--avg"), ink2 = css("--ink2"), muted = css("--muted");
  Array.from({ length: count + 1 }, (_, i) => i * step).forEach(t => {
    el("line", { x1: x(t), x2: x(t), y1: top, y2: top + ph, stroke: grid }, svg);
    el("text", { x: x(t), y: H - 10, "text-anchor": "middle" }, svg).textContent = t === 0 ? "0s" : lrFmtS(t);
  });
  el("line", { x1: L, x2: L, y1: top, y2: top + ph, stroke: axis }, svg);
  rows.forEach((o, i) => {
    const cy = top + rh * i + rh / 2, c = colorOf(o.m.name), g = el("g", { "data-m": o.m.name }, svg);
    const x0 = x(o.p50), x1 = Math.max(x(o.p95), x0 + 1);
    el("text", { x: L - 8, y: cy + 4, "text-anchor": "end", class: "lab" }, g).textContent = disp(o.m.name);
    el("rect", { x: x0, y: cy - 5, width: x1 - x0, height: 10, rx: 4, fill: c, opacity: .45 }, g);
    if (o.avg > 0) el("line", { x1: x(o.avg), x2: x(o.avg), y1: cy - 8, y2: cy + 8, stroke: avg, "stroke-width": 2 }, g);
    if (o.max > 0) {
      el("circle", { cx: x(o.max), cy, r: 4, fill: "none", stroke: muted, "stroke-width": 1.5 }, g);
      if (o.max > hi) el("text", { x: x(o.max) + 6, y: cy - 5, class: "lab" }, g).textContent = ">";
    }
    el("circle", { cx: x0, cy, r: 5, fill: c, stroke: surface, "stroke-width": 2 }, g);
    const endX = Math.max(x1, o.avg > 0 ? x(o.avg) : 0, o.max > 0 ? x(o.max) : 0);
    el("text", { x: endX + 8, y: cy + 4, class: "lab" }, g).textContent = "±" + lrFmtS(o.p95 - o.p50);
    const hit = el("rect", { x: 0, y: cy - rh / 2, width: W, height: rh, fill: "transparent" }, g);
    hover(hit, () => `<b>${escHtml(o.m.name)}</b><br>p50 ${lrFmtS(o.p50)} · p95 ${lrFmtS(o.p95)}<br>jitter ${lrFmtS(o.p95 - o.p50)} · avg ${lrFmtS(o.avg)} · max ${lrFmtS(o.max)}<br>${fmtN(o.m.api_calls)} calls`, o.m.name);
  });
}

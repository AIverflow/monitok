"use strict";
// Health: Quadrant A "work vs wait". x = avg output tokens/call (log), y = avg latency (log),
// size = calls, colour = model (v4 registry) + direct labels for the busiest. Diagonals are iso-speed lines (tok/s = x / y).
// Right = longer answers (workload); up-left across the diagonals = fewer tok/s (model/provider fault).
let qaSeq = 0;  // unique clipPath id per render
// bounding box of a placed text (anchor + baseline, 11px font); falls back to an estimate when not laid out
function qaBox(t) {
  const x = +t.getAttribute("x"), y = +t.getAttribute("y"), an = t.getAttribute("text-anchor") || "start";
  const w = t.getComputedTextLength() || t.textContent.length * 6.2, x0 = an === "end" ? x - w : an === "middle" ? x - w / 2 : x;
  return { x0, x1: x0 + w, y0: y - 8, y1: y + 2 };
}
// label placement: first free offset of right, left, above, below, diagonals; a label that fits nowhere is dropped (tooltip still has it)
function qaPlace(svg, items, circles, rects, bounds, attrs) {
  const placed = [], G = 3, PAD = 2;
  const hitsCircle = b => circles.some(c => { const nx = Math.max(b.x0, Math.min(c.cx, b.x1)), ny = Math.max(b.y0, Math.min(c.cy, b.y1)); return (c.cx - nx) ** 2 + (c.cy - ny) ** 2 < (c.r + PAD) ** 2; });
  const hitsRect = (b, list) => list.some(o => !(b.x1 + PAD < o.x0 || b.x0 - PAD > o.x1 || b.y1 + PAD < o.y0 || b.y0 - PAD > o.y1));
  items.forEach(it => {
    const { cx, cy, r } = it, k = r * .71 + G;
    const cands = [[cx + r + G, cy + 4, "start"], [cx - r - G, cy + 4, "end"], [cx, cy - r - G - 2, "middle"], [cx, cy + r + G + 8, "middle"],
      [cx + k, cy - k - 2, "start"], [cx - k, cy - k - 2, "end"], [cx + k, cy + k + 8, "start"], [cx - k, cy + k + 8, "end"]];
    for (const [x, y, anchor] of cands) {
      const t = el("text", { x, y, "text-anchor": anchor, "data-m": it.name, ...attrs }, svg);
      t.textContent = it.s;
      const b = qaBox(t);
      if (b.x0 < bounds.x0 || b.x1 > bounds.x1 || b.y0 < bounds.y0 || b.y1 > bounds.y1 || hitsCircle(b) || hitsRect(b, placed) || hitsRect(b, rects)) { t.remove(); continue; }
      placed.push(b); return;
    }
    // no free spot: label dropped
  });
}

function chartQuadrantA(box) {
  const card = document.createElement("div"); card.className = "card"; box.appendChild(card);
  card.innerHTML = `<h3>Quadrant A — "work vs wait": output size × latency, iso-speed lines</h3>
    <details class="gen-expl"><summary class="q">Slow because it writes a lot, or because each token is slow?</summary><p class="q">Right = longer answers (workload). Across the diagonals, up-left = fewer tokens per second (model/provider). Two dots at the same height can have opposite causes. Models with under 5 measurable calls are left out.</p></details>`;
  // same selection as v3: models with >= 5 measurable calls and a median speed, top 12 by calls
  const ms = ((P && P.models) || []).filter(m => (m.measurable || 0) >= 5 && (m.tps_median || 0) > 0).sort((a, b) => b.api_calls - a.api_calls).slice(0, 12);
  const maxC = Math.max(1, ...ms.map(m => m.api_calls));
  const pts = ms.map(m => ({ m, x: Math.max(1, m.measurable > 0 ? (m.total_out || 0) / m.measurable : (m.api_calls ? (m.tokens_out || 0) / m.api_calls : 0)),
    y: (m.lat_avg_ms || 0) / 1000, r: 4 + 16 * Math.sqrt(Math.max(0, m.api_calls) / maxC) })).filter(p => p.y > 0);
  if (!pts.length) { card.insertAdjacentHTML("beforeend", `<div class="empty">No data in scope.</div>`); return; }
  card.insertAdjacentHTML("beforeend", `<div class="legend"><span style="--c:transparent">Colour = model</span><span style="--c:transparent">Size = calls</span><span style="--c:transparent">Dashed = constant speed</span></div>`);
  const svg = el("svg", { width: "100%", height: 340, role: "img" }, card);
  const W = svg.clientWidth || 600, H = 340, ml = 52, mr = 14, mt = 10, mb = 38, w = W - ml - mr, h = H - mt - mb;
  const lg = Math.log10, x0 = Math.min(...pts.map(p => p.x)) / 1.6, x1 = Math.max(...pts.map(p => p.x)) * 1.6;
  const y0 = Math.min(...pts.map(p => p.y)) / 1.6, y1 = Math.max(...pts.map(p => p.y)) * 1.6;
  const X = v => ml + (lg(v) - lg(x0)) / (lg(x1) - lg(x0)) * w, Y = v => mt + (1 - (lg(v) - lg(y0)) / (lg(y1) - lg(y0))) * h;
  const txt = (s, a) => { const t = el("text", { "font-size": 10, fill: "var(--muted)", ...a }, svg); t.textContent = s; return t; };
  const clip = "qa-clip-" + (++qaSeq); el("clipPath", { id: clip }, el("defs", {}, svg)).appendChild(el("rect", { x: ml, y: mt, width: w, height: h }));
  [10, 30, 100, 300, 1000, 3000, 10000].filter(v => v >= x0 * .999 && v <= x1 * 1.001).forEach(v => {
    el("line", { x1: X(v), x2: X(v), y1: mt, y2: mt + h, stroke: "var(--grid)" }, svg); txt(fmtN(v), { x: X(v), y: mt + h + 14, "text-anchor": "middle" }); });
  [0.1, 0.3, 1, 3, 10, 30, 100].filter(v => v >= y0 * .999 && v <= y1 * 1.001).forEach(v => {
    el("line", { x1: ml, x2: ml + w, y1: Y(v), y2: Y(v), stroke: "var(--grid)" }, svg); txt(v + "s", { x: ml - 6, y: Y(v) + 3, "text-anchor": "end" }); });
  el("rect", { x: ml, y: mt, width: w, height: h, fill: "none", stroke: "var(--axis)" }, svg);
  txt("avg output tokens / call (log) →", { x: ml + w / 2, y: H - 6, "text-anchor": "middle" });
  txt("avg latency, s (log) →", { transform: `translate(11,${mt + h / 2}) rotate(-90)`, "text-anchor": "middle" });
  // iso-speed lines: latency = outTokens / (tok/s); label at the exit point inside the plot
  const isoRects = [];
  [25, 50, 100, 200, 400].forEach(t => {
    const ax = X(x0), ay = Y(x0 / t), bx = X(x1), by = Y(x1 / t);
    el("line", { x1: ax, y1: ay, x2: bx, y2: by, stroke: "var(--axis)", "stroke-width": 1, "stroke-dasharray": "3 3", "clip-path": `url(#${clip})` }, svg);
    for (let f = 1; f >= 0; f -= .005) {
      const px = ax + (bx - ax) * f, py = ay + (by - ay) * f;
      if (px >= ml && px <= ml + w - 2 && py >= mt + 2 && py <= mt + h) { isoRects.push(qaBox(txt(t + " tok/s", { x: px - 3, y: Math.max(mt + 10, py - 4), "text-anchor": "end", "font-size": 9.5 }))); break; }
    }
  });
  // bubbles, big first so small ones stay hoverable; busiest 6 get a direct label (colour is never the only signal)
  const thr = (ms[5] || ms[ms.length - 1]).api_calls;
  const circles = pts.map(p => ({ cx: X(p.x), cy: Y(p.y), r: p.r }));
  [...pts].sort((a, b) => b.r - a.r).forEach(p => {
    el("circle", { cx: X(p.x), cy: Y(p.y), r: p.r, fill: colorOf(p.m.name), "fill-opacity": .75, stroke: "var(--surface)", "stroke-width": 2, "data-m": p.m.name, tabindex: 0,
      "aria-label": `${disp(p.m.name)}: ${secs(p.y)} avg latency, ${fmtN(p.x)} out tokens per call` }, svg);
  });
  const labels = [...pts].filter(p => p.m.api_calls >= thr).sort((a, b) => b.m.api_calls - a.m.api_calls)
    .map(p => ({ s: disp(p.m.name), name: p.m.name, cx: X(p.x), cy: Y(p.y), r: p.r }));
  qaPlace(svg, labels, circles, isoRects, { x0: ml, x1: ml + w, y0: mt, y1: mt + h }, { fill: "var(--ink2)", "font-size": 11, "pointer-events": "none" });
  // hover layer on top: model dims others
  pts.forEach(p => {
    const c = el("circle", { cx: X(p.x), cy: Y(p.y), r: p.r, fill: "transparent" }, svg);
    hover(c, () => `<b>${escHtml(disp(p.m.name))}</b><br>${secs(p.y)} avg latency<br>${fmtN(p.x)} out tok/call<br>${(p.m.tps_overall || 0).toFixed(0)} tok/s effective<br>${fmtN(p.m.api_calls)} calls · ${escHtml(p.m.provider)}`, p.m.name);
  });
}

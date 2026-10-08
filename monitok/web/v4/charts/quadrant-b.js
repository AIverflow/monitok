"use strict";
// Quadrant B — speed x predictability (4D).
// x = median tok/s (linear), y = p95/p50 latency (log, up = spikier), size = calls, colour = avg prompt tokens/call (1K..300K, log).
// Quadrant split = call-weighted median of x and y. Percentiles are read per model, never recombined. Source: P.models.
function chartQuadrantB(box) {
  const card = document.createElement("div");
  card.className = "card";
  card.innerHTML = `<h3>Quadrant B — speed × predictability (4D)</h3>
    <details class="gen-expl"><summary class="q">Which models are both fast and predictable?</summary><p class="q">Does prompt size go with spiky tails? Bottom-right = fast and steady, top-left = slow and spiky. Tail ratio p95 ÷ p50 is scale-free: 2s/6s and 10s/30s are equally spiky (3×).</p></details>`;
  box.appendChild(card);
  const ms = ((P && P.models) || []).filter(m => (m.measurable || 0) >= 5 && (m.tps_median || 0) > 0)
    .sort((a, b) => b.api_calls - a.api_calls).slice(0, 12);
  const maxC = Math.max(1, ...ms.map(m => m.api_calls));
  const pts = ms.map(m => {
    const p50 = (m.lat_p50_ms || 0) / 1000, p95 = (m.lat_p95_ms || 0) / 1000;
    return { m, x: m.tps_median, y: p50 > 0 ? p95 / p50 : null, p50, p95, r: 4 + 16 * Math.sqrt(Math.max(0, m.api_calls) / maxC), t: qbLogT(m.avg_prompt_tokens || 0, 1000, 300000) };
  }).filter(p => p.y);
  if (!pts.length) { card.insertAdjacentHTML("beforeend", `<div class="empty">No data in scope.</div>`); return; }
  const dark = document.body.dataset.theme !== "light";
  const ramp = t => { t = Math.max(0, Math.min(1, 0.15 + 0.85 * t)); if (dark) t = 0.25 + 0.75 * t; const r = dark ? QB_SEQ.slice().reverse() : QB_SEQ; return r[Math.round(t * (r.length - 1))]; };
  const lg = document.createElement("div");
  lg.className = "legend";
  lg.innerHTML = `<span style="--c:transparent">Colour = avg prompt tokens/call</span><span style="--c:${ramp(0)}">1K</span><span style="--c:${ramp(.5)}">~17K</span><span style="--c:${ramp(1)}">300K</span><span style="--c:transparent">Size = calls</span>`;
  card.appendChild(lg);
  const svg = el("svg", { width: "100%", height: 340 }, card);
  drawQuadrantB(svg, pts, ramp);
}

// bounding box of a placed text (anchor + baseline); falls back to an estimate when not laid out
function qbBox(t) {
  const x = +t.getAttribute("x"), y = +t.getAttribute("y"), an = t.getAttribute("text-anchor") || "start";
  const w = t.getComputedTextLength() || t.textContent.length * 6.2, x0 = an === "end" ? x - w : an === "middle" ? x - w / 2 : x;
  return { x0, x1: x0 + w, y0: y - 8, y1: y + 2 };
}
// label placement: first free offset of right, left, above, below, diagonals; a label that fits nowhere is dropped (tooltip still has it)
function qbPlace(svg, items, circles, rects, bounds, attrs) {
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
      const b = qbBox(t);
      if (b.x0 < bounds.x0 || b.x1 > bounds.x1 || b.y0 < bounds.y0 || b.y1 > bounds.y1 || hitsCircle(b) || hitsRect(b, placed) || hitsRect(b, rects)) { t.remove(); continue; }
      placed.push(b); return;
    }
    // no free spot: label dropped
  });
}

const QB_SEQ = ["#cde2fb", "#b7d3f6", "#9ec5f4", "#86b6ef", "#6da7ec", "#5598e7", "#3987e5", "#2a78d6", "#256abf", "#1c5cab", "#184f95", "#104281", "#0d366b"];
const qbLogT = (v, lo, hi) => (v <= 0 ? 0 : Math.max(0, Math.min(1, (Math.log10(v) - Math.log10(lo)) / (Math.log10(hi) - Math.log10(lo)))));

function drawQuadrantB(svg, pts, ramp) {
  const W = svg.clientWidth || 600, H = 340, L = 54, R = 14, top = 10, Bm = 40, pw = W - L - R, ph = H - top - Bm;
  const grid = css("--grid"), axis = css("--axis"), ink = css("--ink"), ink2 = css("--ink2"), surface = css("--surface");
  const wMedian = pairs => { const s = pairs.slice().sort((a, b) => a[0] - b[0]), tot = s.reduce((a, p) => a + p[1], 0); let acc = 0; for (const p of s) { acc += p[1]; if (acc >= tot / 2) return p[0]; } return null; };
  const qx = wMedian(pts.map(p => [p.x, p.m.api_calls])), qy = wMedian(pts.map(p => [p.y, p.m.api_calls]));
  const xs = pts.map(p => p.x), ys = pts.map(p => p.y);
  const x0 = 0, x1 = Math.max(...xs) * 1.1;
  const y0 = Math.min(1, ...ys) / 1.15, y1 = Math.max(...ys) * 1.25;
  const x = v => L + (v - x0) / (x1 - x0) * pw;
  const y = v => top + ph - (Math.log10(v) - Math.log10(y0)) / (Math.log10(y1) - Math.log10(y0)) * ph;
  // y grid (log) + ticks
  [1, 1.5, 2, 3, 5, 10, 20].filter(v => v >= y0 && v <= y1).forEach(v => {
    el("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), stroke: grid }, svg);
    el("text", { x: L - 6, y: y(v) + 4, "text-anchor": "end" }, svg).textContent = v + "×";
  });
  // x grid (linear, nice step)
  const raw = x1 / 6, mag = Math.pow(10, Math.floor(Math.log10(raw))), step = [1, 2, 5, 10].map(k => k * mag).find(s => s >= raw);
  for (let v = 0; v <= x1; v += step) {
    el("line", { x1: x(v), x2: x(v), y1: top, y2: top + ph, stroke: grid }, svg);
    el("text", { x: x(v), y: top + ph + 14, "text-anchor": "middle" }, svg).textContent = fmtN(v);
  }
  el("line", { x1: L, x2: W - R, y1: top + ph, y2: top + ph, stroke: axis }, svg);
  el("text", { x: L + pw / 2, y: H - 6, "text-anchor": "middle" }, svg).textContent = "median tokens / s →  faster";
  const yt = el("text", { transform: `translate(12,${top + ph / 2}) rotate(-90)`, "text-anchor": "middle" }, svg);
  yt.textContent = "p95 ÷ p50 (log) ↑ spikier";
  // quadrant split + corner captions
  el("line", { x1: x(qx), x2: x(qx), y1: top, y2: top + ph, stroke: axis }, svg);
  el("line", { x1: L, x2: W - R, y1: y(qy), y2: y(qy), stroke: axis }, svg);
  const capRects = [];
  const cap = (t, cx, cy, anchor) => { const e = el("text", { x: cx, y: cy, "text-anchor": anchor, "font-weight": 600 }, svg); e.style.fontSize = "10.5px"; e.textContent = t; capRects.push(qbBox(e)); };
  cap("slow & spiky", L + 6, top + 12, "start"); cap("fast but spiky", W - R - 6, top + 12, "end");
  cap("slow & steady", L + 6, top + ph - 6, "start"); cap("fast & steady ✓", W - R - 6, top + ph - 6, "end");
  // bubbles (big first so small stay hoverable), labels for the 7 biggest by calls
  const order = pts.slice().sort((a, b) => b.r - a.r);
  order.forEach(p => {
    const cx = x(p.x), cy = y(p.y), nm = p.m.name;
    const c = el("circle", { cx, cy, r: p.r, fill: ramp(p.t), "fill-opacity": .9, stroke: surface, "stroke-width": 2, "data-m": nm }, svg);
    hover(c, () => `<b>${escHtml(disp(nm))}</b><br>${p.x.toFixed(0)} tok/s median<br>${p.y.toFixed(1)}× tail (p50 ${secs(p.p50)} → p95 ${secs(p.p95)})<br>${fmtN(p.m.avg_prompt_tokens || 0)} prompt tok/call<br>${fmtN(p.m.api_calls)} calls`, nm);
  });
  // pts is already sorted by calls (desc), so the first 7 are the biggest
  const circles = pts.map(p => ({ cx: x(p.x), cy: y(p.y), r: p.r }));
  const labels = pts.slice(0, 7).map(p => ({ s: disp(p.m.name), name: p.m.name, cx: x(p.x), cy: y(p.y), r: p.r }));
  qbPlace(svg, labels, circles, capRects, { x0: L, x1: W - R, y0: top, y1: top + ph }, { class: "lab", "pointer-events": "none" });
}

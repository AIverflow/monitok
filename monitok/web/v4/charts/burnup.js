"use strict";
// Burn-up: cumulative spend compared with the same elapsed position in the previous period.
function chartBurnup(box) {
  const card = document.createElement("div");
  card.className = "card";
  card.innerHTML = `<h3>Burn-up — cumulative spend vs previous period</h3>
    <p class="q">Orange = more spend than at the same point in the previous period; green = less.</p>`;
  box.appendChild(card);
  const B = (P && P.daily) || [];
  if (!B.length || !B.some(b => b.cost > 0)) { card.insertAdjacentHTML("beforeend", `<div class="empty">No data in scope.</div>`); return; }
  const previous = (P && P.previous_daily) || [];
  if (!previous.length) {
    card.insertAdjacentHTML("beforeend", `<div class="empty">No spend in the previous period for this scope.</div>`);
    return;
  }
  const svg = el("svg", { width: "100%", height: 230 }, card);
  drawBurnup(svg, B, previous);
}

function drawBurnup(svg, B, previous) {
  const W = svg.clientWidth || 600, H = 230, L = 50, R = 10, top = 8, Bm = 22, ph = H - Bm - top;
  const cumulative = rows => {
    const values = [];
    rows.reduce((sum, row, i) => (values[i] = sum + (row.cost || 0)), 0);
    return values;
  };
  const cum = cumulative(B), prevCum = cumulative(previous), n = B.length;
  const atElapsedPosition = i => {
    if (n <= 1 || prevCum.length <= 1) return prevCum[prevCum.length - 1] || 0;
    const pos = i / (n - 1) * (prevCum.length - 1), lo = Math.floor(pos), hi = Math.min(prevCum.length - 1, lo + 1);
    return prevCum[lo] + (prevCum[hi] - prevCum[lo]) * (pos - lo);
  };
  const alignedPrev = B.map((_, i) => atElapsedPosition(i));
  const max = Math.max(cum[cum.length - 1] || 0, prevCum[prevCum.length - 1] || 0) || 1e-9;
  const span = Math.max(1, n - 1), x = i => L + i / span * (W - L - R), y = v => top + ph - v / max * ph;
  const grid = css("--grid"), axis = css("--axis"), ink = css("--ink"), ink2 = css("--ink2"), now = css("--line-now"), before = css("--line-prev");
  [0, .5, 1].forEach(f => {
    el("line", { x1: L, x2: W - R, y1: y(max * f), y2: y(max * f), stroke: f ? grid : axis }, svg);
    el("text", { x: L - 6, y: y(max * f) + 4, "text-anchor": "end" }, svg).textContent = fmt$(max * f);
  });
  // Shade the difference by whether current spend is above or below the prior period.
  for (let i = 0; i < n - 1; i++) {
    const gap0 = cum[i] - alignedPrev[i], gap1 = cum[i + 1] - alignedPrev[i + 1];
    const col = (gap0 + gap1) / 2 >= 0 ? css("--serious") : css("--good");
    el("path", { d: `M${x(i)},${y(cum[i])} L${x(i + 1)},${y(cum[i + 1])} L${x(i + 1)},${y(alignedPrev[i + 1])} L${x(i)},${y(alignedPrev[i])} Z`, fill: col, opacity: .25 }, svg);
  }
  el("path", { d: "M" + alignedPrev.map((v, i) => x(i) + "," + y(v)).join(" L"), fill: "none", stroke: before, "stroke-width": 1.5, "stroke-dasharray": "5 4", "stroke-linejoin": "round" }, svg);
  el("path", { d: "M" + cum.map((v, i) => x(i) + "," + y(v)).join(" L"), fill: "none", stroke: now, "stroke-width": 2, "stroke-linejoin": "round" }, svg);
  el("circle", { cx: x(n - 1), cy: y(cum[n - 1]), r: 4.5, fill: now, stroke: css("--surface"), "stroke-width": 2 }, svg);
  el("text", { x: x(n - 1) - 8, y: y(cum[n - 1]) + 16, "text-anchor": "end", class: "lab-b" }, svg).textContent = fmt$(cum[n - 1]);
  // Mark the largest gap from the reference curve.
  let gi = 0;
  cum.forEach((v, i) => { if (Math.abs(v - alignedPrev[i]) > Math.abs(cum[gi] - alignedPrev[gi])) gi = i; });
  const gap = cum[gi] - alignedPrev[gi], ahead = gap > 0;
  el("line", { x1: x(gi), x2: x(gi), y1: y(cum[gi]), y2: y(alignedPrev[gi]), stroke: ink2 }, svg);
  const rightSide = x(gi) > W * 0.7;
  el("text", { x: x(gi) + (rightSide ? -6 : 6), y: (y(cum[gi]) + y(alignedPrev[gi])) / 2 + 4, class: "lab", "text-anchor": rightSide ? "end" : "start" }, svg)
    .textContent = `${ahead ? "+" : "-"}${fmt$(Math.abs(gap))} ${ahead ? "above" : "below"} previous period`;
  const step = Math.ceil(n / 6);
  B.forEach((b, i) => { if (i % step === 0) el("text", { x: x(i), y: H - 5, "text-anchor": "middle" }, svg).textContent = tlab(b.ts); });
  // Crosshair and tooltip show both cumulative totals at the same elapsed position.
  const cross = el("line", { y1: top, y2: top + ph, stroke: axis, visibility: "hidden" }, svg);
  const hit = el("rect", { x: L, y: top, width: W - L - R, height: ph, fill: "transparent" }, svg);
  let idx = 0;
  const indexAt = ev => Math.max(0, Math.min(n - 1, Math.round((ev.offsetX - L) / (W - L - R) * (n - 1))));
  hit.addEventListener("mousemove", ev => {
    idx = indexAt(ev);
    cross.setAttribute("x1", x(idx)); cross.setAttribute("x2", x(idx)); cross.setAttribute("visibility", "visible");
  });
  hit.addEventListener("mouseleave", () => cross.setAttribute("visibility", "hidden"));
  hover(hit, () => {
    const d = cum[idx] - alignedPrev[idx];
    return `<b>${tlab(B[idx].ts)}</b><br>current cumulative ${fmt$(cum[idx])}<br>previous period at same elapsed point ${fmt$(alignedPrev[idx])}<br>`
      + `${d >= 0 ? "above" : "below"} previous period by ${fmt$(Math.abs(d))}<br>this bucket ${fmt$(B[idx].cost || 0)}`;
  });
  // points sit on bucket centres: each bucket spans half a step either side, clamped to the plot
  const cell = (W - L - R) / span;
  zoomBrush(svg, hit, B, indexAt, i => Math.max(L, x(i) - cell / 2), i => Math.min(W - R, x(i) + cell / 2), top, ph);   // drag = Custom window
}

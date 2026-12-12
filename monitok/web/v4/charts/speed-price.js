"use strict";
// Speed x price: one dot per app x model. x = observed $ per 1k requests (log, zero at the left edge), y = median tok/s.
// Size = calls. Colour = model (colorOf). Top-left is the best corner.
function chartSpeedPrice(box) {
  const card = document.createElement("div");
  card.className = "card";
  card.innerHTML = `<h3>Speed × price — app × model</h3>
    <details class="gen-expl"><summary class="q">Which app × model is both fast and cheap?</summary><p class="q">Top-left is the place to be. Zero observed cost sits on the left edge; unknown prices are omitted.</p></details>`;
  box.appendChild(card);
  const pts = [];
  // one dot per page Group by row (S.moneyBy; default app × provider × model)
  const dims = groupDims(typeof S !== "undefined" && S.moneyBy || ["app", "provider", "model"]);
  card.querySelector("h3").textContent = `Speed × price — ${groupName(dims)}`;
  for (const m of groupedModels(dims))
    if (m.api_calls >= 2 && !m.unpriced_calls && (m.tps_median || m.throughput_tok_s))
      pts.push({ app: m.id.app, m, x: m.cost / m.api_calls * 1000, y: m.tps_median || m.throughput_tok_s, n: m.api_calls });
  const { unpriced, omitted } = spSpeedOmitted();
  const notes = [];
  if (unpriced) notes.push(`${fmtN(unpriced)} unpriced calls are omitted from the price axis; review them in Pricing.`);
  if (omitted) notes.push(`${fmtN(omitted)} calls of models with no known rate are not on the price axis.`);
  if (!pts.length) { card.insertAdjacentHTML("beforeend", `<div class="empty">No priced data in scope.${notes.map(n => " " + n).join("")}</div>`); return; }
  if (notes.length) card.querySelector("details").insertAdjacentHTML("beforeend", `<p class="q">${notes.join(" ")}</p>`);
  card.insertAdjacentHTML("beforeend", `<div class="legend"><span style="--c:transparent">Colour = row</span><span style="--c:transparent">Size = calls</span></div>`);
  const svg = el("svg", { width: "100%", height: 340 }, card);
  drawSpeedPrice(svg, pts);
}

// unpriced = calls the provider could not price (unpriced_calls). omitted = calls of models with no rate at all (source unknown, no unpriced flag).
function spSpeedOmitted() {
  let unpriced = 0, omitted = 0;
  for (const a of Object.values((P && P.apps) || {}))
    for (const m of a.models || []) {
      unpriced += m.unpriced_calls || 0;
      if (m.price_source === "unknown" && !m.unpriced_calls) omitted += m.api_calls || 0;
    }
  return { unpriced, omitted };
}

function drawSpeedPrice(svg, pts) {
  const W = svg.clientWidth || 600, H = 340, L = 50, Bm = 38, top = 10, R = 16, FREE = 26;
  const grid = css("--grid"), axis = css("--axis"), muted = css("--muted"), surface = css("--surface");
  const paid = pts.filter(q => q.x > 0).map(q => q.x);
  const xmin = Math.max(1e-3, Math.min(...paid, 1) / 2), xmax = Math.max(...paid, xmin * 10) * 1.5;
  const ymax = Math.max(...pts.map(q => q.y)) * 1.1;
  // log scale; clamp so a price below xmin cannot land on the free axis
  const sx = v => v <= 0 ? L + FREE / 2 : L + FREE + (Math.log10(Math.max(v, xmin)) - Math.log10(xmin)) / (Math.log10(xmax) - Math.log10(xmin)) * (W - L - FREE - R);
  const sy = v => top + (H - Bm - top) * (1 - v / ymax);
  [0, .5, 1].forEach(f => {
    const y = sy(ymax * f);
    el("line", { x1: L, x2: W - R, y1: y, y2: y, stroke: f ? grid : axis }, svg);
    el("text", { x: L - 6, y: y + 4, "text-anchor": "end" }, svg).textContent = Math.round(ymax * f);
  });
  for (let e = Math.ceil(Math.log10(xmin)); e <= Math.log10(xmax); e++) {
    const x = sx(10 ** e);
    if (x < L + FREE + 20) continue;
    el("line", { x1: x, x2: x, y1: top, y2: H - Bm, stroke: grid }, svg);
    el("text", { x, y: H - Bm + 14, "text-anchor": "middle" }, svg).textContent = fmt$(10 ** e);
  }
  el("line", { x1: L + FREE, x2: L + FREE, y1: top, y2: H - Bm, stroke: axis }, svg);
  el("text", { x: L + FREE, y: H - Bm + 18, "text-anchor": "end" }, svg).textContent = "zero observed";   // ends at the axis: never reaches the first price tick
  el("text", { x: (W + L) / 2, y: H - 4, "text-anchor": "middle" }, svg).textContent = "$ per 1k requests (log) → pricier";
  el("text", { x: 12, y: top + (H - Bm) / 2, transform: `rotate(-90 12 ${top + (H - Bm) / 2})`, "text-anchor": "middle" }, svg).textContent = "tok/s (median) → faster";
  el("text", { x: L + FREE + 6, y: top + 12, class: "q" }, svg).textContent = "fast · cheap";
  el("text", { x: W - R - 4, y: H - Bm - 6, class: "q", "text-anchor": "end" }, svg).textContent = "slow · pricey";
  const nmax = Math.max(...pts.map(q => q.n));
  pts.sort((a, b) => b.n - a.n).forEach((q, i) => {
    const r = 4 + 12 * Math.sqrt(q.n / nmax), cx = sx(q.x), cy = sy(q.y);
    const dot = el("circle", { cx, cy, r, fill: colorOf(q.m.name), "fill-opacity": .75, stroke: surface, "stroke-width": 2 }, svg);
    hover(dot, `<b>${escHtml(q.m.label)}</b><br>${q.n} calls · ${Math.round(q.y)} tok/s<br>`
      + `${q.x ? fmt$(q.x) + " / 1k req" : "zero observed cost"} · reported ${fmt$(q.m.actual_cost || 0)} · estimated ${fmt$(q.m.estimated_cost || 0)}${q.m.unpriced_calls ? ` · ${fmtN(q.m.unpriced_calls)} unpriced` : ""} · p95 ${((q.m.lat_p95_ms || 0) / 1000).toFixed(1)}s`, q.m.name);
    if (i < 4) {
      const left = cx > W * 0.6;
      el("text", { x: cx + (left ? -r - 4 : r + 4), y: cy + 4, class: "lab", "text-anchor": left ? "end" : "start" }, svg)
        .textContent = q.m.label.slice(0, 30);
    }
  });
}

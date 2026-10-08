"use strict";
// Context size per call: average prompt tokens per call, per model, over time (P.daily[].models[].avg_prompt_tokens).
// Lines with gaps for null buckets, end labels, column tooltip.
// avg_prompt_tokens = (tokens_in + tokens_cache_read + tokens_cache_write) / api_calls (backend). Top 4 models by calls.
// Colour is never the only signal: every line has a direct end label and a marker shape; the tooltip lists values by name.
function chartContextSize(box) {
  const card = document.createElement("div");
  card.className = "card";
  card.innerHTML = `<h3>Context size per call</h3><p class="q">Average prompt tokens per call, per model. Rising = context growing.</p>`;
  box.appendChild(card);
  const B = (P && P.daily) || [];
  const top = [...((P && P.models) || [])].filter(m => m.api_calls).sort((a, b) => b.api_calls - a.api_calls).slice(0, 4).map(m => m.name);
  const perB = name => B.map(b => { const m = (b.models || []).find(x => x.name === name); return m && m.avg_prompt_tokens ? m.avg_prompt_tokens : null; });
  const series = top.map((k, i) => ({ key: k, name: disp(k).replace(/[<>&]/g, ""), color: colorOf(k), shape: SHAPES[i % SHAPES.length], vals: perB(k) })).filter(s => s.vals.some(v => v != null));
  if (!B.length || !series.length) { card.insertAdjacentHTML("beforeend", `<div class="empty">No data in scope.</div>`); return; }
  const svg = el("svg", { width: "100%", height: 210 }, card);
  drawContextSize(svg, B, series);
}

function drawContextSize(svg, B, series) {
  // gutter sized to the longest full model name (capped), so names are not cut
  const H = 210, L = 46, Rm = Math.min(200, Math.ceil(Math.max(...series.map(s => s.name.length)) * 6.4) + 24), top = 6, Bm = 20, ph = H - Bm - top;
  const maxChars = Math.floor((Rm - 24) / 6.4);
  const W = (svg.clientWidth || 600) - Rm, sx = (W - L) / B.length;
  const max = Math.max(1, ...series.flatMap(s => s.vals.filter(v => v != null)));
  const y = v => top + ph - v / max * ph, X = i => L + i * sx + sx / 2;
  [0, .5, 1].forEach(f => {
    el("line", { x1: L, x2: W, y1: y(max * f), y2: y(max * f), stroke: f ? "var(--grid)" : "var(--axis)" }, svg);
    el("text", { x: L - 6, y: y(max * f) + 4, "text-anchor": "end" }, svg).textContent = fmtN(max * f);
  });
  const step = Math.ceil(B.length / 8);
  B.forEach((b, i) => { if (i % step === 0) el("text", { x: X(i), y: H - 4, "text-anchor": "middle" }, svg).textContent = tlab(b.ts); });
  const labels = [];
  series.forEach(s => {
    const g = el("g", { "data-m": s.key }, svg);
    let d = "", pen = false, last = null;
    s.vals.forEach((v, i) => { if (v == null) { pen = false; return; } d += (pen ? " L" : " M") + X(i) + "," + y(v); pen = true; last = [X(i), y(v)]; });
    el("path", { d, fill: "none", stroke: s.color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }, g);
    s.vals.forEach((v, i) => { if (v != null) el("circle", { cx: X(i), cy: y(v), r: 2, fill: s.color }, g); });
    if (last) { marker(g, s.shape, last[0], last[1], 4, s.color, "var(--surface)"); labels.push({ y: last[1], s }); }
  });
  // end labels in the right gutter, pushed apart so they never overlap
  labels.sort((a, b) => a.y - b.y).forEach((l, i, arr) => { if (i) l.y = Math.max(l.y, arr[i - 1].y + 13); });
  labels.forEach(l => {
    const g = el("g", { "data-m": l.s.key }, svg);
    marker(g, l.s.shape, W + 10, l.y, 4, l.s.color, "var(--surface)");
    el("text", { x: W + 18, y: l.y + 4, class: "lab" }, g).textContent = l.s.name.length > maxChars ? l.s.name.slice(0, maxChars - 1) + "…" : l.s.name;
    hover(el("rect", { x: W + 4, y: l.y - 7, width: Rm - 4, height: 14, fill: "transparent" }, g), `<b>${escHtml(l.s.name)}</b>`, l.s.key);
  });
  const cross = el("line", { y1: top, y2: top + ph, stroke: "var(--axis)", visibility: "hidden" }, svg);
  B.forEach((b, i) => {
    const r = el("rect", { x: L + i * sx, y: 0, width: sx, height: top + ph, fill: "transparent" }, svg);
    r.addEventListener("mouseenter", () => { cross.setAttribute("x1", X(i)); cross.setAttribute("x2", X(i)); cross.setAttribute("visibility", "visible"); });
    r.addEventListener("mouseleave", () => cross.setAttribute("visibility", "hidden"));
    hover(r, `<b>${tlab(b.ts)}</b><br>` + series.map(s => `<span style="color:${s.color}">■</span> ${escHtml(s.name)} ${s.vals[i] == null ? "–" : fmtN(s.vals[i]) + " tok"}`).join("<br>"));
  });
  // the buckets have their own hover rects, so the whole svg is the drag target (events bubble up to it)
  const indexAt = ev => { const r = svg.getBoundingClientRect(), x = (ev.clientX - r.left) * (svg.clientWidth / r.width); return Math.max(0, Math.min(B.length - 1, Math.floor((x - L) / sx))); };
  zoomBrush(svg, svg, B, indexAt, i => L + i * sx, i => L + (i + 1) * sx, top, ph);   // drag = Custom window
}

"use strict";
// Cache hit per model (health page).
// Lines over P.daily[].models[]: share of prompt served from cache, top 4 models by calls, gaps where a model had no calls.
// Direct end labels in a right gutter (pushed apart); marker shape per model is the second signal besides colour.
// Cache % = (cache_read + cache_hit) / (tokens_in + cache_read + cache_write), same as cacheRate() in app.js.

function chartCacheHit(box) {
  const card = document.createElement("div");
  card.className = "card";
  card.innerHTML = `<h3>Cache hit per model</h3><p class="q">Share of prompt served from cache. Top 4 models by calls; gaps mean no cache data. Labels show the last available value.</p>`;
  box.appendChild(card);
  const B = (P && P.daily) || [];
  const top = ((P && P.models) || []).filter(m => m.api_calls > 0).sort((a, b) => b.api_calls - a.api_calls).slice(0, 4).map(m => m.name);
  const series = top.map(n => ({ n, vals: B.map(b => { const m = (b.models || []).find(x => x.name === n); return m ? cacheRate(m) : null; }) }));
  if (!B.length || !series.some(s => s.vals.some(v => v != null))) { card.insertAdjacentHTML("beforeend", `<div class="empty">No data in scope.</div>`); return; }
  const H = 210;
  const svg = el("svg", { width: "100%", height: H }, card);
  drawCacheHit(svg, B, series, H);
}

function drawCacheHit(svg, B, series, H) {
  // gutter sized to the longest full model name (capped), so names are not cut
  const W0 = svg.clientWidth || 600, L = 46, Rm = Math.min(200, Math.ceil(Math.max(...series.map(s => disp(s.n).length)) * 6.4) + 24);
  const W = W0 - Rm, top = 6, Bm = 20, ph = H - Bm - top, sx = (W - L) / B.length, maxChars = Math.floor((Rm - 24) / 6.4);
  const y = v => top + ph - v * ph, xc = i => L + i * sx + sx / 2;
  const grid = css("--grid"), axis = css("--axis"), surface = css("--surface");
  [0, .5, 1].forEach(f => {
    el("line", { x1: L, x2: W, y1: y(f), y2: y(f), stroke: f ? grid : axis }, svg);
    el("text", { x: L - 6, y: y(f) + 4, "text-anchor": "end" }, svg).textContent = pct(f);
  });
  const step = Math.ceil(B.length / 8);
  B.forEach((b, i) => { if (i % step === 0) el("text", { x: xc(i), y: H - 4, "text-anchor": "middle" }, svg).textContent = tlab(b.ts); });
  const labels = [];
  series.forEach((s, k) => {
    const c = colorOf(s.n), g = el("g", { "data-m": s.n }, svg), shape = SHAPES[k % SHAPES.length];
    let d = "", pen = false, last = null, lastValue = null;
    s.vals.forEach((v, i) => { if (v == null) { pen = false; return; } d += (pen ? " L" : " M") + xc(i) + "," + y(v); pen = true; last = [xc(i), y(v)]; lastValue = v; });
    el("path", { d, fill: "none", stroke: c, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }, g);
    s.vals.forEach((v, i) => { if (v != null) el("circle", { cx: xc(i), cy: y(v), r: 2, fill: c }, g); });
    if (last) { marker(g, shape, last[0], last[1], 4, c, surface); labels.push({ y: last[1], s, c, k, lastValue }); }
  });
  labels.sort((a, b) => a.y - b.y).forEach((l, i, arr) => { if (i) l.y = Math.max(l.y, arr[i - 1].y + 13); });
  labels.forEach(l => {
    const g = el("g", { "data-m": l.s.n }, svg);
    marker(g, SHAPES[l.k % SHAPES.length], W + 11, l.y, 4, l.c, surface);
    const nm = disp(l.s.n);
    const value = pct(l.lastValue), nameLimit = Math.max(1, maxChars - value.length - 1);
    el("text", { x: W + 20, y: l.y + 4, class: "lab" }, g).textContent = (nm.length > nameLimit ? nm.slice(0, nameLimit - 1) + "…" : nm) + " " + value;
    el("title", {}, g).textContent = `${nm}: ${value} (last available value)`;
    g.addEventListener("mouseenter", () => spotlight(l.s.n)); g.addEventListener("mouseleave", () => spotlight(null));
  });
  B.forEach((b, i) => hover(el("rect", { x: L + i * sx, y: 0, width: sx, height: top + ph, fill: "transparent" }, svg),
    `<b>${tlab(b.ts)}</b><br>` + series.map((s, k) => `<span style="color:${colorOf(s.n)}">■</span> ${escHtml(disp(s.n))} ${s.vals[i] == null ? "–" : pct(s.vals[i])}`).join("<br>")));
  // the buckets have their own hover rects, so the whole svg is the drag target (events bubble up to it)
  const indexAt = ev => { const r = svg.getBoundingClientRect(), x = (ev.clientX - r.left) * (svg.clientWidth / r.width); return Math.max(0, Math.min(B.length - 1, Math.floor((x - L) / sx))); };
  zoomBrush(svg, svg, B, indexAt, i => L + i * sx, i => L + (i + 1) * sx, top, ph);   // drag = Custom window
}

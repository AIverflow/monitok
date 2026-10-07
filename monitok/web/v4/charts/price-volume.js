"use strict";
// Money: price x volume bubbles with iso-cost curves. x = tokens (log), y = effective $/1M (log), size = cost, colour = model.
// Model names above the biggest bubbles (shared with health-value.js). `items` = [{m, cx, cy, r}] biggest first; a label that
// leaves the plot box `area` {x0,x1,y0,y1} or overlaps one already placed is skipped; at most `max` labels.
function bubbleLabels(svg, items, area, max = 6) {
  const done = [];
  for (const q of items) {
    if (done.length >= max) break;
    const t = el("text", { x: q.cx, y: q.cy - q.r - 4, class: "lab", "text-anchor": "middle", "data-m": q.m.name, "pointer-events": "none" }, svg);
    t.textContent = disp(q.m.name).slice(0, 16);
    const w = t.getBBox().width || t.textContent.length * 6, b = { l: q.cx - w / 2, r: q.cx + w / 2, t: q.cy - q.r - 4 - 11, b: q.cy - q.r - 4 + 3 };
    const ok = b.l >= area.x0 && b.r <= area.x1 && b.t >= area.y0 && !done.some(d => b.l < d.r && b.r > d.l && b.t < d.b && b.b > d.t);
    if (ok) done.push(b); else t.remove();
  }
}

function chartPriceVolume(box) {
  const card = document.createElement("div"); card.className = "card"; box.appendChild(card);
  card.innerHTML = `<h3>Price × volume</h3><details class="gen-expl"><summary class="q">Is a model expensive because of its price or its volume?</summary><p class="q">A bubble on the $10 line cost about $10.</p></details>`;
  const all = P.models.filter(m => m.api_calls > 0 || m.cost > 0);
  const pts = all.map(m => { const x = MEAS.tokens.f(m); return { m, x, y: x > 0 ? m.cost / x * 1e6 : 0 }; }).filter(p => p.x > 0 && p.y > 0 && !p.m.unpriced_calls);
  const skipped = all.filter(m => !pts.some(p => p.m === m));
  const skippedReasons = skipped.reduce((out, m) => {
    const reason = m.free_calls === m.api_calls ? "verified free" : m.unpriced_calls || m.price_source === "unknown" ? "unpriced" : MEAS.tokens.f(m) ? "zero observed cost" : "no usage";
    out[reason] = (out[reason] || 0) + 1;
    return out;
  }, {});
  const skipSummary = Object.entries(skippedReasons).map(([reason, n]) => `${n} ${reason}`).join(", ");
  if (!pts.length) { card.insertAdjacentHTML("beforeend", `<div class="empty">No positive observed spend in scope.${skipSummary ? ` Omitted: ${skipSummary}.` : ""}${skipped.some(m => m.unpriced_calls) ? " Review unpriced calls in Pricing." : ""}</div>`); return; }
  card.insertAdjacentHTML("beforeend", `<div class="legend"><span style="--c:transparent">Colour = model</span><span style="--c:transparent">Size = observed cost</span><span style="--c:transparent">Dashed = constant cost</span></div>`);
  const svg = el("svg", { width: "100%", height: 340, role: "img" }, card);
  const W = svg.clientWidth || 600, H = 340, ml = 52, mr = 14, mt = 10, mb = 38, w = W - ml - mr, h = H - mt - mb;
  const pad = 3, lx = v => Math.log10(v), minX = Math.min(...pts.map(p => p.x)) / pad, maxX = Math.max(...pts.map(p => p.x)) * pad;
  const minY = Math.min(...pts.map(p => p.y)) / pad, maxY = Math.max(...pts.map(p => p.y)) * pad;
  const X = v => ml + (lx(v) - lx(minX)) / (lx(maxX) - lx(minX)) * w, Y = v => mt + (1 - (lx(v) - lx(minY)) / (lx(maxY) - lx(minY))) * h;
  const txt = (s, a) => { const t = el("text", { "font-size": 10, fill: "var(--muted)", ...a }, svg); t.textContent = s; return t; };
  const pow = (a, b) => { const o = []; for (let e = Math.ceil(lx(a)); e <= Math.floor(lx(b)); e++) o.push(Math.pow(10, e)); return o; };
  pow(minX, maxX).forEach(v => { el("line", { x1: X(v), x2: X(v), y1: mt, y2: mt + h, stroke: "var(--grid)" }, svg); txt(fmtN(v), { x: X(v), y: mt + h + 14, "text-anchor": "middle" }); });
  pow(minY, maxY).forEach(v => { el("line", { x1: ml, x2: ml + w, y1: Y(v), y2: Y(v), stroke: "var(--grid)" }, svg); txt("$" + v, { x: ml - 6, y: Y(v) + 3, "text-anchor": "end" }); });
  el("rect", { x: ml, y: mt, width: w, height: h, fill: "none", stroke: "var(--axis)" }, svg);
  txt("tokens processed (log) →", { x: ml + w / 2, y: H - 6, "text-anchor": "middle" });
  txt("effective $ / 1M tokens (log) →", { transform: `translate(11,${mt + h / 2}) rotate(-90)`, "text-anchor": "middle" });
  // iso-cost curves: y = c*1e6/x, clipped to the plot box; label at the right/bottom end
  for (let e = -3; e <= 5; e++) {
    const c = Math.pow(10, e), k = c * 1e6;
    const xa = Math.max(minX, k / maxY), xb = Math.min(maxX, k / minY);
    if (!(xa < xb)) continue;
    el("line", { x1: X(xa), y1: Y(k / xa), x2: X(xb), y2: Y(k / xb), stroke: "var(--axis)", "stroke-width": 1, "stroke-dasharray": "3 3", opacity: .45 }, svg);
    const t = txt(fmt$(c), { x: X(xb) - 3, y: Y(k / xb) - 4, "text-anchor": "end", opacity: .85 });
    t.setAttribute("font-size", 9);
  }
  const maxC = Math.max(...pts.map(p => p.m.cost));
  [...pts].sort((a, b) => b.m.cost - a.m.cost).forEach(p => {
    const r = 4 + 18 * Math.sqrt(p.m.cost / maxC), c = el("circle", { cx: X(p.x), cy: Y(p.y), r, fill: colorOf(p.m.name), "fill-opacity": .8, stroke: "var(--surface)", "stroke-width": 2, "data-m": p.m.name }, svg);
    hover(c, () => `<b>${escHtml(disp(p.m.name))}</b><br>${fmtN(p.x)} tokens · $${p.y < 1 ? p.y.toFixed(3) : p.y.toFixed(2)} / 1M effective<br>reported ${fmt$(p.m.actual_cost || 0)} · estimated ${fmt$(p.m.estimated_cost || 0)} · cache hit ${pct(cacheRate(p.m))}`, p.m.name);
  });
  bubbleLabels(svg, [...pts].sort((a, b) => b.m.cost - a.m.cost).map(p => ({ m: p.m, cx: X(p.x), cy: Y(p.y), r: 4 + 18 * Math.sqrt(p.m.cost / maxC) })), { x0: ml, x1: ml + w, y0: mt, y1: mt + h });
  const reasons = skipped.reduce((out, m) => {
    const reason = m.free_calls === m.api_calls ? "verified free" : m.unpriced_calls || m.price_source === "unknown" ? "unpriced" : MEAS.tokens.f(m) ? "zero observed cost" : "no usage";
    (out[reason] ||= []).push(m);
    return out;
  }, {});
  const hidden = Object.entries(reasons).map(([reason, ms]) => `${reason} (${ms.length}): ${ms.slice(0, 5).map(m => escHtml(disp(m.name))).join(", ")}${ms.length > 5 ? "…" : ""}`).join(" · ");
  if (hidden) card.querySelector("details").insertAdjacentHTML("beforeend", `<p class="q">Not shown: ${hidden}</p>`);
}

"use strict";
// Bubble timeline: time x model x latency colour x context size (4D).
// Row = model (top 8 by calls with >=5 measurable), x = bucket (P.daily), colour = avg latency on ONE shared log scale
// (range = fastest..slowest bucket on screen, green fast -> red slow), size = avg context (prompt tokens incl. cache) in bucket. Colour is never the only signal: scale legend + tooltip seconds.
const BT_RAMP =["#166534", "#a3e635", "#dc2626"], BT_MID = 0.65;
function btMix(a, b, t) { const A = [1, 3, 5].map(i => parseInt(a.slice(i, i + 2), 16)), B = [1, 3, 5].map(i => parseInt(b.slice(i, i + 2), 16)); return "#" + A.map((v, i) => Math.round(v + (B[i] - v) * t).toString(16).padStart(2, "0")).join(""); }
function btRamp(t) { t = Math.max(0, Math.min(1, t)); return t < BT_MID ? btMix(BT_RAMP[0], BT_RAMP[1], t / BT_MID) : btMix(BT_RAMP[1], BT_RAMP[2], (t - BT_MID) / (1 - BT_MID)); }
// Colour scale = the fastest and slowest bucket on screen, rounded outward to 1-2-5 steps (set per render by btRange), so a page of 3 s calls is not all one colour.
let BT_RANGE = [0.5, 30];
function btNice(v, up) { const e = Math.pow(10, Math.floor(Math.log10(v))), m = v / e, steps = [1, 2, 5, 10]; const k = up ? steps.find(x => x >= m - 1e-9) : [...steps].reverse().find(x => x <= m + 1e-9); return (k || 1) * e; }
function btRange(lats) {
  const lo = btNice(Math.min(...lats), false); let hi = btNice(Math.max(...lats), true);
  if (hi < lo * 4) hi = btNice(lo * 4, true);   // never a near-flat scale
  return [lo, hi];
}
function btT(lat) {   // log scale over BT_RANGE; dark theme clamps t >= 0.15 so the fastest dots stay visible
  const [lo, hi] = BT_RANGE, t = lat <= 0 ? 0 : Math.max(0, Math.min(1, (Math.log10(lat) - Math.log10(lo)) / (Math.log10(hi) - Math.log10(lo))));
  return Math.max(document.body.dataset.theme === "light" ? 0 : 0.15, t);
}

function chartBubbleTimeline(box) {
  const card = document.createElement("div");
  card.className = "card";
  card.innerHTML = `<h3>Bubble timeline — time × model × latency colour × context size</h3>
    <p class="q">When was each model slow, and was it slow with a big context? Big red bubbles = slow with a big context. Same colour = same seconds in every row.</p>`;
  box.appendChild(card);
  const ms = ((P && P.models) || []).filter(m => (m.measurable || 0) >= 5 && (m.tps_median || 0) > 0)
    .sort((a, b) => b.api_calls - a.api_calls).slice(0, 8);
  const D = (P && P.daily) || [], names = ms.map(m => m.name);
  const pts = [];
  D.forEach((d, i) => (d.models || []).forEach(x => { if (names.includes(x.name) && x.api_calls > 0 && x.avg_latency > 0) pts.push({ i, ts: d.ts, name: x.name, calls: x.api_calls, ctx: x.avg_prompt_tokens || 0, lat: x.avg_latency, p95: x.p95_latency }); }));
  if (!ms.length || !pts.length) { card.insertAdjacentHTML("beforeend", `<div class="empty">No data in scope.</div>`); return; }
  const maxCtx = Math.max(1, ...pts.map(p => p.ctx));
  BT_RANGE = btRange(pts.map(p => p.lat));
  const grad = `linear-gradient(90deg, ${[document.body.dataset.theme === "light" ? 0 : 0.15, 0.25, 0.5, 0.75, 1].map(btRamp).join(",")})`;
  card.insertAdjacentHTML("beforeend", `<div style="display:flex;gap:18px;flex-wrap:wrap;align-items:center;margin:0 0 8px;font-size:12px;color:var(--ink2)">
    <span style="display:flex;align-items:center;gap:6px">Colour = avg latency (log): ${secs(BT_RANGE[0])} <i style="display:inline-block;width:120px;height:10px;border-radius:2px;background:${grad}"></i> ${secs(BT_RANGE[1])}</span>
    <span style="display:flex;align-items:center;gap:6px"><i style="display:inline-block;width:6px;height:6px;border-radius:50%;background:var(--ink2)"></i><i style="display:inline-block;width:14px;height:14px;border-radius:50%;background:var(--ink2)"></i> Size = avg context in bucket (max ${fmtN(maxCtx)} tokens)</span></div>`);
  const svg = el("svg", { width: "100%", height: 60 + names.length * 34 }, card);
  drawBubbleTimeline(svg, names, pts, maxCtx, D);
}

function drawBubbleTimeline(svg, names, pts, maxCtx, D) {
  const W = svg.clientWidth || 600, rowH = 34, top = 10, Bm = 26, H = top + names.length * rowH + Bm, L = 110, R = 12, n = D.length;
  svg.setAttribute("height", H);
  const x = i => L + (i + 1) / (n + 1) * (W - L - R), y = k => top + (k + 0.5) * rowH;   // x range -1..n like the source
  const r = c => 2.5 + (11 - 2.5) * Math.sqrt(Math.max(0, c) / (maxCtx || 1));
  const grid = css("--grid"), surface = css("--surface");
  names.forEach((nm, k) => {
    el("line", { x1: L, x2: W - R, y1: y(k), y2: y(k), stroke: grid }, svg);
    const lab = disp(nm);
    el("text", { x: L - 8, y: y(k) + 4, "text-anchor": "end", class: "lab", "data-m": nm }, svg).textContent = lab.length > 17 ? lab.slice(0, 16) + "…" : lab;
  });
  const step = Math.ceil(n / 8);
  D.forEach((d, i) => { if (i % step === 0) el("text", { x: x(i), y: H - 8, "text-anchor": "middle" }, svg).textContent = tlab(d.ts); });
  // draw big first so small bubbles stay hoverable on top
  [...pts].sort((a, b) => b.ctx - a.ctx).forEach(p => {
    const c = el("circle", { cx: x(p.i), cy: y(names.indexOf(p.name)), r: r(p.ctx), fill: btRamp(btT(p.lat)), stroke: surface, "stroke-width": 1, "data-m": p.name }, svg);
    hover(c, `<b>${escHtml(disp(p.name))}</b> · ${tlab(p.ts)}<br>${secs(p.lat)} avg latency<br>${fmtN(p.ctx)} avg context tokens<br>${fmtN(p.calls)} calls<br>${secs(p.p95)} p95 in bucket`, p.name);
  });
  // bubbles sit at x(i) = L + (i + 1) * cell; the whole svg is the drag target (bubble events bubble up to it)
  const cell = (W - L - R) / (n + 1);
  const indexAt = ev => { const r = svg.getBoundingClientRect(), px = (ev.clientX - r.left) * (svg.clientWidth / r.width); return Math.max(0, Math.min(n - 1, Math.round((px - L) / cell - 1))); };
  zoomBrush(svg, svg, D, indexAt, i => x(i) - cell / 2, i => x(i) + cell / 2, top, names.length * rowH);   // drag = Custom window
}

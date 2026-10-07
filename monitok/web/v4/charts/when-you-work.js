"use strict";
// Money chart "when-you-work": requests by weekday x hour (DASHBOARD_TZ).
// Data: P.activity_heatmap, 7 rows (Mon..Sun) x 24 hours. Cell colour = color-mix of --surface and --accent.

function chartWhenYouWork(box) {
  const card = document.createElement("div"); card.className = "card";
  card.innerHTML = `<h3>When you work — requests by weekday × hour</h3><p class="q">${DASHBOARD_TZ} time. Brighter = more calls.</p>`;
  box.appendChild(card);
  const hm = P.activity_heatmap, peak = hm ? Math.max(0, ...hm.flat()) : 0;
  if (!peak) { card.insertAdjacentHTML("beforeend", '<div class="empty">No data in scope.</div>'); return; }
  const svg = el("svg", { width: "100%", height: 200 }, card);
  const W = svg.clientWidth, LW = 34, ch = 22, cw = (W - LW) / 24, days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
  hm.forEach((row, d) => {
    el("text", { x: 0, y: d * ch + 15 }, svg).textContent = days[d];
    row.forEach((v, h) => {
      const t = Math.round(Math.sqrt(v / peak) * 100);
      const cell = el("rect", { x: LW + h * cw + 1, y: d * ch + 1, width: cw - 2, height: ch - 2, rx: 3, stroke: css("--grid"), "stroke-width": 1 }, svg);
      cell.style.fill = `color-mix(in srgb, var(--accent) ${t}%, var(--surface))`;
      hover(cell, `<b>${days[d]} ${h}:00</b> · ${fmtN(v)} calls`);
    });
  });
  [0, 6, 12, 18, 23].forEach(h => el("text", { x: LW + h * cw + cw / 2, y: 7 * ch + 14, "text-anchor": "middle" }, svg).textContent = h + "h");
}

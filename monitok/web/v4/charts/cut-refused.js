"use strict";
// Cut and refused responses: successful (2xx) calls whose stop reason says the answer was cut (max tokens, context limit)
// or refused. Draws from P.stops (counts, top models) and the stop_* columns of P.series (curve).
// Calls captured before the capture kept the stop reason are "unknown": counted apart, left out of every share.
function chartCutRefused(box) {
  const card = document.createElement("div");
  card.className = "card";
  card.id = "cutRefusedCard";
  card.innerHTML = `<h3>Cut and refused responses</h3><p class="q">Successful calls ended by a length limit (cut) or by a refusal, as a share of the calls whose stop reason is known.</p>`;
  box.appendChild(card);
  const st = (P && P.stops) || {}, by = st.by_class || {};
  const known = Number(st.known || 0), unknown = Number(st.unknown || 0), cut = Number(by.cut || 0), ref = Number(by.refusal || 0);
  const sum = document.createElement("p");
  sum.className = "q";
  sum.id = "cutRefusedSummary";
  sum.textContent = known
    ? `${fmtN(cut)} cut + ${fmtN(ref)} refused / ${fmtN(known)} calls with a stop reason · ${pct((cut + ref) / known)}` + (unknown ? ` · ${fmtN(unknown)} unknown (no stop reason recorded), not counted in the share` : "")
    : `No call with a stop reason in this selection` + (unknown ? ` · ${fmtN(unknown)} unknown (no stop reason recorded)` : "") + ".";
  card.appendChild(sum);
  if (!known) { card.style.paddingBottom = "12px"; return; }
  if (!cut && !ref) { card.insertAdjacentHTML("beforeend", `<div class="empty">No cut or refused response.</div>`); return; }

  const rows = (st.models || []).filter(m => m.cut + m.refusal > 0).slice(0, 5);
  const t = document.createElement("table");
  t.className = "err-tbl";
  t.innerHTML = `<caption>Top models by cut + refused calls</caption><thead><tr><th scope="col">Model</th><th class="r" scope="col">Cut</th><th class="r" scope="col">Refused</th><th class="r" scope="col">% of known</th></tr></thead>
    <tbody>${rows.map(m => `<tr><td>${escHtml(disp ? disp(m.name) : m.name)}</td><td class="r">${fmtN(m.cut)}</td><td class="r">${fmtN(m.refusal)}</td><td class="r">${pct((m.cut + m.refusal) / m.known)}</td></tr>`).join("")}</tbody>`;
  card.appendChild(t);

  // curve: cut and refused per bucket (stacked); the hover gives the share of that bucket's known calls
  const B = (P && P.daily) || [];
  if (!B.length) return;
  const num = k => seriesBy(() => 1, r => r[k]).get(1) || new Map();
  const cuts = num("stop_cut"), refs = num("stop_refusal"), knowns = num("stop_known");
  const colCut = css("--warn"), colRef = css("--crit");
  card.insertAdjacentHTML("beforeend", `<div class="lg" style="display:flex;flex-wrap:wrap;gap:2px 12px;font-size:11px;color:var(--ink2);margin:10px 0 6px">
    <span><span style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${colCut};margin-right:5px"></span>▲ cut</span>
    <span><span style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${colRef};margin-right:5px"></span>✕ refused</span></div>`);
  const svg = el("svg", { width: "100%", height: 95 }, card);
  const W = svg.clientWidth || 600, H = 95, L = 46, top = 6, Bm = 20, ph = H - Bm - top, n = B.length;
  const vals = B.map(b => (cuts.get(b.ts) || 0) + (refs.get(b.ts) || 0)), max = Math.max(...vals, 1);
  const sx = (W - L) / n, bw = Math.max(1, Math.min(24, sx - 2)), y = v => top + ph - v / max * ph;
  [...new Set([0, Math.ceil(max / 2), max])].forEach(v => {
    el("line", { x1: L, x2: W, y1: y(v), y2: y(v), stroke: v ? css("--grid") : css("--axis") }, svg);
    el("text", { x: L - 6, y: y(v) + 4, "text-anchor": "end" }, svg).textContent = fmtN(v);
  });
  const step = Math.ceil(n / 8);
  B.forEach((b, i) => {
    if (i % step === 0) el("text", { x: L + i * sx + sx / 2, y: H - 4, "text-anchor": "middle" }, svg).textContent = tlab(b.ts);
    const c = cuts.get(b.ts) || 0, r = refs.get(b.ts) || 0, k = knowns.get(b.ts) || 0, x = L + i * sx + (sx - bw) / 2;
    let yy = top + ph;
    [[c, colCut], [r, colRef]].forEach(([v, color]) => { if (v) { const h = Math.max(1, v / max * ph); el("rect", { x, y: yy - h, width: bw, height: h, fill: color }, svg); yy -= h; } });
    hover(el("rect", { x: L + i * sx, y: 0, width: sx, height: top + ph, fill: "transparent" }, svg),
      () => `<b>${tlab(b.ts)}</b><br>` + (k ? `${fmtN(c)} cut + ${fmtN(r)} refused / ${fmtN(k)} known · ${pct((c + r) / k)}` : "no call with a stop reason"));
  });
}

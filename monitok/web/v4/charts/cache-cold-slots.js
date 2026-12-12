"use strict";
// "Cold cache by slot" (cache page, row 1 right). One stacked bar per time point of the series table, one layer per model (first 7 by total + Other).
// Measure: Tokens = break_resent, $ = break_extra, % = break_resent / prompt tokens (in + cache read + cache write) of ALL calls of the slot, so a bar is the slot's cold share.
const CCS_MEAS = { tok: "Tokens", usd: "$", pct: "%" };
const CCS_TOP = 7;
const ccsTime = s => new Date(String(s).replace(" ", "T") + (/[zZ]|[+-]\d\d:?\d\d$/.test(String(s)) ? "" : "Z"));

function chartCacheColdSlots(box) {
  const card = document.createElement("div"); card.className = "card"; card.id = "cacheColdSlots"; box.appendChild(card);
  card.innerHTML = `<h3>Cold cache by slot</h3>
    <details class="gen-expl"><summary class="q">What did each model send again because its cache was cold?</summary><p class="q">One bar per time slot: what the partial and miss breaks of the slot re-sent, one layer per model (the 7 biggest, the rest as Other). Tokens = re-sent tokens, $ = extra cost, % = re-sent share of all prompt tokens of the slot. New conversations are left out. Model names in the hover.</p></details>
    <div class="ccs-ctl" style="display:flex;gap:14px;flex-wrap:nowrap;white-space:nowrap;align-items:center;font-size:12px;color:var(--muted);margin:6px 0"></div><div class="ccs-sum q"></div><div class="ccs-chart"></div>`;
  const ctl = card.querySelector(".ccs-ctl"), sum = card.querySelector(".ccs-sum"), host = card.querySelector(".ccs-chart");
  const st = { m: "tok" };
  const rows = seriesRows();
  const tss = [...new Set(rows.map(r => r.ts))].sort();
  const prompt = new Map();
  for (const r of rows) prompt.set(r.ts, (prompt.get(r.ts) || 0) + (r.tokens_in || 0) + (r.tokens_cache_read || 0) + (r.tokens_cache_write || 0));
  const per = {
    tok: seriesBy(r => r.model, r => r.break_resent),
    usd: seriesBy(r => r.model, r => r.break_extra),
  };
  const draw = () => {
    ctl.innerHTML = `<span>Measure <span class="seg">${Object.entries(CCS_MEAS).map(([k, l]) => `<button data-m="${k}" class="${st.m === k ? "on" : ""}">${l}</button>`).join("")}</span></span>`;
    ctl.querySelectorAll("[data-m]").forEach(b => b.onclick = () => { st.m = b.dataset.m; draw(); });
    host.innerHTML = "";
    const src = per[st.m === "usd" ? "usd" : "tok"];
    const tot = new Map([...src].map(([k, m]) => [k, [...m.values()].reduce((a, v) => a + v, 0)]));
    const grand = [...tot.values()].reduce((a, v) => a + v, 0);
    if (!(grand > 0)) { sum.textContent = ""; host.innerHTML = `<div class="empty">No cache break in this window.</div>`; return; }
    const names = [...tot.entries()].filter(([, v]) => v > 0).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).map(([k]) => k);
    const top = names.slice(0, CCS_TOP), other = names.slice(CCS_TOP);
    const layers = top.map(k => ({ key: k, label: disp(k), color: colorOf(k), vals: tss.map(t => src.get(k).get(t) || 0) }));
    if (other.length) layers.push({ key: "Other", label: `Other (${other.length})`, color: css("--muted"), vals: tss.map(t => other.reduce((a, k) => a + (src.get(k).get(t) || 0), 0)) });
    if (st.m === "pct") for (const l of layers) l.vals = l.vals.map((v, i) => { const p = prompt.get(tss[i]) || 0; return p > 0 ? v / p : 0; });
    const fv = st.m === "usd" ? fmt$ : st.m === "pct" ? (v => (v * 100 >= 10 ? Math.round(v * 100) : Math.round(v * 1000) / 10) + "%") : fmtN;
    sum.textContent = st.m === "pct" ? "Re-sent share of the prompt tokens, by slot" : `${fv(grand)} ${st.m === "usd" ? "extra cost" : "tokens re-sent"} in ${fmtN(tss.length)} slot${tss.length === 1 ? "" : "s"}`;
    const totals = tss.map((_, i) => layers.reduce((a, l) => a + l.vals[i], 0));
    const W = Math.max(300, host.clientWidth || 600), H = 230, L = 52, R = 10, T = 8, B = 26, pw = W - L - R, ph = H - T - B;
    const mx = Math.max(...totals, 1e-12), mag = 10 ** Math.floor(Math.log10(mx)), nice = [1, 2, 2.5, 5, 10].map(k => k * mag).find(v => v >= mx * 0.999) || mx;
    const step = nice / (nice / mag === 2.5 ? 5 : nice / mag === 1 ? 5 : nice / mag === 2 ? 4 : nice / mag === 5 ? 5 : 5);
    const sy = v => T + ph * (1 - v / nice);
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Cold cache by slot", style: "display:block;width:100%" }, host);
    const txt = (x, y, anchor, s) => { el("text", { x, y, "text-anchor": anchor, style: "font-size:11px;fill:var(--muted)" }, svg).textContent = s; };
    for (let v = 0; v <= nice + step * 1e-6; v += step) { el("line", { x1: L, x2: L + pw, y1: sy(v), y2: sy(v), stroke: css("--grid") }, svg); txt(L - 6, sy(v) + 4, "end", fv(v)); }
    const n = tss.length, slot = pw / n, bw = Math.max(1, Math.min(slot * 0.8, 40));
    tss.forEach((t, i) => {
      let acc = 0;
      const x = L + slot * (i + 0.5) - bw / 2;
      for (const l of layers) {
        const v = l.vals[i]; if (!(v > 0)) continue;
        const y1 = sy(acc + v), y0 = sy(acc); acc += v;
        const r = el("rect", { x, y: y1, width: bw, height: Math.max(0.5, y0 - y1), fill: l.color, "data-bar": l.key }, svg);
        hover(r, () => `<b>${escHtml(l.label)}</b><br>${escHtml(fmtDate(ccsTime(t), { time: true }))}<br>${fv(v)}${st.m === "pct" ? " of the slot's prompt" : ""}`);
      }
    });
    const first = ccsTime(tss[0]), last = ccsTime(tss[n - 1]);
    for (let i = 0; i <= 3; i++) txt(L + pw * i / 3, H - 8, i === 0 ? "start" : i === 3 ? "end" : "middle", fmtDate(new Date(+first + (+last - +first) * i / 3), { time: true }));
  };
  draw();
}

"use strict";
// "Cold cache by slot" (cache page, row 1 right). One stacked bar per time point of the series table, one layer per model (first 7 by total + Other).
// Measure: Tokens = break_resent, $ = break_extra, % = break_resent / prompt tokens (in + cache read + cache write) of ALL calls of the slot, so a bar is the slot's cold share.
const CCS_MEAS = { tok: "Tokens", usd: "$", pct: "%" };
const CCS_TOP = 7;
const ccsTime = s => new Date(String(s).replace(" ", "T") + (/[zZ]|[+-]\d\d:?\d\d$/.test(String(s)) ? "" : "Z"));

function chartCacheColdSlots(box) {
  const card = document.createElement("div"); card.className = "card"; card.id = "cacheColdSlots"; box.appendChild(card);
  card.innerHTML = `<h3>Cold cache by slot<span class="topn ccs-ctl" style="gap:12px;white-space:nowrap"></span></h3>
    <details class="gen-expl"><summary class="q">What did each model send again because its cache was cold?<span class="ccs-sum" style="float:right;margin-left:12px"></span></summary><p class="q">One bar per time slot: what the partial and miss breaks of the slot re-sent, one layer per model (the 7 biggest, the rest as Other). Tokens = re-sent tokens, $ = extra cost, % = re-sent share of all prompt tokens of the slot. New conversations are left out. Model names in the hover. The line (right axis) = traffic of the slot, all tokens used (prompt + output) or number of calls: many breaks on a busy slot are not the same as on a quiet one.</p></details>
    <div class="ccs-chart"></div>`;
  const ctl = card.querySelector(".ccs-ctl"), sum = card.querySelector(".ccs-sum"), host = card.querySelector(".ccs-chart");
  const st = chartPrefs("cacheColdSlots", { m: "tok", u: "tok" }, { m: Object.keys(CCS_MEAS), u: ["tok", "calls"] });   // u = what the right-axis line counts: all tokens of the slot, or its calls
  const rows = seriesRows();
  const tss = [...new Set(rows.map(r => r.ts))].sort();
  const prompt = new Map(), used = new Map();   // used = all tokens of the slot (prompt + output), the traffic line on the right axis
  const calls = new Map();
  for (const r of rows) used.set(r.ts, (used.get(r.ts) || 0) + (r.tokens_in || 0) + (r.tokens_cache_read || 0) + (r.tokens_cache_write || 0) + (r.tokens_out || 0));
  for (const r of rows) calls.set(r.ts, (calls.get(r.ts) || 0) + (r.api_calls || 0));
  for (const r of rows) prompt.set(r.ts, (prompt.get(r.ts) || 0) + (r.tokens_in || 0) + (r.tokens_cache_read || 0) + (r.tokens_cache_write || 0));
  const per = {
    tok: seriesBy(r => r.model, r => r.break_resent),
    usd: seriesBy(r => r.model, r => r.break_extra),
  };
  const draw = () => {
    ctl.innerHTML = `<span><span class="seg">${Object.entries(CCS_MEAS).map(([k, l]) => `<button data-m="${k}" class="${st.m === k ? "on" : ""}">${l}</button>`).join("")}</span></span>`
      + `<span>Line <span class="seg">${[["tok", "Tokens"], ["calls", "Calls"]].map(([k, l]) => `<button data-u="${k}" class="${st.u === k ? "on" : ""}">${l}</button>`).join("")}</span></span>`;
    ctl.querySelectorAll("[data-m]").forEach(b => b.onclick = () => { st.m = b.dataset.m; draw(); });
    ctl.querySelectorAll("[data-u]").forEach(b => b.onclick = () => { st.u = b.dataset.u; draw(); });
    chartPrefsSave("cacheColdSlots", st);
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
    const W = Math.max(300, host.clientWidth || 600), H = 230, L = 52, R = 52, T = 8, B = 26, pw = W - L - R, ph = H - T - B;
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
        hover(r, () => `<b>${escHtml(l.label)}</b><br>${escHtml(fmtDate(ccsTime(t), { time: true }))}<br>${fv(v)}${st.m === "pct" ? " of the slot's prompt" : ""}<br>slot: ${fmtN(((st.u === "calls" ? calls : used).get(t)) || 0)} ${st.u === "calls" ? "calls" : "tokens used"}`);
      }
    });
    // traffic of the slot on its own right axis, so a tall bar on a busy slot reads apart from one on a quiet slot
    const uv = tss.map(t => (st.u === "calls" ? calls : used).get(t) || 0), uName = st.u === "calls" ? "Calls" : "Tokens used", uUnit = st.u === "calls" ? "calls" : "tokens (prompt + output)", umx = Math.max(...uv, 1), umag = 10 ** Math.floor(Math.log10(umx)), unice = [1, 2, 5, 10].map(k => k * umag).find(v => v >= umx * 0.999) || umx;
    const uy = v => T + ph * (1 - v / unice), lineC = css("--ink") || "#fff";
    for (let i = 0; i <= 4; i++) el("text", { x: L + pw + 6, y: uy(unice * i / 4) + 4, "text-anchor": "start", style: "font-size:11px;fill:var(--muted)" }, svg).textContent = fmtN(unice * i / 4);
    // full-white line over a dark halo, drawn after the bars, so it stays readable across every colour
    const ud = uv.map((v, i) => `${i ? "L" : "M"}${(L + slot * (i + 0.5)).toFixed(1)},${uy(v).toFixed(1)}`).join("");
    el("path", { d: ud, fill: "none", stroke: css("--surface") || "#000", "stroke-width": 4.5, "stroke-opacity": 0.85, "stroke-linejoin": "round" }, svg);
    el("path", { d: ud, fill: "none", stroke: lineC, "stroke-width": 2, "stroke-linejoin": "round", "data-used": "1" }, svg);
    // no dots: the line's value is in the hover of the slot's bars, plus a thin hit strip on the line itself
    uv.forEach((v, i) => hover(el("rect", { x: L + slot * i, y: uy(v) - 4, width: slot, height: 8, fill: "transparent", "data-used-pt": v }, svg), () => `<b>${uName}</b><br>${escHtml(fmtDate(ccsTime(tss[i]), { time: true }))}<br>${fmtN(v)} ${uUnit}`));
    const first = ccsTime(tss[0]), last = ccsTime(tss[n - 1]);
    for (let i = 0; i <= 3; i++) txt(L + pw * i / 3, H - 8, i === 0 ? "start" : i === 3 ? "end" : "middle", fmtDate(new Date(+first + (+last - +first) * i / 3), { time: true }));
  };
  draw();
}

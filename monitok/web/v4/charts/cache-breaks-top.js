"use strict";
// "The biggest cache breaks" (cache page, row 1 left). Rows = P.cache_breaks (partial + miss only) and, when the page asked for it (pageParam), P.cache_hits.
// x = time, y = Measure (Tokens = resent, log; $ = extra_cost, log; % = cache share, linear with the 80 % line). Colour = model, circle = partial, triangle = miss.
// Show keeps the biggest p of the breaks by the measure (resent in % mode); Cache hits (exclusive, off at start) adds faint circles: 10 % = nth % 10 == 0.
const CBT_SHOW = [[0.05, "5%"], [0.1, "10%"], [0.2, "20%"], [1, "100%"]];
const CBT_MEAS = { tok: "Tokens", usd: "$", pct: "%" };
const cbtTime = s => new Date(String(s).replace(" ", "T") + (/[zZ]|[+-]\d\d:?\d\d$/.test(String(s)) ? "" : "Z"));
const cbtDur = s => s == null ? "–" : s < 90 ? Math.round(s) + " s" : s < 5400 ? Math.round(s / 60) + " min" : (s / 3600).toFixed(1) + " h";

function chartCacheBreaksTop(box) {
  const card = document.createElement("div"); card.className = "card"; card.id = "cacheBreaksTop"; box.appendChild(card);
  card.innerHTML = `<h3 style="white-space:nowrap">The biggest cache breaks<span class="topn cbt-ctl" style="gap:8px;white-space:nowrap"></span></h3>
    <details class="gen-expl"><summary class="q">Which few breaks lost the most?<span class="cbt-sum" style="float:right;margin-left:12px"></span></summary><p class="q">One mark per call whose cache share of the prompt fell under 80%: circle = partial, triangle = miss. Show keeps the biggest breaks by the Measure (tokens re-sent, extra cost, or cache share ranked by tokens re-sent). Cache hits adds the calls that stayed above 80%, as faint circles. Colour = model, name in the hover.</p></details>
    <div class="cbt-chart"></div>`;
  const ctl = card.querySelector(".cbt-ctl"), sum = card.querySelector(".cbt-sum"), host = card.querySelector(".cbt-chart");
  const conv = (tb, f) => { if (!tb || !tb.rows) return []; const ix = k => tb.cols.indexOf(k); return tb.rows.map(r => f(k => r[ix(k)])); };
  const brk = conv(P && P.cache_breaks, g => ({ d: cbtTime(g("ts")), app: g("app"), provider: g("provider"), model: g("model"), share: g("share"), resent: g("resent") || 0, extra: g("extra_cost"), cls: g("class"),
    gap: g("gap_s"), src: g("gap_src") })).filter(r => r.cls === "partial" || r.cls === "miss");
  const hits = conv(P && P.cache_hits, g => ({ d: cbtTime(g("ts")), app: g("app"), provider: g("provider"), model: g("model"), share: g("share"), resent: g("resent") || 0, extra: null, cls: "hit", nth: g("nth") }));
  const st = chartPrefs("cacheBreaksTop", { m: "tok", p: 0.2, hit: "" }, { m: Object.keys(CBT_MEAS), p: CBT_SHOW.map(s => s[0]), hit: ["", "10", "100"] });
  const draw = () => {
    const btn = (attr, v, label, on) => `<button ${attr}="${v}" class="${on ? "on" : ""}">${label}</button>`;
    ctl.innerHTML = `<span><span class="seg">${Object.entries(CBT_MEAS).map(([k, l]) => btn("data-m", k, l, st.m === k)).join("")}</span></span>`
      + `<span>Show <span class="seg">${CBT_SHOW.map(([p, l]) => btn("data-p", p, l, st.p === p)).join("")}</span></span>`
      + `<span>Cache hits <span class="seg">${btn("data-h", "10", "10%", st.hit === "10")}${btn("data-h", "100", "100%", st.hit === "100")}</span></span>`;
    ctl.querySelectorAll("[data-m]").forEach(b => b.onclick = () => { st.m = b.dataset.m; draw(); });
    ctl.querySelectorAll("[data-p]").forEach(b => b.onclick = () => { st.p = +b.dataset.p; draw(); });
    ctl.querySelectorAll("[data-h]").forEach(b => b.onclick = () => { st.hit = st.hit === b.dataset.h ? "" : b.dataset.h; draw(); });
    chartPrefsSave("cacheBreaksTop", st);
    host.innerHTML = "";
    if (!brk.length) { sum.textContent = ""; host.innerHTML = `<div class="empty">No cache break in this window.</div>`; return; }
    const key = st.m === "usd" ? r => r.extra || 0 : r => r.resent;
    const sorted = [...brk].sort((a, b) => key(b) - key(a)), n = Math.max(1, Math.round(sorted.length * st.p)), top = sorted.slice(0, n);
    const hitRows = st.hit === "100" ? hits : st.hit === "10" ? hits.filter(r => r.nth % 10 === 0) : [];
    const tot = sorted.reduce((a, r) => a + key(r), 0), got = top.reduce((a, r) => a + key(r), 0), unit = st.m === "usd" ? "extra cost" : "tokens re-sent";
    const fv = st.m === "usd" ? fmt$ : fmtN;
    sum.textContent = (st.p === 1 ? `All ${fmtN(n)} breaks: ` : `${fmtN(n)} biggest of ${fmtN(sorted.length)} breaks = ${tot > 0 ? Math.round(got / tot * 100) : 0}% of `) + `${fv(tot)} ${unit}`
      + (hitRows.length ? ` · ${fmtN(hitRows.length)} hits` : "");
    const all = top.concat(hitRows), W = Math.max(300, host.clientWidth || 600), H = 230, L = 52, R = 10, T = 8, B = 26, pw = W - L - R, ph = H - T - B;
    // time axis from every break and hit of the window, so Show and Cache hits never move it
    const span = brk.concat(hits), t0 = Math.min(...span.map(r => +r.d)), t1 = Math.max(...span.map(r => +r.d), t0 + 1), sx = d => L + (d - t0) / (t1 - t0) * pw;
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "The biggest cache breaks over time", style: "display:block;width:100%" }, host);
    const val = st.m === "pct" ? r => r.share : st.m === "usd" ? r => Math.max(r.extra || 0, 1e-4) : r => Math.max(r.resent, 1);
    const txt = (x, y, anchor, s) => { el("text", { x, y, "text-anchor": anchor, style: "font-size:11px;fill:var(--muted)" }, svg).textContent = s; };
    let sy;
    if (st.m === "pct") {
      const vs = all.map(val), a = Math.max(0, Math.floor((Math.min(...vs) - 0.03) * 20) / 20), b = Math.min(1, Math.ceil((Math.max(...vs) + 0.03) * 20) / 20), step = b - a > 0.5 ? 0.2 : b - a > 0.2 ? 0.1 : 0.05;
      sy = v => T + (v - a) / (b - a || 1) * ph;
      for (let v = Math.ceil(a / step - 1e-9) * step; v <= b + 1e-9; v += step) { el("line", { x1: L, x2: L + pw, y1: sy(v), y2: sy(v), stroke: css("--grid") }, svg); txt(L - 6, sy(v) + 4, "end", Math.round(v * 100) + "%"); }
      const y8 = sy(0.8);
      if (y8 >= T && y8 <= T + ph) { el("line", { x1: L, x2: L + pw, y1: y8, y2: y8, stroke: css("--muted"), "stroke-dasharray": "4 3", "data-line80": "1" }, svg); txt(L + pw - 4, y8 - 4, "end", "80%"); }
    } else {
      // with hits, values under the smallest shown break get only the bottom 20% of the height (own log band), so the breaks keep 80%
      const vs = all.map(val).sort((a, b) => a - b), bmin = Math.min(...top.map(val)) / 1.2;
      const lo = Math.min(bmin, vs[0]) / 1.2, hi = vs[vs.length - 1] * 1.4, la = Math.log10(lo), lb = Math.log10(Math.max(hi, lo * 1.01)), lm = Math.log10(bmin);
      const split = hitRows.length && lm - la > 0.3 ? 0.8 : 0;
      sy = v => { const g = Math.log10(Math.max(v, lo));
        if (!split) return T + ph * (1 - (g - la) / (lb - la));
        return g >= lm ? T + ph * split * (1 - (g - lm) / (lb - lm || 1)) : T + ph * (split + (1 - split) * (1 - (g - la) / (lm - la))); };
      if (split) { el("line", { x1: L, x2: L + pw, y1: T + ph * split, y2: T + ph * split, stroke: css("--muted"), "stroke-dasharray": "2 3", "stroke-opacity": 0.6, "data-lowband": "1" }, svg);
        txt(L - 6, T + ph * (split + 1) / 2 + 4, "end", "< " + (st.m === "usd" ? fmt$(bmin) : fmtN(bmin))); }
      for (let e = Math.floor(la); e <= Math.ceil(lb); e++) for (const k of [1, 3]) {
        const v = k * 10 ** e; if (v < lo || v > hi || (split && v < bmin)) continue;
        el("line", { x1: L, x2: L + pw, y1: sy(v), y2: sy(v), stroke: css("--grid") }, svg);
        txt(L - 6, sy(v) + 4, "end", st.m === "usd" ? fmt$(v) : fmtN(v));
      }
    }
    for (let i = 0; i <= 3; i++) txt(L + pw * i / 3, H - 8, i === 0 ? "start" : i === 3 ? "end" : "middle", fmtDate(new Date(t0 + (t1 - t0) * i / 3), { time: true }));
    const nm = r => prefixedModel(r.provider, r.model);
    const tipOf = r => `<b>${escHtml(disp(nm(r)))}</b> · ${escHtml(r.app)}<br>${escHtml(fmtDate(r.d, { time: true }))} · ${r.cls}<br>cache ${pct(r.share)} · ${fmtN(r.resent)} tokens re-sent`
      + (r.extra != null ? `<br>extra cost ~ ${fmt$(r.extra)}` : "") + (r.cls !== "hit" ? `<br>${r.gap == null ? "no previous call" : cbtDur(r.gap) + " since previous" + (r.src === "proxy" ? " (same app + model)" : "")}` : "");
    for (const r of hitRows) hover(el("circle", { cx: sx(r.d), cy: sy(val(r)), r: 2, fill: colorOf(nm(r)), "fill-opacity": 0.3, "data-hit": "1" }, svg), () => tipOf(r));
    for (const r of [...top].reverse()) {
      const x = sx(r.d), y = sy(val(r)), f = colorOf(nm(r));
      const m = r.cls === "miss" ? el("polygon", { points: `${x},${y - 5.5} ${x + 5},${y + 4} ${x - 5},${y + 4}`, fill: f, "fill-opacity": 0.85, "data-mark": "miss" }, svg)
        : el("circle", { cx: x, cy: y, r: 4, fill: f, "fill-opacity": 0.75, "data-mark": "partial" }, svg);
      hover(m, () => tipOf(r));
    }
  };
  draw();
}

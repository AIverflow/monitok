"use strict";
// "Models that lose the most" (cache page, row 2). Rows = P.cache_break_models (partial + miss breaks per provider, model, cause).
// One bar per model (8 biggest by the measure), split by cause. Tokens = resent, $ = extra, % = resent / prompt tokens of the model over the window
// (series tokens_in + tokens_cache_read + tokens_cache_write); in % only models with at least CLM_MIN_BREAKS breaks (4 breaks on a tiny model would read as 50%).
const CLM_MEAS = { tok: "Tokens", usd: "$", pct: "%" };
const CLM_CAUSES = [["expired", "Expired (idle > TTL)", "#d29922"], ["changed", "Prompt changed", "#ff7b72"], ["first", "No previous call", "#6e7681"]];
const CLM_TOP = 8, CLM_MIN_BREAKS = 10;

function chartCacheLossModels(box) {
  const card = document.createElement("div"); card.className = "card"; card.id = "cacheLossModels"; box.appendChild(card);
  const keep = topN("cache-loss", CLM_TOP);
  card.innerHTML = `<h3 style="white-space:nowrap">Models that lose the most<span class="topn clm-ctl" style="gap:8px"></span><span class="topn" data-topn="cache-loss" data-by="measure" data-default="8" data-choices="8,16"></span></h3>
    <details class="gen-expl"><summary class="q">Which models re-send the most?<span class="clm-leg" style="float:right;margin-left:12px;display:inline-flex;gap:10px"></span></summary><p class="q">Per model, what its partial and miss breaks re-sent, split by cause. Expired = idle longer than the cache TTL (5 min, or 1 h for a 1 h write). Prompt changed = the previous call was recent, so the prompt itself changed. No previous call = nothing earlier in the window. Tokens = re-sent tokens, $ = extra cost, % = re-sent share of all the model's prompt tokens (models under ${CLM_MIN_BREAKS} breaks left out). Label = total and number of breaks.</p></details>
    <div class="clm-chart"></div>`;
  const ctl = card.querySelector(".clm-ctl"), leg = card.querySelector(".clm-leg"), host = card.querySelector(".clm-chart");
  const st = chartPrefs("cacheLossModels", { m: "tok" }, { m: Object.keys(CLM_MEAS) });
  const tb = P && P.cache_break_models, ix = k => tb ? tb.cols.indexOf(k) : -1;
  // cache_break_models names the model without its prefix; series rows carry the prefixed name (colour, label, prompt tokens).
  const full = prefixedModel;
  const byModel = new Map();
  for (const r of (tb && tb.rows) || []) {
    const provider = r[ix("provider")], model = r[ix("model")], key = full(provider, model);
    if (!byModel.has(key)) byModel.set(key, { key, model, provider, n: 0, resent: 0, extra: 0, by: {} });
    const m = byModel.get(key), c = r[ix("cause")], b = r[ix("breaks")] || 0;
    m.n += b; m.resent += r[ix("resent")] || 0; m.extra += r[ix("extra")] || 0;
    const o = m.by[c] || (m.by[c] = { n: 0, resent: 0, extra: 0 });
    o.n += b; o.resent += r[ix("resent")] || 0; o.extra += r[ix("extra")] || 0;
  }
  const prompt = new Map();
  for (const r of seriesRows()) {
    const v = (r.tokens_in || 0) + (r.tokens_cache_read || 0) + (r.tokens_cache_write || 0);
    prompt.set(r.model, (prompt.get(r.model) || 0) + v);
  }
  const promptOf = m => prompt.get(m.key) || 0;
  const draw = () => {
    ctl.innerHTML = `<span><span class="seg">${Object.entries(CLM_MEAS).map(([k, l]) => `<button data-m="${k}" class="${st.m === k ? "on" : ""}">${l}</button>`).join("")}</span></span>`;
    leg.innerHTML = CLM_CAUSES.map(([, l, c]) => `<span><i style="display:inline-block;width:9px;height:9px;border-radius:2px;background:${c};margin-right:4px"></i>${l}</span>`).join("");
    ctl.querySelectorAll("[data-m]").forEach(b => b.onclick = () => { st.m = b.dataset.m; draw(); });
    chartPrefsSave("cacheLossModels", st);
    host.innerHTML = "";
    const pick = (o, mode) => mode === "usd" ? o.extra : o.resent;
    const fv = st.m === "usd" ? fmt$ : st.m === "pct" ? (v => (v * 100 >= 10 ? Math.round(v * 100) : Math.round(v * 1000) / 10) + "%") : fmtN;
    const val = m => st.m === "pct" ? pick(m, "tok") / (promptOf(m) || Infinity) : pick(m, st.m);
    const rows = [...byModel.values()].filter(m => st.m !== "pct" || (m.n >= CLM_MIN_BREAKS && promptOf(m) > 0))
      .map(m => ({ m, v: val(m) })).sort((a, b) => b.v - a.v || a.m.key.localeCompare(b.m.key)).slice(0, keep);
    if (!rows.length || !(rows[0].v > 0)) { host.innerHTML = `<div class="empty">${byModel.size ? `No model with ${CLM_MIN_BREAKS} breaks or more.` : "No cache break in this window."}</div>`; return; }
    const W = Math.max(300, host.clientWidth || 600), bh = 24, T = 4, L = 170, R = 110, pw = Math.max(40, W - L - R), H = T + rows.length * bh + 6, mx = rows[0].v;
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Models that lose the most to cache breaks", style: "display:block;width:100%" }, host);
    rows.forEach(({ m, v }, i) => {
      const y = T + i * bh, name = disp(m.key);
      el("circle", { cx: 10, cy: y + 11, r: 4, fill: colorOf(m.key) }, svg);
      const t = el("text", { x: 20, y: y + 15, style: "font-size:12px;fill:var(--text,currentColor)", "data-model": m.key }, svg);
      t.textContent = name.length > 24 ? name.slice(0, 23) + "…" : name;
      let x = L;
      for (const [c, label, color] of CLM_CAUSES) {
        const o = m.by[c]; if (!o) continue;
        const cv = st.m === "pct" ? o.resent / promptOf(m) : pick(o, st.m); if (!(cv > 0)) continue;
        const w = cv / mx * pw;
        hover(el("rect", { x, y: y + 3, width: Math.max(w - 1, 1), height: bh - 8, fill: color, rx: 1, "data-bar": c }, svg),
          () => `<b>${escHtml(name)}</b><br>${label}: ${fv(cv)} (${fmtN(o.n)} breaks)` + (st.m === "pct" ? `<br>of ${fmtN(promptOf(m))} prompt tokens` : ""));
        x += w;
      }
      el("text", { x: x + 6, y: y + 15, style: "font-size:11px;fill:var(--muted)", "data-total": m.key }, svg).textContent = `${fv(v)} · ${fmtN(m.n)}`;
    });
  };
  draw();
}

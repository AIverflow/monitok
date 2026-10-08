"use strict";
// Compact model report cards. Ranking and the model rows come from the active scope.
function chartReportCards(box) {
  const card = document.createElement("div");
  card.className = "card";
  const mm = MEAS[S.measure] || MEAS.cost;
  card.innerHTML = `<h3>Model report cards<span class="topn" data-topn="report-cards" data-by="${escHtml(mm.name)}" data-default="8" data-choices="8,16"></span></h3>`;
  topNFill(card);
  card.querySelector(".topn .seg").setAttribute("aria-label", "Number of model cards shown");
  box.appendChild(card);
  if (!document.getElementById("rc-style")) {
    const st = document.createElement("style"); st.id = "rc-style";
    st.textContent = `.rc-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;align-items:stretch}
      @media(max-width:1100px){.rc-grid{grid-template-columns:repeat(3,minmax(0,1fr))}}
      @media(max-width:800px){.rc-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
      @media(max-width:600px){.rc-grid{grid-template-columns:minmax(0,1fr)}}
      .mc{min-width:0;background:var(--raise);border:1px solid var(--grid);border-radius:5px;padding:10px;transition:opacity .1s}
      .mc .head{display:grid;grid-template-columns:minmax(0,1fr) auto auto;gap:6px;align-items:center;padding-bottom:6px;border-bottom:1px solid var(--grid)}
      .mc .identity{min-width:0}.mc .t{font-size:13px;font-weight:650;overflow-wrap:anywhere;line-height:1.3}
      .mc .t i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:6px;vertical-align:1px}
      .mc .p{color:var(--muted);font-size:11px;margin:3px 0 0 15px;overflow-wrap:anywhere}
      .mc .scores{display:flex;gap:9px}.mc .score{display:grid;grid-template-columns:22px auto;column-gap:3px;align-items:center}
      .mc .score-label{grid-column:1/-1;color:var(--ink2);font-size:10px;text-align:center;margin-bottom:3px}
      .mc .score svg{width:22px;height:22px}.mc .score b{font-size:13px;font-weight:650;font-variant-numeric:tabular-nums}
      .mc .row{display:flex;justify-content:space-between;align-items:baseline;gap:6px;font-size:12px;color:var(--ink2);margin-top:5px;font-variant-numeric:tabular-nums;min-width:0}
      .mc .row > *{min-width:0}.mc .row b{color:var(--ink);font-size:14px;font-weight:650}
      .mc .calls{align-items:center}.mc .calls b{white-space:nowrap}.mc .errors{text-align:right}.mc .errors.has-errors{font-weight:600}.mc .spark{display:block;flex:1 1 40px;min-width:20px;max-width:80px;height:20px}
      .mc .speed{color:var(--ink);font-weight:600;margin-top:5px}
      .mc .lat{display:block;width:100%;height:12px;margin-top:2px}
      .mc .cost{padding-top:5px;border-top:1px solid var(--grid);margin-top:5px}
      .mc .glyph{display:flex;align-items:center}.mc .head [data-glyph] svg{width:35px !important;height:auto !important}
      .mc .cache-line{display:flex;align-items:center;justify-content:center;gap:3px;min-width:0}
      .mc .cache-line .glyph{display:block;width:60px;max-width:60px;overflow:hidden}
      .mc .factor{font-weight:650;color:var(--ink);white-space:nowrap}
      .mc .cache-chart{display:block;width:100%;height:auto;min-width:0}
      .mc .cache-pct{font-size:12px;color:var(--ink);font-weight:600;font-variant-numeric:tabular-nums}
`;
    document.head.appendChild(st);
  }
  const topModels = [...((P && P.models) || [])].filter(m => mm.f(m) > 0).sort((a, b) => mm.f(b) - mm.f(a)).slice(0, topN("report-cards", 8));
  if (!topModels.length) { card.insertAdjacentHTML("beforeend", `<div class="empty">No data in scope.</div>`); return; }
  // Compare each metric only with the other visible cards; equal values stay neutral.
  const perCall = m => Number(m.api_calls || 0) ? Number(m.cost || 0) / Number(m.api_calls) * 1000 : null;
  const pricedPerCall = m => Number(m.unpriced_calls || 0) >= Number(m.api_calls || 0) ? null : perCall(m);
  const relativeStyle = (m, metric) => {
    const value = metric(m), values = topModels.map(metric).filter(v => v != null && Number.isFinite(v));
    if (value == null || !Number.isFinite(value) || values.length < 2) return "";
    const min = Math.min(...values), max = Math.max(...values);
    return max > min ? ` style="color:${heatText((value - min) / (max - min))}"` : "";
  };
  const WB = (P && P.daily) || [];
  const callsOf = (b, name) => ((b.models || []).find(q => q.name === name) || {}).api_calls || 0;
  const lo = Math.log10(500), hi = Math.log10(120000);
  const sx = v => Math.max(0, Math.min(100, (Math.log10(Math.max(500, v)) - lo) / (hi - lo) * 100));
  const fallback = typeof lvFallbackRates === "function" ? lvFallbackRates() : new Map();
  const baseRates = typeof ccBaseRates === "function" ? ccBaseRates() : new Map();
  const grid = document.createElement("div"); grid.className = "rc-grid"; card.appendChild(grid);
  grid.innerHTML = topModels.map((m, i) => {
    const hs = m.measurable >= 5 ? healthScore(m) : null, vs = valueScore(m);
    const calls = Number(m.api_calls || 0), errors = Number(m.errors || 0), limited = Number(m.rate_limited || 0), serverErrors = Number(m.errors_5xx || 0);
    const details = [limited ? `${fmtN(limited)} × 429` : "", serverErrors ? `${fmtN(serverErrors)} × 5xx` : ""].filter(Boolean).join(" · ");
    const p50 = Number(m.lat_p50_ms || 0), p95 = Number(m.lat_p95_ms || 0);
    const slow = (Number(m.slow_rate || 0) > 1 ? Number(m.slow_rate) / 100 : Number(m.slow_rate || 0));
    const avgIn = Number(m.avg_prompt_tokens || 0), avgOut = calls ? Number(m.tokens_out || 0) / calls : 0;
    const per1k = calls ? Number(m.cost || 0) / calls * 1000 : 0;
    const rates = typeof ccRates === "function" ? ccRates(m, fallback).r : {};
    const base = baseRates.get(m.name);
    const cacheIn = base ? base.in : rates.in, cacheRead = base ? base.read : rates.read;
    const factor = cacheIn > 0 && cacheRead > 0 && typeof ccFactor === "function" ? ccFactor(cacheIn, cacheRead) : "";
    return `<div class="mc" data-m="${escHtml(m.name)}" title="${escHtml(identityLabel(m.name))}">
      <div class="head"><div class="identity"><div class="t"><i style="background:${colorOf(m.name)}"></i>${i + 1}. ${escHtml(disp(m.name))}</div><div class="p">${escHtml(m.provider || "")}</div></div>
        <div class="scores">
          <div class="score" title="Health score"><span class="score-label">Health</span>${hs == null ? `<span></span><b>–</b>` : `<svg width="22" height="22" data-health></svg><b style="color:var(--${scoreCls(hs)[0]})">${hs}</b>`}</div>
          <div class="score" title="Value score"><span class="score-label">Value</span>${vs == null ? `<span></span><b>–</b>` : `<svg width="22" height="22" data-value></svg><b style="color:var(--${scoreCls(vs)[0]})">${vs}</b>`}</div>
        </div>
        <div class="glyph" data-glyph title="Tokens → spend; average per call: ${fmtN(Math.round(avgIn))} in (including cache), ${fmtN(Math.round(avgOut))} out"></div>
      </div>
      <div class="row calls"><b>${fmtN(calls)} calls</b><svg class="spark" data-spark aria-label="Calls per activity bucket"></svg><span class="errors${errors ? " has-errors" : ""}"${errors ? ` style="color:${heatText(1)}"` : ""} title="Errors${details ? ` · ${details}` : ""}">${fmtN(errors)} ${errors === 1 ? "error" : "errors"}${details ? ` · ${details}` : ""}</span></div>
      <div class="row speed"><span>p50 ${p50 ? (p50 / 1000).toFixed(1) + "s" : "–"}</span><span>p95 ${p95 ? (p95 / 1000).toFixed(1) + "s" : "–"}</span></div>
      <svg class="lat" data-lat aria-label="Latency range, shared log scale"></svg>
      <div class="row"><span title="Median output throughput">${fmtN(m.tps_median || 0)} tok/s</span><span title="Calls taking longer than 15 seconds">${pct(slow)} &gt; 15s</span></div>
      <div class="row cost"><b title="Total spend">${fmt$(m.cost || 0)}</b><span class="cache-line" title="Cache price; ${pct(cacheRate(m))} cached${factor ? ` · input costs ×${factor} cache read` : ""}"><span class="glyph" data-cache></span><span class="cache-pct">${pct(cacheRate(m))}</span>${factor ? `<span class="factor">×${factor}</span>` : ""}</span><span title="Spend per 1,000 calls; colour compares visible models"${relativeStyle(m, pricedPerCall)}>${per1k ? fmt$(per1k) : "free"} / 1k</span></div>
    </div>`;
  }).join("");
  const cards = grid.querySelectorAll(".mc");
  topModels.forEach((m, i) => {
    const c = cards[i], col = colorOf(m.name), hs = m.measurable >= 5 ? healthScore(m) : null, vs = valueScore(m);
    const hg = c.querySelector("[data-health]"); if (hg) glyph(hg, HEALTH_AXES.map(a => a[1](m)), hs);
    const vg = c.querySelector("[data-value]"); if (vg) glyph(vg, VALUE_AXES.map(a => a[1](m)), vs);
    const gl = c.querySelector("[data-glyph]");
    if (gl && typeof tdMini === "function") tdMini(gl, [m], identityLabel(m.name));
    const cl = c.querySelector("[data-cache]");
    if (cl && typeof ccMiniData === "function" && typeof ccMiniSvg === "function") {
      const svg = el("svg", { class: "cache-chart", viewBox: "0 0 120 44", role: "img", "aria-label": "Cache price curve" }, cl);
      const buckets = typeof ccAllBuckets === "function" ? ccAllBuckets() : new Map();
      const d = ccMiniData([m], fallback, buckets);
      if (d.lines.length) ccMiniSvg(svg, d, 120, 44, 5, col);
    }
    const s = c.querySelector("[data-spark]"), W = s.clientWidth || 200, vals = WB.map(b => callsOf(b, m.name)), bw = (W - 2) / Math.max(1, vals.length), vmax = Math.max(1, ...vals);
    el("line", { x1: 1, x2: W - 1, y1: 18, y2: 18, stroke: css("--axis"), "data-axis": "baseline" }, s);
    [1, W - 1].forEach(x => el("line", { x1: x, x2: x, y1: 16, y2: 20, stroke: css("--muted"), "data-axis": "end" }, s));
    vals.forEach((v, j) => { if (v) { const h = Math.max(1.5, v / vmax * 16);
      el("rect", { x: 1 + j * bw, y: 18 - h, width: Math.min(bw, Math.max(.5, bw - 1)), height: h, fill: col }, s); } });
    const l = c.querySelector("[data-lat]"), LW = l.clientWidth || 200;
    el("line", { x1: 0, x2: LW, y1: 6, y2: 6, stroke: css("--grid") }, l);
    [1, 10, 100].forEach(sec => el("line", { x1: sx(sec * 1000) / 100 * LW, x2: sx(sec * 1000) / 100 * LW, y1: 1, y2: 11, stroke: css("--axis") }, l));
    if (m.lat_p50_ms) {
      const a = sx(m.lat_p50_ms) / 100 * LW;
      if (m.lat_p95_ms > m.lat_p50_ms) {
        const b = sx(m.lat_p95_ms) / 100 * LW;
        el("line", { x1: a, x2: b, y1: 6, y2: 6, stroke: col, "stroke-width": 3, "stroke-linecap": "round" }, l);
        el("circle", { cx: b, cy: 6, r: 3.5, fill: css("--raise"), stroke: col, "stroke-width": 2 }, l);
      }
      el("circle", { cx: a, cy: 6, r: 3.5, fill: col, stroke: css("--raise"), "stroke-width": 2 }, l);
    }
    c.onmouseenter = () => spotlight(m.name); c.onmouseleave = () => spotlight(null);
    hover(l, `<b>${escHtml(disp(m.name))}</b><br>p50 ${m.lat_p50_ms ? (m.lat_p50_ms / 1000).toFixed(1) + "s" : "–"} (dot)<br>p95 ${m.lat_p95_ms ? (m.lat_p95_ms / 1000).toFixed(1) + "s" : "–"} (ring)`, m.name);
    const windowLabel = LAST_META && LAST_META.window_start && LAST_META.window_end
      ? `${stampLabel(new Date(LAST_META.window_start))} → ${stampLabel(new Date(LAST_META.window_end))}` : "";
    hover(s, () => `<b>${escHtml(disp(m.name))}</b>${windowLabel ? `<br>${escHtml(windowLabel)}` : ""}<br>calls per bucket, peak ${fmtN(Math.max(0, ...vals))}<br>scale is per model`, m.name);
  });
}

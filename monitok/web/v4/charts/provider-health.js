"use strict";
// Provider health: scoped counts and technical signals, not a live availability monitor.
// Draws from P.providers + P.error_breakdown.by_provider. Status is symbol + word, never colour alone.
function chartProviderHealth(box) {
  const card = document.createElement("div");
  card.className = "card";
  card.innerHTML = `<h3>Provider health</h3><p class="q">Counts and status summarize the selected window; they do not prove worldwide availability or a real-time provider state.</p>`;
  box.appendChild(card);
  if (!document.getElementById("ph-style")) {
    const st = document.createElement("style");
    st.id = "ph-style";
    st.textContent = `.ph-t{width:100%;table-layout:fixed;border-collapse:collapse;font-size:12px;font-variant-numeric:tabular-nums}
.ph-t th{text-align:left;color:var(--muted);font-weight:500;padding:6px 8px;border-bottom:1px solid var(--axis)}
.ph-t td{padding:7px 8px;border-bottom:1px solid var(--grid);color:var(--ink2)}
.ph-t td.r,.ph-t th.r{text-align:right}.ph-t td.n{color:var(--ink)}
.ph-t .st{font-weight:600}.ph-t .st.good{color:var(--good)}.ph-t .st.warn{color:var(--warn)}.ph-t .st.crit{color:var(--crit)}`;
    document.head.appendChild(st);
  }
  const byProv = (P && P.error_breakdown && P.error_breakdown.by_provider) || {};
  const byProvStatus = (P && P.error_breakdown && P.error_breakdown.by_provider_status) || {};
  const status = (err, limited, fiveX) => fiveX > 5 || err > 0.1 ? "crit" : err > 0.03 || limited > 0.01 || fiveX > 0 ? "warn" : "good";
  const rows = Object.entries((P && P.providers) || {}).map(([name, v]) => {
    const err = (byProv[name] || 0) / Math.max(1, v.api_calls), r429 = (v.rate_limited || 0) / Math.max(1, v.api_calls);
    const fiveX = Object.entries(byProvStatus[name] || {}).reduce((n, [status, count]) => Number(status) >= 500 && Number(status) < 600 ? n + Number(count || 0) : n, 0);
    const stt = status(err, r429, fiveX);
    return { name, ...v, err, r429, fiveX, st: stt };
  }).filter(r => r.api_calls >= 5).sort((a, b) => b.cost - a.cost || b.api_calls - a.api_calls);
  if (!rows.length) card.insertAdjacentHTML("beforeend", `<div class="empty">No provider with 5+ calls in scope.</div>`);
  const lab = { good: "● ok", warn: "▲ watch", crit: "✕ high errors" };
  const cols = `<colgroup>${[18, 9, 12, 10, 7, 12, 12, 20].map(width => `<col style="width:${width}%">`).join("")}</colgroup>`;
  const header = name => `${cols}<tr><th>${name}</th><th class="r">Calls</th><th class="r">Spend</th><th class="r">Errors</th><th class="r">429</th><th class="r">5xx calls</th><th class="r">Avg lat</th><th>Status</th></tr>`;
  const t = document.createElement("table");
  t.className = "ph-t";
  t.innerHTML = header("Provider")
    + rows.map(r => `<tr><td class="n">${escHtml(r.name)}</td><td class="r">${fmtN(r.api_calls)}</td><td class="r">${fmt$(r.cost)}</td><td class="r">${pct(r.err)}</td><td class="r">${r.rate_limited || 0}</td><td class="r">${r.fiveX}</td><td class="r">${(r.avg_latency || 0).toFixed(1)}s</td><td class="st ${r.st}">${lab[r.st]}</td></tr>`).join("");
  if (rows.length) card.appendChild(t);
  const apps = Object.entries((P && P.apps) || {}).map(([name, data]) => ({ name, ...(data.totals || {}) }))
    .filter(row => row.api_calls > 0).sort((a, b) => (b.errors || 0) - (a.errors || 0) || b.api_calls - a.api_calls || a.name.localeCompare(b.name));
  if (apps.length) {
    const heading = document.createElement("h4");
    heading.textContent = "App health";
    heading.style.cssText = "margin:18px 0 2px;font-size:14px;font-weight:600";
    card.appendChild(heading);
    const table = document.createElement("table");
    table.className = "ph-t";
    table.innerHTML = header("App")
      + apps.map(row => {
        const err = (row.errors || 0) / row.api_calls, limited = (row.rate_limited || 0) / row.api_calls, fiveX = row.outages || 0;
        const st = row.api_calls >= 5 ? status(err, limited, fiveX) : null;
        return `<tr><td class="n">${escHtml(row.name)}</td><td class="r">${fmtN(row.api_calls)}</td><td class="r">${fmt$(row.cost || 0)}</td><td class="r">${pct(err)}</td><td class="r">${row.rate_limited || 0}</td><td class="r">${fiveX}</td><td class="r">${(row.avg_latency || 0).toFixed(1)}s</td><td class="st ${st || ""}">${st ? lab[st] : "–"}</td></tr>`;
      }).join("");
    card.appendChild(table);
    card.insertAdjacentHTML("beforeend", `<p class="q" style="margin-top:6px">App status uses the same thresholds as provider health; fewer than 5 calls are not scored.</p>`);
  }
}

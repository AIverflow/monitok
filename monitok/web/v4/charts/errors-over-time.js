"use strict";
// Errors by exact HTTP status, followed by the existing per-bucket timeline.
function chartErrorsOverTime(box) {
  const card = document.createElement("div");
  card.className = "card";
  card.innerHTML = `<h3>Errors over time<span class="topn"><span class="seg" role="group" aria-label="Errors over time: count or rate"></span></span></h3><p class="q">HTTP responses in the selected window.</p>`;
  box.appendChild(card);

  if (!document.getElementById("err-style")) {
    const style = document.createElement("style");
    style.id = "err-style";
    const css0 = `.err-groups{width:100%;border-collapse:collapse;font-size:12px;font-variant-numeric:tabular-nums;margin:4px 0 12px}.err-groups caption{text-align:left;color:var(--muted);font-size:11px;padding:0 0 6px}.err-groups th{text-align:left;color:var(--muted);font-weight:500}.err-groups th,.err-groups td{padding:5px 7px;border-bottom:1px solid var(--grid)}.err-groups td{color:var(--ink2)}.err-groups .r{text-align:right}.err-groups .err-help{color:var(--muted);font-size:11px}.err-groups tbody tr{cursor:pointer}.err-groups tbody tr:hover,.err-groups tbody tr:focus-visible{outline:2px solid var(--accent);outline-offset:-2px;background:var(--raise)}.err-show-all{color:var(--ink2);background:var(--surface);border:1px solid var(--axis);border-radius:5px;padding:4px 8px;margin:0 0 10px;cursor:pointer}.err-show-all:focus-visible{outline:2px solid var(--accent);outline-offset:2px}`;
    style.textContent = css0 + css0.replaceAll(".err-groups", ".err-tbl");
    document.head.appendChild(style);
  }
  const B = (P && P.daily) || [];
  const totals = (P && P.totals) || {};
  const byStatus = (P && P.error_breakdown && P.error_breakdown.by_status) || {};
  const errors = Object.values(byStatus).reduce((a, b) => a + Number(b || 0), 0);
  const calls = Number(totals.api_calls || 0);
  const rate = calls ? `${(errors / calls * 100).toFixed(errors / calls < 0.1 ? 1 : 0)}%` : "–";
  const summary = document.createElement("p");
  summary.className = "q";
  summary.textContent = `${fmtN(errors)} errors / ${fmtN(calls)} calls · ${rate}`;
  card.appendChild(summary);
  if (!errors) {
    card.style.paddingBottom = "12px";
    return;
  }

  errorTypeTable(card);

  const pairCalls = new Map();
  (P.request_matrix || []).forEach(row => {
    const key = JSON.stringify([row.app || "unknown", row.provider || "unknown"]);
    pairCalls.set(key, (pairCalls.get(key) || 0) + Number(row.requests || 0));
  });
  const statusHelp = status => ({
    400: "Bad Request", 401: "Unauthorized", 402: "Payment Required", 403: "Forbidden",
    404: "Not Found", 405: "Method Not Allowed", 408: "Request Timeout", 409: "Conflict",
    422: "Unprocessable Content", 429: "Too Many Requests", 500: "Internal Server Error",
    501: "Not Implemented", 502: "Bad Gateway", 503: "Service Unavailable", 504: "Gateway Timeout",
  }[Number(status)] || `HTTP ${Number(status)}`);
  // top_provider_app is per provider + app + model + status; this table stays per app + provider + status, so add the models up.
  const merged = new Map();
  (P.error_breakdown.top_provider_app || []).forEach(row => {
    const app = row.app || "unknown", provider = row.provider || "unknown", status = Number(row.status);
    const key = JSON.stringify([app, provider, status]), got = merged.get(key);
    if (got) got.count += Number(row.count || 0);
    else merged.set(key, { app, provider, status, count: Number(row.count || 0), denominator: pairCalls.get(JSON.stringify([app, provider])) || 0 });
  });
  const groups = [...merged.values()].sort((a, b) => b.count - a.count || a.app.localeCompare(b.app) || a.provider.localeCompare(b.provider) || a.status - b.status);

  const table = document.createElement("table");
  table.className = "err-groups";
  table.innerHTML = `<caption>Errors by app, provider and HTTP status. Pair calls = all requests for that app + provider in the selected scope, summed across models and API keys.</caption>
    <thead><tr><th scope="col">App</th><th scope="col">Provider</th><th scope="col">HTTP status</th><th class="r" scope="col">Count</th><th class="r" scope="col">% of pair calls</th></tr></thead><tbody></tbody>`;
  const tbody = table.querySelector("tbody");
  let showAll = false;
  const renderRows = () => {
    const shown = showAll ? groups : groups.slice(0, 10);
    tbody.innerHTML = shown.map(row => {
      const label = `${row.app}, ${row.provider}, HTTP ${row.status}, ${row.count} errors`;
      const share = row.denominator ? `${(row.count / row.denominator * 100).toFixed(row.count / row.denominator < 0.1 ? 1 : 0)}%` : "–";
      return `<tr tabindex="0" role="button" aria-label="Filter to ${escHtml(label)}" data-app="${escHtml(row.app)}" data-provider="${escHtml(row.provider)}" title="${escHtml(statusHelp(row.status))}; click to filter to this app and provider">
        <td>${escHtml(row.app)}</td><td>${escHtml(row.provider)}</td><td>${row.status} <span class="err-help">${escHtml(statusHelp(row.status))}</span></td><td class="r">${fmtN(row.count)}</td><td class="r">${share}</td></tr>`;
    }).join("");
  };
  renderRows();
  card.appendChild(table);
  if (groups.length > 10) {
    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "err-show-all";
    toggle.textContent = "Show all";
    toggle.setAttribute("aria-expanded", "false");
    toggle.addEventListener("click", () => {
      showAll = !showAll;
      toggle.textContent = showAll ? "Show top 10" : "Show all";
      toggle.setAttribute("aria-expanded", String(showAll));
      renderRows();
    });
    card.appendChild(toggle);
  }
  table.addEventListener("click", event => {
    const row = event.target.closest("tr[data-app]");
    if (row) filterErrorPair(row);
  });
  table.addEventListener("keydown", event => {
    const row = event.target.closest("tr[data-app]");
    if (row && (event.key === "Enter" || event.key === " ")) { event.preventDefault(); filterErrorPair(row); }
  });

  card.insertAdjacentHTML("beforeend", `<div class="lg" style="display:flex;flex-wrap:wrap;gap:2px 12px;font-size:11px;color:var(--ink2);margin:10px 0 6px">
    <span>● 401/403 authentication</span><span>● 402 billing check</span><span>● 404 route/model check</span><span>● 429 rate limit</span><span>● 5xx server response</span></div>`);
  if (!B.length) { card.insertAdjacentHTML("beforeend", `<div class="empty">No timeline buckets in this selection.</div>`); return; }
  const kinds = [
    { name: "429 throttled", glyph: "▲", color: css("--warn"), f: b => b.rate_limited || 0 },
    { name: "other 4xx", glyph: "▲", color: css("--serious"), f: b => Math.max(0, (b.errors_4xx || 0) - (b.rate_limited || 0)) },
    { name: "5xx", glyph: "✕", color: css("--crit"), f: b => b.errors_5xx || 0 }];
  const legend = `<div class="lg" style="display:flex;flex-wrap:wrap;gap:2px 12px;font-size:11px;color:var(--ink2);margin-bottom:6px">${kinds.map(k => `<span><span style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${k.color};margin-right:5px"></span>${k.glyph} ${k.name}</span>`).join("")}</div>`;
  const plot = document.createElement("div");
  card.appendChild(plot);
  const seg = card.querySelector(".seg");
  const readMode = () => { try { return localStorage.getItem("v4.errMode") === "rate" ? "rate" : "count"; } catch (e) { return "count"; } };
  let mode = readMode();
  const drawPlot = () => {
    seg.innerHTML = [["count", "Count"], ["rate", "Rate"]].map(([m, t]) => `<button type="button" data-m="${m}" class="${mode === m ? "on" : ""}" aria-pressed="${mode === m}">${t}</button>`).join("");
    plot.innerHTML = mode === "count" ? legend : `<div class="lg" style="font-size:11px;color:var(--ink2);margin-bottom:6px">Errors / calls per bucket, % · hollow point = fewer than 5 calls · gap = no calls</div>`;
    const svg = el("svg", { width: "100%", height: 95 }, plot);
    drawErrorsOverTime(svg, B, kinds, mode);
  };
  seg.addEventListener("click", ev => {
    const btn = ev.target.closest("button[data-m]"); if (!btn) return;
    mode = btn.dataset.m;
    try { localStorage.setItem("v4.errMode", mode); } catch (e) { /* session only */ }
    drawPlot();
  });
  drawPlot();
}

// Failed calls by the error type the provider sent (overloaded, rate_limit, invalid_request...), with the HTTP codes each type came with.
// Calls captured before the capture kept the type are "unknown".
function errorTypeTable(card) {
  const st = (P && P.stops) || {}, bySt = st.by_status_type || {}, types = new Map();
  for (const [status, byType] of Object.entries(bySt)) for (const [t, n] of Object.entries(byType)) {
    const e = types.get(t) || { type: t, count: 0, status: [] }; e.count += n; e.status.push(status); types.set(t, e);
  }
  const rows = [...types.values()].sort((a, b) => (a.type === "unknown") - (b.type === "unknown") || b.count - a.count || a.type.localeCompare(b.type));
  if (!rows.length) return;
  const total = rows.reduce((n, r) => n + r.count, 0), known = total - (types.get("unknown") || { count: 0 }).count;
  const t = document.createElement("table");
  t.className = "err-tbl err-types";
  t.innerHTML = `<caption>Errors by type, next to the HTTP status. Share of errors with a known type${known < total ? `; ${fmtN(total - known)} without one (older capture or no error body) are counted unknown and left out of the shares` : ""}.</caption>
    <thead><tr><th scope="col">Error type</th><th scope="col">HTTP status</th><th class="r" scope="col">Count</th><th class="r" scope="col">% of typed</th></tr></thead>
    <tbody>${rows.map(r => `<tr><td>${r.type === "unknown" ? "unknown" : escHtml(r.type)}</td><td>${escHtml(r.status.join(", "))}</td><td class="r">${fmtN(r.count)}</td><td class="r">${r.type === "unknown" || !known ? "–" : `${(r.count / known * 100).toFixed(r.count / known < 0.1 ? 1 : 0)}%`}</td></tr>`).join("")}</tbody>`;
  card.appendChild(t);
}

function filterErrorPair(row) {
  S.apps = [row.dataset.app];
  S.providers = [row.dataset.provider];
  changed();
}

function drawErrorsOverTime(svg, B, kinds, mode) {
  const W = svg.clientWidth || 600, H = 95, L = 46, R = 0, top = 6, Bm = 20, ph = H - Bm - top;
  const vals = kinds.map(k => B.map(k.f)), n = B.length;
  const tot = B.map((_, i) => vals.reduce((s, v) => s + v[i], 0));
  const calls = B.map(b => Number(b.api_calls || 0));
  const pct = B.map((_, i) => calls[i] ? tot[i] / calls[i] * 100 : null);
  const rateMode = mode === "rate";
  const max = rateMode ? Math.max(...pct.map(v => v || 0), 1) : Math.max(...tot, 1);
  const sx = (W - L - R) / n, bw = Math.max(1, Math.min(24, sx - 2)), y = v => top + ph - v / max * ph;
  // count ticks stay whole numbers; rate ticks are percents
  const ticks = rateMode ? [0, .5, 1].map(f => max * f) : [...new Set([0, Math.ceil(max / 2), max])];
  ticks.forEach(v => {
    el("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), stroke: v ? css("--grid") : css("--axis") }, svg);
    el("text", { x: L - 6, y: y(v) + 4, "text-anchor": "end" }, svg).textContent = rateMode ? `${v < 10 ? v.toFixed(1) : Math.round(v)}%` : fmtN(v);
  });
  const step = Math.ceil(n / 8);
  B.forEach((b, i) => { if (i % step === 0) el("text", { x: L + i * sx + sx / 2, y: H - 4, "text-anchor": "middle" }, svg).textContent = tlab(b.ts); });
  const lineColor = css("--crit");
  if (rateMode) {
    // one segment per run of buckets that have calls: a bucket without calls breaks the line
    let run = [];
    const flush = () => { if (run.length > 1) el("polyline", { points: run.join(" "), fill: "none", stroke: lineColor, "stroke-width": 1.5 }, svg); run = []; };
    B.forEach((_, i) => { if (pct[i] === null) flush(); else run.push(`${L + i * sx + sx / 2},${y(pct[i])}`); });
    flush();
  }
  B.forEach((b, i) => {
    const hoverText = () => `<b>${tlab(b.ts)}</b><br>` + (calls[i]
      ? `${fmtN(tot[i])} errors / ${fmtN(calls[i])} calls · ${(pct[i]).toFixed(1)}%${calls[i] < 5 ? "<br>few calls" : ""}`
      : "no calls");
    if (rateMode) {
      const cx = L + i * sx + sx / 2;
      if (pct[i] !== null) el("circle", calls[i] < 5
        ? { cx, cy: y(pct[i]), r: 3, fill: css("--surface"), stroke: lineColor, "stroke-width": 1.5, opacity: .6 }
        : { cx, cy: y(pct[i]), r: 3, fill: lineColor }, svg);
      hover(el("rect", { x: L + i * sx, y: 0, width: sx, height: top + ph, fill: "transparent" }, svg), hoverText);
      return;
    }
    let yy = top + ph; const x = L + i * sx + (sx - bw) / 2;
    const vis = kinds.map((k, j) => ({ k, v: vals[j][i] })).filter(s => s.v / max * ph >= 0.5);
    vis.forEach((s, j) => {
      const h = s.v / max * ph, gap = j && h > 3 ? 1 : 0, last = j === vis.length - 1, r = last ? Math.min(3, bw / 2, h) : 0;
      el("path", { d: `M${x},${yy - gap} V${yy - h + r} Q${x},${yy - h} ${x + r},${yy - h} H${x + bw - r} Q${x + bw},${yy - h} ${x + bw},${yy - h + r} V${yy - gap} Z`, fill: s.k.color }, svg);
      yy -= h;
    });
    const hit = el("rect", { x: L + i * sx, y: 0, width: sx, height: top + ph, fill: "transparent" }, svg);
    hover(hit, () => `${hoverText()}<br>`
      + kinds.map((k, j) => vals[j][i] > 0 ? `<span style="color:${k.color}">■</span> ${k.glyph} ${k.name} ${fmtN(vals[j][i])}` : "").filter(Boolean).join("<br>"));
  });
  // the buckets have their own hover rects, so the whole svg is the drag target (events bubble up to it)
  const indexAt = ev => { const r = svg.getBoundingClientRect(), x = (ev.clientX - r.left) * (svg.clientWidth / r.width); return Math.max(0, Math.min(n - 1, Math.floor((x - L) / sx))); };
  zoomBrush(svg, svg, B, indexAt, i => L + i * sx, i => L + (i + 1) * sx, top, ph);   // drag = Custom window
}

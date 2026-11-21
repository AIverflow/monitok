"use strict";
// "Tokens to dollars" (grid and one-line list): 2-column Sankey. Left = tokens by type (100%), right = cost by type (100%), one band per type.
// A band that widens from left to right is a type that costs more than its share of tokens (output), one that narrows is cheap (cache read).
// Data = P.models (scoped by the pills). Unpriced tokens = tokens of models with no priced call (grey node); cost_unsplit = grey node on the right.
// Own small band drawing: sankey.js is the 3-column app/provider/model chart and is left alone.
const TD_PARTS = [
  { k: "in", label: "Input (uncached)", v: "--p-in", tok: m => Number(m.tokens_in || 0), cost: "cost_in" },
  { k: "cache_read", label: "Cache read", v: "--p-cr", tok: m => Number(m.tokens_cache_read || 0) + Number(m.tokens_cache_hit || 0), cost: "cost_cache_read" },
  { k: "cache_write", label: "Cache write", v: "--p-cw", tok: m => Number(m.tokens_cache_write || 0), cost: "cost_cache_write" },
  { k: "out", label: "Output", v: "--p-out", tok: m => Number(m.tokens_out || 0), cost: "cost_out" },
];
const TD_MIN = 3, TD_GAP = 10, TD_BAR = 12;

// models -> [{k, label, v, tokens, cost}] (+ the grey "unpriced" row when it has tokens or unsplit cost)
function tdRows(models) {
  const rows = TD_PARTS.map(p => ({ k: p.k, label: p.label, v: p.v, tokens: 0, cost: 0 }));
  const un = { k: "unpriced", label: "Unpriced / not split", v: "--p-un", tokens: 0, cost: 0 };
  for (const m of models) {
    const fullyUnpriced = Number(m.unpriced_calls || 0) > 0 && Number(m.unpriced_calls || 0) >= Number(m.api_calls || 0);
    TD_PARTS.forEach((p, i) => {
      if (fullyUnpriced) un.tokens += p.tok(m); else rows[i].tokens += p.tok(m);
      rows[i].cost += Number(m[p.cost] || 0);
    });
    un.cost += Number(m.cost_unsplit || 0);
  }
  if (un.tokens > 0 || un.cost > 0) rows.push(un);
  return rows;
}

// Draws one token->$ Sankey for `rows` into `host`. opts: W (0 = host width), avail (px for 100%), padL/padR, labels "full" | "pct" | "none", bar (px).
function tdDraw(host, rows, opts) {
  const tokTotal = sum(rows, r => r.tokens), costTotal = sum(rows, r => r.cost);
  if (!(tokTotal > 0) && !(costTotal > 0)) { host.innerHTML = `<div class="empty">No token usage in scope.</div>`; return; }
  const bar = opts.bar, gap = opts.gap ?? (opts.labels === "full" ? TD_GAP : 4), minH = opts.min ?? TD_MIN, pad = opts.pad ?? 6, avail = opts.avail, padL = opts.padL, padR = opts.padR;
  const W = Math.max(opts.W ? opts.W : 520, opts.W ? 0 : host.clientWidth || 760);
  const hOf = (v, total) => Math.max(minH, total > 0 ? v / total * avail : 0);
  const left = rows.filter(r => r.tokens > 0), right = rows.filter(r => r.cost > 0);
  const stack = (list, key, total) => { let y = pad; const out = new Map(); for (const r of list) { const h = hOf(r[key], total); out.set(r.k, { y, h }); y += h + gap; } return { map: out, end: y - gap + pad }; };
  const L = stack(left, "tokens", tokTotal), R = stack(right, "cost", costTotal), H = Math.max(L.end, R.end, opts.minH ?? 60);
  const xl = padL, xr = W - padR - bar;
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Token share against cost share by token type", style: opts.fixed ? `display:block;width:${W}px;height:${H}px` : "display:block;width:100%" }, host);
  const band = (x0, y0, h0, x1, y1, h1) => { const c = (x1 - x0) / 2; return `M${x0},${y0} C${x0 + c},${y0} ${x1 - c},${y1} ${x1},${y1} L${x1},${y1 + h1} C${x1 - c},${y1 + h1} ${x0 + c},${y0 + h0} ${x0},${y0 + h0} Z`; };
  const pc = (v, t) => t > 0 ? (100 * v / t).toFixed(1) + "%" : "–";
  const tipOf = r => (opts.who ? `<span style="color:var(--muted)">${escHtml(opts.who)}</span><br>` : "") + `<b>${escHtml(r.label)}</b><br>${fmtN(r.tokens)} tokens · ${pc(r.tokens, tokTotal)} of tokens<br>${fmt$(r.cost)} · ${pc(r.cost, costTotal)} of cost` +
    (r.tokens > 0 && r.cost > 0 ? `<br>${fmt$(r.cost / r.tokens * 1e6)} per 1M tokens` : "");
  const gBand = el("g", {}, svg), gNode = el("g", {}, svg), gText = el("g", {}, svg);
  const lastLabelY = { left: -1e9, right: -1e9 };
  for (const r of rows) {
    const a = L.map.get(r.k), b = R.map.get(r.k), color = css(r.v);
    if (a && b) {
      const p = el("path", { d: band(xl + bar - (opts.solid ? 0.6 : 0), a.y, a.h, xr + (opts.solid ? 0.6 : 0), b.y, b.h), fill: color, opacity: opts.solid ? 1 : 0.45, "data-band": r.k, "data-tok-pct": (100 * r.tokens / tokTotal).toFixed(2), "data-cost-pct": (100 * r.cost / costTotal).toFixed(2) }, gBand);
      if (!opts.unified) hover(p, () => tipOf(r));
    }
    for (const [side, pos, x, tot, val, txt] of [["left", a, xl, tokTotal, r.tokens, fmtN(r.tokens) + " tok"], ["right", b, xr, costTotal, r.cost, fmt$(r.cost)]]) {
      if (!pos) continue;
      const n = el("rect", { x, y: pos.y, width: bar, height: pos.h, rx: opts.solid ? 0 : 2, fill: color, "data-node": side + ":" + r.k, "data-pct": (100 * val / tot).toFixed(2) }, gNode);
      if (!opts.unified) hover(n, () => tipOf(r));
      if (opts.labels === "none") continue;
      const fs = opts.font ?? (opts.labels === "pct" ? 10 : 11.5), cy = pos.y + pos.h / 2;
      // percent columns: "<1%" under 1% (a tiny share is often the point: output tokens), none that would overlap the one above (it stays in the hover)
      if (opts.labels === "pct") { if (cy - lastLabelY[side] < fs + 1) continue; lastLabelY[side] = cy; }
      const t = el("text", { x: side === "left" ? x - (opts.gapX ?? 6) : x + bar + (opts.gapX ?? 6), y: cy + fs * 0.35, "text-anchor": side === "left" ? "end" : "start", "data-label": side + ":" + r.k, style: `font-size:${fs}px;fill:var(--ink2)` }, gText);
      t.textContent = opts.labels === "pct" ? (tot > 0 && val / tot < 0.01 ? "<1%" : pc(val, tot)) : `${r.label}  ${pc(val, tot)} · ${txt}`;
    }
  }
  if (opts.unified) {   // mini: ONE bubble for the whole chart, a table of every type
    const th = "text-align:right;color:var(--muted);font-weight:500;padding:0 0 0 12px", td = "text-align:right;padding:0 0 0 12px";
    hover(svg, () => `${opts.who ? `<b>${escHtml(opts.who)}</b>` : ""}<table style="border-collapse:collapse;font-variant-numeric:tabular-nums;margin-top:3px"><tr><th></th><th style="${th}">tokens</th><th style="${th}">cost %</th><th style="${th}">cost</th></tr>` +
      rows.map(r => `<tr><td><span style="color:${css(r.v)}">■</span> ${escHtml(r.label)}</td><td style="${td}">${pc(r.tokens, tokTotal)}</td><td style="${td}">${pc(r.cost, costTotal)}</td><td style="${td}">${fmt$(r.cost)}</td></tr>`).join("") +
      `<tr><td style="border-top:1px solid var(--grid)"><b>Total</b></td><td style="border-top:1px solid var(--grid)"></td><td style="border-top:1px solid var(--grid)"></td><td style="${td};border-top:1px solid var(--grid)"><b>${fmt$(costTotal)}</b></td></tr></table>`);
  }
}



// Grid cell = 3:2 (percent column | left bar | bands | right bar | percent column; labels under 1% or overlapping are left to the hover).
const TD_SIZES = {
  rect: { W: 120, avail: 58, padL: 26, padR: 26, labels: "pct", bar: 5, gap: 2, min: 2, pad: 4, font: 8.5, gapX: 3, minH: 0, fixed: true },
  miniSq: { W: 37, avail: 21, padL: 2, padR: 2, labels: "none", bar: 3, gap: 1, min: 1, pad: 2, minH: 0, fixed: true, solid: true, unified: true },   // mini square: flat colour, one table bubble on hover
};
// One-line token->$ chart (a square) of a list of P.models-shaped rows, for lists and tables: tdMini(cellElement, [model, ...], who). Hover = one table with every type.
function tdMini(host, models, who = "") {
  host.style.cssText = "display:inline-flex;align-items:center";
  const h = document.createElement("span"); host.appendChild(h); tdDraw(h, tdRows(models), { ...TD_SIZES.miniSq, who });
}

// Grid of 3:2 charts, 8 columns on one full-width row: the first cell is All models, then the top models by cost (8 = one row, 16 = two rows).
function chartTokenDollarsGrid(box) {
  const card = document.createElement("div"); card.className = "card"; card.id = "tokenDollarsGrid"; box.appendChild(card);
  const o = TD_SIZES.rect;
  card.innerHTML = `<h3>Token share vs cost share, per model<span class="topn" data-topn="token-grid" data-by="cost" data-default="8" data-choices="8,16"></span></h3>
    <p class="q">Left bar: share of tokens by type. Right bar: share of cost. A band that widens costs more than its token share. Hover a band for values.</p>
    <div class="token-model-legend">${TD_PARTS.map(p => `<span style="--c:var(${p.v})">${p.label}</span>`).join("")}</div>
    <div class="td-grid" style="display:grid;grid-template-columns:repeat(8,${o.W}px);justify-content:space-between;gap:26px 12px"></div>`;
  const grid = card.querySelector(".td-grid"), top = topN("token-grid", 8);
  const models = (P.models || []).filter(m => Number(m.api_calls || 0) > 0).sort((a, b) => (b.cost || 0) - (a.cost || 0)).slice(0, top - 1);
  const cells = [{ key: "all", title: "All models", who: "All models", list: P.models || [], color: "var(--ink)" }].concat(models.map(m => ({ key: m.name, title: disp(m.name), who: identityLabel(m.name), list: [m], color: colorOf(m.name) })));
  for (const c of cells) {
    const cell = document.createElement("div"); cell.dataset.cell = c.key; grid.appendChild(cell);
    cell.title = c.who;
    cell.innerHTML = `<div style="font-size:12px;margin-bottom:2px;display:flex;justify-content:space-between;gap:6px"><b style="color:${c.color};overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escHtml(c.title)}</b><span style="color:var(--muted)">${fmt$(sum(c.list, m => Number(m.cost || 0)))}</span></div><div class="td-cell"></div><div class="td-head" style="font-size:11px;color:var(--muted);margin-top:2px;white-space:nowrap"></div>`;
    const rows = tdRows(c.list);
    tdDraw(cell.querySelector(".td-cell"), rows, { ...o, who: c.who });
    // headline: output share of tokens against its share of cost (the band that widens the most)
    const out = rows.find(r => r.k === "out"), tokT = sum(rows, r => r.tokens), costT = sum(rows, r => r.cost);
    if (out && tokT > 0 && costT > 0) {
      const p = (v, t) => v / t < 0.01 ? "<1%" : Math.round(100 * v / t) + "%";
      cell.querySelector(".td-head").textContent = `output ${p(out.tokens, tokT)} tok → ${p(out.cost, costT)} $`;
    }
  }
}

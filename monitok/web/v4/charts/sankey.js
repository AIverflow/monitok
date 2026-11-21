"use strict";
// "Where it goes": alluvial App -> Provider -> Model, hand-made SVG. whereItGoesCard(row) = the card with its Cost/Calls switch (/scope and /money).
// Data = seriesRows() (already scoped by the pills), summed per (app, provider, model): cost and api_calls.
// Caps per column: top 5 apps, top 5 providers, top 8 models by the measure; the rest is one grey "other" node per column.
// Provider sits in the middle: provider -> model is a tree, app -> provider is the real many-to-many.
// A band keeps its app colour from end to end. Bands are at least 2 px high so thin flows stay visible.
const SK_CAPS = { app: 5, provider: 5, model: 8 }, SK_MIN_BAND = 3, SK_HEIGHT = 250, SK_GAP = 12, SK_BAR = 10, SK_ROW = 13;
let SK_STYLED = false;
function skStyle() {
  if (SK_STYLED) return; SK_STYLED = true;
  const s = document.createElement("style");
  s.textContent = `.bkseg { display:inline-flex; margin-left:10px; vertical-align:1px; font-size:11px; font-weight:400; text-transform:none; letter-spacing:0; }
  .bkseg .seg button { padding:1px 7px; font-size:11px; }
  .sk svg { display:block; width:100%; }
  .sk .sk-dim { opacity:.1 !important; }
  .sk .sk-band { opacity:.42; transition:opacity .12s; }
  .sk .sk-band.sk-on { opacity:.8; }
  .sk .sk-node { cursor:pointer; outline:none; }
  .sk .sk-node.sk-other { cursor:default; }
  .sk .sk-node:focus-visible { stroke:var(--ink); stroke-width:2; }
  .sk text { font-size:11.5px; fill:var(--ink2); font-variant-numeric:tabular-nums; paint-order:stroke; stroke:var(--surface); stroke-width:3px; stroke-linejoin:round; pointer-events:none; }
  .sk text .sk-amt { fill:var(--ink); font-weight:600; }`;
  document.head.appendChild(s);
}

// rows -> {triples:[{app, provider, model, cost, calls}], cols:{app:[{n, cost, calls, other}], provider:[..], model:[..]}}
function skData(measure) {
  const sums = new Map();
  for (const r of seriesRows()) {
    const k = r.app + "\u0000" + r.provider + "\u0000" + r.model;
    const e = sums.get(k) || { app: r.app, provider: r.provider, model: r.model, cost: 0, calls: 0 };
    e.cost += r.cost || 0; e.calls += r.api_calls || 0; sums.set(k, e);
  }
  const rows = [...sums.values()].filter(e => e[measure] > 0);
  const cols = {}, keep = {};
  for (const dim of ["app", "provider", "model"]) {
    const by = new Map();
    for (const e of rows) { const t = by.get(e[dim]) || { n: e[dim], cost: 0, calls: 0 }; t.cost += e.cost; t.calls += e.calls; by.set(e[dim], t); }
    const all = [...by.values()].sort((a, b) => b[measure] - a[measure] || a.n.localeCompare(b.n));
    keep[dim] = new Set(all.slice(0, SK_CAPS[dim]).map(t => t.n));
    const rest = all.slice(SK_CAPS[dim]);
    cols[dim] = all.slice(0, SK_CAPS[dim]);
    if (rest.length) cols[dim].push({ n: "other", cost: sum(rest, t => t.cost), calls: sum(rest, t => t.calls), other: true, count: rest.length });
  }
  const merged = new Map();
  for (const e of rows) {
    const t = { app: keep.app.has(e.app) ? e.app : "other", provider: keep.provider.has(e.provider) ? e.provider : "other", model: keep.model.has(e.model) ? e.model : "other" };
    const k = t.app + "\u0000" + t.provider + "\u0000" + t.model;
    const m = merged.get(k) || { ...t, cost: 0, calls: 0 }; m.cost += e.cost; m.calls += e.calls; merged.set(k, m);
  }
  return { triples: [...merged.values()], cols };
}

const BK_KEY = "v4.bkMeasure";
const bkMeasure = () => { try { return localStorage.getItem(BK_KEY) === "calls" ? "calls" : "cost"; } catch (e) { return "cost"; } };
// Replaces #flowcard and puts it first in `row`; the Cost/Calls choice is kept in v4.bkMeasure, shared by both pages.
function whereItGoesCard(row) {
  const old = $("flowcard"); if (old) old.remove();
  const card = document.createElement("div");
  card.className = "card"; card.id = "flowcard"; card.dataset.block = "breakdown"; card.dataset.blockTitle = "Where it goes"; card.dataset.blockNoun = "breakdown";
  const m = bkMeasure();
  card.innerHTML = `<h3>Where it goes<span class="bkseg" id="flowSeg"><span class="seg" role="group" aria-label="Measure"><button type="button" data-m="cost" class="${m === "cost" ? "on" : ""}">Cost</button><button type="button" data-m="calls" class="${m === "calls" ? "on" : ""}">Calls</button></span></span></h3><p class="q">App → provider → model (top 5 / 5 / 8, the rest as other). Click a node to filter on it.</p><div id="flow"></div>`;
  row.prepend(card);
  card.querySelectorAll("#flowSeg button").forEach(b => b.addEventListener("click", () => {
    try { localStorage.setItem(BK_KEY, b.dataset.m); } catch (e) { /* storage blocked: this page only */ }
    whereItGoesCard(row);
  }));
  chartWhereItGoes($("flow"), m);
}

function chartWhereItGoes(host, measure) {
  skStyle();
  host.innerHTML = ""; host.classList.add("sk");
  const m = measure === "calls" ? "calls" : "cost", fmt = m === "cost" ? fmt$ : fmtN;
  const { triples, cols } = skData(m);
  const total = sum(triples, t => t[m]), totCost = sum(triples, t => t.cost), totCalls = sum(triples, t => t.calls);
  if (!total) { host.innerHTML = `<div class="none">no data</div>`; return; }
  const W = Math.max(560, host.clientWidth || 900), padL = Math.min(150, W * 0.2), padR = Math.min(240, W * 0.34), padT = 6;
  const xs = { app: padL, provider: padL + (W - padL - padR - SK_BAR) / 2, model: W - padR - SK_BAR };
  const rank = dim => new Map(cols[dim].map((n, i) => [n.n, i]));
  const rk = { app: rank("app"), provider: rank("provider"), model: rank("model") };
  const cmp = (...dims) => (a, b) => { for (const d of dims) { const x = rk[d].get(a[d]) - rk[d].get(b[d]); if (x) return x; } return 0; };
  // left bands: one per (app, provider); right bands: one per (app, provider, model)
  const lmap = new Map();
  for (const t of triples) { const k = t.app + "\u0000" + t.provider; const b = lmap.get(k) || { app: t.app, provider: t.provider, cost: 0, calls: 0 }; b.cost += t.cost; b.calls += t.calls; lmap.set(k, b); }
  const left = [...lmap.values()], right = triples.slice();
  // scale: every band >= SK_MIN_BAND, so small flows stay visible next to a 90 % one; shrink k until the busiest column fits
  const colBands = { app: left, provider: left, model: right };
  let k = SK_HEIGHT / total;
  const heightOf = (dim, kk) => { const n = cols[dim].length, h = list => sum(list, b => Math.max(SK_MIN_BAND, b[m] * kk));
    const bars = dim === "provider" ? sum(cols.provider, p => Math.max(h(left.filter(b => b.provider === p.n)), h(right.filter(b => b.provider === p.n)))) : h(colBands[dim]);
    return bars + (n - 1) * SK_GAP; };
  for (let i = 0; i < 8; i++) { const hmax = Math.max(heightOf("app", k), heightOf("provider", k), heightOf("model", k)); if (hmax <= SK_HEIGHT) break; k *= SK_HEIGHT / hmax; }
  const bh = b => Math.max(SK_MIN_BAND, b[m] * k);
  const H = Math.max(heightOf("app", k), heightOf("provider", k), heightOf("model", k)) + padT * 2;
  // node positions, stacked top to bottom in rank order
  const pos = { app: new Map(), provider: new Map(), model: new Map() };
  const nodeBands = { app: left, provider: left, model: right };
  for (const dim of ["app", "provider", "model"]) {
    let y = padT;
    for (const n of cols[dim]) {
      // a provider has bands on both sides, each at least SK_MIN_BAND: its bar is as high as the busier side, so no band spills out
      const side = list => sum(list.filter(b => b[dim] === n.n), bh);
      const h = dim === "provider" ? Math.max(side(left), side(right)) : side(nodeBands[dim]);
      pos[dim].set(n.n, { y, h, n }); y += h + SK_GAP;
    }
  }
  // band offsets: left band leaves its app downward in provider order, enters its provider in app order;
  // right band leaves its provider in model order, enters its model in provider then app order
  const offs = { appOut: new Map(), provIn: new Map(), provOut: new Map(), modIn: new Map() };
  const place = (list, sorter, ownerOf, map) => {
    const cur = new Map();
    for (const b of list.slice().sort(sorter)) { const o = ownerOf(b), y = cur.get(o) || 0; map.set(b, y); cur.set(o, y + bh(b)); }
  };
  place(left, cmp("app", "provider"), b => b.app, offs.appOut);
  place(left, cmp("provider", "app"), b => b.provider, offs.provIn);
  place(right, cmp("provider", "model", "app"), b => b.provider, offs.provOut);
  place(right, cmp("model", "provider", "app"), b => b.model, offs.modIn);

  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Where it goes: app to provider to model" });
  const path = (x0, y0, x1, y1, h) => { const c = (x1 - x0) / 2; return `M${x0},${y0} C${x0 + c},${y0} ${x1 - c},${y1} ${x1},${y1} L${x1},${y1 + h} C${x1 - c},${y1 + h} ${x0 + c},${y0 + h} ${x0},${y0 + h} Z`; };
  const bandG = el("g", {}, svg), nodeG = el("g", {}, svg), textG = el("g", {}, svg);
  const els = [];   // {node, kind, match(triple)}
  const pctOf = (v, tot) => pct(tot ? v / tot : 0);
  const tipOf = (title, e) => `<b>${escHtml(title)}</b> · ${fmt$(e.cost)} · ${fmtN(e.calls)} calls<br>${pctOf(e.cost, totCost)} of cost · ${pctOf(e.calls, totCalls)} of calls`;
  const light = pred => { for (const x of els) { const on = triples.some(t => pred(t) && x.match(t)); x.node.classList.toggle("sk-dim", !on); if (x.band) x.node.classList.toggle("sk-on", on); } };
  const unlight = () => els.forEach(x => { x.node.classList.remove("sk-dim"); x.node.classList.remove("sk-on"); });
  const bind = (node, pred, html) => {
    hover(node, html);
    node.addEventListener("mouseenter", () => light(pred)); node.addEventListener("mouseleave", unlight);
    node.addEventListener("focus", () => light(pred)); node.addEventListener("blur", unlight);
  };
  const dispName = (dim, n) => dim === "model" && n !== "other" ? disp(n) : n;
  const otherCount = dim => (cols[dim].find(x => x.other) || {}).count;
  const colorOfNode = (dim, n) => n === "other" ? css("--other") : dim === "app" ? appColor(n) : dim === "provider" ? providerColor(n) : colorOf(n);
  // bands
  for (const b of left) {
    const y0 = pos.app.get(b.app).y + offs.appOut.get(b), y1 = pos.provider.get(b.provider).y + offs.provIn.get(b), h = bh(b);
    const p = el("path", { d: path(xs.app + SK_BAR, y0, xs.provider, y1, h), fill: b.app === "other" ? css("--other") : appColor(b.app), class: "sk-band" }, bandG);
    els.push({ node: p, band: true, match: t => t.app === b.app && t.provider === b.provider });
    bind(p, t => t.app === b.app && t.provider === b.provider, () => tipOf(`${b.app} → ${b.provider}`, b));
  }
  for (const b of right) {
    const y0 = pos.provider.get(b.provider).y + offs.provOut.get(b), y1 = pos.model.get(b.model).y + offs.modIn.get(b), h = bh(b);
    const p = el("path", { d: path(xs.provider + SK_BAR, y0, xs.model, y1, h), fill: b.app === "other" ? css("--other") : appColor(b.app), class: "sk-band" }, bandG);
    els.push({ node: p, band: true, match: t => t === b });
    bind(p, t => t === b, () => tipOf(`${b.app} → ${b.provider} → ${dispName("model", b.model)}`, b));
  }
  // nodes + labels
  const group = { app: "apps", provider: "providers", model: "models" };
  for (const dim of ["app", "provider", "model"]) {
    const items = cols[dim].map(n => ({ n, p: pos[dim].get(n.n) }));
    // labels: centre on the bar, then push down so two labels never overlap
    let last = -1e9;
    for (const it of items) { it.ly = Math.max(it.p.y + it.p.h / 2, last + SK_ROW); last = it.ly; }
    for (const { n, p, ly } of items) {
      const color = colorOfNode(dim, n.n), name = dispName(dim, n.n);
      const rect = el("rect", { x: xs[dim], y: p.y, width: SK_BAR, height: Math.max(p.h, SK_MIN_BAND), rx: 2, fill: color, class: "sk-node" + (n.other ? " sk-other" : "") }, nodeG);
      const pred = t => t[dim] === n.n;
      els.push({ node: rect, match: pred });
      bind(rect, pred, () => tipOf(name, n));
      rect.dataset.node = dim + ":" + n.n;
      if (!n.other) {
        rect.setAttribute("tabindex", "0"); rect.setAttribute("role", "button");
        rect.setAttribute("aria-label", `${name}: show only this ${dim}`);
        const go = () => solo(group[dim], [n.n]);
        rect.addEventListener("click", go);
        rect.addEventListener("keydown", ev => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); go(); } });
      }
      const x = dim === "app" ? xs.app - 6 : xs[dim] + SK_BAR + 6, anchor = dim === "app" ? "end" : "start";
      const t = el("text", { x, y: ly + 4, "text-anchor": anchor }, textG);
      t.innerHTML = `${escHtml(n.other ? `other (${otherCount(dim)})` : name)}  <tspan class="sk-amt">${fmt(n[m])}</tspan> · ${pctOf(n[m], total)}`;
    }
  }
  host.appendChild(svg);
}

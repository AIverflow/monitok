"use strict";
// "What moved the bill": waterfall from the previous window's cost to this window's cost, in 5 steps.
// Per model, with C = N x S x R (N calls, S tokens per call = in + read + write + out, R = cost / token), 0 = previous window, 1 = this one:
//   N1/N0 calls, S1/S0 size, mix = (this period's tokens priced at last period's per-type rates) / (R0 x T1), list = C1 / that priced cost.
//   The four factors multiply to C1/C0 exactly. Log-mean split (LMDI): L = (C1 - C0) / ln(C1 / C0), step = L x ln(factor), so the steps add up to C1 - C0.
// A model with no calls or no cost in one of the windows: its whole cost change goes to "new / gone models".
// Rate of a token type = cost part / token part; a type with no tokens in the previous window takes P.rates of that window, else this window's own rate (no list effect).
// Data: P.models (this window) + one fetch of the previous full window (offset + 1, same pills), day/week/month only.
// Depends on levers.js (lvFallbackRates) and filters.js (get, effective, winParams).
const BW_TYPES = [
  { k: "in", tok: m => Number(m.tokens_in || 0), cost: "cost_in" },
  { k: "read", tok: m => Number(m.tokens_cache_read || 0) + Number(m.tokens_cache_hit || 0), cost: "cost_cache_read" },
  { k: "write", tok: m => Number(m.tokens_cache_write || 0), cost: "cost_cache_write" },
  { k: "out", tok: m => Number(m.tokens_out || 0), cost: "cost_out" },
];
const BW_STEPS = [
  { k: "calls", label: "More / fewer calls" },
  { k: "size", label: "Bigger / smaller calls" },
  { k: "mix", label: "Token mix" },
  { k: "list", label: "Price per token" },
  { k: "newgone", label: "New / gone models" },
];
let BW_MODEL = "", BW_PREV = null;   // BW_PREV = {key, models, rates} of the last fetch

const bwTokens = m => sum(BW_TYPES, t => t.tok(m));
function bwRate(m, fb, t) { const n = t.tok(m); return n > 0 ? Number(m[t.cost] || 0) / n : fb && fb.get(m.name) ? fb.get(m.name)[t.k] : null; }

// pure: previous / current model lists (+ P.rates of each) -> {c0, c1, steps:{k->$}, info:{...for the hover}}
function bwCompute(prevModels, curModels, prevRates, curRates) {
  const pf = lvFallbackRates(prevRates), cf = lvFallbackRates(curRates);
  const pm = new Map(prevModels.map(m => [m.name, m])), cm = new Map(curModels.map(m => [m.name, m]));
  const steps = { calls: 0, size: 0, mix: 0, list: 0, newgone: 0 };
  const info = { n0: 0, n1: 0, t0: 0, t1: 0, c0: 0, c1: 0, priced1: 0, tok0: 0, tok1: 0 };
  let c0 = 0, c1 = 0;
  for (const name of new Set([...pm.keys(), ...cm.keys()])) {
    const a = pm.get(name), b = cm.get(name), C0 = a ? Number(a.cost || 0) : 0, C1 = b ? Number(b.cost || 0) : 0;
    c0 += C0; c1 += C1;
    const N0 = a ? Number(a.api_calls || 0) : 0, N1 = b ? Number(b.api_calls || 0) : 0, T0 = a ? bwTokens(a) : 0, T1 = b ? bwTokens(b) : 0;
    if (!(C0 > 0 && C1 > 0 && N0 > 0 && N1 > 0 && T0 > 0 && T1 > 0)) { steps.newgone += C1 - C0; continue; }
    const R0 = C0 / T0;
    let priced = 0, ok = true;
    for (const t of BW_TYPES) {
      const n1 = t.tok(b); if (!(n1 > 0)) continue;
      let r = bwRate(a, pf, t); if (r == null) r = bwRate(b, cf, t); if (r == null) { ok = false; break; }
      priced += n1 * r;
    }
    if (!ok || !(priced > 0) || !isFinite(priced)) priced = R0 * T1;   // no usable previous rates: every rate change counts as list price
    const L = C1 === C0 ? C0 : (C1 - C0) / Math.log(C1 / C0);
    steps.calls += L * Math.log(N1 / N0);
    steps.size += L * Math.log((T1 / N1) / (T0 / N0));
    steps.mix += L * Math.log(priced / T1 / R0);
    steps.list += L * Math.log(C1 / priced);
    info.n0 += N0; info.n1 += N1; info.t0 += T0; info.t1 += T1; info.c0 += C0; info.c1 += C1; info.priced1 += priced;
  }
  return { c0, c1, steps, info };
}

async function bwPrevious() {
  if (S.custom || !CAL.includes(S.period)) return null;
  const q = winParams(); q.set("offset", S.offset + 1);
  const e = effective();
  if (e.apps) q.set("apps", e.apps.join(",")); if (e.providers) q.set("providers", e.providers.join(",")); if (e.models) q.set("models", e.models.join(","));
  const key = q.toString();
  if (BW_PREV && BW_PREV.key === key) return BW_PREV;
  const d = await get(key), per = d.periods[d.meta.period || S.period];
  return (BW_PREV = { key, models: per.models || [], rates: per.rates });
}

function chartBillWaterfall(box) {
  const card = document.createElement("div"); card.className = "card"; card.id = "billWaterfall"; box.appendChild(card);
  const cur = (P.models || []).filter(m => Number(m.api_calls || 0) > 0 || Number(m.cost || 0) > 0), curP = P;
  const top = cur.slice().sort((a, b) => (b.cost || 0) - (a.cost || 0)).slice(0, 10);
  if (BW_MODEL && !top.some(m => m.name === BW_MODEL)) BW_MODEL = "";
  card.innerHTML = `<h3>Why the cost changed</h3><p class="q">This ${S.period} against the ${S.period} before it (same length). Steps add up to the change in cost.</p>
    <div class="td-pick"><label>Scope <select id="bwModel"><option value="">All models</option>${top.map(m => `<option value="${escHtml(m.name)}"${m.name === BW_MODEL ? " selected" : ""}>${escHtml(identityLabel(m.name))}</option>`).join("")}</select></label></div><div class="bw-chart"><div class="empty">Loading the previous period…</div></div>`;
  const host = card.querySelector(".bw-chart");
  bwPrevious().then(prev => {
    if (!card.isConnected || curP !== P) return;   // the page re-rendered meanwhile
    if (!prev) { host.innerHTML = `<div class="empty">No comparison: pick Day, Week or Month (the previous period is the one before).</div>`; return; }
    const draw = () => bwDraw(host, prev, cur.filter(m => !BW_MODEL || m.name === BW_MODEL), curP.rates);
    card.querySelector("#bwModel").addEventListener("change", ev => { BW_MODEL = ev.target.value; draw(); });
    draw();
  }).catch(err => { host.innerHTML = `<div class="empty">Could not load the previous period (${escHtml(err.message)}).</div>`; });
}

function bwDraw(host, prev, curModels, curRates) {
  host.innerHTML = "";
  const pm = prev.models.filter(m => !BW_MODEL || m.name === BW_MODEL);
  const r = bwCompute(pm, curModels, prev.rates, curRates);
  if (!(r.c0 > 0) || !(r.c1 > 0)) { host.innerHTML = `<div class="empty">No comparison: ${r.c0 > 0 ? "no cost" : "no cost in the previous period"}${r.c1 > 0 ? "" : " in this one"}.</div>`; return; }
  const i = r.info, pc = (a, b) => b > 0 ? (a / b - 1) : 0, sgn = v => (v >= 0 ? "+" : "−") + fmt$(Math.abs(v));
  const rate = (c, t) => t > 0 ? "$" + (c / t * 1e6).toFixed(3) + " / 1M tokens" : "–";
  const notes = {
    calls: `calls ${pct(pc(i.n1, i.n0)).replace(/^(?=\d)/, "+")}: ${fmtN(i.n0)} → ${fmtN(i.n1)}`,
    size: `tokens per call ${pct(pc(i.t1 / i.n1, i.t0 / i.n0)).replace(/^(?=\d)/, "+")}: ${fmtN(i.t0 / i.n0)} → ${fmtN(i.t1 / i.n1)}`,
    mix: `cost per token at last period's list prices: ${rate(i.c0, i.t0)} → ${rate(i.priced1, i.t1)}`,
    list: `this period's tokens: ${fmt$(i.priced1)} at last period's per-token rates → ${fmt$(i.c1)} at this period's rates (rate changes, peak hours, long-prompt tiers)`,
    newgone: "models that appear or disappear: their whole cost change",
  };
  // headline: the total change and its biggest step
  const PHRASE = { calls: ["more calls", "fewer calls"], size: ["bigger calls", "smaller calls"], mix: ["the token mix", "the token mix"], list: ["higher price per token", "lower price per token"], newgone: ["new models", "gone models"] };
  const big = BW_STEPS.map(x => x.k).sort((a, b) => Math.abs(r.steps[b]) - Math.abs(r.steps[a]))[0], d = r.c1 - r.c0;
  host.insertAdjacentHTML("beforeend", `<div class="bw-head" style="font-size:13px;margin:2px 0 8px;color:var(--ink)"><b style="color:var(${d > 0 ? "--crit" : "--good"})">${sgn(d)} (${d >= 0 ? "+" : "−"}${pct(Math.abs(d) / r.c0)})</b>, mostly ${PHRASE[big][r.steps[big] >= 0 ? 0 : 1]}</div>`);
  const rows = [{ k: "prev", label: "Previous period", v: r.c0, from: 0, to: r.c0 }];
  let run = r.c0;
  for (const s of BW_STEPS) { rows.push({ k: s.k, label: s.label, v: r.steps[s.k], from: run, to: run + r.steps[s.k], note: notes[s.k] }); run += r.steps[s.k]; }
  rows.push({ k: "curr", label: "This period", v: r.c1, from: 0, to: r.c1 });
  const W = Math.max(520, host.clientWidth || 760), padL = 170, padR = 90, rowH = 30, H = rows.length * rowH + 8;
  const max = Math.max(...rows.flatMap(x => [x.from, x.to]), 1e-9), sx = v => padL + (W - padL - padR) * v / max;
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Waterfall of the cost change between the previous and this period", style: "display:block;width:100%" }, host);
  rows.forEach((x, n) => {
    const y = 4 + n * rowH, total = x.k === "prev" || x.k === "curr", up = x.v >= 0;
    const g = el("g", { "data-step": x.k, "data-value": x.v }, svg);
    el("text", { x: padL - 8, y: y + 17, "text-anchor": "end", style: "font-size:12px;fill:var(--ink2)" }, g).textContent = x.label;
    const x0 = sx(Math.min(x.from, x.to)), w = Math.max(Math.abs(sx(x.to) - sx(x.from)), total ? 2 : 1);
    el("rect", { x: x0, y: y + 7, width: w, height: 12, rx: 2, fill: total ? css("--muted") : css(up ? "--crit" : "--good"), "fill-opacity": total ? 0.45 : 0.8 }, g);   // totals grey, steps red/green, thin
    el("text", { x: x0 + w + 8, y: y + 17, style: "font-size:12px;fill:var(--ink)" }, g).textContent = total ? fmt$(x.v) : sgn(x.v);
    hover(el("rect", { x: 0, y, width: W, height: rowH, fill: "transparent" }, g), () => `<b>${escHtml(x.label)}</b> · ${total ? fmt$(x.v) : sgn(x.v)}` + (x.note ? `<br>${escHtml(x.note)}` : ""));
  });
}

// Same waterfall per model: top N models (default 6) + Other + Total. Step cells are diverging bars (red = up, green = down) on one shared scale.
function chartBillTable(box) {
  const card = document.createElement("div"); card.className = "card"; card.id = "billTable"; card.style.minWidth = "0"; card.style.overflowX = "auto"; box.appendChild(card);
  card.innerHTML = `<h3>Why the cost changed, per model<span class="topn" data-topn="bill-table" data-by="cost" data-default="6" data-choices="6,12"></span></h3>
    <p class="q">This ${S.period} against the ${S.period} before it, per model, as % of each model's previous cost. Biggest change in $ first.</p><div class="bt-wrap"><div class="empty">Loading the previous period…</div></div>`;
  topNFill(card);
  const host = card.querySelector(".bt-wrap"), curP = P, top = topN("bill-table", 6);
  bwPrevious().then(prev => {
    if (!card.isConnected || curP !== P) return;
    if (!prev) { host.innerHTML = `<div class="empty">No comparison: pick Day, Week or Month.</div>`; return; }
    const cur = (curP.models || []), names = new Set([...prev.models.map(m => m.name), ...cur.map(m => m.name)]);
    const get1 = (list, n) => list.filter(m => m.name === n), cost = (list, n) => sum(get1(list, n), m => Number(m.cost || 0));
    // what moved most first: the largest change in $, either way
    const ranked = [...names].sort((a, b) => Math.abs(cost(cur, b) - cost(prev.models, b)) - Math.abs(cost(cur, a) - cost(prev.models, a)));
    const calc = list => bwCompute(prev.models.filter(m => list.includes(m.name)), cur.filter(m => list.includes(m.name)), prev.rates, curP.rates);
    const rows = ranked.slice(0, top).map(n => ({ key: n, label: disp(n), who: identityLabel(n), ...calc([n]) }));
    if (ranked.length > top) rows.push({ key: "other", label: `Other (${ranked.length - top})`, who: "the rest", ...calc(ranked.slice(top)) });
    const total = { key: "total", label: "Total", who: "All models in scope", ...calc(ranked) };
    const all = rows.concat(total), keys = ["calls", "size", "mix", "list"];
    const pctOf = (r, k) => r.c0 > 0 ? 100 * r.steps[k] / r.c0 : null;   // each step as a % of that row's previous cost
    const max = Math.max(1e-12, ...rows.flatMap(r => keys.map(k => Math.abs(pctOf(r, k) || 0))));
    const th = "text-align:left;color:var(--muted);font-weight:500;padding:4px 8px;border-bottom:1px solid var(--grid)", td = "padding:4px 8px;border-bottom:1px solid var(--grid);font-variant-numeric:tabular-nums";
    const sgn = v => (v >= 0 ? "+" : "−") + fmt$(Math.abs(v)), sp = v => (v >= 0 ? "+" : "−") + Math.abs(v).toFixed(1) + "%";
    const HELP = { calls: "You made more or fewer calls.", size: "Each call carried more or fewer tokens.", mix: "The mix of token types moved (for example more cache reads, which are cheaper per token).",
      list: "The rate per token we apply moved. Not only list-price updates: a long prompt tier (for example GPT above 272K tokens costs 2x), peak hours and price-table updates all count. Prices are our own estimates from the price tables.", newgone: "The model has no calls in one of the two periods: its whole cost change is shown here, in $." };
    const cell = (r, k) => { const v = r.steps[k], p = pctOf(r, k);
      if (p == null) return `<td style="${td};text-align:center;color:var(--muted)" data-step="${k}" data-delta="${v}" data-pct="">·</td>`;
      const w = Math.min(50, 50 * Math.abs(p) / max), left = p >= 0 ? 50 : 50 - w;
      return `<td style="${td}" data-step="${k}" data-delta="${v}" data-pct="${p}" title="${escHtml(HELP[k])} ${sgn(v)}"><div style="position:relative;height:14px"><div style="position:absolute;left:50%;top:0;bottom:0;width:1px;background:var(--axis)"></div><div style="position:absolute;top:2px;height:10px;left:${left}%;width:${w}%;background:${p >= 0 ? "var(--crit)" : "var(--good)"}"></div></div><div style="text-align:center;font-size:11px;color:var(--ink2)">${sp(p)}</div></td>`; };
    const ng = r => { const v = r.steps.newgone; return `<td style="${td};text-align:center;color:var(--ink2)" data-step="newgone" data-delta="${v}" data-pct="" title="${escHtml(HELP.newgone)}">${Math.abs(v) > 1e-9 ? sgn(v) : "·"}</td>`; };
    host.innerHTML = `<table style="width:100%;border-collapse:collapse;font-size:12px"><thead><tr><th style="${th}">Model</th><th style="${th};text-align:right">Previous</th>${["calls", "size", "mix", "list"].map(k => `<th style="${th};width:14%;text-align:center" title="${escHtml(HELP[k])}">${BW_STEPS.find(s => s.k === k).label}</th>`).join("")}<th style="${th};text-align:right">This period</th><th style="${th};text-align:right">Change</th></tr></thead><tbody>${all.map(r =>
      `<tr data-row="${escHtml(r.key)}" data-newgone="${r.steps.newgone}" style="${r.key === "total" ? "font-weight:600" : ""}"><td style="${td};white-space:nowrap" title="${escHtml(r.who)}">${escHtml(r.label)}${r.key !== "other" && r.key !== "total" ? goLink("/scope", { models: r.key }, `Open Scope on ${r.who}`) : ""}</td><td style="${td};text-align:right" data-prev="${r.c0}">${fmt$(r.c0)}</td>${keys.map(k => cell(r, k)).join("")}<td style="${td};text-align:right" data-curr="${r.c1}">${fmt$(r.c1)}</td><td style="${td};text-align:right;color:var(${r.c1 > r.c0 ? "--crit" : r.c1 < r.c0 ? "--good" : "--muted"})" data-change="${r.c1 - r.c0}">${sgn(r.c1 - r.c0)}</td></tr>`).join("")}</tbody></table>
      <details class="gen-expl"><summary>How to read this table</summary><p class="q"><b>Calls</b>: more or fewer calls. <b>Size</b>: bigger or smaller calls (tokens per call). <b>Mix</b>: the token types moved (more cache reads = cheaper per token). <b>Price per token</b>: the rate we apply moved (price-table updates, but also long-prompt tiers and peak hours; our own estimate, not an invoice). Bars are % of that model's previous cost, one scale for all rows; hover a cell for the $.${Math.abs(total.steps.newgone) > 1e-9 ? ` Models with no calls in one of the two periods are not split into the four columns (their net change: ${sgn(total.steps.newgone)}).` : ""}</p></details>`;
  }).catch(err => { host.innerHTML = `<div class="empty">Could not load the previous period (${escHtml(err.message)}).</div>`; });
}

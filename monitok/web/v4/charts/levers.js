"use strict";
// "Levers": what a 10% change would save at this period's rates, one bar per lever, sorted by $ saved.
// Computed per model, then summed (a mean rate is never applied to summed tokens). Rates of a model = cost part / token part
// (exact: peak hours and overrides included); a part with 0 tokens takes its rate from P.rates (token-weighted mean over the period).
// No rate at all for a needed part = that lever is 0 for the model and the hover lists the model.
const LV_STEP = 0.1;
let LV_MODEL = "";   // "" = all models

// P.rates -> Map model -> {in, out, read, write} in USD per token (weighted mean over the period)
function lvFallbackRates(t = P && P.rates) {
  const out = new Map();
  if (!t || !t.rows || !t.rows.length) return out;
  const ix = k => t.cols.indexOf(k), acc = new Map();
  for (const row of t.rows) {
    const w = Number(row[ix("weight")]) || 0, name = row[ix("model")];
    const e = acc.get(name) || { w: 0, in: 0, out: 0, read: 0, write: 0 };
    e.w += w; e.in += w * row[ix("rate_in")]; e.out += w * row[ix("rate_out")]; e.read += w * row[ix("rate_cache_read")]; e.write += w * row[ix("rate_cache_write")];
    acc.set(name, e);
  }
  for (const [name, e] of acc) if (e.w > 0) out.set(name, { in: e.in / e.w / 1e6, out: e.out / e.w / 1e6, read: e.read / e.w / 1e6, write: e.write / e.w / 1e6 });
  return out;
}

// one model -> {tokens, saved:{key->$}, missing:[lever keys with no rate]}
function lvModel(m, fb) {
  const tk = { in: Number(m.tokens_in || 0), out: Number(m.tokens_out || 0), read: Number(m.tokens_cache_read || 0) + Number(m.tokens_cache_hit || 0), write: Number(m.tokens_cache_write || 0) };
  const cost = { in: Number(m.cost_in || 0), out: Number(m.cost_out || 0), read: Number(m.cost_cache_read || 0), write: Number(m.cost_cache_write || 0) };
  const f = fb.get(m.name), rate = {};
  for (const k of ["in", "out", "read", "write"]) rate[k] = tk[k] > 0 ? cost[k] / tk[k] : f ? f[k] : null;
  const prompt = tk.in + tk.read + tk.write, missing = [], saved = {};
  saved.context = LV_STEP * (cost.in + cost.read + cost.write);   // every prompt token: a shorter prompt also writes less to the cache
  saved.output = LV_STEP * cost.out;
  if (tk.write > 0 && (rate.write == null || rate.read == null)) { saved.rebuilds = 0; missing.push("rebuilds"); }
  else saved.rebuilds = tk.write > 0 ? LV_STEP * tk.write * (rate.write - rate.read) : 0;
  // a cache-read rate of 0 = the model has no cache price (pricing default), not free cache: no saving claimed
  if (tk.in > 0 && (rate.in == null || !(rate.read > 0))) { saved.hits = 0; missing.push("hits"); }
  else saved.hits = tk.in > 0 ? LV_STEP * tk.in * (rate.in - rate.read) : 0;
  // reasoning tokens are part of the output tokens (OpenAI, DeepSeek); Anthropic folds thinking into output and reports none
  const reas = Math.min(Number(m.tokens_reasoning || 0), tk.out);
  saved.reasoning = reas > 0 && rate.out != null ? LV_STEP * reas * rate.out : 0;
  return { tokens: { ...tk, prompt, reasoning: reas }, saved, missing };
}

const LV_LEVERS = [
  { k: "context", label: "Shorter context", sub: "10% fewer prompt tokens per call", how: t => `10% fewer prompt tokens per call: saves 10% of the input + cache-read + cache-write cost (${fmtN(t.prompt)} tokens)` },
  { k: "output", label: "Less output", sub: "10% fewer output tokens", how: t => `10% fewer output tokens (${fmtN(t.out)} tokens)` },
  { k: "reasoning", label: "Less reasoning", sub: "10% fewer reasoning tokens", how: t => `10% fewer reasoning tokens (${fmtN(t.reasoning)}, part of the output), at the output rate. Anthropic reports no reasoning count, so it shows 0 there` },
  { k: "rebuilds", label: "Fewer cache rebuilds", sub: "10% of cache writes become cache reads", how: t => `10% of the cache-write tokens (${fmtN(t.write)}) become cache reads: saves write rate minus cache-read rate` },
  { k: "hits", label: "More cache hits", sub: "10% of uncached input served from cache", how: t => `10% of the uncached input tokens (${fmtN(t.in)}, ${t.prompt ? pct(t.in / t.prompt) : "–"} of the prompt) are served from cache instead: saves input rate minus cache-read rate. On Anthropic a first cache write (1.25x input) is not counted` },
];

function chartLevers(box) {
  const card = document.createElement("div"); card.className = "card"; card.id = "levers"; box.appendChild(card);
  const all = (P.models || []).filter(m => Number(m.api_calls || 0) > 0 || Number(m.cost || 0) > 0);
  const top = all.slice().sort((a, b) => (b.cost || 0) - (a.cost || 0)).slice(0, 10);
  if (LV_MODEL && !top.some(m => m.name === LV_MODEL)) LV_MODEL = "";
  const opts = [`<option value="">All models</option>`].concat(top.map(m => `<option value="${escHtml(m.name)}"${m.name === LV_MODEL ? " selected" : ""}>${escHtml(identityLabel(m.name))}</option>`)).join("");
  card.innerHTML = `<h3>Savings levers</h3><p class="q">What a 10% change would save at this period's rates. Hover a bar for the detail.</p><div class="td-pick"><label>Scope <select id="lvModel">${opts}</select></label></div><div class="lv-chart"></div>`;
  card.querySelector("#lvModel").addEventListener("change", ev => { LV_MODEL = ev.target.value; card.remove(); chartLevers(box); });
  const fb = lvFallbackRates(), scoped = LV_MODEL ? all.filter(m => m.name === LV_MODEL) : all;
  const tot = { in: 0, out: 0, read: 0, write: 0, prompt: 0, reasoning: 0 }, saved = { context: 0, output: 0, reasoning: 0, rebuilds: 0, hits: 0 }, missing = { rebuilds: [], hits: [] };
  let periodCost = 0;
  for (const m of scoped) {
    const r = lvModel(m, fb); periodCost += Number(m.cost || 0);
    for (const k in tot) tot[k] += r.tokens[k];
    for (const k in saved) saved[k] += r.saved[k];
    for (const k of r.missing) missing[k].push(identityLabel(m.name));
  }
  const host = card.querySelector(".lv-chart");
  if (!(periodCost > 0) && !sum(Object.values(saved), v => v)) { host.innerHTML = `<div class="empty">No cost in scope.</div>`; return; }
  const rows = LV_LEVERS.map(l => ({ ...l, v: saved[l.k] })).sort((a, b) => b.v - a.v);
  const W = Math.max(520, host.clientWidth || 760), padL = 230, padR = 140, rowH = 40, H = rows.length * rowH + 8, max = Math.max(...rows.map(r => r.v), 1e-12);
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Savings of a 10% change per lever", style: "display:block;width:100%" }, host);
  rows.forEach((r, i) => {
    const y = 4 + i * rowH, w = Math.max(r.v > 0 ? 2 : 0, (W - padL - padR) * r.v / max);
    const g = el("g", { "data-lever": r.k, "data-saved": r.v }, svg);
    el("text", { x: padL - 8, y: y + 15, "text-anchor": "end", style: "font-size:12px;fill:var(--ink2)" }, g).textContent = r.label;
    el("text", { x: padL - 8, y: y + 29, "text-anchor": "end", style: "font-size:10px;fill:var(--muted)" }, g).textContent = r.sub;
    el("rect", { x: padL, y: y + 9, width: w, height: 8, rx: 2, fill: css("--muted"), "fill-opacity": 0.45 }, g);   // quiet bar: the number carries the reading
    el("text", { x: padL + w + 8, y: y + 17, style: "font-size:12px;fill:var(--ink)" }, g).textContent = `${fmt$(r.v)} · ${periodCost > 0 ? pct(r.v / periodCost) : "–"}`;
    const hit = el("rect", { x: 0, y, width: W, height: rowH, fill: "transparent" }, g);
    hover(hit, () => `<b>${r.label}</b> · saves ${fmt$(r.v)}<br>${escHtml(r.how(tot))}` +
      (missing[r.k] && missing[r.k].length ? `<br><span style="color:var(--muted)">no cache rate for: ${escHtml(missing[r.k].join(", "))} (counted as 0)</span>` : ""));
  });
}

// Same levers, one row per model (top N by cost, default 8): the bars of a column start at the same x and share one scale.
function chartLeversTable(box) {
  const card = document.createElement("div"); card.className = "card"; card.id = "leversTable"; card.style.minWidth = "0"; card.style.overflowX = "auto"; box.appendChild(card);
  card.innerHTML = `<h3>Savings levers, per model<span class="topn" data-topn="levers-table" data-by="cost" data-default="8" data-choices="8,16"></span></h3>
    <p class="q">What each change would save: $ and % of that model's cost. Bars share one scale.</p>
    <details class="gen-expl"><summary>How these numbers are computed</summary><p class="q">Each lever is "10% of something", so a cell is at most 10%: 10% = that part is the whole bill. <b>Context</b> = 10% of the prompt cost (input + cache read + cache write). <b>Output</b> = 10% of the output cost. <b>Reasoning</b> = 10% of the reasoning tokens (a part of the output) x output rate. <b>Rebuilds</b> = 10% of write tokens x (write rate - cache-read rate). <b>Hits</b> = 10% of uncached input x (input rate - cache-read rate). Rates = cost / tokens of the model over the period.</p></details>
    <div class="lv-table-wrap"></div>`;
  const fb = lvFallbackRates(), models = (P.models || []).filter(m => Number(m.api_calls || 0) > 0).sort((a, b) => (b.cost || 0) - (a.cost || 0)).slice(0, topN("levers-table", 8));
  const rows = models.map(m => ({ m, r: lvModel(m, fb) }));
  const pctOf = (v, m) => Number(m.cost || 0) > 0 ? 100 * v / Number(m.cost) : 0;   // saving as a share of the model's own cost
  const max = Math.max(1e-12, ...rows.flatMap(x => LV_LEVERS.map(l => pctOf(x.r.saved[l.k], x.m))));
  const th = "text-align:left;color:var(--muted);font-weight:500;padding:4px 8px;border-bottom:1px solid var(--grid)", td = "padding:4px 8px;border-bottom:1px solid var(--grid);font-variant-numeric:tabular-nums";
  card.querySelector(".lv-table-wrap").innerHTML = `<table style="width:100%;border-collapse:collapse;font-size:12px"><thead><tr><th style="${th}">Model</th><th style="${th};text-align:right">Cost</th>${LV_LEVERS.map(l => `<th style="${th};width:16%" title="${escHtml(l.sub)}">${l.label}</th>`).join("")}</tr></thead><tbody>${rows.map(({ m, r }) =>
    `<tr data-model="${escHtml(m.name)}"><td style="${td};white-space:nowrap" title="${escHtml(identityLabel(m.name))}"><span style="color:${colorOf(m.name)}">■</span> ${escHtml(disp(m.name))}${goLink("/scope", { models: m.name }, `Open Scope on ${identityLabel(m.name)}`)}</td><td style="${td};text-align:right">${fmt$(m.cost)}</td>` +
    LV_LEVERS.map(l => { const v = r.saved[l.k], pc = pctOf(v, m), w = 100 * pc / max;
      const na = { reasoning: !(r.tokens.reasoning > 0) ? "no reasoning count reported (Anthropic folds thinking into output)" : "", rebuilds: !(r.tokens.write > 0) ? "no cache writes" : "", hits: !(r.tokens.in > 0) ? "no uncached input" : "" }[l.k];
      if (na) return `<td style="${td};color:var(--muted)" data-lever="${l.k}" data-saved="0" data-pct="0" title="${escHtml(na)}">–</td>`;
      return `<td style="${td}" data-lever="${l.k}" data-saved="${v}" data-pct="${pc}" title="${escHtml(l.how(r.tokens))}: saves ${fmt$(v)}${r.missing.includes(l.k) ? " (no rate: counted as 0)" : ""}"><div style="display:flex;align-items:center;gap:6px"><div style="height:6px;border-radius:2px;background:var(--muted);opacity:.45;width:${v > 0 ? Math.max(1, w * 0.7) : 0}%"></div><span>${pc.toFixed(1)}%</span><span style="color:var(--muted)">${v > 0 ? fmt$(v) : ""}</span></div></td>`; }).join("") + "</tr>").join("")}</tbody></table>`;
}

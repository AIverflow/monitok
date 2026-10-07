"use strict";
// Money: app x model heatmap. Calls include free and unpriced usage; cost keeps the spend view.
function chartAppModelHeatmap(box) {
  const previous = box.querySelector("[data-chart='app-model-heatmap']");
  const card = document.createElement("div");
  card.className = "card";
  card.dataset.chart = "app-model-heatmap";
  if (previous) previous.replaceWith(card);
  else box.appendChild(card);
  const readMeasure = () => {
    try { return sessionStorage.getItem("v4.money.appModelMeasure") === "calls" ? "calls" : "cost"; }
    catch (e) { return "cost"; }
  };
  const measure = readMeasure();
  card.innerHTML = `<h3>App × model ${measure}</h3><p class="q">Compare each app's calls or spend by provider and model.</p><label style="display:inline-flex;align-items:center;gap:6px;margin:0 0 8px;color:var(--muted);font-size:12px">Measure <select class="app-model-measure" aria-label="App by model measure" style="padding:3px 7px;border:1px solid var(--axis);border-radius:5px;background:var(--surface);color:var(--ink)"><option value="cost">Cost</option><option value="calls">Calls</option></select></label>`;
  const picker = card.querySelector(".app-model-measure"); picker.value = measure;
  picker.addEventListener("change", () => {
    try { sessionStorage.setItem("v4.money.appModelMeasure", picker.value); } catch (e) { /* storage can be disabled */ }
    chartAppModelHeatmap(box);
  });

  // request_matrix is already filtered by the server. Aggregate its api_key rows by the
  // exact provider/model pair so equal short names from different providers stay distinct.
  const keyFor = new Map((P.models || []).map(m => [m.provider + "\u0001" + m.name.replace(/^[A-Z]{2}-/, ""), m.name]));
  const cell = {}, appT = {}, modT = {};
  (P.request_matrix || []).forEach(r => {
    const value = measure === "calls" ? Number(r.requests || 0) : Number(r.cost || 0);
    if (!(value > 0)) return;
    const model = keyFor.get((r.provider || "unknown") + "\u0001" + (r.model || "unknown")) || r.model || "(none)";
    const app = r.app || "unknown", key = app + "\u0001" + model;
    cell[key] = (cell[key] || 0) + value;
    appT[app] = (appT[app] || 0) + value;
    modT[model] = (modT[model] || 0) + value;
  });
  // light: the deepest cell stays pale enough for dark figures (>= 7:1); dark keeps the full accent
  const maxMix = document.body.dataset.theme === "light" ? 60 : 100;
  const fmt = measure === "calls" ? fmtN : fmt$;
  const unit = measure === "calls" ? "calls" : "spend";
  const apps = Object.keys(appT).sort((a, b) => appT[b] - appT[a] || a.localeCompare(b));
  const ranked = Object.keys(modT).sort((a, b) => modT[b] - modT[a] || a.localeCompare(b));
  if (!apps.length) { card.insertAdjacentHTML("beforeend", `<div class="empty">No data in scope.</div>`); return; }
  const top = ranked.slice(0, 8), rest = ranked.slice(8), other = "\u0000other";
  const cols = rest.length ? [...top, other] : top;
  const colOf = model => model === other ? rest : [model];
  const cv = (app, model) => sum(colOf(model), x => cell[app + "\u0001" + x]);
  const colT = model => sum(colOf(model), x => modT[x]);
  const name = model => model === other ? "Other (" + rest.length + ")" : disp(model);
  const grand = sum(apps, app => appT[app]);
  const max = Math.max(0, ...apps.flatMap(app => cols.map(model => cv(app, model))));

  const aname = app => app.length > 12 ? app.slice(0, 11) + "…" : app;
  const L = Math.ceil(Math.max(...apps.map(app => aname(app).length), 5) * 5.8) + 14;
  const W = 600, R = 46, HEAD = 92, RH = 26, TOT = 24;
  const cw = (W - L - R) / cols.length, H = HEAD + apps.length * RH + TOT + 6;
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, width: "100%", role: "img", style: "height:auto;display:block" }, card);
  const txt = (s, a) => { const t = el("text", { "font-size": 10, fill: "var(--muted)", ...a }, svg); t.textContent = s; return t; };
  cols.forEach((model, j) => {
    const x = L + j * cw + cw / 2;
    const t = el("text", { transform: `translate(${x},${HEAD - 6}) rotate(-45)`, "text-anchor": "start", "font-size": 10, fill: "var(--ink)" }, svg);
    if (model !== other) {
      const c = el("rect", { x: x - 12, y: HEAD - 14, width: 5, height: 5, fill: colorOf(model), rx: 1 }, svg); c.setAttribute("transform", "translate(2,6)");
      const baseName = base(model), provider = providerFor(model);
      const modelLine = el("tspan", { x: 0, dy: 0 }, t); modelLine.textContent = baseName.length > 13 ? baseName.slice(0, 12) + "…" : baseName;
      if (provider) { const providerLine = el("tspan", { x: 0, dy: 11, fill: "var(--muted)", "font-size": 9 }, t); providerLine.textContent = provider; }
      t.setAttribute("aria-label", identityLabel(model));
      hover(t, `<b>${escHtml(identityLabel(model))}</b> · ${fmt(colT(model))} ${unit}`);
    } else t.textContent = name(model);
  });
  txt("Total", { x: W - R + 8, y: HEAD - 6, fill: "var(--ink)" });
  apps.forEach((app, i) => {
    const y = HEAD + i * RH;
    txt(aname(app), { x: L - 8, y: y + RH / 2 + 3, "text-anchor": "end", fill: "var(--ink)", class: "hmt" });
    cols.forEach((model, j) => {
      const value = cv(app, model), x = L + j * cw;
      const intensity = value > 0 && max > 0 ? Math.sqrt(value / max) : 0;
      // Keep every nonzero cell visible even when its value is tiny beside the maximum.
      const opacity = value > 0 ? 14 + (maxMix - 14) * intensity : 0;
      const r = el("rect", { x: x + 1, y: y + 1, width: cw - 2, height: RH - 2, rx: 3,
        style: value > 0 ? `fill:color-mix(in srgb, var(--accent) ${opacity.toFixed(0)}%, var(--surface))` : "fill:none;stroke:var(--grid)" }, svg);
      const identity = model === other ? "Other: " + rest.map(identityLabel).join(", ") : identityLabel(model);
      hover(r, `<b>${escHtml(app)}</b> → ${escHtml(identity)}<br>${fmt(value)} ${unit} · ${pct(appT[app] ? value / appT[app] : 0)} of app · ${pct(colT(model) ? value / colT(model) : 0)} of model`);
      if (value > 0 && cw >= 44) txt(fmt(value), { x: x + cw / 2, y: y + RH / 2 + 3, "text-anchor": "middle", fill: intensity > .5 ? "#fff" : "var(--ink)", class: "hmv" });
    });
    const total = txt(fmt(appT[app]), { x: W - R + 8, y: y + RH / 2 + 3, fill: "var(--ink)", class: "hmt", "aria-label": `${app} total: ${fmt(appT[app])} ${unit}` });
    hover(total, `<b>${escHtml(app)}</b> · ${fmt(appT[app])} ${unit} · ${pct(appT[app] / grand)} of total`);
  });
  const ty = HEAD + apps.length * RH + 16;
  el("line", { x1: L, x2: W - R + 50, y1: ty - 14, y2: ty - 14, stroke: "var(--axis)" }, svg);
  txt("Total", { x: L - 8, y: ty, "text-anchor": "end", fill: "var(--ink)", class: "hmt" });
  cols.forEach(model => {
    const total = txt(cw >= 44 ? fmt(colT(model)) : "", { x: L + cols.indexOf(model) * cw + cw / 2, y: ty, "text-anchor": "middle", fill: "var(--ink)", class: "hmt", "aria-label": `${model === other ? name(model) : identityLabel(model)} total: ${fmt(colT(model))} ${unit}` });
    hover(total, `<b>${escHtml(model === other ? name(model) : identityLabel(model))}</b> · ${fmt(colT(model))} ${unit}`);
  });
  txt(fmt(grand), { x: W - R + 8, y: ty, fill: "var(--ink)", class: "hmt", "font-weight": 600, "aria-label": `Grand total: ${fmt(grand)} ${unit}` });
  const legend = document.createElement("div"); legend.className = "q"; legend.style.cssText = "display:flex;align-items:center;gap:8px;margin:6px 0 0";
  legend.innerHTML = `<span>Shade = ${unit}</span><span aria-hidden="true" style="width:96px;height:9px;border-radius:5px;background:linear-gradient(90deg,var(--surface),color-mix(in srgb,var(--accent) ${maxMix}%,var(--surface)))"></span><span>0</span><span>${fmt(max)}</span><span>· ${ranked.length > 8 ? "Top 8 + Other" : "all models"}; total ${fmt(grand)}</span>`;
  card.appendChild(legend);
}
function el0(tag, cls, parent) { const e = document.createElement(tag); e.className = cls; parent.appendChild(e); return e; }

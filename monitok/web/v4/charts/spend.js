"use strict";
// Money chart "spend": two cards, which may go into two different rows.
// Card 1 = stacked columns by model (top 5 + Other). Card 2 = ranked bars by model (top 8 + Other).
// Buckets are shown in DASHBOARD_TZ. Helpers are prefixed sp to keep the shared page scope clean.

const SP_FMT = new Intl.DateTimeFormat("en-CA", { timeZone: DASHBOARD_TZ, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
const spCut = s => s.length > 22 ? s.slice(0, 21) + "…" : s;

function chartSpend(timeBox, modelBox) {
  const dimension = groupDims(S.moneyBy || "model");   // page Group by (GROUP_DIMS list)
  const bs = spBuckets(dimension), items = groupedDaily(dimension, MEAS.cost).entities.filter(m => m.total > 0)
    .sort((a, b) => b.total - a.total || a.key.localeCompare(b.key));
  spTimeCard(timeBox, bs, items.slice(0, 5), dimension);
  spModelCard(modelBox, items, dimension);
}

// "YYYY-MM-DD HH:MM" (UTC from API) -> local day and clock parts
function spLocal(ts) {
  const f = {}; SP_FMT.formatToParts(toDate(ts)).forEach(x => f[x.type] = x.value);
  return { day: `${f.year}-${f.month}-${f.day}`, hh: f.hour, mm: f.minute };
}

// Local wall-clock key of a bucket: "YYYY-MM-DD 00:00" (day), "YYYY-MM-DD HH:00" (hour), "YYYY-MM-DD HH:MM" (bucket).
function spWall(p, unit) {
  return unit === "day" ? `${p.day} 00:00` : unit === "hour" ? `${p.day} ${p.hh}:00` : `${p.day} ${p.hh}:${p.mm}`;
}
// Local wall clock "YYYY-MM-DD HH:MM" -> the same instant as "YYYY-MM-DD HH:MM" UTC (zoom windows are sent in UTC).
function spUtc(wall) {
  const [y, mo, d] = wall.slice(0, 10).split("-").map(Number), h = +wall.slice(11, 13), mi = +wall.slice(14, 16);
  const want = Date.UTC(y, mo - 1, d, h, mi);
  let t = want;
  for (let k = 0; k < 2; k++) { const p = spLocal(new Date(t).toISOString().slice(0, 16).replace("T", " ")); t -= Date.parse(`${p.day}T${p.hh}:${p.mm}:00Z`) - want; }
  return new Date(t).toISOString().slice(0, 16).replace("T", " ");
}

// Daily | Hourly switch of the time card. The click is remembered (SP_UNIT_KEY); without one: week/month = day, day = hour.
// h1/h3 have no switch (API buckets as they come). Hourly needs API buckets of 1 h or less (month data comes in 4 h steps).
const SP_UNIT_KEY = "v4.spendUnit";
function spHourlyOk() {
  const t = (P.daily || []).map(b => +toDate(b.ts));
  return t.slice(1).every((v, i) => v - t[i] <= 36e5);
}
function spUnit() {
  if (S.period === "h1" || S.period === "h3") return "bucket";
  let chosen = null;
  try { chosen = localStorage.getItem(SP_UNIT_KEY); } catch (e) { /* storage blocked: default */ }
  const unit = chosen === "day" || chosen === "hour" ? chosen : S.period === "day" ? "hour" : "day";
  return unit === "hour" && !spHourlyOk() ? "day" : unit;
}

// unit "day" -> one bar per local day; "hour" -> one per local hour; "bucket" -> API buckets as they come.
function spBuckets(dimension = "model", unit = spUnit()) {
  const dims = groupDims(dimension);
  const map = new Map();
  const rows = [];
  // every timeline bucket stays on the axis, filter or not (null key: no entity); then the cost rows
  for (const b of P.daily || []) rows.push({ ts: b.ts, key: null, cost: 0 });
  for (const [key, perTs] of seriesBy(r => groupOf(dims, r).key, r => r.cost)) for (const [ts, cost] of perTs) rows.push({ ts, key, cost });
  for (const row of rows) {
    const p = spLocal(row.ts);
    const k = unit === "day" ? p.day : unit === "hour" ? `${p.day} ${p.hh}:00` : `${p.day} ${p.hh}:${p.mm}`;
    if (!map.has(k)) {
      const full = unit === "day" ? p.day : unit === "hour" ? `${p.day} ${p.hh}:00` : `${p.day} ${p.hh}:${p.mm}`;
      // hourly bars over more than a day: the time alone is ambiguous, so the weekday goes with it
      const label = unit === "hour" && S.period !== "day" ? fmtDate(new Date(`${p.day}T${p.hh}:00:00Z`), { tz: "UTC", date: false, weekday: true, time: true }) : wallLabel(p, unit);
      map.set(k, { k, full, label, cost: 0, by: {}, ts: spUtc(spWall(p, unit)) });   // ts = UTC start of this local bucket (zoom)
    }
    const c = map.get(k); c.cost += row.cost;
    if (row.key != null) c.by[row.key] = (c.by[row.key] || 0) + row.cost;
  }
  return [...map.values()].sort((a, b) => a.k < b.k ? -1 : a.k > b.k ? 1 : 0);
}

function spCard(box, title, q) {
  const card = document.createElement("div"); card.className = "card";
  card.innerHTML = `<h3>${title}</h3><p class="q">${q}</p>`;
  box.appendChild(card); return card;
}
function spEmpty(card) { card.insertAdjacentHTML("beforeend", '<div class="empty">No data in scope.</div>'); }

const SP_MIN_H = 200;
// Block id of a grouping: the three old single names stay ("model" = provider × model), so saved layouts keep working.
const spBlockName = dims => isModelView(dims) ? "model" : dims.join("-");
function spTimeCard(box, bs, top, dimension) {
  const name = groupName(groupDims(dimension));
  const card = spCard(box, `Spend over time, by ${name}`, `Spend per time bucket, grouped by ${name}. Top 5 + Other.`);
  // fixed block id and title (blocks.js): read from the h3, they would take in the switch's button texts and lose the saved settings
  card.dataset.block = `spend-over-time-by-${spBlockName(groupDims(dimension))}`; card.dataset.blockTitle = `Spend over time, by ${name}`;
  const unit = spUnit();
  if (unit !== "bucket") {
    const hourly = spHourlyOk();
    const button = (u, text) => `<button type="button" data-u="${u}" class="${unit === u ? "on" : ""}" aria-pressed="${unit === u}"${u === "hour" && !hourly ? ' disabled title="No hourly data for this period" style="opacity:.4;cursor:default"' : ""}>${text}</button>`;
    skStyle();   // .bkseg = the title-line switch of "Where it goes" (sankey.js)
    card.querySelector("h3").insertAdjacentHTML("beforeend", `<span class="bkseg" id="spendSeg"><span class="seg" role="group" aria-label="Time step">${button("day", "Daily")}${button("hour", "Hourly")}</span></span>`);
    card.querySelectorAll("#spendSeg button").forEach(b => b.addEventListener("click", () => {
      try { localStorage.setItem(SP_UNIT_KEY, b.dataset.u); } catch (e) { /* storage blocked: nothing to keep */ }
      renderPage();
    }));
  }
  if (!bs.some(b => b.cost > 0)) return spEmpty(card);
  const t = P.totals || {}, unpriced = t.unpriced_calls || 0;
  card.insertAdjacentHTML("beforeend", `<p class="q" title="Reported = charge returned by the provider. Estimated = tokens x our rate. Not an invoice.">Reported ${fmt$(t.actual_cost || 0)} · Estimated ${fmt$(t.estimated_cost || 0)}${unpriced ? ` · ${fmtN(unpriced)} calls without a price` : ""}</p>`);
  const other = css("--other");
  card.insertAdjacentHTML("beforeend", `<div class="legend">${top.map(item => `<span style="--c:${item.color}">${escHtml(item.label)}</span>`).join("")}<span style="--c:${other}">Other</span></div>`);
  // as tall as "Where it goes" next to it
  fillPlot(card, SP_MIN_H, (host, H) => spDrawColumns(host, bs, top, dimension, other, H));
}

function spDrawColumns(host, bs, top, dimension, other, H) {
  const svg = el("svg", { width: "100%", height: H }, host);
  const W = svg.clientWidth, L = 48, B = 22, T = 8, ph = H - B - T;
  const max = Math.max(...bs.map(b => b.cost), 1e-9), sx = (W - L) / bs.length, bw = Math.min(24, sx * 0.7);
  const every = Math.ceil(bs.length / 10), surface = css("--surface");
  for (let i = 0; i <= 4; i++) {
    const y = T + ph - ph * i / 4;
    el("line", { x1: L, x2: W, y1: y, y2: y, stroke: i ? css("--grid") : css("--axis") }, svg);
    el("text", { x: L - 6, y: y + 4, "text-anchor": "end" }, svg).textContent = fmt$(max * i / 4);
  }
  bs.forEach((b, i) => {
    const x = L + i * sx + (sx - bw) / 2;
    const segs = top.map(item => ({ c: item.color, v: b.by[item.key] || 0, n: item.label, key: item.key, model: isModelView(dimension) ? item.key : null }));
    segs.push({ c: other, v: Math.max(0, b.cost - sum(segs, s => s.v)), n: "Other" });
    let y = T + ph;
    for (const s of segs) {
      const h = s.v / max * ph; if (h < 1) continue;
      el("rect", { x, y: y - h, width: bw, height: h, fill: s.c, stroke: surface, "stroke-width": bw > 6 ? 1 : 0 }, svg);   // thin (hourly) bars: no outline, it would eat them
      y -= h;
    }
    const hit = el("rect", { x: L + i * sx, y: T, width: sx, height: ph, fill: "transparent" }, svg);
    const rows = segs.filter(s => s.v > 0.005).sort((a, c) => c.v - a.v)
      .map(s => `<span style="color:${s.c}">■</span> ${escHtml(s.n)} ${fmt$(s.v)} · ${pct(s.v / b.cost)}`).join("<br>");
    hover(hit, `<b>${escHtml(b.full)}</b> · ${fmt$(b.cost)}<br>${rows}`);
    if (i % every === 0) el("text", { x: L + i * sx + sx / 2, y: H - 6, "text-anchor": "middle" }, svg).textContent = b.label;
  });
  // the columns have their own hover rects, so the whole svg is the drag target (events bubble up to it)
  const indexAt = ev => { const r = svg.getBoundingClientRect(), x = (ev.clientX - r.left) * (svg.clientWidth / r.width); return Math.max(0, Math.min(bs.length - 1, Math.floor((x - L) / sx))); };
  zoomBrush(svg, svg, bs, indexAt, i => L + i * sx, i => L + (i + 1) * sx, T, ph);   // drag = Custom window
}

function spModelCard(box, items, dimension) {
  const card = spCard(box, `Spend by ${groupName(dimension)}`, `Share of the period's spend by ${groupName(dimension)}. Top 8 + Other.`);
  card.dataset.block = `spend-by-${spBlockName(groupDims(dimension))}`; card.dataset.blockTitle = `Spend by ${groupName(dimension)}`;   // fixed id: saved layouts keep working
  if (!items.length) return spEmpty(card);
  const total = sum(items, m => m.total);
  const head = items.slice(0, 8).map(m => ({ full: m.label, label: m.label, model: isModelView(dimension) ? m.key : null, v: m.total, c: m.color }));
  const rest = sum(items.slice(8), m => m.total);
  if (rest > 0) head.push({ full: "Other", label: `Other (${items.length - 8})`, v: rest, c: css("--other") });
  const rh = 18, LW = 150;
  const svg = el("svg", { width: "100%", height: head.length * rh + 4 }, card);
  const W = svg.clientWidth, max = head[0].v;
  head.forEach((x, i) => {
    const y = i * rh + 2, w = Math.max(2, (W - LW - 90) * x.v / max);
    el("text", { x: 0, y: y + 14, class: "lab" }, svg).textContent = spCut(x.label);
    el("rect", { x: LW, y: y + 4, width: w, height: 12, rx: 3, fill: x.c }, svg);
    el("text", { x: LW + w + 6, y: y + 14, class: "val" }, svg).textContent = `${fmt$(x.v)} · ${pct(x.v / total)}`;
    const hit = el("rect", { x: 0, y, width: W, height: rh, fill: "transparent" }, svg);
    if (x.model) hit.setAttribute("data-m", x.model);
    hover(hit, `<b>${escHtml(x.full)}</b><br>${fmt$(x.v)} · ${pct(x.v / total)} of spend`, x.model);
  });
}

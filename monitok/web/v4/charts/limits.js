"use strict";
// Subscription limits. chartLimits (money page): percent used of each subscription window over time, one line per
// (provider, window), from P.limits = {cols, rows} and meta.limits_latest. No read in the window = no card at all.
// chartLimitAlerts (health page): the format monitor's rows (meta.limits_alert_rows). No read in the window and no alert = no card.
const LIMIT_NAMES = { Anthropic: "Claude", OpenAI: "Codex" };
// A source = one switch and one header line. Codex's 24 h window is only read on image calls: it is its own source.
const limitImages = (provider, win) => provider === "OpenAI" && win === "1440m";
const limitSource = (provider, win) => limitImages(provider, win) ? "Images" : LIMIT_NAMES[provider] || provider;
const limitWinLabel = (provider, win) => limitImages(provider, win) ? "24h" : win;
const limitName = (provider, win) => `${limitSource(provider, win)} ${limitWinLabel(provider, win)}`;
// Sources switched off, kept in this browser. Nothing stored yet = Images off.
const LIMIT_HIDDEN_KEY = "v4.limitsHidden";
let limitHidden = null;
function limitHiddenSet() {
  if (!limitHidden) {
    let stored = null;
    try { stored = JSON.parse(localStorage.getItem(LIMIT_HIDDEN_KEY) || "null"); } catch (e) { /* no storage: default */ }
    limitHidden = new Set(Array.isArray(stored) ? stored : ["Images"]);
  }
  return limitHidden;
}
function limitToggle(source) {
  const hidden = limitHiddenSet();
  if (!hidden.delete(source)) hidden.add(source);
  try { localStorage.setItem(LIMIT_HIDDEN_KEY, JSON.stringify([...hidden])); } catch (e) { /* storage blocked: this page only */ }
}
const LIMIT_UNIT_MS = { m: 60e3, h: 3600e3, d: 864e5 };
// length a window name states ("5h", "7d", "90m", "7d_x") in ms, else null
const limitLength = win => { const m = /^(\d+)([mhd])(_|$)/.exec(win); return m ? +m[1] * LIMIT_UNIT_MS[m[2]] : null; };
const limitDash = win => win === "5h" ? null : win === "7d" ? "7 4" : "2 3";
const limitPct = v => +v.toFixed(1) + " %";
// A reset time recomputed by the provider may move by a few seconds; a real reset moves it much further.
const LIMIT_RESET_JITTER_S = 60;   // == config.LIMITS_RESET_JITTER_S (the server thins reads by the same periods)
const samePeriod = (a, b) => a === b || (a != null && b != null && Math.abs(a - b) <= LIMIT_RESET_JITTER_S);

// "2 d 4 h" | "2 h 14 min" | "6 min" | "< 1 min"
function limitSpan(ms) {
  const mins = Math.floor(ms / 60e3), d = Math.floor(mins / 1440), h = Math.floor(mins % 1440 / 60), m = mins % 60;
  return d ? `${d} d ${h} h` : h ? `${h} h ${m} min` : m ? `${m} min` : "< 1 min";
}
// Does the read (ts, resets_at) still describe the period running at `at` (ms)? Without a reset time, a read lasts one window length.
function limitStale(win, ts, resetsAt, at) {
  if (resetsAt != null) return resetsAt * 1000 <= at;
  const len = limitLength(win);
  return len != null && at - toDate(ts).getTime() >= len;
}
// One window of a header line: {text, title}. An ended period never shows its percent: it is not the current one.
function limitPart(l, now = Date.now()) {
  const reset = l.resets_at != null ? fmtDate(new Date(l.resets_at * 1000), { time: true }) : null;
  const win = limitWinLabel(l.provider, l.window);
  if (l.expired || limitStale(l.window, l.ts, l.resets_at, now))
    return { text: `${win} ${reset ? "reset" : "period over"}, not read since`, title: reset ? `Reset on ${reset}` : "" };
  const left = reset ? `, resets in ${limitSpan(l.resets_at * 1000 - now)}` : "";
  return { text: `${win} ${limitPct(l.used_pct)}${left}`, title: reset ? `Resets on ${reset}` : "" };
}
const limitSwatch = (provider, win) => `<svg width="16" height="8" aria-hidden="true"><line x1="0" x2="16" y1="4" y2="4" stroke="${escHtml(providerColor(provider))}" stroke-width="2"${limitDash(win) ? ` stroke-dasharray="${limitDash(win)}"` : ""}/></svg>`;
// One header line per source, also the chart's legend: name, every window with its line style, then one read age
// (the oldest of the windows', so that no value looks fresher than it is).
function limitLineHtml(provider, reads, now = Date.now()) {
  const age = now - Math.min(...reads.map(l => toDate(l.ts).getTime()));
  const parts = reads.map(l => { const p = limitPart(l, now);
    return `<span class="limit-win"${p.title ? ` title="${escHtml(p.title)}"` : ""}>${limitSwatch(provider, l.window)} ${escHtml(p.text)}</span>`; });
  return `<div class="limit-line"><span class="limit-who">${escHtml(limitSource(provider, reads[0].window))}</span> ${parts.join(" ")} <span class="limit-read">· read ${age < 60e3 ? "just now" : limitSpan(age) + " ago"}</span></div>`;
}

// Week line on the chart: how much of each source's 7-day window is over, up to now. A week ends at the reset time the provider
// reports (limits are per account, so the weekday and hour differ between sources and between users): [resets_at - 7 d, resets_at).
const LIMIT_WEEK_MS = 7 * 864e5;
const limitIsWeek = win => limitLength(win) === LIMIT_WEEK_MS;
// Weeks of one series, oldest first: one per reset period of its reads (points, ts order), plus the newest read `latest`
// (meta.limits_latest). Reads without a reset time give none.
function limitWeeks(points, latest) {
  const ends = [];
  const add = r => {
    if (r == null) return;
    if (ends.length && samePeriod(ends[ends.length - 1], r)) ends[ends.length - 1] = r; else ends.push(r);
  };
  points.forEach(p => add(p.resets_at));
  if (latest) add(latest.resets_at);
  return ends.map(e => ({ start: e * 1000 - LIMIT_WEEK_MS, end: e * 1000 }));
}
// Percent of the week running at the instant t (ms), null outside every week.
function limitWeekPct(weeks, t) {
  const w = weeks.find(x => x.start <= t && t < x.end);
  return w ? (t - w.start) / LIMIT_WEEK_MS * 100 : null;
}

let limitTimer = null;   // keeps the countdown moving between two data refreshes

function chartLimits(box) {
  clearInterval(limitTimer);
  const table = P && P.limits;
  if (!table || !table.rows.length) return;
  const rows = table.rows.map(row => { const r = {}; table.cols.forEach((c, i) => r[c] = row[i]); r.t = toDate(r.ts).getTime(); return r; });
  const bySeries = new Map();
  for (const r of rows) {
    const key = JSON.stringify([r.provider, r.window]);
    if (!bySeries.has(key)) bySeries.set(key, { provider: r.provider, window: r.window, points: [] });
    bySeries.get(key).points.push(r);
  }
  const series = [...bySeries.values()].sort((a, b) => a.provider.localeCompare(b.provider)
    || (limitLength(a.window) || Infinity) - (limitLength(b.window) || Infinity) || a.window.localeCompare(b.window));
  const latest = (LAST_META && LAST_META.limits_latest) || [];

  const card = document.createElement("div");
  card.className = "card";
  card.id = "limitsCard";
  card.dataset.block = "subscription-limits"; card.dataset.blockTitle = "Subscription limits";
  const rank = name => (i => i < 0 ? 9 : i)(["Claude", "Codex", "Images"].indexOf(name));
  const sources = [...new Set(series.map(s => limitSource(s.provider, s.window)))].sort((a, b) => rank(a) - rank(b));
  const shown = () => series.filter(s => !limitHiddenSet().has(limitSource(s.provider, s.window)));
  skStyle();
  card.innerHTML = `<h3>Subscription limits<span class="bkseg" id="limitSeg"><span class="seg" role="group" aria-label="Sources shown">${sources.map(name => `<button type="button" data-src="${escHtml(name)}">${escHtml(name)}</button>`).join("")}</span></span></h3>
    <p class="q" title="Percent used of each window, as read from the provider's responses. No line crosses a reset. Limits are per account: app and model filters do not apply.">Percent used per window · axis ticks mark resets · provider filter only</p>
    <div class="limit-lines"></div>`;
  box.appendChild(card);

  const lines = card.querySelector(".limit-lines");
  const drawLines = () => {
    lines.innerHTML = sources.map(source => {
      const reads = shown().filter(s => limitSource(s.provider, s.window) === source)
        .map(s => latest.find(x => x.provider === s.provider && x.window === s.window)).filter(Boolean);
      return reads.length ? limitLineHtml(reads[0].provider, reads) : "";
    }).join("");
  };
  drawLines();
  limitTimer = setInterval(() => lines.isConnected ? drawLines() : clearInterval(limitTimer), 15000);

  // down to the bottom of the card: as tall as Burn-up next to it
  const redrawChart = fillPlot(card, 140, (host, H) => drawLimits(el("svg", { width: "100%", height: H, class: "limit-chart" }, host), shown(), H));

  const buttons = card.querySelectorAll("#limitSeg button");
  const markButtons = () => buttons.forEach(b => { const on = !limitHiddenSet().has(b.dataset.src); b.classList.toggle("on", on); b.setAttribute("aria-pressed", on); });
  markButtons();
  buttons.forEach(b => b.addEventListener("click", () => { limitToggle(b.dataset.src); markButtons(); drawLines(); redrawChart(true); }));
}

function drawLimits(svg, series, H) {
  const W = svg.clientWidth || 600, L = 40, R = 6, top = 6, Bm = 22, ph = H - Bm - top;
  // the x axis spans the window shown by the page; h1 / h3 are rolling and carry no window bounds
  const meta = LAST_META || {};
  const spans = { h1: 3600e3, h3: 3 * 3600e3, day: 864e5, week: 7 * 864e5, month: 30 * 864e5 };
  const all = series.flatMap(s => [s.points[0].t, s.points[s.points.length - 1].t]);
  const end = meta.window_end ? Date.parse(meta.window_end) : Math.max(Date.now(), ...all);
  const t0 = Math.min(meta.window_start ? Date.parse(meta.window_start) : end - (spans[S.period] || 864e5), ...all);
  const t1 = Math.max(end, t0 + 60e3);
  const x = t => L + (t - t0) / (t1 - t0) * (W - L - R), y = v => top + ph - Math.max(0, Math.min(100, v)) / 100 * ph;
  const grid = css("--grid"), axis = css("--axis"), surface = css("--surface");
  [0, 50, 100].forEach(v => {
    el("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), stroke: v ? grid : axis }, svg);
    el("text", { x: L - 6, y: y(v) + 4, "text-anchor": "end" }, svg).textContent = v + " %";
  });
  const labels = Math.max(2, Math.min(8, Math.floor((W - L - R) / 120)));
  const round = t1 - t0 > 6 * 3600e3 ? 3600e3 : 5 * 60e3;   // labels on whole hours / 5 minutes
  for (let i = 0; i < labels; i++) {
    const t = Math.round((t0 + (i + .5) / labels * (t1 - t0)) / round) * round;
    el("text", { x: x(t), y: H - 5, "text-anchor": "middle" }, svg).textContent = tlab(new Date(t).toISOString().slice(0, 19).replace("T", " "));
  }

  // one thin line over a faint tint per source with a 7-day window, in the source's colour, one run per week (not in the legend; its value is in the hover)
  const now = Date.now(), until = Math.min(t1, now), latest = (meta.limits_latest) || [];
  const weekly = series.filter(s => limitIsWeek(s.window)).map(s => ({ s, source: limitSource(s.provider, s.window), color: providerColor(s.provider),
    weeks: limitWeeks(s.points, latest.find(l => l.provider === s.provider && l.window === s.window)) }));
  for (const { source, color, weeks } of weekly) {
    for (const { start, end } of weeks) {
      const from = Math.max(start, t0), to = Math.min(end, until);
      if (from >= to) continue;
      const share = t => (t - start) / (end - start) * 100;
      el("path", { d: `M${x(from)},${y(share(from))} L${x(to)},${y(share(to))} L${x(to)},${y(0)} L${x(from)},${y(0)} Z`, fill: color, "fill-opacity": .05, class: "limit-week-area", "data-week": source }, svg);
      el("line", { x1: x(from), y1: y(share(from)), x2: x(to), y2: y(share(to)), stroke: color, "stroke-opacity": .7, "stroke-width": 1, class: "limit-week", "data-week": source }, svg);
    }
  }

  for (const s of series) {
    const color = providerColor(s.provider), name = limitName(s.provider, s.window);
    const g = el("g", { "data-limit": name }, svg);
    // one run per reset period: consecutive reads with the same reset time
    const runs = [];
    for (const p of s.points) {
      const run = runs[runs.length - 1];
      if (run && samePeriod(run[run.length - 1].resets_at, p.resets_at)) run.push(p); else runs.push([p]);
    }
    runs.forEach((run, i) => {
      if (run.length > 1) {
        // the inside of a flat stretch adds nothing to the drawing
        const kept = run.filter((p, j) => !(j && j < run.length - 1 && run[j - 1].used_pct === p.used_pct && run[j + 1].used_pct === p.used_pct));
        el("path", { d: "M" + kept.map(p => x(p.t) + "," + y(p.used_pct)).join(" L"), fill: "none", stroke: color, "stroke-width": 2,
          "stroke-dasharray": limitDash(s.window), "stroke-linejoin": "round", class: "limit-run" }, g);
      } else el("circle", { cx: x(run[0].t), cy: y(run[0].used_pct), r: 2, fill: color, class: "limit-run" }, g);
      if (!i) return;
      // the reset happened at the old period's reset time, somewhere between the two reads
      const before = runs[i - 1][runs[i - 1].length - 1], after = run[0];
      const at = before.resets_at == null ? after.t : Math.max(before.t, Math.min(after.t, before.resets_at * 1000));
      const tick = el("line", { x1: x(at), x2: x(at), y1: top + ph + 4, y2: top + ph - 12, stroke: color, "stroke-width": 2, class: "limit-reset" }, g);
      el("title", {}, tick).textContent = `${name}: reset ${fmtDate(new Date(at), { time: true })}`;
    });
    const last = s.points[s.points.length - 1];
    el("circle", { cx: x(last.t), cy: y(last.used_pct), r: 3.5, fill: color, stroke: surface, "stroke-width": 1.5 }, g);
  }

  // hover: the value of every line at the mouse time; nothing before its first read or after its period ended
  let at = t0;
  const mouseTime = ev => { const r = svg.getBoundingClientRect(); return t0 + Math.max(0, Math.min(1, ((ev.clientX - r.left) * (W / (r.width || W)) - L) / (W - L - R))) * (t1 - t0); };
  const valueAt = s => {
    let lo = 0, hi = s.points.length;
    while (lo < hi) { const mid = (lo + hi) >> 1; s.points[mid].t <= at ? lo = mid + 1 : hi = mid; }
    const p = lo ? s.points[lo - 1] : null;
    return p && !limitStale(s.window, p.ts, p.resets_at, at) ? `${limitPct(p.used_pct)} (read ${fmtDate(new Date(p.t), { time: true })})` : "–";
  };
  const hit = el("rect", { x: L, y: top, width: Math.max(0, W - L - R), height: ph, fill: "transparent", class: "limit-hit" }, svg);
  hit.addEventListener("mousemove", ev => { at = mouseTime(ev); });
  const weekAt = () => at > now ? "" : weekly.map(({ source, color, weeks }) => ({ source, color, pct: limitWeekPct(weeks, at) })).filter(w => w.pct != null)
    .map(w => `<br><span style="color:${escHtml(w.color)}">■</span> <span style="color:var(--muted)">${escHtml(w.source)} week elapsed</span> ${limitPct(w.pct)}`).join("");
  hover(hit, () => `<b>${fmtDate(new Date(at), { time: true })}</b><br>` + series.map(s =>
    `<span style="color:${escHtml(providerColor(s.provider))}">■</span> <span style="color:var(--muted)">${escHtml(limitName(s.provider, s.window))}</span> ${escHtml(valueAt(s))}`).join("<br>") + weekAt());
  const buckets = (P && P.daily) || [];
  const bt = buckets.map(b => Date.parse(bucketIso(b.ts)));
  const indexAt = ev => { const t = mouseTime(ev); let i = 0; while (i < bt.length - 1 && bt[i + 1] <= t) i++; return i; };
  const edge = t => x(Math.max(t0, Math.min(t1, t)));
  zoomBrush(svg, hit, buckets, indexAt, i => edge(bt[i]), i => edge(i + 1 < bt.length ? bt[i + 1] : t1), top, ph);   // drag = Custom window
}

function chartLimitAlerts(box) {
  const rows = (LAST_META && LAST_META.limits_alert_rows) || [];
  if (!rows.length && !(LAST_META && LAST_META.limits_latest)) return;
  const card = document.createElement("div");
  card.className = "card";
  card.id = "limitAlertsCard";
  card.style.marginTop = "12px";
  card.innerHTML = `<h3>Subscription limit alerts</h3>
    <p class="q">Signs that a provider changed how it reports subscription limits. All traffic, whatever the period and filters.</p>`;
  box.appendChild(card);
  if (!rows.length) { card.insertAdjacentHTML("beforeend", `<p class="q">No alert.</p>`); return; }
  const when = ts => fmtDate(toDate(ts), { time: true });
  const day = d => fmtDate(new Date(d + "T00:00:00Z"), { tz: "UTC" });
  const text = r => r.kind === "silent"
    ? [limitName(r.provider, r.window), `No limit read since ${when(r.last_read_ts)}, while chat calls went on (last one ${when(r.last_chat_ts)}).`]
    : [r.host, `Name not read: ${r.name} (${fmtN(r.count)} times on ${r.days.map(day).join(", ")}, UTC days).`];
  card.insertAdjacentHTML("beforeend", rows.map(r => { const [who, what] = text(r);
    return `<div class="limit-alert" style="padding:5px 0;border-top:1px solid var(--grid);font-size:13px;overflow-wrap:anywhere"><span style="color:var(--warn)">▲</span> <b>${escHtml(who)}</b> &middot; <span style="color:var(--ink2)">${escHtml(what)}</span></div>`; }).join(""));
}

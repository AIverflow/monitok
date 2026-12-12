"use strict";
// v4 per-block settings (needs app.css; load after filters.js). Hidden blocks collapse to a thin bar, never vanish silently.
// State: ONE localStorage key `v4.hiddenBlocks` = {"<page>:<block id>": true}, hidden blocks only; absent = visible, so a fresh browser shows everything.
// Blocks (found by a MutationObserver on #main, because charts re-create their cards on every render):
//   - any `.card` with a direct <h3> child (not .kpi / .empty / inside a donut grid): id = slug of the title before " - "
//   - any element with data-block="<id>" (optional data-block-title, data-block-noun):
//       .sec            -> the heading plus the siblings after it up to the next .sec
//       other element   -> the element itself, with a small control row above it
// Every block carries a gear button that opens a small settings dialog (see openDialog). Changes show live on the page, are written only on
// Save, and Cancel / Esc / the backdrop restore the previous state. A hidden block keeps a thin bar with "show" and the gear.
// Hidden content keeps its width (out of flow, visibility:hidden) so charts still measure correctly. A hidden card in a 2-column row
// makes bar and neighbour full width (blocks.css); toggling a card redraws the page so charts match their new width.
// Layout (second storage key `v4.layout` = {"<page>": {order: [section ids], swap: [row ids], full: [card ids]}}): the dialog can move a whole
// section (a .sec heading plus what follows it up to the next .sec) up or down, swap the two cards of a .two row (CSS order, no DOM move) and
// make a card of a .two row take the full row. Unknown ids are ignored; a section missing from `order` keeps its default place.
// Other scripts hook in through window.BLK: `extras` (functions that return extra dialog rows), `resetBlock` / `resetPage` hooks, `openLayouts`.
(() => {
  const KEY = "v4.hiddenBlocks";
  const PAGE = /money/.test(location.pathname) ? "money" : /health/.test(location.pathname) ? "health" : "scope";
  const read = () => { try { const m = JSON.parse(localStorage.getItem(KEY) || "{}"); return m && typeof m === "object" && !Array.isArray(m) ? m : {}; } catch (e) { return {}; } };
  const state = read();   // in-memory copy: the buttons keep working when localStorage is blocked
  const save = () => { try { Object.keys(state).length ? localStorage.setItem(KEY, JSON.stringify(state)) : localStorage.removeItem(KEY); } catch (e) { /* private mode: session only */ } };
  const slug = t => t.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
  const shortTitle = t => t.split(/\s+[\u2014\u2013-]\s+|:\s/)[0].trim();
  const key = el => PAGE + ":" + el.dataset.blk;
  const BLK = window.BLK = { page: PAGE, extras: [], resetBlock: [], resetPage: [], openLayouts: null };
  const redraw = () => { if (typeof renderPage === "function" && typeof P !== "undefined" && P) requestAnimationFrame(() => renderPage()); };
  const allBlocks = () => [...document.querySelectorAll("#main [data-blk]")].filter(e => e.blkCtl);
  const titleOf = el => el.dataset.blockTitle || el.blkTitle || shortTitle([...el.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join(" ")) || el.dataset.blk;
  BLK.blocks = () => allBlocks().map(e => ({ id: e.dataset.blk, key: key(e), title: titleOf(e), hidden: !!state[key(e)], el: e }));

  function members(sec) {   // siblings after a .sec heading, up to the next one
    const out = []; for (let n = sec.nextElementSibling; n && !n.classList.contains("sec"); n = n.nextElementSibling) out.push(n); return out;
  }
  function apply(el) {
    const off = !!state[key(el)], ctl = el.blkCtl, btn = ctl.querySelector(".blk-btn"), gear = ctl.querySelector(".blk-gear"), noun = el.dataset.blockNoun ? " " + el.dataset.blockNoun : "";
    const title = titleOf(el);
    btn.hidden = !off; btn.textContent = "show" + noun; btn.setAttribute("aria-expanded", off ? "false" : "true");
    btn.title = "Show this block (remembered in this browser)";
    gear.setAttribute("aria-label", "Settings: " + title);
    ctl.querySelector(".blk-name").textContent = off ? (el.classList.contains("sec") ? "(hidden)" : title + " (hidden)") : "";
    ctl.classList.toggle("blk-is-off", off);
    if (el.classList.contains("sec")) { el.classList.toggle("blk-off", off); members(el).forEach(m => { m.classList.toggle("blk-gone", off); m.dataset.blkMember = "1"; }); }
    else if (el.classList.contains("card")) el.classList.toggle("blk-off", off);
    else el.classList.toggle("blk-gone", off);
  }
  function makeCtl(el, row) {
    const c = document.createElement("div"); c.className = "blk-ctl" + (row ? " blk-row" : "");
    c.innerHTML = '<em class="blk-name"></em><button type="button" class="blk-btn" hidden></button><button type="button" class="blk-gear" title="Block settings">\u2699</button>'; c.blkOwner = el; el.blkCtl = c; return c;
  }
  function decorate() {
    const main = document.getElementById("main"); if (!main) return;
    const used = new Set([...document.querySelectorAll("[data-blk]")].map(e => e.dataset.blk));
    const fresh = el => !(el.blkCtl && el.blkCtl.isConnected);
    main.querySelectorAll("[data-block]").forEach(el => {
      if (!fresh(el)) return;
      el.dataset.blk = el.dataset.block;
      if (el.classList.contains("sec") || el.classList.contains("card")) el.prepend(makeCtl(el, false));
      else el.before(makeCtl(el, true));   // plain container (KPI row): its own control row, container collapses
      apply(el);
    });
    main.querySelectorAll(".card").forEach(el => {
      if (el.hasAttribute("data-block") || el.classList.contains("kpi") || el.classList.contains("empty") || el.closest(".donuts, [data-blk-member]") || !fresh(el)) return;
      const h = [...el.children].find(c => c.tagName === "H3"); if (!h) return;
      const hc = h.cloneNode(true); hc.querySelectorAll(".topn").forEach(n => n.remove());   // the Top N selector is not part of the title
      const title = shortTitle(hc.textContent); let id = slug(title); if (!id) return;
      for (let i = 2; used.has(id); i++) id = slug(title) + "-" + i;
      used.add(id); el.dataset.blk = id; el.blkTitle = title; el.prepend(makeCtl(el, false)); apply(el);
    });
    applyLayout(); updateReset();
    if (pendingFocus && (!document.activeElement || document.activeElement === document.body)) {
      const e = allBlocks().find(b => key(b) === pendingFocus), g = e && e.blkCtl.querySelector(".blk-gear"); if (g) g.focus();
    }
  }
  const hiddenHere = () => Object.keys(state).filter(k => k.startsWith(PAGE + ":"));
  function updateReset() { const b = document.getElementById("blkReset"); if (b) b.hidden = !hiddenHere().length; }
  const applyAll = () => { allBlocks().forEach(apply); applyLayout(); updateReset(); };
  const byKey = k => allBlocks().find(e => key(e) === k);

  // ---------- layout (order of sections, swapped rows, full-width cards) ----------
  const LKEY = "v4.layout";
  const strs = a => Array.isArray(a) ? a.filter(x => typeof x === "string") : [];
  const readLayouts = () => { try { const m = JSON.parse(localStorage.getItem(LKEY) || "{}"); return m && typeof m === "object" && !Array.isArray(m) ? m : {}; } catch (e) { return {}; } };
  const readLayout = () => { const m = readLayouts()[PAGE] || {}; return { order: strs(m.order), swap: strs(m.swap), full: strs(m.full) }; };
  let layout = readLayout();   // in-memory copy, like `state`
  const layoutEmpty = l => !l.order.length && !l.swap.length && !l.full.length;
  const saveLayout = () => {
    try { const all = readLayouts(); layoutEmpty(layout) ? delete all[PAGE] : all[PAGE] = { order: layout.order, swap: layout.swap, full: layout.full };
      Object.keys(all).length ? localStorage.setItem(LKEY, JSON.stringify(all)) : localStorage.removeItem(LKEY); } catch (e) { /* private mode: session only */ }
  };
  const clone = l => JSON.parse(JSON.stringify(l));
  const textOf = el => [...el.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join(" ");
  const secId = sec => sec.dataset.block || slug(shortTitle(textOf(sec))) || "section";
  const narrow = () => matchMedia("(max-width:900px)").matches;
  const defaults = new Map();   // container -> section ids in their original page order (captured before the first move)
  const containers = () => [...new Set([...document.querySelectorAll("#main .sec")].map(s => s.parentElement))];
  function sectionsIn(c) {      // [{id, sec, nodes}] in current DOM order; nodes before the first .sec (the KPI row) are not a section
    const out = [];
    for (const n of c.children) { if (n.classList.contains("sec")) out.push({ id: secId(n), sec: n, nodes: [n] }); else if (out.length) out[out.length - 1].nodes.push(n); }
    return out;
  }
  function resolveOrder(def, saved) {   // saved ids that still exist, then the others at their default place
    const res = []; saved.forEach(id => { if (def.includes(id) && !res.includes(id)) res.push(id); });
    def.forEach((id, i) => { if (!res.includes(id)) res.splice(Math.min(i, res.length), 0, id); });
    return res;
  }
  function effective(c) {
    const secs = sectionsIn(c); if (!defaults.has(c)) defaults.set(c, secs.map(x => x.id));
    return resolveOrder(defaults.get(c), layout.order);
  }
  const rowCards = row => [...row.children].filter(c => c.dataset && c.dataset.blk);
  const rowId = cards => cards.map(c => c.dataset.blk).join("+");
  function applyLayout() {
    containers().forEach(c => {
      const secs = sectionsIn(c); if (secs.length < 2) { effective(c); return; }
      const want = effective(c); if (want.every((id, i) => id === secs[i].id)) return;
      const byId = new Map(secs.map(x => [x.id, x]));
      want.forEach(id => byId.get(id).nodes.forEach(n => c.appendChild(n)));
    });
    document.querySelectorAll("#main .two").forEach(row => {
      const cards = rowCards(row), ok = cards.length === 2 && row.children.length === 2;
      row.toggleAttribute("data-blk-swap", ok && layout.swap.includes(rowId(cards)));
      row.toggleAttribute("data-blk-full", ok && cards.some(c => layout.full.includes(c.dataset.blk)));
    });
  }
  function sectionOf(el) {   // the section a block belongs to: {id, c} or null (the KPI row sits above the first section)
    if (el.classList.contains("sec")) return { id: secId(el), c: el.parentElement };
    let n = el;
    while (n && n.parentElement && !n.parentElement.querySelector(":scope > .sec")) n = n.parentElement;
    for (let p = n && n.previousElementSibling; p; p = p.previousElementSibling) if (p.classList.contains("sec")) return { id: secId(p), c: p.parentElement };
    return null;
  }
  function layoutInfo(el) {
    const s = sectionOf(el), order = s ? effective(s.c) : [];
    const row = el.classList.contains("card") && el.parentElement.classList.contains("two") ? el.parentElement : null, cards = row ? rowCards(row) : [];
    const pair = row && cards.length === 2 && row.children.length === 2 ? { id: rowId(cards), idx: cards.indexOf(el), cards } : null;
    if (pair) pair.right = (pair.idx === 1) !== layout.swap.includes(pair.id);   // where this card is drawn now
    return { s, order, i: s ? order.indexOf(s.id) : -1, pair, full: !!pair && pair.cards.some(c => layout.full.includes(c.dataset.blk)) };
  }
  function layoutMove(el, what) {
    const L = layoutInfo(el);
    if (what === "up" || what === "down") {
      const j = L.i + (what === "up" ? -1 : 1); if (!L.s || j < 0 || j >= L.order.length) return false;
      const o = L.order.slice(); [o[L.i], o[j]] = [o[j], o[L.i]];
      const rest = containers().filter(c => c !== L.s.c).flatMap(effective);
      layout.order = rest.concat(o);
    } else if (what === "left" || what === "right") {
      if (!L.pair || narrow() || L.pair.right === (what === "right")) return false;
      const k = layout.swap.indexOf(L.pair.id); k < 0 ? layout.swap.push(L.pair.id) : layout.swap.splice(k, 1);
    } else if (what === "w1" || what === "w2") {
      if (!L.pair || narrow()) return false;
      layout.full = layout.full.filter(id => !L.pair.cards.some(c => c.dataset.blk === id));
      if (what === "w2") layout.full.push(el.dataset.blk);
    }
    applyLayout(); return true;
  }
  function layoutResetBlock(el) {   // back to the original place, order inside its row and width
    const L = layoutInfo(el);
    if (L.s) layout.order = layout.order.filter(id => id !== L.s.id);
    if (L.pair) { layout.swap = layout.swap.filter(id => id !== L.pair.id); layout.full = layout.full.filter(id => !L.pair.cards.some(c => c.dataset.blk === id)); }
    applyLayout();
  }

  // ---------- settings dialog ----------
  let pendingFocus = null;
  let dlg = null;   // { box, scrim, target (block key), snapshot, opener, dirty }
  function clearStored(name, prefix) {   // drop this page's entries from another v4 key (layout / Top N), leave other pages alone
    try { const m = JSON.parse(localStorage.getItem(name) || "{}"); if (!m || typeof m !== "object" || Array.isArray(m)) return;
      Object.keys(m).filter(k => k.startsWith(prefix)).forEach(k => delete m[k]);
      Object.keys(m).length ? localStorage.setItem(name, JSON.stringify(m)) : localStorage.removeItem(name); } catch (e) { /* storage blocked */ }
  }
  function resetBlock(k) {
    delete state[k]; save(); const el = byKey(k); if (el) { layoutResetBlock(el); saveLayout(); }
    BLK.resetBlock.forEach(f => f(k)); applyAll(); redraw();
  }
  function resetPage() {
    hiddenHere().forEach(k => delete state[k]); save();
    layout = { order: [], swap: [], full: [] }; saveLayout();
    if (typeof topNResetPage === "function") topNResetPage(PAGE); else clearStored("v4.topN", PAGE + ":");
    BLK.resetPage.forEach(f => f(PAGE)); applyAll(); redraw();
  }
  const FOCUSABLE = 'button:not([disabled]):not([hidden]), [href], input, select, [tabindex]:not([tabindex="-1"])';
  function closeDialog(restore) {
    if (!dlg) return;
    if (restore && dlg.dirty) { Object.keys(state).forEach(k => delete state[k]); Object.assign(state, dlg.snapshot); layout = clone(dlg.snapLayout); applyAll(); redraw(); }
    const { opener, target } = dlg; dlg.box.remove(); dlg.scrim.remove(); dlg = null;
    const back = (opener && opener.isConnected) ? opener : (byKey(target) || {}).blkCtl && byKey(target).blkCtl.querySelector(".blk-gear");
    if (back) back.focus();
    pendingFocus = target; setTimeout(() => { if (pendingFocus === target) pendingFocus = null; }, 1500);   // a redraw may replace the gear: decorate() refocuses it
  }
  function renderDialog() {
    const cur = BLK.blocks().find(b => b.key === dlg.target) || BLK.blocks()[0]; if (!cur) return closeDialog(true);
    dlg.target = cur.key;
    const list = BLK.blocks().map(b => `<button type="button" class="blk-li${b.key === cur.key ? " me" : ""}${state[b.key] ? " hid" : ""}" data-k="${escHtml(b.key)}"><span>${escHtml(b.title)}</span><small>${state[b.key] ? "hidden" : ""}</small></button>`).join("");
    const L = layoutInfo(cur.el), nar = narrow(), rowTip = "Only cards in a two-column row", noPair = !L.pair || nar;
    const btn = (mv, label, glyph, off, tip) => `<button type="button" class="${mv}" data-mv="${mv}" aria-label="${label}"${off ? ` disabled title="${escHtml(tip)}"` : ` title="${label}"`}>${glyph}</button>`;
    const secTip = L.s ? "This is the first or last section" : "The KPI row stays at the top";
    const where = L.s ? `Section ${L.i + 1} of ${L.order.length}` : "Top of the page";
    const side = L.pair ? ` \u00b7 ${L.pair.right ? "right" : "left"} card` : "";
    const layoutRows = `<div class="blk-r"><span class="blk-lab">Position</span><div><span class="blk-arrows">${btn("up", "Move section up", "\u2191", !L.s || L.i <= 0, secTip)}${btn("left", "Move card left", "\u2190", noPair || !L.pair.right, nar ? "Not on a narrow screen" : rowTip)}${btn("down", "Move section down", "\u2193", !L.s || L.i >= L.order.length - 1, secTip)}${btn("right", "Move card right", "\u2192", noPair || L.pair.right, nar ? "Not on a narrow screen" : rowTip)}</span><span class="blk-pos">${where}${side}</span></div></div>
      <div class="blk-r"><span class="blk-lab">Width</span><span class="seg" role="group" aria-label="Width"${noPair ? ` title="${nar ? "Not on a narrow screen" : rowTip}"` : ""}><button type="button" data-mv="w1" aria-pressed="${!L.full}" class="${L.full ? "" : "on"}"${noPair ? " disabled" : ""}>1 column</button><button type="button" data-mv="w2" aria-pressed="${L.full}" class="${L.full ? "on" : ""}"${noPair ? " disabled" : ""}>2 columns</button></span></div>`;
    const extras = layoutRows + BLK.extras.map(f => f(cur, dlg) || "").join("");
    dlg.box.innerHTML = `<h4 id="blkDlgT"><span>Settings \u00b7 ${escHtml(cur.title)}</span><button type="button" class="blk-x" data-act="cancel" aria-label="Close without saving">\u2715</button></h4>
      <div class="blk-r"><span class="blk-lab">Display</span><span class="seg" role="group" aria-label="Display"><button type="button" data-vis="1" aria-pressed="${!cur.hidden}" class="${cur.hidden ? "" : "on"}">Visible</button><button type="button" data-vis="0" aria-pressed="${cur.hidden}" class="${cur.hidden ? "on" : ""}">Hidden</button></span></div>
      ${extras}
      <hr><div class="blk-lab">Blocks on this page</div><div class="blk-list">${list}</div>
      <div class="blk-foot"><button type="button" class="blk-b" data-act="reset-block">Reset this block</button><button type="button" class="blk-b dng" data-act="reset-page">Reset this page\u2026</button>
        <a href="#" class="blk-lnk" data-act="layouts"${BLK.openLayouts ? "" : " hidden"}>All layouts\u2026</a></div>
      <div class="blk-confirm" hidden>Resets every block on this page: visibility, order, width, Top N.<div class="blk-foot"><button type="button" class="blk-b" data-act="no">No</button><button type="button" class="blk-b dng" data-act="yes">Yes, reset page</button></div></div>
      <div class="blk-foot end"><button type="button" class="blk-b" data-act="cancel">Cancel</button><button type="button" class="blk-b${dlg.dirty ? " pri" : ""}" data-act="save">Save</button></div>`;
  }
  function openDialog(el, opener) {
    if (dlg) closeDialog(true);
    const scrim = document.createElement("div"); scrim.className = "blk-scrim";
    const box = document.createElement("div"); box.className = "blk-dlg"; box.setAttribute("role", "dialog"); box.setAttribute("aria-modal", "true"); box.setAttribute("aria-labelledby", "blkDlgT");
    document.body.append(scrim, box);
    dlg = { box, scrim, target: key(el), snapshot: { ...state }, snapLayout: clone(layout), opener, dirty: false };
    renderDialog();
    dlg.place = () => {   // under the gear, kept inside the viewport (called again when the box grows)
      const r = opener.isConnected ? opener.getBoundingClientRect() : { right: innerWidth - 16, bottom: 48 }, w = Math.min(380, innerWidth - 16);
      box.style.maxHeight = (innerHeight - 16) + "px"; box.style.width = w + "px";
      box.style.left = Math.max(8, Math.min(r.right - w, innerWidth - w - 8)) + "px";
      box.style.top = Math.max(8, Math.min(r.bottom + 6, innerHeight - box.offsetHeight - 8)) + "px";
    };
    dlg.place();
    scrim.addEventListener("click", () => closeDialog(true));
    box.addEventListener("click", ev => {
      const t = ev.target.closest("button, a"); if (!t) return;
      const act = t.dataset.act, k = dlg.target, tgt = byKey(k);
      if (t.dataset.vis != null && tgt) { const hide = t.dataset.vis === "0"; if (!!state[k] !== hide) { dlg.dirty = true; hide ? state[k] = true : delete state[k]; apply(tgt); updateReset(); if (tgt.classList.contains("card")) redraw(); renderDialog(); box.querySelector(`[data-vis="${t.dataset.vis}"]`).focus(); } }
      else if (t.dataset.mv && tgt) { if (layoutMove(tgt, t.dataset.mv)) { dlg.dirty = true; redraw(); renderDialog(); const again = box.querySelector(`[data-mv="${t.dataset.mv}"]:not(:disabled)`) || box.querySelector(`[data-mv="${{ up: "down", down: "up", left: "right", right: "left", w1: "w2", w2: "w1" }[t.dataset.mv]}"]:not(:disabled)`) || box.querySelector(".seg button.on"); if (again) again.focus(); } }
      else if (t.classList.contains("blk-li")) { dlg.target = t.dataset.k; renderDialog(); const m = box.querySelector(".blk-li.me"); if (m) m.focus(); }
      else if (act === "cancel") closeDialog(true);
      else if (act === "save") { if (dlg.dirty) { save(); saveLayout(); } closeDialog(false); }
      else if (act === "reset-block") { dlg.dirty = false; const kk = dlg.target; closeDialog(false); resetBlock(kk); }
      else if (act === "reset-page") { box.querySelector(".blk-confirm").hidden = false; dlg.place(); box.querySelector('[data-act="no"]').focus(); }
      else if (act === "no") { box.querySelector(".blk-confirm").hidden = true; dlg.place(); box.querySelector('[data-act="reset-page"]').focus(); }
      else if (act === "yes") { dlg.dirty = false; closeDialog(false); resetPage(); }
      else if (act === "layouts") { ev.preventDefault(); closeDialog(true); if (BLK.openLayouts) BLK.openLayouts(); }
    });
    box.addEventListener("keydown", ev => {
      if (ev.key === "Escape") { ev.stopPropagation(); closeDialog(true); return; }
      if (ev.key !== "Tab") return;
      const f = [...box.querySelectorAll(FOCUSABLE)].filter(e => e.offsetParent !== null); if (!f.length) return;
      const first = f[0], last = f[f.length - 1];
      if (ev.shiftKey && document.activeElement === first) { ev.preventDefault(); last.focus(); } else if (!ev.shiftKey && document.activeElement === last) { ev.preventDefault(); first.focus(); }
    });
    const first = box.querySelector(".seg button.on") || box.querySelector("button"); if (first) first.focus();
  }
  // ---------- named layouts (header "Layout" button): a layout = hiddenBlocks + layout + topN of every page ----------
  const SKEY = "v4.savedLayouts", AKEY = "v4.activeLayout", PAGES = ["scope", "money", "health"];
  const plain = o => o && typeof o === "object" && !Array.isArray(o) ? o : {};
  const storageOk = () => { try { localStorage.setItem("v4.probe", "1"); localStorage.removeItem("v4.probe"); return true; } catch (e) { return false; } };
  const readSaved = () => { try { return plain(JSON.parse(localStorage.getItem(SKEY) || "{}")); } catch (e) { return {}; } };
  const activeName = () => { try { return localStorage.getItem(AKEY) || ""; } catch (e) { return ""; } };
  const sortKeys = o => Array.isArray(o) ? o.map(sortKeys) : o && typeof o === "object" ? Object.fromEntries(Object.keys(o).sort().map(k => [k, sortKeys(o[k])])) : o;
  function snapshotAll() {   // what the page is showing now, for every page (this page from memory, the others from storage)
    const lay = readLayouts(); layoutEmpty(layout) ? delete lay[PAGE] : lay[PAGE] = clone(layout);
    return { hiddenBlocks: clone(state), layout: lay, topN: typeof topNState !== "undefined" ? clone(topNState) : {} };
  }
  const sameSnap = (a, b) => JSON.stringify(sortKeys(a)) === JSON.stringify(sortKeys(b));
  const emptySnap = sn => !Object.keys(sn.hiddenBlocks).length && !Object.keys(sn.layout).length && !Object.keys(sn.topN).length;
  function writeKey(name, obj) { try { Object.keys(plain(obj)).length ? localStorage.setItem(name, JSON.stringify(obj)) : localStorage.removeItem(name); } catch (e) { /* blocked */ } }
  function clearPage(page) {   // one page's entries in the three keys
    Object.keys(state).filter(k => k.startsWith(page + ":")).forEach(k => delete state[k]); save();
    if (page === PAGE) { layout = { order: [], swap: [], full: [] }; saveLayout(); }
    else { const all = readLayouts(); delete all[page]; writeKey(LKEY, all); }
    if (typeof topNResetPage === "function") topNResetPage(page);
  }
  function backToOriginal() {
    Object.keys(state).forEach(k => delete state[k]); save();
    layout = { order: [], swap: [], full: [] }; try { localStorage.removeItem(LKEY); localStorage.removeItem(AKEY); } catch (e) { /* blocked */ }
    if (typeof topNState !== "undefined") { Object.keys(topNState).forEach(k => delete topNState[k]); topNSave(); }
  }
  let lp = null;   // layouts panel: { box, scrim, opener, ask }
  function closeLayouts() {
    if (!lp) return; const { opener } = lp; lp.box.remove(); lp.scrim.remove(); lp = null; if (opener && opener.isConnected) opener.focus();
  }
  const when = iso => { const d = new Date(iso); return isNaN(d) ? "" : fmtDate(d, { time: true, year: true }); };
  function renderLayouts(focusSel) {
    const ok = storageOk(), saved = readSaved(), names = Object.keys(saved).sort((a, b) => String(saved[b].saved).localeCompare(String(saved[a].saved)));
    const act = activeName(), cur = snapshotAll();
    const known = act && saved[act];
    const modified = known ? !sameSnap(cur, { hiddenBlocks: plain(saved[act].hiddenBlocks), layout: plain(saved[act].layout), topN: plain(saved[act].topN) }) : !emptySnap(cur);
    const ask = lp.ask || {};
    const rows = names.length ? names.map(n => `<div class="blk-sl${n === act ? " me" : ""}"><span class="nm" title="${escHtml(n)}">${escHtml(n)}</span><small>${escHtml(when(saved[n].saved))}</small>
        <button type="button" class="blk-b" data-l="load" data-n="${escHtml(n)}"${ok ? "" : " disabled"}>Load</button>
        <button type="button" class="blk-b${ask.del === n ? " dng" : ""}" data-l="delete" data-n="${escHtml(n)}"${ok ? "" : " disabled"}>${ask.del === n ? "Sure?" : "Delete"}</button></div>`).join("")
      : `<div class="blk-empty">No saved layout yet.</div>`;
    lp.box.innerHTML = `<h4 id="blkLpT"><span>Layouts</span><button type="button" class="blk-x" data-l="close" aria-label="Close">\u2715</button></h4>
      <div class="blk-cur">Current: <b>${known ? escHtml(act) : "Default"}</b>${modified ? ' <span class="blk-mod">\u00b7 modified</span>' : ""}</div>
      ${ok ? "" : '<div class="blk-warn">Layouts cannot be saved in this browser.</div>'}
      <div class="blk-lab">Saved layouts</div><div class="blk-sls">${rows}</div>
      <div class="blk-lab" style="margin-top:10px">Save current as</div>
      <form class="blk-save" data-l="form"><input type="text" id="blkLpName" maxlength="40" placeholder="Name" aria-label="Layout name" autocomplete="off"${ok ? "" : " disabled"} value="${escHtml(ask.name || "")}"><button type="submit" class="blk-b pri"${ok ? "" : " disabled"}>Save</button></form>
      ${ask.replace ? `<div class="blk-confirm">A layout named \u201c${escHtml(ask.replace)}\u201d exists. Replace it?<div class="blk-foot"><button type="button" class="blk-b" data-l="keep">No</button><button type="button" class="blk-b dng" data-l="replace">Yes, replace</button></div></div>` : ""}
      <hr><div class="blk-lab">Reset</div>
      <div class="blk-foot">${PAGES.map(p => `<button type="button" class="blk-b" data-l="reset" data-p="${p}">Reset /${p}</button>`).join("")}</div>
      <div class="blk-foot"><button type="button" class="blk-b dng" data-l="orig">Back to original layout\u2026</button></div>
      ${ask.orig ? `<div class="blk-confirm">Resets every page: visibility, order, width and Top N. Saved layouts are kept.<div class="blk-foot"><button type="button" class="blk-b" data-l="no-orig">No</button><button type="button" class="blk-b dng" data-l="yes-orig">Yes, reset everything</button></div></div>` : ""}`;
    if (lp.place) lp.place();
    const f = focusSel && lp.box.querySelector(focusSel) || null; if (f) f.focus();
  }
  function openLayouts(opener) {
    opener = opener || document.getElementById("layoutBtn");
    if (dlg) closeDialog(true); if (lp) closeLayouts();
    const scrim = document.createElement("div"); scrim.className = "blk-scrim";
    const box = document.createElement("div"); box.className = "blk-dlg blk-lp"; box.setAttribute("role", "dialog"); box.setAttribute("aria-modal", "true"); box.setAttribute("aria-labelledby", "blkLpT");
    document.body.append(scrim, box); lp = { box, scrim, opener, ask: {} };
    lp.place = () => {
      const r = opener && opener.isConnected ? opener.getBoundingClientRect() : { right: innerWidth - 16, bottom: 48 }, w = Math.min(420, innerWidth - 16);
      box.style.maxHeight = (innerHeight - 16) + "px"; box.style.width = w + "px";
      box.style.left = Math.max(8, Math.min(r.right - w, innerWidth - w - 8)) + "px";
      box.style.top = Math.max(8, Math.min(r.bottom + 6, innerHeight - box.offsetHeight - 8)) + "px";
    };
    renderLayouts("#blkLpName");
    scrim.addEventListener("click", closeLayouts);
    const submit = () => {
      const input = box.querySelector("#blkLpName"), name = input.value.trim().replace(/\s+/g, " ");
      if (!name || name === "__proto__") { input.focus(); return; }
      if (Object.prototype.hasOwnProperty.call(readSaved(), name)) { lp.ask = { replace: name, name }; renderLayouts('[data-l="keep"]'); return; }
      doSave(name);
    };
    const doSave = name => {
      const all = readSaved(), sn = snapshotAll();
      all[name] = { saved: new Date().toISOString(), hiddenBlocks: sn.hiddenBlocks, layout: sn.layout, topN: sn.topN };
      try { localStorage.setItem(SKEY, JSON.stringify(all)); localStorage.setItem(AKEY, name); } catch (e) { /* blocked: the panel already says so */ }
      lp.ask = {}; renderLayouts("#blkLpName");
    };
    box.addEventListener("submit", ev => { ev.preventDefault(); submit(); });
    box.addEventListener("input", ev => { if (ev.target.id === "blkLpName") lp.ask.name = ev.target.value; });
    box.addEventListener("click", ev => {
      const t = ev.target.closest("[data-l]"); if (!t || t.tagName === "FORM") return;
      const a = t.dataset.l, n = t.dataset.n;
      if (a === "close") closeLayouts();
      else if (a === "keep") { lp.ask = { name: lp.ask.name }; renderLayouts("#blkLpName"); }
      else if (a === "replace") doSave(lp.ask.replace);
      else if (a === "load") {
        const l = plain(readSaved()[n]); if (!l) return;
        writeKey("v4.hiddenBlocks", plain(l.hiddenBlocks)); writeKey(LKEY, plain(l.layout)); writeKey("v4.topN", plain(l.topN));
        try { localStorage.setItem(AKEY, n); } catch (e) { /* blocked */ }
        location.reload();
      }
      else if (a === "delete") {
        if (lp.ask.del !== n) { lp.ask = { del: n, name: lp.ask.name }; renderLayouts(`[data-l="delete"][data-n="${CSS.escape(n)}"]`); return; }
        const all = readSaved(); delete all[n]; writeKey(SKEY, all); if (activeName() === n) { try { localStorage.removeItem(AKEY); } catch (e) { /* blocked */ } }
        lp.ask = { name: lp.ask.name }; renderLayouts("#blkLpName");
      }
      else if (a === "reset") { clearPage(t.dataset.p); applyAll(); redraw(); renderLayouts(`[data-p="${t.dataset.p}"]`); }
      else if (a === "orig") { lp.ask = { orig: true, name: lp.ask.name }; renderLayouts('[data-l="no-orig"]'); }
      else if (a === "no-orig") { lp.ask = { name: lp.ask.name }; renderLayouts('[data-l="orig"]'); }
      else if (a === "yes-orig") { backToOriginal(); lp.ask = { name: lp.ask.name }; applyAll(); redraw(); renderLayouts('[data-l="orig"]'); }
    });
    box.addEventListener("keydown", ev => {
      if (ev.key === "Escape") { ev.stopPropagation(); closeLayouts(); return; }
      if (ev.key !== "Tab") return;
      const f = [...box.querySelectorAll(FOCUSABLE)].filter(e => e.offsetParent !== null); if (!f.length) return;
      const first = f[0], last = f[f.length - 1];
      if (ev.shiftKey && document.activeElement === first) { ev.preventDefault(); last.focus(); } else if (!ev.shiftKey && document.activeElement === last) { ev.preventDefault(); first.focus(); }
    });
  }
  BLK.openLayouts = () => openLayouts(); BLK.closeLayouts = closeLayouts;
  BLK.openDialog = openDialog; BLK.close = closeDialog; BLK.redraw = redraw;
  BLK.dialog = () => dlg;

  document.addEventListener("keydown", ev => { if (ev.key === "Escape") { if (dlg) closeDialog(true); else if (lp) closeLayouts(); } });
  document.addEventListener("click", ev => {
    const t = ev.target.closest(".blk-btn, .blk-gear, #blkReset, #layoutBtn"); if (!t) return;
    if (t.id === "layoutBtn") { openLayouts(t); return; }
    if (t.id === "blkReset") { hiddenHere().forEach(k => delete state[k]); save(); applyAll(); return; }
    const el = t.closest(".blk-ctl").blkOwner;
    if (t.classList.contains("blk-gear")) { openDialog(el, t); return; }
    const k = key(el);
    if (state[k]) delete state[k]; else state[k] = true;
    save(); apply(el); updateReset();
    // a card in a 2-column row changes the neighbour's width: redraw the charts at the new size (renderPage / P come from the page and app.js)
    if (el.classList.contains("card")) redraw();
  });

  const tb = document.getElementById("toggleScope");   // "show all blocks": next to the filters button, only while something on this page is hidden
  if (tb) { const r = document.createElement("button"); r.className = "toggle"; r.id = "blkReset"; r.hidden = true; r.textContent = "show all blocks"; r.title = "Show every hidden block on this page"; tb.before(r); }
  const main = document.getElementById("main");
  if (main) { const obs = new MutationObserver(() => { decorate(); obs.takeRecords(); }); obs.observe(main, { childList: true, subtree: true }); }
  decorate();
})();

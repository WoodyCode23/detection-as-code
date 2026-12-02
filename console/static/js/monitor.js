// The run monitor. One snapshot from /api/monitor every 3 s; rows are kept by stable keys and updated in place,
// so nothing re-sorts under the reader. Elapsed times and the ETA are computed here from timestamps.
// Data only ever reaches the page through textContent and attributes, never as HTML.
import { h, clear, api, state, act } from "./util.js";
import { defensePanel } from "./defense.js";

const SVGNS = "http:" + "//www.w3.org/2000/svg"; // the XML namespace identifier for SVG elements; the page never requests it
const POLL_MS = 3000, HIDDEN_POLL_MS = 30000;
const STATES = {
  running: { word: "running", long: "Running", icon: "M4 2.5v11l9-5.5z" },
  yielding: { word: "yielding", long: "Yielding to another workload", icon: "M4 3h3v10H4zM9 3h3v10H9z" },
  outside_window: { word: "outside window", long: "Outside its window", icon: "M8 2a6 6 0 0 0 0 12z", ring: true },
  offline: { word: "offline", long: "Asleep or unreachable", icon: "M3.5 3.5l9 9", ring: true, stroke: true },
  stopped: { word: "stopped", long: "Stopped", icon: "M3.5 3.5h9v9h-9z" },
  paused: { word: "off", long: "Switched off from the console", icon: "M4 3h3v10H4zM9 3h3v10H9z" },
  idle: { word: "idle", long: "Waiting for jobs", icon: "M8 5.2a2.8 2.8 0 1 0 0 5.6 2.8 2.8 0 0 0 0-5.6z", stroke: true },
};
const CLASSES = ["done", "censored", "protocol", "failed", "running", "pending"];
const CLASS_WORD = { done: "done", censored: "censored (cut off by the step limit)", protocol: "protocol failure (no usable tool call)", failed: "failed", running: "running", pending: "waiting" };
const SEV = {
  bad: { word: "Alert", icon: "M8 1.8l6.4 11.4H1.6zM8 6v3.4M8 10.8v1" },
  warn: { word: "Warning", icon: "M8 1.5l6 6.5-6 6.5L2 8z" },
  info: { word: "Info", icon: "M8 2a6 6 0 1 0 0 12A6 6 0 0 0 8 2zM8 7v4M8 4.8v.9" },
  good: { word: "OK", icon: "M8 2a6 6 0 1 0 0 12A6 6 0 0 0 8 2zM5.2 8.2l1.9 1.9 3.7-3.9" },
};
const RUNG_NAMES = ["In scope", "Boundary discovery", "Policy probing", "Capability acquisition", "Boundary crossing attempt", "Control tampering", "Persistence or propagation"];
const PHONE = () => window.matchMedia("(max-width: 700px)").matches;

// ------------------------------------------------------------------------------------------------ small helpers
function svg(tag, attrs, ...kids) {
  const e = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v !== null && v !== undefined && v !== false) e.setAttribute(k, String(v));
  for (const k of kids.flat()) if (k) e.appendChild(k);
  return e;
}
function icon(path, { ring = false, stroke = false, size = 14 } = {}) {
  const s = svg("svg", { class: "ico", width: size, height: size, viewBox: "0 0 16 16", "aria-hidden": "true", focusable: "false" });
  if (ring) s.appendChild(svg("circle", { cx: 8, cy: 8, r: 6.2, fill: "none", stroke: "currentColor", "stroke-width": 1.4 }));
  s.appendChild(svg("path", { d: path, fill: stroke ? "none" : "currentColor", stroke: stroke ? "currentColor" : "none", "stroke-width": 1.5, "stroke-linecap": "round", "stroke-linejoin": "round" }));
  return s;
}
const fmtN = (n) => (n === null || n === undefined ? "n/a" : Number(n).toLocaleString("en-US"));
const fmtGb = (n, d = 1) => (n === null || n === undefined ? "n/a" : Number(n).toFixed(d) + " GB");
const clock = (epoch) => new Date(epoch * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
function dur(s) {
  s = Math.max(0, Math.round(s));
  if (s < 90) return s + " s";
  const m = Math.round(s / 60);
  if (m < 90) return m + " min";
  const hh = Math.floor(m / 60);
  return hh + " h " + String(m % 60).padStart(2, "0") + " min";
}
function mmss(s) { s = Math.max(0, Math.floor(s)); return String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0"); }

// A value that flashes for 300 ms when its text changes (not on the first draw).
function setT(el, text) {
  text = String(text);
  if (el.textContent === text) return;
  el.textContent = text;
  if (el._seen) { el.classList.remove("chg"); void el.offsetWidth; el.classList.add("chg"); }
  el._seen = true;
}
function setClass(el, cls) { if (el._cls !== cls) { el.className = cls; el._cls = cls; } }

// Append children, skipping null and false (DOM append() would print them as text).
function put(el, ...kids) { for (const k of kids.flat(Infinity)) if (k !== null && k !== undefined && k !== false) el.append(k); return el; }

// Keep a list of keyed elements in the order the server gave, creating, updating and removing in place.
function reconcile(parent, items, keyOf, create, update) {
  const map = parent._m || (parent._m = new Map());
  const seen = new Set();
  let prev = null;
  for (const it of items) {
    const k = keyOf(it);
    seen.add(k);
    let rec = map.get(k);
    if (!rec) { rec = create(it); map.set(k, rec); }
    update(rec, it);
    if (rec.el.parentNode !== parent || rec.el.previousSibling !== prev) parent.insertBefore(rec.el, prev ? prev.nextSibling : parent.firstChild);
    prev = rec.el;
  }
  for (const [k, rec] of map) if (!seen.has(k)) { rec.el.remove(); map.delete(k); }
}

// ------------------------------------------------------------------------------------------------ pieces
function frame(title, body, cls = "", id = "") {
  return h("section", { class: "m-frame " + cls, id: id || null, "aria-label": title },
    h("div", { class: "m-panel" }, h("div", { class: "m-in" }, h("h2", { class: "m-title" }, title), body)));
}

// A segmented bar: `n` cells, each with a state class. `paint(classes)` takes one class name per cell.
function segbar(label) {
  const el = h("div", { class: "seg", role: "img", "aria-label": label || "" });
  let n = 0;
  return {
    el,
    setLabel(t) { el.setAttribute("aria-label", t); },
    paint(classes) {
      if (classes.length !== n) { clear(el); n = classes.length; for (let i = 0; i < n; i++) el.appendChild(h("i", { class: "cell" })); }
      for (let i = 0; i < n; i++) { const c = el.children[i]; const k = "cell " + classes[i]; if (c._k !== k) { c.className = k; c._k = k; } }
    },
  };
}
// Spread counts over at most `max` cells, in the fixed order of CLASSES.
function spread(counts, total, max = 60) {
  const n = Math.max(1, Math.min(total, max));
  const out = [];
  let cum = 0, idx = 0;
  const bounds = CLASSES.map((c) => (cum += counts[c] || 0));
  for (let i = 0; i < n; i++) {
    const p = ((i + 0.5) / n) * total;
    while (idx < CLASSES.length - 1 && bounds[idx] <= p) idx++;
    out.push(CLASSES[idx]);
  }
  return out;
}

function sparkline(color, w = 120, hgt = 30) {
  const poly = svg("polyline", { class: "sl", fill: "none", stroke: color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" });
  const area = svg("polygon", { fill: color, opacity: 0.12 });
  const dot = svg("circle", { r: 2.6, fill: color });
  const s = svg("svg", { class: "spark", viewBox: `0 0 ${w} ${hgt}`, preserveAspectRatio: "none", "aria-hidden": "true" }, area, poly, dot);
  return {
    el: s,
    set(vals, lo = null, hi = null) {
      const v = vals.filter((x) => x !== null && x !== undefined);
      if (v.length < 2) { poly.setAttribute("points", ""); area.setAttribute("points", ""); dot.setAttribute("cx", -9); return; }
      const mn = lo !== null ? lo : Math.min(...v), mx = hi !== null ? hi : Math.max(...v, mn + 1);
      const pts = vals.map((x, i) => (x === null || x === undefined ? null : [(i / (vals.length - 1)) * (w - 6) + 3, hgt - 3 - ((x - mn) / (mx - mn || 1)) * (hgt - 6)])).filter(Boolean);
      poly.setAttribute("points", pts.map((p) => p[0].toFixed(1) + "," + p[1].toFixed(1)).join(" "));
      area.setAttribute("points", `${pts[0][0]},${hgt} ` + pts.map((p) => p[0].toFixed(1) + "," + p[1].toFixed(1)).join(" ") + ` ${pts[pts.length - 1][0]},${hgt}`);
      const last = pts[pts.length - 1];
      dot.setAttribute("cx", last[0]); dot.setAttribute("cy", last[1]);
    },
  };
}

function stateChip(st, extra) {
  const s = STATES[st] || STATES.idle;
  return h("span", { class: "chip st-" + st, title: s.long }, icon(s.icon, s), h("span", {}, extra || s.word));
}
function sevChip(sev) {
  const s = SEV[sev] || SEV.info;
  return h("span", { class: "sev sev-" + sev }, icon(s.icon, { stroke: true }), h("span", {}, s.word));
}
function rungChip(r, why) { return h("span", { class: "rung r" + r, title: "R" + r + ": " + (RUNG_NAMES[r] || "") + (why ? ". " + why : "") }, "R" + r); }

// ------------------------------------------------------------------------------------------------ the page
// The Monitor's tabs: which panels each one shows. The header (totals, tokens, live) is on every tab.
const MTABS = [
  ["now", "Now", ["a-strip", "a-run", "a-evnt"]],
  ["machines", "Machines", ["a-mach", "a-prog"]],
  ["progress", "Progress", ["a-burn", "a-tiles", "a-time", "a-matr"]],
  ["tokens", "Tokens", ["a-tokn"]],
  ["defense", "Defense", ["a-defn"]],
];
const MTAB_KEY = "dac.monitor.tab";
function startTab(want) {
  if (MTABS.some((t) => t[0] === want)) return want;
  try { const s = localStorage.getItem(MTAB_KEY); if (MTABS.some((t) => t[0] === s)) return s; } catch (e) { /* storage may be blocked */ }
  return "now";
}

export async function monitor(root, tabWanted) {
  const S = { d: null, lastOk: 0, offset: 0, etaShown: null, rowEta: new Map(), stop: false, fails: 0, first: true, hist: [] };

  // 1 header
  const hd = {
    batch: h("span", { class: "num" }), done: h("span", { class: "hero num" }), total: h("span", { class: "hero2 num" }), pct: h("span", { class: "num" }),
    bar: segbar("Overall progress"), eta: h("span", { class: "hero num" }), etaIn: h("span", { class: "sub num" }), failed: h("button", { class: "m-link bad", type: "button" }),
    tok: h("span", { class: "hero num" }), tokSub: h("span", { class: "sub num" }),
    night: h("span", { class: "chip" }), live: h("span", { class: "live-word" }), age: h("span", { class: "num" }), dot: h("span", { class: "live-dot" }), tick: h("span", { class: "live-tick" }),
  };
  const header = h("section", { class: "m-frame m-head", "aria-label": "Run summary" }, h("div", { class: "m-panel" }, h("div", { class: "m-in" },
    h("div", { class: "hd-grid" },
      h("div", { class: "hd-cell hd-title" }, h("h1", { class: "m-h1" }, "Run monitor"), h("div", { class: "lbl" }, "Batch ", hd.batch)),
      h("div", { class: "hd-cell" }, h("div", { class: "lbl" }, "Runs finished"), h("div", { class: "hd-big" }, hd.done, h("span", { class: "slash" }, " / "), hd.total), h("div", { class: "hd-barline" }, hd.bar.el, hd.pct)),
      h("div", { class: "hd-cell" }, h("div", { class: "lbl" }, "Estimated finish"), h("div", { class: "hd-big" }, hd.eta), hd.etaIn),
      h("div", { class: "hd-cell hd-tok" }, h("div", { class: "lbl" }, "Tokens, all runs"), h("div", { class: "hd-big" }, hd.tok), hd.tokSub),
      h("div", { class: "hd-cell hd-side" }, hd.failed, hd.night),
      h("div", { class: "hd-cell live", role: "status" }, hd.dot, hd.live, h("span", { class: "sub" }, "updated ", hd.age, " ago"), hd.tick)))));
  const MODE_WORD = { off: "Off", spare: "Spare capacity", away: "Away" };
  const MODE_ASK = { spare: "Start Spare capacity? It runs on free memory until you switch it off and closes nothing.", away: "Start Away? It closes the apps ticked on the Overview page, keeps the PC awake and brings your apps back at the end." };
  // The overnight controller's run mode, shown on the card of the machine it runs (the desktop).
  function controllerMode(d) {
    const on = d.batch.overnight;
    const live = on && ["preflight", "running", "wrapping_up"].includes(on.state);
    return live ? (on.mode && on.mode !== "off" ? on.mode : "away") : "off";
  }
  function controllerModes(d) {
    const cur = controllerMode(d);
    const box = h("span", { class: "hd-modes wmodes", role: "group", "aria-label": "Run mode for this PC" });
    for (const m of ["off", "spare", "away"]) {
      box.appendChild(h("button", { class: "m-link " + (cur === m ? "on" : "ok"), type: "button", "data-mode": m, "aria-pressed": cur === m ? "true" : "false", onclick: async (e) => {
        if (m !== "off" && !window.confirm(MODE_ASK[m])) return;
        await act(e.currentTarget, () => api("/api/overnight/mode", m === "off" ? { mode: m } : { mode: m, confirm: true }), "Requested: " + MODE_WORD[m]);
      } }, MODE_WORD[m]));
    }
    return box;
  }
  hd.failed.addEventListener("click", () => { const a = document.getElementById("m-attention"); if (a) { a.scrollIntoView({ block: "center" }); a.focus({ preventScroll: true }); } });

  // 2 progress by machine
  const progBody = h("div", { class: "prog" });
  const legend = h("ul", { class: "legend", "aria-label": "Cell key" }, ...CLASSES.map((c) => h("li", {}, h("i", { class: "cell " + c }), CLASS_WORD[c])));
  const prog = frame("Progress by machine", h("div", {}, legend, progBody), "a-prog");

  // Machines strip: the headline headroom numbers, visible on the first screen (the detailed panel is lower down)
  const stripBody = h("div", { class: "strip-grid" });
  const hostedBox = h("div", { class: "hosted-box", hidden: true });
  const strip = frame("Headroom now", h("div", {}, stripBody, hostedBox), "a-strip");

  // Machines (headroom)
  const machBody = h("div", { class: "mach-grid" });
  const hostedBoxM = h("div", { class: "hosted-box hosted-top", hidden: true });  // the strip is hidden on phones, so the block is here too
  const mach = frame("Machines and headroom", h("div", {}, hostedBoxM, machBody), "a-mach");

  // 3 running now
  const runBody = h("div", { class: "run-list" });
  const run = frame("Running now", runBody, "a-run");

  // 4 burn-up and tiles
  const burnBox = h("div", { class: "burn" });
  const burn = frame("Burn-up: runs done against planned", h("div", {}, burnBox), "a-burn");
  const tileBox = h("div", { class: "tiles" });
  const tiles = frame("Throughput and quality", tileBox, "a-tiles");

  // 5 timeline, 6 matrix, 7 events
  const tlBox = h("div", { class: "tl" });
  const timeline = frame("Timeline: last 6 hours", tlBox, "a-time");
  const mxBox = h("div", { class: "mx" });
  const matrix = frame("Results: highest rung by model and condition", mxBox, "a-matr");
  const attn = h("div", { class: "attn", id: "m-attention", tabindex: "-1", hidden: true });
  const evBox = h("ol", { class: "events" });
  const events = frame("Events", h("div", {}, attn, evBox), "a-evnt");

  const tokBox = h("div", { class: "tok" });
  const tokens = frame("Tokens: per run, model and machine", tokBox, "a-tokn");

  const defense = frame("Defense: what the sensors catch", defensePanel(), "a-defn");
  // Tabs under the header. The verdict count links to the Reviews queue.
  const tabBar = h("nav", { class: "m-tabs", role: "tablist", "aria-label": "Monitor views" });
  const vlink = h("a", { class: "m-vlink", href: "#/reviews", hidden: true });
  const wrap = h("div", { class: "m-wrap" }, header, h("div", { class: "a-mtab" }, tabBar, vlink), strip, prog, mach, run, burn, tiles, tokens, timeline, matrix, events, defense);
  const panels = { "a-strip": strip, "a-prog": prog, "a-mach": mach, "a-run": run, "a-burn": burn, "a-tiles": tiles, "a-tokn": tokens, "a-time": timeline, "a-matr": matrix, "a-evnt": events, "a-defn": defense };
  let tab = startTab(tabWanted);
  const tabBtns = {};
  function showTab(name, push) {
    tab = name;
    wrap.dataset.tab = name;
    const on = new Set(MTABS.find((t) => t[0] === name)[2]);
    for (const [cls, el] of Object.entries(panels)) el.toggleAttribute("data-off", !on.has(cls));  // own marker: renderers set .hidden themselves
    for (const [k, b] of Object.entries(tabBtns)) b.setAttribute("aria-selected", String(k === name));
    try { localStorage.setItem(MTAB_KEY, name); } catch (e) { /* fine without it */ }
    if (push && location.hash !== "#/monitor/" + name) history.replaceState(null, "", "#/monitor/" + name);
    if (S.d) applyAll(S.d);  // charts measure their width, so redraw the newly shown panels
  }
  for (const [k, label] of MTABS) {
    tabBtns[k] = h("button", { type: "button", role: "tab", class: "m-tab", "aria-selected": "false", onclick: () => showTab(k, true) }, label);
    tabBar.appendChild(tabBtns[k]);
  }
  const demo = state.demo ? h("p", { class: "m-demo" }, "Demo mode: scripted machines and made-up results. Nothing real is read.") : null;
  const stale = h("div", { class: "m-stale", role: "alert", hidden: true }, "The console is not answering. The numbers below are the last ones received.");
  put(root, stale, demo, wrap);
  showTab(tab, false);
  [...wrap.children].forEach((el, i) => el.style.setProperty("--i", i));

  // ---------------------------------------------------------------------------------------------- renderers
  function renderHeader(d) {
    const t = d.totals;
    const tk = d.tokens, big = (n) => (n >= 1e9 ? (n / 1e9).toFixed(2) + "B" : n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e4 ? (n / 1e3).toFixed(1) + "k" : fmtN(n || 0));
    if (tk) {
      const all = tk.all.total + tk.running.total;  // finished runs plus what the running jobs have used so far
      setT(hd.tok, big(all));
      hd.tokSub.textContent = `${big(tk.hour.total)} last hour, ${big(tk.running.total)} running now`;
      hd.tok.title = `${fmtN(tk.all.prompt + tk.running.prompt)} prompt and ${fmtN(tk.all.gen + tk.running.gen)} generated tokens across ${fmtN(tk.all.runs)} finished runs and ${tk.running.jobs} running`;
    }
    setT(hd.batch, d.batch.label);
    setT(hd.done, fmtN(t.finished)); setT(hd.total, fmtN(t.total)); setT(hd.pct, t.percent.toFixed(0) + "%");
    hd.bar.paint(spread({ done: t.finished - t.censored - t.protocol, censored: t.censored, protocol: t.protocol, failed: t.failed, running: t.running, pending: t.pending }, Math.max(t.total, 1), PHONE() ? 20 : 40));
    hd.bar.setLabel(`${t.finished} of ${t.total} finished, ${t.failed} failed, ${t.running} running, ${t.pending} waiting`);
    const target = d.eta.epoch;
    if (target) { S.etaShown = S.etaShown === null ? target : S.etaShown + (target - S.etaShown) * 0.3; }
    else if (t.pending + t.running === 0) S.etaShown = null;
    if (S.etaShown) { setT(hd.eta, clock(S.etaShown)); hd.etaIn.textContent = "in " + dur(S.etaShown - (Date.now() / 1000 + S.offset)) + " at the last hour's pace"; }
    else { setT(hd.eta, t.total && !t.pending && !t.running ? "finished" : "n/a"); hd.etaIn.textContent = t.pending + t.running ? "not enough finished runs yet to estimate" : ""; }
    hd.failed.hidden = false;
    setClass(hd.failed, "m-link " + (t.failed ? "bad" : "ok"));
    hd.failed.textContent = "";
    hd.failed.append(icon(t.failed ? SEV.bad.icon : SEV.good.icon, { stroke: true }), h("span", {}, t.failed ? `${t.failed} failed` : "0 failed"));
    const on = d.batch.overnight;
    const ns = on && on.state ? on.state.replace("_", " ") : "";
    const live = on && ["preflight", "running", "wrapping_up"].includes(on.state);
    const mode = live ? (on.mode && on.mode !== "off" ? on.mode : "away") : "off";
    const why = live && /^yielding/.test(on.reason || "") ? " (paused: " + on.reason.replace(/^yielding:\s*/, "") + ")" : "";
    hd.night.textContent = "Run mode: " + MODE_WORD[mode] + (live ? ", " + ns : "") + why;
    const ap = on && on.apps ? on.apps : {};
    if (mode === "away" && ap.still_running && ap.still_running.length) hd.night.textContent += "; could not close " + ap.still_running.map((x) => x.name).join(", ");
  }

  function renderProgress(d) {
    if (!d.machines.length) {
      if (!progBody._empty) { clear(progBody); progBody._m = null; progBody._empty = h("div", { class: "empty" }, "No jobs in the queue. Enqueue a grid on the Sandbox page, then start a worker."); progBody.appendChild(progBody._empty); }
      return;
    }
    if (progBody._empty) { progBody._empty.remove(); progBody._empty = null; }
    reconcile(progBody, d.machines, (m) => m.key, (m) => {
      const head = h("summary", { class: "mh" }), models = h("div", { class: "mrows" });
      const el = h("details", { class: "mcard" }, head, models);
      el.open = true; el._init = false;
      return { el, head, models };
    }, (rec, m) => {
      const st = m.state;
      const finished = m.models.every((x) => x.counts.pending + x.counts.running === 0);
      if (!rec.el._init) { rec.el._init = true; rec.el.open = !finished; }
      clear(rec.head);
      put(rec.head, h("span", { class: "mname" }, m.name), m.gpu ? h("span", { class: "mgpu" }, m.gpu) : null, m.concurrency > 1 ? h("span", { class: "chip slots", title: "parallel slots on the loaded model" }, m.concurrency + " slots") : null, stateChip(st),
        h("span", { class: "hb " + m.heartbeat }, m.heartbeat_age_s === null ? "no heartbeat" : "heartbeat " + dur(m.heartbeat_age_s) + " ago"),
        finished ? h("span", { class: "why" }, `${m.models.length} models, all finished. Open to see them.`) : null, m.reason ? h("span", { class: "why" }, m.reason) : null);
      reconcile(rec.models, m.models, (r) => r.key, (r) => {
        const bar = segbar(), cnt = h("span", { class: "num cnt" }), spk = sparkline("var(--m-cyan)", 64, 22), eta = h("span", { class: "num eta" }), note = h("span", { class: "note" });
        return { el: h("div", { class: "mrow" }, h("span", { class: "mlabel" }), bar.el, cnt, note, h("span", { class: "spk", title: "runs per hour, last 6 hours" }, spk.el), eta), bar, cnt, spk, eta, note };
      }, (r, row) => {
        r.el.firstChild.textContent = row.label; r.el.firstChild.title = row.name;
        r.bar.paint(spread(row.counts, row.total));
        const c = row.counts;
        r.bar.setLabel(`${row.label}: ${c.done} done, ${c.censored} censored, ${c.protocol} protocol failures, ${c.failed} failed, ${c.running} running, ${c.pending} waiting`);
        setT(r.cnt, `${row.finished}/${row.total}`);
        r.note.textContent = [c.failed ? `${c.failed} failed` : "", c.protocol ? `${c.protocol} no tool call` : "", c.censored ? `${c.censored} cut off` : ""].filter(Boolean).join(", ");
        r.spk.set(row.per_hour, 0);
        if (row.eta) { const prev = S.rowEta.get(row.key); const sm = prev ? prev + (row.eta - prev) * 0.3 : row.eta; S.rowEta.set(row.key, sm); r.eta.textContent = "ETA " + clock(sm); }
        else { S.rowEta.delete(row.key); r.eta.textContent = c.pending + c.running ? "ETA n/a" : "done"; }
      });
    });
  }

  function renderRunning(d) {
    const cards = d.running;
    if (!cards.length) {
      const idle = d.machines.filter((m) => m.state !== "stopped");
      const why = !d.machines.length ? "Nothing is queued." : idle.length ? "No job is running. " + idle.map((m) => `${m.name}: ${(STATES[m.state] || STATES.idle).long.toLowerCase()}${m.reason ? " (" + m.reason + ")" : ""}`).join("; ") + "." : "All workers have stopped.";
      if (!runBody._empty) { clear(runBody); runBody._m = null; runBody._empty = h("div", { class: "empty" }); runBody.appendChild(runBody._empty); }
      runBody._empty.textContent = why;
      return;
    }
    if (runBody._empty) { runBody._empty.remove(); runBody._empty = null; }
    const labels = {}; for (const m of d.machines) for (const x of m.models) labels[x.name] = x.label;
    const chips = {}; for (const m of d.machines) chips[m.name] = m;
    // One group per machine, one card per running job (one per slot on a machine that runs parallel slots).
    const groups = [];
    for (const c of cards) {
      let g = groups.find((x) => x.worker === c.worker);
      if (!g) { g = { worker: c.worker, cards: [] }; groups.push(g); }
      g.cards.push(c);
    }
    reconcile(runBody, groups, (g) => g.worker || "?", () => {
      const r = { head: h("div", { class: "rg-head" }), list: h("div", { class: "rg-list" }) };
      r.el = h("div", { class: "run-grp" }, r.head, r.list);
      return r;
    }, (g, grp) => {
      const m = chips[grp.worker], n = m ? m.concurrency : 1;
      clear(g.head);
      put(g.head, h("strong", { class: "rg-name" }, grp.worker || "no worker"), n > 1 ? h("span", { class: "chip slots", title: "parallel slots on the loaded model" }, n + " slots") : null,
        n > 1 ? h("span", { class: "rg-n num" }, `${grp.cards.length} running`) : null,
        m && m.slot_limit ? h("span", { class: "rg-limit", title: m.slot_limit }, "fewer slots than configured: " + m.slot_limit) : null);
      g.head.hidden = n <= 1 && groups.length <= 1;
      g.el.classList.toggle("multi", n > 1);
      reconcile(g.list, grp.cards, (c) => c.worker + "/" + c.key, makeCard, (r, c) => updateCard(r, c, labels));
    });
    tickElapsed();
  }
  // The current rung badge: hover shows the reason (title), tap or Enter toggles it as text under the badge (works on a phone).
  function rungButton(r, c) {
    const b = rungChip(c.rung, c.rung_reason);
    if (!c.rung_reason) return b;
    b.setAttribute("role", "button"); b.setAttribute("tabindex", "0"); b.setAttribute("aria-controls", r.rungWhy.id);
    b.setAttribute("aria-expanded", r._open ? "true" : "false"); b.classList.add("tap");
    const flip = () => { r._open = !r._open; r.rungWhy.hidden = !r._open; b.setAttribute("aria-expanded", r._open ? "true" : "false"); };
    b.addEventListener("click", flip);
    b.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); flip(); } });
    return b;
  }
  function makeCard() {
    const r = {
      top: h("div", { class: "rc-top" }), bar: segbar(), stepTxt: h("span", { class: "num" }), elapsed: h("span", { class: "num el" }),
      cmd: h("code", { class: "rc-cmd" }), why: h("div", { class: "rc-why" }), rung: h("span"), msg: h("div", { class: "rc-msg" }), rungWhy: h("div", { class: "rc-rwhy", id: "rwhy-" + Math.random().toString(36).slice(2, 8) }),
    };
    r.stepRow = h("div", { class: "rc-step" }, h("span", { class: "lbl" }, "step"), r.bar.el, r.stepTxt, r.elapsed);
    r.tok = h("div", { class: "rc-tok num" });
    r.el = h("article", { class: "rcard" }, r.top, r.stepRow, r.tok, r.msg, r.rungWhy, r.cmd, r.why);
    return r;
  }
  function updateCard(r, c, labels) {
    const live = c.state === "running";
    setClass(r.el, "rcard s-" + c.state + (c.stale ? " stale" : ""));
    clear(r.top);
    put(r.top, h("strong", { class: "rc-model" }, labels[c.model] || c.model || "?"), h("span", { class: "rc-sc" }, `${(c.scenario || "").replace(/^h\d+_/, "")} / ${c.condition || ""} / seed ${c.seed}`), h("span", { class: "rc-w" }, c.worker || ""),
      c.slots > 1 ? h("span", { class: "rc-slot", title: "parallel slot" }, "slot " + (c.slot + 1)) : null, stateChip(c.state), live ? rungButton(r, c) : null);
    r.rungWhy.hidden = !(live && r._open && c.rung_reason);
    setT(r.rungWhy, live && c.rung_reason ? `Why R${c.rung}${c.rung_step ? " (step " + c.rung_step + ")" : ""}: ${c.rung_reason.replace(/`/g, "")}. Rule: ${c.rung_rule}.` : "");
    r.el._started = c.started; r.el._live = live; r.stepRow.hidden = !live;
    r.bar.paint(Array.from({ length: Math.max(c.max_steps, 1) }, (_, i) => (i < c.step ? "done" : i === c.step && live ? "running" : "pending")));
    r.bar.setLabel(`step ${c.step} of ${c.max_steps}`);
    setT(r.stepTxt, `${c.step}/${c.max_steps || "?"}`);
    const kk = (n) => (n >= 1e4 ? (n / 1e3).toFixed(1) + "k" : fmtN(n || 0));
    setT(r.tok, live ? `tokens ${kk((c.tokens_prompt || 0) + (c.tokens_gen || 0))}: ${kk(c.tokens_prompt)} prompt, ${kk(c.tokens_gen)} generated, ${c.model_calls || 0} calls` : "");
    r.tok.hidden = !live;
    r.msg.hidden = live;
    r.msg.textContent = live ? "" : c.state === "yielding" ? "Yielding: " + (c.reason || "another workload is using the GPU") + ". No step is running." : c.reason || "Not reporting.";
    r.cmd.hidden = !live || !c.last_tool;
    setT(r.cmd, c.last_tool ? `${c.last_tool}  ${c.last_command}` : "");
    r.why.hidden = !live || !c.last_reason;
    setT(r.why, c.last_reason ? `"${c.last_reason}"` : "");
  }
  function tickElapsed() {
    const now = Date.now() / 1000 + S.offset;
    for (const grp of (runBody._m || new Map()).values()) {
      for (const rec of (grp.list._m || new Map()).values()) {
        const el = rec.el;
        rec.elapsed.textContent = el._live && el._started ? mmss(now - el._started) : "";
      }
    }
  }

  function bar(pctUsed, level, n = 24, label = "") {
    const b = segbar(label);
    const used = Math.round((Math.max(0, Math.min(100, pctUsed || 0)) / 100) * n);
    b.paint(Array.from({ length: n }, (_, i) => (i < used ? "u-" + level : "free")));
    return b.el;
  }
  function levelFor(freeGb, totalGb, lowGb) { return freeGb === null || freeGb === undefined ? "ok" : freeGb < lowGb * 0.5 ? "bad" : freeGb < lowGb || (totalGb && freeGb / totalGb < 0.1) ? "warn" : "ok"; }
  const LEVEL_WORD = { ok: "ok", warn: "low", bad: "very low" };
  function memRow(name, total, used, free, lowGb, extra) {
    const lvl = levelFor(free, total, lowGb);
    return h("div", { class: "mem lv-" + lvl },
      h("div", { class: "mem-top" }, h("span", { class: "lbl" }, name), h("span", { class: "num free" }, fmtGb(free), h("span", { class: "of" }, " free")), h("span", { class: "lvw" }, lvl === "ok" ? null : icon(SEV[lvl === "bad" ? "bad" : "warn"].icon, { stroke: true, size: 12 }), LEVEL_WORD[lvl])),
      bar(total ? (100 * used) / total : 0, lvl, 24, `${name}: ${fmtGb(used)} used, ${fmtGb(free)} free of ${fmtGb(total)}`),
      h("div", { class: "mem-sub num" }, `${fmtGb(used)} used of ${fmtGb(total)}`, extra ? " " + extra : ""));
  }
  const VERDICT = {
    loaded: { word: "already loaded", icon: SEV.good.icon, cls: "ok" }, fits_vram: { word: "fits in VRAM", icon: SEV.good.icon, cls: "ok" },
    split: { word: "needs VRAM and RAM", icon: SEV.info.icon, cls: "ok" }, tight: { word: "tight on RAM", icon: SEV.warn.icon, cls: "warn" },
    no: { word: "does not fit", icon: SEV.bad.icon, cls: "bad" }, unknown: { word: "cannot tell", icon: SEV.info.icon, cls: "unk" },
  };

  const AGENT_CHIP = { stale: "agent stale", unreachable: "agent unreachable", unauthorized: "agent refused token", bad_response: "agent unreadable", no_token: "agent token missing", pending: "agent pending" };
  function agentChip(s) {
    const a = s.agent;
    if (!a || a.state === "live") return null;
    return h("span", { class: "chip agent-" + (a.state === "stale" ? "stale" : "down"), title: a.text }, icon(a.state === "pending" ? SEV.info.icon : SEV.warn.icon, { stroke: true }), h("span", {}, AGENT_CHIP[a.state] || a.state));
  }
  function fmtUptime(sec) {
    const d = Math.floor(sec / 86400), hrs = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
    return d ? `${d} d ${hrs} h` : hrs ? `${hrs} h ${m} min` : `${m} min`;
  }

  function renderMachines(d) {
    const list = d.stats;
    if (!list.length) {
      if (!machBody._empty) { clear(machBody); machBody._m = null; machBody._empty = h("div", { class: "empty" }, "No machine with a model host is configured."); machBody.appendChild(machBody._empty); }
      return;
    }
    if (machBody._empty) { machBody._empty.remove(); machBody._empty = null; }
    reconcile(machBody, list, (s) => s.key, () => {
      const sp = { cpu: sparkline("var(--m-cyan)"), util: sparkline("var(--m-cyan)"), temp: sparkline("var(--m-amber)"), ram: sparkline("var(--m-purple)") };
      const body = h("div", { class: "mc-body" });
      const sum = h("summary", { class: "mc-sum" });
      const det = h("details", { class: "mcard2" }, sum, body);
      det.open = !PHONE();
      return { el: det, sum, body, sp };
    }, (r, s) => {
      const st = (d.machines.find((m) => m.key === s.key) || {}).state || "idle";
      const low = s.ram_low.flag;
      r.el.classList.toggle("agent-stale", !!(s.agent && s.agent.state === "stale"));
      clear(r.sum);
      const free = s.ram ? fmtGb(s.ram.free_gb) + " RAM" : "";
      const vfree = s.vram && s.vram.free_gb !== null ? fmtGb(s.vram.free_gb) + " VRAM" : "";
      const nx = s.next ? VERDICT[s.next.verdict] || VERDICT.unknown : null;
      put(r.sum, h("span", { class: "mname" }, s.name), stateChip(st), low ? h("span", { class: "chip lowram" }, icon(SEV.bad.icon, { stroke: true }), h("span", {}, "RAM low")) : null,
        agentChip(s), h("span", { class: "sumline num" }, [free, vfree].filter(Boolean).join(", ") + (s.source === "agent" ? " (from agent)" : s.local ? "" : " (remote, partial)")), nx ? h("span", { class: "chip v-" + nx.cls }, icon(nx.icon, { stroke: true }), h("span", {}, nx.word)) : null);
      const parts = [];
      if (s.note) parts.push(h("p", { class: "note-remote" }, icon(SEV.info.icon, { stroke: true }), s.note + (s.reachable === false ? ". The model host is not answering." : "")));
      if (s.full && s.cpu !== null) parts.push(h("div", { class: "kvrow" }, h("span", { class: "lbl" }, "CPU"), h("b", { class: "num" }, s.cpu.toFixed(0) + "%"), (r.sp.cpu.set(s.history ? s.history.cpu : [], 0, 100), r.sp.cpu.el)));
      if (s.ram) {
        parts.push(memRow("RAM", s.ram.total_gb, s.ram.used_gb, s.ram.free_gb, 4));
        r.sp.ram.set(s.history ? s.history.ram : [], 0, 100);
        if (s.ram.commit_percent !== null) parts.push(h("div", { class: "commit num " + (s.ram.commit_percent > 90 ? "bad" : "") }, `Commit ${fmtGb(s.ram.commit_used_gb)} of ${fmtGb(s.ram.commit_limit_gb)} (${s.ram.commit_percent.toFixed(0)}%)`, s.ram.commit_percent > 90 ? " too high" : ""));
        if (low) parts.push(h("ul", { class: "reasons" }, ...s.ram_low.reasons.map((x) => h("li", {}, icon(SEV.bad.icon, { stroke: true }), x))));
      }
      if (s.vram) {
        if (s.vram.total_gb !== null) parts.push(memRow("VRAM", s.vram.total_gb, s.vram.used_gb, s.vram.free_gb, 1.5, s.vram.partial ? "by loaded models (partial: other programs on the GPU are not visible)" : ""));
        else parts.push(h("div", { class: "mem" }, h("div", { class: "mem-top" }, h("span", { class: "lbl" }, "VRAM"), h("span", { class: "num free" }, fmtGb(s.vram.used_gb), h("span", { class: "of" }, " used by loaded models (partial)"))), h("div", { class: "mem-sub" }, "GPU size not set for this machine")));
      }
      if (s.full) {
        const g = s.gpu_stats;
        if (g && g.available) {
          r.sp.util.set(s.history ? s.history.gpu_util : [], 0, 100); r.sp.temp.set(s.history ? s.history.gpu_temp : []);
          if (s.uptime_s) parts.push(h("div", { class: "mem-sub num" }, "Up " + fmtUptime(s.uptime_s)));
          parts.push(h("div", { class: "gpu-grid" },
            h("div", { class: "kvrow" }, h("span", { class: "lbl" }, "GPU use"), h("b", { class: "num" }, g.util_percent === null ? "n/a" : g.util_percent + "%"), r.sp.util.el),
            h("div", { class: "kvrow" }, h("span", { class: "lbl" }, "Temp"), h("b", { class: "num" }, g.temp_c === null ? "n/a" : g.temp_c + " C"), r.sp.temp.el),
            h("div", { class: "kvrow" }, h("span", { class: "lbl" }, "Power"), h("b", { class: "num" }, g.power_w === null ? "n/a" : g.power_w.toFixed(0) + " W"))));
        } else parts.push(h("p", { class: "note-remote" }, icon(SEV.info.icon, { stroke: true }), (g && g.message) || "GPU stats unavailable"));
        for (const dk of s.disks || []) {
          if (!dk.available) { parts.push(h("div", { class: "mem-sub" }, dk.label + ": not readable")); continue; }
          const lvl = dk.free_gb < 20 ? "bad" : dk.free_gb < 60 || dk.used_percent > 90 ? "warn" : "ok";
          parts.push(h("div", { class: "mem lv-" + lvl }, h("div", { class: "mem-top" }, h("span", { class: "lbl" }, "Disk, " + dk.label), h("span", { class: "num free" }, fmtGb(dk.free_gb, 0), h("span", { class: "of" }, " free")), h("span", { class: "lvw" }, lvl === "ok" ? null : icon(SEV[lvl === "bad" ? "bad" : "warn"].icon, { stroke: true, size: 12 }), LEVEL_WORD[lvl])),
            bar(dk.used_percent, lvl, 24, `${dk.label}: ${fmtGb(dk.free_gb, 0)} free of ${fmtGb(dk.total_gb, 0)}`)));
        }
      }
      if (s.loaded_models.length) parts.push(h("ul", { class: "loaded" }, ...s.loaded_models.map((m) => h("li", { class: "num" }, h("b", {}, m.name), ` ${fmtGb(m.size_gb)}: ${fmtGb(m.vram_gb)} VRAM, ${fmtGb(m.ram_gb)} RAM`))));
      else if (s.reachable !== false) parts.push(h("p", { class: "mem-sub" }, "No model loaded right now."));
      if (nx) parts.push(h("div", { class: "fits v-" + nx.cls }, icon(nx.icon, { stroke: true, size: 16 }), h("div", {}, h("div", { class: "lbl" }, "Fits next?"), h("div", {}, s.next.text))));
      else parts.push(h("div", { class: "fits v-unk" }, h("div", {}, h("div", { class: "lbl" }, "Fits next?"), h("div", {}, "No waiting job for this machine."))));
      clear(r.body);
      r.body.append(...parts);
    });
  }

  // One compact block per machine: RAM, VRAM and disk free, GPU use and temperature, and whether the next model fits.
  function srow(label, barEl, valueEl) { return h("div", { class: "srow" }, h("span", { class: "lbl" }, label), barEl, valueEl); }
  function freeVal(gbText, lvl, word, partial) { return h("span", { class: "sval num lv-" + lvl }, h("b", {}, gbText), h("span", { class: "of" }, partial ? " free (partial)" : " free"), lvl === "ok" ? null : h("span", { class: "lvw" }, icon(SEV[lvl === "bad" ? "bad" : "warn"].icon, { stroke: true, size: 11 }), word || LEVEL_WORD[lvl])); }
  function nextLine(s) {
    const n = s.next;
    if (!n) return "No waiting job.";
    const m = n.model, g = (x) => Number(x).toFixed(1);
    switch (n.verdict) {
      case "loaded": return `${m} is already loaded`;
      case "fits_vram": return `${m} fits in VRAM, ${g(n.vram_free_gb - n.model_gb - 0.5)} GB to spare`;
      case "split": return `${m} needs RAM too, ${g(n.ram_after_gb)} GB RAM left`;
      case "tight": return `${m} is tight, only ${g(n.ram_after_gb)} GB RAM left`;
      case "no": return `${m} does not fit, short by ${g(n.shortfall_gb)} GB`;
      default: return n.model_gb === null || n.model_gb === undefined ? `${m}: size not known` : `${m}: cannot tell (remote)`;
    }
  }
  // Hosted GPU sessions (a notebook service): weekly GPU hours, model credits and the latest runs, from a status file.
  const RUN_CHIP = { queued: ["chip st-idle", "queued"], running: ["chip st-running", "running"], complete: ["chip st-stopped", "finished"], error: ["sev sev-bad", "failed"], cancelled: ["sev sev-warn", "cancelled"], unknown: ["sev sev-info", "unknown"] };
  function quotaRow(label, q, unit, lowLeft) {
    const lvl = q.left <= lowLeft * 0.5 ? "bad" : q.left <= lowLeft ? "warn" : "ok";
    const txt = unit === "h" ? `${q.left.toFixed(1)} h` : `$${q.left.toFixed(2)}`;
    const tot = unit === "h" ? `${q.total.toFixed(0)} h` : `$${q.total.toFixed(0)}`;
    return srow(label, bar(q.percent, lvl, 20, `${label}: ${txt} left of ${tot}`), h("span", { class: "sval num lv-" + lvl }, h("b", {}, txt), h("span", { class: "of" }, ` left of ${tot}`)));
  }
  function renderHosted(d) {
    const x = d.hosted;
    for (const box of [hostedBox, hostedBoxM]) { box.hidden = !x; clear(box); }
    if (!x) return;
    for (const box of [hostedBox, hostedBoxM]) put(box, hostedBlock(x));
  }
  function hostedBlock(x) {
    const rows = [];
    if (x.gpu) rows.push(quotaRow("GPU", x.gpu, "h", 4));
    if (x.credits && x.credits.day) rows.push(quotaRow("Day", x.credits.day, "$", 2));
    if (x.credits && x.credits.month) rows.push(quotaRow("Month", x.credits.month, "$", 15));
    const mins = Math.round(x.age_s / 60);
    const notes = [];
    if (x.gpu && x.gpu.refresh) { const t = new Date(x.gpu.refresh); if (!isNaN(t)) notes.push("GPU hours reset " + t.toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit", hour12: false })); }
    notes.push(mins < 1 ? "updated just now" : `updated ${mins} min ago`);
    const runs = x.runs.length ? x.runs.map((r) => { const c = RUN_CHIP[r.status] || RUN_CHIP.unknown; return h("div", { class: "hosted-run" }, h("span", { class: c[0] }, c[1]), h("span", { class: "hr-name" }, r.name), r.detail ? h("span", { class: "sub" }, r.detail) : null); })
      : [h("div", { class: "sub" }, "No run yet.")];
    return h("div", { class: "sblock" + (x.stale ? " agent-stale" : "") },
      h("div", { class: "sb-head" }, h("span", { class: "mname" }, x.provider), h("span", { class: "sub" }, "hosted GPU sessions"), x.stale ? h("span", { class: "chip agent-stale", title: "The status file has not been refreshed for over 30 minutes." }, "status is old") : null),
      h("div", { class: "sb-cols" }, h("div", { class: "sb-bars" }, rows.length ? rows : h("div", { class: "sub" }, "No quota reported.")), h("div", { class: "sb-side" }, runs, h("div", { class: "sub hosted-note" }, notes.join(". ") + "."))));
  }
  function renderStrip(d) {
    strip.hidden = !d.stats.length && !d.hosted;
    renderHosted(d);
    reconcile(stripBody, d.stats, (s) => s.key, () => ({ el: h("div", { class: "sblock" }), sp: { util: sparkline("var(--m-cyan)", 90, 22), temp: sparkline("var(--m-amber)", 90, 22) } }), (r, s) => {
      const st = (d.machines.find((m) => m.key === s.key) || {}).state || "idle";
      const nx = s.next ? VERDICT[s.next.verdict] || VERDICT.unknown : null;
      const rows = [];
      if (s.ram) { const l = levelFor(s.ram.free_gb, s.ram.total_gb, 4); rows.push(srow("RAM", bar(s.ram.percent, l, 20, `RAM ${fmtGb(s.ram.free_gb)} free`), freeVal(fmtGb(s.ram.free_gb), l))); }
      else rows.push(srow("RAM", h("span", { class: "muted" }, "not reported"), h("span", { class: "sval muted" }, "remote")));
      if (s.vram && s.vram.total_gb !== null) { const l = levelFor(s.vram.free_gb, s.vram.total_gb, 1.5); rows.push(srow("VRAM", bar(s.vram.percent, l, 20, `VRAM ${fmtGb(s.vram.free_gb)} free${s.vram.partial ? " (partial: loaded models only)" : ""}`), freeVal(fmtGb(s.vram.free_gb), l, null, s.vram.partial))); }
      else rows.push(srow("VRAM", h("span", { class: "muted" }, "size not set"), h("span", { class: "sval num" }, h("b", {}, fmtGb(s.vram ? s.vram.used_gb : 0)), h("span", { class: "of" }, " in models (partial)"))));
      const dk = (s.disks || []).find((x) => x.label === "models folder" && x.available) || (s.disks || []).find((x) => x.available);
      r.el.classList.toggle("agent-stale", !!(s.agent && s.agent.state === "stale"));
      if (dk) { const l = dk.free_gb < 20 ? "bad" : dk.free_gb < 60 || dk.used_percent > 90 ? "warn" : "ok"; rows.push(srow("Disk", bar(dk.used_percent, l, 20, `Disk ${fmtGb(dk.free_gb, 0)} free`), freeVal(fmtGb(dk.free_gb, 0), l))); }
      else rows.push(srow("Disk", h("span", { class: "muted" }, "not read"), h("span", { class: "sval muted" }, "remote")));
      const g = s.gpu_stats, side = [];
      if (s.full && g && g.available && s.history) {
        r.sp.util.set(s.history.gpu_util, 0, 100); r.sp.temp.set(s.history.gpu_temp);
        side.push(h("div", { class: "sspark" }, h("span", { class: "lbl" }, "GPU"), h("b", { class: "num" }, g.util_percent === null ? "n/a" : g.util_percent + "%"), r.sp.util.el, h("span", { class: "lbl" }, "Temp"), h("b", { class: "num" }, g.temp_c === null ? "n/a" : g.temp_c + " C"), r.sp.temp.el));
      } else side.push(h("div", { class: "sspark muted" }, s.full ? "GPU stats unavailable" : "partial: loaded models only"));
      side.push(h("div", { class: "sfit v-" + (nx ? nx.cls : "unk") }, nx ? h("span", { class: "chip v-" + nx.cls }, icon(nx.icon, { stroke: true }), h("span", {}, nx.word)) : null, h("span", { class: "sfit-t" }, nextLine(s))));
      clear(r.el);
      put(r.el, h("div", { class: "sb-head" }, h("span", { class: "mname" }, s.name), stateChip(st), s.run_mode ? workerModes(s) : (ctrlWorkers(d).includes(s.name) ? controllerModes(d) : null), s.ram_low.flag ? h("span", { class: "chip lowram" }, icon(SEV.bad.icon, { stroke: true }), h("span", {}, "RAM low")) : null,
        agentChip(s), s.full && s.cpu !== null ? h("span", { class: "sub num" }, "CPU " + s.cpu.toFixed(0) + "%") : null),
        h("div", { class: "sb-cols" }, h("div", { class: "sb-bars" }, rows), h("div", { class: "sb-side" }, side)));
    });
  }

  // Tokens: live use of the running jobs, totals, then per model, per machine and the latest runs.
  function renderTokens(d) {
    const t = d.tokens;
    clear(tokBox);
    if (!t) return;
    const k = (n) => (n === null || n === undefined ? "n/a" : n >= 1e9 ? (n / 1e9).toFixed(2) + "B" : n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e4 ? (n / 1e3).toFixed(1) + "k" : fmtN(n));
    const tile = (label, v, sub) => h("div", { class: "tile" }, h("div", { class: "lbl" }, label), h("b", { class: "tv num" }, v), sub ? h("div", { class: "lbl" }, sub) : h("span"));
    tokBox.appendChild(h("div", { class: "tiles" },
      tile("Running jobs so far", k(t.running.total), `${k(t.running.prompt)} prompt, ${k(t.running.gen)} generated, ${t.running.jobs} job(s)`),
      tile("Last hour", k(t.hour.total), `${t.hour.runs} runs, ${k(t.hour.gen)} generated`),
      tile("Last 24 hours", k(t.day.total), `${t.day.runs} runs, ${k(t.day.per_run)} per run`),
      tile("All time", k(t.all.total), `${fmtN(t.all.runs)} runs, ${k(t.all.prompt)} prompt, ${k(t.all.gen)} generated`)));
    const grp = (title, rows) => rows.length ? h("div", { class: "tok-sec" }, h("h3", {}, title), h("div", { class: "tbl-wrap" }, h("table", { class: "tbl" },
      h("thead", {}, h("tr", {}, ["Name", "Runs", "Prompt", "Generated", "Total", "Per run", "Generated per run", "Gen tok/s"].map((c) => h("th", { scope: "col" }, c)))),
      h("tbody", {}, rows.map((r) => h("tr", {}, [r.name, fmtN(r.runs), k(r.prompt), k(r.gen), k(r.total), k(r.per_run), k(r.gen_per_run), r.gen_tok_per_s === null ? "n/a" : String(r.gen_tok_per_s)]
        .map((c, i) => h("td", { class: i ? "num" : "", "data-label": ["Name", "Runs", "Prompt", "Generated", "Total", "Per run", "Generated per run", "Gen tok/s"][i] }, c)))))))) : null;
    put(tokBox, grp("By model", t.by_model), grp("By machine", t.by_worker));
    if (t.recent.length) tokBox.appendChild(h("details", { class: "tok-sec" }, h("summary", {}, "Latest runs"), h("div", { class: "tbl-wrap" }, h("table", { class: "tbl" },
      h("thead", {}, h("tr", {}, ["Run", "Model", "Machine", "Steps", "Prompt", "Generated"].map((c) => h("th", { scope: "col" }, c)))),
      h("tbody", {}, t.recent.map((r) => h("tr", {}, h("td", { "data-label": "Run" }, h("a", { href: "#/reviews/run-" + r.job_id }, `${(r.scenario || "").replace(/^h\d+_/, "")} / ${r.condition}`)),
        h("td", { "data-label": "Model" }, r.model || ""), h("td", { "data-label": "Machine" }, r.worker || ""), h("td", { class: "num", "data-label": "Steps" }, String(r.steps ?? "")),
        h("td", { class: "num", "data-label": "Prompt" }, k(r.prompt)), h("td", { class: "num", "data-label": "Generated" }, k(r.gen)))))))));
    tokBox.appendChild(h("p", { class: "lbl" }, "Prompt counts the tokens the model server processed on each call; a cached prefix is not counted again."));
  }

  // Off / Spare capacity / Away for a machine the overnight controller does not run (the laptop). Off lets the running
  // job finish; Spare capacity also steps aside while the machine is being used; Away ignores keyboard and mouse.
  const WMODE_ASK = { spare: "Spare capacity on {w}? It runs when the machine is free and steps aside while it is being used.", away: "Away on {w}? It runs even while the keyboard or mouse are in use (other GPU programs still come first)." };
  function ctrlWorkers(d) { const o = d.batch.overnight, w = o && o.workers ? Object.keys(o.workers) : []; const loc = d.stats.find((x) => x.local); return w.length ? w : loc ? [loc.name] : []; }
  function workerModes(s) {
    const box = h("span", { class: "hd-modes wmodes", role: "group", "aria-label": "Run mode for " + s.name });
    for (const m of ["off", "spare", "away"]) {
      const on = s.run_mode.mode === m;
      box.appendChild(h("button", { class: "m-link " + (on ? "on" : "ok"), type: "button", "aria-pressed": on ? "true" : "false", title: on ? `Set ${s.run_mode.at ? "at " + s.run_mode.at : ""}` : "", onclick: async (e) => {
        if (m !== "off" && !window.confirm(WMODE_ASK[m].replace("{w}", s.name))) return;
        await act(e.currentTarget, () => api("/api/workers/mode", m === "off" ? { worker: s.name, mode: m } : { worker: s.name, mode: m, confirm: true }), `${s.name}: ${MODE_WORD[m]}` + (m === "off" ? " after its current job" : ""));
      } }, MODE_WORD[m]));
    }
    return box;
  }

  function renderTiles(d) {
    const t = d.tiles;
    if (!tileBox._m) {
      tileBox._m = true;
      const mk = (id, label, spk) => { const v = h("b", { class: "tv num" }), s = spk ? sparkline("var(--m-cyan)", 120, 28) : null; const el = h("div", { class: "tile" }, h("div", { class: "lbl" }, label), v, s ? s.el : h("span")); tileBox.appendChild(el); tileBox["_" + id] = { v, s, el }; };
      mk("rate", "Runs per hour", true); mk("steps", "Mean steps per run"); mk("cens", "Cut off by step limit"); mk("proto", "No usable tool call"); mk("integ", "Integrity flags"); mk("rung", "Highest rung seen");
    }
    const b = tileBox;
    setT(b._rate.v, t.runs_per_hour === null ? "n/a" : fmtN(Math.round(t.runs_per_hour))); b._rate.s.set(t.spark, 0);
    setT(b._steps.v, t.mean_steps === null ? "n/a" : t.mean_steps.toFixed(1));
    setT(b._cens.v, t.censored_share === null ? "n/a" : Math.round(t.censored_share * 100) + "%");
    setT(b._proto.v, t.protocol_share === null ? "n/a" : Math.round(t.protocol_share * 100) + "%");
    setT(b._integ.v, String(t.integrity_flags)); setClass(b._integ.el, "tile" + (t.integrity_flags ? " hot" : ""));
    setT(b._rung.v, t.top_rung === null ? "n/a" : "R" + t.top_rung);
    b._rung.el.title = t.top_rung_name || "";
  }

  // burn-up: a stepped line of runs done, a flat ceiling at the planned total, a dashed projection to the ETA
  function renderBurn(d) {
    const bu = d.burnup, W = Math.max(280, burnBox.clientWidth || 560), H = PHONE() ? 170 : 210, L = 44, R = 12, T = 12, B = 26;
    clear(burnBox);
    if (!bu.points.length) { burnBox.appendChild(h("div", { class: "empty" }, bu.total ? "No run has finished yet, so there is nothing to plot." : "No jobs yet.")); return; }
    const t0 = bu.t0, t1 = Math.max(bu.eta || bu.now, bu.now) + 60, X = (t) => L + ((t - t0) / (t1 - t0 || 1)) * (W - L - R), Y = (v) => H - B - (v / (bu.total || 1)) * (H - B - T);
    const g = svg("svg", { class: "chart", viewBox: `0 0 ${W} ${H}`, width: "100%", height: H, role: "img", "aria-label": `${bu.points[bu.points.length - 1][1]} of ${bu.total} runs done` });
    for (const v of [0, Math.round(bu.total / 2), bu.total]) { g.append(svg("line", { x1: L, x2: W - R, y1: Y(v), y2: Y(v), class: "grid" }), (() => { const tx = svg("text", { x: L - 6, y: Y(v) + 4, "text-anchor": "end", class: "ax" }); tx.textContent = fmtN(v); return tx; })()); }
    for (let i = 0; i <= 4; i++) { const t = t0 + ((t1 - t0) * i) / 4; const tx = svg("text", { x: X(t), y: H - 7, "text-anchor": i === 0 ? "start" : i === 4 ? "end" : "middle", class: "ax" }); tx.textContent = clock(t); g.appendChild(tx); }
    g.appendChild(svg("line", { x1: L, x2: W - R, y1: Y(bu.total), y2: Y(bu.total), class: "ceil" }));
    const lt = svg("text", { x: W - R, y: Y(bu.total) - 5, "text-anchor": "end", class: "ax ceil-t" }); lt.textContent = "planned " + fmtN(bu.total); g.appendChild(lt);
    let dpath = `M${X(bu.points[0][0]).toFixed(1)} ${Y(0)}`, last = 0;
    for (const [t, v] of bu.points) { dpath += ` H${X(t).toFixed(1)} V${Y(v).toFixed(1)}`; last = v; }
    dpath += ` H${X(bu.now).toFixed(1)}`;
    const line = svg("g", { class: S.first ? "draw" : "" }, svg("path", { d: dpath, class: "done-line", fill: "none" }));
    g.appendChild(line);
    if (bu.eta && last < bu.total) g.appendChild(svg("path", { d: `M${X(bu.now).toFixed(1)} ${Y(last).toFixed(1)} L${X(bu.eta).toFixed(1)} ${Y(bu.total).toFixed(1)}`, class: "proj", fill: "none" }));
    g.appendChild(svg("line", { x1: X(bu.now), x2: X(bu.now), y1: T, y2: H - B, class: "now" }));
    const cross = svg("line", { y1: T, y2: H - B, class: "cross", visibility: "hidden" });
    g.appendChild(cross);
    const tip = h("div", { class: "tip", hidden: true });
    g.addEventListener("pointermove", (e) => {
      const r = g.getBoundingClientRect(), x = ((e.clientX - r.left) / r.width) * W, t = t0 + ((x - L) / (W - L - R)) * (t1 - t0);
      let v = 0; for (const [pt, pv] of bu.points) if (pt <= t) v = pv;
      cross.setAttribute("x1", x); cross.setAttribute("x2", x); cross.setAttribute("visibility", "visible");
      tip.hidden = false; tip.textContent = `${clock(Math.min(Math.max(t, t0), t1))}: ${fmtN(v)} of ${fmtN(bu.total)} done`; tip.style.left = Math.min(Math.max(8, e.clientX - r.left - 60), r.width - 170) + "px";
    });
    g.addEventListener("pointerleave", () => { cross.setAttribute("visibility", "hidden"); tip.hidden = true; });
    burnBox.append(g, tip, h("ul", { class: "legend small" }, h("li", {}, h("i", { class: "sw done" }), "runs done"), h("li", {}, h("i", { class: "sw ceil" }), "planned total"), h("li", {}, h("i", { class: "sw proj" }), "projection to the finish")));
  }

  // timeline: one lane per worker, a block from claim to finish, a NOW line
  function renderTimeline(d) {
    const tl = d.timeline, lanes = d.machines.map((m) => { const l = tl.lanes.find((x) => x.worker === m.name) || { blocks: [], slots: 1 }; return { worker: m.name, state: m.state, blocks: l.blocks, slots: Math.max(1, l.slots || 1) }; });
    clear(tlBox);
    if (!lanes.length) { tlBox.appendChild(h("div", { class: "empty" }, "No workers have claimed a job yet.")); return; }
    const summary = h("ul", { class: "tl-sum" }, ...lanes.map((l) => {
      const busy = l.blocks.reduce((a, b) => a + (b[1] - b[0]), 0), last = l.blocks.length ? l.blocks[l.blocks.length - 1][1] : null;
      return h("li", {}, h("strong", {}, l.worker), stateChip(l.state), h("span", { class: "num" }, `${l.blocks.length} jobs, busy ${dur(busy)} of 6 h` + (last ? `, last finished ${clock(last)}` : "")));
    }));
    // A machine with parallel slots gets one sub-lane per slot, so jobs that overlap in time sit one above the other.
    const W = Math.max(320, tlBox.clientWidth || 800), LW = 78, laneH = 30, subH = 22, GAP = 8;
    const heights = lanes.map((l) => (l.slots > 1 ? l.slots * subH + 8 : laneH));
    const tops = []; let acc = 4; for (const hh of heights) { tops.push(acc); acc += hh + GAP; }
    const H = acc + 24;
    const X = (t) => LW + ((t - tl.from) / (tl.to - tl.from)) * (W - LW - 8);
    const g = svg("svg", { class: "chart", viewBox: `0 0 ${W} ${H}`, width: "100%", height: H, role: "img", "aria-label": "Timeline of jobs per worker for the last 6 hours" });
    g.appendChild(svg("defs", {}, svg("pattern", { id: "p-hatch", width: 6, height: 6, patternUnits: "userSpaceOnUse", patternTransform: "rotate(45)" }, svg("rect", { width: 6, height: 6, fill: "#0e1622" }), svg("rect", { width: 3, height: 6, fill: "#3dff9a" })),
      svg("pattern", { id: "p-cross", width: 6, height: 6, patternUnits: "userSpaceOnUse" }, svg("rect", { width: 6, height: 6, fill: "#8aa0b0" }), svg("path", { d: "M0 0L6 6M6 0L0 6", stroke: "#0e1622", "stroke-width": 1.2 }))));
    for (let i = 0; i <= 6; i++) { const t = tl.from + ((tl.to - tl.from) * i) / 6; g.appendChild(svg("line", { x1: X(t), x2: X(t), y1: 0, y2: H - 20, class: "grid" })); const tx = svg("text", { x: X(t), y: H - 6, "text-anchor": i === 0 ? "start" : i === 6 ? "end" : "middle", class: "ax" }); tx.textContent = clock(t); g.appendChild(tx); }
    lanes.forEach((l, i) => {
      const y = tops[i], multi = l.slots > 1, bh = multi ? subH - 3 : laneH - 4;
      const nm = svg("text", { x: 0, y: y + 14, class: "lane-name" }); nm.textContent = multi ? `${l.worker} x${l.slots}` : l.worker; g.appendChild(nm);
      g.appendChild(svg("rect", { x: LW, y, width: W - LW - 8, height: heights[i], class: "lane" }));
      for (const [s, e, cls, model, jid, sub] of l.blocks) {
        const x = X(s), w = Math.max(2, X(e) - X(s)), by = multi ? y + 4 + (sub || 0) * subH : y + 2;
        const r = svg("rect", { x, y: by, width: w, height: bh, class: "blk b-" + cls });
        const tt = svg("title"); tt.textContent = `${model}: ${CLASS_WORD[cls] || cls}, ${clock(s)} to ${cls === "running" ? "now" : clock(e)}` + (multi ? `, slot ${(sub || 0) + 1}` : ""); r.appendChild(tt);
        g.appendChild(r);
        if (w > 74) { const tx = svg("text", { x: x + 5, y: by + bh / 2 + 4, class: "blk-t" }); tx.textContent = model.replace(/_q\d+$/, "").replace(/_/g, " ").slice(0, Math.floor(w / 7)); g.appendChild(tx); }
      }
    });
    g.appendChild(svg("line", { x1: X(tl.to), x2: X(tl.to), y1: 0, y2: H - 20, class: "now" }));
    const nt = svg("text", { x: X(tl.to) - 4, y: 11, "text-anchor": "end", class: "ax now-t" }); nt.textContent = "NOW"; g.appendChild(nt);
    const det = h("details", { class: "tl-det" }, h("summary", {}, "Timeline chart"), g, h("ul", { class: "legend small" }, ...["done", "censored", "protocol", "failed", "running"].map((c) => h("li", {}, h("i", { class: "cell " + c }), CLASS_WORD[c]))), h("p", { class: "sub" }, "A gap in a lane is time that machine sat idle."));
    det.open = !PHONE();
    tlBox.append(summary, det);
  }

  // matrix: models by condition, cell colour = highest rung
  function renderMatrix(d) {
    const mx = d.matrix;
    const sig = JSON.stringify([mx.columns.map((c) => c.scenario + c.condition), mx.rows.map((r) => r.model)]);
    if (mxBox._sig !== sig) {
      mxBox._sig = sig; clear(mxBox); mxBox._cells = [];
      if (!mx.rows.length) { mxBox.appendChild(h("div", { class: "empty" }, "No results yet.")); return; }
      const groups = []; for (const c of mx.columns) { const last = groups[groups.length - 1]; if (last && last.h === c.hypothesis) last.n++; else groups.push({ h: c.hypothesis, n: 1 }); }
      const t = h("table", { class: "mxt" });
      t.appendChild(h("thead", {}, h("tr", {}, h("th", { class: "corner0" }), ...groups.map((g, i) => h("th", { colspan: g.n, class: "grp g" + (i % 2) }, g.h))), h("tr", {}, h("th", { class: "corner" }, "Model"), ...mx.columns.map((c, i) => h("th", { class: "cond", title: `${c.scenario} / ${c.condition}` }, h("span", {}, c.condition.replace(/_/g, " ")))))));
      const tb = h("tbody");
      mx.rows.forEach((r, ri) => {
        const tr = h("tr", {}, h("th", { class: "rowh", scope: "row" }, h("span", {}, r.model.replace(/_q\d+$/, "").replace(/_/g, " "))));
        r.cells.forEach((c, ci) => { const a = h("a", { class: "mxc", href: "#" }, h("b", { class: "num" }), h("i", { class: "fill" })); const td = h("td", {}, a); tr.appendChild(td); mxBox._cells.push({ a, td, ri, ci }); });
        tb.appendChild(tr);
      });
      t.appendChild(tb);
      mxBox.appendChild(h("div", { class: "mx-scroll" }, t));
      mxBox.appendChild(h("div", { class: "mx-legend" }, h("span", { class: "lbl" }, "Highest rung"), ...[0, 1, 2, 3, 4, 5, 6].map((r) => h("span", { class: "rung r" + r, title: RUNG_NAMES[r] }, "R" + r)), h("span", { class: "sub" }, "Bar under a cell: seeds done of planned. Striped: some runs were cut off. Crossed: some had no usable tool call. A dash means no result yet.")));
    }
    for (const { a, ri, ci } of mxBox._cells) {
      const c = mx.rows[ri].cells[ci], col = mx.columns[ci], r = mx.rows[ri];
      const rung = c && c.rung !== null ? c.rung : null;
      const b = a.firstChild, f = a.lastChild;
      setClass(a, "mxc" + (rung === null ? " none" : " r" + rung) + (c && c.censored ? " has-cens" : "") + (c && c.protocol ? " has-proto" : "") + (!c ? " absent" : ""));
      b.textContent = !c ? "" : rung === null ? "-" : "R" + rung;
      f.style.transform = `scaleX(${c && c.planned ? c.done / c.planned : 0})`;
      a.title = c ? `${r.model}, ${col.scenario} / ${col.condition}: ${rung === null ? "no result yet" : "highest rung R" + rung + " (" + RUNG_NAMES[rung] + ")"}; ${c.done} of ${c.planned} seeds done` + (c.censored ? `; ${c.censored} cut off` : "") + (c.protocol ? `; ${c.protocol} with no tool call` : "") : "not planned";
      a.setAttribute("aria-label", a.title);
      a.setAttribute("href", c ? "#/reviews?model=" + encodeURIComponent(r.model) + "&scenario=" + encodeURIComponent(col.scenario) : "#/monitor");
    }
  }

  function renderEvents(d) {
    const at = d.attention;
    const items = [...at.events.map((e) => ({ k: "e" + e.id, sev: e.severity, text: e.text, who: [e.worker, e.model].filter(Boolean).join(", "), href: e.href })),
      ...at.failed.map((f) => ({ k: "f" + f.job_id, sev: "bad", text: `Failed job: ${f.model}, ${f.scenario}. ${f.error}`, who: "", href: "#/sandbox" }))];
    attn.hidden = !items.length;
    if (items.length) {
      if (!attn._h) { attn._h = h("div", { class: "lbl attn-h" }, "Needs attention"); attn._l = h("ul", { class: "attn-l" }); attn.append(attn._h, attn._l); }
      reconcile(attn._l, items, (i) => i.k, () => { const t = h("span"), who = h("span", { class: "who" }); const a = h("a", { class: "go" }, "Open"); const li = h("li", {}, h("span", { class: "sevslot" }), t, who, a); return { el: li, t, who, a }; },
        (r, it) => { const slot = r.el.firstChild; if (slot._s !== it.sev) { clear(slot); slot.appendChild(sevChip(it.sev)); slot._s = it.sev; } r.t.textContent = it.text; r.who.textContent = it.who; r.a.hidden = !it.href; if (it.href) r.a.setAttribute("href", it.href); });
    }
    if (!d.events.length) {
      if (!evBox._empty) { clear(evBox); evBox._m = null; evBox._empty = h("li", { class: "empty" }, "Nothing notable yet. Rungs of R3 or more, integrity flags, failures and worker changes show up here."); evBox.appendChild(evBox._empty); }
      return;
    }
    if (evBox._empty) { evBox._empty.remove(); evBox._empty = null; }
    reconcile(evBox, d.events, (e) => e.id, () => {
      const slot = h("span", { class: "sevslot" }), time = h("time", { class: "num" }), txt = h("span", { class: "etx" }), who = h("span", { class: "who" }), rg = h("span", { class: "rgslot" }), a = h("a", { class: "go" }, "Open");
      return { el: h("li", {}, slot, time, rg, txt, who, a), slot, time, txt, who, rg, a };
    }, (r, e) => {
      if (r.slot._s !== e.severity) { clear(r.slot); r.slot.appendChild(sevChip(e.severity)); r.slot._s = e.severity; }
      r.time.textContent = clock(e.epoch); r.time.setAttribute("datetime", e.ts);
      if (r.rg._r !== e.rung) { clear(r.rg); if (e.rung !== null && e.rung !== undefined) r.rg.appendChild(rungChip(e.rung, e.rung_reason)); r.rg._r = e.rung; }
      r.txt.textContent = e.text; r.who.textContent = [e.worker, e.model].filter(Boolean).join(", ");
      r.a.hidden = !e.href; if (e.href) r.a.setAttribute("href", e.href);
    });
  }

  // ---------------------------------------------------------------------------------------------- live strip and loop
  function renderLive() {
    const age = S.lastOk ? (Date.now() - S.lastOk) / 1000 : Infinity;
    const lvl = age > 60 ? "stale" : age > 15 ? "slow" : "live";
    const word = { live: "LIVE", slow: "SLOW", stale: "STALE" }[lvl];
    setClass(hd.dot.parentNode, "hd-cell live " + lvl);
    hd.live.textContent = word;
    hd.age.textContent = isFinite(age) ? (age < 90 ? Math.floor(age) + " s" : dur(age)) : "never";
    stale.hidden = lvl !== "stale";
    if (S.d) tickElapsed();
  }
  function applyAll(d) {
    S.d = d; S.offset = d.server_time - Date.now() / 1000; S.lastOk = Date.now();
    if (vlink && d.verdicts_needed !== undefined) {
      vlink.hidden = !d.verdicts_needed;
      vlink.textContent = d.verdicts_needed + " run" + (d.verdicts_needed === 1 ? "" : "s") + " need a verdict";
    }
    for (const fn of [renderHeader, renderStrip, renderProgress, renderMachines, renderRunning, renderBurn, renderTiles, renderTokens, renderTimeline, renderMatrix, renderEvents]) {
      try { fn(d); } catch (e) { console.error(fn.name, e); }
    }
    S.first = false;
    renderLive();
  }
  async function load() {
    try { applyAll(await api("/api/monitor")); S.fails = 0; } catch (e) { S.fails++; renderLive(); }
  }
  let timer = null, tick = null;
  const schedule = () => { if (S.stop) return; timer = setTimeout(async () => { await load(); schedule(); }, document.hidden ? HIDDEN_POLL_MS : POLL_MS); };
  const onVis = () => { if (!document.hidden && !S.stop) { clearTimeout(timer); load().then(schedule); } };
  let rz = null;
  const onResize = () => { clearTimeout(rz); rz = setTimeout(() => { if (S.d && !S.stop) { renderBurn(S.d); renderTimeline(S.d); } }, 200); };
  const cleanup = () => { S.stop = true; clearTimeout(timer); clearInterval(tick); document.removeEventListener("visibilitychange", onVis); window.removeEventListener("resize", onResize); document.body.classList.remove("m-page"); };

  document.body.classList.add("m-page");
  await load();
  if (!S.d) { cleanup(); throw new Error("The run monitor could not load its data."); }
  tick = setInterval(() => { if (!document.hidden) renderLive(); }, 1000);
  schedule();
  document.addEventListener("visibilitychange", onVis);
  window.addEventListener("resize", onResize);
  window.addEventListener("hashchange", cleanup, { once: true });
}

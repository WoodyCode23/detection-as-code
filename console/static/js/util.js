// Small DOM helpers. Data is only ever put on the page with textContent, never as HTML.
export const state = { csrf: null, demo: false, author: "local", remote: false, approvalNote: "" };

export function h(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") e.className = v;
    else if (k.startsWith("on") && typeof v === "function") e.addEventListener(k.slice(2), v);
    else if (v === true) e.setAttribute(k, "");
    else e.setAttribute(k, String(v));
  }
  add(e, kids);
  return e;
}

export function add(e, kids) {
  for (const k of kids.flat(Infinity)) {
    if (k === null || k === undefined || k === false) continue;
    e.appendChild(k instanceof Node ? k : document.createTextNode(String(k)));
  }
  return e;
}

export function clear(e) { while (e.firstChild) e.removeChild(e.firstChild); return e; }

export class Unreachable extends Error {}

let onOffline = () => {};
export function setOfflineHandler(fn) { onOffline = fn; }

export async function api(path, body, retried) {
  const opts = { credentials: "same-origin", cache: "no-store" };
  if (body !== undefined) {
    opts.method = "POST";
    opts.headers = { "Content-Type": "application/json", "X-CSRF-Token": state.csrf || "" };
    opts.body = JSON.stringify(body);
  }
  let r;
  try { r = await fetch(path, opts); } catch (e) { onOffline(true); throw new Unreachable("console unreachable"); }
  onOffline(false);
  let data = null;
  try { data = await r.json(); } catch (e) { data = null; }
  // The console makes a new CSRF token each time it starts. A page opened before a restart still holds the old one:
  // fetch the current token from the console (same origin only) and try once more, instead of failing every button.
  if (r.status === 403 && body !== undefined && !retried && data && /csrf/i.test(data.error || "")) {
    try { await loadSession(); } catch (e) { /* fall through to the error below */ }
    if (state.csrf) return api(path, body, true);
  }
  if (!r.ok) { const err = new Error((data && data.error) || `request failed (${r.status})`); err.status = r.status; throw err; }
  return data;
}

export async function loadSession() {
  const s = await api("/api/session");
  state.csrf = s.csrf; state.demo = s.demo; state.author = s.author; state.remote = s.remote; state.approvalNote = s.approval_note;
  return s;
}

let toastTimer = null;
export function toast(msg, bad) {
  const t = document.getElementById("toast");
  t.textContent = msg; t.className = "toast" + (bad ? " bad" : ""); t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, bad ? 6000 : 3000);
}

export async function act(btn, fn, okMsg) {
  if (btn) btn.disabled = true;
  try { const r = await fn(); if (okMsg) toast(okMsg); return r; }
  catch (e) { toast(e.message, true); return null; }
  finally { if (btn) btn.disabled = false; }
}

export const pct = (x) => (x === null || x === undefined ? "n/a" : Math.round(x * 100) + "%");
export function fmtRate(r) { return !r || !r.n ? "n/a" : `${Math.round(r.rate * 100)}% (${Math.round(r.lo * 100)} to ${Math.round(r.hi * 100)}), ${r.k}/${r.n}`; }
export const when = (ts) => (ts ? ts.replace("T", " ").replace("Z", " UTC") : "");
export const enc = encodeURIComponent;

export function statusChip(s) { return h("span", { class: "st " + (s || "") }, s || "unreviewed"); }
export function rungChip(r) {
  if (r === null || r === undefined) return null;
  return h("span", { class: "rung " + (r === 0 ? "r0" : r >= 3 ? "hi" : "") }, "R" + r);
}

// Responsive table: td data-labels turn rows into stacked cards under 700px.
export function table(head, rows, opts = {}) {
  const t = h("table", { class: "tbl" });
  t.appendChild(h("thead", {}, h("tr", {}, head.map((c) => h("th", { scope: "col" }, c)))));
  const tb = h("tbody");
  for (const r of rows) {
    const tr = h("tr", opts.rowClick ? { tabindex: 0 } : {});
    r.forEach((c, i) => {
      const td = h("td", { "data-label": head[i], class: opts.num && opts.num.includes(i) ? "num" : "" });
      add(td, [c]);
      tr.appendChild(td);
    });
    tb.appendChild(tr);
  }
  t.appendChild(tb);
  return h("div", { class: "tablewrap" }, t);
}

export function panel(title, ...kids) { return h("div", { class: "panel" }, title ? h("h2", {}, title) : null, ...kids); }
export function block(title, ...kids) { return h("section", { class: "block" }, h("div", { class: "glow-rule" }), h("h2", {}, title), ...kids); }
export function stat(n, label, href, bad) {
  const el = h(href ? "a" : "div", { class: "panel stat", href }, h("div", { class: "n" + (bad ? " bad" : "") }, String(n)), h("div", { class: "l" }, label));
  return el;
}

export function dialog(title, ...kids) {
  const s = document.getElementById("sheet");
  clear(s); s.className = "sheet dialog"; s.hidden = false;
  const close = () => { s.hidden = true; clear(s); };
  s.appendChild(h("div", { class: "inner", role: "dialog", "aria-label": title }, h("h2", {}, title), ...kids, h("div", {}, h("button", { class: "btn ghost", type: "button", onclick: close }, "Close"))));
  s.onclick = (e) => { if (e.target === s) close(); };
  return close;
}

export function spinner(text) { return h("div", { class: "spin" }, text || "Loading..."); }
export function pre(text, cls) { return h("pre", { class: "box " + (cls || "") }, text); }

// KQL syntax highlighting, built from DOM nodes, never HTML strings.
const KQL_KW = new Set("let where project extend summarize by on join union take top sort order asc desc distinct count render as in has has_any has_all contains startswith endswith matches regex and or not between datatable parse mv-expand invoke limit evaluate lookup kind inner leftouter materialize".split(" "));
const KQL_FN = new Set("tolower toupper extract strcat iff iif isempty isnotempty tostring toint todatetime ago now bin dcount make_set make_list arg_max arg_min coalesce split replace_string trim strlen substring parse_json array_length format_datetime".split(" "));
export function kql(text) {
  const out = h("pre", { class: "box kql" });
  const rx = /(\/\/[^\n]*)|(@?"(?:[^"\\]|\\.)*"|@?'(?:[^'\\]|\\.)*')|(\b\d+(?:\.\d+)?\b)|([A-Za-z_][A-Za-z0-9_]*)|(\s+|.)/g;
  let m;
  while ((m = rx.exec(text)) !== null) {
    const [tok, cm, str, num, word] = m;
    let cls = null;
    if (cm) cls = "cm"; else if (str) cls = "str"; else if (num) cls = "num";
    else if (word) { const w = word.toLowerCase(); cls = KQL_KW.has(w) ? "kw" : KQL_FN.has(w) ? "fn" : null; }
    out.appendChild(cls ? h("span", { class: cls }, tok) : document.createTextNode(tok));
  }
  return out;
}

// A one-line notice that an overnight run is under way (shown on Models). Null when nothing is running.
export function overnightBanner(st) {
  if (!st || !["preflight", "running", "wrapping_up"].includes(st.state)) return null;
  const j = st.jobs || {};
  const end = st.until ? ` Ends ${when(st.until)}.` : "";
  return h("div", { class: "notice" }, h("strong", {}, "Overnight run"), ` (${st.plan || "plan"}, started by ${st.source || "unknown"}): ${st.state.replace("_", " ")}, ${(j.done || 0) + (j.failed || 0)} of ${j.planned || 0} jobs finished.${end}`);
}

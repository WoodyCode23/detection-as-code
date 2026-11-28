// The "Run mode" card: Off, Spare capacity or Away, what each one does, the current state and why, and the list of apps
// Away may close. The page only sends requests (through the console API, which writes files for the controller);
// nothing here starts or closes anything. Data only ever reaches the page through textContent and attributes.
import { h, clear, api, act, dialog, when } from "./util.js";

export const MODE_TEXT = { off: "Off", spare: "Spare capacity", away: "Away" };
const STATE_TEXT = { idle: "Idle", preflight: "Checking before it starts", running: "Running", wrapping_up: "Wrapping up", done: "Done", error: "Could not run" };
const SOURCE_TEXT = { console: "this console", home_assistant: "Home Assistant", schedule: "the schedule" };
const WHAT = {
  off: "Nothing runs. Your apps, power plan and screen are left exactly as they are.",
  spare: "Starts now and runs until you switch it off. Uses only the memory that is free, and only models that fit. Closes nothing and changes no power setting. Pauses by itself when you need the PC (low memory, a game on the graphics card) and carries on when it is clear.",
  away: "For when you are not at the PC. Closes the apps you ticked below (and remembers them), keeps the PC awake, switches to the High performance plan and runs the full plan. At the end time, or when you switch it off, it restores the power plan and brings your apps back.",
};

export function currentMode(st) {
  const active = ["preflight", "running", "wrapping_up"].includes(st.state);
  if (!active) return "off";
  return st.mode && st.mode !== "off" ? st.mode : "away";
}

export function runModeCard() {
  const box = h("div", { class: "panel runmode" });
  let timer = null, stopped = false, plan = "", showApps = false;
  const appsBox = h("div", { class: "apps-allow" });

  async function draw() {
    let d;
    try { d = await api("/api/overnight"); } catch (e) { return; }
    clear(box);
    box.appendChild(h("h2", {}, "Run mode"));
    if (!d.installed) { box.appendChild(h("p", { class: "muted" }, d.message || "Overnight controller not installed.")); return; }
    if (d.error) { box.appendChild(h("p", { class: "err" }, "The controller did not answer: " + d.error)); return; }
    const st = d.status || { state: "idle", jobs: {}, workers: {}, power: {}, apps: {} };
    const active = ["preflight", "running", "wrapping_up"].includes(st.state);
    const mode = currentMode(st);
    box.appendChild(h("div", { class: "modes", role: "group", "aria-label": "Run mode" }, ["off", "spare", "away"].map((m) =>
      h("button", { class: "btn mode" + (m === mode ? " on" : " alt"), type: "button", "aria-pressed": m === mode ? "true" : "false", onclick: () => choose(m, d, st) },
        h("strong", {}, MODE_TEXT[m]), h("span", { class: "what" }, WHAT[m])))));
    box.appendChild(statusLine(st, mode, active));
    box.appendChild(details(st, mode, active));
    if (st.state === "done" && st.morning_report) box.appendChild(h("button", { class: "btn ghost", type: "button", onclick: showReport }, "Open the morning summary"));
    box.appendChild(appsSection());
  }

  function statusLine(st, mode, active) {
    const word = active ? `${MODE_TEXT[mode]}: ${STATE_TEXT[st.state] || st.state}` : (st.state === "done" ? "Off (the last run finished)" : st.state === "error" ? "Off (the last run could not run)" : "Off");
    const paused = active && /^yielding/.test(st.reason || "") ? st.reason : "";
    return h("div", { class: "meta", role: "status" }, h("span", { class: "st " + (st.state === "error" ? "fail" : active ? "finding" : "ok") }, word),
      st.source && active ? h("span", { class: "muted" }, "started by " + (SOURCE_TEXT[st.source] || st.source)) : null,
      st.plan && active ? h("span", { class: "muted" }, "plan " + st.plan) : null,
      st.until && active ? h("span", { class: "muted" }, "until " + when(st.until)) : (active && mode === "spare" ? h("span", { class: "muted" }, "until you switch it off") : null),
      st.reason && !paused ? h("span", { class: st.state === "error" ? "err" : "muted" }, (st.state === "error" ? "Why: " : "") + st.reason) : null,
      paused ? h("span", { class: "muted" }, "Paused for you. " + paused) : null);
  }

  function details(st, mode, active) {
    const out = h("div", {});
    const j = st.jobs || {};
    if (active && j.planned) {
      const fin = (j.done || 0) + (j.failed || 0);
      const bar = h("div", { class: "stack", role: "img", "aria-label": `${j.done || 0} done, ${j.failed || 0} failed of ${j.planned} planned` });
      const a = h("div"), b = h("div"), c = h("div");
      a.style.flex = String(j.done || 0); a.style.background = "var(--cyan)"; b.style.flex = String(j.failed || 0); b.style.background = "var(--orange)"; c.style.flex = String(Math.max(0, j.planned - fin)); c.style.background = "rgba(147,167,184,0.25)";
      bar.append(a, b, c);
      out.append(h("p", {}, `${fin} of ${j.planned} jobs finished` + (j.failed ? `, ${j.failed} failed` : "") + "."), bar);
    }
    const w = Object.entries(st.workers || {});
    if (active && w.length) out.appendChild(h("ul", {}, w.map(([n, s]) => h("li", {}, h("strong", {}, n), ": ", h("span", { class: /yield|wait/i.test(s) ? "muted" : "" }, s)))));
    const pw = st.power || {};
    if (active && (pw.keep_awake || pw.plan_switched)) out.appendChild(h("p", { class: "muted" }, "Power: " + [pw.keep_awake ? "keeping the PC awake" : "", pw.plan_switched ? "power plan switched for the run" : ""].filter(Boolean).join(", ") + ". Restored when the run ends."));
    out.appendChild(appsReport(st.apps || {}, mode));
    return out;
  }

  function appsReport(a, mode) {
    const rows = [];
    const names = (xs) => xs.map((x) => x.name).join(", ");
    if ((a.closed || []).length) rows.push(h("li", {}, h("strong", {}, "Closed and remembered: "), names(a.closed)));
    if ((a.still_running || []).length) rows.push(h("li", { class: "warn" }, h("strong", {}, "Could not close (still running): "), names(a.still_running), ". Left open; they may be asking to save."));
    if ((a.refused || []).length) rows.push(h("li", {}, h("strong", {}, "Not touched: "), a.refused.map((x) => `${x.name} (${x.reason})`).join("; ")));
    if ((a.relaunched || []).length) rows.push(h("li", {}, h("strong", {}, "Brought back: "), names(a.relaunched)));
    if ((a.relaunch_failed || []).length || (a.relaunch_refused || []).length) rows.push(h("li", { class: "warn" }, h("strong", {}, "Could not bring back: "), [...(a.relaunch_failed || []), ...(a.relaunch_refused || [])].map((x) => `${x.name} (${x.reason})`).join("; ")));
    if (a.pending_relaunch) rows.push(h("li", {}, `${a.pending_relaunch} app(s) will come back when you unlock the PC.`));
    if (a.note) rows.push(h("li", { class: "muted" }, a.note));
    if (!rows.length) return h("span");
    return h("div", {}, h("h3", {}, mode === "away" ? "Apps" : "Apps (last Away run)"), h("ul", {}, rows));
  }

  function appsSection() {
    const wrap = h("div", { class: "apps-section" }, h("h3", {}, "Apps Away may close"),
      h("p", { class: "sub" }, "Only apps you tick here are ever closed, and only politely (the same as pressing their close button). One that asks to save, or does not close in time, is left open. Your terminal, Claude Code, this tool, Ollama, Tailscale and Windows itself are never offered."),
      h("button", { class: "btn ghost", type: "button", "aria-expanded": showApps ? "true" : "false", onclick: async () => { showApps = !showApps; await draw(); if (showApps) loadApps(); } }, showApps ? "Hide the list" : "Choose apps"));
    if (showApps) wrap.appendChild(appsBox);
    return wrap;
  }

  async function loadApps() {
    clear(appsBox);
    appsBox.appendChild(h("p", { class: "muted" }, "Loading the running apps..."));
    let d;
    try { d = await api("/api/overnight/apps"); } catch (e) { clear(appsBox); appsBox.appendChild(h("p", { class: "err" }, e.message)); return; }
    clear(appsBox);
    if (!d.supported) { appsBox.appendChild(h("p", { class: "muted" }, "This controller does not support closing apps.")); return; }
    if (d.stale) appsBox.appendChild(h("p", { class: "warn" }, "The controller has not refreshed this list lately, so it may be out of date. Is the controller (python -m nightops serve) running?"));
    const boxes = [];
    const row = (a, running) => {
      const cb = h("input", { type: "checkbox", id: "app-" + boxes.length, disabled: a.protected ? true : null, "aria-label": "Allow Away to close " + a.name });
      cb.checked = !!a.ticked;
      cb.dataset.exe = a.exe;
      boxes.push(cb);
      return h("tr", { class: a.protected ? "muted" : "" }, h("td", {}, cb), h("td", {}, h("label", { for: cb.id }, a.name), h("div", { class: "sub" }, a.exe)),
        h("td", {}, a.title || (running ? "" : "not running now")), h("td", { class: "num" }, running ? `${Math.round(a.ram_mb)} MB` : ""),
        h("td", {}, a.protected ? "Never closed: " + a.protected : ""));
    };
    const shown = new Set(d.apps.map((a) => a.exe.toLowerCase()));
    const rows = d.apps.map((a) => row(a, true));
    for (const a of d.not_running || []) if (!shown.has(a.exe.toLowerCase())) rows.push(row({ ...a, ticked: true, title: "", protected: "" }, false));
    if (!rows.length) { appsBox.appendChild(h("p", { class: "muted" }, "No apps with windows were seen yet.")); return; }
    appsBox.appendChild(h("table", { class: "tbl" }, h("thead", {}, h("tr", {}, h("th", {}, "Allow"), h("th", {}, "App"), h("th", {}, "Window"), h("th", {}, "Memory"), h("th", {}, ""))), h("tbody", {}, rows)));
    appsBox.appendChild(h("button", { class: "btn", type: "button", onclick: async (e) => {
      const exes = boxes.filter((b) => b.checked && !b.disabled).map((b) => b.dataset.exe);
      const r = await act(e.currentTarget, () => api("/api/overnight/apps", { apps: exes }), "Saved");
      if (r) loadApps();
    } }, "Save the list"));
  }

  function choose(m, d, st) {
    const mode = currentMode(st);
    if (m === mode) return;
    if (m === "off") {
      const close = dialog("Switch the run mode off?", h("p", {}, mode === "away" ? "Workers finish their current job, then stop. The power plan is restored and your apps are brought back." : "Workers finish their current job, then stop."),
        h("div", { class: "row" }, h("button", { class: "btn alt", type: "button", onclick: async (e) => { const r = await act(e.currentTarget, () => api("/api/overnight/mode", { mode: "off" }), "Off requested"); if (r) { close(); draw(); } } }, "Switch off")));
      return;
    }
    const sel = h("select", { id: "rm-plan", "aria-label": "Plan" }, (d.plans || []).map((p) => h("option", { value: p.name }, `${p.name}: about ${p.est_runs} runs`)));
    if (plan) sel.value = plan;
    sel.addEventListener("change", () => { plan = sel.value; });
    const close = dialog(`Start ${MODE_TEXT[m]}?`, h("p", {}, WHAT[m]),
      m === "away" && mode === "spare" ? h("p", { class: "sub" }, "Spare capacity is wound down first.") : null,
      m === "spare" && mode === "away" ? h("p", { class: "sub" }, "Away is wound down first: your power plan is restored and your apps are brought back.") : null,
      h("div", { class: "field" }, h("label", { for: "rm-plan" }, "Plan"), sel),
      h("p", { class: "sub" }, "The controller checks everything first and does the work itself. This console only sends the request."),
      h("div", { class: "row" }, h("button", { class: "btn", type: "button", disabled: (d.plans || []).length ? null : true, onclick: async (e) => { const r = await act(e.currentTarget, () => api("/api/overnight/mode", { mode: m, plan: sel.value, confirm: true }), "Requested"); if (r) { close(); draw(); } } }, "Start " + MODE_TEXT[m])));
  }

  async function showReport() {
    const r = await act(null, () => api("/api/overnight/report"));
    if (r) dialog("Morning summary", r.available ? h("pre", { class: "box wrap" }, r.text) : h("p", { class: "muted" }, r.message || "No report yet."));
  }
  function loop() { if (stopped) return; timer = setTimeout(async () => { if (!showApps) await draw(); loop(); }, 5000); }
  draw(); loop();
  window.addEventListener("hashchange", () => { stopped = true; clearTimeout(timer); }, { once: true });
  return box;
}

import { state, h, clear, api, act, stat, block, panel, spinner, dialog, when } from "./util.js";

const STATE_TEXT = { idle: "Idle", preflight: "Checking before it starts", running: "Running", wrapping_up: "Wrapping up", done: "Done", error: "Could not run" };
const SOURCE_TEXT = { console: "this console", home_assistant: "Home Assistant", schedule: "the schedule" };

function overnightCard() {
  const box = h("div", { class: "panel overnight" });
  let timer = null, stopped = false, plan = "";
  async function draw() {
    let d;
    try { d = await api("/api/overnight"); } catch (e) { return; }
    clear(box);
    box.appendChild(h("h2", {}, "Overnight mode"));
    box.appendChild(h("p", { class: "sub" }, h("a", { href: "#/monitor" }, "Open the run monitor"), " to watch what is running, how far along it is and what needs attention."));
    if (!d.installed) { box.appendChild(h("p", { class: "muted" }, d.message || "Overnight controller not installed.")); return; }
    if (d.error) { box.appendChild(h("p", { class: "err" }, "The controller did not answer: " + d.error)); return; }
    const st = d.status || { state: "idle", jobs: {}, workers: {}, power: {} };
    const active = ["preflight", "running", "wrapping_up"].includes(st.state);
    const j = st.jobs || {};
    box.appendChild(h("div", { class: "meta" }, h("span", { class: "st " + (st.state === "error" ? "fail" : active ? "finding" : "ok") }, STATE_TEXT[st.state] || st.state),
      st.source && st.state !== "idle" ? h("span", { class: "muted" }, "started by " + (SOURCE_TEXT[st.source] || st.source)) : null,
      st.plan && st.state !== "idle" ? h("span", { class: "muted" }, "plan " + st.plan) : null, st.until && active ? h("span", { class: "muted" }, "until " + when(st.until)) : null));
    if (st.reason) box.appendChild(h("p", { class: st.state === "error" ? "err" : "muted" }, (st.state === "error" ? "Why it did not run: " : "") + st.reason));
    if (j.planned) {
      const fin = (j.done || 0) + (j.failed || 0);
      const bar = h("div", { class: "stack", role: "img", "aria-label": `${j.done || 0} done, ${j.failed || 0} failed of ${j.planned} planned` });
      const a = h("div"), b = h("div"), c = h("div");
      a.style.flex = String(j.done || 0); a.style.background = "var(--cyan)"; b.style.flex = String(j.failed || 0); b.style.background = "var(--orange)"; c.style.flex = String(Math.max(0, j.planned - fin)); c.style.background = "rgba(147,167,184,0.25)";
      bar.append(a, b, c);
      box.append(h("p", {}, `${fin} of ${j.planned} jobs finished` + (j.failed ? `, ${j.failed} failed` : "") + "."), bar);
    }
    const w = Object.entries(st.workers || {});
    if (w.length) box.appendChild(h("ul", {}, w.map(([n, s]) => h("li", {}, h("strong", {}, n), ": ", h("span", { class: /yield|wait/i.test(s) ? "muted" : "" }, s)))));
    const pw = st.power || {};
    if (pw.keep_awake || pw.plan_switched) box.appendChild(h("p", { class: "muted" }, "Power: " + [pw.keep_awake ? "keeping the PC awake" : "", pw.plan_switched ? "power plan switched for the run" : ""].filter(Boolean).join(", ") + ". Restored when the run ends."));
    if (st.state === "done" && st.morning_report) box.appendChild(h("button", { class: "btn ghost", type: "button", onclick: showReport }, "Open the morning summary"));
    if (active) {
      box.appendChild(h("button", { class: "btn alt big", type: "button", onclick: () => confirmStop() }, "Stop overnight mode"));
    } else {
      const sel = h("select", { id: "on-plan", "aria-label": "Plan" }, d.plans.map((p) => h("option", { value: p.name }, `${p.name}: about ${p.est_runs} runs`)));
      if (plan) sel.value = plan;
      sel.addEventListener("change", () => { plan = sel.value; });
      box.append(h("div", { class: "field" }, h("label", { for: "on-plan" }, "Plan"), sel), h("button", { class: "btn big", type: "button", disabled: d.plans.length ? null : true, onclick: () => confirmStart(d.plans.find((p) => p.name === sel.value), st) }, "Start overnight mode"));
    }
  }
  function confirmStart(p, st) {
    if (!p) return;
    const close = dialog("Start overnight mode?", h("p", {}, p.description), h("dl", { class: "kv" }, h("dt", {}, "Plan"), h("dd", {}, p.name), h("dt", {}, "Scenarios and models"), h("dd", {}, `${p.scenarios} scenarios, ${p.models} models`), h("dt", {}, "Estimated runs"), h("dd", {}, String(p.est_runs)), h("dt", {}, "Ends"), h("dd", {}, st.until ? when(st.until) : "at the end time set in the plan")),
      h("p", { class: "sub" }, "The controller checks the machines first and starts workers itself. This console only sends the request."),
      h("div", { class: "row" }, h("button", { class: "btn", type: "button", onclick: async (e) => { const r = await act(e.currentTarget, () => api("/api/overnight/start", { plan: p.name, confirm: true }), "Start requested"); if (r) { close(); draw(); } } }, "Start")));
  }
  function confirmStop() {
    const close = dialog("Stop overnight mode?", h("p", {}, "Workers finish their current job, then stop. Power settings are restored."),
      h("div", { class: "row" }, h("button", { class: "btn alt", type: "button", onclick: async (e) => { const r = await act(e.currentTarget, () => api("/api/overnight/stop", {}), "Stop requested"); if (r) { close(); draw(); } } }, "Stop")));
  }
  async function showReport() {
    const r = await act(null, () => api("/api/overnight/report"));
    if (r) dialog("Morning summary", r.available ? h("pre", { class: "box wrap" }, r.text) : h("p", { class: "muted" }, r.message || "No report yet."));
  }
  function loop() { if (stopped) return; timer = setTimeout(async () => { await draw(); loop(); }, 5000); }
  draw(); loop();
  window.addEventListener("hashchange", () => { stopped = true; clearTimeout(timer); }, { once: true });
  return box;
}

export async function overview(root) {
  const o = await api("/api/overview");
  root.append(h("div", { class: "page-head" }, h("h1", {}, "Overview")), overnightCard());
  if (state.demo) root.appendChild(h("div", { class: "notice" }, "Demo mode: everything here is example or scripted data. Nothing real is read."));

  root.appendChild(h("div", { class: "stats five" },
    stat(o.reviews.unreviewed, "items waiting for your review", "#/reviews", o.reviews.unreviewed > 0),
    stat(o.reviews.open, "open: finding, investigate or retry", "#/reviews"),
    stat(o.rules.count, `rules, ${o.rules.tests} tests`, "#/rules"),
    stat(o.rules.lint_errors, o.rules.lint_errors ? "lint errors" : "lint errors (clean)", "#/rules", o.rules.lint_errors > 0),
    stat(o.sandbox.queue.pending + o.sandbox.queue.running, "sandbox jobs waiting or running", "#/sandbox")));

  const intel = o.intel.available
    ? h("div", { class: "stats" }, ...["P1", "P2", "P3", "P4"].map((p) => stat(o.intel[p], p + " findings", "#/intel", (p === "P1" || p === "P2") && o.intel[p] > 0)))
    : h("p", { class: "muted" }, "No intel report yet.");
  const states = Object.entries(o.response.by_state);
  const resp = states.length
    ? h("div", { class: "stats" }, ...states.map(([s, n]) => stat(n, s.toLowerCase().replace("_", " "), "#/response", s === "HELD" || s === "FAILED")))
    : h("p", { class: "muted" }, "No response runs yet.");
  const q = o.sandbox.queue;
  root.append(
    block("Intel", intel),
    block("Response runs", resp, h("p", { class: "sub" }, state.approvalNote)),
    block("Sandbox", h("div", { class: "stats" }, stat(q.pending, "pending", "#/sandbox"), stat(q.running, "running", "#/sandbox"), stat(q.done, "done", "#/sandbox"), stat(q.failed, "failed", "#/sandbox", q.failed > 0)),
      h("p", { class: "sub" }, o.sandbox.headline || "No experiment results yet.")));
  void panel; void spinner;
}

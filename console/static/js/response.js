import { state, h, clear, api, act, enc, table, block, panel, pre, when } from "./util.js";

const readOnly = () => h("div", { class: "notice" }, state.approvalNote);

function timeline(entries) {
  const box = h("div");
  for (const e of entries) box.appendChild(h("div", { class: "step" + (e.event.startsWith("guard") || e.event === "decision.rejected" ? " hi" : "") }, h("div", { class: "hd" }, h("span", { class: "no" }, "#" + e.seq), h("span", { class: "muted" }, when(e.ts)), h("span", { class: "chip" }, e.event)), pre(e.lines.join("\n"), "wrap")));
  return box;
}

export async function response(root) {
  const [runs, pbs, ex] = await Promise.all([api("/api/response/runs"), api("/api/response/playbooks"), api("/api/response/examples")]);
  const verifyOut = h("div"), simOut = h("div");
  root.append(h("div", { class: "page-head" }, h("h1", {}, "Response")), readOnly());
  root.append(block("Runs", runs.runs.length ? table(["Incident", "Severity", "State", "Playbook", "Decision", "Closed as"],
    runs.runs.map((r) => [h("a", { href: "#/response/" + enc(r.id) }, `${r.number} ${r.title}`), r.severity, h("span", { class: r.state === "CLOSED" ? "ok-t" : r.state === "HELD" || r.state === "FAILED" ? "err" : "" }, r.state), r.playbook, r.decision ? `${r.decision} by ${r.decided_by}` : "none yet", r.closed_as || ""]))
    : h("div", { class: "empty" }, "No runs yet. Use the simulation below to see one."),
    h("div", { class: "row" }, h("button", { class: "btn", type: "button", onclick: async (e) => {
      clear(verifyOut);
      const r = await act(e.currentTarget, () => api("/api/response/verify", {}));
      if (r) verifyOut.appendChild(h("p", { class: r.ok ? "ok-t" : "err" }, (r.ok ? "Audit chain verified: " : "Audit chain broken: ") + r.message));
    } }, "Verify audit chain")), verifyOut));

  const inc = h("select", { id: "sim-inc" }, ex.incidents.map((i) => h("option", { value: i }, i)));
  const dec = h("select", { id: "sim-dec" }, h("option", { value: "" }, "Matching script"), ex.decisions.map((i) => h("option", { value: i }, i)));
  root.append(block("Run a simulation", h("p", { class: "sub" }, "Dry-run only: the real engine on a fake clock, connectors log the requests they would send, and decisions come from the scripted file. Nothing is saved."),
    h("div", { class: "row" }, h("div", { class: "field" }, h("label", { for: "sim-inc" }, "Example incident"), inc), h("div", { class: "field" }, h("label", { for: "sim-dec" }, "Decisions script"), dec),
      h("button", { class: "btn alt", type: "button", onclick: async (e) => {
        clear(simOut);
        const r = await act(e.currentTarget, () => api("/api/response/simulate", { incident: inc.value, decisions: dec.value || null }));
        if (!r) return;
        simOut.append(h("h3", {}, `${r.incident.title} [${r.incident.severity}]`), pre(r.summary, "wrap"),
          r.decisions.length ? table(["At", "Approver", "Decision", "Accepted", "Why"], r.decisions.map((d) => [d.at, d.approver, d.decision, d.accepted ? "yes" : "no", d.message])) : null, timeline(r.entries));
      } }, "Simulate")), simOut));

  root.append(block("Playbooks", ...pbs.playbooks.map((p) => h("details", {}, h("summary", {}, p.id + ": " + p.description.slice(0, 90)),
    h("dl", { class: "kv" }, h("dt", {}, "Matches"), h("dd", {}, JSON.stringify(p.match)), h("dt", {}, "Automated"), h("dd", {}, p.automated.join(", ") || "none"),
      h("dt", {}, "Tiers"), h("dd", {}, p.tiers.map((t) => `${t.name}: ${t.approvers.join("/")} within ${t.sla}`).join("; ")), h("dt", {}, "On timeout"), h("dd", {}, p.on_timeout),
      h("dt", {}, "Decisions"), h("dd", {}, Object.keys(p.decisions).join(", ")))))));
  void panel;
}

export async function responseRun(root, id) {
  const d = await api("/api/response/run/" + enc(id));
  const r = d.run;
  root.append(h("div", { class: "page-head" }, h("div", {}, h("h1", {}, r.title), h("p", { class: "sub" }, `${r.severity}, state ${r.state}, playbook ${r.playbook}`))), readOnly(), block("Timeline", timeline(d.entries)));
}

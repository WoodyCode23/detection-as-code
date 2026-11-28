import { state, h, api, stat, block, panel, spinner } from "./util.js";
import { runModeCard } from "./runmode.js";

export async function overview(root) {
  const o = await api("/api/overview");
  root.append(h("div", { class: "page-head" }, h("h1", {}, "Overview")), runModeCard(),
    h("p", { class: "sub" }, h("a", { href: "#/monitor" }, "Open the run monitor"), " to watch what is running, how far along it is and what needs attention."));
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

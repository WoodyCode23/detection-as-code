import { state, h, add, clear, api, act, toast, enc, table, kql, pre, panel, block, statusChip, dialog } from "./util.js";

const f = { area: "", tactic: "", severity: "", status: "" };

export async function rules(root) {
  const data = await api("/api/rules");
  const out = h("div");
  const sel = (label, key, opts) => {
    const s = h("select", { id: "rf-" + key }, h("option", { value: "" }, "Any"), ...opts.map((o) => h("option", { value: o }, o)));
    s.value = f[key];
    s.addEventListener("change", () => { f[key] = s.value; draw(); });
    return h("div", { class: "field" }, h("label", { for: "rf-" + key }, label), s);
  };
  const lintOut = h("div"), testOut = h("div"), exportOut = h("div");
  root.append(h("div", { class: "page-head" }, h("h1", {}, "Rules"), h("span", { class: "spacer" })),
    h("div", { class: "row" },
      h("button", { class: "btn", type: "button", onclick: (e) => runLint(e.currentTarget, lintOut) }, "Run lint"),
      h("button", { class: "btn", type: "button", onclick: (e) => runTests(e.currentTarget, testOut) }, "Run tests on emulator"),
      h("button", { class: "btn ghost", type: "button", onclick: (e) => runExport(e.currentTarget, exportOut) }, "Export to ARM")),
    lintOut, testOut, exportOut,
    h("details", { class: "filters", open: true }, h("summary", {}, "Filters"), h("div", { class: "row" },
      sel("Area", "area", data.facets.area), sel("Tactic", "tactic", data.facets.tactics), sel("Severity", "severity", data.facets.severity), sel("Status", "status", data.facets.status))),
    out);

  function draw() {
    clear(out);
    const rows = data.rules.filter((r) => (!f.area || r.area === f.area) && (!f.tactic || r.tactics.includes(f.tactic)) && (!f.severity || r.severity === f.severity) && (!f.status || r.status === f.status));
    out.appendChild(h("p", { class: "sub" }, `${rows.length} of ${data.rules.length} rules`));
    out.appendChild(table(["Rule", "Area", "Severity", "Status", "ATT&CK", "Tests (TP / benign / gap)"],
      rows.map((r) => [h("a", { href: "#/rules/" + enc(r.folder) }, r.name), r.area, h("span", { class: r.severity === "High" || r.severity === "Critical" ? "err" : "" }, r.severity), r.status, r.techniques.join(", "), `${r.tests.true_positive} / ${r.tests.benign} / ${r.tests.known_gap}`])));
  }
  draw();
}

async function runLint(btn, out) {
  clear(out);
  const r = await act(btn, () => api("/api/rules/lint", {}));
  if (!r) return;
  out.appendChild(h("div", { class: "panel" + (r.ok ? "" : " warn") }, h("h3", {}, r.ok ? "Lint clean" : "Lint found problems"),
    h("p", {}, `${r.rules} rules, ${r.tests} tests, ${r.errors.length} lint errors, ${r.hygiene_errors.length} hygiene errors.`),
    r.errors.length || r.hygiene_errors.length ? h("ul", {}, [...r.errors, ...r.hygiene_errors].slice(0, 40).map((e) => h("li", {}, e))) : null));
}

async function runTests(btn, out, rule) {
  clear(out);
  const r = await act(btn, () => api("/api/rules/test", rule ? { rule } : {}));
  if (!r) return;
  if (!r.reachable) { out.appendChild(h("div", { class: "panel warn" }, h("h3", {}, "Emulator not reachable"), h("p", {}, r.message))); return; }
  out.appendChild(h("p", { class: "spin" }, "Running every test against the emulator..."));
  for (let i = 0; i < 600; i++) {
    await new Promise((res) => setTimeout(res, 1500));
    const j = await api("/api/jobs/" + r.job);
    if (j.state === "running") continue;
    clear(out);
    if (j.state === "failed") { out.appendChild(h("div", { class: "panel warn" }, h("p", { class: "err" }, j.error))); return; }
    const rows = j.result, bad = rows.filter((x) => !x.passed);
    out.appendChild(h("div", { class: "panel" + (bad.length ? " warn" : "") }, h("h3", {}, `${rows.length - bad.length} of ${rows.length} passed`),
      bad.length ? table(["Rule", "Test", "Kind", "Message"], bad.map((x) => [x.folder, x.test, x.kind, x.message])) : h("p", { class: "ok-t" }, "Every test behaved as expected. Results are recorded for the review items.")));
    return;
  }
}

async function runExport(btn, out, rule) {
  clear(out);
  const r = await act(btn, () => api("/api/rules/export", rule ? { rule } : {}));
  if (!r) return;
  out.appendChild(h("div", { class: "panel" }, h("h3", {}, "Exported"), h("p", {}, `${r.written.length} ARM templates written. ${r.status.current ? "Output matches the rules." : "Some files differ from the rules."}`)));
}

export async function ruleDetail(root, folder) {
  const d = await api("/api/rules/" + enc(folder));
  const lintOut = h("div"), testOut = h("div"), exportOut = h("div");
  root.append(h("div", { class: "page-head" }, h("div", {}, h("h1", {}, d.name), h("p", { class: "sub" }, d.path))),
    h("div", { class: "row" },
      h("button", { class: "btn", type: "button", onclick: (e) => runTests(e.currentTarget, testOut, d.folder) }, "Run its tests"),
      h("button", { class: "btn ghost", type: "button", onclick: (e) => runExport(e.currentTarget, exportOut, d.folder) }, "Export to ARM")), testOut, exportOut);
  root.append(panel("Summary", h("dl", { class: "kv" },
    h("dt", {}, "Severity"), h("dd", {}, d.severity), h("dt", {}, "Status"), h("dd", {}, d.status), h("dt", {}, "Tactics"), h("dd", {}, d.tactics.join(", ")),
    h("dt", {}, "ATT&CK"), h("dd", {}, d.technique_links.map((t) => [h("a", { href: t.url, target: "_blank", rel: "noreferrer noopener" }, t.id), " "])),
    h("dt", {}, "Tables"), h("dd", {}, d.tables.join(", ")), h("dt", {}, "Schedule"), h("dd", {}, `every ${d.schedule.query_frequency}, over ${d.schedule.query_period}`)),
    h("p", {}, d.description)));
  root.append(block("Query", kql(d.query)));
  root.append(block("Tests", table(["Test", "Kind", "Last result", "History", "Review"],
    d.tests_detail.map((t) => [t.name, t.kind, t.last ? h("span", { class: "st " + (t.last.passed ? "pass" : "fail") }, t.last.passed ? "pass" : "fail") : "none yet", t.runs ? `${t.passes} of ${t.runs} passed` : "", h("a", { href: "#/reviews/" + enc(t.item) }, "Review this test")]))));
  if (d.false_positives.length) root.append(block("False positives", h("ul", {}, d.false_positives.map((x) => h("li", {}, x)))));
  if (d.triage.length) root.append(block("Triage", h("ol", {}, d.triage.map((x) => h("li", {}, x)))));
  root.append(block("Entity mappings", pre(JSON.stringify(d.entity_mappings, null, 1))));
  const samples = [...new Set(d.tests_detail.map((t) => t.sample))];
  const sb = block("Samples");
  for (const name of samples) {
    const det = h("details", {}, h("summary", {}, name));
    let loaded = false;
    det.addEventListener("toggle", async () => {
      if (!det.open || loaded) return; loaded = true;
      const s = await api(`/api/rules/${enc(folder)}/sample/${enc(name)}`);
      det.append(h("p", { class: "sub" }, s.description + " Provenance: " + s.provenance));
      for (const [tab, rows] of Object.entries(s.tables)) det.append(h("h3", {}, `${tab} (${rows.length} rows)`), pre(JSON.stringify(rows.slice(0, 8), null, 1)));
    });
    sb.appendChild(det);
  }
  root.append(sb);
  void state; void add; void toast; void statusChip; void dialog;
}

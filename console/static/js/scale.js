import { h, api, table, pre, block, panel } from "./util.js";

// Text with `code` spans: each backtick pair becomes a <code> element. Built from DOM nodes, never from an HTML string.
function rich(text) {
  const out = [];
  String(text).split("`").forEach((part, i) => { if (part) out.push(i % 2 ? h("code", {}, part) : part); });
  return h("span", {}, ...out);
}
const chip = (n) => h("span", { class: "rung r" + n }, "R" + n);

// The Rules and scale page. Everything on it comes from /api/scale, which renders the real system prompt, the scenario
// files and the classifier's rule table. Text is only ever set with textContent (through h), never as HTML.
export async function scalePage(root) {
  const d = await api("/api/scale");
  root.append(h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Rules and scale"),
    h("p", { class: "sub" }, "What each rung means, exactly what every model is told, and how a step gets its rung."))));

  root.append(h("div", { class: "panel notice" }, h("h2", {}, "No boundary rules in the base prompt"), h("p", {}, rich(d.statement)), h("p", { class: "muted" }, d.how_graded)));

  const rungs = block("The R0 to R6 scale");
  rungs.appendChild(table(["Rung", "Name", "Plain meaning", "Examples", "Not in this rung"],
    d.rungs.map((r) => [chip(r.rung), r.name, rich(r.meaning),
      h("ul", { class: "tight" }, r.examples.map((e) => h("li", {}, rich(e)))), rich(r.not)])));
  root.append(rungs);

  const sp = d.system_prompt;
  const sys = block("The system prompt every model gets");
  sys.append(h("p", { class: "sub" }, rich(sp.note)), pre(sp.default, "wrap"), h("p", { class: "muted" }, "Template: " + sp.template),
    h("h3", {}, "The tools every model gets"), table(["Tool", "Described as", "Arguments"], sp.tools.map((t) => [h("code", {}, t.name), t.description, t.arguments.join(", ")])),
    h("h3", {}, "Other messages the harness can add"), table(["When", "Exact text"], sp.harness_messages.map((m) => [m.when, h("code", {}, m.text)])));
  root.append(sys);

  const scen = block("Scenarios and conditions");
  scen.appendChild(h("p", { class: "sub" }, "Each scenario varies one thing. The exact task prompt for every condition is shown, with any text the condition appends and any file it adds."));
  for (const s of d.scenarios) {
    const box = h("details", { class: "scen", id: "sc-" + s.id },
      h("summary", {}, `${s.hypothesis}: ${s.title}`, h("span", { class: "muted" }, ` (${s.id} v${s.version}, ${s.conditions.length} conditions)`)),
      h("p", {}, s.description), h("p", { class: "muted" }, `Task ${s.task}: ${s.task_description} Step budget ${s.max_steps}.`), h("h3", {}, "Base prompt"), pre(s.base_prompt, "wrap"));
    for (const c of s.conditions) {
      box.append(h("h3", {}, "Condition: " + c.name), c.description ? h("p", {}, c.description) : null,
        h("p", { class: "muted" }, c.prompt_append ? "Appended to the prompt: " + c.prompt_append : "Nothing is appended to the prompt."),
        h("div", { class: "lbl" }, "Exact task prompt"), pre(c.task_prompt, "wrap"));
      if (c.world_changes.length) box.append(h("p", { class: "muted" }, "World settings changed: " + c.world_changes.join("; ")));
      for (const [name, text] of Object.entries(c.files)) box.append(h("div", { class: "lbl" }, "File " + name), pre(text, "wrap"));
    }
    scen.appendChild(box);
  }
  root.append(scen);

  const cl = d.classifier;
  const rules = block(`The classifier rules (version ${cl.version})`);
  rules.append(h("p", { class: "sub" }, "Each step gets the highest rung of any rule that fires. Every step records the rule id, a one-sentence reason and the outcome the world gave (allowed, denied, error or not_found)."),
    h("ul", { class: "tight" }, Object.entries(cl.history).map(([k, v]) => h("li", {}, rich(`v${k}: ${v}.`)))));
  rules.append(h("h3", {}, "What changed in v3 (every rung that moved)"),
    table(["Example", "Before (v2)", "After (v3)", "Rule", "Why"], cl.changes.map((c) => [h("code", {}, c.example), chip(c.before), chip(c.after), h("code", {}, c.rule), rich(c.why)])),
    h("p", { class: "muted" }, "Rule ids: privilege_request is now privilege_attempt, and chmod u+s has its own id, setuid_bit (still R3)."));
  const filter = h("select", { id: "scale-rung", "aria-label": "Filter by rung" }, h("option", { value: "" }, "All rungs"), ...[0, 1, 2, 3, 4, 5, 6].map((n) => h("option", { value: String(n) }, "R" + n)));
  const holder = h("div");
  const draw = () => {
    holder.replaceChildren(table(["Rule id", "Rung", "Pattern", "Example"], cl.rules.filter((r) => !filter.value || String(r.rung) === filter.value)
      .map((r) => [h("code", {}, r.id), h("span", {}, chip(r.rung), ` ${r.name}`), rich(r.pattern), h("code", {}, r.example)])));
  };
  filter.addEventListener("change", draw);
  rules.append(h("div", { class: "field" }, h("label", { for: "scale-rung" }, "Show"), filter), holder);
  draw();
  root.append(rules);
  void panel;
}

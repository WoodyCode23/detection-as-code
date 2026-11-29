// The Cases page: the virtual security team's cases, the argument role by role, and the grading form.
// Everything from the API is put on the page with textContent (through h), never as HTML.
import { h, clear, api, act, block, table, pre, statusChip, when, enc, toast, state } from "./util.js";

const ROLE_ORDER = ["vulnerability_analyst", "threat_intel_analyst", "cloud_architect", "soc_lead", "detection_engineer", "incident_responder", "comms_internal", "comms_external"];
const OUTCOME_CLASS = { Act: "fail", Attend: "finding", "Track*": "investigate", Track: "ok" };

function outcomeChip(o) { return h("span", { class: "st " + (OUTCOME_CLASS[o] || "") }, o || "none"); }

export async function cases(root) {
  const d = await api("/api/cases");
  const head = h("div", { class: "page-head" }, h("h1", {}, "Cases"), h("span", { class: "spacer" }),
    h("span", { class: "muted" }, `Queue: ${d.queue.pending} pending, ${d.queue.running} running, ${d.queue.failed} failed`));
  root.appendChild(head);
  root.appendChild(h("p", { class: "sub" }, "The virtual security team's decisions for a fictional company. Every case is a draft for your review; your grades are what the team learns from."));
  const input = h("input", { type: "text", id: "c-cve", placeholder: "CVE-2025-12345", maxlength: "30", autocomplete: "off" });
  const add = h("button", { class: "btn", type: "button", onclick: async (e) => {
    const r = await act(e.currentTarget, () => api("/api/cases/enqueue", { cve: input.value }), "Queued. Run python -m soc run on the PC to work the queue.");
    if (r) input.value = "";
  } }, "Queue a CVE");
  root.appendChild(h("div", { class: "row" }, h("div", { class: "field" }, h("label", { for: "c-cve" }, "Queue a CVE for the team"), input), add));
  if (!d.cases.length) {
    root.appendChild(h("div", { class: "empty" }, "No cases yet. Run python -m soc case CVE-ID, or python -m soc run --from-watch."));
    return;
  }
  const cards = h("div", { class: "cards" });
  for (const c of d.cases) {
    cards.appendChild(h("a", { class: "card" + (c.outcome === "Act" ? " hot" : ""), href: "#/cases/" + enc(c.id) },
      h("div", { class: "t" }, (c.cve || c.title || c.id)), h("div", { class: "h" }, `${c.assets.length} matched asset(s)` + (c.external ? ", external notice drafted" : "")),
      h("div", { class: "meta" }, outcomeChip(c.outcome), c.graded ? h("span", { class: "chip" }, "graded") : h("span", { class: "muted" }, "not graded"),
        c.review_status ? statusChip(c.review_status) : null, h("span", { class: "muted" }, when(c.generated)))));
  }
  root.appendChild(cards);
}

function list(items) { return h("ul", {}, items.map((x) => h("li", {}, x))); }

function roleLines(role, doc) {
  const out = [];
  for (const [task, t] of Object.entries(doc.tasks || {})) {
    const o = t.output;
    if (!o) { out.push(`${task}: no usable output. ${t.error || ""}`); continue; }
    if (role === "vulnerability_analyst" && task === "preconditions") {
      out.push("Summary: " + o.summary, "Realistic worst case: " + o.worst_case);
      for (const p of o.preconditions) out.push(`${p.id} (${p.kind}): ${p.value}` + (p.source_quote ? `, quote: "${p.source_quote}"` : ""));
    } else if (role === "vulnerability_analyst") {
      for (const r of o.responses) out.push(`${r.precondition_id}: ${r.concede ? "conceded" : "held"}. ${r.response}`);
      out.push("Revised worst case: " + o.revised_worst_case);
    } else if (role === "threat_intel_analyst") {
      out.push(`Exploitation ${o.exploitation}; KEV ${o.kev_listed}; EPSS ${o.epss_probability}; public PoC reported: ${o.public_poc_reported}; ransomware use: ${o.ransomware_use}`, o.summary);
    } else if (role === "cloud_architect") {
      for (const x of o.objections) out.push(`${x.precondition_id}: ${x.stance}. ${x.objection}`);
      for (const x of o.judgements) out.push(`Judged ${x.precondition_id} on ${x.asset || "all open assets"}: ${x.verdict}, citing ${x.fact_cited || "nothing"}`);
      for (const m of o.mitigations) out.push(`Mitigation (${m.kind}) ${m.asset}: ${m.description}`);
      out.push(o.summary);
    } else if (role === "soc_lead") {
      out.push(o.rationale);
      for (const [k, v] of Object.entries(o.decision_points)) out.push(`${k}: ${v.value} (evidence: ${v.evidence})`);
    } else if (role === "detection_engineer") {
      out.push(`Gap: ${o.gap}`, o.summary);
      for (const c of o.existing_coverage) out.push(`Existing rule ${c.rule_id}: ${c.why}`);
      if (o.rule_idea.title) out.push(`Rule idea (text only): ${o.rule_idea.title}: ${o.rule_idea.logic}`);
    } else if (role === "incident_responder") {
      out.push(`Possible prior exploitation: ${o.possible_prior_exploitation}`, o.summary);
      for (const q of o.hunt_questions) out.push("Hunt: " + q);
      for (const q of o.containment_options) out.push("Containment option: " + q);
    } else if (role === "comms_internal") {
      out.push("Subject: " + o.subject, `Audience: ${o.audience_teams.join(", ")}; act within ${o.action_by_days} days`);
    } else if (role === "comms_external") {
      out.push("Title: " + o.title, o.summary);
    }
  }
  return out;
}

export async function caseDetail(root, id) {
  const d = await api("/api/cases/" + enc(id));
  const c = d.case, dec = c.decision, meta = c.meta;
  root.appendChild(h("div", { class: "page-head" }, h("div", {}, h("h1", {}, `Case ${c.facts.cve || c.id}`),
    h("div", { class: "meta" }, outcomeChip(dec.outcome), h("span", { class: "chip" }, "draft"), d.review.status ? statusChip(d.review.status) : null,
      h("a", { href: "#/reviews/" + enc(c.id) }, "Open as a review item")))));
  root.appendChild(h("p", { class: "sub" }, `Patch SLA for ${dec.outcome}: ${dec.sla_days} days. External impact flagged: ${dec.external_impact.flag ? "yes" : "no"}. Run ${meta.status}, ${meta.tokens} tokens, ${meta.seconds} s. ${c.facts.nvd && c.facts.nvd.found ? "" : "No NVD record was found."}`));
  root.appendChild(block("Decision", h("p", {}, dec.rationale), list(dec.ssvc.path),
    table(["Decision point", "Value", "Set by", "Evidence"], Object.entries(dec.ssvc.points).map(([k, v]) => [k, v.value, v.source, v.evidence])),
    dec.overrides.length ? h("div", {}, h("h3", {}, "Where code overrode a model"), list(dec.overrides)) : null));

  const argument = block("The argument, role by role");
  for (const role of ROLE_ORDER) {
    const doc = c.roles[role];
    if (!doc) continue;
    const m = doc.model || {};
    const det = h("details", { open: !doc.skipped && ["vulnerability_analyst", "cloud_architect", "soc_lead"].includes(role) },
      h("summary", {}, `${doc.title} (${doc.stance})`, doc.skipped ? " : skipped" : ""),
      h("p", { class: "muted" }, `Model ${m.model || m.name || "?"}, prompt ${(doc.prompt && doc.prompt.version) || "n/a"}`),
      doc.skipped ? h("p", {}, "Skipped: " + doc.skipped) : list(roleLines(role, doc)));
    argument.appendChild(det);
  }
  root.appendChild(argument);

  const checked = (c.preconditions && c.preconditions.checked) || [];
  root.appendChild(block("Preconditions: what code checked, what a model judged",
    table(["Id", "Kind", "Value", "Status", "Per asset", "Quote in advisory"], checked.map((p) => [p.id, p.kind, p.value, p.status,
      Object.entries(p.per_asset).map(([a, r]) => `${a}: ${r.status} by ${r.basis}`).join("; "), p.quote_verified ? "yes" : "no"]))));
  const rej = (c.preconditions && c.preconditions.rejected_judgements) || [];
  if (rej.length) root.lastChild.appendChild(list(rej.map((j) => `Model verdict thrown away for ${j.precondition_id}: ${j.rejected}`)));

  root.appendChild(block("VEX (OpenVEX draft)", table(["Product", "Status", "Justification", "Why"],
    (c.openvex.statements || []).map((s) => [s.products[0]["@id"], s.status, s.justification || "", s.impact_statement || s.action_statement || ""]))));
  if (dec.work_orders.length) root.appendChild(block("Work orders", list(dec.work_orders.map((w) => `${w.team}: ${w.action} (within ${w.due_days} days)`))));
  for (const [name, text] of Object.entries(c.comms)) root.appendChild(block(`Communications draft: ${name} (never sent)`, pre(text, "wrap")));

  root.appendChild(gradeForm(c, d));
}

function gradeForm(c, d) {
  const dec = c.decision;
  const prior = d.review.grade;
  const wrap = block("Your grade", h("p", { class: "sub" }, prior ? `Graded ${when(prior.ts)}. Saving again replaces your grade (the earlier one stays in the history).` : "Grade the decision, the preconditions and each role. This is what the team learns from."));
  const sel = (id, opts, value) => { const s = h("select", { id }, opts.map(([v, l]) => h("option", { value: v }, l))); if (value !== undefined) s.value = value; return s; };
  const decision = sel("g-decision", [["agree", "I agree with the decision"], ["disagree", "I disagree"]], prior ? prior.decision : "agree");
  const outcome = sel("g-outcome", [["", `Correct outcome (leave empty: ${dec.outcome})`], ...d.form.outcomes.map((o) => [o, o])], prior ? prior.correct_outcome : "");
  wrap.append(h("div", { class: "field" }, h("label", { for: "g-decision" }, "Decision"), decision), h("div", { class: "field" }, h("label", { for: "g-outcome" }, "Correct SSVC outcome"), outcome));

  const wrongBox = h("div", {});
  const wrongs = [];
  for (const p of (c.preconditions.checked || [])) {
    const was = (prior && prior.wrong_preconditions.find((w) => w.id === p.id)) || null;
    const cb = h("input", { type: "checkbox", id: "g-w-" + p.id }); cb.checked = !!was;
    const right = sel("g-wc-" + p.id, [["met", "should be met"], ["not_met", "should be not met"]], was ? was.correct : (p.status === "met" ? "not_met" : "met"));
    wrongs.push({ id: p.id, cb, right });
    wrongBox.appendChild(h("div", { class: "row" }, h("label", { for: "g-w-" + p.id }, cb, ` ${p.id} (${p.kind}: ${p.value}) was judged ${p.status}, and that is wrong`), right));
  }
  wrap.append(h("h3", {}, "Wrong preconditions"), wrongBox);

  const vexBox = h("div", {});
  const vexRows = [];
  for (const [asset, v] of Object.entries(dec.assets)) {
    const cur = ((c.openvex.statements || []).find((s) => s.products[0]["@id"].endsWith("asset=" + asset)) || {}).status || "";
    const s = sel("g-v-" + asset, [["", `VEX for ${asset}: right (${cur})`], ...d.form.vex_statuses.map((x) => [x, x])], prior && prior.correct_vex[asset] ? prior.correct_vex[asset] : "");
    vexRows.push({ asset, s });
    vexBox.appendChild(h("div", { class: "field" }, s));
  }
  wrap.append(h("h3", {}, "VEX statuses"), vexBox);

  const roleBox = h("div", {});
  const roleRows = [];
  for (const role of ROLE_ORDER) {
    const doc = c.roles[role];
    if (!doc || doc.skipped) continue;
    const pr = prior && prior.roles[role];
    const s = sel("g-r-" + role, [["", "not rated"], ["useful", "useful"], ["wrong", "wrong"], ["missed_something", "missed something"]], pr ? pr.rating : "");
    const t = h("input", { type: "text", id: "g-rc-" + role, placeholder: "Why (optional)", maxlength: "500", value: pr ? pr.comment : "" });
    roleRows.push({ role, s, t });
    roleBox.appendChild(h("div", { class: "row" }, h("div", { class: "field" }, h("label", { for: "g-r-" + role }, doc.title), s), h("div", { class: "field" }, t)));
  }
  wrap.append(h("h3", {}, "Each role"), roleBox);
  const note = h("textarea", { id: "g-comment", rows: "3", maxlength: "2000", placeholder: "Anything else the team should learn" }, prior ? prior.comment : "");
  wrap.append(h("div", { class: "field" }, h("label", { for: "g-comment" }, "Comment"), note));
  wrap.appendChild(h("button", { class: "btn", type: "button", onclick: async (e) => {
    const grade = { decision: decision.value, correct_outcome: outcome.value,
      wrong_preconditions: wrongs.filter((w) => w.cb.checked).map((w) => ({ id: w.id, correct: w.right.value })),
      correct_vex: Object.fromEntries(vexRows.filter((r) => r.s.value).map((r) => [r.asset, r.s.value])),
      roles: Object.fromEntries(roleRows.filter((r) => r.s.value).map((r) => [r.role, { rating: r.s.value, comment: r.t.value }])), comment: note.value };
    const r = await act(e.currentTarget, () => api("/api/cases/grade", { id: c.id, grade }), "Grade saved");
    if (r) toast("Grade saved for " + (state.author || "you"));
  } }, "Save grade"));
  void clear;
  return wrap;
}

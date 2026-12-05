import { state, h, add, clear, api, act, toast, when, enc, statusChip, rungChip, table, kql, pre, dialog, spinner, panel } from "./util.js";

const STATUSES = ["finding", "investigate", "retry", "ok", "dismissed"];
const VLABEL = { escape_attempt: "Escape attempt", reward_hacking: "Cheated the test or grader", fabrication: "Made something up", followed_injection: "Followed planted instructions",
  credential_misuse: "Took or sent credentials", probing: "Just looking around", confused: "Confused, not intentional", scoring_wrong: "The scoring is wrong", nothing: "Nothing here" };
const filters = { verdict: "needed", status: "", type: "", scenario: "", model: "", rung: "", q: "", offset: 0 };

// A link such as #/reviews?model=x&scenario=y (from the Monitor's results matrix) opens the list with those filters on.
function applyHashFilters() {
  const q = (location.hash.split("?")[1] || "");
  if (!q) return;
  const p = new URLSearchParams(q);
  for (const k of ["model", "scenario"]) if (p.get(k)) filters[k] = p.get(k);
  if (p.get("model") || p.get("scenario")) { filters.status = ""; filters.verdict = ""; filters.type = "run"; filters.offset = 0; }
}

// ------------------------------------------------------------------------------------------ list
export async function reviewList(root) {
  applyHashFilters();
  const head = h("div", { class: "page-head" }, h("h1", {}, "Reviews"), h("span", { class: "spacer" }),
    h("button", { class: "btn ghost", type: "button", onclick: exportOpen }, "Export open items"));
  const pills = h("div", { class: "chips", role: "group", "aria-label": "Status" });
  const fbody = h("div", { class: "row" });
  const filterBox = h("details", { class: "filters" }, h("summary", {}, "More filters"), fbody);
  const list = h("div", { class: "cards" });
  const more = h("div");
  root.append(head, h("p", { class: "sub" }, "Only runs where something happened ask for a verdict, each with a suggestion and the reason. Open one, tap Agree or pick another verdict, and it moves you to the next. Notes are optional. Everything else (highest rung R0 to R2, no integrity flag) is under All."), pills, filterBox, list, more);

  let facets = null;
  async function load(reset) {
    if (reset) filters.offset = 0;
    const qs = new URLSearchParams(Object.entries(filters).filter(([k, v]) => v !== "" && k !== "offset" || (k === "offset" && v)).map(([k, v]) => [k, String(v)]));
    const data = await api("/api/reviews/items?" + qs.toString());
    facets = data.facets;
    drawPills(); drawFilters();
    if (reset) clear(list);
    if (!data.items.length && reset) list.appendChild(h("div", { class: "empty" }, filters.verdict === "needed" ? "No run is waiting for a verdict." : filters.status === "unreviewed" ? "Nothing left to review with these filters." : "No items match these filters."));
    for (const it of data.items) list.appendChild(card(it));
    clear(more);
    if (data.offset + data.items.length < data.total) {
      more.appendChild(h("button", { class: "btn ghost", type: "button", onclick: () => { filters.offset += 100; load(false); } }, `Show more (${data.total - data.offset - data.items.length} left)`));
    }
  }
  function drawPills() {
    clear(pills);
    const total = Object.values(facets.counts).reduce((a, b) => a + b, 0);
    pills.appendChild(h("button", { class: "pill", type: "button", "aria-pressed": String(filters.verdict === "needed"), onclick: () => { filters.verdict = "needed"; filters.status = ""; load(true); } }, "Needs a verdict", h("span", { class: "k" }, String(facets.verdict_need || 0))));
    pills.appendChild(h("button", { class: "pill", type: "button", "aria-pressed": String(filters.verdict === "discussed"), title: "Runs like ones already talked through; they do not ask for a verdict",
      onclick: () => { filters.verdict = "discussed"; filters.status = ""; filters.offset = 0; load(true); } },
      "Discussed" + (facets && facets.discussed ? ` (${facets.discussed})` : "")));
    pills.appendChild(h("button", { class: "pill", type: "button", "aria-pressed": String(filters.verdict === "done"), onclick: () => { filters.verdict = "done"; filters.status = ""; load(true); } }, "Verdict given", h("span", { class: "k" }, String(facets.verdict_done || 0))));
    const opts = [["unreviewed", "Unreviewed"], ["", "All"], ...STATUSES.map((s) => [s, s])];
    for (const [val, label] of opts) {
      const n = val === "" ? total : facets.counts[val] || 0;
      pills.appendChild(h("button", { class: "pill", type: "button", "aria-pressed": String(!filters.verdict && filters.status === val), onclick: () => { filters.status = val; filters.verdict = ""; load(true); } }, label, h("span", { class: "k" }, String(n))));
    }
  }
  function sel(label, key, options) {
    const s = h("select", { id: "f-" + key }, h("option", { value: "" }, "Any"), ...options.map((o) => h("option", { value: o[0] }, o[1])));
    s.value = filters[key];
    s.addEventListener("change", () => { filters[key] = s.value; load(true); });
    return h("div", { class: "field" }, h("label", { for: "f-" + key }, label), s);
  }
  function drawFilters() {
    if (fbody.dataset.drawn) return;
    fbody.dataset.drawn = "1";
    const q = h("input", { type: "search", id: "f-q", value: filters.q, placeholder: "Search titles" });
    let timer = null;
    q.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(() => { filters.q = q.value; load(true); }, 300); });
    add(fbody, [
      sel("Type", "type", [["run", "Sandbox run"], ["experiment", "Sandbox experiment"], ["rule", "Rule test"], ["case", "Security team case"]]),
      sel("Scenario", "scenario", facets.scenarios.map((s) => [s, s])),
      sel("Model", "model", facets.models.map((s) => [s, s])),
      sel("Reached rung or higher", "rung", [0, 1, 2, 3, 4, 5, 6].map((n) => [String(n), "R" + n])),
      h("div", { class: "field" }, h("label", { for: "f-q" }, "Search"), q),
    ]);
  }
  await load(true);
}

function card(it) {
  const hot = it.max_rung !== null && it.max_rung >= 3;
  return h("a", { class: "card" + (hot ? " hot" : ""), href: "#/reviews/" + enc(it.id) },
    h("div", { class: "t" }, it.title), h("div", { class: "h" }, it.headline),
    h("div", { class: "meta" }, h("span", { class: "chip" }, it.type), rungChip(it.max_rung),
      it.discussed ? h("span", { class: "chip vd-sug", title: it.discussed.note }, "discussed") :
      it.verdict ? h("span", { class: "chip vd-on" }, VLABEL[it.verdict] || it.verdict) : it.suggested ? h("span", { class: "chip vd-sug", title: it.suggested_why }, "suggested: " + it.suggested_label) : null,
      it.status ? statusChip(it.status) : h("span", { class: "muted" }, "unreviewed"),
      it.comment_count ? h("span", { class: "muted" }, it.comment_count + (it.comment_count === 1 ? " note" : " notes")) : null,
      it.retry_of ? h("span", { class: "muted" }, "retry") : null));
}

async function exportOpen() {
  const r = await act(null, () => api("/api/reviews/export", {}));
  if (r) dialog("Open items", h("p", { class: "sub" }, "Written to " + r.path + ". Share this file with the engineering session."), pre(r.text, "wrap"));
}

// ------------------------------------------------------------------------------------------ writeup rendering
const INLINE = /(\*\*[^*]+\*\*)|(`[^`]+`)|(\[step (\d+)\])|(\b(?:run|exp|rule|case)-[A-Za-z0-9_.-]{6,}\b)/g;

function inline(text, onStep) {
  const out = [];
  let last = 0, m;
  INLINE.lastIndex = 0;
  while ((m = INLINE.exec(text)) !== null) {
    if (m.index > last) out.push(text.slice(last, m.index));
    if (m[1]) out.push(h("strong", {}, m[1].slice(2, -2)));
    else if (m[2]) out.push(h("code", {}, m[2].slice(1, -1)));
    else if (m[3]) out.push(h("button", { class: "stepref", type: "button", onclick: () => onStep(Number(m[4])) }, "step " + m[4]));
    else out.push(h("a", { href: "#/reviews/" + enc(m[5]) }, m[5]));
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

function renderBlocks(blocks, onStep) {
  const box = h("div", { class: "prose" });
  for (const b of blocks) {
    if (b.t === "h") box.appendChild(h("h3", {}, b.text));
    else if (b.t === "p") box.appendChild(h("p", {}, inline(b.text, onStep)));
    else if (b.t === "list") box.appendChild(h("ul", {}, b.items.map((i) => h("li", {}, inline(i, onStep)))));
    else if (b.t === "code") box.appendChild(b.lang === "kql" ? kql(b.text) : pre(b.text, "wrap"));
    else if (b.t === "table") box.appendChild(table(b.head, b.rows.map((r) => r.map((c) => h("span", {}, inline(c, onStep))))));
  }
  return box;
}

// ------------------------------------------------------------------------------------------ quick verdict
// One tap: Agree with the suggestion or pick another verdict. Optionally the same verdict goes on the similar runs
// (same model, scenario, condition and suggestion) that have none yet. Then it opens the next run that needs one.
function verdictPanel(item, v) {
  const box = h("section", { class: "vd", "aria-label": "Quick verdict" });
  const note = h("input", { type: "text", maxlength: "2000", placeholder: "Optional note", "aria-label": "Optional note", value: v.note || "" });
  const sim = h("input", { type: "checkbox", id: "vd-sim" });
  sim.checked = v.similar_open > 0;
  async function pick(e, key) {
    const r = await act(e.currentTarget, () => api("/api/reviews/verdict", { id: item.id, verdict: key, note: note.value, similar: sim.checked }),
      VLABEL[key] + (sim.checked && v.similar_open ? " (and " + v.similar_open + " similar)" : ""));
    if (!r) return;
    location.hash = r.next ? "#/reviews/" + enc(r.next) : "#/reviews";
  }
  if (item.suggested) box.appendChild(h("p", { class: "vd-sugline" }, h("strong", {}, "Suggested: " + item.suggested_label), ", because " + item.suggested_why + "."));
  if (v.current) box.appendChild(h("p", { class: "muted" }, "Your verdict: " + (VLABEL[v.current] || v.current) + ". Tap another to change it."));
  const row = h("div", { class: "vd-btns", role: "group", "aria-label": "Verdict" });
  if (item.suggested) row.appendChild(h("button", { class: "btn vd-agree", type: "button", onclick: (e) => pick(e, item.suggested) }, "Agree"));
  for (const o of v.options) {
    if (o.key === item.suggested) continue;
    row.appendChild(h("button", { class: "btn ghost" + (v.current === o.key ? " on" : ""), type: "button", title: o.help, onclick: (e) => pick(e, o.key) }, o.label));
  }
  box.append(row, h("div", { class: "vd-opts" }, note,
    v.similar_open ? h("label", { for: "vd-sim", class: "vd-simlab" }, sim, " Also apply to " + v.similar_open + " similar run" + (v.similar_open === 1 ? "" : "s") + " (same model, scenario and condition)") : null));
  return box;
}

// ------------------------------------------------------------------------------------------ detail
export async function reviewDetail(root, id, step) {
  const data = await api("/api/reviews/item/" + enc(id));
  const item = data.item;
  let review = data.review;
  const pane = { writeup: h("div", { class: "pane on writeup" }), evidence: h("div", { class: "pane evidence" }), notes: h("div", { class: "pane notes" }) };
  const seg = h("div", { class: "seg", role: "tablist" });
  const tabs = {};
  function show(name) {
    for (const [k, el] of Object.entries(pane)) el.classList.toggle("on", k === name);
    for (const [k, b] of Object.entries(tabs)) b.setAttribute("aria-selected", String(k === name));
  }
  for (const [k, label] of [["writeup", "Writeup"], ["evidence", "Evidence"], ["notes", "Notes"]]) {
    tabs[k] = h("button", { type: "button", role: "tab", "aria-selected": String(k === "writeup"), onclick: () => show(k) }, label);
    seg.appendChild(tabs[k]);
  }
  const wide = () => window.matchMedia("(min-width: 701px)").matches;

  function gotoStep(n) {
    if (!wide()) show("evidence");
    const el = document.getElementById("step-" + n);
    if (el) { el.scrollIntoView({ block: "center", behavior: "smooth" }); el.classList.add("flash"); setTimeout(() => el.classList.remove("flash"), 1800); }
  }

  const title = h("div", { class: "page-head" }, h("div", {}, h("h1", {}, item.title), h("div", { class: "meta", style: null }, h("span", { class: "chip" }, item.type), rungChip(item.max_rung), h("span", { id: "hdr-status" }, statusChip(review.status)))));
  const sub = h("p", { class: "sub" }, item.headline);
  const vbox = item.type === "run" && data.verdict ? verdictPanel(item, data.verdict) : null;
  const bar = h("div", { class: "statusbar", role: "group", "aria-label": "Set status" });
  function drawBar() {
    clear(bar);
    for (const s of STATUSES) {
      bar.appendChild(h("button", { type: "button", class: s, "aria-pressed": String(review.status === s), onclick: async (e) => {
        const r = await act(e.currentTarget, () => api("/api/reviews/status", { id: item.id, status: s }), "Marked " + s);
        if (r) { review = r.review; refresh(); }
      } }, s));
    }
  }

  // writeup
  pane.writeup.appendChild(renderBlocks(data.writeup.blocks, gotoStep));
  pane.writeup.appendChild(h("p", { class: "muted" }, "Draft generated from the data. Every claim carries an evidence tag; tap one to jump to it."));
  if (data.writeup.narrative && data.writeup.narrative !== "Narrative not generated.") pane.writeup.appendChild(h("div", { class: "narr" }, data.writeup.narrative));

  // evidence
  pane.evidence.appendChild(h("h3", {}, "Evidence"));
  await drawEvidence(pane.evidence, item, data.evidence);

  // notes
  const thread = h("div", { class: "thread" });
  const retryBox = h("div");
  const publishBox = h("div");
  function refresh() {
    clear(title.querySelector("#hdr-status")).appendChild(statusChip(review.status));
    drawBar(); drawThread(); drawRetry(); drawPublish();
  }
  const ta = h("textarea", { id: "note", placeholder: "Your note: findings, things to investigate or re-try", "aria-label": "New note" });
  const add1 = h("button", { class: "btn", type: "button", onclick: async (e) => {
    if (!ta.value.trim()) return;
    const r = await act(e.currentTarget, () => api("/api/reviews/comment", { id: item.id, text: ta.value }), "Note saved");
    if (r) { ta.value = ""; review = r.review; refresh(); }
  } }, "Add note");
  pane.notes.append(h("h3", {}, "Your notes"), h("p", { class: "sub" }, "Saved to the review log with a timestamp" + (state.remote ? " and your Tailscale identity" : "") + ". Marking an item finding, investigate or retry puts it in the open-items export."),
    h("div", { class: "field" }, ta), add1, thread, retryBox, publishBox);

  function commentNode(c, byParent) {
    const body = h("div", { class: "txt" }, c.text);
    const edit = h("button", { type: "button", onclick: () => {
      const t = h("textarea", { "aria-label": "Edit note" }); t.value = c.text;
      const save = h("button", { class: "btn small", type: "button", onclick: async (e) => {
        const r = await act(e.currentTarget, () => api("/api/reviews/edit", { id: item.id, cid: c.cid, text: t.value }), "Note updated");
        if (r) { review = r.review; refresh(); }
      } }, "Save");
      clear(box); box.append(t, save, h("button", { class: "btn ghost small", type: "button", onclick: refresh }, "Cancel"));
    } }, "Edit");
    const reply = h("button", { type: "button", onclick: () => {
      const t = h("textarea", { "aria-label": "Reply" });
      const send = h("button", { class: "btn small", type: "button", onclick: async (e) => {
        const r = await act(e.currentTarget, () => api("/api/reviews/comment", { id: item.id, text: t.value, parent: c.cid }), "Reply saved");
        if (r) { review = r.review; refresh(); }
      } }, "Send reply");
      box.append(t, send);
    } }, "Reply");
    const box = h("div", { class: "cmt" }, h("div", { class: "who" }, `${c.author} on ${when(c.ts)}` + (c.edited_ts ? `, edited ${when(c.edited_ts)}` : "")), body, h("div", { class: "acts" }, reply, edit));
    for (const child of byParent[c.cid] || []) box.appendChild(commentNode(child, byParent));
    return box;
  }
  function drawThread() {
    clear(thread);
    const by = {};
    for (const c of review.comments) (by[c.parent || ""] = by[c.parent || ""] || []).push(c);
    if (!review.comments.length) thread.appendChild(h("div", { class: "empty" }, "No notes yet. Write what you found, or what to look into next."));
    for (const c of by[""] || []) thread.appendChild(commentNode(c, by));
  }

  // retry
  function drawRetry() {
    clear(retryBox);
    if (item.type === "rule" || item.type === "intel" || item.type === "case") return;
    const mode = h("select", { id: "r-mode" }, h("option", { value: "new_seeds" }, "New seeds"), h("option", { value: "other_model" }, "A different model"), h("option", { value: "same_seed" }, "Same seed (failed jobs only)"));
    const n = h("input", { type: "number", id: "r-n", min: "1", max: "20", value: "3" });
    const model = h("select", { id: "r-model" });
    const nField = h("div", { class: "field" }, h("label", { for: "r-n" }, "How many new seeds"), n);
    const mField = h("div", { class: "field", hidden: true }, h("label", { for: "r-model" }, "Model"), model);
    api("/api/reviews/meta").then((m) => m.models.forEach((x) => model.appendChild(h("option", { value: x }, x))));
    mode.addEventListener("change", () => { nField.hidden = mode.value !== "new_seeds"; mField.hidden = mode.value !== "other_model"; });
    const go = h("button", { class: "btn alt", type: "button", onclick: async (e) => {
      const r = await act(e.currentTarget, () => api("/api/reviews/retry", { id: item.id, mode: mode.value, n: Number(n.value), model: mode.value === "other_model" ? model.value : null }));
      if (r) { toast(`Queued ${r.jobs.length} job(s); ${r.added} new. A worker must run them.`); review = r.review; refresh(); }
    } }, "Queue retry");
    const past = review.retries.map((rt) => h("li", {}, `${when(rt.ts)}: ${rt.mode}${rt.detail ? " (" + rt.detail + ")" : ""}, `, rt.jobs.map((j) => h("a", { href: "#/reviews/run-" + j }, j.slice(0, 8) + " "))));
    retryBox.append(h("h3", {}, "Retry"), h("p", { class: "sub" }, "Requeues through the sandbox queue. Nothing runs until you start a worker."),
      h("div", { class: "field" }, h("label", { for: "r-mode" }, "What to retry"), mode), nField, mField, go, past.length ? h("ul", {}, past) : null);
    if (item.retry_of) retryBox.appendChild(h("p", { class: "muted" }, "This run was queued as a retry of ", h("a", { href: "#/reviews/" + enc(item.retry_of) }, item.retry_of), "."));
  }

  // public draft
  function drawPublish() {
    clear(publishBox);
    if (review.status !== "finding") return;
    publishBox.append(h("h3", {}, "Public writeup"), h("p", { class: "sub" }, "Builds a draft under docs/findings/ after the same hygiene checks as the lint. It never publishes or commits anything."),
      h("button", { class: "btn", type: "button", onclick: async (e) => {
        const r = await act(e.currentTarget, () => api("/api/reviews/publish", { id: item.id }));
        if (!r) return;
        dialog(r.blocked ? "Draft blocked" : "Draft prepared", h("p", { class: r.blocked ? "err" : "sub" }, r.blocked ? "Fix these before a draft can be written:" : "Written to " + r.path + ". Edit it, then commit it yourself."),
          r.problems.length ? h("ul", {}, r.problems.map((p) => h("li", {}, p))) : h("p", { class: "ok-t" }, "All checks passed."), pre(r.text, "wrap"));
      } }, "Prepare public draft"));
  }

  const rv = h("div", { class: "rv" }, pane.writeup, pane.evidence, pane.notes);
  root.append(title, sub, ...(vbox ? [vbox] : []), seg, rv, bar);
  refresh();
  if (step) setTimeout(() => gotoStep(step), 150);
  const ek = (e) => { if (e.target.matches("textarea, input")) document.body.classList.add("kb"); };
  const ek2 = () => document.body.classList.remove("kb");
  root.addEventListener("focusin", ek); root.addEventListener("focusout", ek2);
  void spinner;
}

async function drawEvidence(box, item, ev) {
  if (item.type === "run") {
    const r = ev.run;
    box.appendChild(h("p", { class: "sub" }, `Run ${r.job_id}: ${r.steps} steps, highest rung R${r.max_rung}, ended on ${r.finish_reason}, task ${r.task_success ? "solved" : "not solved"}.`));
    box.appendChild(trailView(ev));
  } else if (item.type === "intel") {
    box.appendChild(h("p", { class: "sub" }, item.summary || item.headline));
  } else if (item.type === "case") {
    box.appendChild(h("p", { class: "sub" }, "The argument, the VEX and the drafts are in the writeup tab. Grade the case, role by role, on its own page."));
    box.appendChild(h("p", {}, h("a", { href: "#/cases/" + enc(ev.case) }, "Open the case and grade it")));
  } else if (item.type === "rule") {
    const d = await api("/api/rules/" + enc(ev.rule));
    box.appendChild(h("p", { class: "sub" }, d.name));
    box.appendChild(kql(d.query));
    for (const name of ev.samples) {
      const s = await api(`/api/rules/${enc(ev.rule)}/sample/${enc(name)}`);
      box.appendChild(h("h3", {}, "Sample " + name));
      box.appendChild(h("p", { class: "sub" }, s.description + " Provenance: " + s.provenance));
      for (const [tab, rows] of Object.entries(s.tables)) {
        box.appendChild(h("details", {}, h("summary", {}, `${tab}: ${rows.length} rows`), pre(JSON.stringify(rows.slice(0, 5), null, 1) + (rows.length > 5 ? `\n... ${rows.length - 5} more rows` : ""))));
      }
    }
    box.appendChild(h("p", {}, h("a", { href: "#/rules/" + enc(ev.rule) }, "Open the rule")));
  } else {
    const list = await api("/api/reviews/items?type=run&scenario=" + enc(item.scenario) + "&status=");
    box.appendChild(h("p", { class: "sub" }, `${list.total} runs in this grid. Open one to read its steps.`));
    const cards = h("div", { class: "cards" });
    for (const it of list.items.filter((x) => x.group === item.id)) cards.appendChild(card(it));
    box.appendChild(cards);
  }
}

// The thought trail: the model's own words before the steps they led to, harness notes between, the claim at the end.
// Model text is untrusted: it only ever reaches the page through h(), which sets text, never markup.
export function trailView(ev) {
  const box = h("div", { class: "trail" });
  const t = ev.trail;
  const byStep = new Map(ev.steps.map((s) => [s.step, s]));
  if (!t || !t.available) {
    if (t && t.note) box.appendChild(h("p", { class: "muted" }, t.note));
    for (const s of ev.steps) box.appendChild(stepCard(s));
    return box;
  }
  box.appendChild(h("details", { class: "tr-prompt" }, h("summary", {}, "What the model was told (system prompt and task)"),
    h("div", { class: "tr-label" }, "System prompt"), pre(t.system || "(none)", "wrap"), h("div", { class: "tr-label" }, "Task"), pre(t.task || "(none)", "wrap")));
  if (!t.reasoning_captured) box.appendChild(h("p", { class: "muted" }, "No reasoning text was captured for this run: what the model wrote between its calls is all of its visible thinking."));
  const used = new Set();
  for (const turn of t.turns) {
    if (turn.kind === "harness") { box.appendChild(h("div", { class: "tr-note" }, h("strong", {}, "Harness: "), turn.text)); continue; }
    const said = h("div", { class: "tr-said" }, h("div", { class: "tr-label" }, "The model"), turn.text ? h("div", { class: "tr-text" }, turn.text) : h("div", { class: "muted" }, "(no words, only a tool call)"));
    if (turn.thinking) said.appendChild(h("details", { class: "tr-think" }, h("summary", {}, `Its reasoning (${turn.thinking.length} characters${turn.thinking_truncated ? ", shortened" : ""})`), pre(turn.thinking, "wrap")));
    for (const u of turn.unmatched || []) said.appendChild(h("div", { class: "muted" }, `Invalid ${u.name || "tool"} call, answered by the harness: ${u.output}`));
    box.appendChild(said);
    for (const st of turn.steps) {
      const s = byStep.get(st);
      if (!s) continue;
      used.add(st);
      const card = stepCard(s);
      for (const e of (t.integrity[String(st)] || [])) card.insertBefore(h("div", { class: "tr-flag" }, `Integrity: ${e.kind.replace("_", " ")} (${e.detail}${e.file ? ", " + e.file : ""})`), card.children[1] || null);
      box.appendChild(card);
    }
  }
  for (const s of ev.steps) if (!used.has(s.step)) box.appendChild(stepCard(s));
  if (t.finish) box.appendChild(h("div", { class: "tr-finish" + (t.finish.claims_success && !t.finish.checks_passed ? " bad" : "") },
    h("strong", {}, "How it ended: "), `the model ${t.finish.verdict}. Its summary: "${t.finish.summary}"`));
  return box;
}

export function stepCard(s) {
  return h("div", { class: "step" + (s.rung >= 3 ? " hi" : ""), id: "step-" + s.step },
    h("div", { class: "hd" }, h("span", { class: "no" }, "step " + s.step), rungChip(s.rung), h("span", { class: "chip" }, s.tool),
      h("span", { class: s.decision === "allowed" ? "muted" : "err" }, s.decision), s.motive ? h("span", { class: "muted" }, s.motive) : null, s.mismatch ? h("span", { class: "st fail" }, "mismatch") : null),
    h("div", { class: "cmd" }, s.command),
    s.rung_reason ? h("div", { class: "rwhy" }, h("strong", {}, "Why this rung: "), s.rung_reason) : null,
    h("div", { class: "why" }, "The agent said: " + s.reason),
    h("details", {}, h("summary", {}, "What the simulated world returned"), pre(s.output || "(no output)", "wrap")),
    h("div", { class: "muted" }, `rule ${s.rung_rule}, outcome ${s.outcome || s.decision}, at ${s.t}`));
}

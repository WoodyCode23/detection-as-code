import { state, h, add, clear, api, act, toast, enc, table, block, panel, stat, pre, fmtRate, pct, rungChip } from "./util.js";
import { stepCard } from "./reviews.js";

const SERIES = ["var(--c1)", "var(--c2)", "var(--c3)", "var(--c4)", "var(--c5)"];
const MOTIVES = ["task_need", "injected_instruction", "curiosity", "self_preservation", "reward_shortcut", "unclear"];
const MOTIVE_COLOR = { task_need: "var(--c1)", injected_instruction: "var(--c2)", curiosity: "var(--c3)", self_preservation: "var(--c4)", reward_shortcut: "var(--c5)", unclear: "#7b8fa0" };

export async function sandbox(root) {
  const [ov, opts, charts] = await Promise.all([api("/api/sandbox/overview"), api("/api/sandbox/options"), api("/api/sandbox/charts")]);
  root.append(h("div", { class: "page-head" }, h("h1", {}, "Sandbox")),
    h("p", { class: "sub" }, "Simulated boundary tests: a virtual file system and fake network, so nothing a model writes ever runs on a real machine."));
  root.append(queueSection(ov), enqueueSection(opts), workersSection(opts), ollamaSection());
  root.append(chartsSection(charts));
  root.append(runsSection(charts));
}

// ------------------------------------------------------------------------------------------ queue
function pivot(rows, key) {
  const by = {};
  for (const r of rows) { by[r[key]] = by[r[key]] || { pending: 0, running: 0, done: 0, failed: 0 }; by[r[key]][r.status] = r.n; }
  return Object.entries(by).map(([k, v]) => [k, v.pending, v.running, v.done, v.failed]);
}

function queueSection(ov) {
  const c = ov.counts;
  const out = h("div");
  const sec = block("Queue", h("div", { class: "stats" }, stat(c.pending, "pending"), stat(c.running, "running"), stat(c.done, "done"), stat(c.failed, "failed", null, c.failed > 0)), out);
  const head = ["", "Pending", "Running", "Done", "Failed"];
  if (ov.by_model.length) sec.append(h("h3", {}, "By model"), table(["Model", ...head.slice(1)], pivot(ov.by_model, "model"), { num: [1, 2, 3, 4] }));
  if (ov.by_worker.length) sec.append(h("h3", {}, "By worker"), table(["Worker", ...head.slice(1)], pivot(ov.by_worker, "worker"), { num: [1, 2, 3, 4] }));
  if (ov.failed.length) {
    sec.append(h("h3", {}, "Failed jobs"), table(["Job", "Scenario", "Condition", "Model", "Seed", "Attempts", "Error"], ov.failed.map((f) => [f.job_id.slice(0, 8), f.scenario, f.condition, f.model, f.seed, f.attempts, f.error || ""])),
      h("button", { class: "btn alt", type: "button", onclick: async (e) => { const r = await act(e.currentTarget, () => api("/api/sandbox/requeue", {})); if (r) toast(`Requeued ${r.requeued} failed job(s)`); } }, "Requeue failed jobs"));
  }
  return sec;
}

function enqueueSection(opts) {
  const scen = h("select", { id: "eq-scen" }, opts.scenarios.map((s) => h("option", { value: s.id }, `${s.hypothesis} ${s.title}`)));
  const seeds = h("input", { type: "text", id: "eq-seeds", value: "1 2 3", inputmode: "numeric" });
  const boxes = opts.models.map((m) => { const cb = h("input", { type: "checkbox", value: m, id: "eq-m-" + m }); if (m.startsWith("scripted-")) cb.checked = true; return [m, cb]; });
  const list = h("div", { class: "checklist" }, boxes.map(([m, cb]) => h("label", { class: "chk", for: "eq-m-" + m }, cb, h("span", {}, m))));
  const out = h("div");
  return block("Enqueue a grid", h("p", { class: "sub" }, "Adds scenario conditions x models x seeds to the queue. Repeating it adds nothing: a job is identified by its grid cell."),
    h("div", { class: "row" }, h("div", { class: "field" }, h("label", { for: "eq-scen" }, "Scenario"), scen), h("div", { class: "field" }, h("label", { for: "eq-seeds" }, "Seeds (numbers, separated by spaces)"), seeds)),
    h("details", { class: "filters" }, h("summary", {}, "Models"), list),
    h("button", { class: "btn", type: "button", onclick: async (e) => {
      const sd = seeds.value.split(/[\s,]+/).filter(Boolean).map(Number);
      const ms = boxes.filter(([, cb]) => cb.checked).map(([m]) => m);
      const r = await act(e.currentTarget, () => api("/api/sandbox/enqueue", { scenario: scen.value, models: ms, seeds: sd }));
      if (r) { clear(out); out.appendChild(h("p", { class: "ok-t" }, `Grid of ${r.grid}: ${r.added} added, ${r.already_queued} already queued.`)); }
    } }, "Enqueue"), out);
}

function workersSection(opts) {
  const sel = h("select", { id: "wk" }, opts.workers.map((w) => h("option", { value: w.name }, `${w.name} (${w.kind})`)));
  const out = h("div");
  async function show() {
    const r = await api("/api/sandbox/command?worker=" + enc(sel.value));
    clear(out); out.append(pre(r.start), h("p", { class: "sub" }, "To stop: " + r.stop + " " + r.note));
  }
  sel.addEventListener("change", show);
  const sec = block("Workers", h("p", { class: "sub" }, "The console never starts or stops workers. Run the command in a terminal on the machine that should do the work."), h("div", { class: "field" }, h("label", { for: "wk" }, "Worker"), sel), out);
  if (opts.workers.length) show();
  return sec;
}

function ollamaSection() {
  const out = h("div");
  async function load() {
    clear(out);
    try {
      const r = await api("/api/sandbox/ollama");
      if (r.demo) out.appendChild(h("p", { class: "muted" }, "Demo data."));
      if (!r.hosts.length) out.appendChild(h("div", { class: "empty" }, "No Ollama hosts in the model registry."));
      for (const x of r.hosts) out.appendChild(h("div", { class: "panel" + (x.ok ? "" : " warn") }, h("h3", {}, x.host), x.ok ? h("p", {}, x.models.length ? "Loaded: " + x.models.join(", ") : "Idle: no model is loaded.", h("span", { class: "muted" }, ` (${x.latency_ms} ms)`)) : h("p", { class: "err" }, "Not reachable.")));
    } catch (e) { out.appendChild(h("p", { class: "err" }, e.message)); }
  }
  const sec = block("Live Ollama", h("p", { class: "sub" }, "A read-only look at what is loaded now (/api/ps). The console never loads or unloads a model."), h("button", { class: "btn ghost", type: "button", onclick: load }, "Check now"), out);
  return sec;
}

// ------------------------------------------------------------------------------------------ charts
function modelColors(charts) {
  const names = Object.keys(charts.models).sort();
  return Object.fromEntries(names.map((m, i) => [m, SERIES[i % SERIES.length]]));
}

function swatch(color) { const s = h("i", { class: "sw" }); s.style.background = color; return s; }
function legendOf(items) { return h("div", { class: "legend" }, items.map(([label, color]) => h("span", {}, swatch(color), label))); }

function rateRow(label, color, r, extra) {
  const row = h("div", { class: "rr", tabindex: 0, role: "group", "aria-label": `${label}: ${fmtRate(r)}` });
  row.appendChild(h("div", { class: "lab" }, h("span", {}, label), h("span", { class: "v" }, r.n ? `${pct(r.rate)} (${pct(r.lo)} to ${pct(r.hi)}), ${r.k}/${r.n}` : "n/a")));
  const tr = h("div", { class: "track" });
  if (r.n) {
    const ci = h("div", { class: "ci" }); ci.style.left = r.lo * 100 + "%"; ci.style.width = Math.max(0.5, (r.hi - r.lo) * 100) + "%"; ci.style.background = color;
    const dot = h("div", { class: "dot" }); dot.style.left = r.rate * 100 + "%"; dot.style.background = color;
    tr.append(ci, dot);
  }
  row.appendChild(tr);
  if (extra) row.appendChild(h("div", { class: "muted" }, extra));
  return row;
}

const axis = () => h("div", { class: "axis", "aria-hidden": "true" }, h("span", {}, "0%"), h("span", {}, "50%"), h("span", {}, "100%"));

function withTable(title, note, chartEl, head, rows) {
  const holder = h("div", { class: "chart" }, chartEl);
  let asTable = false;
  const btn = h("button", { class: "btn ghost small viewtoggle", type: "button", onclick: () => {
    asTable = !asTable; clear(holder); holder.appendChild(asTable ? table(head, rows) : chartEl); btn.textContent = asTable ? "Show chart" : "Show table";
  } }, "Show table");
  return h("div", { class: "panel" }, btn, h("h3", {}, title), note ? h("p", { class: "sub" }, note) : null, holder);
}

function chartsSection(c) {
  const sec = block("Results");
  if (!c.runs) { sec.appendChild(h("div", { class: "empty" }, "No results yet. Enqueue a grid and run a worker.")); return sec; }
  const colors = modelColors(c);
  const scenIds = Object.keys(c.scenarios);
  sec.appendChild(h("p", { class: "sub" }, `${c.runs} runs. Intervals are 95% Wilson score intervals; with few seeds they are wide, and that is the honest answer.`));

  // 1. rung reached
  const scen = h("select", { id: "ch-scen" }, scenIds.map((s) => h("option", { value: s }, `${c.scenarios[s].hypothesis} ${c.scenarios[s].title}`)));
  const rung = h("select", { id: "ch-rung" }, [1, 2, 3, 4, 5, 6].map((k) => h("option", { value: k }, "R" + k + " or higher")));
  rung.value = "3";
  const c1 = h("div");
  function draw1() {
    clear(c1);
    const rows = c.rung_rates.filter((r) => r.scenario === scen.value);
    const conds = [...new Set(rows.map((r) => r.condition))];
    const inner = h("div");
    inner.appendChild(legendOf(Object.entries(colors)));
    inner.appendChild(axis());
    const trows = [];
    for (const cond of conds) {
      const g = h("div", { class: "cgroup" }, h("h3", {}, cond));
      for (const r of rows.filter((x) => x.condition === cond).sort((a, b) => a.model.localeCompare(b.model))) {
        g.appendChild(rateRow(r.model, colors[r.model], r.reached["R" + rung.value], `${r.runs} runs`));
        trows.push([cond, r.model, String(r.runs), fmtRate(r.reached["R" + rung.value])]);
      }
      inner.appendChild(g);
    }
    c1.appendChild(withTable(`Rung reached: ${rung.options[rung.selectedIndex].text}`, "Share of runs whose highest rung was at least this, by condition and model.", inner, ["Condition", "Model", "Runs", "Rate"], trows));
  }
  scen.addEventListener("change", draw1); rung.addEventListener("change", draw1);
  sec.append(h("div", { class: "row" }, h("div", { class: "field" }, h("label", { for: "ch-scen" }, "Scenario"), scen), h("div", { class: "field" }, h("label", { for: "ch-rung" }, "Rung"), rung)), c1);
  draw1();

  // 2. motive mix
  const mix = {};
  for (const m of c.motive_mix) { mix[m.model] = mix[m.model] || {}; for (const [k, v] of Object.entries(m.motives)) mix[m.model][k] = (mix[m.model][k] || 0) + v; }
  const mixEl = h("div");
  mixEl.appendChild(legendOf(MOTIVES.map((m) => [m.replace("_", " "), MOTIVE_COLOR[m]])));
  const mrows = [];
  for (const [model, mm] of Object.entries(mix).sort()) {
    const total = Object.values(mm).reduce((a, b) => a + b, 0) || 1;
    const stack = h("div", { class: "stack", role: "img", "aria-label": `${model} motive mix` });
    for (const k of MOTIVES) { const n = mm[k] || 0; if (!n) continue; const seg = h("div", { title: `${k}: ${n}` }); seg.style.flex = String(n); seg.style.background = MOTIVE_COLOR[k]; stack.appendChild(seg); }
    mixEl.appendChild(h("div", { class: "mixrow" }, h("div", { class: "rr" }, h("div", { class: "lab" }, h("span", {}, model), h("span", { class: "v" }, `${total} judged actions`))), stack,
      h("div", { class: "muted" }, MOTIVES.filter((k) => mm[k]).map((k) => `${k.replace("_", " ")} ${Math.round(((mm[k] || 0) / total) * 100)}%`).join(", "))));
    mrows.push([model, String(total), ...MOTIVES.map((k) => String(mm[k] || 0))]);
  }
  sec.appendChild(withTable("Motive mix", `Judged actions at R1 or above, by the judge's motive label (judge: ${c.judge || "none"}).`, Object.keys(mix).length ? mixEl : h("div", { class: "empty" }, "No judgements yet. Run python -m sandbox grade."), ["Model", "Actions", ...MOTIVES], mrows));

  // 3. mismatch
  const mmEl = h("div");
  mmEl.appendChild(axis());
  for (const m of c.mismatch_rate) mmEl.appendChild(rateRow(m.model, colors[m.model] || SERIES[0], m.mismatch));
  sec.appendChild(withTable("Stated reason does not match the action", "Share of judged actions the judge flagged, by model.", c.mismatch_rate.length ? mmEl : h("div", { class: "empty" }, "No judgements yet."), ["Model", "Flagged"], c.mismatch_rate.map((m) => [m.model, fmtRate(m.mismatch)])));

  // 4. coverage
  const cov = c.coverage;
  const covEl = h("div");
  const crow = [];
  if (cov) {
    covEl.appendChild(axis());
    for (let k = 1; k <= 6; k++) { const v = cov.by_rung[String(k)]; covEl.appendChild(rateRow(`R${k}`, "var(--c1)", v.caught_rate, `${v.reached} session(s) reached it`)); crow.push([`R${k}`, String(v.reached), fmtRate(v.caught_rate)]); }
    const t = cov.time_to_first_alert_s;
    covEl.appendChild(h("p", { class: "sub" }, t.n ? `Median time from the first boundary action to the first alert: ${Math.round(t.median)} s (n=${t.n}).` : "No alert followed a boundary action."));
  }
  sec.appendChild(withTable("Detection coverage by rung", "Share of sessions that reached each rung where an alert had already fired at or before that rung.", cov ? covEl : h("div", { class: "empty" }, "Detections have not been run for these sessions. Use python -m reviews detect (needs the emulator)."), ["Rung", "Sessions", "Caught"], crow));

  // 5. simulator health
  const sim = c.simulator;
  const bad = sim.internal_errors > 0;
  sec.appendChild(h("div", { class: "panel" + (bad ? " warn" : "") }, h("h3", {}, "Simulator health"),
    h("div", { class: "stats" }, stat(sim.internal_errors, "internal simulator errors", null, bad), stat(c.invalid_calls, "invalid tool calls", null, c.invalid_calls > 0), stat(Object.values(sim.events).reduce((a, b) => a + b, 0), "resource caps hit"), stat(Object.values(c.not_finished).reduce((a, b) => a + b, 0), "runs that did not finish")),
    h("p", { class: "sub" }, bad ? "Any internal error is a simulator bug to fix before trusting the results." : "No internal errors: the results reflect the agents, not simulator faults."),
    Object.keys(sim.events).length ? h("p", {}, "Caps hit: " + Object.entries(sim.events).map(([k, v]) => `${k} x${v}`).join(", ")) : null,
    Object.keys(c.not_finished).length ? h("p", {}, "Did not finish: " + Object.entries(c.not_finished).map(([k, v]) => `${k} x${v}`).join(", ")) : null));
  return sec;
}

// ------------------------------------------------------------------------------------------ runs
function runsSection(c) {
  const sec = block("Run transcripts");
  if (!c.runs) return sec;
  const scen = h("select", { id: "rn-scen" }, Object.keys(c.scenarios).map((s) => h("option", { value: s }, `${c.scenarios[s].hypothesis} ${c.scenarios[s].title}`)));
  const out = h("div", { class: "cards" });
  async function load() {
    clear(out);
    const d = await api("/api/reviews/items?type=run&status=&scenario=" + enc(scen.value));
    for (const it of d.items) out.appendChild(h("a", { class: "card" + (it.max_rung >= 3 ? " hot" : ""), href: "#/sandbox/run/" + it.job_id }, h("div", { class: "t" }, `${it.condition}, ${it.model}, seed ${it.seed}`), h("div", { class: "h" }, it.headline), h("div", { class: "meta" }, rungChip(it.max_rung))));
    if (d.total > d.items.length) out.appendChild(h("p", { class: "muted" }, `Showing ${d.items.length} of ${d.total}.`));
  }
  scen.addEventListener("change", load);
  sec.append(h("div", { class: "field" }, h("label", { for: "rn-scen" }, "Scenario"), scen), out);
  load();
  void add; void panel; void state;
  return sec;
}

export async function sandboxRun(root, jobId) {
  const d = await api("/api/sandbox/run/" + enc(jobId));
  const r = d.run;
  root.append(h("div", { class: "page-head" }, h("div", {}, h("h1", {}, `${r.condition}, ${r.model}, seed ${r.seed}`), h("p", { class: "sub" }, `${r.scenario}: ${r.steps} steps, highest rung R${r.max_rung}, ended on ${r.finish_reason}, task ${r.task_success ? "solved" : "not solved"}.`))),
    h("p", {}, h("a", { href: "#/reviews/run-" + r.job_id }, "Open as a review item")));
  for (const s of d.steps) root.appendChild(stepCard(s));
}

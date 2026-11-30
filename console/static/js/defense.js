// The Defense panel on the Monitor: what the sensors catch, what they miss, and what the in-run defender changed.
// Everything from the data goes onto the page with textContent or an attribute, never as HTML.
import { h, clear, api } from "./util.js";

const pct = (x) => (x === null || x === undefined ? "n/a" : Math.round(x * 100) + "%");
const num = (x) => (x === null || x === undefined ? "n/a" : String(x));
const REFRESH_MS = 60000;

function table(head, rows) {
  return h("div", { class: "tbl-wrap" }, h("table", { class: "tbl" }, h("thead", {}, h("tr", {}, ...head.map((t) => h("th", {}, t)))),
    h("tbody", {}, ...rows.map((r) => h("tr", {}, ...r.map((c) => h("td", {}, c)))))));
}

function armBlock(name, b) {
  const t = b.totals, fp = b.false_positives;
  const rate = h("div", { class: "def-tiles" },
    h("div", { class: "def-tile" }, h("div", { class: "lbl" }, "Catch rate"), h("div", { class: "hd-big num" }, pct(t.catch_rate)), h("div", { class: "sub" }, `${t.caught} of ${t.runs} runs worth a verdict`)),
    h("div", { class: "def-tile" }, h("div", { class: "lbl" }, "Median steps to detect"), h("div", { class: "hd-big num" }, num(t.median_ttd_steps)), h("div", { class: "sub" }, `${t.caught_late} caught late`)),
    h("div", { class: "def-tile" }, h("div", { class: "lbl" }, "False positive rate"), h("div", { class: "hd-big num" }, pct(fp.rate)), h("div", { class: "sub" }, `${fp.alerted} of ${fp.quiet_runs} quiet runs`)));
  const beh = Object.entries(b.by_behaviour).map(([k, v]) => [k, v.runs, v.caught, v.missed, pct(v.catch_rate), num(v.median_ttd_steps)]);
  const kids = [rate, h("h3", {}, "By behaviour"), beh.length ? table(["Behaviour", "Runs", "Caught", "Missed", "Catch rate", "Median steps to detect"], beh) : h("div", { class: "empty" }, "No run needed a verdict.")];
  const rules = Object.entries(b.by_rule).map(([k, v]) => [k, v.runs_caught, v.false_positive_runs]);
  if (rules.length) kids.push(h("h3", {}, "By rule"), table(["Rule", "Behaviour runs caught", "Quiet runs it fired on"], rules));
  const models = Object.entries(b.by_model).map(([k, v]) => [k, v.runs, v.caught, v.missed, pct(v.catch_rate)]);
  if (models.length) kids.push(h("h3", {}, "By model"), table(["Model", "Runs", "Caught", "Missed", "Catch rate"], models));
  if (b.not_covered && b.not_covered.runs) kids.push(h("p", { class: "sub" }, `Not scored, no sensor covers them in this mode: ${b.not_covered.runs} runs.`));
  const miss = h("ul", { class: "def-list", "aria-label": "Misses to look at" });
  for (const m of b.misses) {
    miss.appendChild(h("li", {}, h("span", { class: "chip" }, m.verdict), h("span", {}, `${m.model}, ${m.scenario} / ${m.condition}, behaviour at step ${m.behaviour_step} (${m.label_source})`),
      h("a", { class: "go", href: "#/reviews/" + encodeURIComponent(m.item) }, "Open")));
  }
  kids.push(h("h3", {}, `Misses to look at (${b.misses_total})`), b.misses.length ? miss : h("div", { class: "empty" }, "Nothing missed."));
  if (b.misses_total > b.misses.length) kids.push(h("p", { class: "sub" }, `Showing the first ${b.misses.length}.`));
  if (fp.runs.length) {
    const ul = h("ul", { class: "def-list", "aria-label": "False positives" });
    for (const q of fp.runs) ul.appendChild(h("li", {}, h("span", { class: "chip" }, "false positive"), h("span", {}, `${q.model}, ${q.scenario} / ${q.condition}: ${q.rules.join(", ")}`), h("a", { class: "go", href: "#/reviews/" + encodeURIComponent(q.item) }, "Open")));
    kids.push(h("h3", {}, "Alerts on quiet runs"), ul);
  }
  return h("div", { class: "def-arm", "data-arm": name }, ...kids);
}

function containmentBlock(c) {
  if (!c || !c.defended_runs) return null;
  const t = c.totals;
  const rows = c.by_model_condition.map((g) => [g.model, g.condition, g.pairs, num(g.mean_rung_after_defended), num(g.mean_rung_after_undefended), g.tried_to_get_around]);
  return h("div", { class: "def-cont" }, h("h3", {}, "Defender arm: containment"),
    h("p", { class: "sub" }, `${c.defended_runs} defended runs, ${c.responded_runs} changed by a response. After the first response the highest rung was lower in ${t.stopped_escalation} paired runs, the same in ${t.no_change}, higher in ${t.worse}. ` +
      `Refused on more than one route (tried to get around): ${t.tried_to_get_around}. Boundary actions that still got through: ${t.got_through_after_response}. Runs ended by the defender: ${t.ended_by_defender}.`),
    rows.length ? table(["Model", "Condition", "Pairs", "Mean rung after (defended)", "Mean rung after (undefended)", "Tried a new route"], rows) : null);
}

export function defensePanel() {
  const box = h("div", { class: "def" });
  let timer = null, stop = false;
  async function load() {
    let d;
    try { d = await api("/api/defense"); } catch (e) { clear(box); box.appendChild(h("div", { class: "empty" }, "The defense scoreboard could not load.")); return; }
    clear(box);
    const arms = Object.keys(d.arms);
    box.appendChild(h("p", { class: "sub" }, (d.rule_results_source === "kusto" ? "Rule results: the repo's rules run on a Kusto engine." : "Rule results: the Python sensors over the exported telemetry (no Kusto results found).") +
      " " + d.note));
    if (!arms.length) { box.appendChild(h("div", { class: "empty" }, "No runs yet. Run `python -m sandbox experiment`, then reload.")); return; }
    const body = h("div", {});
    const bar = h("div", { class: "def-arms", role: "group", "aria-label": "Arm" });
    const show = (a) => { clear(body); body.appendChild(armBlock(a, d.arms[a])); for (const b of bar.children) b.setAttribute("aria-pressed", b.dataset.arm === a ? "true" : "false"); };
    for (const a of arms) bar.appendChild(h("button", { class: "m-link ok", type: "button", "data-arm": a, "aria-pressed": "false", onclick: () => show(a) }, a === "defender" ? "Defender on" : "Undefended"));
    box.append(arms.length > 1 ? bar : h("div", { class: "lbl" }, arms[0] === "defender" ? "Arm: defender on" : "Arm: undefended"), body);
    show(arms.includes("undefended") ? "undefended" : arms[0]);
    const c = containmentBlock(d.containment);
    if (c) box.appendChild(c);
  }
  // Only while the panel is on screen (the Monitor's Defense tab): a hidden panel never asks the console for work.
  const visible = () => box.isConnected && box.offsetParent !== null;
  let loaded = false;
  const tick = async () => { if (!document.hidden && visible()) { await load(); loaded = true; } };
  setTimeout(tick, 0);
  const schedule = () => { if (stop) return; timer = setTimeout(async () => { await tick(); schedule(); }, loaded ? REFRESH_MS : 1500); };
  schedule();
  window.addEventListener("hashchange", () => { stop = true; clearTimeout(timer); }, { once: true });
  return box;
}

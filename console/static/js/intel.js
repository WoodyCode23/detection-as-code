import { h, clear, api, act, table, block, panel, stat, pre } from "./util.js";

export async function intel(root) {
  const d = await api("/api/intel");
  const out = h("div");
  const status = h("div");
  const run = h("button", { class: "btn", type: "button", onclick: async (e) => {
    clear(status);
    const r = await act(e.currentTarget, () => api("/api/intel/run", {}));
    if (!r) return;
    status.appendChild(h("p", { class: "spin" }, "Pulling feeds and triaging. This can take a minute."));
    for (let i = 0; i < 400; i++) {
      await new Promise((res) => setTimeout(res, 2000));
      const j = await api("/api/jobs/" + r.job);
      if (j.state === "running") continue;
      clear(status);
      if (j.state === "failed") status.appendChild(h("div", { class: "panel warn" }, h("p", { class: "err" }, j.error)));
      else { status.appendChild(h("p", { class: "ok-t" }, `Done: ${j.result.findings} findings, ${j.result.disclosures} disclosures.`)); clear(root); await intel(root); }
      return;
    }
  } }, "Run intel");
  root.append(h("div", { class: "page-head" }, h("h1", {}, "Intel"), h("span", { class: "spacer" }), run), status);
  root.appendChild(h("p", { class: "sub" }, "Reads intel-out/. Running intel pulls the public feeds (CISA KEV, NVD, EPSS, OSV, disclosures) for the configured stack; nothing leaves this machine except those requests."));
  if (!d.available) { root.appendChild(h("div", { class: "empty" }, d.message)); return; }
  root.appendChild(h("p", { class: "muted" }, `Report of ${d.generated}. Stack: ${d.meta.stack} (${d.meta.stack_kind}).`));

  const counts = { P1: 0, P2: 0, P3: 0, P4: 0 };
  d.findings.forEach((f) => { counts[f.priority]++; });
  root.appendChild(h("div", { class: "stats" }, ...Object.entries(counts).map(([p, n]) => stat(n, p, null, (p === "P1" || p === "P2") && n > 0))));

  root.append(block("Findings, P1 to P4", table(["Pri", "Asset", "Software", "CVE", "Score", "KEV", "Why"],
    d.findings.map((f) => [h("span", { class: "st " + (f.priority <= "P2" ? "fail" : "") }, f.priority), f.asset, f.software, f.cve, String(f.score), f.in_kev ? (f.ransomware ? "yes, ransomware" : "yes") : "no", f.reasons.join("; ")]), { num: [4] })));
  root.append(block("By asset", table(["Asset", "P1", "P2", "P3", "P4"], Object.entries(d.by_asset).map(([a, c]) => [a, c.P1 || 0, c.P2 || 0, c.P3 || 0, c.P4 || 0]), { num: [1, 2, 3, 4] })));

  const board = h("div", { class: "grid two" });
  for (const [s, vs] of Object.entries(d.board)) {
    board.appendChild(panel(s, vs.length ? h("ul", {}, vs.map((v) => h("li", {}, h("strong", {}, v.name), `: ${v.plan}` + (v.disclosures ? `, ${v.disclosures} disclosure(s)` : "") + (v.scorecard ? `, KEV 24m: ${v.scorecard.kev_24m}, signal ${v.scorecard.signal}` : "")))) : h("p", { class: "muted" }, "None")));
  }
  root.append(block("Vendor lifecycle", board));
  root.append(block("Disclosures", d.disclosures.length ? table(["Date", "Vendor", "Level", "Organisation", "Detail"], d.disclosures.map((x) => [x.date || "", x.vendor, x.level, x.org, x.description])) : h("div", { class: "empty" }, "No disclosures matched your vendors in the lookback window.")));
  root.append(block("Sources", table(["Source", "Level", "Status", "Detail"], d.sources.map((s) => [s.source, s.level, h("span", { class: s.status === "ok" ? "ok-t" : "err" }, s.status), s.message]))));
  if (d.notes.length) root.append(block("Notes", h("ul", {}, d.notes.slice(0, 40).map((n) => h("li", {}, n)))));
  void pre;
}

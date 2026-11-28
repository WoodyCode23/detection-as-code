import { h, clear, api, act, block, panel, when, toast } from "./util.js";

export async function deploy(root) {
  const d = await api("/api/deploy");
  const exp = d.export;
  const box = h("div");
  function drawExport(e) {
    clear(box);
    box.append(h("div", { class: "stats" },
      h("div", { class: "panel stat" }, h("div", { class: "n" + (e.current ? "" : " bad") }, e.current ? "Current" : e.files ? "Stale" : "None"), h("div", { class: "l" }, "ARM export status")),
      h("div", { class: "panel stat" }, h("div", { class: "n" }, `${e.files}/${e.expected}`), h("div", { class: "l" }, "template files present")),
      h("div", { class: "panel stat" }, h("div", { class: "n" }, e.exported ? e.exported.slice(0, 10) : "never"), h("div", { class: "l" }, "last exported"))),
      h("p", { class: "sub" }, `SecurityInsights apiVersion ${e.api_version}. ` + (e.stale.length && e.files ? `${e.stale.length} file(s) differ from the rules.` : "")));
  }
  drawExport(exp);
  root.append(h("div", { class: "page-head" }, h("h1", {}, "Deploy")),
    block("Sentinel export", box, h("div", { class: "row" }, h("button", { class: "btn", type: "button", onclick: async (e) => {
      const r = await act(e.currentTarget, () => api("/api/rules/export", {}), "Exported");
      if (r) drawExport(r.status);
    } }, "Export all rules to ARM"))));

  const list = h("div", { class: "checklist" });
  const count = h("p", { class: "sub" });
  function tally() { const n = d.runbook.filter((i) => i.done).length; count.textContent = `${n} of ${d.runbook.length} done. Ticks are saved on this machine and survive restarts.`; }
  let section = null;
  for (const it of d.runbook) {
    if (it.section !== section) { section = it.section; list.appendChild(h("h3", {}, section)); }
    const cb = h("input", { type: "checkbox", id: "rb-" + it.key });
    cb.checked = !!it.done;
    const lab = h("label", { class: "chk" + (it.done ? " done" : ""), for: "rb-" + it.key }, cb, h("span", {}, it.text));
    cb.addEventListener("change", async () => {
      try { await api("/api/deploy/tick", { key: it.key, done: cb.checked }); it.done = cb.checked ? "now" : null; lab.classList.toggle("done", cb.checked); tally(); }
      catch (e) { cb.checked = !cb.checked; toast(e.message, true); }
    });
    list.appendChild(lab);
  }
  tally();
  root.append(block("Trial runbook", h("p", { class: "sub" }, "From docs/trial-runbook.md. Read the full text there; this is the checklist."), count, list));
  void panel; void when;
}

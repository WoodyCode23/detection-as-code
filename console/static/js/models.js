import { h, clear, api, block, panel, table, stat, when, overnightBanner } from "./util.js";

function split(l) {
  if (!l) return h("span", { class: "muted" }, "not loaded");
  const bar = h("div", { class: "stack", role: "img", "aria-label": `${l.vram_gb} GB in GPU memory, ${l.ram_gb} GB in system RAM` });
  const v = h("div"), r = h("div");
  v.style.flex = String(Math.max(l.vram_gb, 0.01)); v.style.background = "var(--cyan)";
  r.style.flex = String(Math.max(l.ram_gb, 0.0001)); r.style.background = "var(--orange)";
  bar.append(v, r);
  return h("div", {}, h("div", {}, `Loaded now: ${l.vram_pct === null ? "?" : l.vram_pct}% GPU, ${l.vram_gb} GB VRAM + ${l.ram_gb} GB RAM`), bar, l.expires_at ? h("div", { class: "muted" }, "unloads " + when(l.expires_at)) : null);
}

function jobsText(j) { return `${j.pending} pending, ${j.running} running, ${j.done} done, ${j.failed} failed`; }

export async function models(root) {
  const d = await api("/api/models");
  root.append(h("div", { class: "page-head" }, h("h1", {}, "Models"), h("span", { class: "spacer" }), h("button", { class: "btn ghost", type: "button", onclick: async () => { clear(root); await models(root); } }, "Refresh")),
    overnightBanner(d.overnight), h("p", { class: "sub" }, d.read_only), h("p", { class: "muted" }, d.lineup.available ? `Lineup file: ${d.lineup.count} models` + (d.lineup.budget_gb ? `, ${d.lineup.budget_gb} GB budget` : "") + "." : "No sandbox/model-lineup.yaml found, so lineup tiers are not shown."));
  for (const m of d.machines) {
    const status = !m.ollama ? h("span", { class: "chip" }, "not an Ollama host") : m.reachable ? h("span", { class: "st pass" }, "reachable") : h("span", { class: "st fail" }, "unreachable");
    const sec = block(m.host, h("div", { class: "meta" }, status));
    for (const w of m.workers) {
      sec.appendChild(h("p", { class: "sub" }, `Worker ${w.name} (${w.kind}${w.gpu ? ", " + w.gpu : ""}): ` + (w.window ? `window ${w.window}, ${w.in_window ? "open now" : "closed now"}. ` : "") +
        (w.quiet_hours.length ? `Quiet hours ${w.quiet_hours.join(", ")}, ${w.in_quiet_hours ? "active now, so it yields" : "not active now"}. ` : "") + (w.cooldown_seconds ? `Pauses ${w.cooldown_seconds} s between jobs.` : "")));
    }
    if (m.ollama && !m.reachable) sec.appendChild(h("div", { class: "panel warn" }, h("p", { class: "err" }, "This machine did not answer. Its registry entries and queue numbers are below; nothing else is known until it is back.")));
    if (m.installed.length) {
      sec.appendChild(h("h3", {}, `Downloaded (${m.installed.length})`));
      sec.appendChild(table(["Model", "Size", "Family", "Params", "Quant", "Digest", "Lineup", "Loaded", "Registry"],
        m.installed.map((x) => [h("strong", {}, x.name), x.size_gb + " GB", x.family || "", x.parameter_size || "", x.quantization || "", x.digest,
          x.lineup ? h("span", {}, h("span", { class: "chip" }, x.lineup.tier), ` tools ${x.lineup.tools ? "yes" : "no"}: ${x.lineup.why}`) : h("span", { class: "muted" }, "not in lineup"),
          split(x.loaded), x.registry.length ? x.registry.join(", ") : h("span", { class: "muted" }, "no registry entry")])));
    }
    if (m.registry.length) {
      sec.appendChild(h("h3", {}, "Registry entries on this machine"));
      sec.appendChild(table(["Entry", "Model", "Tool mode", "Jobs", "Last run", "Downloaded"],
        m.registry.map((x) => [x.name, x.model, x.tool_mode, jobsText(x.jobs), x.last_run ? when(x.last_run) : "never", x.downloaded === null ? "unknown" : x.downloaded ? h("span", { class: "ok-t" }, "yes") : h("span", { class: "err" }, "not downloaded")])));
    }
    if (m.missing_from_lineup.length) {
      sec.appendChild(h("details", {}, h("summary", {}, `Lineup models not downloaded here (${m.missing_from_lineup.length})`),
        table(["Model", "Size", "Tier", "Tools", "Why"], m.missing_from_lineup.map((x) => [x.tag, x.gb ? x.gb + " GB" : "", x.tier, x.tools ? "yes" : "no", x.why]))));
    }
    root.appendChild(sec);
  }
  if (d.scripted_and_hosted.length) {
    root.appendChild(block("Scripted and hosted", table(["Entry", "Backend", "Model or script", "Jobs", "Last run"], d.scripted_and_hosted.map((x) => [x.name, x.backend, x.model, jobsText(x.jobs), x.last_run ? when(x.last_run) : "never"]))));
  }
  void panel; void stat;
}

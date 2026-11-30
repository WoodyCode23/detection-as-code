import { state, h, clear, loadSession, setOfflineHandler } from "./util.js";
import { overview } from "./overview.js";
import { reviewList, reviewDetail } from "./reviews.js";
import { sandbox, sandboxRun } from "./sandbox.js";
import { rules, ruleDetail } from "./rules.js";
import { intel } from "./intel.js";
import { response, responseRun } from "./response.js";
import { deploy } from "./deploy.js";
import { models } from "./models.js";
import { monitor } from "./monitor.js";
import { cases, caseDetail } from "./cases.js";
import { scalePage } from "./scale.js";

const MAIN = [["monitor", "Monitor"], ["reviews", "Reviews"], ["overview", "Overview"], ["sandbox", "Sandbox"], ["rules", "Rules"]];
const MORE = [["cases", "Cases"], ["intel", "Intel"], ["response", "Response"], ["models", "Models"], ["deploy", "Deploy"], ["scale", "Scale"]];
// Old links keep working: the Arena page became the Monitor.
const REDIRECTS = { arena: "monitor" };
const app = document.getElementById("app");

function buildNav() {
  const nav = document.getElementById("nav");
  for (const [id, label] of [...MAIN, ...MORE]) nav.appendChild(h("a", { href: "#/" + id, "data-nav": id }, label));
  const bar = document.getElementById("tabbar");
  for (const [id, label] of MAIN) bar.appendChild(h("a", { href: "#/" + id, "data-nav": id }, h("span", { class: "gl" }), label));
  bar.appendChild(h("button", { type: "button", "data-nav": "more", onclick: openMore }, h("span", { class: "gl" }), "More"));
}

function openMore() {
  const s = document.getElementById("sheet");
  clear(s); s.className = "sheet"; s.hidden = false;
  const close = () => { s.hidden = true; clear(s); };
  s.appendChild(h("div", { class: "inner" }, ...MORE.map(([id, label]) => h("a", { href: "#/" + id, onclick: close }, label)), h("button", { type: "button", onclick: close }, "Close")));
  s.onclick = (e) => { if (e.target === s) close(); };
}

function markNav(section) {
  const more = MORE.some(([id]) => id === section);
  for (const a of document.querySelectorAll("[data-nav]")) {
    const id = a.getAttribute("data-nav");
    if (id === section || (id === "more" && more)) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  }
}

const routes = {
  overview: (p, r) => overview(r),
  reviews: (p, r) => (p[0] ? reviewDetail(r, decodeURIComponent(p[0]), p[1] === "step" ? Number(p[2]) : null) : reviewList(r)),
  sandbox: (p, r) => (p[0] === "run" && p[1] ? sandboxRun(r, p[1]) : sandbox(r)),
  rules: (p, r) => (p[0] ? ruleDetail(r, decodeURIComponent(p[0])) : rules(r)),
  intel: (p, r) => intel(r),
  response: (p, r) => (p[0] ? responseRun(r, decodeURIComponent(p[0])) : response(r)),
  deploy: (p, r) => deploy(r),
  models: (p, r) => models(r),
  monitor: (p, r) => monitor(r, p[0]),
  scale: (p, r) => scalePage(r),
  cases: (p, r) => (p[0] ? caseDetail(r, decodeURIComponent(p[0])) : cases(r)),
};

let token = 0;
async function route() {
  const parts = (location.hash || "#/monitor").replace(/^#\/?/, "").split("?")[0].split("/");
  if (REDIRECTS[parts[0]]) { location.replace("#/" + REDIRECTS[parts[0]]); return; }
  document.body.classList.remove("m-page");
  const section = routes[parts[0]] ? parts[0] : "monitor";
  const rest = parts.slice(1);
  const detail = rest.length > 0 && (section === "reviews" || section === "sandbox" || section === "rules" || section === "response" || section === "cases");
  document.body.classList.toggle("detail", section === "reviews" && rest.length > 0);
  document.body.classList.remove("kb");
  document.getElementById("back").hidden = !detail;
  markNav(section);
  const mine = ++token;
  clear(app);
  app.appendChild(h("div", { class: "spin" }, "Loading..."));
  try {
    const root = h("div");
    await routes[section](rest, root);
    if (mine === token) { clear(app); app.appendChild(root); }
  } catch (e) {
    if (mine === token) { clear(app); app.appendChild(h("div", { class: "panel warn" }, h("p", { class: "err" }, e.message || "Something went wrong"))); }
  }
  if (mine === token) { window.scrollTo(0, 0); app.focus({ preventScroll: true }); }
}

function setOffline(off) {
  const b = document.getElementById("banner");
  if (off) {
    clear(b);
    b.appendChild(document.createTextNode("Console unreachable. It is not running on your PC, or this device is off the network. "));
    b.appendChild(h("button", { class: "btn small", type: "button", onclick: () => location.reload() }, "Retry"));
    b.hidden = false;
  } else b.hidden = true;
}

async function main() {
  setOfflineHandler(setOffline);
  buildNav();
  document.getElementById("back").addEventListener("click", () => { if (history.length > 1) history.back(); else location.hash = "#/" + (location.hash.split("/")[1] || "overview"); });
  document.addEventListener("visibilitychange", () => document.body.classList.toggle("paused", document.hidden));
  window.addEventListener("hashchange", route);
  try {
    await loadSession();
    document.getElementById("demo-chip").hidden = !state.demo;
  } catch (e) {
    clear(app);
    app.appendChild(h("div", { class: "panel warn" }, h("h2", {}, "Console unreachable"), h("p", {}, "Start it on your PC with python -m console, then reload this page.")));
    return;
  }
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {});
  route();
}
main();

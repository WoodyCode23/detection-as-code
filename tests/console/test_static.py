"""The static app: no external URLs, valid manifest, service worker that never caches API data."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

import console

STATIC = Path(console.__file__).resolve().parent / "static"
URL = re.compile(r"https?://", re.I)
TEXT = {".html", ".css", ".js", ".json", ".webmanifest", ".svg", ".txt"}


def static_files():
    return [p for p in STATIC.rglob("*") if p.is_file()]


def test_no_external_urls_in_static_files():
    bad = []
    for p in static_files():
        if p.name.startswith("OFL"):  # the font license texts contain their own web addresses
            continue
        if p.suffix in TEXT and URL.search(p.read_text(encoding="utf-8")):
            bad.append(p.relative_to(STATIC).as_posix())
    assert not bad, bad
    assert (STATIC / "fonts" / "OFL.txt").is_file() and (STATIC / "fonts" / "Orbitron.ttf").is_file()
    for lic in ("OFL-JetBrainsMono.txt", "OFL-ChakraPetch.txt"):
        assert "SIL OPEN FONT LICENSE" in (STATIC / "fonts" / lic).read_text(encoding="utf-8")


def test_no_protocol_relative_or_font_cdn_references():
    for p in static_files():
        if p.suffix in TEXT and not p.name.startswith("OFL"):
            t = p.read_text(encoding="utf-8")
            assert "//fonts." not in t and "googleapis" not in t and "gstatic" not in t, p
            assert not re.search(r"""(?:src|href)=["']//""", t), p


def test_index_has_no_inline_script_or_style():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert not re.search(r"<script(?![^>]*\bsrc=)", html)
    assert not re.search(r"<style", html) and not re.search(r'\sstyle="', html)
    assert not re.search(r"\son[a-z]+=", html)


def test_js_never_builds_html_from_data():
    for p in (STATIC / "js").glob("*.js"):
        t = p.read_text(encoding="utf-8")
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "setTimeout(\"", "javascript:"):
            assert bad not in t, (p.name, bad)


def test_manifest_is_valid_and_wired_up():
    m = json.loads((STATIC / "manifest.webmanifest").read_text(encoding="utf-8"))
    assert m["name"] == "DAC Console" and m["short_name"] == "DAC" and m["display"] == "standalone"
    assert m["start_url"].startswith("/") and m["scope"] == "/"
    assert re.fullmatch(r"#[0-9a-fA-F]{6}", m["theme_color"]) and re.fullmatch(r"#[0-9a-fA-F]{6}", m["background_color"])
    sizes = {(i["sizes"], i["purpose"]) for i in m["icons"]}
    assert ("192x192", "any") in sizes and ("512x512", "any") in sizes and ("512x512", "maskable") in sizes
    for icon in m["icons"]:
        f = STATIC / icon["src"].lstrip("/")
        assert f.is_file() and f.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n", icon["src"]
        w = int(icon["sizes"].split("x")[0])
        assert int.from_bytes(f.read_bytes()[16:20], "big") == w  # PNG width matches the declared size
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'rel="manifest" href="/manifest.webmanifest"' in html
    assert 'rel="apple-touch-icon"' in html and (STATIC / "icons" / "apple-touch-icon.png").is_file()
    for meta in ("apple-mobile-web-app-capable", "apple-mobile-web-app-title", "theme-color", "viewport-fit=cover"):
        assert meta in html


def test_manifest_served_with_the_right_type(client):
    st, _, r = client.get("/manifest.webmanifest")
    assert st == 200 and "manifest+json" in r.getheader("Content-Type")
    st, _, r = client.get("/sw.js")
    assert st == 200 and r.getheader("Service-Worker-Allowed") == "/"


def test_service_worker_source_never_touches_api():
    routes = (STATIC / "sw-routes.js").read_text(encoding="utf-8")
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert '"/api/"' in routes and "network-only" in routes
    assert "/api" not in sw  # the worker only acts on what routeFor() says is shell
    assert 'if (mode !== "shell") return;' in sw  # network-only and pass requests are never answered from the cache
    assert re.search(r"CACHE_VERSION\s*=", routes) and "caches.delete" in sw and "skipWaiting" in sw
    shell = re.search(r"var SHELL = \[(.*?)\];", routes, re.S).group(1)
    assert "/api" not in shell
    for path in re.findall(r'"(/[^"]*)"', shell):
        if path != "/":
            assert (STATIC / path.lstrip("/")).is_file(), path


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_service_worker_routing_table_in_node():
    script = textwrap.dedent(
        f"""
        const r = require({json.dumps(str(STATIC / "sw-routes.js"))});
        const out = {{
          api: r.routeFor("GET", "/api/overview"), apiRoot: r.routeFor("GET", "/api"), apiDeep: r.routeFor("GET", "/api/reviews/item/x"),
          apiPost: r.routeFor("POST", "/api/reviews/comment"), shell: r.routeFor("GET", "/js/app.js"), index: r.routeFor("GET", "/"),
          other: r.routeFor("GET", "/something-else"), traversal: r.routeFor("GET", "/js/../api/x"),
          anyApiInShell: r.SHELL.some((p) => p.indexOf("/api") === 0),
        }};
        console.log(JSON.stringify(out));
        """
    )
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["api"] == out["apiRoot"] == out["apiDeep"] == "network-only"
    assert out["apiPost"] == "pass" and out["shell"] == "shell" and out["index"] == "shell"
    assert out["other"] == "network-only" and out["traversal"] == "network-only" and out["anyApiInShell"] is False


def test_static_pages_are_served(client):
    for p in ("/", "/css/app.css", "/js/app.js", "/js/reviews.js", "/fonts/Orbitron.ttf", "/icons/icon-192.png", "/sw-routes.js"):
        st, _, _ = client.get(p)
        assert st == 200, p
    st, body, r = client.get("/")
    assert b"DAC Console" in body and "text/html" in r.getheader("Content-Type")


def test_mobile_first_css_basics():
    css = (STATIC / "css" / "app.css").read_text(encoding="utf-8")
    for needle in ("safe-area-inset-bottom", "prefers-reduced-motion", "min-height: 44px", "perspective(380px) rotateX(58deg)", "clip-path", "56px 56px", "background-attachment: fixed", "Orbitron"):
        assert needle in css, needle
    assert "display: none" in css and ".tabbar" in css and "data-label" in css


# ----------------------------------------------------------------------------------------------- the run monitor
def test_monitor_fonts_are_vendored_woff2_files_that_the_css_points_at():
    css = (STATIC / "css" / "monitor.css").read_text(encoding="utf-8")
    urls = re.findall(r'url\("(/fonts/[^"]+)"\)', css)
    assert {u.split("/")[-1] for u in urls} == {"JetBrainsMono-400.woff2", "JetBrainsMono-700.woff2", "ChakraPetch-500.woff2", "ChakraPetch-700.woff2"}
    for u in urls:
        f = STATIC / u.lstrip("/")
        assert f.is_file() and f.read_bytes()[:4] == b"wOF2", u
    assert "http" not in css and "@import" not in css
    assert 'font-family: "JetBrains Mono"' in css and 'font-family: "Chakra Petch"' in css
    assert "Orbitron" in (STATIC / "css" / "app.css").read_text(encoding="utf-8")  # the wordmark keeps its own face


def test_woff2_is_served_with_its_type(client):
    st, body, r = client.get("/fonts/JetBrainsMono-400.woff2")
    assert st == 200 and r.getheader("Content-Type") == "font/woff2" and body[:4] == b"wOF2"


def test_monitor_css_has_the_specified_devices_and_motion_rules():
    css = (STATIC / "css" / "monitor.css").read_text(encoding="utf-8")
    for needle in ("clip-path: polygon", "perspective(540px)", "prefers-reduced-motion", "m-boot", "m-chg", "tabular-nums", "#070b12", "#0e1622", "#1e3a4f", "#d8f3ff", "#7fa1b5", "#2fe6ff", "#3dff9a", "#ffb020", "#ff4d6d", "#b58cff",
                   ".paused", "repeating-linear-gradient", "--r0: #2a3b4d"):
        assert needle in css, needle
    for banned in ("scanline", "glitch", "chromatic", "text-shadow"):  # no scanlines, glitch, aberration or glow on text
        assert banned not in css, banned
    bodies = re.findall(r"@keyframes [\w-]+ \{(.*?)\n(?=@|\.|\w|$)", css, re.S)
    kf = "\n".join(re.findall(r"@keyframes [\w-]+ \{[^\n]*", css))
    assert kf and not re.search(r"\b(width|height|top|left|margin|padding|box-shadow|filter)\s*:", kf)  # animate transform and opacity only
    assert bodies


def test_monitor_page_is_wired_into_the_app():
    app = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
    assert 'import { monitor } from "./monitor.js"' in app and '["monitor", "Monitor"]' in app
    main = re.search(r"const MAIN = \[(.*?)\];", app).group(1)
    assert main.index('"monitor"') < main.index('"reviews"') < main.index('"overview"')  # Monitor is the home page and first tab
    assert '(location.hash || "#/monitor")' in app and ': "monitor";' in app  # and the default route
    assert 'REDIRECTS = { arena: "monitor" }' in app and "location.replace" in app  # the old Arena route lands on the Monitor
    assert "arena" not in main and "Arena" not in re.search(r"const MORE = \[(.*?)\];", app).group(1)
    assert not (STATIC / "js" / "arena.js").exists()
    assert 'href: "#/monitor"' in (STATIC / "js" / "overview.js").read_text(encoding="utf-8")  # linked from the overnight card
    js = (STATIC / "js" / "monitor.js").read_text(encoding="utf-8")
    assert "renderStrip" in js and "a-strip" in js and "grid-area: strip" in (STATIC / "css" / "monitor.css").read_text(encoding="utf-8")  # headroom strip on the first screen
    assert "/css/monitor.css" in (STATIC / "index.html").read_text(encoding="utf-8")


def test_monitor_js_polls_slowly_when_hidden_and_never_builds_html():
    js = (STATIC / "js" / "monitor.js").read_text(encoding="utf-8")
    assert "visibilitychange" in js and "document.hidden ? HIDDEN_POLL_MS : POLL_MS" in js and "POLL_MS = 3000" in js
    assert "Date.now() / 1000 + S.offset" in js  # elapsed time and the ETA are computed on the client
    assert "etaShown" in js  # with smoothing
    for bad in ("innerHTML", "insertAdjacentHTML", "eval(", "new Function"):
        assert bad not in js


def test_service_worker_shell_lists_the_monitor_files_and_fonts():
    routes = (STATIC / "sw-routes.js").read_text(encoding="utf-8")
    for p in ("/js/monitor.js", "/css/monitor.css", "/fonts/JetBrainsMono-400.woff2", "/fonts/ChakraPetch-700.woff2"):
        assert f'"{p}"' in routes
    assert "arena" not in routes


def test_arena_is_gone_from_the_api_and_the_files(client):
    assert client.get("/api/arena")[0] == 404
    assert not (STATIC.parent / "arena_data.py").exists()
    assert client.get("/js/arena.js")[0] == 404


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_monitor_js_helpers_run_in_node():
    """The pure helpers (spreading counts over cells, durations) are run by loading the module with its import stubbed."""
    script = textwrap.dedent(
        f"""
        const fs = require("fs");
        let src = fs.readFileSync({json.dumps(str(STATIC / "js" / "monitor.js"))}, "utf8");
        src = src.replace(/^import .*$/m, "const h = null, clear = null, api = null, state = {{}};").replace(/^import .*$/mg, "");
        src = src.replace("export async function monitor", "async function monitor");
        const sandbox = {{}};
        require("vm").runInNewContext(src, sandbox);
        const m = sandbox;
        const cells = m.spread({{ done: 3, censored: 1, protocol: 0, failed: 1, running: 1, pending: 4 }}, 10, 60);
        const small = m.spread({{ done: 900, pending: 100 }}, 1000, 20);
        console.log(JSON.stringify({{ cells, small: small.filter((c) => c === "done").length, n: small.length, d1: m.dur(45), d2: m.dur(7500), t: m.mmss(125) }}));
        """
    )
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["cells"] == ["done"] * 3 + ["censored", "failed", "running"] + ["pending"] * 4
    assert out["n"] == 20 and out["small"] == 18 and out["d1"] == "45 s" and out["d2"] == "2 h 05 min" and out["t"] == "02:05"


def test_a_stale_csrf_token_is_refreshed_once_not_retried_forever():
    util = (STATIC / "js" / "util.js").read_text(encoding="utf-8") if "STATIC" in globals() else open("console/static/js/util.js", encoding="utf-8").read()
    assert "r.status === 403" in util and "/csrf/i.test" in util and "!retried" in util and "api(path, body, true)" in util
    assert "await loadSession()" in util



def test_monitor_tabs_split_the_panels():
    js = (STATIC / "js" / "monitor.js").read_text(encoding="utf-8")
    for tab in ('["now", "Now"', '["machines", "Machines"', '["progress", "Progress"', '["tokens", "Tokens"', '["defense", "Defense"'):
        assert tab in js
    assert "function showTab" in js and "localStorage" in js and "verdicts_needed" in js
    css = (STATIC / "css" / "monitor.css").read_text(encoding="utf-8")
    assert '.m-wrap[data-tab="now"]' in css and ".m-wrap > [hidden]" in css


def test_scenario_files_are_parsed_once_until_they_change(tmp_path):
    import shutil, time
    from sandbox import scenarios
    d = tmp_path / "sc"
    shutil.copytree(scenarios.SCENARIO_DIR, d)
    a = scenarios.load_scenarios(d)
    assert scenarios.load_scenarios(d).keys() == a.keys()
    n = len(scenarios._CACHE)
    scenarios.load_scenarios(d)
    assert len(scenarios._CACHE) == n                       # served from the cache
    f = next(p for p in sorted(d.glob("*.yaml")) if p.name != "tasks.yaml")
    f.write_text(f.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    scenarios.load_scenarios(d)
    assert len(scenarios._CACHE) == n + 1                   # an edited file is read again
    t = scenarios.load_tasks(d)
    t.clear()
    assert scenarios.load_tasks(d)                           # callers get their own copy


def test_the_defense_panel_only_loads_while_visible():
    js = (STATIC / "js" / "defense.js").read_text(encoding="utf-8")
    assert "box.offsetParent !== null" in js and "visible()" in js

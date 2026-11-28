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
        if p.name == "OFL.txt":  # the font license text contains its own web addresses
            continue
        if p.suffix in TEXT and URL.search(p.read_text(encoding="utf-8")):
            bad.append(p.relative_to(STATIC).as_posix())
    assert not bad, bad
    assert (STATIC / "fonts" / "OFL.txt").is_file() and (STATIC / "fonts" / "Orbitron.ttf").is_file()


def test_no_protocol_relative_or_font_cdn_references():
    for p in static_files():
        if p.suffix in TEXT and p.name != "OFL.txt":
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

"""Host, Origin, CSRF, trusted-origin, Tailscale identity and path confinement checks."""

from __future__ import annotations

import pytest

from console.security import BindRefused, PathRefused, Policy, check_bind, confine, normalise_origin

from consolekit import start

TS = "https://pc-name.your-tailnet.ts.net"
TS_HOST = "pc-name.your-tailnet.ts.net"


class H(dict):
    """Case-insensitive headers, like http.server's message object."""

    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


def pol(**kw):
    return Policy(port=8790, **kw)


def post_headers(p, host, origin=None, token="auto", ctype="application/json", extra=None):
    return H({"Host": host, "Origin": origin if origin is not None else f"http://{host}", "Content-Type": ctype,
              "X-CSRF-Token": p.csrf if token == "auto" else token, **(extra or {})})


# ------------------------------------------------------------------------------------ bind
def test_bind_loopback_ok_and_others_refused():
    assert check_bind("127.0.0.1", False) is None
    assert check_bind("localhost", False) is None
    for bad in ("0.0.0.0", "192.168.1.5", "::"):
        with pytest.raises(BindRefused):
            check_bind(bad, False)
    assert "WARNING" in check_bind("0.0.0.0", True)


def test_main_refuses_non_loopback(capsys):
    from console.__main__ import main

    assert main(["--host", "0.0.0.0", "--port", "8799"]) == 2
    assert "refusing" in capsys.readouterr().err


# ------------------------------------------------------------------------------------ host header
def test_host_header_allowlist():
    p = pol()
    assert p.check("GET", H({"Host": "127.0.0.1:8790"})).ok
    assert p.check("GET", H({"Host": "localhost:8790"})).ok
    for bad in ("evil.example", "127.0.0.1:9999", "127.0.0.1", "localhost:8790.evil.example", ""):
        d = p.check("GET", H({"Host": bad}))
        assert not d.ok and d.status == 421, bad


# ------------------------------------------------------------------------------------ origin and csrf
def test_post_requires_origin_csrf_and_json():
    p = pol()
    host = "127.0.0.1:8790"
    assert p.check("POST", post_headers(p, host)).ok
    assert p.check("POST", post_headers(p, host, origin="http://localhost:8790")).ok is False  # origin must match the Host used
    assert not p.check("POST", post_headers(p, host, origin="http://evil.example")).ok
    h = post_headers(p, host)
    del h["Origin"]
    assert p.check("POST", h).status == 403
    assert p.check("POST", post_headers(p, host, token="wrong")).status == 403
    assert p.check("POST", post_headers(p, host, token="")).status == 403
    assert p.check("POST", post_headers(p, host, ctype="text/plain")).status == 415
    assert p.check("POST", post_headers(p, host, ctype="application/x-www-form-urlencoded")).status == 415


def test_live_server_rejects_bad_requests(client):
    st, _, _ = client.get("/api/overview", host="evil.example")
    assert st == 421
    st, body, _ = client.post("/api/rules/lint", csrf="nope")
    assert st == 403
    st, _, _ = client.post("/api/rules/lint", origin="http://evil.example")
    assert st == 403
    st, _, _ = client.post("/api/rules/lint", origin=None)
    assert st == 403
    st, _, _ = client.post("/api/rules/lint", ctype="text/plain")
    assert st == 415
    st, _, _ = client.request("PUT", "/api/overview")
    assert st in (403, 405)


def test_state_changing_endpoints_are_post_only(client):
    for path in ("/api/rules/lint", "/api/reviews/status", "/api/reviews/comment", "/api/sandbox/enqueue", "/api/deploy/tick", "/api/intel/run"):
        st, _, _ = client.get(path)
        assert st == 404, path


def test_security_headers_on_every_response(client):
    for path in ("/", "/api/overview", "/css/app.css", "/nope"):
        _, _, r = client.get(path)
        csp = r.getheader("Content-Security-Policy")
        assert "default-src 'self'" in csp and "script-src 'self'" in csp and "style-src 'self'" in csp
        assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
        assert r.getheader("X-Content-Type-Options") == "nosniff"
        assert r.getheader("X-Frame-Options") == "DENY"


# ------------------------------------------------------------------------------------ trusted origin and tailscale
def test_normalise_origin():
    assert normalise_origin(TS + "/") == TS
    for bad in ("not a url", "ftp://x", "https://a.b/path", "https://user@a.b"):
        with pytest.raises(ValueError):
            normalise_origin(bad)


def test_trusted_origin_allows_host_and_origin():
    p = pol(trusted_origins=(TS,), require_user="owner@example.com")
    who = {"Tailscale-User-Login": "owner@example.com"}
    assert p.check("GET", H({"Host": TS_HOST, **who})).ok
    d = p.check("POST", H({**dict(post_headers(p, TS_HOST, origin=TS)), **who}))
    assert d.ok and d.remote and d.author == "owner@example.com"
    bad = H({**dict(post_headers(p, TS_HOST, origin="http://127.0.0.1:8790")), **who})
    assert not p.check("POST", bad).ok  # a localhost origin cannot ride a remote Host
    assert not p.check("GET", H({"Host": "other.your-tailnet.ts.net"})).ok  # an untrusted tailnet name


def test_require_tailscale_user():
    p = pol(trusted_origins=(TS,), require_user="owner@example.com")
    ok = p.check("GET", H({"Host": TS_HOST, "Tailscale-User-Login": "owner@example.com"}))
    assert ok.ok and ok.author == "owner@example.com"
    assert p.check("GET", H({"Host": TS_HOST})).status == 403
    assert p.check("GET", H({"Host": TS_HOST, "Tailscale-User-Login": "someone@example.com"})).status == 403
    assert p.check("GET", H({"Host": TS_HOST, "Tailscale-User-Login": "OWNER@example.com"})).status == 403  # exact match
    who = {"Tailscale-User-Login": "owner@example.com"}
    assert not p.check("POST", post_headers(p, TS_HOST, origin=TS, extra=who, token="x")).ok
    assert p.check("POST", post_headers(p, TS_HOST, origin=TS, extra=who)).ok


def test_localhost_stays_allowed_and_spoofed_header_is_ignored():
    p = pol(trusted_origins=(TS,), require_user="owner@example.com")
    d = p.check("GET", H({"Host": "127.0.0.1:8790"}))
    assert d.ok and d.author == "local" and not d.remote
    spoof = p.check("GET", H({"Host": "127.0.0.1:8790", "Tailscale-User-Login": "owner@example.com"}))
    assert spoof.ok and spoof.author == "local"
    spoof2 = p.check("GET", H({"Host": "localhost:8790", "Tailscale-User-Login": "root@evil.example"}))
    assert spoof2.ok and spoof2.author == "local"


def test_trusted_origin_requires_an_identity_and_a_loopback_bind():
    # Fail closed: without a required Tailscale login every tailnet device could read and (via the page's CSRF token) write.
    with pytest.raises(ValueError, match="require-tailscale-user"):
        pol(trusted_origins=(TS,))
    # Identity headers are only meaningful behind tailscale serve on loopback.
    with pytest.raises(ValueError, match="loopback"):
        pol(bind="0.0.0.0", trusted_origins=(TS,), require_user="owner@example.com")


def test_live_trusted_origin_and_author_recorded(demo_ctx):
    srv, c, _ = start(demo_ctx, trusted_origins=(TS,), require_user="owner@example.com")
    try:
        who = {"Tailscale-User-Login": "owner@example.com"}
        st, body, _ = c.get("/api/session", host=TS_HOST, headers=who)
        assert st == 200 and body["author"] == "owner@example.com" and body["remote"] is True
        assert c.get("/api/session", host=TS_HOST)[0] == 403
        assert c.get("/api/session", host=TS_HOST, headers={"Tailscale-User-Login": "x@example.com"})[0] == 403
        st, body, _ = c.get("/api/session", headers=who)  # spoofed on the localhost Host
        assert st == 200 and body["author"] == "local"
        items = c.get("/api/reviews/items?type=rule&status=unreviewed", host=TS_HOST, headers=who)[1]["items"]
        iid = items[0]["id"]
        st, body, _ = c.post("/api/reviews/comment", {"id": iid, "text": "from the phone"}, host=TS_HOST, origin=TS, headers=who)
        assert st == 200 and body["review"]["comments"][-1]["author"] == "owner@example.com"
        st, body, _ = c.post("/api/reviews/status", {"id": iid, "status": "ok"}, host=TS_HOST, origin=TS, headers=who)
        assert body["review"]["status_by"] == "owner@example.com"
        st, body, _ = c.post("/api/reviews/comment", {"id": iid, "text": "local"})
        assert body["review"]["comments"][-1]["author"] == "local"
    finally:
        srv.shutdown()
        srv.server_close()


# ------------------------------------------------------------------------------------ path confinement
def test_confine_rejects_traversal(tmp_path):
    (tmp_path / "ok.txt").write_text("x")
    assert confine(tmp_path, "ok.txt") == (tmp_path / "ok.txt").resolve()
    for bad in ("../x", "a/../../x", "/etc/passwd", "\\windows", "C:/x", "ok.txt\x00.png", "..\\x"):
        with pytest.raises(PathRefused):
            confine(tmp_path, bad)


def test_static_traversal_is_not_served(client):
    for p in ("/../__main__.py", "/%2e%2e/__main__.py", "/..%2f..%2fapi.py", "/js/../../api.py", "//etc/passwd", "/css/app.css%00.js"):
        st, _, _ = client.get(p)
        assert st == 404, p
    assert client.get("/css/")[0] == 404


def test_sample_viewer_only_serves_the_rules_own_samples(client):
    st, body, _ = client.get("/api/rules/lsass_dump_comsvcs")
    name = body["tests_detail"][0]["sample"]
    assert client.get(f"/api/rules/lsass_dump_comsvcs/sample/{name}")[0] == 200
    assert client.get("/api/rules/lsass_dump_comsvcs/sample/rule.yaml")[0] == 404
    assert client.get("/api/rules/lsass_dump_comsvcs/sample/..%2F..%2Frule.yaml")[0] in (400, 404)
    assert client.get("/api/rules/..%2F..%2Fx")[0] in (400, 404)
    assert client.get("/api/sandbox/run/../../etc")[0] == 404
    assert client.get("/api/sandbox/run/zzzzzzzzzzzzzzzz")[0] == 404

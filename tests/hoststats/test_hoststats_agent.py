"""The stats agent server (hoststats/agent.py): auth, one route, read-only, limits, no GPU. Offline: a fake Reader, loopback sockets."""

from __future__ import annotations

import http.client
import json
import socket
import threading
from pathlib import Path

import pytest

from hoststats import agent
from hoststats.probe import sample_from_payload

TOKEN = "t0ken-" + "a1b2c3d4e5f6" * 2
GIB = 1024**3


class FakeReader:
    platform = "test"

    def __init__(self, gpu=True, idle=12.0):
        self._gpu, self._idle, self._n = gpu, idle, 0

    def memory(self):
        return {"ram_total": 16 * GIB, "ram_free": 6 * GIB, "commit_limit": 24 * GIB, "commit_used": 12 * GIB}

    def cpu_times(self):
        self._n += 1
        return 100 * self._n, 1000 * self._n

    def input_idle_seconds(self):
        return self._idle

    def uptime_seconds(self):
        return 3600.0

    def disk(self, path):
        return 500 * GIB, 200 * GIB

    def gpu(self):
        if not self._gpu:
            return None
        return {"name": "Test GPU", "vram_total": 8 * GIB, "vram_used": 3 * GIB, "util": 40, "temp_c": 61, "power_w": 90.5}


def start(reader=None, token=TOKEN, models=True, **kw):
    cfg = agent.AgentConfig(port=0, label=kw.pop("label", "laptop"), models_dir="")
    srv = agent.make_server(cfg, token, reader or FakeReader(), repo=Path(__file__).parent)
    for k, v in kw.items():
        setattr(srv, k, v)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return srv


def call(srv, method="GET", path="/v1/stats", token=TOKEN, headers=None, body=None, auth=True):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
    h = dict(headers or {})
    if auth and token is not None:
        h.setdefault("Authorization", f"Bearer {token}")
    try:
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        raw = r.read()
        return r.status, dict(r.getheaders()), raw
    finally:
        c.close()


@pytest.fixture
def srv():
    s = start()
    yield s
    s.shutdown()
    s.server_close()


# ----------------------------------------------------------------------------------------------- the answer
def test_the_snapshot_with_a_gpu(srv):
    st, hdr, raw = call(srv)
    d = json.loads(raw)
    assert st == 200 and hdr["Content-Type"].startswith("application/json") and hdr["Cache-Control"] == "no-store"
    assert d["schema"] == 1 and d["label"] == "laptop" and d["uptime_s"] == 3600.0 and d["input_idle_s"] == 12.0
    assert d["ram"]["total_gb"] == 16.0 and d["ram"]["free_gb"] == 6.0 and d["ram"]["commit_percent"] == 50.0
    g = d["gpu"]
    assert g["available"] and g["vram_total_gb"] == 8.0 and g["vram_used_gb"] == 3.0 and g["vram_free_gb"] == 5.0 and g["util_percent"] == 40 and g["temp_c"] == 61
    assert d["disks"] and d["disks"][0]["free_gb"] == 200.0 and "cpu" in d and "history" in d
    s = sample_from_payload(d)
    assert s.ram_free_gb == 6.0 and s.vram_free_gb == 5.0 and s.gpu_util == 40 and s.idle_s == 12.0 and s.commit_pct == 50.0


def test_no_nvidia_gpu_leaves_vram_unavailable():
    s = start(FakeReader(gpu=False, idle=None))
    try:
        d = json.loads(call(s)[2])
        assert d["gpu"] == {"available": False, "message": "GPU stats unavailable"} and d["input_idle_s"] is None
        h = sample_from_payload(d)
        assert h.vram_total_gb is None and h.vram_free_gb is None and h.gpu_util is None and h.ram_free_gb == 6.0
    finally:
        s.shutdown(); s.server_close()


def test_the_host_name_and_paths_are_never_sent(srv):
    raw = call(srv)[2].decode()
    host = socket.gethostname()
    if len(host) > 3:
        assert host not in raw
    assert str(Path(__file__).parent) not in raw
    assert json.loads(raw)["label"] == "laptop"
    s2 = start(label="")
    try:
        assert json.loads(call(s2)[2])["label"] is None
    finally:
        s2.shutdown(); s2.server_close()


def test_unreadable_numbers_are_reported_unavailable_not_as_a_traceback():
    class Broken(FakeReader):
        def memory(self):
            raise OSError("boom /secret/path")

    s = start(Broken())
    try:
        st, _, raw = call(s)
        assert st == 200 and json.loads(raw)["ram"] == {"available": False}   # SysStats reports unavailable, never raises
    finally:
        s.shutdown(); s.server_close()


# ----------------------------------------------------------------------------------------------- auth
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": "Bearer "}, {"Authorization": TOKEN}, {"Authorization": f"Basic {TOKEN}"},
                                     {"Authorization": f"Bearer {TOKEN}x"}, {"Authorization": f"Bearer {TOKEN[:-1]}"}, {"Authorization": "Bearer éé"}])
def test_bad_or_missing_tokens_get_401(srv, headers):
    st, hdr, raw = call(srv, headers=headers, auth=False)
    assert st == 401 and b"ram" not in raw and hdr["WWW-Authenticate"].startswith("Bearer")


def test_token_in_a_query_string_or_other_header_does_not_authenticate(srv):
    assert call(srv, path=f"/v1/stats?token={TOKEN}", auth=False)[0] == 401
    assert call(srv, headers={"X-Token": TOKEN, "Cookie": f"t={TOKEN}"}, auth=False)[0] == 401


def test_the_scheme_word_is_case_insensitive_and_the_compare_is_constant_time(srv):
    assert call(srv, headers={"Authorization": f"bearer {TOKEN}"}, auth=False)[0] == 200
    assert "hmac.compare_digest" in Path(agent.__file__).read_text(encoding="utf-8")


def test_a_short_or_missing_token_file_means_it_will_not_start(tmp_path):
    for text in ("", "short", "has space inside the token value", "x" * 600):
        p = tmp_path / "t"
        p.write_text(text, encoding="utf-8")
        with pytest.raises(agent.AgentError):
            agent.read_token(p)
    with pytest.raises(agent.AgentError):
        agent.read_token(tmp_path / "missing")
    (tmp_path / "ok").write_text(TOKEN + "\r\n", encoding="utf-8")
    assert agent.read_token(tmp_path / "ok") == TOKEN
    with pytest.raises(agent.AgentError):
        agent.StatsServer(("127.0.0.1", 0), "short", None)
    cfg = agent.AgentConfig(token_file=tmp_path / "missing")
    with pytest.raises(agent.AgentError):
        agent.serve(cfg)


# ----------------------------------------------------------------------------------------------- one route, read-only
@pytest.mark.parametrize("path", ["/", "/v1", "/v1/stats/", "/v1/stats?x=1", "/v1/stats?gpu=0", "/v1/Stats", "/v2/stats", "/v1/stats/extra", "/metrics", "/../v1/stats", "/v1/stats%2f", "/v1/stats;x"])
def test_every_other_path_is_404_even_with_the_token(srv, path):
    st, _, raw = call(srv, path=path)
    assert st == 404 and b"ram" not in raw


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
def test_other_methods_are_405(srv, method):
    st, hdr, _ = call(srv, method=method, body=b"{}" if method in ("POST", "PUT", "PATCH") else None)
    assert st == 405 and hdr["Allow"] == "GET"


def test_unknown_methods_are_refused_by_the_standard_server(srv):
    st, _, _ = call(srv, method="TRACE")
    assert st in (400, 501)


def test_a_get_with_a_body_is_refused_and_the_body_is_not_read(srv):
    st, _, raw = call(srv, body=b"gpu=off", headers={"Content-Length": "7"})
    assert st == 400 and b"body" in raw
    st2, _, _ = call(srv, headers={"Transfer-Encoding": "chunked"})
    assert st2 == 400


def test_each_request_closes_its_connection(srv):
    assert call(srv)[1]["Connection"] == "close"


def test_nothing_in_a_request_changes_the_reply(srv):
    a = json.loads(call(srv)[2])
    b = json.loads(call(srv, headers={"X-Models-Dir": "/etc", "Accept": "text/html", "X-Label": "evil", "Host": "evil.example"})[2])
    assert a["label"] == b["label"] == "laptop" and [d["label"] for d in a["disks"]] == [d["label"] for d in b["disks"]]


# ----------------------------------------------------------------------------------------------- limits
def test_response_size_cap():
    s = start(max_response=200)
    try:
        st, _, raw = call(s)
        assert st == 500 and json.loads(raw) == {"error": "response too large"}
    finally:
        s.shutdown(); s.server_close()
    assert agent.MAX_RESPONSE_BYTES == 64 * 1024
    s2 = start()
    try:
        assert len(call(s2)[2]) < agent.MAX_RESPONSE_BYTES // 4
    finally:
        s2.shutdown(); s2.server_close()


def test_rate_limit_per_client():
    s = start()
    s.limiter = agent.RateLimiter(3, 60.0)
    try:
        assert [call(s)[0] for _ in range(5)] == [200, 200, 200, 429, 429]
        st, hdr, _ = call(s)
        assert st == 429 and "Retry-After" in hdr
    finally:
        s.shutdown(); s.server_close()


def test_repeated_bad_tokens_lock_the_client_out_even_with_the_right_token():
    s = start()
    s.fail_limiter = agent.RateLimiter(3, 60.0)
    try:
        assert [call(s, token="wrong-token-value-xx")[0] for _ in range(3)] == [401, 401, 401]
        assert call(s)[0] == 429
    finally:
        s.shutdown(); s.server_close()


def test_rate_limiter_window_and_bounded_memory():
    now = [0.0]
    r = agent.RateLimiter(2, 10.0, clock=lambda: now[0], max_keys=4)
    assert r.hit("a") and r.hit("a") and not r.hit("a") and r.blocked("a")
    now[0] = 10.5
    assert not r.blocked("a") and r.hit("a")
    for i in range(50):
        r.hit(f"k{i}")
    assert len(r._hits) <= 5


def test_connections_over_the_cap_are_dropped_without_being_read():
    s = start(_slots=threading.BoundedSemaphore(1))
    try:
        assert s._slots.acquire(blocking=False)         # one request is "being served"
        c = http.client.HTTPConnection("127.0.0.1", s.server_address[1], timeout=5)
        with pytest.raises((http.client.HTTPException, ConnectionError, OSError)):
            c.request("GET", "/v1/stats", headers={"Authorization": f"Bearer {TOKEN}"})
            c.getresponse().read()
        s._slots.release()
        assert call(s)[0] == 200
    finally:
        s.shutdown(); s.server_close()


def test_a_slow_client_is_cut_off_by_the_socket_timeout():
    assert agent.Handler.timeout == agent.SOCKET_TIMEOUT_S <= 10
    assert agent.Handler.protocol_version == "HTTP/1.0"


# ----------------------------------------------------------------------------------------------- config
def test_config_defaults_file_and_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("OLLAMA_MODELS", raising=False)
    d = agent.load_config(None, {})
    assert d.bind == "127.0.0.1" and d.port == 11500 and d.token_file == tmp_path / ".dac-stats-agent" / "token" and d.label == ""
    f = tmp_path / "c.json"
    f.write_text(json.dumps({"bind": "100.64.0.10", "port": 12000, "label": "laptop", "token_file": str(tmp_path / "tok"), "models_dir": str(tmp_path)}), encoding="utf-8-sig")
    c = agent.load_config(f, {"port": 12001, "bind": None})
    assert (c.bind, c.port, c.label, c.token_file, c.models_dir) == ("100.64.0.10", 12001, "laptop", tmp_path / "tok", str(tmp_path))


@pytest.mark.parametrize("doc", [{"bind": "not-an-ip"}, {"bind": "localhost"}, {"port": 0}, {"port": "80"}, {"port": True}, {"nope": 1}, {"label": "x" * 100}, {"label": "a\nb"},
                                 {"rate_per_minute": 0}, {"max_connections": "8"}])
def test_bad_config_is_refused(tmp_path, doc):
    f = tmp_path / "c.json"
    f.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(agent.AgentError):
        agent.load_config(f, {})


def test_config_file_must_exist_when_named_and_be_an_object(tmp_path):
    with pytest.raises(agent.AgentError):
        agent.load_config(tmp_path / "missing.json", {})
    f = tmp_path / "c.json"
    f.write_text("[1]", encoding="utf-8")
    with pytest.raises(agent.AgentError):
        agent.load_config(f, {})
    f.write_text("{bad", encoding="utf-8")
    with pytest.raises(agent.AgentError):
        agent.load_config(f, {})


def test_the_command_line_entry(tmp_path, capsys):
    from hoststats.__main__ import main

    assert main(["serve", "--token-file", str(tmp_path / "none"), "--port", "11999"]) == 2
    assert "token file" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main([])
    with pytest.raises(SystemExit):
        main(["serve", "--delete-everything"])


def test_the_real_reader_works_here_or_says_unavailable():
    from hoststats.sysinfo import Reader, SysStats

    r = Reader()
    s = SysStats(Path(__file__).parent, None, r)
    d = agent.build_payload(s, "x")
    assert d["schema"] == 1 and "ram" in d and "gpu" in d and (d["uptime_s"] is None or d["uptime_s"] > 0)
    json.dumps(d)

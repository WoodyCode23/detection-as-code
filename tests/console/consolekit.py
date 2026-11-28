"""Helpers for the console tests: a tiny HTTP client that controls Host, Origin and the CSRF header."""

from __future__ import annotations

import http.client
import json
import socket
import threading

from console.security import Policy
from console.server import make_server


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Client:
    def __init__(self, port: int, csrf: str):
        self.port, self.csrf = port, csrf

    def request(self, method, path, body=None, headers=None, host=None, origin="auto", csrf="auto", ctype="application/json"):
        host = host or f"127.0.0.1:{self.port}"
        h = {"Host": host}
        if method == "POST":
            h["Content-Type"] = ctype
            if origin == "auto":
                origin = f"http://{host}"
            if origin:
                h["Origin"] = origin
            h["X-CSRF-Token"] = self.csrf if csrf == "auto" else (csrf or "")
        h.update(headers or {})
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=120)
        c.putrequest(method, path, skip_host=True)
        for k, v in h.items():
            c.putheader(k, v)
        data = json.dumps(body).encode() if body is not None else (b"{}" if method == "POST" else None)
        if data is not None:
            c.putheader("Content-Length", str(len(data)))
        c.endheaders(data)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            return r.status, json.loads(raw), r
        except ValueError:
            return r.status, raw, r

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.request("POST", path, body or {}, **kw)


def start(ctx, **policy_kw):
    port = free_port()
    policy = Policy(port=port, **policy_kw)
    srv = make_server(ctx, policy)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, Client(port, policy.csrf), policy

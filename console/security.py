"""Request policy for the console: who may talk to it, and how a state-changing request proves itself.

The server binds to loopback only. A request is accepted when:
  * its Host header is 127.0.0.1:<port>, localhost:<port>, or the host of a configured trusted origin
    (DNS rebinding defence: a rebound name would carry a different Host);
  * a POST also has an Origin header that is the console's own origin for that same Host, a JSON body, and the
    per-launch CSRF token in the X-CSRF-Token header.
A trusted origin is how a phone reaches the console through `tailscale serve`, which proxies from the tailnet to
loopback and adds Tailscale identity headers. Those headers are believed ONLY when the socket is loopback and the
Host is a trusted origin's host. A request with a localhost Host never gets an identity from a header.
"""

from __future__ import annotations

import hmac
import ipaddress
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

IDENTITY_HEADER = "Tailscale-User-Login"
MAX_BODY = 1_000_000


class BindRefused(ValueError):
    pass


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_bind(host: str, allow_remote: bool) -> str | None:
    """Raise BindRefused for a non-loopback bind without --allow-remote. Returns a warning when remote is allowed."""
    if is_loopback(host):
        return None
    if not allow_remote:
        raise BindRefused(f"refusing to listen on {host}: the console binds to loopback only. Use --allow-remote to override (not recommended).")
    return f"WARNING: listening on {host}. The console has no login of its own; anyone who can reach this port can read lab data."


def normalise_origin(origin: str) -> str:
    """https://name.ts.net or https://name.ts.net:8443; no path, no query, no trailing slash."""
    parts = urlsplit(origin.strip())
    if parts.scheme not in ("https", "http") or not parts.hostname or parts.path not in ("", "/") or parts.query or parts.fragment or parts.username:
        raise ValueError(f"not a valid origin (expected https://host[:port]): {origin!r}")
    return f"{parts.scheme}://{parts.netloc.lower()}"


@dataclass
class Decision:
    ok: bool
    status: int = 200
    message: str = ""
    author: str = "local"
    remote: bool = False


@dataclass
class Policy:
    port: int
    bind: str = "127.0.0.1"
    trusted_origins: tuple[str, ...] = ()
    require_user: str | None = None
    frame_origins: tuple[str, ...] = ()  # pages that may show the console in a frame (local setting; default none)
    csrf: str = field(default_factory=lambda: secrets.token_urlsafe(32))

    def __post_init__(self) -> None:
        self.trusted_origins = tuple(normalise_origin(o) for o in self.trusted_origins)
        self.frame_origins = tuple(dict.fromkeys(normalise_origin(o) for o in self.frame_origins))
        if any("*" in o for o in self.frame_origins):
            raise ValueError("a frame origin must be one exact origin, not a pattern")
        # Fail closed: a remote origin without a required identity would let every device on the tailnet read the
        # lab data and, by reading the page, obtain the CSRF token and change things.
        if self.trusted_origins and not self.require_user:
            raise ValueError("a trusted origin needs --require-tailscale-user (or require_tailscale_user in console/config.yaml)")
        if self.trusted_origins and not is_loopback(self.bind):
            raise ValueError("trusted origins are only supported on a loopback bind (behind tailscale serve)")
        self.local_hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        self.remote_hosts = {urlsplit(o).netloc for o in self.trusted_origins}
        self.trust_identity = is_loopback(self.bind)

    def origins_for(self, host: str) -> set[str]:
        if host in self.local_hosts:
            return {f"http://{host}"}
        return {o for o in self.trusted_origins if urlsplit(o).netloc == host}

    def check(self, method: str, headers) -> Decision:
        host = (headers.get("Host") or "").lower()
        local = host in self.local_hosts
        remote = host in self.remote_hosts
        if not (local or remote):
            return Decision(False, 421, "unexpected Host header")
        author, is_remote = "local", False
        if remote and not local:
            is_remote = True
            login = headers.get(IDENTITY_HEADER) if self.trust_identity else None
            if self.require_user is not None and login != self.require_user:
                return Decision(False, 403, "this Tailscale identity may not use the console", remote=True)
            author = login or "remote"
        if method == "POST":
            origin = (headers.get("Origin") or "").lower()
            if origin not in self.origins_for(host):
                return Decision(False, 403, "bad or missing Origin", author=author, remote=is_remote)
            ctype = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return Decision(False, 415, "POST bodies must be application/json", author=author, remote=is_remote)
            token = headers.get("X-CSRF-Token") or ""
            if not hmac.compare_digest(token.encode("utf-8"), self.csrf.encode("utf-8")):
                return Decision(False, 403, "missing or wrong CSRF token", author=author, remote=is_remote)
        return Decision(True, author=author, remote=is_remote)


# ----------------------------------------------------------------------------------------- paths
class PathRefused(ValueError):
    pass


def confine(base: Path, relative: str) -> Path:
    """Resolve `relative` under `base`; refuse anything that lands outside it (traversal, absolute paths, links)."""
    if not isinstance(relative, str) or "\x00" in relative or "\\" in relative or relative.startswith(("/", "\\")) or (len(relative) > 1 and relative[1] == ":"):
        raise PathRefused("path is not allowed")
    base_r = base.resolve()
    target = (base_r / relative).resolve()
    if target != base_r and base_r not in target.parents:
        raise PathRefused("path is outside the allowed directory")
    return target


CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; "
       "manifest-src 'self'; worker-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; object-src 'none'")

SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
}


def security_headers(frame_origins: tuple[str, ...] = ()) -> dict:
    """The headers every answer carries. With no frame origins the console can never be framed (frame-ancestors 'none'
    and X-Frame-Options DENY). With some, frame-ancestors names exactly those and X-Frame-Options is left out, because
    it has no way to name an origin and DENY would override the list."""
    if not frame_origins:
        return dict(SECURITY_HEADERS)
    out = {k: v for k, v in SECURITY_HEADERS.items() if k != "X-Frame-Options"}
    out["Content-Security-Policy"] = CSP.replace("frame-ancestors 'none'", "frame-ancestors " + " ".join(frame_origins))
    return out

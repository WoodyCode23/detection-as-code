"""Authenticated decisions: HMAC-signed tokens, the approver directory, replay protection.

A token is `v1.<payload>.<signature>`:

    payload   = base64url(JSON {inc, dec, apr, tier, exp, nonce, iat})
    signature = base64url(HMAC-SHA256(key, "v1." + payload))

Order of checks matters and is deliberate:

1. structure, then the signature (constant time), BEFORE any claim is trusted;
2. expiry;
3. the contextual checks (right incident, approver exists and holds a role the
   tier accepts, the tier has been reached, the playbook offers that decision);
4. replay: the nonce is only *consumed* once everything else passed, so a
   token refused for a fixable reason is not burned, and one that was accepted
   can never be used again.

The signing key comes from the SOAR_SIGNING_KEY environment variable and is
never logged, echoed or stored. Tokens are bearer credentials for one approver:
they are redacted from every log (see audit.redact) and, when the decision
arrives over an authenticated channel, `authenticated_as` must match the
approver inside the token.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from .clock import iso, parse_time
from .model import DECISIONS

KEY_ENV = "SOAR_SIGNING_KEY"
MIN_KEY_LENGTH = 32
PREFIX = "v1"


class SigningKeyError(RuntimeError):
    pass


class TokenError(Exception):
    """A token that must not be acted on. `code` is stable and goes into the audit log."""

    def __init__(self, code: str, message: str, claims: "Claims | None" = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.claims = claims  # only set when the signature was valid, so the claims are trustworthy


@dataclass(frozen=True)
class Claims:
    incident: str
    decision: str
    approver: str
    tier: str
    expires: datetime
    nonce: str
    issued: datetime


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.b64decode(text + pad, altchars=b"-_", validate=True)


def fingerprint(token: str) -> str:
    """A short, non-reversible tag for referring to a token in logs."""
    return hashlib.sha256(token.encode("utf-8", errors="replace")).hexdigest()[:12]


class TokenSigner:
    def __init__(self, key: str | bytes):
        raw = key.encode("utf-8") if isinstance(key, str) else key
        if len(raw) < MIN_KEY_LENGTH:
            raise SigningKeyError(f"signing key must be at least {MIN_KEY_LENGTH} characters")
        self._key = raw

    @classmethod
    def from_env(cls, env=None) -> "TokenSigner":
        value = (env if env is not None else os.environ).get(KEY_ENV)
        if not value:
            raise SigningKeyError(f"set {KEY_ENV} (at least {MIN_KEY_LENGTH} random characters)")
        return cls(value)

    @staticmethod
    def ephemeral() -> "TokenSigner":
        """For `simulate`, where nothing outlives the process."""
        return TokenSigner(secrets.token_hex(32))

    def _sign(self, signing_input: str) -> bytes:
        return hmac.new(self._key, signing_input.encode("ascii"), hashlib.sha256).digest()

    def issue(self, incident: str, decision: str, approver: str, tier: str, now: datetime,
              ttl: timedelta = timedelta(hours=4)) -> str:
        if decision not in DECISIONS:
            raise ValueError(f"unknown decision {decision!r}")
        payload = {
            "inc": incident, "dec": decision, "apr": approver, "tier": tier,
            "iat": iso(now), "exp": iso(now + ttl), "nonce": secrets.token_hex(16),
        }
        body = _b64(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        signing_input = f"{PREFIX}.{body}"
        return f"{signing_input}.{_b64(self._sign(signing_input))}"

    def verify(self, token: str, now: datetime) -> Claims:
        """Structure, signature, expiry. Raises TokenError; never returns unverified claims."""
        if not isinstance(token, str) or len(token) > 4096:
            raise TokenError("malformed", "token is not a string of a sane length")
        parts = token.strip().split(".")
        if len(parts) != 3 or parts[0] != PREFIX:
            raise TokenError("malformed", "token does not have the v1.<payload>.<signature> shape")
        try:
            given = _unb64(parts[2])
        except (binascii.Error, ValueError):
            raise TokenError("malformed", "signature is not valid base64url") from None
        expected = self._sign(f"{parts[0]}.{parts[1]}")
        if not hmac.compare_digest(expected, given):
            raise TokenError("bad_signature", "signature does not match")
        # Signature is valid: from here on the payload was produced by us.
        try:
            raw = json.loads(_unb64(parts[1]))
            claims = Claims(
                incident=str(raw["inc"]), decision=str(raw["dec"]), approver=str(raw["apr"]),
                tier=str(raw["tier"]), expires=parse_time(raw["exp"]), nonce=str(raw["nonce"]),
                issued=parse_time(raw["iat"]),
            )
        except (ValueError, KeyError, TypeError, binascii.Error):
            raise TokenError("malformed", "payload is not a valid decision payload") from None
        if now >= claims.expires:
            raise TokenError("expired", f"token expired at {iso(claims.expires)}", claims)
        if claims.issued > now + timedelta(minutes=5):
            raise TokenError("not_yet_valid", "token was issued in the future", claims)
        return claims


@dataclass(frozen=True)
class Approver:
    id: str
    roles: tuple[str, ...]
    name: str = ""
    active: bool = True
    notify_env: str | None = None   # NAME of the env var holding this person's private delivery target


class ApproverDirectory:
    """Who may decide at which tier. Tiers name roles; the directory maps people to roles."""

    def __init__(self, approvers: dict[str, Approver]):
        self._by_id = approvers

    @classmethod
    def load(cls, path: Path | str) -> "ApproverDirectory":
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        out = {}
        for aid, spec in (doc.get("approvers") or {}).items():
            env = spec.get("notify_env")
            if env is not None and not re.fullmatch(r"[A-Z][A-Z0-9_]*", str(env)):
                raise ValueError(f"approver {aid}: notify_env must be the NAME of an environment variable, never a URL or address")
            out[aid] = Approver(aid, tuple(spec.get("roles") or ()), spec.get("name", ""), spec.get("active", True), env)
        return cls(out)

    def get(self, approver_id: str) -> Approver | None:
        return self._by_id.get(approver_id)

    def allowed_at(self, approver_id: str, tier: dict) -> bool:
        who = self._by_id.get(approver_id)
        return bool(who and who.active and set(who.roles) & set(tier["approvers"]))

    def approvers_for(self, tier: dict) -> list[str]:
        return sorted(a.id for a in self._by_id.values() if a.active and set(a.roles) & set(tier["approvers"]))


def check_context(claims: Claims, *, incident_id: str, tiers: list[dict], tier_index: int,
                  offered: set[str], directory: ApproverDirectory) -> dict:
    """The contextual checks. Returns the tier dict the token is for, or raises TokenError."""
    if claims.incident != incident_id:
        raise TokenError("wrong_incident", "token is for a different incident", claims)
    if claims.decision not in offered:
        raise TokenError("decision_not_offered", f"playbook does not offer {claims.decision!r}", claims)
    names = [t["name"] for t in tiers]
    if claims.tier not in names:
        raise TokenError("unknown_tier", f"playbook has no tier {claims.tier!r}", claims)
    idx = names.index(claims.tier)
    if directory.get(claims.approver) is None:
        raise TokenError("unknown_approver", "approver is not in the directory", claims)
    if not directory.allowed_at(claims.approver, tiers[idx]):
        raise TokenError("not_allowed_for_tier", f"{claims.approver} may not decide at {claims.tier}", claims)
    if idx > tier_index:
        raise TokenError("tier_not_reached", f"incident has not escalated to {claims.tier} yet", claims)
    return tiers[idx]

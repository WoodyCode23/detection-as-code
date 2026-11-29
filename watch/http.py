"""HTTPS only, known hosts only. Wraps the intel client (which already caps size and refuses non-HTTPS)."""

from __future__ import annotations

import urllib.parse

from intel.http import FetchError

# Hosts the detectors may reach. Disclosure datasets add their own domains from intel/sources.yaml.
KNOWN_HOSTS = frozenset({
    "www.cisa.gov",                 # KEV
    "services.nvd.nist.gov",        # NVD
    "api.first.org",                # EPSS
    "api.osv.dev",                  # OSV
    "raw.githubusercontent.com",    # CISA CSAF
    "efts.sec.gov", "www.sec.gov",  # SEC EDGAR
    "registry.ollama.ai", "ollama.com",   # model tags
})
MAX_TEXT_BYTES = 2 * 1024 * 1024


class GuardedClient:
    def __init__(self, inner, extra_hosts=()):
        self.inner = inner
        self.hosts = set(KNOWN_HOSTS) | {h.lower() for h in extra_hosts}

    def _check(self, url: str) -> None:
        p = urllib.parse.urlsplit(url)
        if p.scheme != "https" or (p.hostname or "").lower() not in self.hosts or p.username or p.password:
            raise FetchError(f"refusing url outside the known https hosts: {p.scheme}://{p.hostname}")

    def set_interval(self, host: str, seconds: float) -> None:
        if hasattr(self.inner, "set_interval"):
            self.inner.set_interval(host, seconds)

    def get_json(self, url, params=None, **kw):
        self._check(url)
        return self.inner.get_json(url, params, **kw)

    def get_text(self, url, params=None, **kw):
        self._check(url)
        kw.setdefault("max_bytes", MAX_TEXT_BYTES)
        return self.inner.get_text(url, params, **kw)

    def post_json(self, url, body, **kw):
        self._check(url)
        return self.inner.post_json(url, body, **kw)


def source_hosts(sources_cfg: dict) -> set[str]:
    """Socrata/CKAN domains named in intel/sources.yaml (they are validated by the intel adapter before use)."""
    out = set()
    for s in sources_cfg.get("sources", []) if isinstance(sources_cfg, dict) else []:
        if isinstance(s, dict) and s.get("enabled", True) is not False and isinstance(s.get("domain"), str):
            out.add(s["domain"].lower())
    return out

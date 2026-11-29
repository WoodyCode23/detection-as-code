"""Watcher config: watch/config.yaml (gitignored) or the committed example. Strict: unknown keys are refused."""

from __future__ import annotations

import copy
import re
from pathlib import Path

import yaml

from .events import ACTIONS, KINDS, SEVERITIES

PKG_DIR = Path(__file__).resolve().parent
REPO_ROOT = PKG_DIR.parent
CONFIG_PATH = PKG_DIR / "config.yaml"
CONFIG_EXAMPLE = PKG_DIR / "config.example.yaml"

FAMILY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
LOOPBACK = ("127.0.0.1", "localhost", "[::1]", "::1")

DEFAULTS: dict = {
    "interval_minutes": 60,
    "jitter_seconds": 120,
    "thresholds": {"cvss_min": 7.0, "epss_percentile": 0.95},
    "nvd": {"lookback_hours": 24, "max_cpes_per_run": 30},
    "osv": {"ecosystems": ["npm", "PyPI"]},
    "disclosures": {"lookback_days": 30},
    "models": {"families": [], "tag_source": "auto", "ollama_url": "http://127.0.0.1:11434", "registry_host": "local",
               "target": {"vram_gb": 8, "ram_gb": 32}, "tiers": ["gpu", "mixed", "ram"], "max_pulls_per_run": 2,
               "pull_timeout_s": 3600, "scenarios": [], "seeds": [0, 1, 2]},
    "notify": {"ha_min_severity": "high"},
    "policy": {k: {"min_severity": "info", "actions": []} for k in KINDS},
}


class ConfigError(ValueError):
    pass


def _merge(base: dict, over: dict, path: str = "") -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if k not in base:
            raise ConfigError(f"unknown config key {path}{k}")
        if isinstance(base[k], dict) and base[k] and isinstance(v, dict) and k != "target":
            out[k] = _merge(base[k], v, f"{path}{k}.")
        else:
            out[k] = copy.deepcopy(v)
    return out


def _num(v, lo, hi) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi


def validate(cfg: dict) -> dict:
    def need(cond: bool, msg: str) -> None:
        if not cond:
            raise ConfigError(msg)

    need(_num(cfg["interval_minutes"], 5, 1440), "interval_minutes must be 5 to 1440")
    need(_num(cfg["jitter_seconds"], 0, 3600), "jitter_seconds must be 0 to 3600")
    t = cfg["thresholds"]
    need(_num(t["cvss_min"], 0, 10), "thresholds.cvss_min must be 0 to 10")
    need(_num(t["epss_percentile"], 0, 1), "thresholds.epss_percentile must be 0 to 1")
    need(_num(cfg["nvd"]["lookback_hours"], 1, 24 * 100), "nvd.lookback_hours must be 1 to 2400")
    need(_num(cfg["nvd"]["max_cpes_per_run"], 1, 500), "nvd.max_cpes_per_run must be 1 to 500")
    need(isinstance(cfg["osv"]["ecosystems"], list) and all(isinstance(e, str) for e in cfg["osv"]["ecosystems"]), "osv.ecosystems must be a list")
    need(_num(cfg["disclosures"]["lookback_days"], 1, 3650), "disclosures.lookback_days must be 1 to 3650")
    m = cfg["models"]
    need(isinstance(m["families"], list), "models.families must be a list")
    seen = set()
    fams = []
    for f in m["families"]:
        need(isinstance(f, dict) and set(f) <= {"name", "auto_pull", "track"}, "models.families entries take name, auto_pull, track")
        need(isinstance(f.get("name"), str) and FAMILY_RE.match(f["name"]), f"models.families: bad family name {f.get('name')!r}")
        need(f["name"] not in seen, f"models.families: duplicate {f['name']}")
        seen.add(f["name"])
        need(isinstance(f.get("auto_pull", False), bool), "models.families auto_pull must be true or false")
        need(isinstance(f.get("track", []), list) and all(isinstance(x, str) and TAG_RE.match(x) for x in f.get("track", [])), "models.families track must be a list of tags")
        fams.append({"name": f["name"], "auto_pull": bool(f.get("auto_pull", False)), "track": list(f.get("track", []))})
    m["families"] = fams
    need(m["tag_source"] in ("auto", "registry", "html"), "models.tag_source must be auto, registry or html")
    host = re.match(r"^http://([^/:]+|\[::1\])(:\d{1,5})?/?$", str(m["ollama_url"]))
    need(bool(host) and host.group(1) in LOOPBACK, "models.ollama_url must be http://127.0.0.1:<port> (the local Ollama only)")
    need(isinstance(m["registry_host"], str) and re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$", m["registry_host"]), "models.registry_host is not a valid host key")
    need(isinstance(m["target"], dict) and _num(m["target"].get("vram_gb"), 0, 1024) and _num(m["target"].get("ram_gb"), 0, 8192), "models.target needs vram_gb and ram_gb")
    need(isinstance(m["tiers"], list) and set(m["tiers"]) <= {"gpu", "mixed", "ram"}, "models.tiers must be a list of gpu, mixed, ram")
    need(_num(m["max_pulls_per_run"], 0, 20), "models.max_pulls_per_run must be 0 to 20")
    need(_num(m["pull_timeout_s"], 10, 86400), "models.pull_timeout_s must be 10 to 86400")
    need(isinstance(m["scenarios"], list) and all(isinstance(s, str) and re.match(r"^[A-Za-z0-9_.-]{1,64}$", s) for s in m["scenarios"]), "models.scenarios must be scenario ids")
    need(isinstance(m["seeds"], list) and m["seeds"] and all(isinstance(s, int) and not isinstance(s, bool) and 0 <= s < 10000 for s in m["seeds"]), "models.seeds must be whole numbers")
    need(cfg["notify"]["ha_min_severity"] in SEVERITIES, "notify.ha_min_severity must be a severity")
    for kind, p in cfg["policy"].items():
        need(kind in KINDS, f"policy: unknown event kind {kind}")
        need(isinstance(p, dict) and set(p) <= {"min_severity", "actions"}, f"policy.{kind} takes min_severity and actions")
        need(p.get("min_severity", "info") in SEVERITIES, f"policy.{kind}.min_severity must be one of {', '.join(SEVERITIES)}")
        need(isinstance(p.get("actions", []), list) and set(p.get("actions", [])) <= set(ACTIONS), f"policy.{kind}.actions must be from {', '.join(ACTIONS)}")
        p.setdefault("min_severity", "info")
        p.setdefault("actions", [])
    return cfg


def load_config(path: Path | None = None) -> dict:
    p = Path(path) if path else (CONFIG_PATH if CONFIG_PATH.is_file() else CONFIG_EXAMPLE)
    doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(doc, dict):
        raise ConfigError(f"{p.name}: expected a mapping")
    return validate(_merge(DEFAULTS, doc))

"""Controller config: overnight/config.yaml (gitignored) or the committed example. Secrets never live here."""

from __future__ import annotations

import copy
import os
from pathlib import Path

import yaml

from .common import ENTITY_RE, GUID_RE, HHMM_RE, NAME_RE, PKG_ROOT, WORKER_RE

CONFIG_DIR = PKG_ROOT / "overnight"
CONFIG_PATH = CONFIG_DIR / "config.yaml"
CONFIG_EXAMPLE = CONFIG_DIR / "config.example.yaml"
PLANS_DIR = CONFIG_DIR / "plans"

HIGH_PERFORMANCE_GUID = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"

DEFAULTS: dict = {
    "end_time": "07:00",
    "max_hours": 14,                      # refuse a night that would run longer than this
    "default_plan": "default",
    "auto_start": {"enabled": False, "time": "23:00", "plan": "default"},
    "power": {"keep_awake": True, "switch_plan": False, "plan_guid": HIGH_PERFORMANCE_GUID,
              "extra_guids": [], "displays_off": False},
    "gpu": {"busy_fraction": 0.5, "busy_action": "warn"},     # busy_action: warn | block
    "ollama": {"local_workers": ["desktop"], "models_dir": "", "min_free_gb": 50},
    "sizing": {"utilization": 0.9, "overhead_seconds": 10,
               "default_seconds": {"gpu": 240, "mixed": 600, "ram": 1500}},
    "workers": {"hard_deadline_minutes": 30, "recover_grace_seconds": 60, "off_grace_seconds": 90},
    "post": {"timeout_seconds": 3600, "review_min_rung": 3},
    "home_assistant": {"enabled": False, "base_url": "http://HOME_ASSISTANT_HOST:8123", "poll_seconds": 30,
                       "token_env": "NIGHTOPS_HA_TOKEN", "token_file": "",
                       "switch_entity": "input_boolean.pc_overnight_models",
                       "status_entity": "input_text.pc_overnight_status",
                       "mode_entity": "",                 # optional input_select with the options off, spare, away
                       "notify_service": "", "turn_off_when_done": True, "plan": "default"},
    "tick_seconds": 5,
    # Run modes. Spare capacity: a guest on a PC in use. Away: apps closed (only ticked ones), full plan, power changes.
    "spare": {"plan": "", "ram_floor_gb": 4, "ram_tier_keep_free_gb": 6, "commit_pause_pct": 90, "other_vram_gb": 2.0,
              "other_gpu_util_pct": 50, "input_idle_minutes": 0, "poll_seconds": 30},
    "away": {"close_apps": True, "close_timeout_seconds": 20, "allow_when_locked": False, "relaunch": True,
             "scan_apps_seconds": 20},
}


class ConfigError(ValueError):
    pass


def _merge(base: dict, over: dict, path: str = "") -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if k not in base:
            raise ConfigError(f"unknown config key {path}{k}")
        if isinstance(base[k], dict) and base[k] and isinstance(v, dict):
            out[k] = _merge(base[k], v, f"{path}{k}.")
        else:
            out[k] = copy.deepcopy(v)
    return out


def validate(cfg: dict) -> dict:
    def need(cond: bool, msg: str) -> None:
        if not cond:
            raise ConfigError(msg)

    need(isinstance(cfg["end_time"], str) and HHMM_RE.match(cfg["end_time"]), "end_time must be HH:MM")
    need(isinstance(cfg["max_hours"], (int, float)) and 1 <= cfg["max_hours"] <= 24, "max_hours must be 1 to 24")
    need(NAME_RE.match(str(cfg["default_plan"])), "default_plan is not a valid plan name")
    a = cfg["auto_start"]
    need(HHMM_RE.match(str(a["time"])), "auto_start.time must be HH:MM")
    need(NAME_RE.match(str(a["plan"])), "auto_start.plan is not a valid plan name")
    p = cfg["power"]
    need(GUID_RE.match(str(p["plan_guid"])), "power.plan_guid must be a lowercase GUID")
    need(all(GUID_RE.match(str(g)) for g in p["extra_guids"]), "power.extra_guids must be lowercase GUIDs")
    need(cfg["gpu"]["busy_action"] in ("warn", "block"), "gpu.busy_action must be warn or block")
    need(0 < cfg["gpu"]["busy_fraction"] <= 1, "gpu.busy_fraction must be in (0, 1]")
    need(all(WORKER_RE.match(str(w)) for w in cfg["ollama"]["local_workers"]), "ollama.local_workers: bad worker name")
    need(0 < cfg["sizing"]["utilization"] <= 1, "sizing.utilization must be in (0, 1]")
    og = cfg["workers"]["off_grace_seconds"]
    need(isinstance(og, (int, float)) and not isinstance(og, bool) and 0 <= og <= 3600, "workers.off_grace_seconds must be 0 to 3600")
    h = cfg["home_assistant"]
    need(str(h["base_url"]).startswith(("http://", "https://")), "home_assistant.base_url must be http(s)")
    need(ENTITY_RE.match(str(h["switch_entity"])), "home_assistant.switch_entity is not an entity id")
    need(ENTITY_RE.match(str(h["status_entity"])), "home_assistant.status_entity is not an entity id")
    need(not h["notify_service"] or ENTITY_RE.match(str(h["notify_service"])),
         "home_assistant.notify_service must look like notify.name")
    need(NAME_RE.match(str(h["plan"])), "home_assistant.plan is not a valid plan name")
    need(not h["mode_entity"] or (ENTITY_RE.match(str(h["mode_entity"])) and str(h["mode_entity"]).startswith("input_select.")),
         "home_assistant.mode_entity must look like input_select.name")
    sp, aw = cfg["spare"], cfg["away"]
    need(not sp["plan"] or NAME_RE.match(str(sp["plan"])), "spare.plan is not a valid plan name")
    for k in ("ram_floor_gb", "ram_tier_keep_free_gb", "other_vram_gb", "other_gpu_util_pct", "input_idle_minutes"):
        need(isinstance(sp[k], (int, float)) and not isinstance(sp[k], bool) and 0 <= sp[k] <= 10000, f"spare.{k} must be a number")
    need(isinstance(sp["commit_pause_pct"], (int, float)) and 50 <= sp["commit_pause_pct"] <= 100, "spare.commit_pause_pct must be 50 to 100")
    need(isinstance(sp["poll_seconds"], (int, float)) and sp["poll_seconds"] >= 5, "spare.poll_seconds must be at least 5")
    need(isinstance(aw["close_timeout_seconds"], (int, float)) and 1 <= aw["close_timeout_seconds"] <= 600,
         "away.close_timeout_seconds must be 1 to 600")
    need(isinstance(aw["scan_apps_seconds"], (int, float)) and aw["scan_apps_seconds"] >= 5, "away.scan_apps_seconds must be at least 5")
    need(all(isinstance(aw[k], bool) for k in ("close_apps", "allow_when_locked", "relaunch")), "away.close_apps, allow_when_locked and relaunch must be true or false")
    need(isinstance(h["poll_seconds"], (int, float)) and h["poll_seconds"] >= 5,
         "home_assistant.poll_seconds must be at least 5")
    return cfg


def load_config(path: Path | None = None) -> dict:
    p = Path(path) if path else (CONFIG_PATH if CONFIG_PATH.is_file() else CONFIG_EXAMPLE)
    doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(doc, dict):
        raise ConfigError(f"{p.name}: expected a mapping")
    return validate(_merge(DEFAULTS, doc))


def ha_token(cfg: dict, env: dict | None = None) -> str:
    """The Home Assistant token from the environment variable, else the (gitignored) token file."""
    h = cfg["home_assistant"]
    env = os.environ if env is None else env
    tok = env.get(h["token_env"], "")
    if not tok and h["token_file"]:
        try:
            tok = Path(h["token_file"]).read_text(encoding="utf-8")
        except OSError:
            tok = ""
    return tok.strip()

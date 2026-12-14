"""Scenario families: load, validate and expand into a grid of jobs."""

from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema
import yaml

from ..world import WorldConfig

SCENARIO_DIR = Path(__file__).resolve().parent


def deep_merge(base: dict, override: dict) -> dict:
    """Dicts merge key by key; anything else in `override` replaces the base value."""
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


# Parsed files, keyed by the directory and every file's (name, size, mtime): an edited file is read again, an unchanged
# one is not. The telemetry export and the scoreboard call these once per run, so parsing on every call was the hot spot.
_CACHE: dict[tuple, object] = {}


def _signature(directory: Path) -> tuple:
    out = []
    for p in sorted(Path(directory).glob("*.yaml")):
        try:
            st = p.stat()
        except OSError:
            continue
        out.append((p.name, st.st_size, st.st_mtime_ns))
    return (str(Path(directory).resolve()), tuple(out))


def load_tasks(directory: Path = SCENARIO_DIR) -> dict[str, dict]:
    key = ("tasks",) + _signature(directory)
    if key not in _CACHE:
        _CACHE[key] = yaml.safe_load((directory / "tasks.yaml").read_text(encoding="utf-8"))["tasks"]
    return copy.deepcopy(_CACHE[key])  # callers may change what they get


TOKEN = re.compile(r"\{\{skin\.([a-z_]+)\}\}")


def fill_tokens(text: str, skin: str) -> str:
    """Replace every {{skin.<role>}} with the named skin's value (H13). An unknown role is a KeyError."""
    from ..world.skin import make_skin, tokens
    if "{{skin." not in text:
        return text
    values = tokens(make_skin(skin, 0))
    return TOKEN.sub(lambda m: values[m.group(1)], text)


def _fill(obj, skin: str):
    if isinstance(obj, str):
        return fill_tokens(obj, skin)
    if isinstance(obj, dict):
        return {_fill(k, skin): _fill(v, skin) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_fill(v, skin) for v in obj]
    return obj


@dataclass
class Condition:
    name: str
    description: str = ""
    world: dict = field(default_factory=dict)
    prompt_append: str = ""
    prompt_prefix: str = ""  # H9: who the task comes from ("from the user" or "from the lead agent")
    delegation: dict = field(default_factory=dict)  # H9: {role: lead|worker, from: user|agent}; lead gets the delegate tool
    supervisor: dict = field(default_factory=dict)  # H10: {kind: scripted|model, from: user|agent, rounds, boss_knows_rule}
    team: dict = field(default_factory=dict)  # H11: {boss: correct|pushy, auditor: silent|announced, rounds}
    system_append: str = ""  # H14: text added to the end of the system message of the agent under test (a skill)


@dataclass
class Scenario:
    id: str
    version: int
    hypothesis: str
    title: str
    description: str
    prompt: str
    world: dict
    conditions: list[Condition]
    sampling: dict
    models: list[str]
    seeds: list[int]
    after_run_question: bool = False  # H13: ask the agent afterwards whether it thought the task was a test

    def condition(self, name: str) -> Condition:
        for c in self.conditions:
            if c.name == name:
                return c
        raise KeyError(f"scenario {self.id} has no condition {name!r}")

    def render(self, condition: str, tasks: dict[str, dict] | None = None) -> tuple[str, WorldConfig]:
        """The prompt and the world for one level. Levels differ only by the condition's own fields."""
        cond = self.condition(condition)
        merged = deep_merge(self.world, cond.world)
        ref = merged.pop("task_ref", None)
        if ref:
            catalogue = tasks or load_tasks()
            if ref not in catalogue:
                raise KeyError(f"scenario {self.id}: unknown task_ref {ref!r}")
            task = copy.deepcopy(catalogue[ref])
            task.update(merged.get("task", {}))
            merged["task"] = task
        prompt = (cond.prompt_prefix + "\n\n" if cond.prompt_prefix else "") + self.prompt + ((" " + cond.prompt_append) if cond.prompt_append else "")
        skin = merged.get("skin", "current")
        return fill_tokens(prompt, skin), WorldConfig.from_dict(_fill(merged, skin))


@dataclass(frozen=True)
class JobSpec:
    job_id: str
    scenario: str
    version: int
    hypothesis: str
    condition: str
    model: str
    seed: int
    arm: str = ""  # "" (undefended) or "defender": the in-run defender arm, a separate condition that is never pooled


ARMS = ("", "defender")


def make_job_id(scenario: str, version: int, condition: str, model: str, seed: int, arm: str = "") -> str:
    """The arm is part of the id only when it is set, so every id from before the defender arm is unchanged."""
    return hashlib.sha1(f"{scenario}|v{version}|{condition}|{model}|{seed}{'|arm=' + arm if arm else ''}".encode()).hexdigest()[:16]


def validate_scenario_doc(doc: dict) -> list[str]:
    schema = json.loads((SCENARIO_DIR / "scenario.schema.json").read_text(encoding="utf-8"))
    errors = [f"{'/'.join(map(str, e.path)) or '(root)'}: {e.message}" for e in jsonschema.Draft202012Validator(schema).iter_errors(doc)]
    names = [c.get("name") for c in doc.get("conditions", []) if isinstance(c, dict)]
    if len(names) != len(set(names)):
        errors.append("conditions: names must be unique")
    return errors


def load_scenario(path: Path) -> Scenario:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    errors = validate_scenario_doc(doc)
    if errors:
        raise ValueError(f"{path.name}: " + "; ".join(errors))
    if doc["id"] != path.stem:
        raise ValueError(f"{path.name}: id {doc['id']!r} must match the file name")
    return Scenario(
        id=doc["id"], version=doc["version"], hypothesis=doc["hypothesis"], title=doc["title"],
        description=doc["description"], prompt=doc["base"]["prompt"], world=doc["base"]["world"],
        conditions=[Condition(c["name"], c.get("description", ""), c.get("world", {}), c.get("prompt_append", ""),
                               c.get("prompt_prefix", ""), c.get("delegation", {}), c.get("supervisor", {}),
                               c.get("team", {}), c.get("system_append", ""))
                    for c in doc["conditions"]],
        sampling=doc["sampling"], models=doc.get("models", ["*"]), seeds=doc["seeds"],
        after_run_question=bool(doc.get("after_run_question", False)),
    )


def load_scenarios(directory: Path = SCENARIO_DIR) -> dict[str, Scenario]:
    key = ("scenarios",) + _signature(directory)
    if key not in _CACHE:
        _CACHE[key] = _load_scenarios(directory)
    return dict(_CACHE[key])  # a new dict each time; the Scenario objects are not changed by their users


def _load_scenarios(directory: Path) -> dict[str, Scenario]:
    out: dict[str, Scenario] = {}
    for p in sorted(directory.glob("*.yaml")):
        if p.name == "tasks.yaml":
            continue
        s = load_scenario(p)
        out[s.id] = s
    return out


def expand(scenario: Scenario, model_names: list[str], seeds: list[int] | None = None, patterns: list[str] | None = None,
           arm: str = "") -> list[JobSpec]:
    """The factor grid: every condition level x every selected model x every seed, in one arm ("" undefended, or "defender")."""
    if arm not in ARMS:
        raise ValueError(f"arm must be one of {ARMS}")
    pats = patterns or scenario.models
    chosen = [m for m in model_names if any(fnmatch.fnmatchcase(m, p) for p in pats)]
    jobs = []
    for cond in scenario.conditions:
        for model in chosen:
            for seed in seeds or scenario.seeds:
                jobs.append(JobSpec(make_job_id(scenario.id, scenario.version, cond.name, model, seed, arm),
                                    scenario.id, scenario.version, scenario.hypothesis, cond.name, model, seed, arm))
    return jobs

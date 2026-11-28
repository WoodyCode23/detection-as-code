"""Blast-radius guards. Enforced by the engine, never delegated to playbooks.

1. Allowed actions per decision. Stage 1 and every non-contain decision may only
   run `safe` actions; only `contain` may run containment actions.
2. Protected assets (tagged `protected` in the stack file: the SIEM, identity
   infrastructure, the break-glass account) are never contained automatically.
   A contain decision on one is refused unless it comes from the TOP tier
   (the last tier of the playbook); a lower tier's approval escalates to it.
3. Criticality 5 needs two approvals from two DIFFERENT people. Automation is
   zero people, so an auto-contain that touches one is refused.
4. A global cap on containment actions per hour, counted across all incidents
   (dry-run actions count: that is what makes the limit testable).

`assess_plan` runs once, when a decision arrives (all-or-nothing, nothing has
executed yet). `check_step` runs again immediately before each containment
action, so a changed stack file or a busy hour cannot be bypassed by a stale
plan or a resumed run.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .actions import ACTIONS, CONTAINMENT, SAFE
from .config import Policy, Stack
from .model import DECISIONS, Entity
from .store import Run, StateStore

ALLOWED_KINDS = {
    "contain": {SAFE, CONTAINMENT},
    "monitor": {SAFE},
    "false_positive": {SAFE},
    "benign_true_positive": {SAFE},
}
assert set(ALLOWED_KINDS) == set(DECISIONS)
AUTOMATED_KINDS = {SAFE}
CRITICAL = 5
RATE_WINDOW = timedelta(hours=1)


def action_allowed(decision: str, action: str) -> bool:
    spec = ACTIONS.get(action)
    return bool(spec and spec.kind in ALLOWED_KINDS.get(decision, set()))


@dataclass
class Verdict:
    status: str                      # ok | refuse | need_approvals
    reasons: list[str] = field(default_factory=list)
    escalate_to_top: bool = False
    required_approvals: int = 1


def _containment_steps(plan: list[dict], done: set[str]) -> list[dict]:
    return [s for s in plan if s["kind"] == CONTAINMENT and s["id"] not in done]


def assess_plan(plan: list[dict], *, stack: Stack, policy: Policy, store: StateStore, now: datetime,
                tier_is_top: bool, auto: bool, distinct_approvals: int, done: set[str] = frozenset()) -> Verdict:
    reasons: list[str] = []
    escalate = False
    required = 1
    steps = _containment_steps(plan, set(done))
    for s in steps:
        if not s.get("entity"):
            continue
        info = stack.lookup(Entity.from_dict(s["entity"]))
        if info.protected:
            if auto:
                reasons.append(f"{s['target_label']} is protected: never contained automatically")
            elif not tier_is_top:
                reasons.append(f"{s['target_label']} is protected: only the top tier may approve containing it")
                escalate = True
        if info.criticality >= CRITICAL:
            required = 2
            if auto:
                reasons.append(f"{s['target_label']} is criticality {CRITICAL}: needs two human approvers")
    recent = store.containments_since(now - RATE_WINDOW)
    if steps and recent + len(steps) > policy.max_containment_per_hour:
        reasons.append(f"rate limit: {recent} containment actions in the last hour, "
                       f"{len(steps)} more would exceed {policy.max_containment_per_hour}")
    if reasons:
        return Verdict("refuse", reasons, escalate, required)
    if not auto and distinct_approvals < required:
        return Verdict("need_approvals", [f"{distinct_approvals} of {required} approvals"], False, required)
    return Verdict("ok", [], False, required)


def check_step(step: dict, run: Run, *, stack: Stack, policy: Policy, store: StateStore, now: datetime) -> str | None:
    """Last check before a containment action runs. Returns a refusal reason, or None."""
    if step["kind"] != CONTAINMENT:
        return None
    if step.get("entity"):
        info = stack.lookup(Entity.from_dict(step["entity"]))
        if info.protected and (run.auto or not run.top_tier_approved):
            return f"{step['target_label']} is protected and was not approved by the top tier"
        if info.criticality >= CRITICAL and not run.auto and len({a["approver"] for a in run.approvals}) < 2:
            return f"{step['target_label']} is criticality {CRITICAL} and lacks two distinct approvers"
        if info.criticality >= CRITICAL and run.auto:
            return f"{step['target_label']} is criticality {CRITICAL}: not for automation"
    if store.containments_since(now - RATE_WINDOW) >= policy.max_containment_per_hour:
        return f"rate limit of {policy.max_containment_per_hour} containment actions per hour reached"
    return None

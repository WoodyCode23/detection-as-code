"""The response engine: one state machine per incident.

    NEW -> ENRICHED -> AWAITING_DECISION(tier) -> DECIDED -> ACTING -> VERIFYING -> CLOSED
                                  |                              \\-> MONITORING (after `monitor`)
                                  \\-> HELD (nobody answered / a guard refused)      FAILED (an action failed)

Three entry points, all safe to call repeatedly:

    handle(incident)   a new incident: pick the playbook, run stage 1, ask tier 1
    decide(token)      a human verdict arrives (signed token, see decisions.py)
    tick()             time passed: escalate silent tiers, run due verifications and re-checks

Everything that changes the outside world is a *step* recorded in the run under
an idempotency key. A step whose status is `succeeded` is never executed again,
so resuming a crashed run (`resume`) picks up where it stopped. Every decision,
transition and action is appended to the hash-chained audit log.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from . import decisions as dec_mod
from . import feedback, guards
from .actions import ACTIONS, CONTAINMENT, normalise_action, resolve_targets
from .audit import AuditLog
from .clock import Clock, FakeClock, iso, parse_duration, parse_time
from .config import Config
from .connectors import ActionContext, ConnectorConfigError, ConnectorError, ConnectorRefused, ConnectorSet
from .connectors.notify import NotifyEvent
from .decisions import ApproverDirectory, TokenError, TokenSigner
from .model import CLASSIFICATION_REASON, Incident
from .playbooks import CLOSE_AS, Playbook, select
from .store import (ACTING, AWAITING_DECISION, CLOSED, DECIDED, ENRICHED, FAILED, HELD, MONITORING, NEW, VERIFYING,
                    Run, StateStore)

AUTO_DECIDER = "auto: no human response"


class Signals:
    """How the engine learns whether a rule fired again. Default: it never did.

    In a deployment this reruns the rule's query against the workspace; in
    simulation it is scripted (ScriptedSignals)."""

    def new_alerts_since(self, incident: Incident, since: datetime, now: datetime) -> int:
        return 0


class ScriptedSignals(Signals):
    def __init__(self, times: list[datetime]):
        self.times = sorted(times)

    def new_alerts_since(self, incident, since, now) -> int:
        return sum(1 for t in self.times if since < t <= now)


@dataclass
class Outcome:
    ok: bool
    code: str
    message: str
    state: str = ""


class Engine:
    def __init__(self, *, playbooks: list[Playbook], store: StateStore, audit: AuditLog, signer: TokenSigner,
                 directory: ApproverDirectory, connectors: ConnectorSet, clock: Clock, config: Config | None = None,
                 signals: Signals | None = None, feedback_dir=feedback.DEFAULT_OUT, rules=None):
        self.playbooks = {p.id: p for p in playbooks}
        self.store, self.audit, self.signer, self.directory = store, audit, signer, directory
        self.connectors, self.clock = connectors, clock
        self.config = config or connectors.config
        self.policy = self.config.policy
        self.signals = signals or Signals()
        self.feedback_dir = feedback_dir
        self._rules = rules

    # ------------------------------------------------------------------ helpers
    def _now(self) -> datetime:
        return self.clock.now()

    def _log(self, run: Run, event: str, **data) -> None:
        self.audit.append(run.incident.id, event, data)

    def _set_state(self, run: Run, state: str, why: str = "") -> None:
        old, run.state = run.state, state
        self.store.save(run)
        self._log(run, "state", **{"from": old, "to": state, "why": why})

    def _pb(self, run: Run) -> Playbook:
        return self.playbooks[run.playbook_id]

    def _channels(self, run: Run) -> list[str]:
        tiers = self._pb(run).tiers
        return list(tiers[min(run.tier_index, len(tiers) - 1)].get("notify") or [])

    def _notify(self, run: Run, kind: str, title: str, text: str, fields: dict | None = None,
                links: list | None = None, channels: list[str] | None = None) -> None:
        chans = self._channels(run) if channels is None else channels
        if not chans:
            return
        inc = run.incident
        ev = NotifyEvent(kind, title, text, inc.severity, inc.number, fields or {}, links or [])
        key = f"{inc.id}:notify:{kind}:{len(run.steps)}:{self._now().timestamp():.0f}"
        mark = len(self.connectors.log)
        try:
            self.connectors.notify.deliver(chans, ev, key)
            status = "sent"
        except (ConnectorError, ConnectorConfigError) as exc:
            status = f"failed: {exc}"
        self._log(run, "notify", kind=kind, channels=chans, status=status,
                  requests=[r.to_dict() for r in self.connectors.log.since(mark)])

    def _idem(self, run: Run, step_id: str, label: str, fn) -> str:
        """Run `fn()` once. Returns succeeded | failed | refused. Never runs a succeeded step again."""
        rec = run.steps.get(step_id)
        if rec and rec["status"] == "succeeded":
            self._log(run, "step.skipped", step=step_id, why="already succeeded")
            return "succeeded"
        run.steps[step_id] = {"status": "started", "at": iso(self._now())}
        self.store.save(run)
        mark = len(self.connectors.log)
        try:
            detail, status = fn(), "succeeded"
        except ConnectorRefused as exc:
            detail, status = str(exc), "refused"
        except (ConnectorError, ConnectorConfigError) as exc:
            detail, status = str(exc), "failed"
        run.steps[step_id] = {"status": status, "detail": detail, "at": iso(self._now())}
        self.store.save(run)
        self._log(run, "step", step=step_id, label=label, status=status, detail=detail,
                  requests=[r.to_dict() for r in self.connectors.log.since(mark)])
        return status

    def _key(self, run: Run, step_id: str) -> str:
        return f"{run.incident.id}:{step_id}"

    def _internal(self, run: Run, step_id: str, label: str, fn) -> str:
        return self._idem(run, step_id, label, fn)

    def _comment(self, run: Run, step_id: str, text: str) -> None:
        key = self._key(run, step_id)
        self._internal(run, step_id, "sentinel comment",
                       lambda: self.connectors.sentinel.add_comment(run.incident, text, key))

    # ------------------------------------------------------------------ plans
    def _build_plan(self, run: Run, stage: str, actions: list) -> list[dict]:
        plan = []
        for idx, item in enumerate(actions):
            name, params = normalise_action(item)
            spec = ACTIONS[name]
            targets = resolve_targets(spec, run.incident)
            if not targets:
                self._log(run, "plan.no_targets", action=name)
            for t in targets:
                plan.append({
                    "id": f"{stage}:{idx}:{name}:{t.key}", "action": name, "params": {k: v for k, v in params.items() if k != "entity"},
                    "kind": spec.kind, "target_key": t.key, "target_label": t.label,
                    "entity": t.entity.to_dict() if t.entity else None, "ref": t.ref,
                })
        return plan

    def _run_plan(self, run: Run, plan: list[dict]) -> str:
        """Execute steps in order. Returns done | failed | refused | escalated."""
        from .actions import Target
        from .model import Entity
        for step in plan:
            if run.steps.get(step["id"], {}).get("status") == "succeeded":
                self._log(run, "step.skipped", step=step["id"], why="already succeeded")
                continue
            reason = guards.check_step(step, run, stack=self.connectors.stack, policy=self.policy,
                                       store=self.store, now=self._now())
            if reason:
                self._log(run, "guard.refused", step=step["id"], reason=reason)
                return "refused"
            spec = ACTIONS[step["action"]]
            if spec.kind == CONTAINMENT:
                # Another worker may have changed this incident since we loaded it (a different decision, a
                # close, a re-escalation). Re-read it and stop WITHOUT acting if it moved or no longer authorises this.
                fresh = self.store.load(run.incident.id)
                if (fresh is None or fresh.version != run.version or fresh.state != ACTING
                        or fresh.decision != "contain" or fresh.auto != run.auto):
                    self._log(run, "step.aborted", step=step["id"], why="the run changed under this worker",
                              stored_version=getattr(fresh, "version", None), held_version=run.version,
                              stored_state=getattr(fresh, "state", None))
                    return "stale"
            target = Target(step["target_key"], step["target_label"],
                            Entity.from_dict(step["entity"]) if step["entity"] else None, step["ref"])
            ctx = ActionContext(run.incident, target, step["params"], self._key(run, step["id"]), self._now(),
                                auto=run.auto, approvers=len({a["approver"] for a in run.approvals}),
                                top_tier=run.top_tier_approved)
            status = self._idem(run, step["id"], f"{step['action']} {step['target_label']}",
                                lambda: self.connectors.execute(spec, ctx))
            if status == "succeeded":
                if spec.kind == CONTAINMENT:
                    self.store.record_containment(self._now())
                continue
            if status == "refused":
                return "escalated"
            if spec.kind == CONTAINMENT:
                return "failed"
            # a failed safe step (a comment, a tag) does not stop the pipeline
        return "done"

    # ------------------------------------------------------------------ stage 1
    def handle(self, incident: Incident) -> Run:
        with self.store.lock(f"run-{incident.id}"):
            return self._handle(incident)

    def _handle(self, incident: Incident) -> Run:
        existing = self.store.load(incident.id)
        if existing:
            self._log(existing, "incident.duplicate", note="already known: resuming instead of starting over")
            return self.resume(incident.id)
        pb = select(incident, list(self.playbooks.values()))
        run = Run(incident=incident, playbook_id=pb.id)
        self.store.save(run)
        self._log(run, "incident.received", playbook=pb.id, number=incident.number, severity=incident.severity,
                  rules=incident.rule_ids, tactics=incident.tactics,
                  entities=[f"{e.type}:{e.label}" for e in incident.entities])
        return self._advance_new(run)

    def _advance_new(self, run: Run) -> Run:
        pb = self._pb(run)
        plan = self._build_plan(run, "auto", pb.automated)
        self._run_plan(run, plan)
        self._set_state(run, ENRICHED, "stage 1 complete")
        self._enter_tier(run, 0, self._now(), first=True)
        return run

    # ------------------------------------------------------------------ stage 2
    def _enter_tier(self, run: Run, index: int, at: datetime, first: bool = False) -> None:
        pb = self._pb(run)
        tier = pb.tiers[index]
        now = self._now()
        run.tier_index = index
        run.deadline = iso(at + parse_duration(tier["sla"]))
        self._set_state(run, AWAITING_DECISION, f"{tier['name']} asked")
        approvers = self.directory.approvers_for(tier)
        offered = list(pb.decisions)
        self._log(run, "tier.entered", tier=tier["name"], roles=tier["approvers"], approvers=approvers,
                  deadline=run.deadline, offered=offered)
        inc = run.incident
        # The shared channel gets a notice and NO credentials. Decision links hold a token that acts as
        # one approver, so each approver gets only their own, over their own private route.
        self._notify(run, "decision_request" if first else "escalated",
                     f"{'Decision needed' if first else 'Escalated to ' + tier['name']}: incident {inc.number}",
                     f"{inc.title}. Tier {tier['name']} must answer within {tier['sla']} or it escalates. "
                     "Decision links were sent privately to each approver of this tier.",
                     {"severity": inc.severity, "tier": tier["name"], "deadline": run.deadline,
                      "entities": ", ".join(f"{e.type} {e.label}" for e in inc.entities)[:300]})
        for who in approvers:
            self._deliver_tokens(run, tier, who, offered, now)

    def _deliver_tokens(self, run: Run, tier: dict, who: str, offered: list[str], now: datetime) -> None:
        inc = run.incident
        person = self.directory.get(who)

        def make_links():
            return [{"label": f"{d}", "url": f"{self.policy.decision_base_url}?token="
                     f"{self.signer.issue(inc.id, d, who, tier['name'], now, self.policy.token_ttl)}"} for d in offered]

        ev = NotifyEvent("decision_request", f"Your decision links: incident {inc.number}",
                         f"{inc.title}. These links act as you. Do not forward them.", inc.severity, inc.number,
                         {"tier": tier["name"], "expires_after": str(self.policy.token_ttl)})
        mark = len(self.connectors.log)
        try:
            delivered = self.connectors.notify.deliver_private(
                who, person.notify_env if person else None, make_links, len(offered), ev, f"{inc.id}:tokens:{tier['name']}")
            status = "delivered" if delivered else "no private route configured (use soar token)"
        except (ConnectorError, ConnectorConfigError) as exc:
            status = f"failed: {exc}"
        self._log(run, "token.delivery", approver=who, tier=tier["name"], count=len(offered), status=status,
                  requests=[r.to_dict() for r in self.connectors.log.since(mark)])

    def _timeout(self, run: Run) -> None:
        pb = self._pb(run)
        at = parse_time(run.deadline)
        tier = pb.tiers[run.tier_index]
        self._log(run, "tier.timeout", tier=tier["name"], deadline=run.deadline)
        if run.tier_index + 1 < len(pb.tiers):
            run.approvals = []   # a lone first approval of a two-person decision does not outlive its tier's SLA
            self._enter_tier(run, run.tier_index + 1, at)
        elif pb.on_timeout == "contain":
            self._auto_contain(run)
        else:
            self._hold(run, "no tier answered and the playbook says hold")

    def _hold(self, run: Run, why: str) -> None:
        self._set_state(run, HELD, why)
        self._notify(run, "held", f"Held: incident {run.incident.number}", why + ". Needs a human.")

    def _auto_contain(self, run: Run) -> None:
        pb = self._pb(run)
        self._log(run, "decision.auto", decision="contain", by=AUTO_DECIDER)
        plan = self._build_plan(run, "contain", pb.decisions["contain"]["actions"])
        verdict = guards.assess_plan(plan, stack=self.connectors.stack, policy=self.policy, store=self.store,
                                     now=self._now(), tier_is_top=False, auto=True, distinct_approvals=0,
                                     done=self._done(run))
        if verdict.status != "ok" or not any(s["kind"] == CONTAINMENT for s in plan):
            reasons = verdict.reasons or ["no containment targets in the incident"]
            self._log(run, "guard.refused", decision="contain", auto=True, reasons=reasons)
            self._hold(run, "auto-containment refused: " + "; ".join(reasons))
            return
        run.decision, run.decided_by, run.auto = "contain", AUTO_DECIDER, True
        run.plan, run.required_approvals = plan, verdict.required_approvals
        self._set_state(run, DECIDED, AUTO_DECIDER)
        self._act(run)

    def _done(self, run: Run) -> set[str]:
        return {k for k, v in run.steps.items() if v["status"] == "succeeded"}

    # ------------------------------------------------------------------ decisions
    def mint_token(self, incident_id: str, decision: str, approver: str, tier: str | None = None) -> str:
        """Issue a token for an approver (tests, simulate and the `token` command; the engine itself
        issues them when it asks a tier). With no tier given: the highest reached tier the approver may use."""
        run = self.store.load(incident_id)
        if run is None:
            raise KeyError(incident_id)
        pb = self._pb(run)
        if tier is None:
            reached = len(pb.tiers) - 1 if run.state == HELD else run.tier_index
            for i in range(reached, -1, -1):
                if self.directory.allowed_at(approver, pb.tiers[i]):
                    tier = pb.tiers[i]["name"]
                    break
            else:
                raise ValueError(f"{approver} may not decide at any tier reached so far")
        return self.signer.issue(incident_id, decision, approver, tier, self._now(), self.policy.token_ttl)

    def _reject(self, token: str, err: TokenError, run: Run | None = None) -> Outcome:
        c = err.claims  # only present when the signature was valid
        data = {"code": err.code, "message": err.message, "token": dec_mod.fingerprint(token)}
        if c:
            data.update(approver=c.approver, decision=c.decision, tier=c.tier)
        self.audit.append(c.incident if c else None, "decision.rejected", data)
        return Outcome(False, err.code, err.message, run.state if run else "")

    def decide(self, token: str, authenticated_as: str | None, params: dict | None = None) -> Outcome:
        """Apply a decision token. `authenticated_as` is REQUIRED: the identity the transport proved
        (the deployed Function sets it from the caller's authenticated session) and it must equal the
        approver inside the token. A token alone is not enough, so a leaked link is useless to anyone else."""
        now = self._now()
        try:
            claims = self.signer.verify(token, now)
        except TokenError as err:
            return self._reject(token, err)
        if not authenticated_as:
            return self._reject(token, TokenError("unauthenticated", "no authenticated identity supplied", claims))
        with self.store.lock(f"run-{claims.incident}"):
            return self._decide_locked(token, claims, authenticated_as, params, now)

    def _gate(self, token: str, claims, now: datetime, run: Run) -> Outcome | None:
        """The single atomic gate before any state change: consume the nonce or reject as a replay."""
        if self.store.consume_nonce(claims.nonce, claims.expires, now):
            return None
        return self._reject(token, TokenError("replayed", "token was already used", claims), run)

    def _decide_locked(self, token, claims, authenticated_as, params, now) -> Outcome:
        run = self.store.load(claims.incident)
        if run is None:
            return self._reject(token, TokenError("unknown_incident", "no such incident", claims))
        pb = self._pb(run)
        tiers = pb.tiers
        reached = len(tiers) - 1 if run.state == HELD else run.tier_index
        try:
            dec_mod.check_context(claims, incident_id=run.incident.id, tiers=tiers, tier_index=reached,
                                  offered=set(pb.decisions), directory=self.directory)
            if authenticated_as != claims.approver:
                raise TokenError("approver_mismatch", "token belongs to a different approver than the caller", claims)
            if self.store.nonce_seen(claims.nonce):
                raise TokenError("replayed", "token was already used", claims)
            if run.state not in (AWAITING_DECISION, HELD):
                raise TokenError("not_awaiting_decision", f"incident is {run.state}, not waiting for a decision", claims)
        except TokenError as err:
            return self._reject(token, err, run)

        idx = [t["name"] for t in tiers].index(claims.tier)
        is_top = idx == len(tiers) - 1
        decision = claims.decision

        if decision == "contain":
            if claims.approver in {a["approver"] for a in run.approvals}:
                return self._reject(token, TokenError("duplicate_approver", "this approver already approved; "
                                                      "a different person must give the second approval", claims), run)
            plan = self._build_plan(run, "contain", pb.decisions["contain"]["actions"])
            if not any(s["kind"] == CONTAINMENT for s in plan):
                rej = self._gate(token, claims, now, run)
                if rej:
                    return rej
                self._log(run, "guard.refused", decision=decision, by=claims.approver,
                          reasons=["the incident has no entities this playbook can contain"])
                return Outcome(False, "no_targets", "nothing to contain", run.state)
            distinct = {a["approver"] for a in run.approvals} | {claims.approver}
            verdict = guards.assess_plan(plan, stack=self.connectors.stack, policy=self.policy, store=self.store,
                                         now=now, tier_is_top=is_top, auto=False, distinct_approvals=len(distinct),
                                         done=self._done(run))
            rej = self._gate(token, claims, now, run)
            if rej:
                return rej
            if verdict.status == "refuse":
                self._log(run, "guard.refused", decision=decision, by=claims.approver, tier=claims.tier,
                          reasons=verdict.reasons, escalate_to_top=verdict.escalate_to_top)
                if verdict.escalate_to_top:
                    # Only the top tier may approve this. If it was not asked yet (or the run is HELD), ask now.
                    if run.tier_index < len(tiers) - 1 or run.state == HELD:
                        self._enter_tier(run, len(tiers) - 1, now)
                else:
                    self._hold(run, "guard refused containment: " + "; ".join(verdict.reasons))
                return Outcome(False, "guard_refused", "; ".join(verdict.reasons), run.state)
            run.approvals.append({"approver": claims.approver, "tier": claims.tier, "at": iso(now)})
            run.required_approvals = verdict.required_approvals
            self._log(run, "decision.approval", decision=decision, by=claims.approver, tier=claims.tier,
                      count=len(run.approvals), required=verdict.required_approvals)
            if verdict.status == "need_approvals":
                self.store.save(run)
                self._notify(run, "info", f"Second approver needed: incident {run.incident.number}",
                             f"{claims.approver} approved containment; a second, different approver is required "
                             "because an asset involved is criticality 5.")
                return Outcome(True, "pending_second_approval", verdict.reasons[0], run.state)
            run.top_tier_approved = is_top
            run.plan = plan
            run.decided_by = ", ".join(a["approver"] for a in run.approvals)
        else:
            rej = self._gate(token, claims, now, run)
            if rej:
                return rej
            if run.approvals:
                self._log(run, "decision.approvals_dropped", note="a different decision replaced a pending contain")
            run.approvals = [{"approver": claims.approver, "tier": claims.tier, "at": iso(now)}]
            run.decided_by = claims.approver
            run.plan = self._build_plan(run, decision, pb.decisions[decision].get("actions") or [])
        run.decision, run.auto = decision, False
        run.params = {k: v for k, v in (params or {}).items() if k in ("suppress_for",)}
        self._log(run, "decision.accepted", decision=decision, by=run.decided_by, tier=claims.tier,
                  nonce=claims.nonce[:8], auto=False)
        self._set_state(run, DECIDED, f"{decision} by {run.decided_by}")
        self._apply(run)
        return Outcome(True, "accepted", f"{decision} accepted", run.state)

    # ------------------------------------------------------------------ post-decision
    def _apply(self, run: Run) -> None:
        d, pb = run.decision, self._pb(run)
        if d == "contain":
            self._act(run)
            return
        status = self._run_plan(run, run.plan)
        if status == "failed":
            self._set_state(run, FAILED, "a step failed")
            return
        if d == "monitor":
            now = self._now()
            run.due = {"kind": "monitor", "at": iso(now + parse_duration(pb.decisions["monitor"]["recheck_after"])),
                       "since": iso(now)}
            self._comment(run, "monitor:comment", f"[SOAR] Monitoring. Re-check at {run.due['at']}; recurrence re-escalates.")
            self._set_state(run, MONITORING, f"re-check at {run.due['at']}")
        elif d == "false_positive":
            self._feedback_fp(run)
            self._close(run, "FalsePositive", "Closed by analyst verdict: false positive.")
        elif d == "benign_true_positive":
            self._feedback_btp(run)
            self._close(run, "BenignPositive", "Closed by analyst verdict: benign true positive (expected activity).")

    def _act(self, run: Run) -> None:
        pb = self._pb(run)
        self._set_state(run, ACTING, "containment running")
        status = self._run_plan(run, run.plan)
        if status == "stale":
            return
        if status == "failed":
            self._set_state(run, FAILED, "a containment action failed; resume to retry")
            self._notify(run, "held", f"Containment FAILED: incident {run.incident.number}", "An action failed. See the audit log.")
            return
        if status == "refused":
            self._hold(run, "a guard refused the next containment step; resume once it clears")
            return
        if status == "escalated":
            # The connector found the real target is not what the guards approved.
            was_auto = run.auto
            run.decision, run.approvals, run.plan, run.top_tier_approved, run.auto = None, [], [], False, False
            if was_auto:
                self._hold(run, "automatic containment refused after the target was resolved; a human must decide")
            else:
                self._enter_tier(run, len(pb.tiers) - 1, self._now())   # back to the top tier
            return
        done = [f"{s['action']} {s['target_label']}" for s in run.plan if s["kind"] == CONTAINMENT]
        who = "auto: no human response" if run.auto else f"approved by {run.decided_by}"
        self._comment(run, "contain:comment", f"[SOAR] Containment {who}: " + "; ".join(done))
        self._notify(run, "auto_contain" if run.auto else "contained",
                     f"{'Auto-contained' if run.auto else 'Contained'}: incident {run.incident.number}",
                     f"{who}. Done: " + "; ".join(done))
        verify = pb.decisions["contain"].get("verify")
        if verify:
            now = self._now()
            run.due = {"kind": "verify", "at": iso(now + parse_duration(verify["rerun_rule_after"])), "since": iso(now)}
            self._set_state(run, VERIFYING, f"verification at {run.due['at']}")
        else:
            self._close(run, "TruePositive", f"Contained ({who}).")

    def _close(self, run: Run, classification: str, comment: str) -> None:
        head = self.audit.head[:16]
        who = f" Decided by: {run.decided_by}." if run.decided_by else ""
        text = f"{comment}{who} Audit chain head before close: {head}."
        key = self._key(run, "close")
        st = self._internal(run, "close", f"close as {classification}",
                            lambda: self.connectors.sentinel.close(run.incident, classification, text, key))
        if st != "succeeded":
            self._set_state(run, FAILED, "could not close the Sentinel incident; resume to retry")
            return
        run.closed_as, run.due = classification, None
        self._set_state(run, CLOSED, f"closed as {classification}")
        self._notify(run, "closed", f"Closed: incident {run.incident.number}", f"{classification}. {comment}")
        self._log(run, "sealed", classification=classification, decided_by=run.decided_by, artefacts=run.artefacts)

    def _feedback_fp(self, run: Run) -> None:
        try:
            paths = feedback.draft_benign_sample(run.incident, self.feedback_dir, self._rules, run.decided_by or "")
        except (feedback.SanitiseError, OSError) as exc:
            self._log(run, "feedback.failed", error=str(exc))
            return
        run.artefacts += [str(p) for p in paths]
        self._log(run, "feedback", kind="benign_sample", files=[str(p) for p in paths])

    def _feedback_btp(self, run: Run) -> None:
        pb = self._pb(run)
        requested = None
        if run.params.get("suppress_for"):
            try:
                requested = parse_duration(run.params["suppress_for"])
            except ValueError:
                self._log(run, "feedback.param_ignored", suppress_for=run.params["suppress_for"])
        try:
            path, doc = feedback.draft_suppression(run.incident, self._now(), pb.suppression_max(), self.feedback_dir,
                                                   requested, self._rules, run.decided_by or "")
        except (ValueError, OSError) as exc:
            self._log(run, "feedback.failed", error=str(exc))
            return
        run.artefacts.append(str(path))
        self._log(run, "feedback", kind="suppression_draft", file=str(path), expires=doc["expires"],
                  suggestions=doc["suggestions"])

    # ------------------------------------------------------------------ time
    def _due_time(self, run: Run) -> datetime | None:
        if run.state == AWAITING_DECISION and run.deadline:
            return parse_time(run.deadline)
        if run.state in (VERIFYING, MONITORING) and run.due:
            return parse_time(run.due["at"])
        return None

    def next_due(self) -> datetime | None:
        times = [t for t in (self._due_time(self.store.load(i)) for i in self.store.list_ids()) if t]
        return min(times) if times else None

    def tick(self, now: datetime | None = None) -> None:
        """Process everything that is due. With a FakeClock, `now` moves the clock forward first."""
        if now is not None and isinstance(self.clock, FakeClock) and now > self.clock.now():
            self.clock.set(now)
        for incident_id in self.store.list_ids():
            with self.store.lock(f"run-{incident_id}"):
                self._tick_run(self.store.load(incident_id))

    def _tick_run(self, run: Run) -> None:
        while True:
            due = self._due_time(run)
            if run.state in (NEW, ENRICHED, DECIDED, ACTING):
                self.resume(run.incident.id)
                return
            if due is None or due > self._now():
                return
            if run.state == AWAITING_DECISION:
                self._timeout(run)
            elif run.state == VERIFYING:
                self._verify_due(run)
            elif run.state == MONITORING:
                self._monitor_due(run)
            else:
                return

    def _verify_due(self, run: Run) -> None:
        n = self.signals.new_alerts_since(run.incident, parse_time(run.due["since"]), self._now())
        if n == 0:
            self._log(run, "verify.passed", new_alerts=0)
            self._close(run, "TruePositive", "Containment verified: the rule has not fired again.")
        else:
            self._log(run, "verify.failed", new_alerts=n)
            run.due = None
            self._hold(run, f"containment did not stop the activity: {n} new alert(s) after it ran")

    def _monitor_due(self, run: Run) -> None:
        n = self.signals.new_alerts_since(run.incident, parse_time(run.due["since"]), self._now())
        if n == 0:
            self._log(run, "monitor.quiet", new_alerts=0)
            self._close(run, "Undetermined", "Monitored with no recurrence.")
        else:
            self._log(run, "monitor.recurred", new_alerts=n)
            run.due, run.decision, run.approvals, run.plan = None, None, [], []
            self._enter_tier(run, 0, self._now())

    def resume(self, incident_id: str, retry_failed: bool = False) -> Run:
        """Pick a run up where it stopped. Succeeded steps are skipped, everything else is retried."""
        with self.store.lock(f"run-{incident_id}"):
            return self._resume(incident_id, retry_failed)

    def _resume(self, incident_id: str, retry_failed: bool) -> Run:
        run = self.store.load(incident_id)
        self._log(run, "resume", state=run.state)
        if run.state in (NEW, ENRICHED):
            return self._advance_new(run)
        if run.state == DECIDED:
            self._apply(run)
        elif run.state == ACTING or (run.state in (HELD, FAILED) and run.decision == "contain" and run.plan
                                     and (run.state == HELD or retry_failed)):
            self._act(run)
        elif run.state == FAILED and retry_failed and run.decision:
            self._apply(run)
        return self.store.load(incident_id)

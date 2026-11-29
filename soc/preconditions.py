"""Precondition checking: code decides what code can decide, a model judges only the rest, and must cite a fact.

A checklist item is {id, kind, value, source_quote, description}. kind is one of version, feature_enabled,
network_reachable, privileges, user_interaction or control_absent. Each item is checked per matched asset against the
company profile; the result is met, not_met or unknown, with the basis (code, model or none) and the fact it rests on.

A model verdict is accepted only for an `unknown` result and only when it cites a fact that resolves (citations.py).
A model can never overturn a result that code decided.
"""

from __future__ import annotations

import re

from company import Profile

from . import citations, versions
from .vex import JUSTIFICATION_BY_KIND

KINDS = ("version", "feature_enabled", "network_reachable", "privileges", "user_interaction", "control_absent")
STATUSES = ("met", "not_met", "unknown")
CONTROL_WORDS = {
    "waf": "waf", "web application firewall": "waf", "web_application_firewall": "waf",
    "edr": "edr", "endpoint detection": "edr", "endpoint_detection_and_response": "edr", "antivirus": "edr",
    "mfa": "mfa", "multi-factor": "mfa", "multifactor": "mfa", "two-factor": "mfa", "2fa": "mfa",
    "segmentation": "segmentation", "network segmentation": "segmentation", "egress": "egress_filtering",
    "egress_filtering": "egress_filtering", "egress filtering": "egress_filtering", "logging": "logging",
}


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")


def _res(status: str, basis: str, fact: str, detail: str) -> dict:
    return {"status": status, "basis": basis, "fact": fact, "detail": detail}


def _software_for(profile: Profile, row: dict) -> dict | None:
    a = profile.asset(row["asset"])
    if not a:
        return None
    want = row.get("software") or {}
    return next((s for s in a["software"] if s["product"] == want.get("product") and s["vendor"] == want.get("vendor")), None)


# ----------------------------------------------------------------------------------------------- per kind
def check_version(item: dict, row: dict, profile: Profile, idx: int) -> dict:
    fact = f"facts.affected_assets.{idx}.version_status"
    vs = row["version_status"]
    sw = row.get("software") or {}
    ver = sw.get("version", "")
    if vs == "in_range":
        return _res("met", "code", fact, f"{sw.get('product')} {ver} is inside the affected range {row.get('matched_range') or '(every version)'}")
    if vs == "out_of_range":
        return _res("not_met", "code", fact, f"{sw.get('product')} {ver} is outside the affected ranges in the NVD record")
    ranges = versions.parse_expression(item.get("value", ""))
    if ranges:
        verdicts = [versions.in_range(ver, **r) for r in ranges]
        if all(v is not None for v in verdicts):
            ok = any(verdicts)
            return _res("met" if ok else "not_met", "code", f"asset:{row['asset']}.software.{sw.get('product')}.version",
                        f"{sw.get('product')} {ver} {'is inside' if ok else 'is outside'} the range the checklist states ({item.get('value')})")
    return _res("unknown", "none", fact, f"no version bound that can be compared with {sw.get('product')} {ver}")


_FILLER = {"enabled", "disabled", "feature", "the", "module", "ngx", "http", "option", "setting", "support", "on", "is", "a"}


def _close(w: str, k: str) -> bool:
    """A wanted flag name and a profile key that mean the same thing: one contains the other, or every telling word of the
    wanted name appears in the key ("ngx http mp4 module" and mp4_module_enabled)."""
    if len(w) >= 4 and len(k) >= 4 and (w in k or k in w):
        return True
    need = {t for t in w.split("_") if t and t not in _FILLER}
    return bool(need) and need <= set(k.split("_"))


def _flag_lookup(sw: dict, wanted: str) -> tuple[bool | None, str]:
    """(value, key) for a feature or flag. True/False when known, None when the profile does not say."""
    w = norm(wanted)
    if not w:
        return None, ""
    cfg = sw.get("config") or {}
    for key, val in cfg.items():
        k = norm(key)
        if isinstance(val, bool) and (k == w or k in (w + "_enabled", w + "_exposed") or _close(w, k)):
            if k.endswith("_disabled"):
                return (not val), key
            return val, key
    for feat in sw.get("features") or []:
        f = norm(feat)
        if f == w or _close(w, f):
            return (False if f.endswith("_disabled") else True), feat
    return None, ""


def check_feature(item: dict, row: dict, profile: Profile, idx: int) -> dict:
    sw = _software_for(profile, row)
    if sw is None:
        return _res("unknown", "none", f"asset:{row['asset']}", "no software entry to read the feature from")
    val, key = _flag_lookup(sw, item.get("value", ""))
    if val is None:
        return _res("unknown", "none", f"asset:{row['asset']}.software.{sw['product']}", f"the profile does not say whether {item.get('value')!r} is on")
    where = "config" if key in (sw.get("config") or {}) else "features"
    fact = f"asset:{row['asset']}.software.{sw['product']}.{where}" + (f".{key}" if where == "config" else "")
    return _res("met" if val else "not_met", "code", fact, f"{key} is {'on' if val else 'off'} for {sw['product']} on {row['asset']}")


def check_network(item: dict, row: dict, profile: Profile, idx: int) -> dict:
    a = profile.asset(row["asset"])
    if a is None:
        return _res("unknown", "none", "", "unknown asset")
    value = norm(item.get("value", "")) or "network"
    zone = a["zone"]
    if value in ("internet", "external", "remote", "unauthenticated_remote", "public", "internet_facing"):
        if a["exposure"] == "internet" and a.get("exposed_services"):
            return _res("met", "code", f"asset:{a['id']}.exposure", f"{a['id']} is exposed to the internet on {', '.join(a['exposed_services'])}")
        path = profile.reachable_from("internet", zone)
        extra = f" It can only be reached by pivoting through {' -> '.join(path['path'])}." if path["reachable"] else ""
        return _res("not_met", "code", f"asset:{a['id']}.exposure", f"{a['id']} is not exposed to the internet (zone {zone}, exposure {a['exposure']}).{extra}")
    if value in ("network", "lan", "internal", "remote_network"):
        inbound = [r for r in profile.data["reachability"] if r["to"] == zone and r["from"] != zone]
        if not a.get("exposed_services"):
            return _res("unknown", "none", f"asset:{a['id']}.exposed_services", f"{a['id']} lists no listening services, so network reachability of the vulnerable component is not shown")
        if a["exposure"] == "internet" or inbound:
            return _res("met", "code", f"zone:{zone}", f"{a['id']} listens on {', '.join(a['exposed_services'])} and zone {zone} is reachable from other zones")
        return _res("not_met", "code", f"zone:{zone}", f"no zone can open connections to {zone}")
    if value in ("local", "physical", "local_access"):
        return _res("met", "code", f"asset:{a['id']}.zone", "a local attack vector needs no network path to the asset; whether an attacker can get a foothold is judged by the privileges and user interaction items")
    if value in ("adjacent", "adjacent_network"):
        peers = [x for x in profile.assets if x["zone"] == zone and x["id"] != a["id"]]
        return _res("met" if peers else "not_met", "code", f"zone:{zone}", f"{len(peers)} other asset(s) share zone {zone}")
    if value in profile.zone_ids():
        r = profile.reachable_from(value, zone)
        if not r["reachable"]:
            return _res("not_met", "code", f"zone:{value}", f"zone {value} cannot reach {zone}")
        offered, listening = set(r["services"]), set(a.get("exposed_services") or [])
        if listening and "any" not in offered and not offered & listening:
            return _res("not_met", "code", f"zone:{value}", f"zone {value} reaches {zone} only on {', '.join(sorted(offered))}, but {a['id']} listens on {', '.join(sorted(listening))}")
        return _res("met", "code", f"zone:{value}", f"zone {value} reaches {zone} via {' -> '.join(r['path'])}")
    return _res("unknown", "none", f"asset:{a['id']}.zone", f"attack position {item.get('value')!r} cannot be checked by code")


def check_privileges(item: dict, row: dict, profile: Profile, idx: int) -> dict:
    v = norm(item.get("value", ""))
    if v in ("none", "no", "unauthenticated", "anonymous", "no_privileges", "n"):
        return _res("met", "code", "facts.cvss.derived.privileges_required", "no privileges are needed, so there is nothing an attacker has to obtain first")
    return _res("unknown", "none", "facts.cvss.derived.privileges_required", f"whether an attacker can obtain {item.get('value')!r} privileges is a judgement")


def check_user_interaction(item: dict, row: dict, profile: Profile, idx: int) -> dict:
    v = norm(item.get("value", ""))
    if v in ("none", "no", "not_required", "n"):
        return _res("met", "code", "facts.cvss.derived.user_interaction", "no user interaction is needed")
    sw = _software_for(profile, row)
    flag = (sw or {}).get("config", {}).get("interactive_users")
    if isinstance(flag, bool):
        return _res("met" if flag else "not_met", "code", f"asset:{row['asset']}.software.{sw['product']}.config.interactive_users",
                    f"{row['asset']} {'has interactive users who could be tricked into the action' if flag else 'has no interactive user sessions, so nobody can be tricked into the action'}")
    return _res("unknown", "none", f"asset:{row['asset']}", "the profile does not say whether people use this software interactively")


def check_control(item: dict, row: dict, profile: Profile, idx: int) -> dict:
    raw = str(item.get("value", "")).lower()
    ctype = next((t for w, t in CONTROL_WORDS.items() if w in raw or norm(w) in norm(raw)), None)
    if ctype is None:
        return _res("unknown", "none", f"asset:{row['asset']}", f"{item.get('value')!r} is not a control type this profile tracks")
    present = [c for c in profile.controls_for(row["asset"]) if c["type"] == ctype]
    if ctype == "logging":
        return _res("met", "code", f"asset:{row['asset']}", "logging detects but does not block, so it does not remove a precondition")
    blocking = [c for c in present if c["mode"] == "enforcing"]
    if blocking:
        c = blocking[0]
        return _res("not_met", "code", f"control:{c['id']}", f"{c['name']} is enforcing on {row['asset']} (mitigates: {', '.join(c.get('mitigates') or []) or 'not stated'})")
    if present:
        c = present[0]
        return _res("met", "code", f"control:{c['id']}", f"{c['name']} only monitors on {row['asset']}, so it does not block")
    return _res("met", "code", f"asset:{row['asset']}", f"no {ctype} control covers {row['asset']}")


CHECKS = {"version": check_version, "feature_enabled": check_feature, "network_reachable": check_network,
          "privileges": check_privileges, "user_interaction": check_user_interaction, "control_absent": check_control}


# ----------------------------------------------------------------------------------------------- driver
def verify_quote(quote: str, advisory_text: str) -> bool:
    q = " ".join(str(quote).lower().split())
    return len(q) >= 8 and q in " ".join(str(advisory_text).lower().split())


def overall(statuses: list[str]) -> str:
    if not statuses:
        return "unknown"
    if all(s == "met" for s in statuses):
        return "met"
    if all(s == "not_met" for s in statuses):
        return "not_met"
    if "unknown" in statuses:
        return "unknown"
    return "mixed"


def normalise_items(raw_items: list[dict]) -> list[dict]:
    """The analyst's checklist with ids made unique and kinds validated (an unknown kind becomes an `unknown` item)."""
    out, seen = [], set()
    for i, it in enumerate(raw_items or [], 1):
        pid = str(it.get("id") or f"p{i}")
        if pid in seen:
            pid = f"{pid}-{i}"
        seen.add(pid)
        out.append({"id": pid, "kind": it.get("kind") if it.get("kind") in KINDS else "unknown_kind",
                    "value": str(it.get("value", "")), "source_quote": str(it.get("source_quote", "")), "description": str(it.get("description", ""))})
    return out


def check_all(items: list[dict], facts: dict, profile: Profile) -> list[dict]:
    """Run the code checks. Returns checked items with per_asset results and an overall status."""
    advisory = facts.get("nvd", {}).get("description", "")
    rows = facts.get("affected_assets", [])
    out = []
    for it in normalise_items(items):
        per: dict[str, dict] = {}
        fn = CHECKS.get(it["kind"])
        for idx, row in enumerate(rows):
            per[row["asset"]] = fn(it, row, profile, idx) if fn else _res("unknown", "none", "", "the checklist item has no kind this checker knows")
        out.append({**it, "quote_verified": verify_quote(it["source_quote"], advisory), "per_asset": per,
                    "status": overall([r["status"] for r in per.values()])})
    return out


def open_questions(checked: list[dict]) -> list[dict]:
    """What is left for a model: (item id, asset) pairs whose status is unknown."""
    return [{"precondition_id": it["id"], "asset": a, "kind": it["kind"], "value": it["value"], "detail": r["detail"]}
            for it in checked for a, r in it["per_asset"].items() if r["status"] == "unknown"]


def apply_judgements(checked: list[dict], judgements: list[dict], facts: dict, profile: Profile) -> list[dict]:
    """Fold model verdicts into the unknown results. Returns the rejected judgements with a reason (kept in the case file).

    A judgement is {precondition_id, asset (empty: every unknown asset), verdict, fact_cited, reason}. It is rejected when it
    targets something code already decided, when the verdict is not met, not_met or unknown, or when the cited fact does not
    resolve against the facts pack and the company profile."""
    by_id = {it["id"]: it for it in checked}
    rejected: list[dict] = []
    for j in judgements or []:
        it = by_id.get(j.get("precondition_id"))
        if it is None:
            rejected.append({**j, "rejected": "no such precondition"})
            continue
        verdict = j.get("verdict")
        if verdict not in STATUSES:
            rejected.append({**j, "rejected": "verdict must be met, not_met or unknown"})
            continue
        found, value = citations.resolve(j.get("fact_cited", ""), facts, profile)
        targets = [j["asset"]] if j.get("asset") else [a for a, r in it["per_asset"].items() if r["status"] == "unknown"]
        for a in targets:
            r = it["per_asset"].get(a)
            if r is None:
                rejected.append({**j, "asset": a, "rejected": "no such asset in this case"})
            elif r["status"] != "unknown":
                rejected.append({**j, "asset": a, "rejected": f"code already decided this ({r['status']})"})
            elif verdict == "unknown":
                continue
            elif not found:
                rejected.append({**j, "asset": a, "rejected": "the cited fact does not exist: the verdict is ignored"})
            else:
                it["per_asset"][a] = _res(verdict, "model", j["fact_cited"], f"{j.get('reason', '')} (cited value: {str(value)[:120]})".strip())
        it["status"] = overall([r["status"] for r in it["per_asset"].values()])
    return rejected


def asset_verdicts(checked: list[dict], facts: dict) -> dict[str, dict]:
    """Per matched asset: exploitable (every item met), ruled_out (an item is not_met), or open. With the justification a
    ruled-out asset's VEX statement should carry."""
    out: dict[str, dict] = {}
    for idx, row in enumerate(facts.get("affected_assets", [])):
        a = row["asset"]
        results = [(it, it["per_asset"].get(a)) for it in checked if it["per_asset"].get(a)]
        decisive = next(((it, r) for it, r in results if r["status"] == "not_met"), None)
        if row["version_status"] == "out_of_range" and decisive is None:
            # the checklist may lack a version item: the version verdict from the NVD ranges still rules the asset out
            sw = row["software"]
            out[a] = {"verdict": "ruled_out", "unknown_items": [], "by": "facts", "kind": "version", "justification": JUSTIFICATION_BY_KIND["version"],
                      "basis": "code", "detail": f"{sw['product']} {sw['version']} is outside the affected ranges", "fact": f"facts.affected_assets.{idx}.version_status"}
            continue
        if not results:
            verdict = "open"
        elif decisive:
            verdict = "ruled_out"
        elif all(r["status"] == "met" for _, r in results):
            verdict = "exploitable"
        else:
            verdict = "open"
        entry = {"verdict": verdict, "unknown_items": [it["id"] for it, r in results if r["status"] == "unknown"]}
        if decisive:
            it, r = decisive
            entry.update(by=it["id"], kind=it["kind"], justification=JUSTIFICATION_BY_KIND.get(it["kind"], "vulnerable_code_not_in_execute_path"),
                         basis=r["basis"], detail=r["detail"], fact=r["fact"])
        out[a] = entry
    return out

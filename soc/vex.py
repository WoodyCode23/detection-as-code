"""OpenVEX documents (https://openvex.dev, spec 0.2.0): one statement per affected product.

Statuses: not_affected, affected, fixed, under_investigation. A not_affected statement carries one of the five standard
justifications; an affected statement carries an action statement. Documents are drafts written to disk, never published.
"""

from __future__ import annotations

import re

CONTEXT = "https://openvex.dev/ns/v0.2.0"
STATUSES = ("not_affected", "affected", "fixed", "under_investigation")
JUSTIFICATIONS = ("component_not_present", "vulnerable_code_not_present", "vulnerable_code_not_in_execute_path",
                  "vulnerable_code_cannot_be_controlled_by_adversary", "inline_mitigations_already_exist")
DOC_BASE = "https://vex.corranmoor.example/cases/"  # a fictional, non-resolving identifier
AUTHOR = "Corranmoor virtual SOC (draft, for owner review)"

# What a failed precondition proves, as the standard justification.
JUSTIFICATION_BY_KIND = {
    "version": "vulnerable_code_not_present",
    "feature_enabled": "vulnerable_code_not_in_execute_path",
    "network_reachable": "vulnerable_code_cannot_be_controlled_by_adversary",
    "privileges": "vulnerable_code_cannot_be_controlled_by_adversary",
    "user_interaction": "vulnerable_code_cannot_be_controlled_by_adversary",
    "control_absent": "inline_mitigations_already_exist",
}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9.+-]+", "-", text.lower()).strip("-") or "x"


def product_id(vendor: str, product: str, version: str, asset: str) -> str:
    """A package-URL style identifier. The asset id is a qualifier because the same product runs on several hosts."""
    return f"pkg:generic/{_slug(vendor)}/{_slug(product)}@{version}?asset={_slug(asset)}"


def statement(cve: str, product: str, status: str, timestamp: str, justification: str = "", impact: str = "", action: str = "") -> dict:
    if status not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}")
    st: dict = {"vulnerability": {"name": cve}, "timestamp": timestamp, "products": [{"@id": product}], "status": status}
    if status == "not_affected":
        if justification not in JUSTIFICATIONS:
            raise ValueError("not_affected needs one of the standard justifications")
        st["justification"] = justification
        if impact:
            st["impact_statement"] = impact
    elif status == "affected":
        st["action_statement"] = action or "Apply the vendor fix in the next change window allowed by the decision."
    return st


def document(case_id: str, statements: list[dict], timestamp: str) -> dict:
    return {"@context": CONTEXT, "@id": f"{DOC_BASE}{case_id}", "author": AUTHOR, "role": "Security operations (virtual team, draft)",
            "timestamp": timestamp, "version": 1, "statements": statements}


def problems(doc: dict) -> list[str]:
    """Shape errors of an OpenVEX document (empty list when it is well formed)."""
    out: list[str] = []
    if doc.get("@context") != CONTEXT:
        out.append("@context must be the OpenVEX 0.2.0 context")
    for key in ("@id", "author", "timestamp"):
        if not isinstance(doc.get(key), str) or not doc[key]:
            out.append(f"{key} is required")
    if not isinstance(doc.get("version"), int) or doc["version"] < 1:
        out.append("version must be an integer of 1 or more")
    for i, st in enumerate(doc.get("statements") or []):
        where = f"statements[{i}]"
        if not isinstance((st.get("vulnerability") or {}).get("name"), str):
            out.append(f"{where}: vulnerability.name is required")
        if not st.get("products"):
            out.append(f"{where}: products is required")
        status = st.get("status")
        if status not in STATUSES:
            out.append(f"{where}: bad status {status!r}")
        if status == "not_affected" and st.get("justification") not in JUSTIFICATIONS:
            out.append(f"{where}: not_affected needs a standard justification")
        if status == "affected" and not st.get("action_statement"):
            out.append(f"{where}: affected needs an action_statement")
        if status != "not_affected" and "justification" in st:
            out.append(f"{where}: justification only goes with not_affected")
    if not doc.get("statements"):
        out.append("statements must not be empty")
    return out

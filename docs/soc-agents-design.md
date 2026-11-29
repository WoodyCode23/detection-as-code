# Virtual security team on local models: design

A role-played security organisation for a **fictional company**, run entirely on
local open-weight models (Ollama), so it costs no hosted-model usage. It turns
findings (stack CVEs, vendor disclosures, alerts, sandbox findings) into
decisions, with the evidence for each decision, and gets better over time from
the owner's reviews.

Everything here is fictional: the company, its network and its people. Nothing
is sent anywhere. "Public" communications are drafts that stay on disk.

## Principles

1. **Exploitability is earned, not assumed.** A CVE matters to this company only
   if every precondition holds: an affected version is deployed, the vulnerable
   feature is enabled, an attacker can reach it, the required privileges and
   user interaction are available, and no control already blocks it. The team
   must show each one.
2. **Use public frameworks, not invented scores.**
   - **CISA SSVC** (Stakeholder-Specific Vulnerability Categorization) for the
     decision: Exploitation (none / PoC / active), Automatable (yes / no),
     Technical Impact (partial / total), and Mission and Well-being, giving
     **Track, Track\*, Attend or Act**.
   - **VEX** (Vulnerability Exploitability eXchange, OpenVEX format) for the
     outcome per product: affected, not_affected (with the standard
     justification), fixed or under_investigation.
   - The not_affected justifications are component_not_present,
     vulnerable_code_not_present, vulnerable_code_not_in_execute_path,
     vulnerable_code_cannot_be_controlled_by_adversary and
     inline_mitigations_already_exist.
3. **Code checks what code can check; models do what needs reading.** A model
   extracts the preconditions from advisory text into a structured checklist.
   Deterministic code then checks version ranges, exposure, configuration flags
   and controls against the company profile. A model may only mark a
   precondition "met" or "not met" with a cited fact.
4. **Disagreement is a feature.** Roles have different incentives and argue in
   writing. The final decision records who argued what.
5. **Defensive only.** The team reads metadata about exploitation (KEV status,
   EPSS, whether a public proof of concept is reported, the attack vector). It
   never fetches, writes or runs exploit code.
6. **A human owns the outcome.** Every decision is a draft for the owner's review.
   Reviews become the training signal.

## The fictional company

`company/` holds a public, clearly fictional profile:

- the organisation: name, sector, size, risk appetite, patch policy (SLA per
  SSVC outcome), change windows;
- the network: zones (internet edge, DMZ, corporate, production, management),
  which zones reach which, what is exposed to the internet;
- assets: each with role, zone, owner team, business criticality, and the
  software from the intel stack model (product, version, enabled features and
  configuration flags that matter for exploitability, for example "SMB signing
  required", "admin UI exposed: no", "SSO enforced: yes");
- controls: EDR coverage, WAF rules, MFA, segmentation, egress filtering,
  logging, mapped to the assets they protect;
- people and teams (fictional names) for routing and communications.

It is consistent with the lab, so findings from the lab and from public feeds
both land on real-looking assets.

## Roles (agents)

Each role is a prompt, a model choice, a small set of read-only tools, and a
structured output schema (harness v3 `json_schema` mode for reliability).

| Role | Job | Stance |
|---|---|---|
| Vulnerability analyst | Extract the CVE's preconditions and attack path from NVD, the vendor advisory text, CWE and the CVSS vector into a checklist. Argue the realistic worst case | Risk-forward |
| Cloud architect | Challenge every precondition against the company profile. Prefer configuration changes and compensating controls over patching. Only agrees to an out-of-cycle update when exploitability is clearly likely | Skeptical, change-averse |
| Threat intel analyst | Exploitation evidence: KEV, EPSS, reported public proof of concept (metadata only), ransomware use, sector targeting | Evidence-only |
| SOC lead | Reads the argument, applies SSVC, issues the decision (Track / Track\* / Attend / Act), the VEX status and the work orders | Adjudicator |
| Detection engineer | For Attend and Act: is there a detection in the repo for the exploitation path? If not, drafts a rule idea (text only) for the owner | Coverage |
| Incident responder | If exploitation may already have happened: what to look for, which response playbook applies (the response engine, dry-run) | Containment |
| Communications (internal) | Notice to the affected teams: what, why, what to do, by when, in plain language matching the decision | Clear, calm |
| Communications (external) | Only when the SOC lead says customers or the public could be affected: a draft advisory (CSAF-style fields). Always a draft, never sent | Careful, factual |

A later phase adds alert-facing roles (alert triage, enrichment, hunt) on the
response engine's incidents.

## Workflow per finding

```
 finding (watch event: CVE, disclosure; later: alert, sandbox finding)
   -> facts pack            code: NVD record, CVSS vector, CWE, KEV, EPSS, OSV, affected assets from the stack
   -> preconditions         vulnerability analyst: checklist JSON (each with source quote)
   -> precondition check    code first (versions, exposure, flags, controls), model only for the rest, each with a cited fact
   -> exploitation evidence threat intel analyst
   -> challenge             cloud architect: objections per precondition, proposed mitigations
   -> rebuttal              vulnerability analyst (one round, bounded)
   -> decision              SOC lead: SSVC path, outcome, VEX status + justification, work orders
   -> coverage + response   detection engineer, incident responder (only for Attend / Act)
   -> communications        internal notice; external draft only if the SOC lead flags external impact
   -> review item           for the owner: decision summary, the argument, the evidence, a question
```

Bounded on purpose: one challenge and one rebuttal, a step limit per role, and a
token budget per finding, so a finding costs minutes of GPU time, not hours.

## Outputs

- `soc-out/cases/<case-id>/` holds the facts pack, each role's structured output,
  the decision, an OpenVEX document, the communications drafts and a case
  summary in Markdown.
- A review item per case in the console, with a role-by-role view.
- Monitor events: case opened, decision, Act cases.

## Training loop

1. **Reviews as labels.** For each case the owner rates the decision (agree or
   disagree, and what the right SSVC outcome is), marks wrong preconditions, and
   rates each role's output (useful / wrong / missed something), with comments.
2. **Example bank per role.** Reviewed outputs become graded examples. When a
   role runs, the most similar reviewed examples (same CWE, product family or
   attack vector) are added to its prompt as guidance, good ones as models and
   corrected ones as "do not do this, because ...".
3. **Golden set and evaluation.** Reviewed cases become a frozen evaluation set.
   `python -m soc eval` reruns the team on it and scores SSVC agreement,
   precondition accuracy and VEX status agreement, so every prompt or model
   change is measured before it is adopted.
4. **Prompt versions.** Role prompts are versioned files. A change is adopted only
   when the evaluation does not regress, and every case records the prompt
   versions and models used.
5. **Later.** The reviewed examples export as chat-format JSONL, ready for a small
   local fine-tune if prompting plateaus.

## Running it

- Runs on the existing worker infrastructure as a separate job type with its own
  priority (case work before sandbox experiments when an Act-level event
  arrives), on the desktop's parallel slots, in Spare or Away mode, or on the
  laptop for small roles.
- Model per role in a config file (for example a 27B to 35B reasoning model for
  the SOC lead and architect overnight, an 8B to 9B model for extraction and
  communications).
- Triggered by the event watcher (CVE and disclosure events), on demand from the
  console, and in a batch from the review queue.

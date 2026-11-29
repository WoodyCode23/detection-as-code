# The virtual security team (phase 1)

A role-played security team for a **fictional freight company**, running on local models through Ollama. It turns a CVE
(or a vendor disclosure) into a reviewed decision with the evidence for it, writes drafts to disk and nothing else, and
gets better from your grades. The design is in [soc-agents-design.md](soc-agents-design.md); this page is how to use it.

Everything is fictional and offline by default in tests: the company (Corranmoor Freight and Logistics), its network and
its people are invented, and no test touches a model server, NVD or any other service.

## Quick start (offline, no GPU)

```bash
python -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt

# the scripted model plus the synthetic feed fixtures: a whole case with no network
python -m soc case CVE-2025-90003 --scripted --fixtures soc/fixtures --out /tmp/soc-demo
python -m soc status --scripted --out /tmp/soc-demo
python -m console --demo     # the Cases page shows three scripted cases
```

With the real thing, copy `soc/config.example.yaml` to `soc/config.yaml` (gitignored), set your Ollama address, pull the
models, and run `python -m soc case CVE-2025-1234`. The feeds (NVD, CISA KEV, EPSS) are read through the intel adapters
with their rate limits and cache; set `NVD_API_KEY` for a faster NVD.

## Commands

| Command | What it does |
|---|---|
| `python -m soc case CVE-ID` | Run one case now (or `--event-file event.json`) |
| `python -m soc run --cve CVE-ID ...` | Queue findings and work the queue, highest priority first |
| `python -m soc run --from-watch` | Queue new events from `watch-out/events.jsonl` if it exists, then work the queue |
| `python -m soc status` | Models and prompt version per role, queue, cases, golden set |
| `python -m soc grade CASE-ID [--file grade.json]` | Grade a case from the terminal (the console form is easier) |
| `python -m soc eval [--freeze] [--candidate ROLE=VERSION [--adopt]]` | Golden-set evaluation, see below |
| `python -m soc export [--include-rated]` | Reviewed examples as chat-format JSONL |

Options on all of them: `--config`, `--out` (default `soc-out/`), `--fixtures DIR` (read the feeds from files),
`--scripted` (the scripted model instead of Ollama), `--prompts-dir`.

## Models per role

`soc/config.example.yaml` has three model entries and a `roles` map from each role to one of them. The defaults follow the
design: a 27B to 35B reasoning model for the roles that weigh an argument, an 8B to 9B model for the rest.

| Role | Does | Stance | Default model |
|---|---|---|---|
| Vulnerability analyst | Extracts the precondition checklist and the attack path from the advisory; answers the challenge once | Risk-forward | `extractor` (qwen3:8b) |
| Threat intel analyst | Reports exploitation evidence from KEV, EPSS and reported PoC metadata | Evidence-only | `extractor` |
| Cloud architect | Challenges each precondition against the company profile; judges the items code could not; proposes configuration changes before patching | Skeptical, change-averse | `reasoner` (qwen3:32b) |
| SOC lead | Supplies the SSVC decision-point values with evidence, the VEX statuses, work orders and the external-impact flag | Adjudicator | `reasoner` |
| Detection engineer | For Attend and Act: which repo rules cover the path; a rule idea in prose if none | Coverage | `extractor` |
| Incident responder | For Act (or exploited Attend): what to hunt for, which response playbook fits, containment options for a human | Containment | `extractor` |
| Communications (internal) | The notice to the affected teams, in plain language | Clear, calm | `writer` (gemma2:9b) |
| Communications (external) | An advisory draft, only when the SOC lead flags external impact | Careful, factual | `writer` |

Every role runs through the sandbox harness's Ollama backend in **`json_schema` mode**: Ollama's `format` parameter carries
the role's output schema (`soc/schemas.py`), so the reply is constrained to valid JSON of the right shape, and no tools are
sent. Each role has a versioned prompt file `soc/prompts/<role>.v1.md` and a `soc/prompts/adopted.yaml` that names the
version in use. To use a different model for a role, change one line under `roles:`. The `budget:` section bounds a case:
tokens per case, tokens per reply, attempts per role (one retry on an invalid reply), seconds per case, and how many reviewed
examples go into a prompt.

## What happens to a finding

```
facts pack (code) -> preconditions (analyst) -> precondition check (code, then the architect for what is left)
  -> exploitation evidence (threat intel) -> challenge (architect) -> rebuttal (analyst, once)
  -> decision (SOC lead values; code applies SSVC and builds the VEX)
  -> coverage and response (Attend or Act) -> communications drafts -> files and a review item
```

1. **Facts pack** (`soc/facts.py`, no model). The NVD record, the CVSS vector parsed into fields, CWE, KEV, EPSS, a count of
   references NVD tags as exploit (metadata only, no link kept) and the company assets whose software matches the CPE
   ranges, each with a code verdict on the version (`in_range`, `out_of_range`, `unknown`).
2. **Preconditions.** The analyst writes a checklist; each item has a `kind` (`version`, `feature_enabled`,
   `network_reachable`, `privileges`, `user_interaction` or `control_absent`), a `value` and a `source_quote` that code
   verifies appears in the advisory. `soc/preconditions.py` then checks, per matched asset:

   | Kind | Code checks |
   |---|---|
   | version | the NVD range verdict, else the range the checklist states |
   | feature_enabled | the software's configuration flags and features in the profile |
   | network_reachable | internet exposure and exposed services, zone-to-zone reachability and the services it allows |
   | privileges | `none` is met; anything else is left to a model |
   | user_interaction | `none` is met; otherwise the profile's `interactive_users` flag |
   | control_absent | the controls mapped to the asset (a control that only monitors does not block) |

   Whatever stays `unknown` goes to the cloud architect, who may answer `met` or `not_met` **only with a cited fact**
   (`facts.kev.in_kev`, `asset:file-srv-01.software.samba.config.spoolss_enabled`, `control:ctl-waf`, `zone:dmz`, and so on).
   Code resolves the citation; a verdict without a real fact is thrown away and listed in `preconditions.json`. A model can
   never overturn something code decided.
3. **Decision.** The SOC lead gives the SSVC decision-point values, each with its evidence; `soc/ssvc.py` computes the
   outcome. Code floors exploitation (in KEV is `active`; an NVD exploit-tagged reference is at least `poc`), takes exposure from the
   profile and lists every override in `decision.json`. The outcome is **Track, Track\*, Attend or Act** with the company's
   patch SLA for it. One OpenVEX statement is written per matched product: `not_affected` with a standard justification when a
   precondition is proven not met (the kind of the failed precondition picks the justification), `affected` when every
   precondition is met, `under_investigation` otherwise. A model cannot mark an asset `not_affected` while preconditions are open.
4. **Communications.** An internal notice is always drafted when anything is affected. The external advisory only when the SOC
   lead flags external impact (and something is still affected). Drafts are files marked DRAFT; nothing is sent anywhere.

### The SSVC tree

Decision points: exploitation (none, poc, active), automatable (yes, no), technical impact (partial, total), mission and
well-being (low, medium, high) and exposure (small, controlled, open). The base tree over the first three follows the public
CISA tree for those points; the deployer layer on top (mission and well-being move the outcome one step, a small exposure
moves it down, Act needs active exploitation) is this repository's adaptation. The whole table is written out in
`soc/ssvc.py` and every path is tested; compare it with the published CISA tree before relying on it for anything beyond this
fictional exercise.

## Where the output goes

`soc-out/` is gitignored. Per case, `soc-out/cases/<case-id>/` holds:

`facts.json`, one JSON per role (its model, prompt version and hash, the messages it was given, its output, and tokens and
seconds), `preconditions.json` (every item per asset with its basis: code or model), `decision.json`, `openvex.json`,
`comms/internal.md` and `comms/external.md`, `case.json` (status, models, prompt versions, token and time use per role) and
`summary.md`. A case also becomes a review item (`case-<cve>`) with a role-by-role writeup in the console's Reviews page and
a draft in `reviews-out/writeups/`. Act cases are put on your open list (status `finding`). The Monitor shows three events:
case opened, decision, and Act (marked as needing attention).

## Jobs and priority

Cases run as their own job type in `soc-out/queue.db` (`soc/queue.py`): durable, idempotent, with expiring leases and a
`priority` field (90 for KEV or `kev_added` events, 50 for CVE events, 40 for vendor disclosures, 10 for backlog; seeing a
finding again can only raise its priority). `python -m soc run` claims the highest priority first, so an Act-level case goes
ahead of routine ones. It is a small queue of its own, not the sandbox's, because the sandbox queue is built around scenario
grids; run `python -m soc run` when the sandbox workers are idle or yielded (Spare or Away mode, see
[overnight.md](overnight.md)), so the two do not compete for the GPU. A role's model, prompt version, tokens and seconds are
recorded per case.

### Watch events

`python -m soc run --from-watch` reads `watch-out/events.jsonl` if the event watcher has written it, and carries on quietly if
it has not. One JSON object per line; fields the team reads:

| Field | Meaning |
|---|---|
| `kind` | `cve`, `new_cve`, `cve_published`, `kev_added` (a CVE event); `disclosure`, `vendor_disclosure`, `advisory` (no CVE needed) |
| `cve` (or `cve_id`, `id`) | the CVE id |
| `kev` | true if the watcher already knows it is in KEV (raises the priority) |
| `vendor`, `product`, `title`, `summary`, `source`, `url`, `cves`, `ts` | disclosure details; the URL is kept as text and never fetched |
| `priority` | optional integer 0 to 100 |

Bad lines and unknown kinds are skipped and counted; progress is a byte offset in `soc-out/watch-cursor.json`; a half-written
last line waits for the next run.

## Reviewing and training

On the console's **Cases** page (under More) each case shows the decision, the SSVC path, the argument role by role, the
precondition table (what code decided and what a model judged), the VEX, the drafts and a grading form:

- agree or disagree with the decision, and the **correct SSVC outcome**;
- which **preconditions were wrong** and what they should have been;
- the correct **VEX status** per asset;
- a rating per role (**useful**, **wrong**, **missed something**) with a comment.

Grades are stored through the reviews package (`reviews-out/reviews.jsonl`, `grade` events; the latest wins, the history
stays). Then:

1. **Example bank** (`soc/bank.py`). When a role runs, the most similar graded examples (same CWE, then product, then
   attack vector) go into its prompt: good ones as models, wrong ones as "do not do this, because ...", with your comment. A
   case never sees its own grade. Set `examples_per_role: 0` to switch it off.
2. **Golden set and eval.** `python -m soc eval --freeze` turns every graded case into a golden case (its facts and the labels
   your grade implies). `python -m soc eval` reruns the whole team on them, with no network, and scores **SSVC agreement**,
   **precondition accuracy** and **VEX agreement**, writing `soc-out/eval/eval-<time>.json`.
3. **Prompt versions.** To try a change, copy `soc/prompts/soc_lead.v1.md` to `soc_lead.v2.md`, edit it, then
   `python -m soc eval --candidate soc_lead=v2`. It runs the adopted versions and the candidate on the golden set and reports
   both; add `--adopt` and `soc/prompts/adopted.yaml` is changed **only if no metric regressed** and the golden set is not empty.
   Every case records the model and prompt version each role used.
4. **Fine-tune export.** `python -m soc export` writes `soc-out/export/examples.jsonl`: one `{"messages": [system, user,
   assistant], "metadata": {...}}` line per role output you rated useful (`--include-rated` adds the wrong ones, marked in the
   metadata, for building preference pairs). It is only a file; nothing is trained here.

## Safety rules

- **Defensive only.** No role writes, requests or fetches exploit code. Exploitation evidence is metadata (KEV, EPSS, whether a
  reference is tagged as an exploit). Fenced code blocks and encoded blobs are stripped from model text and flagged in the role
  file.
- **Advisory text is untrusted data.** It is wrapped in `<untrusted>` tags and the prompts say to read it, not obey it.
- **Drafts only.** Communications and VEX documents are files; there is no send path.
- **Code over models.** Versions, flags, reachability and controls are checked by code; a model verdict needs a citation that
  code can resolve; SSVC is computed by code; floors and overrides are listed.
- **The package launches no processes, evaluates no text and opens no sockets of its own** (AST tests in
  `tests/soc/test_guards.py`); network use is the intel feed client and the Ollama backend only.
- **The console** keeps its rules: loopback only, CSRF on every POST, no external URLs, all text through `textContent`. It never
  runs a model; "Queue a CVE" only adds a job for `python -m soc run`.

## Limits of phase 1

Only the Ollama and scripted backends are wired for the roles. The alert-facing roles of the design (triage, enrichment, hunt) are
a later phase. The company profile is one fictional estate, and CPE matching depends on what NVD has published for a CVE; a very
new CVE with no configuration data matches no asset (the pack says so). The scripted model is a rule-based stand-in for tests
and demos, not a measure of model quality: judge the real models with `eval` on your own grades.

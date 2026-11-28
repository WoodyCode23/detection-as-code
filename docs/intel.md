# Stack intel: what is exploitable, what to fix first, which vendors disclosed

`intel/` answers three questions from authoritative, structured sources only:

1. What in my stack is exploitable right now?
2. What should I fix first, and why?
3. Which of my vendors (current, new, watched, past) just had a public security disclosure?

It is a companion to the detection rules: the weekly output is shaped to load into
Sentinel watchlists, so detections and alerts can use asset criticality, exposed
vulnerable software, and the vendor register.

```bash
python -m intel check                 # validate the stack and vendor files
python -m intel run                   # pull feeds, triage, write intel-out/
python -m intel map inventory.json    # merge collector output into a stack file
```

With no real files present, everything runs against the committed examples
(a fictional home lab) and prints which file it used.

## What is deliberately not here

No news feeds, no blog RSS, no keyword search of articles. A keyword match on a
headline produces false alarms (a vendor named in passing) and misses (a vendor
not named in the headline). Every source below is structured data published by a
government body or an established vulnerability database. Vendor matching compares
the **organisation field** of a record to the vendor's name and aliases, as exact
normalised names. It never searches the free text of a notice.

## Sources and why each is authoritative

| Source | What it is | Why trust it | Used for |
|---|---|---|---|
| [CISA KEV](https://www.cisa.gov/known-exploited-vulnerabilities-catalog) | Catalog of CVEs with evidence of active exploitation | US government, added only on evidence, drives binding federal deadlines | The dominant triage signal, plus the ransomware-use flag |
| [NVD CVE API 2.0](https://nvd.nist.gov/developers/vulnerabilities) | NIST's CVE database with CVSS and affected-CPE data | The canonical CVE enrichment source; NVD does the version-range matching | CVEs for a product at an exact version (`cpeName`), 24-month volume for watched vendors (`virtualMatchString`) |
| [NVD CPE API 2.0](https://nvd.nist.gov/developers/products) | The official product dictionary | Same | `intel map` CPE proposals |
| [FIRST EPSS](https://www.first.org/epss/) | Probability a CVE is exploited in the next 30 days | Published by FIRST, the incident-response standards body, from a public model | Likelihood where KEV is silent |
| [OSV.dev](https://osv.dev) | Vulnerabilities by ecosystem, package and version | Aggregates the GitHub Advisory Database, PyPA, RustSec and others | npm and PyPI packages: MCP servers and agent tooling, which CPE handles poorly |
| [CISA CSAF](https://github.com/cisagov/CSAF) | CISA's advisories as OASIS CSAF JSON (ICS and IT/VEX) | CISA is the publisher; vendor and product are explicit fields in the product tree | Advisories whose `vendor` branch matches a vendor you track |
| [SEC EDGAR 8-K Item 1.05](https://www.sec.gov/search-filings) | Material cybersecurity incident reports by US public companies | Legally required filings; `items` is a structured field | **Federal** disclosures |
| State attorney-general datasets | Breach notifications published as open data | State government records | **State** disclosures |
| Config-driven Socrata/CKAN | Any city, county or state dataset you add in `intel/sources.yaml` | Whatever authority publishes it | **Local** disclosures |

### Disclosure sources in detail

- **Federal, SEC.** Queries the EDGAR full-text search JSON API for Form 8-K and
  8-K/A and keeps only filings whose structured `items` list contains `1.05`. The
  phrase in the query only narrows the candidates; the filter is the field. SEC's
  fair-access policy requires a descriptive User-Agent that identifies you, so the
  source reads `SEC_USER_AGENT` from the environment (for example
  `export SEC_USER_AGENT="Your Name you@example.org"`) and is skipped, with a clear
  message in the report, if it is not set. No address is ever stored in the repo.
  Limitation: a filing reported under a different item (for example 8.01 voluntary
  disclosure) is not Item 1.05 and is not matched.
- **Federal, HHS OCR.** The breach portal has no stable machine-readable export (the
  CSV is a session-bound JSF button), so `intel/disclosures/hhs.py` is a documented
  stub rather than a scraper. Implement `fetch()` if HHS publishes an API.
- **State.** Two datasets, both verified to exist and return JSON when this was written:
  Washington Attorney General (`data.wa.gov`, dataset `sb4j-ca4h`) and Delaware
  Department of Justice (`data.delaware.gov`, dataset `dir6-wx8v`). Their URLs and
  column mappings are in `intel/sources.yaml`. Many states publish breach lists only
  as web pages or PDFs; those are intentionally not scraped.
- **Local.** One generic adapter handles Socrata and CKAN. Add a source to
  `intel/sources.yaml` with `domain`, `dataset`, and the column names for the
  organisation, date, description and link, and it is picked up. A disabled template
  is included; no suitable local cyber-incident dataset was found to ship enabled
  (the Socrata catalogue returns only breach lists at state level and physical
  security data at city level).

## Stack and vendor files

`intel/stack/stack.example.yaml` and `intel/stack/vendors.example.yaml` are committed
examples. Copy them to `stack.yaml` and `vendors.yaml` in the same folder for the real thing.

**Assets** have a `name`, `kind`, `os`, `exposure` (`internet`, `lan`, `isolated`),
`criticality` (1 to 5) and a `software` list. Each software entry is a
vendor/product/version plus either a `cpe` (checked against NVD) or an
`ecosystem` + `package` (checked against OSV). Software with neither is matched to
KEV by vendor and product name only, and reported as "version not verified".

**Vendors** have a `name`, `aliases`, a lifecycle `status`, `since`/`until` dates,
`products` (optionally with a `cpe`), `data_shared`, `criticality` and `notes`.

### Vendor lifecycle

| Status | Treatment |
|---|---|
| `new`, `current` | CVE triage for their software, plus disclosure monitoring. `new` adds a small score bump |
| `watched` | A pre-adoption scorecard (KEV entries in total and in the last 24 months, ransomware use, CVE volume over 24 months per product with a `cpe`, recent KEV titles, matched disclosures) and disclosure monitoring. Their software is not triaged |
| `past` | Disclosure monitoring only, until `until` plus `--past-months` (default 24), because they may still hold your data. After that, nothing |

The scorecard `signal` is a stated heuristic: `high` for 5 or more KEV additions in
24 months, any known ransomware use, or any matched disclosure; `medium` for any KEV
addition or 100 or more CVEs in 24 months; otherwise `low`.

### Matching names

Names are normalised (lowercase, ASCII, parentheticals and legal suffixes such as
Inc, LLC, Corp, Ltd removed) and compared for **equality**. `Oracle` matches
`Oracle Corporation` but not `Oracle Credit Union`. "Group" is not stripped, so
`Vanguard Group` and `Vanguard` differ unless you list one as an alias. A missed
disclosure usually means a missing alias; check the organisation name in the
source and add it. The report shows the name each record was filed under.

## Triage scoring

Each (asset, CVE) pair gets a score with a named reason for every point
(maximum 140):

| Signal | Points |
|---|---|
| In CISA KEV | +50 |
| KEV known ransomware campaign use | +10 |
| EPSS probability | 0 to 30, `30 * min(1, p / 0.5)` |
| CVSS base score | 0 to 20, `2 * score` (OSV advisories use the vector when it is CVSS v3, else an estimate from the severity label, marked `~`) |
| Asset exposure | internet +15, lan +5, isolated 0 |
| Asset criticality 1 to 5 | `3 * (c - 1)`, so 0 to 12 |
| Vendor status `new` | +3 |

Priority: **P1** at 80 or more, or in KEV on an internet-facing asset; **P2** at 55 or
more, or in KEV anywhere; **P3** at 30 or more; **P4** below. KEV is always P2 or
higher by construction. These weights are constants at the top of `intel/triage.py`.

Known limits: a Windows OS entry matches NVD by release (for example 23H2), not by
cumulative update, so an OS CPE reports every CVE ever fixed in that release. Treat
OS findings as a patch-level reminder, and prune by hand if you keep the OS patched.

## Mapping a real stack automatically

Run a collector on each machine, then merge the JSON.

**Windows** (read-only: Uninstall registry keys for both hives, `WOW6432Node` and the
current user, plus the OS build):

```powershell
powershell -NoProfile -File intel\collectors\windows_inventory.ps1 -OutFile intel\stack\inventory\lab-win11.json
```

**Linux** (read-only: `/etc/os-release`, then `dpkg-query` or `rpm`):

```bash
sh intel/collectors/linux_inventory.sh > intel/stack/inventory/lab-web01.json
```

**Merge:**

```bash
python -m intel map intel/stack/inventory/*.json
```

`map` normalises publisher and product names with `intel/aliases.yaml` (edit it: add
your own vendor spellings and product rules), turns Windows builds and Ubuntu/Debian
releases into OS CPEs, and proposes CPE 2.3 strings. Alias-table hits are trusted. For
the rest it asks the NVD CPE dictionary (`cpeMatchString`, then `keywordSearch`), caches
answers on disk, honours the NVD rate limit, and stops after `--lookup-limit` calls
(default 25) so a laptop with hundreds of programs does not hang. Set `NVD_API_KEY`
(free from NVD) to go about ten times faster. Anything unmatched stays in the file with
a `review:` note rather than being guessed or dropped. On Linux, packages the alias
table does not know are left out unless you pass `--include-unmatched` (a server has
hundreds of libraries). Re-running replaces earlier inventory entries but keeps entries
you added by hand and each asset's `exposure` and `criticality`. `map` writes
`intel/stack/stack.yaml` by default and refuses to write into an example file; comments
in the YAML are not preserved. Set exposure and criticality by hand afterwards.

## Keeping the real stack private

A real software list plus its vulnerability report is a map of your attack surface. This
repo is public, so these are git-ignored and a unit test fails if that ever changes:

```
intel/stack/stack.yaml
intel/stack/vendors.yaml
intel/stack/inventory/
intel-out/
```

Only `*.example.yaml` is committed. The CLI defaults to the real file if it exists, else
the example, and prints which. The weekly CI run passes the example files explicitly, so
it can never pick up a real stack. To also guard against stray names, the existing
`DAC_DENYLIST` hygiene check (see the README) applies to the whole repo.

## Outputs and Sentinel

`python -m intel run` writes to `intel-out/` (git-ignored):

| File | Contents |
|---|---|
| `report.md` | Fix-first table, vendor lifecycle, scorecards, disclosures, advisories, source status, notes |
| `report.json` | Everything, including the score breakdown for each finding |
| `VulnerableAssets.csv` | One row per finding. `SearchKey` is the lowercase asset name, so it joins to a host name column |
| `VendorWatch.csv` | One row per vendor name or alias (`SearchKey` is the normalised spelling), with status, monitoring window, criticality and recent disclosures |
| `Disclosures.csv` | One row per matched disclosure (`SearchKey` is a stable id) |

Load a CSV as a watchlist in Sentinel: Configuration, Watchlist, Add new, upload the CSV,
and set **SearchKey** as the search key column (the alias, for example `VulnerableAssets`,
is what queries use). Then in KQL:

```kusto
let vuln = _GetWatchlist('VulnerableAssets') | where Priority in ('P1','P2');
SecurityEvent
| extend Asset = tolower(Computer)
| join kind=inner vuln on $left.Asset == $right.SearchKey
```

Several rows can share a `SearchKey` (one asset, many CVEs), which gives one joined row per
finding. Cells are sanitised against spreadsheet formula injection, and text from feeds is
escaped in the Markdown report, because it is untrusted input.

## Running it

```bash
export SEC_USER_AGENT="Your Name you@example.org"   # federal disclosures
export NVD_API_KEY=...                              # optional, faster
python -m intel run --sources kev,nvd,epss,osv      # a subset, if you want
python -m intel run --no-volume                     # skip the slow 24-month CVE counts
```

A cold run on the example stack takes about three minutes without an NVD key; responses
are cached under `intel-out/cache/` (6 to 24 hours depending on the feed). A feed that
fails shows up as an `error` row in the report's Sources table and the run continues.

CI (`.github/workflows/intel.yml`) runs the unit tests on every push and pull request that
touches `intel/`, and a weekly job runs `python -m intel run` on the example stack and
uploads `intel-out` as an artifact. Optional repository secrets `SEC_USER_AGENT` and
`NVD_API_KEY` improve that run.

## Trust model for feed data

Feed responses are untrusted. Every adapter parses defensively (wrong types are skipped,
numbers are range-checked, text is length-capped), downloads are size-capped, only
HTTPS is allowed, YAML is loaded with `safe_load`, nothing from a feed is evaluated or
used to build a path or command, and config values that reach a query string (dataset
and column names) are validated against strict patterns.

## Tests

`python -m pytest tests/intel -q` needs no network. Parsers are tested against trimmed
responses captured from the real endpoints in `tests/fixtures/intel/` (US government and
open-data records, public domain or open data). The tests cover parsing, name
normalisation, CPE and vendor matching, scoring, the lifecycle rules, the CSV and
Markdown output, the mapper, and that the gitignore protects real stack files.

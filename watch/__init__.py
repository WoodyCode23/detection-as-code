"""Event watcher: notice important CVEs, vendor disclosures and new AI models, and fire the right triage and tests.

Detectors (watch/detectors/) fetch public data and diff it against watch-out/state.json, so only new things become
events. Actions (watch/actions/) run per policy (watch/config.example.yaml): triage, ci, models, notify.
Everything fetched is untrusted data. See docs/watch.md.
"""

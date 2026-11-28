"""Rebuild schemas/vocab/*.json from the official MITRE data. Needs network access.

    python scripts/refresh_vocab.py            # both files
    python scripts/refresh_vocab.py attack
    python scripts/refresh_vocab.py atlas --atlas-release 2026.11

The parsing lives in dac/vocab.py (build_attack_vocab, build_atlas_vocab) and is unit tested on fixtures.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from datetime import date
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dac import vocab  # noqa: E402

ATTACK_URL = "https://raw.githubusercontent.com/mitre-attack/attack-stix-data/master/enterprise-attack/enterprise-attack.json"
ATLAS_URL = "https://raw.githubusercontent.com/mitre-atlas/atlas-data/main/dist/v6/ATLAS-{release}.yaml"


def fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as resp:  # noqa: S310 (fixed https URLs above)
        return resp.read()


def write(name: str, doc: dict) -> None:
    out = vocab.VOCAB_DIR / name
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes((json.dumps(doc, indent=1, ensure_ascii=False) + "\n").encode("utf-8"))
    print(f"wrote {out}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("which", nargs="?", choices=["attack", "atlas", "all"], default="all")
    ap.add_argument("--atlas-release", default="2026.11")
    args = ap.parse_args()
    today = date.today().isoformat()
    if args.which in ("attack", "all"):
        bundle = json.loads(fetch(ATTACK_URL))
        write("attack.json", vocab.build_attack_vocab(bundle, ATTACK_URL, today))
    if args.which in ("atlas", "all"):
        url = ATLAS_URL.format(release=args.atlas_release)
        raw = yaml.safe_load(fetch(url).decode("utf-8"))
        write("atlas.json", vocab.build_atlas_vocab(raw, url, today))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

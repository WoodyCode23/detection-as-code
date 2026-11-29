"""New model tags, or a changed digest for a tag, in the Ollama library, for the families named in config.

ENDPOINTS (read this before trusting it). Ollama's registry speaks the OCI distribution protocol; `ollama pull` itself reads
manifests from  GET https://registry.ollama.ai/v2/library/<name>/manifests/<tag>.  Listing tags uses the standard OCI call
GET https://registry.ollama.ai/v2/library/<name>/tags/list  (JSON {"name": ..., "tags": [...]}), but Ollama does not document
that call, and this module was written in an environment with no route to the registry, so its shape could not be verified.
That is why there is a documented alternative: tag_source "html" reads the library's own tags page
(https://ollama.com/library/<name>/tags) and collects the `/library/<name>:<tag>` links. tag_source "auto" tries the registry
first and falls back to the page. Both are parsed defensively and validated, and either one failing is reported, never fatal.
The manifest call is the one `ollama pull` depends on, so digests (the SHA-256 of the manifest bytes) and sizes (the sum of
the layer sizes) come from there. Verify on your machine with:  python -m watch once --only models --dry-run

A family seen for the first time is only recorded (no events). Digests are checked for new tags and for `track` tags plus
every tag the committed lineup (sandbox/model-lineup.yaml) names for that family."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import yaml
from intel.http import FetchError

from ..config import FAMILY_RE, TAG_RE
from ..events import Event, clean
from . import Context

NAME = "models"
REGISTRY = "https://registry.ollama.ai/v2/library"
PAGE = "https://ollama.com/library"
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
MAX_TAGS = 500
MAX_NEW_MANIFESTS = 10
MAX_TRACK = 30
MAX_MANIFEST_BYTES = 1024 * 1024
MANIFEST_ACCEPT = "application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.manifest.v1+json"


def parse_tags_list(data: object) -> list[str]:
    tags = data.get("tags") if isinstance(data, dict) else None
    return sorted({t for t in (tags if isinstance(tags, list) else []) if isinstance(t, str) and TAG_RE.match(t)})[:MAX_TAGS]


def parse_tags_page(html: object, family: str) -> list[str]:
    if not isinstance(html, str) or not FAMILY_RE.match(family):
        return []
    found = re.findall(r"/library/" + re.escape(family) + r":([A-Za-z0-9][A-Za-z0-9._-]{0,63})(?![A-Za-z0-9._-])", html)
    return sorted(set(found))[:MAX_TAGS]


def parse_manifest(text: object) -> tuple[str, float] | None:
    """(digest, size in GB) from the raw manifest body. The digest is the SHA-256 of exactly those bytes, as the registry defines it."""
    if not isinstance(text, str) or not text:
        return None
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    layers = doc.get("layers") if isinstance(doc, dict) else None
    size = 0
    for layer in layers if isinstance(layers, list) else []:
        n = layer.get("size") if isinstance(layer, dict) else None
        if isinstance(n, int) and not isinstance(n, bool) and 0 <= n < 10**13:
            size += n
    cfg = doc.get("config") if isinstance(doc, dict) else None
    if isinstance(cfg, dict) and isinstance(cfg.get("size"), int) and 0 <= cfg["size"] < 10**9:
        size += cfg["size"]
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(), round(size / 1e9, 2)


def fetch_tags(client, family: str, source: str) -> list[str]:
    if not FAMILY_RE.match(family):
        raise FetchError("bad model family name")
    err = None
    if source in ("auto", "registry"):
        try:
            tags = parse_tags_list(client.get_json(f"{REGISTRY}/{family}/tags/list", max_bytes=MAX_MANIFEST_BYTES, retries=1))
            if tags:
                return tags
            err = FetchError("registry tags/list returned no tags")
        except FetchError as exc:
            err = exc
        if source == "registry":
            raise err
    try:
        tags = parse_tags_page(client.get_text(f"{PAGE}/{family}/tags", max_bytes=2 * 1024 * 1024, retries=1), family)
    except FetchError as exc:
        raise FetchError(f"no tag source worked for {family}: registry: {err}; page: {exc}") from exc
    if not tags:
        raise FetchError(f"no tags found for {family} (registry: {err})")
    return tags


def fetch_manifest(client, family: str, tag: str) -> tuple[str, float] | None:
    if not (FAMILY_RE.match(family) and TAG_RE.match(tag)):
        return None
    text = client.get_text(f"{REGISTRY}/{family}/manifests/{tag}", headers={"Accept": MANIFEST_ACCEPT}, max_bytes=MAX_MANIFEST_BYTES, retries=1)
    return parse_manifest(text)


def lineup_tags(family: str, lineup_path: Path | None) -> list[str]:
    """Tags the committed lineup names for this family (`family:tag`), so a changed digest of a model you use is noticed."""
    try:
        doc = yaml.safe_load(Path(lineup_path).read_text(encoding="utf-8")) if lineup_path else {}
    except (OSError, yaml.YAMLError):
        return []
    out = []
    for m in (doc or {}).get("models", []) if isinstance(doc, dict) else []:
        tag = m.get("tag") if isinstance(m, dict) else None
        if isinstance(tag, str) and ":" in tag and tag.split(":", 1)[0] == family and TAG_RE.match(tag.split(":", 1)[1]):
            out.append(tag.split(":", 1)[1])
    return out


def diff(family: str, tags: list[str], manifests: dict, st: dict) -> list[Event]:
    """tags: current tag names. manifests: tag -> (digest, size_gb) for the tags that were looked up. st: this family's state."""
    known: dict = st.setdefault("tags", {})
    first = not st.get("initialized")
    events: list[Event] = []
    for tag in tags:
        m = manifests.get(tag)
        digest = m[0] if m and DIGEST_RE.match(m[0]) else ""
        if tag not in known:
            known[tag] = digest
            if not first:
                events.append(Event("model_new", f"{family}:{tag}", "info", f"New model tag {family}:{tag}" + (f" ({m[1]} GB)" if m else ""), (), "",
                                    {"family": family, "tag": tag, "digest": digest, "size_gb": m[1] if m else None}))
        elif digest and known[tag] and digest != known[tag]:
            events.append(Event("model_updated", f"{family}:{tag}@{digest[7:19]}", "info", f"Model {family}:{tag} was updated (new digest {digest[7:19]})", (), "",
                                {"family": family, "tag": tag, "digest": digest, "old_digest": known[tag], "size_gb": m[1] if m else None}))
            known[tag] = digest
        elif digest and not known[tag]:
            known[tag] = digest
    if first:
        st["initialized"] = True
    return events


def detect(ctx: Context) -> list[Event]:
    mc = ctx.cfg["models"]
    events: list[Event] = []
    errors: list[str] = []
    lineup = getattr(ctx, "lineup_path", None)
    for fam in mc["families"]:
        name = fam["name"]
        st = ctx.state.detector(NAME).setdefault(name, {})
        try:
            tags = fetch_tags(ctx.client, name, mc["tag_source"])
            known = st.get("tags", {})
            new = [t for t in tags if t not in known]
            watch = [t for t in tags if t in set(fam["track"]) | set(lineup_tags(name, lineup))][:MAX_TRACK]
            want = list(dict.fromkeys(new[:MAX_NEW_MANIFESTS] + watch))
            manifests = {}
            for t in want:
                try:
                    m = fetch_manifest(ctx.client, name, t)
                except FetchError:
                    m = None
                if m:
                    manifests[t] = m
            events.extend(diff(name, tags, manifests, st))
        except FetchError as exc:
            errors.append(f"{name}: {exc}")
    if errors and not events and len(errors) == len(mc["families"]):
        raise FetchError("; ".join(errors)[:400])
    return events

"""Validate every JSON file in the Power BI project against the schema it declares.

Each PBIR / PBIP file names its JSON schema in "$schema" (published by Microsoft at
developer.microsoft.com/json-schemas/fabric/...). This script downloads those schemas and
everything they reference (cached in .schema_cache/), then validates each file, so a broken
report definition is caught before Power BI Desktop tries to open it.

Power BI Desktop sometimes saves files with a schema version newer than Microsoft has published
yet. Those files are reported as "skipped" rather than failed: there is nothing to check them
against.

Usage:  python scripts/validate_report.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.parse import urljoin, urldefrag

import requests
from jsonschema import Draft7Validator, Draft202012Validator, validators
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT7

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / ".schema_cache"


class SchemaNotPublished(Exception):
    pass


def fetch(url: str) -> dict:
    CACHE.mkdir(exist_ok=True)
    local = CACHE / (url.split("json-schemas/")[-1].replace("/", "_"))
    if local.exists():
        return json.loads(local.read_text(encoding="utf-8"))
    r = requests.get(url, timeout=30)
    if r.status_code == 404:
        raise SchemaNotPublished(url)
    r.raise_for_status()
    local.write_text(r.text, encoding="utf-8")
    return r.json()


def collect(url: str, store: dict) -> None:
    """Download a schema and, recursively, every schema it $refs."""
    url = urldefrag(url)[0]
    if url in store:
        return
    schema = fetch(url)
    store[url] = schema

    def walk(node):
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and not ref.startswith("#"):
                collect(urljoin(url, ref), store)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(schema)


def main() -> int:
    suffixes = {".json", ".pbir", ".pbism", ".pbip", ".platform"}
    files = [p for p in ROOT.glob("FleetHealth*") if p.is_file()] +             [p for d in ROOT.glob("FleetHealth.*") if d.is_dir() for p in d.rglob("*")
             if p.suffix in suffixes or p.name == ".platform"]
    store: dict[str, dict] = {}
    failures = checked = 0
    skipped: dict[str, int] = {}
    for path in sorted(files):
        doc = json.loads(path.read_text(encoding="utf-8"))
        url = doc.get("$schema") if isinstance(doc, dict) else None
        if not url:
            continue
        try:
            collect(url, store)
        except SchemaNotPublished:
            skipped[url] = skipped.get(url, 0) + 1
            continue
        registry = Registry().with_resources(
            (u, Resource.from_contents(s, default_specification=DRAFT7)) for u, s in store.items())
        cls = validators.validator_for(store[url], default=Draft7Validator)
        errors = sorted(cls(store[url], registry=registry).iter_errors(doc), key=lambda e: list(e.path))
        checked += 1
        rel = path.relative_to(ROOT)
        if errors:
            failures += 1
            print(f"FAIL {rel}")
            for e in errors[:5]:
                print(f"     at /{'/'.join(map(str, e.absolute_path))}: {e.message[:300]}")
        else:
            print(f"ok   {rel}")
    print(f"\n{checked - failures}/{checked} files valid")
    for url, n in skipped.items():
        print(f"skipped {n} file(s): schema not published yet: {url.split('json-schemas/')[-1]}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

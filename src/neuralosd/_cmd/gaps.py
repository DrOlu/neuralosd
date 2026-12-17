"""`neuralosd gaps` — mine gated/fuzzy questions from an ask audit log.

v3.11.24: the miner is reason-aware and evidence-carrying. It classifies each
row (missing read capability vs write policy vs routing vs argument grammar
vs data), clusters paraphrases with the router's trigram signal, ranks by
recency-weighted cost, and emits stable proposal IDs. It never edits a menu.

`neuralosd extend` consumes this report to apply approved triggers, build
approved read capabilities, and replay the original questions to prove closure.
"""
import json
import os
import sys

from ..gaps import (KIND_WRITE, load_audit, merge_history, mine, parse_time)
from ..loop import export_fingerprints, ingest_fingerprints


def _menu(a):
    path = getattr(a, "menu", "") or ""
    if not path or not os.path.isfile(path):
        return [], None
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    menu = data.get("menu", data) if isinstance(data, dict) else data
    version = data.get("menu_version") if isinstance(data, dict) else None
    return [m for m in menu if isinstance(m, dict) and m.get("name")], version


def run(a):
    log_path = a.log
    if not os.path.isfile(log_path):
        raise SystemExit(f"error: no audit log: {log_path}")

    since = parse_time(getattr(a, "since", None))
    until = parse_time(getattr(a, "until", None))
    rows, audit_hash = load_audit(
        log_path, since=since, until=until,
        max_rows=getattr(a, "max_rows", None) or 250000)
    menu, menu_version = _menu(a)

    report = mine(
        rows, metas=menu, now=None,
        threshold=getattr(a, "threshold", None) or 0.5,
        semantic=not bool(getattr(a, "no_semantic", False)),
        redact=getattr(a, "redact", None) or "none",
        source=log_path, audit_sha256=audit_hash,
        menu_version=menu_version, since=since, until=until)

    # Never persist the raw audit rows inside the report: proposals carry
    # the (optionally redacted) questions; the ledger stays the source.
    for cluster in report["clusters"]:
        cluster.pop("records", None)

    # Mesh fingerprints: pattern hashes only, never questions.
    fingerprint_path = getattr(a, "export_fingerprints", None)
    ingest_path = getattr(a, "ingest_fingerprints", None)
    if ingest_path and os.path.isfile(ingest_path):
        with open(ingest_path, encoding="utf-8") as fh:
            peer_blob = json.load(fh)
        report["clusters"] = ingest_fingerprints(report["clusters"], peer_blob)

    if fingerprint_path:
        fp = export_fingerprints(report["clusters"])
        minimum = int(getattr(a, "min_fingerprint_count", None) or 1)
        if minimum > 1:
            fp["fingerprints"] = [f for f in fp["fingerprints"]
                                  if f.get("count", 0) >= minimum]
            fp["min_count"] = minimum
        with open(fingerprint_path, "w", encoding="utf-8") as fh:
            json.dump(fp, fh, indent=2)
            fh.write("\n")
        print(f"fingerprints -> {fingerprint_path}", file=sys.stderr)

    # Preserve approved/rejected decisions across re-mines (same stable IDs).
    prior = None
    if os.path.isfile(a.out):
        try:
            with open(a.out, encoding="utf-8") as fh:
                prior = json.load(fh)
        except ValueError:
            prior = None
    report["proposals"] = merge_history(report["proposals"], prior)

    with open(a.out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    print(json.dumps(report, indent=2, ensure_ascii=False))

    if report["summary"].get("actions"):
        print("\nnote: action-shaped gaps are write-policy proposals; "
              "`neuralosd extend --apply` will not build them without "
              "--allow-write.", file=sys.stderr)

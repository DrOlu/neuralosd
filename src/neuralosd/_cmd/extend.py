"""`neuralosd extend` — the review-gated gap-to-capability loop.

    neuralosd extend --instance-dir .                 # mine + proposals
    neuralosd extend --instance-dir . --apply gap_proposals.json
    neuralosd extend --instance-dir . --apply gap_proposals.json --build
    neuralosd extend --instance-dir . --verify gap_proposals.json

Mining never edits an instance. Applying is explicit, and only approved
proposals move. Trigger additions are applied to derived metrics; code probes
receive an edit suggestion. New probes are built only with `--build`, and
write probes require `--allow-write` plus a complete nsp/1 write declaration.
Verification replays the original questions through `dry_run`, so "closed"
means the router now answers them, not that a file changed.
"""
from __future__ import annotations

import json
import os
import sys
import time

from ..gaps import (KIND_ARGUMENT, KIND_DATA, KIND_GRAMMAR, KIND_READ,
                    KIND_ROUTING, KIND_TRIGGER, KIND_WRITE,
                    load_audit, merge_history, mine, parse_time)
from ..probe_format import has_errors, validate_instance


def build_capability(*args, **kwargs):
    """Indirection so tests can replace the expensive pi turn."""
    from ..pisources import build_capability as _build
    return _build(*args, **kwargs)


def _default_out(instance_dir):
    return os.path.join(instance_dir, "gap_proposals.json")


def _menu_path(instance_dir):
    path = os.path.join(instance_dir, "needle_menu.json")
    return path if os.path.isfile(path) else None


def _meta_view(meta):
    return {
        "name": meta.name,
        "description": meta.description,
        "triggers": list(meta.triggers or []),
        "args": getattr(meta, "args", {}) or {},
    }


def _meta_entries(inst):
    return [_meta_view(m) for m in inst.router.metas]


def _proposal_brief(proposal):
    questions = proposal.get("questions") or []
    sample = "; ".join(questions[:4])
    terms = " ".join(proposal.get("common_terms") or [])
    return (f"Add a capability that answers these refused questions: {sample}. "
            f"Shared terms: {terms or 'none'}. Keep the probe read-only, "
            "deterministic, return a small digest, and give it clear triggers.")


def _write_json(path, blob):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(blob, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def mine_to_file(instance_dir, audit=None, menu=None, out=None,
                 since=None, until=None, max_rows=250000, threshold=0.5,
                 semantic=True, redact="none", embed=None):
    from ._common import load_instance

    audit_path = audit or os.path.join(instance_dir, "ask_audit.jsonl")
    if not os.path.isfile(audit_path):
        raise SystemExit(f"error: no audit log: {audit_path}")
    since_ts = parse_time(since)
    until_ts = parse_time(until)
    rows, audit_hash = load_audit(audit_path, since=since_ts,
                                  until=until_ts, max_rows=max_rows)
    inst = load_instance(instance_dir)
    report = mine(rows, metas=_meta_entries(inst), threshold=threshold,
                  semantic=semantic, embed=embed, redact=redact,
                  source=audit_path, audit_sha256=audit_hash,
                  menu_version=inst.router.menu_version,
                  since=since_ts, until=until_ts)
    for cluster in report["clusters"]:
        cluster.pop("records", None)
    out = out or _default_out(instance_dir)
    prior = None
    if os.path.isfile(out):
        try:
            with open(out, encoding="utf-8") as fh:
                prior = json.load(fh)
        except ValueError:
            prior = None
    report["proposals"] = merge_history(report["proposals"], prior)
    # A ledger can contain questions that were fixed since they were logged.
    # Mark those before asking a human to approve a redundant proposal.
    for proposal in report["proposals"]:
        if proposal.get("kind") not in (KIND_READ, KIND_TRIGGER,
                                        KIND_ARGUMENT, KIND_ROUTING):
            continue
        questions = proposal.get("questions") or []
        answered = []
        for question in questions[:5]:
            try:
                decision = inst.router.dry_run(question)
            except Exception:                       # noqa: BLE001
                decision = {}
            answered.append(bool(decision.get("would_answer")))
        proposal["already_closed"] = bool(answered) and all(answered)
        if proposal["already_closed"] and proposal.get("status") == "new":
            proposal["status"] = "already_closed"
    _write_json(out, report)
    return report, out


def _load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _apply_trigger_proposals(instance_dir, proposals_path):
    from ..loop import apply_synonyms
    try:
        return apply_synonyms(instance_dir, proposals_path)
    except Exception as exc:                        # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}",
                "applied": 0, "suggested": 0}


def _build_one(inst, proposal, instance_dir, allow_write, model, provider,
               timeout):
    kind = proposal.get("kind")
    if kind == KIND_WRITE and not allow_write:
        proposal["status"] = "blocked_write_policy"
        proposal["suggestion"] = (
            "human decision required: an action-shaped gap needs an approved "
            "write capability with undo, risk_class, amount limits and a "
            "ticket policy")
        return None
    if kind not in (KIND_READ, KIND_WRITE):
        return None
    before = {m.name for m in inst.router.metas}
    report = build_capability(
        _proposal_brief(proposal), instance_dir=instance_dir,
        model=model, provider=provider, timeout=timeout)
    if not report.get("ok"):
        proposal["status"] = "build_failed"
        proposal["error"] = report.get("error")
        proposal["restored"] = report.get("restored")
        return report
    from ._common import load_instance
    after_inst = load_instance(instance_dir)
    added = [m.name for m in after_inst.router.metas if m.name not in before]
    proposal["built_probe"] = added[0] if added else None
    spec = after_inst.probe_spec()
    issues = validate_instance(spec)
    if has_errors(issues):
        proposal["status"] = "built_spec_invalid"
        proposal["spec_errors"] = [i for i in issues
                                   if i.get("level") == "error"]
        return report
    if kind == KIND_WRITE:
        new_meta = next((m for m in after_inst.router.metas
                         if m.name == (proposal.get("built_probe") or "")),
                        None)
        complete = bool(new_meta and getattr(new_meta, "write", False)
                        and getattr(new_meta, "undo", None)
                        and getattr(new_meta, "risk_class", None))
        if not complete:
            proposal["status"] = "built_policy_incomplete"
            proposal["suggestion"] = (
                "the built probe is not a complete write declaration: add "
                "write/undo/risk_class/max_amount/require_ticket before use")
            return report
    proposal["status"] = "built"
    return report


def apply_proposals(instance_dir, proposals_path, build=False,
                    allow_write=False, model=None, provider=None,
                    timeout=900):
    from ._common import load_instance

    blob = _load(proposals_path)
    proposals = blob.get("proposals", [])
    # Trigger additions are applied first, by the same approval-gated path
    # `neuralosd synonyms --apply` uses. Code probes receive suggestions.
    trigger_summary = _apply_trigger_proposals(instance_dir, proposals_path)
    blob = _load(proposals_path)                    # statuses/suggestions
    proposals = blob.get("proposals", [])
    inst = load_instance(instance_dir)
    summary = {"applied_triggers": trigger_summary.get("applied", 0),
               "suggested": trigger_summary.get("suggested", 0),
               "built": 0, "blocked": 0, "needs_build": 0,
               "skipped": 0}
    for proposal in proposals:
        if not proposal.get("approved"):
            continue
        if proposal.get("status") == "already_closed":
            summary["skipped"] += 1
            continue
        kind = proposal.get("kind")
        if kind == KIND_TRIGGER:
            if proposal.get("status") in ("applied", "suggested"):
                continue
            proposal["status"] = "suggested"
            proposal["suggestion"] = (
                f"human action: add {proposal.get('trigger')!r} to the "
                f"triggers of @{proposal.get('probe')}")
            continue
        if kind in (KIND_ARGUMENT, KIND_ROUTING, KIND_GRAMMAR):
            proposal["status"] = "suggested"
            proposal["suggestion"] = (
                "review the probe arguments/triggers named in the cluster; "
                "the runtime does not rewrite probe code automatically")
            continue
        if kind == KIND_DATA:
            proposal["status"] = "data_issue"
            proposal["suggestion"] = (
                "the probe ran and returned no rows; check the data source "
                "and freshness before changing the menu")
            continue
        if kind in (KIND_READ, KIND_WRITE):
            if not build:
                proposal["status"] = "needs_build"
                summary["needs_build"] += 1
                continue
            result = _build_one(inst, proposal, instance_dir, allow_write,
                                model, provider, timeout)
            if result is None or not result.get("ok"):
                summary["blocked"] += 1
            elif proposal.get("status") == "built":
                summary["built"] += 1
                inst = load_instance(instance_dir)
            else:
                summary["blocked"] += 1
            continue
        summary["skipped"] += 1
    blob["applied_at"] = time.time()
    blob["apply_summary"] = summary
    _write_json(proposals_path, blob)
    return blob


def verify_proposals(instance_dir, proposals_path):
    """Replay each proposal's questions through the router decision.

    Closure is behavioural: `would_answer` from the same `dry_run` the router
    uses for mesh preflight. Write/action and data proposals are reported as
    `manual` rather than pretending a dry run can prove them.
    """
    from ._common import load_instance

    blob = _load(proposals_path)
    inst = load_instance(instance_dir)
    rows = []
    for proposal in blob.get("proposals", []):
        kind = proposal.get("kind")
        entry = {"id": proposal.get("id"), "kind": kind,
                 "probe": proposal.get("probe"),
                 "built_probe": proposal.get("built_probe"),
                 "closed": None, "manual": False, "questions": []}
        if kind in (KIND_WRITE, KIND_DATA):
            entry["manual"] = True
            entry["status"] = "manual"
            rows.append(entry)
            continue
        probes = []
        for question in (proposal.get("questions") or [])[:10]:
            try:
                decision = inst.router.dry_run(question)
            except Exception as exc:                # noqa: BLE001
                decision = {"would_answer": False,
                            "refusal_reason": f"{type(exc).__name__}: {exc}"}
            probes.append({
                "question": question,
                "would_answer": bool(decision.get("would_answer")),
                "probe": decision.get("probe"),
                "refusal_reason": decision.get("refusal_reason"),
            })
        expected = proposal.get("built_probe") or proposal.get("probe")
        for item in probes:
            item["matches_expected"] = bool(
                item["would_answer"] and
                (not expected or item["probe"] == expected))
        closed = bool(probes) and all(p["matches_expected"] for p in probes)
        entry["questions"] = probes
        entry["closed"] = closed
        entry["status"] = "closed" if closed else "open"
        if closed:
            proposal["status"] = "closed"
        rows.append(entry)
    blob["verified_at"] = time.time()
    blob["closure"] = {
        "closed": sum(1 for r in rows if r["closed"]),
        "open": sum(1 for r in rows if r["closed"] is False),
        "manual": sum(1 for r in rows if r["manual"]),
        "proposals": rows,
    }
    _write_json(proposals_path, blob)
    return blob


def promote_golden(instance_dir, proposals_path):
    """Promote CLOSED proposal questions into the golden bank (routing only).

    No oracle value is invented: the receipt says `method="routing"` and
    `source="gap_closure"`, so the item proves routing now, not business
    truth. A human must add the value oracle later.
    """
    from ..banks import record_golden
    from ._common import load_instance

    blob = verify_proposals(instance_dir, proposals_path)
    inst = load_instance(instance_dir)
    golden_path = os.path.join(instance_dir, "golden.json")
    existing = set()
    if os.path.isfile(golden_path):
        try:
            with open(golden_path, encoding="utf-8") as fh:
                bank = json.load(fh)
            existing = {str(item.get("q")) for item in bank.get("items", [])}
        except ValueError:
            existing = set()
    promoted = 0
    for entry in blob.get("closure", {}).get("proposals", []):
        if not entry.get("closed"):
            continue
        proposal = next((p for p in blob.get("proposals", [])
                         if p.get("id") == entry.get("id")), None)
        if not proposal or not proposal.get("approved"):
            continue
        expected = proposal.get("built_probe") or proposal.get("probe")
        if not expected:
            continue
        for item in entry.get("questions", []):
            if not item.get("matches_expected") or item["question"] in existing:
                continue
            record_golden(instance_dir, q=item["question"],
                          expect_probe=expected,
                          by="neuralosd extend",
                          source="gap_closure",
                          method=f"routing:{proposal.get('id')}")
            existing.add(item["question"])
            promoted += 1
    blob["golden_promoted"] = promoted
    _write_json(proposals_path, blob)
    return blob


def promote_traps(instance_dir, proposals_path):
    """Opt-in: record policy-refused action gaps as refusal cases.

    Only proposals that are already classified as write/action gaps and are
    still refused by `dry_run` are eligible. This is deliberately opt-in: a
    trap is a policy statement, not a gap-closing action.
    """
    from ..banks import record_golden
    from ._common import load_instance

    blob = _load(proposals_path)
    inst = load_instance(instance_dir)
    existing = set()
    golden_path = os.path.join(instance_dir, "golden.json")
    if os.path.isfile(golden_path):
        try:
            with open(golden_path, encoding="utf-8") as fh:
                bank = json.load(fh)
            existing = {str(item.get("q")) for item in bank.get("items", [])}
        except ValueError:
            existing = set()
    promoted = 0
    for proposal in blob.get("proposals", []):
        if proposal.get("kind") != KIND_WRITE or not proposal.get("approved"):
            continue
        for question in proposal.get("questions") or []:
            try:
                decision = inst.router.dry_run(question)
            except Exception:                       # noqa: BLE001
                continue
            if decision.get("would_answer") or question in existing:
                continue
            record_golden(instance_dir, q=question, expect_refusal=True,
                          by="neuralosd extend", source="gap_policy",
                          method=f"policy:{proposal.get('id')}")
            existing.add(question)
            promoted += 1
    blob["traps_promoted"] = promoted
    _write_json(proposals_path, blob)
    return blob


def run(a):
    instance_dir = os.path.abspath(a.instance_dir)
    if not os.path.isdir(instance_dir):
        raise SystemExit(f"error: instance dir not found: {instance_dir}")

    out = getattr(a, "out", None) or _default_out(instance_dir)
    if getattr(a, "verify", None):
        blob = verify_proposals(instance_dir, a.verify)
        print(json.dumps(blob.get("closure", {}), indent=2,
                         ensure_ascii=False))
        return 0
    if getattr(a, "apply", None):
        blob = apply_proposals(
            instance_dir, a.apply, build=bool(getattr(a, "build", False)),
            allow_write=bool(getattr(a, "allow_write", False)),
            model=getattr(a, "model", None),
            provider=getattr(a, "provider", None),
            timeout=getattr(a, "timeout", None) or 900)
        if getattr(a, "promote_golden", False):
            blob = promote_golden(instance_dir, a.apply)
        if getattr(a, "promote_traps", False):
            blob = promote_traps(instance_dir, a.apply)
        print(json.dumps(blob.get("apply_summary") or
                         {"status": "applied"}, indent=2))
        return 0

    report, out = mine_to_file(
        instance_dir, audit=getattr(a, "audit", None),
        out=out, since=getattr(a, "since", None),
        until=getattr(a, "until", None),
        max_rows=getattr(a, "max_rows", None) or 250000,
        threshold=getattr(a, "threshold", None) or 0.5,
        semantic=not bool(getattr(a, "no_semantic", False)),
        redact=getattr(a, "redact", None) or "none")
    print(json.dumps({
        "out": out,
        "count": report.get("count"),
        "asks": report.get("asks"),
        "proposals": report.get("summary", {}).get("proposal_count"),
        "by_kind": report.get("summary", {}).get("by_kind"),
        "actions": report.get("summary", {}).get("actions"),
    }, indent=2, ensure_ascii=False))
    print(f"\nreview {out}; set \"approved\": true, then:\n"
          f"  neuralosd extend --instance-dir {instance_dir} --apply {out}\n"
          f"  neuralosd extend --instance-dir {instance_dir} --verify {out}")
    return 0

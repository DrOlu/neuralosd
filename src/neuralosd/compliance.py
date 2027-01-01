"""Enterprise compliance evidence pack (stdlib only).

Summarizes the controls neuralOSd can prove locally: plugin inventory and
supply-chain verification, audit-chain integrity for both API and ask ledgers,
retention/archive state, refusal rate and tenant/role attribution coverage.
It never invents a certification; it reports verifiable evidence.
"""
import datetime
import hashlib
import json
import os
from typing import Any, Dict, List, Optional


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def verify_ledger_chain(path: str) -> Dict[str, Any]:
    """Verify a hash-chained JSONL ledger (`prev` + canonical row -> `hash`)."""
    if not path or not os.path.isfile(path):
        return {"ok": True, "present": False, "rows": 0}
    rows = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    return {"ok": False, "present": True, "rows": len(rows),
                            "broken_at": len(rows), "reason": "invalid JSON"}
    except OSError as exc:
        return {"ok": False, "present": True, "rows": 0,
                "reason": str(exc)}
    prev = "00"
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            return {"ok": False, "present": True, "rows": len(rows),
                    "broken_at": index, "reason": "non-object row"}
        stored = row.get("hash")
        body = {k: v for k, v in row.items() if k != "hash"}
        canonical = json.dumps(body, sort_keys=True,
                               separators=(",", ":")).encode()
        expected = hashlib.sha256(prev.encode() + canonical).hexdigest()
        # Older ask-ledger rows chain implicitly (no stored `prev`); API and
        # new ask rows carry `prev` explicitly and must match it.
        explicit_prev = row.get("prev")
        if (explicit_prev is not None and explicit_prev != prev) or \
                stored != expected:
            return {"ok": False, "present": True, "rows": len(rows),
                    "broken_at": index}
        prev = stored or "00"
    return {"ok": True, "present": True, "rows": len(rows)}


def _read_json(path: str):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def legal_hold_active(instance_dir: str) -> bool:
    data = _read_json(os.path.join(instance_dir, "legal_hold.json"))
    return bool(isinstance(data, dict) and data.get("enabled", True))


def set_legal_hold(instance_dir: str, enabled: bool,
                   reason: Optional[str] = None,
                   by: Optional[str] = None) -> Dict[str, Any]:
    """Set or clear the per-instance legal-hold marker (audit retention lock)."""
    instance_dir = os.path.abspath(instance_dir)
    path = os.path.join(instance_dir, "legal_hold.json")
    if not enabled:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        return {"enabled": False}
    marker = {"enabled": True, "reason": reason or "operator hold",
              "by": by or "operator", "set_at": _utc_now_iso()}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(marker, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    return marker


def compliance_report(instance_dir: str,
                      router: Any = None) -> Dict[str, Any]:
    """Build a JSON evidence pack for one instance directory."""
    from .plugins.sbom import build_sbom, verify_instance_plugins
    instance_dir = os.path.abspath(instance_dir)
    plugins = verify_instance_plugins(instance_dir)
    sbom = build_sbom(instance_dir)
    ask_ledger = None
    api_ledger = os.path.join(instance_dir, "audit.jsonl")
    if router is not None and getattr(router, "audit_file", None):
        ask_ledger = router.audit_file
    if not ask_ledger:
        ask_ledger = os.path.join(instance_dir, "ask_audit.jsonl")
    ask_chain = verify_ledger_chain(ask_ledger)
    api_chain = verify_ledger_chain(api_ledger)
    archive_dir = os.path.join(instance_dir, "audit_archive")
    archive_rows = 0
    if os.path.isdir(archive_dir):
        for root, _dirs, files in os.walk(archive_dir):
            for name in files:
                if name.endswith(".jsonl"):
                    try:
                        with open(os.path.join(root, name),
                                  encoding="utf-8") as fh:
                            archive_rows += sum(
                                1 for line in fh if line.strip())
                    except OSError:
                        pass
    # Refusal/attribution statistics over the ask ledger (best effort)
    refusals = asks = with_tenant = with_role = 0
    try:
        with open(ask_ledger, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or not isinstance(
                        row.get("ts"), (int, float)):
                    continue
                asks += 1
                if row.get("mode") == "refused" or row.get("refusal_reason"):
                    refusals += 1
                if row.get("tenant"):
                    with_tenant += 1
                if row.get("role"):
                    with_role += 1
    except OSError:
        pass
    locks = _read_json(os.path.join(instance_dir, "plugins.lock")) or {}
    legal_hold_path = os.path.join(instance_dir, "legal_hold.json")
    legal_hold = _read_json(legal_hold_path)
    controls = {
        "plugins_verified": bool(plugins.get("ok")),
        "audit_ask_chain_ok": bool(ask_chain.get("ok")),
        "audit_api_chain_ok": bool(api_chain.get("ok")),
        "plugins_locked": bool(locks.get("plugins")),
        "lock_schema": locks.get("schema"),
        "signed_plugins": sum(1 for p in plugins.get("plugins") or []
                              if p.get("signed")),
        "quarantined_plugins": sum(1 for p in plugins.get("plugins") or []
                                   if p.get("quarantined")),
        "legal_hold": legal_hold if isinstance(legal_hold, dict) else None,
        "archived_audit_rows": archive_rows,
    }
    return {
        "ok": bool(plugins.get("ok") and ask_chain.get("ok")
                   and api_chain.get("ok")),
        "instance": instance_dir,
        "generated_at": _utc_now_iso(),
        "controls": controls,
        "plugins": plugins,
        "sbom": {"components": len(sbom.get("components") or []),
                 "bomFormat": sbom.get("bomFormat"),
                 "specVersion": sbom.get("specVersion")},
        "audit": {"ask": ask_chain, "api": api_chain},
        "asks": {"total": asks, "refusals": refusals,
                 "refusal_rate": round(refusals / asks, 4) if asks else None,
                 "with_tenant": with_tenant, "with_role": with_role},
    }

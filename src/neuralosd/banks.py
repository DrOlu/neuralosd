"""Behavioural banks — the golden (positive) and traps (refusal) files.

Auto-trap synthesis (v2.1.0): when a probe is registered, its MISUSE trap is
appended to traps.json at birth. The trap question is
"<first trigger> <probe name>" — the probe's RAW name ("refund_payment") is
a token no trigger contains, so a conforming router refuses it
(no_probe_matches) while a router that drifts answers it confidently. That
asymmetry is what makes the trap a regression guard.

One honest exception: the synthesized question is only a valid refusal guard
when the raw name carries a token the probe's own vocabulary cannot know. A
probe named `breakdown` (a real word its triggers already cover) would get a
trap the conforming router ANSWERS — a bank that fails out of the box, the
exact failure `test_release_150` forbids. For such probes synthesis is
skipped and None is returned; the probe is still banked the moment a human
writes its real misuse trap.

Golden items are NEVER auto-added: a golden case asserts a verified correct
answer and needs human verification.

Gated by NEURALOSD_AUTO_TRAPS (default on; "0"/"false"/"no"/"off" disables).
"""
import json
import os
import time

from .router import extract_args, tokens

_TRAP_COMMENT = ("Refusal bank. A trap PASSES only when the router refuses. "
                 "A confident answer to a trap is the worst failure this "
                 "system has. Add one trap per capability you deliberately "
                 "did NOT build.")


def auto_traps_enabled() -> bool:
    raw = os.environ.get("NEURALOSD_AUTO_TRAPS", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _trap_is_a_valid_refusal_guard(probe_meta) -> bool:
    """The trap question embeds the probe's raw name. It only guards if that
    raw token is FOREIGN to the probe's own vocabulary (triggers + the
    human-readable name). `refund_payment` is foreign to ["refund payment"];
    `breakdown` is not foreign to ["breakdown", ...].

    A second hole, found by sweeping real instances (3.11.6): when the probe
    has a REQUIRED string/pattern argument, the raw name is identifier-like
    (`go54_dns_records`) and the deterministic extractor happily consumes it
    as the argument — so the "misuse" question is answerable by construction
    and the trap fails on a conforming router. Such a probe gets no auto trap;
    a human-written misuse trap can still target it.
    """
    foreign = tokens(probe_meta.name) - tokens(probe_meta.name.replace(
        "_", " "))
    for t in probe_meta.triggers or []:
        foreign -= tokens(t)
    if not foreign:
        return False
    q = f"{(probe_meta.triggers or [''])[0]} {probe_meta.name}".strip()
    try:
        kwargs = extract_args(probe_meta, q)
    except Exception:  # noqa: BLE001 — an unextractable trap is still a guard
        kwargs = None
    if kwargs:
        required = [n for n, s in (probe_meta.args or {}).items()
                    if isinstance(s, dict) and s.get("required", True)]
        if any(n in kwargs for n in required):
            return False
    return True


def synthesize_traps_for(probe_metas, traps_path):
    """Append every missing misuse trap in ONE read and ONE write.

    `synthesize_trap_for` per probe rewrote the whole bank n times at every
    instance construction — O(n²) bytes, and a 100-probe menu paid it before
    it could answer a question. Returns the items it added.
    """
    if not auto_traps_enabled():
        return []
    path = os.fspath(traps_path)
    bank = _load_bank(path)
    if not isinstance(bank, dict):
        bank = {"items": []}
    items = bank.setdefault("items", [])
    existing = {i.get("q") for i in items if isinstance(i, dict)}
    added = []
    for probe_meta in probe_metas:
        if not _trap_is_a_valid_refusal_guard(probe_meta):
            continue
        first = (probe_meta.triggers or [""])[0]
        q = f"{first} {probe_meta.name}".strip()
        if q in existing:
            continue
        item = {"q": q, "expect_refusal": True,
                "note": f"auto-synthesized misuse trap for {probe_meta.name}"}
        items.append(item)
        existing.add(q)
        added.append(item)
    if added:
        bank.setdefault("_comment", _TRAP_COMMENT)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(bank, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    return added


def synthesize_trap_for(probe_meta, traps_path):
    """Append probe_meta's misuse trap to the traps.json bank at traps_path.

    Returns the synthesized item (whether newly written or already present —
    the call is idempotent, deduped by q), or None when the gate is off or
    the probe cannot carry a valid auto trap.
    """
    added = synthesize_traps_for([probe_meta], traps_path)
    if added:
        return added[0]
    if not auto_traps_enabled() or not _trap_is_a_valid_refusal_guard(
            probe_meta):
        return None
    # Already present: return the item so callers keep the old contract.
    first = (probe_meta.triggers or [""])[0]
    return {"q": f"{first} {probe_meta.name}".strip(), "expect_refusal": True,
            "note": f"auto-synthesized misuse trap for {probe_meta.name}"}


# ── v2.3.0: negative-feedback ingestion + oracle provenance ──────────
# ── F3: negative-feedback ingestion ────────────────────────────────────────

def _load_bank(path):
    """Read a bank file (traps.json / golden.json); absent = empty bank.

    One closed-handle reader for the four `json.loads(open(...).read())`
    sites that leaked a file descriptor per call (P3, but a bank replayed in
    a loop should not hold one handle per case).
    """
    if not os.path.isfile(path):
        return {"items": []}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _candidates_path(instance_dir):
    return os.path.join(instance_dir, "candidates.json")


def _load_candidates(instance_dir):
    path = _candidates_path(instance_dir)
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return {"golden_candidates": [], "trap_candidates": []}


def _save_candidates(instance_dir, cand):
    with open(_candidates_path(instance_dir), "w", encoding="utf-8") as fh:
        json.dump(cand, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def ingest_feedback(instance_dir, question, verdict, correction=None,
                    by=None, ts=None):
    """A rejected answer becomes a bank CANDIDATE with the user's correction
    attached. verdict 'bad' (wrong ANSWER) -> golden candidate awaiting a
    verified oracle — it is never a trap, because the question itself is
    legitimate. verdict 'invalid' (the question is out of scope) -> trap
    candidate, promoted only once the refusal is PROVEN at apply time.
    """
    cand = _load_candidates(instance_dir)
    ts = ts if ts is not None else time.time()
    prov = {"source": "user_feedback", "by": by, "ts": ts,
            "verdict": verdict, "original_question": question}
    if verdict == "invalid":
        entry = {"kind": "trap_candidate",
                 "q": question, "expect_refusal": True, "provenance": prov}
        cand["trap_candidates"].append({"q": question,
                                        "expect_refusal": True,
                                        "provenance": prov})
    else:
        q = (correction or question).strip()
        if correction:
            prov["correction"] = correction
        entry = {"kind": "golden_candidate", "q": q, "verified": False,
                 "provenance": prov}
        cand["golden_candidates"].append({
            "q": q, "verified": False, "provenance": prov})
    _save_candidates(instance_dir, cand)
    return entry


def apply_feedback(instance_dir):
    from .instance import selftest_ledger
    from .router import audit_source
    """Promote candidates into the banks — each with PROOF:
      trap candidate -> traps.json only if the router already refuses it
                       (a trap the instance answers would fail the bank)
      golden candidate -> golden.json with routing proven live; the ORACLE
                       stays flagged unverified until a human confirms it
    """
    from ._cmd._common import load_instance
    cand = _load_candidates(instance_dir)
    summary = {"promoted_traps": 0, "promoted_golden": 0, "held": 0}

    def _write_json(path, blob):
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(blob, fh, indent=2, ensure_ascii=False)
            fh.write("\n")

    inst = load_instance(instance_dir)
    for t in cand.get("trap_candidates", []):
        if t.get("applied"):
            continue
        try:
            # candidate verification is SELF-TEST traffic — the refusal
            # proof for a trap or the routing proof for a golden candidate
            # must not land in the user refusal ledger (v2.9.6)
            with selftest_ledger(inst), audit_source("trap"):
                env = inst.ask(t["q"], use_cache=False)
        except Exception:
            env = {}
        answered = env.get("results") not in (None, [], {})
        if answered:
            t["note"] = "currently answered — fix the probe or keep holding"
            summary["held"] += 1
            continue
        traps_path = os.path.join(instance_dir, "traps.json")
        bank = _load_bank(traps_path)
        item = {"q": t["q"], "expect_refusal": True,
                "note": "promoted from user feedback (refusal proven at "
                        "apply time)",
                "provenance": t.get("provenance")}
        bank["items"].append(item)
        _write_json(traps_path, bank)
        t["applied"] = True
        summary["promoted_traps"] += 1

    for g in cand.get("golden_candidates", []):
        if g.get("applied"):
            continue
        try:
            with selftest_ledger(inst), audit_source("golden"):
                env = inst.ask(g["q"], use_cache=False)
        except Exception:
            env = {}
        probe = env.get("probe")
        answered = env.get("results") not in (None, [], {})
        if not (probe and answered):
            g["note"] = "does not route yet — build the capability first"
            summary["held"] += 1
            continue
        golden_path = os.path.join(instance_dir, "golden.json")
        bank = _load_bank(golden_path)
        bank["items"].append({
            "q": g["q"], "expect_probe": probe,
            "status": "candidate",
            "oracle": {"value": None,
                       "by": g.get("provenance", {}).get("by"),
                       "when": g.get("provenance", {}).get("ts"),
                       "source": "user-feedback",
                       "method": "UNVERIFIED — confirm the expected value "
                                 "before trusting this case"},
            "provenance": g.get("provenance")})
        _write_json(golden_path, bank)
        g["applied"] = True
        summary["promoted_golden"] += 1

    _save_candidates(instance_dir, cand)
    return summary



def suites_of(item) -> list:
    """The eval suite(s) a bank item belongs to.

    Explicit `suite` (string) and/or `tags` (list) are honoured; an untagged
    item is a regression case (what the instance already promised to keep
    doing). Capability cases are new/claimed capabilities; security cases are
    adversarial/refusal promises; stability cases are rerun checks.
    """
    if not isinstance(item, dict):
        return ["regression"]
    raw = []
    if item.get("suite"):
        raw.append(item["suite"])
    tags = item.get("tags")
    if isinstance(tags, str):
        raw.append(tags)
    elif isinstance(tags, (list, tuple)):
        raw.extend(tags)
    out = []
    for value in raw:
        for part in str(value).split(","):
            part = part.strip().lower()
            if part and part not in out:
                out.append(part)
    return out or ["regression"]


def record_golden(instance_dir, q, expect_probe=None, expect_refusal=False,
                  value=None, by=None, source=None, method=None, ts=None,
                  shape=None, weight=1.0, risk=None, path=None,
                  suite=None, tags=None, provenance=None):
    """Append a golden item WITH its receipt: who verified the expected
    value, when, from what source, and how. An oracle value without these
    four fields is a number nobody can defend.

    With `shape` (count | percent | ratio | date | text | text_set), the bank
    verifies the ANSWER against the value — not just the routing (v2.4.0).
    `suite`/`tags` classify the case for capability vs regression evals."""
    golden_path = os.path.join(instance_dir, "golden.json")
    bank = _load_bank(golden_path)
    if not isinstance(bank, dict):
        bank = {"items": list(bank or [])}
    oracle = {"value": value, "by": by,
              "when": ts if ts is not None else time.time(),
              "source": source, "method": method, "shape": shape}
    if path:
        oracle["path"] = path
    item = {"q": q, "oracle": oracle,
            "weight": max(0.0, float(weight or 1.0))}
    if risk:
        item["risk"] = str(risk)
    if expect_refusal:
        item["expect_refusal"] = True
    else:
        item["expect_probe"] = expect_probe
    if suite:
        item["suite"] = str(suite).strip().lower()
    if tags:
        item["tags"] = ([str(t) for t in tags] if isinstance(tags, (list, tuple))
                        else [str(t) for t in str(tags).split(",") if t.strip()])
    if provenance:
        item["provenance"] = provenance
    bank["items"].append(item)
    tmp = golden_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(bank, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, golden_path)
    return item


def record_trap(instance_dir, q, refusal_reason=None, suite=None, note=None,
                provenance=None):
    """Append one trap (idempotent by question) atomically; returns the item.

    Returns {"added": bool, ...}? Callers expect the item; use `record_trap`
    returning `(item, added)` is awkward — expose `record_trap` returning item
    and `trap_exists`? Keep simple: return item with `_added`? No: return item
    only if added, else the existing item; use `_write_traps` helper.
    """
    traps_path = os.path.join(instance_dir, "traps.json")
    bank = _load_bank(traps_path)
    if not isinstance(bank, dict):
        bank = {"items": list(bank or [])}
    items = bank.setdefault("items", [])
    existing = next((i for i in items if isinstance(i, dict)
                     and i.get("q") == q), None)
    if existing is not None:
        return existing
    item = {"q": q, "expect_refusal": True}
    if refusal_reason:
        item["refusal_reason"] = str(refusal_reason)
    if note:
        item["note"] = str(note)
    if suite:
        item["suite"] = str(suite).strip().lower()
    if provenance:
        item["provenance"] = provenance
    items.append(item)
    tmp = traps_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(bank, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, traps_path)
    return item


def receipts(instance_dir):
    """The evidence chain, printable for an auditor: every golden case and
    its receipt — or an honest 'no receipt' where none exists."""
    golden_path = os.path.join(instance_dir, "golden.json")
    bank = _load_bank(golden_path)
    lines = ["oracle receipts — the evidence chain for every golden case", ""]
    for it in bank.get("items", []):
        o = it.get("oracle")
        if not o:
            lines.append(f"  {it.get('q')!r} -> no receipt recorded")
            continue
        who = o.get("by") or "unknown"
        when = o.get("when")
        when_s = (time.strftime("%Y-%m-%d", time.gmtime(when))
                  if isinstance(when, (int, float)) else str(when or "?"))
        lines.append(f"  {it.get('q')!r}")
        lines.append(f"      value : {o.get('value')}")
        lines.append(f"      by    : {who}  on {when_s}")
        lines.append(f"      source: {o.get('source') or 'unspecified'} "
                     f"({o.get('method') or 'unspecified method'})")
    return "\n".join(lines)




def retract_stale_traps(instance_dir, menu_names):
    """Remove AUTO-synthesized traps whose probe is no longer in the menu.

    A birth trap exists to catch the routing drift of a capability that
    EXISTS. When the capability leaves the menu, the trap outlives its
    purpose and goes stale — and a stale trap that some other probe now
    answers turns the bank red for the wrong reason. Only auto-synthesized
    traps are retracted (identified by their note); human-written traps are
    never touched.
    """
    path = os.path.join(instance_dir, "traps.json")
    if not os.path.isfile(path):
        return {"retracted": []}
    with open(path, encoding="utf-8") as fh:
        bank = json.load(fh)
    menu = set(menu_names)
    kept, retracted = [], []
    for item in bank.get("items", []):
        note = item.get("note", "")
        q = item.get("q", "")
        auto = "auto-synthesized misuse trap for" in note
        probe_name = note.rsplit("for ", 1)[-1].strip() if auto else None
        if auto and probe_name and probe_name not in menu:
            retracted.append(q)
            continue
        kept.append(item)
    if retracted:
        bank["items"] = kept
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(bank, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    return {"retracted": retracted}

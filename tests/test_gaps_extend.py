"""Gap mining v2 and the `extend` loop.

These tests are behavioural: they build real instances, write real ledgers,
and assert what the miner/proposals/verification actually do. The pi build is
the only external boundary and it is replaced with a small file-writing fake.
"""
import json
import os
import time
from types import SimpleNamespace

import pytest

from neuralosd import probe
from neuralosd._cmd._common import load_instance
from neuralosd.gaps import (
    KIND_ARGUMENT, KIND_DATA, KIND_GRAMMAR, KIND_READ, KIND_ROUTING,
    KIND_TRIGGER, KIND_WRITE, classify, cluster_records, load_audit,
    merge_history, mine, normalise_row, parse_time, redact_question,
)
from neuralosd.loop import propose_synonyms

PROBES = '''\
from neuralosd import probe


@probe(description="Shipping cost per unit",
       triggers=["shipping cost per unit", "cost of shipping"],
       name="shipping_cost")
def shipping_cost():
    return {"cost": 4}


@probe(description="How many rows",
       triggers=["how many rows", "row count"],
       name="row_count")
def row_count():
    return {"count": 4}
'''


def _instance(tmp_path, probes=PROBES):
    d = tmp_path / "inst"
    d.mkdir()
    (d / "probes.py").write_text(probes, encoding="utf-8")
    return str(d)


def _audit(path, rows):
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _refused(question, reason="no_probe_matches", **extra):
    row = {"ts": extra.pop("ts", time.time()), "question": question,
           "probe": None, "results": None, "refusal_reason": reason}
    row.update(extra)
    return row


def _proposal_file(tmp_path, proposals):
    path = tmp_path / "gap_proposals.json"
    path.write_text(json.dumps({"proposals": proposals}), encoding="utf-8")
    return str(path)


# ── loading, time windows, classification ────────────────────────────────

def test_parse_time_accepts_epoch_iso_and_relative():
    now = 1_800_000_000.0
    assert parse_time("1800000000") == now
    assert parse_time("2027-01-15T12:00:00Z") > 0
    assert abs(parse_time("7d", now=now) - (now - 7 * 86400)) < 1


def test_load_audit_windows_and_keeps_the_newest_rows(tmp_path):
    log = tmp_path / "audit.jsonl"
    _audit(log, [{"ts": i, "question": f"q{i}", "results": None,
                  "refusal_reason": "no_probe_matches"} for i in range(1, 6)])
    rows, digest = load_audit(str(log), since=3, max_rows=2)
    assert [r["ts"] for r in rows] == [4, 5]
    assert len(digest) == 64


def test_classification_keeps_action_grammar_and_data_apart():
    assert classify(normalise_row(_refused("delete all emails",
                                           "action_intent"))) == KIND_WRITE
    assert classify(normalise_row(_refused("count rows",
                                           "no_probe_matches"))) == KIND_READ
    assert classify(normalise_row(_refused("user 999", "out_of_range"))) == \
        KIND_GRAMMAR
    assert classify(normalise_row(_refused("active users",
                                           "dropped_filter"))) == KIND_ARGUMENT
    assert classify(normalise_row(_refused("how many rows",
                                           "no_results"))) == KIND_DATA
    assert classify(normalise_row(_refused("mail counts",
                                           "below_floor"))) == KIND_ROUTING


def test_a_successful_answer_is_not_a_gap():
    from neuralosd.gaps import is_gap_row
    success = {"question": "how many rows", "probe": "row_count",
               "results": [{"count": 4}]}
    assert not is_gap_row(success)
    assert is_gap_row(_refused("how many rows"))
    assert is_gap_row({"question": "partial", "probe": "row_count",
                       "results": [{"count": 1}],
                       "discarded": {"terms": ["by", "region"]}})


# ── hybrid clustering and ranking ────────────────────────────────────────

def test_trigram_signal_clusters_paraphrases_that_tokens_miss():
    records = [{"question": "who sends the most mail"},
               {"question": "top email senders"}]
    lexical = cluster_records(records, threshold=0.1, semantic=False)
    hybrid = cluster_records(records, threshold=0.1, semantic=True)
    assert len(lexical) == 2                 # no shared domain tokens
    assert len(hybrid) == 1                  # trigram signal links them


def test_an_optional_embedding_is_a_third_clustering_signal():
    vectors = {"weather": [1.0, 0.0], "forecast": [1.0, 0.0],
               "invoice": [0.0, 1.0]}

    def embed(text):
        return vectors[text.split()[-1]]

    records = [{"question": "weather"}, {"question": "forecast"},
               {"question": "invoice"}]
    no_embed = cluster_records(records, threshold=0.9, semantic=True)
    with_embed = cluster_records(records, threshold=0.9, semantic=True,
                                 embed=embed, trigram_weight=0.01,
                                 embed_weight=0.95)
    assert len(no_embed) == 3
    assert sorted(len(c["questions"]) for c in with_embed) == [1, 2]


def test_recency_outranks_a_stale_cluster_of_equal_size():
    now = 1_800_000_000.0
    old = [_refused("old shipping cost per unit", ts=now - 60 * 86400,
                    reason="no_probe_matches") for _ in range(3)]
    new = [_refused("new refund policy for order", ts=now,
                    reason="no_probe_matches") for _ in range(3)]
    report = mine(old + new, now=now)
    assert report["clusters"][0]["questions"][0].startswith("new")


def test_action_clusters_are_separate_and_flagged():
    report = mine([_refused("delete all emails", "action_intent"),
                   _refused("show all emails", "no_probe_matches")])
    kinds = {p["kind"] for p in report["proposals"]}
    assert KIND_WRITE in kinds and KIND_READ in kinds
    write = next(p for p in report["proposals"] if p["kind"] == KIND_WRITE)
    assert write["requires_approval"] is True
    assert write["safety"] == "write"


def test_owner_attribution_uses_router_score_lists():
    rows = [_refused(q, "below_floor",
                     scores=[{"probe": "shipping_cost", "score": 9.0}])
            for q in ["shipping cost each unit", "cost shipping unit"]]
    report = mine(rows, metas=[{
        "name": "shipping_cost", "description": "Shipping cost per unit",
        "triggers": ["shipping cost per unit"],
        "parameters": {"type": "object", "properties": {}}}])
    proposal = report["proposals"][0]
    assert proposal["probe"] == "shipping_cost"
    assert proposal["kind"] == KIND_TRIGGER
    assert proposal["owner_votes"]["shipping_cost"] > 0


def test_owner_attribution_accepts_older_score_dicts():
    rows = [_refused("shipping cost each unit", "below_floor",
                     scores={"shipping_cost": 7})
            for _ in range(2)]
    report = mine(rows, metas=[{
        "name": "shipping_cost", "description": "Shipping cost",
        "triggers": ["shipping cost"], "parameters": {}}])
    assert report["proposals"][0]["probe"] == "shipping_cost"


# ── stable IDs, redaction and evidence ───────────────────────────────────

def test_proposal_ids_are_stable_and_history_is_preserved(tmp_path):
    rows = [_refused("shipping cost per unit", "no_probe_matches")]
    first = mine(rows, now=1000.0)["proposals"][0]
    second = mine(rows, now=2000.0)["proposals"][0]
    assert first["id"] == second["id"]
    prior = {"proposals": [{**first, "approved": True,
                            "status": "accepted", "notes": "owner ok"}]}
    merged = merge_history([second], prior)[0]
    assert merged["approved"] is True
    assert merged["status"] == "accepted"
    assert merged["notes"] == "owner ok"


def test_redaction_masks_and_hashes_question_text():
    q = "email a@b.com or call +234 803 123 4567 from https://x.test"
    masked = redact_question(q, "mask")
    assert "a@b.com" not in masked and "https://" not in masked
    assert "<email>" in masked and "<url>" in masked
    hashed = redact_question(q, "hash")
    assert hashed.startswith("sha256:") and q not in hashed
    with pytest.raises(ValueError):
        redact_question(q, "nope")


def test_report_carries_audit_hash_menu_version_and_window(tmp_path):
    rows = [_refused("q one", "no_probe_matches")]
    report = mine(rows, source="audit.jsonl", audit_sha256="a" * 64,
                  menu_version="m1", since=1.0, until=2.0)
    assert report["gap_report"] == "gap-report/1"
    assert report["audit_sha256"] == "a" * 64
    assert report["menu_version"] == "m1"
    assert report["window"] == {"since": 1.0, "until": 2.0}


# ── the gaps command remains backward compatible ─────────────────────────

def test_gaps_command_keeps_legacy_keys_and_adds_proposals(tmp_path):
    from neuralosd._cmd import gaps as gaps_cmd
    log = tmp_path / "ask_audit.jsonl"
    _audit(log, [_refused("shipping cost per unit"),
                 _refused("what is the shipping cost for each unit")])
    a = SimpleNamespace(
        log=str(log), menu="", out=str(tmp_path / "gaps.json"),
        since=None, until=None, max_rows=100, threshold=0.5,
        no_semantic=False, redact="none", export_fingerprints=None,
        ingest_fingerprints=None, min_fingerprint_count=1)
    gaps_cmd.run(a)
    out = json.loads(open(a.out, encoding="utf-8").read())
    assert out["count"] == 2
    assert out["clusters"] and "refused quer" in out["clusters"][0]["cost"]
    assert out["proposals"]
    assert "records" not in out["clusters"][0]


def test_gaps_fingerprint_k_anonymity(tmp_path):
    from neuralosd._cmd import gaps as gaps_cmd
    log = tmp_path / "ask_audit.jsonl"
    _audit(log, [_refused("shipping cost per unit")])
    fp = tmp_path / "fp.json"
    a = SimpleNamespace(
        log=str(log), menu="", out=str(tmp_path / "gaps.json"),
        since=None, until=None, max_rows=100, threshold=0.5,
        no_semantic=False, redact="none", export_fingerprints=str(fp),
        ingest_fingerprints=None, min_fingerprint_count=5)
    gaps_cmd.run(a)
    assert json.loads(fp.read_text(encoding="utf-8"))["fingerprints"] == []


# ── synonyms: the score evidence is not discarded ────────────────────────

def test_synonyms_uses_the_score_owner_and_keeps_decisions(tmp_path):
    out = _instance(tmp_path)
    _audit(os.path.join(out, "ask_audit.jsonl"), [
        _refused("units by each region", "below_floor",
                 scores={"shipping_cost": 9}),
        _refused("units per region", "below_floor",
                 scores={"shipping_cost": 9}),
        _refused("units across regions", "below_floor",
                 scores={"shipping_cost": 9}),
    ])
    blob = propose_synonyms(out)
    assert blob["proposals"]
    assert blob["proposals"][0]["probe"] == "shipping_cost"
    assert blob["proposals"][0]["owner_votes"]["shipping_cost"] > 0
    # a second run does not overwrite a human approval
    path = os.path.join(out, "synonym_proposals.json")
    stored = json.load(open(path, encoding="utf-8"))
    stored["proposals"][0]["approved"] = True
    json.dump(stored, open(path, "w", encoding="utf-8"))
    again = propose_synonyms(out)
    assert again["proposals"][0]["approved"] is True


# ── extend: mine, apply, verify, promote ─────────────────────────────────

def test_extend_mines_without_touching_the_instance(tmp_path):
    from neuralosd._cmd import extend
    out = _instance(tmp_path)
    audit = os.path.join(out, "ask_audit.jsonl")
    _audit(audit, [_refused("shipping cost per unit")])
    before = open(os.path.join(out, "probes.py"), encoding="utf-8").read()
    report, path = extend.mine_to_file(out)
    assert os.path.isfile(path)
    assert report["count"] == 1
    assert open(os.path.join(out, "probes.py"), encoding="utf-8").read() == before
    # the question is already answered today: do not ask a human to approve
    # a trigger that would duplicate a live route.
    assert report["proposals"][0]["already_closed"] is True
    assert report["proposals"][0]["status"] == "already_closed"


def test_extend_applies_an_approved_trigger_to_a_derived_metric(tmp_path):
    from neuralosd._cmd import extend
    from neuralosd.derived import DerivedMetric, load as load_derived, \
        save as save_derived
    out = _instance(tmp_path)
    metric = DerivedMetric(
        name="derived_units_per_row", kind="ratio",
        numerator="total_units.sum", denominator="row_count.count",
        description="units per row", triggers=["units per row"],
        question="units per row", provenance={"model": "stub"})
    save_derived(os.path.join(out, "derived.json"),
                 load_derived(os.path.join(out, "derived.json")) + [metric])
    _audit(os.path.join(out, "ask_audit.jsonl"), [
        _refused("units per row now", "below_floor",
                 scores={"derived_units_per_row": 9}),
        _refused("units per single row", "below_floor",
                 scores={"derived_units_per_row": 9}),
    ])
    report, path = extend.mine_to_file(out)
    proposal = next(p for p in report["proposals"]
                    if p["kind"] == KIND_TRIGGER)
    assert proposal["probe"] == "derived_units_per_row"
    blob = json.load(open(path, encoding="utf-8"))
    for p in blob["proposals"]:
        p["approved"] = True
    json.dump(blob, open(path, "w", encoding="utf-8"))
    applied = extend.apply_proposals(out, path)
    assert applied["apply_summary"]["applied_triggers"] >= 1
    stored = load_derived(os.path.join(out, "derived.json"))
    assert any("per" in t and "row" in t
               for m in stored if m.name == "derived_units_per_row"
               for t in m.triggers)


def test_gaps_redaction_applies_to_the_whole_report(tmp_path):
    from neuralosd._cmd import gaps as gaps_cmd
    log = tmp_path / "ask_audit.jsonl"
    _audit(log, [_refused("email a@b.com about shipping cost")])
    a = SimpleNamespace(
        log=str(log), menu="", out=str(tmp_path / "gaps.json"),
        since=None, until=None, max_rows=100, threshold=0.5,
        no_semantic=False, redact="mask", export_fingerprints=None,
        ingest_fingerprints=None, min_fingerprint_count=1)
    gaps_cmd.run(a)
    text = open(a.out, encoding="utf-8").read()
    assert "a@b.com" not in text
    assert "<email>" in text


def test_extend_cli_mine_path_writes_and_summarises(tmp_path, capsys):
    from neuralosd._cmd import extend
    out = _instance(tmp_path)
    _audit(os.path.join(out, "ask_audit.jsonl"),
           [_refused("weather today")])
    a = SimpleNamespace(
        instance_dir=out, audit=None, out=None, apply=None, verify=None,
        build=False, allow_write=False, promote_golden=False,
        promote_traps=False, since=None, until=None, max_rows=100,
        threshold=0.5, no_semantic=False, redact="none", model=None,
        provider=None, timeout=900)
    assert extend.run(a) == 0
    summary = json.loads(capsys.readouterr().out.split("\n\nreview")[0])
    assert summary["count"] == 1
    assert os.path.isfile(os.path.join(out, "gap_proposals.json"))

    # --out is honored, not silently replaced by the instance default
    custom = str(tmp_path / "custom-gaps.json")
    a.out = custom
    assert extend.run(a) == 0
    assert os.path.isfile(custom)
    assert summary["out"] == custom or json.load(
        open(custom, encoding="utf-8"))["count"] == 1


def test_extend_verify_reports_closed_and_open(tmp_path):
    from neuralosd._cmd import extend
    out = _instance(tmp_path)
    proposals = [
        {"id": "gap-closed", "kind": KIND_TRIGGER, "probe": "shipping_cost",
         "trigger": "shipping cost per unit", "approved": True,
         "questions": ["shipping cost per unit"]},
        {"id": "gap-open", "kind": KIND_READ, "probe": None,
         "approved": True, "questions": ["weather today"]},
    ]
    path = _proposal_file(tmp_path, proposals)
    blob = extend.verify_proposals(out, path)
    closure = {row["id"]: row for row in blob["closure"]["proposals"]}
    assert closure["gap-closed"]["closed"] is True
    assert closure["gap-open"]["closed"] is False
    assert blob["closure"]["closed"] == 1
    assert blob["closure"]["open"] == 1


def test_extend_promotes_a_closed_gap_to_golden(tmp_path):
    from neuralosd._cmd import extend
    out = _instance(tmp_path)
    path = _proposal_file(tmp_path, [{
        "id": "gap-gold", "kind": KIND_TRIGGER, "probe": "shipping_cost",
        "trigger": "shipping cost per unit", "approved": True,
        "questions": ["shipping cost per unit"]}])
    blob = extend.promote_golden(out, path)
    assert blob["golden_promoted"] == 1
    golden = json.load(open(os.path.join(out, "golden.json"),
                            encoding="utf-8"))
    assert any(item["q"] == "shipping cost per unit" and
               item.get("expect_probe") == "shipping_cost"
               for item in golden["items"])


def test_extend_blocks_write_build_without_allow_write(tmp_path, monkeypatch):
    from neuralosd._cmd import extend
    out = _instance(tmp_path)
    called = []
    monkeypatch.setattr(extend, "build_capability",
                        lambda *a, **k: called.append(1) or {"ok": True})
    path = _proposal_file(tmp_path, [{
        "id": "gap-write", "kind": KIND_WRITE, "probe": None,
        "approved": True, "questions": ["delete all emails"]}])
    blob = extend.apply_proposals(out, path, build=True, allow_write=False)
    assert called == []
    assert blob["proposals"][0]["status"] == "blocked_write_policy"


def test_extend_builds_a_read_probe_and_records_the_name(tmp_path, monkeypatch):
    from neuralosd._cmd import extend
    out = _instance(tmp_path)

    def fake_build(brief, instance_dir, **kwargs):
        with open(os.path.join(instance_dir, "probes.py"), "a",
                  encoding="utf-8") as fh:
            fh.write("\n\n@probe(description='Weather today', "
                     "triggers=['weather today'], name='weather_today')\n"
                     "def weather_today():\n    return {'weather': 'sun'}\n")
        return {"ok": True, "verified": True, "restored": False}

    monkeypatch.setattr(extend, "build_capability", fake_build)
    path = _proposal_file(tmp_path, [{
        "id": "gap-read", "kind": KIND_READ, "probe": None,
        "approved": True, "questions": ["weather today"]}])
    blob = extend.apply_proposals(out, path, build=True)
    proposal = blob["proposals"][0]
    assert proposal["status"] == "built"
    assert proposal["built_probe"] == "weather_today"
    # a read proposal has no trigger: it must not be treated as a synonym
    assert blob["apply_summary"]["suggested"] == 0


def test_extend_promotes_policy_refusals_to_traps_only_when_asked(tmp_path):
    from neuralosd._cmd import extend
    out = _instance(tmp_path)
    path = _proposal_file(tmp_path, [{
        "id": "gap-action", "kind": KIND_WRITE, "probe": None,
        "approved": True, "questions": ["delete all emails"]}])
    blob = extend.promote_traps(out, path)
    assert blob["traps_promoted"] == 1
    golden = json.load(open(os.path.join(out, "golden.json"),
                            encoding="utf-8"))
    assert any(item.get("expect_refusal") for item in golden["items"])

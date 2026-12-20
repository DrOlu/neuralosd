"""Build-time evals: source-derived oracle golden banks, build gate, drift.

The generated instance's own bridge is never consulted for the expected
value: evalgen reads the source directly and computes counts/sums/averages/
distinct sets/breakdown totals. The build gate then replays those oracle
cases and the routing/execution eval, saves a baseline, and labels the
manifest (verified / unverified / failed).
"""
import hashlib
import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

from neuralosd import evalgen
from neuralosd import instances as std


def _csv(tmp_path, text=None):
    p = tmp_path / "sales.csv"
    p.write_text(text or (
        "date,store,region,qty,amount\n"
        "2026-11-01,A,North,2,10.5\n"
        "2026-11-02,B,South,1,20\n"
        "2026-11-03,C,North,3,5.25\n"
    ), encoding="utf-8")
    return p


def _init_args(src, name="sales", out=None, **over):
    base = dict(source=str(src), name=name,
                out=str(out or os.path.join(os.path.dirname(str(src)),
                                            name)),
                packages="", extra_sources=None, extra_source=None,
                join_on=None, since=None, header=None, secret_ref=None,
                plugin_dir=None, no_eval=False)
    base.update(over)
    return SimpleNamespace(**base)


def _init(tmp_path, src, name="sales", **over):
    from neuralosd._cmd import init
    out = over.pop("out", tmp_path / name)
    init.run(_init_args(src, name=name, out=out, **over))
    return str(out)


# ── independent readers & oracle arithmetic ──────────────────────────────

def test_read_source_rows_reads_csv_and_json_without_the_bridge(tmp_path):
    csv_path = _csv(tmp_path)
    read = evalgen.read_source_rows(str(csv_path), {"kind": "delimited",
                                                     "path": str(csv_path)})
    assert read["ok"] is True
    assert len(read["rows"]) == 3
    assert read["rows"][0]["store"] == "A"
    assert read["sha256"] == hashlib.sha256(csv_path.read_bytes()).hexdigest()
    assert "csv" in read["method"]

    jp = tmp_path / "items.json"
    jp.write_text(json.dumps([{"name": "a", "n": 1}, {"name": "b", "n": 2}],
                             indent=2), encoding="utf-8")
    read = evalgen.read_source_rows(str(jp), {"kind": "json", "path": str(jp)})
    assert read["ok"] is True and len(read["rows"]) == 2
    assert read["rows"][1]["name"] == "b"


def test_read_source_rows_marks_api_and_unknown_sources_unverified(tmp_path):
    for info in ({"kind": "api", "url": "https://example.test/x"},
                 {"kind": "browser"},
                 {"kind": "opaque"}):
        read = evalgen.read_source_rows("ignored", info)
        assert read["ok"] is False
        assert "independently" in read["reason"] or "unsupported" in \
            read["reason"]


def test_oracle_arithmetic_matches_the_generated_bridge(tmp_path):
    csv_path = _csv(tmp_path)
    info = {"kind": "delimited", "path": str(csv_path), "rows": 3}
    rows = evalgen.read_source_rows(str(csv_path), info)["rows"]
    assert evalgen._distinct(rows, "store") == ["A", "B", "C"]
    assert evalgen._total(rows, "qty") == (6.0, 3)
    assert evalgen._average(rows, "amount") == (11.92, 3)
    # North = 10.5 + 5.25 = 15.75, South = 20.0 -> total 35.75
    assert evalgen._breakdown_total(rows, "region", "amount", None) == \
        (35.75, 2)


# ── golden bank generation ───────────────────────────────────────────────

def test_init_writes_source_derived_oracle_receipts_and_passes_gate(
        tmp_path, capsys):
    csv_path = _csv(tmp_path)
    out = _init(tmp_path, csv_path)
    printed = capsys.readouterr().out
    assert "evals: verified" in printed
    assert "build:" in printed and "routable" in printed

    manifest = json.loads((tmp_path / "sales" / "instance.json").read_text(
        encoding="utf-8"))
    ev = manifest["evals"]
    assert ev["framework"] == "neuralosd.build-evals/1"
    assert ev["status"] == "verified" and ev["ok"] is True
    assert ev["oracle_items"] >= 8
    assert {"row_count", "distinct_store", "total_qty", "average_amount",
            "breakdown"} <= set(ev["verified_probes"])
    assert ev["unverified_probes"] == ["list_rows"]
    assert ev["source_sha256"] == hashlib.sha256(
        csv_path.read_bytes()).hexdigest()
    assert ev["rows_read"] == 3 and ev["profile_rows"] == 3
    assert ev["baseline"] == "build_eval.json"
    assert (tmp_path / "sales" / "build_eval.json").is_file()

    golden = json.loads((tmp_path / "sales" / "golden.json").read_text(
        encoding="utf-8"))
    by_q = {i["q"]: i for i in golden["items"]}
    rc = by_q["how many rows"]["oracle"]
    assert rc["value"] == 3 and rc["shape"] == "count"
    assert rc["path"] == "count"
    assert rc["by"] == "neuralosd init oracle"
    assert rc["framework"] == "neuralosd.build-evals/1"
    assert rc["dataset_sha256"] == ev["source_sha256"]
    assert rc["source"] == str(csv_path)
    assert "csv" in rc["method"]
    assert rc["as_of"].endswith("Z") and isinstance(rc["when"], float)
    assert by_q["distinct store"]["oracle"]["value"] == ["A", "B", "C"]
    assert by_q["distinct store"]["oracle"]["shape"] == "text_set"
    assert by_q["total qty"]["oracle"]["value"] == 6.0
    assert by_q["average amount"]["oracle"]["value"] == 11.92
    bd = next(i for i in golden["items"]
              if i["expect_probe"] == "breakdown")
    assert bd["oracle"]["value"] == 6.0
    # paraphrase variants were written too
    assert "how many records" in by_q and "sum of qty" in by_q


def test_generated_oracle_bank_replays_clean(tmp_path):
    from neuralosd._cmd._common import load_instance
    csv_path = _csv(tmp_path)
    out = _init(tmp_path, csv_path, no_eval=True)
    inst = load_instance(out)
    golden = json.loads(open(os.path.join(out, "golden.json"),
                             encoding="utf-8").read())
    summary = inst.golden_run(golden)
    assert summary["wrong"] == 0 and summary["wrong_values"] == 0
    assert summary["value_checked"] >= 8
    assert summary["answered_traps"] == 0


def test_pretty_json_array_source_is_verified_and_answers(tmp_path):
    jp = tmp_path / "items.json"
    jp.write_text(json.dumps([{"id": 1, "name": "a", "qty": 2},
                              {"id": 2, "name": "b", "qty": 3}],
                             indent=2), encoding="utf-8")
    out = _init(tmp_path, jp, name="j")
    from neuralosd._cmd._common import load_instance
    env = load_instance(out).ask("how many rows")
    assert env["results"][0]["count"] == 2
    manifest = json.loads(open(os.path.join(out, "instance.json"),
                               encoding="utf-8").read())
    assert manifest["evals"]["status"] == "verified"
    assert manifest["evals"]["oracle_items"] >= 3


def test_sqlite_source_gets_oracles_and_passes_gate(tmp_path):
    db = tmp_path / "ledger.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE orders (id INTEGER, region TEXT, qty INTEGER)")
    conn.executemany("INSERT INTO orders VALUES (?,?,?)",
                     [(1, "North", 2), (2, "South", 4), (3, "North", 6)])
    conn.commit()
    conn.close()
    out = _init(tmp_path, db, name="db")
    manifest = json.loads(open(os.path.join(out, "instance.json"),
                               encoding="utf-8").read())
    assert manifest["evals"]["status"] == "verified"
    assert "total_qty" in manifest["evals"]["verified_probes"]
    golden = json.loads(open(os.path.join(out, "golden.json"),
                             encoding="utf-8").read())
    by_q = {i["q"]: i for i in golden["items"]}
    assert by_q["total qty"]["oracle"]["value"] == 12.0
    assert by_q["breakdown by region"]["oracle"]["value"] == 12.0


def test_xlsx_source_gets_oracles_when_openpyxl_is_available(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Data"
    ws.append(["region", "qty"])
    ws.append(["North", 2])
    ws.append(["South", 3])
    xp = tmp_path / "book.xlsx"
    wb.save(xp)
    out = _init(tmp_path, xp, name="wb")
    manifest = json.loads(open(os.path.join(out, "instance.json"),
                               encoding="utf-8").read())
    assert manifest["evals"]["status"] == "verified"
    assert manifest["evals"]["rows_read"] == 2


def test_opaque_source_is_labelled_unverified_not_failed(tmp_path, capsys):
    txt = tmp_path / "notes.txt"
    txt.write_text("hello world\n", encoding="utf-8")
    out = _init(tmp_path, txt, name="opaque")
    printed = capsys.readouterr().out
    assert "evals: unverified" in printed
    manifest = json.loads(open(os.path.join(out, "instance.json"),
                               encoding="utf-8").read())
    ev = manifest["evals"]
    assert ev["status"] == "unverified"
    assert ev["oracle_items"] == 0
    assert ev["verified_probes"] == []
    assert "source cannot be read independently" in ev["reason"]
    assert (os.path.join(out, "build_eval.json")).__str__() and \
        os.path.isfile(os.path.join(out, "build_eval.json"))


# ── build gate failures & validation health ──────────────────────────────

def test_build_gate_fails_on_a_wrong_probe_value(tmp_path):
    from neuralosd._cmd import init as init_cmd
    from neuralosd._cmd._common import load_instance
    csv_path = _csv(tmp_path)
    out = _init(tmp_path, csv_path, no_eval=True)
    info = init_cmd.profile_any(str(csv_path))
    meta = evalgen.build_golden_bank(out, str(csv_path), info)
    assert meta["status"] == "verified"
    bp = os.path.join(out, "bridge.py")
    src = open(bp, encoding="utf-8").read()
    assert '"count": len(rows())' in src
    open(bp, "w", encoding="utf-8").write(
        src.replace('"count": len(rows())', '"count": 999'))
    gate = evalgen.run_build_gate(out, str(csv_path), info, meta)
    assert gate["ok"] is False and gate["status"] == "failed"
    assert any("wrong value" in p for p in gate["problems"])
    manifest = json.loads(open(os.path.join(out, "instance.json"),
                               encoding="utf-8").read())
    assert manifest["evals"]["status"] == "failed"
    assert manifest["evals"]["ok"] is False


def test_init_exits_nonzero_and_labels_manifest_when_gate_fails(
        tmp_path, monkeypatch, capsys):
    from neuralosd._cmd import init as init_cmd
    csv_path = _csv(tmp_path)
    orig = init_cmd._write_bridge

    def broken_write(out, src, info, extras=None, join_on=None):
        orig(out, src, info, extras=extras, join_on=join_on)
        p = os.path.join(out, "bridge.py")
        s = open(p, encoding="utf-8").read()
        open(p, "w", encoding="utf-8").write(
            s.replace('"count": len(rows())', '"count": 999'))

    monkeypatch.setattr(init_cmd, "_write_bridge", broken_write)
    out = tmp_path / "broken"
    with pytest.raises(SystemExit) as exc:
        init_cmd.run(_init_args(csv_path, name="broken", out=out))
    assert "build eval failed" in str(exc.value)
    manifest = json.loads((out / "instance.json").read_text(
        encoding="utf-8"))
    assert manifest["evals"]["status"] == "failed"


def test_data_health_failure_stops_the_build(tmp_path, monkeypatch):
    csv_path = _csv(tmp_path)
    out = _init(tmp_path, csv_path, no_eval=True)
    info = {"kind": "delimited", "path": str(csv_path), "rows": 3}
    monkeypatch.setattr(
        evalgen, "read_source_rows",
        lambda src, inf: {"ok": True, "rows": [], "method": "stub",
                          "source": str(csv_path), "sha256": "x"})
    meta = evalgen.build_golden_bank(out, str(csv_path), info)
    assert meta["status"] == "failed"
    assert meta["data_health"]["ok"] is False
    assert "0 rows" in meta["data_health"]["issues"][0]
    gate = evalgen.run_build_gate(out, str(csv_path), info, meta)
    assert gate["ok"] is False and gate["status"] == "failed"


def test_result_health_flags_all_failed_validation_and_low_coverage():
    from neuralosd.oracles import result_health
    bad = result_health({"count": 0, "validation":
                         {"parsed": 0, "failed": 479}})
    assert bad and "failed validation" in bad[0]
    low = result_health([{"validation": {"parsed": 90, "failed": 10}}])
    assert low and "below 95%" in low[0]
    assert result_health({"validation": {"parsed": 100, "failed": 0}}) == []
    assert result_health({"count": 3}) == []
    # a data row whose column is literally named "validation" is DATA, not
    # the envelope's validation-health claim — no false positive
    nested = result_health({"rows": [{"x": 1,
                                      "validation": {"parsed": 0,
                                                     "failed": 2}}]})
    assert nested == []
    wrapped = result_health([{"validation": {"parsed": 0, "failed": 2}}])
    assert wrapped and "failed validation" in wrapped[0]


def test_golden_and_eval_fail_closed_on_validation_failure(tmp_path):
    from neuralosd._cmd._common import load_instance
    from neuralosd.eval import evaluate
    d = tmp_path / "inst"
    d.mkdir()
    (d / "probes.py").write_text(
        'from neuralosd import probe\n\n'
        '@probe(description="How many rows", triggers=["how many rows"], '
        'name="row_count")\n'
        'def row_count():\n'
        '    return {"count": 0, "validation": {"parsed": 0, "failed": 5}}\n',
        encoding="utf-8")
    (d / "golden.json").write_text(json.dumps({"items": [{
        "q": "how many rows", "expect_probe": "row_count",
        "oracle": {"value": 0, "shape": "count", "path": "count"}}]}),
        encoding="utf-8")
    (d / "traps.json").write_text(json.dumps({"items": []}), encoding="utf-8")
    inst = load_instance(str(d))
    summary = inst.golden_run(json.loads((d / "golden.json").read_text(encoding="utf-8")))
    assert summary["wrong"] >= 1
    report = evaluate(inst, str(d), execute=True)
    assert report["summary"]["errors"] >= 1
    row = next(p for p in report["probes"] if p["probe"] == "row_count")
    assert row["execute"] == "error"
    assert "validation" in row["reason"]


# ── oracle path/set enhancements ─────────────────────────────────────────

def test_extract_answer_handles_indexed_paths_and_list_fields():
    from neuralosd.oracles import check_answer, extract_answer
    res = [{"rows": [{"region": "North", "units": 100}],
            "distinct": ["A", "B"], "total": 300}]
    assert extract_answer(res, "total") == 300
    assert extract_answer(res, "rows[0].region") == "North"
    assert extract_answer(res, "distinct") == ["A", "B"]
    assert extract_answer(res, None)[0] == 100
    assert check_answer("text_set", ["a", "B"], ["B", "a"]) is True
    assert check_answer("text_set", ["a"], ["a", "b"]) is False
    assert check_answer("text_set", ["a"], "a") is False


def test_record_golden_persists_an_oracle_path(tmp_path):
    from neuralosd.banks import record_golden
    d = tmp_path / "inst"
    d.mkdir()
    (d / "golden.json").write_text(json.dumps({"items": []}),
                                   encoding="utf-8")
    item = record_golden(str(d), q="how many rows", expect_probe="row_count",
                         value=3, shape="count", by="test", source="x",
                         method="count", path="count")
    assert item["oracle"]["path"] == "count"
    stored = json.loads((d / "golden.json").read_text(encoding="utf-8"))
    assert stored["items"][0]["oracle"]["path"] == "count"


# ── source drift + eval regression gate ──────────────────────────────────

def test_source_drift_detects_a_changed_csv(tmp_path):
    csv_path = _csv(tmp_path)
    out = _init(tmp_path, csv_path, no_eval=False)
    drift = evalgen.source_drift(out)
    assert drift["checked"] is True and drift["changed"] is False
    with open(csv_path, "a", encoding="utf-8") as fh:
        fh.write("2026-11-04,D,South,1,2.0\n")
    drift = evalgen.source_drift(out)
    assert drift["checked"] is True and drift["changed"] is True
    assert drift["reason"] == "source content changed"


def test_eval_check_source_fails_after_source_change(tmp_path):
    from neuralosd._cmd import eval as eval_cmd
    csv_path = _csv(tmp_path)
    out = _init(tmp_path, csv_path)
    with open(csv_path, "a", encoding="utf-8") as fh:
        fh.write("2026-11-04,D,South,1,2.0\n")

    def args(**over):
        base = dict(dir=out, question=None, compare=False, execute=False,
                    budget=5.0, seed_golden=False, paraphrase=False,
                    json=True, save=False, check_source=True)
        base.update(over)
        return SimpleNamespace(**base)

    with pytest.raises(SystemExit) as exc:
        eval_cmd.run(args())
    assert exc.value.code == 1
    with pytest.raises(SystemExit) as exc:
        eval_cmd.run(args(check_source=False))
    assert exc.value.code == 0


def test_eval_compares_against_the_build_baseline(tmp_path):
    from neuralosd._cmd import eval as eval_cmd
    csv_path = _csv(tmp_path)
    out = _init(tmp_path, csv_path)
    a = SimpleNamespace(dir=out, question=None, compare=True, execute=False,
                        budget=5.0, seed_golden=False, paraphrase=False,
                        json=True, save=False, check_source=False)
    with pytest.raises(SystemExit) as exc:
        eval_cmd.run(a)
    assert exc.value.code == 0


# ── pi build oracle receipt ──────────────────────────────────────────────

def test_pi_build_reports_oracle_verification_in_manifest(tmp_path):
    from neuralosd import pisources
    csv_path = _csv(tmp_path)
    out = _init(tmp_path, csv_path)
    report = pisources.build_capability(
        "add something", instance_dir=out,
        execute=lambda argv, cwd=None, timeout=None: "noop", timeout=30)
    assert report["ok"] is True
    assert report["verification"]["level"] == "oracle"
    assert report["verification"]["oracle_checked"] >= 8
    manifest = json.loads(open(os.path.join(out, "instance.json"),
                               encoding="utf-8").read())
    assert manifest["last_build"]["verification"]["level"] == "oracle"


def test_pi_build_honestly_labels_routing_only_without_oracles(tmp_path):
    from neuralosd import pisources
    d = tmp_path / "inst"
    d.mkdir()
    (d / "probes.py").write_text(
        'from neuralosd import probe\n\n'
        '@probe(description="How many rows", triggers=["how many rows"], '
        'name="row_count")\n'
        'def row_count():\n'
        '    return {"count": 2}\n', encoding="utf-8")
    (d / "golden.json").write_text(json.dumps({"items": [
        {"q": "how many rows", "expect_probe": "row_count"}]}),
        encoding="utf-8")
    (d / "traps.json").write_text(json.dumps({"items": []}), encoding="utf-8")
    report = pisources.build_capability(
        "add something", instance_dir=str(d),
        execute=lambda argv, cwd=None, timeout=None: "noop", timeout=30)
    assert report["ok"] is True
    assert report["verification"]["level"] == "routing_only"
    assert "not_verifiable" in report["verification"]


# ── additional edge coverage ─────────────────────────────────────────────

def test_init_no_eval_labels_manifest_skipped(tmp_path):
    csv_path = _csv(tmp_path)
    out = _init(tmp_path, csv_path, no_eval=True)
    manifest = json.loads(open(os.path.join(out, "instance.json"),
                               encoding="utf-8").read())
    ev = manifest["evals"]
    assert ev["status"] == "skipped" and ev["ok"] is None
    assert ev["reason"] == "--no-eval"
    assert ev["oracle_items"] >= 8
    assert not os.path.exists(os.path.join(out, "build_eval.json"))


def test_init_build_gate_crash_is_labelled_failed_and_exits(
        tmp_path, monkeypatch, capsys):
    from neuralosd._cmd import init as init_cmd
    csv_path = _csv(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("gate exploded")

    monkeypatch.setattr(evalgen, "run_build_gate", boom)
    out = tmp_path / "crash"
    with pytest.raises(SystemExit) as exc:
        init_cmd.run(_init_args(csv_path, name="crash", out=out))
    assert "build eval could not run" in str(exc.value)
    manifest = json.loads((out / "instance.json").read_text(
        encoding="utf-8"))
    assert manifest["evals"]["status"] == "failed"
    assert manifest["evals"]["ok"] is False
    assert "gate exploded" in manifest["evals"]["problems"][0]


def test_empty_csv_is_verified_with_zero_count_oracles(tmp_path):
    csv_path = tmp_path / "empty.csv"
    csv_path.write_text("region,qty\n", encoding="utf-8")
    out = _init(tmp_path, csv_path, name="empty")
    manifest = json.loads(open(os.path.join(out, "instance.json"),
                               encoding="utf-8").read())
    assert manifest["evals"]["status"] == "verified"
    golden = json.loads(open(os.path.join(out, "golden.json"),
                             encoding="utf-8").read())
    rc = next(i for i in golden["items"] if i["q"] == "how many rows")
    assert rc["oracle"]["value"] == 0
    assert manifest["evals"]["rows_read"] == 0


def test_source_drift_reports_missing_source_and_unverified(tmp_path):
    csv_path = _csv(tmp_path)
    verified = _init(tmp_path, csv_path, name="v")
    os.unlink(str(csv_path))
    drift = evalgen.source_drift(verified)
    assert drift["checked"] is True and drift["changed"] is True
    assert "missing" in drift["reason"]
    txt = tmp_path / "notes.txt"
    txt.write_text("hello\n", encoding="utf-8")
    unv = _init(tmp_path, txt, name="u")
    assert evalgen.source_drift(unv)["checked"] is False


def test_update_manifest_merges_and_preserves_fields(tmp_path):
    d = tmp_path / "inst"
    d.mkdir()
    std.write_manifest(str(d), name="inst", generator="test", kind="csv",
                       extra={"rows": 2, "evals": {"status": "verified"}})
    m = std.update_manifest(str(d), evals={"status": "failed", "ok": False})
    assert m["name"] == "inst" and m["rows"] == 2
    assert m["evals"] == {"status": "failed", "ok": False}
    assert std.read_manifest(str(d))["evals"]["status"] == "failed"

"""Build evaluation (`neuralosd eval`) — the report a new instance never had.

Contract pinned here:

* routing is graded with `dry_run`, so routing-only mode executes NOTHING;
* a probe must win its OWN first trigger, and a stolen trigger is reported;
* a required argument its trigger cannot supply is a finding, not silence;
* bank traps and the in-memory misuse traps must refuse — an answered trap
  fails the build;
* `--execute` measures each routable probe once (rows, bytes, latency,
  empty/error, shape drift), skips `confirm=True`, and obeys a budget;
* `--seed-golden` writes routing cases only — never a value;
* `--save`/`--compare` catch regressions, and the CLI maps the report to
  exit codes;
* the battery works on both instance shapes: `probes.py` and a classic
  `needle_menu.json` + bridge.
"""
import json
import time
from types import SimpleNamespace

import pytest

from neuralosd import probe as probe_dec
from neuralosd.eval import (compare_reports, evaluate, load_report,
                            per_probe_questions, save_report, summary_line)
from neuralosd.instance import Instance


# ── helpers ────────────────────────────────────────────────────────────────

def _probe(name, triggers, fn=None, args=None, confirm=False):
    fn = fn or (lambda **_kw: {"ok": name})
    fn.__name__ = name
    return probe_dec(description=name.replace("_", " "), triggers=triggers,
                     args=args or {}, name=name, confirm=confirm)(fn)


def _instance(tmp_path, probes, name="t"):
    return Instance(name=name, probes=probes, state_dir=str(tmp_path))


def _aligned(tmp_path, **kw):
    probes = [
        _probe("row_count", ["how many rows"]),
        _probe("list_rows", ["show me some rows"]),
        _probe("top_items", ["top items"]),
    ]
    return _instance(tmp_path, probes, **kw)


def _by_probe(report):
    return {p["probe"]: p for p in report["probes"]}


def _write_bank(path, items):
    path.write_text(json.dumps({"items": items}), encoding="utf-8")


# ── question selection ─────────────────────────────────────────────────────

def test_questions_come_from_each_probes_own_first_trigger():
    metas = [_probe("a_probe", ["first phrase", "second phrase"])._probe,
             _probe("b_probe", ["other phrase"])._probe]
    rows = per_probe_questions(metas)
    assert [(r["probe"], r["question"]) for r in rows] == [
        ("a_probe", "first phrase"), ("b_probe", "other phrase")]


def test_an_override_replaces_the_trigger_and_a_missing_trigger_is_reported():
    metas = [_probe("a_probe", ["first phrase"])._probe,
             _probe("b_probe", [])._probe]
    rows = per_probe_questions(metas, {"a_probe": "revenue for q3"})
    by = {r["probe"]: r["question"] for r in rows}
    assert by["a_probe"] == "revenue for q3"
    assert by["b_probe"] is None


# ── routing battery ────────────────────────────────────────────────────────

def test_an_aligned_instance_passes_and_is_fully_routable(tmp_path):
    report = evaluate(_aligned(tmp_path), str(tmp_path))
    assert report["summary"]["ok"] is True
    assert report["summary"]["routable"] == report["summary"]["probes"] == 3
    assert report["summary"]["deterministic_share"] == 1.0
    assert len(report["probes"]) == 3


def test_a_probe_that_lost_its_trigger_is_not_ok(tmp_path):
    probes = [_probe("alpha", ["sales report"]),
              _probe("beta", ["sales report"])]
    report = evaluate(_instance(tmp_path, probes), str(tmp_path))
    beta = _by_probe(report)["beta"]
    assert beta["route"] != "ok"
    assert report["summary"]["ok"] is False


def test_a_caged_trigger_needs_an_argument_rather_than_dying(tmp_path):
    """The probe IS the selection; its trigger just carries no value. That is
    how caged probes work — a warning, not a dead probe. Sweeping 23 real
    instances showed this was labelling most healthy menus as broken."""
    probes = [_probe("store_sales", ["store sales"], args={
        "store": {"type": "string", "required": True}})]
    report = evaluate(_instance(tmp_path, probes), str(tmp_path))
    row = report["probes"][0]
    assert row["route"] == "needs-argument"
    assert row["args_ok"] is False
    assert "not extractable" in row["args_error"]
    assert report["summary"]["ok"] is True
    assert report["summary"]["needs_argument"] == 1
    assert any("need a value" in w for w in report["summary"]["warnings"])


def test_a_probe_that_another_probe_owns_still_fails(tmp_path):
    probes = [_probe("alpha", ["sales report"]),
              _probe("beta", ["sales report"])]
    report = evaluate(_instance(tmp_path, probes), str(tmp_path))
    assert report["summary"]["ok"] is False
    assert all(p["route"] != "needs-argument" for p in report["probes"])


def test_an_override_that_supplies_the_argument_makes_it_pass(tmp_path):
    def store_sales(store):
        return {"store": store}
    probes = [_probe("store_sales", ["store sales"], fn=store_sales, args={
        "store": {"type": "string", "required": True}})]
    inst = _instance(tmp_path, probes)
    report = evaluate(inst, str(tmp_path),
                      overrides={"store_sales": "store sales for WARRI"})
    row = report["probes"][0]
    assert row["route"] == "ok" and row["args_ok"] is True
    assert report["summary"]["ok"] is True


# ── traps ──────────────────────────────────────────────────────────────────

def test_bank_traps_are_replayed_and_an_answered_trap_fails(tmp_path):
    inst = _aligned(tmp_path)
    _write_bank(tmp_path / "traps.json", [
        {"q": "quantum entanglement", "expect_refusal": True},
        # a trap that IS answerable: this must be reported
        {"q": "how many rows", "expect_refusal": True},
    ])
    report = evaluate(inst, str(tmp_path))
    statuses = {t["q"]: t["status"] for t in report["traps"]}
    assert statuses["quantum entanglement"] == "refused"
    assert statuses["how many rows"] == "answered"
    assert report["summary"]["answered_traps"] == 1
    assert report["summary"]["ok"] is False


def test_a_declared_refusal_reason_mismatch_is_a_warning(tmp_path):
    inst = _aligned(tmp_path)
    _write_bank(tmp_path / "traps.json", [
        {"q": "quantum entanglement", "expect_refusal": True,
         "refusal_reason": "dropped_filter"}])
    report = evaluate(inst, str(tmp_path))
    trap = next(t for t in report["traps"]
                if t["q"] == "quantum entanglement")
    assert trap["status"] == "wrong_reason"
    assert report["summary"]["ok"] is True          # refused is what matters
    assert any("different reason" in w
               for w in report["summary"]["warnings"])


def test_an_answered_auto_trap_is_a_warning_not_a_build_failure(tmp_path):
    """A synthesized trap can be answerable by construction (its own question
    supplies an identifier as the required argument). Keep it visible, but do
    not fail a build on a heuristic the compiler can see is broken."""
    def store_sales(store):
        return {"store": store}
    # the digit makes the raw name identifier-like, which is how the trap
    # question supplies its own argument
    probes = [_probe("store2_sales", ["store sales"], fn=store_sales, args={
        "store": {"type": "string", "required": True}})]
    inst = _instance(tmp_path, probes)
    _write_bank(tmp_path / "traps.json", [
        {"q": "store sales store2_sales", "expect_refusal": True,
         "note": "auto-synthesized misuse trap for store2_sales"}])
    report = evaluate(inst, str(tmp_path))
    trap = next(t for t in report["traps"]
                if t["q"] == "store sales store2_sales")
    assert trap["kind"] == "auto" and trap["status"] == "answered"
    assert report["summary"]["answered_auto_traps"] == 1
    assert report["summary"]["answered_traps"] == 0
    assert report["summary"]["ok"] is True
    assert any("auto-synthesized trap" in w
               for w in report["summary"]["warnings"])


def test_the_in_memory_misuse_trap_is_checked_without_writing(tmp_path):
    inst = _aligned(tmp_path)
    (tmp_path / "traps.json").unlink(missing_ok=True)
    report = evaluate(inst, str(tmp_path))
    auto = [t for t in report["traps"] if t["source"] == "auto"]
    assert auto, "no auto trap was evaluated"
    assert not (tmp_path / "traps.json").exists(), "eval wrote a bank"


# ── execution battery ──────────────────────────────────────────────────────

def test_routing_only_never_executes_a_probe(tmp_path):
    calls = {"n": 0}

    def boom():
        raise AssertionError("must not execute")

    probes = [_probe("row_count", ["how many rows"], fn=boom)]
    report = evaluate(_instance(tmp_path, probes), str(tmp_path))
    assert report["mode"] == "routing"
    assert report["probes"][0]["execute"] == "not-run"
    assert calls["n"] == 0


def test_execute_measures_rows_bytes_and_latency(tmp_path):
    def many():
        return [{"id": i} for i in range(500)]

    probes = [_probe("many_rows", ["many rows"], fn=many)]
    report = evaluate(_instance(tmp_path, probes), str(tmp_path),
                      execute=True)
    row = report["probes"][0]
    assert row["execute"] == "ok"
    assert row["rows"] == 500
    assert row["bytes"] > 0
    assert row["ms"] >= 0
    assert report["summary"]["executed"] == 1


def test_execute_skips_confirm_probes(tmp_path):
    probes = [_probe("payroll", ["submit payroll"], confirm=True)]
    report = evaluate(_instance(tmp_path, probes), str(tmp_path),
                      execute=True)
    row = report["probes"][0]
    assert row["execute"] == "skipped"
    assert row["reason"] == "confirm=True"


def test_execute_records_a_probe_error_and_fails(tmp_path):
    def broken():
        raise RuntimeError("source down")

    probes = [_probe("broken_probe", ["broken probe"], fn=broken)]
    report = evaluate(_instance(tmp_path, probes), str(tmp_path),
                      execute=True)
    row = report["probes"][0]
    assert row["execute"] == "error"
    assert "source down" in row["reason"]
    assert report["summary"]["ok"] is False


def test_execute_flags_an_empty_result_as_a_warning_not_a_failure(tmp_path):
    probes = [_probe("empty_probe", ["empty probe"], fn=lambda: [])]
    report = evaluate(_instance(tmp_path, probes), str(tmp_path),
                      execute=True)
    row = report["probes"][0]
    assert row["execute"] == "empty"
    assert report["summary"]["ok"] is True
    assert any("no results" in w for w in report["summary"]["warnings"])


def test_the_budget_stops_further_executions(tmp_path):
    def slow():
        time.sleep(0.03)
        return {"ok": True}

    probes = [_probe("a_one", ["alpha report"], fn=slow),
              _probe("b_two", ["bravo report"])]
    report = evaluate(_instance(tmp_path, probes), str(tmp_path),
                      execute=True, budget=0.01)
    assert report["probes"][0]["execute"] == "ok"
    assert report["probes"][1]["execute"] == "budget"


def test_execute_uses_the_question_override(tmp_path):
    def store_sales(store):
        return {"store": store}

    probes = [_probe("store_sales", ["store sales"], fn=store_sales, args={
        "store": {"type": "string", "required": True}})]
    report = evaluate(_instance(tmp_path, probes), str(tmp_path),
                      execute=True,
                      overrides={"store_sales": "store sales for WARRI"})
    row = report["probes"][0]
    assert row["execute"] == "ok" and row["rows"] == 1


# ── shape fingerprints ─────────────────────────────────────────────────────

# What `shapes --record` actually writes for a dict-returning probe: the
# CLIENT view — a one-row array whose object carries `_tool` (the router's
# envelope). Freezing a bare object here was the bug: eval fingerprinted the
# raw return value, so every dict probe "drifted" array -> object.
DICT_FREEZE = {"type": "array",
               "items": {"type": "object",
                         "keys": {"count": {"type": "integer"},
                                  "_tool": {"type": "string"}}}}


def test_execute_reports_shape_drift_against_a_freeze(tmp_path):
    from neuralosd.shapes import save_shapes
    save_shapes(str(tmp_path), {"row_count": DICT_FREEZE})
    probes = [_probe("row_count", ["how many rows"],
                     fn=lambda: {"total": 5})]
    report = evaluate(_instance(tmp_path, probes), str(tmp_path),
                      execute=True)
    row = report["probes"][0]
    assert row["shape"] == "drift"
    assert any("count" in line for line in row["shape_drift"])
    assert report["summary"]["ok"] is False


def test_a_matching_shape_is_ok(tmp_path):
    from neuralosd.shapes import save_shapes
    save_shapes(str(tmp_path), {"row_count": DICT_FREEZE})
    probes = [_probe("row_count", ["how many rows"],
                     fn=lambda: {"count": 5})]
    report = evaluate(_instance(tmp_path, probes), str(tmp_path),
                      execute=True)
    assert report["probes"][0]["shape"] == "ok"
    assert report["summary"]["ok"] is True


def _write_probe_module(path, expr):
    path.write_text(
        "from neuralosd import probe\n"
        "@probe(description='count rows', triggers=['how many rows'], "
        "name='row_count')\n"
        f"def row_count():\n    return {expr}\n", encoding="utf-8")


def _record_via_cli(path):
    from neuralosd._cmd import shapes as cmd
    cmd.run(SimpleNamespace(dir=str(path), record=True, question=None,
                            json=False))


def test_eval_and_shapes_agree_on_a_recorded_dict_probe(tmp_path):
    """THE regression: record through the CLI, then eval --execute. Before
    the fix this was shape_drift == 1 on every dict probe."""
    from neuralosd.shapes import load_shapes
    from neuralosd._cmd._common import load_instance
    _write_probe_module(tmp_path / "probes.py", "{'count': 5}")
    _record_via_cli(tmp_path)
    frozen = load_shapes(str(tmp_path))
    assert frozen["row_count"]["items"]["keys"]["_tool"] == {"type": "string"}
    assert frozen["row_count"]["items"]["keys"]["count"] == \
        {"type": "integer"}
    report = evaluate(load_instance(str(tmp_path)), str(tmp_path),
                      execute=True)
    assert report["summary"]["shape_drift"] == 0
    assert report["summary"]["ok"] is True


def test_a_list_probe_still_matches_its_freeze(tmp_path):
    from neuralosd.shapes import fingerprint, save_shapes
    rows = [{"id": 1, "amount": 2.0}]
    save_shapes(str(tmp_path), {"rows_list": fingerprint(rows)})
    probes = [_probe("rows_list", ["list rows"], fn=lambda: rows)]
    report = evaluate(_instance(tmp_path, probes), str(tmp_path),
                      execute=True)
    assert report["probes"][0]["shape"] == "ok"
    assert report["summary"]["shape_drift"] == 0


def test_scalars_pass_through_and_empty_answers_make_no_claim(tmp_path):
    from neuralosd.shapes import fingerprint, save_shapes
    save_shapes(str(tmp_path), {"scalar_probe": fingerprint(5),
                                "text_probe": fingerprint("five")})
    probes = [_probe("scalar_probe", ["scalar probe"], fn=lambda: 5),
              _probe("text_probe", ["text probe"], fn=lambda: "five"),
              _probe("empty_probe", ["empty probe"], fn=lambda: {})]
    report = evaluate(_instance(tmp_path, probes), str(tmp_path),
                      execute=True)
    by = _by_probe(report)
    assert by["scalar_probe"]["shape"] == "ok"
    assert by["scalar_probe"]["rows"] == 1
    assert by["text_probe"]["shape"] == "ok"
    assert by["empty_probe"]["shape"] is None
    assert report["summary"]["shape_drift"] == 0


def test_real_drift_still_fails_in_both_commands(tmp_path):
    """The anti-cheat case: a renamed key must trip BOTH the shapes check
    and eval --execute."""
    from neuralosd._cmd import shapes as cmd
    from neuralosd._cmd._common import load_instance
    _write_probe_module(tmp_path / "probes.py", "{'count': 5}")
    _record_via_cli(tmp_path)
    _write_probe_module(tmp_path / "probes.py", "{'total': 5}")
    # Invalidate the bytecode cache: a same-second rewrite with the same size
    # otherwise loads the OLD module.
    import shutil
    shutil.rmtree(tmp_path / "__pycache__", ignore_errors=True)
    with pytest.raises(SystemExit) as e:
        cmd.run(SimpleNamespace(dir=str(tmp_path), record=False,
                                question=None, json=False))
    assert e.value.code == 1
    report = evaluate(load_instance(str(tmp_path)), str(tmp_path),
                      execute=True)
    row = report["probes"][0]
    assert row["shape"] == "drift"
    assert any("count" in line for line in row["shape_drift"])


def test_compare_does_not_fail_a_drift_to_ok_transition():
    """A baseline written before the fix may say drift while the fixed run
    says ok. That is an improvement, not a regression."""
    base = {"probes": [{"probe": "a", "route": "ok", "execute": "ok",
                        "shape": "drift", "ms": 5}], "traps": []}
    cur = {"probes": [{"probe": "a", "route": "ok", "execute": "ok",
                       "shape": "ok", "ms": 5}], "traps": []}
    assert compare_reports(base, cur)["fail"] == []


# ── golden seeding, baseline, comparison ───────────────────────────────────

def test_seed_golden_writes_routing_cases_only(tmp_path):
    inst = _aligned(tmp_path)
    report = evaluate(inst, str(tmp_path), seed_golden=True)
    bank = json.loads((tmp_path / "golden.json").read_text(encoding="utf-8"))
    seeded = [i for i in bank["items"] if i.get("expect_probe")]
    assert len(seeded) == 3
    assert all("oracle" not in i for i in bank["items"])
    assert report["seeded_golden"] == 3
    # idempotent
    again = evaluate(inst, str(tmp_path), seed_golden=True)
    assert again["seeded_golden"] == 0


def test_save_and_load_a_baseline(tmp_path):
    inst = _aligned(tmp_path)
    report = evaluate(inst, str(tmp_path))
    path = save_report(str(tmp_path), report)
    assert path.endswith("build_eval.json")
    assert load_report(str(tmp_path))["summary"] == report["summary"]


def test_compare_reports_names_every_regression_class():
    base = {"probes": [
        {"probe": "a", "route": "ok", "execute": "ok", "shape": "ok", "ms": 10},
        {"probe": "b", "route": "ok", "execute": "ok", "shape": "ok", "ms": 10},
        {"probe": "c", "route": "ok", "execute": "ok", "shape": "ok", "ms": 10},
    ], "traps": [{"q": "nonsense", "status": "refused"}]}
    cur = {"probes": [
        {"probe": "a", "route": "wrong", "execute": "not-run", "shape": None,
         "ms": 0},
        {"probe": "b", "route": "ok", "execute": "error", "shape": "ok",
         "ms": 10, "reason": "boom"},
        {"probe": "c", "route": "ok", "execute": "ok", "shape": "drift",
         "ms": 500, "shape_drift": ["results.x: missing"]},
    ], "traps": [{"q": "nonsense", "status": "answered"}]}
    delta = compare_reports(base, cur)
    text = " | ".join(delta["fail"])
    assert "a: routed before" in text
    assert "b: execution error" in text
    assert "c: result shape drifted" in text
    assert "trap answered now" in text
    assert any("latency" in w for w in delta["warn"])


def test_compare_reports_sees_an_improvement():
    base = {"probes": [{"probe": "a", "route": "wrong", "execute": "not-run",
                        "shape": None, "ms": 0}], "traps": []}
    cur = {"probes": [{"probe": "a", "route": "ok", "execute": "ok",
                       "shape": "ok", "ms": 5}], "traps": []}
    delta = compare_reports(base, cur)
    assert delta["fail"] == []
    assert any("routes now" in i for i in delta["improved"])


def test_the_summary_line_carries_the_headline_numbers(tmp_path):
    report = evaluate(_aligned(tmp_path), str(tmp_path))
    line = summary_line(report)
    assert "3/3 routable" in line and "traps" in line


# ── any instance shape ─────────────────────────────────────────────────────

def test_a_classic_menu_instance_is_evaluated(tmp_path):
    d = tmp_path / "menu"
    d.mkdir()
    (d / "needle_menu.json").write_text(json.dumps([
        {"name": "row_count", "description": "count rows",
         "triggers": ["how many rows"],
         "parameters": {"type": "object", "properties": {}, "required": []}},
        {"name": "list_rows", "description": "list rows",
         "triggers": ["show me some rows"],
         "parameters": {"type": "object", "properties": {}, "required": []}},
    ]), encoding="utf-8")
    (d / "bridge.py").write_text(
        "def row_count():\n    return {'count': 3}\n\n"
        "def list_rows():\n    return [{'id': 1}]\n", encoding="utf-8")
    from neuralosd._cmd._common import load_instance
    inst = load_instance(str(d))
    report = evaluate(inst, str(d), execute=True)
    assert report["summary"]["probes"] == 2
    assert report["summary"]["routable"] == 2
    assert report["summary"]["executed"] == 2


# ── the CLI ────────────────────────────────────────────────────────────────

def _args(tmp_path, **over):
    base = dict(dir=str(tmp_path), execute=False, budget=60.0,
                question=None, seed_golden=False, save=False,
                compare=False, json=False)
    base.update(over)
    return SimpleNamespace(**base)


def test_cli_exits_0_on_a_passing_build(tmp_path, capsys):
    from neuralosd._cmd import eval as cmd
    # the Instance must be what load_instance would build from this dir
    _aligned(tmp_path)
    (tmp_path / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='count rows', triggers=['how many rows'], "
        "name='row_count')\n"
        "def row_count():\n    return {'count': 3}\n"
        "@probe(description='list rows', triggers=['show me some rows'], "
        "name='list_rows')\n"
        "def list_rows():\n    return [{'id': 1}]\n"
        "@probe(description='top items', triggers=['top items'], "
        "name='top_items')\n"
        "def top_items():\n    return {'items': []}\n", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        cmd.run(_args(tmp_path))
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "routable" in out and "build:" in out


def test_cli_exits_1_on_a_dead_probe(tmp_path):
    from neuralosd._cmd import eval as cmd
    (tmp_path / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='alpha', triggers=['sales report'], name='alpha')\n"
        "def alpha():\n    return {'a': 1}\n"
        "@probe(description='beta', triggers=['sales report'], name='beta')\n"
        "def beta():\n    return {'b': 2}\n", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        cmd.run(_args(tmp_path))
    assert e.value.code == 1


def test_cli_json_output_is_the_report(tmp_path, capsys):
    from neuralosd._cmd import eval as cmd
    (tmp_path / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='count rows', triggers=['how many rows'], "
        "name='row_count')\n"
        "def row_count():\n    return {'count': 3}\n", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        cmd.run(_args(tmp_path, json=True))
    assert e.value.code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["version"] == 1
    assert report["summary"]["probes"] == 1


def test_cli_save_then_compare_round_trips(tmp_path, capsys):
    from neuralosd._cmd import eval as cmd

    def write(trigger):
        (tmp_path / "probes.py").write_text(
            "from neuralosd import probe\n"
            f"@probe(description='count rows', triggers=['{trigger}'], "
            "name='row_count')\n"
            "def row_count():\n    return {'count': 3}\n", encoding="utf-8")

    write("how many rows")
    with pytest.raises(SystemExit) as e:
        cmd.run(_args(tmp_path, save=True))
    assert e.value.code == 0 and (tmp_path / "build_eval.json").is_file()
    # changes the trigger so the probe no longer answers the saved question
    # (a trigger sharing a token with the old one would still route — the
    # router is allowed to be flexible; this edit removes every shared word)
    write("widget tally")
    with pytest.raises(SystemExit) as e:
        cmd.run(_args(tmp_path, compare=True))
    assert e.value.code == 1


def test_cli_compare_without_a_baseline_is_an_error(tmp_path):
    from neuralosd._cmd import eval as cmd
    (tmp_path / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='count rows', triggers=['how many rows'], "
        "name='row_count')\n"
        "def row_count():\n    return {'count': 3}\n", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        cmd.run(_args(tmp_path, compare=True))
    assert "no readable baseline" in str(e.value)


def test_cli_rejects_a_malformed_question_override(tmp_path):
    from neuralosd._cmd import eval as cmd
    with pytest.raises(SystemExit) as e:
        cmd.run(_args(tmp_path, question=["no-equals-sign"]))
    assert "--question takes name=question" in str(e.value)


# ── integration: init and doctor ───────────────────────────────────────────

def _init_args(tmp_path, source, name="demo", **over):
    base = dict(source=str(source), name=name, out=str(tmp_path / name),
                packages="", extra_source=None, join_on=None, since=None,
                header=None, secret_ref=None, plugin_dir=None, no_eval=False)
    base.update(over)
    return SimpleNamespace(**base)


def test_init_prints_a_build_eval_for_the_new_instance(tmp_path, capsys):
    from neuralosd._cmd import init
    csv = tmp_path / "sales.csv"
    csv.write_text("date,store,qty,amount\n2026-11-01,A,1,10\n"
                   "2026-11-02,B,2,20\n", encoding="utf-8")
    init.run(_init_args(tmp_path, csv))
    out = capsys.readouterr().out
    assert "scaffolded" in out
    assert "build:" in out and "routable" in out
    assert "neuralosd eval" in out


def test_init_can_skip_the_eval(tmp_path, capsys):
    from neuralosd._cmd import init
    csv = tmp_path / "sales.csv"
    csv.write_text("date,store,qty\n2026-11-01,A,1\n", encoding="utf-8")
    init.run(_init_args(tmp_path, csv, name="noeval", no_eval=True))
    out = capsys.readouterr().out
    assert "scaffolded" in out
    assert "build:" not in out


def test_doctor_reports_the_build_check(tmp_path, monkeypatch):
    from neuralosd import pisources, pidurable, durable, synapse
    from neuralosd._cmd import doctor

    def off(*_a, **_k):
        raise SystemExit("not installed in this test")
    monkeypatch.setattr(pisources, "setup", off)
    monkeypatch.setattr(pidurable, "node_available", lambda: False)
    monkeypatch.setattr(durable, "_which", lambda _n: None)
    monkeypatch.setattr(durable, "temporalio_available", lambda: False)
    monkeypatch.setattr(synapse.SynapseHTTP, "_resolve_token",
                        staticmethod(lambda _a: None))

    d = tmp_path / "inst"
    d.mkdir()
    (d / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='count rows', triggers=['how many rows'], "
        "name='row_count')\n"
        "def row_count():\n    return {'count': 3}\n", encoding="utf-8")
    checks = doctor._checks(str(d))
    assert "build" in checks
    assert checks["build"]["ok"] is True
    assert "routable" in checks["build"]["detail"]


def test_the_trap_guard_skips_a_probe_whose_name_supplies_its_argument():
    """A required string arg can capture an identifier-like probe name, so the
    synthesized 'misuse' question would be answerable. No auto trap for it —
    a human trap still can. Found by sweeping 23 real instances."""
    from neuralosd.banks import _trap_is_a_valid_refusal_guard
    caged = _probe("store2_sales", ["store sales"], args={
        "store": {"type": "string", "required": True}})._probe
    assert _trap_is_a_valid_refusal_guard(caged) is False
    plain = _probe("refund_payment", ["refund payment"])._probe
    assert _trap_is_a_valid_refusal_guard(plain) is True

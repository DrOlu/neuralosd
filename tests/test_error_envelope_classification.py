"""Regression: a probe result field named `error` is not automatically a failure.

Only a genuine failure envelope — a non-empty error message string — fails.
Valid responses with `error: null`, `""`, `0`, a data list/dict, or whitespace
must pass golden/eval/online/write classification. Observed regression in
3.11.33/3.11.34: key-presence checks failed valid golden answers.
"""
import json

import pytest

from neuralosd import online_eval, writes
from neuralosd._cmd._common import load_instance
from neuralosd.eval import evaluate
from neuralosd.oracles import (error_message, result_error_message,
                               results_error_message)
from neuralosd.probe import probe as probe_dec
from neuralosd.router import Router, _is_error_envelope

VALID_RESULTS = [
    ("null", {"error": None, "count": 3}),
    ("empty_string", {"error": "", "count": 3}),
    ("zero", {"error": 0, "count": 3}),
    ("data_list", {"error": ["warn one", "warn two"], "count": 3}),
    ("data_dict", {"error": {"code": "DATA", "items": [1, 2]}, "count": 3}),
    ("whitespace", {"error": "   ", "count": 3}),
    ("no_key", {"count": 3}),
]
GENUINE_RESULTS = [
    ("message", {"error": "source unavailable"}),
    ("whitespace_message", {"error": "  database timeout  "}),
]


def _probe_instance(tmp_path, result):
    d = tmp_path / "inst"
    d.mkdir()
    src = (
        "from neuralosd import probe\n"
        f"_RESULT = {repr(result)}\n"
        "@probe(description='Count rows', triggers=['how many rows'], "
        "name='row_count')\n"
        "def row_count():\n"
        "    return dict(_RESULT)\n"
    )
    (d / "probes.py").write_text(src, encoding="utf-8")
    return d, load_instance(str(d))


@pytest.mark.parametrize("name,result", VALID_RESULTS)
def test_golden_passes_valid_result_with_error_data(tmp_path, name, result):
    d, inst = _probe_instance(tmp_path, result)
    summary = inst.golden_run({"items": [
        {"q": "how many rows", "expect_probe": "row_count"}]})
    assert summary["correct"] == 1, (name, summary)
    assert summary["wrong"] == 0, (name, summary)
    assert summary["failed"] == [], (name, summary)


@pytest.mark.parametrize("name,result", GENUINE_RESULTS)
def test_golden_fails_genuine_error_envelope(tmp_path, name, result):
    d, inst = _probe_instance(tmp_path, result)
    summary = inst.golden_run({"items": [
        {"q": "how many rows", "expect_probe": "row_count"}]})
    assert summary["correct"] == 0, (name, summary)
    assert summary["wrong"] == 1, (name, summary)
    assert summary["failed"] == ["how many rows"], (name, summary)


@pytest.mark.parametrize("name,result", VALID_RESULTS)
def test_router_and_verification_treat_error_data_as_answer(tmp_path, name,
                                                            result):
    d, inst = _probe_instance(tmp_path, result)
    env = inst.ask("how many rows", use_cache=False)
    assert env["mode"] == "deterministic", (name, env)
    assert env["verification"]["level"] == "execution", (name, env)
    assert env["verification"]["results_gate"] == "passed", (name, env)
    assert not _is_error_envelope(env), (name, env)


@pytest.mark.parametrize("name,result", GENUINE_RESULTS)
def test_router_marks_genuine_error_envelope(tmp_path, name, result):
    d, inst = _probe_instance(tmp_path, result)
    env = inst.ask("how many rows", use_cache=False)
    assert env["mode"] == "deterministic-error", (name, env)
    assert env["verification"]["level"] == "execution-error", (name, env)
    assert env["verification"]["results_gate"] == "error", (name, env)
    assert _is_error_envelope(env), (name, env)


@pytest.mark.parametrize("name,result", VALID_RESULTS)
def test_eval_execute_accepts_error_data_as_result(tmp_path, name, result):
    d, inst = _probe_instance(tmp_path, result)
    rep = evaluate(inst, str(d), execute=True, budget=30)
    row = next(p for p in rep["probes"] if p["probe"] == "row_count")
    assert row["execute"] == "ok", (name, row)
    assert rep["summary"]["errors"] == 0, (name, rep["summary"])
    assert rep["summary"]["ok"] is True, (name, rep["summary"])


@pytest.mark.parametrize("name,result", GENUINE_RESULTS)
def test_eval_execute_flags_genuine_error_envelope(tmp_path, name, result):
    d, inst = _probe_instance(tmp_path, result)
    rep = evaluate(inst, str(d), execute=True, budget=30)
    row = next(p for p in rep["probes"] if p["probe"] == "row_count")
    assert row["execute"] == "error", (name, row)
    assert "error envelope" in (row.get("reason") or ""), row
    assert rep["summary"]["errors"] == 1, rep["summary"]
    assert rep["summary"]["ok"] is False


def test_helper_semantics_for_error_values():
    for value in (None, "", "   ", 0, False, [], ["data"], {}, {"code": 1}):
        assert error_message(value) == "", value
    assert error_message(" boom ") == "boom"
    assert results_error_message({"error": None}) == ""
    assert results_error_message([{"error": 0}]) == ""
    assert results_error_message([{"error": ["a", "b"]}]) == ""
    assert results_error_message([{"error": ""}]) == ""
    assert results_error_message([{"count": 3}]) == ""
    assert results_error_message([{"error": "down"}]) == "down"
    assert results_error_message({"error": "down"}) == "down"
    assert result_error_message({"error": "null"}) == "null"


def test_is_error_envelope_does_not_false_positive_on_error_data():
    for result in (None, "", 0, ["a"], ["x", "y"], {"m": 1}, {}, "   "):
        env = {"results": [{"error": result, "count": 3}]}
        assert not _is_error_envelope(env), (result, env)
    assert _is_error_envelope({"results": [{"error": "boom"}]})
    assert _is_error_envelope({"error": "boom"})
    assert not _is_error_envelope({"error": ""})
    assert not _is_error_envelope({"error": None})
    assert not _is_error_envelope(
        {"mode": "deterministic", "results": [{"error": 0}]})


def test_router_cache_does_not_cache_genuine_error_but_caches_valid_data(
        tmp_path):
    state = {"n": 0}

    def flaky():
        state["n"] += 1
        if state["n"] == 1:
            return {"error": "transient failure", "count": 3}
        return {"error": None, "count": 3}

    def ok_probe():
        state["n"] += 1
        return {"error": "", "count": 3}

    p1 = probe_dec(description="flaky", triggers=["flaky rows"],
                   name="flaky")(flaky)
    p2 = probe_dec(description="ok", triggers=["ok rows"],
                   name="ok")(ok_probe)
    r = Router(probes=[p1, p2],
               cache_file=str(tmp_path / "c.json"),
               audit_file=str(tmp_path / "a.jsonl"),
               config_dir=str(tmp_path))
    first = r.ask("flaky rows", use_cache=False)
    assert first["mode"] == "deterministic-error"
    second = r.ask("flaky rows")
    assert second["mode"] == "deterministic"
    assert state["n"] == 2
    r.ask("ok rows")
    r.ask("ok rows")
    assert state["n"] == 3


def test_online_eval_does_not_call_error_data_an_execution_error():
    for value in (None, "", "   ", 0, [], ["a"], {"code": 1}):
        row = {"ts": 1.0, "probe": "row_count", "mode": "deterministic",
               "results": [{"error": value, "count": 3}],
               "verification": {"level": "execution"}}
        cls = online_eval.classify_row(row)
        assert cls["category"] != "execution_error", (value, cls)
    bad = online_eval.classify_row({
        "ts": 1.0, "probe": "row_count", "mode": "deterministic",
        "results": [{"error": "source down"}]})
    assert bad["category"] == "execution_error"


def test_write_probe_error_data_is_not_a_failed_write(tmp_path):
    def fn(**_k):
        return {"error": None, "_target": "acct-1"}

    meta = probe_dec(description="disable", triggers=["disable account"],
                     name="disable_account", write=True,
                     undo=lambda target, reason="": None)(fn)._probe
    plan = writes.plan(meta, {}, str(tmp_path), question="disable account")
    out = writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"],
                       question="disable account")
    assert out.get("applied") is True and "error" not in out

    def fn_list(**_k):
        return {"error": ["note"], "_target": "acct-2"}

    meta2 = probe_dec(description="disable", triggers=["disable account"],
                      name="disable_account2", write=True,
                      undo=lambda target, reason="": None)(fn_list)._probe
    plan2 = writes.plan(meta2, {}, str(tmp_path),
                        question="disable account")
    out2 = writes.apply(meta2, {}, str(tmp_path), plan_id=plan2["plan_id"],
                        question="disable account")
    assert out2.get("applied") is True

    def fn_bad(**_k):
        return {"error": "backend rejected"}

    meta3 = probe_dec(description="disable", triggers=["disable account"],
                      name="disable_account3", write=True,
                      undo=lambda target, reason="": None)(fn_bad)._probe
    plan3 = writes.plan(meta3, {}, str(tmp_path),
                        question="disable account")
    out3 = writes.apply(meta3, {}, str(tmp_path), plan_id=plan3["plan_id"],
                        question="disable account")
    assert out3.get("applied") is not True
    assert "backend rejected" in out3["error"]

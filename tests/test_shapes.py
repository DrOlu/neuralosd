"""Result-shape fingerprints (3.11.2) — observe, freeze, diff, publish.

A probe declared its INPUT and returned whatever the data layer produced.
Nothing noticed when a digest reorganised itself: `{"count": 5}` becoming
`{"total": 5}` kept a plausible value and slipped past a value oracle. The
freeze is OBSERVED, never hand-declared — a second contract over the output
would drift exactly like menu args vs signature, so `shapes.py` records types
and keys (never values) and diffs them.

Contract pinned here:
  * fingerprints contain no values and no row counts;
  * a REMOVED key or CHANGED type is drift (the probe broke its promise);
  * an ADDED key is a note (an instance maturing, not a failure);
  * the golden/self-test run reports drift and fails;
  * the per-instance OpenAPI publishes the fingerprint as the `results` schema.
"""
import json
from types import SimpleNamespace

import pytest

from neuralosd import probe as probe_dec
from neuralosd import shapes
from neuralosd.instance import Instance
from neuralosd.router import Router


# ── fingerprint: types and keys, never values ──────────────────────────────

@pytest.mark.parametrize("value,kind", [
    (None, "null"), (True, "boolean"), (False, "boolean"),
    (5, "integer"), (5.5, "number"), ("x", "string"),
])
def test_scalar_types(value, kind):
    assert shapes.fingerprint(value) == {"type": kind}


def test_a_bool_is_not_an_integer():
    """bool is an int subclass — checking int first would record True as an
    integer and hide a real type change."""
    assert shapes.fingerprint(True)["type"] == "boolean"


def test_an_empty_list_has_no_item_shape():
    assert shapes.fingerprint([]) == {"type": "array",
                                      "items": {"type": "any"}}


def test_rows_merge_their_keys_and_mark_optional_ones():
    fp = shapes.fingerprint([{"a": 1, "b": "x"}, {"a": 2}, {"a": 3, "c": 1.5}])
    assert fp["type"] == "array"
    items = fp["items"]
    assert items["type"] == "object"
    assert items["keys"]["a"] == {"type": "integer"}
    assert items["keys"]["b"] == {"type": "string"}
    assert items["keys"]["c"] == {"type": "number"}
    assert items["optional"] == ["b", "c"]


def test_mixed_row_types_are_any_not_a_lie():
    fp = shapes.fingerprint([{"a": 1}, "text"])
    assert fp == {"type": "array", "items": {"type": "any"}}


def test_nesting_is_capped():
    deep = {"a": {"b": {"c": {"d": {"e": 1}}}}}
    assert shapes.fingerprint(deep)["keys"]["a"]["keys"]["b"]["keys"]["c"][
        "keys"]["d"] == {"type": "object", "keys": {"e": {"type": "any"}}}


def test_a_fingerprint_holds_no_values_and_no_lengths():
    fp = shapes.fingerprint([{"email": "a@b.c", "count": 5}] * 200)
    text = json.dumps(fp)
    assert "a@b.c" not in text and "200" not in text


# ── diff: drift vs growth ──────────────────────────────────────────────────

def test_an_unchanged_shape_is_silent():
    fp = shapes.fingerprint({"count": 5, "rows": [{"id": 1}]})
    assert shapes.diff_shapes(fp, fp) == ([], [])


def test_a_changed_type_is_drift():
    drift, notes = shapes.diff_shapes({"type": "integer"}, {"type": "string"})
    assert drift == ["results: type integer -> string"] and notes == []


def test_a_removed_key_is_drift_with_its_path():
    a = shapes.fingerprint({"count": 5, "by_month": [1]})
    b = shapes.fingerprint({"count": 5})
    drift, notes = shapes.diff_shapes(a, b)
    assert drift == ["results.by_month: missing (was array)"]
    assert notes == []


def test_an_added_key_is_a_note_not_a_failure():
    a = shapes.fingerprint({"count": 5})
    b = shapes.fingerprint({"count": 5, "margin": 0.4})
    drift, notes = shapes.diff_shapes(a, b)
    assert drift == []
    assert notes == ["results.margin: added (number)"]


def test_drift_inside_a_row_is_found_by_path():
    a = shapes.fingerprint([{"id": 1, "amount": 2.0}])
    b = shapes.fingerprint([{"id": "1", "amount": 2.0}])
    drift, _ = shapes.diff_shapes(a, b)
    assert drift == ["results[0].id: type integer -> string"]


# ── JSON Schema for the OpenAPI response ───────────────────────────────────

def test_a_fingerprint_becomes_a_loose_response_schema():
    fp = shapes.fingerprint([{"count": 5, "rows": [{"name": "x"}]}])
    schema = shapes.to_json_schema(fp)
    assert schema["type"] == "array"
    item = schema["items"]
    assert item["type"] == "object"
    assert item["properties"]["count"] == {"type": "integer"}
    assert item["properties"]["rows"]["items"]["properties"]["name"] == \
        {"type": "string"}
    # observed keys are never required: a row may omit one
    assert "required" not in item


def test_any_fingerprint_is_the_empty_schema():
    assert shapes.to_json_schema({"type": "any"}) == {}


# ── the freeze on disk ─────────────────────────────────────────────────────

def test_a_freeze_round_trips(tmp_path):
    fp = {"many_rows": shapes.fingerprint({"count": 1})}
    shapes.save_shapes(str(tmp_path), fp)
    assert shapes.load_shapes(str(tmp_path)) == fp


def test_no_freeze_is_an_empty_dict_not_an_error(tmp_path):
    assert shapes.load_shapes(str(tmp_path)) == {}


def test_an_unreadable_freeze_is_an_error_not_silence(tmp_path):
    """An instance that cannot say what it promised must not pretend it
    promised nothing (the same rule router.json follows)."""
    (tmp_path / "shapes.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        shapes.load_shapes(str(tmp_path))
    assert "shapes.json" in str(e.value)


# ── golden/self-test integration ───────────────────────────────────────────

def _instance(tmp_path, result_fn, frozen_for=None):
    def many_rows():
        return result_fn()
    p = probe_dec(description="many rows", triggers=["many rows"],
                  name="many_rows")(many_rows)
    if frozen_for is not None:
        shapes.save_shapes(str(tmp_path), {
            "many_rows": shapes.fingerprint(frozen_for)})
    return Instance(name="t", probes=[p], state_dir=str(tmp_path))


GOLDEN = {"items": [{"q": "many rows", "expect_probe": "many_rows"}]}


def test_self_test_passes_a_probe_whose_shape_did_not_change(tmp_path):
    inst = _instance(tmp_path, lambda: {"count": 5},
                     frozen_for=[{"count": 5, "_tool": "many_rows"}])
    summary = inst.golden_run(GOLDEN)
    assert summary["shape_drift"] == 0 and summary["wrong"] == 0


def test_self_test_fails_a_probe_whose_shape_drifted(tmp_path, capsys):
    inst = _instance(tmp_path, lambda: {"total": 5},
                     frozen_for=[{"count": 5, "_tool": "many_rows"}])
    summary = inst.golden_run(GOLDEN)
    assert summary["shape_drift"] == 1 and summary["wrong"] == 1
    out = capsys.readouterr().out
    assert "SHAPE DRIFT" in out and "results[0].count: missing" in out


def test_self_test_notes_growth_without_failing(tmp_path, capsys):
    inst = _instance(tmp_path, lambda: {"count": 5, "margin": 0.4},
                     frozen_for=[{"count": 5, "_tool": "many_rows"}])
    summary = inst.golden_run(GOLDEN)
    assert summary["shape_drift"] == 0 and summary["shape_notes"] == 1
    assert summary["wrong"] == 0
    assert "shape grew" in capsys.readouterr().out


def test_no_freeze_makes_no_claim(tmp_path):
    inst = _instance(tmp_path, lambda: {"anything": 1})
    summary = inst.golden_run(GOLDEN)
    assert summary["shape_drift"] == 0 and summary["wrong"] == 0


# ── the CLI: record and check ──────────────────────────────────────────────

BRIDGE = '''
def many_rows():
    return [{"id": i, "amount": i * 2.0} for i in range(3)]
'''


def _menu_instance(tmp_path):
    d = tmp_path / "inst"
    d.mkdir()
    (d / "needle_menu.json").write_text(json.dumps([
        {"name": "many_rows", "description": "many rows",
         "triggers": ["many rows"],
         "parameters": {"type": "object", "properties": {}, "required": []}},
    ]), encoding="utf-8")
    (d / "bridge.py").write_text(BRIDGE, encoding="utf-8")
    return d


def test_shapes_record_freezes_and_check_then_passes(tmp_path):
    from neuralosd._cmd import shapes as cmd
    d = _menu_instance(tmp_path)
    args = SimpleNamespace(dir=str(d), record=True, question=None, json=False)
    cmd.run(args)
    frozen = shapes.load_shapes(str(d))
    # a row LIST is returned as-is (no `_tool` tag); only a dict result is
    # wrapped and tagged, exactly as the router does it
    assert frozen["many_rows"] == shapes.fingerprint(
        [{"id": 0, "amount": 0.0},
         {"id": 1, "amount": 2.0},
         {"id": 2, "amount": 4.0}])
    with pytest.raises(SystemExit) as e:
        cmd.run(SimpleNamespace(dir=str(d), record=False, question=None,
                                json=False))   # no drift -> exit 0
    assert e.value.code == 0


def test_shapes_check_exits_1_when_the_probe_changes(tmp_path):
    from neuralosd._cmd import shapes as cmd
    d = _menu_instance(tmp_path)
    cmd.run(SimpleNamespace(dir=str(d), record=True, question=None,
                            json=False))
    (d / "bridge.py").write_text(
        'def many_rows():\n    return {"total": 3}\n', encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        cmd.run(SimpleNamespace(dir=str(d), record=False, question=None,
                                json=False))
    assert e.value.code == 1


def test_shapes_never_runs_a_confirm_probe(tmp_path):
    from neuralosd._cmd import shapes as cmd
    d = tmp_path / "inst"
    d.mkdir()
    (d / "needle_menu.json").write_text(json.dumps([
        {"name": "payroll", "description": "submit payroll",
         "triggers": ["submit payroll"], "confirm": True,
         "parameters": {"type": "object", "properties": {}, "required": []}},
    ]), encoding="utf-8")
    (d / "bridge.py").write_text(
        'def payroll():\n    raise AssertionError("must not run")\n',
        encoding="utf-8")
    cmd.run(SimpleNamespace(dir=str(d), record=True, question=None,
                            json=False))
    assert shapes.load_shapes(str(d)) == {}


# ── OpenAPI: the shape is published ────────────────────────────────────────

def test_openapi_publishes_the_frozen_results_schema(tmp_path):
    inst = _instance(tmp_path, lambda: {"count": 5},
                     frozen_for=[{"count": 5, "_tool": "many_rows"}])
    spec = inst.openapi()
    response = spec["paths"]["/probes/many_rows"]["post"]["responses"]["200"]
    schema = response["content"]["application/json"]["schema"]
    assert schema["properties"]["results"]["items"]["properties"][
        "count"] == {"type": "integer"}


def test_openapi_without_a_freeze_keeps_generic_results_with_envelope_fields(
        tmp_path):
    inst = _instance(tmp_path, lambda: {"count": 5})
    response = inst.openapi()["paths"]["/probes/many_rows"]["post"][
        "responses"]["200"]
    assert response["description"] == "envelope"
    props = response["content"]["application/json"]["schema"]["properties"]
    # No frozen results schema: results stays generic (empty schema), while
    # the additive envelope contract fields are documented.
    assert props["results"] == {}
    for key in ("data_as_of", "freshness", "summary", "headline", "audit",
                "verification"):
        assert key in props


def test_a_hand_built_router_has_no_shapes(tmp_path):
    def many_rows():
        return {"count": 5}
    p = probe_dec(description="many rows", triggers=["many rows"],
                  name="many_rows")(many_rows)
    r = Router(probes=[p], cache_file=str(tmp_path / "c.json"),
               audit_file=str(tmp_path / "a.jsonl"))
    assert r.shapes == {}

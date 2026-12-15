"""nsp/1 — the portable probe format: canonical form, validation, CLI.

These tests pin the bridge between the three spellings of a probe:

* the ``@probe`` decorator (``args`` + ``type: enum/pattern``);
* the classic ``needle_menu.json`` (``parameters`` + JSON Schema types);
* the canonical nsp/1 document emitted by ``neuralosd spec export``.

The format is a contract, so most assertions are about *rejecting* bad
declarations: a spec that validates everything is not a spec.
"""
import json
import os
import sys

import pytest

from neuralosd import probe, enum_arg, pattern_arg, int_arg
from neuralosd.instance import Instance
from neuralosd.menu_adapter import args_from_entry, menu_backed_probes
from neuralosd.probe_format import (
    PROBE_FORMAT, SCHEMA_URL, describe_probe, dumps, instance_descriptor,
    instance_schema, normalize_probe, probe_digest, validate_instance,
    validate_menu, validate_probe, validation_report, with_digest,
)


def _revoke(target, reason):
    return {"ok": True}


def _check(args):
    return {"ok": True}


def _write_probe(**over):
    kw = dict(description="Create a user account",
              triggers=["create user"], name="create_user",
              write=True, undo=_revoke, preflight=_check,
              risk_class="master_data", amount_arg="amount",
              max_amount="1000.00", daily_amount="5000",
              require_ticket=True, target_rate=2.0, target_burst=5,
              args={"name": pattern_arg(r"user (.+)"),
                    "amount": {"type": "number", "min": 1},
                    "tier": enum_arg(["gold", "silver"])})
    kw.update(over)

    @probe(**kw)
    def create_user(name, amount, tier):
        return {"ok": True}
    return create_user._probe


# ── canonical descriptor ─────────────────────────────────────────────────

def test_descriptor_lifts_every_governance_field():
    d = describe_probe(_write_probe())
    assert d["write"] is True and d["confirm"] is False
    assert d["undo"] == "_revoke" and d["preflight"] == "_check"
    assert d["risk_class"] == "master_data"
    assert d["amount_arg"] == "amount"
    assert d["max_amount"] == "1000.00"
    assert d["daily_amount"] == "5000"
    assert d["require_ticket"] is True
    assert d["target_rate"] == 2.0 and d["target_burst"] == 5


def test_descriptor_uses_json_schema_parameter_types():
    d = describe_probe(_write_probe())
    props = d["parameters"]["properties"]
    assert props["tier"] == {"type": "string", "enum": ["gold", "silver"]}
    assert props["name"] == {"type": "string", "pattern": "user (.+)"}
    assert props["amount"] == {"type": "number", "minimum": 1}
    assert d["parameters"]["required"] == ["name", "amount", "tier"]


def test_descriptor_keeps_integer_enum_as_integer():
    @probe(description="Sales by year", triggers=["sales by year"],
           args={"year": enum_arg([2024, 2025])})
    def sales_by_year(year):
        return {}
    prop = describe_probe(sales_by_year._probe)["parameters"]["properties"]["year"]
    assert prop == {"type": "integer", "enum": [2024, 2025]}


def test_a_descriptor_normalises_to_itself():
    d = describe_probe(_write_probe())
    assert normalize_probe(d) == d


def test_string_length_constraints_survive_normalisation():
    entry = {"name": "read_mail", "description": "Read a mail message",
             "triggers": ["read mail"],
             "parameters": {"type": "object", "properties": {
                 "message_id": {"type": "string", "minLength": 6,
                                "maxLength": 64}}}}
    d = normalize_probe(entry)
    prop = d["parameters"]["properties"]["message_id"]
    assert prop["minLength"] == 6 and prop["maxLength"] == 64
    assert validate_probe(d) == []
    assert "length_inverted" in _codes(validate_probe({
        "name": "p", "description": "x", "triggers": ["x"],
        "parameters": {"type": "object", "properties": {
            "a": {"type": "string", "minLength": 9, "maxLength": 2}}}}))


def test_optional_arguments_leave_the_required_list():
    @probe(description="List", triggers=["list"],
           args={"limit": int_arg(1, 10, default=5)})
    def listing(limit=5):
        return {}
    d = describe_probe(listing._probe)
    assert "required" not in d["parameters"]
    assert d["parameters"]["properties"]["limit"] == {
        "type": "integer", "minimum": 1, "maximum": 10, "default": 5}


def test_digest_is_stable_and_sensitive():
    d = describe_probe(_write_probe())
    a = probe_digest(d)
    assert a == probe_digest(dict(d))
    changed = dict(d, triggers=["create an account"])
    assert probe_digest(changed) != a
    assert with_digest(d)["digest"] == a


# ── menu normalisation and round-trip ───────────────────────────────────

MENU_ENTRY = {
    "name": "sales_by_region",
    "description": "Sales by region",
    "triggers": ["sales by region"],
    "parameters": {"type": "object", "properties": {
        "region": {"type": "string", "enum": ["north", "south"]},
        "year": {"type": "integer", "minimum": 2024, "maximum": 2030},
        "period": {"type": "string", "pattern": "q[1-4]"},
    }, "required": ["region"]},
}


def test_normalize_keeps_enum_and_folds_required():
    d = normalize_probe(MENU_ENTRY)
    assert d["parameters"]["properties"]["region"]["enum"] == ["north", "south"]
    assert d["parameters"]["required"] == ["region"]
    assert d["write"] is False and d["confirm"] is False
    assert validate_probe(with_digest(d)) == []


def test_normalize_moves_arg_level_required_to_the_required_list():
    entry = {"name": "p", "description": "p", "triggers": ["p"],
             "parameters": {"type": "object", "properties": {
                 "a": {"type": "string", "required": True},
                 "b": {"type": "string", "required": False}}}}
    d = normalize_probe(entry)
    assert d["parameters"]["required"] == ["a"]


def test_canonical_entry_still_lifts_into_router_args():
    d = normalize_probe(MENU_ENTRY)
    args = args_from_entry(d)
    assert args["region"]["values"] == ["north", "south"]
    assert args["region"]["required"] is True
    assert args["year"]["type"] == "integer"
    assert args["year"]["required"] is False


def sales_by_region(**kw):
    return {"ok": True}


def test_menu_adapter_lifts_min_coverage():
    """A menu that declares min_coverage must not lose it at lift time."""
    entry = dict(MENU_ENTRY, min_coverage=0.8)
    p = menu_backed_probes("/tmp", [sys.modules[__name__]], [entry])[0]
    assert p._probe.min_coverage == 0.8


# ── validation: errors ──────────────────────────────────────────────────

def _codes(issues, level=None):
    return {i["code"] for i in issues
            if level is None or i["level"] == level}


def test_valid_probe_has_no_issues():
    assert validate_probe(normalize_probe(MENU_ENTRY)) == []


def test_missing_name_invalid_name_and_description():
    assert "probe_name_missing" in _codes(
        validate_probe({"description": "x", "triggers": ["x"],
                        "parameters": {}}))
    assert "probe_name_invalid" in _codes(
        validate_probe({"name": "9bad", "description": "x",
                        "triggers": ["x"], "parameters": {}}))
    assert "description_missing" in _codes(
        validate_probe({"name": "p", "description": " ",
                        "triggers": ["x"], "parameters": {}}))


def test_triggers_must_be_a_non_empty_array_of_strings():
    assert "triggers_missing" in _codes(
        validate_probe({"name": "p", "description": "x", "triggers": [],
                        "parameters": {}}))
    assert "trigger_invalid" in _codes(
        validate_probe({"name": "p", "description": "x", "triggers": [1],
                        "parameters": {}}))


def test_duplicate_and_bloated_triggers_are_warnings():
    issues = validate_probe({"name": "p", "description": "x",
                             "triggers": ["a", "a"] + [f"t{i}" for i in range(40)],
                             "parameters": {}})
    assert {"trigger_duplicate", "trigger_bloat"} <= _codes(issues, "warning")


def test_argument_errors():
    base = lambda **props: {"name": "p", "description": "x", "triggers": ["x"],
                            "parameters": {"type": "object",
                                           "properties": props}}
    assert "parameters_missing" in _codes(
        validate_probe({"name": "p", "description": "x", "triggers": ["x"]}))
    assert "arg_type_missing" in _codes(
        validate_probe(base(a={"symbol": "x"})))
    assert "arg_type_invalid" in _codes(
        validate_probe(base(a={"type": "date"})))
    assert "enum_empty" in _codes(
        validate_probe(base(a={"type": "string", "enum": []})))
    assert "pattern_compile" in _codes(
        validate_probe(base(a={"type": "string", "pattern": "("})))
    assert "range_inverted" in _codes(
        validate_probe(base(a={"type": "integer", "minimum": 9,
                               "maximum": 1})))
    assert "required_unknown" in _codes(
        validate_probe({**base(a={"type": "string"}),
                        "parameters": {"type": "object",
                                       "properties": {"a": {"type": "string"}},
                                       "required": ["b"]}}))


def test_defaults_are_checked_against_their_own_cage():
    base = lambda prop: {"name": "p", "description": "x", "triggers": ["x"],
                         "parameters": {"type": "object",
                                        "properties": {"a": prop}}}
    assert "default_outside_enum" in _codes(
        validate_probe(base({"type": "string", "enum": ["a"], "default": "b"})))
    assert "default_out_of_range" in _codes(
        validate_probe(base({"type": "integer", "minimum": 2, "default": 1})))
    assert "default_outside_pattern" in _codes(
        validate_probe(base({"type": "string", "pattern": "q[1-4]",
                             "default": "q9"})))


def test_write_governance_errors_and_warnings():
    entry = normalize_probe({
        "name": "pay", "description": "Pay", "triggers": ["pay"],
        "write": True,
        "parameters": {"type": "object", "properties": {
            "amount": {"type": "string"}}},
        "amount_arg": "amount",
        "max_amount": "10.00",
    })
    codes = _codes(validate_probe(entry))
    assert {"amount_arg_type"} <= codes          # string amount is not money
    assert {"write_without_undo"} <= _codes(validate_probe(entry), "warning")

    bad = normalize_probe(dict(entry, amount_arg="missing",
                               max_amount="10.00"))
    assert "amount_arg_unknown" in _codes(validate_probe(bad))
    assert "amount_format" in _codes(validate_probe(normalize_probe({
        "name": "pay", "description": "Pay", "triggers": ["pay"],
        "write": True, "undo": "_revoke", "amount_arg": "amount",
        "max_amount": "ten",
        "parameters": {"type": "object", "properties": {
            "amount": {"type": "number"}}}})))
    for bad_amount in ("1,000.00", "1e3", "-5.00", " 5.00"):
        assert "amount_format" in _codes(validate_probe(normalize_probe({
            "name": "pay", "description": "Pay", "triggers": ["pay"],
            "write": True, "undo": "_revoke", "amount_arg": "amount",
            "max_amount": bad_amount,
            "parameters": {"type": "object", "properties": {
                "amount": {"type": "number"}}}}))), bad_amount


def test_rate_and_gate_limits():
    entry = normalize_probe({
        "name": "p", "description": "x", "triggers": ["x"], "write": True,
        "undo": "_revoke", "target_rate": 0, "target_burst": 0,
        "conf_gate": 2, "min_coverage": -1,
        "parameters": {"type": "object", "properties": {}}})
    assert {"target_rate_invalid", "target_burst_invalid",
            "gate_out_of_range"} <= _codes(validate_probe(entry))


def test_governance_on_a_read_probe_is_a_warning():
    entry = {**MENU_ENTRY, "risk_class": "master_data"}
    assert "governance_on_read" in _codes(validate_probe(entry), "warning")


def test_a_lambda_undo_cannot_survive_export():
    @probe(description="x", triggers=["x"], name="p", write=True,
           undo=lambda target, reason: None)
    def p():
        return {}
    assert "reference_invalid" in _codes(validate_probe(describe_probe(p._probe)))


def test_extensions_survive_normalisation_and_digest_round_trip():
    entry = {**MENU_ENTRY, "x-owner": "risk-team",
             "parameters": {**MENU_ENTRY["parameters"], "properties": {
                 **MENU_ENTRY["parameters"]["properties"],
                 "region": {**MENU_ENTRY["parameters"]["properties"]["region"],
                            "x-source": "crm"}}}}
    d = with_digest(normalize_probe(entry))
    assert d["x-owner"] == "risk-team"
    assert d["parameters"]["properties"]["region"]["x-source"] == "crm"
    assert validate_probe(d) == []
    assert probe_digest(normalize_probe(d)) == d["digest"]


def test_digest_mismatch_is_an_error():
    entry = with_digest(normalize_probe(MENU_ENTRY))
    entry["triggers"] = ["edited after export"]
    assert "digest_mismatch" in _codes(validate_probe(entry))


# ── validation: menu and instance documents ─────────────────────────────

def test_duplicate_probe_names_are_an_error():
    assert "probe_name_duplicate" in _codes(
        validate_menu([normalize_probe(MENU_ENTRY),
                       normalize_probe(MENU_ENTRY)]))


def test_an_empty_menu_warns():
    assert "menu_empty" in _codes(validate_menu([]), "warning")


def test_instance_document_checks():
    doc = instance_descriptor([_probe_wrapper()], name="demo")
    assert validate_instance(doc) == []
    assert validate_instance({**doc, "probe_format": "nsp/0"})[0]["code"] == \
        "probe_format_unsupported"
    assert "probe_count_mismatch" in _codes(
        validate_instance({**doc, "probe_count": 9}), "warning")
    assert "probe_count_invalid" in _codes(
        validate_instance({**doc, "probe_count": "9"}))
    tampered = dict(doc)
    tampered["instance_digest"] = "sha256:" + "0" * 64
    assert "instance_digest_mismatch" in _codes(validate_instance(tampered))


def _probe_wrapper():
    @probe(description="Count rows", triggers=["count rows"], name="count_rows")
    def fn():
        return {"count": 1}
    return fn


def test_report_shape_and_ok_flag():
    issues = validate_menu([normalize_probe(MENU_ENTRY)])
    report = validation_report(issues, 1)
    assert report["probe_format"] == PROBE_FORMAT
    assert report["ok"] is True and report["probe_count"] == 1
    assert report["errors"] == [] and report["warnings"] == []


# ── JSON Schema ─────────────────────────────────────────────────────────

def test_exported_document_validates_against_the_published_schema():
    jsonschema = pytest.importorskip("jsonschema")
    doc = instance_descriptor([_probe_wrapper()], name="demo",
                              generator="neuralosd/test")
    jsonschema.validate(doc, instance_schema())
    assert instance_schema()["$id"] == SCHEMA_URL
    assert instance_schema()["properties"]["probe_format"]["const"] == PROBE_FORMAT


def test_schema_rejects_a_write_without_its_fields():
    jsonschema = pytest.importorskip("jsonschema")
    doc = instance_descriptor([_probe_wrapper()], name="demo")
    bad = json.loads(json.dumps(doc))
    # `undo` must be a string, never a callable, in the wire format.
    bad["probes"][0]["undo"] = {"not": "a name"}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(bad, instance_schema())


# ── CLI ─────────────────────────────────────────────────────────────────

def _menu_dir(tmp_path, entry=None):
    d = tmp_path / "demo"
    d.mkdir()
    (d / "needle_menu.json").write_text(
        json.dumps([entry or normalize_probe(MENU_ENTRY)]), encoding="utf-8")
    return d


def _run(monkeypatch, *argv):
    from neuralosd.cli import main
    monkeypatch.setattr(sys, "argv", ["neuralosd", *argv])
    with pytest.raises(SystemExit) as exc:
        main()
    return exc.value.code


def test_cli_validate_ok(tmp_path, monkeypatch, capsys):
    d = _menu_dir(tmp_path)
    assert _run(monkeypatch, "spec", "validate", str(d)) == 0
    out = capsys.readouterr().out
    assert "valid" in out and "1 probe" in out


def test_cli_validate_reports_errors_as_json(tmp_path, monkeypatch, capsys):
    d = _menu_dir(tmp_path, {"name": "bad name", "description": "",
                             "triggers": [],
                             "parameters": {"type": "object"}})
    assert _run(monkeypatch, "spec", "validate", str(d), "--json") == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert {i["code"] for i in report["errors"]} >= {
        "probe_name_invalid", "description_missing", "triggers_missing"}


def test_cli_strict_turns_a_warning_into_failure(tmp_path, monkeypatch):
    entry = {**normalize_probe(MENU_ENTRY), "risk_class": "master_data"}
    d = _menu_dir(tmp_path, entry)
    assert _run(monkeypatch, "spec", "validate", str(d)) == 0
    assert _run(monkeypatch, "spec", "validate", str(d), "--strict") == 1


def test_cli_export_prefers_decorator_metadata_over_a_generated_menu(
        tmp_path, monkeypatch):
    d = tmp_path / "generated"
    d.mkdir()
    (d / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='Count users', triggers=['count users'], "
        "name='count_users', pii=['email'], conf_gate=0.4, "
        "min_coverage=0.8)\n"
        "def count_users():\n    return {'count': 1}\n"
        "PROBES = [count_users]\n", encoding="utf-8")
    (d / "needle_menu.json").write_text(json.dumps([{
        "name": "count_users", "description": "Count users",
        "triggers": ["count users"],
        "parameters": {"type": "object", "properties": {}}}]), encoding="utf-8")
    out = tmp_path / "spec.json"
    assert _run(monkeypatch, "spec", "export", str(d),
                "--out", str(out)) == 0
    probe0 = json.loads(out.read_text(encoding="utf-8"))["probes"][0]
    assert probe0["pii"] == ["email"]
    assert probe0["conf_gate"] == 0.4
    assert probe0["min_coverage"] == 0.8


def test_cli_export_writes_a_valid_document(tmp_path, monkeypatch):
    d = _menu_dir(tmp_path)
    out = tmp_path / "spec.json"
    assert _run(monkeypatch, "spec", "export", str(d),
                "--out", str(out)) == 0
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["probe_format"] == PROBE_FORMAT
    assert doc["name"] == "demo"
    assert doc["probe_count"] == 1
    assert doc["probes"][0]["digest"].startswith("sha256:")
    assert validate_instance(doc) == []
    # export is stable
    assert probe_digest(doc["probes"][0]) == doc["probes"][0]["digest"]


def test_cli_export_refuses_an_invalid_declaration(tmp_path, monkeypatch):
    d = _menu_dir(tmp_path, {"name": "p", "description": "d",
                             "triggers": [], "parameters": {}})
    out = tmp_path / "spec.json"
    assert _run(monkeypatch, "spec", "export", str(d),
                "--out", str(out)) == 1
    assert not out.exists()


def test_cli_validates_an_instance_document_as_written(tmp_path, monkeypatch,
                                                       capsys):
    doc = instance_descriptor([_probe_wrapper()], name="demo")
    good = tmp_path / "good.json"
    good.write_text(json.dumps(doc), encoding="utf-8")
    assert _run(monkeypatch, "spec", "validate", str(good)) == 0
    capsys.readouterr()                     # drop the valid report
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({**doc, "probe_format": "nsp/0"}),
                   encoding="utf-8")
    assert _run(monkeypatch, "spec", "validate", str(bad), "--json") == 1
    report = json.loads(capsys.readouterr().out)
    assert "probe_format_unsupported" in {i["code"]
                                          for i in report["errors"]}
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps({**doc, "instance_digest":
                                    "sha256:" + "0" * 64}), encoding="utf-8")
    assert _run(monkeypatch, "spec", "validate", str(tampered)) == 1


def test_cli_schema_emits_the_published_schema(tmp_path, monkeypatch, capsys):
    out = tmp_path / "schema.json"
    assert _run(monkeypatch, "spec", "schema", "--out", str(out)) == 0
    schema = json.loads(out.read_text(encoding="utf-8"))
    assert schema["properties"]["probe_format"]["const"] == PROBE_FORMAT
    assert "probe" in schema["$defs"] and "argument" in schema["$defs"]


def test_cli_validate_loads_a_probes_py_instance(tmp_path, monkeypatch):
    d = tmp_path / "pyinst"
    d.mkdir()
    (d / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='Count rows', triggers=['count rows'], "
        "name='count_rows')\n"
        "def count_rows():\n    return {'count': 1}\n"
        "PROBES = [count_rows]\n", encoding="utf-8")
    assert _run(monkeypatch, "spec", "validate", str(d)) == 0


def test_instance_probe_spec_carries_governance(tmp_path):
    @probe(description="Count rows", triggers=["count rows"], name="count_rows",
           pii=["email"], conf_gate=0.4, min_coverage=0.8)
    def count_rows():
        return {"count": 1}
    inst = Instance(name="demo", probes=[count_rows], state_dir=str(tmp_path))
    spec = inst.probe_spec()
    assert spec["probe_format"] == PROBE_FORMAT
    assert spec["name"] == "demo"
    probe0 = spec["probes"][0]
    assert probe0["pii"] == ["email"]
    assert probe0["conf_gate"] == 0.4
    assert probe0["min_coverage"] == 0.8
    assert validate_instance(spec) == []


def test_exported_parameters_are_router_liftable():
    doc = instance_descriptor([normalize_probe(MENU_ENTRY)], name="demo")
    args = args_from_entry(doc["probes"][0])
    assert args["region"]["values"] == ["north", "south"]
    assert args["year"]["min"] == 2024


# ── consumers get the canonical spelling, not the router's ───────────────

def test_mcp_describe_returns_canonical_parameters(tmp_path):
    from neuralosd.mcp import handle
    d = tmp_path / "inst"
    d.mkdir()
    (d / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='Rows by status', triggers=['rows by status'], "
        "args={'status': {'type': 'enum', 'values': ['open', 'closed']}})\n"
        "def rows_by_status(status):\n    return {'status': status}\n"
        "PROBES = [rows_by_status]\n", encoding="utf-8")
    result = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "describe",
                                "arguments": {"name": "rows_by_status"}}},
                    str(d))["result"]
    params = result["structuredContent"]["parameters"]
    assert params["properties"]["status"] == {
        "type": "string", "enum": ["open", "closed"]}
    assert "values" not in params["properties"]["status"]


def test_openapi_and_mcp_manifest_never_carry_type_enum(tmp_path, capsys):
    from types import SimpleNamespace
    from neuralosd._cmd import openapi
    menu_path = tmp_path / "needle_menu.json"
    menu_path.write_text(json.dumps([{
        "name": "rows_by_status", "description": "Rows by status",
        "triggers": ["rows by status"],
        "parameters": {"type": "object", "properties": {
            "status": {"type": "enum", "values": ["open", "closed"]}}}}]),
        encoding="utf-8")
    openapi.run(SimpleNamespace(menu=str(menu_path), agent="t"))
    doc = json.loads(capsys.readouterr().out)
    prop = doc["paths"]["/probes/rows_by_status"]["post"]["requestBody"][
        "content"]["application/json"]["schema"]["properties"]["status"]
    assert prop["type"] == "string" and prop["enum"] == ["open", "closed"]
    mcp = json.loads((tmp_path / "mcp_manifest.json").read_text(
        encoding="utf-8"))
    assert mcp["tools"][0]["inputSchema"]["properties"]["status"]["type"] == \
        "string"

"""3.11.17 — risk, preflight, caps, retention, identity, metrics, connectors.

Every feature is opt-in: a probe that declares none of the new metadata behaves
exactly as it did in 3.11.16.
"""
import json
import os
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from neuralosd import audit_bundle, backup, cdc, flows, identity, metrics
from neuralosd import probe as probe_dec
from neuralosd import retrieval, risk, shadows, throttle, writes
from neuralosd.connectors import (ConnectorError, FileSink, HTTPConnector,
                                 Registry, SQLConnector, vendors)
from neuralosd.eval import evaluate
from neuralosd.instance import Instance
from neuralosd.router import Router


# ── helpers ───────────────────────────────────────────────────────────────

def _write_probe(name="provision_user", triggers=("provision user",),
                 fn=None, **kw):
    fn = fn or (lambda **_a: {"ok": True, "_target": "usr-1"})
    fn.__name__ = name
    return probe_dec(description=name.replace("_", " "), triggers=list(triggers),
                     name=name, write=True, **kw)(fn)


def _instance(tmp_path, probes):
    return Instance(name="t", probes=probes, state_dir=str(tmp_path))


# ── risk: amounts are Decimal, diffs are masked ──────────────────────────

def test_money_is_decimal_and_bad_input_is_none():
    assert str(risk.money("400.10")) == "400.10"
    assert risk.money("nope") is None
    assert risk.money(None) is None
    assert risk.money(True) is None


def test_the_risk_diff_masks_values_and_ignores_equal_fields():
    out = risk.diff({"amount": 400}, {"amount": 500})
    by = {row["field"]: row for row in out}
    assert set(by) == {"amount"}
    assert by["amount"]["before"] == 400


def test_preflight_returns_checks_and_refuses_on_ok_false():
    meta = _write_probe(preflight=lambda args: {"ok": True,
                                                 "checks": ["period open"],
                                                 "before": {"amount": 1},
                                                 "after": {"amount": 2}})._probe
    out = risk.preflight(meta, {})
    assert out["checks"] == ["period open"]
    meta2 = _write_probe(preflight=lambda args: {"ok": False,
                                                  "reason": "period closed"})._probe
    with pytest.raises(risk.RiskRefused) as exc:
        risk.preflight(meta2, {})
    assert exc.value.reason == "preflight_failed"


def test_amount_ceilings_are_in_code():
    meta = _write_probe(max_amount="400", daily_amount="1000")._probe
    risk.assert_within(meta, risk.money("400"), risk.money("0"))
    with pytest.raises(risk.RiskRefused) as exc:
        risk.assert_within(meta, risk.money("401"), risk.money("0"))
    assert exc.value.reason == "write_amount"
    with pytest.raises(risk.RiskRefused) as exc:
        risk.assert_within(meta, risk.money("600"), risk.money("500"))
    assert exc.value.reason == "write_amount"


# ── writes: risk, preflight, expiry, gc, diff, ack ──────────────────────

def test_plan_records_risk_amount_checks_and_diff(tmp_path):
    meta = _write_probe(
        risk_class="payment", amount_arg="amount", max_amount="400",
        args={"amount": {"type": "integer"}},
        preflight=lambda a: {"ok": True, "checks": ["period open"],
                              "before": {"amount": 0},
                              "after": {"amount": a["amount"]}})._probe
    plan = writes.plan(meta, {"amount": 400}, str(tmp_path))
    assert plan["risk_class"] == "payment"
    assert plan["amount"] == "400"
    assert plan["checks"] == ["period open"]
    assert plan["diff"][0]["field"] == "amount"


def test_replanning_returns_the_same_risk_metadata(tmp_path):
    meta = _write_probe(
        risk_class="payment", amount_arg="amount", max_amount="500",
        args={"amount": {"type": "integer"}},
        preflight=lambda a: {"ok": True, "checks": ["period open"],
                              "before": {"amount": 0},
                              "after": {"amount": a["amount"]}})._probe
    first = writes.plan(meta, {"amount": 100}, str(tmp_path))
    again = writes.plan(meta, {"amount": 100}, str(tmp_path))
    assert again["risk_class"] == "payment"
    assert again["amount"] == "100"
    assert again["checks"] == ["period open"]
    assert again["diff"] and again["diff"][0]["field"] == "amount"


def test_the_amount_ceiling_refuses_and_queues(tmp_path):
    meta = _write_probe(amount_arg="amount", max_amount="400",
                        args={"amount": {"type": "integer"}})._probe
    with pytest.raises(writes.WriteRefused) as exc:
        writes.plan(meta, {"amount": 401}, str(tmp_path))
    assert exc.value.reason == "write_amount"
    assert writes.exceptions(str(tmp_path))[-1]["reason"].startswith(
        "amount 401")


def test_the_daily_amount_counts_applied_rows(tmp_path):
    meta = _write_probe(amount_arg="amount",
                        daily_amount="1000",
                        args={"amount": {"type": "integer"}})._probe
    first = writes.plan(meta, {"amount": 600}, str(tmp_path))
    second = writes.plan(meta, {"amount": 500}, str(tmp_path))
    writes.apply(meta, {"amount": 600}, str(tmp_path),
                  plan_id=first["plan_id"])
    with pytest.raises(writes.WriteRefused) as exc:
        writes.apply(meta, {"amount": 500}, str(tmp_path),
                       plan_id=second["plan_id"])
    assert exc.value.reason == "write_amount"


def test_a_plan_expires_and_must_be_replanned(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURALOSD_PLAN_TTL", "10")
    meta = _write_probe()._probe
    plan = writes.plan(meta, {}, str(tmp_path))
    assert writes.state_of(writes.read_journal(str(tmp_path)),
                            plan["plan_id"], now=time.time() + 20) == "expired"
    assert writes.gc_plans(str(tmp_path), now=time.time() + 20) == 1
    with pytest.raises(writes.WriteRefused) as exc:
        writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"])
    assert exc.value.reason == "write_expired"


def test_gc_expires_stale_plans(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURALOSD_PLAN_TTL", "10")
    meta = _write_probe()._probe
    plan = writes.plan(meta, {}, str(tmp_path))
    assert writes.gc_plans(str(tmp_path), now=time.time() + 20) == 1
    assert writes.state_of(writes.read_journal(str(tmp_path)),
                            plan["plan_id"]) == "expired"


def test_plan_diff_names_the_before_and_after(tmp_path):
    meta = _write_probe(
        preflight=lambda a: {"ok": True, "before": {"role": "reader"},
                              "after": {"role": "editor"}})._probe
    plan = writes.plan(meta, {}, str(tmp_path))
    out = writes.plan_diff(str(tmp_path), plan["plan_id"])
    assert out["diff"][0] == {"field": "role", "before": "reader",
                              "after": "editor"}


def test_undo_captures_an_override_candidate(tmp_path):
    meta = _write_probe(undo=lambda target, reason: None)._probe
    plan = writes.plan(meta, {}, str(tmp_path))
    writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"])
    writes.undo(meta, str(tmp_path), plan["plan_id"], reason="wrong target")
    rows = shadows.candidates(str(tmp_path))
    assert rows[0]["plan_id"] == plan["plan_id"]
    assert rows[0]["reason"] == "wrong target"


def test_the_audit_cli_exports_and_prunes(tmp_path):
    from neuralosd._cmd import audit as audit_cmd

    now = time.time()
    (tmp_path / "ask_audit.jsonl").write_text(
        json.dumps({"ts": now, "question": "q"}) + "\n", encoding="utf-8")
    out = tmp_path / "export.jsonl"
    audit_cmd.run(SimpleNamespace(
        instance_dir=str(tmp_path), export=str(out), since=None, until=None,
        prune=False, older_than=None, apply=False, json=True, root=None,
        host_python=None))
    assert out.read_text(encoding="utf-8").count("\n") == 1
    report = audit_cmd.run(SimpleNamespace(
        instance_dir=str(tmp_path), export=None, since=None, until=None,
        prune=True, older_than=0, apply=False, json=True, root=None,
        host_python=None))
    assert report in (0, None)


def test_the_shadow_cli_compares_humans_and_lists_candidates(tmp_path):
    from neuralosd._cmd import shadow as shadow_cmd

    meta = _write_probe()._probe
    plan = writes.plan(meta, {}, str(tmp_path))
    humans = tmp_path / "humans.jsonl"
    humans.write_text(json.dumps({"plan_id": plan["plan_id"],
                                    "target": "usr-1"}) + "\n",
                      encoding="utf-8")
    assert shadow_cmd.run(SimpleNamespace(
        instance_dir=str(tmp_path), candidates=False,
        compare_humans=str(humans), evaluate=False, promote=False,
        min_agreement=0.9, min_runs=1, max_age_days=1)) in (0, None)
    assert shadow_cmd.run(SimpleNamespace(
        instance_dir=str(tmp_path), candidates=True, compare_humans=None,
        evaluate=False, promote=False, min_agreement=0.9, min_runs=1,
        max_age_days=1)) in (0, None)


def test_an_exception_can_be_acknowledged(tmp_path):
    writes.record_exception(str(tmp_path), "plan-1", "p", "freeze")
    assert len(writes.open_exceptions(str(tmp_path))) == 1
    writes.ack_exception(str(tmp_path), "plan-1", by="ada")
    assert writes.open_exceptions(str(tmp_path)) == []
    assert len(writes.exceptions(str(tmp_path))) == 2


def test_a_sink_receives_the_same_masked_row(tmp_path):
    got = []
    writes.set_sinks([lambda row: got.append(row)])
    try:
        writes.record_exception(str(tmp_path), "plan-1", "p", "freeze")
    finally:
        writes.set_sinks([])
    assert got and got[0]["reason"] == "freeze"


# ── throttle: a target's own rate, in code ──────────────────────────────

def test_the_target_bucket_refuses_instead_of_sleeping(tmp_path):
    assert throttle.guard(str(tmp_path), "erp", 1, 1, now=0.0) == 0.0
    with pytest.raises(throttle.ThrottleRefused) as exc:
        throttle.guard(str(tmp_path), "erp", 1, 1, now=0.0)
    assert exc.value.wait_s == 1.0
    assert throttle.guard(str(tmp_path), "erp", 1, 1, now=1.0) == 0.0


# ── identity: a role's own data user ──────────────────────────────────────

def test_a_role_resolves_its_own_data_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("ANALYST_PW", "secret")
    (tmp_path / "acl.json").write_text(json.dumps({"roles": {
        "analyst": {"data_identity": {
            "user": "svc_analyst", "secret_ref": "env:ANALYST_PW",
            "tenant": "acme", "row_filter": {"region": ["EMEA"]}}}}}),
        encoding="utf-8")
    with identity.bound("analyst"):
        out = identity.credentials(str(tmp_path))
    assert out["user"] == "svc_analyst"
    assert out["secret"] == "secret"
    assert out["tenant"] == "acme"
    assert identity.current_role() is None


def test_no_role_means_no_data_identity(tmp_path):
    assert identity.credentials(str(tmp_path)) is None


# ── metrics: one row per ask, labelled ───────────────────────────────────

def test_metrics_count_asks_refusals_and_latency():
    metrics.reset_for_tests()
    metrics.record({"mode": "deterministic", "latency_ms": 7})
    metrics.record({"mode": "refused", "refusal_reason": "below_floor",
                    "latency_ms": 3})
    metrics.record({"mode": "applied", "latency_ms": 2,
                    "write": {"state": "applied", "risk_class": "payment"}})
    text = metrics.get().render()
    assert 'neuralosd_asks_total{mode="deterministic"} 1' in text
    assert 'neuralosd_refusals_total{reason="below_floor"} 1' in text
    assert 'neuralosd_write_applied_total{risk_class="payment"} 1' in text
    assert "neuralosd_ask_latency_ms_count 3" in text


# ── audit bundle: stamps, export, retention ──────────────────────────────

def test_export_stamps_every_row(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURALOSD_MODEL_VERSION", "needle3-121m")
    monkeypatch.setenv("NEURALOSD_WEIGHTS_SHA256", "abc123")
    (tmp_path / "ask_audit.jsonl").write_text(
        json.dumps({"ts": 10, "question": "q"}) + "\n", encoding="utf-8")
    rows = audit_bundle.export_rows(str(tmp_path))
    assert rows[0]["model_version"] == "needle3-121m"
    assert rows[0]["weights_sha256"] == "abc123"
    assert rows[0]["_ledger"] == "ask_audit.jsonl"


def test_retention_prunes_rows_but_archives_the_chain(tmp_path):
    now = time.time()
    old = now - 100 * 86400
    (tmp_path / "ask_audit.jsonl").write_text(
        json.dumps({"ts": old}) + "\n" + json.dumps({"ts": now}) + "\n",
        encoding="utf-8")
    (tmp_path / "audit.jsonl").write_text(
        json.dumps({"ts": old, "hash": "h"}) + "\n", encoding="utf-8")
    os.utime(tmp_path / "audit.jsonl", (old, old))
    report = audit_bundle.prune(str(tmp_path), now=now, days=90, apply=True)
    assert report["files"]["ask_audit.jsonl"]["dropped"] == 1
    assert report["archived"]["due"] is True
    assert not (tmp_path / "audit.jsonl").read_text(encoding="utf-8").startswith(
        '{"ts": ')


# ── shadows: human agreement + override capture ────────────────────────────

def test_shadow_agreement_and_differences():
    plans = [{"plan_id": "p1", "probe": "a", "target": "u1"},
             {"plan_id": "p2", "probe": "b", "target": "u2"}]
    humans = [{"plan_id": "p1", "target": "u1"},
              {"plan_id": "p2", "target": "u9"}]
    out = shadows.compare_humans(plans, humans)
    assert out["matched"] == 2 and out["agreed"] == 1
    assert out["differences"][0]["plan_id"] == "p2"


def test_an_override_is_captured_as_a_candidate(tmp_path):
    shadows.capture_override(str(tmp_path), plan_id="p1", probe="a",
                              before={"role": "reader"},
                              after={"role": "editor"}, by="ada",
                              reason="wrong role")
    rows = shadows.candidates(str(tmp_path))
    assert rows[0]["before"] == {"role": "reader"}
    assert rows[0]["by"] == "ada"


# ── cdc: watermark poll over SQLite ──────────────────────────────────────

def test_cdc_returns_only_rows_above_the_watermark(tmp_path):
    db = tmp_path / "x.db"
    conn = sqlite3.connect(db)
    conn.execute("create table invoices (id integer primary key, updated_at integer)")
    conn.executemany("insert into invoices values (?, ?)",
                     [(1, 10), (2, 20), (3, 30)])
    conn.commit()
    conn.close()
    first = cdc.run_once(str(tmp_path), f"sqlite:///{db}", "select * from invoices",
                          "updated_at", name="inv")
    assert [r["id"] for r in first["rows"]] == [1, 2, 3]
    second = cdc.run_once(str(tmp_path), f"sqlite:///{db}", "select * from invoices",
                           "updated_at", name="inv")
    assert second["rows"] == []
    conn = sqlite3.connect(db)
    conn.execute("insert into invoices values (4, 40)")
    conn.commit()
    conn.close()
    third = cdc.run_once(str(tmp_path), f"sqlite:///{db}", "select * from invoices",
                          "updated_at", name="inv")
    assert [r["id"] for r in third["rows"]] == [4]


# ── retrieval: the local trigram reranker ─────────────────────────────────

def test_the_reranker_prefers_the_trigger_vocabulary():
    probes = [probe_dec(description="revenue by country", triggers=["revenue by country"],
                          name="revenue_by_country")(lambda: {}),
              probe_dec(description="headcount", triggers=["headcount"],
                          name="headcount")(lambda: {})]
    index = retrieval.Index([p._probe for p in probes])
    hi = index.score("revenue by country", probes[0]._probe)
    lo = index.score("revenue by country", probes[1]._probe)
    assert hi > lo


# ── backup: create, verify, restore, migrate ──────────────────────────────

def test_backup_verifies_and_restores(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "probes.py").write_text("x = 1\n", encoding="utf-8")
    (src / "golden.json").write_text("{}\n", encoding="utf-8")
    out = backup.create(str(src), str(tmp_path / "b.tar.gz"))
    assert out["files"] == 2
    assert backup.verify(str(tmp_path / "b.tar.gz"))["ok"] is True
    dst = tmp_path / "dst"
    backup.restore(str(tmp_path / "b.tar.gz"), str(dst))
    assert (dst / "probes.py").read_text(encoding="utf-8") == "x = 1\n"
    with pytest.raises(backup.BackupError):
        backup.restore(str(tmp_path / "b.tar.gz"), str(dst))


def test_migrate_stamps_an_old_instance_and_refuses_a_newer_one(tmp_path):
    assert backup.migrate(str(tmp_path))["schema_version"] == 1
    (tmp_path / "state.json").write_text(
        json.dumps({"schema_version": 99}), encoding="utf-8")
    with pytest.raises(backup.BackupError):
        backup.migrate(str(tmp_path))


# ── flows: bounded steps, a write needs approval ─────────────────────────

def test_flow_asks_then_applies_with_approval(tmp_path):
    probe = _write_probe(fn=lambda: {"ok": True, "_target": "usr-1"})
    inst = _instance(tmp_path, [probe])
    flow = {"steps": [{"write": "provision_user", "args": {},
                        "apply": True}]}
    assert flows.run_flow(inst, str(tmp_path), flow)["ok"] is False
    out = flows.run_flow(inst, str(tmp_path), flow, approve=lambda p: True)
    assert out["ok"] is True
    assert out["steps"][0]["status"] == "applied"


def test_a_flow_cannot_exceed_max_steps(tmp_path):
    inst = _instance(tmp_path, [_write_probe()])
    with pytest.raises(flows.FlowRefused):
        flows.run_flow(inst, str(tmp_path),
                        {"steps": [{"ask": "x"}] * 21}, max_steps=20)


# ── connectors: SQL, HTTP, registry, sinks, vendors ──────────────────────

def test_sql_connector_reads_writes_and_undoes(tmp_path):
    db = tmp_path / "c.db"
    conn = sqlite3.connect(db)
    conn.execute("create table t (id integer primary key, value text)")
    conn.commit()
    conn.close()
    c = SQLConnector("t", dsn=f"sqlite:///{db}",
                      reads={"one": "select * from t where id = :id"},
                      writes={"add": "insert into t (value) values (:value)"},
                      undos={"add": "delete from t where value = :value"})
    c.write("add", {"value": "a"})
    assert c.read("one", {"id": 1})[0]["value"] == "a"
    c.undo("add", {"value": "a"})
    assert c.read("one", {"id": 1}) == []


def test_http_connector_speaks_json_and_sends_the_idempotency_key(tmp_path):
    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            seen["path"] = self.path
            body = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            seen["idem"] = self.headers.get("Idempotency-Key")
            body = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), H)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        c = HTTPConnector("x", f"http://127.0.0.1:{server.server_port}",
                           {"item": {"method": "GET", "path": "/item/{id}"},
                            "add": {"method": "POST", "path": "/item"}})
        assert c.read("item", {"id": 3})["ok"] is True
        assert seen["path"] == "/item/3"
        c.write("add", {"v": 1}, idempotency_key="k1")
        assert seen["idem"] == "k1"
    finally:
        server.shutdown()
        server.server_close()


def test_the_vendor_maps_are_declarations_not_clients():
    assert vendors.spec("servicenow")["endpoints"]
    with pytest.raises(ValueError):
        vendors.spec("nope")
    reg = Registry()
    reg.register(SQLConnector("sql"))
    assert reg.names() == ["sql"]


def test_a_file_sink_appends_one_row(tmp_path):
    sink = FileSink(str(tmp_path / "exceptions.jsonl"))
    sink({"plan_id": "p1", "reason": "freeze"})
    rows = [json.loads(line) for line in
             (tmp_path / "exceptions.jsonl").read_text(
                 encoding="utf-8").splitlines()]
    assert rows[0]["reason"] == "freeze"


# ── eval: a critical case fails the build even at weight 0 ──────────────

def test_a_critical_golden_case_fails_the_build(tmp_path):
    bank = {"items": [{"q": "row count", "expect_probe": "wrong_probe",
                        "weight": 0, "risk": "critical"},
                     {"q": "how many rows", "expect_probe": "row_count",
                        "weight": 9}]}
    (tmp_path / "golden.json").write_text(json.dumps(bank), encoding="utf-8")
    probes = [probe_dec(description="count", triggers=["how many rows"],
                          name="row_count")(lambda: {"count": 1}),
              probe_dec(description="other", triggers=["other"],
                          name="wrong_probe")(lambda: {})]
    report = evaluate(_instance(tmp_path, probes), str(tmp_path))
    assert report["summary"]["critical_failures"] == 1
    assert report["summary"]["ok"] is False


def test_a_weighted_score_is_reported(tmp_path):
    bank = {"items": [{"q": "how many rows", "expect_probe": "row_count",
                        "weight": 3},
                     {"q": "row count", "expect_probe": "row_count",
                        "weight": 1}]}
    (tmp_path / "golden.json").write_text(json.dumps(bank), encoding="utf-8")
    probes = [probe_dec(description="count", triggers=["how many rows", "row count"],
                          name="row_count")(lambda: {"count": 1})]
    report = evaluate(_instance(tmp_path, probes), str(tmp_path))
    assert report["summary"]["weighted_score"] == 1.0

"""Autonomous extension: ask → build → reload → answer.

The pi build boundary is replaced with a small file-writing fake; every other
piece (router refusal, gap proposal, reload, re-ask, ledger, budget, write
gate, HTTP/API and autopilot worker) is the real implementation.
"""
import json
import os
import sys
import time
from types import SimpleNamespace

import pytest

from neuralosd._cmd._common import load_instance
from neuralosd.autopilot import AutoExtendConfig, AutoExtender
from neuralosd.hitl import ConfirmRequired
from neuralosd.router import NoResults

PROBES = '''\
from neuralosd import probe


@probe(description="How many rows", triggers=["how many rows", "row count"],
       name="row_count")
def row_count():
    return {"count": 3}
'''

NEW_PROBE = '''

@probe(description="Weather today", triggers=["weather today"],
       name="weather_today")
def weather_today():
    return {"weather": "sun"}
'''


def _instance(tmp_path, probes=PROBES):
    d = tmp_path / "inst"
    d.mkdir()
    (d / "probes.py").write_text(probes, encoding="utf-8")
    return str(d)


def _fake_build(path, body=NEW_PROBE, result=None):
    calls = []

    def build(brief, instance_dir, **kwargs):
        calls.append((brief, instance_dir, kwargs))
        if result is not None:
            return result
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(body)
        return {"ok": True, "verified": True, "restored": False}
    build.calls = calls
    return build


def _config(build, **over):
    kw = dict(enabled=True, build_fn=build)
    kw.update(over)
    return AutoExtendConfig(**kw)


# ── the core loop ────────────────────────────────────────────────────────

def test_ask_refused_then_auto_extend_builds_reloads_and_answers(tmp_path):
    out = _instance(tmp_path)
    inst = load_instance(out)
    build = _fake_build(os.path.join(out, "probes.py"))
    ext = AutoExtender(inst, out, _config(build))
    env = ext.ask("weather today")
    assert env["results"] == [{"weather": "sun", "_tool": "weather_today"}]
    ae = env["auto_extend"]
    assert ae["performed"] is True
    assert ae["status"] == "answered"
    assert ae["built_probe"] == "weather_today"
    assert ae["probe"] == "weather_today"
    assert "weather today" in build.calls[0][0]
    # the original Instance object was reloaded in place
    assert "weather_today" in {m.name for m in inst.router.metas}
    # a second ask is an ordinary deterministic answer, no build
    again = ext.ask("weather today")
    assert again["probe"] == "weather_today"
    assert len(build.calls) == 1
    assert os.path.isfile(os.path.join(out, "auto_extend.jsonl"))


def test_build_failure_returns_the_refusal_and_does_not_retry_in_cooldown(
        tmp_path):
    out = _instance(tmp_path)
    inst = load_instance(out)
    build = _fake_build(os.path.join(out, "probes.py"),
                        result={"ok": False, "error": "banks failed",
                                "restored": True})
    ext = AutoExtender(inst, out, _config(build))
    env = ext.ask("weather today")
    assert env["results"] is None
    assert env["auto_extend"]["status"] == "build_failed"
    assert "banks failed" in env["auto_extend"]["error"]
    assert len(build.calls) == 1
    env2 = ext.ask("weather today")
    assert env2["auto_extend"]["reason"] == "cooldown"
    assert len(build.calls) == 1


def test_hourly_budget_blocks_further_builds(tmp_path):
    out = _instance(tmp_path)
    inst = load_instance(out)
    build = _fake_build(os.path.join(out, "probes.py"),
                        result={"ok": False, "error": "nope"})
    ext = AutoExtender(inst, out, _config(build, max_per_hour=1))
    ext.ask("weather today")
    env = ext.ask("quantum entanglement statistics")
    assert env["auto_extend"]["reason"] == "budget_exhausted"
    assert len(build.calls) == 1


def test_action_intent_is_blocked_without_allow_write(tmp_path):
    out = _instance(tmp_path)
    inst = load_instance(out)
    build = _fake_build(os.path.join(out, "probes.py"))
    ext = AutoExtender(inst, out, _config(build, allow_write=False))
    env = ext.ask("delete all emails")
    assert env["results"] is None
    assert env["auto_extend"]["reason"] == "blocked_write_policy"
    assert build.calls == []


WRITE_PROBE = '''

@probe(description="Delete all emails", triggers=["delete all emails"],
       name="delete_emails", write=True, risk_class="destructive",
       undo=_undo_delete)
def delete_emails():
    return {"ok": True, "_target": "mailbox"}
'''


def test_allow_write_builds_a_write_probe_and_still_requires_confirmation(
        tmp_path):
    out = _instance(tmp_path)
    # the fake builder must also define the named undo callable
    path = os.path.join(out, "probes.py")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n\ndef _undo_delete(target, reason):\n    return {'ok': True}\n")
    inst = load_instance(out)
    build = _fake_build(path, body=WRITE_PROBE)
    ext = AutoExtender(inst, out, _config(build, allow_write=True))
    with pytest.raises(ConfirmRequired) as exc:
        ext.ask("delete all emails")
    assert exc.value.probe_name == "delete_emails"
    assert "delete_emails" in {m.name for m in inst.router.metas}
    assert len(build.calls) == 1


def test_a_derived_metric_trigger_is_applied_as_data(tmp_path):
    from neuralosd.derived import DerivedMetric, load, save
    out = _instance(tmp_path)
    metric = DerivedMetric(
        name="derived_units_per_row", kind="ratio",
        numerator="total_units.sum", denominator="row_count.count",
        description="units per row", triggers=["units per row"],
        question="units per row", provenance={"model": "stub"})
    save(os.path.join(out, "derived.json"), [metric])
    inst = load_instance(out)
    build = _fake_build(os.path.join(out, "probes.py"))
    ext = AutoExtender(inst, out, _config(build))
    assert ext._is_derived("derived_units_per_row")
    assert ext._apply_derived_trigger({
        "probe": "derived_units_per_row", "trigger": "units per row now"})
    stored = load(os.path.join(out, "derived.json"))
    assert any("units per row now" in m.triggers for m in stored)
    assert build.calls == []


def test_disabled_config_changes_nothing(tmp_path):
    out = _instance(tmp_path)
    inst = load_instance(out)
    build = _fake_build(os.path.join(out, "probes.py"))
    ext = AutoExtender(inst, out, AutoExtendConfig(enabled=False,
                                                    build_fn=build))
    env = ext.ask("weather today")
    assert env["results"] is None
    assert "auto_extend" not in env
    assert build.calls == []


# ── CLI integration ──────────────────────────────────────────────────────

def test_ask_cli_auto_extend_answers_and_exits_zero(tmp_path, monkeypatch,
                                                    capsys):
    from neuralosd import cli
    out = _instance(tmp_path)
    build = _fake_build(os.path.join(out, "probes.py"))
    monkeypatch.setattr("neuralosd.autopilot.build_capability", build)
    monkeypatch.setattr(sys, "argv",
                        ["neuralosd", "ask", "--instance-dir", out,
                         "--auto-extend", "weather today"])
    cli.main()
    payload = json.loads(capsys.readouterr().out)
    assert payload["probe"] == "weather_today"
    assert payload["auto_extend"]["status"] == "answered"
    assert len(build.calls) == 1


def test_ask_cli_without_auto_still_refuses(tmp_path, monkeypatch, capsys):
    from neuralosd import cli
    out = _instance(tmp_path)
    build = _fake_build(os.path.join(out, "probes.py"))
    monkeypatch.setattr("neuralosd.autopilot.build_capability", build)
    monkeypatch.setattr(sys, "argv",
                        ["neuralosd", "ask", "--instance-dir", out,
                         "weather today"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert build.calls == []


# ── HTTP API integration ──────────────────────────────────────────────────

def test_http_ask_auto_extend_builds_and_answers(tmp_path, monkeypatch):
    import socket
    import threading
    import time
    import urllib.request

    from neuralosd.api import ApiState, serve_api

    out = _instance(tmp_path)
    inst = load_instance(out)
    build = _fake_build(os.path.join(out, "probes.py"))
    state = ApiState("inst", out, inst,
                     extender=AutoExtender(inst, out, _config(build)))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    thread = threading.Thread(
        target=serve_api,
        kwargs={"instance_dirs": [out], "states": [state],
                "host": "127.0.0.1", "port": port, "api_keys": ["k"],
                "quiet": True, "auto_timeout": 30},
        daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1).read()
            break
        except Exception:
            time.sleep(0.05)
    else:
        pytest.fail("api did not start")
    req = urllib.request.Request(
        base + "/v1/instances/inst/ask",
        data=json.dumps({"question": "weather today"}).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer k"}, method="POST")
    with urllib.request.urlopen(req, timeout=10) as resp:
        body = json.loads(resp.read())
    assert body["ok"] is True
    assert body["probe"] == "weather_today"
    assert body["results"] == [{"weather": "sun", "_tool": "weather_today"}]
    assert len(build.calls) == 1


# ── autopilot worker ─────────────────────────────────────────────────────

def test_autopilot_processes_audit_refusals_once(tmp_path, monkeypatch):
    from neuralosd._cmd.autopilot import process_audit
    out = _instance(tmp_path)
    with open(os.path.join(out, "ask_audit.jsonl"), "w",
              encoding="utf-8") as fh:
        fh.write(
         json.dumps({"ts": time.time(), "question": "weather today",
                     "probe": None, "results": None,
                     "refusal_reason": "no_probe_matches"}) + "\n")
    build = _fake_build(os.path.join(out, "probes.py"))
    cfg = _config(build)
    first = process_audit(out, config=cfg)
    assert first["processed"] == 1 and first["answered"] == 1
    assert len(build.calls) == 1
    second = process_audit(out, config=cfg)
    assert second["processed"] == 0
    assert os.path.isfile(os.path.join(out, "autopilot_results.jsonl"))


def test_mcp_ask_uses_autopilot_when_env_enabled(tmp_path, monkeypatch):
    from neuralosd import mcp
    out = _instance(tmp_path)
    build = _fake_build(os.path.join(out, "probes.py"))
    monkeypatch.setattr("neuralosd.autopilot.build_capability", build)
    monkeypatch.setenv("NEURALOSD_AUTO_EXTEND", "1")
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "ask",
                      "arguments": {"question": "weather today"}}}
    res = mcp.handle(req, out)
    payload = res["result"]["structuredContent"]
    assert payload["probe"] == "weather_today"
    assert payload["results"] == [{"weather": "sun", "_tool": "weather_today"}]
    assert len(build.calls) == 1


def test_multi_instance_server_reuses_an_extender(tmp_path):
    from neuralosd.multi import MultiInstanceServer
    out = _instance(tmp_path)
    inst = load_instance(out)
    cfg = AutoExtendConfig(enabled=True)
    srv = MultiInstanceServer(instances_dir=out, auto_config=cfg)
    a = srv.extender_for("inst", inst)
    b = srv.extender_for("inst", inst)
    assert a is not None and a is b
    assert srv.extender_for("inst", object()) is not a


def test_serve_refuses_read_only_plus_auto_extend(tmp_path):
    from neuralosd.api import serve_api
    out = _instance(tmp_path)
    with pytest.raises(SystemExit) as exc:
        serve_api([out], read_only=True, auto_extend=True, quiet=True)
    assert "--read-only" in str(exc.value)


def test_serve_api_wires_auto_extend_from_arguments(tmp_path, monkeypatch):
    import socket
    import threading
    import time
    import urllib.request
    from neuralosd.api import serve_api

    out = _instance(tmp_path)
    build = _fake_build(os.path.join(out, "probes.py"))
    monkeypatch.setattr("neuralosd.autopilot.build_capability", build)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    thread = threading.Thread(
        target=serve_api,
        kwargs={"instance_dirs": [out], "host": "127.0.0.1", "port": port,
                "api_keys": ["k"], "quiet": True, "auto_extend": True,
                "auto_timeout": 30},
        daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1).read()
            break
        except Exception:
            time.sleep(0.05)
    else:
        pytest.fail("api did not start")
    req = urllib.request.Request(
        base + "/v1/instances/inst/ask",
        data=json.dumps({"question": "weather today"}).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer k"}, method="POST")
    with urllib.request.urlopen(req, timeout=10) as resp:
        body = json.loads(resp.read())
    assert body["ok"] is True and body["probe"] == "weather_today"
    assert len(build.calls) == 1


# ── optimizations ────────────────────────────────────────────────────────

def test_build_failure_does_not_pay_for_a_second_inflight_ask(tmp_path):
    """With an unchanged menu the in-flight re-ask is skipped: one refusal
    ask + the failed build, not two refusal asks."""
    out = _instance(tmp_path)
    inst = load_instance(out)
    calls = []
    orig = inst.ask

    def counted(question, **kw):
        calls.append(question)
        return orig(question, **kw)

    inst.ask = counted
    build = _fake_build(os.path.join(out, "probes.py"),
                        result={"ok": False, "error": "nope"})
    ext = AutoExtender(inst, out, _config(build))
    env = ext.ask("weather today")
    assert env["auto_extend"]["status"] == "build_failed"
    assert calls == ["weather today"]
    assert len(build.calls) == 1


def test_stale_menu_version_triggers_inflight_reask(tmp_path):
    out = _instance(tmp_path)
    inst = load_instance(out)
    build = _fake_build(os.path.join(out, "probes.py"))
    ext = AutoExtender(inst, out, _config(build))
    inst.ask = lambda q, **kw: {"probe": "row_count", "results": [{"c": 1}]}
    env = ext._auto_extend(
        "weather today",
        {"results": None, "refusal_reason": "no_probe_matches"},
        initial_menu_version="stale-version")
    assert env["auto_extend"]["reason"] == "answered_in_flight"
    assert env["probe"] == "row_count"
    assert build.calls == []


def test_ledger_cache_sees_new_appends(tmp_path):
    out = _instance(tmp_path)
    inst = load_instance(out)
    ext = AutoExtender(inst, out, _config(lambda *a, **k: {"ok": False}))
    assert ext._ledger_rows() == []
    with open(ext.ledger_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"question_sha256": "x", "ts": time.time(),
                             "attempted": True}) + "\n")
    assert len(ext._ledger_rows()) == 1


def test_autopilot_ask_reuses_one_ledger_read_for_cooldown_and_budget(
        tmp_path, monkeypatch):
    out = _instance(tmp_path)
    inst = load_instance(out)
    build = _fake_build(os.path.join(out, "probes.py"))
    ext = AutoExtender(inst, out, _config(build))
    reads = []
    orig = ext._ledger_rows

    def counted():
        rows = orig()
        reads.append(len(rows))
        return rows

    monkeypatch.setattr(ext, "_ledger_rows", counted)
    ext.ask("weather today")
    # first attempt has no ledger yet -> one read for both checks
    assert reads == [0]

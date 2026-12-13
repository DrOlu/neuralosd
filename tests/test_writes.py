"""Write probes (3.11.14) — plan, apply once, undo, refuse, never guess.

Contract pinned here:

* a write probe NEVER executes on `ask`; the router mints a plan and returns a
  pending confirmation carrying the plan id;
* a plan is deterministic (same request, same id) and masked in the journal;
* apply is one-shot: a replayed apply is refused, not fired twice;
* the daily cap and a change freeze refuse in code, queue an exception, and are
  never retried automatically;
* undo reverses ONE applied target through the probe's declared undo, never a
  "last write";
* a torn trailing journal line is tolerated; damage in the middle refuses;
* `eval --execute` and `shapes --record` skip writes — they never fire one.
"""
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from neuralosd import probe as probe_dec
from neuralosd import writes
from neuralosd._cmd import writes as writes_cmd
from neuralosd.eval import evaluate
from neuralosd.hitl import ConfirmRequired, ConfirmStore
from neuralosd.instance import Instance
from neuralosd.router import NoResults, Router


# ── helpers ───────────────────────────────────────────────────────────────

def _write_probe(name="disable_stale_accounts", triggers=("disable stale accounts",),
                 fn=None, undo=None, args=None, confirm=False):
    fn = fn or (lambda **_kw: {"ok": True, "_target": "usr-1"})
    fn.__name__ = name
    return probe_dec(description=name.replace("_", " "), triggers=list(triggers),
                     args=args or {}, name=name, confirm=confirm,
                     write=True, undo=undo)(fn)


def _instance(tmp_path, probes):
    return Instance(name="t", probes=probes, state_dir=str(tmp_path))


def _plan(tmp_path, meta, args=None):
    return writes.plan(meta, args or {}, str(tmp_path))


# ── plan: deterministic, masked, no side effect ────────────────────────────

def test_a_plan_is_deterministic_and_writes_nothing(tmp_path):
    fired = []
    meta = _write_probe(fn=lambda: fired.append(1) or {"_target": "usr-1"})._probe
    first = _plan(tmp_path, meta)
    second = _plan(tmp_path, meta)
    assert first["plan_id"] == second["plan_id"]
    assert first["state"] == "planned"
    assert fired == []
    rows = writes.read_journal(str(tmp_path))
    assert len(rows) == 1 and rows[0]["op"] == "plan"


def test_a_plan_masks_pii_in_the_journal(tmp_path):
    meta = _write_probe(
        fn=lambda email: {"ok": True, "_target": "usr-1"},
        args={"email": {"type": "pattern",
                        "pattern": r"^([^@\s]+@[^@\s]+)$"}})._probe
    writes.plan(meta, {"email": "jane@acme.com"}, str(tmp_path))
    row = writes.read_journal(str(tmp_path))[0]
    assert row["args"]["email"] == "***masked***"
    assert "jane@acme.com" not in json.dumps(row)


def test_plan_refuses_unknown_arguments(tmp_path):
    meta = _write_probe()._probe
    with pytest.raises(writes.WriteRefused) as exc:
        writes.plan(meta, {"role": "admin"}, str(tmp_path))
    assert exc.value.reason == "invalid_arguments"


# ── apply: one-shot, journaled, retryable on failure ─────────────────────

def test_apply_fires_once_and_journals_the_target(tmp_path):
    fired = []
    meta = _write_probe(fn=lambda: fired.append(1) or {"_target": "usr-1"})._probe
    plan = _plan(tmp_path, meta)
    out = writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"])
    assert out["applied"] is True and out["target"] == "usr-1"
    assert fired == [1]
    assert writes.state_of(writes.read_journal(str(tmp_path)),
                           plan["plan_id"]) == "applied"


def test_a_replayed_apply_is_refused_not_fired_twice(tmp_path):
    fired = []
    meta = _write_probe(fn=lambda: fired.append(1) or {"_target": "usr-1"})._probe
    plan = _plan(tmp_path, meta)
    writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"])
    with pytest.raises(writes.WriteRefused) as exc:
        writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"])
    assert exc.value.reason == "write_duplicate"
    assert len(fired) == 1


def test_apply_without_a_plan_is_refused(tmp_path):
    meta = _write_probe()._probe
    with pytest.raises(writes.WriteRefused) as exc:
        writes.apply(meta, {}, str(tmp_path))
    assert exc.value.reason == "write_unplanned"


def test_apply_refuses_arguments_that_changed_since_the_plan(tmp_path):
    meta = _write_probe(
        fn=lambda email: {"_target": "usr-1"},
        args={"email": {"type": "pattern",
                        "pattern": r"^([^@\s]+@[^@\s]+)$"}})._probe
    plan = writes.plan(meta, {"email": "a@b.co"}, str(tmp_path))
    with pytest.raises(writes.WriteRefused) as exc:
        writes.apply(meta, {"email": "c@d.co"}, str(tmp_path),
                      plan_id=plan["plan_id"])
    assert exc.value.reason == "write_illegal"


def test_a_failed_apply_leaves_the_plan_retryable(tmp_path):
    calls = []

    def fn():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("target unavailable")
        return {"_target": "usr-1"}

    meta = _write_probe(fn=fn)._probe
    plan = _plan(tmp_path, meta)
    out = writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"])
    assert "target unavailable" in out["error"]
    assert writes.state_of(writes.read_journal(str(tmp_path)),
                           plan["plan_id"]) == "planned"
    again = writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"])
    assert again["applied"] is True


# ── undo: one specific target, declared by the probe ───────────────────────

def test_undo_reverses_the_target_the_plan_applied(tmp_path):
    undone = []
    meta = _write_probe(undo=lambda target, reason: undone.append((target, reason)))._probe
    plan = _plan(tmp_path, meta)
    writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"])
    out = writes.undo(meta, str(tmp_path), plan["plan_id"], reason="wrong role")
    assert out["undone"] is True and out["target"] == "usr-1"
    assert undone == [("usr-1", "wrong role")]


def test_undo_without_a_declared_undo_is_refused(tmp_path):
    meta = _write_probe()._probe
    plan = _plan(tmp_path, meta)
    writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"])
    with pytest.raises(writes.WriteRefused) as exc:
        writes.undo(meta, str(tmp_path), plan["plan_id"])
    assert exc.value.reason == "write_not_reversible"


def test_undo_before_apply_is_refused(tmp_path):
    meta = _write_probe(undo=lambda target, reason: None)._probe
    plan = _plan(tmp_path, meta)
    with pytest.raises(writes.WriteRefused) as exc:
        writes.undo(meta, str(tmp_path), plan["plan_id"])
    assert exc.value.reason == "write_illegal"


def test_undo_reverses_only_the_plan_it_names(tmp_path):
    undone = []
    meta = _write_probe(
        fn=lambda which: {"_target": which},
        undo=lambda target, reason: undone.append(target),
        args={"which": {"type": "enum", "values": ["a", "b"]}})._probe
    a = writes.plan(meta, {"which": "a"}, str(tmp_path))
    b = writes.plan(meta, {"which": "b"}, str(tmp_path))
    writes.apply(meta, {"which": "a"}, str(tmp_path), plan_id=a["plan_id"])
    writes.apply(meta, {"which": "b"}, str(tmp_path), plan_id=b["plan_id"])
    writes.undo(meta, str(tmp_path), a["plan_id"])
    assert undone == ["a"]
    assert writes.state_of(writes.read_journal(str(tmp_path)),
                           b["plan_id"]) == "applied"


# ── freeze, cap, policy: refused in code and queued ───────────────────────

def test_a_change_freeze_refuses_planning(tmp_path):
    meta = _write_probe()._probe
    Path(writes.freeze_path(str(tmp_path))).write_text("1", encoding="utf-8")
    with pytest.raises(writes.WriteRefused) as exc:
        _plan(tmp_path, meta)
    assert exc.value.reason == "write_frozen"
    assert writes.exceptions(str(tmp_path))[-1]["reason"] == "change freeze"


def test_a_change_freeze_refuses_applying_a_plan(tmp_path):
    meta = _write_probe()._probe
    plan = _plan(tmp_path, meta)
    Path(writes.freeze_path(str(tmp_path))).write_text("1", encoding="utf-8")
    with pytest.raises(writes.WriteRefused) as exc:
        writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"])
    assert exc.value.reason == "write_frozen"


def test_the_daily_cap_refuses_and_queues_the_apply(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURALOSD_MAX_WRITES_PER_DAY", "1")
    fired = []
    meta = _write_probe(fn=lambda: fired.append(1) or {"_target": "usr-1"})._probe
    first = _plan(tmp_path, meta)
    writes.apply(meta, {}, str(tmp_path), plan_id=first["plan_id"])
    second_meta = _write_probe(name="other_write",
                              triggers=("other write",))._probe
    second = _plan(tmp_path, second_meta)
    with pytest.raises(writes.WriteRefused) as exc:
        writes.apply(second_meta, {}, str(tmp_path),
                      plan_id=second["plan_id"])
    assert exc.value.reason == "write_capped"
    assert fired == [1]
    assert writes.exceptions(str(tmp_path))[-1]["reason"].startswith(
        "daily apply cap")


def test_a_policy_hook_refuses_and_queues(tmp_path):
    meta = _write_probe()._probe
    with pytest.raises(writes.WriteRefused) as exc:
        writes.plan(meta, {}, str(tmp_path),
                    policy_hooks=[lambda q, p, a: "not in the approved window"])
    assert exc.value.reason == "write_refused"
    assert writes.exceptions(str(tmp_path))[-1]["reason"] == \
        "not in the approved window"


def test_a_torn_trailing_journal_row_is_tolerated(tmp_path):
    meta = _write_probe()._probe
    plan = _plan(tmp_path, meta)
    with open(writes.journal_path(str(tmp_path)), "a", encoding="utf-8") as fh:
        fh.write('{"op": "plan", "plan_id": "torn"')
    out = writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"])
    assert out["applied"] is True


def test_corruption_in_the_middle_refuses_to_derive_state(tmp_path):
    meta = _write_probe()._probe
    _plan(tmp_path, meta)
    with open(writes.journal_path(str(tmp_path)), "a", encoding="utf-8") as fh:
        fh.write("not json\n")
        fh.write(json.dumps({"op": "plan", "plan_id": "plan-x"}) + "\n")
    with pytest.raises(writes.WriteRefused) as exc:
        writes.read_journal(str(tmp_path))
    assert exc.value.reason == "write_journal_corrupt"


# ── router: ask mints a plan, confirm applies it ──────────────────────────

def _router(tmp_path, probes):
    return Router(probes, cache_file=str(tmp_path / ".ask_cache.json"),
                  audit_file=str(tmp_path / "ask_audit.jsonl"),
                  config_dir=str(tmp_path))


def test_ask_never_executes_a_write_and_returns_the_plan(tmp_path):
    fired = []
    meta_probe = _write_probe(fn=lambda: fired.append(1) or {"_target": "usr-1"})
    router = _router(tmp_path, [meta_probe])
    with pytest.raises(ConfirmRequired) as exc:
        router.ask("disable stale accounts")
    assert exc.value.plan_id.startswith("plan-")
    assert fired == []


def test_confirm_applies_the_planned_write_exactly_once(tmp_path):
    fired = []
    meta_probe = _write_probe(fn=lambda: fired.append(1) or {"_target": "usr-1"})
    router = _router(tmp_path, [meta_probe])
    router.confirm_store = ConfirmStore()
    with pytest.raises(ConfirmRequired) as exc:
        router.ask("disable stale accounts")
    env = router.confirm_store.confirm(exc.value.token)
    assert env["mode"] == "applied" and env["results"][0]["_target"] == "usr-1"
    assert env["write"]["state"] == "applied"
    assert fired == [1]
    again = router.confirm_store.confirm(exc.value.token)
    assert again["code"] == "already_used"


def test_confirm_refuses_a_write_when_a_freeze_starts_after_the_plan(tmp_path):
    meta_probe = _write_probe()
    router = _router(tmp_path, [meta_probe])
    router.confirm_store = ConfirmStore()
    with pytest.raises(ConfirmRequired) as exc:
        router.ask("disable stale accounts")
    Path(writes.freeze_path(str(tmp_path))).write_text("1", encoding="utf-8")
    env = router.confirm_store.confirm(exc.value.token)
    assert env["mode"] == "refused"
    assert env["refusal_reason"] == "write_frozen"
    assert env["results"] is None


def test_a_write_probe_is_still_routed(tmp_path):
    meta_probe = _write_probe()
    router = _router(tmp_path, [meta_probe])
    assert router.dry_run("disable stale accounts")["probe"] == \
        "disable_stale_accounts"


# ── eval and shapes never fire a write ────────────────────────────────────

def test_eval_execute_skips_write_probes(tmp_path):
    fired = []
    probes = [
        _write_probe(fn=lambda: fired.append(1) or {"_target": "usr-1"}),
        probe_dec(description="count", triggers=["how many rows"], name="row_count")(
            lambda: {"count": 5}),
    ]
    inst = _instance(tmp_path, probes)
    report = evaluate(inst, str(tmp_path), execute=True)
    by = {p["probe"]: p for p in report["probes"]}
    assert by["disable_stale_accounts"]["execute"] == "skipped"
    assert by["disable_stale_accounts"]["reason"] == "write=True"
    assert by["row_count"]["execute"] == "ok"
    assert fired == []


def test_shapes_record_skips_write_probes(tmp_path):
    from neuralosd._cmd import shapes as shapes_cmd

    (tmp_path / "probes.py").write_text(
        "from neuralosd import probe\n\n"
        "@probe(description='x', triggers=['disable stale accounts'],\n"
        "       name='disable_stale_accounts', write=True)\n"
        "def disable_stale_accounts():\n"
        "    return {'_target': 'usr-1'}\n\n"
        "PROBES = [disable_stale_accounts]\n", encoding="utf-8")
    shapes_cmd.run(SimpleNamespace(dir=str(tmp_path), record=True,
                                   question=None, json=False))
    frozen = json.loads((tmp_path / "shapes.json").read_text(encoding="utf-8"))
    assert "disable_stale_accounts" not in frozen


def test_list_plans_reports_the_last_state(tmp_path):
    meta = _write_probe()._probe
    plan = _plan(tmp_path, meta)
    writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"])
    rows = writes.list_plans(str(tmp_path))
    assert rows[0]["plan_id"] == plan["plan_id"]
    assert rows[0]["state"] == "applied"
    assert rows[0]["target"] == "usr-1"


# ── the state machine's implicit edges ────────────────────────────────────

def test_a_read_probe_cannot_be_planned_or_applied(tmp_path):
    read = probe_dec(description="x", triggers=["x"], name="read_probe")(
        lambda: {"count": 1})
    with pytest.raises(writes.WriteRefused) as exc:
        writes.plan(read._probe, {}, str(tmp_path))
    assert exc.value.reason == "write_illegal"
    with pytest.raises(writes.WriteRefused) as exc:
        writes.apply(read._probe, {}, str(tmp_path))
    assert exc.value.reason == "write_illegal"


def test_concurrent_plans_append_exactly_one_row(tmp_path):
    meta = _write_probe()._probe
    barrier = threading.Barrier(8)
    ids = []

    def go():
        barrier.wait()
        ids.append(writes.plan(meta, {}, str(tmp_path))["plan_id"])

    threads = [threading.Thread(target=go) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(ids)) == 1
    plans = [r for r in writes.read_journal(str(tmp_path))
             if r["op"] == "plan"]
    assert len(plans) == 1


def test_asking_again_after_apply_refuses_duplicate(tmp_path):
    fired = []
    meta_probe = _write_probe(fn=lambda: fired.append(1) or
                              {"_target": "usr-1"})
    router = _router(tmp_path, [meta_probe])
    router.confirm_store = ConfirmStore()
    with pytest.raises(ConfirmRequired) as exc:
        router.ask("disable stale accounts")
    router.confirm_store.confirm(exc.value.token)
    with pytest.raises(NoResults) as exc:
        router.ask("disable stale accounts")
    assert exc.value.envelope["refusal_reason"] == "write_duplicate"
    assert fired == [1]


def test_reapply_after_undo_reverses_the_newest_target(tmp_path):
    targets = ["u1", "u2"]
    undone = []

    def fn():
        return {"_target": targets.pop(0)}

    meta = _write_probe(fn=fn,
                        undo=lambda target, reason: undone.append(target))._probe
    plan = _plan(tmp_path, meta)
    writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"])
    writes.undo(meta, str(tmp_path), plan["plan_id"])
    writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"])
    writes.undo(meta, str(tmp_path), plan["plan_id"])
    assert undone == ["u1", "u2"]


def test_exceptions_tolerate_a_torn_trailing_row(tmp_path):
    writes.record_exception(str(tmp_path), "plan-1", "p", "freeze")
    with open(writes.exceptions_path(str(tmp_path)), "a",
              encoding="utf-8") as fh:
        fh.write('{"op": "exception"')
    rows = writes.exceptions(str(tmp_path))
    assert len(rows) == 1


def test_writes_cli_reports_a_corrupt_journal_without_a_traceback(tmp_path):
    meta = _write_probe()._probe
    _plan(tmp_path, meta)
    with open(writes.journal_path(str(tmp_path)), "a",
              encoding="utf-8") as fh:
        fh.write("not json\n")
        fh.write(json.dumps({"op": "plan", "plan_id": "plan-x"}) + "\n")
    with pytest.raises(SystemExit) as exc:
        writes_cmd.run(SimpleNamespace(
            instance_dir=str(tmp_path), list=True, show=None, undo=None,
            reason=None, operator=None, exceptions=False, json=False))
    assert "corrupt" in str(exc.value)

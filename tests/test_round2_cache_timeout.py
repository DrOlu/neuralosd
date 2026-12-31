"""Round-2 upgrades: cache correctness, refresh, host identity, timeouts,
timestamp normalization, day grace and the refuse-stale policy.

All tests use synthetic instances and temporary directories; no live data.
"""
import datetime as dt
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

from neuralosd import (freshness_from_days, freshness_from_timestamp,
                       iso8601, normalize_timestamps, require_fresh_day,
                       assert_day_is_today, StaleDataError)
from neuralosd import probe as probe_dec
from neuralosd._cmd._common import load_instance
from neuralosd.api import ApiState, serve_api
from neuralosd.openapi_api import build_spec
from neuralosd.router import NoResults, Router, REFUSAL_REASONS
from neuralosd.shapes import find_naive_timestamps

LAGOS = dt.timezone(dt.timedelta(hours=1))


def _p(name, triggers, fn, **kw):
    fn.__name__ = name
    return probe_dec(description=kw.pop("description",
                                       name.replace("_", " ")),
                     triggers=triggers, name=name, **kw)(fn)


def _router(tmp_path, probes, **kw):
    kw.setdefault("cache_file", str(tmp_path / ".ask_cache.json"))
    kw.setdefault("audit_file", str(tmp_path / "ask_audit.jsonl"))
    kw.setdefault("config_dir", str(tmp_path))
    return Router(probes=probes, **kw)


def _write_instance(tmp_path, name, src, golden=None):
    d = tmp_path / name
    d.mkdir()
    (d / "probes.py").write_text(src, encoding="utf-8")
    (d / "golden.json").write_text(
        json.dumps({"items": golden or []}), encoding="utf-8")
    (d / "traps.json").write_text('{"items": []}', encoding="utf-8")
    return d


COUNTER_SRC = '''\
from neuralosd import probe

@probe(description="Cached counter", triggers=["cached counter"],
       cache_ttl_s=3600)
def cached_counter():
    return {"value": 1, "marker": "v1"}
'''


# ── T1 probe-source fingerprint ───────────────────────────────────────────

def test_code_hash_changes_on_edit_and_forces_cache_miss(tmp_path):
    d = _write_instance(tmp_path, "t1", COUNTER_SRC)
    inst1 = load_instance(str(d))
    r1 = inst1.router
    h1 = r1.code_hash
    assert isinstance(h1, str) and len(h1) == 64
    e1 = r1.ask("cached counter")
    assert e1["cached"] is False
    assert e1["code_hash"] == h1
    assert e1["results"][0]["marker"] == "v1"
    e2 = r1.ask("cached counter")
    assert e2["cached"] is True
    assert e2["code_hash"] == h1
    assert e2["results"][0]["marker"] == "v1"
    # cache entry carries code_hash and menu_version is unchanged by a body edit
    cache = json.loads((d / ".ask_cache.json").read_text(encoding="utf-8"))
    entry = next(iter(cache.values()))
    assert entry["code_hash"] == h1
    assert entry["menu_version"] == r1.menu_version
    # no edit => still a hit, fingerprint unchanged
    assert load_instance(str(d)).router.code_hash == h1
    assert load_instance(str(d)).router.ask("cached counter")["cached"] is True
    # edit the probe implementation; menu metadata stays identical
    (d / "probes.py").write_text(
        COUNTER_SRC.replace('"v1"', '"v2"'), encoding="utf-8")
    inst2 = load_instance(str(d))
    r2 = inst2.router
    h2 = r2.code_hash
    assert h2 != h1
    assert r2.menu_version == r1.menu_version
    e3 = r2.ask("cached counter")
    assert e3["cached"] is False
    assert e3["code_hash"] == h2
    assert e3["results"][0]["marker"] == "v2"
    # cache was refreshed with the new fingerprint
    cache2 = json.loads((d / ".ask_cache.json").read_text(encoding="utf-8"))
    assert any(v.get("code_hash") == h2 for v in cache2.values())


def test_code_hash_ignores_backups_and_pycache(tmp_path):
    d = _write_instance(tmp_path, "t2", COUNTER_SRC)
    r = load_instance(str(d)).router
    h1 = r.code_hash
    (d / "probes.py.bak-20261231").write_text("# backup\n", encoding="utf-8")
    (d / "__pycache__").mkdir(exist_ok=True)
    (d / "__pycache__" / "x.py").write_text("# cache\n", encoding="utf-8")
    r2 = Router(probes=load_instance(str(d)).probes, config_dir=str(d),
                cache_file=str(d / ".ask_cache.json"),
                audit_file=str(d / "ask_audit.jsonl"))
    assert r2.code_hash == h1


# ── T2 forced refresh and automatic stale refresh ─────────────────────────

def _clock_router(tmp_path, probes, when="refresh"):
    clock = {"now": dt.datetime(2026, 12, 31, 12, 0, tzinfo=dt.timezone.utc)}
    r = _router(tmp_path, probes, clock=lambda: clock["now"],
                cache_when_stale=when)
    return r, clock


def test_cache_when_stale_refreshes_by_default_and_serve_mode_keeps_stale(tmp_path):
    calls = {"n": 0}
    clock_box = {"now": dt.datetime(2026, 12, 31, 12, 0,
                                    tzinfo=dt.timezone.utc)}

    def fn():
        calls["n"] += 1
        return {"n": calls["n"],
                "_freshness": {
                    "data_as_of": clock_box["now"].isoformat(),
                    "max_age_s": 60, "kind": "timestamp"}}

    p1 = _p("data_now", ["data now"], fn)
    (tmp_path / "a").mkdir()
    r, clock = _clock_router(tmp_path / "a", [p1], when="refresh")
    e1 = r.ask("data now")
    assert e1["freshness"]["state"] == "fresh"
    assert e1["cached"] is False and calls["n"] == 1
    # same clock -> cache hit, not re-executed
    e2 = r.ask("data now")
    assert e2["cached"] is True and calls["n"] == 1
    # advance past max_age_s: cached entry re-evaluates stale -> refresh
    clock["now"] = clock["now"] + dt.timedelta(seconds=120)
    clock_box["now"] = clock["now"]
    e3 = r.ask("data now")
    assert calls["n"] == 2
    assert e3["cached"] is False
    assert e3["freshness"]["state"] == "fresh"
    # the refreshed answer is cached and updated
    e4 = r.ask("data now")
    assert calls["n"] == 2
    assert e4["cached"] is True
    assert e4["freshness"]["state"] == "fresh"
    assert e4["results"][0]["n"] == 2

    # serve mode: stale cached answer is served with its stale state
    calls2 = {"n": 0}
    cb2 = {"now": dt.datetime(2026, 12, 31, 12, 0, tzinfo=dt.timezone.utc)}

    def fn2():
        calls2["n"] += 1
        return {"n": calls2["n"],
                "_freshness": {"data_as_of": cb2["now"].isoformat(),
                               "max_age_s": 60, "kind": "timestamp"}}

    p2 = _p("data_now", ["data now"], fn2)
    (tmp_path / "b").mkdir()
    r_serve, clock2 = _clock_router(tmp_path / "b", [p2], when="serve")
    assert r_serve.ask("data now")["cached"] is False
    clock2["now"] = clock2["now"] + dt.timedelta(seconds=120)
    # probe's own clock seam is independent; keep data_as_of from first call
    e = r_serve.ask("data now")
    assert calls2["n"] == 1
    assert e["cached"] is True
    assert e["freshness"]["state"] == "stale"
    assert e["verification"]["freshness_gate"] == "stale"
    assert e["results"][0]["n"] == 1


def test_force_refresh_bypasses_cache_and_updates_it(tmp_path):
    state = {"n": 0}

    def fn():
        state["n"] += 1
        return {"n": state["n"]}

    p = _p("rows", ["rows count"], fn)
    r = _router(tmp_path, [p], ttl=3600)
    e1 = r.ask("rows count")
    assert e1["cached"] is False and e1["results"][0]["n"] == 1
    e2 = r.ask("rows count")
    assert e2["cached"] is True and e2["results"][0]["n"] == 1
    e3 = r.ask("rows count", use_cache=False)
    assert e3["cached"] is False and e3["results"][0]["n"] == 2
    e4 = r.ask("rows count")
    assert e4["cached"] is True and e4["results"][0]["n"] == 2


# ── T3 host + path identity in cache entries ──────────────────────────────

def test_cache_entry_host_and_path_identity_ignores_foreign_cache(tmp_path,
                                                                   monkeypatch):
    src = '''\
import os
from neuralosd import probe

@probe(description="Local value", triggers=["local value"], cache_ttl_s=3600)
def local_value():
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "value.txt"), encoding="utf-8") as fh:
        return {"value": fh.read().strip()}
'''
    a = _write_instance(tmp_path, "A", src)
    b = _write_instance(tmp_path, "B", src)
    (a / "value.txt").write_text("alpha", encoding="utf-8")
    (b / "value.txt").write_text("beta", encoding="utf-8")
    monkeypatch.setenv("NEURALOSD_CACHE_HOST", "hostA")
    ra = load_instance(str(a)).router
    ea = ra.ask("local value")
    assert ea["results"][0]["value"] == "alpha" and ea["cached"] is False
    cache_a = json.loads((a / ".ask_cache.json").read_text(encoding="utf-8"))
    entry = next(iter(cache_a.values()))
    assert entry["host"] == "hostA"
    assert entry["instance_path_hash"] == ra._cache_instance_path_hash()
    assert len(entry["instance_path_hash"]) == 16
    # same host, different instance path -> copied cache is a miss
    (b / ".ask_cache.json").write_text(
        (a / ".ask_cache.json").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("NEURALOSD_CACHE_HOST", "hostA")
    rb = load_instance(str(b)).router
    eb = rb.ask("local value")
    assert eb["results"][0]["value"] == "beta"
    assert eb["cached"] is False
    cache_b = json.loads((b / ".ask_cache.json").read_text(encoding="utf-8"))
    new_entries = [v for v in cache_b.values() if v.get("host") == "hostA"
                   and v.get("instance_path_hash") == rb._cache_instance_path_hash()]
    assert new_entries and new_entries[0]["payload"]["results"][0]["value"] == "beta"
    # different hostname, same path -> miss too
    (a / ".ask_cache.json").write_text(
        json.dumps({next(iter(cache_a)): entry}), encoding="utf-8")
    monkeypatch.setenv("NEURALOSD_CACHE_HOST", "hostZ")
    rz = load_instance(str(a)).router
    ez = rz.ask("local value")
    assert ez["cached"] is False
    cache_z = json.loads((a / ".ask_cache.json").read_text(encoding="utf-8"))
    assert any(v.get("host") == "hostZ" for v in cache_z.values())


def test_legacy_cache_entry_without_identity_still_loads(tmp_path):
    state = {"n": 0}

    def fn():
        state["n"] += 1
        return {"n": state["n"]}

    p = _p("rows", ["rows count"], fn)
    probe_meta_r = _router(tmp_path, [p], ttl=3600)
    e1 = probe_meta_r.ask("rows count")
    assert e1["results"][0]["n"] == 1
    cache = json.loads((tmp_path / ".ask_cache.json").read_text(encoding="utf-8"))
    entry = next(iter(cache.values()))
    legacy_entry = {k: v for k, v in entry.items()
                    if k not in ("host", "instance_path_hash", "code_hash")}
    legacy_key = probe_meta_r._key("rows count", include_code=False)
    (tmp_path / ".ask_cache.json").write_text(
        json.dumps({legacy_key: legacy_entry}), encoding="utf-8")
    r2 = _router(tmp_path, [p], ttl=3600)
    e2 = r2.ask("rows count")
    assert e2["cached"] is True
    assert e2["results"][0]["n"] == 1


# ── T4 timeout enforcement across golden/eval/shapes ──────────────────────

SLOW_SRC = '''\
import time
from neuralosd import probe

@probe(description="Slow probe", triggers=["slow probe"], timeout_s=0.05)
def slow_probe():
    time.sleep(0.5)
    return {"slow": True}

@probe(description="Fast probe", triggers=["fast probe"])
def fast_probe():
    return {"fast": True}

@probe(description="No-declared-timeout slow probe",
       triggers=["undeclared slow"], timeout_s=0)
def undeclared_slow():
    time.sleep(0.3)
    return {"slow": 2}
'''


def test_golden_timeout_line_continues_and_exits_nonzero(tmp_path, capsys):
    d = _write_instance(tmp_path, "slowinst", SLOW_SRC, golden=[
        {"q": "slow probe", "expect_probe": "slow_probe"},
        {"q": "fast probe", "expect_probe": "fast_probe"},
    ])
    inst = load_instance(str(d))
    t0 = time.time()
    summary = inst.golden_run(json.loads(
        (d / "golden.json").read_text(encoding="utf-8")))
    elapsed = time.time() - t0
    out = capsys.readouterr().out
    assert elapsed < 0.45
    assert summary["timeouts"] == 1
    assert summary["wrong"] == 1
    assert summary["correct"] == 1
    lines = out.splitlines()
    timeout_lines = [l for l in lines if l.startswith("TIMEOUT")]
    assert timeout_lines and "slow probe" in timeout_lines[0]
    assert any(l.startswith("PASS") and "fast probe" in l for l in lines)
    # the later fast case ran despite the earlier timeout
    assert lines.index(timeout_lines[0]) < next(
        i for i, l in enumerate(lines)
        if l.startswith("PASS") and "fast probe" in l)


def test_golden_cli_case_timeout_and_max_seconds(tmp_path, capsys, monkeypatch):
    from neuralosd import cli
    d = _write_instance(tmp_path, "slowcli", SLOW_SRC, golden=[
        {"q": "slow probe", "expect_probe": "slow_probe"},
        {"q": "fast probe", "expect_probe": "fast_probe"},
    ])
    # --case-timeout overrides the probe declaration
    monkeypatch.setattr(sys, "argv", [
        "neuralosd", "golden", "--dir", str(d), "--case-timeout", "0.05"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 1
    out = capsys.readouterr().out
    assert "TIMEOUT" in out and "fast probe" in out
    # --max-seconds 0 makes every case time out and exits non-zero
    monkeypatch.setattr(sys, "argv", [
        "neuralosd", "golden", "--dir", str(d), "--max-seconds", "0"])
    with pytest.raises(SystemExit) as e2:
        cli.main()
    assert e2.value.code == 1
    out2 = capsys.readouterr().out
    assert out2.count("TIMEOUT") >= 2
    assert not any(line.startswith("PASS") for line in out2.splitlines())


def test_eval_execute_enforces_timeout_and_caps(tmp_path):
    from neuralosd.eval import evaluate
    d = _write_instance(tmp_path, "slowinst2", SLOW_SRC)
    inst = load_instance(str(d))
    report = evaluate(inst, str(d), execute=True)
    rows = {p["probe"]: p for p in report["probes"]}
    assert rows["slow_probe"]["execute"] == "timeout"
    assert rows["slow_probe"]["timeout"] is True
    assert rows["fast_probe"]["execute"] == "ok"
    assert report["summary"]["timeouts"] >= 1
    assert report["summary"]["ok"] is False
    # case_timeout override on a probe with timeout_s=0
    report2 = evaluate(inst, str(d), execute=True, case_timeout=0.05)
    rows2 = {p["probe"]: p for p in report2["probes"]}
    assert rows2["undeclared_slow"]["execute"] == "timeout"
    # max_seconds=0 marks remaining probes timed out
    report3 = evaluate(inst, str(d), execute=True, max_seconds=0)
    assert report3["summary"]["timeouts"] >= 1
    assert report3["summary"]["ok"] is False


def test_eval_cli_exposes_timeout_flags():
    from neuralosd import cli
    a = cli.build_parser().parse_args(
        ["eval", ".", "--max-seconds", "5", "--case-timeout", "0.5"])
    assert a.max_seconds == 5.0 and a.case_timeout == 0.5
    g = cli.build_parser().parse_args(
        ["golden", "--dir", ".", "--max-seconds", "3", "--case-timeout", "1"])
    assert g.max_seconds == 3.0 and g.case_timeout == 1.0


def test_shapes_enforces_probe_timeout(tmp_path, capsys):
    from types import SimpleNamespace
    from neuralosd._cmd import shapes as shapes_cmd
    d = _write_instance(tmp_path, "shapeslow", SLOW_SRC)
    t0 = time.time()
    with pytest.raises(SystemExit) as e:
        shapes_cmd.run(SimpleNamespace(dir=str(d), record=True, question=None,
                                       json=True, case_timeout=0.05))
    assert time.time() - t0 < 1.0
    assert e.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["timeouts"] == 2
    row = next(r for r in report["report"] if r["probe"] == "slow_probe")
    assert row["status"] == "timeout"
    assert any(r["probe"] == "undeclared_slow" and r["status"] == "timeout"
               for r in report["report"])


# ── T5 timestamp normalization + source lint ──────────────────────────────

def test_normalize_timestamps_requires_explicit_tz_and_normalizes():
    naive = {"fetched_utc": "2026-12-30 23:50:00",
             "db_now": "2026-12-30T23:50:02",
             "nested": [{"updated_at": "2026-12-29 08:00:00"}],
             "text": "at 2026-12-30 23:50:00 ok",
             "aware": "2026-12-30T23:50:00Z",
             "aware2": "2026-12-30T23:50:00+02:00",
             "day": "2026-12-30"}
    out = normalize_timestamps(naive, tz="+01:00")
    assert out["fetched_utc"] == "2026-12-30T23:50:00+01:00"
    assert out["db_now"] == "2026-12-30T23:50:02+01:00"
    assert out["nested"][0]["updated_at"] == "2026-12-29T08:00:00+01:00"
    assert out["text"] == "at 2026-12-30T23:50:00+01:00 ok"
    assert out["aware"] == "2026-12-30T23:50:00Z"
    assert out["aware2"] == "2026-12-30T23:50:00+02:00"
    assert out["day"] == "2026-12-30"
    # original is not mutated
    assert naive["fetched_utc"] == "2026-12-30 23:50:00"
    utc = normalize_timestamps({"t": "2026-12-30 23:50:00"}, tz="UTC")
    assert utc["t"] == "2026-12-30T23:50:00Z"
    lag = normalize_timestamps({"t": "2026-12-30 23:50:00"},
                               tz="Africa/Lagos")
    assert lag["t"] == "2026-12-30T23:50:00+01:00"
    for bad in (None, "", "   ", "Mars/Phobos", "not-a-zone"):
        with pytest.raises(ValueError):
            normalize_timestamps({"t": "2026-12-30 23:50:00"}, tz=bad)
    with pytest.raises(ValueError):
        normalize_timestamps({"t": "2026-12-30 23:50:00"})


def test_fixture_naive_strings_helper_to_iso_no_warnings(tmp_path):
    src = '''\
from neuralosd import probe, normalize_timestamps

@probe(description="DB snapshot", triggers=["db snapshot"])
def db_snapshot():
    raw = {"fetched_utc": "2026-12-30 23:50:00",
           "db_now": "2026-12-30T23:50:02",
           "rows": [{"updated_at": "2026-12-29 08:00:00"}]}
    return normalize_timestamps(raw, tz="+01:00")

@probe(description="Naive snapshot", triggers=["naive snapshot"])
def naive_snapshot():
    return {"fetched_utc": "2026-12-30 23:50:00"}
'''
    d = _write_instance(tmp_path, "dbtime", src)
    inst = load_instance(str(d))
    env = inst.ask("db snapshot")
    assert env["results"][0]["fetched_utc"] == "2026-12-30T23:50:00+01:00"
    assert env["results"][0]["db_now"] == "2026-12-30T23:50:02+01:00"
    assert not any(w.get("code") == "naive_timestamp"
                   for w in (env.get("warnings") or []))
    assert find_naive_timestamps(env["results"]) == []
    env2 = inst.ask("naive snapshot")
    assert any(w.get("code") == "naive_timestamp"
               for w in (env2.get("warnings") or []))


def test_lint_reports_naive_timestamp_source_aware(tmp_path, capsys):
    from types import SimpleNamespace
    from neuralosd._cmd import lint as lint_cmd
    src = '''\
import datetime
from neuralosd import probe

@probe(description="Naive format", triggers=["naive format"])
def naive_format():
    return {"at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "literal": "2026-12-30 23:50:00"}
'''
    d = _write_instance(tmp_path, "naivesrc", src)
    with pytest.raises(SystemExit) as e:
        lint_cmd.run(SimpleNamespace(menu=str(d), top=8))
    assert e.value.code == 1
    report = json.loads(capsys.readouterr().out)
    findings = report["naive_timestamps"]
    assert len(findings) >= 2
    assert all(f["code"] == "naive_timestamp" for f in findings)
    assert all(f["source"] == "python" and f["path"] == "probes.py"
               for f in findings)
    assert all(isinstance(f["line"], int) and f["line"] > 0 for f in findings)
    assert any("strftime" in f["message"] for f in findings)
    # a clean source produces no naive_timestamp findings
    clean = _write_instance(tmp_path, "cleansrc", COUNTER_SRC)
    lint_cmd.run(SimpleNamespace(menu=str(clean), top=8))
    out = json.loads(capsys.readouterr().out)
    assert out.get("naive_timestamps") == []


# ── T6 day-granularity grace window ───────────────────────────────────────

def test_day_grace_helpers_with_frozen_clock():
    days = [{"date": "2026-12-30"}]
    at_0010 = dt.datetime(2026, 12, 31, 0, 10, tzinfo=LAGOS)
    at_0045 = dt.datetime(2026, 12, 31, 0, 45, tzinfo=LAGOS)
    assert assert_day_is_today(days, tz="Africa/Lagos", now=at_0010,
                               grace_s=1800) is True
    fr = require_fresh_day(days, tz="Africa/Lagos", now=at_0010,
                           max_age_s=86400, grace_s=1800)
    assert fr["grace_s"] == 1800
    with pytest.raises(StaleDataError):
        assert_day_is_today(days, tz="Africa/Lagos", now=at_0045,
                            grace_s=1800)
    # no grace_s keeps the old exact behaviour
    with pytest.raises(StaleDataError):
        assert_day_is_today(days, tz="Africa/Lagos", now=at_0010)
    fr0 = require_fresh_day(days, tz="Africa/Lagos", now=at_0010,
                            max_age_s=86400)
    assert "grace_s" not in fr0


def test_day_grace_router_frozen_clock_and_freshness_fields(tmp_path):
    day = "2026-12-30"
    day_obj = dt.datetime(2026, 12, 31, 0, 10, tzinfo=LAGOS)

    def fn():
        return {"value": 1, "_freshness": freshness_from_days(
            [{"date": day}], tz="Africa/Lagos", max_age_s=86400,
            grace_s=1800)}

    p = _p("today_probe", ["today probe"], fn)
    r = _router(tmp_path, [p], clock=lambda: day_obj)
    env = r.ask("today probe", use_cache=False)
    assert env["freshness"]["state"] == "fresh"
    assert env["verification"]["freshness_gate"] == "passed"
    assert env["freshness"]["grace_s"] == 1800
    assert env["freshness"]["grace_until"] == "2026-12-30T23:30:00Z"
    # at 00:45 local (23:45Z) the grace window is over
    r._clock = lambda: dt.datetime(2026, 12, 31, 0, 45, tzinfo=LAGOS)
    env2 = r.ask("today probe", use_cache=False)
    assert env2["freshness"]["state"] == "stale"
    assert env2["verification"]["freshness_gate"] == "stale"
    # daytime with today's bucket is unchanged/fresh
    def fn_today():
        return {"value": 1, "_freshness": freshness_from_days(
            [{"date": "2026-12-31"}], tz="Africa/Lagos", max_age_s=86400,
            grace_s=1800)}

    r_today = _router(tmp_path / "t", [
        _p("today_probe", ["today probe"], fn_today)],
        clock=lambda: dt.datetime(2026, 12, 31, 12, 0, tzinfo=LAGOS))
    env3 = r_today.ask("today probe", use_cache=False)
    assert env3["freshness"]["state"] == "fresh"
    # no grace_s keeps old behaviour (stale at 00:10 for yesterday)
    def fn0():
        return {"value": 1, "_freshness": freshness_from_days(
            [{"date": day}], tz="Africa/Lagos", max_age_s=86400)}

    r0 = _router(tmp_path / "n", [_p("today_probe", ["today probe"], fn0)],
                 clock=lambda: dt.datetime(2026, 12, 31, 0, 10, tzinfo=LAGOS))
    env0 = r0.ask("today probe", use_cache=False)
    assert env0["freshness"]["state"] == "stale"
    assert "grace_s" not in env0["freshness"]


def test_day_grace_survives_cache_re_evaluation(tmp_path):
    clock_box = {"now": dt.datetime(2026, 12, 31, 0, 10, tzinfo=LAGOS)}
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        return {"value": calls["n"], "_freshness": freshness_from_days(
            [{"date": "2026-12-30"}], tz="Africa/Lagos", max_age_s=86400,
            grace_s=1800)}

    p = _p("today_probe", ["today probe"], fn,
           freshness={"max_age_s": 86400, "kind": "day",
                      "timezone": "Africa/Lagos", "grace_s": 1800})
    r = _router(tmp_path, [p], clock=lambda: clock_box["now"])
    e1 = r.ask("today probe")
    assert e1["freshness"]["state"] == "fresh"
    e2 = r.ask("today probe")
    assert e2["cached"] is True
    assert e2["freshness"]["state"] == "fresh"
    assert e2["freshness"]["grace_until"] == "2026-12-30T23:30:00Z"
    assert calls["n"] == 1
    # after grace expires the stale cached entry refreshes (and re-evaluates
    # as stale for yesterday's bucket)
    clock_box["now"] = dt.datetime(2026, 12, 31, 0, 45, tzinfo=LAGOS)
    e3 = r.ask("today probe")
    assert calls["n"] == 2
    assert e3["freshness"]["state"] == "stale"


# ── T7 optional core stale policy ─────────────────────────────────────────

STALE_SRC = '''\
def _stale_freshness():
    return {"data_as_of": "2026-10-29T00:00:00+01:00",
            "kind": "day", "timezone": "Africa/Lagos", "max_age_s": 86400}
'''

STALE_SRC = '''\
from neuralosd import probe, freshness_from_days

@probe(description="Stale metric", triggers=["stale metric"])
def stale_metric():
    days = [{"date": "2026-10-29"}]
    return {"days": days, "_freshness": freshness_from_days(
        days, tz="Africa/Lagos", max_age_s=86400)}

@probe(description="Current metric", triggers=["current metric"])
def current_metric():
    import datetime
    days = [{"date": datetime.datetime.now(datetime.timezone.utc)
             .date().isoformat()}]
    return {"days": days, "_freshness": freshness_from_days(
        days, tz="UTC", max_age_s=86400)}
'''


def test_stale_policy_default_off_and_refuse_envelope(tmp_path):
    assert "stale_data" in REFUSAL_REASONS
    src = STALE_SRC
    probes = []
    d = _write_instance(tmp_path, "stale", src)
    # default off: stale answer is returned with freshness state stale
    inst = load_instance(str(d))
    env = inst.ask("stale metric", use_cache=False)
    assert env["mode"] == "deterministic"
    assert env["results"][0]["days"][0]["date"] == "2026-10-29"
    assert env["freshness"]["state"] == "stale"
    assert env["verification"]["freshness_gate"] == "stale"
    # refuse_stale=True refuses with stale_data while carrying freshness/data_as_of
    r = inst.router
    r.refuse_stale = True
    with pytest.raises(NoResults) as e:
        r.ask("stale metric", use_cache=False)
    out = e.value.envelope
    assert out["mode"] == "refused"
    assert out["refusal_reason"] == "stale_data"
    assert out["probe"] is None
    assert out["results"] is None
    assert out["stale_probe"] == "stale_metric"
    assert out["freshness"]["state"] == "stale"
    assert out["data_as_of"] == "2026-10-29T00:00:00+01:00"
    assert "stale_data" in out["error"]
    assert out["audit"]["seq"] >= 1
    assert out["verification"]["freshness_gate"] == "stale"
    # fresh answer is unaffected
    fresh = r.ask("current metric", use_cache=False)
    assert fresh["freshness"]["state"] == "fresh"
    assert fresh["results"][0]["days"]
    # env var opt-in also works on a new router
    os.environ["NEURALOSD_REFUSE_STALE"] = "1"
    try:
        inst2 = load_instance(str(d))
        assert inst2.router.refuse_stale is True
        with pytest.raises(NoResults) as e2:
            inst2.ask("stale metric", use_cache=False)
        assert e2.value.envelope["refusal_reason"] == "stale_data"
    finally:
        os.environ.pop("NEURALOSD_REFUSE_STALE", None)
    # router.json config hook also works
    (d / "router.json").write_text(json.dumps({"refuse_stale": True}),
                                   encoding="utf-8")
    inst3 = load_instance(str(d))
    assert inst3.router.refuse_stale is True
    (d / "router.json").unlink()


def test_stale_policy_cli_exit_2_and_http_422(tmp_path, capsys, monkeypatch):
    from neuralosd import cli
    d = _write_instance(tmp_path, "stalecli", STALE_SRC)
    # CLI --refuse-stale
    monkeypatch.setattr(sys, "argv", [
        "neuralosd", "ask", "--instance-dir", str(d), "--refuse-stale",
        "stale metric"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 2
    env = json.loads(capsys.readouterr().out)
    assert env["refusal_reason"] == "stale_data"
    assert env["freshness"]["state"] == "stale"
    assert env["data_as_of"] == "2026-10-29T00:00:00+01:00"
    # without the flag the stale answer prints and exits 0
    monkeypatch.setattr(sys, "argv", [
        "neuralosd", "ask", "--instance-dir", str(d), "stale metric"])
    cli.main()
    env_ok = json.loads(capsys.readouterr().out)
    assert env_ok["mode"] == "deterministic"
    assert env_ok["freshness"]["state"] == "stale"
    # HTTP with refuse_stale enabled
    monkeypatch.setenv("NEURALOSD_REFUSE_STALE", "1")
    try:
        inst = load_instance(str(d))
        port = _free_port()
        state = ApiState("stalecli", str(d), inst)
        threading.Thread(target=serve_api, kwargs={
            "instance_dirs": [str(d)], "states": [state],
            "host": "127.0.0.1", "port": port, "api_keys": ["testkey"],
            "quiet": True}, daemon=True).start()
        base = f"http://127.0.0.1:{port}"
        for _ in range(120):
            try:
                urllib.request.urlopen(base + "/healthz", timeout=1).read()
                break
            except Exception:
                time.sleep(0.05)
        code, out = _req(base, "POST", "/v1/instances/stalecli/ask",
                         {"question": "stale metric"})
        assert code == 422
        assert out["ok"] is False and out["refusal_reason"] == "stale_data"
        assert out["freshness"]["state"] == "stale"
        assert out["data_as_of"] == "2026-10-29T00:00:00+01:00"
        assert out["stale_probe"] == "stale_metric"
        code, out2 = _req(base, "POST", "/ask", {"question": "stale metric"})
        assert code == 422
        assert out2["refusal_reason"] == "stale_data"
        assert out2["freshness"]["state"] == "stale"
        code, fresh = _req(base, "POST", "/v1/instances/stalecli/ask",
                           {"question": "current metric"})
        assert code == 200 and fresh["ok"] is True
        assert fresh["freshness"]["state"] == "fresh"
    finally:
        monkeypatch.delenv("NEURALOSD_REFUSE_STALE", raising=False)


def test_serve_flag_refuse_stale_sets_env():
    from neuralosd import cli
    a = cli.build_parser().parse_args(
        ["serve", "--instance-dir", ".", "--refuse-stale"])
    assert a.refuse_stale is True
    a2 = cli.build_parser().parse_args(
        ["ask", "--instance-dir", ".", "--refresh", "q"])
    assert a2.refresh is True
    a3 = cli.build_parser().parse_args(
        ["ask", "--instance-dir", ".", "--no-cache", "q"])
    assert a3.refresh is True


# ── T8 envelope/API consistency, OpenAPI and health re-evaluation ─────────

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _req(base, method, path, body=None, key="testkey"):
    hdrs = {"Content-Type": "application/json"}
    if key:
        hdrs["Authorization"] = f"Bearer {key}"
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, headers=hdrs,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def test_cli_and_http_cache_metadata_and_refresh_fields(tmp_path, capsys,
                                                        monkeypatch):
    from neuralosd import cli
    import neuralosd
    src = '''\
from neuralosd import probe

@probe(description="Rows count", triggers=["rows count"], cache_ttl_s=3600)
def rows_count():
    return {"count": 3, "_summary": {"text": "three rows",
                                     "headline": {"count": 3}}}
'''
    d = _write_instance(tmp_path, "consistent", src)
    # CLI fresh + cached hit
    monkeypatch.setattr(sys, "argv", [
        "neuralosd", "ask", "--instance-dir", str(d), "rows count"])
    cli.main()
    c1 = json.loads(capsys.readouterr().out)
    assert c1["cached"] is False
    assert c1["code_hash"]
    assert c1["checked_at"].endswith("Z")
    cli.main()
    c2 = json.loads(capsys.readouterr().out)
    assert c2["cached"] is True
    assert c2["code_hash"] == c1["code_hash"]
    assert c2["cached_at"].endswith("Z")
    assert c2["checked_at"].endswith("Z")
    assert isinstance(c2["age_s"], int) and c2["age_s"] >= 0
    assert c2["results"] == c1["results"]
    # --refresh forces re-execution
    monkeypatch.setattr(sys, "argv", [
        "neuralosd", "ask", "--instance-dir", str(d), "--refresh",
        "rows count"])
    cli.main()
    c3 = json.loads(capsys.readouterr().out)
    assert c3["cached"] is False
    # HTTP: /v1 and legacy /ask carry the same fields
    inst = load_instance(str(d))
    state = ApiState("consistent", str(d), inst)
    port = _free_port()
    threading.Thread(target=serve_api, kwargs={
        "instance_dirs": [str(d)], "states": [state],
        "host": "127.0.0.1", "port": port, "api_keys": ["testkey"],
        "quiet": True}, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(120):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1).read()
            break
        except Exception:
            time.sleep(0.05)
    code, h1 = _req(base, "POST", "/v1/instances/consistent/ask",
                    {"question": "rows count"})
    assert code == 200
    for key in ("cached", "cached_at", "checked_at", "age_s", "code_hash",
                "freshness", "verification", "audit", "summary", "headline",
                "warnings"):
        if key in ("warnings",):
            continue
        assert key in h1, key
    assert h1["cached"] is True and h1["cached_at"].endswith("Z")
    assert h1["checked_at"].endswith("Z")
    assert isinstance(h1["age_s"], int)
    assert h1["code_hash"] == c1["code_hash"]
    assert h1["audit"]["seq"] >= 1
    code, l1 = _req(base, "POST", "/ask", {"question": "rows count"})
    assert code == 200
    for key in ("cached", "cached_at", "checked_at", "age_s", "code_hash",
                "freshness", "verification", "audit", "summary", "headline"):
        assert key in l1, key
    assert l1["cached"] is True
    assert l1["code_hash"] == h1["code_hash"]
    assert l1["freshness"]["state"] == h1["freshness"]["state"]
    assert l1["audit"]["seq"] >= 1
    # HTTP refresh via body and query forces execution
    code, r1 = _req(base, "POST", "/v1/instances/consistent/ask",
                    {"question": "rows count", "refresh": True})
    assert code == 200 and r1["cached"] is False
    code, r2 = _req(base, "POST", "/v1/instances/consistent/ask?refresh=1",
                    {"question": "rows count"})
    assert code == 200 and r2["cached"] is False
    code, r3 = _req(base, "POST", "/ask",
                    {"question": "rows count", "refresh": True})
    assert code == 200 and r3["cached"] is False
    # after refresh the cache holds the new answer
    code, r4 = _req(base, "POST", "/v1/instances/consistent/ask",
                    {"question": "rows count"})
    assert r4["cached"] is True


def test_openapi_exposes_round2_fields_and_stale_data():
    spec = build_spec("127.0.0.1", 9998)
    env = spec["components"]["schemas"]["Envelope"]["properties"]
    assert "code_hash" in env
    assert "stale_probe" in env
    assert "stale_data" in env["refusal_reason"].get("description", "")
    fresh = spec["components"]["schemas"]["Freshness"]["properties"]
    assert "grace_s" in fresh and "grace_until" in fresh
    ask = spec["components"]["schemas"]["AskRequest"]["properties"]
    assert "refresh" in ask
    assert "refresh" in ask["options"]["properties"]
    resp = spec["components"]["schemas"]["AskResponse"]["properties"]
    for key in ("code_hash", "cached", "cached_at", "checked_at", "age_s",
                "timeout", "warnings", "stale_probe"):
        assert key in resp, key
    # probe-level OpenAPI via an instance
    p = _p("declared", ["declared"], lambda: {"x": 1},
           freshness={"max_age_s": 60, "kind": "day", "grace_s": 1800})
    from neuralosd.instance import Instance
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        doc = Instance(name="t", probes=[p], state_dir=td).openapi()
    props = doc["paths"]["/probes/declared"]["post"]["responses"]["200"][
        "content"]["application/json"]["schema"]["properties"]
    assert "code_hash" in props
    assert "grace_until" in doc["components"]["schemas"]["Freshness"][
        "properties"]
    assert doc["paths"]["/probes/declared"]["post"][
        "x-neuralos-freshness"]["grace_s"] == 1800


def test_instances_health_re_evaluates_freshness_from_cache(tmp_path):
    from neuralosd import instances as std
    src = '''\
import datetime
from neuralosd import probe, freshness_from_timestamp

@probe(description="Fresh metric", triggers=["fresh metric"])
def fresh_metric():
    return {"value": 1, "_freshness": freshness_from_timestamp(
        datetime.datetime.now(datetime.timezone.utc), max_age_s=1)}
'''
    d = _write_instance(tmp_path, "healthre", src)
    inst = load_instance(str(d))
    env = inst.ask("fresh metric", use_cache=False)
    assert env["freshness"]["state"] == "fresh"
    # immediately: still fresh per latest cache/audit evidence
    info = std.instance_health(str(d), router=inst.router)
    assert info["health"] == "fresh"
    assert info["data_as_of"]
    # wait past max_age_s: health re-evaluates to stale without a new ask
    # (age_seconds truncates to whole seconds, so wait until it is > 1)
    time.sleep(2.05)
    info2 = std.instance_health(str(d), router=inst.router)
    assert info2["health"] == "stale"
    assert info2["freshness"]["state"] == "stale"
    assert info2["last_checked_at"].endswith("Z")
    # API listing uses the same re-evaluated health
    port = _free_port()
    state = ApiState("healthre", str(d), inst)
    threading.Thread(target=serve_api, kwargs={
        "instance_dirs": [str(d)], "states": [state],
        "host": "127.0.0.1", "port": port, "api_keys": ["testkey"],
        "quiet": True}, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(120):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1).read()
            break
        except Exception:
            time.sleep(0.05)
    code, listed = _req(base, "GET", "/v1/instances")
    assert code == 200
    item = listed["instances"][0]
    assert item["health"] == "stale"
    assert item["freshness"]["state"] == "stale"


def test_max_seconds_caps_a_slow_probe_execution(tmp_path):
    from neuralosd.eval import evaluate
    src = '''\
import time
from neuralosd import probe

@probe(description="Hanging probe", triggers=["hanging probe"], timeout_s=0)
def hanging_probe():
    time.sleep(0.5)
    return {"late": True}
'''
    d = _write_instance(tmp_path, "caps", src, golden=[
        {"q": "hanging probe", "expect_probe": "hanging_probe"}])
    inst = load_instance(str(d))
    t0 = time.time()
    summary = inst.golden_run(json.loads(
        (d / "golden.json").read_text(encoding="utf-8")), max_seconds=0.05)
    assert time.time() - t0 < 0.4
    assert summary["timeouts"] >= 1
    assert summary["wrong"] >= 1
    t1 = time.time()
    report = evaluate(inst, str(d), execute=True, max_seconds=0.05)
    assert time.time() - t1 < 0.4
    row = next(p for p in report["probes"]
               if p["probe"] == "hanging_probe")
    assert row["execute"] == "timeout"
    assert report["summary"]["timeouts"] >= 1
    assert report["summary"]["ok"] is False


def test_probe_run_api_enforces_probe_timeout(tmp_path):
    src = '''\
import time
from neuralosd import probe

@probe(description="Slow probe", triggers=["slow probe"], timeout_s=0.05)
def slow_probe():
    time.sleep(0.4)
    return {"slow": True}
'''
    d = _write_instance(tmp_path, "prun", src)
    inst = load_instance(str(d))
    port = _free_port()
    state = ApiState("prun", str(d), inst)
    threading.Thread(target=serve_api, kwargs={
        "instance_dirs": [str(d)], "states": [state],
        "host": "127.0.0.1", "port": port, "api_keys": ["testkey"],
        "quiet": True}, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(120):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1).read()
            break
        except Exception:
            time.sleep(0.05)
    t0 = time.time()
    code, out = _req(base, "POST", "/v1/instances/prun/probes/slow_probe/run",
                     {"args": {}})
    assert time.time() - t0 < 0.35
    assert code == 504
    assert out.get("timeout") is True
    assert out.get("code") == "timeout"

"""Freshness, timezone, summary, HTTP cache/timeout, suggestions, fleet and
audit-linkage upgrades (T1–T8).

All tests use synthetic probes and temporary directories; no live data or
credentials are touched.
"""
import datetime as dt
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest

from neuralosd import (assert_day_is_today, freshness_from_days,
                       freshness_from_timestamp, iso8601,
                       require_fresh_day, StaleDataError)
from neuralosd import probe as probe_dec
from neuralosd._cmd._common import load_instance
from neuralosd.api import ApiState, serve_api
from neuralosd.openapi_api import ROUTES, build_spec, route_paths
from neuralosd.probe import ProbeMeta
from neuralosd.router import (REFUSAL_REASONS, NoResults, Router,
                              _probe_timeout, _freshness_envelope)
from neuralosd.shapes import client_view, find_naive_timestamps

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


AIOP3_DAY = {"date": "2026-10-29", "runs": 765, "up": 764, "down": 1,
             "availability_pct": 99.869, "avg_latency_ms": 190.0,
             "p95_latency_ms": 64, "max_latency_ms": 70963}


def _availability_probe(days, tz="Africa/Lagos", max_age_s=86400, **kw):
    def fn():
        return {"days": days,
                "_freshness": require_fresh_day(days, tz=tz,
                                                max_age_s=max_age_s)}
    return _p("availability_today", ["availability today", "today availability"],
              fn, **kw)


# ── T1 freshness contract ─────────────────────────────────────────────────

def test_iso8601_refuses_naive_and_formats_utc():
    aware = dt.datetime(2026, 10, 29, 12, 0, tzinfo=dt.timezone.utc)
    assert iso8601(aware) == "2026-10-29T12:00:00Z"
    assert iso8601(dt.datetime(2026, 10, 29, 13, 0, tzinfo=LAGOS)) == \
        "2026-10-29T12:00:00Z"
    with pytest.raises(ValueError):
        iso8601(dt.datetime(2026, 10, 29, 12, 0))
    with pytest.raises(TypeError):
        iso8601("2026-10-29T12:00:00Z")


def test_freshness_helpers():
    fr = freshness_from_days([AIOP3_DAY], tz="Africa/Lagos",
                             max_age_s=86400)
    assert fr["data_as_of"] == "2026-10-29T00:00:00+01:00"
    assert fr["kind"] == "day" and fr["timezone"] == "Africa/Lagos"
    assert fr["max_age_s"] == 86400
    with pytest.raises(ValueError):
        freshness_from_timestamp("2026-12-22 23:57:49")
    ts = freshness_from_timestamp("2026-12-22T23:57:49+01:00",
                                  max_age_s=60)
    assert ts["data_as_of"] == "2026-12-22T23:57:49+01:00"
    assert ts["kind"] == "timestamp"
    assert assert_day_is_today([{"date": dt.datetime.now(LAGOS).date()
                                 .isoformat()}], tz="Africa/Lagos") is True
    with pytest.raises(StaleDataError):
        assert_day_is_today([AIOP3_DAY], tz="Africa/Lagos")
    with pytest.raises(StaleDataError):
        require_fresh_day([AIOP3_DAY], tz="Africa/Lagos", on_stale="raise")


def test_stale_day_is_flagged_but_results_returned(tmp_path):
    p = _availability_probe([AIOP3_DAY])
    env = _router(tmp_path, [p]).ask("availability today")
    assert env["mode"] == "deterministic"
    assert env["results"][0]["days"][0]["date"] == "2026-10-29"
    assert env["data_as_of"] == "2026-10-29T00:00:00+01:00"
    assert env["freshness"]["state"] == "stale"
    assert env["freshness"]["max_age_s"] == 86400
    assert env["freshness"]["age_seconds"] > 86400
    assert env["freshness"]["checked_at"].endswith("Z")
    assert env["verification"]["results_gate"] == "passed"   # unchanged
    assert env["verification"]["freshness_gate"] == "stale"


def test_fresh_day_passes(tmp_path):
    today = dt.datetime.now(LAGOS).date().isoformat()
    day = {**AIOP3_DAY, "date": today}
    p = _availability_probe([day])
    env = _router(tmp_path, [p]).ask("availability today")
    assert env["freshness"]["state"] == "fresh"
    assert env["verification"]["freshness_gate"] == "passed"
    assert env["verification"]["results_gate"] == "passed"
    assert env["data_as_of"].startswith(today + "T00:00:00+01:00")


def test_no_freshness_metadata_is_unknown_not_passed(tmp_path):
    p = _p("count_rows", ["how many rows"],
           lambda: {"count": 3})
    env = _router(tmp_path, [p]).ask("how many rows")
    assert env["freshness"]["state"] == "unknown"
    assert env["freshness"]["age_seconds"] is None
    assert env["freshness"]["max_age_s"] is None
    assert "data_as_of" not in env
    assert env["verification"]["freshness_gate"] == "unknown"
    assert env["verification"]["results_gate"] == "passed"


def test_probe_meta_freshness_declaration_used(tmp_path):
    def fn():
        return {"value": 1, "_freshness": {
            "data_as_of": dt.datetime.now(dt.timezone.utc).isoformat()}}
    p = _p("declared", ["declared freshness"], fn,
           freshness={"max_age_s": 3600, "kind": "timestamp",
                      "timezone": "UTC"})
    env = _router(tmp_path, [p]).ask("declared freshness")
    assert env["freshness"]["max_age_s"] == 3600
    assert env["freshness"]["state"] == "fresh"
    assert env["verification"]["freshness_gate"] == "passed"


def test_row_freshness_overrides_declaration_and_strips_key(tmp_path):
    def fn():
        old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)
        return {"value": 1, "_freshness": {
            "data_as_of": old.isoformat(), "max_age_s": 60}}
    p = _p("declared", ["declared freshness"], fn,
           freshness={"max_age_s": 3600, "kind": "timestamp"})
    env = _router(tmp_path, [p]).ask("declared freshness")
    assert env["freshness"]["max_age_s"] == 60
    assert env["freshness"]["state"] == "stale"
    assert "_freshness" not in json.dumps(env["results"])


# ── T2 rolling-log "today" fixture ────────────────────────────────────────

def _write_availability_instance(tmp_path, log_rows, tz="Africa/Lagos"):
    d = tmp_path / "avail"
    d.mkdir()
    src = open(os.path.join(os.path.dirname(__file__), "..", "examples",
                            "probes", "availability_today.py"),
               encoding="utf-8").read()
    (d / "probes.py").write_text(src, encoding="utf-8")
    log = tmp_path / "availability_log.jsonl"
    log.write_text("\n".join(json.dumps(r) for r in log_rows) + "\n",
                   encoding="utf-8")
    (d / "golden.json").write_text(json.dumps({"items": [
        {"q": "availability today", "expect_probe": "availability_today"}]}),
        encoding="utf-8")
    (d / "traps.json").write_text(json.dumps({"items": []}),
                                  encoding="utf-8")
    return d, log


def test_aiop3_fixture_stale_and_fresh(tmp_path, monkeypatch):
    d, log = _write_availability_instance(tmp_path, [AIOP3_DAY])
    monkeypatch.setenv("NEURALOSD_AVAILABILITY_LOG", str(log))
    monkeypatch.setenv("NEURALOSD_AVAILABILITY_TZ", "Africa/Lagos")
    inst = load_instance(str(d))
    env = inst.ask("availability today")
    assert env["probe"] == "availability_today"
    assert env["data_as_of"] == "2026-10-29T00:00:00+01:00"
    assert env["freshness"]["state"] == "stale"
    assert env["verification"]["freshness_gate"] == "stale"
    assert env["verification"]["results_gate"] == "passed"
    assert env["summary"].startswith("Availability 99.869% on 2026-10-29")
    assert env["headline"]["date"] == "2026-10-29"
    assert "_freshness" not in json.dumps(env["results"])
    assert "_summary" not in json.dumps(env["results"])
    # fresh rolling log: today in Lagos
    today = dt.datetime.now(LAGOS).date().isoformat()
    log.write_text(json.dumps({**AIOP3_DAY, "date": today}) + "\n",
                   encoding="utf-8")
    inst2 = load_instance(str(d))
    env2 = inst2.ask("availability today", use_cache=False)
    assert env2["freshness"]["state"] == "fresh"
    assert env2["verification"]["freshness_gate"] == "passed"
    assert env2["data_as_of"].startswith(today + "T00:00:00+01:00")


def test_generated_probes_import_freshness_helpers(tmp_path):
    # The generator templates helper imports for generated probe modules.
    from neuralosd._cmd import init as init_mod
    p = init_mod._write_probes
    import inspect
    src = inspect.getsource(init_mod._write_probes)
    assert "freshness_from_days" in src and "iso8601" in src
    assert "require_fresh_day" in src


# ── T3 timezone normalization + lint/shape checks ─────────────────────────

def test_core_envelope_and_audit_timestamps_are_utc_z(tmp_path):
    p = _p("count_rows", ["how many rows"], lambda: {"count": 3})
    env = _router(tmp_path, [p]).ask("how many rows")
    for key in ("ts_utc", "checked_utc", "checked_at"):
        assert env[key].endswith("Z")
        assert " " not in env[key]
    assert isinstance(env["ts"], float)
    row = json.loads((tmp_path / "ask_audit.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert row["ts_utc"].endswith("Z")
    assert " " not in row["ts_utc"]
    env2 = _router(tmp_path, [p]).ask("how many rows")
    assert env2["cached"] is True
    assert env2["cached_at"].endswith("Z")
    assert isinstance(env2["age_s"], int)
    assert env2["checked_at"].endswith("Z")


def test_naive_timestamp_warning_in_envelope_and_shapes(tmp_path):
    p = _p("time_mixed", ["time mixed"],
           lambda: {"up": "2026-12-22 23:57:49 on WEMA-HQ-INDB1"})
    env = _router(tmp_path, [p]).ask("time mixed")
    warnings = env.get("warnings") or []
    assert any(w.get("code") == "naive_timestamp" for w in warnings)
    assert any(w.get("path") == "results[0].up" for w in warnings)
    assert find_naive_timestamps({"x": "2026-12-22 23:57:49"}) == ["results.x"]
    assert find_naive_timestamps(
        {"x": "2026-12-22T23:57:49Z"}) == []
    assert find_naive_timestamps(
        {"x": "2026-12-22T23:57:49+01:00"}) == []


def test_shapes_cli_reports_naive_timestamp(tmp_path, capsys):
    from types import SimpleNamespace
    from neuralosd._cmd import shapes as shapes_cmd
    d = tmp_path / "inst"
    d.mkdir()
    (d / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='time mixed', triggers=['time mixed'])\n"
        "def time_mixed():\n"
        "    return {'up': '2026-12-22 23:57:49 on WEMA-HQ-INDB1'}\n",
        encoding="utf-8")
    shapes_cmd.run(SimpleNamespace(dir=str(d), record=True, question=None,
                                   json=True))
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        shapes_cmd.run(SimpleNamespace(dir=str(d), record=False, question=None,
                                       json=True))
    assert exc.value.code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["warnings"] >= 1
    row = out["report"][0]
    assert any(w["code"] == "naive_timestamp" for w in row["warnings"])


# ── T4 summary / headline ─────────────────────────────────────────────────

def test_summary_and_headline_promoted_and_stripped(tmp_path):
    def fn():
        return {"count": 5, "rows": [{"id": 1}],
                "_summary": {"text": "x" * 300,
                             "headline": {"count": 5, "label": "rows"}}}
    p = _p("summarized", ["summarized"], fn)
    env = _router(tmp_path, [p]).ask("summarized")
    assert len(env["summary"]) == 240
    assert env["headline"] == {"count": 5, "label": "rows"}
    assert "_summary" not in json.dumps(env["results"])
    assert "_summary" not in json.dumps(client_view("summarized", fn()))


def test_summary_absent_no_fields_and_pii_masked(tmp_path):
    p1 = _p("plain", ["plain"], lambda: {"count": 1})
    env1 = _router(tmp_path, [p1]).ask("plain")
    assert "summary" not in env1 and "headline" not in env1
    p2 = _p("leaky", ["leaky"], lambda: {
        "count": 1,
        "_summary": {"text": "contact jane@acme.com",
                     "headline": {"email": "jane@acme.com"}}})
    env2 = _router(tmp_path, [p2]).ask("leaky")
    assert "jane@acme.com" not in json.dumps(env2)
    row = json.loads((tmp_path / "ask_audit.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert "jane@acme.com" not in json.dumps(row)


# ── T5 serve caching, timeout and freshness over HTTP ─────────────────────

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _req(base, method, path, body=None, key="testkey", headers=None):
    hdrs = {"Content-Type": "application/json"}
    if key:
        hdrs["Authorization"] = f"Bearer {key}"
    if headers:
        hdrs.update(headers)
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, headers=hdrs,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def _serve(tmp_path, probes_src):
    d = tmp_path / "inst"
    d.mkdir()
    (d / "probes.py").write_text(probes_src, encoding="utf-8")
    inst = load_instance(str(d))
    state = ApiState("fake", str(d), inst)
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
    else:                                             # pragma: no cover
        pytest.fail("API server did not start")
    return base, d, state


PROBES_HTTP = '''\
import datetime, time
from neuralosd import probe, require_fresh_day, freshness_from_days

@probe(description="Cached count", triggers=["cached count"], cache_ttl_s=30)
def cached_count():
    return {"count": 7, "_summary": {"text": "seven things",
                                     "headline": {"count": 7}}}

@probe(description="Short cache", triggers=["short cache"], cache_ttl_s=0.2)
def short_cache():
    return {"count": 8}

@probe(description="No cache", triggers=["no cache"], cache_ttl_s=0)
def no_cache():
    return {"count": 9}

@probe(description="Hung probe", triggers=["hung probe"], timeout_s=0.05)
def hung_probe():
    time.sleep(0.5)
    return {"late": True}

@probe(description="Fresh check", triggers=["fresh check"])
def fresh_check():
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    days = [{"date": today}]
    return {"days": days, "_freshness": require_fresh_day(
        days, tz="UTC", max_age_s=86400)}
'''


def test_http_shape_freshness_cache_and_timeout(tmp_path):
    base, _d, _state = _serve(tmp_path, PROBES_HTTP)
    # v1 ask: cached true on second hit, same results, checked_at/age_s
    code, a1 = _req(base, "POST", "/v1/instances/fake/ask",
                    {"question": "cached count"})
    assert code == 200
    assert a1["summary"] == "seven things"
    assert a1["headline"] == {"count": 7}
    assert a1["freshness"]["state"] == "unknown"
    assert a1["verification"]["freshness_gate"] == "unknown"
    assert a1["audit"]["seq"] == 1 and a1["audit"]["hash"]
    code, a2 = _req(base, "POST", "/v1/instances/fake/ask",
                    {"question": "cached count"})
    assert code == 200
    assert a2["cached"] is True
    assert a2["results"] == a1["results"]
    assert a2["ask_id"] != a1["ask_id"] if "ask_id" in a2 else True
    assert a2["checked_at"].endswith("Z")
    assert isinstance(a2["age_s"], int) and a2["cached_at"].endswith("Z")
    assert a2["audit"]["seq"] == 2
    # legacy /ask includes the same freshness fields
    code, fresh = _req(base, "POST", "/ask",
                       {"question": "fresh check"})
    assert code == 200
    assert fresh["data_as_of"].endswith("Z")
    assert fresh["freshness"]["state"] == "fresh"
    assert fresh["verification"]["freshness_gate"] == "passed"
    assert fresh["audit"]["seq"] == 3
    # short cache TTL expires
    code, s1 = _req(base, "POST", "/v1/instances/fake/ask",
                    {"question": "short cache"})
    code, s2 = _req(base, "POST", "/v1/instances/fake/ask",
                    {"question": "short cache"})
    assert s1.get("cached") is not True and s2.get("cached") is True
    time.sleep(0.3)
    code, s3 = _req(base, "POST", "/v1/instances/fake/ask",
                    {"question": "short cache"})
    assert s3.get("cached") is not True
    # cache_ttl_s=0 disables caching
    code, n1 = _req(base, "POST", "/v1/instances/fake/ask",
                    {"question": "no cache"})
    code, n2 = _req(base, "POST", "/v1/instances/fake/ask",
                    {"question": "no cache"})
    assert n1.get("cached") is not True and n2.get("cached") is not True
    # per-probe timeout -> clean deterministic-error envelope, server healthy
    code, t1 = _req(base, "POST", "/v1/instances/fake/ask",
                    {"question": "hung probe"})
    assert code == 200
    assert t1["mode"] == "deterministic-error"
    assert t1["timeout"] is True
    assert t1["verification"]["level"] == "execution-error"
    assert t1["verification"]["results_gate"] == "error"
    assert t1["latency_ms"] >= 0
    assert "timed out" in json.dumps(t1["results"])
    code, health = _req(base, "GET", "/healthz")
    assert code == 200 and health["ok"] is True
    code, again = _req(base, "POST", "/v1/instances/fake/ask",
                       {"question": "cached count"})
    assert code == 200
    # per-probe cache TTL is documented in OpenAPI / probe menu metadata
    code, menu = _req(base, "GET", "/v1/instances/fake/menu")
    entry = next(m for m in menu["menu"] if m["name"] == "cached_count")
    assert entry["cache_ttl_s"] == 30
    code, spec = _req(base, "GET", "/openapi.json")
    assert code == 200
    assert "Freshness" in spec["components"]["schemas"]
    env_schema = spec["components"]["schemas"]["Envelope"]["properties"]
    for key in ("data_as_of", "freshness", "summary", "headline", "audit",
                "timeout", "checked_at", "suggestions"):
        assert key in env_schema


def test_probe_timeout_config_default_and_env(tmp_path, monkeypatch):
    assert _probe_timeout({}) == 60.0
    assert _probe_timeout({"probe_timeout_s": 5}) == 5.0
    monkeypatch.setenv("NEURALOSD_PROBE_TIMEOUT_S", "2")
    assert _probe_timeout({}) == 2.0
    p = _p("slow", ["slow probe"], lambda: time.sleep(0.2) or {"x": 1})
    r = _router(tmp_path, [p], probe_timeout_s=0.05)
    env = r.ask("slow probe")
    assert env["mode"] == "deterministic-error"
    assert env["timeout"] is True
    assert env["verification"]["level"] == "execution-error"
    # timeout does not poison cache
    env2 = r.ask("slow probe")
    assert env2.get("cached") is not True


# ── T6 refusal suggestions ────────────────────────────────────────────────

def test_refusal_suggestions_shape_and_no_args_leak(tmp_path):
    probes = [
        _p("total_sales", ["total sales"], lambda: {"total": 1}),
        _p("count_rows", ["how many rows"], lambda: {"count": 3}),
    ]
    r = _router(tmp_path, probes)
    with pytest.raises(NoResults) as e:
        r.ask("quantum entanglement statistics")
    env = e.value.envelope
    assert env["refusal_reason"] in REFUSAL_REASONS
    sugg = env.get("suggestions")
    assert sugg and len(sugg) <= 3
    for item in sugg:
        assert set(item) == {"probe", "description", "score", "trigger_hint"}
        assert "args" not in item and "values" not in item
        assert len(item["description"]) <= 120
    dry = r.dry_run("quantum entanglement statistics")
    assert dry["would"] == "refused"
    assert dry["suggestions"] == sugg
    # code/exit semantics unchanged
    assert env["refusal_reason"] == "no_probe_matches"


def test_suggestions_do_not_echo_user_values(tmp_path):
    def fn(region):
        return {"region": region}
    p = _p("sales_region", ["sales region"], fn,
           args={"region": {"type": "enum", "values": ["north", "south"]}})
    r = _router(tmp_path, [p])
    with pytest.raises(NoResults) as e:
        r.ask("totally secret value zz-secret-999 across forbidden zone")
    blob = json.dumps(e.value.envelope.get("suggestions") or [])
    assert "zz-secret-999" not in blob
    assert "forbidden zone" not in blob


# ── T7 fleet/freshness listing (CLI + API) ────────────────────────────────

def test_instances_cli_and_api_fleet_health(tmp_path, capsys):
    d, log = _write_availability_instance(tmp_path, [AIOP3_DAY])
    monkeypatch_env = {"NEURALOSD_AVAILABILITY_LOG": str(log),
                       "NEURALOSD_AVAILABILITY_TZ": "Africa/Lagos"}
    old = {k: os.environ.get(k) for k in monkeypatch_env}
    os.environ.update(monkeypatch_env)
    try:
        inst = load_instance(str(d))
        inst.ask("availability today")
        from neuralosd import instances as std
        from neuralosd._cmd import instances as cmd
        from types import SimpleNamespace
        rep = std.survey(str(tmp_path), ["avail"], health=True)["instances"][0]
        assert rep["name"] == "avail"
        assert rep["probes"] == 1 and rep["probe_count"] == 1
        assert rep["menu_version"]
        assert rep["health"] == "stale"
        assert rep["data_as_of"] == "2026-10-29T00:00:00+01:00"
        assert rep["freshness"]["state"] == "stale"
        assert rep["last_checked_at"].endswith("Z")
        cmd.run(SimpleNamespace(names=["avail"], home=str(tmp_path),
                                fix=False, check=False, json=True,
                                health=True))
        out = json.loads(capsys.readouterr().out)
        row = out["instances"][0]
        for key in ("name", "path", "menu_version", "probes", "health",
                    "data_as_of", "freshness", "last_checked_at"):
            assert key in row
        # API listing returns the same structure
        port = _free_port()
        state = ApiState("avail", str(d), inst)
        threading.Thread(target=serve_api, kwargs={
            "instance_dirs": [str(d)], "states": [state],
            "host": "127.0.0.1", "port": port,
            "api_keys": ["testkey"], "quiet": True}, daemon=True).start()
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
        assert item["data_as_of"] == "2026-10-29T00:00:00+01:00"
        assert item["freshness"]["state"] == "stale"
        assert item["probe_count"] == 1
        assert item["last_checked_at"].endswith("Z")
        code, one = _req(base, "GET", "/v1/instances/avail")
        assert code == 200
        assert one["instance"]["health"] == "stale"
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_fleet_health_unknown_without_evidence(tmp_path):
    from neuralosd import instances as std
    d = tmp_path / "plain"
    d.mkdir()
    (d / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='x', triggers=['x'])\n"
        "def x():\n    return {'x': 1}\n", encoding="utf-8")
    (d / "golden.json").write_text('{"items": []}', encoding="utf-8")
    (d / "traps.json").write_text('{"items": []}', encoding="utf-8")
    info = std.instance_health(str(d))
    assert info["health"] == "unknown"
    assert info["data_as_of"] is None
    assert info["last_checked_at"] is None
    assert info["probes"] == 1
    assert info["freshness"]["state"] == "unknown"


# ── T8 audit linkage and ask_id idempotency ───────────────────────────────

def test_audit_reference_matches_ledger_and_duplicate_ask_id_idempotent(tmp_path):
    p = _p("count_rows", ["how many rows"], lambda: {"count": 3})
    r = _router(tmp_path, [p])
    env = r.ask("how many rows")
    lines = [json.loads(l) for l in
             (tmp_path / "ask_audit.jsonl").read_text(encoding="utf-8").splitlines() if l]
    assert len(lines) == 1
    assert env["audit"]["seq"] == 1
    assert env["audit"]["hash"] == lines[0]["hash"]
    assert lines[0]["seq"] == 1
    # duplicate _audit for the same ask_id must NOT append a second row —
    # neither on the same router nor on a second router over the same ledger
    r._audit(dict(env))
    r2 = _router(tmp_path, [p])
    r2._audit(dict(env))
    lines2 = [json.loads(l) for l in
              (tmp_path / "ask_audit.jsonl").read_text(encoding="utf-8").splitlines() if l]
    assert len(lines2) == 1
    # a cache hit gets its own ask_id and row with seq=2
    env2 = r.ask("how many rows")
    lines3 = [json.loads(l) for l in
              (tmp_path / "ask_audit.jsonl").read_text(encoding="utf-8").splitlines() if l]
    assert len(lines3) == 2
    assert env2["audit"]["seq"] == 2
    assert env2["audit"]["hash"] == lines3[1]["hash"]
    assert env2["ask_id"] != env["ask_id"]


def test_old_envelope_backwards_compatible(tmp_path):
    old = {"ask_id": "old1", "ts": 1700000000.0, "question": "q",
           "normalized": "q", "probe": "p", "menu_version": "v",
           "mode": "deterministic", "results": [{"x": 1}]}
    r = _router(tmp_path, [_p("p", ["q"], lambda: {"x": 1})])
    v = r._verification(old)
    assert v["results_gate"] == "passed" and v["freshness_gate"] == "unknown"
    assert "data_as_of" not in old


def test_openapi_and_probe_openapi_expose_new_fields(tmp_path):
    spec = build_spec("127.0.0.1", 9998)
    props = spec["components"]["schemas"]["Envelope"]["properties"]
    for key in ("data_as_of", "freshness", "summary", "headline", "audit",
                "verification"):
        assert key in props
    assert "Freshness" in spec["components"]["schemas"]
    assert "AuditRef" in spec["components"]["schemas"]
    p = _p("declared", ["declared"], lambda: {"x": 1},
           freshness={"max_age_s": 60, "kind": "timestamp"},
           cache_ttl_s=30, timeout_s=5)
    from neuralosd.instance import Instance
    inst = Instance(name="t", probes=[p], state_dir=str(tmp_path))
    doc = inst.openapi()
    op = doc["paths"]["/probes/declared"]["post"]
    assert op["x-neuralos-freshness"]["max_age_s"] == 60
    assert op["x-neuralos-cache-ttl-s"] == 30
    assert op["x-neuralos-timeout-s"] == 5
    resp_schema = op["responses"]["200"]["content"]["application/json"][
        "schema"]["properties"]
    assert "freshness" in resp_schema and "summary" in resp_schema
    assert doc["components"]["schemas"]["Freshness"]

"""Every answer is capped: a probe that returns 50k rows ships 200.

The @probe docstring promises "results must be small (row cap)", and until
3.11.0 nothing enforced it. A build that ignored the promise shipped the whole
list in the envelope, over HTTP, into the MCP reply and into the on-device
model's context — where it silently truncated instead of refusing.

The cap is applied to the ANSWER after masking (so every surface inherits it)
and recorded in the envelope: a capped answer must never look complete.
Structured answers — a list nested under a key that is not a row table — are
left alone; shortening a digest would corrupt it rather than protect a
context.
"""
import json
import socket
import sys
import threading
import types
import urllib.request

import pytest

from neuralosd import probe as probe_dec
from neuralosd.api import ApiState, serve_api
from neuralosd._cmd._common import load_instance
from neuralosd.router import DEFAULT_MAX_ROWS, Router, _cap_result_rows, _max_rows


def _rows(n):
    return [{"id": i, "amount": i * 2} for i in range(n)]


def _router(tmp_path, result, **kw):
    def probe():
        return result()
    fn = probe_dec(description="many rows", triggers=["many rows"],
                   name="many_rows")(probe)
    return Router(probes=[fn], cache_file=str(tmp_path / ".ask_cache.json"),
                  audit_file=str(tmp_path / "ask_audit.jsonl"),
                  config_dir=str(tmp_path), **kw)


# ── _cap_result_rows: the pure function ────────────────────────────────────

def test_a_long_top_level_list_is_truncated_with_a_marker():
    capped, trunc = _cap_result_rows(_rows(500), 200)
    assert len(capped) == 200
    assert capped[0] == {"id": 0, "amount": 0}
    assert trunc == {"rows": {"rows_total": 500, "rows_returned": 200}}


def test_a_short_list_is_left_exactly_as_it_was():
    rows = _rows(3)
    capped, trunc = _cap_result_rows(rows, 200)
    assert capped == rows and trunc == {}


def test_row_keys_inside_a_digest_are_capped():
    digest = {"count": 500, "rows": _rows(500), "items": _rows(300)}
    capped, trunc = _cap_result_rows(digest, 200)
    assert capped["count"] == 500          # aggregates are not rows
    assert len(capped["rows"]) == 200 and len(capped["items"]) == 200
    assert set(trunc) == {"rows", "items"}
    assert trunc["rows"]["rows_total"] == 500


def test_a_structured_list_under_another_key_is_not_touched():
    """A month series is a DIGEST, not a row table: capping it silently would
    answer a different question (12 months asked, 3 returned)."""
    digest = {"by_month": _rows(300), "total": 7}
    capped, trunc = _cap_result_rows(digest, 200)
    assert len(capped["by_month"]) == 300 and trunc == {}


def test_scalars_and_dicts_pass_through():
    assert _cap_result_rows({"ok": True}, 5) == ({"ok": True}, {})
    assert _cap_result_rows(7, 5) == (7, {})
    assert _cap_result_rows(None, 5) == (None, {})


def test_the_cap_is_configurable_and_never_zero(monkeypatch):
    monkeypatch.setenv("NEURALOSD_MAX_ROWS", "7")
    assert _max_rows({}) == 7
    monkeypatch.setenv("NEURALOSD_MAX_ROWS", "0")
    assert _max_rows({}) == 1              # a cap of nothing answers nothing
    monkeypatch.setenv("NEURALOSD_MAX_ROWS", "nonsense")
    assert _max_rows({}) == DEFAULT_MAX_ROWS
    monkeypatch.delenv("NEURALOSD_MAX_ROWS")
    assert _max_rows({"max_rows": 42}) == 42


# ── the router: every envelope answer is capped ────────────────────────────

def test_the_router_caps_a_long_list_answer(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURALOSD_MAX_ROWS", "5")
    r = _router(tmp_path, lambda: _rows(100))
    env = r.ask("many rows")
    assert env["probe"] == "many_rows"
    assert len(env["results"]) == 5
    assert env["truncated"] == {"rows": {"rows_total": 100,
                                         "rows_returned": 5}}


def test_the_router_caps_a_long_list_inside_a_digest(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURALOSD_MAX_ROWS", "5")
    r = _router(tmp_path, lambda: {"count": 100, "rows": _rows(100)})
    env = r.ask("many rows")
    assert env["results"][0]["count"] == 100
    assert len(env["results"][0]["rows"]) == 5
    assert env["truncated"]["rows"]["rows_total"] == 100


def test_the_cached_answer_is_the_capped_one(tmp_path, monkeypatch):
    """The cache must never hold an uncapped payload a later ask would ship."""
    monkeypatch.setenv("NEURALOSD_MAX_ROWS", "5")
    r = _router(tmp_path, lambda: _rows(100))
    first = r.ask("many rows")
    assert len(first["results"]) == 5 and not first.get("cached")
    # a fresh router over the same cache file: the stored answer is the cap
    r2 = _router(tmp_path, lambda: _rows(100))
    second = r2.ask("many rows")
    assert second.get("cached") is True
    assert len(second["results"]) == 5
    assert second["truncated"]["rows"]["rows_returned"] == 5


def test_the_cap_is_applied_after_masking(tmp_path, monkeypatch):
    """Mask first, cap second: the row COUNT reported is the masked list's
    length, and no unmasked value survives the truncation."""
    monkeypatch.setenv("NEURALOSD_MAX_ROWS", "3")
    rows = [{"id": i, "email": f"user{i}@example.com"} for i in range(50)]
    r = _router(tmp_path, lambda: rows, pii_mask=True)
    env = r.ask("many rows")
    text = json.dumps(env)
    assert "user1@example.com" not in text
    assert env["truncated"]["rows"]["rows_total"] == 50
    assert len(env["results"]) == 3


# ── the model path: the payload fed back to the 121M model is capped ───────

def test_the_model_payload_is_capped_and_says_so(monkeypatch):
    monkeypatch.setenv("NEURALOSD_MODEL_MAX_ROWS", "4")
    from neuralosd._cmd.model_bridge import cap_model_rows
    capped = cap_model_rows({"rows": _rows(50), "count": 50}, 4)
    assert len(capped["rows"]) == 5          # 4 rows + one marker
    marker = capped["rows"][-1]
    assert marker["_truncated"] is True
    assert marker["rows_total"] == 50 and marker["rows_returned"] == 4
    assert "narrower" in marker["note"]
    assert capped["count"] == 50


def test_the_model_payload_cap_reaches_a_top_level_list():
    from neuralosd._cmd.model_bridge import cap_model_rows
    capped = cap_model_rows(_rows(9), 2)
    assert len(capped) == 3 and capped[-1]["_truncated"] is True


# ── the HTTP /run path ─────────────────────────────────────────────────────

PROBES = '''
from neuralosd import probe

@probe(description="many rows", triggers=["many rows"], name="many_rows")
def many_rows():
    return [{"id": i} for i in range(500)]
'''

GOLDEN = {"items": [{"q": "many rows", "expect_probe": "many_rows"}]}


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_the_run_endpoint_caps_its_results(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURALOSD_MAX_ROWS", "5")
    d = tmp_path / "fake"
    d.mkdir()
    (d / "probes.py").write_text(PROBES, encoding="utf-8")
    (d / "golden.json").write_text(json.dumps(GOLDEN), encoding="utf-8")
    inst = load_instance(str(d))
    state = ApiState("fake", str(d), inst)
    port = _free_port()
    thread = threading.Thread(
        target=serve_api,
        kwargs={"instance_dirs": [str(d)], "states": [state],
                "host": "127.0.0.1", "port": port,
                "api_keys": ["testkey"], "quiet": True},
        daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    import time
    for _ in range(120):
        try:
            with urllib.request.urlopen(base + "/healthz", timeout=0.5):
                break
        except Exception:  # noqa: BLE001
            time.sleep(0.05)
    req = urllib.request.Request(
        base + "/v1/instances/fake/probes/many_rows/run",
        data=json.dumps({"args": {}}).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer testkey"},
        method="POST")
    with urllib.request.urlopen(req, timeout=10) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    assert body["ok"] is True
    assert len(body["results"]) == 5
    assert body["truncated"] == {"rows": {"rows_total": 500,
                                          "rows_returned": 5}}

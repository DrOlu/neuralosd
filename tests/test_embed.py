"""Embed tests: libneedle3 C ABI, Instance.embed, and UDS serve."""
import http.client
import json
import os
import socket
import sys
import tempfile
import time

import pytest

from neuralosd.ffi import LoadedNeedle, Needle, find_library, find_weights
from neuralosd.instance import Instance

HAS_UNIX = hasattr(socket, "AF_UNIX")


def _need_available():
    try:
        find_weights()
        find_library()
    except Exception as e:
        pytest.skip(f"needle engine not installed: {e}")


def test_needle_header_and_library_exist():
    root = os.path.dirname(os.path.dirname(os.path.abspath(
        __file__)))
    assert os.path.isfile(os.path.join(root, "src", "neuralosd", "include",
                                       "needle.h"))
    try:
        assert find_library()
    except Exception as e:
        pytest.skip(f"libneedle3 not installed: {e}")


def test_needle_complete_and_embed_roundtrip():
    _need_available()
    n = LoadedNeedle(system="test system", tools_json="[]")
    try:
        text = n.complete("hello", max_new_tokens=16)
        assert isinstance(text, str)
        vec = n.embed("hello")
        assert isinstance(vec, list) and len(vec) > 0
        assert all(isinstance(x, float) for x in vec)
    finally:
        n.close()


def test_needle_embed_dimension_query():
    _need_available()
    n = LoadedNeedle()
    import ctypes
    dim = n.lib.needle_embed(b"hello", None, 0)
    assert dim > 0


def test_instance_embed_uses_libneedle3(tmp_path):
    _need_available()
    inst = Instance("embed-test", probes=[], state_dir=str(tmp_path))
    vec = inst.embed("hello")
    assert isinstance(vec, list) and len(vec) > 0


@pytest.mark.skipif(not HAS_UNIX, reason="no AF_UNIX on this platform")
def test_uds_serve_ask_and_health(tmp_path):
    from neuralosd._cmd._common import load_instance
    from neuralosd.api import UnixHandler, UnixServer
    from neuralosd.api import Api, ApiState, Handler

    inst_dir = tmp_path / "inst"
    inst_dir.mkdir()
    (inst_dir / "probes.py").write_text('''\
from neuralosd import probe

@probe(description="Rows", triggers=["how many rows"])
def rows():
    return {"rows": 3}
''', encoding="utf-8")
    inst = load_instance(str(inst_dir))
    uds = "/tmp/nosd-e2e.sock"
    api = Api([ApiState("test", str(inst_dir), inst)],
              ["testtoken"], read_only=True)
    server = UnixServer(uds, UnixHandler, api)
    import threading
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    deadline = time.time() + 5
    while time.time() < deadline and not os.path.exists(uds):
        time.sleep(0.05)
    try:
        # HTTP over UDS
        conn = http.client.HTTPConnection("localhost")
        conn.auto_open = False
        conn.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.sock.connect(uds)
        conn.request("GET", "/healthz",
                     headers={"Authorization": "Bearer testtoken"})
        resp = conn.getresponse()
        assert resp.status == 200
        payload = json.loads(resp.read())
        assert payload.get("ok") is True

        conn.request("POST", "/v1/instances/test/ask",
                     body=json.dumps({"question": "how many rows"}),
                     headers={"Authorization": "Bearer testtoken",
                              "Content-Type": "application/json"})
        resp = conn.getresponse()
        assert resp.status == 200
        payload = json.loads(resp.read())
        assert payload.get("probe") == "rows"
        conn.close()
    finally:
        server.server_close()
        thread.join(timeout=5)

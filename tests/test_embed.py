"""Embed tests: libneedle3 C ABI, Instance.embed, and UDS serve."""
import http.client
import json
import os
import socket
import sys
import tempfile
import threading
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


def test_handler_address_string_survives_unix_peer():
    """Regression: AF_UNIX client_address is a string, not (host, port).

    serve_api used to hand the TCP Handler to the Unix server; the first
    log line then indexed a string (or an empty one) and the response
    died before a byte was written.
    """
    from neuralosd.api import Handler

    h = object.__new__(Handler)
    h.client_address = ""
    assert h.address_string() == "unix"
    h.client_address = "/tmp/some.sock"
    assert h.address_string() == "/tmp/some.sock"
    h.client_address = ("127.0.0.1", 9998)
    assert h.address_string() == "127.0.0.1"


@pytest.mark.skipif(not HAS_UNIX, reason="no AF_UNIX on this platform")
def test_serve_api_unix_socket_answers(tmp_path):
    """The CLI path (`serve --unix-socket`) must answer over UDS.

    Regression for 3.8.0: serve_api constructed the Unix server with the
    TCP Handler, so every request crashed in log_request and the client
    saw an empty reply.
    """
    from neuralosd.api import serve_api

    inst_dir = tmp_path / "inst"
    inst_dir.mkdir()
    (inst_dir / "probes.py").write_text(
        'from neuralosd import probe\n'
        '\n'
        '@probe(description="Rows", triggers=["how many rows"])\n'
        'def rows():\n'
        '    return {"rows": 3}\n',
        encoding="utf-8",
    )
    uds = "/tmp/nosd-serve-api.sock"
    if os.path.exists(uds):
        os.unlink(uds)
    thread = threading.Thread(
        target=serve_api,
        kwargs=dict(
            instance_dirs=[str(inst_dir)],
            host="127.0.0.1",
            port=0,
            api_keys=["testtoken"],
            read_only=True,
            quiet=True,
            unix_path=uds,
        ),
        daemon=True,
    )
    thread.start()
    deadline = time.time() + 10
    while time.time() < deadline and not os.path.exists(uds):
        time.sleep(0.05)
    assert os.path.exists(uds), "unix socket never appeared"
    try:
        conn = http.client.HTTPConnection("localhost")
        conn.auto_open = False
        conn.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.sock.connect(uds)
        conn.request("POST", "/ask",
                     body=json.dumps({"question": "how many rows"}),
                     headers={"Authorization": "Bearer testtoken",
                              "Content-Type": "application/json"})
        resp = conn.getresponse()
        body = resp.read()
        assert resp.status == 200, body
        payload = json.loads(body)
        assert payload.get("probe") == "rows"
        conn.close()
    finally:
        # serve_api blocks in serve_forever on the TCP server; shut the
        # process' servers down via the thread's daemon flag and unlink.
        try:
            os.unlink(uds)
        except OSError:
            pass


@pytest.mark.skipif(not HAS_UNIX, reason="no AF_UNIX on this platform")
def test_serve_api_no_tcp_unix_only(tmp_path):
    """`serve --unix-socket --no-tcp` opens no TCP door."""
    import errno
    from neuralosd.api import serve_api

    inst_dir = tmp_path / "inst"
    inst_dir.mkdir()
    (inst_dir / "probes.py").write_text(
        'from neuralosd import probe\n'
        '\n'
        '@probe(description="Rows", triggers=["how many rows"])\n'
        'def rows():\n'
        '    return {"rows": 3}\n',
        encoding="utf-8",
    )
    uds = "/tmp/nosd-notcp.sock"
    if os.path.exists(uds):
        os.unlink(uds)
    # A port the OS is unlikely to have given anyone; we assert nothing
    # is listening rather than hunting a free one.
    tcp_port = 19473
    threading.Thread(
        target=serve_api,
        kwargs=dict(
            instance_dirs=[str(inst_dir)],
            host="127.0.0.1",
            port=tcp_port,
            api_keys=["testtoken"],
            read_only=True,
            quiet=True,
            unix_path=uds,
            no_tcp=True,
        ),
        daemon=True,
    ).start()
    deadline = time.time() + 10
    while time.time() < deadline and not os.path.exists(uds):
        time.sleep(0.05)
    assert os.path.exists(uds)
    try:
        # UDS answers
        conn = http.client.HTTPConnection("localhost")
        conn.auto_open = False
        conn.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.sock.connect(uds)
        conn.request("POST", "/ask",
                     body=json.dumps({"question": "how many rows"}),
                     headers={"Authorization": "Bearer testtoken",
                              "Content-Type": "application/json"})
        resp = conn.getresponse()
        payload = json.loads(resp.read())
        assert resp.status == 200
        assert payload.get("probe") == "rows"
        conn.close()
        # TCP is closed
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", tcp_port), timeout=0.5)
    finally:
        try:
            os.unlink(uds)
        except OSError:
            pass


@pytest.mark.skipif(not HAS_UNIX, reason="no AF_UNIX on this platform")
def test_serve_multi_unix_socket(tmp_path):
    """The fleet path (`serve --instances-dir`) also answers over UDS."""
    from neuralosd.multi import MultiInstanceServer, serve_multi

    fleet = tmp_path / "fleet"
    inst_dir = fleet / "test"
    inst_dir.mkdir(parents=True)
    (inst_dir / "probes.py").write_text(
        'from neuralosd import probe\n'
        '\n'
        '@probe(description="Rows", triggers=["how many rows"])\n'
        'def rows():\n'
        '    return {"rows": 3}\n',
        encoding="utf-8",
    )
    uds = "/tmp/nosd-multi.sock"
    if os.path.exists(uds):
        os.unlink(uds)
    server = MultiInstanceServer(instances_dir=str(fleet))
    threading.Thread(
        target=serve_multi,
        kwargs=dict(server=server, host="127.0.0.1", port=0,
                    auth_token="testtoken", unix_path=uds),
        daemon=True,
    ).start()
    deadline = time.time() + 10
    while time.time() < deadline and not os.path.exists(uds):
        time.sleep(0.05)
    assert os.path.exists(uds)
    # The socket file appears at bind(), a scheduling slip before listen().
    # macOS runners hit that slip often enough to fail whole release runs
    # (ECONNREFUSED on a socket the server had just reported), so connect
    # retries inside the same deadline instead of failing on the first try.
    deadline = time.time() + 10
    while True:
        conn = http.client.HTTPConnection("localhost")
        conn.auto_open = False
        conn.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            conn.sock.connect(uds)
            break
        except (ConnectionRefusedError, FileNotFoundError):
            conn.sock.close()
            if time.time() >= deadline:
                raise
            time.sleep(0.1)
    try:
        conn.request("POST", "/test/ask",
                     body=json.dumps({"question": "how many rows"}),
                     headers={"Authorization": "Bearer testtoken",
                              "Content-Type": "application/json"})
        resp = conn.getresponse()
        body = resp.read()
        assert resp.status == 200, body
        payload = json.loads(body)
        assert payload.get("probe") == "rows"
        conn.close()
    finally:
        try:
            os.unlink(uds)
        except OSError:
            pass

"""C client (clients/c) end-to-end: compile, then talk to a live server.

The library is zero-dependency libc; the test compiles it with the system
cc and runs nosd_smoke against the same UDS and TCP surfaces the Python
and JavaScript clients use.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
C_DIR = os.path.join(ROOT, "clients", "c")
HAS_UNIX = hasattr(socket, "AF_UNIX")
# libnosd is BSD-sockets only (no WinSock yet). Windows runners do have a
# mingw `cc`, so a which(cc) guard alone would try to compile netdb.h.
pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="libnosd is POSIX-only; no WinSock yet")


@pytest.fixture(scope="module")
def compiled(tmp_path_factory):
    if shutil.which("cc") is None and shutil.which("gcc") is None:
        pytest.skip("no C compiler")
    out = tmp_path_factory.mktemp("nosd-c")
    cc = shutil.which("cc") or shutil.which("gcc")
    subprocess.check_call(
        [cc, "-O2", "-Wall", "-Wextra", "-Wpedantic", "-std=c11",
         "-I", C_DIR, "-c", os.path.join(C_DIR, "nosd.c"),
         "-o", str(out / "nosd.o")],
        cwd=str(out),
    )
    subprocess.check_call(
        [cc, "-O2", "-Wall", "-Wextra", "-Wpedantic", "-std=c11",
         "-I", C_DIR, os.path.join(C_DIR, "nosd_smoke.c"),
         str(out / "nosd.o"), "-o", str(out / "nosd_smoke")],
        cwd=str(out),
    )
    return out / "nosd_smoke"


def _write_instance(inst_dir):
    (inst_dir / "probes.py").write_text(
        'from neuralosd import probe\n'
        '\n'
        '@probe(description="Rows", triggers=["how many rows"])\n'
        'def rows():\n'
        '    return {"rows": 3}\n',
        encoding="utf-8",
    )


def _wait_sock(path, deadline_s=5.0):
    deadline = time.time() + deadline_s
    while time.time() < deadline:
        if os.path.exists(path):
            return
        time.sleep(0.05)
    raise RuntimeError(f"unix socket {path} never appeared")


def _wait_tcp(port, deadline_s=5.0):
    deadline = time.time() + deadline_s
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"tcp {port} never accepted")


def _run_smoke(binary, target, token):
    env = dict(os.environ)
    env["NOSD_TOKEN"] = token
    proc = subprocess.run(
        [str(binary), target, token],
        capture_output=True, text=True, timeout=60, env=env, cwd=str(C_DIR),
    )
    return proc


@pytest.mark.skipif(not HAS_UNIX, reason="no AF_UNIX on this platform")
def test_c_client_uds_and_tcp(compiled, tmp_path):
    from neuralosd._cmd._common import load_instance
    from neuralosd.api import (Api, ApiState, Handler, UnixHandler,
                               UnixServer, _Server)

    inst_dir = tmp_path / "test"
    inst_dir.mkdir()
    _write_instance(inst_dir)
    inst = load_instance(str(inst_dir))
    api = Api([ApiState("test", str(inst_dir), inst)],
              ["testtoken"], read_only=True)

    # macOS AF_UNIX paths cap at 104 bytes; pytest tmp_path is longer.
    uds = "/tmp/nosd-c-e2e.sock"
    unix_server = UnixServer(uds, UnixHandler, api)
    t_unix = threading.Thread(target=unix_server.serve_forever, daemon=True)
    t_unix.start()

    # Port 0: the OS picks one, and we read it back off the socket.
    tcp_server = _Server(("127.0.0.1", 0), Handler, api)
    port = tcp_server.server_address[1]
    t_tcp = threading.Thread(target=tcp_server.serve_forever, daemon=True)
    t_tcp.start()

    try:
        _wait_sock(uds)
        _wait_tcp(port)

        proc = _run_smoke(compiled, f"unix:{uds}", "testtoken")
        assert proc.returncode == 0, (
            f"uds smoke failed\nstdout:\n{proc.stdout}\n"
            f"stderr:\n{proc.stderr}"
        )
        assert "SMOKE OK" in proc.stdout
        for name in ("health", "version", "ask", "refusal",
                     "ask_named", "auth"):
            assert f"ok {name}" in proc.stdout, proc.stdout

        proc = _run_smoke(compiled, f"tcp:127.0.0.1:{port}", "testtoken")
        assert proc.returncode == 0, (
            f"tcp smoke failed\nstdout:\n{proc.stdout}\n"
            f"stderr:\n{proc.stderr}"
        )
        assert "SMOKE OK" in proc.stdout
        assert "ok ask" in proc.stdout
    finally:
        unix_server.server_close()
        tcp_server.server_close()
        t_unix.join(timeout=5)
        t_tcp.join(timeout=5)


def test_c_client_open_failure_is_reported(compiled):
    """A missing socket is an open error, not a later ask error."""
    proc = subprocess.run(
        [str(compiled), "unix:/nonexistent/nosd-missing.sock", "-"],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 2
    assert "open failed" in proc.stderr


@pytest.mark.skipif(not HAS_UNIX, reason="no AF_UNIX on this platform")
def test_c_client_example_binary(compiled, tmp_path):
    """The example compiles and answers one question over UDS."""
    from neuralosd._cmd._common import load_instance
    from neuralosd.api import Api, ApiState, Handler, UnixHandler, UnixServer

    cc = shutil.which("cc") or shutil.which("gcc")
    out = tmp_path / "example"
    subprocess.check_call(
        [cc, "-O2", "-std=c11", "-I", C_DIR,
         os.path.join(C_DIR, "example.c"),
         os.path.join(C_DIR, "nosd.c"), "-o", str(out)],
    )

    inst_dir = tmp_path / "test"
    inst_dir.mkdir()
    _write_instance(inst_dir)
    inst = load_instance(str(inst_dir))
    api = Api([ApiState("test", str(inst_dir), inst)],
              ["testtoken"], read_only=True)
    uds = "/tmp/nosd-c-example.sock"
    server = UnixServer(uds, UnixHandler, api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        _wait_sock(uds)
        proc = subprocess.run(
            [str(out), f"unix:{uds}", "testtoken", "how many rows"],
            capture_output=True, text=True, timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)
        assert payload.get("probe") == "rows"
    finally:
        server.server_close()

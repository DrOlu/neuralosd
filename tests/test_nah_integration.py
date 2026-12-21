"""Tests for the optional nahGuard integration (nah.py + guarded boundaries).

Everything runs offline against a fake `nah` executable; no real nah binary,
Pi, browser, sandbox backend, or network is required.
"""
import asyncio
import json
import os
import shutil
import stat
import sys
import types

import pytest

FAKE_NAH = r'''
import json, os, sys, time
mode = os.environ.get("FAKE_NAH_MODE", "delegate")
log = os.environ.get("FAKE_NAH_LOG")
args = sys.argv[1:]
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": args, "cwd": os.getcwd()}) + "\n")

def decision(verdict, reason="", rules=None, policy=None):
    return {
        "schema": "nah/test/v3",
        "decision": {
            "verdict": verdict,
            "reason": reason,
            "coverage": "full",
            "cause": "rules" if verdict == "block" else None,
            "rules": rules or [],
            "policy_attributions": policy or [],
        },
        "failures": [],
    }

if args == ["--version"]:
    print("nah 9.9.9")
    sys.exit(0)
if args[:1] == ["hook"]:
    print("hook ok")
    sys.exit(0)
if mode == "timeout":
    time.sleep(5)
if mode == "malformed":
    print("not json")
    sys.exit(0)
if mode == "empty":
    sys.exit(1)
if mode == "bad-decision":
    print(json.dumps({"decision": {"verdict": "weird"}}))
    sys.exit(0)
if (mode == "block"
        or (mode == "smart" and any("rm -rf /" in a for a in args))
        or (mode == "smart-code" and any(a.startswith("--source=") for a in args))):
    print(json.dumps(decision(
        "block", "destructive operation is blocked",
        [{"id": "fs/rm-rf"}], [{"kind": "shipped", "name": "rm-rf"}])))
    sys.exit(0)
if mode == "block-policy":
    print(json.dumps(decision(
        "block", "shell policy", [], [{"kind": "shipped", "name": "shell/policy"}])))
    sys.exit(0)
print(json.dumps(decision("delegate", "no matching guard")))
'''


@pytest.fixture
def fake_nah(tmp_path, monkeypatch):
    """An executable fake nah; returns its path and resets NEURALOSD_NAH env."""
    script = tmp_path / "fake_nah.py"
    script.write_text(FAKE_NAH, encoding="utf-8")
    if os.name == "nt":
        # Windows cannot execute a shebang script via CreateProcess: a .cmd
        # shim invoking the current interpreter is the portable executable.
        path = tmp_path / "fake-nah.cmd"
        path.write_text(
            f'@echo off\r\n"{sys.executable}" "%~dp0fake_nah.py" %*\r\n',
            encoding="utf-8")
    else:
        path = tmp_path / "fake-nah"
        path.write_text(f"#!{sys.executable}\n" + FAKE_NAH, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP
                   | stat.S_IXOTH)
    log = tmp_path / "nah.log"
    monkeypatch.setenv("NEURALOSD_NAH_BIN", str(path))
    monkeypatch.setenv("FAKE_NAH_LOG", str(log))
    monkeypatch.setenv("FAKE_NAH_MODE", "delegate")
    for key in ("NEURALOSD_NAH", "NEURALOSD_NAH_FAIL_CLOSED",
                "NEURALOSD_NAH_TIMEOUT"):
        monkeypatch.delenv(key, raising=False)
    return {"bin": str(path), "log": log}


def _log_rows(log):
    if not log.exists():
        return []
    return [json.loads(line) for line in
            log.read_text(encoding="utf-8").splitlines() if line.strip()]


def _decode_json_output(capsys):
    return json.loads(capsys.readouterr().out)


# ── adapter semantics ─────────────────────────────────────────────────────

def test_disabled_by_default_is_a_noop(fake_nah, monkeypatch):
    from neuralosd import nah
    res = nah.guard_command(["rm", "-rf", "/"])
    assert res.allowed is True
    assert res.verdict == "disabled"
    assert res.boundary == "command"
    assert _log_rows(fake_nah["log"]) == []


def test_delegate_returns_allowed_and_sends_command_payload(fake_nah, tmp_path,
                                                         monkeypatch):
    from neuralosd import nah
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("FAKE_NAH_MODE", "delegate")
    res = nah.guard_command(["echo", "hi there"], boundary="unit",
                            cwd=str(tmp_path))
    assert res.allowed is True
    assert res.verdict == "delegate"
    assert res.boundary == "unit"
    rows = _log_rows(fake_nah["log"])
    assert len(rows) == 1
    args = rows[0]["argv"]
    assert args[:2] == ["test", "--json"]
    assert "--tool" in args and args[args.index("--tool") + 1] == "Bash"
    payload = json.loads(args[args.index("--args-json") + 1])
    assert "echo" in payload["command"] and "hi there" in payload["command"]
    assert rows[0]["cwd"] == str(tmp_path)


def test_block_raises_with_rules_reason_and_never_echoes_command(fake_nah,
                                                               monkeypatch):
    from neuralosd import nah
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("FAKE_NAH_MODE", "block")
    with pytest.raises(nah.NahBlocked) as exc:
        nah.guard_command(["echo", "TOPSECRET-123"], boundary="unit")
    message = str(exc.value)
    assert "blocked by nah guard (unit)" in message
    assert "fs/rm-rf" in message
    assert "destructive operation" in message
    assert "TOPSECRET-123" not in message
    blob = exc.value.to_dict()
    assert blob["allowed"] is False
    assert blob["rules"] == ["fs/rm-rf"]
    assert blob["policy"] == ["rm-rf"]
    assert blob["boundary"] == "unit"
    assert "command" not in blob
    assert "TOPSECRET-123" not in json.dumps(blob)


def test_block_without_rules_falls_back_to_policy_name(fake_nah, monkeypatch):
    from neuralosd import nah
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("FAKE_NAH_MODE", "block-policy")
    with pytest.raises(nah.NahBlocked) as exc:
        nah.guard_command("echo x", boundary="unit")
    assert "shell/policy" in str(exc.value)


def test_fail_open_when_binary_missing(fake_nah, monkeypatch):
    from neuralosd import nah
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("NEURALOSD_NAH_BIN", "/nonexistent/nah")
    res = nah.check_command("echo ok", boundary="unit")
    assert res.allowed is True
    assert res.verdict == "unavailable"
    assert res.error == "nah-not-installed"
    assert "fail-open" in res.reason
    assert nah.guard_command("echo ok", boundary="unit").allowed is True


def test_fail_closed_when_binary_missing(fake_nah, monkeypatch):
    from neuralosd import nah
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("NEURALOSD_NAH_FAIL_CLOSED", "1")
    monkeypatch.setenv("NEURALOSD_NAH_BIN", "/nonexistent/nah")
    res = nah.check_command("echo ok", boundary="unit")
    assert res.allowed is False
    assert res.verdict == "unavailable"
    assert res.error == "nah-not-installed"
    assert "fail-closed" in res.reason
    with pytest.raises(nah.NahBlocked) as exc:
        nah.guard_command("echo ok", boundary="unit")
    assert "nah-not-installed" in str(exc.value)


@pytest.mark.parametrize("mode,error", [
    ("malformed", "invalid-json"),
    ("bad-decision", "malformed-decision"),
    ("empty", "nah-exit-error"),
    ("timeout", "timeout"),
])
def test_bad_nah_output_follows_fail_policy(fake_nah, monkeypatch, mode,
                                            error):
    from neuralosd import nah
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("NEURALOSD_NAH_TIMEOUT", "2")
    monkeypatch.setenv("FAKE_NAH_MODE", mode)
    res = nah.check_command("echo ok", boundary="unit")
    assert res.allowed is True
    assert res.verdict == "unavailable"
    assert res.error == error
    monkeypatch.setenv("NEURALOSD_NAH_FAIL_CLOSED", "1")
    res2 = nah.check_command("echo ok", boundary="unit")
    assert res2.allowed is False
    assert res2.error == error
    with pytest.raises(nah.NahBlocked):
        nah.guard_command("echo ok", boundary="unit")


def test_guard_code_invokes_source_python(fake_nah, monkeypatch):
    from neuralosd import nah
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    res = nah.guard_code("print('hello')", source="python",
                         boundary="unit-code")
    assert res.allowed is True and res.verdict == "delegate"
    args = _log_rows(fake_nah["log"])[0]["argv"]
    assert args[:2] == ["test", "--json"]
    assert "--source=python" in args
    assert args[args.index("-c") + 1] == "print('hello')"


def test_check_command_force_runs_while_disabled(fake_nah, monkeypatch):
    from neuralosd import nah
    res = nah.check_command("echo x", boundary="explicit-test", force=True)
    assert res.verdict == "delegate"
    assert len(_log_rows(fake_nah["log"])) == 1


def test_parse_decision_accepts_string_and_dict_names():
    from neuralosd import nah
    res = nah.parse_decision({
        "schema": "nah/test/v3",
        "decision": {
            "verdict": "BLOCK",
            "reason": "blocked",
            "rules": ["a", {"id": "b"}, {"id": "a"}],
            "policy_attributions": ["p", {"name": "q"}],
            "coverage": "full",
            "cause": "rules",
        },
        "failures": [{"source": "engine", "component": "decision",
                      "code": "timeout"}, "raw"],
    })
    assert res.allowed is False
    assert res.rules == ("a", "b")
    assert res.policy == ("p", "q")
    assert res.failures == ("engine/decision/timeout", "raw")


def test_run_guarded_is_plain_subprocess_when_disabled(fake_nah):
    from neuralosd import nah
    proc = nah.run_guarded([sys.executable, "-c", "print('ok')"],
                           capture_output=True, text=True)
    assert proc.returncode == 0
    assert proc.stdout.strip() == "ok"
    assert _log_rows(fake_nah["log"]) == []


def test_run_guarded_blocks_before_executing(fake_nah, monkeypatch, tmp_path):
    from neuralosd import nah
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("FAKE_NAH_MODE", "block")
    marker = tmp_path / "ran.txt"
    with pytest.raises(nah.NahBlocked):
        nah.run_guarded([sys.executable, "-c",
                         f"open({str(marker)!r}, 'w').write('x')"],
                        capture_output=True, text=True)
    assert not marker.exists()


def test_guard_payload_never_includes_environment_secrets(fake_nah, monkeypatch):
    from neuralosd import nah
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("MY_TEST_SECRET", "SECRET-VALUE-XYZ")
    nah.guard_command(["echo", "plain"], boundary="unit")
    raw = fake_nah["log"].read_text(encoding="utf-8")
    assert "SECRET-VALUE-XYZ" not in raw


# ── status / hooks ────────────────────────────────────────────────────────

def test_status_reports_binary_version_fail_policy_and_pi_hook(
        fake_nah, monkeypatch, tmp_path):
    from neuralosd import nah
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("NEURALOSD_NAH_FAIL_CLOSED", "1")
    report = nah.status()
    assert report["enabled"] is True
    assert report["fail_closed"] is True
    assert os.path.normcase(os.path.abspath(report["binary"])) == \
        os.path.normcase(os.path.abspath(fake_nah["bin"]))
    assert report["version"] == "nah 9.9.9"
    assert report["pi_hook"]["installed"] is False
    assert report["pi_hook"]["loaded_by_pi"] is False
    hook = tmp_path / ".pi" / "agent" / "extensions" / "nah" / "index.js"
    hook.parent.mkdir(parents=True)
    hook.write_text("// managed", encoding="utf-8")
    report2 = nah.status()
    assert report2["pi_hook"]["installed"] is True
    assert report2["pi_hook"]["loaded_by_pi"] is True


def test_run_hook_install_status_and_validation(fake_nah, monkeypatch):
    from neuralosd import nah
    res = nah.run_hook("pi", "install", fail_closed_policy=True)
    assert res["ok"] is True
    assert res["argv"] == ["hook", "pi", "install", "--fail-closed"]
    rows = _log_rows(fake_nah["log"])
    assert rows[-1]["argv"] == ["hook", "pi", "install", "--fail-closed"]
    res2 = nah.run_hook("claude", "status")
    assert res2["ok"] is True
    assert res2["argv"] == ["hook", "claude", "status"]
    bad = nah.run_hook("../evil", "install")
    assert bad["ok"] is False and bad["error"] == "invalid-runtime"
    monkeypatch.setenv("NEURALOSD_NAH_BIN", "/nonexistent/nah")
    missing = nah.run_hook("pi", "install")
    assert missing["ok"] is False and missing["error"] == "nah-not-installed"


# ── Pi / Pi Durable boundaries ────────────────────────────────────────────

def test_pi_command_keeps_no_extensions_until_guard_and_hook_enabled(
        fake_nah, monkeypatch, tmp_path):
    from neuralosd import pisources
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    argv = pisources.pi_command("do work")
    assert "--no-extensions" in argv
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    argv = pisources.pi_command("do work")
    assert "--no-extensions" in argv          # hook not installed yet
    hook = tmp_path / ".pi" / "agent" / "extensions" / "nah" / "index.js"
    hook.parent.mkdir(parents=True)
    hook.write_text("// managed", encoding="utf-8")
    argv = pisources.pi_command("do work")
    assert "--no-extensions" not in argv
    assert "--no-mcp" in argv and "--print" in argv


def test_pi_preflight_warns_once_or_refuses_when_fail_closed(
        fake_nah, monkeypatch, tmp_path, capsys):
    from neuralosd import pisources
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setattr(pisources._nah_pi_preflight, "_warned", False,
                        raising=False)
    pisources._nah_pi_preflight()
    first = capsys.readouterr().err
    assert "Pi hook is not installed" in first
    assert "neuralosd nah setup pi" in first
    pisources._nah_pi_preflight()
    assert capsys.readouterr().err == ""      # warned only once per process
    monkeypatch.setenv("NEURALOSD_NAH_FAIL_CLOSED", "1")
    with pytest.raises(SystemExit) as exc:
        pisources._nah_pi_preflight()
    assert "setup pi" in str(exc.value)


def test_pi_execute_is_blocked_before_subprocess(fake_nah, monkeypatch):
    from neuralosd import pisources
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("FAKE_NAH_MODE", "block")
    with pytest.raises(SystemExit) as exc:
        pisources._execute(["pi", "--print", "task"])
    assert "blocked by nah guard (pi)" in str(exc.value)
    assert "fs/rm-rf" in str(exc.value)


def test_pi_durable_spawn_is_blocked(fake_nah, monkeypatch, tmp_path):
    from neuralosd import nah, pidurable
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("FAKE_NAH_MODE", "block")
    builder = pidurable.DurableBuilder(
        storage=str(tmp_path / "d.sqlite"), cwd=str(tmp_path),
        spawn=lambda: object())
    with pytest.raises(SystemExit) as exc:
        builder._spawn_real("m", "p")
    assert "blocked by nah guard (pi-durable)" in str(exc.value)


def test_pi_secure_key_resolution_returns_none_when_blocked(fake_nah,
                                                           monkeypatch):
    from neuralosd import pisources
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("FAKE_NAH_MODE", "block")
    assert pisources.resolve_pi_api_key("openrouter") is None


# ── plugins / connectors / backends / adapters ────────────────────────────

def test_process_plugin_start_is_blocked(fake_nah, monkeypatch, tmp_path):
    from neuralosd.plugins.host import ProcessPlugin
    from neuralosd.plugins.manifest import PluginError
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("FAKE_NAH_MODE", "block")
    manifest = types.SimpleNamespace(
        name="acme", command=[sys.executable, "-c", "print('hi')"],
        path=str(tmp_path), permissions={})
    with pytest.raises(PluginError) as exc:
        ProcessPlugin(manifest)
    assert "blocked by nah guard (plugin:acme)" in str(exc.value)


def test_browser_execute_is_blocked(fake_nah, monkeypatch):
    from neuralosd import websources
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("FAKE_NAH_MODE", "block")
    with pytest.raises(SystemExit) as exc:
        websources._execute(["open", "https://example.com"], 100)
    assert "blocked by nah guard (browser)" in str(exc.value)


def test_log_execute_is_blocked(fake_nah, monkeypatch):
    from neuralosd import logsources
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("FAKE_NAH_MODE", "block")
    with pytest.raises(SystemExit) as exc:
        logsources._execute(["journalctl", "-n", "1"], 100, None)
    assert "blocked by nah guard (log-source)" in str(exc.value)


def test_msb_backend_blocks_and_delegates(fake_nah, monkeypatch):
    from neuralosd import nah
    from neuralosd.backends.msb_backend import MSBBackend
    backend = MSBBackend(msb_path=sys.executable)
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("FAKE_NAH_MODE", "smart")
    ok = backend._run(["-c", "print('hello')"])
    assert ok.returncode == 0 and "hello" in ok.stdout
    with pytest.raises(nah.NahBlocked) as exc:
        backend._run(["-c", "print('rm -rf /')"])
    assert exc.value.boundary == "deploy:msb"


def test_boxlite_backend_exec_is_blocked_before_runtime(fake_nah, monkeypatch):
    from neuralosd import nah
    from neuralosd.backends.boxlite_backend import BoxLiteBackend
    backend = BoxLiteBackend()
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("FAKE_NAH_MODE", "block")
    monkeypatch.setattr(backend, "_require", lambda: None)

    def _rt_should_not_run():
        raise AssertionError("boxlite runtime touched before nah decision")

    monkeypatch.setattr(backend, "_rt", _rt_should_not_run)
    with pytest.raises(nah.NahBlocked) as exc:
        asyncio.run(backend.exec("box1", "python3", ["-c", "print(1)"]))
    assert exc.value.boundary == "deploy:boxlite"


def test_boxlite_adapter_blocks_code_before_http(fake_nah, monkeypatch):
    from neuralosd import nah
    from neuralosd.adapters import BoxLiteAdapter
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("FAKE_NAH_MODE", "smart-code")
    import urllib.request

    def _no_network(*args, **kwargs):
        raise AssertionError("network call happened before nah decision")

    monkeypatch.setattr(urllib.request, "urlopen", _no_network)
    adapter = BoxLiteAdapter(serve_url="http://localhost:8100",
                             box_name="b")
    with pytest.raises(nah.NahBlocked) as exc:
        adapter.exec_probe("print('probe')")
    assert exc.value.boundary == "adapter:boxlite"


def test_msb_adapter_blocks_code_before_subprocess(fake_nah, monkeypatch):
    from neuralosd import nah
    from neuralosd.adapters import MSBAdapter
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    monkeypatch.setenv("FAKE_NAH_MODE", "smart-code")
    adapter = MSBAdapter(sandbox_name="sb")
    with pytest.raises(nah.NahBlocked) as exc:
        adapter.exec_probe("print('probe')")
    assert exc.value.boundary == "adapter:msb"


# ── CLI ───────────────────────────────────────────────────────────────────

def test_nah_status_cli_human_and_json(fake_nah, monkeypatch, tmp_path,
                                       capsys):
    from neuralosd._cmd import nah as nah_cmd
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("NEURALOSD_NAH", "1")
    rc = nah_cmd.run(types.SimpleNamespace(nah_cmd="status", json=True))
    assert rc == 0
    doc = _decode_json_output(capsys)
    assert doc["enabled"] is True
    assert os.path.normcase(os.path.abspath(doc["binary"])) == \
        os.path.normcase(os.path.abspath(fake_nah["bin"]))
    assert doc["pi_hook"]["installed"] is False
    rc = nah_cmd.run(types.SimpleNamespace(nah_cmd="status", json=False))
    out = capsys.readouterr().out
    assert rc == 0
    assert "nah boundary guard: enabled" in out
    assert "nah binary:" in out
    assert "Pi hook: not installed" in out
    assert "guarded boundaries:" in out


def test_nah_setup_cli_installs_hook(fake_nah, monkeypatch, tmp_path,
                                     capsys):
    from neuralosd._cmd import nah as nah_cmd
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    rc = nah_cmd.run(types.SimpleNamespace(
        nah_cmd="setup", runtime="pi", fail_closed=True, json=True))
    assert rc == 0
    doc = _decode_json_output(capsys)
    assert doc["install"]["ok"] is True
    assert doc["status"]["ok"] is True
    cmds = [row["argv"] for row in _log_rows(fake_nah["log"])]
    assert ["hook", "pi", "install", "--fail-closed"] in cmds
    assert ["hook", "pi", "status"] in cmds
    rc = nah_cmd.run(types.SimpleNamespace(
        nah_cmd="setup", runtime="claude", fail_closed=False, json=False))
    out = capsys.readouterr().out
    assert rc == 0
    assert "installed nah hook for claude" in out
    assert "export NEURALOSD_NAH=1" in out


def test_nah_test_cli_exit_codes_and_output(fake_nah, monkeypatch, capsys):
    from neuralosd._cmd import nah as nah_cmd
    a = types.SimpleNamespace(nah_cmd="test", test_command="echo ok",
                              runtime=None, json=True)
    assert nah_cmd.run(a) == 0
    doc = _decode_json_output(capsys)
    assert doc["verdict"] == "delegate" and doc["allowed"] is True
    monkeypatch.setenv("FAKE_NAH_MODE", "block")
    assert nah_cmd.run(a) == 1
    doc = _decode_json_output(capsys)
    assert doc["verdict"] == "block" and doc["allowed"] is False
    assert doc["rules"] == ["fs/rm-rf"]
    monkeypatch.setenv("NEURALOSD_NAH_BIN", "/nonexistent/nah")
    assert nah_cmd.run(a) == 2
    doc = _decode_json_output(capsys)
    assert doc["error"] == "nah-not-installed"
    a_json_false = types.SimpleNamespace(
        nah_cmd="test", test_command="echo ok", runtime=None, json=False)
    assert nah_cmd.run(a_json_false) == 2
    out = capsys.readouterr().out
    assert "verdict: unavailable" in out and "allowed: yes" in out


def test_nah_test_cli_rejects_invalid_runtime(fake_nah, capsys):
    from neuralosd._cmd import nah as nah_cmd
    a = types.SimpleNamespace(nah_cmd="test", test_command="echo ok",
                              runtime="../bad", json=True)
    assert nah_cmd.run(a) == 2
    doc = _decode_json_output(capsys)
    assert doc["error"] == "invalid-runtime"
    assert _log_rows(fake_nah["log"]) == []


def test_cli_parser_accepts_nah_subcommands():
    from neuralosd.cli import build_parser
    ap = build_parser()
    a = ap.parse_args(["nah", "setup", "claude", "--fail-closed"])
    assert a.command == "nah" and a.nah_cmd == "setup"
    assert a.runtime == "claude" and a.fail_closed is True
    b = ap.parse_args(["nah", "test", "git push --force", "--json"])
    assert b.command == "nah" and b.nah_cmd == "test"
    assert b.test_command == "git push --force"
    assert b.json is True


def test_cli_main_reports_nah_block_without_traceback(monkeypatch, capsys):
    from neuralosd import cli, nah

    def boom():
        raise nah.NahBlocked(nah.GuardResult(
            allowed=False, verdict="block", reason="destructive",
            rules=("fs/rm-rf",), boundary="unit"))

    monkeypatch.setattr(cli, "_main", boom)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "error: blocked by nah guard (unit): destructive" in err
    assert "fs/rm-rf" in err

"""`neuralosd nah` — optional nahGuard hooks and action-boundary guard.

    neuralosd nah status
    neuralosd nah setup pi
    neuralosd nah setup claude --fail-closed
    neuralosd nah test "git push --force"

`status` reports whether the boundary guard is enabled, where nah lives, the
fail policy and whether Pi's nah extension is installed. `setup` installs
nah's hook for one coding-agent runtime (default: pi). `test` is a dry run of
one command through `nah test --json` and never executes it.
"""
import json
import sys


def _print_hook_output(report):
    for stream in (report.get("stdout"), report.get("stderr")):
        if stream and stream.strip():
            print(stream.rstrip())


def _status(a):
    from .. import nah
    report = nah.status()
    if getattr(a, "json", False):
        print(json.dumps(report, indent=2))
        return 0
    state = "enabled" if report["enabled"] else "disabled"
    print(f"nah boundary guard: {state}"
          + ("" if report["enabled"]
             else "  (set NEURALOSD_NAH=1 to guard subprocess boundaries)"))
    print("fail policy: " + ("fail-closed" if report["fail_closed"]
                             else "fail-open"))
    if report["binary"]:
        ver = f" ({report['version']})" if report.get("version") else ""
        print(f"nah binary: {report['binary']}{ver}")
    else:
        print("nah binary: not found — install from https://nahguard.ai or "
              "set NEURALOSD_NAH_BIN")
    hook = report["pi_hook"]
    if hook["installed"]:
        loaded = ("loaded by Pi (--no-extensions omitted)"
                  if hook["loaded_by_pi"]
                  else "installed; enable the guard to let Pi load it")
        print(f"Pi hook: installed at {hook['path']} — {loaded}")
    else:
        print(f"Pi hook: not installed ({hook['path']}) — run "
              "`neuralosd nah setup pi`")
    print("guarded boundaries: " + ", ".join(report["guarded_boundaries"]))
    return 0


def _setup(a):
    from .. import nah
    runtime = getattr(a, "runtime", None) or "pi"
    policy = bool(getattr(a, "fail_closed", False))
    install = nah.run_hook(runtime, "install",
                           fail_closed_policy=policy)
    report = {"runtime": runtime, "install": install, "status": None}
    if install.get("ok"):
        report["status"] = nah.run_hook(runtime, "status")
    if getattr(a, "json", False):
        print(json.dumps(report, indent=2))
    else:
        if install.get("ok"):
            print(f"installed nah hook for {runtime}"
                  + (" (fail-closed)" if policy else " (fail-open)"))
            _print_hook_output(install)
            if runtime == "pi":
                print("Run /reload in Pi before use. To enable neuralosd's "
                      "own action-boundary guard: export NEURALOSD_NAH=1")
            else:
                print("Restart the runtime before use. To enable neuralosd's "
                      "own action-boundary guard: export NEURALOSD_NAH=1")
            if report["status"]:
                _print_hook_output(report["status"])
        else:
            msg = install.get("message") or install.get("error") or "failed"
            print(f"error: {msg}", file=sys.stderr)
            _print_hook_output(install)
    return 0 if install.get("ok") else 1


def _test(a):
    from .. import nah
    command = getattr(a, "test_command", None)
    if command is None:
        command = getattr(a, "command", None)
    result = nah.check_command(
        command, runtime=getattr(a, "runtime", None),
        boundary="cli:test", force=True)
    if getattr(a, "json", False):
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(f"verdict: {result.verdict}")
        if result.error:
            print(f"error: {result.error}")
        if result.reason:
            print(f"reason: {result.reason}")
        if result.rules:
            print("rules: " + ", ".join(result.rules))
        if result.policy:
            print("policy: " + ", ".join(result.policy))
        if result.coverage:
            print(f"coverage: {result.coverage}")
        print("allowed: " + ("yes" if result.allowed else "no"))
    if result.error:
        return 2
    return 0 if result.allowed else 1


def run(a):
    action = getattr(a, "nah_cmd", None)
    if action == "status":
        return _status(a)
    if action == "setup":
        return _setup(a)
    if action == "test":
        return _test(a)
    return _status(a)

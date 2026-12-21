"""Optional deterministic action-boundary guard via nah (https://nahguard.ai).

nah is a separate, local Rust guard for coding-agent tool calls. This module
is a thin, optional adapter — neuralosd never depends on nah and does nothing
different unless the operator enables it.

Activation:

    NEURALOSD_NAH=1                  # enable boundary checks (default: off)
    NEURALOSD_NAH_FAIL_CLOSED=1      # block when nah is missing/times out/malformed
    NEURALOSD_NAH_BIN=/path/to/nah   # override binary discovery (default: PATH)
    NEURALOSD_NAH_TIMEOUT=5          # seconds per decision (default: 5)

When enabled, neuralosd calls `nah test --json` before configured subprocess
boundaries (Pi/Pi Durable launches, process plugins, browser/log CLI
connectors, deploy backends, sandbox adapters). A `delegate` verdict lets the
normal path continue; a `block` verdict raises :class:`NahBlocked`. Any
failure to get a valid decision follows the fail policy (fail-open by default,
fail-closed with NEURALOSD_NAH_FAIL_CLOSED=1).

The adapter sends only the command/code being evaluated — never environment
variables or secrets — to the local nah binary, and stores no decision log.
nah itself is not a sandbox and only sees command-shaped calls: it does not
inspect arbitrary Python inside a read probe. For Pi's own tool calls, install
nah's Pi extension (`neuralosd nah setup pi`); when the guard is enabled and
the extension is installed, neuralosd lets Pi load it instead of passing
`--no-extensions`.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

ENV_ENABLED = "NEURALOSD_NAH"
ENV_BIN = "NEURALOSD_NAH_BIN"
ENV_FAIL_CLOSED = "NEURALOSD_NAH_FAIL_CLOSED"
ENV_TIMEOUT = "NEURALOSD_NAH_TIMEOUT"
DEFAULT_TIMEOUT = 5.0

SUPPORTED_RUNTIMES = (
    "antigravity", "claude", "codex", "grok", "hermes",
    "openclaw", "opencode", "pi",
)
HOOK_ACTIONS = ("install", "status", "uninstall")

# Subprocess/action boundaries the adapter is wired into. Kept as metadata
# for `neuralosd nah status` and documentation; adding a boundary elsewhere
# does not require changing this list to function.
GUARDED_BOUNDARIES = (
    "pi",
    "pi-auth",
    "pi-durable",
    "plugin:*",
    "browser",
    "browser-setup",
    "log-source",
    "deploy:msb",
    "deploy:boxlite",
    "adapter:boxlite",
    "adapter:msb",
)

_TRUE = {"1", "true", "yes", "on", "enforce", "block"}
_RUNTIME_RE = re.compile(r"^[a-z][a-z0-9-]*$")


def _env(environ: Optional[Mapping[str, str]]) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """True only when the operator explicitly enabled the guard."""
    raw = (_env(environ).get(ENV_ENABLED) or "").strip().lower()
    return raw in _TRUE


def _env_fail_closed(environ: Optional[Mapping[str, str]] = None) -> bool:
    raw = (_env(environ).get(ENV_FAIL_CLOSED) or "").strip().lower()
    return raw in _TRUE


def fail_closed(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Whether a missing/failed nah decision blocks instead of allowing."""
    return _env_fail_closed(environ)


def timeout_seconds(environ: Optional[Mapping[str, str]] = None) -> float:
    raw = (_env(environ).get(ENV_TIMEOUT) or "").strip()
    try:
        value = float(raw) if raw else DEFAULT_TIMEOUT
    except ValueError:
        value = DEFAULT_TIMEOUT
    return min(60.0, max(0.1, value))


def nah_binary(environ: Optional[Mapping[str, str]] = None,
               which=None) -> Optional[str]:
    """Resolve the nah executable (explicit override first, then PATH)."""
    which = which or shutil.which
    override = (_env(environ).get(ENV_BIN) or "").strip()
    if override:
        return override if which(override) else None
    return which("nah")


def pi_hook_path(home: Optional[str] = None,
                 environ: Optional[Mapping[str, str]] = None) -> str:
    """The Pi extension file nah installs (`~/.pi/agent/extensions/nah/index.js`)."""
    if home is None:
        env = _env(environ)
        if os.name == "nt":
            home = (env.get("USERPROFILE") or env.get("HOME")
                    or os.path.expanduser("~"))
        else:
            home = env.get("HOME") or os.path.expanduser("~")
    return os.path.join(home, ".pi", "agent", "extensions", "nah", "index.js")


def pi_hook_installed(home: Optional[str] = None,
                      environ: Optional[Mapping[str, str]] = None) -> bool:
    return os.path.isfile(pi_hook_path(home=home, environ=environ))


def pi_extensions_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """True when Pi should load extensions because the nah Pi hook is active."""
    return enabled(environ) and pi_hook_installed(environ=environ)


@dataclass(frozen=True)
class GuardResult:
    """Normalized decision from nah (or a fail-policy outcome)."""

    allowed: bool
    verdict: str
    reason: str = ""
    rules: tuple = ()
    policy: tuple = ()
    coverage: Optional[str] = None
    cause: Optional[str] = None
    failures: tuple = ()
    schema: Optional[str] = None
    boundary: Optional[str] = None
    error: Optional[str] = None

    def to_dict(self) -> dict:
        """JSON-safe decision metadata (never includes the checked command)."""
        return {
            "allowed": self.allowed,
            "verdict": self.verdict,
            "reason": self.reason,
            "rules": list(self.rules),
            "policy": list(self.policy),
            "coverage": self.coverage,
            "cause": self.cause,
            "failures": list(self.failures),
            "schema": self.schema,
            "boundary": self.boundary,
            "error": self.error,
        }


class NahBlocked(RuntimeError):
    """A boundary call was refused by nah (or by the fail-closed policy)."""

    def __init__(self, result: GuardResult, boundary: Optional[str] = None):
        self.result = result
        self.boundary = boundary or result.boundary
        rules = ", ".join(result.rules) or (
            ", ".join(result.policy) or "nah policy")
        reason = result.reason or "nah blocked this action"
        super().__init__(
            f"blocked by nah guard ({self.boundary or 'boundary'}): "
            f"{reason} [rules: {rules}]")
        self.rules = result.rules
        self.reason = result.reason

    def to_dict(self) -> dict:
        out = self.result.to_dict()
        out["blocked"] = True
        out["boundary"] = self.boundary
        return out


def parse_decision(data: Any) -> GuardResult:
    """Parse one `nah test --json` document (nah/test/v3) into a GuardResult."""
    if not isinstance(data, dict):
        raise ValueError("nah output is not a JSON object")
    decision = data.get("decision")
    if not isinstance(decision, dict):
        raise ValueError("nah output has no decision object")
    raw_verdict = decision.get("verdict")
    if not isinstance(raw_verdict, str):
        raise ValueError("nah decision has no verdict")
    verdict = raw_verdict.strip().lower()
    if verdict not in ("block", "delegate"):
        raise ValueError(f"unknown nah verdict: {raw_verdict!r}")

    failures = []
    raw_failures = data.get("failures")
    if isinstance(raw_failures, list):
        for failure in raw_failures:
            if isinstance(failure, dict):
                parts = [failure.get(k) for k in ("source", "component", "code")
                         if isinstance(failure.get(k), str)]
                if parts:
                    failures.append("/".join(parts))
            elif isinstance(failure, str) and failure:
                failures.append(failure)

    reason = decision.get("reason")
    coverage = decision.get("coverage")
    cause = decision.get("cause")
    schema = data.get("schema")
    return GuardResult(
        allowed=(verdict == "delegate"),
        verdict=verdict,
        reason=(reason[:2000] if isinstance(reason, str) else ""),
        rules=_names(decision.get("rules"), "id", "name"),
        policy=_names(decision.get("policy_attributions"), "name", "guard"),
        coverage=coverage if isinstance(coverage, str) else None,
        cause=cause if isinstance(cause, str) else None,
        failures=tuple(failures),
        schema=schema if isinstance(schema, str) else None,
    )


def _names(items: Any, *keys: str) -> tuple:
    """Extract ordered unique names from nah's rules/policy arrays."""
    out = []
    if isinstance(items, list):
        for item in items:
            name = None
            if isinstance(item, dict):
                for key in keys:
                    if isinstance(item.get(key), str):
                        name = item[key]
                        break
            elif isinstance(item, str):
                name = item
            if isinstance(name, str) and name and name not in out:
                out.append(name)
    return tuple(out)


def _command_text(command: Any) -> str:
    """Render argv as one shell command string for nah's Bash tool model."""
    if isinstance(command, str):
        return command.strip()
    parts = [str(part) for part in command]
    if os.name == "nt":
        return subprocess.list2cmdline(parts).strip()
    return shlex.join(parts).strip()


def _invoke(binary: str, test_args: list, cwd: Optional[str],
            timeout_s: float) -> tuple:
    """Run `nah test --json ...`; returns (GuardResult|None, error_code|None)."""
    try:
        proc = subprocess.run(
            [binary, "test", "--json", *test_args],
            capture_output=True, text=True, timeout=timeout_s,
            cwd=cwd or None)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except FileNotFoundError:
        return None, "nah-not-installed"
    except OSError:
        return None, "nah-exec-failed"
    out = proc.stdout or ""
    if not out.strip():
        return None, "empty-output" if proc.returncode == 0 else "nah-exit-error"
    try:
        data = json.loads(out)
    except ValueError:
        return None, "invalid-json"
    try:
        result = parse_decision(data)
    except ValueError:
        return None, "malformed-decision"
    return result, None


def _unavailable(boundary: Optional[str], error: str, fc: bool) -> GuardResult:
    policy = "fail-closed" if fc else "fail-open"
    return GuardResult(
        allowed=not fc,
        verdict="unavailable",
        reason=(f"nah could not evaluate this action ({error}); "
                f"{policy} policy applies"),
        boundary=boundary,
        error=error,
    )


def check_command(command: Optional[Any] = None, *, tool: Optional[str] = None,
                  args: Optional[dict] = None, code: Optional[str] = None,
                  source: Optional[str] = None, runtime: Optional[str] = None,
                  cwd: Optional[str] = None, boundary: str = "command",
                  fail_closed: Optional[bool] = None,
                  environ: Optional[Mapping[str, str]] = None,
                  force: bool = False) -> GuardResult:
    """Evaluate one command/code/tool call through nah; never raises on nah errors.

    Returns a GuardResult whose `allowed` already reflects the verdict and the
    configured fail policy. `force=True` evaluates even when NEURALOSD_NAH is
    unset (used by the explicit `neuralosd nah test` dry-run command).
    """
    if not force and not enabled(environ):
        return GuardResult(allowed=True, verdict="disabled",
                           reason="nah guard is disabled", boundary=boundary)
    fc = (_env_fail_closed(environ) if fail_closed is None
          else bool(fail_closed))
    if runtime is not None:
        runtime = str(runtime)
        if not _RUNTIME_RE.fullmatch(runtime):
            return GuardResult(
                allowed=False, verdict="error",
                reason=f"invalid nah runtime name: {runtime!r}",
                boundary=boundary, error="invalid-runtime")
    if code is not None and source is not None and str(source) not in (
            "python", "js", "ts"):
        return GuardResult(
            allowed=False, verdict="error",
            reason=f"invalid nah source language: {source!r}",
            boundary=boundary, error="invalid-source")
    binary = nah_binary(environ)
    if not binary:
        return _unavailable(boundary, "nah-not-installed", fc)

    test_args: list = []
    if runtime:
        test_args += [f"--runtime={runtime}"]
    if tool is not None and args is not None:
        test_args += ["--tool", str(tool), "--args-json", json.dumps(args)]
    elif code is not None:
        lang = source or "python"
        test_args += [f"--source={lang}", "-c", str(code)]
    else:
        text = _command_text(command)
        if not text:
            return GuardResult(allowed=True, verdict="delegate",
                               reason="empty command", boundary=boundary)
        test_args += ["--tool", "Bash",
                      "--args-json", json.dumps({"command": text})]

    result, error = _invoke(binary, test_args, cwd, timeout_seconds(environ))
    if error is not None:
        return _unavailable(boundary, error, fc)
    assert result is not None                       # narrow for type checkers
    return GuardResult(
        allowed=result.allowed,
        verdict=result.verdict,
        reason=result.reason,
        rules=result.rules,
        policy=result.policy,
        coverage=result.coverage,
        cause=result.cause,
        failures=result.failures,
        schema=result.schema,
        boundary=boundary,
        error=None,
    )


def guard_command(command: Any, *, boundary: str = "command",
                  cwd: Optional[str] = None,
                  fail_closed: Optional[bool] = None,
                  environ: Optional[Mapping[str, str]] = None) -> GuardResult:
    """Check a command before a subprocess boundary; raise NahBlocked on block."""
    result = check_command(command, cwd=cwd, boundary=boundary,
                           fail_closed=fail_closed, environ=environ)
    if not result.allowed:
        raise NahBlocked(result, boundary=boundary)
    return result


def guard_code(code: str, *, source: str = "python", boundary: str = "code",
               cwd: Optional[str] = None,
               fail_closed: Optional[bool] = None,
               environ: Optional[Mapping[str, str]] = None) -> GuardResult:
    """Check a code snippet (e.g. sandbox exec payload) before running it."""
    result = check_command(code=code, source=source, cwd=cwd,
                           boundary=boundary, fail_closed=fail_closed,
                           environ=environ)
    if not result.allowed:
        raise NahBlocked(result, boundary=boundary)
    return result


def run_guarded(argv: Sequence[str], *, boundary: str = "command",
                cwd: Optional[str] = None,
                fail_closed: Optional[bool] = None,
                environ: Optional[Mapping[str, str]] = None,
                **popen_kwargs):
    """Guard + execute a command for probe/plugin/automation authors.

    A drop-in `subprocess.run` wrapper: the check runs first, then the same
    call is made. With NEURALOSD_NAH unset it is exactly `subprocess.run`.
    """
    guard_command(argv, boundary=boundary, cwd=cwd,
                  fail_closed=fail_closed, environ=environ)
    return subprocess.run(argv, cwd=cwd, **popen_kwargs)


def run_hook(runtime: str = "pi", action: str = "install", *,
             fail_closed_policy: bool = False, timeout_s: float = 60.0,
             environ: Optional[Mapping[str, str]] = None) -> dict:
    """Run `nah hook <runtime> <install|status|uninstall>` and report back."""
    if not isinstance(runtime, str) or not _RUNTIME_RE.match(runtime):
        return {"ok": False, "error": "invalid-runtime",
                "message": f"invalid runtime name: {runtime!r}", "argv": []}
    if action not in HOOK_ACTIONS:
        return {"ok": False, "error": "invalid-action",
                "message": f"invalid hook action: {action!r}", "argv": []}
    binary = nah_binary(environ)
    if not binary:
        return {
            "ok": False,
            "error": "nah-not-installed",
            "message": ("nah is not installed (install it from "
                        "https://nahguard.ai or set NEURALOSD_NAH_BIN)"),
            "argv": [],
        }
    argv = [binary, "hook", runtime, action]
    if action == "install" and fail_closed_policy:
        argv.append("--fail-closed")
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=max(1.0, float(timeout_s)))
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout",
                "message": "nah hook command timed out", "argv": argv[1:]}
    except OSError as exc:
        return {"ok": False, "error": "nah-exec-failed",
                "message": f"could not run nah: {exc}", "argv": argv[1:]}
    return {
        "ok": proc.returncode == 0,
        "error": None if proc.returncode == 0 else "nah-exit-error",
        "argv": argv[1:],
        "returncode": proc.returncode,
        "stdout": (proc.stdout or "")[-4000:],
        "stderr": (proc.stderr or "")[-4000:],
    }


def status(environ: Optional[Mapping[str, str]] = None,
           which=None) -> dict:
    """Report guard enablement, binary/version, fail policy and Pi hook."""
    binary = nah_binary(environ, which=which)
    version = None
    if binary:
        try:
            proc = subprocess.run([binary, "--version"], capture_output=True,
                                  text=True, timeout=3)
            text = (proc.stdout or proc.stderr or "").strip().splitlines()
            if text:
                version = text[0][:120]
        except (OSError, subprocess.SubprocessError):
            version = None
    hook_path = pi_hook_path(environ=environ)
    return {
        "enabled": enabled(environ),
        "fail_closed": fail_closed(environ),
        "timeout": timeout_seconds(environ),
        "binary": binary,
        "version": version,
        "pi_hook": {
            "installed": pi_hook_installed(environ=environ),
            "path": hook_path,
            "loaded_by_pi": pi_extensions_enabled(environ=environ),
        },
        "runtimes": list(SUPPORTED_RUNTIMES),
        "guarded_boundaries": list(GUARDED_BOUNDARIES),
    }


__all__ = [
    "ENV_ENABLED", "ENV_BIN", "ENV_FAIL_CLOSED", "ENV_TIMEOUT",
    "SUPPORTED_RUNTIMES", "GUARDED_BOUNDARIES",
    "enabled", "fail_closed", "timeout_seconds", "nah_binary",
    "pi_hook_path", "pi_hook_installed", "pi_extensions_enabled",
    "GuardResult", "NahBlocked", "parse_decision", "check_command",
    "guard_command", "guard_code", "run_guarded", "run_hook", "status",
]

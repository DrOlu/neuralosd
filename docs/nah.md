# Optional nahGuard integration

neuralosd can optionally use [nah](https://nahguard.ai), a local deterministic
Rust guard that blocks recognized catastrophic shell, filesystem, Git,
network, secret and infrastructure actions before they run. The integration
is **off by default**: neuralosd never requires nah, and nothing changes
unless you enable it. Keep neuralosd's own refusal gate, source oracles,
write confirmation, policy hooks and sandbox backends as the primary
controls; nah is an extra operational handbrake at tool/subprocess
boundaries.

## What it guards — and what it does not

nah evaluates **command-shaped actions** (shell commands, tool calls such as
Write/Edit, and Python snippets sent to a sandbox). It is not a sandbox or a
least-privilege system, and it does not inspect arbitrary Python inside a
read probe. It is not an answer-accuracy or hallucination guard.

The integration covers three places:

1. **Pi and autonomous builds.** `neuralosd build`, `ask --auto-extend` and
   `autopilot` run the Pi coding agent. Installing nah's Pi extension lets
   nah evaluate Pi's shell/file/git/infra tool calls before they execute.
2. **Coding agents that drive neuralosd.** If Claude Code, Codex, Pi,
   OpenCode, OpenClaw, Hermes, Grok Build or Antigravity runs neuralosd CLI
   or MCP commands through a shell, installing nah's hook for that runtime
   guards those host-agent commands.
3. **Subprocess-heavy neuralosd features.** With the boundary guard enabled,
   neuralosd calls `nah test --json` before launching process plugins,
   deploy backends, browser and log CLI connectors, sandbox adapters, and
   Pi/Pi Durable runs. A `block` verdict refuses the action cleanly.

## Setup

Install the `nah` binary using its own instructions at
<https://nahguard.ai/docs/>, then check what neuralosd sees:

```bash
neuralosd nah status
```

### Hook Pi (recommended for autonomous builds)

```bash
neuralosd nah setup pi
neuralosd nah status
```

This runs `nah hook pi install`, which writes Pi's global extension at
`~/.pi/agent/extensions/nah/index.js`. Reload Pi (`/reload`) or start a new
session. Then enable neuralosd's own boundary guard too:

```bash
export NEURALOSD_NAH=1
```

When the guard is enabled **and** the Pi hook is installed, neuralosd stops
passing `--no-extensions` to Pi so the extension loads. When the guard is
enabled but the hook is missing, a fail-open setup prints one warning; a
fail-closed setup refuses to launch the builder.

### Hook the coding agent driving neuralosd

Use the runtime name supported by `nah hook`:

```bash
neuralosd nah setup claude
neuralosd nah setup codex
neuralosd nah setup opencode
neuralosd nah setup pi --fail-closed
```

`setup` installs the runtime hook and prints its status. Restart the runtime
afterward. This protects the host agent's commands; it does not make nah
inspect neuralosd's Python probe internals.

### Dry-run a command

```bash
neuralosd nah test "git push --force"
neuralosd nah test "rm -rf /" --json
```

`nah test` is a dry run: it asks nah for a decision and never executes the
command. Exit codes: `0` delegated, `1` blocked, `2` nah unavailable or the
decision could not be parsed.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `NEURALOSD_NAH` | unset / `0` | Set to `1`/`true`/`on` to enable boundary checks |
| `NEURALOSD_NAH_FAIL_CLOSED` | unset / `0` | `1` blocks when nah is missing, times out or returns malformed output; unset is fail-open |
| `NEURALOSD_NAH_BIN` | `nah` on `PATH` | Explicit path to the nah executable |
| `NEURALOSD_NAH_TIMEOUT` | `5` | Seconds allowed for one `nah test` decision (0.1–60) |

Fail-open allows the action and records an `unavailable` result if nah cannot
answer. Fail-closed refuses it. A concrete `block` verdict always blocks in
both modes.

## Guarded boundaries

When `NEURALOSD_NAH=1`, these paths are checked before execution:

| Boundary | Feature |
|---|---|
| `pi` | Pi builder/operator launch (`neuralosd build`, `pi ask`, autopilot) |
| `pi-auth` | Resolving Pi's provider key through the Pi CLI |
| `pi-durable` | Pi Durable Node bridge launch |
| `plugin:*` | Out-of-process (`runtime: "process"`) plugin executable |
| `browser`, `browser-setup` | `agent-browser` connector and installer |
| `log-source` | `journalctl` / Windows event-log capture |
| `deploy:msb` | Microsandbox backend commands |
| `deploy:boxlite` | BoxLite in-box exec commands |
| `adapter:boxlite`, `adapter:msb` | Sandbox probe execution payloads |

A blocked CLI action exits `1` with a clean error naming the deciding rule
instead of a traceback; a blocked process plugin surfaces as a plugin error;
blocked probe execution becomes an error envelope. The adapter sends only
the command or code payload to the local nah binary — never environment
variables — and writes no decision log.

## For probe, plugin and automation authors

Use the guard explicitly around an external command your own code launches:

```python
from neuralosd import nah

result = nah.run_guarded(
    ["my-cli", "--check", target],
    boundary="my-probe",
    capture_output=True, text=True, timeout=30,
)
```

`run_guarded` is a drop-in `subprocess.run` wrapper: with the guard disabled
it behaves exactly like `subprocess.run`. To check without executing, use
`nah.guard_command(argv, boundary=...)` or `nah.guard_code(code, boundary=...)`;
both raise `nah.NahBlocked` when refused. `NahBlocked.to_dict()` returns
decision metadata (`verdict`, `reason`, `rules`, `policy`, `boundary`) without
the checked command text.

## Limitations

- nah only sees boundaries you hook or wire; arbitrary Python inside a read
  probe remains invisible, exactly as without the adapter.
- Pi Durable runs through a Node bridge. The launch is boundary-checked and
  the Pi hook preflight applies, but whether Pi Durable loads Pi extensions
  depends on its version — verify coverage with a dry-run before relying on
  it.
- Rule over-blocking is possible (publishes, force pushes, deletes, cloud
  operations). Tune rules with `nah rule`/`nah guard` or set
  `NEURALOSD_NAH=0` for a specific invocation.
- The integration adds a local process call per guarded action; latency is
  small but non-zero. Keep `NEURALOSD_NAH` off where it is not wanted.

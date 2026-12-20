# Instances — one standard home and layout

Every instance neuralosd creates is a **subfolder of one home directory**:

```
~/neuralos-instances/
├── global-sales/
│   ├── instance.json        ← standard manifest (neuralosd.instance/1)
│   ├── probes.py            ← @probe declarations
│   ├── bridge.py            ← pure-python data layer
│   ├── golden.json          ← positive bank
│   ├── traps.json           ← refusal bank
│   └── README.md
└── plasma-instance/
    ├── instance.json
    ├── probes.py
    ├── plasma_catalog.json
    ├── golden.json
    ├── traps.json
    └── README.md
```

`NEURALOSD_INSTANCES_HOME` overrides the parent directory (useful for tests,
CI, or keeping data on another volume). An explicit `--out` still wins when
you really want a custom path.

## Created at install time

- The CLI entry point (`neuralosd`, `python -m neuralosd`, the MCP server)
  calls `ensure_instances_home()` on startup, so the home exists from the
  first run after `pip install neuralosd` or a binary install.
- The npm launcher (`npm install neuralosd` / `npx neuralosd …`) creates
  `~/neuralos-instances` when it installs the binary.
- `neuralosd init --source FILE --name NAME` now defaults to
  `~/neuralos-instances/<name>`; `neuralosd plasma init` defaults to
  `~/neuralos-instances/plasma-instance`. Names are slugged so a name can
  never escape the home directory.

## The standard layout

Every generator (`neuralosd init` for every source kind, plugin sources,
`neuralosd plasma init`) writes the same standard files and manifest.
`instance.json` records the schema and provenance:

```json
{
  "schema": "neuralosd.instance/1",
  "standard_version": 1,
  "name": "global-sales",
  "kind": "delimited",
  "source": "/data/sales_2024.csv",
  "generator": "neuralosd init",
  "created_at": "2026-12-19T10:00:00Z",
  "updated_at": "2026-12-19T10:00:00Z",
  "neuralosd_version": "3.11.32"
}
```

Credentials in a source DSN or URL are redacted (`user:pass@host` →
`***@host`, query values → `***`) before the manifest is written.

| File | Required | Purpose |
|---|---|---|
| `instance.json` | yes | Standard manifest (`neuralosd.instance/1`) |
| `probes.py` or `needle_menu.json` | yes | Capability declarations |
| `golden.json` | yes | Positive question bank (`{"items": [...]}`) |
| `traps.json` | yes | Refusal bank (`{"items": [...]}`) |
| `README.md` | yes | What the instance answers and how to run it |

A verified pi build (`neuralosd build`, `ask --auto-extend`) refreshes
`instance.json` with a `last_build` record (including its verification
receipt) and is forbidden from editing the manifest or the banks.

`neuralosd init` also records its build-time evaluation under `evals` in the
manifest: `status` (`verified` / `unverified` / `failed`), oracle counts,
verified/unverified probe lists, `source_sha256`, and the baseline path. See
[build evals](evals.md).

## `neuralosd instances`

```bash
neuralosd instances                  # list ~/neuralos-instances + standard status
neuralosd instances --check          # exit 1 if any instance is nonstandard
neuralosd instances --fix            # adopt legacy instances (add missings only)
neuralosd instances sales --json     # one instance, machine-readable
neuralosd instances --home ./other   # a different instances home
```

`--fix` acquires existing instances into the standard without overwriting
anything that already exists: it adds missing `instance.json`,
`golden.json`, `traps.json` and `README.md`. Existing banks and data are
untouched.

From Python:

```python
from neuralosd import instances
instances.instances_home()            # ~/neuralos-instances (or env override)
instances.instance_path("sales")      # <home>/sales
instances.check_standard(path)        # {"ok": bool, "issues": [...]}
instances.fix_instance(path)          # adopt legacy instance
```

## Related

- [CLI reference — init / instances](cli.md)
- [Operations](operations.md)
- [Architecture — instance kernel](architecture.md)

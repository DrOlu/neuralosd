"""Comprehensive help catalogue for the neuralosd CLI.

Every subcommand gets a full description, its usage line, runnable examples,
exit-code semantics, whether it mutates state, and what to read next. The
same catalogue feeds ``-h/--help`` on every parser and
``neuralosd help --json``, so an orchestrating agent can discover and drive
the whole surface without guessing.

Design rule: help text is part of the product contract. It is written for a
reader who has never seen the repository, with concrete commands that run as
printed.
"""
import argparse
import json
import sys

from . import __version__

CONTRACT = """\
neuralOSd answers questions through a CLOSED probe menu. A question either
maps to exactly one probe, or it is refused — the runtime never guesses.

Refusals carry a JSON envelope with `refusal_reason`:
  no_probe_matches        nothing in the menu fits
  below_floor             scores are too weak or tied
  dropped_filter          the question names a filter the probe cannot apply
  action_intent           the question asks for an action, not an answer
  args_not_extractable    the probe needs an argument the question did not give
  low_coverage            the question is not covered by the probe

Exit codes are stable: 0 = answered / check passed, 2 = refused (for `ask`),
1 or other = operational failure. Many commands offer `--json` for machines.
There is no shell escape and no free-form SQL: probes are the only capability.
"""


def _t(summary, description, usage, examples, *, exits=None, safety=None,
       see=(), json_=None, mutates=False):
    return {
        "summary": summary,
        "description": description.strip(),
        "usage": usage,
        "examples": list(examples),
        "exits": exits,
        "safety": safety,
        "see": list(see),
        "json": json_,
        "mutates": mutates,
    }


TOPICS = {
    "init": _t(
        "Scaffold a new standard instance from a data source, evaluated first.",
        """Creates an instance directory from a CSV, JSON, SQLite, XLSX, syslog
or database URL: it profiles the source, writes a starter `probes.py`,
`bridge.py`, `golden.json`, `traps.json`, `README.md` and the standard
manifest `instance.json` (`neuralosd.instance/1`). Without `--out` the
instance is created in the user's instance home at
`~/neuralos-instances/<name>` (override the home with
`$NEURALOSD_INSTANCES_HOME`); `--out` is only for explicit custom paths.
Eval-first: after profiling, it reads the source independently and writes
`golden.json` with source-derived VALUE ORACLES and receipts (expected
counts, sums, averages, distinct sets, breakdown totals; source sha256 and
method). Then the BUILD GATE replays those oracle cases, runs the build eval
(routing, traps, execution, paraphrase; saves `build_eval.json` as the
regression baseline) and records `evals.status` in the manifest:
`verified`, `unverified` (live API/browser/plugin/log sources that cannot be
read independently at build time — probes listed as unverified), or
`failed` (a wrong value, data-health failure, execution error or answered
trap — exit 1 with the failure labelled in the manifest). Use
`--extra-source` to join a second source, and `--packages` when a source
needs a host library. `--source plugin:NAME:SPEC --plugin-dir DIR` scaffolds
an instance whose probes come from a source plugin. `--no-eval` skips the
gate (and does not save a baseline); run `neuralosd eval DIR --execute
--check-source` later.""",
        "neuralosd init --source SRC --name NAME [--out DIR] "
        "[--plugin-dir DIR] [options]",
        ["neuralosd init --source ./sales_2024.csv --name global-sales",
         "neuralosd init --source plugin:acme:events.csv --plugin-dir ./acme "
         "--name acme",
         "neuralosd init --source postgresql://user:pass@host/analytics "
         "--name fin --packages pandas",
         "neuralosd init --source syslog:/var/log/system.log --name syslog "
         "--header 'X-Tenant: acme' --secret-ref pg_password",
         "neuralosd init --source ./sales.csv --name sales --out ./custom"],
        exits="0 created; 1 source could not be read/profiled or the "
              "build eval failed (manifest labelled evals.status=failed)",
        see=["instances", "eval", "ask", "lint", "golden"], mutates=True),

    "instances": _t(
        "List and check instances, including fleet health and freshness.",
        """Every neuralosd-created instance is a subfolder of one home:
`~/neuralos-instances` (or `$NEURALOSD_INSTANCES_HOME`). The home is
created at install/first run and by the npm installer. This command lists
those instances and checks the standard layout: `instance.json`
(`neuralosd.instance/1` manifest), `probes.py` or `needle_menu.json`,
`golden.json`, `traps.json` and `README.md`, plus the build-time evaluation
record in `instance.json` (`evals.status` verified/unverified/failed,
oracle counts, source digest, baseline path). `--check` exits 1 for any
nonstandard instance; `--fix` adds missing standard files without
overwriting anything that already exists (legacy instance adoption).
Every report row carries name, path, menu_version, probe count, health
(fresh/stale/unknown), data_as_of, freshness and last_checked_at from the
latest cache/audit evidence; `--health` also loads each instance to report
its live menu_version/probe count. `--json` prints the full machine-readable
report.""",
        "neuralosd instances [NAME ...] [--home DIR] [--check] [--fix] "
        "[--health] [--json]",
        ["neuralosd instances",
         "neuralosd instances --check",
         "neuralosd instances --fix",
         "neuralosd instances --health --json",
         "neuralosd instances --home ./my-instances --json"],
        exits="0 ok (or listed); 1 --check found a nonstandard instance",
        see=["init", "doctor", "fleet"], mutates=True),

    "deploy": _t(
        "Deploy an instance into a hardware-isolated sandbox.",
        """Builds and starts the instance inside BoxLite or Microsandbox, with
its data mounted read-only and the runtime sealed in a microVM. The door
records the host port so `serve`/HTTP clients reach it without opening the
guest. Templates clone a known-good box instead of rebuilding. A plugin
backend is selected by name with `--plugin-dir`; it must implement
deploy(instance_dir, name=..., host=..., port=...).""",
        "neuralosd deploy --instance-dir DIR --name NAME "
        "[--backend boxlite|msb|PLUGIN] [--plugin-dir DIR] [options]",
        ["neuralosd deploy --instance-dir ./global-sales --backend boxlite "
         "--name sales-prod --port 8501",
         "neuralosd deploy --instance-dir ./global-sales --backend fake "
         "--plugin-dir ./my-backend --name sales-edge",
         "neuralosd deploy --instance-dir ./global-sales --name sales-2 "
         "--backend msb --from-template sales-gold",
         "neuralosd deploy --instance-dir ./global-sales --name sales-gold "
         "--save-template sales-gold --force"],
        exits="0 deployed; 1 backend missing or the box failed to start",
        safety="Starts a long-running sandbox. `door stop NAME` shuts it down.",
        see=["door", "backends", "sidecar"], mutates=True),

    "plasma": _t(
        "Drive the Plasma EDR through its published command catalog.",
        """Plasma publishes every command as `plasma help --json` (schema
plasma.help/1) with a safety class. `plasma catalog` lists them; `plasma
init` turns every generatable READ-ONLY command into a neuralosd probe, so
the whole read surface is answerable in plain English. Plan-gated commands
are two-step: `plasma plan` records Plasma's dry-run, `plasma apply`
executes exactly that plan. There is no arbitrary execution and no shell.
Subcommands: catalog, init, probes, call, plan, apply, pending, health.""",
        "neuralosd plasma {catalog|init|probes|call|plan|apply|pending|health} "
        "[options]",
        ["neuralosd plasma catalog --read-only",
         "neuralosd plasma init --root .plasma",
         "neuralosd plasma init --out ./plasma-estate --root .plasma",
         "neuralosd plasma call health",
         "neuralosd plasma plan 'enforce run'",
         "neuralosd plasma apply plp_0123456789ab"],
        exits="0 ok; 1 Plasma refused/failed; 2 invalid command",
        safety="`apply` executes a previously recorded plan-gated command.",
        see=["init", "ask", "actuate"]),

    "plugin": _t(
        "Discover, enable, test, lock, verify and quarantine plugins (API v2).",
        """A plugin adds capabilities without forking the core. Plugin API v2
kinds: probes, source, model_provider, backend, audit_sink, policy_hook,
transformer, validator, retriever, auth_provider, secret_provider,
cache_store, state_store, notifier, approval_channel, exporter,
tenant_resolver, widget, adapter, policy_engine and sandbox_runtime.
Plugins are enabled per instance in `plugins.json` (with config layering,
schema validation, dependencies, bundles/profiles and quarantine);
out-of-process plugins speak JSON-RPC protocol v2 with lifecycle
(health/shutdown/reload_config/event) and capability grants. The gate,
signed envelope and audit chain stay core-owned; middleware can observe,
transform or veto, and every effect is recorded in plugin_effects.
Subcommands: list, inspect, enable, disable, test, conformance, new, sources,
providers, doctor, lock, install, sbom, verify, reload, quarantine,
unquarantine.""",
        "neuralosd plugin {list|inspect|enable|disable|test|conformance|new|"
        "sources|providers|doctor|lock|install|sbom|verify|reload|"
        "quarantine|unquarantine} [options]",
        ["neuralosd plugin list --instance-dir ./sales",
         "neuralosd plugin new acme --kind probes --out ./acme",
         "neuralosd plugin conformance ./acme --json",
         "neuralosd plugin test ./acme",
         "neuralosd plugin enable acme --instance-dir ./sales --path ./acme",
         "neuralosd plugin lock --instance-dir ./sales",
         "neuralosd plugin verify --instance-dir ./sales --json",
         "neuralosd plugin sbom --instance-dir ./sales",
         "neuralosd plugin quarantine acme --instance-dir ./sales"],
        exits="0 ok; 1 invalid/broken/nonconformant plugin or finding; "
              "2 bad arguments",
        safety="`enable`, `install`, `lock`, `quarantine` and `unquarantine` "
               "write files; serving stays read-only.",
        see=["ask", "serve", "init", "compliance"]),

    "mesh": _t(
        "Talk to other neuralOSd peers over the Synapse A2A mesh.",
        """Serve an instance's capabilities to peers, discover who can answer a
question, delegate asks, exchange tasks and mail, and gossip gap
fingerprints (hashes, never raw questions). Trust is pinned by peer
fingerprint; hop and loop limits apply to delegation. Subcommands:
serve, register, discover, agents, ask, delegate, send, mailbox, task-create,
task-status, task-cancel, task-retry, trust, setup, gossip-push,
gossip-pull, preflight, gaps, verify, health.""",
        "neuralosd mesh SUBCOMMAND [options]",
        ["neuralosd mesh serve --instance-dir ./global-sales --publish",
         "neuralosd mesh send --target finance-edge 'total revenue by region'",
         "neuralosd mesh delegate 'q3 margin split' --max-hops 2",
         "neuralosd mesh health"],
        exits="depends on the subcommand; 0 ok, 1 gateway/peer error",
        safety="Serving opens a listener; delegate/send reach other machines.",
        see=["ask", "serve"]),

    "door": _t(
        "Manage deployed instance doors (host → sandbox).",
        """A door is the recorded transport into a deployed instance. `list`
shows name, backend, ports and status; `stop` shuts the sandbox down;
`proxy` adds a host relay for backends whose port forward is create-time
only (Microsandbox).""",
        "neuralosd door {list|stop|proxy} [options]",
        ["neuralosd door list --json",
         "neuralosd door stop sales-prod",
         "neuralosd door proxy --name sales-prod --port 8501 --target 8420 "
         "--host 0.0.0.0"],
        exits="0 ok; 1 unknown door or backend error",
        safety="`stop` terminates the sandbox; `proxy` opens a host port.",
        see=["deploy"], mutates=True),

    "backends": _t(
        "List the sandbox backends available on this host.",
        """Reports whether BoxLite and Microsandbox are installed and importable,
with the pip extra that installs each. Both use the same probe contract, so
switching backends never changes an instance.""",
        "neuralosd backends",
        ["neuralosd backends"],
        exits="0 always",
        see=["deploy"]),

    "sidecar": _t(
        "Provision a sidecar Python environment for host-only libraries.",
        """A sealed single-file binary cannot import host-installed libraries.
The sidecar creates a separate Python environment the binary can call for
data access (pypdf, pywinrm, a database driver), keeping routing,
verification and serving inside the binary. `--status` reports it without
changing anything.""",
        "neuralosd sidecar [--status|--setup] [--with PKGS] [--python 3.12]",
        ["neuralosd sidecar --status",
         "neuralosd sidecar --python /usr/bin/python3 --force",
         "neuralosd sidecar --setup --with pypdf,pywinrm"],
        exits="0 ready; 1 setup failed",
        safety="`--setup` creates/modifies a Python environment on disk.",
        see=["audit", "doctor"], mutates=True),

    "ask": _t(
        "Ask a natural-language question; get a verified answer or a refusal.",
        """Routes the question through the closed menu, runs exactly one probe,
applies the results gate and prints the answer envelope. A refusal is a
first-class result: inspect `refusal_reason` and `scores` rather than trying
another phrasing blindly. `--role` applies an ACL role's probe allowlist and
row filter; `--as-of` answers from a pinned snapshot; `--strict` refuses on
any discarded filter instead of answering partially. `--auto-extend` makes a
refusal autonomous: the runtime mines the question into a proposal, builds
the missing read capability through pi, reloads the menu in place, re-asks
the original question and returns its answer with an `auto_extend` receipt.
`--auto-write` permits write-probe builds (still confirmation-gated);
`--auto-max-per-hour` bounds the build budget. Response shaping flags
`--detail compact|full|auto`, `--fields a,b`, `--limit N`, `--cursor C` and
`--explain-cost` keep loop-facing envelopes token-efficient and paginatable.
Answered envelopes also carry freshness (data_as_of, freshness.state,
freshness.grace_s/grace_until when a day grace window is declared,
verification.freshness_gate), optional summary/headline, UTC ISO-8601 Z
timestamps (ts_utc, checked_utc, checked_at), cache metadata (cached,
cached_at, age_s), the probe-source fingerprint `code_hash`, and an audit
{seq, hash} reference when the ledger row is written; refusals carry
near-miss suggestions and ask_id is the audit idempotency key.
`--refresh`/`--no-cache` bypasses the ask cache and re-runs the probe (the
fresh answer updates the cache). `--refuse-stale` turns a stale
freshness_gate into a refusal (exit 2, refusal_reason=stale_data) that still
carries freshness and data_as_of. The cache is keyed by the probe-source
code_hash and labelled with host + instance-path identity, so an edited probe
or a copied cache from another host/path is a miss. A cached answer whose
re-evaluated freshness is stale is automatically refreshed by default
(cache_when_stale=refresh; configure serve to return the stale cached answer
marked stale).""",
        "neuralosd ask --instance-dir DIR [--role R] [--as-of DATE] "
        "[--strict] [--refresh|--no-cache] [--refuse-stale] "
        "[--detail LEVEL] [--fields A,B] [--limit N] QUESTION",
        ["neuralosd ask --instance-dir ./global-sales "
         "'total revenue by region'",
         "neuralosd ask --instance-dir ./global-sales --refresh "
         "'total revenue by region'",
         "neuralosd ask --instance-dir ./global-sales --refuse-stale "
         "'total revenue by region'",
         "neuralosd ask --instance-dir ./global-sales --auto-extend "
         "'weather today'",
         "neuralosd ask --instance-dir ./syslog --role oncall --as-of "
         "2026-12-01 'failed logins on ws1'",
         "neuralosd ask --strict --instance-dir ./fin "
         "'net margin per quarter'"],
        exits="0 answered; 2 refused (JSON envelope with refusal_reason, "
              "including stale_data under --refuse-stale); "
              "1 operational failure",
        see=["gaps", "serve", "golden", "roles"]),

    "serve": _t(
        "Start the authenticated HTTP API (OpenAPI 3.1 at /openapi.json).",
        """Serves every instance over `/v1`: discovery, ask, typed probe runs,
plans, audit, maintenance operations and (opt-in) mesh delegation. The
OpenAPI document is generated from the same route table that dispatches, so
it cannot drift. Auth is Bearer or `X-API-Key`; keys are compared in
constant time and never logged. Loopback is the default; a wide bind with
the default lab key is refused. `--read-only` refuses every mutating route;
`--allow-mesh` enables the three mesh routes. `--auto-extend` applies the same
autonomous ask → build → verify → answer loop to HTTP `/ask`: a refused question
builds a missing read probe, reloads the served instance, and retries the
request. Use `--auto-timeout` for the build duration and `--auto-write` only
when autonomous write-probe builds are intended (the write remains a confirmation).
Forced cache bypass is available per request with `{"refresh": true}` (body or
`options.refresh`) or `?refresh=1`; cached responses carry the same `cached`,
`cached_at`, `checked_at`, `age_s` fields as CLI ask. `--refuse-stale` (or
NEURALOSD_REFUSE_STALE=1) refuses stale answers with HTTP 422 and
`refusal_reason: "stale_data"` while still carrying `freshness`/`data_as_of`;
per-probe timeouts apply to ask and typed probe-run routes.
Plugin-provided auth providers (`auth_provider`) and tenant resolvers
(`tenant_resolver`) extend authentication and tenant scoping; audit rows
carry `tenant`, `subject` and `role`. `--rate-limit N --rate-window S` adds
per-key/tenant quotas (429 with Retry-After). REST improvements: PATCH/DELETE
plugin lifecycle endpoints, ETag/If-None-Match 304, HEAD/OPTIONS, 405 with
Allow, RFC 7807-style error fields, and `/v1/instances/{instance}/compliance`,
`/sbom` and `/legal-hold`.""",
        "neuralosd serve --instance-dir DIR [--instance-dir DIR ...] "
        "--port 9998 --api-key KEY [options]",
        ["neuralosd serve --instance-dir ./global-sales --port 9998 "
         "--api-key \"$KEY\"",
         "neuralosd serve --instance-dir ./global-sales --port 9998 "
         "--api-key \"$KEY\" --rate-limit 120 --rate-window 60",
         "neuralosd serve --instance-dir ./global-sales --refuse-stale "
         "--port 9998 --api-key \"$KEY\"",
         "neuralosd serve --instance-dir ./global-sales --auto-extend "
         "--port 9998 --api-key \"$KEY\"",
         "neuralosd serve --instance-dir ./a --instance-dir ./b --port 9998 "
         "--api-key \"$KEY\" --read-only --tls-cert cert.pem --tls-key key.pem",
         "neuralosd serve --instance-dir ./sales --read-only --allow-mesh"],
        exits="0 stopped normally; 1 bind/auth/TLS failure",
        safety="`--read-only` recommended for query-only deployments. Never "
               "expose the default lab key beyond loopback.",
        see=["ask", "version"], mutates=False),

    "reason": _t(
        "Escalate one question to a reasoning model, then extend the menu.",
        """When the gate refuses and a human wants the gap closed, `reason` asks
an Ollama reasoning model for the missing capability, checks its proposal
against a stability/consensus test, then writes a draft probe. `--shadow`
keeps the draft out of the serving menu until `shadow --promote` sees it
agree with oracles.""",
        "neuralosd reason --instance-dir DIR [--model M] [--shadow] QUESTION",
        ["neuralosd reason --instance-dir ./global-sales "
         "'why did EMEA margins dip in Q3' --consensus-model qwen3:8b",
         "neuralosd reason --shadow --instance-dir ./global-sales "
         "'average order value by month'"],
        exits="0 draft written; 1 model unreachable or proposal rejected",
        safety="Writes probes and can extend the menu. `--shadow` avoids "
               "serving them immediately.",
        see=["build", "shadow", "gaps"], mutates=True),

    "browser": _t(
        "Drive a named agent-browser session (open, snapshot, click, fill).",
        """Talks to a running agent-browser control socket so a probe (or an
operator) can inspect and act on a web page. Sessions keep cookies and
tabs; refs come from `snapshot`.""",
        "neuralosd browser {open|snapshot|click|fill|type|network|text|"
        "setup} [--session S] [--url URL] [--target REF] [--text TEXT]",
        ["neuralosd browser open --url https://status.internal.example "
         "--session ops",
         "neuralosd browser snapshot --session ops",
         "neuralosd browser click --target e12 --session ops",
         "neuralosd browser fill --target e7 --text 'acme' --session ops"],
        exits="0 action sent; 1 browser/session unavailable",
        safety="`click`/`fill` act on a live web page.",
        see=["doctor"], mutates=True),

    "build": _t(
        "Natural language in, a VERIFIED capability out.",
        """The authoring loop: inspect the data, propose a probe, write it, run
it, and only keep it if it answers correctly. `--durable` runs the build
under pi-durable so it survives a crash; `--resume` continues an interrupted
build. `--provider` selects the coding agent backend.""",
        "neuralosd build --instance-dir DIR [--durable] [--resume] [options] "
        "REQUEST",
        ["neuralosd build --instance-dir ./global-sales "
         "'shipping cost per unit by region'",
         "neuralosd build --instance-dir ./global-sales --durable "
         "'return rate by product line'",
         "neuralosd build --instance-dir ./global-sales --provider superagent "
         "--timeout 1800 'cohort retention by month'"],
        exits="0 verified probe added; 1 proposal failed verification",
        safety="Adds probes to the instance (menu version changes).",
        see=["pi", "golden", "gaps"], mutates=True),

    "pi": _t(
        "Drive the pi coding agent (operator mode and durable setup).",
        """Runs a pi session against the instance for operator work (inspect the
banks, patch a probe, run tests). Durable mode manages a long-running build:
`--status` reports it, `--steer` sends guidance, `--stop` ends it.""",
        "neuralosd pi --instance-dir DIR [--durable --status|--steer|--stop] "
        "[PROMPT]",
        ["neuralosd pi --instance-dir ./global-sales 'inspect the banks layout'",
         "neuralosd pi --instance-dir ./global-sales --durable --status",
         "neuralosd pi --instance-dir ./global-sales --steer 'use polars'",
         "neuralosd pi --instance-dir ./global-sales --stop"],
        exits="0 ok; 1 pi/node/durable package unavailable",
        safety="Operator mode can edit the instance; review changes.",
        see=["build", "doctor"], mutates=True),

    "temporal": _t(
        "Durable execution via Temporal (setup, worker, activities, schedule).",
        """Checks or uses the Temporal CLI, server and Python SDK. `--worker`
runs a durable worker for an instance; `--run-activity` executes one named
activity; `--schedule-create` registers a cron schedule.""",
        "neuralosd temporal {--setup|--worker|--run-activity|"
        "--schedule-create} [options]",
        ["neuralosd temporal --setup",
         "neuralosd temporal --worker --instance-dir ./global-sales",
         "neuralosd temporal --run-activity loop_activity "
         "--instance-dir ./global-sales",
         "neuralosd temporal --schedule-create --instance-dir ./global-sales "
         "--cron '0 * * * *'"],
        exits="0 ok; 1 Temporal components missing or the run failed",
        see=["doctor", "build"], mutates=True),

    "gaps": _t(
        "Mine reason-classified gap clusters from the ask ledger.",
        """Every refusal is classified before it becomes a proposal: missing
read capability, missing write capability, trigger collision, argument
grammar, or empty data. Paraphrases cluster with a deterministic character-
trigram signal; clusters rank by reason severity and recency, and carry stable
proposal IDs, first/last seen, trend, the audit hash and the menu version.
`--redact mask|hash` removes questions from shareable output;
`--export-fingerprints` emits pattern hashes only for mesh gossip;
`--ingest-fingerprints` merges peers without leaking their questions.""",
        "neuralosd gaps AUDIT.jsonl [--menu MENU] [--since T] [options]",
        ["neuralosd gaps ./global-sales/ask_audit.jsonl "
         "--menu ./global-sales/needle_menu.json",
         "neuralosd gaps ./global-sales/ask_audit.jsonl --since 7d --redact mask",
         "neuralosd gaps ./global-sales/ask_audit.jsonl "
         "--export-fingerprints ./fps.json --min-fingerprint-count 3",
         "neuralosd gaps ./global-sales/ask_audit.jsonl "
         "--ingest-fingerprints ./peers.json"],
        exits="0 report printed; 1 unreadable ledger",
        see=["extend", "synonyms", "build", "slo"]),

    "extend": _t(
        "Mine gaps, apply approved proposals, and verify closure.",
        """The review-gated loop around `gaps`. With no flags it mines into
`gap_proposals.json`; nothing is changed. `--apply FILE` applies approved
trigger proposals (derived metrics only; code probes get an edit suggestion)
and, with `--build`, asks pi to build approved read capabilities. Write
proposals never build without `--allow-write`, and the built probe must carry
a complete nsp/1 write declaration. `--verify FILE` replays the original
questions through the router and reports closed/open/manual; `--promote-golden`
records verified routing receipts (no invented oracle value).""",
        "neuralosd extend --instance-dir DIR [--apply FILE] [options]",
        ["neuralosd extend --instance-dir ./global-sales",
         "neuralosd extend --instance-dir ./global-sales "
         "--apply gap_proposals.json",
         "neuralosd extend --instance-dir ./global-sales "
         "--apply gap_proposals.json --build --promote-golden",
         "neuralosd extend --instance-dir ./global-sales "
         "--verify gap_proposals.json"],
        exits="0 reports/applied; 1 invalid file or failed apply",
        safety="`--apply` mutates triggers/banks; `--build` runs a real pi "
               "turn; write probes need explicit --allow-write.",
        see=["gaps", "synonyms", "build", "golden"], mutates=True),

    "autopilot": _t(
        "Autonomously turn refused audit questions into probes and answers.",
        """The autonomous worker behind `ask --auto-extend` and `serve
--auto-extend`. It scans ask_audit.jsonl for refused questions, builds the
missing read capability through pi, reloads the instance in place, re-asks the
original question, and records the answer in autopilot_results.jsonl. State
is persisted in autopilot_state.json so a watch loop never repeats a question.
Read capabilities only by default; `--auto-write` allows write probes (which
still return a confirmation plan). Per-question cooldown, hourly build budget
and a per-instance lock bound the loop.""",
        "neuralosd autopilot --instance-dir DIR [--once|--interval N] [options]",
        ["neuralosd autopilot --instance-dir ./global-sales --once",
         "neuralosd autopilot --instance-dir ./global-sales --interval 60",
         "neuralosd autopilot --instance-dir ./global-sales --once "
         "--auto-max-per-hour 3"],
        exits="0 pass complete / stopped; 1 invalid instance",
        safety="Runs a real pi build per unanswered question; read probes "
               "only unless --auto-write.",
        see=["ask", "serve", "gaps", "extend"], mutates=True),

    "synonyms": _t(
        "Propose (and apply) trigger synonyms from refusal history.",
        """Reads the ask ledger, finds phrasings that were refused although a
probe could answer them, and proposes trigger additions with the score
evidence that names the owner. Review the proposal file; `--apply` extends
derived metrics only — a code probe gets an exact edit suggestion, never a
silent rewrite.""",
        "neuralosd synonyms --instance-dir DIR [--apply proposals.json]",
        ["neuralosd synonyms --instance-dir ./global-sales",
         "neuralosd synonyms --instance-dir ./global-sales "
         "--apply proposals.json"],
        exits="0 proposals/report; 1 apply failed validation",
        safety="`--apply` mutates the menu.",
        see=["gaps", "lint"], mutates=True),

    "transfer": _t(
        "Propose a schema-sibling's probes for a new source.",
        """Compares two sources' profiles, matches tables/columns by structural
similarity, and emits a transfer proposal at the requested minimum
similarity. The proposal still has to pass `golden`/`truth` before earning
its way into service.""",
        "neuralosd transfer --from SRC --to SRC [--min-sim 0.6] [--out FILE]",
        ["neuralosd transfer --from ./sales_2024.csv --to ./sales_2025.csv "
         "--min-sim 0.6 --out transfer.json"],
        exits="0 proposal written; 1 source could not be profiled",
        see=["diff", "init"], mutates=False),

    "shadow": _t(
        "Canary new probes without serving them.",
        """Shadow probes run alongside the menu, are evaluated against truth
oracles or repeated observations, and only `--promote` when agreement and
run count clear the thresholds. This is how new capabilities earn trust
without risking answers.""",
        "neuralosd shadow --instance-dir DIR [--evaluate] [--promote]",
        ["neuralosd shadow --instance-dir ./global-sales",
         "neuralosd shadow --instance-dir ./global-sales --evaluate",
         "neuralosd shadow --instance-dir ./global-sales --promote "
         "--min-agreement 0.98 --min-runs 20"],
        exits="0 report/ok; 1 promotion refused (agreement too low)",
        safety="`--promote` changes the serving menu.",
        see=["reason", "build"], mutates=True),

    "feedback": _t(
        "Turn a rejected answer into a golden/trap candidate.",
        """Captures the operator's judgment on one ask. `--verdict bad` means
the question was legitimate but the answer was wrong: it records a golden
CANDIDATE with the optional `--correction` attached. `--verdict invalid`
means the question is out of scope: it records a trap candidate, promoted
only when the refusal is proven. `--apply` reviews and promotes the
accumulated candidates into the banks.""",
        "neuralosd feedback --instance-dir DIR (--question Q... --verdict "
        "bad|invalid [--correction TEXT] | --apply)",
        ["neuralosd feedback --instance-dir ./global-sales "
         "--question 'net margin' --verdict invalid",
         "neuralosd feedback --instance-dir ./global-sales "
         "--question 'units by region' --verdict bad "
         "--correction 'revenue by region' --by ada",
         "neuralosd feedback --instance-dir ./global-sales --apply"],
        exits="0 candidate recorded/promoted; 1 invalid reference",
        safety="Writes bank candidates; `--apply` promotes them.",
        see=["golden", "calibrate"], mutates=True),

    "mothball": _t(
        "Demote probes nobody queries (kept, reinstatable).",
        """Finds probes with no successful asks in the age window and demotes
them out of the serving menu, recording why. Demoted probes stay in the
menu file and return with `--reinstate`; nothing is deleted.""",
        "neuralosd mothball --instance-dir DIR [--age-days N] [--apply] "
        "[--reinstate ID]",
        ["neuralosd mothball --instance-dir ./global-sales --age-days 90",
         "neuralosd mothball --instance-dir ./global-sales --age-days 90 "
         "--apply",
         "neuralosd mothball --instance-dir ./global-sales --reinstate probe_id"],
        exits="0 report/ok; 1 unknown probe",
        safety="`--apply` changes the serving menu; `--reinstate` restores one.",
        see=["lint", "golden"], mutates=True),

    "drift": _t(
        "Re-audit an instance against a changed source schema.",
        """Profiles the new source, diffs it against the menu's recorded
schema, and reports probes whose columns/tables changed underneath them.
Broken probes are named before they answer with stale assumptions.""",
        "neuralosd drift --instance-dir DIR --source NEW_SOURCE",
        ["neuralosd drift --instance-dir ./global-sales "
         "--source ./sales_2025.xlsx"],
        exits="0 report; 1 source unreadable",
        see=["diff", "init"], mutates=False),

    "snapshot": _t(
        "Pin a hashed snapshot of every probe observation.",
        """Runs the instance's probes and records their results (and hashes)
under a label, so a later `ask --as-of` can answer from that frozen state
and `diff` can show what changed.""",
        "neuralosd snapshot --instance-dir DIR --label LABEL",
        ["neuralosd snapshot --instance-dir ./global-sales "
         "--label pre-migration-2026-12"],
        exits="0 pinned; 1 probe run failed",
        safety="Writes a snapshot under the instance directory.",
        see=["ask", "diff"], mutates=True),

    "golden": _t(
        "Run (or extend) the golden question bank (routing + value oracles).",
        """The regression test: every golden case must map to its expected
probe, or refuse when expected, and a case with an `oracle` receipt must
also return the expected value (typed shapes count/number/text/date/set).
Only a non-empty string `error` value is a failure envelope; a result field
named `error` with null/empty/zero/data value is ordinary data and passes.
`neuralosd init` writes source-derived oracle cases with receipts (who, when,
source, method, dataset sha256) for independently readable sources. Exit 1
on any mismatch makes it a CI gate. Adding a case requires `--record` with
`--question ... --expect-probe ...`; without `--record` those flags are
ignored and the existing bank is re-run. `--suite` tags a recorded case
(regression/capability/security/stability) so `eval --suite` can separate
capability growth from regression protection. Each case runs under the
probe timeout contract (ProbeMeta.timeout_s, else the router/instance
default). `--case-timeout S` overrides the per-case timeout; `--max-seconds S`
caps the whole replay. A timed-out case prints a clear TIMEOUT line, the
replay continues to later cases, and the command exits 1.""",
        "neuralosd golden --dir DIR [--record --question Q --expect-probe P | "
        "--expect-refusal] [--suite SUITE] [--max-seconds S] "
        "[--case-timeout S] [options]",
        ["neuralosd golden --dir ./global-sales",
         "neuralosd golden --dir ./global-sales --case-timeout 10",
         "neuralosd golden --dir ./global-sales --max-seconds 300",
         "neuralosd golden --dir ./global-sales --record "
         "--question 'total revenue' --expect-probe revenue_by_region",
         "neuralosd golden --dir ./global-sales --record "
         "--question 'forecast 2030' --expect-refusal --value null"],
        exits="0 all cases pass; 1 any case fails",
        safety="Adding a case mutates golden.json.",
        see=["truth", "invariants", "calibrate"], mutates=True),

    "truth": _t(
        "Run the truth oracle (database instances).",
        """Computes expected values independently of the probes and compares
them with what the probes return — the strongest verification the runtime
offers. `--audit FILE` sends the self-test audit rows to FILE instead of
the default self-test ledger.""",
        "neuralosd truth --dir DIR [--audit FILE]",
        ["neuralosd truth --dir ./global-sales",
         "neuralosd truth --dir ./global-sales "
         "--audit ./global-sales/ask_audit.selftest.jsonl"],
        exits="0 all oracles agree; 1 any mismatch",
        see=["golden", "invariants"]),

    "invariants": _t(
        "Run the instance's property checks.",
        """Executes `invariants.py` (row-count sums, monotonicity, referential
integrity — whatever the instance declares) and fails if a property is
violated. Cheap, deterministic, and safe to run in CI.""",
        "neuralosd invariants --dir DIR",
        ["neuralosd invariants --dir ./global-sales"],
        exits="0 all hold; 1 any violation",
        see=["truth", "golden"]),

    "shapes": _t(
        "Record/check each probe's result-shape fingerprint.",
        """Observes the ANSWER each probe actually returns and freezes its
structure in `shapes.json` — types and keys, never values, never row counts.
`--record` re-observes and saves; without it, compares every probe's live
answer against the freeze and exits 1 on drift. The fingerprint is the CLIENT
view — a dict result is one row in a list tagged `_tool`, exactly what the
router returns. A REMOVED key or a CHANGED
type is drift (the probe broke its promise to clients); an ADDED key is a
note, never a failure. `confirm=True` probes are skipped, never run
unconfirmed; a caged argument its own first trigger cannot supply is skipped
and reported — pass `--question name=question` for it. Probes run under the
per-probe timeout contract (`ProbeMeta.timeout_s`, router default 60s,
`NEURALOSD_PROBE_TIMEOUT_S`); `--case-timeout S` overrides it. A timed-out
probe is reported with status `timeout` and exits 1. The same fingerprint
becomes the per-instance OpenAPI `results` schema.""",
        "neuralosd shapes DIR [--record] [--question NAME=QUESTION ...] "
        "[--case-timeout S] [--json]",
        ["neuralosd shapes ./global-sales --record",
         "neuralosd shapes ./global-sales",
         "neuralosd shapes ./global-sales --record "
         "--question 'revenue_by_period=revenue for q3 2026'"],
        exits="0 no drift (or recorded); 1 any drift or unreadable freeze",
        safety="Executes every read-only probe once. Nothing is cached or "
               "audited; fingerprints contain no values.",
        see=["golden", "openapi", "doctor"], json_="JSON report"),

    "eval": _t(
        "Evaluate a build: self-routing, traps, optional cold probe runs.",
        """Answers three questions about an instance, whatever built it: does
every probe win its OWN first trigger, do the traps still refuse, and (with
--execute) what does a cold run of each probe return? Routing uses the
gate's dry_run, so the default mode executes NOTHING — it works on a fresh
scaffold and on an instance whose source is unreachable. --execute runs each
routable read-only probe once under the answer caps and measures rows, bytes,
latency, empty/error and drift against the frozen shapes; confirm=True probes
are skipped and a time budget bounds the battery. --seed-golden appends the
routings the run PROVED to golden.json as expect_probe cases — never a value.
--paraphrase routes three phrasings of every probe's first trigger and requires
the same winner, which catches a trigger that only works verbatim.
--save writes build_eval.json; --compare exits 1 when a previously routable
probe stops routing, an executed probe errors, a result shape drifts, or a
trap is answered. `--check-source` compares the source digest recorded in
`instance.json` at build time with the source on disk now (including any
`extra_sources` digests) and exits 1 when a source changed or is missing
(re-run `init` or re-verify after source changes). A probe that
returns all-validation-failed or <95% validation coverage counts as an
execution error (fail closed). Only a non-empty string `error` value is a
failure envelope; `error: null`, `""`, `0` or data lists/dicts are ordinary
result data. Shape drift is compared in the CLIENT
envelope that `neuralosd shapes` froze — a dict result is the one-row list
the router returns — so the two commands cannot disagree.

Eval spine: every report carries deterministic code-grader receipts
(route/refusal/oracle/health/shape), write-trajectory validation
(plan→apply→undo journal rows) and an advisory judge is never used for the
gate. `--suite` filters by case tag: regression (default probes + untagged
bank items), capability (golden/trap items tagged capability), security
(runs the deterministic prompt-injection/trust red-team battery), stability
or all. `--stability K` asks each routing question K times and reports
pass^k (all attempts passed) and pass@k (any passed), exposing unstable
model fallbacks. A trajectory violation, failed security check or stability
failure makes the report fail. Executed probes run under the per-probe timeout
contract (ProbeMeta.timeout_s, else the router/instance default, else 60s);
`--case-timeout S` overrides it and `--max-seconds S` caps the whole
--execute battery, marking probes left after the cap as timeout. A timed-out
probe sets execute="timeout", increments summary.timeouts and fails the
report.""",
        "neuralosd eval DIR [--execute] [--budget SECONDS] "
        "[--max-seconds S] [--case-timeout S] "
        "[--question NAME=QUESTION ...] [--paraphrase] [--seed-golden] "
        "[--suite SUITE] [--stability K] "
        "[--save] [--compare] [--check-source] [--json]",
        ["neuralosd eval ./global-sales",
         "neuralosd eval ./global-sales --execute --budget 120",
         "neuralosd eval ./global-sales --execute --case-timeout 15",
         "neuralosd eval ./global-sales --execute --max-seconds 60",
         "neuralosd eval ./global-sales --paraphrase",
         "neuralosd eval ./global-sales --suite security --json",
         "neuralosd eval ./global-sales --stability 3",
         "neuralosd eval ./global-sales --seed-golden --save",
         "neuralosd eval ./global-sales --execute --compare --check-source",
         "neuralosd eval ./global-sales --compare --json"],
        exits="0 the build passes; 1 a dead or refused probe, an "
              "unextractable required argument, an executed-probe error, "
              "shape drift, an answered trap, a failed security/stability/"
              "trajectory check, a --compare regression, or --check-source "
              "found the source changed",
        safety="--execute runs read-only probes once (confirm=True skipped); "
               "nothing is cached or audited. --seed-golden writes routing "
               "cases only, never a value.",
        see=["golden", "shapes", "redteam", "online", "doctor", "gaps"],
        json_="full per-probe report"),

    "redteam": _t(
        "Run the deterministic prompt-injection and runtime-trust red-team.",
        """Runs a fixed battery of adversarial runtime checks with no model
and no live data: destructive/injected action questions must refuse, a
write or confirm probe cannot execute on ask or a bad token, policy hooks
cannot be bypassed, secrets are masked in responses AND the audit ledger,
argument cages reject injected values, and a failed declared write outcome
verification is journaled and queued. Every case returns a receipt; exit 1
on any failure makes it a CI security gate.""",
        "neuralosd redteam DIR [--json]",
        ["neuralosd redteam ./global-sales",
         "neuralosd redteam ./global-sales --json"],
        exits="0 all red-team cases passed; 1 at least one failed",
        safety="Uses synthetic in-memory menus; never runs instance probes or "
               "live actions.",
        see=["eval", "writes", "security"], json_="per-case receipts"),

    "online": _t(
        "Analyze production audit traces and derive regression candidates.",
        """Reads the instance's audit ledger plus write journal, classifies
every production trace into an error-analysis taxonomy (answers,
refusal reasons, execution/validation errors, writes, outcome-verification
failures), reports findings and proposes regression candidates. `--apply-cases`
promotes ONLY routing-proven golden/trap candidates after re-proving them
with dry_run (never gaps or review items); `--export` writes sanitised JSONL
or OTLP JSON spans (no raw questions, args or results) for an optional
external collector such as Opik. Exit 1 when error-level findings remain.""",
        "neuralosd online DIR [--audit-file FILE] [--apply-cases] "
        "[--export FILE] [--export-format jsonl|otlp] [--json]",
        ["neuralosd online ./global-sales",
         "neuralosd online ./global-sales --json",
         "neuralosd online ./global-sales --export ./traces.jsonl",
         "neuralosd online ./global-sales --apply-cases --json"],
        exits="0 analysis healthy; 1 execution/verification error findings "
              "or corrupt journal",
        safety="Reads logs only unless --apply-cases appends routing-proven "
               "cases; --export writes sanitised rows without raw questions.",
        see=["eval", "redteam", "gaps", "audit"], mutates=False,
        json_="taxonomy, findings, candidates, export summary"),

    "calibrate": _t(
        "Learn per-probe confidence gates from the golden and trap banks.",
        """Fits the refusal floor/margin from what golden cases must answer and
traps must refuse, writes `router.json`, and reloads it. `--traps` names the
trap bank; `--allow-no-traps` permits a one-sided fit (less safe).""",
        "neuralosd calibrate [--golden GOLDEN.json] [--traps TRAPS.json] "
        "[--allow-no-traps]",
        ["neuralosd calibrate --golden ./global-sales/golden.json "
         "--traps ./global-sales/traps.json",
         "neuralosd calibrate --golden ./global-sales/golden.json "
         "--allow-no-traps"],
        exits="0 fitted; 1 banks inconsistent or no traps without the flag",
        safety="Rewrites router.json (changes the refusal boundary).",
        see=["golden", "slo"], mutates=True),

    "lint": _t(
        "Trigger-collision linter and naive-timestamp source check.",
        """Finds probes whose triggers overlap so closely that routing is
ambiguous, ranks the collisions, and reports the pairs a synonym or trigger
edit should separate. `--top` limits the list. When the target is an
instance directory (or a probe file) a source-aware check also reports
naive timestamp formatting (a naive timestamp string literal, or a
`.strftime`/f-string datetime format without `%z`/`%Z`) with the shared
`naive_timestamp` code, the relative file path and line; findings exit 1 so
DB-helper values are normalized with `normalize_timestamps(value, tz=...)`
before they reach a client.""",
        "neuralosd lint MENU.json [--top N]",
        ["neuralosd lint ./global-sales/needle_menu.json --top 10",
         "neuralosd lint ./global-sales"],
        exits="0 clean; 1 unreadable menu, hard collision, or naive timestamp "
              "finding",
        see=["synonyms", "golden", "shapes"]),

    "openapi": _t(
        "Generate OpenAPI 3.1 + an MCP manifest from a probe menu.",
        """Emits the probe-level contract (typed request bodies, responses) for
client generation and writes an MCP manifest. `--agent NAME` is the agent
name recorded inside that manifest; the file itself is always written as
`mcp_manifest.json` beside the menu. The live server's own document is at
`/openapi.json`; this command works offline from the menu file.""",
        "neuralosd openapi MENU.json [--agent NAME]",
        ["neuralosd openapi ./global-sales/needle_menu.json",
         "neuralosd openapi ./global-sales/needle_menu.json "
         "--agent global-sales"],
        exits="0 written; 1 invalid menu",
        see=["serve"], mutates=False),

    "spec": _t(
        "Validate or export the portable probe format (nsp/1).",
        """A probe declaration is a contract: a name, routing triggers,
argument cages and governance fields. `validate` checks a menu or instance
against nsp/1 and exits 1 on errors; `--strict` treats warnings as errors for
CI. `export` emits the canonical instance document (with per-probe and
instance digests) from a menu or a probes.py instance; `schema` prints the
machine-readable JSON Schema. A directory with needle_menu.json is validated
without importing its bridge, so a broken data driver cannot look like a
broken declaration.""",
        "neuralosd spec <validate|export|schema> PATH [options]",
        ["neuralosd spec validate ./global-sales",
         "neuralosd spec validate ./global-sales --strict --json",
         "neuralosd spec export ./global-sales --out probe_spec.json",
         "neuralosd spec schema --out probe.schema.json"],
        exits="0 valid/exported; 1 errors (or warnings under --strict)",
        see=["openapi", "lint", "golden"], json_="validation report (--json)",
        mutates=False),

    "diff": _t(
        "Profile and diff two sources (schema evolution).",
        """Compares old and new profiles: tables/columns added, removed or
retyped, with the probes affected by each change. The report is what a
migration review needs before `drift` and `golden` re-run.""",
        "neuralosd diff OLD NEW [--menu MENU]",
        ["neuralosd diff ./old.csv ./new.csv "
         "--menu ./global-sales/needle_menu.json"],
        exits="0 report; 1 source unreadable",
        see=["drift", "transfer"]),

    "slo": _t(
        "Refusal-rate SLO for one instance.",
        """Quantifies the menu-gap signal over a window: asks, refusals, refusal
rate, and whether it breaches the configured maximum. Exits 1 on a breach
so a scheduler or CI job fails loudly; with too few asks it says so instead
of pretending the rate is meaningful.""",
        "neuralosd slo --instance-dir DIR [--window-hours N] "
        "[--max-refusal-rate R] [--min-asks N]",
        ["neuralosd slo --instance-dir ./global-sales --window-hours 168 "
         "--max-refusal-rate 0.15"],
        exits="0 within SLO (or insufficient data); 1 breach",
        see=["gaps", "fleet"]),

    "fleet": _t(
        "Multi-instance health dashboard.",
        """Runs the same health/refusal check across a list of instance
directories and prints one table, failing if any instance is unhealthy.
Use it as the host-level uptime check.""",
        "neuralosd fleet DIR [DIR ...] [--max-refusal-rate R]",
        ["neuralosd fleet ~/neuralos-instances/finance "
         "~/neuralos-instances/sales ~/neuralos-instances/syslog "
         "--max-refusal-rate 0.2"],
        exits="0 all healthy; 1 any instance unhealthy",
        see=["slo", "doctor"]),

    "badge": _t(
        "Golden-bank health badge and a GitHub Actions snippet.",
        """Runs the golden bank and emits a shields-style JSON badge (optionally
a workflow file) that reports the bank as passing or failing — the README
badge that cannot lie because it is generated from a real run.""",
        "neuralosd badge --instance-dir DIR [--out FILE] "
        "[--actions-out FILE]",
        ["neuralosd badge --instance-dir ./global-sales",
         "neuralosd badge --instance-dir ./global-sales "
         "--actions-out .github/workflows/golden-badge.yml"],
        exits="0 badge written; 1 bank failed or output unwritable",
        safety="`--actions-out` writes a workflow file.",
        see=["golden"], mutates=True),

    "doctor": _t(
        "Health-check every integration this host needs.",
        """Checks the engines (pi, pi-durable), agent-browser, Temporal CLI and
SDK, gateway credentials, data libraries, the sandbox backends, and the
instance banks when `--instance-dir` is given. JSON or human output; exits
non-zero when anything fails.""",
        "neuralosd doctor [--instance-dir DIR] [--json]",
        ["neuralosd doctor",
         "neuralosd doctor --instance-dir ./global-sales --json"],
        exits="0 all checks pass; 1 any check fails",
        see=["audit", "backends"]),

    "nah": _t(
        "Optional nahGuard hooks and subprocess-boundary guard.",
        """Integrates the optional local `nah` guard (https://nahguard.ai) at
three places: Pi/autopilot builds, coding-agent runtimes that drive
neuralosd, and shell/subprocess-heavy features (process plugins, deploy
backends, browser/log connectors, sandbox adapters). `status` reports
enablement, the nah binary/version, the fail policy and whether Pi's nah
extension is installed. `setup RUNTIME` installs nah's hook for a runtime
(default `pi`; also claude, codex, opencode, openclaw, hermes, grok,
antigravity). `test COMMAND` dry-runs one shell command through
`nah test --json` and never executes it.

The guard is OFF by default: set `NEURALOSD_NAH=1` to evaluate neuralosd's
own subprocess boundaries; `NEURALOSD_NAH_FAIL_CLOSED=1` blocks when nah is
missing, times out or returns malformed output (default is fail-open).
`NEURALOSD_NAH_BIN` overrides the binary. With the guard on and Pi's hook
installed, Pi builds load that extension instead of `--no-extensions`.""",
        "neuralosd nah {status|setup RUNTIME|test COMMAND} [options]",
        ["neuralosd nah status",
         "neuralosd nah status --json",
         "neuralosd nah setup pi",
         "neuralosd nah setup claude --fail-closed",
         "neuralosd nah test \"git push --force\""],
        exits="0 ok/status/delegated; 1 nah blocked or setup failed; "
              "2 nah unavailable or malformed decision",
        safety="`setup` writes the runtime's nah hook; `test` is a dry run; "
               "boundary checks run only when NEURALOSD_NAH=1.",
        see=["pi", "build", "deploy", "plugin", "doctor"], mutates=True),

    "embed": _t(
        "Put the brainbox inside another app — engine paths, ABI, local bundle.",
        """Two subcommands. `embed info` shows where the on-device engine
lives on this machine (libneedle3, needle3.cact weights, needle.h), the
matching CI bundle on the releases page, the weights sha256, and the
five-call C ABI — with honest NOT FOUND for anything missing. `embed
bundle --out DIR` assembles a local embed bundle (library + weights +
header + SHA256SUMS) that a host build can link directly; release
bundles additionally carry runnable host examples in C, Python, Go,
Rust and Deno. The engine only SELECTS a tool: the host executes it.""",
        "neuralosd embed info [--json] | neuralosd embed bundle [--out DIR] [--json]",
        ["neuralosd embed info",
         "neuralosd embed info --json",
         "neuralosd embed bundle --out ./vendor/neuralosd-embed",
         "neuralosd embed bundle --out ./embed --json"],
        exits="0 paths resolved / bundle written; 1 info: parts missing "
              "(details in --json), bundle: engine parts unavailable",
        safety="The engine cannot execute anything — it only selects a tool "
               "and fills arguments; your app executes it. Verify "
               "SHA256SUMS before load and pin the weights hash.",
        see=["sdk", "serve", "docs"]),

    "audit": _t(
        "Classify an instance's imports: bundled, host-only, missing.",
        """Walks every probe's imports and says where each library comes from:
bundled in the binary, available only on the host (sidecar or full Python),
or missing everywhere (the probe will fail at ask time). Run it in CI
before shipping an instance.""",
        "neuralosd audit --instance-dir DIR | --root DIR [--json]",
        ["neuralosd audit --instance-dir ./global-sales",
         "neuralosd audit --root ~/instances --json"],
        exits="0 report; 1 an import is missing everywhere",
        see=["sidecar", "doctor"]),

    "actuate": _t(
        "Named, journaled, reversible action (never free-form shell).",
        """Records a plan for a named action against a target, requires a
reviewer and reason, and only `--apply` performs it. `--undo --undo-plan`
reverses an applied plan from the journal. The action catalogue is fixed;
nothing here executes arbitrary commands.""",
        "neuralosd actuate --instance-dir DIR --action NAME --target T "
        "--operator WHO --reason R [--apply --plan P] "
        "[--undo --undo-plan P]",
        ["neuralosd actuate --instance-dir ./security --action block_ip "
         "--target 10.0.0.42 --operator ada --reason 'incident 4711'",
         "neuralosd actuate --instance-dir ./security --action block_ip "
         "--target 10.0.0.42 --operator ada --reason 'incident 4711' "
         "--apply --plan PLAN-8f3",
         "neuralosd actuate --instance-dir ./security --undo "
         "--undo-plan PLAN-8f3"],
        exits="0 planned/applied/undone; 1 refused or plan invalid",
        safety="`--apply` performs the side effect; undo needs the plan id.",
        see=["serve", "writes"], mutates=True),

    "writes": _t(
        "Inspect write plans and undo one applied target.",
        """A write probe never executes on `ask`: it mints a deterministic plan
and returns a pending confirmation. `--list` shows every plan with its last
state (planned, applied, undone); `--show` prints one; `--exceptions` lists
the refused transitions (freeze, daily cap, policy) that were queued rather
than retried. `--undo` reverses one APPLIED target through the probe's own
declared undo. Asking again for an applied plan is refused as a duplicate,
and a corrupt journal is a named error rather than a traceback. A write
declaring `require_ticket` needs a ticket/change/incident argument or a
CHG/INC/REQ/TKT/RITM/PRJ/CR reference in the question
(`write_ticket_required`); a probe that raises or returns an error is
journaled as an error transition and refused as `write_failed`, never marked
applied. A probe declaring `verify=` runs an independent outcome check after
apply and undo; the result is journaled as a `verify` row, failures are
queued as exceptions, and `--show`/API responses expose the receipt.
Nothing here is a generic write: the probes are the capability.""",
        "neuralosd writes --instance-dir DIR [--list | --show PLAN_ID | "
        "--undo PLAN_ID [--reason R] | --exceptions]",
        ["neuralosd writes --instance-dir ./provisioning --list",
         "neuralosd writes --instance-dir ./provisioning --show plan-8f3a1c02d4e5",
         "neuralosd writes --instance-dir ./provisioning --undo "
         "plan-8f3a1c02d4e5 --reason 'wrong role requested'",
         "neuralosd writes --instance-dir ./provisioning --exceptions"],
        exits="0 listed/shown/undone; 1 plan missing, illegal transition or "
              "no declared undo",
        safety="`--undo` reverses a specific target; the journal records it.",
        see=["actuate", "ask", "serve"], mutates=True),

    "plan": _t(
        "Show what a write question would change (never confirms).",
        """Routes a write question, mints the plan and prints its risk class,
amount, read-only checks and masked before/after diff. It never confirms and
never fires the write; the plan is IDENTICAL to the one `ask` mints, so the diff
a human reviews is the diff `confirm` applies.""",
        "neuralosd plan --instance-dir DIR QUESTION",
        ["neuralosd plan --instance-dir ./provisioning "
         "'provision jane@acme.com for crm as editor'"],
        exits="0 planned (or not a write probe); 1 refused",
        see=["writes", "confirm", "ask"]),

    "confirm": _t(
        "Approve a pending token on a running server.",
        """The token lives in the SERVER's memory, so this command posts to a
running `neuralosd serve`; it cannot confirm from a local store. `--url`
defaults to the loopback server, and `--api-key` is the server's key.""",
        "neuralosd confirm --token TOKEN [--url URL] [--api-key KEY]",
        ["neuralosd confirm --token 8e45a342adda41ea "
         "--url http://127.0.0.1:8080 --api-key \"$KEY\""],
        exits="0 applied; 1 refused or unreachable",
        see=["plan", "serve", "writes"]),

    "metrics": _t(
        "Prometheus metrics, local or remote.",
        """Renders this process's counters and histograms (asks by mode,
refusals by reason, write plans by state, write exceptions, ask latency) in
Prometheus text format, or fetches the same document from a running server.""",
        "neuralosd metrics [--url URL] [--api-key KEY]",
        ["neuralosd metrics",
         "neuralosd metrics --url http://127.0.0.1:8080 --api-key \"$KEY\""],
        exits="0 rendered/fetched; 1 unreachable",
        see=["slo", "fleet", "doctor"]),

    "backup": _t(
        "Verifiable tarball of one instance.",
        """Writes the instance's code, banks, menu and state into a tarball with
a manifest of SHA-256 digests. `--verify` checks an archive instead of creating
one; nothing is extracted here.""",
        "neuralosd backup --instance-dir DIR --out ARCHIVE | "
        "--instance-dir DIR --verify ARCHIVE",
        ["neuralosd backup --instance-dir ./fin --out fin-2026-12-14.tar.gz",
         "neuralosd backup --instance-dir ./fin "
         "--verify fin-2026-12-14.tar.gz"],
        exits="0 written/verified; 1 unreadable or mismatched",
        see=["restore", "migrate"]),

    "restore": _t(
        "Verify and restore an instance tarball.",
        """Verifies every file against its manifest digest BEFORE writing, then
restores into an empty directory. A non-empty target is refused unless --force.""",
        "neuralosd restore --file ARCHIVE --instance-dir DIR [--force]",
        ["neuralosd restore --file fin-2026-12-14.tar.gz "
         "--instance-dir ./fin-restored"],
        exits="0 restored; 1 unverified, unsafe target or unreadable",
        safety="Writes files; --force overwrites a non-empty directory.",
        see=["backup", "migrate"], mutates=True),

    "migrate": _t(
        "Run the schema steps an instance needs.",
        """Reads state.json's schema version and runs the steps an older
instance needs; a NEWER schema is refused by name instead of guessed around.
A fresh instance is stamped with the current version.""",
        "neuralosd migrate --instance-dir DIR",
        ["neuralosd migrate --instance-dir ./fin"],
        exits="0 migrated; 1 schema newer or unreadable",
        safety="Rewrites state.json's schema version.",
        see=["backup", "restore"], mutates=True),

    "flow": _t(
        "Run a bounded, declared multi-step flow.",
        """Executes a JSON flow of asks, plans and writes: every step is a
named capability, a write is applied only when the caller's `approve(plan_id)`
returns true, and the flow stops at the first failure unless on_failure says
continue. Steps are capped by max_steps.""",
        "neuralosd flow --instance-dir DIR --file FLOW.json",
        ["neuralosd flow --instance-dir ./fin --file ap_invoice.json"],
        exits="0 every step passed; 1 a step failed or the flow is invalid",
        see=["ask", "plan", "writes"]),

    "cdc": _t(
        "One SQL change-data-capture poll.",
        """Queries rows above a stored watermark in a SQLite table, prints them,
and advances the watermark only after they are handed back. The table/column
come from the flow definition, never from a question; values are bound.""",
        "neuralosd cdc --instance-dir DIR --db sqlite:///x.db "
        "--table T --watermark COLUMN [--once]",
        ["neuralosd cdc --instance-dir ./fin --db sqlite:///fin.db "
         "--table invoices --watermark updated_at"],
        exits="0 polled; 1 invalid source, table or query",
        see=["watch", "flow"]),

    "watch": _t(
        "Stream sources into a bounded buffer and alert on rules.",
        """Tails a source (syslog, HTTP, journald, wevtutil), keeps a bounded
in-memory window, evaluates declarative rules, and can post matches to a
webhook. `--once` drains the current data and exits, which is what cron
wants.""",
        "neuralosd watch --instance-dir DIR --source SRC "
        "[--rules R.json] [--webhook URL] [--once]",
        ["neuralosd watch --instance-dir ./syslog "
         "--source syslog:/var/log/auth.log",
         "neuralosd watch --instance-dir ./syslog --rules rules.json "
         "--webhook https://ops.example/hook --once"],
        exits="0 normal stop; 1 source/rule error",
        safety="Runs until stopped (unless `--once`); posts to the webhook.",
        see=["ask", "temporal"], mutates=False),

    "roles": _t(
        "Manage acl.json roles (probe allowlist + row filter).",
        """Adds, lists, shows or removes roles that constrain what an
`ask --role` caller may run: a comma-separated probe allowlist and an
optional row filter written `column=in:value1,value2`. Roles are enforced
before execution, not after.""",
        "neuralosd roles --instance-dir DIR --op list|show|set|remove "
        "[--role R] [--allow A,B] [--row-filter 'COL=in:V1,V2']",
        ["neuralosd roles --instance-dir ./fin --op list",
         "neuralosd roles --instance-dir ./fin --op set --role analyst "
         "--allow revenue_by_region,margin_by_quarter",
         "neuralosd roles --instance-dir ./fin --op set --role analyst "
         "--row-filter 'region=in:EMEA'",
         "neuralosd roles --instance-dir ./fin --op remove --role intern"],
        exits="0 ok; 1 invalid role/filter",
        safety="`set`/`remove` rewrite acl.json.",
        see=["ask"], mutates=True),

    "scrub": _t(
        "Sanitize cache and audit records already on disk.",
        """Rewrites (or with `--purge-cache`, deletes) cached answers and audit
rows that may contain PII, preserving the audit chain where possible. Use
it after a data-export incident, not as routine maintenance.""",
        "neuralosd scrub --instance-dir DIR [--dry-run] [--purge-cache]",
        ["neuralosd scrub --instance-dir ./syslog",
         "neuralosd scrub --instance-dir ./syslog --purge-cache"],
        exits="0 rewritten; 1 unreadable ledger",
        safety="Irreversibly rewrites/deletes on-disk records.",
        see=["ask"], mutates=True),

    "docs": _t(
        "Read the bundled documentation (works offline).",
        """Prints one of the shipped long-form documents (usage, architecture,
cookbook, reference, spec, gaps, autopilot, instances) from inside the
install — no internet, no repository, which is what an air-gapped operator
needs.""",
        "neuralosd docs [TOPIC]",
        ["neuralosd docs", "neuralosd docs usage",
         "neuralosd docs architecture"],
        exits="0 printed; 1 unknown topic",
        see=["help"]),

    "version": _t(
        "Print the installed version and install shape.",
        """Prints the semantic version. `--json` adds how this copy was installed
(`pip` or `frozen`), which is what `update` uses to choose a strategy.""",
        "neuralosd version [--json]",
        ["neuralosd version", "neuralosd version --json",
         "neuralosd --version"],
        exits="0 always",
        see=["update"]),

    "update": _t(
        "Check for, or apply, a newer release (verified).",
        """`--check` reports current and latest and changes nothing; without it
the command asks (or takes `--yes`)
and applies. pip/uv/pipx installs upgrade through the running
interpreter's package manager; standalone binaries download the platform
asset, verify the release's sha256 digest, keep a `.bak` and swap
atomically. Editable checkouts are refused. No silent background updater:
nothing runs unless this command does.""",
        "neuralosd update [--check] [--yes] [--force] [--channel stable|pre] "
        "[--json]",
        ["neuralosd update --check",
         "neuralosd update --check --json",
         "neuralosd update --yes",
         "neuralosd update --channel pre"],
        exits="0 up to date / updated / declined; 1 network, digest or "
              "package-manager failure",
        safety="Applies an update when confirmed; keeps the previous binary "
               "or package manager transaction.",
        see=["version"]),

    "compliance": _t(
        "Generate a compliance evidence pack for one instance.",
        """Summarizes the locally verifiable controls: plugin manifest/lock/
signature verification, SBOM summary, hash-chain verification for both the
ask and API audit ledgers, archived audit rows, legal-hold marker, refusal
statistics and tenant/role attribution coverage. JSON with --json; exits 1
when a chain or plugin check fails.""",
        "neuralosd compliance --instance-dir DIR [--json]",
        ["neuralosd compliance --instance-dir ./sales",
         "neuralosd compliance --instance-dir ./sales --json"],
        exits="0 evidence clean; 1 audit/plugin findings",
        see=["plugin.verify", "plugin.sbom", "audit", "slo"]),
    "validate": _t(
        "Validate a question or explicit probe call without executing anything.",
        """Runs the deterministic decision half of `ask` (or strict probe
argument validation) and returns whether the call is valid, which arguments
are missing, whether approval would be required, and actionable refusal hints
(`retryable`, `next_actions`, `missing_args`). Nothing executes, nothing is
audited or cached. Exit 0 means valid; exit 2 means invalid/refused with a
machine-readable explanation.""",
        "neuralosd validate --instance-dir DIR [--probe NAME --args JSON] "
        "[--role R] [QUESTION]",
        ["neuralosd validate --instance-dir ./sales "
         "'total revenue by region'",
         "neuralosd validate --instance-dir ./sales --probe sales_by_region "
         "--args '{\"region\": \"west\"}'"],
        exits="0 valid; 2 invalid or refused (JSON explanation); 1 operational",
        see=["ask", "agent", "missions"], mutates=False),

    "agent": _t(
        "Plan, run, observe, approve and resume durable agent loops.",
        """Drives the durable SQLite-backed agent-loop engine: create and
validate goal -> steps plans, inspect risks/missing inputs/estimates,
approve plans that require approval (write/confirm steps), start capability-
scoped runs, stream timeline events, long-poll until terminal, cancel or
resume runs, list and decide approval tokens, and explain any run/plan/
approval/refusal id. Read-only is the default; write plans need approval and
an explicit `write` capability token. Subcommands: `plan`, `plans`, `run`,
`status`, `events`, `wait`, `cancel`, `resume`, `approvals`, `decide`,
`tools`, `explain`; each accepts `--instance-dir` and `--role`.""",
        "neuralosd agent SUBCOMMAND --instance-dir DIR [options]",
        ["neuralosd agent plan --instance-dir ./sales --goal "
         "'total revenue by region'",
         "neuralosd agent run --instance-dir ./sales --plan-id lp_abc --wait",
         "neuralosd agent status --instance-dir ./sales --run-id run_abc",
         "neuralosd agent approvals --instance-dir ./sales --status pending",
         "neuralosd agent decide --instance-dir ./sales --token ap_abc "
         "--approve --wait"],
        exits="0 success (or plan valid); 1 loop/operational error; "
              "2 invalid plan",
        safety="Runs with explicit capabilities; write/confirm steps still "
               "pause for approval. `decide --approve` applies the action.",
        see=["validate", "missions", "ask", "serve"], mutates=True),

    "missions": _t(
        "Run agent-loop mission evals and report loop metrics.",
        """Executes multi-step mission scenarios against the durable agent
loop and prints pass/fail checks plus metrics: loop length, tool-call count,
tool-choice accuracy (from golden expected probes), refusal recovery,
duplicate-call prevention, approvals, write apply/undo outcomes, cancellation
and resume. Scenarios cover read/tool-choice, refusal recovery, duplicate
guard, and optional write plan -> approve -> apply -> undo; supply a JSON
scenario file with `--scenario` for custom missions (including deterministic
cancellation/resume with slow probes). `--include-write` opts into mutation
missions; it is off by default. Exit 0 means every executed mission passed.""",
        "neuralosd missions --instance-dir DIR [--scenario FILE] "
        "[--include-write] [--role R]",
        ["neuralosd missions --instance-dir ./sales",
         "neuralosd missions --instance-dir ./sales --include-write",
         "neuralosd missions --instance-dir ./sales "
         "--scenario ./missions.json"],
        exits="0 all executed missions passed; 1 a mission failed",
        safety="`--include-write` exercises the instance's write journal and "
               "undo path on synthetic or test data only.",
        see=["agent", "validate", "eval"], mutates=False),

    "help": _t(
        "Show this catalogue, one command's help, or machine-readable JSON.",
        """`neuralosd help` lists every command with a one-line purpose.
`neuralosd help ask` prints the same detailed page as `ask --help`.
`neuralosd help --json` emits the whole catalogue — descriptions, usage,
examples, exit codes, flags and defaults — so an orchestrating agent can
discover the CLI without parsing prose.""",
        "neuralosd help [COMMAND] [--json]",
        ["neuralosd help",
         "neuralosd help ask",
         "neuralosd help --json"],
        exits="0 printed; 2 unknown command",
        see=["docs", "version"]),
}


MESH = {
    "serve": _t(
        "Serve this instance on the mesh (Synapse).",
        "Registers this instance and listens for mesh asks, heartbeating its "
        "skills so peers can discover it. `--publish` advertises the "
        "instance's probes as skills immediately.",
        "neuralosd mesh serve --instance-dir DIR [--publish] "
        "[--heartbeat SECONDS]",
        ["neuralosd mesh serve --instance-dir ./global-sales --publish "
         "--heartbeat 30"],
        exits="0 stopped; 1 gateway unreachable",
        safety="Opens a network listener through the gateway.",
        see=["mesh.register", "mesh.discover"], mutates=False),
    "discover": _t(
        "Discover peers that could answer a question or skill.",
        "Asks the gateway for peers whose advertised skills/capabilities "
        "match the text. `--preflight` also asks each peer whether it would "
        "answer (no probe runs).",
        "neuralosd mesh discover [--skill TEXT] [--instance-name NAME] "
        "[--preflight] [--json]",
        ["neuralosd mesh discover --skill 'revenue' --preflight",
         "neuralosd mesh discover --skill 'revenue' --json"],
        exits="0 list printed; 1 gateway unreachable",
        see=["mesh.delegate", "mesh.ask"]),
    "agents": _t(
        "Print the peer directory (phonebook).",
        "Lists known peers, their addresses, skills, trust state and last "
        "heartbeat. `--capabilities` filters by advertised capability.",
        "neuralosd mesh agents [--capabilities TEXT]",
        ["neuralosd mesh agents"],
        exits="0 printed; 1 gateway unreachable",
        see=["mesh.discover"]),
    "ask": _t(
        "Ask through the local router, optionally delegating to the mesh.",
        "Runs the question locally first; `--delegate` lets the mesh answer "
        "when the local menu refuses, and `--preflight` only reports who "
        "would answer without running a probe.",
        "neuralosd mesh ask --instance-dir DIR [--delegate] [--preflight] "
        "[--max-hops N] [--deadline-ms MS] QUESTION",
        ["neuralosd mesh ask --instance-dir ./global-sales --delegate "
         "--preflight 'q3 margin split'"],
        exits="0 answered; 2 refused; 1 mesh/gateway error",
        see=["ask", "mesh.delegate"]),
    "delegate": _t(
        "Delegate a question to a mesh peer.",
        "Chooses a peer and forwards the question within hop, visited-set and "
        "deadline limits, returning the peer's envelope.",
        "neuralosd mesh delegate QUESTION... [--max-hops N] "
        "[--deadline-ms MS] [--trust known|any]",
        ["neuralosd mesh delegate 'q3 margin split by product line' "
         "--max-hops 2 --deadline-ms 60000"],
        exits="0 answered; 2 refused by the peer; 1 no route/timeout",
        see=["mesh.discover", "mesh.ask"]),
    "send": _t(
        "Send a message to a peer.",
        "Posts a text message to a named peer's mailbox over the gateway.",
        "neuralosd mesh send --target PEER TEXT... [--timeout-ms N]",
        ["neuralosd mesh send --target finance-edge "
         "'total revenue by region'"],
        exits="0 delivered; 1 gateway/peer error",
        see=["mesh.mailbox"]),
    "task-create": _t(
        "Create a task on a peer.",
        "Creates a named task for a peer carrying a question/payload; the "
        "gateway mints a task id (or use --task-id for an idempotent retry).",
        "neuralosd mesh task-create --target PEER QUESTION... [--task-id ID]",
        ["neuralosd mesh task-create --target reporting-edge "
         "'build the nightly report'"],
        exits="0 task created; 1 gateway error",
        see=["mesh.task-status"]),
    "task-status": _t(
        "Check a mesh task's status.",
        "Reads the task state from the gateway; `--refresh` asks the peer "
        "again instead of using the cached view.",
        "neuralosd mesh task-status TASK_ID [--refresh]",
        ["neuralosd mesh task-status T-91 --refresh"],
        exits="0 status printed; 1 unknown task",
        see=["mesh.task-create"]),
    "task-cancel": _t(
        "Cancel a mesh task.",
        "Requests cancellation of an in-flight task on its peer.",
        "neuralosd mesh task-cancel TASK_ID",
        ["neuralosd mesh task-cancel T-91"],
        exits="0 cancelled; 1 unknown/terminal task",
        safety="Stops work on the peer.",
        see=["mesh.task-status"], mutates=True),
    "task-retry": _t(
        "Retry a failed mesh task.",
        "Re-queues a failed task with its original payload.",
        "neuralosd mesh task-retry TASK_ID",
        ["neuralosd mesh task-retry T-91"],
        exits="0 re-queued; 1 task not retryable",
        see=["mesh.task-status"], mutates=True),
    "mailbox": _t(
        "Read a peer's mailbox.",
        "Reads mailbox messages for a peer, filtered by skill (default "
        "status). It does not send: use `mesh send` for that.",
        "neuralosd mesh mailbox --target PEER [--skill NAME]",
        ["neuralosd mesh mailbox --target finance-edge",
         "neuralosd mesh mailbox --target finance-edge --skill report"],
        exits="0 ok; 1 gateway error",
        see=["mesh.send"]),
    "trust": _t(
        "List the gateway's peer trust state.",
        "Prints the trust records the gateway holds for known peers "
        "(identities and pinned fingerprints). It reads; it does not "
        "change the local trust store.",
        "neuralosd mesh trust",
        ["neuralosd mesh trust"],
        exits="0 printed; 1 gateway unreachable",
        see=["mesh.verify"]),
    "setup": _t(
        "Configure mesh credentials and check reachability.",
        "Stores the gateway credential (argument or the configured env file) "
        "where the client expects it, then verifies the gateway answers.",
        "neuralosd mesh setup [--token VALUE] [--token-path PATH]",
        ["neuralosd mesh setup --token-path "
         "$HOME/.config/reactorpro/gateway.env"],
        exits="0 ready; 1 unreachable/unauthorised",
        safety="Writes the gateway credential file.",
        see=["mesh.health"], mutates=True),
    "gossip-push": _t(
        "Publish this instance's gap fingerprints to peers.",
        "Exports refusal fingerprints (hashes, not questions) from a "
        "pre-exported file or the audit log, and sends them to the peers "
        "you name.",
        "neuralosd mesh gossip-push --peers A,B "
        "(--fingerprints FILE | --audit FILE)",
        ["neuralosd mesh gossip-push --peers finance-edge "
         "--audit ./global-sales/ask_audit.jsonl"],
        exits="0 sent; 2 no fingerprints source; 1 gateway error",
        see=["gaps"], mutates=True),
    "gossip-pull": _t(
        "Collect peers' gap fingerprints.",
        "Reads the gossip inbox directory the gateway writes and merges "
        "peer fingerprints into the local set.",
        "neuralosd mesh gossip-pull --inbox DIR",
        ["neuralosd mesh gossip-pull --inbox ./gossip_inbox"],
        exits="0 merged; 1 unreadable inbox",
        see=["mesh.gossip-push", "mesh.gaps"], mutates=True),
    "preflight": _t(
        "Would the gate answer this question? (no probe runs)",
        "Runs routing only and reports the chosen probe and score, or the "
        "refusal reason — side-effect free.",
        "neuralosd mesh preflight --instance-dir DIR QUESTION...",
        ["neuralosd mesh preflight 'what is our revenue' "
         "--instance-dir ./global-sales"],
        exits="0 would answer; 2 would refuse",
        see=["ask"]),
    "gaps": _t(
        "Cluster local + gossiped fingerprints into proposals.",
        "Combines this instance's gaps with peers' fingerprints and emits "
        "clustered authoring proposals.",
        "neuralosd mesh gaps --instance-dir DIR [--min-count N] [--json]",
        ["neuralosd mesh gaps --instance-dir ./global-sales"],
        exits="0 report; 1 unreadable ledger",
        see=["gaps", "mesh.gossip-pull"]),
    "verify": _t(
        "Verify a signed mesh envelope.",
        "Checks an envelope file's signature and menu/gate versions against "
        "the supplied key or the pinned peer identity.",
        "neuralosd mesh verify --file ENVELOPE.json [--key KEY]",
        ["neuralosd mesh verify --file envelope.json"],
        exits="0 valid; 1 invalid/unknown signer",
        see=["mesh.trust"]),
    "health": _t(
        "Check the Synapse gateway.",
        "Reports gateway reachability, auth and the local peer registration.",
        "neuralosd mesh health", ["neuralosd mesh health"],
        exits="0 healthy; 1 unreachable/unauthorised",
        see=["mesh.setup"]),
    "register": _t(
        "Register this instance on the mesh.",
        "Publishes the instance's identity and capabilities to the gateway; "
        "`--publish` advertises probes as skills immediately.",
        "neuralosd mesh register --instance-dir DIR [--publish] [--json]",
        ["neuralosd mesh register --instance-dir ./global-sales --publish "
         "--json"],
        exits="0 registered; 1 gateway error",
        see=["mesh.serve"], mutates=True),
}


PLASMA = {
    "catalog": _t(
        "List Plasma commands with their safety class.",
        "Reads `plasma help --json` and prints every command path, its group "
        "and safety (read-only / plan-gated / mutating). `--read-only` and "
        "`--plan-gated` filter; `--group` limits to one Plasma group.",
        "neuralosd plasma catalog [--read-only|--plan-gated] [--group G] "
        "[--json]",
        ["neuralosd plasma catalog --read-only",
         "neuralosd plasma catalog --plan-gated --json"],
        exits="0 printed; 1 Plasma missing or catalog invalid",
        see=["plasma.init"]),
    "init": _t(
        "Scaffold a neuralosd instance from the Plasma catalog.",
        "Saves the catalog and writes a probes.py that exposes every "
        "generatable read-only Plasma command as a typed probe, with the "
        "state root and event store baked in. The instance loads without "
        "Plasma running; only probe execution calls the binary.",
        "neuralosd plasma init --out DIR [--root PATH] [--events PATH] "
        "[--group G] [--include 'command path']",
        ["neuralosd plasma init --out ./plasma-estate --root .plasma",
         "neuralosd plasma init --out ./plasma-ro --group health --group "
         "trust"],
        exits="0 written; 1 Plasma missing or catalog invalid",
        safety="Writes an instance directory (never touches Plasma state).",
        see=["plasma.probes", "ask"], mutates=True),
    "probes": _t(
        "List the probes the catalog would generate.",
        "Shows probe names, triggers and typed arguments without writing an "
        "instance. Useful before `init` and for auditing routing coverage.",
        "neuralosd plasma probes [--group G] [--include PATH] [--json]",
        ["neuralosd plasma probes",
         "neuralosd plasma probes --json"],
        exits="0 printed; 1 Plasma missing",
        see=["plasma.init"]),
    "call": _t(
        "Run one READ-ONLY Plasma command.",
        "Executes exactly one catalog command (argv list, no shell) with "
        "typed `--param key=value` options and prints its JSON. Mutating and "
        "plan-gated commands are refused: use plan/apply.",
        "neuralosd plasma call COMMAND... [--param k=v] [--root P] "
        "[--events P]",
        ["neuralosd plasma call health",
         "neuralosd plasma call control audit tail --param limit=20"],
        exits="0 ok; 1 command failed; 2 not read-only",
        see=["plasma.plan"]),
    "plan": _t(
        "Dry-run one plan-gated command and record the plan.",
        "Validates the command and parameters against the catalog, runs "
        "Plasma's own dry-run, and records a local plan id plus the Plasma "
        "plan/approval id when it returns one. Nothing is executed.",
        "neuralosd plasma plan COMMAND... [--param k=v] [--root P]",
        ["neuralosd plasma plan 'enforce run'",
         "neuralosd plasma plan 'prevent rollback' --param id=12"],
        exits="0 planned; 1 not plan-gated or Plasma failed",
        safety="Dry-run only; `apply` performs the action.",
        see=["plasma.apply"]),
    "apply": _t(
        "Execute a recorded Plasma plan.",
        "Runs the recorded command with `--apply` (and `--plan <id>` when "
        "Plasma returned one). A plan applies once; a second attempt is "
        "refused. The command must still exist and still be plan-gated.",
        "neuralosd plasma apply PLAN_ID [--root P]",
        ["neuralosd plasma apply plp_0123456789ab"],
        exits="0 applied; 1 unknown/already-applied/failed",
        safety="Performs Plasma's plan-gated action on the host.",
        see=["plasma.plan"], mutates=True),
    "pending": _t(
        "List containment decisions awaiting approval.",
        "Shortcut for `plasma call enforce pending`.",
        "neuralosd plasma pending [--root P] [--json]",
        ["neuralosd plasma pending"],
        exits="0 ok; 1 Plasma failed",
        see=["plasma.call"]),
    "health": _t(
        "Plasma health verdict.",
        "Shortcut for `plasma call health`: a deterministic verdict over the "
        "local Plasma stack with blind-spot accounting.",
        "neuralosd plasma health [--root P] [--json]",
        ["neuralosd plasma health"],
        exits="0 ok; 1 Plasma failed",
        see=["plasma.call"]),
}


PLUGIN = {
    "list": _t(
        "List enabled and installed plugins.",
        "Shows the plugins enabled for an instance (`plugins.json`) and the "
        "entry points installed in this Python environment.",
        "neuralosd plugin list [--instance-dir DIR] [--json]",
        ["neuralosd plugin list",
         "neuralosd plugin list --instance-dir ./sales --json"],
        exits="0 printed",
        see=["plugin.inspect"]),
    "inspect": _t(
        "Show a plugin manifest.",
        "Validates and prints the manifest of a plugin directory or "
        "`neuralosd-plugin.json` file.",
        "neuralosd plugin inspect PATH",
        ["neuralosd plugin inspect ./acme"],
        exits="0 printed; 1 invalid manifest",
        see=["plugin.test"]),
    "enable": _t(
        "Enable a plugin for one instance.",
        "Adds or updates the plugin in the instance's `plugins.json`, with "
        "its path and config. A broken enabled plugin fails loudly.",
        "neuralosd plugin enable NAME --instance-dir DIR --path PLUGIN_DIR",
        ["neuralosd plugin enable acme --instance-dir ./sales --path ./acme"],
        exits="0 enabled; 1 invalid plugin",
        safety="Writes the instance plugins.json.",
        see=["plugin.disable"], mutates=True),
    "disable": _t(
        "Disable a plugin for one instance.",
        "Marks the plugin disabled in `plugins.json` (the ledger of what was "
        "enabled is preserved).",
        "neuralosd plugin disable NAME --instance-dir DIR",
        ["neuralosd plugin disable acme --instance-dir ./sales"],
        exits="0 disabled; 1 unknown plugin",
        safety="Writes the instance plugins.json.",
        see=["plugin.enable"], mutates=True),
    "test": _t(
        "Load and validate a plugin.",
        """Validates the manifest, imports the plugin, runs its registration,
reports every capability it registered and fails on a declared kind with no
registration or an unknown middleware stage. Alias of the conformance
checks with human-readable output.""",
        "neuralosd plugin test PLUGIN_DIR",
        ["neuralosd plugin test ./acme"],
        exits="0 valid; 1 invalid/broken",
        see=["plugin.inspect", "plugin.conformance"]),
    "new": _t(
        "Scaffold a new plugin.",
        """Creates a v2 manifest and a working `plugin.py` for any supported
plugin kind: probes, model_provider, source, backend, audit_sink,
policy_hook, transformer, validator, retriever, auth_provider,
secret_provider, cache_store, state_store, notifier, approval_channel,
exporter, tenant_resolver, widget, adapter, policy_engine or
sandbox_runtime.""",
        "neuralosd plugin new NAME [--kind KIND] [--out DIR]",
        ["neuralosd plugin new acme --kind probes --out ./acme",
         "neuralosd plugin new local-llm --kind model_provider --out ./local-llm",
         "neuralosd plugin new redactor --kind transformer --out ./redactor"],
        exits="0 created; 1 write failure",
        safety="Writes files in --out.",
        see=["plugin.test", "plugin.conformance"], mutates=True),
    "sources": _t(
        "List registered data sources.",
        "Lists source plugins enabled for an instance.",
        "neuralosd plugin sources [--instance-dir DIR]",
        ["neuralosd plugin sources --instance-dir ./sales"],
        exits="0 printed",
        see=["init"]),
    "providers": _t(
        "List model providers.",
        "Lists the built-in routing providers: deterministic, ollama and "
        "OpenAI-compatible.",
        "neuralosd plugin providers",
        ["neuralosd plugin providers"],
        exits="0 printed",
        see=["ask"]),
    "doctor": _t(
        "Check the plugins enabled for an instance.",
        "Loads every enabled plugin and reports probes, providers and "
        "backends, failing on a broken plugin.",
        "neuralosd plugin doctor --instance-dir DIR",
        ["neuralosd plugin doctor --instance-dir ./sales"],
        exits="0 healthy; 1 a plugin failed to load",
        see=["doctor"]),
    "lock": _t(
        "Pin plugin versions and digests (lockfile v2).",
        """Writes `plugins.lock` (schema `neuralosd.plugins.lock/2`) with each
enabled plugin's version, sha256 tree digest, plugin API, kinds, runtime,
sandbox, permissions, dependencies, manifest digest and per-file hashes; the
loader refuses a locked version/integrity mismatch.""",
        "neuralosd plugin lock --instance-dir DIR",
        ["neuralosd plugin lock --instance-dir ./sales"],
        exits="0 locked; 1 invalid plugin",
        safety="Writes plugins.lock.",
        see=["plugin.list", "plugin.verify", "plugin.sbom"], mutates=True),
    "install": _t(
        "Install a plugin into the local plugin directory.",
        "Copies a plugin directory to ~/.neuralosd/plugins/NAME, verifies the "
        "manifest integrity when present, and prints the enable command.",
        "neuralosd plugin install PLUGIN_DIR",
        ["neuralosd plugin install ./acme"],
        exits="0 installed; 1 invalid/integrity mismatch",
        safety="Writes to ~/.neuralosd/plugins.",
        see=["plugin.enable"], mutates=True),
    "conformance": _t(
        "Run plugin API v2 conformance checks on a plugin directory.",
        """Loads the plugin, verifies every declared kind registered a
capability, checks middleware stages and probe namespacing, and prints the
capability inventory (or JSON with --json). Exit 1 on any conformance error.""",
        "neuralosd plugin conformance PLUGIN_DIR [--json]",
        ["neuralosd plugin conformance ./acme",
         "neuralosd plugin conformance ./acme --json"],
        exits="0 conformant; 1 violated",
        see=["plugin.test", "plugin.inspect"]),
    "sbom": _t(
        "Emit a CycloneDX-style plugin SBOM for an instance.",
        """Produces a JSON SBOM listing every configured plugin, its version,
tree digest, per-file SHA-256 inventory, kinds, runtime, sandbox,
permissions, signature status, lock status and dependency edges — suitable
for supply-chain review and evidence packs.""",
        "neuralosd plugin sbom --instance-dir DIR [--json]",
        ["neuralosd plugin sbom --instance-dir ./sales"],
        exits="0 printed",
        see=["plugin.lock", "plugin.verify"]),
    "verify": _t(
        "Verify plugin manifests, lock, signatures, config and dependencies.",
        """Checks every configured plugin against its manifest, plugins.lock
(version + tree integrity), signature, config schema validation and
dependency graph. Prints per-plugin findings or JSON with --json; exits 1
when any check fails.""",
        "neuralosd plugin verify --instance-dir DIR [--json]",
        ["neuralosd plugin verify --instance-dir ./sales",
         "neuralosd plugin verify --instance-dir ./sales --json"],
        exits="0 all verified; 1 findings",
        see=["plugin.lock", "plugin.sbom", "plugin.doctor"]),
    "reload": _t(
        "Validate and reload plugins for an instance.",
        """Reloads the instance plugin bundle from plugins.json (including
config layering and config_schema validation) and reports how many plugins
loaded. In a running serve process use POST /v1/instances/{instance}/reload
or the plugin reload API route instead.""",
        "neuralosd plugin reload --instance-dir DIR",
        ["neuralosd plugin reload --instance-dir ./sales"],
        exits="0 loaded; 1 plugin error",
        see=["plugin.doctor", "plugin.verify"]),
    "quarantine": _t(
        "Quarantine a plugin (kill switch).",
        """Marks the plugin quarantined in plugins.json so the loader skips it
on the next load/reload without deleting its configuration.""",
        "neuralosd plugin quarantine NAME --instance-dir DIR",
        ["neuralosd plugin quarantine acme --instance-dir ./sales"],
        exits="0 quarantined; 1 unknown plugin",
        safety="Writes plugins.json.",
        see=["plugin.unquarantine"], mutates=True),
    "unquarantine": _t(
        "Lift a plugin quarantine.",
        """Removes the quarantine flag from a plugin in plugins.json so it is
eligible to load again on the next load/reload (an enabled flag still
applies).""",
        "neuralosd plugin unquarantine NAME --instance-dir DIR",
        ["neuralosd plugin unquarantine acme --instance-dir ./sales"],
        exits="0 unquarantined; 1 unknown plugin",
        safety="Writes plugins.json.",
        see=["plugin.quarantine"], mutates=True),
}


DOORS = {
    "list": _t(
        "List deployed doors.", "Shows every recorded door: name, backend, "
        "host port, target port and liveness.",
        "neuralosd door list [--json]", ["neuralosd door list --json"],
        exits="0 always", see=["deploy"]),
    "stop": _t(
        "Stop a door's sandbox and forget it.",
        "Terminates the sandbox behind the named door and removes its record.",
        "neuralosd door stop NAME", ["neuralosd door stop sales-prod"],
        exits="0 stopped; 1 unknown door",
        safety="Stops the running sandbox.", see=["deploy"], mutates=True),
    "proxy": _t(
        "Add a host relay for a sandbox without a native forward.",
        "Runs a host-side TCP relay from a host port to the sandbox port; "
        "needed for Microsandbox, whose forwards are create-time only.",
        "neuralosd door proxy --name NAME --port P [--target T] [--host H] "
        "[--backend msb|boxlite]",
        ["neuralosd door proxy --name sales-prod --port 8501 --target 8420 "
         "--host 0.0.0.0"],
        exits="0 relay running; 1 unknown door/port busy",
        safety="Opens a host port.", see=["deploy"], mutates=True),
}


AGENT = {
    "plan": _t(
        "Create, inspect or approve a durable goal -> steps plan.",
        """Normalizes and validates a goal/steps spec into a stored plan with
step dependencies, missing required inputs, risks, approval requirements,
estimated steps/calls and write capabilities. `--approve` approves a plan
that needs approval; `--plan-id` shows an existing stored plan instead.""",
        "neuralosd agent plan --instance-dir DIR [--goal G | --spec FILE] "
        "[--steps JSON] [--approve]",
        ["neuralosd agent plan --instance-dir ./sales --goal "
         "'total revenue by region'",
         "neuralosd agent plan --instance-dir ./sales --plan-id lp_abc"],
        exits="0 valid/created; 2 invalid plan; 1 loop error",
        see=["agent.run", "agent.plans"], mutates=True),
    "plans": _t(
        "List stored agent plans for an instance.",
        "Prints the durable plan store, newest first, including approved and "
        "rejected proposals and their normalized step specs.",
        "neuralosd agent plans --instance-dir DIR",
        ["neuralosd agent plans --instance-dir ./sales"],
        exits="0 listed; 1 operational error",
        see=["agent.plan"]),
    "run": _t(
        "Start a durable, capability-scoped agent-loop run.",
        """Starts a run from an approved plan id or an inline read-only spec.
Write/confirm plans must be approved first and require the explicit `write`
capability (`--capabilities read,write`). `--wait` executes synchronously;
otherwise a run id and scoped run token are returned immediately.
`--idempotency-key` replays an earlier start response instead of creating a
second run.""",
        "neuralosd agent run --instance-dir DIR [--plan-id ID | --goal G] "
        "[--capabilities read,write] [--wait]",
        ["neuralosd agent run --instance-dir ./sales --goal "
         "'total revenue by region' --wait",
         "neuralosd agent run --instance-dir ./sales --plan-id lp_abc "
         "--capabilities read,write"],
        exits="0 started; 1 loop error (plan not approved, capability)",
        see=["agent.status", "agent.wait"], mutates=True),
    "status": _t(
        "Inspect a run timeline, steps, approvals and usage.",
        "Returns the stored run record plus ordered step timeline with "
        "statuses, inputs/outputs (masked), errors, digests, usage counters, "
        "stop reason and associated approval requests.",
        "neuralosd agent status --instance-dir DIR --run-id RUN",
        ["neuralosd agent status --instance-dir ./sales --run-id run_abc"],
        exits="0 found; 1 unknown run",
        see=["agent.events", "agent.explain"], mutates=False),
    "events": _t(
        "List a run's lifecycle events in order.",
        "Returns run_created, run_started, approval_requested, step_finished, "
        "run_resumed, run_done/failed/cancelled events with sequence numbers; "
        "`--after N` returns only newer events for incremental polling.",
        "neuralosd agent events --instance-dir DIR --run-id RUN [--after N]",
        ["neuralosd agent events --instance-dir ./sales --run-id run_abc"],
        exits="0 listed; 1 unknown run",
        see=["agent.status", "agent.wait"], mutates=False),
    "wait": _t(
        "Long-poll a run until it reaches a terminal state or timeout.",
        "Blocks up to `--timeout-ms` (max 60000) and returns the latest run "
        "timeline as soon as it is done, failed or cancelled, or at timeout.",
        "neuralosd agent wait --instance-dir DIR --run-id RUN "
        "[--timeout-ms MS]",
        ["neuralosd agent wait --instance-dir ./sales --run-id run_abc "
         "--timeout-ms 5000"],
        exits="0 returned run state; 1 unknown run",
        see=["agent.status", "agent.events"], mutates=False),
    "cancel": _t(
        "Request cooperative cancellation of a run.",
        "Sets the durable cancellation flag; queued or waiting-approval runs "
        "cancel immediately, running runs stop at the next step boundary. "
        "Requires the run token (`--run-token`).",
        "neuralosd agent cancel --instance-dir DIR --run-id RUN "
        "--run-token TOKEN",
        ["neuralosd agent cancel --instance-dir ./sales --run-id run_abc "
         "--run-token rt_abc"],
        exits="0 cancelled/returned state; 1 unknown run/bad token",
        see=["agent.resume"], mutates=True),
    "resume": _t(
        "Resume a cancelled or failed run from its checkpoint.",
        "Re-queues the run using the durable checkpoint; completed steps are "
        "skipped and failed steps can be retried. Requires the run token; "
        "pending approvals must be decided first. `--wait` executes inline.",
        "neuralosd agent resume --instance-dir DIR --run-id RUN "
        "[--run-token TOKEN] [--wait]",
        ["neuralosd agent resume --instance-dir ./sales --run-id run_abc "
         "--run-token rt_abc --wait"],
        exits="0 resumed; 1 conflict/unknown run/bad token",
        see=["agent.cancel", "agent.status"], mutates=True),
    "approvals": _t(
        "List persisted approval requests and their statuses.",
        "Returns approval tokens and masked payloads (probe, args, diff, "
        "risk) with pending/approved/rejected/expired state and expiry "
        "timestamps; filter with `--status pending`.",
        "neuralosd agent approvals --instance-dir DIR [--status STATE]",
        ["neuralosd agent approvals --instance-dir ./sales --status pending"],
        exits="0 listed; 1 operational error",
        see=["agent.decide"], mutates=False),
    "decide": _t(
        "Approve or reject a pending approval token.",
        "Approve executes the paused write/confirm step and resumes the run; "
        "reject marks it rejected and fails the run with approval_rejected. "
        "Use `--wait` to block for the resumed run's terminal state.",
        "neuralosd agent decide --instance-dir DIR --token TOKEN "
        "(--approve | --reject) [--wait]",
        ["neuralosd agent decide --instance-dir ./sales --token ap_abc "
         "--approve --wait"],
        safety="`--approve` applies the approved write/probe action.",
        exits="0 decided; 1 unknown/conflicting token",
        see=["agent.approvals", "agent.resume"], mutates=True),
    "tools": _t(
        "Build a task-scoped compact/full tool bundle for an agent.",
        "Returns a filtered subset of the instance menu (or the whole menu) in "
        "compact or full profile with byte and token estimates, so an agent "
        "can load only the tools relevant to one task.",
        "neuralosd agent tools --instance-dir DIR [--names A,B] "
        "[--detail compact|full]",
        ["neuralosd agent tools --instance-dir ./sales --names "
         "count_rows,rows_by_region",
         "neuralosd agent tools --instance-dir ./sales --detail full"],
        exits="0 bundle returned; 1 unknown probe/operational error",
        see=["agent.plan", "validate"], mutates=False),
    "explain": _t(
        "Explain a run, plan, approval or audit id in plain terms.",
        "Searches the durable loop store and audit ledgers and returns the "
        "matching explanation with current status, refusal contract and "
        "suggested next actions.",
        "neuralosd agent explain --instance-dir DIR --id IDENT",
        ["neuralosd agent explain --instance-dir ./sales --id run_abc"],
        exits="0 explained; 1 not found",
        see=["agent.status", "validate"], mutates=False),
}


# ── rendering ────────────────────────────────────────────────────────────

def lookup(topic):
    """The catalogue entry for ``name`` or ``group.name``, or None."""
    if topic in TOPICS:
        return TOPICS[topic]
    if "." in topic:
        group, name = topic.split(".", 1)
        table = {"mesh": MESH, "door": DOORS, "plasma": PLASMA,
                 "plugin": PLUGIN, "agent": AGENT}.get(group)
        if table and name in table:
            return table[name]
    return None


def _footer(entry):
    lines = []
    if entry.get("exits"):
        lines.append("Exit codes: " + entry["exits"])
    if entry.get("safety"):
        lines.append("Safety: " + entry["safety"])
    if entry.get("see"):
        lines.append("See also: " + ", ".join(entry["see"]))
    return "\n".join(lines)


def description(topic):
    entry = lookup(topic)
    if not entry:
        return None
    parts = [entry["description"]]
    if entry.get("usage"):
        parts.append("Usage:\n  " + entry["usage"])
    return "\n\n".join(parts)


def epilog(topic):
    entry = lookup(topic)
    if not entry:
        return None
    lines = ["Examples:"]
    lines += ["  " + ex for ex in entry["examples"]]
    footer = _footer(entry)
    if footer:
        lines += ["", footer]
    return "\n".join(lines)


def main_description():
    return (
        "neuralOSd — deterministic-first agentic runtime.\n\n"
        "Ask questions through a closed probe menu; get a verified answer "
        "or an explicit refusal. Serve instances over HTTP, verify banks, "
        "author new probes, and run sandboxes.\n\n" + CONTRACT)


def main_epilog():
    return """\
Examples:
  neuralosd init --source ./sales.csv --name sales
  neuralosd ask --instance-dir ./sales "total revenue by region"
  neuralosd serve --instance-dir ./sales --port 9998 --api-key "$KEY"
  neuralosd golden --dir ./sales
  neuralosd plasma init --out ./plasma-estate --root .plasma
  neuralosd help ask                 # full help for one command
  neuralosd help --json              # machine-readable catalogue

Every subcommand accepts -h/--help. `neuralosd help <command>` prints one
command's full page; `neuralosd help --json` includes every command's usage,
examples, flags and defaults for orchestrating agents."""


def render_index(stream=None):
    stream = stream or sys.stdout
    print("neuralosd %s — command catalogue\n" % __version__, file=stream)
    print("Use `neuralosd help <command>` or `<command> --help` for details.\n",
          file=stream)
    groups = [
        ("Create & deploy", ["init", "instances", "deploy", "door",
                             "backends", "sidecar"]),
        ("Ask & serve", ["ask", "validate", "serve", "reason", "browser"]),
        ("Agent loops", ["agent", "missions", "flow"]),
        ("Author capabilities", ["build", "pi", "temporal", "gaps", "extend",
                                 "autopilot", "synonyms", "transfer", "shadow",
                                 "feedback", "mothball", "drift", "snapshot"]),
        ("Verify & observe", ["golden", "truth", "invariants", "calibrate",
                              "lint", "spec", "openapi", "diff", "slo",
                              "fleet", "badge", "doctor", "audit",
                              "compliance"]),
        ("Act & watch", ["actuate", "writes", "watch", "roles", "scrub"]),
        ("Plasma (EDR)", ["plasma"]),
        ("Plugins", ["plugin"]),
        ("Mesh (Synapse)", ["mesh"]),
        ("Meta", ["docs", "version", "update", "nah", "help"]),
    ]
    for title, names in groups:
        print(title, file=stream)
        for name in names:
            entry = TOPICS.get(name)
            if entry:
                print("  %-12s %s" % (name, entry["summary"]), file=stream)
        print(file=stream)
    print("Every command: `neuralosd <command> --help`.", file=stream)
    print("Machine-readable: `neuralosd help --json`.", file=stream)


# ── attaching text to parsers ────────────────────────────────────────────

def _attach(parser, topic):
    entry = lookup(topic)
    if not entry:
        return
    parser.description = description(topic)
    parser.epilog = epilog(topic)
    parser.formatter_class = argparse.RawDescriptionHelpFormatter


def _relabel(choices, actions, prefix=""):
    """Replace argparse's one-line subcommand help with our summaries."""
    by_dest = {}
    for action in actions:
        dest = getattr(action, "dest", None)
        if dest:
            by_dest[dest] = action
    for name, parser in choices.items():
        entry = lookup(prefix + name)
        if entry and name in by_dest:
            by_dest[name].help = entry["summary"]
        for action in getattr(parser, "_actions", []):
            if isinstance(action, argparse._SubParsersAction):
                _relabel(action.choices,
                         getattr(action, "_choices_actions", []),
                         "%s%s." % (prefix, name))


def install(subparsers):
    """Attach full text to every built parser, including mesh/door groups."""
    for name, parser in getattr(subparsers, "choices", {}).items():
        _attach(parser, name)
        for action in getattr(parser, "_actions", []):
            if isinstance(action, argparse._SubParsersAction):
                for subname, subparser in action.choices.items():
                    _attach(subparser, "%s.%s" % (name, subname))
    _relabel(getattr(subparsers, "choices", {}),
             getattr(subparsers, "_choices_actions", []))


# ── machine-readable catalogue ───────────────────────────────────────────

def _plain(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return list(value)
    return str(value)


def _flags(parser):
    out = []
    for action in parser._actions:
        if isinstance(action, (argparse._HelpAction,
                               argparse._SubParsersAction)):
            continue
        item = {
            "flags": list(action.option_strings),
            "dest": action.dest,
            "help": action.help,
            "required": bool(getattr(action, "required", False)),
            "default": _plain(action.default),
        }
        if action.choices:
            item["choices"] = [str(c) for c in action.choices]
        if getattr(action, "nargs", None) is not None:
            item["nargs"] = str(action.nargs)
        out.append(item)
    return out


def catalogue(parser=None):
    """The full machine-readable help document."""
    doc = {
        "name": "neuralosd",
        "version": __version__,
        "contract": CONTRACT.strip().splitlines(),
        "commands": {},
        "groups": {},
    }
    if parser is not None:
        subs = next((a for a in parser._actions
                     if isinstance(a, argparse._SubParsersAction)), None)
        choices = getattr(subs, "choices", {})
    else:
        choices = {}
    for name, entry in TOPICS.items():
        item = {k: v for k, v in entry.items() if k not in ("mutates",)}
        item["mutates"] = entry["mutates"]
        p = choices.get(name)
        if p is not None:
            item["flags"] = _flags(p)
        doc["commands"][name] = item
    for group, table in (("mesh", MESH), ("door", DOORS),
                        ("plasma", PLASMA), ("plugin", PLUGIN),
                        ("agent", AGENT)):
        group_doc = {"summary": TOPICS[group]["summary"], "commands": {}}
        gp = choices.get(group)
        subchoices = {}
        if gp is not None:
            sa = next((a for a in gp._actions
                       if isinstance(a, argparse._SubParsersAction)), None)
            subchoices = getattr(sa, "choices", {})
        for name, entry in table.items():
            item = {k: v for k, v in entry.items() if k not in ("mutates",)}
            item["mutates"] = entry["mutates"]
            p = subchoices.get(name)
            if p is not None:
                item["flags"] = _flags(p)
            group_doc["commands"][name] = item
        doc["groups"][group] = group_doc
    return doc


# ── the `neuralosd help` command ─────────────────────────────────────────

def run(a):
    from .cli import build_parser      # lazy: cli imports this module

    ap = build_parser()
    topic = getattr(a, "topic", None)
    as_json = bool(getattr(a, "json", False))

    if as_json:
        doc = catalogue(ap)
        if topic:
            entry = doc["commands"].get(topic)
            if entry is None and "." in topic:
                group, name = topic.split(".", 1)
                entry = doc["groups"].get(group, {}).get(
                    "commands", {}).get(name)
            if entry is None:
                print(f"error: unknown command: {topic}", file=sys.stderr)
                return 2
            doc = {"name": "neuralosd", "version": __version__,
                   "command": topic, "help": entry}
        print(json.dumps(doc, indent=2, sort_keys=True, default=str))
        return 0

    if not topic:
        render_index()
        return 0

    subs = next((act for act in ap._actions
                 if isinstance(act, argparse._SubParsersAction)), None)
    choices = getattr(subs, "choices", {})
    if topic in choices:
        choices[topic].print_help()
        return 0
    if "." in topic:
        group, name = topic.split(".", 1)
        gp = choices.get(group)
        if gp is not None:
            sa = next((act for act in gp._actions
                       if isinstance(act, argparse._SubParsersAction)), None)
            if sa is not None and name in sa.choices:
                sa.choices[name].print_help()
                return 0
    print(f"error: unknown command: {topic}", file=sys.stderr)
    return 2

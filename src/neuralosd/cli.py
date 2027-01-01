"""neuralosd CLI — the `neuralosd` command.

Subcommands:
  init       — scaffold a new instance from a data source
  deploy     — deploy an instance into a sandbox (boxlite or msb)
  ask        — ask a question
  serve      — start the HTTP service
  lint       — trigger collision linter
  golden     — run the golden question bank
  truth      — run the truth oracle (database instances)
  invariants — run property checks
  shapes     — record/check each probe's result-shape fingerprint
  eval       — evaluate a build: routing, traps, optional cold probe runs
  calibrate  — learn per-probe confidence gates
  gaps       — mine gated/fuzzy questions for menu improvements
  openapi    — generate OpenAPI 3.1 + MCP manifest from the menu
  diff       — profile/instance schema-evolution diff
  scrub      — sanitize cache + audit records already on disk
  reason     — escalate to a reasoning model, then extend the menu
  backends   — list available sandbox backends
"""
import argparse
import json
import os
import sys


def _gossip_blob(a):
    """The fingerprint blob to publish: a pre-exported file, or mined fresh
    from the audit log."""
    import os as _os
    if getattr(a, "fingerprints", None) and _os.path.isfile(a.fingerprints):
        with open(a.fingerprints, encoding="utf-8") as fh:
            return json.load(fh)
    if getattr(a, "audit", None) and _os.path.isfile(a.audit):
        from neuralosd.loop import cluster_gaps, export_fingerprints
        gaps = []
        with open(a.audit, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("results") in (None, [], {}):
                    gaps.append({"question": r.get("question")})
        return export_fingerprints(cluster_gaps(gaps))
    print("error: gossip-push needs --fingerprints or --audit",
          file=sys.stderr)
    sys.exit(2)


def _gossip_transport(a):
    from neuralosd.synapse import SynapseHTTP
    return SynapseHTTP(gateway=getattr(a, "gateway", None)
                       or "http://127.0.0.1:3000",
                       timeout=getattr(a, "timeout", 30))


def _harden_streams():
    """Never let a console encoding turn an answer (or a doc page) into a crash.

    Windows consoles default to cp1252 and POSIX C locales to ASCII, so
    `print()` of the shipped documentation raised

        UnicodeEncodeError: 'charmap' codec can't encode characters …

    and `neuralosd docs usage` — the command a new user runs first — exited 1
    with a traceback. Setting errors="replace" keeps every ASCII character
    readable and degrades only the glyphs the console cannot draw; streams that
    are already UTF-8 (macOS, Linux, Windows Terminal) are untouched.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            enc = (getattr(stream, "encoding", None) or "").lower()
            if enc.replace("-", "") in ("utf8", "utf8mb4", "cp65001"):
                continue
            stream.reconfigure(errors="replace")
        except Exception:
            pass


def _add_auto_args(parser):
    """Flags shared by `ask` and `serve` for autonomous extension."""
    parser.add_argument("--auto-extend", action="store_true",
                        help="autonomously build a missing read capability "
                             "when a question is refused, then answer it "
                             "(also NEURALOSD_AUTO_EXTEND=1)")
    parser.add_argument("--auto-write", action="store_true",
                        help="allow autonomous builds of WRITE probes; the "
                             "write still returns a confirmation plan")
    parser.add_argument("--auto-model", default=None,
                        help="pi model for autonomous builds "
                             "($NEURALOSD_AUTO_MODEL)")
    parser.add_argument("--auto-provider", default=None,
                        help="pi provider for autonomous builds "
                             "($NEURALOSD_AUTO_PROVIDER)")
    parser.add_argument("--auto-timeout", type=int, default=900,
                        help="seconds allowed for one autonomous build")
    parser.add_argument("--auto-max-per-hour", type=int, default=6,
                        help="hourly autonomous-build budget (0 = unlimited)")


def build_parser():
    """The full argparse tree. Factored out of main() so tests (and the
    E5-class dest-contract test) can inspect what dests the parser sets
    without executing the dispatch."""
    from . import help as _help
    ap = argparse.ArgumentParser(
        prog="neuralosd",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_help.main_description(),
        epilog=_help.main_epilog())
    from . import __version__
    ap.add_argument("--version", action="version",
                    version=f"%(prog)s {__version__}")
    sub = ap.add_subparsers(dest="command")

    # init
    p_init = sub.add_parser("init", help="Scaffold a new instance from a data source")
    p_init.add_argument("--extra-source", action="append", default=None,
                        help="additional delimited source (repeatable)")
    p_init.add_argument("--on", dest="join_on", default=None,
                        help="join key between main and extra source: "
                             "leftcol=rightcol")
    p_init.add_argument("--since", default=None,
                        help="journal window, e.g. 1h (journal sources)")
    p_init.add_argument("--header", default=None,
                        help="header name carrying the credential (api)")
    p_init.add_argument("--secret-ref", default=None,
                        help="credential REFERENCE: env:VAR | scrt:<store>:<key>"
                             " | op:<vault>/<item>/<field> — never the secret")
    p_init.add_argument("--source", required=True, help="Data source (CSV, DB DSN, JSON, log, API URL, plugin:NAME:SPEC)")
    p_init.add_argument("--plugin-dir", action="append", default=None,
                        help="plugin directory for plugin: sources (repeatable)")
    p_init.add_argument("--name", required=True)
    p_init.add_argument("--out", help="Output dir (default: "
                                      "~/neuralos-instances/<name>)")
    p_init.add_argument("--packages", default="", help="Extra pip packages")
    p_init.add_argument("--no-eval", action="store_true",
                        help="skip the routing build-eval printed after scaffolding")

    # instances (home directory listing + standard check)
    p_inst = sub.add_parser(
        "instances",
        help="List and check instances in ~/neuralos-instances")
    p_inst.add_argument("names", nargs="*", default=None,
                        help="instance names to show (default: all)")
    p_inst.add_argument("--home", default=None,
                        help="instances home directory (default: "
                             "~/neuralos-instances or "
                             "$NEURALOSD_INSTANCES_HOME)")
    p_inst.add_argument("--check", action="store_true",
                        help="exit 1 when an instance is not standard")
    p_inst.add_argument("--fix", action="store_true",
                        help="add missing standard files (manifest, banks, "
                             "README) to existing instances")
    p_inst.add_argument("--json", action="store_true",
                        help="machine-readable report")
    p_inst.add_argument("--health", action="store_true",
                        help="include fleet health/freshness and load each "
                             "instance for its live menu_version/probe count")

    # deploy
    p_deploy = sub.add_parser("deploy", help="Deploy into a sandbox")
    p_deploy.add_argument("--instance-dir", required=True)
    p_deploy.add_argument("--name", required=True)
    p_deploy.add_argument("--backend", default="boxlite",
                          help="boxlite, msb, or a plugin backend")
    p_deploy.add_argument("--plugin-dir", action="append", default=None,
                          help="load a plugin directory (repeatable)")
    p_deploy.add_argument("--port", type=int, default=8877)
    p_deploy.add_argument("--packages", default="pydantic")
    p_deploy.add_argument("--bind", default="127.0.0.1",
                          help="host bind address for the forwarded door")
    p_deploy.add_argument("--force", action="store_true",
                          help="remove and redeploy an existing sandbox")
    p_deploy.add_argument("--index-url", default=None,
                          help="extra pip index for the in-sandbox install")
    p_deploy.add_argument("--from-template", default=None,
                          help="fork the sandbox from a baked template "
                               "(msb: snapshot file; boxlite: box name) "
                               "instead of create+pip-install")
    p_deploy.add_argument("--save-template", default=None,
                          help="after a verified deploy, bake this sandbox "
                               "into a template for future --from-template "
                               "deploys (msb: snapshot file)")

    # ask
    p_ask = sub.add_parser("ask", help="Ask a question")
    p_ask.add_argument("--instance-dir", required=True)
    p_ask.add_argument("--model", action="store_true",
                       help="Load the on-device model as a fallback when no "
                            "probe matches (slower startup)")
    p_ask.add_argument("--batch", default=None, metavar="FILE",
                       help="ask every question in a JSONL file, one envelope "
                            "per line; refusals do not stop the batch")
    p_ask.add_argument("--strict", action="store_true",
                       help="Refuse when the answer would have dropped a "
                            "filter named in the question, instead of "
                            "returning it with a `discarded` ledger")
    p_ask.add_argument("--explain", action="store_true",
                       help="Dry run: show the probe, arguments and gate "
                            "decision WITHOUT executing or auditing")
    p_ask.add_argument("--as-of", default=None, metavar="LABEL",
                       help="answer from a pinned snapshot "
                            "(neuralosd snapshot --label LABEL)")
    p_ask.add_argument("--role", default=None,
                       help="answer AS this role (acl.json controls the "
                            "probe allow-list and row filters)")
    p_ask.add_argument("--model-provider", default=None,
                       help="routing fallback provider: deterministic | "
                            "ollama[:MODEL] | openai:BASE_URL:MODEL")
    p_ask.add_argument("--plugin-dir", action="append", default=None,
                       help="load a plugin directory for this call "
                            "(repeatable)")
    p_ask.add_argument("--detail", choices=["auto", "compact", "full"],
                       default=None,
                       help="response envelope detail level (compact = "
                            "token-efficient subset)")
    p_ask.add_argument("--fields", default=None, metavar="A,B",
                       help="project result rows/objects to these fields")
    p_ask.add_argument("--limit", type=int, default=None, metavar="N",
                       help="maximum result rows (with truncation metadata)")
    p_ask.add_argument("--cursor", default=None, metavar="CURSOR",
                       help="pagination cursor from a previous truncated reply")
    p_ask.add_argument("--explain-cost", action="store_true",
                       help="include response cost/byte/row metadata")
    p_ask.add_argument("--refresh", "--no-cache", dest="refresh",
                       action="store_true",
                       help="ignore the ask cache and re-run the probe "
                            "(updates the cache with the fresh answer)")
    p_ask.add_argument("--refuse-stale", action="store_true",
                       help="refuse (exit 2, refusal_reason=stale_data) when "
                            "freshness_gate is stale instead of answering")
    _add_auto_args(p_ask)
    p_ask.add_argument("question", nargs="*")

    # serve
    p_serve = sub.add_parser("serve",
                             help="Start the authenticated HTTP API")
    p_serve.add_argument("--instance-dir", action="append", default=None,
                         help="instance directory (repeatable; the directory "
                              "basename is the instance name)")
    p_serve.add_argument("--instances-dir", default=None,
                         help="legacy multi-instance directory; each instance "
                              "is served at /{name}/ask")
    p_serve.add_argument("--port", type=int, default=9998)
    p_serve.add_argument("--model", action="store_true",
                         help="Load the on-device model as a fallback")
    p_serve.add_argument("--strict", action="store_true",
                         help="Refuse answers that would drop a filter")
    p_serve.add_argument("--refuse-stale", action="store_true",
                         help="Refuse (HTTP 422, refusal_reason=stale_data) "
                              "answers whose freshness_gate is stale")
    p_serve.add_argument("--api-key",
                         help="API key (default lab key 'neuralosd'; "
                              "override in production)")
    p_serve.add_argument("--api-key-file",
                         help="file of API keys, one per line")
    p_serve.add_argument("--auth-token", default=None,
                         help="alias for --api-key (legacy)")
    p_serve.add_argument("--read-only", action="store_true",
                         help="refuse apply/undo/reload and any mutation")
    p_serve.add_argument("--tls-cert", help="TLS certificate (PEM)")
    p_serve.add_argument("--tls-key", help="TLS private key (PEM)")
    p_serve.add_argument("--timeout", type=int, default=300,
                         help="per-call timeout in seconds")
    p_serve.add_argument("--rate-limit", type=int, default=0, metavar="N",
                         help="max authenticated requests per key/tenant per "
                              "rate window (0 disables; returns 429 with "
                              "Retry-After)")
    p_serve.add_argument("--rate-window", type=int, default=60, metavar="S",
                         help="rate-limit window in seconds (default 60)")
    p_serve.add_argument("--max-body", type=int, default=1 << 20,
                         help="request body cap in bytes")
    p_serve.add_argument("--max-output", type=int, default=8 << 20,
                         help="response output cap in bytes")
    p_serve.add_argument("--audit", action=argparse.BooleanOptionalAction,
                         default=True,
                         help="append API audit rows (default on)")
    p_serve.add_argument("--plan-ttl", type=int, default=86400,
                         help="seconds a proposed plan stays applicable")
    p_serve.add_argument("--allow-mesh", action="store_true",
                         help="enable the mesh discover/preflight/delegate "
                              "endpoints (outward network; off by default)")
    p_serve.add_argument("--model-provider", default=None,
                         help="routing fallback provider: deterministic | "
                              "ollama[:MODEL] | openai:BASE_URL:MODEL")
    p_serve.add_argument("--plugin-dir", action="append", default=None,
                         help="load a plugin directory (repeatable)")
    _add_auto_args(p_serve)
    p_serve.add_argument("--unix-socket", default=None,
                         help="also serve the API on a Unix domain socket "
                              "(in-process / same-host embeds)")
    p_serve.add_argument("--no-tcp", action="store_true",
                         help="do not open a TCP port; requires --unix-socket "
                              "(same-host embed, file permissions only)")
    p_serve.add_argument("--no-auth", action="store_true",
                         help="multi-instance mode: explicitly serve without a "
                              "token (loopback only; refused for other hosts)")
    p_serve.add_argument("--quiet", action="store_true")
    p_serve.add_argument("--host", default="127.0.0.1",
                         help="Bind address (default 127.0.0.1). A "
                              "non-loopback bind requires a non-default key.")

    # lint
    p_lint = sub.add_parser("lint", help="Trigger collision linter")
    p_lint.add_argument("menu", help="needle_menu.json path")
    p_lint.add_argument("--top", type=int, default=8)

    # golden
    p_golden = sub.add_parser("golden", help="Run golden question bank")
    p_golden.add_argument("--dir", default=".", help="Instance dir")
    p_golden.add_argument("--record", action="store_true",
                          help="append a case WITH its oracle receipt")
    p_golden.add_argument("--receipts", action="store_true",
                          help="print the evidence chain (who/when/source)")
    p_golden.add_argument("--question", nargs="+", default=None)
    p_golden.add_argument("--expect-probe", default=None)
    p_golden.add_argument("--expect-refusal", action="store_true")
    p_golden.add_argument("--value", default=None,
                          help="the oracle value being attested")
    p_golden.add_argument("--by", default=None, help="who verified it")
    p_golden.add_argument("--source", default=None,
                          help="where the value came from (invoice, ledger...)")
    p_golden.add_argument("--weight", type=float, default=1.0,
                          help="how much this case counts in the weighted score")
    p_golden.add_argument("--risk", default=None,
                          choices=["critical", "standard"],
                          help="a critical case fails the build even at weight 0")
    p_golden.add_argument("--method", default=None,
                          help="how it was verified (manual count, SQL...)")
    p_golden.add_argument("--suite", default=None,
                          choices=["regression", "capability", "security",
                                   "stability"],
                          help="eval suite tag for the recorded case "
                               "(default: regression)")
    p_golden.add_argument("--audit", default=None,
                          help="audit ledger for this replay (default: "
                               "ask_audit.selftest.jsonl — the user ledger is "
                               "never touched by self-test traffic)")
    p_golden.add_argument("--max-seconds", type=float, default=None,
                          metavar="S",
                          help="overall wall-clock cap for the replay; cases "
                               "past the cap are reported as TIMEOUT and the "
                               "run exits non-zero")
    p_golden.add_argument("--case-timeout", type=float, default=None,
                          metavar="S",
                          help="per-case probe timeout in seconds (overrides "
                               "ProbeMeta.timeout_s and the 60s default)")

    # truth
    p_truth = sub.add_parser("truth", help="Run truth oracle")
    p_truth.add_argument("--dir", default=".", help="Instance dir")
    p_truth.add_argument("--audit", default=None,
                         help="audit ledger for this replay (default: "
                              "ask_audit.selftest.jsonl)")

    # invariants
    p_inv = sub.add_parser("invariants", help="Run property checks")
    p_inv.add_argument("--dir", default=".", help="Instance dir")

    # shapes
    p_shp = sub.add_parser(
        "shapes",
        help="Record/check each probe's result-shape fingerprint")
    p_shp.add_argument("dir", help="Instance dir")
    p_shp.add_argument("--record", action="store_true",
                       help="observe every probe and freeze shapes.json")
    p_shp.add_argument("--question", action="append", default=None,
                       help="name=question override for a caged probe "
                            "(repeatable)")
    p_shp.add_argument("--json", action="store_true")
    p_shp.add_argument("--case-timeout", type=float, default=None,
                       metavar="S",
                       help="per-probe execution timeout in seconds "
                            "(overrides ProbeMeta.timeout_s and the default)")

    # eval
    p_ev = sub.add_parser(
        "eval", help="Evaluate a build: routing, traps, optional cold runs")
    p_ev.add_argument("dir", help="Instance dir")
    p_ev.add_argument("--execute", action="store_true",
                      help="run each routable probe once (read-only probes "
                           "only; confirm=True is skipped)")
    p_ev.add_argument("--budget", type=float, default=60.0,
                      help="seconds allowed for --execute across all probes "
                           "(default 60)")
    p_ev.add_argument("--max-seconds", type=float, default=None, metavar="S",
                      help="hard overall cap for --execute; probes left after "
                           "the cap are reported as timeout")
    p_ev.add_argument("--case-timeout", type=float, default=None,
                      metavar="S",
                      help="per-probe execution timeout in seconds "
                           "(overrides ProbeMeta.timeout_s and the default)")
    p_ev.add_argument("--question", action="append", default=None,
                      help="name=question override for a caged probe "
                           "(repeatable)")
    p_ev.add_argument("--paraphrase", action="store_true",
                      help="route three phrasings of every probe's first "
                           "trigger and require the same winner")
    p_ev.add_argument("--check-source", action="store_true",
                      help="compare the source digest recorded at build time "
                           "with the source now; exit 1 when it changed")
    p_ev.add_argument("--seed-golden", action="store_true",
                      help="append the routings this run PROVED to "
                           "golden.json (no values)")
    p_ev.add_argument("--save", action="store_true",
                      help="write build_eval.json as the baseline")
    p_ev.add_argument("--compare", action="store_true",
                      help="compare against build_eval.json; exit 1 on a "
                           "regression")
    p_ev.add_argument("--suite", action="append", default=None,
                      help="evaluate only these suite(s): regression, "
                           "capability, security, stability (repeatable or "
                           "comma-separated); default runs all regression "
                           "cases")
    p_ev.add_argument("--stability", type=int, default=0, metavar="K",
                      help="run each routing question K times and report "
                           "pass^k / pass@k stability")
    p_ev.add_argument("--json", action="store_true")

    # redteam
    p_rt = sub.add_parser(
        "redteam", help="Prompt-injection and runtime-trust red-team suite")
    p_rt.add_argument("dir", help="Instance dir")
    p_rt.add_argument("--json", action="store_true")

    # online
    p_ol = sub.add_parser(
        "online", help="Analyze production audit traces and derive "
                       "regression candidates")
    p_ol.add_argument("dir", help="Instance dir")
    p_ol.add_argument("--audit-file", default=None,
                      help="audit ledger (default <dir>/ask_audit.jsonl)")
    p_ol.add_argument("--apply-cases", action="store_true",
                      help="promote routing-proven golden/trap candidates "
                           "into the banks (reviewed candidates only; "
                           "never auto-applies <dir> gaps/reviews)")
    p_ol.add_argument("--export", default=None, metavar="FILE",
                      help="write sanitised traces (no raw questions or "
                           "results) to FILE")
    p_ol.add_argument("--export-format", choices=["jsonl", "otlp"],
                      default="jsonl",
                      help="export format (default jsonl; otlp = OTLP JSON)")
    p_ol.add_argument("--max-rows", type=int, default=250000,
                      help="newest audit rows to analyze (default 250000)")
    p_ol.add_argument("--json", action="store_true")

    # calibrate
    p_cal = sub.add_parser("calibrate", help="Learn per-probe confidence gates")
    p_cal.add_argument("--golden", default="golden.json")
    p_cal.add_argument("--base", default="http://127.0.0.1:8877")
    p_cal.add_argument("--traps", default=None,
                       help="trap bank JSON (default <instance>/traps.json)")
    p_cal.add_argument("--allow-no-traps", action="store_true",
                       help="fit without a trap bank (not recommended)")

    # gaps
    p_gaps = sub.add_parser("gaps", help="Mine gated/fuzzy questions")
    p_gaps.add_argument("log", help="ask_audit.jsonl or menu_gaps.jsonl")
    p_gaps.add_argument("--menu", default="needle_menu.json")
    p_gaps.add_argument("--out", default="proposals.json")
    p_gaps.add_argument("--since", default=None,
                        help="only rows at/after this time (epoch, ISO or 7d)")
    p_gaps.add_argument("--until", default=None,
                        help="only rows at/before this time")
    p_gaps.add_argument("--max-rows", type=int, default=250000,
                        help="newest audit rows to consider (default 250000)")
    p_gaps.add_argument("--threshold", type=float, default=0.5,
                        help="cluster similarity threshold (0..1)")
    p_gaps.add_argument("--no-semantic", action="store_true",
                        help="disable the character-trigram clustering signal")
    p_gaps.add_argument("--redact", default="none",
                        choices=["none", "mask", "hash"],
                        help="redact questions in the proposal file")
    p_gaps.add_argument("--export-fingerprints", default=None,
                        help="export anonymized gap fingerprints for the mesh")
    p_gaps.add_argument("--ingest-fingerprints", default=None,
                        help="merge a peer's fingerprints into the report")
    p_gaps.add_argument("--min-fingerprint-count", type=int, default=1,
                        help="k-anonymity floor for exported fingerprints")

    # extend — the review-gated gap-to-capability loop
    p_ext = sub.add_parser(
        "extend", help="Mine gaps, apply approved proposals, verify closure")
    p_ext.add_argument("--instance-dir", required=True)
    p_ext.add_argument("--audit", default=None,
                       help="audit ledger (default ask_audit.jsonl)")
    p_ext.add_argument("--out", default=None,
                       help="proposal file (default gap_proposals.json)")
    p_ext.add_argument("--apply", default=None, metavar="FILE",
                       help="apply approved proposals from FILE")
    p_ext.add_argument("--verify", default=None, metavar="FILE",
                       help="replay proposals' questions and report closure")
    p_ext.add_argument("--build", action="store_true",
                       help="build approved read capabilities with pi")
    p_ext.add_argument("--allow-write", action="store_true",
                       help="permit building approved WRITE proposals")
    p_ext.add_argument("--promote-golden", action="store_true",
                       help="after --apply, promote verified questions to golden")
    p_ext.add_argument("--promote-traps", action="store_true",
                       help="after --apply, record policy-refused actions as traps")
    p_ext.add_argument("--since", default=None)
    p_ext.add_argument("--until", default=None)
    p_ext.add_argument("--max-rows", type=int, default=250000)
    p_ext.add_argument("--threshold", type=float, default=0.5)
    p_ext.add_argument("--no-semantic", action="store_true")
    p_ext.add_argument("--redact", default="none",
                       choices=["none", "mask", "hash"])
    p_ext.add_argument("--model", default=None)
    p_ext.add_argument("--provider", default=None)
    p_ext.add_argument("--timeout", type=int, default=900)

    # autopilot — the autonomous ask/build/answer worker
    p_auto = sub.add_parser(
        "autopilot", help="Autonomously extend on refused audit questions")
    p_auto.add_argument("--instance-dir", required=True)
    p_auto.add_argument("--audit", default=None,
                        help="audit ledger (default ask_audit.jsonl)")
    p_auto.add_argument("--once", action="store_true",
                        help="process the current ledger once and exit")
    p_auto.add_argument("--interval", type=int, default=30,
                        help="watch interval in seconds")
    p_auto.add_argument("--limit", type=int, default=50,
                        help="max new questions per pass")
    p_auto.add_argument("--out", default=None,
                        help="results JSONL (default autopilot_results.jsonl)")
    _add_auto_args(p_auto)

    # openapi
    p_oa = sub.add_parser("openapi", help="Generate OpenAPI + MCP manifest")
    p_oa.add_argument("menu", help="needle_menu.json path")
    p_oa.add_argument("--agent", default="neuralos-instance")

    # spec — validate / export the neuralOS Probe Format (nsp/1)
    p_spec = sub.add_parser(
        "spec", help="Validate or export the probe format (nsp/1)")
    spec_sub = p_spec.add_subparsers(dest="spec_cmd")
    p_sv = spec_sub.add_parser(
        "validate", help="Validate a probe menu or instance declaration")
    p_sv.add_argument("path", help="instance directory or needle_menu.json")
    p_sv.add_argument("--json", action="store_true",
                      help="machine-readable report")
    p_sv.add_argument("--strict", action="store_true",
                      help="treat warnings as failures (CI gate)")
    p_se = spec_sub.add_parser(
        "export", help="Emit the canonical nsp/1 instance document")
    p_se.add_argument("path", help="instance directory or needle_menu.json")
    p_se.add_argument("--out", default=None,
                      help="write to FILE (default stdout)")
    p_se.add_argument("--name", default=None,
                      help="instance name recorded in the document")
    p_ss = spec_sub.add_parser(
        "schema", help="Print the nsp/1 JSON Schema")
    p_ss.add_argument("--out", default=None,
                      help="write to FILE (default stdout)")

    # diff
    p_diff = sub.add_parser("diff", help="Profile schema-evolution diff")
    p_diff.add_argument("old")
    p_diff.add_argument("new")
    p_diff.add_argument("--menu", default=None)

    # backends
    p_docs = sub.add_parser("docs", help="Read bundled documentation")
    p_docs.add_argument("topic", nargs="?", default=None)
    sub.add_parser("backends", help="List available sandbox backends")

    # mesh
    # feedback — thumbs-down -> bank candidates (v2.3.0)
    p_fb = sub.add_parser(
        "feedback",
        help="Turn a rejected answer into a golden/trap candidate")
    p_fb.add_argument("--instance-dir", required=True)
    p_fb.add_argument("--question", nargs="+", default=[])
    p_fb.add_argument("--verdict", choices=["bad", "invalid"], default=None)
    p_fb.add_argument("--correction", default=None,
                      help="the user's corrected question")
    p_fb.add_argument("--by", default=None, help="who reported it")
    p_fb.add_argument("--apply", action="store_true",
                      help="promote proven candidates into the banks")

    # mothball — menu hygiene (v2.3.0)
    p_mb = sub.add_parser(
        "mothball",
        help="Demote probes nobody queries (kept, reinstatable)")
    p_mb.add_argument("--instance-dir", required=True)
    p_mb.add_argument("--age-days", type=int, default=180)
    p_mb.add_argument("--apply", action="store_true")
    p_mb.add_argument("--reinstate", default=None, metavar="PROBE")

    # drift — schema-drift-triggered re-audit (v2.3.0)
    p_dr = sub.add_parser(
        "drift",
        help="Re-audit the instance against a changed source schema")
    p_dr.add_argument("--instance-dir", required=True)
    p_dr.add_argument("--source", required=True,
                      help="the NEW source (file/db) to re-profile")

    # transfer — schema-similarity probe transfer (v2.3.0)
    p_tr = sub.add_parser(
        "transfer",
        help="Propose a schema-sibling's probes + translated golden bank")
    p_tr.add_argument("--from", dest="source", required=True)
    p_tr.add_argument("--to", dest="target", required=True)
    p_tr.add_argument("--min-sim", type=float, default=0.6)
    p_tr.add_argument("--out", default=None)

    # shadow — shadow mode for generated probes (v2.3.0)
    p_sh = sub.add_parser(
        "shadow",
        help="Report / evaluate / promote shadowed probes")
    p_sh.add_argument("--instance-dir", required=True)
    p_sh.add_argument("--evaluate", action="store_true",
                      help="run one agreement pass against the oracles")
    p_sh.add_argument("--promote", action="store_true",
                      help="promote shadowed probes that qualify")
    p_sh.add_argument("--min-agreement", type=float, default=0.9)
    p_sh.add_argument("--min-runs", type=int, default=3)
    p_sh.add_argument("--max-age-days", type=int, default=14)
    p_sh.add_argument("--compare-humans", default=None, metavar="FILE",
                      help="JSONL of human actions to compare with write plans")
    p_sh.add_argument("--candidates", action="store_true",
                      help="list captured override candidates")

    # browser — agent-browser session passthrough (v2.4.0)
    p_br = sub.add_parser(
        "browser",
        help="Drive a named agent-browser session (open/snapshot/click/fill)")
    p_br.add_argument("--session", default=None)
    p_br.add_argument("op", nargs="?",
                      choices=["open", "snapshot", "click", "fill",
                               "type", "network", "text", "setup"])
    p_br.add_argument("--url", default=None)
    p_br.add_argument("--target", default=None, help="ref or selector")
    p_br.add_argument("--text", default=None)
    p_br.add_argument("--setup", action="store_true",
                      help="check Node, install the agent-browser CLI via "
                           "npm (WITH consent), and verify with a live ping")
    p_br.add_argument("--yes", action="store_true",
                      help="skip the consent prompt (non-interactive)")

    # snapshot — pin hashed observations (v2.4.0)
    p_snap = sub.add_parser(
        "snapshot", help="Pin a hashed snapshot of every probe's observation")
    p_snap.add_argument("--instance-dir", required=True)
    p_snap.add_argument("--label", required=True)

    # slo — refusal-rate SLO (v2.4.0)
    p_slo = sub.add_parser(
        "slo", help="Refusal-rate SLO for one instance")
    p_slo.add_argument("--instance-dir", required=True)
    p_slo.add_argument("--window-hours", type=int, default=24)
    p_slo.add_argument("--max-refusal-rate", type=float, default=0.4)
    p_slo.add_argument(
        "--min-asks", type=int, default=None,
        help="smallest window that can breach (default 10; "
             "env NEURALOSD_MIN_ASKS)")

    # fleet — multi-instance dashboard (v2.4.0)
    p_fl = sub.add_parser(
        "fleet", help="Multi-instance health dashboard")
    p_fl.add_argument("dirs", nargs="+", help="instance dirs (globs ok)")
    p_fl.add_argument("--window-hours", type=int, default=24)
    p_fl.add_argument("--max-refusal-rate", type=float, default=0.4)
    p_fl.add_argument(
        "--min-asks", type=int, default=None,
        help="smallest window that can breach (default 10; "
             "env NEURALOSD_MIN_ASKS)")

    # badge — golden-bank shields + CI gate (v2.4.0)
    p_bd = sub.add_parser(
        "badge", help="Golden-bank health badge + GitHub Actions snippet")
    p_bd.add_argument("--instance-dir", required=True)
    p_bd.add_argument("--out", default="badge.json")
    p_bd.add_argument("--actions-out", default=None)

    # synonyms — cluster-driven trigger proposals (v2.4.0)
    p_syn = sub.add_parser(
        "synonyms",
        help="Propose (and, when approved, apply) triggers from gap clusters")
    p_syn.add_argument("--instance-dir", required=True)
    p_syn.add_argument("--audit", default=None)
    p_syn.add_argument("--apply", metavar="PROPOSALS_JSON", default=None)

    # actuate — named, journaled, reversible actions (v2.9.0)
    p_act = sub.add_parser(
        "actuate",
        help="Named, journaled, reversible action (dry-run -> apply)")
    p_act.add_argument("--instance-dir", required=True)
    p_act.add_argument("--action",
                       help="block_ip | isolate_host | disable_user | "
                            "rotate_credential | quarantine_file "
                            "(required unless --undo)")
    p_act.add_argument("--target",
                       help="the action's target (required unless --undo)")
    p_act.add_argument("--reason", default=None,
                       help="WHY — required")
    p_act.add_argument("--operator", default=None,
                       help="who is doing this")
    p_act.add_argument("--dry-run", action="store_true")
    p_act.add_argument("--apply", action="store_true",
                       help="fire the action (needs --plan from a dry-run)")
    p_act.add_argument("--plan", default=None,
                       help="the plan_id from a previous dry-run")
    p_act.add_argument("--undo", action="store_true",
                       help="reverse a previously applied action")
    p_act.add_argument("--undo-plan", default=None, metavar="PLAN_ID")

    # writes — write-probe journal (v3.11.14)
    p_wr = sub.add_parser(
        "writes", help="Inspect write plans and undo one applied target")
    p_wr.add_argument("--instance-dir", required=True)
    p_wr.add_argument("--list", action="store_true",
                      help="every plan with its last state (default)")
    p_wr.add_argument("--show", default=None, metavar="PLAN_ID")
    p_wr.add_argument("--undo", default=None, metavar="PLAN_ID",
                      help="reverse one APPLIED plan through its probe's "
                           "declared undo")
    p_wr.add_argument("--reason", default=None, help="why the undo")
    p_wr.add_argument("--operator", default=None)
    p_wr.add_argument("--exceptions", action="store_true",
                      help="refused transitions queued for review")
    p_wr.add_argument("--json", dest="json", action="store_true")

    # plan / confirm / metrics / backup / restore / migrate / flow / cdc (v3.11.17)
    p_plan = sub.add_parser(
        "plan", help="Show what a write question would change (never confirms)")
    p_plan.add_argument("--instance-dir", required=True)
    p_plan.add_argument("question", nargs="+")

    p_conf = sub.add_parser(
        "confirm", help="Approve a pending token on a running server")
    p_conf.add_argument("--token", required=True)
    p_conf.add_argument("--url", default=None,
                        help="server base URL (default http://127.0.0.1:8080)")
    p_conf.add_argument("--api-key", default=None)
    p_conf.add_argument("--timeout", type=float, default=30.0)

    p_met = sub.add_parser("metrics", help="Prometheus metrics, local or remote")
    p_met.add_argument("--url", default=None,
                       help="server base URL (default: render this process)")
    p_met.add_argument("--api-key", default=None)
    p_met.add_argument("--timeout", type=float, default=30.0)

    p_bk = sub.add_parser("backup", help="Verifiable tarball of one instance")
    p_bk.add_argument("--instance-dir", required=True)
    p_bk.add_argument("--out", default=None)
    p_bk.add_argument("--verify", default=None, metavar="ARCHIVE",
                      help="verify an archive instead of creating one")

    p_rs = sub.add_parser("restore", help="Verify and restore an instance tarball")
    p_rs.add_argument("--instance-dir", required=True)
    p_rs.add_argument("--file", required=True)
    p_rs.add_argument("--force", action="store_true",
                       help="write into a non-empty directory")

    p_mig = sub.add_parser("migrate", help="Run the schema steps an instance needs")
    p_mig.add_argument("--instance-dir", required=True)

    p_fl = sub.add_parser("flow", help="Run a bounded, declared multi-step flow")
    p_fl.add_argument("--instance-dir", required=True)
    p_fl.add_argument("--file", required=True)

    p_cdc = sub.add_parser("cdc", help="One SQL change-data-capture poll")
    p_cdc.add_argument("--instance-dir", required=True)
    p_cdc.add_argument("--db", required=True, help="sqlite:///path.db")
    p_cdc.add_argument("--table", default=None)
    p_cdc.add_argument("--query", default=None,
                       help="SELECT to poll (else SELECT * FROM --table)")
    p_cdc.add_argument("--watermark", required=True, metavar="COLUMN")
    p_cdc.add_argument("--name", default="default")
    p_cdc.add_argument("--cap", type=int, default=200)

    # watch — streaming ingestion (v2.8.1)
    p_w = sub.add_parser(
        "watch", help="Stream sources into a bounded buffer; alert on rules")
    p_w.add_argument("--instance-dir", required=True)
    p_w.add_argument("--source", action="append", default=None,
                     help="syslog:/path | journal (repeatable)")
    p_w.add_argument("--rules", default=None, help="rules JSON file")
    p_w.add_argument("--once", action="store_true",
                     help="one poll cycle, then exit")
    p_w.add_argument("--interval", type=int, default=30)
    p_w.add_argument("--cap", type=int, default=10000)
    p_w.add_argument("--webhook", default=None)

    # roles — RBAC management (v2.8.0)
    p_rl = sub.add_parser(
        "roles", help="Manage acl.json roles (allow-lists + row filters)")
    p_rl.add_argument("--instance-dir", required=True)
    p_rl.add_argument("--op", choices=["list", "set", "show", "remove"],
                      default="list")
    p_rl.add_argument("--role", default=None)
    p_rl.add_argument("--allow", default=None,
                      help="comma-separated probe names")
    p_rl.add_argument("--row-filter", default=None,
                      help="'column=in:value1,value2' — rows served to "
                           "this role are filtered to these values")
    p_rl.add_argument("--data-user", default=None,
                      help="the database user this role connects as")
    p_rl.add_argument("--data-secret-ref", default=None,
                      help="vault REFERENCE for that user (scrt:/op:/env:)")
    p_rl.add_argument("--tenant", default=None,
                      help="the tenant/database this role is scoped to")
    p_rl.add_argument("--json", dest="as_json", action="store_true")

    # doctor — environment health check (v2.7.0)
    p_doc = sub.add_parser(
        "doctor", help="Health-check every integration (pi, durable, "
                       "browser, temporal, synapse, banks)")
    p_doc.add_argument("--instance-dir", default=".")
    p_doc.add_argument("--json", dest="as_json", action="store_true")

    # nah — optional nahGuard hooks + action-boundary guard
    p_nah = sub.add_parser(
        "nah", help="Optional nahGuard hooks and subprocess-boundary guard")
    nah_sub = p_nah.add_subparsers(dest="nah_cmd")
    p_nst = nah_sub.add_parser(
        "status", help="Show guard enablement, binary, fail policy and Pi hook")
    p_nst.add_argument("--json", action="store_true",
                       help="machine-readable report")
    p_nset = nah_sub.add_parser(
        "setup", help="Install nah's hook for a coding-agent runtime")
    p_nset.add_argument("runtime", nargs="?", default="pi",
                        help="runtime: pi, claude, codex, opencode, openclaw, "
                             "hermes, grok, antigravity (default: pi)")
    p_nset.add_argument("--fail-closed", action="store_true",
                        help="block calls nah cannot finish evaluating")
    p_nset.add_argument("--json", action="store_true",
                        help="machine-readable result")
    p_nt = nah_sub.add_parser(
        "test", help="Dry-run one shell command through nah (never executes it)")
    # dest must not be "command": that is the top-level subcommand dispatch
    # dest, and overwriting it made `neuralosd nah test ...` silently no-op.
    p_nt.add_argument("test_command", metavar="COMMAND",
                      help="shell command to evaluate")
    p_nt.add_argument("--runtime", default=None,
                      help="nah runtime adapter (default: claude/Bash)")
    p_nt.add_argument("--json", action="store_true",
                      help="machine-readable decision")

    # temporal — durable execution (v2.5.0)
    p_tm = sub.add_parser(
        "temporal", help="Durable execution of the loop (Temporal)")
    p_tm.add_argument("--setup", action="store_true",
                      help="check CLI + server + temporalio SDK")
    p_tm.add_argument("--run-activity", default=None, metavar="NAME",
                      help="run one loop activity directly (no server)")
    p_tm.add_argument("--worker", action="store_true",
                      help="run a durable worker for this instance")
    p_tm.add_argument("--schedule-create", action="store_true",
                      help="create a recurring loop schedule (Temporal CLI)")
    p_tm.add_argument("--instance-dir", default=".")
    p_tm.add_argument("--task-queue", default="neuralos")
    p_tm.add_argument("--cron", default="0 2 * * *")
    p_tm.add_argument("--schedule-id", default="neuralos-nightly")
    p_tm.add_argument("--workflow-type", default="neuralos_loop")
    p_tm.add_argument("--source", default=None,
                      help="source for the drift_audit activity")

    # pi — the coding agent as builder/operator (v2.6.0)
    p_pi = sub.add_parser(
        "pi", help="Drive the pi coding agent (operator mode + setup)")
    p_pi.add_argument("--setup", action="store_true",
                      help="check pi, the model, and a live one-shot ping")
    p_pi.add_argument("ask", nargs="*", help="operator question")
    p_pi.add_argument("--instance-dir", default=".")
    p_pi.add_argument("--model", default=None,
                      help="default z-ai/glm-5.3-flash (openrouter) — or "
                           "$NEURALOSD_PI_MODEL")
    p_pi.add_argument("--provider", default=None,
                      help="default openrouter — or $NEURALOSD_PI_PROVIDER")
    p_pi.add_argument("--session", default=None)
    p_pi.add_argument("--timeout", type=int, default=900)
    p_pi.add_argument("--durable", action="store_true",
                      help="operator conversation in Pi Durable storage")
    p_pi.add_argument("--status", action="store_true",
                      help="durable: conversation status")
    p_pi.add_argument("--steer", default=None, metavar="MESSAGE",
                      help="durable: send a steering message")
    p_pi.add_argument("--stop", action="store_true",
                      help="durable: close the bridge cleanly")

    p_build = sub.add_parser(
        "build",
        help="Natural language in, VERIFIED capability out (pi + banks)")
    p_build.add_argument("question", nargs="+",
                         help="the capability to build, in plain language")
    p_build.add_argument("--instance-dir", required=True)
    p_build.add_argument("--model", default=None)
    p_build.add_argument("--provider", default=None)
    p_build.add_argument("--session", default=None)
    p_build.add_argument("--timeout", type=int, default=900)
    p_build.add_argument("--durable", action="store_true",
                         help="run the build in a Pi Durable conversation "
                              "(storage-backed, crash-resumable, exactly-"
                              "once submissions)")
    p_build.add_argument("--resume", action="store_true",
                         help="re-attach to the durable conversation and "
                              "continue (the reasoning survives crashes)")

    p_mesh = sub.add_parser(
        "mesh", help="Synapse mesh integration: serve, discover, delegate")
    mesh_sub = p_mesh.add_subparsers(dest="mesh_cmd")
    p_ms = mesh_sub.add_parser("serve", help="Serve this instance on the mesh")
    p_ms.add_argument("--instance-dir", required=True)
    p_ms.add_argument("--gateway", default=None, help="Synapse gateway URL (default: $REACTORPRO_GATEWAY_URL, $NEURALOSD_SYNAPSE_URL, or http://127.0.0.1:3000)")
    p_ms.add_argument("--timeout", type=float, default=30)
    p_ms.add_argument("--publish", action="store_true",
                      help="publish the registration to the gateway and "
                           "re-assert it on every heartbeat")
    p_ms.add_argument("--heartbeat", type=float, default=30.0,
                      help="heartbeat interval in seconds")
    p_md = mesh_sub.add_parser("discover", help="Discover peers on the mesh")
    p_md.add_argument("--gateway", default=None)
    p_md.add_argument("--skill", default="", help="skill to search for")
    p_md.add_argument("--instance-name", default="")
    p_md.add_argument("--preflight", action="store_true",
                      help="ask each shortlisted peer would-you-answer and "
                           "keep only peers whose gate says yes")
    p_md.add_argument("--json", action="store_true")
    p_md.add_argument("--timeout", type=float, default=30)
    p_ms2 = mesh_sub.add_parser("agents", help="The peer directory (phonebook)")
    p_ms2.add_argument("--gateway", default=None)
    p_ms2.add_argument("--capabilities", default="")
    p_ms2.add_argument("--timeout", type=float, default=30)
    p_msend = mesh_sub.add_parser(
        "send", help="Ask a peer synchronously (dispatch / invoke)")
    p_msend.add_argument("--gateway", default=None)
    p_msend.add_argument("--target", required=True)
    p_msend.add_argument("question", nargs="+")
    p_msend.add_argument("--timeout-ms", type=int, default=120000)
    p_msend.add_argument("--timeout", type=float, default=180)
    p_mtc = mesh_sub.add_parser(
        "task-create", help="Durable async task on a peer (idempotent)")
    p_mtc.add_argument("--gateway", default=None)
    p_mtc.add_argument("--target", required=True)
    p_mtc.add_argument("question", nargs="+")
    p_mtc.add_argument("--task-id", default=None,
                       help="caller-minted idempotency key")
    p_mtc.add_argument("--timeout", type=float, default=30)
    p_mts = mesh_sub.add_parser(
        "task-status", help="Task state (--refresh asks the owning edge)")
    p_mts.add_argument("--gateway", default=None)
    p_mts.add_argument("task_id")
    p_mts.add_argument("--refresh", action="store_true")
    p_mts.add_argument("--timeout", type=float, default=30)
    p_mtx = mesh_sub.add_parser("task-cancel", help="Cancel a task")
    p_mtx.add_argument("--gateway", default=None)
    p_mtx.add_argument("task_id")
    p_mtx.add_argument("--timeout", type=float, default=30)
    p_mtr = mesh_sub.add_parser(
        "task-retry", help="Re-run a failed/canceled task under the same id")
    p_mtr.add_argument("--gateway", default=None)
    p_mtr.add_argument("task_id")
    p_mtr.add_argument("--timeout", type=float, default=30)
    p_mmb = mesh_sub.add_parser(
        "mailbox", help="Durable mailbox message (fire-and-forget)")
    p_mmb.add_argument("--gateway", default=None)
    p_mmb.add_argument("--target", required=True)
    p_mmb.add_argument("--skill", default="status")
    p_mmb.add_argument("--timeout", type=float, default=30)
    p_mtr2 = mesh_sub.add_parser("trust", help="Pinned peer identities")
    p_mtr2.add_argument("--gateway", default=None)
    p_mtr2.add_argument("--timeout", type=float, default=30)
    p_msetup = mesh_sub.add_parser(
        "setup", help="Check the gateway: token + reachability")
    p_msetup.add_argument("--gateway", default=None)
    p_msetup.add_argument("--token", default=None,
                          help="gateway token (else REACTORPRO_GATEWAY_TOKEN "
                               "or the gateway.env file)")
    p_msetup.add_argument("--token-path", default=None)
    p_msetup.add_argument("--timeout", type=float, default=5)
    p_gp = mesh_sub.add_parser(
        "gossip-push", help="Publish local gap fingerprints to peers")
    p_gp.add_argument("--gateway", default=None)
    p_gp.add_argument("--peers", required=True, help="comma-separated ids")
    p_gp.add_argument("--fingerprints", default=None)
    p_gp.add_argument("--audit", default=None)
    p_gp.add_argument("--origin", default="neuralosd")
    p_gp.add_argument("--timeout", type=float, default=30)
    p_gpl = mesh_sub.add_parser(
        "gossip-pull", help="Collect peer fingerprint blobs from the inbox")
    p_gpl.add_argument("--inbox", required=True)
    p_gpl.add_argument("--timeout", type=float, default=30)
    # default all mesh gateways to the real default
    for sub_p in (p_ms2, p_msend, p_mtc, p_mts, p_mtx, p_mtr,
                  p_mmb, p_mtr2, p_msetup):
        if not any(act.dest == "gateway" for act in sub_p._actions):
            sub_p.add_argument("--gateway", default=None)
    p_mr = mesh_sub.add_parser("register", help="Register this instance on the mesh")
    p_mr.add_argument("--instance-dir", required=True)
    p_mr.add_argument("--gateway", default=None, help="Synapse gateway URL (default: $REACTORPRO_GATEWAY_URL, $NEURALOSD_SYNAPSE_URL, or http://127.0.0.1:3000)")
    p_mr.add_argument("--publish", action="store_true",
                      help="POST the registration blob to the gateway "
                           "(default: dry report)")
    p_mr.add_argument("--json", action="store_true")
    p_mp = mesh_sub.add_parser(
        "preflight", help="Would the gate answer this? (no probe runs)")
    p_mp.add_argument("--instance-dir", required=True)
    p_mp.add_argument("question", nargs="+")
    p_mdl = mesh_sub.add_parser(
        "delegate", help="Forward a question to the best peer (verified)")
    p_mdl.add_argument("--gateway", default=None)
    p_mdl.add_argument("question", nargs="+")
    p_mdl.add_argument("--instance-name", default="")
    p_mdl.add_argument("--visited", default="",
                       help="comma-separated agents already handling this "
                            "question (loop protection)")
    p_mdl.add_argument("--max-hops", type=int, default=3)
    p_mdl.add_argument("--deadline-ms", type=int, default=None)
    p_mdl.add_argument("--trust", default="known",
                       choices=["self", "trusted", "known", "untrusted"])
    p_mdl.add_argument("--preflight", action="store_true")
    p_mdl.add_argument("--timeout", type=float, default=30)
    p_mgap = mesh_sub.add_parser(
        "gaps", help="Cluster refused questions into trigger proposals")
    p_mgap.add_argument("--instance-dir", required=True)
    p_mgap.add_argument("--audit", default=None,
                        help="ask_audit.jsonl (default: <instance>/"
                             "ask_audit.jsonl)")
    p_mgap.add_argument("--min-count", type=int, default=2)
    p_mgap.add_argument("--limit", type=int, default=2000)
    p_mgap.add_argument("--json", action="store_true")
    p_mver = mesh_sub.add_parser(
        "verify", help="Verify a signed mesh envelope (stdin or --file)")
    p_mver.add_argument("--file", default=None)
    p_mver.add_argument("--key", default=None,
                        help="HMAC key (default $NEURALOSD_MESH_KEY)")
    p_ma = mesh_sub.add_parser("ask", help="Ask a question (through the local router)")
    p_ma.add_argument("--instance-dir", required=True)
    p_ma.add_argument("--gateway", default=None, help="Synapse gateway URL (default: $REACTORPRO_GATEWAY_URL, $NEURALOSD_SYNAPSE_URL, or http://127.0.0.1:3000)")
    p_ma.add_argument("--delegate", action="store_true",
                      help="if the local gate refuses, discover peers and "
                           "delegate to the best one (the reply arrives "
                           "marked delegated + verified)")
    p_ma.add_argument("--preflight", action="store_true",
                      help="with --delegate: only consider peers whose own "
                           "gate would answer")
    p_ma.add_argument("--max-hops", type=int, default=3)
    p_ma.add_argument("--deadline-ms", type=int, default=None)
    p_ma.add_argument("--trust", default="known",
                      choices=["self", "trusted", "known", "untrusted"])
    p_ma.add_argument("question", nargs="+")
    p_mh = mesh_sub.add_parser("health", help="Check the Synapse gateway")
    p_mh.add_argument("--gateway", default=None, help="Synapse gateway URL (default: $REACTORPRO_GATEWAY_URL, $NEURALOSD_SYNAPSE_URL, or http://127.0.0.1:3000)")

    # reason
    p_rs = sub.add_parser(
        "reason",
        help="Escalate a question to a reasoning model, then extend the menu")
    p_rs.add_argument("--instance-dir", required=True)
    p_rs.add_argument("question", nargs="*",
                      help="the question to escalate (not needed with --refresh)")
    p_rs.add_argument("--model", default=None,
                      help="Ollama model (default deepseek-r1:8b)")
    p_rs.add_argument("--ollama", default=None,
                      help="Ollama base URL (default http://127.0.0.1:11434)")
    p_rs.add_argument("--oracle", type=float, default=None,
                      help="an independently-computed expected RATIO; the "
                           "loop never sees where it came from")
    p_rs.add_argument("--scale", choices=["ratio", "percent"],
                      default="percent")
    p_rs.add_argument("--consensus-model", default=None,
                      help="a SECOND model that must independently agree "
                           "before the probe is installed")
    p_rs.add_argument("--shadow", action="store_true",
                      help="install the probe in shadow mode: evaluated, "
                           "not routable, until it agrees with its oracle")
    p_rs.add_argument("--shadow-days", type=int, default=14,
                      help="minimum days in shadow before promotion")
    p_rs.add_argument("--dry-run", action="store_true",
                      help="show the whole trail, write nothing")
    p_rs.add_argument("--refresh", action="store_true",
                      help="re-observe the instance and rewrite the derived "
                           "snapshot for the metrics already installed. No "
                           "model, no proposal. Use when the data moved.")
    p_rs.add_argument("--force", action="store_true",
                      help="escalate even when the gate says not to")
    p_rs.add_argument("--no-stability-check", action="store_true",
                      help="ask the model once instead of twice (faster, and "
                           "less safe)")
    p_rs.add_argument("--timeout", type=float, default=240.0)

    # door
    p_door = sub.add_parser(
        "door", help="Manage deployed instance doors (host -> sandbox)")
    door_sub = p_door.add_subparsers(dest="door_cmd")
    p_dl = door_sub.add_parser("list", help="List registered doors")
    p_dl.add_argument("--json", action="store_true")
    p_ds = door_sub.add_parser("stop", help="Stop a door's sandbox and forget it")
    p_ds.add_argument("name")
    p_dp = door_sub.add_parser(
        "proxy", help="Fallback relay for sandboxes created WITHOUT a native "
                      "forward (msb forwards are create-time only)")
    p_dp.add_argument("--name", required=True, help="sandbox name")
    p_dp.add_argument("--port", type=int, required=True, help="host port")
    p_dp.add_argument("--target", type=int, help="VM port (default: same)")
    p_dp.add_argument("--host", default="127.0.0.1")
    p_dp.add_argument("--backend", default="msb", choices=["msb", "boxlite"],
                      help="which exec channel the relay drives")

    # scrub
    p_scrub = sub.add_parser(
        "scrub", help="Sanitize cache + audit records already on disk")
    p_scrub.add_argument("--instance-dir", required=True)
    p_scrub.add_argument("--dry-run", action="store_true", help="report only")
    p_scrub.add_argument("--purge-cache", action="store_true",
                         help="delete the cache instead of rewriting it")

    # audit — instance import classification (frozen-binary gap)
    p_audit = sub.add_parser(
        "audit", help="Classify instance imports: bundled | host-only | missing-everywhere")
    p_audit.add_argument("--instance-dir", help="audit one instance")
    p_audit.add_argument("--root", help="audit every instance under DIR")
    p_audit.add_argument("--host-python",
                         help="sidecar/host python (default: $NEURALOSD_SIDECAR, "
                              "or this runtime when not frozen)")
    p_audit.add_argument("--json", action="store_true", help="machine-readable report")
    p_audit.add_argument("--export", default=None, metavar="FILE",
                         help="export ledger rows (JSONL) for the window")
    p_audit.add_argument("--since", default=None,
                         help="YYYY-MM-DD or epoch seconds")
    p_audit.add_argument("--until", default=None,
                         help="YYYY-MM-DD or epoch seconds")
    p_audit.add_argument("--prune", action="store_true",
                         help="report rows older than --older-than")
    p_audit.add_argument("--older-than", type=int, default=None,
                         help="retention days (default $NEURALOSD_RETENTION_DAYS)")
    p_audit.add_argument("--apply", action="store_true",
                         help="with --prune: rewrite the row ledgers")

    # sidecar
    p_sc = sub.add_parser(
        "sidecar",
        help="Provision a sidecar environment (lets this binary use host libraries)")
    p_sc.add_argument("--status", action="store_true", help="report and exit")
    p_sc.add_argument("--setup", action="store_true", help="create the environment")
    p_sc.add_argument("--with", dest="packages", default="",
                      help="extra packages, comma separated (e.g. pypdf,pywinrm)")
    p_sc.add_argument("--python", default="3.12")
    p_sc.add_argument("--force", action="store_true", help="rebuild from scratch")

    # update — explicit, verified, never silent
    p_up = sub.add_parser(
        "update", help="Check for or apply a newer neuralosd release")
    p_up.add_argument("--check", action="store_true",
                      help="report current and latest; change nothing")
    p_up.add_argument("--yes", "-y", action="store_true",
                      help="apply without the interactive prompt")
    p_up.add_argument("--force", action="store_true",
                      help="apply even when the published version is not newer")
    p_up.add_argument("--channel", choices=["stable", "pre"], default="stable",
                      help="release channel (default: stable)")
    p_up.add_argument("--json", action="store_true", help="machine-readable")
    p_up.add_argument("--timeout", type=int, default=15,
                      help="network timeout in seconds (default 15)")

    # version
    p_ver = sub.add_parser("version", help="Print the installed version")
    p_ver.add_argument("--json", action="store_true", help="machine-readable")

    # plasma — drive the Plasma EDR through its published catalog
    p_pl = sub.add_parser(
        "plasma", help="Drive Plasma through its published command catalog")
    pl_sub = p_pl.add_subparsers(dest="plasma_cmd")

    def _pl_common(p, root=True):
        p.add_argument("--plasma-bin", default=None,
                       help="Plasma executable (default: $PLASMA_BIN or "
                            "`plasma`)")
        p.add_argument("--timeout", type=int, default=60)
        if root:
            p.add_argument("--root", default=None,
                           help="Plasma state root (default: .plasma)")
            p.add_argument("--events", default=None,
                           help="event store override")

    p_plc = pl_sub.add_parser("catalog", help="List Plasma commands + safety")
    _pl_common(p_plc, root=False)
    p_plc.add_argument("--read-only", action="store_true")
    p_plc.add_argument("--plan-gated", action="store_true")
    p_plc.add_argument("--group", action="append", default=None)
    p_plc.add_argument("--json", action="store_true")

    p_pli = pl_sub.add_parser(
        "init", help="Scaffold a neuralosd instance from the Plasma catalog")
    _pl_common(p_pli)
    p_pli.add_argument("--out", default=None,
                       help="Output dir (default: "
                            "~/neuralos-instances/plasma-instance)")
    p_pli.add_argument("--group", action="append", default=None)
    p_pli.add_argument("--include", action="append", default=None,
                       help="explicit command path (repeatable), e.g. "
                            "'control audit verify'")

    p_plp = pl_sub.add_parser(
        "probes", help="List the probes the catalog would generate")
    _pl_common(p_plp, root=False)
    p_plp.add_argument("--group", action="append", default=None)
    p_plp.add_argument("--include", action="append", default=None)
    p_plp.add_argument("--json", action="store_true")

    p_plcall = pl_sub.add_parser(
        "call", help="Run one READ-ONLY Plasma command")
    _pl_common(p_plcall)
    p_plcall.add_argument("plasma_command", nargs="+")
    p_plcall.add_argument("--param", action="append", default=None,
                          help="key=value (repeatable)")
    p_plcall.add_argument("--json", action="store_true")

    p_plplan = pl_sub.add_parser(
        "plan", help="Dry-run one plan-gated command and record the plan")
    _pl_common(p_plplan)
    p_plplan.add_argument("plasma_command", nargs="+")
    p_plplan.add_argument("--param", action="append", default=None)

    p_plapply = pl_sub.add_parser(
        "apply", help="Execute a recorded Plasma plan")
    _pl_common(p_plapply)
    p_plapply.add_argument("plasma_plan_id")

    p_plpend = pl_sub.add_parser(
        "pending", help="List containment decisions awaiting approval")
    _pl_common(p_plpend)
    p_plpend.add_argument("--json", action="store_true")

    p_plh = pl_sub.add_parser("health", help="Plasma health verdict")
    _pl_common(p_plh)
    p_plh.add_argument("--json", action="store_true")

    # plugin — discover, enable, test and lock plugins
    p_plugin = sub.add_parser(
        "plugin", help="Discover, enable, test and lock plugins")
    plugin_sub = p_plugin.add_subparsers(dest="plugin_cmd")

    p_pgl = plugin_sub.add_parser("list", help="List plugins")
    p_pgl.add_argument("--instance-dir", default=None)
    p_pgl.add_argument("--json", action="store_true")

    p_pgi = plugin_sub.add_parser("inspect", help="Show a plugin manifest")
    p_pgi.add_argument("target")

    p_pge = plugin_sub.add_parser("enable", help="Enable a plugin for an instance")
    p_pge.add_argument("name")
    p_pge.add_argument("--instance-dir", required=True)
    p_pge.add_argument("--path", required=True)

    p_pgd = plugin_sub.add_parser("disable", help="Disable a plugin")
    p_pgd.add_argument("name")
    p_pgd.add_argument("--instance-dir", required=True)

    p_pgt = plugin_sub.add_parser("test", help="Load and validate a plugin")
    p_pgt.add_argument("target")

    p_pgn = plugin_sub.add_parser("new", help="Scaffold a plugin")
    p_pgn.add_argument("name")
    p_pgn.add_argument("--out", default=None)
    p_pgn.add_argument("--kind", default="probes",
                       choices=["probes", "model_provider", "source",
                                "backend", "audit_sink", "policy_hook",
                                "transformer", "validator", "retriever",
                                "auth_provider", "secret_provider",
                                "cache_store", "state_store", "notifier",
                                "approval_channel", "exporter",
                                "tenant_resolver", "widget", "adapter",
                                "policy_engine", "sandbox_runtime"])

    # embed — the sqlite-scale engine embed point (v3.9.1)
    from ._cmd.embed import build_parser as _embed_parser
    _embed_parser(sub)

    p_pgs = plugin_sub.add_parser("sources", help="List registered sources")
    p_pgs.add_argument("--instance-dir", default=None)

    plugin_sub.add_parser("providers", help="List model providers")

    p_pgdoc = plugin_sub.add_parser("doctor", help="Check enabled plugins")
    p_pgdoc.add_argument("--instance-dir", required=True)

    p_pglock = plugin_sub.add_parser("lock", help="Pin plugin versions/digests")
    p_pglock.add_argument("--instance-dir", required=True)

    p_pgin = plugin_sub.add_parser("install", help="Install a plugin locally")
    p_pgin.add_argument("target")

    p_pgconf = plugin_sub.add_parser(
        "conformance", help="Run the plugin API v2 conformance checks")
    p_pgconf.add_argument("target")
    p_pgconf.add_argument("--json", action="store_true")

    p_pgsbom = plugin_sub.add_parser(
        "sbom", help="Emit a CycloneDX-style plugin SBOM")
    p_pgsbom.add_argument("--instance-dir", required=True)
    p_pgsbom.add_argument("--json", action="store_true")

    p_pgver = plugin_sub.add_parser(
        "verify", help="Verify manifests, locks, signatures and config")
    p_pgver.add_argument("--instance-dir", required=True)
    p_pgver.add_argument("--json", action="store_true")

    p_pgrel = plugin_sub.add_parser(
        "reload", help="Validate and reload plugins for an instance")
    p_pgrel.add_argument("--instance-dir", required=True)

    for _qname, _qhelp in (
            ("quarantine", "Quarantine a plugin (kill switch)"),
            ("unquarantine", "Lift a plugin quarantine")):
        _qp = plugin_sub.add_parser(_qname, help=_qhelp)
        _qp.add_argument("name")
        _qp.add_argument("--instance-dir", required=True)

    # compliance — evidence pack (plugins, audit chains, locks, refusal stats)
    p_comp = sub.add_parser(
        "compliance", help="Compliance evidence pack for one instance")
    p_comp.add_argument("--instance-dir", required=True)
    p_comp.add_argument("--json", action="store_true")
    p_comp.add_argument("--legal-hold", choices=["on", "off"], default=None,
                        help="set/clear the audit-retention legal hold marker")
    p_comp.add_argument("--reason", default=None)
    p_comp.add_argument("--by", default=None)

    # validate — check a question/probe call without executing
    p_val = sub.add_parser(
        "validate", help="Validate a question or probe call without executing")
    p_val.add_argument("--instance-dir", required=True)
    p_val.add_argument("--probe", default=None, help="probe name to validate")
    p_val.add_argument("--args", default=None, metavar="JSON",
                       help="probe arguments as JSON")
    p_val.add_argument("--role", default=None,
                       help="validate against an ACL role's view")
    p_val.add_argument("question", nargs="*")

    # missions — agent-loop mission evals
    p_mis = sub.add_parser(
        "missions", help="Run agent-loop mission evals and get metrics")
    p_mis.add_argument("--instance-dir", required=True)
    p_mis.add_argument("--scenario", default=None, metavar="FILE",
                       help="JSON scenario file (list of scenario objects)")
    p_mis.add_argument("--include-write", action="store_true",
                       help="include the write plan->approve->undo mission "
                            "(mutates via the instance's write journal)")
    p_mis.add_argument("--role", default=None,
                       help="run missions against an ACL role's view")

    # agent — durable plan/run/observe/approve agent loops
    p_agent = sub.add_parser(
        "agent", help="Durable plan/run/observe/approve agent loops")
    agent_sub = p_agent.add_subparsers(dest="agent_command")

    def _agent_common(sp):
        sp.add_argument("--instance-dir", required=True)
        sp.add_argument("--role", default=None,
                        help="run against an ACL role's view")

    p_ap = agent_sub.add_parser("plan", help="Create or approve a plan")
    _agent_common(p_ap)
    p_ap.add_argument("--spec", default=None, metavar="JSON|@FILE",
                      help="full plan spec JSON or @FILE")
    p_ap.add_argument("--goal", default=None)
    p_ap.add_argument("--steps", default=None, metavar="JSON|@FILE")
    p_ap.add_argument("--budget", default=None, metavar="JSON|@FILE")
    p_ap.add_argument("--on-failure", choices=["stop", "continue"],
                      default=None)
    p_ap.add_argument("--approve", action="store_true",
                      help="approve the plan after creating it")
    p_ap.add_argument("--by", default=None)
    p_ap.add_argument("--plan-id", default=None,
                      help="show this stored plan instead of creating")
    p_apic = agent_sub.add_parser("plans", help="List stored plans")
    _agent_common(p_apic)

    p_ar = agent_sub.add_parser("run", help="Start a durable loop run")
    _agent_common(p_ar)
    p_ar.add_argument("--plan-id", default=None)
    p_ar.add_argument("--spec", default=None, metavar="JSON|@FILE")
    p_ar.add_argument("--goal", default=None)
    p_ar.add_argument("--steps", default=None, metavar="JSON|@FILE")
    p_ar.add_argument("--budget", default=None, metavar="JSON|@FILE")
    p_ar.add_argument("--on-failure", choices=["stop", "continue"],
                      default=None)
    p_ar.add_argument("--capabilities", default=None, metavar="read,write",
                      help="run capability token scope (write is opt-in)")
    p_ar.add_argument("--agent-id", default=None)
    p_ar.add_argument("--idempotency-key", default=None)
    p_ar.add_argument("--wait", action="store_true",
                      help="wait for the run to finish/stop before printing")

    for _op, _op_help in (("status", "Inspect a run timeline"),
                          ("events", "List a run's events")):
        sp = agent_sub.add_parser(_op, help=_op_help)
        _agent_common(sp)
        sp.add_argument("--run-id", required=True)
        if _op == "events":
            sp.add_argument("--after", type=int, default=0)
    p_aw = agent_sub.add_parser("wait", help="Long-poll a run until terminal")
    _agent_common(p_aw)
    p_aw.add_argument("--run-id", required=True)
    p_aw.add_argument("--timeout-ms", type=int, default=5000)
    p_ac = agent_sub.add_parser("cancel", help="Cancel a run")
    _agent_common(p_ac)
    p_ac.add_argument("--run-id", required=True)
    p_ac.add_argument("--run-token", default=None)
    p_ars = agent_sub.add_parser("resume", help="Resume a stopped/failed run")
    _agent_common(p_ars)
    p_ars.add_argument("--run-id", required=True)
    p_ars.add_argument("--run-token", default=None)
    p_ars.add_argument("--wait", action="store_true")
    p_aap = agent_sub.add_parser("approvals", help="List approval requests")
    _agent_common(p_aap)
    p_aap.add_argument("--status", default=None)
    p_ad = agent_sub.add_parser("decide", help="Approve or reject an approval")
    _agent_common(p_ad)
    p_ad.add_argument("--token", required=True)
    g = p_ad.add_mutually_exclusive_group(required=True)
    g.add_argument("--approve", action="store_true")
    g.add_argument("--reject", action="store_true")
    p_ad.add_argument("--by", default=None)
    p_ad.add_argument("--note", default=None)
    p_ad.add_argument("--wait", action="store_true")
    p_ad.add_argument("--timeout-ms", type=int, default=5000)
    p_at = agent_sub.add_parser(
        "tools", help="Build a task-scoped compact/full tool bundle")
    _agent_common(p_at)
    p_at.add_argument("--names", default=None, metavar="A,B",
                      help="comma-separated probe names (default: all)")
    p_at.add_argument("--detail", choices=["compact", "full"],
                      default="compact")
    p_ax = agent_sub.add_parser("explain",
                                help="Explain a run/plan/approval/refusal id")
    _agent_common(p_ax)
    p_ax.add_argument("--id", dest="ident", required=True)

    # help — detailed catalogue, per command or machine-readable
    p_help = sub.add_parser(
        "help", help="Detailed help for every command, with examples")
    p_help.add_argument("topic", nargs="?", default=None,
                        help="command name, e.g. ask (or mesh.serve)")
    p_help.add_argument("--json", action="store_true",
                        help="machine-readable catalogue with flags/defaults")

    _help.install(sub)
    return ap


def _main():
    _harden_streams()
    try:
        from .instances import ensure_instances_home
        ensure_instances_home()
    except (OSError, ValueError):
        pass
    ap = build_parser()
    a = ap.parse_args()
    if not a.command:
        ap.print_help()
        return

    if a.command == "init":
        from ._cmd import init
        init.run(a)
    elif a.command == "instances":
        from ._cmd import instances as instances_cmd
        raise SystemExit(instances_cmd.run(a) or 0)
    elif a.command == "deploy":
        from ._cmd import deploy
        deploy.run(a)
    elif a.command == "ask":
        from ._cmd import ask
        _rc = ask.run(a)
        if _rc:
            raise SystemExit(_rc)
    elif a.command == "validate":
        from ._cmd import validate as validate_cmd
        _rc = validate_cmd.run(a)
        if _rc:
            raise SystemExit(_rc)
    elif a.command == "missions":
        from ._cmd import missions as missions_cmd
        _rc = missions_cmd.run(a)
        if _rc:
            raise SystemExit(_rc)
    elif a.command == "agent":
        from ._cmd import agent as agent_cmd
        _rc = agent_cmd.run(a)
        if _rc:
            raise SystemExit(_rc)
    elif a.command == "serve":
        if getattr(a, "instance_dir", None) and getattr(a, "instances_dir", None):
            ap.error("serve accepts --instance-dir or --instances-dir, not both")
        elif getattr(a, "instances_dir", None):
            from ._cmd import serve as serve_mod
            serve_mod.run_multi(a)
        else:
            if not a.instance_dir:
                ap.error("serve requires --instance-dir or --instances-dir")
            from ._cmd import serve
            serve.run(a)
    elif a.command == "lint":
        from ._cmd import lint
        lint.run(a)
    elif a.command == "golden":
        from ._cmd import golden
        golden.run(a)
    elif a.command == "truth":
        from ._cmd import truth
        truth.run(a)
    elif a.command == "invariants":
        from ._cmd import invariants
        invariants.run(a)
    elif a.command == "shapes":
        from ._cmd import shapes
        shapes.run(a)
    elif a.command == "eval":
        from ._cmd import eval as eval_cmd
        eval_cmd.run(a)
    elif a.command == "redteam":
        from ._cmd import redteam
        raise SystemExit(redteam.run(a) or 0)
    elif a.command == "online":
        from ._cmd import online
        raise SystemExit(online.run(a) or 0)
    elif a.command == "calibrate":
        from ._cmd import calibrate
        _rc = calibrate.run(a)
        if _rc:
            raise SystemExit(_rc)
    elif a.command == "gaps":
        from ._cmd import gaps
        gaps.run(a)
    elif a.command == "feedback":
        from ._cmd import feedback
        feedback.run(a)
    elif a.command == "mothball":
        from ._cmd import mothball
        mothball.run(a)
    elif a.command == "drift":
        from ._cmd import drift
        drift.run(a)
    elif a.command == "transfer":
        from ._cmd import transfer
        transfer.run(a)
    elif a.command == "shadow":
        from ._cmd import shadow
        shadow.run(a)
    elif a.command == "browser":
        from ._cmd import browser
        browser.run(a)
    elif a.command == "snapshot":
        from ._cmd import snapshot
        snapshot.run(a)
    elif a.command == "slo":
        from ._cmd import slo
        slo.run(a)
    elif a.command == "fleet":
        from ._cmd import fleet
        fleet.run(a)
    elif a.command == "badge":
        from ._cmd import badge
        badge.run(a)
    elif a.command == "synonyms":
        from ._cmd import synonyms
        synonyms.run(a)
    elif a.command == "temporal":
        from ._cmd import temporal
        raise SystemExit(temporal.run(a) or 0)
    elif a.command == "pi":
        from ._cmd import pi
        raise SystemExit(pi.run(a) or 0)
    elif a.command == "embed":
        from ._cmd import embed as embed_cmd
        embed_cmd.run(a)
    elif a.command == "doctor":
        from ._cmd import doctor
        raise SystemExit(doctor.run(a) or 0)
    elif a.command == "nah":
        from ._cmd import nah as nah_cmd
        raise SystemExit(nah_cmd.run(a) or 0)
    elif a.command == "roles":
        from ._cmd import roles
        raise SystemExit(roles.run(a) or 0)
    elif a.command == "watch":
        from ._cmd import watch
        raise SystemExit(watch.run(a) or 0)
    elif a.command == "actuate":
        from ._cmd import actuate
        raise SystemExit(actuate.run(a) or 0)
    elif a.command == "writes":
        from ._cmd import writes as writes_cmd
        raise SystemExit(writes_cmd.run(a) or 0)
    elif a.command == "plan":
        from ._cmd import plan
        raise SystemExit(plan.run(a) or 0)
    elif a.command == "confirm":
        from ._cmd import confirm
        raise SystemExit(confirm.run(a) or 0)
    elif a.command == "metrics":
        from ._cmd import metrics as metrics_cmd
        raise SystemExit(metrics_cmd.run(a) or 0)
    elif a.command == "backup":
        from ._cmd import backup
        raise SystemExit(backup.run(a) or 0)
    elif a.command == "restore":
        from ._cmd import restore
        raise SystemExit(restore.run(a) or 0)
    elif a.command == "migrate":
        from ._cmd import migrate
        raise SystemExit(migrate.run(a) or 0)
    elif a.command == "flow":
        from ._cmd import flow
        raise SystemExit(flow.run(a) or 0)
    elif a.command == "cdc":
        from ._cmd import cdc
        raise SystemExit(cdc.run(a) or 0)
    elif a.command == "build":
        from ._cmd import build
        raise SystemExit(build.run(a) or 0)
    elif a.command == "openapi":
        from ._cmd import openapi
        openapi.run(a)
    elif a.command == "spec":
        from ._cmd import spec
        raise SystemExit(spec.run(a) or 0)
    elif a.command == "extend":
        from ._cmd import extend
        raise SystemExit(extend.run(a) or 0)
    elif a.command == "autopilot":
        from ._cmd import autopilot
        raise SystemExit(autopilot.run(a) or 0)
    elif a.command == "diff":
        from ._cmd import diff
        diff.run(a)
    elif a.command == "scrub":
        from ._cmd import scrub
        raise SystemExit(scrub.run(a))
    elif a.command == "audit":
        from ._cmd import audit
        _rc = audit.run(a)
        if _rc:
            raise SystemExit(_rc)
    elif a.command == "mesh":
        if getattr(a, "mesh_cmd", None) == "gossip-push":
            from .loop import cluster_gaps, export_fingerprints, gossip_push
            blob = _gossip_blob(a)
            transport = _gossip_transport(a)
            peers = [p.strip() for p in (a.peers or "").split(",")
                     if p.strip()]
            report = gossip_push(transport, blob, peers, origin=a.origin)
            print(json.dumps(report, indent=2))
            raise SystemExit(0)
        if getattr(a, "mesh_cmd", None) == "gossip-pull":
            from .loop import gossip_collect
            state = gossip_collect(a.inbox)
            print(json.dumps(state, indent=2, ensure_ascii=False))
            raise SystemExit(0)
        from ._cmd import mesh
        raise SystemExit(mesh.run(a))
    elif a.command == "door":
        from ._cmd import door
        raise SystemExit(door.run(a))
    elif a.command == "reason":
        from ._cmd import reason
        raise SystemExit(reason.run(a))
    elif a.command == "docs":
        import neuralosd as _mod
        print(_mod.docs(getattr(a, "topic", None)))
    elif a.command == "sidecar":
        from .provision import main as sidecar_main
        raise SystemExit(sidecar_main(
            (["--setup"] if a.setup else [])
            + (["--status"] if a.status else [])
            + ["--with", a.packages, "--python", a.python]
            + (["--force"] if a.force else [])))
    elif a.command == "version":
        import neuralosd

        from .update import install_kind
        if getattr(a, "json", False):
            print(json.dumps({"version": neuralosd.__version__,
                              "install": install_kind()}, indent=2))
        else:
            print(neuralosd.__version__)
    elif a.command == "update":
        from ._cmd import update
        raise SystemExit(update.run(a))
    elif a.command == "plasma":
        from ._cmd import plasma as plasma_cmd
        raise SystemExit(plasma_cmd.run(a))
    elif a.command == "plugin":
        from ._cmd import plugin as plugin_cmd
        raise SystemExit(plugin_cmd.run(a))
    elif a.command == "compliance":
        from ._cmd import compliance as compliance_cmd
        raise SystemExit(compliance_cmd.run(a))
    elif a.command == "help":
        from . import help as _help
        raise SystemExit(_help.run(a))
    elif a.command == "backends":
        from .backends import available_backends
        av = available_backends()
        print("Sandbox backends:")
        for _name in ("boxlite", "msb"):
            _ok = av.get(_name, False)
            _mark = "available" if _ok else "not installed"
            print(f"  {_name:<8} [{_mark}]")
        print("\nBoth use the same probe contract. Switch by configuration.")
        if not any(av.values()):
            print("\nInstall one:  pip install 'neuralosd[boxlite]'  or  "
                  "pip install 'neuralosd[msb]'")


def main():
    """CLI entry point; turns a nah boundary block into a clean error."""
    try:
        return _main()
    except Exception as exc:                     # noqa: BLE001
        # Import lazily so CLI startup never depends on nah.
        from .nah import NahBlocked
        if isinstance(exc, NahBlocked):
            print(f"error: {exc}", file=sys.stderr)
            raise SystemExit(1)
        raise


if __name__ == "__main__":
    main()

"""The router — formalized ask pipeline (library form of the verified ask.py).

normalize -> retrieve top-K -> deterministic fast path -> calibration gate ->
model fallback (results-gated) -> guardrails -> emit -> audit -> cache.

Failure contract: raises NoResults when nothing was produced — callers map
that to exit 2 / HTTP 422. function_calls is never read (needle 3.0.3 leaves
it empty even on success); results are the only gate.
"""
import base64
import collections
import contextvars
import copy
import datetime as _dt
import hashlib
import json
import os
import re
import socket
import sys
import threading
import time
import uuid
from contextvars import ContextVar
from typing import Any, Callable, Dict, List, Optional

from .oracles import (check_answer, error_message, extract_answer,
                      results_error_message)
from .probe import (InvalidArgumentsError, ProbeMeta, extract_reserved_metadata,
                    iso8601, iso8601_timestamp, parse_iso8601, utc_now,
                    utc_now_iso, freshness_from_days, _resolve_tz,
                    _iso_with_offset)

# The ask cache is an OPTIMISATION: exceeding this only costs a
# re-computation, never correctness. Long-lived instances must not grow it
# without bound (see _cache_store).
CACHE_MAX = 500

# Every probe's docstring promises "results must be small (row cap)", and
# until 3.11.0 nothing enforced it: a probe that returned 50k rows shipped
# all of them in the envelope, over HTTP and into the on-device model's
# context. The cap is applied to the ANSWER (after masking, before caching),
# so every surface — CLI, HTTP, MCP, mesh — inherits it. A truncated answer
# carries `truncated` in its envelope: capped must never look complete.
DEFAULT_MAX_ROWS = 200


def _max_rows(config=None):
    """The row cap: NEURALOSD_MAX_ROWS, then router.json `max_rows`."""
    raw = os.environ.get("NEURALOSD_MAX_ROWS")
    if raw is None or str(raw).strip() == "":
        raw = (config or {}).get("max_rows", DEFAULT_MAX_ROWS)
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_MAX_ROWS


ROW_KEYS = frozenset({"rows", "items", "records", "results"})

# A row cap alone does not bound an answer: 200 rows of long strings can still
# be tens of megabytes, and only `serve` has an output ceiling. The byte cap
# trims row lists until the serialized answer fits, and says so.
DEFAULT_MAX_RESULT_BYTES = 1 << 20


def _max_result_bytes(config=None):
    raw = os.environ.get("NEURALOSD_MAX_RESULT_BYTES")
    if raw is None or str(raw).strip() == "":
        raw = (config or {}).get("max_result_bytes",
                                 DEFAULT_MAX_RESULT_BYTES)
    try:
        return max(0, int(raw))       # 0 disables the byte ceiling
    except (TypeError, ValueError):
        return DEFAULT_MAX_RESULT_BYTES


DEFAULT_RESULT_CACHE_MAX = 256


def _max_result_cache(config=None):
    raw = os.environ.get("NEURALOSD_RESULT_CACHE_MAX")
    if raw is None or str(raw).strip() == "":
        raw = (config or {}).get("result_cache_max",
                                 DEFAULT_RESULT_CACHE_MAX)
    try:
        return max(0, int(raw))       # 0 disables the probe-result cache
    except (TypeError, ValueError):
        return DEFAULT_RESULT_CACHE_MAX


DEFAULT_PROBE_TIMEOUT_S = 60.0


def _probe_timeout(config=None):
    """Per-probe execution timeout in seconds (0 disables)."""
    raw = os.environ.get("NEURALOSD_PROBE_TIMEOUT_S")
    if raw is None or str(raw).strip() == "":
        raw = (config or {}).get(
            "probe_timeout_s",
            (config or {}).get(
                "probe_timeout",
                (config or {}).get("timeout_s", DEFAULT_PROBE_TIMEOUT_S)))
    try:
        value = float(raw)
        return max(0.0, value)
    except (TypeError, ValueError):
        return DEFAULT_PROBE_TIMEOUT_S


class ProbeTimeoutError(Exception):
    """A probe function exceeded its per-probe execution timeout."""

    def __init__(self, probe_name, timeout_s):
        self.probe_name = probe_name
        self.timeout_s = float(timeout_s)
        super().__init__(f"probe {probe_name} timed out after "
                         f"{self.timeout_s:g}s")


# Files that are runtime scaffolding, not probe code; edits to them do not
# change what a probe returns. Backup/temp/cache files are always excluded.
_CODE_SKIP_FILES = frozenset({
    "_pump.py", "_selftest.py", "_start.py", "_channel_probe.py",
})
_CODE_SKIP_DIRS = frozenset({"__pycache__", ".git", ".agentic", "tests",
                             "node_modules"})


def _code_source_files(instance_dir: str):
    """Sorted (relpath, abspath) of instance Python sources for code_hash."""
    if not instance_dir or not os.path.isdir(instance_dir):
        return []
    root = os.path.abspath(instance_dir)
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _CODE_SKIP_DIRS and not d.startswith("."))
        for name in sorted(filenames):
            if not name.endswith(".py"):
                continue
            if name in _CODE_SKIP_FILES:
                continue
            if (".bak" in name or name.endswith((".orig", ".tmp", "~"))
                    or name.startswith(".#")):
                continue
            full = os.path.join(dirpath, name)
            if not os.path.isfile(full):
                continue
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            found.append((rel, full))
    found.sort(key=lambda x: x[0])
    return found


def _code_fingerprint(instance_dir: str) -> str:
    """sha256 over sorted *.py sources in the instance dir (edit -> new hash)."""
    h = hashlib.sha256()
    for rel, full in _code_source_files(instance_dir):
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        try:
            with open(full, "rb") as fh:
                data = fh.read()
        except OSError:
            continue
        h.update(data)
        h.update(b"\0")
    return h.hexdigest()


def _cap_result_bytes(results, limit, truncations=None):
    """Trim row lists until the serialized answer fits `limit` bytes.

    Runs AFTER the row cap and masking (masking changes string lengths), so
    the measurement is what a client actually receives. Binary search on the
    prefix, not a one-row-at-a-time loop: a 10 MB answer costs a handful of
    serializations, not thousands. `truncated["bytes"]` records the size
    before and after, so a byte-trimmed answer never looks complete.
    """
    trunc = truncations if truncations is not None else {}

    def size(value):
        return len(json.dumps(value, default=str,
                              ensure_ascii=False).encode("utf-8"))

    if not limit or limit <= 0:
        return results, trunc
    total = size(results)
    if total <= limit:
        return results, trunc

    def shrink(items, make):
        lo, hi, best = 1, len(items) - 1, 0
        while lo <= hi:
            mid = (lo + hi) // 2
            if size(make(items[:mid])) <= limit:
                best, lo = mid, mid + 1
            else:
                hi = mid - 1
        return make(items[:best]) if best else make(items[:1])

    for _ in range(10):
        if isinstance(results, list) and len(results) > 1:
            results = shrink(results, lambda kept: kept)
            break
        target_key = None
        if isinstance(results, dict):
            for key, value in results.items():
                if isinstance(value, list) and len(value) > 1 \
                        and str(key).lower() in ROW_KEYS:
                    target_key = key
                    break
        if target_key is None:
            break
        results = shrink(
            results[target_key],
            lambda kept, k=target_key: {**results, k: kept})
        if size(results) <= limit:
            break
    trunc["bytes"] = {"bytes_total": total, "bytes_returned": size(results)}
    return results, trunc


def _cap_result_rows(results, limit):
    """Truncate row lists in an answer; return (capped, truncations).

    A TOP-LEVEL list is rows. A list inside a digest dict is rows too when the
    key names one (`rows`, `items`, `records`, `results`) — the router wraps a
    single dict result in a one-row list, so each such row is walked as well.
    Any other nested list is part of a structured answer (a month series, a
    schedule) and is left alone: silently shortening it would corrupt a digest
    rather than protect a context.
    """
    truncations = {}

    def walk_dict(d, prefix):
        out = dict(d)
        for key, value in d.items():
            if isinstance(value, list) and len(value) > limit \
                    and str(key).lower() in ROW_KEYS:
                out[key] = value[:limit]
                truncations[f"{prefix}{key}"] = {
                    "rows_total": len(value), "rows_returned": limit}
        return out

    if isinstance(results, list):
        # The router wraps a single dict result in a one-row list; name its
        # truncations plainly ("rows"), and index them only when there really
        # are several rows.
        prefix = "" if len(results) == 1 else None
        kept = [walk_dict(item, prefix if prefix is not None else f"[{i}].")
                if isinstance(item, dict) else item
                for i, item in enumerate(results[:limit])]
        if len(results) > limit:
            truncations["rows"] = {"rows_total": len(results),
                                   "rows_returned": limit}
        return kept, truncations
    if isinstance(results, dict):
        return walk_dict(results, ""), truncations
    return results, truncations

# Only pure function words are stopped. Intent-bearing words (how, many,
# much, show, list, count, top, best) are PRESERVED so that phrase
# specificity survives — "how many rows" must not collapse to "rows".
STOP = set("the a an of in on for to and or is are was were what which who "
           "me give all with their from by at it its do does did "
           "i we you this that those these there have has had more than one not "
           "use between during along per into over under about".split())

# Key-NAME hints: a field literally called `email` is masked whatever it holds.
PII_HINTS = ("email", "e-mail", "phone", "mobile", "ssn", "iban", "tax_id",
             "passport", "password", "passwd", "pwd", "pin", "token", "secret",
             "api_key", "apikey", "api-key", "authorization", "auth_token",
             "credential", "private_key", "access_key", "session_id",
             "cookie", "cvv", "card_number", "account_number")

# Key-name matching alone is trivially bypassed: a password stored under a key
# called "notes" is still a password. These match the VALUE's shape instead.
SECRET_PATTERNS = (
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}")),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[aboprs]-[A-Za-z0-9-]{10,}\b")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("bearer", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}", re.I)),
    # scheme://user:password@host — a connection string leaked into an error
    ("conn_string", re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.]*://[^\s:/@]+:[^\s:@/]+@")),
)

# Off by default: long hex is ALSO what every hash column in your data looks
# like, so masking it unconditionally would destroy legitimate answers.
# Opt in with NEURALOSD_MASK_AGGRESSIVE=1 when auditing a suspected leak.
AGGRESSIVE_PATTERNS = (
    ("long_hex", re.compile(r"\b[0-9a-fA-F]{32,}\b")),
)

# Value shapes that are PII rather than credentials. Applied at STORAGE time
# only. An email in a RESPONSE may be exactly the answer that was asked for
# ("list customers by email"), so masking it there would be over-redaction; but
# it has no business sitting in an append-only audit log forever.
PII_VALUE_PATTERNS = (
    ("email", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    ("phone", re.compile(
        r"(?<!\d)(?:\+\d{1,3}[ -]?)?(?:\(\d{3}\)[ -]?|\d{3}[ -])\d{3}[ -]\d{4}(?!\d)")),
)

MASKED = "***masked***"

# Words that carry INTENT but no SUBJECT. A question built mostly from these
# ("how many X exist") can match any probe whose trigger starts the same way,
# which is exactly how a confident wrong answer used to be chosen. Coverage is
# measured over what remains after these are removed.
#
# Kept as WORDS here and stemmed into GENERIC_INTENT with `tokens()` below:
# the gate compares STEMS, so a plural written straight into the set was dead
# text — "status" (-> "statu"), "exists" (-> "exist") and "cheers" (->
# "cheer") never matched the token they were meant to neutralise, which turned
# ordinary phrasing into "unknown domain noun" refusals.
_GENERIC_INTENT_WORDS = """
    how many much show list give tell me find get what which who where when
    top best most least first last sample example preview all any
    are is there exist exists please number status break down
    some few several couple
    kindly thanks thank pls plz asap quickly quick just simply briefly hey hi
    hello ok okay cheers
"""

# Status and time QUALIFIERS. If the question carries one and the winning
# probe's vocabulary does not, the answer will silently ignore it - "how many
# work orders are blocked" answered with an open count is a wrong answer that
# looks right. Checked against the winner's STRONG vocabulary only: a
# description that merely mentions "closed" is not a closed-filter.
# Imperative ACTION verbs. neuralosd is read-only: it cannot play, erase,
# delete or execute anything. When a question OPENS with one of these and no
# probe claims the verb, the honest answer is "that is an action, not a
# question I can answer" - not the nearest data that happens to match. Checked
# on the FIRST word only (imperative form) to keep the false-refusal surface
# minimal; the verb must also be unknown to every probe, so a probe named
# play_logs would still answer play-related questions.
def action_intent_reason(normalized, menu_vocab):
    """'action_intent' when the question opens with an imperative verb the menu
    does not know: the user asked for an ACTION, not for data.

    Shared by the gate AND the floor-miss path — a destructive question that
    scores nothing lexically must still be reported as action_intent rather
    than degrading into a bland "no_probe_matches".
    """
    first = (normalized or "").split()[:1]
    if first and first[0] in ACTION_VERBS and first[0] not in menu_vocab:
        return "action_intent"
    return None


ACTION_VERBS = ("play", "erase", "delete", "remove", "drop", "wipe", "purge",
                "send", "execute", "restart", "shutdown", "kill", "exploit",
                "deploy", "cancel", "stop", "start", "terminate", "reboot",
                "isolate", "block", "unblock", "quarantine", "revoke",
                "rotate", "disable", "enable")

QUALIFIERS = ("blocked", "overdue", "rejected", "closed", "resolved",
              "pending", "escalated", "cancelled", "archived", "on hold",
              "last week", "last month", "last year", "this week",
              "this month", "yesterday", "today", "unassigned")


def _envf(name, default):
    """Float from the environment, or the default."""
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _router_config(instance_name, config_dir=None):
    """Per-instance router thresholds from router.json, if present.

    Written by `neuralosd calibrate` after fitting floor/margin against the
    golden and trap banks, so an operator's chosen operating point survives
    restarts without environment variables.

    Resolution order: the instance directory first (config_dir — where
    `calibrate` writes), then the process cwd (legacy behaviour). E7: this
    used to be CWD-ONLY, so the same instance answered differently
    depending on which directory the CLI happened to start in — the
    binary-vs-wheel divergence reported on v2.9.10 was exactly this: one
    invocation ran with cwd=instance (floor 15 honoured, weak question
    refused), the other from elsewhere (floor fell back to the default 3.0
    and the same weak question was ANSWERED). The calibrated thresholds
    are a property of the instance, not of the shell.
    """
    candidates = []
    instance_scoped = set()
    if config_dir:
        for name in (f"{instance_name}.router.json", "router.json"):
            path = os.path.join(config_dir, name)
            candidates.append(path)
            instance_scoped.add(path)
    candidates.append(f"{instance_name}.router.json")
    candidates.append("router.json")
    for candidate in candidates:
        if not os.path.isfile(candidate):
            continue
        try:
            with open(candidate, encoding="utf-8") as fh:
                d = json.load(fh)
            if not isinstance(d, dict):
                raise ValueError("top level is not a JSON object")
            return d
        except (ValueError, OSError) as exc:
            # F9: an instance's OWN calibrated config that exists but cannot
            # be read is not "absent". Silently falling through to the cwd
            # (or to defaults) answered with a different operating point
            # than the operator configured — the E7 class of divergence,
            # reintroduced through corruption instead of cwd.
            if candidate in instance_scoped:
                raise SystemExit(
                    f"error: {candidate} exists but cannot be read as a "
                    f"router config ({exc}) — refusing to fall back to "
                    f"another directory's thresholds. Fix or remove it.")
            # Legacy cwd candidates stay tolerant: a stray router.json in
            # whatever directory the process started in must not break it.
    return {}

# Arg names whose enum values are MEASURES, not filters. A measure named in a
# question ("sales") is normal. A categorical FILTER named in a question that
# nothing consumed ("Western Europe") means the answer silently ignored it.
MEASURE_ARG_NAMES = {"measure", "metric", "column", "field", "value", "agg"}


def _aggressive():
    return os.environ.get("NEURALOSD_MASK_AGGRESSIVE", "").lower() in ("1", "true", "yes")


class NoResults(Exception):
    def __init__(self, envelope):
        self.envelope = envelope
        super().__init__(envelope.get("error", "no results produced"))


class ArgOutOfRange(Exception):
    """An argument's value fell outside its declared range.

    Never clamp. Silently coercing `user 999` to the maximum returned a
    DIFFERENT user's record than the one that was asked for — a substitution,
    which is worse than a refusal.
    """

    def __init__(self, argname, value, lo, hi):
        self.argname, self.value, self.lo, self.hi = argname, value, lo, hi
        super().__init__(
            f"{argname}={value} is outside the supported range ({lo}..{hi}) — "
            f"widen the argument's min/max to accept it")


def _strip_plural(tokens):
    """'clinics' -> 'clinic'. Scoring is exact-token, so a plural question
    word gave the RIGHT probe zero overlap while a generic 'how many' prefix
    scored full marks - the router then answered from the wrong probe and the
    gate could only refuse. Normalising plurals here applies everywhere the
    tokens are compared (scoring, coverage, ambiguity)."""
    return {t[:-1] if len(t) > 3 and t.endswith("s") else t for t in tokens}


def tokens(text):
    return _strip_plural(set(re.findall(r"[a-z0-9_]+", str(text).lower())) - STOP)


# Every documented filler word, in the STEM form the gate actually compares.
GENERIC_INTENT = frozenset().union(
    *(tokens(w) for w in _GENERIC_INTENT_WORDS.split()))

# ── the refusal-gate contract, versioned ────────────────────────────────────
# GATE_VERSION names the SEMANTICS of a refusal, not the wording of any one
# message. Two instances may only trust each other's refusals (and only reason
# about each other's answers) when they speak the same gate version: a v2 gate
# that refuses for a reason a v1 caller has never heard of would be read as an
# answer-shaped absence. Bump it whenever the reason vocabulary or the
# answered/refused decision rule changes.
# 3.11.0 adds `invalid_arguments` to the vocabulary WITHOUT a version bump.
# It is an additive token on a path that previously produced no refusal at
# all (a TypeError surfaced as data), so no v1 decision changes; a consumer
# that does not know the token still sees a well-formed refusal envelope with
# `results: null`, never an answer. The shared cross-implementation fixture
# (tests/fixtures/refusal_gate.json) stays at v1 for the same reason — the
# F8 precedent (below) added three reasons the same way.
GATE_VERSION = 1

# The bare tokens a refusal may carry. Kept next to GATE_VERSION so the two
# cannot drift: a new reason without a version bump is a wire break.
REFUSAL_REASONS = frozenset({
    "action_intent", "args_not_extractable", "no_probe_matches",
    "stale_data",
    "low_coverage", "dropped_filter", "out_of_range", "no_results",
    "model_abstained", "invalid_arguments",
    # F8: these three have been returned by Router._gate_decide and written
    # to ask_audit.jsonl since the calibrated gate shipped, but were missing
    # from the declared vocabulary — a consumer validating a refusal against
    # this set saw a real gate refusal as an unknown token. Adding them
    # corrects the declaration; it introduces no new semantics, so
    # GATE_VERSION stays 1.
    "below_floor", "ambiguous", "comparative",
    # Write probes (v3.11.14): a write is a refusal-first capability. These
    # are bare tokens a client can branch on, added with the write path; the
    # gate itself is unchanged, so GATE_VERSION stays 1.
    "write_refused", "write_frozen", "write_capped", "write_duplicate",
    "write_unplanned", "write_illegal", "write_not_reversible",
    "write_no_target", "write_journal_corrupt", "write_expired",
    "write_amount", "write_rate_limited", "preflight_failed",
    "write_failed", "write_ticket_required",
    # 3.12.0 fail-closed plugin controls: a broken plugin refuses rather than
    # silently allowing the request through.
    "plugin_error", "plugin_error:policy", "plugin_error:validate_args",
    "plugin_validator_error", "policy_error", "policy_engine_error",
    "plugin_transform_failed",
})

# ── audit provenance ──────────────────────────────────────────────────────────
# Every audit row is stamped with WHO asked: a live user ("user", the
# default), the health-check tick ("watchdog"), or a self-test replay
# ("golden" / "trap"). The refusal SLO must measure USERS — a fleet that
# replays its golden bank through the same router otherwise multiplies the
# human denominator several-fold and the "user refusal rate" quietly becomes
# a bank-replay rate. The stamp rides a ContextVar so a threaded HTTP server
# (ThreadingHTTPServer) isolates per-request sources without a lock, and so
# `service.py` can wrap one endpoint without touching Router's signature.
#
# Producers:
#   user     — the default; also assumed for legacy rows with no stamp
#   watchdog — the /ready health tick (it runs a real probe ask)
#   golden   — `neuralosd golden` / `truth` bank replays (positive items)
#   trap     — the same replays, for items that expect a refusal
#   serve    — a /ask served over HTTP (multi-instance + service)
_AUDIT_SOURCE: ContextVar = ContextVar("neuralosd_audit_source", default=None)

# Which plugin a probe/call belongs to. Set around plugin execution so every
# audit row names the plugin, its version and its digest.
_PLUGIN_CONTEXT: ContextVar = ContextVar("neuralosd_plugin", default=None)


class plugin_context:
    """Stamp audit rows written inside the block with plugin provenance."""

    def __init__(self, plugin: str, version: str = "", digest: str = ""):
        self._value = {"plugin": plugin, "plugin_version": version,
                       "plugin_digest": digest}
        self._token = None

    def __enter__(self):
        self._token = _PLUGIN_CONTEXT.set(self._value)
        return self._value

    def __exit__(self, *exc):
        _PLUGIN_CONTEXT.reset(self._token)
        return False

# Which ledger rows are written to. Request-scoped, so a self-test replay in
# one thread cannot divert a concurrent USER ask into the self-test file.
_AUDIT_FILE: ContextVar = ContextVar("neuralosd_audit_file", default=None)


class audit_ledger:
    """Send every audit row written inside the block to ``path``.

    Request-scoped (ContextVar), unlike the old process-wide assignment to
    ``router.audit_file`` which, on a ThreadingHTTPServer, let a golden run
    capture another request's user row.
    """

    def __init__(self, path: str):
        self._path = path
        self._token = None

    def __enter__(self):
        self._token = _AUDIT_FILE.set(self._path)
        return self._path

    def __exit__(self, *exc):
        _AUDIT_FILE.reset(self._token)
        return False


class audit_source:
    """Context manager stamping every audit row written inside the block.

        with audit_source("watchdog"):
            inst.ask(hc_question)   # row: "source": "watchdog"

    Nesting is a bug (the inner block wins and the outer is forgotten), but
    that cannot happen with the producers above — none nest. Restores the
    previous value on exit, however the block leaves (exception-safe).
    """

    def __init__(self, name: str):
        self._name = name
        self._token = None

    def __enter__(self):
        self._token = _AUDIT_SOURCE.set(self._name)
        return self

    def __exit__(self, *exc):
        _AUDIT_SOURCE.reset(self._token)
        return False


# Extra attribution an agent surface stamps on every audit row: which agent,
# which session, which run. Additive only — a key the row already carries
# wins, so this can never rewrite the ask's own question/probe/refusal
# fields. Kept separate from `source` so the SLO vocabulary does not grow
# one token per harness.
_AUDIT_FIELDS: ContextVar = ContextVar("neuralosd_audit_fields", default=None)


class audit_fields:
    """Context manager adding agent/session/run attribution to audit rows.

        with audit_fields(agent_id="planner", session_id="s-7"):
            inst.ask("how many rows")   # row also carries agent_id/session_id
    """

    def __init__(self, **fields):
        self._fields = {k: v for k, v in fields.items() if v is not None}
        self._token = None

    def __enter__(self):
        self._token = _AUDIT_FIELDS.set(self._fields)
        return self

    def __exit__(self, *exc):
        _AUDIT_FIELDS.reset(self._token)
        return False


# Per-request PII policy. An ACL may let one agent see emails and deny them
# to another; the instance default is only the default. Storage masking is
# deliberately NOT overridable: an agent that may read PII still must not
# write it into the append-only audit log.
_PII_POLICY: ContextVar = ContextVar("neuralosd_pii_policy", default=None)


class pii_policy:
    """Context manager overriding the instance's response PII masking."""

    def __init__(self, enabled: bool):
        self._enabled = bool(enabled)
        self._token = None

    def __enter__(self):
        self._token = _PII_POLICY.set(self._enabled)
        return self

    def __exit__(self, *exc):
        _PII_POLICY.reset(self._token)
        return False


WRITE_ACTION_VERBS = frozenset("""
add approve archive assign block cancel close create deactivate delete
deploy disable enable escalate execute export grant import invite isolate
move open pay post provision purge quarantine release remove reopen reset
restore revoke rotate run send set submit suspend trigger unassign update
""".split())


READ_STARTS = frozenset("""
how what which who whom whose when where why find list show count tell get
give is are was were do does did can't isn't
""".split())


def action_shaped(text: str) -> bool:
    """Is the question an instruction, not a lookup?

    A wh-word / find / list / show / count opening makes it a READ no matter
    what verb follows ("how many users can I create?" is a lookup). Otherwise
    an action verb in the first five words makes it an action — which keeps
    polite forms ("can you tell me to create user") working. This is the guard
    that stops a read question reaching a write probe by trigger overlap.
    """
    words = re.findall(r"[a-z]+", str(text).lower())
    if not words or words[0] in READ_STARTS:
        return False
    return any(word in WRITE_ACTION_VERBS for word in words[:5])


def score_probe(meta: ProbeMeta, q_tokens):
    # The probe's own tokens are STATIC (triggers, name, description) and
    # were re-tokenized on every ask — 35 probes x ~10 triggers is a few
    # hundred regex passes per question. Cache them ON the meta object: a
    # menu edit produces a fresh ProbeMeta, so the cache cannot go stale.
    cached = getattr(meta, "_lex_tokens", None)
    if cached is not None:
        trig_tokens, name_tokens, desc_tokens = cached
    else:
        trig_tokens = [tokens(trig) for trig in meta.triggers]
        name_tokens = tokens(meta.name.replace("_", " "))
        desc_tokens = tokens(meta.description)
        try:
            meta._lex_tokens = (trig_tokens, name_tokens, desc_tokens)
        except Exception:  # noqa: BLE001 — a frozen meta just skips the cache
            pass
    # The BEST single trigger match dominates, so a probe with one exact
    # phrase beats a probe with many partially-overlapping triggers.
    # (e.g. "how many rows" -> row_count, not list_rows.)
    overlaps = [len(q_tokens & tt) for tt in trig_tokens]
    best = max(overlaps, default=0)
    s = 4.0 * best
    # Breadth = DISTINCT question tokens any trigger covers, not the sum of
    # per-trigger overlaps. sum(overlaps) made the score grow with the NUMBER
    # of near-duplicate triggers, so a probe with 22 variants of
    # "<qualifier> detections" outranked a probe whose single trigger was the
    # question verbatim ("are detections increasing" -> wrong probe).
    # Distinct coverage is bounded by the question length and therefore
    # cannot be gamed by adding synonyms. ("how many rows" -> row_count,
    # the case the best-term comment below cites, still holds: best is
    # untouched.)
    covered_by_any = set()
    for tt in trig_tokens:
        covered_by_any |= (q_tokens & tt)
    s += 1.0 * len(covered_by_any)
    s += 1.0 * len(q_tokens & name_tokens)
    s += 0.3 * len(q_tokens & desc_tokens)
    # EXACT PHRASE bonus: a trigger the question fully covers. Plural
    # normalisation made token overlaps coarse - "top genres" now matches a
    # probe merely mentioning "genre" as strongly as the probe triggered by
    # the phrase "top genres". A fully-covered trigger is the strongest lexical
    # evidence there is, so it is rewarded in proportion to its specificity.
    covered = [len(tt) for tt in trig_tokens if tt and tt <= q_tokens]
    if covered:
        s += 5.0 * max(covered)
    return s


def _mask_value(v):
    """Mask secrets by SHAPE, whatever the key is called."""
    if not isinstance(v, str):
        return v
    for _name, pat in SECRET_PATTERNS:
        v = pat.sub(MASKED, v)
    if _aggressive():
        for _name, pat in AGGRESSIVE_PATTERNS:
            v = pat.sub(MASKED, v)
    return v


def _mask_storage_value(v):
    """Credentials by shape, plus PII by shape — for records going to disk."""
    v = _mask_value(v)
    if not isinstance(v, str):
        return v
    for _name, pat in PII_VALUE_PATTERNS:
        v = pat.sub(MASKED, v)
    return v


def _key_tokens(name):
    return [t for t in re.split(r"[^a-z0-9]+", str(name).lower()) if t]


def _is_secret_key(k) -> bool:
    """Token match, not substring: `shipping` and `mapping_count` contain
    "pin" but are not PINs, and masking them destroyed real business data."""
    if not isinstance(k, str):
        return False
    tokens = _key_tokens(k)
    if not tokens:
        return False
    for hint in PII_HINTS:
        ht = _key_tokens(hint)
        if not ht:
            continue
        if len(ht) == 1:
            if ht[0] in tokens:
                return True
        else:
            for i in range(len(tokens) - len(ht) + 1):
                if tokens[i:i + len(ht)] == ht:
                    return True
    return False


def _mask_scalar_under_key(v):
    """A secret key's value is masked whatever its TYPE.

    The old code only masked `isinstance(v, str)`, so `{"password": 12345678}`
    and `{"pin": 4321}` went to disk and to the response in clear — a numeric
    PIN is not less of a secret than a textual password.
    """
    if v is None or isinstance(v, bool):
        return v
    # bytes, Decimal, UUID, date, ... are no less secret than str or int.
    # Containers never reach here (the caller masks them element-wise).
    return MASKED


def _mask_all_leaves(v):
    """Mask every scalar inside a CONTAINER that sits under a secret key.

    `{"password": {"hint": "my dog", "value": "hunter2"}}` used to keep the
    inner value: the key-hint rule only applied to string leaves, and the inner
    keys ("hint", "value") are not hint words. Once a key is declared secret,
    everything under it is secret.
    """
    if isinstance(v, dict):
        return {k: _mask_all_leaves(vv) for k, vv in v.items()}
    if isinstance(v, list):
        return [_mask_all_leaves(vv) for vv in v]
    if v is None or isinstance(v, bool):
        return v
    return MASKED


def refusal_body(exc):
    """The HTTP body for a refusal: the ENVELOPE, not a status string.

    A 422 that says only "no results produced" throws away the gate's reason at
    the exact boundary where a client has to act on it — "that subject is not
    in this instance" (rephrase), "you asked for a filter I would have had to
    drop" (the data is here, the filter is not), "that is an action, not a
    question" (wrong product). Three different reactions, one useless string.
    """
    env = dict(getattr(exc, "envelope", None) or {})
    env.setdefault("error", "no results produced")
    # A refusal always names its reason, and the reason is a BARE TOKEN so it
    # can be branched on without matching prose.
    env.setdefault("refusal_reason", "no_probe_matches")
    return env


def jsonable(x, _seen=None):
    """Coerce a probe result into types `json.dumps` encodes natively.

    A probe is user code over user data: a Postgres NUMERIC arrives as
    `Decimal`, a DATE as `datetime.date`, a BLOB as `bytes`. None of those
    encode without a `default=` hook, so the envelope left the router
    un-serialisable — a 500 from `/ask` and a client-side crash in the SDK,
    produced by an ordinary money column rather than by anything exotic.

    `Decimal` becomes a STRING on purpose: a price is not a float, and
    round-tripping 19.99 through binary floating point is how the number in
    the answer stops matching the number in the database. Cycles return
    "<cycle>" for the same reason masking does.
    """
    if x is None or isinstance(x, (bool, int, float, str)):
        return x
    _seen = _seen if _seen is not None else set()
    oid = id(x)
    if oid in _seen and isinstance(x, (dict, list, tuple, set, frozenset)):
        return "<cycle>"
    if isinstance(x, dict):
        _seen.add(oid)
        try:
            return {str(k): jsonable(v, _seen) for k, v in x.items()}
        finally:
            _seen.discard(oid)
    if isinstance(x, (list, tuple, set, frozenset)):
        _seen.add(oid)
        try:
            items = sorted(x, key=str) if isinstance(x, (set, frozenset)) \
                else list(x)
            return [jsonable(v, _seen) for v in items]
        finally:
            _seen.discard(oid)
    if isinstance(x, bytes):
        try:
            return x.decode("utf-8")
        except UnicodeDecodeError:
            return "base64:" + base64.b64encode(x).decode("ascii")
    if isinstance(x, (bytearray, memoryview)):
        return jsonable(bytes(x), _seen)
    iso = getattr(x, "isoformat", None)      # date / datetime / time / Decimal?
    if callable(iso):
        try:
            return iso()
        except Exception:
            pass
    return str(x)


def _storage_mask(x, _seen=None):
    """Key hints AND value shapes (credentials + PII), at every depth.

    Cycle-safe: probe results are arbitrary user data and may contain a
    self-referential structure (or a shared child reachable twice). Without
    this guard a cyclic result raised RecursionError *inside* the audit write
    and killed an otherwise successful ask.
    """
    if isinstance(x, (dict, list)):
        if _seen is None:
            _seen = set()
        if id(x) in _seen:
            return "<cycle>"
        _seen = _seen | {id(x)}
    if isinstance(x, dict):
        out = {}
        for k, v in x.items():
            key = _mask_storage_value(k) if isinstance(k, str) else k
            if _is_secret_key(k):
                out[key] = _mask_scalar_under_key(v) if not isinstance(
                    v, (dict, list)) else _mask_all_leaves(v)
            else:
                out[key] = _storage_mask(v, _seen)
        return out
    if isinstance(x, list):
        return [_storage_mask(v, _seen) for v in x]
    if isinstance(x, str):
        return _mask_storage_value(x)
    return x


def mask_pii(x, deep=True, _seen=None):
    """Mask by key name AND (when deep) by value shape.

    deep=False restores the old key-name-only behaviour, which cannot see a
    secret stored under an innocuous key. Cycle-safe for the same reason as
    `_storage_mask`: a self-referential result must not crash the answer.
    """
    if isinstance(x, (dict, list)):
        if _seen is None:
            _seen = set()
        if id(x) in _seen:
            return "<cycle>"
        _seen = _seen | {id(x)}
    if isinstance(x, dict):
        out = {}
        for k, v in x.items():
            # Keys can BE the PII (a group-by-email result uses the address
            # as the key); apply the value-shape rules to them too.
            key = _mask_storage_value(k) if isinstance(k, str) else k
            if _is_secret_key(k):
                out[key] = _mask_scalar_under_key(v) if not isinstance(
                    v, (dict, list)) else _mask_all_leaves(v)
            else:
                out[key] = mask_pii(v, deep, _seen)
        return out
    if isinstance(x, list):
        return [mask_pii(v, deep, _seen) for v in x]
    if deep and isinstance(x, str):
        return _mask_value(x)
    return x


def normalize_possessive(question, enum_values):
    """Ireland's top customers -> top customers in Ireland."""
    for v in enum_values:
        pat = re.compile(r"\b" + re.escape(v) + r"'s\b", re.I)
        if pat.search(question):
            stripped = pat.sub("", question).strip(" -,")
            return f"{stripped} in {v}".strip(), v
    return question, None


def coverage(meta: ProbeMeta, q_tokens) -> float:
    """How much of the probe's best trigger the question actually contains.

    A 2-token question matching 2 of an 8-token trigger scores the same as one
    matching 2 of 2; coverage tells them apart. Used only by probes that opt in
    via ``min_coverage``, so nothing that exists today changes.
    """
    best = 0.0
    for tr in meta.triggers or []:
        tt = tokens(tr)
        if tt:
            best = max(best, len(q_tokens & tt) / len(tt))
    return best


def _passes_coverage(meta: ProbeMeta, q_tokens) -> bool:
    floor = getattr(meta, "min_coverage", None)
    if floor is None:
        return True
    return coverage(meta, q_tokens) >= float(floor)


def match_enum_value(vals, question):
    """The enum value the question names — LONGEST match wins.

    `next(...)` returned whichever value happened to be listed first, so a
    menu holding ["Rock", "Rock and Roll"] answered "Rock and Roll" questions
    with `genre=Rock`. Longest-match is the only rule that keeps a value that
    is a prefix of another value from shadowing it.
    """
    best = None
    for v in vals or []:
        if v is None:
            continue
        # Lookarounds, not \b: enum values such as ".NET", "C++", "C#" and
        # "50%" start or end with a non-word character, so \b can NEVER hold
        # on both sides and those values were unmatchable.
        pat = (r"(?<![A-Za-z0-9_])" + re.escape(str(v))
               + r"(?![A-Za-z0-9_])")
        if re.search(pat, question, re.I):
            if best is None or len(str(v)) > len(str(best)):
                best = v
    return best

# A number the user wrote with thousands separators, or with a sign in front
# of it. `\b(\d{1,9})\b` read "top 1,000 customers" as `limit=1` (answering a
# question nobody asked) and read "last -5 days" as 5 (flipping the sign).
_INT_IN_QUESTION = re.compile(
    r"(?<![\d,.])(-?)(\d{1,3}(?:,\d{3})+|\d{1,9})(?![\d,.]\d)")

# Dates are numbers the user did not offer as an argument. "top customers on
# 2026-10-31" must not be read as limit=2026 (or 31). Removed before number
# extraction; the same question text is still matched against triggers.
_DATE_LIKE = re.compile(
    r"\b\d{4}-\d{1,2}-\d{1,2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b"
    r"|\b\d{4}-\d{2}\b|\b\d{1,2}:\d{2}(?::\d{2})?\b")


def _int_from_question(question):
    """(value, spelled_with_separator) or (None, False)."""
    m = _INT_IN_QUESTION.search(_DATE_LIKE.sub(" ", question))
    if not m:
        return None, False
    raw = m.group(2)
    return int(m.group(1) + raw.replace(",", "")), ("," in raw)


def _ints_in_question(question):
    """Every integer in order, with whether it used thousands separators."""
    out = []
    for m in _INT_IN_QUESTION.finditer(_DATE_LIKE.sub(" ", question)):
        raw = m.group(2)
        out.append((int(m.group(1) + raw.replace(",", "")), "," in raw))
    return out


def _int_range(argname, spec, value):
    lo = spec.get("min", spec.get("minimum", 1))
    hi = spec.get("max", spec.get("maximum", 100))
    if value < lo or value > hi:
        # Never clamp — see ArgOutOfRange.
        raise ArgOutOfRange(argname, value, lo, hi)
    return value


def _number_range(argname, spec, value):
    lo = spec.get("min", spec.get("minimum"))
    hi = spec.get("max", spec.get("maximum"))
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        raise ArgOutOfRange(argname, value,
                            lo if lo is not None else "-inf",
                            hi if hi is not None else "inf")
    return value


def _number_from_question(question):
    m = re.search(r"(?<![\w.])-?\d+(?:\.\d+)?",
                  _DATE_LIKE.sub(" ", question))
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def _bool_from_question(question):
    m = re.search(r"\b(true|false|yes|no|on|off)\b", question, re.I)
    if not m:
        return None
    return m.group(1).lower() in ("true", "yes", "on")


def _int_named_for(argname, question, numbers, used):
    """The number written next to this argument's name, if any.

    For a probe with MORE THAN ONE integer argument, "top 5 orders for user
    42" cannot be split by position — both arguments used to receive 5, and
    the answer was confidently about the wrong user. Only an explicit
    `uid 42` / `42 for uid` pairing is accepted; otherwise the gate refuses.
    """
    words = {argname.lower(), argname.replace("_", " ").lower()}
    for i, (value, _sep) in enumerate(numbers):
        if used[i]:
            continue
        for word in words:
            w = re.escape(word)
            v = re.escape(str(value))
            if (re.search(w + r"[^\d]{0,16}" + v, question, re.I)
                    or re.search(v + r"[^\d]{0,16}" + w, question, re.I)):
                used[i] = True
                return value
    return None


def _string_from_question(question):
    """The string value a required string arg names, or None.

    The old rule only accepted a Capitalised phrase after by/for/from/of, so
    identifiers like `i-086c400995b1db8f8`, `reactorpro-builds-1759426793`
    and `ws1` could NEVER be extracted — an AWS instance detail question was
    refused `args_not_extractable`. Order: an explicit quote, then a
    capitalised phrase, then the ONE identifier-like token in the question.
    """
    quoted = re.search(r'"([^"]{1,80})"|\'([^\']{1,80})\'', question)
    if quoted:
        return (quoted.group(1) or quoted.group(2)).strip()
    m = re.search(r"\b(?:by|for|from|of|does|named)\s+"
                  r"([A-Z][\w'&./ -]{1,60})", question)
    if m:
        value = m.group(1).strip()
        for stop in (" have", " ?", "?"):
            value = value.replace(stop, "").strip()
        if value:
            return value
    # One identifier-like token: contains a digit or hyphen (i-0abc, ws-1,
    # build-2024). Dates and bare numbers are not identifiers.
    candidates = [t for t in re.findall(r"\b[A-Za-z0-9][\w.-]{1,80}\b",
                                       _DATE_LIKE.sub(" ", question))
                  if ("-" in t or any(ch.isdigit() for ch in t))
                  and not t.isdigit() and "." not in t]
    if len(candidates) == 1:
        return candidates[0]
    return None


def _extract_one(argname, spec, question):
    t = spec.get("type", "string")
    values = spec.get("values")
    if values is None:
        values = spec.get("enum")
    if t == "enum" or values is not None:
        return match_enum_value(values or [], question)
    if t == "pattern":
        m = re.search(spec["pattern"], question)
        if not m:
            return None
        return (m.group(1) if m.groups() else m.group(0)).strip()
    if t == "integer":
        v, _sep = _int_from_question(question)
        if v is None:
            return spec.get("default")
        return _int_range(argname, spec, v)
    if t in ("number", "float"):
        v = _number_from_question(question)
        if v is None:
            return spec.get("default")
        return _number_range(argname, spec, v)
    if t in ("boolean", "bool"):
        v = _bool_from_question(question)
        if v is None:
            return spec.get("default")
        return v
    if t == "string" and spec.get("required"):
        return _string_from_question(question)
    return spec.get("default")


# NOTE: there is exactly ONE extract_args, at the bottom of this module.
#
# It used to be defined twice. This earlier copy was shadowed by the later one,
# so ANY fix applied here silently did nothing — including the clamp fix that
# was written here first, which is how the real one kept returning user 10 for
# `user 999`. Two definitions of one function is a silent no-op generator.


class Router:
    def __init__(self, probes: List[Callable], model_fallback: Optional[Callable] = None,
                 cache_file: str = ".ask_cache.json",
                 audit_file: str = "ask_audit.jsonl",
                 pii_mask: bool = True, ttl: int = 3600,
                 name: str = "instance", strict_discards: bool = False,
                 floor: Optional[float] = None, margin: Optional[float] = None,
                 min_question_coverage: Optional[float] = None,
                 refuse_disjunction: Optional[bool] = None,
                 audit_source: str = "user",
                 config_dir: Optional[str] = None,
                 probe_timeout_s: Optional[float] = None,
                 cache_when_stale: Optional[str] = None,
                 refuse_stale: Optional[bool] = None,
                 clock: Optional[Callable[[], Any]] = None):
        self.probes = list(probes)
        self.metas = [getattr(p, "_probe") for p in self.probes]
        # Duplicate probe names used to be accepted silently: the menu listed
        # both, `by_name` kept only the LAST one, so chains, meta-selection and
        # the OpenAPI paths all resolved to one function while the router could
        # execute the other. A name collision is a build error, not a coin flip.
        seen, dupes = set(), []
        for m in self.metas:
            if m is None:
                continue
            if m.name in seen:
                dupes.append(m.name)
            seen.add(m.name)
        if dupes:
            raise ValueError(
                "duplicate probe name(s): " + ", ".join(sorted(set(dupes))) +
                "\nhint: every probe in a menu needs a unique name — two probes "
                "sharing one shadow each other in by_name/openapi/chains")
        self.by_name = {m.name: p for p, m in zip(self.probes, self.metas)}
        self.model_fallback = model_fallback
        self.cache_file = cache_file
        self.audit_file = audit_file
        # Provenance stamped on every row `source` is missing from. The
        # ContextVar (`with audit_source("watchdog"): ...`) takes precedence
        # per-request; this is the fallback for plain Router users.
        self.audit_source = audit_source
        self.pii_mask = pii_mask
        # HITL is opt-in per surface: the CLI/library keep today's behaviour
        # (execute), while `serve` and MCP install a store so a confirm=True
        # probe pauses for a token instead of firing.
        self.confirm_store = None
        self.ttl = ttl
        self.name = name
        self.config_dir = config_dir
        # The instance directory a write probe's journal lives in. `config_dir`
        # is the state dir when the Instance constructed us; the audit file's
        # directory is the fallback for a bare Router.
        self.state_dir = config_dir or os.path.dirname(
            os.path.abspath(audit_file)) or "."
        self.plugin_provenance = {}
        self.audit_sinks = []          # additive, never replace the ledger
        self.policy_hooks = []         # refusal-only
        # Plugin API v2 runtime hooks (set by plugins.loader.apply_to_instance)
        self.plugin_registry = None
        self.plugin_fingerprint = ""
        self.cache_store = None
        self.state_store = None
        self.exporters = []
        self.notifiers = []
        self.approval_channels = []
        # When True, an answer that would have dropped a filter the user named
        # is refused instead of returned. Off by default so existing callers
        # keep working; the ledger is still always present in the envelope.
        self.strict_discards = strict_discards
        # ── calibrated refusal thresholds ──────────────────────────────────
        # The router used to execute the argmax unconditionally, so a question
        # whose only match was a generic prefix ("how many ...") answered
        # confidently from an unrelated probe. Defaults: refuse-over-guess.
        # Per-instance override: router.json next to probes.py / the menu.
        cfg = _router_config(name, config_dir=config_dir)
        self.floor = float(floor if floor is not None
                           else cfg.get("floor", _envf("NEURALOSD_FLOOR", 3.0)))
        self.margin = float(margin if margin is not None
                            else cfg.get("margin", _envf("NEURALOSD_MARGIN", 2.0)))
        self.min_question_coverage = float(
            min_question_coverage if min_question_coverage is not None
            else cfg.get("min_question_coverage",
                         _envf("NEURALOSD_MIN_QUESTION_COVERAGE", 0.5)))
        self.refuse_disjunction = bool(
            refuse_disjunction if refuse_disjunction is not None else
            cfg.get("refuse_disjunction", True))
        # Local trigram rerank weight. 0 keeps the lexical ranking untouched;
        # the index is built only when a deployment opts in.
        self.embed_alpha = float(cfg.get("embed_alpha",
                                         _envf("NEURALOSD_EMBED_ALPHA", 0.0)))
        self.embed_index = None
        if self.embed_alpha:
            from .retrieval import Index
            self.embed_index = Index(self.metas)
        # Row cap applied to every answer (see _cap_result_rows).
        self.max_rows = _max_rows(cfg)
        self.max_result_bytes = _max_result_bytes(cfg)
        # Probe-result cache keyed by (probe, args), not by question text.
        # Probes are pure functions of their args (the @probe contract), so
        # "sales last month" and "revenue last month" have the same answer;
        # keying by question paid for a second 60s report job for a synonym.
        self._result_cache: "collections.OrderedDict[str, Any]" = \
            collections.OrderedDict()
        self._result_cache_max = _max_result_cache(cfg)
        self._inflight: Dict[str, threading.Event] = {}
        self._inflight_lock = threading.Lock()
        self._result_cache_lock = threading.Lock()
        self.probe_timeout_s = (
            max(0.0, float(probe_timeout_s)) if probe_timeout_s is not None
            else _probe_timeout(cfg))
        # Ask-audit idempotency + chain/bookkeeping per ledger path.
        self._audit_lock = threading.Lock()
        self._audit_state: Dict[str, Dict[str, Any]] = {}
        self._audited_ask_ids: "collections.OrderedDict[str, Dict[str, Any]]" \
            = collections.OrderedDict()
        self._last_freshness: Optional[Dict[str, Any]] = None
        # Round-2 cache policy / code fingerprint / host identity / clock.
        raw_cws = (cache_when_stale
                   if cache_when_stale is not None
                   else os.environ.get("NEURALOSD_CACHE_WHEN_STALE")
                   or cfg.get("cache_when_stale") or "refresh")
        self.cache_when_stale = str(raw_cws).strip().lower()
        if self.cache_when_stale not in ("refresh", "serve"):
            self.cache_when_stale = "refresh"
        if refuse_stale is not None:
            self.refuse_stale = bool(refuse_stale)
        else:
            env_rs = os.environ.get("NEURALOSD_REFUSE_STALE", "")
            self.refuse_stale = (
                env_rs.strip().lower() in ("1", "true", "yes", "on")
                if env_rs != "" else bool(cfg.get("refuse_stale", False)))
        self._clock = clock
        self._code_cache_sig = None
        self._code_cache_value = None
        # Directory whose Python sources define the menu's probe code.
        self._code_dir = (os.path.abspath(config_dir) if config_dir
                          else os.path.dirname(os.path.abspath(audit_file)))
        # Frozen result-shape fingerprints (shapes.py), when the instance
        # recorded them — consumed by the self-test diff and the OpenAPI
        # `results` schema, never by the routing decision.
        self.shapes = {}
        if config_dir:
            try:
                from .shapes import load_shapes
                self.shapes = load_shapes(config_dir)
            except SystemExit:
                raise           # an unreadable freeze must not be ignored
            except Exception:  # noqa: BLE001 — shapes are an optimisation here
                self.shapes = {}
        # E7: the last gate decision path (see _gate) — published to stderr
        # under NEURALOSD_GATE_TRACE=1, kept here for tests and debugging.
        self.last_gate_trace = None
        # What the winner is allowed to know about, per probe: triggers, name,
        # description AND enum values. A question token that appears nowhere in
        # that set is a domain noun the probe has never heard of.
        self._vocab = {m.name: m._vocab_tokens() for m in self.metas
                       if hasattr(m, "_vocab_tokens")}
        self._menu_vocab = frozenset().union(*self._vocab.values()) \
            if self._vocab else frozenset()
        # Action detection must only honour a verb a probe ACTUALLY answers
        # (trigger/name). Enum values are data: a bucket literally named
        # "do-not-delete-..." must not make "delete all buckets" look like a
        # question the menu owns.
        self._action_vocab = frozenset().union(*(
            tokens(" ".join(m.triggers or []))
            | tokens(m.name.replace("_", " "))
            for m in self.metas)) if self.metas else frozenset()
        self.menu_version = self._menu_version()
        # Enum vocabulary for possessive normalization: static per menu, and
        # it used to be rebuilt by walking every probe's args on every ask.
        self._normalize_vocab = self._build_normalize_vocab()
        self._filter_vocab = self._build_filter_vocab()
        # Verification bands: a golden match (and its typed oracle, when the
        # item has one) raises the answer above plain execution. Loaded once;
        # a missing/malformed bank simply leaves every answer at `execution`.
        self._load_verification_banks(config_dir)

    def add_probes(self, extra, provenance=None):
        """Register plugin probes after construction.

        Menus are built once in __init__; plugins arrive after the instance
        module is imported. The duplicate-name rule still applies, and every
        derived structure (vocab, action vocab, menu version, filter vocab,
        verification banks) is recomputed so routing sees a coherent menu.
        """
        added = []
        for fn in extra:
            meta = getattr(fn, "_probe", None)
            if meta is None:
                raise ValueError("plugin object is not a @probe")
            if meta.name in self.by_name:
                raise ValueError(f"duplicate probe name from plugin: {meta.name}")
            self.probes.append(fn)
            self.metas.append(meta)
            self.by_name[meta.name] = fn
            if provenance and meta.name in provenance:
                self.plugin_provenance[meta.name] = provenance[meta.name]
            added.append(fn)
        if not added:
            return
        self._vocab = {m.name: m._vocab_tokens() for m in self.metas
                       if hasattr(m, "_vocab_tokens")}
        self._menu_vocab = frozenset().union(*self._vocab.values()) \
            if self._vocab else frozenset()
        self._action_vocab = frozenset().union(*(
            tokens(" ".join(m.triggers or []))
            | tokens(m.name.replace("_", " "))
            for m in self.metas)) if self.metas else frozenset()
        self.menu_version = self._menu_version()
        self._normalize_vocab = self._build_normalize_vocab()
        self._filter_vocab = self._build_filter_vocab()
        self._load_verification_banks(self.config_dir)

    def _load_verification_banks(self, config_dir):
        self.golden_index = {}
        self.oracle_available = set()
        if not config_dir:
            return
        golden_path = os.path.join(config_dir, "golden.json")
        try:
            with open(golden_path, encoding="utf-8") as fh:
                golden = json.load(fh)
        except (OSError, ValueError):
            golden = {}
        for item in (golden.get("items") or []
                     if isinstance(golden, dict) else []):
            q = item.get("q") if isinstance(item, dict) else None
            if not isinstance(q, str):
                continue
            try:
                normalized, _moved = self._normalize(q.strip())
            except Exception:
                continue
            self.golden_index[normalized] = item
        truth_path = os.path.join(config_dir, "truth.json")
        try:
            with open(truth_path, encoding="utf-8") as fh:
                truth = json.load(fh)
        except (OSError, ValueError):
            truth = {}
        for item in (truth.get("items") or []
                     if isinstance(truth, dict) else []):
            if isinstance(item, dict):
                name = item.get("probe") or item.get("name")
                if isinstance(name, str):
                    self.oracle_available.add(name)

    def _build_filter_vocab(self):
        """Enum values across the menu that act as FILTERS, not measures."""
        filters, measures = {}, set()
        for m in self.metas:
            for an, spec in m.args.items():
                for v in spec.get("values") or []:
                    if an.lower() in MEASURE_ARG_NAMES:
                        measures.add(str(v).lower())
                    else:
                        filters.setdefault(str(v).lower(), str(v))
        for v in measures:
            filters.pop(v, None)   # a measure is never a "dropped filter"
        return filters

    def _named_filters(self, question):
        """Known FILTER values the user named in the question."""
        return [orig for low, orig in self._filter_vocab.items()
                if re.search(r"\b" + re.escape(low) + r"\b", question, re.I)]

    def _unconsumed_for(self, meta, kwargs, question):
        """Named filters that this probe had no way to consume.

        Used in two places on purpose — to penalise such a probe at ROUTING
        time, and to report it in the ledger at ANSWER time — so the two can
        never drift apart the way two copies of one function did.
        """
        consumed = {str(v).lower() for v in (kwargs or {}).values()}
        if meta is not None:
            # An enum value this probe COULD have taken counts as consumed.
            for spec in meta.args.values():
                for v in spec.get("values") or []:
                    if re.search(r"\b" + re.escape(str(v)) + r"\b",
                                 question, re.I):
                        consumed.add(str(v).lower())
            # A value the probe is NAMED after, or TRIGGERED by, is consumed by
            # identity: `distinct_region` answers "distinct region" without
            # taking an argument at all, and reporting that as a dropped filter
            # was a false positive. It does NOT rescue total_revenue, whose name
            # and triggers never mention a region.
            identity = tokens(meta.name.replace("_", " "))
            for tr in meta.triggers:
                identity |= tokens(tr)
            for low in self._filter_vocab:
                # Compare both sides in the SAME space. `identity` holds stems
                # (`tokens()` strips plurals) while `_filter_vocab` keys are
                # surface forms, so plain membership never matched a
                # plural-ending value: "status" was compared against "statu"
                # and the identity rescue was dead. That let `breakdown` (which
                # happens to declare `status` as an enum) out-score
                # `distinct_status` on its own trigger "status list", because
                # distinct_status was charged UNCONSUMED_PENALTY for ignoring
                # the very word it is named after.
                if tokens(low) and tokens(low) <= identity:
                    consumed.add(low)
        return [v for v in self._named_filters(question)
                if v.lower() not in consumed]

    def _discarded(self, probe_name, kwargs, question, results):
        """What this answer threw away.

        Two vectors, one ledger:
          terms — a known FILTER value named in the question that no extracted
                  arg consumed. "who spends the most on jazz" used to answer
                  the UNFILTERED top customers, with 'jazz' silently dropped.
          rows  — rows the probe itself excluded, reported by the probe. 1418
                  rows with no date are still counted by the grand total but
                  are absent from every group in the breakdown.

        A non-empty ledger means the answer is not an answer to the question
        that was asked.
        """
        out = {}
        meta = next((m for m in self.metas if m.name == probe_name), None)
        terms = sorted(set(self._unconsumed_for(meta, kwargs, question)))
        if terms:
            out["terms"] = terms
        rows = {}
        if isinstance(results, list):
            for r in results:
                if isinstance(r, dict) and isinstance(r.get("skipped"), dict):
                    for k, v in r["skipped"].items():
                        if isinstance(v, (int, float)) and v:
                            rows[k] = rows.get(k, 0) + v
        if rows:
            out["rows"] = rows
        return out

    def _menu_version(self):
        blob = json.dumps([{"n": m.name, "t": m.triggers, "d": m.description,
                            "a": m.args} for m in self.metas],
                          sort_keys=True, default=str).encode()
        return hashlib.sha1(blob, usedforsecurity=False).hexdigest()[:12]

    def menu(self):
        out = []
        for m in self.metas:
            props, req = {}, []
            for an, spec in m.args.items():
                allowed = {k: v for k, v in spec.items()
                           if k in ("type", "values", "enum", "pattern",
                                    "min", "max", "description", "default")}
                # OpenAPI convention: the allowed values are under `enum`, not
                # `values`. Emit both so the engine and the generator each see
                # the key they expect.
                if "values" in allowed and "enum" not in allowed:
                    allowed["enum"] = allowed["values"]
                props[an] = allowed
                if spec.get("required", True):
                    req.append(an)
            entry = {"name": m.name, "description": m.description,
                     "parameters": {"type": "object", "properties": props}}
            if req:
                entry["parameters"]["required"] = req
            entry["triggers"] = m.triggers
            if getattr(m, "write", False):
                # A generated manifest must not present a write as a plain
                # POST a client may fire: the per-probe HTTP path refuses it.
                entry["write"] = True
            if getattr(m, "freshness", None):
                entry["freshness"] = m.freshness
            if getattr(m, "cache_ttl_s", None) is not None:
                entry["cache_ttl_s"] = m.cache_ttl_s
            if getattr(m, "timeout_s", None) is not None:
                entry["timeout_s"] = m.timeout_s
            out.append(entry)
        return out

    def lint(self, top: int = 8, max_triggers: int = 40):
        from .lint import TriggerLinter
        return TriggerLinter(self.menu(), top=top).lint()

    def openapi(self, title=None):
        title = title or f"{self.name} — neuralOS probes"
        paths = {}
        for m in self.metas:
            props = {}
            for k, spec in m.args.items():
                allowed = {kk: vv for kk, vv in spec.items()
                           if kk in ("type", "enum", "values", "pattern",
                                     "min", "max", "default")}
                # OpenAPI convention: the constraint list goes under `enum`.
                # `values` is kept too (existing contract: neither consumer has
                # to know the other's spelling), but `type: enum` must not
                # survive into a JSON Schema — "enum" is a constraint, not a
                # type, and generated clients reject the document.
                if "values" in allowed and "enum" not in allowed:
                    allowed["enum"] = allowed["values"]
                if allowed.get("type") == "enum":
                    allowed["type"] = "string"
                props[k] = allowed
            from .openapi_api import envelope_properties
            env_props = envelope_properties()
            if m.name in self.shapes:
                # A frozen fingerprint becomes the `results` schema, so a
                # codegen client gets types from what the probe OBSERVED —
                # loose by design (an observed key is never marked required).
                from .shapes import to_json_schema
                env_props = {**env_props,
                             "results": to_json_schema(self.shapes[m.name])}
            response = {
                "description": "envelope",
                "content": {"application/json": {"schema": {
                    "type": "object",
                    "additionalProperties": True,
                    "properties": env_props}}}}
            op = {"operationId": m.name, "summary": m.description,
                  "requestBody": {"content": {"application/json": {
                      "schema": {"type": "object", "properties": props}}}},
                  "responses": {"200": response}}
            if getattr(m, "write", False):
                op["summary"] = (m.description + " — write probe: `ask` mints "
                                 "a plan; confirm through /ask")
                op["x-neuralos-write"] = True
            if getattr(m, "freshness", None):
                op["x-neuralos-freshness"] = m.freshness
            if getattr(m, "cache_ttl_s", None) is not None:
                op["x-neuralos-cache-ttl-s"] = m.cache_ttl_s
            if getattr(m, "timeout_s", None) is not None:
                op["x-neuralos-timeout-s"] = m.timeout_s
            paths[f"/probes/{m.name}"] = {"post": op}
        return {"openapi": "3.1.0", "info": {"title": title, "version": "1.0.0"},
                "components": {"schemas": {
                    "Freshness": {"type": "object", "properties": {
                        "state": {"type": "string",
                                  "enum": ["fresh", "stale", "unknown"]},
                        "age_seconds": {"type": ["integer", "null"]},
                        "max_age_s": {"type": ["integer", "null"]},
                        "grace_s": {"type": "integer"},
                        "grace_until": {"type": "string"},
                        "checked_at": {"type": "string"}}},
                    "AuditRef": {"type": "object", "properties": {
                        "seq": {"type": "integer"},
                        "hash": {"type": "string"}}},
                    "Suggestion": {"type": "object", "properties": {
                        "probe": {"type": "string"},
                        "description": {"type": "string"},
                        "score": {"type": "number"},
                        "trigger_hint": {"type": "string"}}}}},
                "paths": paths}

    # -- internal helpers --------------------------------------------------
    def _gate(self, normalized, runner_up, chosen):
        """Traced wrapper: run the decision, keep the decision path, and
        publish it to stderr when NEURALOSD_GATE_TRACE is set.

        E7: the wheel and a frozen build of the same version were observed
        disagreeing on this very decision (same instance, same question —
        one refused below_floor, the other answered). With the trace on,
        both builds print the identical one-line decision path, so any
        residual divergence is visible in two terminal lines instead of a
        week of guessing. `self.last_gate_trace` keeps the last decision
        for tests.
        """
        if not chosen:
            return None                      # nothing executable; handled upstream
        meta, score, kwargs = chosen
        trace = {"probe": meta.name,
                 "score": round(float(score), 4),
                 "floor": self.floor,
                 "margin": self.margin,
                 "per_probe_gate": float(meta.conf_gate or 0.0),
                 "args_seen": _args_seen(kwargs, normalized, meta),
                 "extracted": {k: v for k, v in (kwargs or {}).items()
                               if isinstance(v, (str, int, float, bool))}}
        reason = self._gate_decide(normalized, runner_up, chosen, trace)
        trace["decision"] = reason
        self.last_gate_trace = trace
        if os.environ.get("NEURALOSD_GATE_TRACE", "").lower() in (
                "1", "true", "yes"):
            print("gate_trace: " + json.dumps(trace, ensure_ascii=False,
                                              default=str), file=sys.stderr)
        return reason

    def _gate_decide(self, normalized, runner_up, chosen, trace):
        """The three-outcome decision. Returns None (CONFIDENT) or a reason.

        None            -> execute the chosen probe (today's behaviour)
        "below_floor"   -> the best match is too weak to be trusted
        "ambiguous"     -> a second probe scores within `margin` of the first
                           AND explains the question no worse
        "low_coverage"  -> the question's DOMAIN NOUNS are unknown to the
                           winner (it won on generic words like "how many")
        "comparative"   -> the question compares alternatives and no probe
                           claims to compare
        Deliberately computed from the MENU and the QUESTION only: no probe
        runs, no model is called, microseconds.

        Coverage is measured over the question's DOMAIN nouns, not all content
        words. "how many worklog entries exist" is five content tokens of which
        three are generic intent ("how many ... exist") — measuring over all
        five let a winner that knew only "how many" pass at 0.6. Measuring over
        {worklog, entries, exist} scores it 0.0, which is the truth.

        Ambiguity needs a coverage-advantage test as well as a margin: a
        question sharing one generic token with many probes ("top genres" vs
        "top customers") ties on raw score, and refusing an answerable question
        is its own failure. The winner must explain the question strictly
        better than the runner-up, or the tie is real ambiguity.

        All thresholds are skipped when the question explicitly names an entity
        the winner extracted (an id, an email, a status word). A caged pattern
        or enum hit IS the confidence signal there; prose scores are not the
        evidence, and applying them would refuse the exact questions caged
        probes exist for.
        """
        if not chosen:
            return None                      # nothing executable; handled upstream
        meta, score, kwargs = chosen

        # An imperative ACTION is not a question. This sits BEFORE the
        # entity bypass on purpose: "play the rock music" extracts genre=Rock
        # cleanly, and the extracted enum is strong evidence of SUBJECT - but
        # the user asked for an action no probe can perform, and answering
        # with the nearest data would be a confident wrong answer about what
        # the system just did.
        action = action_intent_reason(normalized, self._action_vocab)
        if action:
            trace["note"] = "action_intent"
            return action

        if _args_seen(kwargs, normalized, meta) > 0:
            return None                      # explicit entity reference
        per_probe = meta.conf_gate if meta.conf_gate else 0.0
        if max(self.floor, per_probe) > 0 and score < max(self.floor, per_probe):
            trace["effective_floor"] = max(self.floor, per_probe)
            return "below_floor"

        q_words = set(re.findall(r"[a-z0-9]+", normalized.lower()))
        for qual in QUALIFIERS:
            words = qual.split()
            if len(words) == 1:
                hit = words[0] in q_words
                known = words[0] in self._vocab.get(meta.name, frozenset())
            else:
                # Multi-word qualifiers: compare the phrase, and check its
                # CONTENT words. The old code compared the first word ("on"),
                # a stopword absent from every vocab, so "on hold" could
                # never be satisfied and every such question was refused.
                hit = qual in normalized.lower()
                vocab = self._vocab.get(meta.name, frozenset())
                known = all(w in vocab for w in words if w not in STOP)
            if hit and not known:
                trace["dropped_qualifier"] = qual
                return "dropped_filter"
        qt = tokens(normalized)
        # Numbers are entity references ("user 4"), not subjects.
        domain = {t for t in qt - GENERIC_INTENT if not t.isdigit()}
        domain = domain or (qt - GENERIC_INTENT) or qt

        def _plural_insensitive(tokens):
            # "clinics" must count as knowing "clinic": a question in the
            # plural should not fail a probe that stores the singular.
            return {t[:-1] if len(t) > 3 and t.endswith("s") else t
                    for t in tokens}

        def cover(name):
            d = _plural_insensitive(domain)
            return (len(d & _plural_insensitive(
                        self._vocab.get(name, frozenset())))
                    / max(1, len(d)))

        # A domain noun NO probe in the menu knows means the subject itself is
        # out of scope - refusing is correct no matter which probe scored top.
        # Argument NAMES the question used to bind a value ("uid 42",
        # "limit 5") are not unknown subjects.
        arg_names = set()
        meta = chosen[0] if chosen else None
        vocab = self._vocab.get(meta.name, frozenset()) if meta else frozenset()
        for name in ((chosen[2] if chosen else None) or {}):
            # Only names that are not already part of the probe's triggers
            # ("uid", "limit"). "show user 4" must keep "user", a trigger
            # word, or coverage drops and a valid question is refused.
            arg_names |= {t for t in tokens(str(name)) if t not in vocab}
        domain = domain - arg_names
        unknown = [t for t in sorted(domain) if not self._known_anywhere(t)]
        if unknown:
            trace["unknown_nouns"] = unknown
            return "no_probe_matches"

        if runner_up is not None:
            # Ambiguity is measured between the things we could actually
            # EXECUTE. Comparing the chosen candidate against a higher-scoring
            # probe that was skipped (its arguments did not extract) produced
            # false refusals on questions whose best prose match was not
            # routable anyway.
            trace["runner_up"] = runner_up[0].name
            trace["runner_up_score"] = round(float(runner_up[1]), 4)
            trace["cover"] = round(cover(meta.name), 4)
            trace["runner_up_cover"] = round(cover(runner_up[0].name), 4)
            if (score - runner_up[1] < self.margin
                    and cover(meta.name) <= cover(runner_up[0].name)):
                return "ambiguous"
        if self.min_question_coverage > 0 and cover(meta.name) < \
                self.min_question_coverage:
            trace["cover"] = round(cover(meta.name), 4)
            trace["min_question_coverage"] = self.min_question_coverage
            return "low_coverage"
        if self.refuse_disjunction:
            q = normalized.lower()
            comparative = re.search(
                r"\b(more|less|fewer|greater|higher|lower|bigger|smaller|"
                r"compared?|versus|vs)\b", q)
            if comparative and re.search(r"\bor\b", q):
                claims = self._vocab.get(meta.name, frozenset()) & {
                    "compare", "comparison", "compares", "versus", "vs",
                    "between"}
                if not claims:
                    return "comparative"
        return None

    def _known_anywhere(self, token: str) -> bool:
        """Is this domain noun in ANY probe's strong vocabulary?

        Plural-insensitive: 'genres' matches 'genre' and vice versa. Exact
        otherwise - this is a SUBJECT check, not a fuzziness contest.
        """
        v = self._menu_vocab
        if token in v:
            return True
        if len(token) > 3 and token.endswith("s") and token[:-1] in v:
            return True
        if len(token) > 3 and (token + "s") in v:
            return True
        return False

    def _now_dt(self) -> _dt.datetime:
        """Clock seam for freshness/time checks (must be timezone-aware)."""
        if self._clock is None:
            return utc_now()
        value = self._clock()
        if not isinstance(value, _dt.datetime):
            raise TypeError("router clock must return a timezone-aware datetime")
        if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
            raise ValueError("router clock returned a naive datetime")
        return value

    @property
    def code_hash(self) -> str:
        """Source fingerprint of this instance's probe code (mtime-cached)."""
        sig = []
        for rel, full in _code_source_files(self._code_dir):
            try:
                st = os.stat(full)
                sig.append((rel, st.st_mtime_ns, st.st_size))
            except OSError:
                sig.append((rel, 0, -1))
        sig_t = tuple(sig)
        if sig_t == self._code_cache_sig and self._code_cache_value is not None:
            return self._code_cache_value
        value = _code_fingerprint(self._code_dir)
        self._code_cache_sig = sig_t
        self._code_cache_value = value
        return value

    @staticmethod
    def _cache_host() -> str:
        return os.environ.get("NEURALOSD_CACHE_HOST") or socket.gethostname()

    def _cache_instance_path_hash(self) -> str:
        base = (self.config_dir or self.state_dir
                or os.path.dirname(os.path.abspath(self.audit_file)) or ".")
        real = os.path.realpath(base)
        return hashlib.sha256(real.encode("utf-8", "replace")).hexdigest()[:16]

    def _cache_identity(self) -> Dict[str, str]:
        return {"host": self._cache_host(),
                "instance_path_hash": self._cache_instance_path_hash()}

    def _stale_refusal(self, env: Dict[str, Any], probe_name: Any):
        """Refuse a stale answer under --refuse-stale (still carries reason)."""
        out = dict(env)
        out.pop("audit", None)
        out.update({
            "mode": "refused",
            "probe": None,
            "refusal_reason": "stale_data",
            "error": (
                f"refused (stale_data): probe {probe_name!r} returned stale "
                f"data (data_as_of={env.get('data_as_of')!r}, "
                f"max_age_s={env.get('freshness', {}).get('max_age_s')!r})"),
            "results": None,
            "stale_probe": probe_name,
        })
        self._audit(out)
        raise NoResults(out)

    def _refuse(self, ask_id, ts, question, normalized, reason, retrieved=None,
                extra=None):
        """Build, audit and raise a refusal envelope with its score vector."""
        scores = [{"probe": m.name, "score": round(s, 3)}
                  for m, s in (retrieved or [])[:3]]
        # A validation failure is a defect in the CALL, not a weak match; the
        # generic "cannot answer this confidently" prose would send the reader
        # to the wrong place (out_of_range builds its own envelope inline).
        prose = {
            "invalid_arguments": "the model named arguments the probe's "
                                 "declaration does not allow",
        }.get(reason, "the menu cannot answer this confidently, and "
                      "guessing is worse")
        env = {"ask_id": ask_id, "ts": ts, "question": question,
               "normalized": normalized, "probe": None,
               "menu_version": self.menu_version, "mode": "refused",
               "error": f"refused ({reason}): {prose}",
               "results": None, "refusal_reason": reason,
               "scores": scores}
        if reason == "args_not_extractable" and retrieved:
            top_meta = retrieved[0][0]
            missing = []
            for name, spec in (getattr(top_meta, "args", None) or {}).items():
                if spec.get("required", True) and spec.get("default") is None:
                    missing.append({"name": name,
                                    "type": spec.get("type", "string"),
                                    "description": spec.get("description")
                                    or ""})
            if missing:
                env["missing_args"] = missing
                env["probe_hint"] = top_meta.name
        if reason in ("no_probe_matches", "below_floor", "low_coverage"):
            sugg = _suggestions_for(normalized, retrieved, reason, self.metas)
            if sugg:
                env["suggestions"] = sugg
        if extra:
            env.update(extra)
        self._audit(env)
        raise NoResults(env)

    def _retrieve(self, q, k):
        qt = tokens(q)
        pool = self.metas
        # A read question must not reach a write probe. The trigger overlap
        # that made "health check" hit create_user is removed at the source:
        # a write capability is only a candidate when the question is
        # action-shaped ("create...", "please disable...", "can you add...").
        if any(getattr(m, "write", False) for m in pool) \
                and not action_shaped(q):
            pool = [m for m in pool if not getattr(m, "write", False)]
        # Equal lexical scores break toward a READ probe: a write probe is a
        # mutation capability and must not win a coin flip against a read that
        # answers the same question (registration order must not decide it).
        scored = sorted(((score_probe(m, qt), m) for m in pool),
                        key=lambda x: (-x[0],
                                       bool(getattr(x[1], "write", False))))
        out = [(m, s) for s, m in scored if s > 0][:k]
        if getattr(self, "embed_alpha", 0.0) and out:
            # The local trigram index is the second opinion on the long tail.
            # alpha=0 (default) leaves the old ranking byte-identical.
            out = [(m, s + self.embed_alpha * self.embed_index.score(q, m))
                   for m, s in out]
            out.sort(key=lambda x: -x[1])
        return out

    def _build_normalize_vocab(self):
        """Enum values worth normalizing possessives against, once per menu."""
        vals = []
        for m in self.metas:
            for spec in m.args.values():
                # Enum values may be ints (years, codes); len() on them
                # raised TypeError before the gate could even run.
                vals.extend(str(v) for v in (spec.get("values") or [])
                            if v is not None)
        return [v for v in dict.fromkeys(vals) if len(v) >= 3]

    def _normalize(self, q):
        return normalize_possessive(q, self._normalize_vocab)

    def _key(self, normalized, include_code=True):
        basis = normalized.lower() + "|" + self.menu_version
        if include_code:
            basis += "|" + self.code_hash
        try:
            from .identity import current_tenant
            tenant = current_tenant()
        except Exception:                                  # noqa: BLE001
            tenant = None
        if tenant:
            basis += "|tenant:" + str(tenant)
        if getattr(self, "plugin_fingerprint", ""):
            basis += "|plugins:" + str(self.plugin_fingerprint)
        return hashlib.sha1(basis.encode(), usedforsecurity=False).hexdigest()

    # -- probe-result cache: same call, same answer ------------------------
    def _result_key(self, meta, kwargs):
        """Identity of an EXECUTION: probe + arguments + menu version.

        Returns None (no caching) when a per-request PII policy is in force:
        another request may be allowed to see what this one must not, so a
        payload masked under one policy must never be served under another.
        """
        if _PII_POLICY.get() is not None:
            return None
        try:
            blob = json.dumps(kwargs, sort_keys=True, default=str)
        except (TypeError, ValueError):
            return None
        try:
            from .identity import current_tenant
            tenant = current_tenant()
        except Exception:                                  # noqa: BLE001
            tenant = None
        one = (f"{meta.name}|{blob}|{self.menu_version}|{self.code_hash}|"
               f"{bool(self.pii_mask)}" +
               (f"|tenant:{tenant}" if tenant else "") +
               (f"|plugins:{self.plugin_fingerprint}"
                if getattr(self, "plugin_fingerprint", "") else ""))
        return hashlib.sha1(one.encode(), usedforsecurity=False).hexdigest()

    def _result_cache_get(self, key, ttl=None):
        if not key or not self._result_cache_max:
            return None
        ttl = self.ttl if ttl is None else float(ttl)
        if ttl <= 0:
            return None
        with self._result_cache_lock:
            entry = self._result_cache.get(key)
            if entry is None:
                return None
            ts, payload, trunc = entry
            if time.time() - ts >= ttl:
                self._result_cache.pop(key, None)
                return None
            self._result_cache.move_to_end(key)
        return copy.deepcopy(payload), dict(trunc)

    def _result_cache_put(self, key, payload, trunc, ttl=None):
        if not key or not self._result_cache_max:
            return
        if ttl is not None and float(ttl) <= 0:
            return
        with self._result_cache_lock:
            self._result_cache[key] = (time.time(), payload, dict(trunc))
            self._result_cache.move_to_end(key)
            while len(self._result_cache) > self._result_cache_max:
                self._result_cache.popitem(last=False)

    def _run_probe_cached(self, key, fn, kwargs, ttl=None):
        """(payload, from_cache, truncations) for one probe execution.

        Coalesces concurrent identical calls (single-flight): the first
        thread runs the probe, the rest wait for its event and take the
        cached payload. Without it, N identical asks to a 60s report probe
        became N report jobs — the deterministic path is concurrent.
        `ttl` is the probe's cache_ttl_s when declared (0 disables caching).
        """
        if ttl is not None and float(ttl) <= 0:
            return fn(**kwargs), False, {}
        effective_ttl = self.ttl if ttl is None else float(ttl)
        hit = self._result_cache_get(key, effective_ttl)
        if hit is not None:
            payload, trunc = hit
            return payload, True, trunc
        if not key or not self._result_cache_max:
            return fn(**kwargs), False, {}

        with self._inflight_lock:
            event = self._inflight.get(key)
            leader = event is None
            if leader:
                event = threading.Event()
                self._inflight[key] = event
        if not leader:
            # A follower: wait for the leader, then read the cache. If the
            # leader failed (nothing cached), run the probe rather than
            # propagate its failure to an unrelated request.
            event.wait(timeout=min(max(effective_ttl, 1), 300))
            hit = self._result_cache_get(key, effective_ttl)
            if hit is not None:
                payload, trunc = hit
                return payload, True, trunc
            return fn(**kwargs), False, {}
        try:
            raw = fn(**kwargs)
            stored, trunc = _cap_result_rows(raw, self.max_rows)
            if self.pii_mask:
                stored = mask_pii(stored)
            stored = jsonable(stored)
            self._result_cache_put(key, stored, trunc, effective_ttl)
            return copy.deepcopy(stored), False, trunc
        finally:
            with self._inflight_lock:
                self._inflight.pop(key, None)
            event.set()

    def _cache_read_doc(self):
        """Read the ask-cache document from the plugin store or cache_file."""
        if self.cache_store is not None:
            try:
                if hasattr(self.cache_store, "read"):
                    data = self.cache_store.read()
                elif hasattr(self.cache_store, "load"):
                    data = self.cache_store.load()
                else:
                    data = None
                return data if isinstance(data, dict) else {}
            except Exception:                              # noqa: BLE001
                return {}
        try:
            with open(self.cache_file, encoding="utf-8") as fh:
                c = json.load(fh)
            return c if isinstance(c, dict) else {}
        except (OSError, ValueError):
            return {}

    def _cache_write_doc(self, data):
        if self.cache_store is not None:
            if hasattr(self.cache_store, "write"):
                self.cache_store.write(data)
            elif hasattr(self.cache_store, "store"):
                self.cache_store.store(data)
            return
        tmp = f"{self.cache_file}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, self.cache_file)

    def _cache_load(self, key):
        """A cache hit must be a well-formed entry, or it is a miss.

        Truncated/partial cache files (a kill during the write, a hand edit, a
        sync client racing us) used to crash `ask()` with KeyError['payload']
        or ValueError — the cache is an OPTIMISATION, so a bad entry can only
        ever cost a re-computation and never the answer.
        """
        try:
            c = self._cache_read_doc()
            if not isinstance(c, dict):
                return None
            e = c.get(key)
            if not isinstance(e, dict):
                return None
            # Host/instance identity (T3): a cache file copied from another
            # host or instance path is a miss, never another deployment's data.
            identity = self._cache_identity()
            if e.get("host") is not None and e.get("host") != identity["host"]:
                return None
            iph = e.get("instance_path_hash")
            if iph is not None and iph != identity["instance_path_hash"]:
                return None
            if e.get("menu_version") != self.menu_version:
                return None
            # Probe-code fingerprint (T1): legacy entries without code_hash
            # keep loading for back-compat; new entries must match current code.
            if e.get("code_hash") is not None and \
                    e.get("code_hash") != self.code_hash:
                return None
            cur_pf = getattr(self, "plugin_fingerprint", "") or ""
            if cur_pf or e.get("plugin_fingerprint"):
                if (e.get("plugin_fingerprint") or "") != cur_pf:
                    return None
            if not isinstance(e.get("payload"), dict):
                return None
            payload = e.get("payload") or {}
            probe = payload.get("probe") if isinstance(payload, dict) else None
            meta = next((m for m in self.metas if m.name == probe), None)
            if meta is not None and getattr(meta, "cache_ttl_s", None) is not None:
                ttl = float(meta.cache_ttl_s)
            else:
                ttl = float(e.get("ttl") if e.get("ttl") is not None
                            else self.ttl)
            if ttl <= 0:
                return None
            if time.time() - float(e.get("ts") or 0) >= ttl:
                return None
            e["_effective_ttl"] = ttl
            return e
        except Exception:
            return None

    def _cache_store(self, key, env, freshness_contract=None):
        """Write atomically (tmp + os.replace).

        A plain open("w") truncates first, so a crash or a concurrent writer
        mid-write left invalid JSON behind and every later ask paid the
        re-computation (or, before the load guard, crashed).
        """
        tmp = None
        try:
            probe = env.get("probe") if isinstance(env, dict) else None
            meta = next((m for m in self.metas if m.name == probe), None)
            ttl = (float(meta.cache_ttl_s)
                   if meta is not None and
                   getattr(meta, "cache_ttl_s", None) is not None
                   else float(self.ttl))
            if ttl <= 0:
                return
            stored = self._for_storage(env)
            stored.pop("audit", None)
            # The cache replays its payload as the answer. If storage masking
            # changed the results, the cached answer would differ from the
            # live one (an email answered in clear, then masked on the second
            # ask). Do not cache PII-bearing answers at all.
            if stored.get("results") != env.get("results"):
                return
            env = stored
            c = {}
            if self.cache_store is not None or os.path.exists(self.cache_file):
                try:
                    loaded = self._cache_read_doc()
                    if isinstance(loaded, dict):
                        c = loaded
                except Exception:
                    c = {}
            # EVICT DEAD STATES: anything _cache_load would refuse must not
            # be retained, or a long-lived instance accumulates megabytes of
            # unreachable rows (observed in the wild: 13 live keys inside a
            # 2.5 MB .ask_cache.json — and every ask re-serialised the whole
            # file). Nothing migrates or rewrites legacy entries here beyond
            # dropping them on the next write; existing files keep loading.
            now = time.time()
            identity = self._cache_identity()
            current_code = self.code_hash
            live = {}
            for k, v in c.items():
                if not isinstance(v, dict):
                    continue
                if v.get("host") is not None and \
                        v.get("host") != identity["host"]:
                    continue
                if v.get("instance_path_hash") is not None and \
                        v.get("instance_path_hash") != identity["instance_path_hash"]:
                    continue
                if v.get("menu_version") != self.menu_version:
                    continue
                if v.get("code_hash") is not None and \
                        v.get("code_hash") != current_code:
                    continue
                cur_pf = getattr(self, "plugin_fingerprint", "") or ""
                if cur_pf or v.get("plugin_fingerprint"):
                    if (v.get("plugin_fingerprint") or "") != cur_pf:
                        continue
                try:
                    v_probe = ((v.get("payload") or {}).get("probe")
                               if isinstance(v.get("payload"), dict) else None)
                    v_meta = next((m for m in self.metas
                                   if m.name == v_probe), None)
                    v_ttl = (float(v_meta.cache_ttl_s)
                             if v_meta is not None and
                             getattr(v_meta, "cache_ttl_s", None) is not None
                             else float(v.get("ttl") if v.get("ttl")
                                        is not None else self.ttl))
                    if v_ttl <= 0 or now - float(v.get("ts") or 0) >= v_ttl:
                        continue
                except (TypeError, ValueError):
                    continue
                live[k] = v
            if len(live) >= CACHE_MAX:
                newest = sorted(live.items(),
                                key=lambda kv: float(kv[1].get("ts") or 0),
                                reverse=True)[: CACHE_MAX - 1]
                live = dict(newest)
            c = live
            c[key] = {"ts": now, "menu_version": self.menu_version,
                      "ttl": ttl, "cached_at": iso8601_timestamp(now),
                      "host": identity["host"],
                      "instance_path_hash": identity["instance_path_hash"],
                      "code_hash": current_code,
                      "plugin_fingerprint":
                          getattr(self, "plugin_fingerprint", "") or "",
                      "freshness_contract": dict(freshness_contract or {}),
                      "payload": env}
            self._cache_write_doc(c)
            tmp = None
        except Exception:
            pass
        finally:
            if tmp and os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except Exception:
                    pass

    def _for_storage(self, env):
        """Masking applied at WRITE time, unconditionally.

        `pii_mask=False` means "do not hide fields in the RESPONSE". It is not
        consent to persist secrets in the cache and the append-only audit log:
        the cache expires, the audit log does not, and a leaked credential
        cannot be un-disclosed by re-asking. Storage and presentation are
        separate decisions.
        """
        out = dict(env)
        for k in ("question", "normalized"):
            if isinstance(out.get(k), str):
                out[k] = _mask_storage_value(out[k])
        if isinstance(out.get("error"), str):
            out["error"] = _mask_storage_value(out["error"])
        if isinstance(out.get("summary"), str):
            out["summary"] = _mask_storage_value(out["summary"])
        if isinstance(out.get("headline"), dict):
            out["headline"] = _storage_mask(out["headline"])
        out["results"] = _storage_mask(out.get("results"))
        return out

    def _verification(self, env):
        """The honest proof band for one envelope.

        `execution` means the probe ran and the results gate passed — it does
        NOT mean the number is the business truth. `golden` means the exact
        question is in the human-written bank and routed to the expected
        probe; `golden.oracle` is `passed` only when a typed value oracle
        agreed. `refused` means no answer was produced.
        """
        normalized = env.get("normalized") or ""
        mode = str(env.get("mode") or "")
        results = env.get("results")
        refused = (mode == "refused"
                   or (results is None and env.get("refusal_reason")))
        level = ("refused" if refused
                 else "execution-error" if mode.endswith("-error")
                 else "execution")
        gate = ("error" if mode.endswith("-error")
                else "passed" if results not in (None, [], {})
                else "refused")
        fresh = env.get("freshness") if isinstance(
            env.get("freshness"), dict) else {}
        fstate = str(fresh.get("state") or "unknown")
        freshness_gate = ("passed" if fstate == "fresh"
                          else "stale" if fstate == "stale" else "unknown")
        out = {"level": level,
               "executed": bool(env.get("probe")) and not refused,
               "results_gate": gate,
               "freshness_gate": freshness_gate}
        item = self.golden_index.get(normalized) if normalized else None
        if item and level in ("execution", "golden"):
            expected = item.get("expect_probe")
            # Only a POSITIVE bank item with a named expected probe can make
            # an answer "golden". A trap (expect_refusal) or a malformed item
            # with no expect_probe asserts nothing about a positive answer —
            # treating `None` as a wildcard labelled traps "golden".
            matched = isinstance(expected, str) and expected == env.get("probe")
            out["golden"] = {"matched": matched,
                             "expected_probe": expected}
            if matched:
                level = "golden"
            oracle = item.get("oracle")
            if matched and isinstance(oracle, dict) \
                    and oracle.get("value") is not None:
                # Same rule as the golden run: extract_answer may return a
                # list of candidate leaves (no explicit path); the answer
                # passes when ANY candidate satisfies the typed oracle.
                actual = extract_answer(results, oracle.get("path"))
                shape = oracle.get("shape") or "count"
                if shape in ("set", "text_set"):
                    ok = check_answer(shape, oracle.get("value"), actual)
                else:
                    candidates = (actual if isinstance(actual, list)
                                  else [actual])
                    ok = any(check_answer(shape, oracle.get("value"),
                                          candidate)
                             for candidate in candidates)
                out["golden"]["oracle"] = "passed" if ok else "failed"
                if not ok:
                    # The bank expected a different value. Do not label this
                    # answer "golden" — it is execution-verified at best.
                    level = "execution"
        if env.get("probe") and env["probe"] in self.oracle_available:
            out["oracle_available"] = True
        out["level"] = level
        return out

    def _audit_init_ledger(self, ledger):
        """Initialise (seq, prev_hash) from the ledger's existing tail."""
        seq, prev = 0, "00"
        try:
            if os.path.isfile(ledger):
                size = os.path.getsize(ledger)
                with open(ledger, "rb") as fh:
                    start = max(0, size - 65536)
                    fh.seek(start)
                    tail = fh.read().decode("utf-8", "replace")
                lines = [ln for ln in tail.splitlines() if ln.strip()]
                if lines:
                    try:
                        obj = json.loads(lines[-1])
                        if isinstance(obj, dict):
                            seq = int(obj.get("seq") or 0)
                            prev = str(obj.get("hash") or "00")
                    except (ValueError, TypeError):
                        pass
                    seen_ids = {}
                    for ln in lines[-200:]:
                        try:
                            obj = json.loads(ln)
                        except ValueError:
                            continue
                        if isinstance(obj, dict) and obj.get("ask_id") and \
                                obj.get("hash"):
                            seen_ids[str(obj["ask_id"])] = {
                                "seq": int(obj.get("seq") or 0),
                                "hash": str(obj.get("hash"))}
                if seq == 0:
                    with open(ledger, encoding="utf-8",
                              errors="replace") as fh:
                        seq = sum(1 for ln in fh if ln.strip())
        except OSError:
            seen_ids = {}
        if "seen_ids" not in locals():
            seen_ids = {}
        state = {"seq": seq, "prev": prev, "ask_ids": seen_ids}
        self._audit_state[ledger] = state
        return state

    def _audit(self, rec, freshness_contract=None):
        """Write one audited row, stamp verification/time and return linkage.

        The envelope's `audit` reference (`seq`, `hash`) is attached only when
        the ledger append succeeded. A repeated `_audit` for the same `ask_id`
        in this process is idempotent: it reuses the existing reference rather
        than appending a second row. `ask_id` is the idempotency key.
        """
        rec["verification"] = self._verification(rec)
        now_iso = utc_now_iso()
        if rec.get("ts") is None:
            rec["ts"] = time.time()
        rec.setdefault("ts_utc", iso8601_timestamp(rec.get("ts")))
        rec.setdefault("checked_utc", now_iso)
        rec.setdefault("checked_at", rec["checked_utc"])
        if "code_hash" not in rec:
            rec["code_hash"] = self.code_hash
        fresh = rec.get("freshness")
        if not isinstance(fresh, dict):
            rec["freshness"] = {"state": "unknown", "age_seconds": None,
                                "max_age_s": None,
                                "checked_at": rec["checked_at"]}
        elif not fresh.get("checked_at"):
            fresh["checked_at"] = rec["checked_at"]
        src = _AUDIT_SOURCE.get() or self.audit_source
        fields = _AUDIT_FIELDS.get() or {}
        provenance = (self.plugin_provenance.get(rec.get("probe"))
                      or _PLUGIN_CONTEXT.get() or {})
        stored_input = {**provenance, **fields, **rec,
                        "source": rec.get("source") or src}
        if isinstance(freshness_contract, dict) and freshness_contract:
            stored_input["freshness_contract"] = dict(freshness_contract)
        try:
            from .identity import current_tenant, current_subject
            if current_tenant() and not stored_input.get("tenant"):
                stored_input["tenant"] = current_tenant()
            if current_subject() and not stored_input.get("subject"):
                stored_input["subject"] = current_subject()
        except Exception:                                  # noqa: BLE001
            pass
        try:
            from . import metrics as _metrics
            _metrics.record(rec)
        except Exception:      # metrics cannot break an answer
            pass
        try:
            stored = self._for_storage(stored_input)
            stored.pop("audit", None)
            ledger = _AUDIT_FILE.get() or self.audit_file
            ask_id = rec.get("ask_id")
            ref = None
            with self._audit_lock:
                if ask_id:
                    existing = self._audited_ask_ids.get(ask_id)
                    if existing is not None:
                        rec["audit"] = dict(existing)
                        return
                state = self._audit_state.get(ledger)
                if state is None:
                    state = self._audit_init_ledger(ledger)
                if ask_id and ask_id in (state.get("ask_ids") or {}):
                    ref = dict(state["ask_ids"][ask_id])
                    rec["audit"] = ref
                    self._audited_ask_ids[ask_id] = ref
                    return
                seq = int(state["seq"]) + 1
                stored["seq"] = seq
                prev = str(state.get("prev") or "00")
                stored["prev"] = prev
                canonical = json.dumps(
                    {k: v for k, v in stored.items() if k != "hash"},
                    sort_keys=True, separators=(",", ":"),
                    default=str).encode()
                digest = hashlib.sha256(
                    prev.encode() + canonical).hexdigest()
                stored["hash"] = digest
                with open(ledger, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(stored, ensure_ascii=False,
                                        default=str) + "\n")
                state["seq"] = seq
                state["prev"] = digest
                ref = {"seq": seq, "hash": digest}
                rec["audit"] = dict(ref)
                if ask_id:
                    self._audited_ask_ids[ask_id] = dict(ref)
                    state.setdefault("ask_ids", {})[ask_id] = dict(ref)
                    while len(self._audited_ask_ids) > 5000:
                        self._audited_ask_ids.popitem(last=False)
            sink_row = {**stored, "audit": dict(ref or {})}
            for sink in self.audit_sinks:
                try:
                    writer = getattr(sink, "write", None)
                    (writer or sink)(dict(sink_row))
                except Exception:
                    pass          # a sink cannot break an answer or the ledger
            for _owner, _name, exporter in self.exporters:
                try:
                    writer = (getattr(exporter, "export", None)
                              or getattr(exporter, "write", None) or exporter)
                    writer(dict(sink_row))
                except Exception:
                    pass          # an exporter cannot break an answer/ledger
        except Exception:
            pass

    def policy_verdict(self, question: str, probe_name: str,
                      args: Dict[str, Any],
                      kind: str = "ask",
                      include_engines: bool = True) -> Optional[str]:
        """First refusal reason from policy hooks/engines/validators, or None."""
        for hook in self.policy_hooks:
            try:
                verdict = hook(question, probe_name, dict(args))
            except Exception:                              # noqa: BLE001
                return "policy_error"
            if verdict:
                return str(verdict)
        if include_engines and self.plugin_registry is not None:
            try:
                from .plugins.middleware import Pipeline
                from .identity import current_role, current_tenant
                pipe = Pipeline(self.plugin_registry, {
                    "instance": self.name, "question": question,
                    "probe": probe_name, "args": dict(args),
                    "role": current_role(), "tenant": current_tenant()})
                req = {"kind": kind, "question": question,
                       "probe": probe_name, "args": dict(args),
                       "role": current_role(), "tenant": current_tenant()}
                reason = pipe.run_policy_engines(req)
                if reason:
                    return reason
            except Exception:                              # noqa: BLE001
                return "policy_engine_error"
        return None

    def _notify(self, event: str, payload: Dict[str, Any]) -> None:
        """Best-effort notify plugin notifiers; never breaks an answer."""
        for _owner, notifier in list(self.notifiers or []):
            try:
                fn = (getattr(notifier, "notify", None) or
                      (notifier if callable(notifier) else None))
                if fn:
                    fn(event, dict(payload))
            except Exception:                              # noqa: BLE001
                pass

    def _request_approval(self, payload: Dict[str, Any]) -> None:
        """Best-effort request on approval-channel plugins; never breaks ask."""
        for _owner, channel in list(self.approval_channels or []):
            try:
                fn = (getattr(channel, "request", None) or
                      (channel if callable(channel) else None))
                if fn:
                    fn(dict(payload))
            except Exception:                              # noqa: BLE001
                pass

    def _pipeline(self, question: str, normalized: str, extra=None):
        if self.plugin_registry is None:
            return None
        from .plugins.middleware import Pipeline
        from .identity import current_role, current_tenant
        ctx = {"instance": self.name, "question": question,
               "normalized": normalized, "role": current_role(),
               "tenant": current_tenant()}
        if extra:
            ctx.update(extra)
        return Pipeline(self.plugin_registry, ctx)

    def _apply_retrievers(self, normalized: str, retrieved, k: int,
                          pipeline):
        """Let retriever plugins rerank/filter the retrieved candidate set.

        The closed menu invariant is preserved: a retriever can only reorder
        or drop items already returned by core retrieval, never add a meta.
        """
        if pipeline is None or not retrieved:
            return retrieved
        by_name = {meta.name: (meta, score) for meta, score in retrieved}
        ctx = {"question": normalized, "k": k}
        for owner, name, obj in pipeline.registry.retrievers():
            try:
                if hasattr(obj, "rerank"):
                    out = obj.rerank(normalized, [m for m, _s in retrieved],
                                     k, ctx)
                elif callable(obj):
                    try:
                        out = obj(normalized, [m for m, _s in retrieved], k)
                    except TypeError:
                        out = obj(normalized, [m for m, _s in retrieved])
                else:
                    out = None
                if not isinstance(out, (list, tuple)):
                    continue
                new = []
                seen = set()
                for item in out:
                    meta = item if hasattr(item, "name") else by_name.get(
                        str(item), (None, 0))[0]
                    if meta is None or meta.name not in by_name:
                        continue
                    if meta.name in seen:
                        continue
                    seen.add(meta.name)
                    new.append(by_name[meta.name])
                if new:
                    retrieved = new[:k] if k else new
                    pipeline.effects.append({
                        "plugin": owner, "stage": "retrieve", "name": name,
                        "action": "transform",
                        "detail": f"{len(new)} candidate(s) reranked"})
            except Exception:                              # noqa: BLE001
                pass
        return retrieved

    def _execute_confirmed(self, meta, kwargs, question, normalized, ask_id):
        """Run a probe whose human confirmation just arrived.

        Same masking, packaging and audit as the normal path — a confirmed
        action must not be a second, weaker execution channel.
        """
        t0 = time.time()
        fn = self.by_name.get(meta.name)
        if fn is None:
            # The menu changed while the token was pending (a build/reload).
            # Refuse by name instead of raising KeyError into the surface.
            env = {"ask_id": ask_id, "ts": time.time(), "question": question,
                   "normalized": normalized, "probe": None,
                   "menu_version": self.menu_version, "mode": "refused",
                   "error": (f"probe {meta.name!r} is no longer in the menu; "
                             f"the confirmation cannot be applied"),
                   "results": None, "refusal_reason": "no_probe_matches"}
            self._audit(env)
            return env
        verdict = self.policy_verdict(normalized, meta.name, kwargs)
        if verdict:
            env = {"ask_id": ask_id, "ts": time.time(), "question": question,
                   "normalized": normalized, "probe": meta.name,
                   "menu_version": self.menu_version, "mode": "refused",
                   "error": verdict, "results": None,
                   "refusal_reason": verdict,
                   "latency_ms": int((time.time() - t0) * 1000)}
            self._audit(env)
            return env
        try:
            r = fn(**kwargs)
            if isinstance(r, dict):
                results = [{**r, "_tool": meta.name}]
            elif isinstance(r, list):
                results = r
            else:
                results = None
            mode = "confirmed"
        except Exception as exc:  # noqa: BLE001 - reported in the envelope
            results = [{"error": f"{type(exc).__name__}: {str(exc)[:200]}",
                        "_tool": meta.name}]
            mode = "confirmed-error"
        results, truncated = _cap_result_rows(results, self.max_rows)
        _pii = _PII_POLICY.get()
        if (self.pii_mask if _pii is None else _pii):
            results = mask_pii(results)
        results = jsonable(results)
        results, truncated = _cap_result_bytes(results, self.max_result_bytes,
                                               truncated)
        empty = results in (None, [], {})
        env = {"ask_id": ask_id, "ts": time.time(), "question": question,
               "normalized": normalized, "probe": meta.name,
               "menu_version": self.menu_version, "mode": mode,
               "confidence": None,
               "latency_ms": int((time.time() - t0) * 1000),
               "results": None if empty else results}
        if truncated:
            env["truncated"] = truncated
        if empty:
            env["error"] = "no results produced for this question"
            env["refusal_reason"] = "no_results"
        self._audit(env)
        return env

    def _execute_write(self, meta, args, plan_id, question, normalized, ask_id):
        """Apply a confirmed plan through the write journal.

        The journal is the state machine: apply is one-shot, capped and
        journaled. A refusal here (freeze, cap, replay) is a refusal
        envelope with its own token — never a retry, never a second fire.
        """
        t0 = time.time()
        from . import writes as _writes
        try:
            out = _writes.apply(meta, args, self.state_dir,
                                plan_id=plan_id, question=normalized,
                                policy_hooks=self.policy_hooks)
        except _writes.WriteRefused as exc:
            env = {"ask_id": ask_id, "ts": time.time(), "question": question,
                   "normalized": normalized, "probe": meta.name,
                   "menu_version": self.menu_version, "mode": "refused",
                   "error": str(exc), "results": None,
                   "refusal_reason": exc.reason,
                   "write": {"plan_id": plan_id, "state": "refused"}}
            self._audit(env)
            return env
        if out.get("error") or not out.get("applied"):
            err = out.get("error") or "the write probe did not report success"
            env = {"ask_id": ask_id, "ts": time.time(),
                   "question": question, "normalized": normalized,
                   "probe": meta.name, "menu_version": self.menu_version,
                   "mode": "refused", "confidence": None,
                   "latency_ms": int((time.time() - t0) * 1000),
                   "error": err, "results": None,
                   "refusal_reason": "write_failed",
                   "write": {"plan_id": out.get("plan_id") or plan_id,
                             "state": out.get("state") or "planned",
                             "risk_class": getattr(meta, "risk_class", None)}}
            self._audit(env)
            return env
        results = out.get("result")
        if isinstance(results, dict):
            results = [{**results, "_tool": meta.name}]
        results, truncated = _cap_result_rows(results, self.max_rows)
        _pii = _PII_POLICY.get()
        if (self.pii_mask if _pii is None else _pii):
            results = mask_pii(results)
        results = jsonable(results)
        results, truncated = _cap_result_bytes(results, self.max_result_bytes,
                                               truncated)
        self._notify("write_applied", {
            "plan_id": out.get("plan_id") or plan_id, "probe": meta.name,
            "risk_class": getattr(meta, "risk_class", None)})
        env = {"ask_id": ask_id, "ts": time.time(), "question": question,
               "normalized": normalized, "probe": meta.name,
               "menu_version": self.menu_version, "mode": "applied",
               "confidence": None,
               "latency_ms": int((time.time() - t0) * 1000),
               "results": results,
               "write": {"plan_id": out.get("plan_id"), "state": "applied",
                         "target": out.get("target"),
                         "risk_class": getattr(meta, "risk_class", None),
                         "amount": out.get("amount")}}
        if out.get("verification") is not None:
            env["write"]["verification"] = out["verification"]
        if truncated:
            env["truncated"] = truncated
        self._audit(env)
        return env

    # -- public retrieval --------------------------------------------------
    def retrieve(self, query: str, k: int = 8):
        """Rank the probes for a query WITHOUT executing anything.

        Public form of the retrieval step ``ask`` uses, for agent surfaces
        (MCP ``search``, HTTP): an agent should be able to ask "which tools
        could answer this?" before spending a call. Returns
        ``[(ProbeMeta, score), ...]`` in rank order; empty when nothing
        scores.
        """
        if not isinstance(query, str):
            raise TypeError(
                f"query must be a str, got {type(query).__name__}")
        normalized, _moved = self._normalize(query.strip())
        return self._retrieve(normalized, k)

    # -- public dry run ----------------------------------------------------
    def dry_run(self, question: str, k: int = 8) -> Dict[str, Any]:
        """Would this question be answered — WITHOUT running a probe.

        The decision half of ask() with the execution half removed: the same
        normalisation, the same retrieval, the same argument extraction, the
        same calibrated gate. No probe runs, nothing is cached, nothing is
        added to the audit log.

        This exists because a mesh peer needs to know whether a question is
        routable *before* paying for a round trip, and because advertising a
        capability we would refuse is worse than advertising none. It is kept
        honest by ``tests/test_router_dry_run.py``, which asserts agreement
        with ask() on every conformance case — a second implementation of the
        decision is only safe while a test proves they are the same decision.
        """
        t0 = time.time()
        if not isinstance(question, str):
            raise TypeError(
                f"question must be a str, got {type(question).__name__}")
        normalized, _moved = self._normalize(question.strip())
        out = {"question": question, "normalized": normalized,
               "menu_version": self.menu_version,
               "gate_version": GATE_VERSION,
               "would": "refused", "would_answer": False,
               "probe": None, "refusal_reason": None,
               "scores": [], "candidates": []}

        retrieved = []

        def _done(reason=None, probe=None, status="refused"):
            out["refusal_reason"] = reason
            out["probe"] = probe
            out["would"] = status
            out["would_answer"] = status in ("answered", "defer_to_model")
            if reason in ("no_probe_matches", "below_floor",
                          "low_coverage"):
                sugg = _suggestions_for(normalized, retrieved, reason,
                                        self.metas)
                if sugg:
                    out["suggestions"] = sugg
            out["ms"] = round((time.time() - t0) * 1000, 3)
            return out

        # Mirror ask(): a destructive imperative is refused before retrieval so
        # it reports action_intent rather than degrading into no_probe_matches.
        if action_intent_reason(normalized, self._action_vocab):
            return _done("action_intent")

        retrieved = self._retrieve(normalized, k)
        out["scores"] = [{"probe": m.name, "score": round(s, 3)}
                         for m, s in retrieved[:3]]

        best, oor, args_failed, exec_cands = None, None, False, []
        top_missing = False
        if retrieved:
            for _meta, _score in retrieved:
                try:
                    kwargs = extract_args(_meta, normalized)
                except ArgOutOfRange as exc:
                    oor = exc
                    continue
                if kwargs is None:
                    args_failed = True
                    if _meta is retrieved[0][0]:
                        top_missing = True
                    continue
                if not _passes_coverage(_meta, tokens(normalized)):
                    continue
                has_caged = any(s.get("required", True) or s.get("pattern")
                                for s in _meta.args.values())
                if not has_caged and _score < 0.5 * retrieved[0][1]:
                    continue
                ignored = self._unconsumed_for(_meta, kwargs, normalized)
                effective = (_score
                             + ARG_MATCH_BONUS * _args_seen(kwargs, normalized)
                             - UNCONSUMED_PENALTY * len(ignored))
                exec_cands.append({"probe": _meta.name,
                                   "score": round(_score, 3)})
                if (best is None or effective > best[0]
                        or (effective == best[0]
                            and getattr(best[2], "write", False)
                            and not getattr(_meta, "write", False))):
                    best = (effective, _score, _meta, kwargs)

        if (best is not None and top_missing
                and best[2] is not retrieved[0][0]
                and best[1] < retrieved[0][1]):
            # The best-ranked probe is the RIGHT one but needs an argument
            # the question does not carry ("dns records" for a probe that
            # takes a zone). Answering with a STRICTLY lower-ranked
            # executable probe is answering a DIFFERENT question — the
            # substitution this system refuses elsewhere. A tie is genuine
            # ambiguity, not substitution: the executable candidate is the
            # one that can answer the question as asked.
            best = None

        if best is None and oor is not None:
            return _done("out_of_range")

        chosen = best
        runner_up = None
        if chosen is not None and len(exec_cands) > 1:
            # The runner-up must be an EXECUTABLE candidate, exactly as in
            # ask(): comparing against a higher-scoring probe whose arguments
            # did not extract produced false ambiguity refusals.
            names = {c["probe"] for c in exec_cands} - {chosen[2].name}
            pick = [(_m, _s) for _m, _s in retrieved
                    if _m.name in names and _m.name != chosen[2].name]
            if pick:
                best_c = max(pick, key=lambda x: x[1])
                runner_up = (best_c[0], best_c[1])
        gate_reason = self._gate(
            normalized, runner_up,
            (chosen[2], chosen[1], chosen[3]) if chosen else None)
        out["candidates"] = exec_cands[:3]
        if gate_reason is not None:
            if self.model_fallback is not None:
                return _done(None, None, "defer_to_model")
            return _done(gate_reason)
        if chosen is not None:
            return _done(None, chosen[2].name, "answered")
        if self.model_fallback is not None:
            return _done(None, None, "defer_to_model")
        if args_failed:
            return _done("args_not_extractable")
        return _done(action_intent_reason(normalized, self._action_vocab)
                     or "no_probe_matches")

    # -- public ask --------------------------------------------------------
    def ask(self, question: str, k: int = 8, full: bool = False,
            use_cache: bool = True,
            timeout_s: Optional[float] = None,
            refuse_stale: Optional[bool] = None) -> Dict[str, Any]:
        t0 = time.time()
        ask_id = uuid.uuid4().hex[:12]
        code_hash = self.code_hash
        effective_refuse_stale = (self.refuse_stale if refuse_stale is None
                                  else bool(refuse_stale))
        # A non-string question raised AttributeError deep inside normalisation
        # ("'NoneType' object has no attribute 'strip'"). Say what is wrong.
        if not isinstance(question, str):
            raise TypeError(
                f"question must be a str, got {type(question).__name__}")
        normalized, moved = self._normalize(question.strip())
        if moved:
            print("normalized:", normalized, flush=True)
        key = self._key(normalized)
        pipeline = self._pipeline(question, normalized)

        # Destructive questions that score ZERO lexically ("delete all
        # invoices") must still get the SPECIFIC action_intent reason, not
        # the generic no_probe_matches. The check runs BEFORE the walk so it
        # fires even when no probe is executable.
        if action_intent_reason(normalized, self._action_vocab):
            self._refuse(ask_id, time.time(), question, normalized,
                         "action_intent")

        force_fresh = False
        # A per-request PII policy makes the masked payload request-scoped;
        # never read or write the question cache under one.
        cache_ok = use_cache and _PII_POLICY.get() is None
        if cache_ok:
            hit = self._cache_load(key)
            if hit is None:
                # Back-compat (T8): pre-3.11.43 cache entries were keyed
                # without code_hash. Look there once; if found, _cache_load
                # still applies host/path checks when the entry carries them.
                hit = self._cache_load(self._key(normalized, include_code=False))
            if hit:
                cand = dict(hit["payload"])
                now_dt = self._now_dt()
                old_fresh = cand.get("freshness") if isinstance(
                    cand.get("freshness"), dict) else {}
                contract = hit.get("freshness_contract")
                if not isinstance(contract, dict):
                    contract = {"max_age_s": old_fresh.get("max_age_s"),
                                "kind": "timestamp"}
                if cand.get("data_as_of") is not None:
                    _dao, _df, _dw = _freshness_envelope(
                        None, {**contract, "data_as_of": cand.get("data_as_of")},
                        now=now_dt)
                    cand["data_as_of"] = _dao
                    cand["freshness"] = _df
                else:
                    cand["freshness"] = {
                        "state": "unknown", "age_seconds": None,
                        "max_age_s": contract.get("max_age_s"),
                        "checked_at": iso8601(now_dt)}
                # T2: a cached answer whose re-evaluated freshness is stale
                # is re-executed by default (cache_when_stale=refresh).
                if (cand["freshness"].get("state") == "stale"
                        and self.cache_when_stale == "refresh"):
                    hit = None
                    force_fresh = True
                else:
                    cached_ts = float(hit.get("ts") or 0) or time.time()
                    cand.update({
                        "ask_id": ask_id, "cached": True,
                        "code_hash": code_hash,
                        "cached_at": hit.get("cached_at")
                        or iso8601_timestamp(cached_ts),
                        "age_s": max(0, int(round(time.time() - cached_ts))),
                        "question": question, "normalized": normalized,
                        "ts": time.time(),
                        "ts_utc": iso8601_timestamp(time.time()),
                        "checked_utc": iso8601(now_dt),
                        "checked_at": iso8601(now_dt),
                        "latency_ms": int((time.time() - t0) * 1000)})
                    cand.pop("audit", None)
                    if (effective_refuse_stale
                            and cand["freshness"].get("state") == "stale"):
                        self._stale_refusal(cand, cand.get("probe"))
                    self._audit(
                        cand,
                        freshness_contract=hit.get("freshness_contract"))
                    return cand

        retrieved = self._retrieve(normalized, k)
        if pipeline is not None:
            retrieved = self._apply_retrievers(normalized, retrieved, k,
                                               pipeline)

        results, used_probe, mode, conf = None, None, "retrieval", None
        result_trunc: Dict[str, Any] = {}
        probe_cached = False
        exec_kwargs = {}
        gate_reason_for_audit = None
        timed_out = False
        metadata: Dict[str, Any] = {"freshness": None, "summary_text": None,
                                    "headline": None, "warnings": []}
        freshness_contract: Dict[str, Any] = {}
        args_failed = False   # a probe matched but its args could not be
                              # extracted - its own honest refusal reason

        if retrieved:
            used_probe = retrieved[0][0].name

            # deterministic fast path: consider every probe in the top-K whose
            # required args are extractable with certainty, and execute the one
            # that explains the MOST of the question.
            #
            # Taking the first executable candidate instead was a false
            # positive: "sales by quarter" matched total_sales and returned a
            # single grand total — a confident answer to a question that was
            # not asked. A probe that accounts for the question's own words
            # through its extracted arguments is the better match.
            best = None   # (effective, lexical, meta, kwargs)
            oor = None    # first out-of-range argument we hit
            exec_cands = []   # every candidate we could actually execute -
                              # ambiguity is judged between THESE, not between
                              # the chosen one and a higher-scoring probe whose
                              # arguments did not extract
            top_missing = False
            for _meta, _score in retrieved:
                try:
                    kwargs = extract_args(_meta, normalized)
                except ArgOutOfRange as exc:
                    oor = exc
                    continue
                if kwargs is None:
                    args_failed = True
                    if _meta is retrieved[0][0]:
                        top_missing = True
                    continue
                # A probe that opts into min_coverage must be substantially
                # present in the question, not merely touching it.
                if not _passes_coverage(_meta, tokens(normalized)):
                    continue
                # Strong-match rule: a probe with NO caged args is ambiguous
                # (any question could hit it) — only auto-execute it if it is a
                # strong lexical match (>= 1/2 of rank-1's score). Caged probes
                # with all args extracted are always confident.
                has_caged = any(s.get("required", True) or s.get("pattern")
                                for s in _meta.args.values())
                if not has_caged and _score < 0.5 * retrieved[0][1]:
                    continue
                # A probe that ignores a value the user NAMED is answering a
                # different question, so it must lose to one that consumes it.
                # Without this, "total revenue by region" matched the flat
                # total_revenue (trigger "total revenue", overlap 2) and
                # returned ONE grand total while 'region' was dropped.
                ignored = self._unconsumed_for(_meta, kwargs, normalized)
                effective = (_score
                             + ARG_MATCH_BONUS * _args_seen(kwargs, normalized)
                             - UNCONSUMED_PENALTY * len(ignored))
                exec_cands.append((effective, _score, _meta, kwargs))
                if (best is None or effective > best[0]
                        or (effective == best[0]
                            and getattr(best[2], "write", False)
                            and not getattr(_meta, "write", False))):
                    best = (effective, _score, _meta, kwargs)

            if (best is not None and top_missing
                    and best[2] is not retrieved[0][0]
                    and best[1] < retrieved[0][1]):
                # Never substitute a STRICTLY lower-ranked executable probe
                # for the best-ranked one that merely needs an argument;
                # refuse (or let the model fill it) instead of answering a
                # different question. A tie is resolved in favour of the
                # executable candidate.
                best = None

            if best is None and oor is not None:
                # The user named a value outside every candidate's declared
                # range. No model can repair that, so refuse with the reason
                # rather than quietly answering about something else.
                env = {"ask_id": ask_id, "ts": time.time(), "question": question,
                       "normalized": normalized, "probe": None,
                       "menu_version": self.menu_version, "mode": "refused",
                       "error": str(oor), "results": None,
                       "refusal_reason": "out_of_range",
                       "discarded": {"out_of_range": {
                           oor.argname: {"value": oor.value,
                                         "min": oor.lo, "max": oor.hi}}}}
                self._audit(env)
                raise NoResults(env)

            # ── the three-outcome decision ────────────────────────────────
            # CONFIDENT: execute. UNSURE: do not execute - let the fallback
            # try, and refuse if it abstains. The decision is made from the
            # menu and the question alone.
            chosen = best if best is not None else None
            runner_up = None
            if chosen is not None and len(exec_cands) > 1:
                others = [c for c in exec_cands if c[2].name != chosen[2].name]
                if others:
                    best_c = max(others, key=lambda c: c[1])
                    runner_up = (best_c[2], best_c[1])   # (meta, lexical score)
            gate_reason = self._gate(
                normalized, runner_up,
                (chosen[2], chosen[1], chosen[3]) if chosen else None)
            if gate_reason is not None:
                if self.model_fallback is None:
                    self._refuse(ask_id, time.time(), question, normalized,
                                 gate_reason, retrieved)
                # UNSURE with a fallback: skip the deterministic execute and
                # let the model path below try. If it abstains we refuse with
                # model_abstained. The reason is carried so the audit shows WHY
                # the deterministic layer stood down.
                gate_reason_for_audit = gate_reason
            else:
                gate_reason_for_audit = None

            if best is not None and gate_reason is None:
                _meta, kwargs = best[2], best[3]
                exec_kwargs = dict(kwargs)
                fn = self.by_name[_meta.name]
                hook_reason = None
                if not getattr(_meta, "write", False):
                    if pipeline is not None:
                        pctx = {"probe": _meta.name,
                                "args": dict(kwargs)}
                        pipeline.context.update(pctx)
                        hook_reason = (pipeline.veto("validate_args", pctx)
                                       or pipeline.veto("policy", pctx))
                        if not hook_reason:
                            hook_reason = pipeline.run_validators(
                                normalized, _meta.name, kwargs)
                        if not hook_reason:
                            hook_reason = pipeline.run_policy_engines({
                                "kind": "ask", "question": normalized,
                                "probe": _meta.name, "args": dict(kwargs),
                                "role": pipeline.context.get("role"),
                                "tenant": pipeline.context.get("tenant"),
                                "instance": self.name})
                    if not hook_reason:
                        hook_reason = self.policy_verdict(
                            normalized, _meta.name, kwargs,
                            include_engines=False)
                if hook_reason:
                    self._refuse(ask_id, time.time(), question, normalized,
                                 hook_reason, retrieved)
                # WRITE: a probe that declared write=True NEVER executes on
                # ask. Mint a deterministic plan (masked in the journal) and
                # return a pending confirmation. Without a confirm store the
                # plan is still minted and refused as pending — a write is
                # never silently executed, even by a plain library caller.
                if getattr(_meta, "write", False):
                    from .hitl import ConfirmRequired
                    from . import writes as _writes
                    if pipeline is not None:
                        _wpctx = {"probe": _meta.name,
                                  "args": dict(kwargs)}
                        pipeline.context.update(_wpctx)
                        _write_veto = (pipeline.veto("validate_args", _wpctx)
                                       or pipeline.veto("policy", _wpctx))
                        if not _write_veto:
                            _write_veto = pipeline.run_validators(
                                normalized, _meta.name, kwargs)
                        if not _write_veto:
                            _write_veto = pipeline.run_policy_engines({
                                "kind": "write", "question": normalized,
                                "probe": _meta.name, "args": dict(kwargs),
                                "role": pipeline.context.get("role"),
                                "tenant": pipeline.context.get("tenant"),
                                "instance": self.name})
                        if _write_veto:
                            self._refuse(ask_id, time.time(), question,
                                         normalized, _write_veto, retrieved)
                    try:
                        plan = _writes.plan(
                            _meta, dict(kwargs), self.state_dir,
                            question=normalized,
                            policy_hooks=self.policy_hooks)
                    except _writes.WriteRefused as exc:
                        self._refuse(ask_id, time.time(), question,
                                     normalized, exc.reason, retrieved,
                                     extra={"error": str(exc)})
                    if plan["state"] == "applied":
                        # Minting a confirmation for a plan that already fired
                        # is a false positive: the token could only ever be
                        # refused. Say so at ask time.
                        self._refuse(
                            ask_id, time.time(), question, normalized,
                            "write_duplicate", retrieved,
                            extra={"error": (f"plan {plan['plan_id']} is "
                                             f"already applied — undo it "
                                             f"before applying again")})
                    _wp = {"plan_id": plan["plan_id"], "probe": _meta.name,
                           "risk_class": getattr(_meta, "risk_class", None)}
                    self._notify("write_pending", _wp)
                    self._request_approval(_wp)
                    exc = ConfirmRequired(
                        _meta.name, dict(kwargs),
                        f"write probe {_meta.name} requires approval",
                        plan_id=plan["plan_id"])
                    if self.confirm_store is not None:
                        self.confirm_store.create(
                            lambda m=_meta, a=dict(kwargs),
                            p=plan["plan_id"], q=question, n=normalized,
                            i=ask_id:
                            self._execute_write(m, a, p, q, n, i),
                            {}, exc.reason, token=exc.token,
                            probe_name=_meta.name)
                    raise exc

                # HITL: a probe that declared confirm=True NEVER fires without
                # a returned token — whether or not this surface installed a
                # confirm store. A CLI/library/multi caller with no store still
                # gets ConfirmRequired (the pending entry is created only when
                # a store exists to complete it); executing directly here was
                # a silent bypass of the confirmation contract.
                if getattr(_meta, "confirm", False):
                    from .hitl import ConfirmRequired
                    exc = ConfirmRequired(
                        _meta.name, dict(kwargs),
                        "probe requires confirmation")
                    if self.confirm_store is not None:
                        self.confirm_store.create(
                            lambda m=_meta, k=dict(kwargs), q=question,
                            n=normalized, a=ask_id:
                            self._execute_confirmed(m, k, q, n, a),
                            {}, exc.reason, token=exc.token,
                            probe_name=_meta.name)
                    raise exc
                mode = "deterministic"
                used_probe = _meta.name
                if timeout_s is not None:
                    _eff_timeout = max(0.0, float(timeout_s))
                elif getattr(_meta, "timeout_s", None) is not None:
                    _eff_timeout = max(0.0, float(_meta.timeout_s))
                else:
                    _eff_timeout = self.probe_timeout_s

                def timed_fn(_fn=fn, _pname=_meta.name, _to=_eff_timeout, **kw):
                    return _call_probe_timeout(_fn, kw, _to, _pname)
                try:
                    r, probe_cached, result_trunc = self._run_probe_cached(
                        self._result_key(_meta, kwargs)
                        if (use_cache and not force_fresh) else None,
                        timed_fn, kwargs,
                        ttl=getattr(_meta, "cache_ttl_s", None))
                    if isinstance(r, dict):
                        r = {**r, "_tool": _meta.name}
                        results = [r]
                    elif isinstance(r, list):
                        results = r
                except ProbeTimeoutError as exc:
                    results = [{"error": str(exc), "_tool": _meta.name}]
                    mode = "deterministic-error"
                    timed_out = True
                except Exception as exc:
                    results = [{"error":
                                f"{type(exc).__name__}: {str(exc)[:200]}",
                                "_tool": _meta.name}]
                    mode = "deterministic-error"

        if results is None:
            # Nothing the deterministic layer would stand behind. Either no
            # probe matched, or the calibrated gate stood down (UNSURE). Consult
            # the model when one is configured - with the retrieved subset if
            # lexical retrieval found something, otherwise with the whole menu.
            if self.model_fallback is None:
                if gate_reason_for_audit:
                    # Gate stood down with no model to consult: refused, same
                    # as the confident-guess case below would have been.
                    self._refuse(ask_id, time.time(), question, normalized,
                                 gate_reason_for_audit, retrieved=retrieved)
                if args_failed:
                    refusal_reason = "args_not_extractable"
                else:
                    refusal_reason = (action_intent_reason(normalized,
                                                           self._action_vocab)
                                      or "no_probe_matches")
                # THE v2.9.6 FIX: this branch used to build its audit
                # envelope inline and omit `ts` and `mode`. Every other
                # refusal path emits the full schema via _refuse; these rows
                # did not, so `refusal_rate()` — which skips rows without a
                # numeric ts — counted the ask as NEITHER ask NOR refusal and
                # the fleet SLO silently undercounted. Route it through the
                # same door; the per-reason prose lives in _refuse now.
                self._refuse(ask_id, time.time(), question, normalized,
                             refusal_reason, retrieved=retrieved)
            conf = None
            # The model fallback may only choose a READ capability. Write and
            # confirm probes are gated capabilities: their side effects must go
            # through plan/confirm, never through a provider/model calling the
            # probe function directly. Excluding them here protects every
            # fallback implementation at once.
            candidates = [
                m for m in ([m for m, _s in retrieved] if retrieved
                            else list(self.metas))
                if not getattr(m, "write", False)
                and not getattr(m, "confirm", False)]
            if not candidates:
                self._refuse(
                    ask_id, time.time(), question, normalized,
                    gate_reason_for_audit
                    or ("args_not_extractable" if args_failed
                        else "no_probe_matches"),
                    retrieved)
            mode = "model"
            try:
                results = self.model_fallback(normalized, candidates)
            except InvalidArgumentsError as exc:
                self._refuse(ask_id, time.time(), question, normalized,
                             "invalid_arguments", retrieved,
                             extra={"invalid_arguments": exc.details})
            if _model_abstained(results):
                # The fallback looked at the menu and declined - "none of
                # these". That is an HONEST answer and must be surfaced as one:
                # converting it into a refusal keeps the no-guessing contract
                # one layer up, instead of answering whatever ranked first.
                abstain_env = {"ask_id": ask_id, "ts": time.time(),
                               "question": question, "normalized": normalized,
                               "probe": None,
                               "menu_version": self.menu_version,
                               "mode": "refused",
                               "error": "the model fallback examined the menu "
                                        "and abstained - none of the "
                                        "available probes answer this",
                               "results": None,
                               "refusal_reason": "model_abstained",
                               "scores": [{"probe": m.name, "score": round(s2, 3)}
                                          for m, s2 in (retrieved or [])[:3]]}
                self._audit(abstain_env)
                raise NoResults(abstain_env)
            # The model may pick a different probe than rank-1, but ONLY one
            # of the candidates it was offered and that the menu exposes.
            # Post-selection validation: a fabricated/foreign `_tool` name must
            # never be attributed or returned as an answer from this instance.
            picked = _tool_of(results)
            if picked is not None:
                offered = {m.name for m in candidates}
                picked_meta = (self.by_name.get(picked)
                               if isinstance(picked, str) else None)
                if (not isinstance(picked, str) or picked not in offered
                        or picked not in self.by_name
                        or getattr(picked_meta, "write", False)
                        or getattr(picked_meta, "confirm", False)):
                    self._refuse(
                        ask_id, time.time(), question, normalized,
                        "no_probe_matches", retrieved,
                        extra={"error": (
                            "refused (no_probe_matches): model selected "
                            f"probe {picked!r}, which is not exposed in this "
                            "menu")})
                used_probe = picked
            else:
                used_probe = (retrieved[0][0].name if retrieved else None)

        # A genuine error envelope (non-empty error message) is a failed
        # probe call, not a normal answer: mark it so verification/caching/MCP
        # agree. A data field named `error` with null/empty/zero/list value is
        # ordinary data and keeps the normal mode.
        if results_error_message(results):
            if mode == "deterministic":
                mode = "deterministic-error"
            elif mode == "model":
                mode = "model-error"

        # Reserved probe metadata: `_freshness` and `_summary` are promoted
        # to the envelope (never left in public results, never guessed).
        if results is not None:
            results, metadata = extract_reserved_metadata(results)
        if pipeline is not None and results is not None:
            pipeline.context.update({"probe": used_probe,
                                     "args": dict(exec_kwargs)})
            try:
                results, _plugin_changed = pipeline.transform(
                    "transform_result", results,
                    {"probe": used_probe, "args": dict(exec_kwargs)})
            except Exception:                              # noqa: BLE001
                self._refuse(ask_id, time.time(), question, normalized,
                             "plugin_transform_failed", retrieved)
            pipeline.observe("transform_result", {"probe": used_probe})
        used_meta = next((m for m in self.metas
                          if m.name == used_probe), None)
        if isinstance(getattr(used_meta, "freshness", None), dict):
            freshness_contract.update(used_meta.freshness)
        if isinstance(metadata.get("freshness"), dict):
            freshness_contract.update(metadata["freshness"])
        now_dt = self._now_dt()
        data_as_of, freshness, fwarn = _freshness_envelope(
            used_meta, metadata.get("freshness"), now=now_dt)
        warnings: List[Dict[str, Any]] = []
        for msg in list(metadata.get("warnings") or []) + list(fwarn or []):
            warnings.append({"code": "freshness_metadata",
                             "message": str(msg)})

        # Cap ROWS before masking: a probe that ignored its own "small
        # results" promise used to have every one of 50k rows walked by the
        # PII masker before 49,800 were thrown away. Masking never changes
        # the row count, so slicing first is the same answer for less work.
        results, truncated = _cap_result_rows(results, self.max_rows)
        if result_trunc:
            # A probe-cache hit was capped when it was stored; its marker must
            # survive, or a replayed answer would look complete.
            truncated = {**result_trunc, **truncated}
        # Per-request policy (an ACL may grant one agent PII visibility);
        # None means "use the instance default".
        _pii = _PII_POLICY.get()
        if (self.pii_mask if _pii is None else _pii):
            results = mask_pii(results)
        # Then make the payload encodable: Decimal/date/bytes in a result must
        # not 500 the service.
        results = jsonable(results)
        # T3: flag naive timestamps in probe results (values like
        # "2026-12-22 23:57:49" carry no offset and cannot be ordered).
        try:
            from .shapes import find_naive_timestamps
            for _path in find_naive_timestamps(results):
                warnings.append({"code": "naive_timestamp", "path": _path,
                                 "message": "timestamp has no timezone "
                                            "offset/Z; use iso8601()"})
        except Exception:                          # noqa: BLE001
            pass
        # Finally the byte ceiling: a row cap does not bound string sizes.
        results, truncated = _cap_result_bytes(results, self.max_result_bytes,
                                               truncated)
        empty = results in (None, [], {}) or (isinstance(results, list)
                                              and len(results) == 0)
        discarded = self._discarded(used_probe, exec_kwargs, normalized, results)
        summary_text = metadata.get("summary_text")
        headline = metadata.get("headline")
        if (self.pii_mask if _pii is None else _pii):
            if isinstance(summary_text, str):
                summary_text = _mask_storage_value(summary_text)
            if isinstance(headline, dict):
                headline = mask_pii(headline)
        if isinstance(headline, dict):
            headline = jsonable(headline)
        ts_val = time.time()
        checked_iso = iso8601(now_dt)
        env = {"ask_id": ask_id, "ts": ts_val, "ts_utc": iso8601_timestamp(ts_val),
               "checked_utc": checked_iso, "checked_at": checked_iso,
               "question": question, "normalized": normalized,
               "probe": used_probe, "menu_version": self.menu_version,
               "code_hash": code_hash, "cached": False,
               "mode": mode, "confidence": conf,
               "latency_ms": int((time.time() - t0) * 1000),
               "freshness": freshness,
               "results": None if empty else results}
        if data_as_of is not None:
            env["data_as_of"] = data_as_of
        if isinstance(summary_text, str) and summary_text.strip():
            env["summary"] = summary_text.strip()[:240]
        if isinstance(headline, dict) and headline:
            env["headline"] = headline
        if timed_out:
            env["timeout"] = True
        if warnings:
            env["warnings"] = warnings
        if truncated:
            env["truncated"] = truncated
        if probe_cached:
            # A distinct key from `cached` (the ask cache): this answer was
            # served from the PROBE-result cache, i.e. another question
            # resolved to the same probe+args. Conflating them made an
            # expired question-cache entry look like a hit.
            env["probe_cached"] = True
        if discarded:
            env["discarded"] = discarded
        plugin_effects = list(pipeline.effects) if pipeline is not None else []
        if plugin_effects:
            env["plugin_effects"] = plugin_effects
        _prov = self.plugin_provenance.get(used_probe) or {}
        lineage = {"probe": used_probe, "menu_version": self.menu_version,
                   "code_hash": code_hash}
        if _prov:
            lineage.update(_prov)
        for _lk in ("role", "tenant"):
            if pipeline is not None and pipeline.context.get(_lk):
                lineage[_lk] = pipeline.context.get(_lk)
        if plugin_effects:
            lineage["effects"] = [
                {k: e.get(k) for k in ("plugin", "stage", "name", "action")}
                for e in plugin_effects]
        env["lineage"] = lineage
        if empty:
            env["error"] = "no results produced for this question"
            # Every refusal carries a BARE TOKEN, including the one produced by
            # a probe that ran and returned nothing. Clients branch on it; an
            # envelope with only a sentence forces them to string-match prose.
            env["refusal_reason"] = "no_results"
            self._audit(env)
            raise NoResults(env)

        if discarded and self.strict_discards:
            # Asked for a filtered answer; would have returned an unfiltered
            # one. Refuse rather than answer a different question. This is a
            # REFUSAL, so it carries the refusal schema — including the bare
            # token. "dropped_filter" has sat in REFUSAL_REASONS next to
            # GATE_VERSION all along; this branch just never emitted it, so
            # strict-mode refusals reached clients with results=None and no
            # token to branch on.
            env["mode"] = "refused"
            env["probe"] = None
            env["refusal_reason"] = "dropped_filter"
            env["error"] = (f"would have ignored {_discard_summary(discarded)} "
                            f"— refusing in strict mode")
            env["results"] = None
            self._audit(env)
            raise NoResults(env)

        if (effective_refuse_stale
                and freshness.get("state") == "stale"):
            self._stale_refusal(env, used_probe)
        self._audit(env, freshness_contract=freshness_contract)
        # Never cache a failure. Errors here are usually environmental and
        # fixable (a missing library, a DB that was down, a timeout); caching
        # one for the whole TTL means the user installs the missing piece,
        # retries, and keeps getting the stale error for an hour.
        #
        # Nor cache a PARTIAL answer: memoizing it as though it were complete
        # is how a dropped filter becomes permanent for the whole TTL.
        # `use_cache=False` bypasses READS (question + probe result cache) so
        # a caller can force a fresh execution; a clean answer is still
        # written so the cache warms for later callers. A request-scoped PII
        # policy never reads OR writes the shared cache.
        if _PII_POLICY.get() is None and not _is_error_envelope(env) \
                and not discarded:
            self._cache_store(key, env,
                              freshness_contract=freshness_contract)
        return env


# How much to favour a probe whose extracted arguments are actually present
# in the question (i.e. it consumed the user's words instead of ignoring
# them). Kept above the per-trigger weight so it can outrank a probe that
# merely shares vocabulary.
ARG_MATCH_BONUS = 3.0

# Per named-but-ignored filter value. Must outweigh the per-trigger weight
# (4.0), the exact-phrase bonus (5.0 x the covered trigger's length - the
# question "total revenue by region" contains the exact phrase "total
# revenue"), AND the arg-match bonus: consuming "region" must beat phrasing.
# 27.6 + 6 - 12 < 13.6 + 6 + 12.
UNCONSUMED_PENALTY = 12.0


def _args_seen(kwargs, question: str, meta: "ProbeMeta | None" = None) -> int:
    """How many extracted argument values appear in the question itself.

    E7 (gate path only): extract_args fills OPTIONAL args from their spec
    default when the question does not name them — an enum fallback like
    "all", a default page number, status="open". Such a filled value can
    then coincide with a word in the question text, and counting it let a
    sentence that merely contains "all" (or "today", or a page number)
    switch the ENTIRE confidence gate off — floor, margin, qualifier checks
    all skipped — promoting a weak 6.3 match into a confident answer.
    Worse, enum extraction is substring-based, so a default value that
    appears as a word is INDISTINGUISHABLE at this layer from one the
    question deliberately named. Per the defect prescription, gate bypass
    therefore requires a NON-DEFAULT argument (no `required: False`, no
    `default`) whose value the question contains: required args only ever
    hold genuinely extracted values, so the word in the question is real
    evidence there. Optional args — even genuinely named ones — never
    disable the gate; the prose score has to carry the question. Callers
    without meta (the ARG_MATCH_BONUS scoring term) keep the original
    behaviour.
    """
    if not kwargs:
        return 0
    q = question.lower()
    specs = (meta.args if meta is not None else None) or {}
    n = 0
    for name, value in kwargs.items():
        if not isinstance(value, str) or not value:
            continue
        if value.lower() not in q:
            continue
        spec = specs.get(name)
        if spec is not None and (spec.get("required") is False
                                 or spec.get("default") is not None):
            continue    # optional/defaulted arg: never bypasses the gate
        n += 1
    return n


ABSTAIN_MARKERS = ("none_of_these", "none of these", "abstain", "no_probe",
                   "no_match", "no match")


def _model_abstained(results) -> bool:
    """Did the model fallback DECLINE rather than answer?

    The 121M selector can abstain (needle's none_of_these) and any custom
    fallback can signal the same by returning None/empty or a result tagged
    with an abstain marker. Treating a decline as an answer would be the
    confident-wrong failure one layer up.
    """
    if results in (None, [], {}):
        return True
    if isinstance(results, list):
        return any(_model_abstained(r) for r in results)
    if isinstance(results, dict):
        tool = str(results.get("_tool", "")).lower()
        if any(marker in tool for marker in ABSTAIN_MARKERS):
            return True
        err = str(results.get("error", "")).lower()
        return any(marker in err for marker in ABSTAIN_MARKERS)
    return False


def _tool_of(results):
    """The probe name a result list reports, if any."""
    if isinstance(results, list) and results and isinstance(results[0], dict):
        return results[0].get("_tool")
    return None


def _discard_summary(discarded):
    """Human-readable ledger, for the refusal message."""
    bits = []
    if discarded.get("terms"):
        bits.append("filter(s) " + ", ".join(map(str, discarded["terms"])))
    if discarded.get("rows"):
        bits.append("row(s) " + ", ".join(
            f"{k}={v}" for k, v in discarded["rows"].items()))
    if discarded.get("out_of_range"):
        bits.append("out-of-range " + ", ".join(
            f"{k}={v['value']} (max {v['max']})"
            for k, v in discarded["out_of_range"].items()))
    return "; ".join(bits) or "something"


def _freshness_envelope(meta=None, raw=None, now=None):
    """Compute (data_as_of, freshness, warnings) for an answer.

    Row-level `_freshness` overrides ProbeMeta.freshness declarations. The
    freshness state is honest: without a data_as_of it is `unknown`; a day
    contract compares the local calendar day (so yesterday's bucket is stale
    even if midnight was < max_age_s ago); a timestamp contract without
    max_age_s cannot assert freshness and stays `unknown`.
    """
    now = now or utc_now()
    checked_at = iso8601(now)
    decl = getattr(meta, "freshness", None) if meta is not None else None
    combined: Dict[str, Any] = {}
    if isinstance(decl, dict):
        combined.update(decl)
    if isinstance(raw, dict):
        combined.update(raw)
    warnings: List[str] = []
    max_age_s = None
    if combined.get("max_age_s") is not None:
        try:
            max_age_s = int(combined["max_age_s"])
            if max_age_s < 0:
                raise ValueError
        except (TypeError, ValueError):
            warnings.append("invalid freshness.max_age_s ignored")
            max_age_s = None
    grace_s = 0
    if combined.get("grace_s") is not None:
        try:
            grace_s = int(combined["grace_s"])
            if grace_s < 0:
                raise ValueError
        except (TypeError, ValueError):
            warnings.append("invalid freshness.grace_s ignored")
            grace_s = 0
    raw_asof = combined.get("data_as_of")
    data_as_of, age, state = None, None, "unknown"
    grace_until_dt = None
    if raw_asof is not None:
        try:
            dt = parse_iso8601(raw_asof)
            data_as_of = _iso_with_offset(dt)
            age = int(round((now - dt).total_seconds()))
            kind = str(combined.get("kind") or "timestamp").strip().lower()
            if kind not in ("timestamp", "day", "interval"):
                warnings.append("invalid freshness.kind ignored")
                kind = "timestamp"
            if kind == "day":
                tzinfo = _resolve_tz(combined.get("timezone") or "UTC")
                local_now = now.astimezone(tzinfo)
                day = dt.astimezone(tzinfo).date()
                today = local_now.date()
                midnight = _dt.datetime.combine(
                    today, _dt.time.min, tzinfo=tzinfo)
                if grace_s > 0:
                    grace_until_dt = midnight + _dt.timedelta(seconds=grace_s)
                same_day = day == today
                grace_active = bool(
                    grace_until_dt is not None
                    and day == today - _dt.timedelta(days=1)
                    and local_now < grace_until_dt)
                within = max_age_s is None or age <= max_age_s
                if same_day:
                    state = "fresh" if within else "stale"
                elif grace_active:
                    state = "fresh"
                else:
                    state = "stale"
            elif max_age_s is not None:
                state = "fresh" if age <= max_age_s else "stale"
        except (TypeError, ValueError):
            warnings.append("invalid freshness.data_as_of ignored")
            data_as_of, age, state = None, None, "unknown"
    fresh = {"state": state, "age_seconds": age,
             "max_age_s": max_age_s, "checked_at": checked_at}
    if grace_until_dt is not None:
        fresh["grace_s"] = grace_s
        fresh["grace_until"] = iso8601(grace_until_dt)
    return data_as_of, fresh, warnings


def _suggestions_for(question: str, retrieved, reason: str, metas=None):
    """Up to 3 near-miss refusal suggestions (never arguments/values).

    When lexical retrieval found nothing for a genuinely unmatched question,
    fall back to a deterministic fuzzy ranking over read probes so a refusal
    still points at the closest capabilities in this instance's own menu.
    """
    if reason not in ("no_probe_matches", "below_floor", "low_coverage"):
        return []
    qts = tokens(question or "")
    pairs = [(m, float(s)) for m, s in (retrieved or [])[:3]]
    if not pairs:
        import difflib
        pool = [m for m in (metas or [])
                if not getattr(m, "write", False)
                and not getattr(m, "confirm", False)]
        qtext = (question or "").strip().lower()
        scored = []
        for m in pool:
            lex = float(score_probe(m, qts))
            text = " ".join([str(getattr(m, "name", "")),
                             str(getattr(m, "description", "")),
                             " ".join(str(t) for t in
                                      (getattr(m, "triggers", None) or []))]
                            ).lower()
            fuzzy = difflib.SequenceMatcher(None, qtext, text).ratio() * 10.0
            scored.append((m, lex if lex > 0 else fuzzy))
        scored.sort(key=lambda x: (-x[1], getattr(x[0], "name", "")))
        pairs = scored[:3]
    out = []
    for meta, score in pairs[:3]:
        triggers = [str(t) for t in (getattr(meta, "triggers", None) or [])
                    if isinstance(t, str) and t.strip()]
        best_trigger, best_overlap = "", -1
        for trig in triggers:
            overlap = len(qts & tokens(trig))
            if overlap > best_overlap:
                best_overlap, best_trigger = overlap, trig
        if not best_trigger and triggers:
            best_trigger = triggers[0]
        out.append({
            "probe": getattr(meta, "name", ""),
            "description": str(getattr(meta, "description", "") or "")[:120],
            "score": round(float(score), 3),
            "trigger_hint": best_trigger[:80],
        })
    return out


def _call_probe_timeout(fn, kwargs, timeout_s, probe_name="probe"):
    """Run fn(**kwargs) with a daemon-thread execution timeout."""
    if not timeout_s or float(timeout_s) <= 0:
        return fn(**kwargs)
    box: Dict[str, Any] = {}
    done = threading.Event()
    ctx = contextvars.copy_context()

    def runner():
        try:
            box["value"] = ctx.run(lambda: fn(**kwargs))
        except BaseException as exc:              # noqa: BLE001
            box["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=runner, daemon=True,
                              name=f"neuralosd-probe-{probe_name}")
    thread.start()
    if not done.wait(float(timeout_s)):
        raise ProbeTimeoutError(probe_name, timeout_s)
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _is_error_envelope(env) -> bool:
    """True when this envelope represents a failure rather than an answer.

    Only a genuine error (non-empty message string) counts; a result field
    named `error` with null, "", 0, or data list/dict value is normal data.
    """
    if error_message(env.get("error")):
        return True
    if str(env.get("mode") or "").endswith("-error"):
        return True
    return bool(results_error_message(env.get("results")))


def extract_args(meta: ProbeMeta, question: str) -> Optional[Dict[str, Any]]:
    """Extract ALL args of the probe (required + optional-with-defaults) from
    the question. Returns None when a REQUIRED arg cannot be extracted."""
    kwargs = {}
    int_args = [n for n, s in meta.args.items()
                if s.get("type") == "integer"]
    numbers = _ints_in_question(question) if len(int_args) > 1 else []
    used_numbers = [False] * len(numbers)
    for argname, spec in meta.args.items():
        required = spec.get("required", True)
        t = spec.get("type", "string")
        values = spec.get("values")
        if values is None:
            values = spec.get("enum")
        val = None
        if values is not None or t == "enum":
            vals = values or []
            val = match_enum_value(vals, question)
            if val is None:
                if required:
                    return None
                # Never substitute vals[0]: an optional enum the question did
                # not name used to become the first catalog value (".NET"
                # asked, "Java" answered). Use the declared default, or omit.
                default = spec.get("default")
                if default is None:
                    continue
                val = default
            kwargs[argname] = val
        elif t == "pattern":
            m = re.search(spec.get("pattern", ""), question)
            if not m:
                if required:
                    return None
                continue
            val = (m.group(1) if m.groups() else m.group(0)).strip()
            if not val:
                if required:
                    return None
                continue
            kwargs[argname] = val
        elif t == "integer":
            if len(int_args) > 1:
                # Multiple integer args: only an explicit name pairing is
                # safe (see _int_named_for).
                v = _int_named_for(argname, question, numbers, used_numbers)
                if v is None:
                    default = spec.get("default")
                    if required and default is None:
                        return None
                    if default is None:
                        continue
                    v = default
                kwargs[argname] = _int_range(argname, spec, v)
                continue
            # One integer arg: the first number is unambiguous.
            # _extract_one refuses rather than clamping, so `user 999` can
            # never come back as user 10.
            v = _extract_one(argname, spec, question)
            if v is None:
                if required:
                    return None
                continue
            kwargs[argname] = v
        elif t in ("number", "float"):
            v = _number_from_question(question)
            if v is None:
                default = spec.get("default")
                if required and default is None:
                    return None
                if default is None:
                    continue
                v = default
            kwargs[argname] = _number_range(argname, spec, v)
        elif t in ("boolean", "bool"):
            v = _bool_from_question(question)
            if v is None:
                default = spec.get("default")
                if required and default is None:
                    return None
                if default is None:
                    continue
                v = default
            kwargs[argname] = v
        else:
            val = _string_from_question(question)
            if val is None:
                if required:
                    return None
                continue
            kwargs[argname] = val
    return kwargs

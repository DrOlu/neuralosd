"""Instance — a named set of @probe capabilities with a model fallback."""
import json
import os
import re
import sys
import threading
from contextlib import contextmanager
from typing import Any, Callable, Dict, List, Optional

from . import __version__
from .probe import ProbeMeta
from .router import (Router, NoResults, audit_ledger, audit_source,
                     extract_args)

# Default ledger for SELF-TEST traffic (golden/trap replays). The user
# refusal SLO reads `ask_audit.jsonl`; a fleet that replays its bank through
# the same router must not multiply the human denominator, so replays are
# diverted here unless the caller says otherwise (CLI --audit, or the env
# var below). Never deleted, never migrated — just out of the way.
SELFTEST_AUDIT_BASENAME = "ask_audit.selftest.jsonl"


@contextmanager
def selftest_ledger(inst, audit_file: Optional[str] = None):
    """Route every audit row written inside the block to the SELF-TEST ledger.

    The single mechanism behind "self-test traffic never writes the user
    refusal ledger" — `Instance.golden_run`, `truth`, trap-synthesis
    verification and build-closure checks all route through here. Precedence
    for the target file: explicit `audit_file=` argument (the CLI --audit
    flag) > NEURALOSD_AUDIT_FILE > ask_audit.selftest.jsonl. The user ledger
    is restored on exit however the block leaves (exception-safe), and rows
    are additionally stamped via `audit_source` by each caller so the
    self-test file itself stays auditable by producer.
    """
    target = audit_file or os.environ.get("NEURALOSD_AUDIT_FILE") \
        or SELFTEST_AUDIT_BASENAME
    target = (target if os.path.isabs(target)
              else os.path.join(getattr(inst, "state_dir", None)
                                or os.path.dirname(inst.router.audit_file)
                                or ".", target))
    # the router's _audit swallows write failures (an answer must never die
    # because its ledger is unreachable) — so a typo'd --audit path would
    # lose every row SILENTLY. Creating the parent here turns that into
    # mkdir -p semantics at the one place every self-test redirect passes.
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    # ContextVar, not `inst.router.audit_file = ...`: one process serves
    # many threads, and a golden run must not capture a concurrent user row.
    with audit_ledger(target):
        yield target



class Instance:
    """A named instance = probes + optional model fallback + storage paths."""

    def __init__(self, name: str, probes: List[Callable],
                 model_fallback: Optional[Callable] = None,
                 state_dir: Optional[str] = None,
                 pii_mask: bool = True, ttl: int = 3600):
        self.name = name
        self.probes = list(probes)
        self.state_dir = state_dir or "."
        os.makedirs(self.state_dir, exist_ok=True)
        # NEURALOSD_AUDIT_FILE: per-instance override of the audit ledger
        # path. Relative names resolve against state_dir like the default.
        # Useful for pointing an instance's ledger at a mounted volume or,
        # together with `golden`, at a dedicated self-test file.
        audit_name = os.environ.get("NEURALOSD_AUDIT_FILE") or "ask_audit.jsonl"
        self.router = Router(
            probes=self.probes,
            model_fallback=model_fallback,
            cache_file=os.path.join(self.state_dir, ".ask_cache.json"),
            audit_file=(audit_name if os.path.isabs(audit_name)
                        else os.path.join(self.state_dir, audit_name)),
            pii_mask=pii_mask, ttl=ttl, name=name,
            config_dir=self.state_dir,
        )
        self.plugins = None          # set by the plugin loader
        self.plugin_provenance = {}
        self._embedder = None
        self._embed_lock = threading.Lock()
        self._synthesize_birth_traps()

    def embed(self, text: str) -> list[float]:
        """Embed text with the on-device Needle 3 engine (libneedle3).

        Raises RuntimeError / NeedleError if the engine or weights are absent.
        """
        from .ffi import LoadedNeedle
        with self._embed_lock:
            if self._embedder is None:
                self._embedder = LoadedNeedle(system="embeddings")
        return self._embedder.embed(text)

    def add_probes(self, probes, provenance=None):
        """Append plugin probes and rebuild the router's derived menu state."""
        probes = list(probes)
        if not probes:
            return
        self.probes.extend(probes)
        self.router.add_probes(probes, provenance=provenance)

    def _synthesize_birth_traps(self):
        """Every registered probe gets its misuse trap in the bank at birth
        (v2.1.0). The trap embeds the probe's raw name — a token no trigger
        knows — so it refuses while routing is conformant and fails the moment
        the router starts answering out-of-vocabulary phrasings. Idempotent.
        Golden items are NOT auto-added: they need human verification.
        """
        from .banks import auto_traps_enabled, synthesize_traps_for
        if not auto_traps_enabled() or not self.probes:
            return
        path = os.path.join(self.state_dir, "traps.json")
        metas = [getattr(p, "_probe", None) for p in self.probes]
        metas = [m for m in metas if m is not None]
        try:
            # One load, one write for the whole menu. Per-probe synthesis
            # rewrote the growing bank n times (O(n²) bytes) at every load.
            synthesize_traps_for(metas, path)
        except OSError as e:
            print(f"warning: could not auto-trap the menu: {e}",
                  file=sys.stderr)

    @property
    def menu(self):
        return self.router.menu()

    def probe_spec(self) -> Dict[str, Any]:
        """The canonical nsp/1 declaration of this instance.

        Unlike ``menu`` (the routing-compatible bare array), this carries the
        governance fields — pii, gates, write/undo/preflight, risk and rate
        limits — plus per-probe and instance digests. It is what
        ``neuralosd spec export`` writes and what an external reviewer or
        signature can pin.
        """
        from .probe_format import instance_descriptor
        return instance_descriptor(self.probes, name=self.name,
                                   generator=f"neuralosd/{__version__}")

    def ask(self, question: str, **kw) -> Dict[str, Any]:
        return self.router.ask(question, **kw)

    def lint(self, top: int = 8, max_triggers: int = 40):
        return lint_menu(self.menu, top=top, max_triggers=max_triggers)

    def golden_run(self, golden: Dict, base_port: Optional[int] = None,
                   audit_file: Optional[str] = None,
                   max_seconds: Optional[float] = None,
                   case_timeout: Optional[float] = None):
        """Run every golden question through the router, positives and TRAPS.

        A positive item declares the probe that must answer it:

            {"q": "...", "expect_probe": "open_incidents"}

        A negative item (a trap) declares that the router must REFUSE, and
        optionally why:

            {"q": "...", "expect_refusal": true,
             "refusal_reason": "no_probe_matches"}

        A confident answer to a trap is the worst failure this system has, so
        it is counted separately from a plain wrong routing and it fails the
        run. Returns a summary dict; exit code is the caller's decision.

        The bank replay is SELF-TEST traffic and writes its audit rows to a
        separate ledger — `ask_audit.selftest.jsonl` next to the user's — so
        a fleet that replays its bank does not poison the user refusal SLO.
        See `selftest_ledger` for the precedence rules. Positives stamp as
        "golden", traps as "trap".
        """
        with selftest_ledger(self, audit_file=audit_file) as target:
            if audit_file:
                print(f"audit rows -> {target}")
            return self._golden_run(golden, base_port=base_port,
                                    max_seconds=max_seconds,
                                    case_timeout=case_timeout)

    def _shape_drift_for(self, env):
        """(drift, notes) for one answered envelope against the freeze.

        No freeze, no result, or a probe that was never recorded: no claim,
        no check. A frozen shape is a promise the probe made to its clients;
        a missing key or changed type breaks it, an added key is growth.
        """
        from .shapes import diff_shapes, fingerprint
        expected = (self.router.shapes or {}).get(env.get("probe"))
        if expected is None or env.get("results") is None:
            return [], []
        return diff_shapes(expected, fingerprint(env["results"]))

    def _golden_run(self, golden: Dict, base_port: Optional[int] = None,
                    max_seconds: Optional[float] = None,
                    case_timeout: Optional[float] = None):
        import time as _time
        started = _time.time()
        correct = refused_ok = answered_trap = wrong = refused_wrong = 0
        value_checked = wrong_values = 0
        shape_drift = shape_notes = 0
        timeouts = 0
        skipped = 0
        failed_cases = []
        total = len(golden.get("items", []))
        for item in golden.get("items", []):
            q = item.get("q")
            wants_refusal = bool(item.get("expect_refusal"))
            want_reason = item.get("refusal_reason")
            if (max_seconds is not None
                    and (_time.time() - started) >= float(max_seconds)):
                timeouts += 1
                wrong += 1
                failed_cases.append(q)
                print(f"TIMEOUT  {q!r} [max-seconds {float(max_seconds):g} "
                      f"exceeded]")
                continue
            # provenance: positives are "golden", traps are "trap" — so a
            # self-test ledger can be audited by source the same way the user
            # ledger can
            with audit_source("trap" if wants_refusal else "golden"):
                try:
                    # a bank replay is a VERIFICATION: it must exercise the real
                    # code path, never the ask cache (a cached answer would let a
                    # broken probe pass on the strength of its old, correct self)
                    _ask_kw = {"use_cache": False}
                    _base_to = case_timeout
                    if _base_to is None:
                        _meta = next(
                            (m for m in self.router.metas
                             if m.name == item.get("expect_probe")), None)
                        if (_meta is not None
                                and getattr(_meta, "timeout_s", None)
                                is not None):
                            _base_to = float(_meta.timeout_s)
                        else:
                            _base_to = float(self.router.probe_timeout_s)
                    if max_seconds is not None:
                        _rem = max(0.0, float(max_seconds)
                                   - (_time.time() - started))
                        _base_to = (min(float(_base_to), _rem)
                                    if _base_to else _rem)
                    if _base_to is not None:
                        _ask_kw["timeout_s"] = float(_base_to)
                    env = self.ask(q, **_ask_kw)
                    probe, refusal_reason = env.get("probe"), env.get("refusal_reason")
                    _res = env.get("results")
                    from .oracles import (error_message,
                                          results_error_message)
                    _err = (str(env.get("mode") or "").endswith("-error")
                            or bool(error_message(env.get("error")))
                            or bool(results_error_message(_res)))
                    answered = (_res not in (None, [], {})) and not _err
                    error_env = _err
                    timed_out = bool(env.get("timeout") is True)
                except NoResults as e:
                    env = getattr(e, "envelope", {}) or {}
                    probe = env.get("probe")
                    refusal_reason = env.get("refusal_reason")
                    answered = False
                    error_env = False
                    timed_out = bool(env.get("timeout") is True)
            if timed_out:
                timeouts += 1
                wrong += 1
                failed_cases.append(q)
                _detail = ""
                _res = env.get("results") if isinstance(env, dict) else None
                if isinstance(_res, list) and _res and isinstance(_res[0], dict):
                    _detail = str(_res[0].get("error") or "")
                if not _detail:
                    _detail = str(env.get("error") or "") if isinstance(env, dict) else ""
                print(f"TIMEOUT  {q!r} -> {probe} [{_detail or 'probe timeout'}]")
                continue
            if wants_refusal:
                if not answered and not error_env and (
                        not want_reason or refusal_reason == want_reason):
                    ok, refused_ok = True, refused_ok + 1
                    print(f"PASS  REFUSED  {q!r} [{refusal_reason}]")
                else:
                    ok = False
                    if error_env:
                        wrong += 1
                        failed_cases.append(q)
                        print(f"FAIL  ERROR ENVELOPE  {q!r} -> {probe} "
                              f"[{refusal_reason}]")
                    else:
                        answered_trap += answered
                        wrong += 1
                        failed_cases.append(q)
                        print(f"FAIL  {'CONFIDENTLY ANSWERED' if answered else 'refused, wrong reason'}"
                              f"  {q!r} -> {probe} [{refusal_reason}]")
            else:
                expect = item.get("expect_probe")
                if expect is None:
                    # THE SCHEMA TRAP: an item with no expected probe used to
                    # auto-pass on ANY answer, so a trap encoded as
                    # expect_probe:null silently passed everything. A case that
                    # declares no expectation asserts nothing and is skipped -
                    # write it as expect_refusal instead.
                    skipped += 1
                    print(f"SKIP  {q!r} (no expect_probe / expect_refusal)")
                    continue
                ok = (expect == probe) and answered
                # VALUE-LEVEL ORACLE (v2.4.0): routing right is not enough —
                # a golden case with a typed oracle asserts the ANSWER too.
                ok_value = None
                if ok and answered:
                    from .oracles import result_health
                    health = result_health(env.get("results"))
                    if health:
                        ok = False
                        print(f"FAIL  RESULT HEALTH  {q!r} -> {probe}: "
                              f"{'; '.join(health)}")
                if ok:
                    o = item.get("oracle") or {}
                    if o.get("value") is not None:
                        from .oracles import check_answer, extract_answer
                        shape = o.get("shape") or "count"
                        actual = extract_answer(env.get("results"),
                                                o.get("path"))
                        if shape in ("set", "text_set"):
                            ok_value = check_answer(shape, o["value"], actual)
                        else:
                            cands = actual if isinstance(actual, list) \
                                else [actual]
                            ok_value = any(check_answer(shape, o["value"], c)
                                           for c in cands)
                        value_checked += 1
                        if not ok_value:
                            ok = False
                            wrong_values += 1
                            shown = actual if not isinstance(actual, list) \
                                or len(actual) <= 3 else actual[:3]
                            print(f"FAIL  WRONG VALUE  {q!r} -> {probe}: "
                                  f"oracle {o['value']} ({shape}), got {shown}")
                # SHAPE CHECK (3.11.2): a frozen result fingerprint is a
                # promise to clients. A value oracle catches a wrong NUMBER;
                # this catches a digest that reorganised itself while keeping
                # a plausible number. Drift fails the case; growth is a note.
                drift, notes = self._shape_drift_for(env)
                if drift:
                    ok = False
                    shape_drift += 1
                    for line in drift:
                        print(f"FAIL  SHAPE DRIFT  {q!r} -> {probe}: {line}")
                for line in notes:
                    shape_notes += 1
                    print(f"NOTE  shape grew  {q!r} -> {probe}: {line}")

                if ok:
                    correct += 1
                    print(f"PASS  {q!r} -> {probe}")
                else:
                    wrong += 1
                    failed_cases.append(q)
                    if ok_value is None:
                        refused_wrong += (not answered)
                    print(f"FAIL  {q!r} -> {probe} (expected {expect})")
        summary = {"total": total, "correct": correct, "refused_ok": refused_ok,
                   "answered_traps": answered_trap, "wrong": wrong,
                   "failed": failed_cases,
                   "wrong_values": wrong_values,
                   "value_checked": value_checked,
                   "shape_drift": shape_drift,
                   "shape_notes": shape_notes,
                   "timeouts": timeouts,
                   "refused_when_should_answer": refused_wrong,
                   "skipped": skipped}
        graded = correct + refused_ok + wrong
        drift_s = f", {shape_drift} shape drift" if shape_drift else ""
        timeout_s = f", {timeouts} timeout(s)" if timeouts else ""
        print(f"golden: {correct + refused_ok}/{graded} PASS "
              f"({wrong} wrong, {answered_trap} trap(s) confidently answered, "
              f"{skipped} skipped{drift_s}{timeout_s})")
        return summary

    def openapi(self, title=None):
        return self.router.openapi(title)

    def export(self, path: str):
        """Write the probe menu as a bare JSON array.

        The array is the canonical shape: the engine's --tools parser and the
        app's generator both expect one, and a wrapped {"name": ..., "menu":
        [...]} object reads as an EMPTY menu to anything that does not know
        the wrapper. The instance name already lives in the directory name,
        so the wrapper carries no information that is not recoverable.
        """
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(self.menu, fh, indent=2, ensure_ascii=False)


def _tokens(text):
    return set(re.findall(r"[a-z0-9_]+", str(text).lower())) - set(
        "the a an of in on for to and or is are was were what which who how "
        "many show me give list all with their from by at it its do does did "
        "i we you this that those these there have has had more than one not "
        "use between during along per into over under about their".split())


def _score_probe_dict(probe, q_tokens):
    s = 0.0
    for trig in probe.get("triggers", []):
        s += 3.0 * len(q_tokens & _tokens(trig))
    s += 1.0 * len(q_tokens & _tokens(probe["name"].replace("_", " ")))
    s += 0.3 * len(q_tokens & _tokens(probe.get("description", "")))
    return s


def lint_menu(menu: List[Dict], top: int = 8, max_triggers: int = 40):
    """Trigger collision report: HARD (owner not in top-K) vs soft."""
    hard, soft, bloat = [], [], []
    for probe in menu:
        name = probe["name"]
        if len(probe.get("triggers", [])) > max_triggers:
            bloat.append((name, len(probe["triggers"])))
        for trig in probe.get("triggers", []):
            qt = _tokens(trig)
            scored = sorted(((_score_probe_dict(p, qt), p) for p in menu),
                            key=lambda x: -x[0])
            winners = [p["name"] for s, p in scored[:top] if s > 0]
            if winners and winners[0] != name:
                (soft if name in winners else hard).append((name, trig, winners[0]))
    return {"hard": hard, "soft": soft, "bloat": bloat}

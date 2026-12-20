"""Autonomous capability extension — ask → build → verify → answer.

The review-gated loop (``gaps`` → ``extend`` → ``verify``) is the safe path for
a person in the loop. This module is the opt-in autonomous path: when a
question is refused and no probe owns it, the runtime can:

1. turn that refusal into a one-question gap proposal;
2. let the builder write the missing read capability (pi ``build_capability``,
   which verifies banks and restores on failure);
3. reload the instance in place, re-ask the original question, and return its
   answer with an ``auto_extend`` receipt.

It is deliberately policy-bounded:

* read capabilities only by default; a write proposal is blocked unless
  ``allow_write`` is explicitly enabled and still returns a confirmation;
* per-question cooldown, hourly build budget, a per-instance lock;
* a JSONL ledger at ``<instance>/auto_extend.jsonl`` (question hashes only);
* derived-metric trigger proposals are applied as data without a model call.

Enable it with ``neuralosd ask --auto-extend``, ``neuralosd serve
--auto-extend``, ``neuralosd autopilot``, or ``NEURALOSD_AUTO_EXTEND=1``.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from .gaps import (KIND_ARGUMENT, KIND_DATA, KIND_GRAMMAR, KIND_READ,
                   KIND_ROUTING, KIND_TRIGGER, KIND_WRITE, mine)

LEDGER_NAME = "auto_extend.jsonl"
DEFAULT_COOLDOWN = 300.0
DEFAULT_MAX_PER_HOUR = 6

_LOCKS: Dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_LEDGER_CACHE: Dict[str, Any] = {}


@contextlib.contextmanager
def _instance_file_lock(instance_dir: str):
    """Cross-process lock beside the ledger (fcntl POSIX, msvcrt Windows)."""
    path = os.path.join(instance_dir, ".auto_extend.lock")
    try:
        fh = open(path, "a+", encoding="utf-8")
    except OSError:
        yield
        return
    try:
        try:
            import fcntl
        except ImportError:
            try:
                import msvcrt
            except ImportError:
                yield
                return
            try:
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(" ")
                    fh.flush()
                while True:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                        break
                    except OSError:
                        time.sleep(0.05)
                try:
                    yield
                finally:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            finally:
                pass
            return
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        fh.close()


def _lock_for(instance_dir: str) -> threading.RLock:
    key = os.path.realpath(instance_dir)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = threading.RLock()
        return lock


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class AutoExtendConfig:
    enabled: bool = False
    allow_write: bool = False
    model: Optional[str] = None
    provider: Optional[str] = None
    timeout: int = 900
    max_per_hour: int = DEFAULT_MAX_PER_HOUR
    cooldown_seconds: float = DEFAULT_COOLDOWN
    build_fn: Optional[Callable] = None

    @classmethod
    def from_env(cls) -> "AutoExtendConfig":
        return cls(
            enabled=_truthy(os.environ.get("NEURALOSD_AUTO_EXTEND")),
            allow_write=_truthy(os.environ.get("NEURALOSD_AUTO_WRITE")),
            model=os.environ.get("NEURALOSD_AUTO_MODEL") or None,
            provider=os.environ.get("NEURALOSD_AUTO_PROVIDER") or None,
            timeout=int(os.environ.get("NEURALOSD_AUTO_TIMEOUT") or 900),
            max_per_hour=int(os.environ.get("NEURALOSD_AUTO_MAX_PER_HOUR")
                             or DEFAULT_MAX_PER_HOUR),
        )

    @classmethod
    def from_args(cls, a: Any) -> "AutoExtendConfig":
        return cls(
            enabled=bool(getattr(a, "auto_extend", False))
                    or _truthy(os.environ.get("NEURALOSD_AUTO_EXTEND")),
            allow_write=bool(getattr(a, "auto_write", False))
                        or _truthy(os.environ.get("NEURALOSD_AUTO_WRITE")),
            model=getattr(a, "auto_model", None)
                  or os.environ.get("NEURALOSD_AUTO_MODEL") or None,
            provider=getattr(a, "auto_provider", None)
                     or os.environ.get("NEURALOSD_AUTO_PROVIDER") or None,
            timeout=int(getattr(a, "auto_timeout", None) or
                        os.environ.get("NEURALOSD_AUTO_TIMEOUT") or 900),
            max_per_hour=int(getattr(a, "auto_max_per_hour", None) or
                             os.environ.get("NEURALOSD_AUTO_MAX_PER_HOUR")
                             or DEFAULT_MAX_PER_HOUR),
        )


def _qhash(question: str) -> str:
    return hashlib.sha256(question.strip().lower().encode()).hexdigest()


def build_capability(*args, **kwargs):
    """Indirection so tests can replace the expensive pi turn."""
    from .pisources import build_capability as _build
    return _build(*args, **kwargs)


def _meta_entries(inst) -> List[Dict[str, Any]]:
    out = []
    for meta in inst.router.metas:
        out.append({
            "name": meta.name,
            "description": meta.description,
            "triggers": list(meta.triggers or []),
            "args": getattr(meta, "args", {}) or {},
        })
    return out


class AutoExtender:
    """Wrap one :class:`Instance` with on-refusal autonomous extension."""

    def __init__(self, instance, instance_dir: Optional[str] = None,
                 config: Optional[AutoExtendConfig] = None):
        self.instance = instance
        self.instance_dir = os.path.abspath(
            instance_dir or getattr(instance, "state_dir", ".") or ".")
        self.config = config or AutoExtendConfig()
        self.ledger_path = os.path.join(self.instance_dir, LEDGER_NAME)

    # -- public ---------------------------------------------------------

    def ask(self, question: str, **kwargs):
        """Ask; if refused and eligible, auto-extend and ask again.

        A ``ConfirmRequired`` from an original write probe is propagated as
        usual. A build that produces a write probe raises ``ConfirmRequired``
        from the retry (the caller still gets the plan/approval gate).
        """
        before_menu = getattr(getattr(self.instance, "router", None),
                              "menu_version", None)
        try:
            return self.instance.ask(question, **kwargs)
        except _confirm_required() as exc:
            raise exc
        except _no_results() as exc:
            env = dict(getattr(exc, "envelope", None) or {})
        if env.get("results") not in (None, [], {}):
            return env
        if not self.config.enabled:
            return env
        return self._auto_extend(question, env,
                                 initial_menu_version=before_menu, **kwargs)

    def extend_question(self, question: str):
        """Force an extension attempt for one question (used by autopilot).

        Runs the ordinary ask first; only a refusal invokes a build. Returns
        the final envelope (or raises ConfirmRequired for a write probe).
        """
        return self.ask(question, use_cache=False)

    # -- policy ---------------------------------------------------------

    def _eligible(self, env: Dict[str, Any]) -> Optional[str]:
        if not self.config.enabled:
            return "disabled"
        if not isinstance(self.instance, object) or not getattr(
                self.instance, "router", None):
            return "no_instance"
        reason = str(env.get("refusal_reason") or "")
        if reason == "action_intent":
            return None if self.config.allow_write else "blocked_write_policy"
        if reason in ("model_abstained", "no_probe_matches", "low_coverage",
                      "below_floor", "ambiguous", "args_not_extractable",
                      "dropped_filter", "invalid_arguments", "out_of_range"):
            return None
        return f"not_eligible:{reason or 'unknown'}"

    def _ledger_rows(self) -> List[Dict[str, Any]]:
        """Ledger rows, cached by file stat so one ask parses it once.

        Any append changes mtime/size (and the cross-process lock orders
        writers), so the cache can never serve a stale view.
        """
        rows: List[Dict[str, Any]] = []
        try:
            st = os.stat(self.ledger_path)
        except OSError:
            return rows
        sig = (st.st_mtime_ns, st.st_size)
        with _LOCKS_GUARD:
            cached = _LEDGER_CACHE.get(self.ledger_path)
        if cached is not None and cached[0] == sig:
            return cached[1]
        try:
            with open(self.ledger_path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
        except OSError:
            pass
        with _LOCKS_GUARD:
            _LEDGER_CACHE[self.ledger_path] = (sig, rows)
        return rows

    def _recent(self, qhash: str, now: float,
                rows: Optional[List[Dict[str, Any]]] = None
                ) -> Optional[Dict[str, Any]]:
        for row in reversed(rows if rows is not None
                            else self._ledger_rows()):
            if row.get("question_sha256") != qhash:
                continue
            ts = row.get("ts")
            if not isinstance(ts, (int, float)):
                continue
            if now - ts <= float(self.config.cooldown_seconds):
                return row
        return None

    def _budget_ok(self, now: float,
                   rows: Optional[List[Dict[str, Any]]] = None) -> bool:
        if self.config.max_per_hour <= 0:
            return True
        cutoff = now - 3600
        used = 0
        for row in (rows if rows is not None else self._ledger_rows()):
            ts = row.get("ts")
            if isinstance(ts, (int, float)) and ts >= cutoff \
                    and row.get("attempted", True):
                used += 1
        return used < int(self.config.max_per_hour)

    def _record(self, **row) -> None:
        row.setdefault("ts", time.time())
        try:
            with open(self.ledger_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False, default=str)
                         + "\n")
        except OSError:
            pass

    # -- proposal -------------------------------------------------------

    def _propose(self, question: str, env: Dict[str, Any]) -> Optional[Dict]:
        row = {
            "question": question,
            "probe": None,
            "results": None,
            "refusal_reason": env.get("refusal_reason"),
            "scores": env.get("scores") or [],
            "discarded": env.get("discarded") or {},
            "ts": time.time(),
            "menu_version": env.get("menu_version")
                            or getattr(self.instance.router, "menu_version",
                                       None),
            "source": "autopilot",
        }
        report = mine([row], metas=_meta_entries(self.instance),
                      now=time.time())
        proposals = report.get("proposals") or []
        return proposals[0] if proposals else None

    def _brief(self, proposal: Dict[str, Any], question: str) -> str:
        kind = proposal.get("kind")
        owner = proposal.get("probe")
        if kind == KIND_TRIGGER and owner:
            trigger = proposal.get("trigger")
            alts = proposal.get("alternates") or []
            return (
                f"Extend the existing probe @{owner} in this instance so the "
                f"question {question!r} routes to it. Add the trigger "
                f"{trigger!r} (alternates: {alts!r}) to that probe's triggers "
                "without changing answers to existing golden questions. Keep "
                "the probe deterministic and the banks green.")
        title = {
            KIND_READ: "Add a new read-only probe",
            KIND_WRITE: "Add a new write probe with a complete nsp/1 write "
                        "declaration",
            KIND_ARGUMENT: "Fix the probe so it accepts the filter/argument "
                           "the question names",
            KIND_ROUTING: "Fix the trigger/routing so the question reaches "
                          "the right probe",
            KIND_GRAMMAR: "Fix the argument grammar so the question's values "
                          "are accepted",
        }.get(kind, "Add a capability")
        extra = ""
        if kind == KIND_WRITE:
            extra = (" The probe must declare write=true, an undo callable, "
                     "risk_class, amount limits and require_ticket; never "
                     "execute a write on ask.")
        return (
            f"{title} for the instance. The refused question is: {question!r}. "
            f"Similar phrasings: {(proposal.get('questions') or [])[:4]!r}. "
            f"Shared terms: {proposal.get('common_terms') or []!r}. Keep the "
            "probe deterministic, return a small digest and give it clear "
            f"triggers.{extra}")

    # -- apply/build ----------------------------------------------------

    def _apply_derived_trigger(self, proposal: Dict[str, Any]) -> bool:
        from .derived import load as load_derived, save as save_derived
        owner = proposal.get("probe")
        trigger = proposal.get("trigger")
        if not owner or not trigger:
            return False
        path = os.path.join(self.instance_dir, "derived.json")
        metrics = load_derived(path)
        hit = None
        for metric in metrics:
            if metric.name == owner:
                hit = metric
                break
        if hit is None:
            return False
        if trigger not in (hit.triggers or []):
            hit.triggers = list(hit.triggers or []) + [trigger]
            save_derived(path, metrics)
        return True

    def _is_derived(self, name: Optional[str]) -> bool:
        if not name:
            return False
        try:
            from .derived import load as load_derived
            return any(m.name == name for m in load_derived(
                os.path.join(self.instance_dir, "derived.json")))
        except Exception:                           # noqa: BLE001
            return False

    def _reload_in_place(self):
        """Load the instance again and swap probes/router on the same object.

        Callers (serve, MCP, CLI) hold the original Instance; mutating it in
        place means the newly built probe is visible without restart.
        """
        from ._cmd._common import load_instance
        old = self.instance
        old_router = getattr(old, "router", None)
        new = load_instance(
            self.instance_dir,
            with_model=getattr(old_router, "model_fallback", None) is not None,
            model_provider=getattr(old, "_model_provider", None),
            plugin_dirs=getattr(old, "_plugin_dirs", None))
        try:
            from .plugins.loader import close_bundle
            close_bundle(getattr(old, "plugins", None))
        except Exception:                           # noqa: BLE001
            pass
        new_router = new.router
        if old_router is not None:
            for attr in ("confirm_store", "model_fallback",
                         "strict_discards", "pii_mask", "ttl",
                         "audit_file", "audit_source", "audit_sinks",
                         "policy_hooks", "plugin_provenance", "max_rows",
                         "max_result_bytes", "min_question_coverage",
                         "floor", "margin"):
                if hasattr(old_router, attr):
                    setattr(new_router, attr, getattr(old_router, attr))
        old.probes = new.probes
        old.router = new_router
        for attr in ("plugins", "plugin_provenance", "_plugin_dirs",
                     "_model_provider"):
            if hasattr(new, attr):
                setattr(old, attr, getattr(new, attr))
        try:
            if getattr(old, "state_dir", None) is None:
                old.state_dir = new.state_dir
        except Exception:                           # noqa: BLE001
            pass

    def _build(self, brief: str) -> Dict[str, Any]:
        fn = self.config.build_fn or build_capability
        kwargs = {
            "instance_dir": self.instance_dir,
            "timeout": int(self.config.timeout),
        }
        if self.config.model:
            kwargs["model"] = self.config.model
        if self.config.provider:
            kwargs["provider"] = self.config.provider
        return fn(brief, **kwargs)

    def _auto_extend(self, question: str, env: Dict[str, Any],
                     initial_menu_version: Optional[str] = None,
                     **kwargs) -> Dict[str, Any]:
        from .hitl import ConfirmRequired
        from .router import NoResults

        started = time.time()
        eligible = self._eligible(env)
        if eligible:
            out = dict(env)
            out["auto_extend"] = {"performed": False, "reason": eligible}
            return out

        lock = _lock_for(self.instance_dir)
        with lock, _instance_file_lock(self.instance_dir):
            # Another thread/extender may have reloaded the menu while we
            # waited for the lock. Only pay for a re-ask when the menu
            # actually changed; an unchanged menu still refuses.
            current_version = getattr(
                getattr(self.instance, "router", None), "menu_version", None)
            if initial_menu_version is None or current_version is None \
                    or current_version != initial_menu_version:
                try:
                    retry = self.instance.ask(question, use_cache=False)
                    if retry.get("results") not in (None, [], {}):
                        retry = dict(retry)
                        retry["auto_extend"] = {
                            "performed": False,
                            "reason": "answered_in_flight",
                            "latency_ms": int((time.time() - started) * 1000)}
                        return retry
                except ConfirmRequired:
                    raise
                except NoResults:
                    pass

            qhash = _qhash(question)
            now = time.time()
            rows = self._ledger_rows()
            prior = self._recent(qhash, now, rows)
            if prior is not None:
                out = dict(env)
                out["auto_extend"] = {
                    "performed": False, "reason": "cooldown",
                    "previous_status": prior.get("status"),
                    "previous_probe": prior.get("built_probe"),
                }
                return out
            if not self._budget_ok(now, rows):
                out = dict(env)
                out["auto_extend"] = {"performed": False,
                                      "reason": "budget_exhausted",
                                      "max_per_hour":
                                          self.config.max_per_hour}
                return out

            proposal = self._propose(question, env)
            if proposal is None:
                out = dict(env)
                out["auto_extend"] = {"performed": False,
                                      "reason": "no_proposal"}
                return out
            kind = proposal.get("kind")
            if kind == KIND_WRITE and not self.config.allow_write:
                out = dict(env)
                out["auto_extend"] = {
                    "performed": False, "reason": "blocked_write_policy",
                    "proposal_id": proposal.get("id"), "kind": kind}
                self._record(question_sha256=qhash, attempted=False,
                             status="blocked_write_policy",
                             proposal_id=proposal.get("id"), kind=kind)
                return out
            if kind not in (KIND_READ, KIND_WRITE, KIND_TRIGGER,
                            KIND_ARGUMENT, KIND_ROUTING, KIND_GRAMMAR):
                out = dict(env)
                out["auto_extend"] = {
                    "performed": False,
                    "reason": f"not_buildable:{kind}",
                    "proposal_id": proposal.get("id")}
                return out

            info: Dict[str, Any] = {
                "performed": True, "proposal_id": proposal.get("id"),
                "kind": kind, "owner": proposal.get("probe"),
                "trigger": proposal.get("trigger"), "attempted": True,
            }
            built = False
            before_names = {m.name for m in self.instance.router.metas}
            try:
                if kind == KIND_TRIGGER \
                        and self._is_derived(proposal.get("probe")):
                    built = self._apply_derived_trigger(proposal)
                    info["method"] = "derived_metric"
                else:
                    brief = self._brief(proposal, question)
                    report = self._build(brief)
                    built = bool(isinstance(report, dict)
                                 and report.get("ok"))
                    if not built:
                        info["error"] = (
                            report.get("error") if isinstance(report, dict)
                            else str(report))
                        info["restored"] = (
                            report.get("restored") if isinstance(report, dict)
                            else None)
                    else:
                        info["method"] = "pi"
                if built:
                    self._reload_in_place()
                    info["menu_version"] = getattr(
                        self.instance.router, "menu_version", None)
                    # record built probe name when pi added one
                    added = [m.name for m in self.instance.router.metas
                             if m.name not in before_names]
                    if added:
                        info["built_probe"] = added[0]
            except (Exception, SystemExit) as exc:  # noqa: BLE001
                built = False
                info["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"

            if not built:
                info["status"] = "build_failed"
                info["latency_ms"] = int((time.time() - started) * 1000)
                self._record(question_sha256=qhash, attempted=True,
                             status="build_failed",
                             proposal_id=proposal.get("id"), kind=kind,
                             error=info.get("error"))
                out = dict(env)
                out["auto_extend"] = info
                return out

            # Re-ask the original question against the reloaded menu.
            try:
                retry = self.instance.ask(question, use_cache=False)
            except ConfirmRequired as exc:
                info["status"] = "pending_confirmation"
                info["latency_ms"] = int((time.time() - started) * 1000)
                self._record(question_sha256=qhash, attempted=True,
                             status="pending_confirmation",
                             proposal_id=proposal.get("id"), kind=kind)
                try:
                    setattr(exc, "auto_extend", info)
                except Exception:                   # noqa: BLE001
                    pass
                raise
            except NoResults as exc:
                retry = dict(getattr(exc, "envelope", None) or {})
            if retry.get("results") not in (None, [], {}):
                info["status"] = "answered"
                info["latency_ms"] = int((time.time() - started) * 1000)
                info["probe"] = retry.get("probe")
                self._record(question_sha256=qhash, attempted=True,
                             status="answered",
                             proposal_id=proposal.get("id"), kind=kind,
                             built_probe=retry.get("probe"))
                retry = dict(retry)
                retry["auto_extend"] = info
                return retry
            info["status"] = "not_closed"
            info["latency_ms"] = int((time.time() - started) * 1000)
            self._record(question_sha256=qhash, attempted=True,
                         status="not_closed", proposal_id=proposal.get("id"),
                         kind=kind)
            out = dict(retry or env)
            out["auto_extend"] = info
            return out

    # -- threshold boundary names imported lazily -----------------------


def _confirm_required():
    from .hitl import ConfirmRequired
    return ConfirmRequired


def _no_results():
    from .router import NoResults
    return NoResults

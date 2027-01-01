"""Ordered, inspectable plugin middleware/pipeline (plugin API v2).

Plugins can observe, transform or veto at declared stages. The core still owns
the gate: a veto can only ADD a refusal; a transform can never turn a refusal
into an answer and every effect is recorded in `plugin_effects`.
"""
import logging
from typing import Any, Dict, List, Optional

LOG = logging.getLogger("neuralosd.plugins.middleware")

STAGES = (
    "authenticate", "resolve_tenant", "retrieve", "route", "validate_args",
    "policy", "execute", "transform_result", "verify", "cache", "audit",
    "respond",
)


class PluginTransformError(RuntimeError):
    """A result transformer failed; the answer must fail CLOSED."""

    def __init__(self, owner: str, name: str, detail: str = ""):
        self.owner = owner
        self.name = name
        self.detail = detail
        super().__init__(f"{owner}/{name}: transformer failed: {detail}")


def _call(obj, method: str, *args, **kwargs):
    fn = getattr(obj, method, None) if not callable(obj) else None
    if fn is None and callable(obj):
        fn = obj
    if fn is None:
        return None
    try:
        return fn(*args, **kwargs)
    except TypeError:
        # tolerate simpler plugin callables that accept fewer arguments
        try:
            return fn(*args[:1])
        except Exception:
            raise


class Pipeline:
    """Per-request middleware execution with recorded effects."""

    def __init__(self, registry, context: Optional[Dict[str, Any]] = None):
        self.registry = registry
        self.context = dict(context or {})
        self.effects: List[Dict[str, Any]] = []

    def _stage(self, stage: str, mode: Optional[str] = None):
        rows = []
        if self.registry is None:
            return rows
        for owner, mw in self.registry.middlewares(stage):
            if mode is not None and mw.get("mode") != mode:
                continue
            rows.append((owner, mw))
        return rows

    def observe(self, stage: str, payload: Optional[Dict[str, Any]] = None):
        if self.registry is None:
            return
        ctx = {**self.context, **(payload or {})}
        for owner, mw in self.registry.middlewares(stage):
            if mw.get("mode") not in ("observe", "veto", "transform"):
                continue
            try:
                fn = mw["fn"]
                if hasattr(fn, "run"):
                    try:
                        res = fn.run(stage, ctx)
                    except TypeError:
                        res = fn.run(ctx)
                elif callable(fn):
                    try:
                        res = fn(ctx)
                    except TypeError:
                        res = fn(stage, ctx)
                else:
                    res = None
                if isinstance(res, dict) and res:
                    self.effects.append({
                        "plugin": owner, "stage": stage,
                        "name": mw.get("name"), "action": "observe",
                        "detail": str(res)[:120]})
            except Exception:                              # noqa: BLE001
                LOG.debug("middleware observe failed: %s/%s", owner, stage,
                          exc_info=True)

    def veto(self, stage: str, payload: Optional[Dict[str, Any]] = None):
        """Return the first veto reason from mode=veto middleware, or None."""
        if self.registry is None:
            return None
        ctx = {**self.context, **(payload or {})}
        for owner, mw in self._stage(stage, mode="veto"):
            try:
                fn = mw["fn"]
                if hasattr(fn, "run"):
                    reason = fn.run(ctx)
                elif callable(fn):
                    reason = fn(ctx)
                else:
                    reason = None
                if isinstance(reason, dict):
                    if reason.get("reason") and not reason.get("allow", True):
                        reason = reason.get("reason")
                    elif reason.get("allow") is True:
                        reason = None
                    else:
                        reason = reason.get("reason")
                if reason:
                    self.effects.append({
                        "plugin": owner, "stage": stage,
                        "name": mw.get("name"), "action": "veto",
                        "detail": str(reason)[:120]})
                    return str(reason)
            except Exception as exc:                       # noqa: BLE001
                LOG.warning("middleware veto failed: %s/%s", owner, stage,
                            exc_info=True)
                reason = f"plugin_error:{stage}"
                self.effects.append({
                    "plugin": owner, "stage": stage,
                    "name": mw.get("name"), "action": "veto",
                    "detail": f"fail-closed: {type(exc).__name__}"})
                return reason
        return None

    def transform(self, stage: str, value: Any,
                  payload: Optional[Dict[str, Any]] = None):
        """Apply mode=transform middleware in priority order."""
        if self.registry is None:
            return value, []
        ctx = {**self.context, **(payload or {})}
        changed: List[Dict[str, Any]] = []
        if stage == "transform_result":
            for owner, name, obj in self.registry.transformers():
                before = value
                try:
                    if hasattr(obj, "transform"):
                        new = obj.transform(value, ctx)
                    elif callable(obj):
                        try:
                            new = obj(value, ctx)
                        except TypeError:
                            new = obj(value)
                    else:
                        new = None
                    if new is not None and isinstance(new, type(value)):
                        value = new
                except Exception as exc:                   # noqa: BLE001
                    LOG.warning("transformer failed: %s/%s", owner, name,
                                exc_info=True)
                    self.effects.append({
                        "plugin": owner, "stage": stage,
                        "name": name, "action": "veto",
                        "detail": f"fail-closed: {type(exc).__name__}"})
                    raise PluginTransformError(
                        owner, str(name), type(exc).__name__) from exc
                if value != before:
                    effect = {"plugin": owner, "stage": stage,
                              "name": name, "action": "transform"}
                    changed.append(effect)
                    self.effects.append(effect)
        for owner, mw in self._stage(stage, mode="transform"):
            before = value
            try:
                fn = mw["fn"]
                if hasattr(fn, "run"):
                    new = fn.run(value, ctx)
                elif hasattr(fn, "transform"):
                    new = fn.transform(value, ctx)
                elif callable(fn):
                    try:
                        new = fn(value, ctx)
                    except TypeError:
                        new = fn(value)
                else:
                    new = None
                if new is not None and isinstance(new, type(value)):
                    value = new
            except Exception as exc:                       # noqa: BLE001
                LOG.warning("middleware transform failed: %s/%s", owner,
                            stage, exc_info=True)
                self.effects.append({
                    "plugin": owner, "stage": stage,
                    "name": mw.get("name"), "action": "veto",
                    "detail": f"fail-closed: {type(exc).__name__}"})
                raise PluginTransformError(
                    owner, str(mw.get("name")),
                    type(exc).__name__) from exc
            if value != before:
                effect = {"plugin": owner, "stage": stage,
                          "name": mw.get("name"), "action": "transform"}
                changed.append(effect)
                self.effects.append(effect)
        return value, changed

    def run_validators(self, question: str, probe: str, args: dict):
        """Run validator plugins; return first refusal reason or None."""
        if self.registry is None:
            return None
        for owner, name, fn in self.registry.validators():
            try:
                if hasattr(fn, "validate"):
                    reason = fn.validate(question, probe, dict(args),
                                         self.context)
                elif callable(fn):
                    try:
                        reason = fn(question, probe, dict(args), self.context)
                    except TypeError:
                        reason = fn(question, probe, dict(args))
                else:
                    reason = None
                if isinstance(reason, dict):
                    if reason.get("allow") is False or reason.get("reason"):
                        reason = reason.get("reason") or "validator_blocked"
                    else:
                        reason = None
                if reason:
                    self.effects.append({
                        "plugin": owner, "stage": "validate_args",
                        "name": name, "action": "veto",
                        "detail": str(reason)[:120]})
                    return str(reason)
            except Exception as exc:                       # noqa: BLE001
                LOG.warning("validator failed: %s/%s", owner, name,
                            exc_info=True)
                reason = "plugin_validator_error"
                self.effects.append({
                    "plugin": owner, "stage": "validate_args",
                    "name": name, "action": "veto",
                    "detail": f"fail-closed: {type(exc).__name__}"})
                return reason
        return None

    def run_policy_engines(self, request: Dict[str, Any]):
        """Run policy engines; return first denial reason or None."""
        if self.registry is None:
            return None
        for owner, name, obj in self.registry.policy_engines():
            try:
                if hasattr(obj, "evaluate"):
                    decision = obj.evaluate(dict(request))
                elif callable(obj):
                    decision = obj(dict(request))
                else:
                    decision = None
                reason = None
                if isinstance(decision, dict):
                    if decision.get("allow") is False or decision.get("deny"):
                        reason = (decision.get("reason")
                                  or decision.get("rule")
                                  or "policy_denied")
                elif isinstance(decision, str) and decision:
                    reason = decision
                elif decision is False:
                    reason = "policy_denied"
                if reason:
                    self.effects.append({
                        "plugin": owner, "stage": "policy",
                        "name": name, "action": "veto",
                        "detail": str(reason)[:120]})
                    return str(reason)
            except Exception as exc:                       # noqa: BLE001
                LOG.warning("policy engine failed: %s/%s", owner, name,
                            exc_info=True)
                reason = "policy_engine_error"
                self.effects.append({
                    "plugin": owner, "stage": "policy",
                    "name": name, "action": "veto",
                    "detail": f"fail-closed: {type(exc).__name__}"})
                return reason
        return None

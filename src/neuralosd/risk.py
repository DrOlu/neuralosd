"""Write risk policy (3.11.17) — amount ceilings, preflight, plan diff.

A write probe declares its risk in code, never in a prompt:

    @probe(..., write=True, risk_class="payment",
           amount_arg="amount", max_amount="400000",
           daily_amount="2000000", preflight=check_fn)

`check_fn(args)` is READ-ONLY: it opens a period, looks for an existing
document, checks the vendor's bank details. It returns:

    {"ok": True, "checks": [...], "before": {...}, "after": {...}}
    {"ok": False, "reason": "period 2026-11 is closed"}

A failed check is a refusal, not a retry. The plan records the risk class,
the amount, the checks and a MASKED before/after; the daily amount is summed
from APPLIED rows, so a replay cannot move money twice.

Nothing here does arithmetic in the model: amounts are Decimals, and the
comparison is code.
"""
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

MASKED = "***masked***"


class RiskRefused(Exception):
    """A write refused by the risk policy or its preflight."""

    def __init__(self, message: str, reason: str = "write_risk"):
        self.reason = reason
        super().__init__(message)


def money(value: Any) -> Optional[Decimal]:
    """A Decimal amount, or None. Never float arithmetic on money."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def amount_of(meta, args: Dict[str, Any]) -> Optional[Decimal]:
    name = getattr(meta, "amount_arg", None)
    return money(args.get(name)) if name else None


def _clean(meta, value: Any) -> Any:
    """Before/after values are evidence, not a payload: mask by shape."""
    if value is None:
        return None
    try:
        from .router import _mask_storage_value
        return _mask_storage_value(value)
    except Exception:
        return value


def diff(before: Optional[Dict[str, Any]],
          after: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Field-level before/after, masked. Missing sides make no claim."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return []
    out = []
    for key in sorted(set(before) | set(after)):
        old, new = before.get(key), after.get(key)
        if old == new:
            continue
        out.append({"field": key, "before": _clean(None, old),
                    "after": _clean(None, new)})
    return out


def preflight(meta, args: Dict[str, Any]) -> Dict[str, Any]:
    fn = getattr(meta, "preflight", None)
    if fn is None:
        return {"checks": [], "before": None, "after": None}
    try:
        out = fn(dict(args))
    except RiskRefused:
        raise
    except Exception as exc:  # noqa: BLE001 — a broken check is a refusal
        raise RiskRefused(
            f"preflight failed: {type(exc).__name__}: {str(exc)[:160]}",
            "preflight_failed")
    if not isinstance(out, dict):
        out = {"ok": bool(out)}
    if out.get("ok") is False:
        raise RiskRefused(out.get("reason") or "preflight refused",
                           "preflight_failed")
    return {"checks": out.get("checks") or [],
            "before": out.get("before"),
            "after": out.get("after")}


def assert_within(meta, amount: Optional[Decimal],
                  daily_used: Optional[Decimal]) -> None:
    """The per-action and per-day ceilings, in code."""
    ceiling = money(getattr(meta, "max_amount", None))
    daily = money(getattr(meta, "daily_amount", None))
    if amount is None:
        return
    if ceiling is not None and amount > ceiling:
        raise RiskRefused(
            f"amount {amount} exceeds the per-action ceiling {ceiling}",
            "write_amount")
    if daily is not None and daily_used is not None \
            and daily_used + amount > daily:
        raise RiskRefused(
            f"daily amount {daily_used + amount} would exceed the "
            f"daily ceiling {daily}", "write_amount")


def requires_ticket(meta) -> bool:
    return bool(getattr(meta, "require_ticket", False))

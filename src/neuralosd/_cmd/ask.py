"""`neuralosd ask` — route one question through the instance."""
import json
import sys


def _pending(exc):
    env = {"mode": "pending_confirmation", "confirm_token": exc.token,
           "probe": exc.probe_name, "reason": exc.reason,
           "expires_in": 300,
           "note": "confirm this token over `neuralosd serve` "
                   "(POST /v1/confirm/<token>) or the MCP confirm tool"}
    if getattr(exc, "plan_id", ""):
        env["plan_id"] = exc.plan_id
    return env


def _extender(inst, a):
    """Return an AutoExtender when --auto-extend / the env opt-in is on."""
    from ..autopilot import AutoExtendConfig, AutoExtender
    cfg = AutoExtendConfig.from_args(a)
    if not cfg.enabled:
        return None
    return AutoExtender(inst, a.instance_dir, cfg)


def _ask_kwargs(a):
    kw = {}
    if getattr(a, "refresh", False):
        kw["use_cache"] = False
    if getattr(a, "refuse_stale", False):
        kw["refuse_stale"] = True
    return kw


def _batch(a):
    import json

    from ._common import load_instance
    from ..hitl import ConfirmRequired
    from ..router import NoResults

    inst = load_instance(a.instance_dir)
    ext = _extender(inst, a)
    try:
        fh = open(a.batch, encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"error: cannot read batch: {exc}")
    with fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                print(json.dumps({"error": "invalid json line"}))
                continue
            q = item.get("question") if isinstance(item, dict) else str(item)
            if not isinstance(q, str) or not q.strip():
                print(json.dumps({"error": "line has no question"}))
                continue
            try:
                _ako = _ask_kwargs(a)
                env = ext.ask(q, **_ako) if ext is not None else inst.ask(q, **_ako)
            except ConfirmRequired as exc:
                env = _pending(exc)
            except NoResults as exc:
                env = getattr(exc, "envelope", None) or {
                    "question": q, "probe": None, "results": None}
                env.setdefault("note", "no probe matched")
            print(json.dumps(env, ensure_ascii=False, default=str))
    return 0


def run(a):
    from ._common import load_instance
    from ..hitl import ConfirmRequired
    from ..router import NoResults

    if getattr(a, "batch", None):
        return _batch(a)

    # v2.4.0 time travel: --as-of answers from a pinned snapshot
    if getattr(a, "as_of", None):
        from ..loop import ask_as_of
        env = ask_as_of(a.instance_dir, " ".join(a.question or []),
                        label=a.as_of)
        print(json.dumps(env, indent=2, ensure_ascii=False, default=str))
        return 0 if env.get("results") not in (None, [], {}) else 2

    inst = load_instance(
        a.instance_dir, with_model=getattr(a, "model", False),
        role=getattr(a, "role", None),
        model_provider=getattr(a, "model_provider", None),
        plugin_dirs=getattr(a, "plugin_dir", None))
    if getattr(a, "strict", False):
        # Refuse an answer that would have dropped a filter the user named,
        # rather than returning it with a `discarded` ledger.
        inst.router.strict_discards = True
    question = " ".join(a.question)
    # Dry run: the decision half of ask() with the execution half removed.
    # Nothing runs, nothing is cached, nothing is audited.
    if getattr(a, "explain", False):
        print(json.dumps(inst.router.dry_run(question), indent=2,
                         ensure_ascii=False, default=str))
        return 0
    ext = _extender(inst, a)
    if getattr(a, "refuse_stale", False):
        inst.router.refuse_stale = True
    try:
        _ako = _ask_kwargs(a)
        env = ext.ask(question, **_ako) if ext is not None else inst.ask(question, **_ako)
    except ConfirmRequired as e:
        # A write (or confirm=True) probe does not execute here: the CLI
        # has no token store to complete, so it prints the pending
        # envelope for a `serve`/MCP client to approve. A shell that
        # silently applied it would be the write path this release removes.
        env = _pending(e)
    except NoResults as e:
        env = getattr(e, "envelope", None) or {"question": question,
                                               "probe": None, "results": None}
        env.setdefault("note", "no probe matched")
    opts = {}
    for key in ("detail", "fields", "limit", "cursor"):
        val = getattr(a, key, None)
        if val is not None:
            opts[key] = val
    if getattr(a, "explain_cost", False):
        opts["explain_cost"] = True
    if opts:
        from ..agentloop import LoopError, apply_response_options
        original = env
        try:
            env = apply_response_options(dict(env), env, opts)
        except LoopError as exc:
            raise SystemExit(f"error: {exc.code}: {exc}")
        if env.get("mode") == "pending_confirmation" and not env.get("ok"):
            env = original
    print(json.dumps(env, indent=2, ensure_ascii=False, default=str))
    # A pending confirmation is not a refusal: the plan was minted and the
    # caller must approve it over serve/MCP. Exit 2 stays for refusals, so a
    # script can still tell "not answered" from "refused".
    if env.get("mode") == "pending_confirmation":
        return 0
    # Exit 2 on a refusal so scripts and CI can tell an answer from a refusal.
    # Printing a JSON envelope and exiting 0 made a refusal look like success.
    if env.get("results") is None:
        raise SystemExit(2)
"""Reason-aware gap mining (gap-report/1).

The ask ledger answers one operational question: *where is the menu failing
real users?* This module turns ledger rows into reviewable proposals, with
three deliberate rules:

* **Classify before proposing.** An `action_intent` refusal is a write-policy
  decision, not a missing read probe. `invalid_arguments` is a grammar bug,
  not a capability gap. `no_results` is usually the data, not the menu.
* **Rank by current pain.** Clusters are weighted by reason and recency, not
  raw lifetime count, so a pattern that began yesterday outranks one from
  last quarter.
* **Keep evidence.** Every report carries the audit hash, menu version,
  window and stable proposal IDs. Questions are only as raw as the caller
  asks: `redact="mask"` or `"hash"` removes them from shareable output.

The module is import-safe and offline: the optional `embed` callable is used
only when a caller supplies one (the CLI's `--embed` loads the on-device
engine); the default semantic signal is a deterministic character-trigram
cosine over the same index the router uses.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .retrieval import _grams
from .router import tokens

GAP_REPORT_FORMAT = "gap-report/1"

# Proposal kinds. The first group can be built; the rest are edits or
# decisions that must not be turned into probe code by a machine.
KIND_READ = "add_read_probe"
KIND_WRITE = "add_write_probe"
KIND_TRIGGER = "add_trigger"
KIND_ARGUMENT = "add_argument"
KIND_ROUTING = "fix_routing"
KIND_GRAMMAR = "fix_grammar"
KIND_DATA = "data_issue"

KINDS = (KIND_READ, KIND_WRITE, KIND_TRIGGER, KIND_ARGUMENT,
         KIND_ROUTING, KIND_GRAMMAR, KIND_DATA)

REASON_KIND = {
    "no_probe_matches": KIND_READ,
    "low_coverage": KIND_READ,
    "model_abstained": KIND_READ,
    "unmatched": KIND_READ,
    "action_intent": KIND_WRITE,
    "dropped_filter": KIND_ARGUMENT,
    "args_not_extractable": KIND_ARGUMENT,
    "below_floor": KIND_ROUTING,
    "ambiguous": KIND_ROUTING,
    "gated": KIND_ROUTING,
    "invalid_arguments": KIND_GRAMMAR,
    "out_of_range": KIND_GRAMMAR,
    "no_results": KIND_DATA,
}

# How much one refusal of this kind costs. A missing capability is worth more
# than an empty result; an action request is a policy decision, not noise.
REASON_WEIGHT = {
    "no_probe_matches": 2.0,
    "low_coverage": 2.0,
    "model_abstained": 1.5,
    "unmatched": 1.5,
    "action_intent": 2.0,
    "dropped_filter": 1.5,
    "args_not_extractable": 1.2,
    "below_floor": 1.0,
    "ambiguous": 1.0,
    "gated": 1.0,
    "invalid_arguments": 0.8,
    "out_of_range": 0.8,
    "no_results": 0.2,
}

_ACTION_REASONS = {"action_intent"}


# ── time and audit loading ────────────────────────────────────────────────

_REL_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhdw])$", re.I)


def parse_time(value: Any, now: Optional[float] = None) -> Optional[float]:
    """Epoch seconds, ISO-8601, or a relative window (`24h`, `30d`, `2w`)."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    rel = _REL_RE.match(text)
    if rel:
        now = time.time() if now is None else now
        amount, unit = float(rel.group(1)), rel.group(2).lower()
        seconds = {"s": 1, "m": 60, "h": 3600, "d": 86400,
                   "w": 604800}[unit]
        return now - amount * seconds
    try:
        return float(text)
    except ValueError:
        pass
    try:
        iso = text.replace("Z", "+00:00")
        return datetime.fromisoformat(iso).timestamp()
    except ValueError:
        raise ValueError(
            f"cannot parse time {value!r}: use epoch seconds, ISO-8601, or "
            "a relative window such as 24h, 7d, 2w")


def row_ts(row: Dict[str, Any]) -> Optional[float]:
    for key in ("ts", "timestamp", "time"):
        value = row.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def load_audit(path: str, since: Optional[float] = None,
               until: Optional[float] = None,
               max_rows: int = 250000) -> Tuple[List[Dict[str, Any]], str]:
    """Load the NEWEST `max_rows` parseable rows, with an optional window.

    Returns ``(rows, sha256_of_file)``. The hash is evidence for the proposal
    header; it is computed streaming, so a large ledger does not double memory.
    A row without a timestamp is included (an honest "unknown", not silently
    dropped) unless an explicit window was requested.
    """
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    digest = hashlib.sha256()
    tail: deque = deque(maxlen=max(1, int(max_rows or 1)))
    with open(path, "rb") as raw:
        for chunk in iter(lambda: raw.read(1024 * 1024), b""):
            digest.update(chunk)
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            ts = row_ts(row)
            if since is not None and ts is not None and ts < since:
                continue
            if until is not None and ts is not None and ts > until:
                continue
            if (since is not None or until is not None) and ts is None:
                continue
            tail.append(row)
    return list(tail), digest.hexdigest()


# ── row normalisation and classification ─────────────────────────────────

def _score_list(row: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Scores in the router's list shape or an older dict shape."""
    scores = row.get("scores")
    out: List[Dict[str, Any]] = []
    if isinstance(scores, dict):
        items = scores.items()
        for name, value in items:
            try:
                out.append({"probe": str(name), "score": float(value)})
            except (TypeError, ValueError):
                continue
    elif isinstance(scores, list):
        for item in scores:
            if isinstance(item, dict) and item.get("probe"):
                try:
                    out.append({"probe": str(item["probe"]),
                                "score": float(item.get("score") or 0.0)})
                except (TypeError, ValueError):
                    continue
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                try:
                    out.append({"probe": str(item[0]),
                                "score": float(item[1])})
                except (TypeError, ValueError):
                    continue
    return out


def _candidate_names(row: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    for key in ("candidates_retrieved", "retrieved", "candidates"):
        value = row.get(key)
        if isinstance(value, str):
            value = [x.strip() for x in value.strip("[]").split(",")
                     if x.strip()]
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    name = item.get("probe") or item.get("name")
                else:
                    name = item
                if name:
                    out.append(str(name))
    return out


def is_gap_row(row: Dict[str, Any], known: Optional[set] = None) -> bool:
    """Is this audit row evidence of a gap, or an ordinary answer?

    A successful answer with no discarded terms is not a gap. A refusal
    (`results` is None and a reason/error is present), a partial answer
    (`discarded` names or filters), and the legacy gated/unmatched markers
    are. An answered question whose probe is absent from the current menu is
    also a gap: the menu changed under a previously working capability.
    """
    if row.get("refusal_reason") or row.get("error"):
        return row.get("results") in (None, [], {})
    discarded = row.get("discarded") or {}
    if isinstance(discarded, dict) and (discarded.get("terms")
                                        or discarded.get("filters")):
        return True
    if row.get("gated") or row.get("fuzzy") or row.get("no_results"):
        return True
    probe = row.get("probe") or row.get("picked") or row.get("tool")
    return bool(known) and probe is not None and probe not in known


def normalise_row(row: Dict[str, Any], now: Optional[float] = None) -> Dict:
    question = row.get("question") or row.get("q") or row.get("normalized")
    question = str(question or "").strip()
    reason = row.get("refusal_reason")
    if isinstance(reason, list):
        reason = reason[0] if reason else None
    if not reason and row.get("discarded"):
        discarded = row.get("discarded") or {}
        reason = ("partial_filters" if discarded.get("filters")
                  else "partial_terms")
    if not reason:
        if row.get("gated") or row.get("fuzzy"):
            reason = "gated"
        elif row.get("no_results"):
            reason = "no_results"
    ts = row_ts(row)
    return {
        "question": question,
        "normalized": str(row.get("normalized") or "").strip(),
        "probe": row.get("probe") or row.get("picked") or row.get("tool"),
        "reason": reason or ("no_probe_matches"
                             if row.get("probe") in (None, "")
                             else "gated"),
        "scores": _score_list(row),
        "candidates": _candidate_names(row),
        "discarded": row.get("discarded") or {},
        "confidence": row.get("confidence"),
        "ts": ts,
        "source": row.get("source"),
        "menu_version": row.get("menu_version"),
        "raw": row,
    }


def classify(record: Dict[str, Any]) -> str:
    """The proposal kind a gap belongs to. Never infer from words alone."""
    reason = str(record.get("reason") or "")
    if reason in REASON_KIND:
        return REASON_KIND[reason]
    if reason in ("partial_filters", "partial_terms"):
        return KIND_ARGUMENT if record.get("discarded", {}).get("filters") \
            else KIND_ROUTING
    if reason.startswith("partial"):
        return KIND_ROUTING
    return KIND_READ if not record.get("probe") else KIND_ROUTING


def dedupe_key(record: Dict[str, Any]) -> str:
    text = record.get("normalized") or record.get("question") or ""
    text = re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()
    return re.sub(r"\s+", " ", text)


# ── similarity and clustering ────────────────────────────────────────────

def _cosine(a: Dict[str, float], b: Dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(value * b.get(key, 0.0) for key, value in a.items())
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    return dot / (na * nb) if na and nb else 0.0


def _gram_vector(text: str) -> Dict[str, float]:
    grams = _grams(text)
    return {k: float(v) for k, v in grams.items()}


def _embed_vector(embed: Optional[Callable], text: str):
    if embed is None:
        return None
    try:
        vector = embed(text)
        return [float(x) for x in vector]
    except Exception:
        return None


def _embed_cosine(a, b) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _similarity(record: Dict[str, Any], cluster: Dict[str, Any],
                threshold: float, semantic: bool, trigram_weight: float,
                embed_weight: float) -> float:
    qt = record["_tokens"]
    jac = (len(qt & cluster["tokens"]) / len(qt | cluster["tokens"])
           if qt and cluster["tokens"] else 0.0)
    if not semantic:
        return jac
    tri = _cosine(record["_grams"], cluster["grams"])
    emb = (_embed_cosine(record.get("_embedding"),
                         cluster.get("embedding"))
           if embed_weight and record.get("_embedding") else 0.0)
    if emb:
        return ((1.0 - trigram_weight - embed_weight) * jac
                + trigram_weight * tri + embed_weight * emb)
    return (1.0 - trigram_weight) * jac + trigram_weight * tri


def cluster_records(records: Sequence[Dict[str, Any]], threshold: float = 0.5,
                    semantic: bool = True, trigram_weight: float = 0.35,
                    embed: Optional[Callable] = None,
                    embed_weight: float = 0.25,
                    now: Optional[float] = None) -> List[Dict[str, Any]]:
    """Greedy single-link clustering with a hybrid lexical signal.

    The default is deterministic: domain-token Jaccard plus a character-
    trigram cosine over the router's own vocabulary. If an `embed` callable
    is supplied, its cosine is a third opinion; without it the weights are
    redistributed rather than silently penalising every record.
    """
    now = time.time() if now is None else now
    prepared = []
    for record in records:
        question = record.get("question") or ""
        rec = dict(record)
        rec["_tokens"] = tokens(question)
        rec["_grams"] = _gram_vector(question)
        rec["_embedding"] = (_embed_vector(embed, question)
                             if embed is not None else None)
        prepared.append(rec)

    clusters: List[Dict[str, Any]] = []
    for rec in prepared:
        best, best_sim = None, 0.0
        for cluster in clusters:
            sim = _similarity(rec, cluster, threshold, semantic,
                              trigram_weight, embed_weight)
            if sim > best_sim:
                best, best_sim = cluster, sim
        if best is not None and best_sim >= threshold:
            best["records"].append(rec)
            best["tokens"] |= rec["_tokens"]
            best["grams"] = _merge_vectors(best["grams"], rec["_grams"])
            if rec.get("_embedding"):
                best["embedding"] = _merge_embedding(
                    best.get("embedding"), rec["_embedding"])
        else:
            clusters.append({
                "records": [rec],
                "tokens": set(rec["_tokens"]),
                "grams": dict(rec["_grams"]),
                "embedding": list(rec["_embedding"])
                if rec.get("_embedding") else None,
            })

    out = []
    for cluster in clusters:
        rows = cluster["records"]
        questions = []
        seen = set()
        for row in rows:
            key = dedupe_key(row)
            if key and key in seen:
                continue
            seen.add(key)
            questions.append(row.get("question"))
        common = set.intersection(
            *[tokens(q) for q in questions]) if questions else set()
        times = [r["ts"] for r in rows if r.get("ts") is not None]
        first = min(times) if times else None
        last = max(times) if times else None
        weighted = sum(reason_weight(r.get("reason"), r.get("ts"), now)
                       for r in rows)
        n = len(rows)
        noun = "query" if n == 1 else "queries"
        out.append({
            "size": n,
            "questions": questions[:10],
            "common_terms": sorted(common),
            "weighted_cost": round(weighted, 3),
            "first_seen": first,
            "last_seen": last,
            "trend": _trend(times, now),
            "kinds": _kind_counts(rows),
            "records": rows,
            "cost": f"this gap cost you {n} refused {noun} across "
                    f"{len(questions)} phrasings",
        })
    out.sort(key=lambda c: (-(c.get("weighted_cost") or 0), -c["size"]))
    return out


def _merge_vectors(a: Dict[str, float], b: Dict[str, float]) -> Dict[str, float]:
    out = dict(a)
    for key, value in b.items():
        out[key] = out.get(key, 0.0) + value
    return out


def _merge_embedding(a, b):
    if not a:
        return list(b) if b else None
    if not b:
        return a
    return [(x + y) / 2.0 for x, y in zip(a, b)]


def reason_weight(reason: Optional[str], ts: Optional[float],
                  now: Optional[float], half_life_days: float = 14.0) -> float:
    """Reason severity × exponential recency weight."""
    weight = REASON_WEIGHT.get(str(reason or ""), 1.0)
    if ts is None or now is None:
        return weight
    age_days = max(0.0, (now - float(ts)) / 86400.0)
    half = max(1.0, float(half_life_days))
    return weight * (0.5 ** (age_days / half))


def _trend(times: List[float], now: float) -> str:
    if len(times) < 2:
        return "flat"
    cutoff = now - 7 * 86400
    recent = sum(1 for ts in times if ts >= cutoff)
    older = len(times) - recent
    if recent >= max(2, older * 2):
        return "rising"
    if older >= max(2, recent * 2):
        return "falling"
    return "steady"


def _kind_counts(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for row in rows:
        kind = row.get("kind") or classify(row)
        out[kind] = out.get(kind, 0) + 1
    return out


# ── owner attribution and proposals ──────────────────────────────────────

def _meta_view(meta: Any) -> Dict[str, Any]:
    if isinstance(meta, dict):
        params = meta.get("parameters") or meta.get("args") or {}
        props = params.get("properties") if isinstance(params, dict) else {}
        args = props or (params if isinstance(params, dict) else {})
        return {
            "name": str(meta.get("name") or ""),
            "description": str(meta.get("description") or ""),
            "triggers": [str(t) for t in (meta.get("triggers") or [])],
            "values": [str(v) for spec in args.values()
                       if isinstance(spec, dict)
                       for v in (spec.get("values") or spec.get("enum") or [])
                       if v is not None],
        }
    return {
        "name": str(getattr(meta, "name", "") or ""),
        "description": str(getattr(meta, "description", "") or ""),
        "triggers": [str(t) for t in (getattr(meta, "triggers", None) or [])],
        "values": [str(v) for spec in (getattr(meta, "args", None) or {}).values()
                   if isinstance(spec, dict)
                   for v in (spec.get("values") or []) if v is not None],
    }


def owner_for(cluster: Dict[str, Any], metas: Optional[Sequence[Any]],
              now: Optional[float] = None) -> Tuple[Optional[str], float,
                                                     Dict[str, float]]:
    """The probe that most plausibly owns a cluster, with its evidence.

    The audit's own score vectors are the strongest signal — a refusal whose
    top candidate was `shipping_cost` names the owner even when the wording
    never appeared in a trigger. Older audit shapes are handled too.
    """
    if not metas:
        return None, 0.0, {}
    votes: Dict[str, float] = {}
    names = {m["name"] for m in (_meta_view(x) for x in metas)}
    for row in cluster.get("records") or []:
        weight = reason_weight(row.get("reason"), row.get("ts"), now)
        for item in row.get("scores") or []:
            name = item.get("probe")
            if name in names:
                votes[name] = votes.get(name, 0.0) + \
                    max(0.0, float(item.get("score") or 0.0)) * weight
        for name in row.get("candidates") or []:
            if name in names:
                votes[name] = votes.get(name, 0.0) + 0.5 * weight
    common = set(cluster.get("common_terms") or [])
    best_name, best_score = None, 0.0
    for meta in metas:
        view = _meta_view(meta)
        lexical = (2.0 * len(common & tokens(view["name"].replace("_", " ")))
                   + 1.0 * len(common & tokens(" ".join(view["triggers"])))
                   + 0.5 * len(common & tokens(view["description"]))
                   + 1.0 * len(common & set(view["values"])))
        total = votes.get(view["name"], 0.0) + lexical
        if total > best_score:
            best_name, best_score = view["name"], total
    return best_name, round(best_score, 3), {k: round(v, 3)
                                              for k, v in votes.items()}


def _trigger_candidates(cluster: Dict[str, Any], owner: Optional[str],
                        metas: Optional[Sequence[Any]]) -> List[str]:
    existing = set()
    if owner and metas:
        for meta in metas:
            view = _meta_view(meta)
            if view["name"] == owner:
                existing = set(view["triggers"])
                break
    out: List[str] = []
    common_set = set(cluster.get("common_terms") or [])
    # Keep the user's word order where possible: "shipping cost unit" is a
    # better trigger than the alphabetically sorted "cost shipping unit".
    first = (cluster.get("questions") or [""])[0]
    ordered = [w for w in re.findall(r"[a-z0-9_]+", str(first).lower())
               if w in common_set]
    if len(ordered) >= 2:
        out.append(" ".join(ordered))
    common = " ".join(sorted(common_set))
    if len(tokens(common)) >= 2:
        out.append(common.strip())
    for question in cluster.get("questions") or []:
        q = re.sub(r"^(how about|what about|and |now |please |kindly )\s+",
                   "", str(question), flags=re.I).strip(" ?.")
        if 2 <= len(tokens(q)) <= 10 and q.lower() not in existing:
            out.append(q)
    seen, unique = set(), []
    for trigger in out:
        key = trigger.lower()
        if key and key not in seen and key not in existing:
            seen.add(key)
            unique.append(trigger)
    return unique[:3]


def proposal_id(kind: str, owner: Optional[str], cluster: Dict[str, Any]) -> str:
    basis = "|".join([kind, owner or "-",
                      " ".join(sorted(cluster.get("common_terms") or [])),
                      "|".join(sorted(dedupe_key(r) for r in cluster["records"]))])
    return "gap-" + hashlib.sha256(basis.encode()).hexdigest()[:12]


def build_proposals(clusters: Sequence[Dict[str, Any]],
                    metas: Optional[Sequence[Any]] = None,
                    now: Optional[float] = None,
                    redact: str = "none") -> List[Dict[str, Any]]:
    now = time.time() if now is None else now
    proposals: List[Dict[str, Any]] = []
    for cluster in clusters:
        kinds = cluster.get("kinds") or _kind_counts(cluster["records"])
        kind = max(kinds, key=lambda k: (kinds[k], -KINDS.index(k)
                                         if k in KINDS else 0))
        owner, confidence, votes = owner_for(cluster, metas, now)
        triggers = _trigger_candidates(cluster, owner, metas) \
            if kind in (KIND_READ, KIND_ROUTING, KIND_ARGUMENT) else []
        if kind in (KIND_READ, KIND_ROUTING, KIND_ARGUMENT) \
                and owner and confidence >= 2.0 and triggers:
            kind = KIND_TRIGGER
        if kind == KIND_TRIGGER and not triggers:
            kind = KIND_READ
        pid = proposal_id(kind, owner, cluster)
        questions = [redact_question(q, redact)
                     for q in (cluster.get("questions") or [])]
        safe_triggers = [redact_question(t, redact) for t in triggers]
        proposals.append({
            "id": pid,
            "kind": kind,
            "probe": owner,
            "trigger": safe_triggers[0] if kind == KIND_TRIGGER else None,
            "alternates": safe_triggers,
            "questions": questions,
            "cluster_size": cluster["size"],
            "weighted_cost": cluster.get("weighted_cost"),
            "first_seen": cluster.get("first_seen"),
            "last_seen": cluster.get("last_seen"),
            "trend": cluster.get("trend"),
            "reasons": kinds,
            "common_terms": cluster.get("common_terms"),
            "confidence": confidence,
            "owner_votes": votes,
            "requires_approval": kind == KIND_WRITE,
            "safety": "write" if kind == KIND_WRITE else "read",
            "approved": False,
            "status": "new",
        })
    proposals.sort(key=lambda p: (-(p.get("weighted_cost") or 0),
                                  -p.get("cluster_size", 0)))
    return proposals


def mine(records: Sequence[Dict[str, Any]], metas: Optional[Sequence[Any]] = None,
         now: Optional[float] = None, threshold: float = 0.5,
         semantic: bool = True, embed: Optional[Callable] = None,
         redact: str = "none", source: str = "",
         audit_sha256: Optional[str] = None,
         menu_version: Optional[str] = None,
         since: Optional[float] = None,
         until: Optional[float] = None) -> Dict[str, Any]:
    now = time.time() if now is None else now
    known = {_meta_view(meta)["name"] for meta in metas or []}
    normalised = []
    for row in records:
        if not is_gap_row(row, known):
            continue
        rec = normalise_row(row, now)
        if rec.get("question"):
            normalised.append(rec)
    for row in normalised:
        row["kind"] = classify(row)
    unique, seen = [], set()
    for row in normalised:
        key = dedupe_key(row)
        if key and key in seen:
            continue
        seen.add(key)
        unique.append(row)
    # Action requests cluster apart: a write-policy decision must never merge
    # into a read-capability cluster just because the nouns overlap. The
    # remaining kinds may share a pattern (a phrasing can be below_floor on
    # one row and no_probe_matches on another); the dominant member kind
    # decides the proposal.
    groups = [
        ("write", [r for r in normalised if r["kind"] == KIND_WRITE]),
        ("other", [r for r in normalised if r["kind"] != KIND_WRITE]),
    ]
    clusters: List[Dict[str, Any]] = []
    for _group_name, group in groups:
        if not group:
            continue
        group_clusters = cluster_records(
            group, threshold=threshold, semantic=semantic, embed=embed,
            now=now)
        for cluster in group_clusters:
            kinds = _kind_counts(cluster["records"])
            cluster["kind"] = max(
                kinds, key=lambda k: (kinds[k],
                                      -KINDS.index(k) if k in KINDS else 0))
            clusters.append(cluster)
    clusters.sort(key=lambda c: (-(c.get("weighted_cost") or 0), -c["size"]))
    proposals = build_proposals(clusters, metas=metas, now=now, redact=redact)
    if redact and redact != "none":
        for row in unique:
            row["question"] = redact_question(row.get("question"), redact)
            row["normalized"] = redact_question(row.get("normalized"), redact)
        for cluster in clusters:
            cluster["questions"] = [redact_question(q, redact)
                                    for q in (cluster.get("questions") or [])]
    by_kind: Dict[str, int] = {}
    for proposal in proposals:
        by_kind[proposal["kind"]] = by_kind.get(proposal["kind"], 0) + 1
    return {
        "gap_report": GAP_REPORT_FORMAT,
        "source": source,
        "audit_sha256": audit_sha256,
        "menu_version": menu_version,
        "generated_at": now,
        "window": {"since": since, "until": until},
        "redaction": redact,
        "count": len(unique),
        "asks": len(normalised),
        "gaps": [{k: row.get(k) for k in
                  ("question", "normalized", "probe", "reason", "kind",
                   "scores", "discarded", "confidence", "ts", "source")}
                 for row in unique],
        "clusters": clusters,
        "proposals": proposals,
        "summary": {"by_kind": by_kind,
                    "proposal_count": len(proposals),
                    "actions": sum(1 for p in proposals
                                   if p["kind"] == KIND_WRITE)},
    }


# ── shareable question text ──────────────────────────────────────────────

_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d[\d ()-]{7,}\d)(?!\d)")
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
_HEX_RE = re.compile(r"\b[0-9a-f]{24,}\b", re.I)
_LONG_NUM_RE = re.compile(r"(?<!\d)\d{7,}(?!\d)")


def redact_question(question: Any, mode: str = "none") -> str:
    """Return a shareable question: `none`, `mask`, or `hash`.

    Masking is deliberately conservative: the point is to keep the intent
    visible for review while removing addresses, URLs, long identifiers and
    phone-number-shaped strings.
    """
    text = str(question or "")
    if mode in (None, "", "none"):
        return text
    if mode == "hash":
        return "sha256:" + hashlib.sha256(text.encode()).hexdigest()[:16]
    if mode != "mask":
        raise ValueError("redact must be one of: none, mask, hash")
    out = _URL_RE.sub("<url>", text)
    out = _EMAIL_RE.sub("<email>", out)
    out = _HEX_RE.sub("<id>", out)
    out = _LONG_NUM_RE.sub("<number>", out)
    out = _PHONE_RE.sub("<phone>", out)
    return out


def load_proposals(path: str) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def merge_history(proposals: List[Dict[str, Any]],
                  previous: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Carry approved/status/notes across a re-mine by stable proposal ID."""
    old = {}
    for item in (previous or {}).get("proposals", []) or []:
        if item.get("id"):
            old[item["id"]] = item
    for proposal in proposals:
        prior = old.get(proposal.get("id"))
        if not prior:
            continue
        for key in ("approved", "status", "notes", "built_probe",
                    "suggestion"):
            if key in prior:
                proposal[key] = prior[key]
    return proposals

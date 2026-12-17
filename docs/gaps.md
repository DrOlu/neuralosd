# The gap loop — mine, approve, extend, verify

A closed menu is only useful if it learns from the questions it refuses.
neuralOSd logs every ask, turns the failures into **reason-classified
proposals**, applies only what a human approves, and then proves whether the
original questions are actually answered.

```
ask_audit.jsonl
      │
      ▼
neuralosd gaps        classify → cluster → rank → proposals
      │
      ▼
human review          approved=true / false
      │
      ▼
neuralosd extend      apply triggers, optionally build, update status
      │
      ▼
--verify              replay the original questions → closed / open / manual
      │
      ▼
--promote-golden      routing receipts in golden.json (no invented oracle)
```

Nothing in the mining step edits an instance. Nothing in `--apply` rewrites
probe code: derived metrics can receive approved triggers automatically, while
a `probes.py` probe gets an exact edit suggestion. Building a new capability is
a separate, explicit step.

## 1. Mine — `neuralosd gaps`

```bash
neuralosd gaps ./inst/ask_audit.jsonl \
  --menu ./inst/needle_menu.json \
  --since 30d --out gaps.json
```

Every gap-shaped row is classified before it becomes a proposal:

| Refusal reason | Proposal kind | What it means |
|---|---|---|
| `no_probe_matches`, `low_coverage`, `model_abstained` | `add_read_probe` | No read capability owns the question |
| `action_intent` | `add_write_probe` | A write-policy decision, never auto-built |
| `below_floor`, `ambiguous` | `fix_routing` → `add_trigger` when an owner is clear | A phrasing/vocabulary problem |
| `dropped_filter`, `args_not_extractable` | `add_argument` | The probe needs a filter/argument |
| `invalid_arguments`, `out_of_range` | `fix_grammar` | Argument grammar or UX defect |
| `no_results` | `data_issue` | The probe ran and returned nothing |

An `action_intent` cluster is never merged with a read cluster just because the
nouns overlap: "delete all emails" and "emails from Jason" are different
decisions.

### Ranking

Clusters carry `weighted_cost`, not just a lifetime count: each refusal is
weighted by its reason and by recency (14-day half-life by default). They also
carry `first_seen`, `last_seen` and `trend` (`rising`, `steady`, `falling`).
A pattern that started yesterday outranks one from last quarter.

### Clustering

The default is deterministic and offline: domain-token Jaccard plus a
character-trigram cosine over the same vocabulary the router uses. The trigram
signal links paraphrases that share no exact domain token ("who sends the most
mail" / "top email senders"). `--no-semantic` restores token-only clustering;
`--threshold` adjusts the similarity floor.

### Report and evidence

The report is `gap-report/1`:

```json
{
  "gap_report": "gap-report/1",
  "source": "ask_audit.jsonl",
  "audit_sha256": "…",
  "menu_version": "…",
  "generated_at": 1790000000.0,
  "window": {"since": 1780000000.0, "until": null},
  "count": 12,
  "asks": 37,
  "gaps": [ … ],
  "clusters": [ … ],
  "proposals": [
    {
      "id": "gap-1a2b3c4d5e6f",
      "kind": "add_trigger",
      "probe": "shipping_cost",
      "trigger": "shipping cost unit",
      "cluster_size": 9,
      "weighted_cost": 8.7,
      "trend": "rising",
      "approved": false,
      "status": "new"
    }
  ]
}
```

Proposal IDs are stable for the same cluster, so approvals and notes survive a
re-mine. `neuralosd gaps` merges the previous file's `approved`, `status`,
`notes` and `built_probe` fields by ID.

### Privacy and scale

- `--redact mask` replaces emails, URLs, long identifiers and phone-shaped
  strings; `--redact hash` replaces the whole question with a short hash.
- The report carries the audit file's SHA-256 and the menu version, so a
  proposal can be tied to immutable evidence.
- `--max-rows` (default 250,000) reads only the newest rows; `--since` /
  `--until` bound the window (epoch, ISO-8601, or `24h`, `7d`, `2w`).
- `--export-fingerprints` emits token-pair hashes and counts only, never
  questions; `--min-fingerprint-count N` is a k-anonymity floor before sharing.
- `--ingest-fingerprints` merges a peer's counts into local clusters as
  `mesh_count`.

## 2. Review

Open the proposal file and set `"approved": true` on the ones you accept.
A proposal also carries `owner_votes` (the audit's score vectors, in both the
modern list shape and the older dict shape), `confidence`, `alternates`,
`common_terms` and the redacted questions. The score evidence is why an owner
can be named even when the phrasing never appeared in a trigger.

## 3. Extend — `neuralosd extend`

```bash
neuralosd extend --instance-dir ./inst                 # mine → gap_proposals.json
neuralosd extend --instance-dir ./inst --apply FILE
neuralosd extend --instance-dir ./inst --apply FILE --build
neuralosd extend --instance-dir ./inst --verify FILE
```

What `--apply` does, by kind:

| Kind | Action |
|---|---|
| `add_trigger` | Derived metrics receive the trigger; code probes get an edit suggestion |
| `add_argument`, `fix_routing`, `fix_grammar` | Review suggestion; no code rewrite |
| `data_issue` | Marked as a data/freshness issue |
| `add_read_probe` | `needs_build` unless `--build` |
| `add_write_probe` | Blocked unless `--allow-write`; a built probe must carry a complete `nsp/1` write declaration |

`--build` runs a real pi turn, using the cluster's questions as the capability
brief. A successful build must leave the banks green, the instance loadable and
a valid `nsp/1` declaration. A write proposal without `--allow-write` is
reported as `blocked_write_policy` and never invokes pi.

## 4. Verify closure — `--verify`

Verification replays the proposal's original questions through the same
`dry_run` decision the router uses for mesh preflight:

```json
{
  "closed": 3,
  "open": 1,
  "manual": 1,
  "proposals": [
    {"id": "gap-…", "closed": true,
     "questions": [{"question": "…", "would_answer": true,
                    "probe": "shipping_cost", "matches_expected": true}]}
  ]
}
```

`closed` means the router now answers the questions (to the expected probe when
one is named). Write/action and data proposals are `manual`: a dry run cannot
prove an action, and an empty result is a data question. The miner also marks a
proposal `already_closed` when the ledger is stale and the question answers
today, so nobody approves redundant work.

## 5. Grow the banks — `--promote-golden`, `--promote-traps`

```bash
neuralosd extend --instance-dir ./inst --apply FILE \
  --promote-golden --promote-traps
```

- **Golden:** every closed question is recorded with `expect_probe` and a
  receipt (`by="neuralosd extend"`, `source="gap_closure"`,
  `method="routing:<proposal>"`). No oracle value is invented; add the business
  oracle later.
- **Traps (opt-in):** action-shaped questions that the current policy refuses
  can be recorded as explicit refusal cases. This is a policy statement, so it
  only happens with `--promote-traps`.

## 6. Skills and the old miner

The neuralOS skill's Phase 5 now uses the same engine. `mine_gaps.py` is a
compatibility wrapper over `neuralosd gaps`; new workflows should call the CLI
directly. The old output shape (`new_triggers`, `new_probe_candidates`) is
preserved for existing scripts.

## Exit codes

| Command | 0 | 1 |
|---|---|---|
| `gaps` | report printed/written | unreadable ledger |
| `extend` (mine) | proposals written | instance/audit error |
| `extend --apply` | apply report written (per-proposal build failures are in the report) | invalid proposal file |
| `extend --verify` | closure report (open gaps are data, not an error) | unreadable file |

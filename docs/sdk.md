# neuralosd as an SDK — embed a verified data brain in your product

Your product doesn't need to know anything about AI. You hand neuralosd a
data source and a menu of questions it can answer, and you get back one
method: `ask(question) → verified answer, or an honest refusal`.

## Two pieces

| Piece | What it is |
|---|---|
| **Server** | `neuralosd serve` — one instance (or `--instances-dir` for many), REST/JSON, optional token auth |
| **Clients** | `neuralosd_sdk` (Python, ships in this package), `clients/javascript/neuralosd-client.mjs` (zero-dep ESM), and `clients/c` (libnosd, zero-dep C) — typed calls, retries (Python/JS), refusals as exceptions or bare tokens |

## Quick start

```bash
# server, with auth ON
neuralosd serve --instance-dir ./my-instance --port 8877 \
                --auth-token "$NEURALOSD_API_TOKEN"
```

```python
from neuralosd_sdk import NeuralOSDClient, RefusalError

client = NeuralOSDClient("http://127.0.0.1:8877", token="…")
try:
    r = client.ask("total revenue by region")
    print(r.probe, r.results)          # verified data
except RefusalError as e:
    show_user("I can't answer that")   # the instance honestly declined
```

```javascript
import { NeuralOSDClient, RefusalError } from "./neuralosd-client.mjs";
const c = new NeuralOSDClient("http://127.0.0.1:8877", { token: "…" });
try { const r = await c.ask("total revenue by region"); }
catch (e) { if (e instanceof RefusalError) /* honest decline */; }
```

```c
/* clients/c — same host, no TCP: serve --unix-socket /tmp/nosd.sock */
#include "nosd.h"
nosd *db = nosd_open_unix("/tmp/nosd.sock", "…");
char *json = nosd_ask(db, "total revenue by region");
if (json) { printf("%s\n", json); free(json); }
else if (nosd_refusal(db)) { fprintf(stderr, "refused: %s\n",
                                     nosd_refusal(db)); }
nosd_close(db);
```

## Same-host embed (Unix domain socket)

`neuralosd serve --unix-socket /tmp/nosd.sock` serves the same API over
AF_UNIX. No TCP port, no loopback exposure; file permissions are the
access control. The C client opens that socket directly
(`nosd_open_unix`); Python and JavaScript clients open it with an
`http.client` / `fetch` connection whose socket is a Unix socket.

This is the sqlite-style embed: the server holds the menu, the gate and
the audit; the client is a thin ask. To run the 121M engine itself from
C without a server, use `needle.h` (libneedle3) — that is inference
only, with no probe routing.

## Error model — refusals are values, not crashes

| Client exception | HTTP | Meaning |
|---|---|---|
| `AuthError` | 401 | token missing/wrong |
| `RefusalError` | 422 | instance cannot answer confidently — `.reason` is the bare token, `.envelope` the full refusal |
| `TransportError` | — | unreachable, or 5xx after retries |

`RefusalError.reason` is a **bare token** — branch on it, never on the
message:

| `reason` | means | do |
|---|---|---|
| `no_probe_matches` | the subject is not in this instance | rephrase, or ask a different instance |
| `dropped_filter` | the data is here but the filter is not | drop the filter, or ask for the unfiltered answer |
| `low_coverage` | too little of the question is known | add the missing noun to the menu |
| `action_intent` | an action, not a question | this is the wrong product |
| `out_of_range` | an argument was outside the probe's bounds | widen the range |
| `invalid_arguments` | the model named arguments the probe does not accept | fix the declaration, or rephrase |
| `no_results` | the probe ran and returned nothing | widen the window |

A 422 always carries the full envelope (`probe`, `scores`, `discarded`), so a
client can explain the refusal instead of printing "error".

**Envelope keys that matter to a client (3.11).** `cached` means the question
was answered before; `probe_cached` means a *different* question resolved to
the same `(probe, args)` call and reused its result. `truncated` appears only
when a cap trimmed the answer (`rows` and/or `bytes`, each with
`*_total`/`*_returned`), so a shortened answer never looks complete. An
`invalid_arguments` refusal carries the attempted call under
`invalid_arguments` — probe, arguments and errors.

**Typed results (3.11.2).** A probe's answer shape is OBSERVED, not declared:
`neuralosd shapes <instance_dir> --record` freezes each probe's structure in
`shapes.json` (types and keys, never values), and the per-instance OpenAPI
publishes it as the `results` schema. Generate a client from
`GET /v1/instances/<name>/openapi` to get those types. A self-test replay
re-observes and reports drift — a removed key or changed type fails the run;
an added key is a note.

Retries: connection errors and 5xx retry with exponential backoff; 4xx never
retried (retrying a refusal would be asking for a hallucination).

## Auth

`--auth-token` (or `$NEURALOSD_API_TOKEN`) requires `Authorization: Bearer
<token>` (or `X-API-Token`) on every endpoint **except** `/healthz` and
`/ready` — liveness probes must not need credentials and expose only the
instance name. Token comparison is constant-time.

## Deployment shapes

1. **In-process (Python apps):** `from neuralosd.instance import Instance` —
   no server at all.
2. **Sidecar service:** your backend is the only client of `serve`; your
   users never see the port.
3. **AI-native:** `neuralosd openapi ./my-instance` emits an OpenAPI + MCP
   manifest so any AI product consumes the instance as caged, verified tools.

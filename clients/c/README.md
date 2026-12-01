# libnosd — C client for neuralOSd

Embed a neuralOS instance in a C program the way you embed sqlite: open a
handle, ask a question, free the answer.

This is the client, not the engine. It talks HTTP/1.1 to a running
`neuralosd serve` (TCP) or `neuralosd serve --unix-socket` (Unix domain
socket). The menu, the gate, the audit and the 121M model stay in the
server. To run the engine itself from C without a server, use
`needle.h` (libneedle3).

Zero dependencies beyond libc. One handle per thread. Every call is one
HTTP request (connect, send, read, close) because the server answers
with `Connection: close`.

POSIX only (BSD sockets): macOS, Linux, other Unix. Windows/WinSock is
not implemented yet.

## Build

```console
$ make
$ make example
```

`make install` puts `nosd.h` in `$PREFIX/include` and `libnosd.a` in
`$PREFIX/lib`.

## Use

```c
#include "nosd.h"

nosd *db = nosd_open_unix("/tmp/nosd.sock", "token");
/* or: nosd_open_tcp("127.0.0.1", 9998, "token"); */

char *json = nosd_ask(db, "how many open incidents");
if (json) {
    printf("%s\n", json);   /* full envelope: probe, results, ... */
    free(json);
} else if (nosd_refusal(db)) {
    /* 422 — the instance honestly declined. Branch on the bare token. */
    fprintf(stderr, "refused: %s\n", nosd_refusal(db));
} else {
    fprintf(stderr, "error: %s\n", nosd_last_error(db));
}
nosd_close(db);
```

Multi-instance servers: `nosd_use_instance(db, "name")` routes at
`POST /v1/instances/<name>/ask`. The default is the primary (`POST /ask`).

## Refusals are values

| `nosd_refusal()` | meaning |
|---|---|
| `no_probe_matches` | the subject is not in this instance |
| `dropped_filter` | the data is here, the filter is not |
| `low_coverage` | too little of the question is known |
| `action_intent` | an action, not a question |
| `out_of_range` | an argument was outside the probe's bounds |
| `no_results` | the probe ran and returned nothing |

A 422 never means "retry". Retrying a refusal is asking for a
hallucination.

## Smoke

```console
$ make test          # against unix:/tmp/nosd-e2e.sock with NOSD_TOKEN
$ ./nosd_smoke unix:/tmp/nosd.sock testtoken
$ ./nosd_smoke tcp:127.0.0.1:9998 testtoken
```

The pytest that starts the server and runs this binary lives at
`tests/test_c_client.py`.

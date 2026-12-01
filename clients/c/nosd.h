/*
 * nosd.h — C client for a neuralOSd instance.
 *
 * Embed like libsqlite: open a handle, ask a question, free the answer.
 *
 *   nosd *db = nosd_open_unix("/tmp/nosd.sock", "token");
 *   char *json = nosd_ask(db, "how many open incidents");
 *   if (json) { printf("%s\n", json); free(json); }
 *   else if (nosd_refusal(db)) { fprintf(stderr, "refused: %s\n",
 *                                        nosd_refusal(db)); }
 *   nosd_close(db);
 *
 * Two transports:
 *   nosd_open_unix(path, token)      — Unix domain socket (same host)
 *   nosd_open_tcp(host, port, token) — TCP (default serve port 9998)
 *
 * The token is NULL when the server runs without --auth-token on loopback.
 * By default the request goes to the primary instance (`POST /ask`).
 * Point the handle at one named instance with nosd_use_instance().
 *
 * Thread safety: one handle per thread. Each call is one HTTP request
 * (connect, send, read, close); the handle never stores a live socket.
 *
 * The engine (121M model) is NOT in this library. This client talks to
 * a running `neuralosd serve` (or `--unix-socket`). Embed the engine
 * with libneedle3 / needle.h for on-device inference without a server.
 */
#ifndef NOSD_H
#define NOSD_H

#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct nosd nosd;

/* Open a handle to a neuralOSd instance over a Unix domain socket.
 * `token` may be NULL when the server runs without --auth-token.
 * Returns NULL on failure; nosd_open_error() then holds the message
 * until the next open. */
nosd *nosd_open_unix(const char *path, const char *token);

/* Open a handle over TCP. `host` e.g. "127.0.0.1". `port` e.g. 9998.
 * Returns NULL on failure; nosd_open_error() then holds the message. */
nosd *nosd_open_tcp(const char *host, int port, const char *token);

/* Why the last nosd_open_unix / nosd_open_tcp returned NULL, or NULL.
 * The string is owned by the library and valid until the next open. */
const char *nosd_open_error(void);

/* Close a handle. NULL is ignored. */
void nosd_close(nosd *h);

/* Route subsequent nosd_ask() calls at one named instance
 * (POST /v1/instances/<name>/ask) instead of the primary (`POST /ask`).
 * Copy is taken; pass NULL to go back to the primary. */
void nosd_use_instance(nosd *h, const char *name);

/* Ask a natural-language question. Returns a malloc'd JSON envelope
 * (caller frees with free()) or NULL on transport failure or refusal.
 * The envelope is the full router answer: probe, results, audit,
 * verification. On refusal nosd_status() is 422 and nosd_refusal()
 * is the bare reason token. */
char *nosd_ask(nosd *h, const char *question);

/* Health check. Returns malloc'd JSON, caller frees, or NULL. */
char *nosd_health(nosd *h);

/* Runtime version. Returns malloc'd JSON, caller frees, or NULL. */
char *nosd_version(nosd *h);

/* Last error message, or NULL. Owned by the handle; valid until the
 * next call on the same handle. */
const char *nosd_last_error(nosd *h);

/* The BARE refusal reason (no_probe_matches, dropped_filter,
 * action_intent, low_coverage, out_of_range, no_results), or NULL if
 * the last call was not a refusal. Valid until the next call. */
const char *nosd_refusal(nosd *h);

/* Last HTTP status code (200, 401, 422, ...). 0 if no response. */
int nosd_status(nosd *h);

#ifdef __cplusplus
}
#endif

#endif /* NOSD_H */

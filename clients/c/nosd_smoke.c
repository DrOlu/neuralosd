/* nosd_smoke — end-to-end check of the C client against a running server.
 *
 *   nosd_smoke unix:/tmp/nosd.sock TOKEN
 *   nosd_smoke tcp:127.0.0.1:9998 TOKEN
 *
 * Prints one line per check: "ok <name>" or "fail <name>: <why>".
 * Exit 0 only if every check passed.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "nosd.h"

static int g_fail = 0;

static void _ok(const char *name)
{
    printf("ok %s\n", name);
}

static void _fail(const char *name, const char *why)
{
    g_fail++;
    printf("fail %s: %s\n", name, why ? why : "(no detail)");
}

static void _check_json_contains(const char *name, const char *json,
                                 const char *needle)
{
    if (json && strstr(json, needle)) {
        _ok(name);
    } else {
        char buf[256];
        snprintf(buf, sizeof(buf), "missing %s in %.120s", needle,
                 json ? json : "(null)");
        _fail(name, buf);
    }
}

int main(int argc, char **argv)
{
    if (argc != 3) {
        fprintf(stderr, "usage: %s unix:PATH|tcp:HOST:PORT TOKEN\n",
                argv[0]);
        return 2;
    }
    const char *target = argv[1];
    const char *token = strcmp(argv[2], "-") ? argv[2] : NULL;

    nosd *db;
    if (strncmp(target, "unix:", 5) == 0) {
        db = nosd_open_unix(target + 5, token);
    } else if (strncmp(target, "tcp:", 4) == 0) {
        char host[256];
        int port = 0;
        if (sscanf(target + 4, "%255[^:]:%d", host, &port) != 2) {
            fprintf(stderr, "bad tcp target (want tcp:host:port)\n");
            return 2;
        }
        db = nosd_open_tcp(host, port, token);
    } else {
        fprintf(stderr, "target must start with unix: or tcp:\n");
        return 2;
    }
    if (!db) {
        fprintf(stderr, "open failed: %s\n",
                nosd_open_error() ? nosd_open_error() : "?");
        return 2;
    }

    /* health */
    char *j = nosd_health(db);
    if (!j) {
        _fail("health", nosd_last_error(db));
    } else {
        if (nosd_status(db) == 200) {
            _check_json_contains("health", j, "\"ok\"");
        } else {
            _fail("health", "unexpected status");
        }
        free(j);
    }

    /* version */
    j = nosd_version(db);
    if (!j) {
        _fail("version", nosd_last_error(db));
    } else {
        _check_json_contains("version", j, "version");
        free(j);
    }

    /* ask — a question the fixture probe answers */
    j = nosd_ask(db, "how many rows");
    if (!j) {
        _fail("ask", nosd_last_error(db));
    } else {
        if (nosd_status(db) == 200 && strstr(j, "\"rows\"")) {
            _ok("ask");
        } else {
            char buf[256];
            snprintf(buf, sizeof(buf), "status %d body %.120s",
                     nosd_status(db), j);
            _fail("ask", buf);
        }
        free(j);
    }

    /* ask — a question no probe matches: honest refusal, not a guess */
    j = nosd_ask(db, "what is the quantum flux of the turbo encabulator");
    if (!j) {
        if (nosd_status(db) == 422 && nosd_refusal(db)
            && strcmp(nosd_refusal(db), "no_probe_matches") == 0) {
            _ok("refusal");
        } else {
            char buf[256];
            snprintf(buf, sizeof(buf), "status %d refusal %s err %s",
                     nosd_status(db),
                     nosd_refusal(db) ? nosd_refusal(db) : "(null)",
                     nosd_last_error(db) ? nosd_last_error(db) : "");
            _fail("refusal", buf);
        }
    } else {
        /* Some routers answer 200 with mode=refused in the envelope. */
        if (strstr(j, "no_probe_matches") || strstr(j, "\"refused\"")) {
            _ok("refusal");
        } else {
            _fail("refusal", "got an answer for an unknown subject");
        }
        free(j);
    }

    /* named instance path */
    nosd_use_instance(db, "test");
    j = nosd_ask(db, "how many rows");
    if (!j) {
        _fail("ask_named", nosd_last_error(db));
    } else {
        if (nosd_status(db) == 200 && strstr(j, "\"rows\"")) {
            _ok("ask_named");
        } else {
            char buf[256];
            snprintf(buf, sizeof(buf), "status %d body %.120s",
                     nosd_status(db), j);
            _fail("ask_named", buf);
        }
        free(j);
    }
    nosd_use_instance(db, NULL);

    /* bad token */
    if (token) {
        nosd *bad = NULL;
        if (strncmp(target, "unix:", 5) == 0) {
            bad = nosd_open_unix(target + 5, "wrong-token");
        } else {
            char host[256];
            int port = 0;
            if (sscanf(target + 4, "%255[^:]:%d", host, &port) == 2) {
                bad = nosd_open_tcp(host, port, "wrong-token");
            }
        }
        if (bad) {
            j = nosd_ask(bad, "how many rows");
            if (nosd_status(bad) == 401) {
                _ok("auth");
            } else {
                char buf[128];
                snprintf(buf, sizeof(buf), "status %d", nosd_status(bad));
                _fail("auth", buf);
            }
            free(j);
            nosd_close(bad);
        } else {
            _fail("auth", "could not open second handle");
        }
    }

    nosd_close(db);
    printf("%s\n", g_fail ? "SMOKE FAIL" : "SMOKE OK");
    return g_fail ? 1 : 0;
}

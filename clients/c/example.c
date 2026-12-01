/* example — ask one question through libnosd.
 *
 *   ./example unix:/tmp/nosd.sock TOKEN "how many rows"
 *   ./example tcp:127.0.0.1:9998 TOKEN "how many rows"
 *
 * TOKEN may be "-" for no token (loopback server without --auth-token).
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "nosd.h"

int main(int argc, char **argv)
{
    if (argc != 4) {
        fprintf(stderr, "usage: %s unix:PATH|tcp:HOST:PORT TOKEN QUESTION\n",
                argv[0]);
        return 2;
    }
    const char *target = argv[1];
    const char *token = strcmp(argv[2], "-") ? argv[2] : NULL;
    const char *question = argv[3];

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

    char *json = nosd_ask(db, question);
    if (json) {
        printf("%s\n", json);
        free(json);
        nosd_close(db);
        return 0;
    }
    if (nosd_refusal(db)) {
        fprintf(stderr, "refused: %s (HTTP %d)\n", nosd_refusal(db),
                nosd_status(db));
    } else {
        fprintf(stderr, "error: %s (HTTP %d)\n",
                nosd_last_error(db) ? nosd_last_error(db) : "?",
                nosd_status(db));
    }
    nosd_close(db);
    return 1;
}

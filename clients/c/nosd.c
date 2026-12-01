/* nosd.c — C client for neuralOSd. HTTP/1.1 over a Unix socket or TCP.
 *
 * Zero dependencies beyond libc. One handle holds connection settings;
 * every call is one HTTP request (connect, send, read, close), because
 * the server answers with Connection: close.
 *
 * Build:
 *   cc -c nosd.c -I. -o nosd.o
 *   ar rcs libnosd.a nosd.o
 *
 * POSIX-only (BSD sockets). Not Windows/WinSock yet.
 */
#if !defined(_WIN32)
#  define _POSIX_C_SOURCE 200809L
#  define _DEFAULT_SOURCE 1
#endif
#include "nosd.h"

#include <errno.h>
#include <netdb.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

#define NOSD_HTTP_VERSION "HTTP/1.1"
#define NOSD_USER_AGENT "nosd-c/1.0"
#define NOSD_MAX_HEADER 16384

struct nosd {
    char *unix_path;   /* owned, or NULL */
    char *host;        /* owned, or NULL */
    int port;
    char *token;       /* owned, may be NULL */
    char *instance;    /* owned, may be NULL (primary when NULL) */
    char *last_error;  /* owned, may be NULL */
    char *refusal;     /* owned, may be NULL */
    int status;
};

/* Open failures have no handle to hang an error on. Process-wide is
 * enough: the caller checks nosd_open_error() immediately after NULL. */
static char g_open_err[256];

static void _set_open_err(const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(g_open_err, sizeof(g_open_err), fmt, ap);
    va_end(ap);
}

const char *nosd_open_error(void)
{
    return g_open_err[0] ? g_open_err : NULL;
}

static void _set_err(struct nosd *h, const char *fmt, ...)
{
    va_list ap;
    char buf[512];
    va_start(ap, fmt);
    vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    free(h->last_error);
    h->last_error = strdup(buf);
}

static char *_strdup_n(const char *s)
{
    return s ? strdup(s) : NULL;
}

/* Case-insensitive substring (avoid strcasestr: not on every libc). */
static const char *_ci_find(const char *hay, const char *needle)
{
    size_t nlen = strlen(needle);
    if (nlen == 0) {
        return hay;
    }
    for (; *hay; ++hay) {
        size_t i;
        for (i = 0; i < nlen; ++i) {
            char a = hay[i], b = needle[i];
            if (a >= 'A' && a <= 'Z') {
                a = (char)(a - 'A' + 'a');
            }
            if (b >= 'A' && b <= 'Z') {
                b = (char)(b - 'A' + 'a');
            }
            if (a != b) {
                break;
            }
        }
        if (i == nlen) {
            return hay;
        }
    }
    return NULL;
}

static int _connect_unix(const char *path)
{
    struct sockaddr_un addr;
    int fd;

    if (!path || !*path || strlen(path) >= sizeof(addr.sun_path)) {
        return -1;
    }
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    memcpy(addr.sun_path, path, strlen(path) + 1);
    fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        return -1;
    }
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        int save = errno;
        close(fd);
        errno = save;
        return -1;
    }
    return fd;
}

static int _connect_tcp(const char *host, int port)
{
    struct addrinfo hints, *res = NULL, *rp;
    char port_s[16];
    int fd = -1;
    int last_err = 0;

    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    snprintf(port_s, sizeof(port_s), "%d", port);
    if (getaddrinfo(host, port_s, &hints, &res) != 0) {
        return -1;
    }
    for (rp = res; rp; rp = rp->ai_next) {
        fd = socket(rp->ai_family, rp->ai_socktype, rp->ai_protocol);
        if (fd < 0) {
            last_err = errno;
            continue;
        }
        if (connect(fd, rp->ai_addr, rp->ai_addrlen) == 0) {
            freeaddrinfo(res);
            return fd;
        }
        last_err = errno;
        close(fd);
        fd = -1;
    }
    freeaddrinfo(res);
    if (last_err) {
        errno = last_err;
    }
    return fd;
}

static int _write_all(int fd, const void *buf, size_t len)
{
    const char *p = buf;
    while (len) {
        ssize_t n = write(fd, p, len);
        if (n <= 0) {
            if (n < 0 && errno == EINTR) {
                continue;
            }
            return -1;
        }
        p += n;
        len -= (size_t)n;
    }
    return 0;
}

/* Read the whole response. The server always sends Content-Length and
 * Connection: close, so read the body to the declared length, then to
 * EOF. Returns a malloc'd NUL-terminated body, or NULL. */
static char *_read_response(int fd, struct nosd *h)
{
    char header[NOSD_MAX_HEADER];
    size_t have = 0;
    const char *crlf = NULL;
    int status = 0;
    long long content_length = -1;
    char *body = NULL;
    size_t body_len = 0;

    while (have < sizeof(header) - 1) {
        ssize_t n = read(fd, header + have, sizeof(header) - 1 - have);
        if (n < 0 && errno == EINTR) {
            continue;
        }
        if (n <= 0) {
            break;
        }
        have += (size_t)n;
        header[have] = '\0';
        crlf = strstr(header, "\r\n\r\n");
        if (crlf) {
            break;
        }
    }
    if (have == 0) {
        _set_err(h, "empty response: %s", strerror(errno));
        return NULL;
    }
    if (!crlf) {
        _set_err(h, "response headers exceeded %d bytes", NOSD_MAX_HEADER);
        return NULL;
    }
    if (strncmp(header, "HTTP/1.", 7) != 0) {
        _set_err(h, "not an HTTP/1.x response");
        return NULL;
    }
    status = atoi(header + 9);
    h->status = status;

    const char *cl = _ci_find(header, "\r\ncontent-length:");
    if (cl) {
        content_length = strtoll(cl + 17, NULL, 10);
        if (content_length < 0 || content_length > (1LL << 30)) {
            _set_err(h, "bad Content-Length %lld", content_length);
            return NULL;
        }
    }

    const char *headers_end = crlf + 4;
    body_len = have - (size_t)(headers_end - header);
    size_t want_total = (content_length >= 0 &&
                         (size_t)content_length > body_len)
                            ? (size_t)content_length
                            : body_len;
    body = malloc(want_total + 1);
    if (!body) {
        _set_err(h, "out of memory");
        return NULL;
    }
    memcpy(body, headers_end, body_len);

    /* Read the rest of a declared body, or to EOF when there is no
     * Content-Length. */
    while (content_length < 0 || body_len < (size_t)content_length) {
        size_t want;
        if (content_length >= 0) {
            want = (size_t)content_length - body_len;
        } else {
            want = 65536;
        }
        char chunk[65536];
        if (want > sizeof(chunk)) {
            want = sizeof(chunk);
        }
        ssize_t n = read(fd, chunk, want);
        if (n < 0 && errno == EINTR) {
            continue;
        }
        if (n <= 0) {
            break;
        }
        if (body_len + (size_t)n > want_total) {
            size_t next_cap = body_len + (size_t)n + 1;
            char *next = realloc(body, next_cap);
            if (!next) {
                free(body);
                _set_err(h, "out of memory");
                return NULL;
            }
            body = next;
            want_total = next_cap;
        }
        memcpy(body + body_len, chunk, (size_t)n);
        body_len += (size_t)n;
    }
    if (content_length >= 0 && body_len < (size_t)content_length) {
        _set_err(h, "truncated body: %zu of %lld bytes", body_len,
                 content_length);
        free(body);
        return NULL;
    }
    body[body_len] = '\0';
    return body;
}

/* Pull "refusal_reason":"..." out of a JSON envelope. Best-effort: the
 * authoritative reason is also carried on the X-Refusal-Reason header,
 * but the body is what every caller already has. */
static void _extract_refusal(struct nosd *h, const char *json)
{
    const char *p = strstr(json, "\"refusal_reason\"");
    if (!p) {
        return;
    }
    const char *colon = strchr(p, ':');
    if (!colon) {
        return;
    }
    const char *q = strchr(colon + 1, '"');
    if (!q) {
        return;
    }
    const char *end = strchr(q + 1, '"');
    if (!end) {
        return;
    }
    size_t n = (size_t)(end - q - 1);
    char *tmp = malloc(n + 1);
    if (!tmp) {
        return;
    }
    memcpy(tmp, q + 1, n);
    tmp[n] = '\0';
    free(h->refusal);
    h->refusal = tmp;
}

/* Build one HTTP/1.1 request in a malloc'd buffer. */
static char *_build_request(const struct nosd *h, const char *method,
                            const char *path, const char *json_body,
                            size_t *out_len)
{
    size_t cap = 512 + strlen(method) + strlen(path)
                 + (json_body ? strlen(json_body) : 0)
                 + (h->token ? strlen(h->token) : 0);
    char *req = malloc(cap);
    if (!req) {
        return NULL;
    }
    int n = snprintf(req, cap,
                     "%s %s " NOSD_HTTP_VERSION "\r\n"
                     "Host: neuralosd\r\n"
                     "User-Agent: " NOSD_USER_AGENT "\r\n"
                     "Connection: close\r\n"
                     "Accept: application/json\r\n",
                     method, path);
    if (n <= 0 || (size_t)n >= cap) {
        free(req);
        return NULL;
    }
    size_t len = (size_t)n;
    if (h->token && *h->token) {
        n = snprintf(req + len, cap - len, "Authorization: Bearer %s\r\n",
                     h->token);
        if (n <= 0 || (size_t)n >= cap - len) {
            free(req);
            return NULL;
        }
        len += (size_t)n;
    }
    if (json_body) {
        n = snprintf(req + len, cap - len,
                     "Content-Type: application/json\r\n"
                     "Content-Length: %zu\r\n\r\n%s",
                     strlen(json_body), json_body);
        if (n <= 0 || (size_t)n >= cap - len) {
            free(req);
            return NULL;
        }
        len += (size_t)n;
    } else {
        if (len + 2 > cap) {
            free(req);
            return NULL;
        }
        req[len++] = '\r';
        req[len++] = '\n';
    }
    *out_len = len;
    return req;
}

/* Escape a UTF-8 string as a JSON string value (no surrounding quotes). */
static char *_json_escape(const char *s)
{
    size_t cap = strlen(s) * 6 + 1;
    char *out = malloc(cap);
    if (!out) {
        return NULL;
    }
    char *d = out;
    for (const char *p = s; *p; ++p) {
        unsigned char c = (unsigned char)*p;
        if (c == '"' || c == '\\') {
            *d++ = '\\';
            *d++ = (char)c;
        } else if (c == '\n') {
            *d++ = '\\';
            *d++ = 'n';
        } else if (c == '\r') {
            *d++ = '\\';
            *d++ = 'r';
        } else if (c == '\t') {
            *d++ = '\\';
            *d++ = 't';
        } else if (c < 0x20) {
            static const char hex[] = "0123456789abcdef";
            *d++ = '\\';
            *d++ = 'u';
            *d++ = '0';
            *d++ = '0';
            *d++ = hex[(c >> 4) & 0xF];
            *d++ = hex[c & 0xF];
        } else {
            *d++ = (char)c;
        }
    }
    *d = '\0';
    return out;
}

static char *_ask_path(const struct nosd *h)
{
    if (!h->instance) {
        return strdup("/ask");
    }
    /* /v1/instances/{instance}/ask — instance names are directory names;
     * still, encode anything that would break the path. */
    size_t n = strlen(h->instance);
    char *enc = malloc(n * 3 + 1);
    if (!enc) {
        return NULL;
    }
    char *d = enc;
    for (const char *p = h->instance; *p; ++p) {
        unsigned char c = (unsigned char)*p;
        if ((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z')
            || (c >= '0' && c <= '9') || c == '-' || c == '_' || c == '.') {
            *d++ = (char)c;
        } else {
            static const char hex[] = "0123456789ABCDEF";
            *d++ = '%';
            *d++ = hex[(c >> 4) & 0xF];
            *d++ = hex[c & 0xF];
        }
    }
    *d = '\0';
    size_t total = strlen("/v1/instances//ask") + strlen(enc) + 1;
    char *path = malloc(total);
    if (!path) {
        free(enc);
        return NULL;
    }
    snprintf(path, total, "/v1/instances/%s/ask", enc);
    free(enc);
    return path;
}

/* One request/response round trip on a fresh connection. */
static char *_roundtrip(struct nosd *h, const char *method, const char *path,
                        const char *json_body)
{
    int fd;
    if (h->unix_path) {
        fd = _connect_unix(h->unix_path);
    } else {
        fd = _connect_tcp(h->host, h->port);
    }
    if (fd < 0) {
        _set_err(h, "connect: %s", strerror(errno));
        return NULL;
    }

    size_t req_len = 0;
    char *req = _build_request(h, method, path, json_body, &req_len);
    if (!req) {
        close(fd);
        _set_err(h, "out of memory building request");
        return NULL;
    }
    if (_write_all(fd, req, req_len) < 0) {
        int save = errno;
        free(req);
        close(fd);
        _set_err(h, "write: %s", strerror(save));
        return NULL;
    }
    free(req);

    /* Half-close so the server sees EOF after the body if it waits on
     * it; the response is still readable. */
    shutdown(fd, SHUT_WR);

    char *body = _read_response(fd, h);
    int save = errno;
    close(fd);
    if (!body) {
        /* _read_response already set a specific message unless it hit
         * the empty-response path with errno 0. */
        if (!h->last_error) {
            _set_err(h, "read: %s", strerror(save));
        }
        return NULL;
    }
    _extract_refusal(h, body);
    return body;
}

nosd *nosd_open_unix(const char *path, const char *token)
{
    g_open_err[0] = '\0';
    if (!path || !*path) {
        _set_open_err("unix socket path is empty");
        return NULL;
    }
    /* Probe-connect so a missing socket fails at open, like sqlite. */
    int fd = _connect_unix(path);
    if (fd < 0) {
        _set_open_err("connect unix %s: %s", path, strerror(errno));
        return NULL;
    }
    close(fd);
    struct nosd *h = calloc(1, sizeof(*h));
    if (!h) {
        _set_open_err("out of memory");
        return NULL;
    }
    h->unix_path = strdup(path);
    h->token = _strdup_n(token);
    if (!h->unix_path || (token && !h->token)) {
        nosd_close(h);
        _set_open_err("out of memory");
        return NULL;
    }
    return h;
}

nosd *nosd_open_tcp(const char *host, int port, const char *token)
{
    g_open_err[0] = '\0';
    if (!host || !*host) {
        _set_open_err("tcp host is empty");
        return NULL;
    }
    if (port <= 0 || port > 65535) {
        _set_open_err("tcp port %d out of range", port);
        return NULL;
    }
    int fd = _connect_tcp(host, port);
    if (fd < 0) {
        _set_open_err("connect tcp %s:%d: %s", host, port, strerror(errno));
        return NULL;
    }
    close(fd);
    struct nosd *h = calloc(1, sizeof(*h));
    if (!h) {
        _set_open_err("out of memory");
        return NULL;
    }
    h->host = strdup(host);
    h->port = port;
    h->token = _strdup_n(token);
    if (!h->host || (token && !h->token)) {
        nosd_close(h);
        _set_open_err("out of memory");
        return NULL;
    }
    return h;
}

void nosd_close(nosd *h)
{
    if (!h) {
        return;
    }
    free(h->unix_path);
    free(h->host);
    free(h->token);
    free(h->instance);
    free(h->last_error);
    free(h->refusal);
    free(h);
}

void nosd_use_instance(nosd *h, const char *name)
{
    if (!h) {
        return;
    }
    free(h->instance);
    h->instance = _strdup_n(name);
}

char *nosd_ask(nosd *h, const char *question)
{
    if (!h || !question || !*question) {
        if (h) {
            _set_err(h, "question is empty");
        }
        return NULL;
    }
    char *qesc = _json_escape(question);
    if (!qesc) {
        _set_err(h, "out of memory");
        return NULL;
    }
    size_t blen = strlen(qesc) + strlen("{\"question\":\"\"}") + 1;
    char *body = malloc(blen);
    if (!body) {
        free(qesc);
        _set_err(h, "out of memory");
        return NULL;
    }
    snprintf(body, blen, "{\"question\":\"%s\"}", qesc);
    free(qesc);

    char *path = _ask_path(h);
    if (!path) {
        free(body);
        _set_err(h, "out of memory");
        return NULL;
    }
    char *resp = _roundtrip(h, "POST", path, body);
    free(path);
    free(body);
    return resp;
}

char *nosd_health(nosd *h)
{
    if (!h) {
        return NULL;
    }
    return _roundtrip(h, "GET", "/healthz", NULL);
}

char *nosd_version(nosd *h)
{
    if (!h) {
        return NULL;
    }
    return _roundtrip(h, "GET", "/v1/version", NULL);
}

const char *nosd_last_error(nosd *h)
{
    return h ? h->last_error : NULL;
}

const char *nosd_refusal(nosd *h)
{
    return h ? h->refusal : NULL;
}

int nosd_status(nosd *h)
{
    return h ? h->status : 0;
}

/*
 * ask.c — embed the 121M neuralOS engine in a plain C program.
 *
 *   cc -O2 ask.c -o ask && ./ask <libneedle3> <needle3.cact> <menu.json> "question"
 *
 * dlopen keeps the build trivial; link -ldl (glibc) or nothing (macOS/BSD).
 * The engine is NOT thread-safe across instances: one generation at a time.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <dlfcn.h>

typedef int (*load_fn)(const void *, unsigned long long);
typedef int (*init_fn)(const char *, const char *, const char *);
typedef int (*complete_fn)(const char *, int, char *, int);

static char *read_file(const char *path, size_t *len) {
    FILE *fh = fopen(path, "rb");
    if (!fh) { perror(path); return NULL; }
    fseek(fh, 0, SEEK_END);
    long n = ftell(fh);
    fseek(fh, 0, SEEK_SET);
    char *buf = malloc((size_t)n + 1);
    if (!buf || fread(buf, 1, (size_t)n, fh) != (size_t)n) {
        fclose(fh); free(buf); return NULL;
    }
    fclose(fh);
    buf[n] = '\0';
    if (len) *len = (size_t)n;
    return buf;
}

int main(int argc, char **argv) {
    if (argc < 5) {
        fprintf(stderr, "usage: %s <libneedle3> <needle3.cact> <menu.json> \"question\"\n", argv[0]);
        return 2;
    }
    void *lib = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    if (!lib) { fprintf(stderr, "dlopen: %s\n", dlerror()); return 1; }

    load_fn needle_load = (load_fn)dlsym(lib, "needle_load");
    init_fn needle_init = (init_fn)dlsym(lib, "needle_init");
    complete_fn needle_complete = (complete_fn)dlsym(lib, "needle_complete");
    if (!needle_load || !needle_init || !needle_complete) {
        fprintf(stderr, "dlsym failed\n");
        return 1;
    }

    size_t weights_len = 0;
    void *weights = read_file(argv[2], &weights_len);
    char *tools = read_file(argv[3], NULL);
    if (!weights || !tools) { fprintf(stderr, "read failed\n"); return 1; }

    if (needle_load(weights, (unsigned long long)weights_len) < 0) {
        fprintf(stderr, "needle_load failed\n");
        return 1;
    }
    const char *system_prompt =
        "You are an embedded assistant. Pick the ONE best tool for the "
        "request and answer from its result.";
    int prefix = needle_init(system_prompt, tools, NULL);
    if (prefix < 0) { fprintf(stderr, "needle_init failed (%d)\n", prefix); return 1; }

    static char out[65536];
    int code = needle_complete(argv[4], 256, out, (int)sizeof(out));
    if (code < 0) { fprintf(stderr, "needle_complete failed (%d)\n", code); return 1; }

    printf("{\"question\": \"%s\", \"engine_output\": \"%s\"}\n", argv[4], out);
    free(weights);
    free(tools);
    return out[0] == '\0' ? 3 : 0;
}

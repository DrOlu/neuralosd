/*
 * needle.h — the C ABI of libneedle3 (Needle 3 / the 121M on-device engine).
 *
 * This header documents the ABI that `libneedle3.dylib` / `libneedle3.so`
 * already exports. It is the embed point for hosts that want the model
 * without the Python runtime.
 *
 * The library is NOT thread-safe across instances: init one generation,
 * use it, reset or load a new archive. The Python wrapper serialises
 * inference for that reason.
 *
 * Generated from `needle/_worker.py` and `needle/__init__.py`.
 * Keep in sync when the engine ABI changes.
 */
#ifndef NEEDLE_H
#define NEEDLE_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/*
 * Bind a library handle to a Needle generation (2 or 3) and bind the
 * function pointers. Returns 0 on success.
 *
 * The Python wrapper does this automatically from the package directory.
 */
int needle_bind(const char *library_path, int generation);

/*
 * Load model weights from a .cact archive (already read into memory).
 * Returns 0 on success, < 0 on failure.
 *
 * `weights` is the raw bytes of needle3.cact (about 34 MB).
 * Call needle_init after needle_load.
 */
int needle_load(const void *weights, uint64_t len);

/*
 * Initialise the engine with a system prompt, a JSON tool list, and an
 * optional tool-index path. Returns the number of prefix tokens consumed,
 * or < 0 on failure.
 *
 * Call after needle_load (or standalone if weights were already loaded).
 */
int needle_init(const char *system, const char *tools_json,
                const char *index_path);

/*
 * Complete `text` into `out` (caller-allocated, `out_size` bytes).
 * `max_new_tokens` bounds generation.
 * Returns 0 on success, < 0 on failure. `out` is NUL-terminated UTF-8.
 */
int needle_complete(const char *text, int max_new_tokens,
                    char *out, int out_size);

/*
 * Embed `text` into `out` (caller-allocated float array).
 * Call once with out=NULL, dim=0 to query the dimension, then again with
 * an allocated buffer. Returns the dimension, or < 0 on failure.
 * Needle generation 3 only.
 */
int needle_embed(const char *text, float *out, int dim);

/* Reset engine KV / state. */
void needle_reset(void);

/* Last engine error as a NUL-terminated string, or NULL. */
const char *needle_last_error(void);

#ifdef __cplusplus
}
#endif

#endif /* NEEDLE_H */

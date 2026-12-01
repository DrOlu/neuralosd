# Embedding the neuralOS brainbox — "sqlite mode"

Drop the 121M deterministic engine into any app that can call a C ABI:
**1.3 MB** engine library + **35 MB** weights + a JSON tool menu. No
server, no Python, no network. Ask in natural language; the model picks
the tool and fills the arguments; **your app executes the tool** (that's
the whole security model — the engine can do nothing but select).

## The five calls (the entire ABI)

```c
int needle_load(const void *weights, uint64_t len);                     // feed needle3.cact
int needle_init(const char *system, const char *tools_json,
                const char *index_path);                                // returns prefix tokens
int needle_complete(const char *text, int max_tokens,
                    char *out, int out_len);                            // ask; answer lands in out
int needle_embed(const char *text, float *out, int dim);                // call dim=0 for the size
void needle_reset(void);
```

Not thread-safe across instances — one generation at a time; serialise
`needle_complete` / `needle_embed` (a mutex is enough).

## Runnable examples (all in this directory)

| File | Language | Deps |
|---|---|---|
| `ask_ctypes.py` | Python | stdlib only |
| `ask.c` | C | libc + dlopen |
| `ask.go` | Go | cgo |
| `ask.rs` | Rust | `libloading` |
| `ask_deno.ts` | TS/Deno (and Node via koffi, same five calls) | none |

```bash
python3 ask_ctypes.py ./libneedle3.so ./needle3.cact ./tools.menu.json "how many tools"
./ask ./libneedle3.dylib ./needle3.cact ./tools.menu.json "count tools"
```

## Where the artifacts come from

Every repo release ships **embed bundles**: `neuralosd-embed-<platform>.tar.gz`
containing `libneedle3.{so,dylib,dll}`, `needle3.cact`, `needle.h`,
these examples, and SHA256SUMS — assembled and **smoke-verified per
platform** by `.github/workflows/build-embed-bundle.yml`.

## Bigger apps: don't hand-roll the loop

The engine only *selects*. A real assistant needs the retrieval + refusal
gate + audit + execution loop. That's what `neuralosd` itself adds around
this engine:

- full runtime in-process: `pip install neuralosd`, then
  `from neuralosd_sdk import ...` / `neuralosd serve` (HTTP or unix-socket)
- C client (`clients/c`), JS client (`clients/javascript`) — sqlite-style
  handles over a local `neuralosd serve`

Embed the engine when you want one deterministic selector inside your
process; embed `neuralosd serve` + a client when you want the full
question-answering pipeline with the gate and audit trail.

# Embedding neuralOSd — the brainbox inside your app

neuralOSd embeds the way curl and sqlite embed: as artifacts you drop into
any application — web, desktop, server — so the app itself can answer
questions in natural language, offline, deterministically. This page is
the hands-on guide. For the strategy and upstream roadmap (iOS, Android,
WASM), read the [embed blueprint](embed-blueprint.md).

## Pick your layer

| Layer | You get | Cost | Best for |
|---|---|---|---|
| **1 · Engine** | the 121M selector only: question in → tool + arguments out. **Your code executes the tools** | 1.3 MB lib + 35 MB weights, five C calls, no runtime | apps that want a deterministic brain with their own tool implementations |
| **2 · SDK** | the full pipeline in-process: retrieval, refusal gate, audit, execution | `pip install neuralosd` | Python products |
| **3 · Server + client** | the full pipeline in a sidecar process; sqlite-style client handles | zero-dep clients (C, JS, Python) | anything that can spawn a process — Electron, Tauri, Go, Rust, C#, JVM |
| **4 · Single-file binary** | `neuralosd-<platform>` as a self-contained sidecar — no Python on the host | one curl | distribution to machines you don't control |

## Layer 1 — the engine, five calls, any language

Download the embed bundle from any release
(`neuralosd-embed-<platform>.tar.gz`; verify `SHA256SUMS`), then:

```c
int   needle_load(const void *weights, uint64_t len);
int   needle_init(const char *system, const char *tools_json, const char *index_path);
int   needle_complete(const char *text, int max_tokens, char *out, int out_len);
int   needle_embed(const char *text, float *out, int dim);   /* dim=0 → returns size */
void  needle_reset(void);
```

Runnable, complete programs live in
[`examples/embed/`](https://github.com/DrOlu/neuralosd/tree/main/examples/embed):

- [ask.c](https://github.com/DrOlu/neuralosd/blob/main/examples/embed/ask.c) — libc + dlopen
- [ask_ctypes.py](https://github.com/DrOlu/neuralosd/blob/main/examples/embed/ask_ctypes.py) — Python stdlib
- [ask.go](https://github.com/DrOlu/neuralosd/blob/main/examples/embed/ask.go) — cgo
- [ask.rs](https://github.com/DrOlu/neuralosd/blob/main/examples/embed/ask.rs) — Rust + libloading
- [ask_deno.ts](https://github.com/DrOlu/neuralosd/blob/main/examples/embed/ask_deno.ts) — Deno FFI (Node via koffi: same five calls)

The model output is a JSON tool call:

```json
{"function_calls": [{"name": "count_tools", "arguments": {}}],
 "reasoning": "count_tools tool has no required parameters",
 "confidence": 0.83}
```

Your app executes `count_tools`, feeds the result back (or answers
directly), and stays in charge of everything that can touch the world.

### The rules that keep embedding safe

1. **The engine cannot execute anything** — it only selects. Never expose
   execution through a binding.
2. **Not thread-safe across instances** — one generation at a time;
   serialise `needle_complete` / `needle_embed` with a mutex.
3. **Pin the weights** — every bundle ships `SHA256SUMS`; verify before
   load and log the hash with each answer. Same question + same menu +
   same weights ⇒ same selection.
4. **Version the menu** — tools live in a `tools.json` you control;
   change it like an API, not a vibe.

## Layer 2 — Python SDK, full pipeline in-process

```python
from neuralosd_sdk import NeuralOSDClient   # or import neuralosd for the runtime
```

See [SDK](sdk.md) for the complete tour — the gate, the audit trail and
the honest-refusal contract are all included, in-process, no server.

## Layer 3 — server + zero-dependency clients

```bash
neuralosd serve --instance-dir ./my-instance --unix-socket /tmp/nosd.sock
```

```c
nosd *db = nosd_open_unix("/tmp/nosd.sock", "token");
char *json = nosd_ask(db, "how many open incidents");
```

- C: [`clients/c`](https://github.com/DrOlu/neuralosd/tree/main/clients/c) — POSIX, no deps, one handle per thread
- JS: [`clients/javascript/neuralosd-client.mjs`](https://github.com/DrOlu/neuralosd/blob/main/clients/javascript/neuralosd-client.mjs) — zero-dep ESM
- Python: `neuralosd_sdk` (ships in the wheel)

## Layer 4 — single-file sidecar

```bash
curl -L -o neuralosd https://github.com/DrOlu/neuralosd/releases/latest/download/neuralosd-linux-x64
chmod +x neuralosd
./neuralosd serve --instance-dir ./my-instance --port 8877 --auth-token "$TOKEN"
```

No Python required on the host (Nuitka-compiled; first run extracts once,
then starts in ~0.25 s). Electron and Tauri apps spawn exactly this and
talk to it with the JS client.

## Per app type

| App | Today | Path |
|---|---|---|
| Python service/app | Layer 2 in-process | — |
| Go / Rust / C# / C++ / JVM | Layer 1 (embed bundle) or Layer 3/4 | — |
| Electron / Tauri desktop | Layer 4 sidecar + JS client | — |
| Web (server-side) | Layer 3/4 next to your app | — |
| Mobile (iOS/Android) | thin client → your neuralosd instance over HTTPS | in-process once upstream ships mobile engine builds — see [blueprint](embed-blueprint.md) |
| Browser | thin client today | WASM package after upstream lands |

## Where to go next

- [Embed blueprint](embed-blueprint.md) — the four-tier plan, upstream asks, and what ships when
- [Changelog 3.9.0](changelog.md) — what landed
- [`build-embed-bundle.yml`](https://github.com/DrOlu/neuralosd/blob/main/.github/workflows/build-embed-bundle.yml) — how bundles are assembled and smoke-verified per platform before every release

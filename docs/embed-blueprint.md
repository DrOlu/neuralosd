# Blueprint: neuralOS as an embeddable "brainbox" (the curl/sqlite model)

**Question:** can neuralosd live *inside* other apps (web, desktop, mobile)
the way curl/sqlite embed everywhere — a deterministic natural-language
brainbox in every application?

**Answer: yes — and the hard part already exists.** The engine is a 121M
2-bit model with a **1.3 MB C ABI library** (`libneedle3`) and **35 MB
weights** (`needle3.cact`), already exported behind five C calls and
shipped inside every `neuralos` wheel. What was missing is packaging,
per-platform verification, and host examples — this repo now ships all
three (see `examples/embed/` and `build-embed-bundle.yml`).

## Tier 0 — exists today (desktop · server · any C-ABI host)

| Vehicle | Reach | Status |
|---|---|---|
| `libneedle3` + `needle.h` + weights | any language that can call C: C/C++, Python (ctypes), Go (cgo), Rust (libloading), C# (P/Invoke), Swift/Obj-C (macOS), Zig, Nim, Deno FFI, Node (koffi) | ✅ shipped; examples + CI-verified embed bundles |
| `pip install neuralosd` / `import neuralosd_sdk` | Python apps embed the FULL pipeline (retrieval, refusal gate, audit, execution) in-process | ✅ shipped |
| `neuralosd serve` + `clients/c` (libnosd) / `clients/javascript` | sqlite-style: open handle → ask → free, over TCP or unix socket, zero-dep | ✅ shipped (POSIX; Windows client TODO) |
| Nuitka single-file binaries (`neuralosd-<platform>`) | apps embed by *spawning* a sidecar — Tauri/Electron/Go/Rust apps already do this | ✅ shipped, 4 platforms (macOS arm64-only) |

The embed contract is deterministic and versioned: menu (`needle_menu.json`)
+ refusal gate (`GATE_VERSION 1`) + fixed weights (hash-pinned in every
bundle). Same question + same menu + same weights ⇒ same selection.

## Tier 1 — this repo, now (Phase 1 = DONE in `build-embed-bundle.yml`)

1. **Embed bundles on every release** — `neuralosd-embed-<platform>.tar.gz`
   = `libneedle3.{dylib,so,dll}` + `needle3.cact` + `needle.h` + runnable
   host examples (C, Python, Go, Rust, Deno/TS) + `SHA256SUMS`.
2. **CI smoke verification per platform** — the workflow runs the ctypes
   example against the extracted engine on every runner before shipping.
3. **Weight-hash pinning** — hosts verify `needle3.cact` against the bundle
   checksum; deterministic behavior is pinned to a weight hash, not a
   version string.

## Tier 2 — upstream engine builds (blockers are build targets, not science)

`libneedle3` ships today for mac-arm64, linux-x64, linux-arm64, win-x64.
True everywhere-embedding needs the engine recompiled for:

| Target | Where | Effort | Interim |
|---|---|---|---|
| **iOS** (arm64 static lib / XCFramework) | upstream neuralos/cactus source | medium (no JIT constraints; pure CPU inference is App-Store-safe) | none — needs upstream |
| **Android** (JNI + AAR) | upstream source + NDK | medium | none — needs upstream |
| **Web WASM** (`sql.js` moment) | upstream source → wasm32 + SIMD | medium-high (weights streaming/IndexedDB) | none in-browser; Wasm on server via wasmtime possible upstream |
| Intel-mac wheel | upstream | trivial | none — no Intel-macOS binary is built (macOS is arm64-only) |

**The ask to upstream:** publish `libneedle3` build targets
(ios-arm64, android-{arm64,x86_64}, wasm32) + the engine source (or a
build container). Everything in this repo (bundles, examples, clients)
absorbs new targets with zero code change — the workflow matrix grows rows.

## Tier 3 — app-framework shells (small, mechanical, after Tier 2)

- **Swift Package** wrapping the iOS XCFramework → iOS/macOS native apps
- **Kotlin AAR** (JNI) → Android apps
- **Capacitor / React Native / Flutter plugins** wrapping the bindings →
  cross-platform mobile with one `brain.ask("...")` API
- **npm WASM package** (`neuralos-web`) → browsers, once wasm32 lands

## Recommended embedding pattern per app type

| App type | Pattern today |
|---|---|
| Python app/service | `pip install neuralosd` → in-process SDK (full pipeline) |
| Go/Rust/C#/C++ app | embed bundle → call the five C functions (selector) + your own tool executors |
| Electron/Tauri desktop | spawn `neuralosd-<platform>` single-file as a sidecar, talk to `serve` via the JS client (full pipeline, no native build config) |
| Server-side web (Node/Next/Rails/Django) | sidecar + client, or libneedle3 in-process |
| Mobile (today) | thin client → your neuralosd instance over HTTPS (deterministic, gated); in-process waits on Tier 2 |
| Browser | remote instance today; WASM when upstream lands |

## Guardrails that make "brainbox in every app" safe

- The engine **cannot execute anything** — it only selects; hosts execute.
  Keep it that way in every binding.
- Ship the refusal gate with the selector loop: `GATE_VERSION 1` envelope
  semantics (exit 0 answered / 2 refused, `refusal_reason` bare token) are
  the contract SuperAgent/neuralOSd already share.
- Pin and log `weights_sha256`, `menu_version`, `gate_version` on every
  ask (the audit trail already does this server-side; repeat it in hosts).
- One generation per process (or serialise) — the ABI is not re-entrant.

## Plan of record

1. ✅ Phase 1: bundles + examples + CI verification (this PR)
2. Phase 2: Windows libnosd client; npm package that bundles the
   embed artifacts for Node hosts (`neuralosd-embed` npm)
3. Phase 3: upstream ask for iOS/Android/wasm32 engine targets
4. Phase 4: Swift/Kotlin/RN/Capacitor/Flutter shells
5. Phase 5: `neuralos-web` WASM package

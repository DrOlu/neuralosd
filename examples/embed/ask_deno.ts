// ask_deno.ts — embed the 121M neuralOS engine with ZERO dependencies
// (Deno's stdlib FFI). Also works from Node 22+ via process.dlopen-style
// modules (koffi) with the same five calls.
//
//   deno run --allow-read --allow-ffi ask_deno.ts \
//     <libneedle3.so|dylib> <needle3.cact> <menu.json> "question"
//
// The engine is NOT thread-safe across instances: one generation at a time.
import { readTextFile, readFile } from "node:fs";

const [, , libPath, weightsPath, menuPath, question] = process.argv;
if (!question) {
  console.error(
    "usage: deno run --allow-read --allow-ffi ask_deno.ts <lib> <weights> <menu> \"question\"");
  Deno.exit(2);
}

const lib = Deno.dlopen(libPath, {
  needle_load: { parameters: ["buffer", "u64"], result: "i32" },
  needle_init: { parameters: ["buffer", "buffer", "buffer"], result: "i32" },
  needle_complete: { parameters: ["buffer", "i32", "buffer", "i32"], result: "i32" },
});

const weights = await readFile(weightsPath);
if (lib.symbols.needle_load(weights, BigInt(weights.length)) < 0) {
  console.error("needle_load failed");
  Deno.exit(1);
}
const system = new TextEncoder().encode(
  "You are an embedded assistant. Pick the ONE best tool for the request and answer from its result.\0");
const tools = new TextEncoder().encode(`${await readTextFile(menuPath)}\0`);
const prefix = lib.symbols.needle_init(system, tools, null);
if (prefix < 0) {
  console.error(`needle_init failed (${prefix})`);
  Deno.exit(1);
}

const out = new Uint8Array(65536);
const q = new TextEncoder().encode(`${question}\0`);
const rc = lib.symbols.needle_complete(q, 256, out, out.length);
if (rc < 0) {
  console.error(`needle_complete failed (${rc})`);
  Deno.exit(1);
}
const text = new TextDecoder().decode(out.subarray(0, out.indexOf(0)));
console.log(JSON.stringify({ question, engine_output: text }, null, 1));
Deno.exit(text.trim() ? 0 : 3);

// ask.rs — embed the 121M neuralOS engine in Rust via libloading (no link-time dep).
//
//   cargo add libloading
//   cargo run --release -- <libneedle3> <needle3.cact> <menu.json> "question"
//
// The engine is NOT thread-safe across instances: one generation at a time.
use libloading::{Library, Symbol};
use std::env;

type LoadFn = unsafe extern "C" fn(*const u8, u64) -> i32;
type InitFn = unsafe extern "C" fn(*const u8, *const u8, *const u8) -> i32;
type CompleteFn = unsafe extern "C" fn(*const u8, i32, *mut u8, i32) -> i32;

fn read(path: &str) -> Vec<u8> {
    std::fs::read(path).unwrap_or_else(|e| {
        eprintln!("{e}");
        std::process::exit(1);
    })
}

fn main() {
    let args: Vec<String> = env::args().collect();
    if args.len() < 5 {
        eprintln!("usage: ask <libneedle3> <needle3.cact> <menu.json> \"question\"");
        std::process::exit(2);
    }
    unsafe {
        let lib = Library::new(&args[1]).expect("dlopen");
        let needle_load: Symbol<LoadFn> = lib.get(b"needle_load").expect("sym load");
        let needle_init: Symbol<InitFn> = lib.get(b"needle_init").expect("sym init");
        let needle_complete: Symbol<CompleteFn> =
            lib.get(b"needle_complete").expect("sym complete");

        let weights = read(&args[2]);
        let tools = read(&args[3]);
        if needle_load(weights.as_ptr(), weights.len() as u64) < 0 {
            eprintln!("needle_load failed");
            std::process::exit(1);
        }
        let system =
            b"You are an embedded assistant. Pick the ONE best tool for the request and answer from its result.\0";
        let tools_cz = [tools.as_slice(), b"\0"].concat();
        let prefix = needle_init(system.as_ptr(), tools_cz.as_ptr(), std::ptr::null());
        if prefix < 0 {
            eprintln!("needle_init failed ({prefix})");
            std::process::exit(1);
        }
        let question = [args[4].as_bytes(), b"\0"].concat();
        let mut out = vec![0u8; 65536];
        let rc = needle_complete(question.as_ptr(), 256, out.as_mut_ptr(), out.len() as i32);
        if rc < 0 {
            eprintln!("needle_complete failed ({rc})");
            std::process::exit(1);
        }
        let text = String::from_utf8_lossy(&out[..out.iter().position(|&b| b == 0).unwrap_or(0)]);
        println!("{{\"question\": {:?}, \"engine_output\": {:?}}}", args[4], text);
    }
}

// ask.go — embed the 121M neuralOS engine in a Go program via cgo.
//
//	go build -o ask ask.go
//	./ask <libneedle3.so|dylib> <needle3.cact> <menu.json> "question"
//
// The engine is NOT thread-safe across instances: one generation at a time
// (guard with a mutex if you ask from multiple goroutines).
package main

/*
#cgo LDFLAGS: -ldl
#include <stdlib.h>
#include <dlfcn.h>
typedef int (*load_fn)(const void*, unsigned long long);
typedef int (*init_fn)(const char*, const char*, const char*);
typedef int (*complete_fn)(const char*, int, char*, int);
static void* open_lib(const char* p) { return dlopen(p, RTLD_NOW | RTLD_LOCAL); }
static void* sym(void* lib, const char* n) { return dlsym(lib, n); }
*/
import "C"

import (
	"fmt"
	"os"
	"unsafe"
)

func readFile(path string) []byte {
	data, err := os.ReadFile(path)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	return data
}

func main() {
	if len(os.Args) < 5 {
		fmt.Fprintf(os.Stderr, "usage: %s <libneedle3> <needle3.cact> <menu.json> \"question\"\n", os.Args[0])
		os.Exit(2)
	}
	libPath := C.CString(os.Args[1])
	defer C.free(unsafe.Pointer(libPath))
	lib := C.open_lib(libPath)
	if lib == nil {
		fmt.Fprintln(os.Stderr, "dlopen failed")
		os.Exit(1)
	}
	needleLoad := C.sym(lib, C.CString("needle_load"))
	needleInit := C.sym(lib, C.CString("needle_init"))
	needleComplete := C.sym(lib, C.CString("needle_complete"))

	weights := readFile(os.Args[2])
	tools := readFile(os.Args[3])
	wBuf := C.CBytes(weights)
	defer C.free(wBuf)
	tBuf := C.CString(string(tools))
	defer C.free(unsafe.Pointer(tBuf))

	loadFn := C.load_fn(needleLoad)
	if int(loadFn(wBuf, C.ulonglong(len(weights)))) < 0 {
		fmt.Fprintln(os.Stderr, "needle_load failed")
		os.Exit(1)
	}
	system := C.CString("You are an embedded assistant. Pick the ONE best tool for the request and answer from its result.")
	defer C.free(unsafe.Pointer(system))
	initFn := C.init_fn(needleInit)
	if rc := int(initFn(system, tBuf, nil)); rc < 0 {
		fmt.Fprintf(os.Stderr, "needle_init failed (%d)\n", rc)
		os.Exit(1)
	}

	question := C.CString(os.Args[4])
	defer C.free(unsafe.Pointer(question))
	out := make([]C.char, 65536)
	completeFn := C.complete_fn(needleComplete)
	rc := int(completeFn(question, 256, &out[0], C.int(len(out))))
	if rc < 0 {
		fmt.Fprintf(os.Stderr, "needle_complete failed (%d)\n", rc)
		os.Exit(1)
	}
	fmt.Printf("{\"question\": %q, \"engine_output\": %q}\n", os.Args[4], C.GoString(&out[0]))
}

//go:build ubique_small_buffer

package proc

// defaultBufferBytes in a test build (go build -tags ubique_small_buffer): 64 KiB, so
// that a test can page past the buffer limit without writing 8 MiB. The hub's tests
// build such an agent; a release build never has this tag.
const defaultBufferBytes = 64 << 10

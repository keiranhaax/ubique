//go:build !ubique_small_buffer

package proc

// defaultBufferBytes is how much output a session keeps: its last 8 MiB.
const defaultBufferBytes = 8 << 20

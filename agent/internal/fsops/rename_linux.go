//go:build linux

package fsops

import (
	"os"

	"golang.org/x/sys/unix"
)

// renameNoReplace renames src to dst in one step that fails with EEXIST when dst exists.
func renameNoReplace(src, dst string) error {
	if err := unix.Renameat2(unix.AT_FDCWD, src, unix.AT_FDCWD, dst, unix.RENAME_NOREPLACE); err != nil {
		return &os.LinkError{Op: "rename", Old: src, New: dst, Err: err}
	}
	return nil
}

//go:build !linux && !darwin

package fsops

import (
	"errors"
	"os"
)

// renameNoReplace has no atomic form here; Move falls back to a check then a rename.
func renameNoReplace(src, dst string) error {
	return &os.LinkError{Op: "rename", Old: src, New: dst, Err: errors.ErrUnsupported}
}

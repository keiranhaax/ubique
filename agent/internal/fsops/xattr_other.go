//go:build !linux && !darwin

package fsops

import (
	"errors"
	"os"
)

// copyXattrs cannot see extended attributes on this OS, so a rewrite writes into the
// existing file rather than risk replacing it without them.
func copyXattrs(string, *os.File) error {
	return errors.ErrUnsupported
}

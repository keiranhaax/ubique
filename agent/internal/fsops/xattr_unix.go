//go:build linux || darwin

package fsops

import (
	"bytes"
	"errors"
	"fmt"
	"os"
	"slices"
	"strings"

	"golang.org/x/sys/unix"
)

// copyXattrs copies every extended attribute of the file at path onto dst, then checks
// that dst has exactly those names: a new file can get attributes of its own, such as
// the access list a directory's default list gives it on Linux. Access lists go last:
// once one is set, it may deny this user the write that setting the rest needs.
func copyXattrs(path string, dst *os.File) error {
	names, err := xattrNames(func(buf []byte) (int, error) { return unix.Llistxattr(path, buf) })
	if err != nil {
		return err
	}
	for _, name := range aclLast(names) {
		if err := copyXattr(path, name, dst); err != nil {
			return err
		}
	}
	got, err := xattrNames(func(buf []byte) (int, error) { return unix.Flistxattr(int(dst.Fd()), buf) })
	if err != nil {
		return err
	}
	if !sameNames(got, names) {
		return fmt.Errorf("the replacement has extended attributes %q, the file %q", got, names)
	}
	return nil
}

func copyXattr(path, name string, dst *os.File) error {
	value, err := xattrValue(path, name)
	if err != nil {
		return fmt.Errorf("read %s: %w", name, err)
	}
	if err := unix.Fsetxattr(int(dst.Fd()), name, value, 0); err != nil {
		return fmt.Errorf("set %s: %w", name, err)
	}
	return nil
}

// xattrNames lists attribute names with list, which fills buf or, given none, returns the
// size it needs. A filesystem without extended attributes has none.
func xattrNames(list func([]byte) (int, error)) ([]string, error) {
	size, err := list(nil)
	if err != nil || size == 0 {
		return nil, ignoreUnsupported(err)
	}
	buf := make([]byte, size)
	n, err := list(buf)
	if err != nil {
		return nil, err
	}
	return splitNames(buf[:n]), nil
}

func ignoreUnsupported(err error) error {
	if errors.Is(err, unix.ENOTSUP) || errors.Is(err, unix.EOPNOTSUPP) {
		return nil
	}
	return err
}

func xattrValue(path, name string) ([]byte, error) {
	size, err := unix.Lgetxattr(path, name, nil)
	if err != nil {
		return nil, err
	}
	buf := make([]byte, size)
	n, err := unix.Lgetxattr(path, name, buf)
	if err != nil {
		return nil, err
	}
	return buf[:n], nil
}

// splitNames splits the NUL-terminated names a list call returns.
func splitNames(buf []byte) []string {
	var names []string
	for _, name := range bytes.Split(buf, []byte{0}) {
		if len(name) > 0 {
			names = append(names, string(name))
		}
	}
	return names
}

// aclLast orders names with Linux's POSIX access lists after every other attribute.
func aclLast(names []string) []string {
	out := slices.Clone(names)
	slices.SortStableFunc(out, func(a, b string) int { return isACL(a) - isACL(b) })
	return out
}

func isACL(name string) int {
	if strings.HasPrefix(name, "system.posix_acl_") {
		return 1
	}
	return 0
}

func sameNames(a, b []string) bool {
	a, b = slices.Clone(a), slices.Clone(b)
	slices.Sort(a)
	slices.Sort(b)
	return slices.Equal(a, b)
}

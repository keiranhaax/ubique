//go:build linux

package fsops

import (
	"bytes"
	"encoding/binary"
	"errors"
	"path/filepath"
	"testing"

	"golang.org/x/sys/unix"
)

// aclEntry is one entry of a POSIX access list as Linux stores it in an extended attribute.
type aclEntry struct {
	tag, perm uint16
	id        uint32
}

const (
	aclUserObj  = 0x01
	aclUser     = 0x02
	aclGroupObj = 0x04
	aclMask     = 0x10
	aclOther    = 0x20
	aclNoID     = 0xFFFFFFFF
)

// aclValue packs entries, which must be in the kernel's order, into the attribute's value.
func aclValue(entries ...aclEntry) []byte {
	var b bytes.Buffer
	_ = binary.Write(&b, binary.LittleEndian, uint32(2))
	for _, e := range entries {
		_ = binary.Write(&b, binary.LittleEndian, e)
	}
	return b.Bytes()
}

// namedUserACL grants the owner rw, another user (nobody) r, the group r, others nothing.
func namedUserACL(rwx uint16) []byte {
	return aclValue(
		aclEntry{aclUserObj, rwx, aclNoID},
		aclEntry{aclUser, 4, 65534},
		aclEntry{aclGroupObj, 4, aclNoID},
		aclEntry{aclMask, 4, aclNoID},
		aclEntry{aclOther, 0, aclNoID},
	)
}

func setACL(t *testing.T, p, name string, value []byte) {
	t.Helper()
	if err := unix.Setxattr(p, name, value, 0); errors.Is(err, unix.EOPNOTSUPP) {
		t.Skipf("the filesystem of %s has no POSIX access lists", p)
	} else if err != nil {
		t.Fatalf("set %s on %s: %v", name, p, err)
	}
}

func TestARewriteKeepsAPosixAccessList(t *testing.T) {
	for _, rw := range rewriters {
		t.Run(rw.name, func(t *testing.T) {
			p := tempFile(t, "acl.txt", "old\n")
			setACL(t, p, "system.posix_acl_access", namedUserACL(6))
			before, err := getXattr(p, "system.posix_acl_access")
			if err != nil {
				t.Fatal(err)
			}
			mode, ino := statOf(t, p).Mode, statOf(t, p).Ino
			if err := rw.run(p, "old\n", "new\n"); err != nil {
				t.Fatal(err)
			}
			after, err := getXattr(p, "system.posix_acl_access")
			if err != nil || !bytes.Equal(after, before) || statOf(t, p).Mode != mode || read(t, p) != "new\n" {
				t.Fatalf("access list %x (was %x, %v), mode %o (was %o), content %q",
					after, before, err, statOf(t, p).Mode, mode, read(t, p))
			}
			if statOf(t, p).Ino == ino {
				t.Fatal("the file was written in place: the access list should have been copied to a replacement")
			}
		})
	}
}

// A new file in a directory with a default access list gets an access list of its own.
// A file made before the directory had one must not gain it through a rewrite.
func TestARewriteDoesNotGiveTheFileTheDirectorysDefaultAccessList(t *testing.T) {
	for _, rw := range rewriters {
		t.Run(rw.name, func(t *testing.T) {
			p := tempFile(t, "plain.txt", "old\n")
			setACL(t, filepath.Dir(p), "system.posix_acl_default", namedUserACL(7))
			mode := statOf(t, p).Mode
			if err := rw.run(p, "old\n", "new\n"); err != nil {
				t.Fatal(err)
			}
			if got, err := getXattr(p, "system.posix_acl_access"); !errors.Is(err, unix.ENODATA) {
				t.Fatalf("the file gained an access list %x (%v)", got, err)
			}
			if statOf(t, p).Mode != mode || read(t, p) != "new\n" {
				t.Fatalf("mode %o (was %o), content %q", statOf(t, p).Mode, mode, read(t, p))
			}
			if names := entryNames(t, filepath.Dir(p)); len(names) != 1 {
				t.Fatalf("leftover files: %v", names)
			}
		})
	}
}

//go:build linux || darwin

package fsops

import (
	"bytes"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"

	"golang.org/x/sys/unix"
)

// testXattrs are the extended attributes a rewrite must keep: a user attribute on both
// systems and, on macOS, the quarantine flag and Finder tags.
func testXattrs() map[string][]byte {
	attrs := map[string][]byte{"user.ubique-test": []byte("kept")}
	if runtime.GOOS == "darwin" {
		attrs["com.apple.quarantine"] = []byte("0081;656e0000;Safari;")
		attrs["com.apple.metadata:_kMDItemUserTags"] = []byte("bplist00\xa1\x01UBlue\n6\x08\x0a")
	}
	return attrs
}

// setXattrs gives p the attributes, or skips the test where the filesystem keeps none
// (some tmpfs mounts refuse user attributes).
func setXattrs(t *testing.T, p string, attrs map[string][]byte) {
	t.Helper()
	for name, value := range attrs {
		err := unix.Setxattr(p, name, value, 0)
		if errors.Is(err, unix.ENOTSUP) || errors.Is(err, unix.EOPNOTSUPP) || (runtime.GOOS == "linux" && errors.Is(err, unix.EPERM)) {
			t.Skipf("the filesystem of %s keeps no extended attribute %s: %v", filepath.Dir(p), name, err)
		}
		if err != nil {
			t.Fatalf("set %s: %v", name, err)
		}
	}
}

func getXattr(p, name string) ([]byte, error) {
	buf := make([]byte, 64<<10)
	n, err := unix.Lgetxattr(p, name, buf)
	if err != nil {
		return nil, err
	}
	return buf[:n], nil
}

func assertXattrs(t *testing.T, p string, attrs map[string][]byte) {
	t.Helper()
	for name, want := range attrs {
		if got, err := getXattr(p, name); err != nil || !bytes.Equal(got, want) {
			t.Errorf("%s = %q (%v), want %q", name, got, err, want)
		}
	}
}

func TestARewriteKeepsExtendedAttributes(t *testing.T) {
	for _, rw := range rewriters {
		for _, linked := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/hard-linked=%v", rw.name, linked), func(t *testing.T) {
				p := tempFile(t, "attrs.txt", "old\n")
				if linked {
					mustLink(t, p, p+".link")
				}
				attrs := testXattrs()
				setXattrs(t, p, attrs)
				ino := statOf(t, p).Ino
				if err := rw.run(p, "old\n", "new\n"); err != nil {
					t.Fatal(err)
				}
				if read(t, p) != "new\n" {
					t.Fatalf("content %q", read(t, p))
				}
				assertXattrs(t, p, attrs)
				// A file with one name is still replaced whole, its attributes copied first.
				if replaced := statOf(t, p).Ino != ino; replaced == linked {
					t.Fatalf("replaced = %v for a file with a second link = %v", replaced, linked)
				}
			})
		}
	}
}

func TestXattrNamesAreSplitAndAccessListsGoLast(t *testing.T) {
	names := splitNames([]byte("system.posix_acl_access\x00user.a\x00system.posix_acl_default\x00user.b\x00"))
	want := []string{"user.a", "user.b", "system.posix_acl_access", "system.posix_acl_default"}
	if got := aclLast(names); !slices.Equal(got, want) {
		t.Fatalf("aclLast(%q) = %q, want %q", names, got, want)
	}
	if !sameNames(names, want) || sameNames(names, want[:3]) || sameNames([]string{"a", "b"}, []string{"a", "c"}) {
		t.Fatal("sameNames compares sets of names")
	}
	if splitNames(nil) != nil {
		t.Fatal("no names from an empty list")
	}
}

func TestXattrNamesOnFilesystemsWithoutThemAndOnErrors(t *testing.T) {
	answer := func(size int, err error) func([]byte) (int, error) {
		return func([]byte) (int, error) { return size, err }
	}
	for _, unsupported := range []error{unix.ENOTSUP, unix.EOPNOTSUPP} {
		if names, err := xattrNames(answer(0, unsupported)); names != nil || err != nil {
			t.Errorf("%v: names %q err %v, want none", unsupported, names, err)
		}
	}
	if _, err := xattrNames(answer(0, unix.EIO)); !errors.Is(err, unix.EIO) {
		t.Errorf("an I/O error: %v", err)
	}
	calls := 0
	grown := func(buf []byte) (int, error) {
		if calls++; buf == nil {
			return 4, nil
		}
		return 0, unix.ERANGE
	}
	if _, err := xattrNames(grown); !errors.Is(err, unix.ERANGE) || calls != 2 {
		t.Errorf("a list that grew between the calls: %v after %d calls", err, calls)
	}
}

// A replacement that cannot take an attribute is not renamed over the file.
func TestCopyXattrsFailsWhenTheReplacementRefusesAnAttribute(t *testing.T) {
	p := tempFile(t, "attrs.txt", "x")
	setXattrs(t, p, map[string][]byte{"user.ubique-test": []byte("kept")})
	closed, err := os.CreateTemp(t.TempDir(), "closed")
	if err != nil {
		t.Fatal(err)
	}
	closed.Close()
	// The attribute refused first need not be ours: macOS gives every new file com.apple.provenance.
	if err := copyXattrs(p, closed); !errors.Is(err, unix.EBADF) || !strings.Contains(err.Error(), "set ") {
		t.Fatalf("err = %v", err)
	}
	if _, err := xattrValue(filepath.Join(t.TempDir(), "missing"), "user.x"); !errors.Is(err, unix.ENOENT) {
		t.Fatalf("a missing file: %v", err)
	}
}

// Opening a FIFO to write waits for a reader, and a rewrite used to replace it with a
// regular file: anything that is not a regular file is refused, without waiting.
func TestAWriteToAFifoIsRefusedAtOnce(t *testing.T) {
	for _, mode := range []string{"rewrite", "append"} {
		p := filepath.Join(t.TempDir(), "pipe")
		if err := unix.Mkfifo(p, 0o644); err != nil {
			t.Fatal(err)
		}
		done := make(chan error, 1)
		go func() {
			_, err := Write(p, []byte("x"), mode, "")
			done <- err
		}()
		select {
		case err := <-done:
			if err == nil || !strings.Contains(err.Error(), "is not a regular file") {
				t.Fatalf("%s: err = %v", mode, err)
			}
		case <-time.After(5 * time.Second):
			t.Fatalf("%s to a FIFO is still waiting after 5 s", mode)
		}
		if info, err := os.Lstat(p); err != nil || info.Mode()&os.ModeNamedPipe == 0 {
			t.Fatalf("%s: the FIFO is gone: %v %v", mode, info, err)
		}
	}
}

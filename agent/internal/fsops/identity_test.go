package fsops

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"syscall"
	"testing"
)

// The tests in this file check that a rewrite or an edit changes a file's content and
// nothing else: its links, owner, group and mode stay.

// rewriters are the two calls that rewrite a whole existing file: write_file's rewrite
// mode (here with ifMatch, as the hub sends it after a read) and edit_block. Each turns
// a file holding exactly old into one holding exactly replacement.
var rewriters = []struct {
	name string
	run  func(path, old, replacement string) error
}{
	{"write", func(p, old, replacement string) error {
		_, err := Write(p, []byte(replacement), "rewrite", sum(old))
		return err
	}},
	{"edit", func(p, old, replacement string) error {
		_, err := EditText(p, old, replacement, 1, "")
		return err
	}},
}

func statOf(t *testing.T, p string) *syscall.Stat_t {
	t.Helper()
	info, err := os.Stat(p)
	if err != nil {
		t.Fatal(err)
	}
	return info.Sys().(*syscall.Stat_t)
}

func mustLink(t *testing.T, oldname, newname string) {
	t.Helper()
	if err := os.Link(oldname, newname); err != nil {
		t.Fatal(err)
	}
}

func mustSymlink(t *testing.T, target, link string) {
	t.Helper()
	if err := os.Symlink(target, link); err != nil {
		t.Fatal(err)
	}
}

// assertSymlink fails unless link is still a symbolic link to target.
func assertSymlink(t *testing.T, link, target string) {
	t.Helper()
	info, err := os.Lstat(link)
	if err != nil || info.Mode()&fs.ModeSymlink == 0 {
		t.Fatalf("%s is no longer a symbolic link: %v %v", link, info, err)
	}
	if got, err := os.Readlink(link); err != nil || got != target {
		t.Fatalf("%s points to %q (%v), want %q", link, got, err, target)
	}
}

func TestARewriteKeepsEveryHardLink(t *testing.T) {
	for _, rw := range rewriters {
		t.Run(rw.name, func(t *testing.T) {
			dir := t.TempDir()
			a, b := filepath.Join(dir, "a.txt"), filepath.Join(dir, "b.txt")
			mustWrite(t, a, "old\n")
			mustLink(t, a, b)
			ino := statOf(t, a).Ino
			if err := rw.run(a, "old\n", "new\n"); err != nil {
				t.Fatal(err)
			}
			if read(t, b) != "new\n" {
				t.Fatalf("the other link holds %q", read(t, b))
			}
			if st := statOf(t, a); st.Ino != ino || st.Nlink != 2 || statOf(t, b).Ino != ino {
				t.Fatalf("inode %d (was %d), %d links", st.Ino, ino, st.Nlink)
			}
			if names := entryNames(t, dir); len(names) != 2 {
				t.Fatalf("leftover files: %v", names)
			}
		})
	}
}

// The hub writes Excel and DOCX files back as bytes with ifMatch.
func TestABinaryRewriteKeepsEveryHardLink(t *testing.T) {
	dir := t.TempDir()
	a, b := filepath.Join(dir, "book.xlsx"), filepath.Join(dir, "linked.xlsx")
	old, replacement := "PK\x03\x04\x00old\x00", "PK\x03\x04\x00new bytes\x00\xff"
	mustWrite(t, a, old)
	mustLink(t, a, b)
	ino := statOf(t, a).Ino
	res, err := Write(a, []byte(replacement), "rewrite", sum(old))
	if err != nil {
		t.Fatal(err)
	}
	if read(t, b) != replacement || statOf(t, b).Ino != ino || res.SHA256 != sum(replacement) {
		t.Fatalf("other link %q, inode %d (was %d), res %+v", read(t, b), statOf(t, b).Ino, ino, res)
	}
}

func TestAnAppendWritesIntoTheFileAndKeepsHardLinks(t *testing.T) {
	dir := t.TempDir()
	a, b := filepath.Join(dir, "a.log"), filepath.Join(dir, "b.log")
	mustWrite(t, a, "one\n")
	mustLink(t, a, b)
	ino := statOf(t, a).Ino
	if _, err := Write(a, []byte("two\n"), "append", ""); err != nil {
		t.Fatal(err)
	}
	if read(t, b) != "one\ntwo\n" || statOf(t, a).Ino != ino {
		t.Fatalf("other link %q, inode %d (was %d)", read(t, b), statOf(t, a).Ino, ino)
	}
}

func TestARewriteThroughASymlinkKeepsTheLink(t *testing.T) {
	for _, rw := range rewriters {
		t.Run(rw.name, func(t *testing.T) {
			dir := t.TempDir()
			target, link := filepath.Join(dir, "target.txt"), filepath.Join(dir, "link.txt")
			mustWrite(t, target, "old\n")
			mustSymlink(t, "target.txt", link)
			if err := rw.run(link, "old\n", "new\n"); err != nil {
				t.Fatal(err)
			}
			assertSymlink(t, link, "target.txt")
			if read(t, target) != "new\n" {
				t.Fatalf("the target holds %q", read(t, target))
			}
		})
	}
}

// A write through a link to nothing would replace the link with a regular file, or
// create the missing target: it is refused, as the agent's policy refuses such a path.
func TestAWriteThroughADanglingSymlinkIsRefused(t *testing.T) {
	for _, mode := range []string{"rewrite", "append"} {
		dir := t.TempDir()
		link := filepath.Join(dir, "link.txt")
		mustSymlink(t, "missing.txt", link)
		if _, err := Write(link, []byte("x"), mode, ""); err == nil {
			t.Fatalf("%s through a dangling link succeeded", mode)
		}
		assertSymlink(t, link, "missing.txt")
		if names := entryNames(t, dir); !slices.Equal(names, []string{"link.txt"}) {
			t.Fatalf("%s: entries %v", mode, names)
		}
	}
}

func TestAWriteThroughASymlinkToADirectoryIsRefused(t *testing.T) {
	dir := t.TempDir()
	sub, link := filepath.Join(dir, "sub"), filepath.Join(dir, "link")
	mustMkdir(t, sub)
	mustSymlink(t, "sub", link)
	if _, err := Write(link, []byte("x"), "rewrite", ""); err == nil || err.Error() != link+" is a directory" {
		t.Fatalf("err = %v", err)
	}
	assertSymlink(t, link, "sub")
}

// A file with one name, owned by this user, with nothing that cannot be copied, is still
// replaced in one atomic step: a new inode takes its place whole.
func TestAPlainRewriteIsStillAnAtomicReplace(t *testing.T) {
	for _, rw := range rewriters {
		t.Run(rw.name, func(t *testing.T) {
			p := tempFile(t, "plain.txt", "old\n")
			if err := os.Chmod(p, 0o640); err != nil {
				t.Fatal(err)
			}
			ino := statOf(t, p).Ino
			if err := rw.run(p, "old\n", "new\n"); err != nil {
				t.Fatal(err)
			}
			info, err := os.Stat(p)
			if err != nil || read(t, p) != "new\n" || info.Mode() != 0o640 || statOf(t, p).Ino == ino {
				t.Fatalf("content %q mode %v inode %d (was %d) err %v", read(t, p), info.Mode(), statOf(t, p).Ino, ino, err)
			}
		})
	}
}

// otherGroup returns a group this user belongs to that is not the one its new files get.
func otherGroup(t *testing.T, dir string) int {
	t.Helper()
	groups, err := os.Getgroups()
	if err != nil {
		t.Fatal(err)
	}
	fresh := int(statOf(t, tempFile(t, "probe", "")).Gid)
	for _, g := range groups {
		if g != fresh && g != int(statOf(t, dir).Gid) {
			return g
		}
	}
	t.Skip("this user belongs to no second group to give a file")
	return 0
}

func TestARewriteKeepsTheGroup(t *testing.T) {
	for _, rw := range rewriters {
		t.Run(rw.name, func(t *testing.T) {
			p := tempFile(t, "group.txt", "old\n")
			gid := otherGroup(t, filepath.Dir(p))
			if err := os.Chown(p, -1, gid); err != nil {
				t.Fatal(err)
			}
			ino := statOf(t, p).Ino
			if err := rw.run(p, "old\n", "new\n"); err != nil {
				t.Fatal(err)
			}
			if st := statOf(t, p); int(st.Gid) != gid || int(st.Uid) != os.Geteuid() || read(t, p) != "new\n" {
				t.Fatalf("owner %d group %d (want %d), content %q", st.Uid, st.Gid, gid, read(t, p))
			}
			if statOf(t, p).Ino == ino {
				t.Fatal("the file was written in place: its group should have been copied to a replacement")
			}
		})
	}
}

// A directory this user cannot write to allows no temporary file, but the file in it may
// still be writable: the rewrite goes into it.
func TestARewriteInADirectoryThatIsNotWritableWritesIntoTheFile(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root writes to any directory")
	}
	for _, rw := range rewriters {
		t.Run(rw.name, func(t *testing.T) {
			p := tempFile(t, "locked.txt", "old\n")
			dir := filepath.Dir(p)
			if err := os.Chmod(dir, 0o555); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = os.Chmod(dir, 0o755) })
			ino := statOf(t, p).Ino
			if err := rw.run(p, "old\n", "new\n"); err != nil {
				t.Fatal(err)
			}
			if read(t, p) != "new\n" || statOf(t, p).Ino != ino {
				t.Fatalf("content %q inode %d (was %d)", read(t, p), statOf(t, p).Ino, ino)
			}
		})
	}
}

// A file that is not this user's would come back owned by this user if it were replaced,
// so it is written in place. A test cannot make another user's file without root, so
// the decision is checked here with the owner the file would need.
func TestOnlyAPlainFileOfThisUserIsReplaced(t *testing.T) {
	dir := t.TempDir()
	plain, linked, link := filepath.Join(dir, "plain"), filepath.Join(dir, "linked"), filepath.Join(dir, "link")
	mustWrite(t, plain, "x")
	mustWrite(t, linked, "x")
	mustLink(t, linked, filepath.Join(dir, "second"))
	mustSymlink(t, "plain", link)
	lstat := func(p string) fs.FileInfo {
		info, err := os.Lstat(p)
		if err != nil {
			t.Fatal(err)
		}
		return info
	}
	me := os.Geteuid()
	cases := []struct {
		name string
		info fs.FileInfo
		euid int
		want bool
	}{
		{"plain file of this user", lstat(plain), me, true},
		{"another user's file", lstat(plain), me + 1, false},
		{"a second hard link", lstat(linked), me, false},
		{"a symbolic link", lstat(link), me, false},
		{"a directory", lstat(dir), me, false},
		{"no stat data", statInfo{FileInfo: lstat(plain)}, me, false},
	}
	for _, c := range cases {
		if got := replaceable(c.info, c.euid); got != c.want {
			t.Errorf("%s: replaceable = %v, want %v", c.name, got, c.want)
		}
	}
}

func TestErrorsThatLeaveTheFileUntouchedSendTheWriteInPlace(t *testing.T) {
	cases := []struct {
		err  error
		want bool
	}{
		{nil, false},
		{errNoReplace, true},
		{&fs.PathError{Op: "open", Path: "x", Err: syscall.EACCES}, true},
		{&fs.PathError{Op: "write", Path: "x", Err: syscall.ENOSPC}, false},
		{errors.New("other"), false},
	}
	for _, c := range cases {
		if got := cannotReplace(c.err); got != c.want {
			t.Errorf("cannotReplace(%v) = %v, want %v", c.err, got, c.want)
		}
	}
}

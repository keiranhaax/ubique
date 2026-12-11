package fsops

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"syscall"
)

// errNoReplace marks an atomic replace given up before its rename, with the file untouched,
// because the replacement could not carry everything the file has.
var errNoReplace = errors.New("the replacement cannot keep the file's attributes")

// modeBits are the mode bits a replacement copies: permissions, setuid, setgid and sticky.
const modeBits = fs.ModePerm | fs.ModeSetuid | fs.ModeSetgid | fs.ModeSticky

// writeTarget reports whether path exists, and refuses what a write must not touch: a
// directory, anything else that is not a regular file once links are followed (a FIFO
// would block the write), and a symbolic link to nothing, which a write would replace
// with a regular file or create the missing target through.
func writeTarget(path string) (bool, error) {
	info, err := os.Stat(path)
	switch {
	case errors.Is(err, fs.ErrNotExist):
		return false, refuseDangling(path)
	case err != nil:
		return false, err
	case info.IsDir():
		return false, fmt.Errorf("%s is a directory", path)
	case !info.Mode().IsRegular():
		return false, fmt.Errorf("%s is not a regular file", path)
	}
	return true, nil
}

func refuseDangling(path string) error {
	if info, err := os.Lstat(path); err == nil && info.Mode()&fs.ModeSymlink != 0 {
		return fmt.Errorf("dangling symlink: %s", path)
	}
	return nil
}

// rewrite gives path the new content: a new file appears whole, an existing one keeps its identity.
func rewrite(path string, content []byte, exists bool) error {
	if exists {
		return writeExisting(path, content)
	}
	return replaceWith(path, content, func(tmp *os.File) error { return tmp.Chmod(0o644) })
}

// writeExisting gives the existing regular file at path the new content and keeps the file
// itself. It replaces the file atomically (a temporary file renamed over it) only when that
// loses nothing: path names the file, not a symbolic link to it; the file has no other hard
// link; it belongs to this user; and its group, mode and extended attributes all carry over
// to the temporary file. Otherwise it truncates and writes the existing file. That path is
// not atomic, so a crash in the middle can leave a partial file: accepted, because keeping
// the file's identity (every link, its owner, its attributes) matters more here.
func writeExisting(path string, content []byte) error {
	info, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if replaceable(info, os.Geteuid()) {
		err = replaceWith(path, content, func(tmp *os.File) error { return keepAttrs(tmp, path, info) })
		if !cannotReplace(err) {
			return err
		}
	}
	return writeInPlace(path, content)
}

// replaceable reports whether a file whose Lstat is info may be replaced by a new one owned
// by euid: a regular file (not a symbolic link) with one name, owned by euid.
func replaceable(info fs.FileInfo, euid int) bool {
	st, ok := info.Sys().(*syscall.Stat_t)
	return ok && info.Mode().IsRegular() && st.Nlink == 1 && int(st.Uid) == euid
}

// cannotReplace reports whether a failed replace left the file untouched for a reason a
// write in place does not share: an attribute the replacement could not take, or a
// directory that allows no temporary file. Errors such as a full disk are returned.
func cannotReplace(err error) bool {
	return errors.Is(err, errNoReplace) || errors.Is(err, fs.ErrPermission)
}

// replaceWith writes content to a temporary file in path's directory, lets finish give it
// its attributes, and renames it over path.
func replaceWith(path string, content []byte, finish func(*os.File) error) error {
	tmp, err := os.CreateTemp(filepath.Dir(path), "."+filepath.Base(path)+".ubique-*")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	err = fillTemp(tmp, content, finish)
	if cerr := tmp.Close(); err == nil {
		err = cerr
	}
	if err != nil {
		return err
	}
	return os.Rename(tmp.Name(), path)
}

// fillTemp writes the content before finish sets attributes, because a write clears
// setuid and setgid.
func fillTemp(tmp *os.File, content []byte, finish func(*os.File) error) error {
	if _, err := tmp.Write(content); err != nil {
		return err
	}
	if err := finish(tmp); err != nil {
		return err
	}
	return tmp.Sync()
}

// keepAttrs gives tmp the group, extended attributes and mode of the file at path, whose
// Lstat is info, and checks that they took. Any failure is errNoReplace.
func keepAttrs(tmp *os.File, path string, info fs.FileInfo) error {
	err := copyAttrs(tmp, path, info)
	if err == nil {
		err = sameAttrs(tmp, info)
	}
	if err != nil {
		return fmt.Errorf("%w: %w", errNoReplace, err)
	}
	return nil
}

// copyAttrs sets the mode last: on Linux an access list sets the group bits, and the
// mode's own group bits are that list's mask.
func copyAttrs(tmp *os.File, path string, info fs.FileInfo) error {
	if err := tmp.Chown(-1, int(info.Sys().(*syscall.Stat_t).Gid)); err != nil {
		return err
	}
	if err := copyXattrs(path, tmp); err != nil {
		return err
	}
	return tmp.Chmod(info.Mode() & modeBits)
}

// sameAttrs checks tmp's owner, group and mode against want's. Linux silently drops setgid
// when this user is not in the file's group.
func sameAttrs(tmp *os.File, want fs.FileInfo) error {
	got, err := tmp.Stat()
	if err != nil {
		return err
	}
	g, w := got.Sys().(*syscall.Stat_t), want.Sys().(*syscall.Stat_t)
	if got.Mode()&modeBits != want.Mode()&modeBits || g.Uid != w.Uid || g.Gid != w.Gid {
		return fmt.Errorf("the replacement has mode %v owner %d:%d, the file %v %d:%d",
			got.Mode()&modeBits, g.Uid, g.Gid, want.Mode()&modeBits, w.Uid, w.Gid)
	}
	return nil
}

// writeInPlace truncates the existing file at path, through a symbolic link if path is
// one, and writes content into it.
func writeInPlace(path string, content []byte) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_TRUNC, 0)
	if err != nil {
		return err
	}
	_, err = f.Write(content)
	if err == nil {
		err = f.Sync()
	}
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	return err
}

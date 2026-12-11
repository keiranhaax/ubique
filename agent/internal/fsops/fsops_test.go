package fsops

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
)

func tempFile(t *testing.T, name, content string) string {
	t.Helper()
	p := filepath.Join(t.TempDir(), name)
	mustWrite(t, p, content)
	return p
}

func mustWrite(t *testing.T, p, content string) {
	t.Helper()
	if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(p, 0o644); err != nil {
		t.Fatal(err)
	}
}

func mustMkdir(t *testing.T, p string) {
	t.Helper()
	if err := os.MkdirAll(p, 0o755); err != nil {
		t.Fatal(err)
	}
}

func sum(s string) string {
	h := sha256.Sum256([]byte(s))
	return hex.EncodeToString(h[:])
}

func read(t *testing.T, p string) string {
	t.Helper()
	b, err := os.ReadFile(p)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

func TestReadTextRange(t *testing.T) {
	got, err := ReadText(tempFile(t, "a.txt", "a\nb\nc\nd\n"), 1, 2)
	if err != nil {
		t.Fatal(err)
	}
	want := ReadTextResult{Content: "b\nc", StartLine: 1, LinesRead: 2, TotalLines: 4, Remaining: 1}
	if got != want {
		t.Fatalf("got %+v, want %+v", got, want)
	}
}

func TestReadTextTail(t *testing.T) {
	got, err := ReadText(tempFile(t, "a.txt", "a\nb\nc\nd\n"), -2, 0)
	if err != nil {
		t.Fatal(err)
	}
	want := ReadTextResult{Content: "c\nd", StartLine: 2, LinesRead: 2, TotalLines: 4}
	if got != want {
		t.Fatalf("got %+v, want %+v", got, want)
	}
}

func TestReadTextHandlesCRLFAndMissingFinalNewline(t *testing.T) {
	got, err := ReadText(tempFile(t, "a.txt", "x\r\ny"), 0, 0)
	if err != nil {
		t.Fatal(err)
	}
	if got.Content != "x\ny" || got.TotalLines != 2 {
		t.Fatalf("got %+v", got)
	}
}

func TestReadTextRefusesBinary(t *testing.T) {
	if _, err := ReadText(tempFile(t, "b.bin", "ab\x00cd"), 0, 0); !errors.Is(err, ErrBinary) {
		t.Fatalf("err = %v", err)
	}
}

func TestReadBytesRangeAndHash(t *testing.T) {
	got, err := ReadBytes(tempFile(t, "h.txt", "hello world"), 6, 5, true)
	if err != nil {
		t.Fatal(err)
	}
	if string(got.Data) != "world" || got.Size != 11 || !got.EOF || got.SHA256 != sum("hello world") {
		t.Fatalf("got %+v", got)
	}
}

func TestWriteRewriteKeepsModeAndLeavesNoTempFiles(t *testing.T) {
	p := tempFile(t, "w.txt", "old\n")
	if err := os.Chmod(p, 0o600); err != nil {
		t.Fatal(err)
	}
	res, err := Write(p, []byte("new\ncontent\n"), "rewrite", sum("old\n"))
	if err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(p)
	if err != nil {
		t.Fatal(err)
	}
	if read(t, p) != "new\ncontent\n" || info.Mode().Perm() != 0o600 {
		t.Fatalf("content %q mode %v", read(t, p), info.Mode())
	}
	if res.SHA256 != sum("new\ncontent\n") || res.Lines != 2 || res.Created {
		t.Fatalf("res %+v", res)
	}
	if entries, _ := os.ReadDir(filepath.Dir(p)); len(entries) != 1 {
		t.Fatalf("leftover files: %v", entries)
	}
}

func TestWriteAppendCreatesThenAppends(t *testing.T) {
	p := filepath.Join(t.TempDir(), "log.txt")
	res, err := Write(p, []byte("one\n"), "append", "")
	if err != nil || !res.Created {
		t.Fatalf("res %+v err %v", res, err)
	}
	if _, err := Write(p, []byte("two\n"), "append", ""); err != nil {
		t.Fatal(err)
	}
	if read(t, p) != "one\ntwo\n" {
		t.Fatalf("content %q", read(t, p))
	}
}

func TestWriteIfMatchGuards(t *testing.T) {
	p := tempFile(t, "g.txt", "v1")
	if _, err := Write(p, []byte("v2"), "rewrite", sum("other")); !errors.Is(err, ErrConflict) {
		t.Fatalf("wrong hash: %v", err)
	}
	if _, err := Write(p, []byte("v2"), "rewrite", IfAbsent); !errors.Is(err, ErrConflict) {
		t.Fatalf("absent on an existing file: %v", err)
	}
	if _, err := Write(p, []byte("v2"), "rewrite", strings.ToUpper(sum("v1"))); err != nil {
		t.Fatalf("matching hash: %v", err)
	}
	if _, err := Write(p, []byte("x"), "bogus", ""); err == nil {
		t.Fatal("an unknown mode should fail")
	}
}

func TestEditTextExactReplacement(t *testing.T) {
	p := tempFile(t, "e.txt", "foo bar foo")
	res, err := EditText(p, "bar", "baz", 1, "")
	if err != nil || res.Replacements != 1 || read(t, p) != "foo baz foo" {
		t.Fatalf("res %+v err %v content %q", res, err, read(t, p))
	}
}

func TestEditTextCountMismatchThenMultiple(t *testing.T) {
	p := tempFile(t, "e.txt", "foo bar foo")
	res, err := EditText(p, "foo", "x", 1, "")
	if !errors.Is(err, ErrCountMismatch) || res.Found != 2 {
		t.Fatalf("res %+v err %v", res, err)
	}
	if read(t, p) != "foo bar foo" {
		t.Fatal("the file changed after a refused edit")
	}
	res, err = EditText(p, "foo", "x", 2, "")
	if err != nil || res.Replacements != 2 || read(t, p) != "x bar x" {
		t.Fatalf("res %+v err %v", res, err)
	}
}

func TestEditTextNearMiss(t *testing.T) {
	p := tempFile(t, "m.go", "func main() {\n\tfmt.Println(\"hello\")\n}\n")
	res, err := EditText(p, "\tfmt.Printn(\"hello\")", "x", 1, "")
	if !errors.Is(err, ErrNoMatch) || res.NearMiss == nil {
		t.Fatalf("res %+v err %v", res, err)
	}
	nm := res.NearMiss
	if nm.Line != 2 || nm.Diff != "\tfmt.Print{+l+}n(\"hello\")" || nm.Similarity < 0.9 {
		t.Fatalf("near miss %+v", nm)
	}
}

func TestCharDiff(t *testing.T) {
	cases := [][3]string{
		{"abc", "abc", "abc"},
		{"Printn", "Println", "Print{+l+}n"},
		{"hello world", "hello there world", "hello {+there +}world"},
		{"cat", "dog", "{-cat-}{+dog+}"},
		{"foo1", "foo", "foo{-1-}"},
	}
	for _, c := range cases {
		if got := CharDiff(c[0], c[1]); got != c[2] {
			t.Errorf("CharDiff(%q, %q) = %q, want %q", c[0], c[1], got, c[2])
		}
	}
}

func TestFindNearMissMultiLine(t *testing.T) {
	nm := FindNearMiss("a := 1\nb := 2\nc := 3\nd := 4\n", "b := 2\nc := 33")
	if nm == nil || nm.Line != 2 || nm.Found != "b := 2\nc := 3" || nm.Diff != "b := 2\nc := 3{-3-}" {
		t.Fatalf("near miss %+v", nm)
	}
}

func TestStatTextFile(t *testing.T) {
	got, err := Stat(tempFile(t, "s.txt", "a\nb\n"))
	if err != nil {
		t.Fatal(err)
	}
	if got.Type != "file" || got.Size != 4 || got.Mode != "0644" || got.LineCount == nil ||
		*got.LineCount != 2 || *got.LastLine != 1 || *got.AppendPosition != 2 {
		t.Fatalf("got %+v", got)
	}
}

func TestStatDirectoryAndMissing(t *testing.T) {
	got, err := Stat(t.TempDir())
	if err != nil || got.Type != "directory" || got.LineCount != nil {
		t.Fatalf("got %+v err %v", got, err)
	}
	if _, err := Stat(filepath.Join(t.TempDir(), "nope")); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("err = %v", err)
	}
}

func findEntry(l ListResult, path, kind string) *ListEntry {
	for i := range l.Entries {
		if l.Entries[i].Path == path && l.Entries[i].Kind == kind {
			return &l.Entries[i]
		}
	}
	return nil
}

func TestListDepthAndNestedLimit(t *testing.T) {
	root := t.TempDir()
	sub := filepath.Join(root, "sub")
	mustMkdir(t, filepath.Join(sub, "deep"))
	for i := 0; i < 150; i++ {
		mustWrite(t, filepath.Join(sub, fmt.Sprintf("f%03d.txt", i)), "x")
	}
	mustWrite(t, filepath.Join(root, "top.txt"), "x")
	mustWrite(t, filepath.Join(sub, "deep", "inner.txt"), "x")

	shallow, err := List(root, 1)
	if err != nil {
		t.Fatal(err)
	}
	if findEntry(shallow, "sub", "DIR") == nil || findEntry(shallow, "top.txt", "FILE") == nil || len(shallow.Entries) != 2 {
		t.Fatalf("depth 1: %+v", shallow.Entries)
	}
	deep, err := List(root, 2)
	if err != nil {
		t.Fatal(err)
	}
	warn := findEntry(deep, "sub", "WARNING")
	if warn == nil || warn.Note != "51 items hidden (showing first 100 of 151 total)" {
		t.Fatalf("warning: %+v", warn)
	}
	if findEntry(deep, filepath.Join("sub", "deep", "inner.txt"), "FILE") != nil {
		t.Fatal("depth 2 should not list the third level")
	}
}

func TestMoveRefusesExistingDestinationUnlessOverwrite(t *testing.T) {
	dir := t.TempDir()
	a, b := filepath.Join(dir, "a"), filepath.Join(dir, "b")
	mustWrite(t, a, "A")
	mustWrite(t, b, "B")
	if err := Move(a, b, false); !errors.Is(err, ErrExists) {
		t.Fatalf("err = %v", err)
	}
	if err := Move(a, b, true); err != nil || read(t, b) != "A" {
		t.Fatalf("overwrite: %v", err)
	}
	if err := Move(a, b, false); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("missing source: %v", err)
	}
}

func TestMoveOntoItselfOrADirectoryIsRefused(t *testing.T) {
	dir := t.TempDir()
	a, sub := filepath.Join(dir, "a"), filepath.Join(dir, "sub")
	mustWrite(t, a, "A")
	mustMkdir(t, sub)
	if err := Move(a, a, false); !errors.Is(err, ErrExists) {
		t.Fatalf("onto itself: %v", err)
	}
	if err := Move(a, sub, false); !errors.Is(err, ErrExists) || read(t, a) != "A" {
		t.Fatalf("onto a directory: %v", err)
	}
}

// renameLikeDarwin acts as renamex_np(RENAME_EXCL) does on macOS: a rename onto the
// same file, by the same path or by a hard link, succeeds and changes nothing.
func renameLikeDarwin(src, dst string) error {
	a, errA := os.Lstat(src)
	b, errB := os.Lstat(dst)
	if errA == nil && errB == nil && os.SameFile(a, b) {
		return nil
	}
	return renameNoReplace(src, dst)
}

func TestMoveOntoTheSameFileIsRefusedBeforeAnyRename(t *testing.T) {
	dir := t.TempDir()
	a, link := filepath.Join(dir, "a"), filepath.Join(dir, "link")
	mustWrite(t, a, "A")
	if err := os.Link(a, link); err != nil {
		t.Fatal(err)
	}
	for _, dst := range []string{a, dir + "/./a", link} {
		if err := moveWith(renameLikeDarwin, a, dst, false); !errors.Is(err, ErrExists) {
			t.Errorf("move onto %s: %v", dst, err)
		}
	}
	if read(t, a) != "A" || read(t, link) != "A" {
		t.Fatal("a refused move changed a file")
	}
}

// caseInsensitive reports whether dir's volume folds letter case in names, as macOS's
// default APFS volumes do.
func caseInsensitive(t *testing.T, dir string) bool {
	t.Helper()
	probe := filepath.Join(dir, "case-probe")
	mustWrite(t, probe, "")
	defer os.Remove(probe)
	_, err := os.Lstat(filepath.Join(dir, "CASE-PROBE"))
	return err == nil
}

func entryNames(t *testing.T, dir string) []string {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	names := make([]string, len(entries))
	for i, e := range entries {
		names[i] = e.Name()
	}
	return names
}

// On a case-insensitive volume "name" and "NAME" are one entry, and the move changes
// its case. On a case-sensitive volume it is a move to a new name. Both end the same way.
func TestMoveChangesTheCaseOfAName(t *testing.T) {
	dir := t.TempDir()
	t.Logf("case-insensitive volume: %v", caseInsensitive(t, dir))
	lower, upper := filepath.Join(dir, "name"), filepath.Join(dir, "NAME")
	mustWrite(t, lower, "x")
	if err := Move(lower, upper, false); err != nil {
		t.Fatalf("case change: %v", err)
	}
	if names := entryNames(t, dir); len(names) != 1 || names[0] != "NAME" || read(t, upper) != "x" {
		t.Fatalf("after the move: entries %v", names)
	}
}

// On a case-sensitive volume "name" and "NAME" can be two hard links to one file. A move
// from one onto the other is refused before any rename: macOS's no-replace rename would
// report it as done and change nothing.
func TestMoveOntoAHardLinkNamedInAnotherCaseIsRefused(t *testing.T) {
	dir := t.TempDir()
	if caseInsensitive(t, dir) {
		t.Skip("this volume folds case, so name and NAME cannot be two links")
	}
	lower, upper := filepath.Join(dir, "name"), filepath.Join(dir, "NAME")
	mustWrite(t, lower, "x")
	if err := os.Link(lower, upper); err != nil {
		t.Fatal(err)
	}
	if err := moveWith(renameLikeDarwin, lower, upper, false); !errors.Is(err, ErrExists) {
		t.Fatalf("move onto a hard link: %v", err)
	}
	if names := entryNames(t, dir); len(names) != 2 {
		t.Fatalf("a refused move changed the entries: %v", names)
	}
}

type statInfo struct {
	fs.FileInfo
	dir bool
	st  *syscall.Stat_t
}

func (i statInfo) IsDir() bool { return i.dir }

func (i statInfo) Sys() any {
	if i.st == nil {
		return nil
	}
	return i.st
}

// A case-sensitive volume cannot hold one entry under two spellings, so the rule that
// tells a case change from a second link is checked here on its own. The real case
// change runs in TestMoveChangesTheCaseOfAName where the volume folds case.
func TestSameFileInAnotherCaseIsACaseChangeOnlyWithOneName(t *testing.T) {
	one, two, dir := &syscall.Stat_t{Nlink: 1}, &syscall.Stat_t{Nlink: 2}, &syscall.Stat_t{Nlink: 5}
	cases := []struct {
		src, dst string
		info     statInfo
		want     moveTarget
	}{
		{"d/name", "d/NAME", statInfo{st: one}, dstIsCaseChange},
		{"d/name", "d/NAME", statInfo{st: two}, dstIsSource},
		{"d/dir", "d/DIR", statInfo{dir: true, st: dir}, dstIsCaseChange},
		{"d/name", "d/link", statInfo{st: one}, dstIsSource},
		{"d/name", "d/NAME", statInfo{}, dstIsSource},
	}
	for _, c := range cases {
		if got := sameFileTarget(c.src, c.dst, c.info); got != c.want {
			t.Errorf("%s -> %s (%+v): got %d, want %d", c.src, c.dst, c.info.st, got, c.want)
		}
	}
}

func TestMoveFallsBackWhereNoAtomicRenameExists(t *testing.T) {
	for _, missing := range []error{errors.ErrUnsupported, syscall.ENOSYS, syscall.ENOTSUP, syscall.EINVAL} {
		dir := t.TempDir()
		a, b := filepath.Join(dir, "a"), filepath.Join(dir, "b")
		noAtomic := func(src, dst string) error { return &os.LinkError{Op: "rename", Old: src, New: dst, Err: missing} }
		mustWrite(t, a, "A")
		if err := moveNoReplaceWith(noAtomic, a, b); err != nil || read(t, b) != "A" {
			t.Fatalf("%v: move to a new name: %v", missing, err)
		}
		mustWrite(t, a, "A2")
		if err := moveNoReplaceWith(noAtomic, a, b); !errors.Is(err, ErrExists) || read(t, b) != "A" {
			t.Fatalf("%v: move onto an existing name: %v", missing, err)
		}
	}
	broken := func(src, dst string) error {
		return &os.LinkError{Op: "rename", Old: src, New: dst, Err: syscall.EACCES}
	}
	if err := moveNoReplaceWith(broken, "x", "y"); !errors.Is(err, syscall.EACCES) {
		t.Fatalf("other errors pass through: %v", err)
	}
}

func TestMkdirReportsCreated(t *testing.T) {
	p := filepath.Join(t.TempDir(), "x", "y")
	if created, err := Mkdir(p); err != nil || !created {
		t.Fatalf("first: %v %v", created, err)
	}
	if created, err := Mkdir(p); err != nil || created {
		t.Fatalf("second: %v %v", created, err)
	}
	if _, err := Mkdir(tempFile(t, "file", "x")); err == nil {
		t.Fatal("mkdir over a file should fail")
	}
}

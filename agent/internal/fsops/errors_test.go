package fsops

import (
	"errors"
	"os"
	"path/filepath"
	"testing"
)

func TestReadBytesErrorsAndEnd(t *testing.T) {
	p := tempFile(t, "x", "abc")
	if _, err := ReadBytes(p, -1, 1, false); err == nil {
		t.Error("a negative offset should fail")
	}
	if _, err := ReadBytes(t.TempDir(), 0, 1, false); err == nil {
		t.Error("a directory should fail")
	}
	if _, err := ReadBytes(filepath.Join(t.TempDir(), "nope"), 0, 1, false); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("missing file: %v", err)
	}
	got, err := ReadBytes(p, 10, 0, false)
	if err != nil || len(got.Data) != 0 || !got.EOF {
		t.Errorf("past the end: %+v %v", got, err)
	}
}

func TestEditTextGuards(t *testing.T) {
	p := tempFile(t, "e.txt", "abc")
	if _, err := EditText(p, "", "x", 1, ""); err == nil {
		t.Error("empty old text should fail")
	}
	if _, err := EditText(p, "abc", "x", 1, sum("other")); !errors.Is(err, ErrConflict) {
		t.Errorf("stale ifMatch: %v", err)
	}
	if _, err := EditText(tempFile(t, "b.bin", "a\x00b"), "a", "x", 1, ""); !errors.Is(err, ErrBinary) {
		t.Errorf("binary: %v", err)
	}
	if _, err := EditText(filepath.Join(t.TempDir(), "nope"), "a", "x", 1, ""); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("missing file: %v", err)
	}
}

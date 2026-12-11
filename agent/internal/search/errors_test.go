package search

import (
	"errors"
	"io/fs"
	"path/filepath"
	"strings"
	"testing"
)

func TestStartRefusesAMissingPathWithoutASession(t *testing.T) {
	m := NewManager(rgPath(t))
	missing := filepath.Join(t.TempDir(), "nope")
	for _, kind := range []string{"content", "files"} {
		_, err := m.Start(Options{Path: missing, Pattern: "x", SearchType: kind}, 2000)
		if !errors.Is(err, fs.ErrNotExist) || !strings.Contains(err.Error(), missing) {
			t.Errorf("%s search of a missing path: err = %v", kind, err)
		}
	}
	if got := m.List(); len(got) != 0 {
		t.Fatalf("a refused search left sessions: %+v", got)
	}
}

func TestStartRefusesWhatRipgrepRefusesWithoutASession(t *testing.T) {
	m := NewManager(rgPath(t))
	dir := t.TempDir()
	write(t, filepath.Join(dir, "a.txt"), "x\n")
	cases := []struct {
		o    Options
		want string
	}{
		{Options{Path: dir, Pattern: "(", SearchType: "content"}, "regex parse error"},
		{Options{Path: dir, Pattern: "x", SearchType: "content", FilePattern: "["}, "error parsing glob"},
		{Options{Path: dir, Pattern: "a", SearchType: "files", FilePattern: "["}, "error parsing glob"},
	}
	for _, c := range cases {
		_, err := m.Start(c.o, 2000)
		if !errors.Is(err, ErrRefused) || !strings.Contains(err.Error(), c.want) {
			t.Errorf("%+v: err = %v, want ripgrep's %q", c.o, err, c.want)
		}
	}
	if got := m.List(); len(got) != 0 {
		t.Fatalf("a refused search left sessions: %+v", got)
	}
	literal := start(t, m, Options{Path: dir, Pattern: "(", SearchType: "content", LiteralSearch: true})
	if literal.Error != "" || literal.EndReason != endCompleted {
		t.Fatalf("a literal ( is a valid search: %+v", literal)
	}
}

package search

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
	"time"
)

func rgPath(t *testing.T) string {
	t.Helper()
	p := FindRipgrep("")
	if p == "" {
		t.Skip("ripgrep not installed")
	}
	return p
}

func write(t *testing.T, p, content string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

func waitDone(t *testing.T, m *Manager, id string) Snapshot {
	t.Helper()
	deadline := time.Now().Add(10 * time.Second)
	for time.Now().Before(deadline) {
		s, err := m.Results(id, 0, 1000)
		if err != nil {
			t.Fatal(err)
		}
		if s.Done {
			return s
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatal("search did not finish")
	return Snapshot{}
}

func start(t *testing.T, m *Manager, o Options) Snapshot {
	t.Helper()
	s, err := m.Start(o, 2000)
	if err != nil {
		t.Fatal(err)
	}
	return waitDone(t, m, s.SessionID)
}

func boolp(b bool) *bool { return &b }

func TestContentSearchFindsLineNumbers(t *testing.T) {
	m := NewManager(rgPath(t))
	dir := t.TempDir()
	write(t, filepath.Join(dir, "a.go"), "package x\n// TODO fix this\n")
	write(t, filepath.Join(dir, "b.txt"), "nothing here\n")
	s := start(t, m, Options{Path: dir, Pattern: "todo", SearchType: "content"})
	if s.TotalResults != 1 || s.Results[0].Line != 2 || filepath.Base(s.Results[0].File) != "a.go" || s.Results[0].Kind != "match" {
		t.Fatalf("got %+v", s)
	}
	strict := start(t, m, Options{Path: dir, Pattern: "todo", SearchType: "content", IgnoreCase: boolp(false)})
	if strict.TotalResults != 0 {
		t.Fatalf("case-sensitive search matched: %+v", strict)
	}
}

func TestLiteralSearchEscapesRegex(t *testing.T) {
	m := NewManager(rgPath(t))
	dir := t.TempDir()
	write(t, filepath.Join(dir, "c.js"), "call(a.b)\ncallXaYb\n")
	s := start(t, m, Options{Path: dir, Pattern: "call(a.b)", SearchType: "content", LiteralSearch: true})
	if s.TotalResults != 1 || s.Results[0].Line != 1 {
		t.Fatalf("got %+v", s)
	}
}

func TestFileSearchGlobRegexAndExactName(t *testing.T) {
	m := NewManager(rgPath(t))
	dir := t.TempDir()
	for _, f := range []string{"config.yaml", "other.yml", "sub/config.yaml"} {
		write(t, filepath.Join(dir, f), "x\n")
	}
	if s := start(t, m, Options{Path: dir, Pattern: "*.yaml", SearchType: "files"}); s.TotalResults != 2 {
		t.Fatalf("glob: %+v", s)
	}
	if s := start(t, m, Options{Path: dir, Pattern: "conf.g", SearchType: "files"}); s.TotalResults != 2 {
		t.Fatalf("regex: %+v", s)
	}
	s := start(t, m, Options{Path: dir, Pattern: "OTHER.yml", SearchType: "files"})
	if s.TotalResults != 1 || filepath.Base(s.Results[0].File) != "other.yml" || s.Results[0].Kind != "file" {
		t.Fatalf("exact: %+v", s)
	}
	if s.EndReason != endCompleted || s.Error != "" {
		t.Fatalf("a search ended by its exact file name is complete: %+v", s)
	}
}

func relNames(t *testing.T, root string, s Snapshot) string {
	t.Helper()
	var names []string
	for _, r := range s.Results {
		rel, err := filepath.Rel(root, r.File)
		if err != nil {
			t.Fatal(err)
		}
		names = append(names, filepath.ToSlash(rel))
	}
	sort.Strings(names)
	return strings.Join(names, " ")
}

func TestFilePatternLeavesHiddenFilesOutUnlessIncluded(t *testing.T) {
	m := NewManager(rgPath(t))
	dir := t.TempDir()
	for _, f := range []string{"a.py", ".h.py", "sub/c.py", "sub/.e.py", ".hid/b.py", "notes.txt"} {
		write(t, filepath.Join(dir, f), "needle\n")
	}
	searches := []Options{
		{Path: dir, Pattern: "needle", SearchType: "content", FilePattern: "*.py"},
		{Path: dir, Pattern: "py", SearchType: "files", FilePattern: "*.py"},
	}
	for _, o := range searches {
		if got := relNames(t, dir, start(t, m, o)); got != "a.py sub/c.py" {
			t.Fatalf("%s search without hidden files: %q", o.SearchType, got)
		}
		o.IncludeHidden = true
		if got := relNames(t, dir, start(t, m, o)); got != ".h.py .hid/b.py a.py sub/.e.py sub/c.py" {
			t.Fatalf("%s search with hidden files: %q", o.SearchType, got)
		}
	}
}

func TestResultsPagingAndLimit(t *testing.T) {
	m := NewManager(rgPath(t))
	dir := t.TempDir()
	var b strings.Builder
	for i := 1; i <= 30; i++ {
		fmt.Fprintf(&b, "match %d\n", i)
	}
	write(t, filepath.Join(dir, "many.txt"), b.String())
	limited := start(t, m, Options{Path: dir, Pattern: "match", SearchType: "content", MaxResults: 10})
	if limited.TotalResults != 10 || !limited.LimitReached || limited.EndReason != endLimit {
		t.Fatalf("limited: %+v", limited)
	}
	if limited.MaxResults != 10 || limited.MaxResultsDefault {
		t.Fatalf("limited: the caller's limit is 10: %+v", limited)
	}
	all := start(t, m, Options{Path: dir, Pattern: "match", SearchType: "content"})
	if all.TotalResults != 30 || all.EndReason != endCompleted || all.LimitReached {
		t.Fatalf("all: %+v", all)
	}
	if all.MaxResults != defaultMaxResults || !all.MaxResultsDefault {
		t.Fatalf("all: the default limit applies: %+v", all)
	}
	huge := start(t, m, Options{Path: dir, Pattern: "match", SearchType: "content", MaxResults: 2 * maxMaxResults})
	if huge.MaxResults != maxMaxResults || huge.MaxResultsDefault {
		t.Fatalf("huge: the limit is capped at %d: %+v", maxMaxResults, huge)
	}
	tail, err := m.Results(all.SessionID, -5, 0)
	if err != nil || len(tail.Results) != 5 || tail.Results[4].Line != 30 {
		t.Fatalf("tail: %+v %v", tail, err)
	}
	page, err := m.Results(all.SessionID, 10, 5)
	if err != nil || len(page.Results) != 5 || page.Results[0].Line != 11 || page.Offset != 10 {
		t.Fatalf("page: %+v %v", page, err)
	}
}

func TestTheDefaultLimitEndsASearchAndSaysSo(t *testing.T) {
	m := NewManager(rgPath(t))
	dir := t.TempDir()
	write(t, filepath.Join(dir, "many.txt"), strings.Repeat("needle\n", defaultMaxResults+100))
	s := start(t, m, Options{Path: dir, Pattern: "needle", SearchType: "content"})
	if s.TotalResults != defaultMaxResults || !s.LimitReached || s.EndReason != endLimit || s.Error != "" {
		t.Fatalf("want a search ended at the default limit: total %d, limit %v, end %q, error %q",
			s.TotalResults, s.LimitReached, s.EndReason, s.Error)
	}
	if s.MaxResults != defaultMaxResults || !s.MaxResultsDefault {
		t.Fatalf("the snapshot should name the default limit: maxResults %d, default %v", s.MaxResults, s.MaxResultsDefault)
	}
}

func TestStopAfterTheSearchFinishedLeavesItCompleted(t *testing.T) {
	m := NewManager(rgPath(t))
	dir := t.TempDir()
	write(t, filepath.Join(dir, "a.txt"), "x\n")
	done := start(t, m, Options{Path: dir, Pattern: "x", SearchType: "content"})
	stopped, err := m.Stop(done.SessionID)
	if err != nil || stopped.EndReason != endCompleted || stopped.TotalResults != 1 {
		t.Fatalf("stop: %+v %v", stopped, err)
	}
}

func TestStopListAndUnknownSession(t *testing.T) {
	m := NewManager(rgPath(t))
	dir := t.TempDir()
	write(t, filepath.Join(dir, "a.txt"), "x\n")
	s, err := m.Start(Options{Path: dir, Pattern: "x", SearchType: "content"}, 0)
	if err != nil {
		t.Fatal(err)
	}
	stopped, err := m.Stop(s.SessionID)
	if err != nil || !stopped.Done {
		t.Fatalf("stop: %+v %v", stopped, err)
	}
	found := false
	for _, l := range m.List() {
		found = found || l.SessionID == s.SessionID
	}
	if !found {
		t.Fatal("List should include the stopped session")
	}
	if _, err := m.Results("nope", 0, 10); !errors.Is(err, ErrNoSession) {
		t.Fatalf("err = %v", err)
	}
}

func TestStartValidates(t *testing.T) {
	m := NewManager(rgPath(t))
	if _, err := m.Start(Options{Path: t.TempDir(), Pattern: "", SearchType: "content"}, 0); err == nil {
		t.Error("an empty pattern should fail")
	}
	if _, err := m.Start(Options{Path: t.TempDir(), Pattern: "x", SearchType: "bogus"}, 0); err == nil {
		t.Error("an unknown search type should fail")
	}
	if _, err := NewManager("").Start(Options{Path: t.TempDir(), Pattern: "x"}, 0); !errors.Is(err, ErrNoRipgrep) {
		t.Errorf("err = %v", err)
	}
}

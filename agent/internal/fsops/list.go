package fsops

import (
	"fmt"
	"os"
	"path/filepath"
)

// ListEntry is one line of a directory listing. Kind is DIR, FILE, DENIED or WARNING.
type ListEntry struct {
	Path string `json:"path"`
	Kind string `json:"kind"`
	Note string `json:"note,omitempty"`
}

// ListResult is a recursive directory listing.
type ListResult struct {
	Root      string      `json:"root"`
	Entries   []ListEntry `json:"entries"`
	Truncated bool        `json:"truncated"`
}

const (
	nestedLimit = 100
	maxEntries  = 20000
	maxDepth    = 10
)

// List walks root to depth levels (default 2). Nested directories show at most
// 100 items each, with a WARNING entry for the rest, as Desktop Commander does.
func List(root string, depth int) (ListResult, error) {
	if depth <= 0 {
		depth = 2
	}
	info, err := os.Stat(root)
	if err != nil {
		return ListResult{}, err
	}
	if !info.IsDir() {
		return ListResult{}, fmt.Errorf("%s is not a directory", root)
	}
	l := &lister{maxDepth: min(depth, maxDepth)}
	l.walk(root, "", 1)
	return ListResult{Root: root, Entries: l.entries, Truncated: l.truncated}, nil
}

type lister struct {
	maxDepth  int
	entries   []ListEntry
	truncated bool
}

func (l *lister) walk(dir, rel string, level int) {
	items, err := os.ReadDir(dir)
	if err != nil {
		l.add(ListEntry{Path: rel, Kind: "DENIED"})
		return
	}
	if level > 1 && len(items) > nestedLimit {
		l.add(ListEntry{Path: rel, Kind: "WARNING", Note: fmt.Sprintf("%d items hidden (showing first %d of %d total)", len(items)-nestedLimit, nestedLimit, len(items))})
		items = items[:nestedLimit]
	}
	for _, it := range items {
		if l.truncated {
			return
		}
		child := filepath.Join(rel, it.Name())
		if !it.IsDir() {
			l.add(ListEntry{Path: child, Kind: "FILE"})
			continue
		}
		l.add(ListEntry{Path: child, Kind: "DIR"})
		if level < l.maxDepth {
			l.walk(filepath.Join(dir, it.Name()), child, level+1)
		}
	}
}

func (l *lister) add(e ListEntry) {
	if len(l.entries) >= maxEntries {
		l.truncated = true
		return
	}
	l.entries = append(l.entries, e)
}

package fsops

import (
	"path/filepath"
	"slices"
	"sync"
)

// pathLocks serializes this agent's changes to a path, so a check (ifMatch, the read
// behind an edit, a move's destination) and the change that relies on it cannot
// interleave with another request's. Writers outside the agent are not covered.
type pathLocks struct {
	mu   sync.Mutex
	held map[string]*pathLock
}

type pathLock struct {
	sync.Mutex
	users int
}

var changeLocks = &pathLocks{held: map[string]*pathLock{}}

// lock waits for every path, taken in sorted order so two callers cannot deadlock,
// and returns the function that releases them.
func (l *pathLocks) lock(paths ...string) func() {
	keys := make([]string, len(paths))
	for i, p := range paths {
		keys[i] = filepath.Clean(p)
	}
	slices.Sort(keys)
	keys = slices.Compact(keys)
	locks := make([]*pathLock, len(keys))
	for i, k := range keys {
		locks[i] = l.acquire(k)
	}
	return func() {
		for i, k := range keys {
			l.release(k, locks[i])
		}
	}
}

func (l *pathLocks) acquire(key string) *pathLock {
	l.mu.Lock()
	pl := l.held[key]
	if pl == nil {
		pl = &pathLock{}
		l.held[key] = pl
	}
	pl.users++
	l.mu.Unlock()
	pl.Lock()
	return pl
}

func (l *pathLocks) release(key string, pl *pathLock) {
	pl.Unlock()
	l.mu.Lock()
	defer l.mu.Unlock()
	if pl.users--; pl.users == 0 {
		delete(l.held, key)
	}
}

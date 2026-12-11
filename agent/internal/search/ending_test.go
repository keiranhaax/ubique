//go:build darwin || linux

package search

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
	"testing"
)

// fifo makes a named pipe: ripgrep blocks reading it, so a search of it runs until it is ended.
func fifo(t *testing.T) string {
	t.Helper()
	p := filepath.Join(t.TempDir(), "pipe")
	if err := syscall.Mkfifo(p, 0o600); err != nil {
		t.Fatal(err)
	}
	return p
}

func listed(t *testing.T, m *Manager, id string) Snapshot {
	t.Helper()
	for _, s := range m.List() {
		if s.SessionID == id {
			return s
		}
	}
	t.Fatalf("List has no session %s", id)
	return Snapshot{}
}

func TestASearchStoppedBeforeItFinishedSaysSoInEveryRead(t *testing.T) {
	m := NewManager(rgPath(t))
	s, err := m.Start(Options{Path: fifo(t), Pattern: "x", SearchType: "content"}, 50)
	if err != nil {
		t.Fatal(err)
	}
	if s.Done || s.EndReason != "" {
		t.Fatalf("a search blocked on a pipe should still run: %+v", s)
	}
	stopped, err := m.Stop(s.SessionID)
	if err != nil {
		t.Fatal(err)
	}
	later, err := m.Results(s.SessionID, 0, 10)
	if err != nil {
		t.Fatal(err)
	}
	for name, snap := range map[string]Snapshot{"Stop": stopped, "Results": later, "List": listed(t, m, s.SessionID)} {
		if !snap.Done || snap.EndReason != endStopped || snap.Error != "" || snap.LimitReached {
			t.Errorf("%s: want a stopped search, got %+v", name, snap)
		}
	}
}

func TestStopAllMarksRunningSearchesStopped(t *testing.T) {
	m := NewManager(rgPath(t))
	s, err := m.Start(Options{Path: fifo(t), Pattern: "x", SearchType: "content"}, 0)
	if err != nil {
		t.Fatal(err)
	}
	m.StopAll()
	if got := waitDone(t, m, s.SessionID); got.EndReason != endStopped || got.Error != "" {
		t.Fatalf("want a stopped search, got %+v", got)
	}
}

// exited returns the state of a process that exited with code; killed, that of one a signal ended.
func exited(t *testing.T, code string) *os.ProcessState {
	t.Helper()
	cmd := exec.Command("sh", "-c", "exit "+code)
	_ = cmd.Run()
	return cmd.ProcessState
}

func killed(t *testing.T) *os.ProcessState {
	t.Helper()
	cmd := exec.Command("sleep", "30")
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	_ = cmd.Process.Kill()
	_ = cmd.Wait()
	return cmd.ProcessState
}

func TestEndOfNamesWhyASearchEnded(t *testing.T) {
	dead, zero, none, two := killed(t), exited(t, "0"), exited(t, "1"), exited(t, "2")
	sig := errors.New("signal: killed")
	cases := []struct {
		name         string
		o            outcome
		reason, text string
	}{
		{"limit", outcome{limit: true, state: dead, ctxErr: context.Canceled}, endLimit, ""},
		{"lifetime", outcome{state: dead, ctxErr: context.DeadlineExceeded, waitErr: sig}, endTimeout, "search timed out"},
		{"stop", outcome{stopping: true, state: dead, ctxErr: context.Canceled}, endStopped, ""},
		{"exact file name", outcome{state: dead, ctxErr: context.Canceled}, endCompleted, ""},
		{"killed by someone else", outcome{state: dead, waitErr: sig}, endError, "signal: killed"},
		{"finished as the stop came", outcome{stopping: true, state: zero, ctxErr: context.Canceled}, endCompleted, ""},
		{"no match as the deadline came", outcome{state: none, ctxErr: context.DeadlineExceeded}, endCompleted, ""},
		{"ripgrep error", outcome{state: two, stderr: "rg: boom\n", waitErr: errors.New("exit status 2")}, endError, "rg: boom"},
		{"no state", outcome{waitErr: errors.New("wait failed")}, endError, "wait failed"},
		{"nothing to say", outcome{state: two}, endError, "ripgrep failed"},
	}
	for _, c := range cases {
		if reason, text := endOf(c.o); reason != c.reason || text != c.text {
			t.Errorf("%s: got (%q, %q), want (%q, %q)", c.name, reason, text, c.reason, c.text)
		}
	}
}

func TestASearchThatRanIntoItsLifetimeIsATimeout(t *testing.T) {
	m := NewManager(rgPath(t))
	s, err := m.Start(Options{Path: fifo(t), Pattern: "x", SearchType: "content", TimeoutMs: 300}, 0)
	if err != nil {
		t.Fatal(err)
	}
	if s = waitDone(t, m, s.SessionID); s.Error != "search timed out" || s.EndReason != endTimeout {
		t.Fatalf("a search blocked on a pipe should time out: %+v", s)
	}
	if after, _ := m.Stop(s.SessionID); after.EndReason != endTimeout || after.Error != "search timed out" {
		t.Fatalf("a stop after the timeout changed it: %+v", after)
	}
}

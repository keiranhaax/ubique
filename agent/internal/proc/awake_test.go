//go:build darwin || linux

package proc

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
)

// awakeLog records the pids a keep-awake hook was called with.
type awakeLog struct {
	mu   sync.Mutex
	pids []int
	logs []string
}

func (a *awakeLog) hook(err error) func(int) error {
	return func(pid int) error {
		a.mu.Lock()
		defer a.mu.Unlock()
		a.pids = append(a.pids, pid)
		return err
	}
}

func (a *awakeLog) logf(format string, args ...any) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.logs = append(a.logs, fmt.Sprintf(format, args...))
}

func (a *awakeLog) snapshot() ([]int, []string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	return append([]int(nil), a.pids...), append([]string(nil), a.logs...)
}

func newAwakeManager(t *testing.T, a *awakeLog, hookErr error) *Manager {
	t.Helper()
	m := NewManager(Config{
		Shell: "/bin/sh", Home: t.TempDir(), Env: PrepareEnv(os.Environ()), BootID: "test-boot",
		KeepAwake: a.hook(hookErr), Logf: a.logf,
		Check: func(cmd string) error {
			if strings.HasPrefix(cmd, "reboot") {
				return errBlocked
			}
			return nil
		},
	})
	t.Cleanup(m.StopAll)
	return m
}

func TestEverySessionStartsTheKeepAwakeHookOnce(t *testing.T) {
	a := &awakeLog{}
	m := newAwakeManager(t, a, nil)
	first, err := m.Start(ctx(t), StartOptions{Command: "echo a", WaitMs: 5000})
	if err != nil {
		t.Fatal(err)
	}
	second, err := m.Start(ctx(t), StartOptions{Command: "echo b", WaitMs: 5000})
	if err != nil {
		t.Fatal(err)
	}
	pids, _ := a.snapshot()
	if len(pids) != 2 || pids[0] != first.PID || pids[1] != second.PID {
		t.Fatalf("hook pids %v, want [%d %d]", pids, first.PID, second.PID)
	}
	if n := len(m.List()); n != 2 {
		t.Fatalf("%d sessions listed, want 2: the keep-awake helper must not be one", n)
	}
}

func TestKeepAwakeIsNotCalledWhenNoSessionStarts(t *testing.T) {
	a := &awakeLog{}
	m := newAwakeManager(t, a, nil)
	if _, err := m.Start(ctx(t), StartOptions{Command: "reboot now", WaitMs: 5000}); !errors.Is(err, errBlocked) {
		t.Fatalf("want the blocked error, got %v", err)
	}
	if pids, _ := a.snapshot(); len(pids) != 0 {
		t.Fatalf("hook called for a session that never started: %v", pids)
	}
}

func TestKeepAwakeFailureDoesNotFailTheSession(t *testing.T) {
	a := &awakeLog{}
	m := newAwakeManager(t, a, errors.New("caffeinate is missing"))
	res, err := m.Start(ctx(t), StartOptions{Command: "echo still-works", WaitMs: 5000})
	if err != nil {
		t.Fatalf("the session failed with the hook: %v", err)
	}
	if res.State != Exited || res.ExitCode == nil || *res.ExitCode != 0 || !strings.Contains(res.Output, "still-works") {
		t.Fatalf("session result %+v", res)
	}
	pids, logs := a.snapshot()
	if len(pids) != 1 || len(logs) != 1 || !strings.Contains(logs[0], "caffeinate is missing") || !strings.Contains(logs[0], strconv.Itoa(res.PID)) {
		t.Fatalf("pids %v logs %q: want one log line with the error and the pid", pids, logs)
	}
}

// fakeCaffeinate writes a script that records its own pid and its arguments, then exits.
func fakeCaffeinate(t *testing.T) (script, record string) {
	t.Helper()
	dir := t.TempDir()
	script, record = filepath.Join(dir, "caffeinate"), filepath.Join(dir, "record")
	body := "#!/bin/sh\necho \"$$ $*\" > " + record + ".tmp && mv " + record + ".tmp " + record + "\n"
	if err := os.WriteFile(script, []byte(body), 0o700); err != nil {
		t.Fatal(err)
	}
	return script, record
}

func waitFor(t *testing.T, what string, ok func() bool) {
	t.Helper()
	for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
		if ok() {
			return
		}
	}
	t.Fatalf("timed out waiting for %s", what)
}

func TestStartCaffeinateHoldsTheSessionPidAndReapsTheHelper(t *testing.T) {
	script, record := fakeCaffeinate(t)
	if err := startCaffeinate(script, 4242); err != nil {
		t.Fatal(err)
	}
	var fields []string
	waitFor(t, "the helper to record its arguments", func() bool {
		data, err := os.ReadFile(record)
		fields = strings.Fields(string(data))
		return err == nil && len(fields) == 4
	})
	if strings.Join(fields[1:], " ") != "-i -w 4242" {
		t.Fatalf("helper arguments %q, want \"-i -w 4242\"", fields[1:])
	}
	helper, err := strconv.Atoi(fields[0])
	if err != nil {
		t.Fatal(err)
	}
	// A helper that was never waited for stays a zombie, and kill(pid, 0) still finds a zombie.
	waitFor(t, "the finished helper to be reaped", func() bool {
		return errors.Is(syscall.Kill(helper, 0), syscall.ESRCH)
	})
}

func TestStartCaffeinateReportsAMissingBinary(t *testing.T) {
	if err := startCaffeinate(filepath.Join(t.TempDir(), "no-such-caffeinate"), 1); err == nil {
		t.Fatal("a missing helper binary should be an error")
	}
}

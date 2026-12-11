//go:build darwin || linux

package proc

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

var errBlocked = errors.New("blocked")

func newTestManager(t *testing.T) *Manager {
	t.Helper()
	m := NewManager(Config{
		Shell:  "/bin/sh",
		Home:   t.TempDir(),
		Env:    PrepareEnv(os.Environ()),
		BootID: "test-boot",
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

func ctx(t *testing.T) context.Context {
	c, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	t.Cleanup(cancel)
	return c
}

func TestStartShortCommandExits(t *testing.T) {
	m := newTestManager(t)
	res, err := m.Start(ctx(t), StartOptions{Command: "echo hello", WaitMs: 5000})
	if err != nil {
		t.Fatal(err)
	}
	if res.State != Exited || res.ExitCode == nil || *res.ExitCode != 0 || !strings.Contains(res.Output, "hello") || res.BootID != "test-boot" {
		t.Fatalf("got %+v", res)
	}
}

func TestStartReportsExitCode(t *testing.T) {
	res, err := newTestManager(t).Start(ctx(t), StartOptions{Command: "exit 3", WaitMs: 5000})
	if err != nil || res.ExitCode == nil || *res.ExitCode != 3 {
		t.Fatalf("got %+v err %v", res, err)
	}
}

func TestPromptDetectionAndInput(t *testing.T) {
	m := newTestManager(t)
	res, err := m.Start(ctx(t), StartOptions{Command: `while printf '> '; read line; do echo "got:$line"; done`, WaitMs: 5000})
	if err != nil || res.State != Waiting {
		t.Fatalf("start: %+v err %v", res, err)
	}
	res, err = m.Input(ctx(t), InputOptions{PID: res.PID, Input: "hi", WaitMs: 5000})
	if err != nil || !strings.Contains(res.Output, "got:hi") || res.State != Waiting {
		t.Fatalf("input: %+v err %v", res, err)
	}
	if strings.Contains(res.Output, "hi\ngot") {
		t.Fatalf("input was echoed: %q", res.Output)
	}
}

func TestRepeatedPythonPromptIsWaiting(t *testing.T) {
	m := newTestManager(t)
	// Python prints one prompt per line of a multi-line input, so its last line can hold several.
	for _, prompt := range []string{">>> >>> ", "... ... >>> "} {
		began := time.Now()
		res, err := m.Start(ctx(t), StartOptions{Command: "printf '" + prompt + "'; sleep 30", WaitMs: 5000})
		if err != nil || res.State != Waiting || time.Since(began) > 3*time.Second {
			t.Fatalf("%q: %+v err %v after %v", prompt, res, err, time.Since(began))
		}
	}
}

func sessionInfo(t *testing.T, m *Manager, pid int) Info {
	t.Helper()
	for _, s := range m.List() {
		if s.PID == pid {
			return s
		}
	}
	t.Fatalf("no session %d", pid)
	return Info{}
}

func TestBusyReplIsNotWaitingAtItsOldPrompt(t *testing.T) {
	m := newTestManager(t)
	res, err := m.Start(ctx(t), StartOptions{Command: `printf '>>> '; read line; sleep 2; printf 'done\n>>> '; read line`, WaitMs: 5000})
	if err != nil || res.State != Waiting {
		t.Fatalf("start: %+v err %v", res, err)
	}
	pid := res.PID
	res, err = m.Input(ctx(t), InputOptions{PID: pid, Input: "work", WaitMs: 300})
	if err != nil || res.State != Running {
		t.Fatalf("input: the REPL is busy, got %+v err %v", res, err)
	}
	out, err := m.Output(ctx(t), OutputOptions{PID: pid, WaitMs: 300})
	if err != nil || out.State != Running {
		t.Fatalf("output while busy: %+v err %v", out, err)
	}
	if info := sessionInfo(t, m, pid); info.State != Running || info.Blocked {
		t.Fatalf("list while busy: %+v", info)
	}
	out, err = m.Output(ctx(t), OutputOptions{PID: pid, WaitMs: 5000})
	if err != nil || !strings.Contains(out.Output, "done") || out.State != Waiting {
		t.Fatalf("output after the work: %+v err %v", out, err)
	}
}

func TestLongCommandReturnsEarlyThenOutputArrives(t *testing.T) {
	m := newTestManager(t)
	res, err := m.Start(ctx(t), StartOptions{Command: "sleep 1; echo done", WaitMs: 200})
	if err != nil || res.State != Running {
		t.Fatalf("start: %+v err %v", res, err)
	}
	out, err := m.Output(ctx(t), OutputOptions{PID: res.PID, WaitMs: 5000})
	if err != nil || !strings.Contains(out.Output, "done") {
		t.Fatalf("output: %+v err %v", out, err)
	}
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		for _, s := range m.List() {
			if s.PID == res.PID && s.State == Exited {
				return
			}
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatal("session never reported exited")
}

func TestOutputOffsets(t *testing.T) {
	m := newTestManager(t)
	res, err := m.Start(ctx(t), StartOptions{Command: "for i in 1 2 3 4 5; do echo line$i; done", WaitMs: 5000})
	if err != nil || res.State != Exited {
		t.Fatalf("start: %+v err %v", res, err)
	}
	tail, err := m.Output(ctx(t), OutputOptions{PID: res.PID, Offset: -2})
	if err != nil || tail.Output != "line4\nline5" {
		t.Fatalf("tail: %+v err %v", tail, err)
	}
	mid, err := m.Output(ctx(t), OutputOptions{PID: res.PID, Offset: 1, Length: 2})
	if err != nil || mid.Output != "line2\nline3" || mid.StartLine != 1 {
		t.Fatalf("range: %+v err %v", mid, err)
	}
}

func TestTerminateStopsTheProcessGroup(t *testing.T) {
	m := newTestManager(t)
	res, err := m.Start(ctx(t), StartOptions{Command: "sleep 300 & sleep 300", WaitMs: 300})
	if err != nil || res.State != Running {
		t.Fatalf("start: %+v err %v", res, err)
	}
	res, err = m.Terminate(ctx(t), res.PID)
	if err != nil || res.State != Exited || res.AlreadyExited {
		t.Fatalf("terminate: %+v err %v", res, err)
	}
	var gerr error
	for i := 0; i < 40; i++ {
		if gerr = syscall.Kill(-res.PID, 0); errors.Is(gerr, syscall.ESRCH) {
			return
		}
		time.Sleep(50 * time.Millisecond)
	}
	t.Fatalf("process group %d still exists: %v", res.PID, gerr)
}

func TestTerminateAnExitedSessionSignalsNothing(t *testing.T) {
	m := newTestManager(t)
	res, err := m.Start(ctx(t), StartOptions{Command: "true", WaitMs: 5000})
	if err != nil || res.State != Exited {
		t.Fatalf("start: %+v err %v", res, err)
	}
	res, err = m.Terminate(ctx(t), res.PID)
	if err != nil || !res.AlreadyExited || res.State != Exited || res.ExitCode == nil || *res.ExitCode != 0 {
		t.Fatalf("terminate: %+v err %v", res, err)
	}
}

// A process that has been reaped while its session is not yet marked exited (the
// reader is still draining its output) ended before the request: terminate signals
// nothing and says so.
func TestTerminateDuringTheDrainSignalsNothing(t *testing.T) {
	m := newTestManager(t)
	res, err := m.Start(ctx(t), StartOptions{Command: "exit 7", WaitMs: 5000})
	if err != nil || res.State != Exited {
		t.Fatalf("start: %+v err %v", res, err)
	}
	s, err := m.get(res.PID)
	if err != nil {
		t.Fatal(err)
	}
	s.mu.Lock()
	s.exited = false // back to the moment between the reap and the end of the drain
	s.mu.Unlock()
	go func() {
		time.Sleep(100 * time.Millisecond)
		s.mu.Lock()
		s.exited = true
		s.notifyLocked()
		s.mu.Unlock()
	}()
	res, err = m.Terminate(ctx(t), res.PID)
	if err != nil || !res.AlreadyExited || res.State != Exited || *res.ExitCode != 7 {
		t.Fatalf("terminate: %+v err %v", res, err)
	}
}

func newSmallBufferManager(t *testing.T) *Manager {
	t.Helper()
	m := NewManager(Config{Shell: "/bin/sh", Home: t.TempDir(), Env: PrepareEnv(os.Environ()), BootID: "test-boot", MaxBufferBytes: 4096})
	t.Cleanup(m.StopAll)
	return m
}

// seqLines is what seq prints for lines from to from+n-1 when line k holds k, as a
// range read returns it (no final newline).
func seqLines(from, n int) string {
	lines := make([]string, n)
	for i := range lines {
		lines[i] = strconv.Itoa(from + i)
	}
	return strings.Join(lines, "\n")
}

func firstLine(s string) string {
	line, _, _ := strings.Cut(s, "\n")
	return line
}

func droppedFrom(r Result, line int) bool {
	return r.DroppedFrom != nil && *r.DroppedFrom == line
}

// After the buffer has dropped old output, a read that asks for dropped lines gets
// the kept ones under their true numbers and says where the gap began; the counts
// follow from the true position, so the next page neither repeats nor skips a line.
func TestReadsAfterTheBufferDroppedLines(t *testing.T) {
	m := newSmallBufferManager(t)
	start, err := m.Start(ctx(t), StartOptions{Command: "seq 0 1999", WaitMs: 5000})
	if err != nil || start.State != Exited || start.TotalLines != 2000 {
		t.Fatalf("start: %+v err %v", start, err)
	}
	kept := start.StartLine
	if kept == 0 || firstLine(start.Output) != strconv.Itoa(kept) || !droppedFrom(start, 0) || start.Remaining != 0 {
		t.Errorf("start: first line %q at %d, droppedFrom %v, remaining %d", firstLine(start.Output), kept, start.DroppedFrom, start.Remaining)
	}
	pid := start.PID
	cases := []struct {
		name            string
		offset, length  int
		first, dropFrom int // dropFrom -1: no gap
	}{
		{"range before the kept lines", 5, 3, kept, 5},
		{"the page after it", kept + 3, 3, kept + 3, -1},
		{"tail longer than the kept lines", -5000, 2, kept, 0},
		{"tail inside the kept lines", -2, 2, 1998, -1},
		{"range inside the kept lines", kept + 10, 2, kept + 10, -1},
	}
	for _, c := range cases {
		got, err := m.Output(ctx(t), OutputOptions{PID: pid, Offset: c.offset, Length: c.length})
		wantDrop := c.dropFrom < 0 && got.DroppedFrom == nil || droppedFrom(got, c.dropFrom)
		if err != nil || got.StartLine != c.first || got.Output != seqLines(c.first, c.length) ||
			got.Remaining != 2000-c.first-c.length || got.LinesRead != c.length || !wantDrop {
			t.Errorf("%s: start %d, first line %q, lines %d, remaining %d, droppedFrom %v, err %v",
				c.name, got.StartLine, firstLine(got.Output), got.LinesRead, got.Remaining, got.DroppedFrom, err)
		}
	}
}

// Output that arrived after the last read and was dropped before the next one: the
// "new output" read starts at the oldest kept line and says which unread lines are gone.
func TestNewOutputAfterTheBufferDroppedUnreadLines(t *testing.T) {
	m := newSmallBufferManager(t)
	dir := t.TempDir()
	cmd := "echo first; while [ ! -e go ]; do sleep 0.02; done; seq 1 2000"
	res, err := m.Start(ctx(t), StartOptions{Command: cmd, Cwd: dir, WaitMs: 300})
	for seen := res.Output; err == nil && !strings.Contains(seen, "first"); seen += res.Output {
		res, err = m.Output(ctx(t), OutputOptions{PID: res.PID, WaitMs: 300})
	}
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "go"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	out, err := m.Output(ctx(t), OutputOptions{PID: res.PID, WaitMs: 5000})
	if err != nil || out.StartLine <= 1 || firstLine(out.Output) != strconv.Itoa(out.StartLine) || !droppedFrom(out, 1) ||
		out.Remaining != 0 || out.TotalLines != 2001 {
		t.Fatalf("new output: start %d, first line %q, droppedFrom %v, remaining %d, total %d, err %v",
			out.StartLine, firstLine(out.Output), out.DroppedFrom, out.Remaining, out.TotalLines, err)
	}
	again, err := m.Output(ctx(t), OutputOptions{PID: res.PID, WaitMs: 100})
	if err != nil || again.Output != "" || again.DroppedFrom != nil {
		t.Fatalf("read again: %+v err %v", again, err)
	}
}

// The output after an input, dropped in part before the reply: the reply starts at the
// oldest kept line and says the lines from the input on are gone.
func TestInputOutputAfterTheBufferDroppedLines(t *testing.T) {
	m := newSmallBufferManager(t)
	res, err := m.Start(ctx(t), StartOptions{Command: "read x; seq 0 1999", WaitMs: 300})
	if err != nil || res.State != Running {
		t.Fatalf("start: %+v err %v", res, err)
	}
	res, err = m.Input(ctx(t), InputOptions{PID: res.PID, Input: "go", WaitMs: 5000})
	if err != nil || res.State != Exited || res.StartLine == 0 || firstLine(res.Output) != strconv.Itoa(res.StartLine) ||
		!droppedFrom(res, 0) || res.Remaining != 0 {
		t.Fatalf("input: start %d, first line %q, droppedFrom %v, err %v", res.StartLine, firstLine(res.Output), res.DroppedFrom, err)
	}
}

func TestBlockedAndUnknown(t *testing.T) {
	m := newTestManager(t)
	if _, err := m.Start(ctx(t), StartOptions{Command: "reboot now"}); !errors.Is(err, errBlocked) {
		t.Fatalf("blocked: %v", err)
	}
	if _, err := m.Input(ctx(t), InputOptions{PID: 999999, Input: "x"}); !errors.Is(err, ErrNoSession) {
		t.Fatalf("unknown: %v", err)
	}
	if _, err := m.Start(ctx(t), StartOptions{Command: "  "}); err == nil {
		t.Fatal("an empty command should fail")
	}
}

func TestCaptureEnvFindsPath(t *testing.T) {
	bash, err := exec.LookPath("bash")
	if err != nil {
		t.Skip("bash not installed")
	}
	env, err := CaptureEnv(ctx(t), bash)
	if err != nil {
		t.Fatal(err)
	}
	found := false
	for _, kv := range env {
		found = found || strings.HasPrefix(kv, "PATH=")
	}
	if !found {
		t.Fatalf("no PATH in %d variables", len(env))
	}
	prepared := strings.Join(PrepareEnv(env), "\n")
	if !strings.Contains(prepared, "TERM=dumb") || !strings.Contains(prepared, "NO_COLOR=1") {
		t.Fatal("PrepareEnv did not set TERM and NO_COLOR")
	}
}

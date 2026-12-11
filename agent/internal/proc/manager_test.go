//go:build darwin || linux

package proc

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestLookShell(t *testing.T) {
	env := []string{"PATH=/usr/bin:/bin"}
	if got, err := lookShell("/bin/sh", env); err != nil || got != "/bin/sh" {
		t.Fatalf("absolute: %q %v", got, err)
	}
	if got, err := lookShell("sh", env); err != nil || filepath.Base(got) != "sh" {
		t.Fatalf("from PATH: %q %v", got, err)
	}
	if _, err := lookShell("no-such-shell-xyz", env); err == nil {
		t.Fatal("a missing shell should fail")
	}
}

func TestSweepKeepsOnlyRecentExitedSessions(t *testing.T) {
	capped := NewManager(Config{Shell: "/bin/sh", Home: t.TempDir(), Env: PrepareEnv(os.Environ()), MaxExited: 1})
	t.Cleanup(capped.StopAll)
	for i := 0; i < 3; i++ {
		if _, err := capped.Start(ctx(t), StartOptions{Command: "true", WaitMs: 5000}); err != nil {
			t.Fatal(err)
		}
	}
	if n := len(capped.List()); n != 1 {
		t.Fatalf("kept %d exited sessions, want 1", n)
	}
	expiring := NewManager(Config{Shell: "/bin/sh", Home: t.TempDir(), Env: PrepareEnv(os.Environ()), KeepExited: time.Millisecond})
	t.Cleanup(expiring.StopAll)
	if _, err := expiring.Start(ctx(t), StartOptions{Command: "true", WaitMs: 5000}); err != nil {
		t.Fatal(err)
	}
	time.Sleep(20 * time.Millisecond)
	if n := len(expiring.List()); n != 0 {
		t.Fatalf("kept %d expired sessions, want 0", n)
	}
}

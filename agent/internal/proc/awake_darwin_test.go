//go:build darwin

package proc

import (
	"fmt"
	"os/exec"
	"testing"
)

// Runs on a Mac only: the real caffeinate holds the Mac awake for a live process and ends with it.
func TestPlatformKeepAwakeHoldsUntilTheProcessExits(t *testing.T) {
	sleeper := exec.Command("sleep", "60")
	if err := sleeper.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = sleeper.Process.Kill(); _ = sleeper.Wait() })
	if err := platformKeepAwake(sleeper.Process.Pid); err != nil {
		t.Fatal(err)
	}
	pattern := fmt.Sprintf("caffeinate -i -w %d$", sleeper.Process.Pid)
	waitFor(t, "caffeinate to hold the process", func() bool { return exec.Command("pgrep", "-f", pattern).Run() == nil })
	_ = sleeper.Process.Kill()
	_ = sleeper.Wait()
	waitFor(t, "caffeinate to end with the process", func() bool { return exec.Command("pgrep", "-f", pattern).Run() != nil })
}

//go:build darwin || linux

package ps

import (
	"context"
	"os/exec"
	"testing"
)

func TestKillOfAnExitedProcessIsNotAnError(t *testing.T) {
	cmd := exec.Command("true")
	if err := cmd.Run(); err != nil {
		t.Fatal(err)
	}
	killed, err := Kill(context.Background(), cmd.Process.Pid, false, nil)
	if err != nil || len(killed) != 0 {
		t.Fatalf("killed %v err %v", killed, err)
	}
}

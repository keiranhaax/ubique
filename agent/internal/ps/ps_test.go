//go:build darwin || linux

package ps

import (
	"context"
	"os"
	"os/exec"
	"reflect"
	"syscall"
	"testing"
	"time"
)

func TestListIncludesThisProcess(t *testing.T) {
	procs, err := List(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	for _, p := range procs {
		if p.PID == os.Getpid() {
			return
		}
	}
	t.Fatalf("pid %d not in %d processes", os.Getpid(), len(procs))
}

func TestDescendantsChildrenFirst(t *testing.T) {
	procs := []Process{{PID: 10, PPID: 1}, {PID: 11, PPID: 10}, {PID: 12, PPID: 11}, {PID: 13, PPID: 10}, {PID: 20, PPID: 1}}
	got := Descendants(procs, 10)
	want := []int{12, 11, 13}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v, want %v", got, want)
	}
}

func TestKillTree(t *testing.T) {
	cmd := exec.Command("sh", "-c", "sleep 300 & sleep 300 & wait")
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	time.Sleep(300 * time.Millisecond)
	killed, err := Kill(context.Background(), cmd.Process.Pid, true, []int{os.Getpid()})
	if err != nil || len(killed) < 2 {
		t.Fatalf("killed %v err %v", killed, err)
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatal("process survived Kill")
	}
}

func TestKillRefusesProtectedAndInit(t *testing.T) {
	if _, err := Kill(context.Background(), os.Getpid(), false, []int{os.Getpid()}); err == nil {
		t.Error("killing a protected pid should fail")
	}
	if _, err := Kill(context.Background(), 1, false, nil); err == nil {
		t.Error("killing pid 1 should fail")
	}
}

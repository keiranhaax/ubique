package server

import (
	"net/http"
	"os/exec"
	"testing"
	"time"
)

// startOutsider runs a process the agent did not start: it stands in for whatever
// holds a PID after the process of a session has gone.
func startOutsider(t *testing.T) (int, <-chan struct{}) {
	t.Helper()
	cmd := exec.Command("sleep", "30")
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	done := make(chan struct{})
	go func() {
		_ = cmd.Wait()
		close(done)
	}()
	t.Cleanup(func() {
		_ = cmd.Process.Kill()
		<-done
	})
	return cmd.Process.Pid, done
}

// survives reports whether the process behind done is still running a moment later.
func survives(done <-chan struct{}) bool {
	select {
	case <-done:
		return false
	case <-time.After(300 * time.Millisecond):
		return true
	}
}

func (f *fixture) startSession(t *testing.T, command string, waitMs int) (int, map[string]any) {
	t.Helper()
	code, out := f.post(t, "/v1/proc/start", map[string]any{"command": command, "wait_ms": waitMs})
	if code != http.StatusOK {
		t.Fatalf("start %q: %d %v", command, code, out)
	}
	return int(out["pid"].(float64)), out
}

func TestKillWithAnEarlierBootIsRefused(t *testing.T) {
	f := newFixture(t)
	pid, done := startOutsider(t)
	code, out := f.post(t, "/v1/ps/kill", map[string]any{"pid": pid, "bootId": "earlier-boot"})
	if code != http.StatusConflict || errCode(out) != "agent_restarted" {
		t.Fatalf("kill with an earlier boot: %d %v", code, out)
	}
	if !survives(done) {
		t.Fatal("a kill for an earlier boot signalled the process now holding the PID")
	}
}

func TestKillWithThisBootSignalsOnlySessions(t *testing.T) {
	f := newFixture(t)
	pid, done := startOutsider(t)
	code, out := f.post(t, "/v1/ps/kill", map[string]any{"pid": pid, "bootId": f.srv.BootID()})
	if code != http.StatusNotFound || errCode(out) != "no_session" {
		t.Fatalf("kill of a non-session PID with a boot ID: %d %v", code, out)
	}
	if !survives(done) {
		t.Fatal("a kill meant for a session signalled a process that is not one")
	}
	spid, _ := f.startSession(t, "sleep 30", 200)
	code, out = f.post(t, "/v1/ps/kill", map[string]any{"pid": spid, "bootId": f.srv.BootID()})
	if code != http.StatusOK || out["session"] != true {
		t.Fatalf("kill of a live session: %d %v", code, out)
	}
}

func TestKillRefusesASessionThatHasExited(t *testing.T) {
	f := newFixture(t)
	spid, started := f.startSession(t, "true", 3000)
	if started["state"] != "exited" {
		t.Fatalf("session did not exit: %v", started)
	}
	code, out := f.post(t, "/v1/ps/kill", map[string]any{"pid": spid})
	if code != http.StatusConflict || errCode(out) != "exited" {
		t.Fatalf("kill of an exited session: %d %v", code, out)
	}
}

func TestKillWithoutBootStillKillsAnyProcess(t *testing.T) {
	f := newFixture(t)
	pid, done := startOutsider(t)
	code, out := f.post(t, "/v1/ps/kill", map[string]any{"pid": pid})
	if code != http.StatusOK || out["session"] != false {
		t.Fatalf("kill by PID: %d %v", code, out)
	}
	if survives(done) {
		t.Fatal("the process survived a kill by PID")
	}
}

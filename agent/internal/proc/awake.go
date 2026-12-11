//go:build darwin || linux

package proc

import (
	"os/exec"
	"strconv"
)

// startCaffeinate runs "caffeinate -i -w pid": the Mac stays out of idle sleep for as long as pid lives,
// and caffeinate ends by itself when pid exits. A goroutine waits for it, so it never lingers as a zombie.
// It is not a session: nothing lists it or counts it.
func startCaffeinate(path string, pid int) error {
	cmd := exec.Command(path, "-i", "-w", strconv.Itoa(pid))
	if err := cmd.Start(); err != nil {
		return err
	}
	go func() { _ = cmd.Wait() }()
	return nil
}

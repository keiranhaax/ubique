//go:build darwin

package proc

// platformKeepAwake keeps an idle Mac awake while a session's process runs, so a long job is not cut off
// by idle sleep; with no session running, the Mac can sleep.
func platformKeepAwake(pid int) error { return startCaffeinate("/usr/bin/caffeinate", pid) }

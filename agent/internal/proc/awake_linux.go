//go:build linux

package proc

// platformKeepAwake does nothing on Linux: the systemd user unit does not need it.
func platformKeepAwake(int) error { return nil }

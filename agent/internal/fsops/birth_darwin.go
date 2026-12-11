//go:build darwin

package fsops

import (
	"os"
	"syscall"
	"time"
)

func birthTime(_ string, info os.FileInfo) *time.Time {
	st, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		return nil
	}
	t := time.Unix(st.Birthtimespec.Sec, st.Birthtimespec.Nsec)
	return &t
}

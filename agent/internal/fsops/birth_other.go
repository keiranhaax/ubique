//go:build !darwin && !linux

package fsops

import (
	"os"
	"time"
)

func birthTime(string, os.FileInfo) *time.Time { return nil }

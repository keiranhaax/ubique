package fsops

import (
	"fmt"
	"io/fs"
	"os"
	"time"
)

// StatResult is Desktop Commander style metadata for one path.
type StatResult struct {
	Path           string     `json:"path"`
	Type           string     `json:"type"`
	Size           int64      `json:"size"`
	Mode           string     `json:"mode"`
	Permissions    string     `json:"permissions"`
	Modified       time.Time  `json:"modified"`
	Created        *time.Time `json:"created,omitempty"`
	Text           *bool      `json:"text,omitempty"`
	LineCount      *int       `json:"lineCount,omitempty"`
	LastLine       *int       `json:"lastLine,omitempty"`
	AppendPosition *int       `json:"appendPosition,omitempty"`
}

const lineInfoMaxBytes = 64 << 20

// Stat describes a path; regular text files also get line information.
func Stat(path string) (StatResult, error) {
	info, err := os.Stat(path)
	if err != nil {
		return StatResult{}, err
	}
	res := StatResult{
		Path:        path,
		Type:        fileType(info.Mode()),
		Size:        info.Size(),
		Mode:        fmt.Sprintf("%04o", info.Mode().Perm()),
		Permissions: info.Mode().String(),
		Modified:    info.ModTime(),
		Created:     birthTime(path, info),
	}
	if info.Mode().IsRegular() {
		addLineInfo(&res, path, info.Size())
	}
	return res, nil
}

func fileType(m fs.FileMode) string {
	switch {
	case m.IsDir():
		return "directory"
	case m.IsRegular():
		return "file"
	case m&fs.ModeSymlink != 0:
		return "symlink"
	}
	return "other"
}

func addLineInfo(res *StatResult, path string, size int64) {
	bin, err := isBinary(path)
	if err != nil {
		return
	}
	text := !bin
	res.Text = &text
	if bin || size > lineInfoMaxBytes {
		return
	}
	n, err := CountLines(path)
	if err != nil {
		return
	}
	last, appendAt := max(n-1, 0), n
	res.LineCount, res.LastLine, res.AppendPosition = &n, &last, &appendAt
}

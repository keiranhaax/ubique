// Package fsops implements the file operations behind the agent's /v1/fs endpoints.
// Callers pass paths that policy.Checker has already resolved and checked.
package fsops

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

// Errors the server maps to specific responses.
var (
	ErrBinary        = errors.New("binary file")
	ErrConflict      = errors.New("file does not match the expected state")
	ErrExists        = errors.New("destination already exists")
	ErrNoMatch       = errors.New("old text not found")
	ErrCountMismatch = errors.New("unexpected number of matches")
)

// Limits shared with the hub.
const (
	DefaultLineLimit = 1000
	MaxLineLimit     = 10000
	MaxReadBytes     = 32 << 20
	maxTextBytes     = 4 << 20
	maxEditBytes     = 32 << 20
	sniffBytes       = 8192
)

// IfAbsent, used as an ifMatch value, requires that the file does not exist yet.
const IfAbsent = "absent"

// ReadTextResult is one page of a text file.
type ReadTextResult struct {
	Content    string `json:"content"`
	StartLine  int    `json:"startLine"`
	LinesRead  int    `json:"linesRead"`
	TotalLines int    `json:"totalLines"`
	Remaining  int    `json:"remaining"`
	Truncated  bool   `json:"truncated"`
}

// ReadText reads lines [offset, offset+length) or, for a negative offset, the last -offset lines.
func ReadText(path string, offset, length int) (ReadTextResult, error) {
	if err := refuseBinary(path); err != nil {
		return ReadTextResult{}, err
	}
	f, err := os.Open(path)
	if err != nil {
		return ReadTextResult{}, err
	}
	defer f.Close()
	if offset < 0 {
		return readTail(f, -offset)
	}
	return readRange(f, offset, clampLength(length))
}

func refuseBinary(path string) error {
	bin, err := isBinary(path)
	if err != nil {
		return err
	}
	if bin {
		return fmt.Errorf("%w: %s", ErrBinary, path)
	}
	return nil
}

func isBinary(path string) (bool, error) {
	f, err := os.Open(path)
	if err != nil {
		return false, err
	}
	defer f.Close()
	buf := make([]byte, sniffBytes)
	n, err := io.ReadFull(f, buf)
	if err != nil && !errors.Is(err, io.EOF) && !errors.Is(err, io.ErrUnexpectedEOF) {
		return false, err
	}
	return bytes.IndexByte(buf[:n], 0) >= 0, nil
}

func clampLength(n int) int {
	switch {
	case n <= 0:
		return DefaultLineLimit
	case n > MaxLineLimit:
		return MaxLineLimit
	}
	return n
}

// eachLine calls fn for every line, without its line ending, and returns the line count.
func eachLine(r io.Reader, fn func(i int, line string)) (int, error) {
	br := bufio.NewReaderSize(r, 64*1024)
	n := 0
	for {
		line, err := br.ReadString('\n')
		if line != "" {
			fn(n, trimEOL(line))
			n++
		}
		if errors.Is(err, io.EOF) {
			return n, nil
		}
		if err != nil {
			return n, err
		}
	}
}

func trimEOL(s string) string {
	s = strings.TrimSuffix(s, "\n")
	return strings.TrimSuffix(s, "\r")
}

func readRange(r io.Reader, offset, length int) (ReadTextResult, error) {
	var b strings.Builder
	res := ReadTextResult{StartLine: offset}
	total, err := eachLine(r, func(i int, line string) {
		if i < offset || res.LinesRead >= length || res.Truncated {
			return
		}
		if b.Len()+len(line)+1 > maxTextBytes {
			res.Truncated = true
			return
		}
		if res.LinesRead > 0 {
			b.WriteByte('\n')
		}
		b.WriteString(line)
		res.LinesRead++
	})
	res.Content, res.TotalLines = b.String(), total
	res.Remaining = max(0, total-offset-res.LinesRead)
	return res, err
}

func readTail(r io.Reader, n int) (ReadTextResult, error) {
	n = min(n, MaxLineLimit)
	ring := make([]string, 0, n)
	total, err := eachLine(r, func(_ int, line string) {
		if len(ring) == n {
			ring = ring[1:]
		}
		ring = append(ring, line)
	})
	content := strings.Join(ring, "\n")
	res := ReadTextResult{StartLine: total - len(ring), LinesRead: len(ring), TotalLines: total}
	if len(content) > maxTextBytes {
		content, res.Truncated = content[len(content)-maxTextBytes:], true
	}
	res.Content = content
	return res, err
}

// ReadBytesResult is a byte range of a file.
type ReadBytesResult struct {
	Data   []byte `json:"data"`
	Offset int64  `json:"offset"`
	Size   int64  `json:"size"`
	EOF    bool   `json:"eof"`
	SHA256 string `json:"sha256,omitempty"`
}

// ReadBytes reads up to length bytes from offset; withHash adds the whole file's SHA-256.
func ReadBytes(path string, offset, length int64, withHash bool) (ReadBytesResult, error) {
	if offset < 0 {
		return ReadBytesResult{}, errors.New("offset must not be negative")
	}
	res, err := readByteRange(path, offset, clampBytes(length))
	if err != nil || !withHash {
		return res, err
	}
	if res.SHA256, err = HashFile(path); err != nil {
		return ReadBytesResult{}, err
	}
	return res, nil
}

func clampBytes(n int64) int64 {
	if n <= 0 || n > MaxReadBytes {
		return MaxReadBytes
	}
	return n
}

func readByteRange(path string, offset, length int64) (ReadBytesResult, error) {
	f, err := os.Open(path)
	if err != nil {
		return ReadBytesResult{}, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return ReadBytesResult{}, err
	}
	if info.IsDir() {
		return ReadBytesResult{}, fmt.Errorf("%s is a directory", path)
	}
	buf := make([]byte, max(0, min(length, info.Size()-offset)))
	n, err := f.ReadAt(buf, offset)
	if err != nil && !errors.Is(err, io.EOF) {
		return ReadBytesResult{}, err
	}
	return ReadBytesResult{Data: buf[:n], Offset: offset, Size: info.Size(), EOF: offset+int64(n) >= info.Size()}, nil
}

// WriteResult describes a file after a write.
type WriteResult struct {
	Path    string `json:"path"`
	Size    int64  `json:"size"`
	SHA256  string `json:"sha256"`
	Lines   int    `json:"lines"`
	Created bool   `json:"created"`
}

// Write replaces the content of (mode "rewrite") or extends (mode "append") a file. A
// rewrite creates a new file whole and keeps an existing file's identity (see writeExisting).
// ifMatch, when set, must equal the current SHA-256, or IfAbsent for a new file.
// The agent's changes to one path run one at a time, so the ifMatch check holds
// until the write lands.
func Write(path string, content []byte, mode, ifMatch string) (WriteResult, error) {
	defer changeLocks.lock(path)()
	return writeLocked(path, content, mode, ifMatch)
}

func writeLocked(path string, content []byte, mode, ifMatch string) (WriteResult, error) {
	exists, err := writeTarget(path)
	if err != nil {
		return WriteResult{}, err
	}
	if err := checkMatch(path, exists, ifMatch); err != nil {
		return WriteResult{}, err
	}
	switch mode {
	case "", "rewrite":
		err = rewrite(path, content, exists)
	case "append":
		err = appendFile(path, content)
	default:
		return WriteResult{}, fmt.Errorf("unknown write mode %q", mode)
	}
	if err != nil {
		return WriteResult{}, err
	}
	return describe(path, !exists)
}

func checkMatch(path string, exists bool, ifMatch string) error {
	switch {
	case ifMatch == "":
		return nil
	case ifMatch == IfAbsent && exists:
		return fmt.Errorf("%w: %s already exists", ErrConflict, path)
	case ifMatch == IfAbsent:
		return nil
	case !exists:
		return fmt.Errorf("%w: %s does not exist", ErrConflict, path)
	}
	sum, err := HashFile(path)
	if err != nil {
		return err
	}
	if !strings.EqualFold(sum, ifMatch) {
		return fmt.Errorf("%w: %s changed (sha256 %s)", ErrConflict, path, sum)
	}
	return nil
}

func appendFile(path string, content []byte) error {
	f, err := os.OpenFile(path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		return err
	}
	_, err = f.Write(content)
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	return err
}

func describe(path string, created bool) (WriteResult, error) {
	info, err := os.Stat(path)
	if err != nil {
		return WriteResult{}, err
	}
	sum, err := HashFile(path)
	if err != nil {
		return WriteResult{}, err
	}
	lines, err := CountLines(path)
	if err != nil {
		return WriteResult{}, err
	}
	return WriteResult{Path: path, Size: info.Size(), SHA256: sum, Lines: lines, Created: created}, nil
}

// HashFile returns the hex SHA-256 of a file's contents.
func HashFile(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

func hashBytes(b []byte) string {
	h := sha256.Sum256(b)
	return hex.EncodeToString(h[:])
}

// CountLines counts lines the way editors do: a last line without a newline still counts.
func CountLines(path string) (int, error) {
	f, err := os.Open(path)
	if err != nil {
		return 0, err
	}
	defer f.Close()
	buf := make([]byte, 64*1024)
	lines, total := 0, 0
	var last byte
	for {
		n, err := f.Read(buf)
		if n > 0 {
			lines += bytes.Count(buf[:n], []byte{'\n'})
			last, total = buf[n-1], total+n
		}
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			return 0, err
		}
	}
	if total > 0 && last != '\n' {
		lines++
	}
	return lines, nil
}

// EditResult reports an edit, or the closest near miss when nothing matched.
type EditResult struct {
	Replacements int       `json:"replacements"`
	Found        int       `json:"found"`
	SHA256       string    `json:"sha256,omitempty"`
	Lines        int       `json:"lines,omitempty"`
	NearMiss     *NearMiss `json:"nearMiss,omitempty"`
}

// EditText replaces old with replacement. It refuses unless old occurs exactly
// expected times (default 1); with no match it reports the closest near miss.
// It holds the path from its read to its write, so concurrent edits all apply.
func EditText(path, old, replacement string, expected int, ifMatch string) (EditResult, error) {
	if old == "" {
		return EditResult{}, errors.New("old text is empty")
	}
	if expected <= 0 {
		expected = 1
	}
	defer changeLocks.lock(path)()
	data, err := readEditable(path)
	if err != nil {
		return EditResult{}, err
	}
	sum := hashBytes(data)
	if ifMatch != "" && !strings.EqualFold(ifMatch, sum) {
		return EditResult{}, fmt.Errorf("%w: %s changed (sha256 %s)", ErrConflict, path, sum)
	}
	content := string(data)
	found := strings.Count(content, old)
	switch {
	case found == 0:
		return EditResult{NearMiss: FindNearMiss(content, old)}, fmt.Errorf("%w in %s", ErrNoMatch, path)
	case found != expected:
		return EditResult{Found: found}, fmt.Errorf("%w: expected %d, found %d", ErrCountMismatch, expected, found)
	}
	res, err := writeLocked(path, []byte(strings.ReplaceAll(content, old, replacement)), "rewrite", sum)
	if err != nil {
		return EditResult{}, err
	}
	return EditResult{Replacements: found, Found: found, SHA256: res.SHA256, Lines: res.Lines}, nil
}

func readEditable(path string) ([]byte, error) {
	info, err := os.Stat(path)
	if err != nil {
		return nil, err
	}
	if info.Size() > maxEditBytes {
		return nil, fmt.Errorf("%s is larger than %d bytes", path, maxEditBytes)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	if bytes.IndexByte(data[:min(len(data), sniffBytes)], 0) >= 0 {
		return nil, fmt.Errorf("%w: %s", ErrBinary, path)
	}
	return data, nil
}

// Mkdir creates a directory and its parents; created is false when it already existed.
func Mkdir(path string) (bool, error) {
	info, err := os.Stat(path)
	if err == nil {
		if info.IsDir() {
			return false, nil
		}
		return false, fmt.Errorf("%s exists and is not a directory", path)
	}
	if !errors.Is(err, fs.ErrNotExist) {
		return false, err
	}
	if err := os.MkdirAll(path, 0o755); err != nil {
		return false, err
	}
	return true, nil
}

// Move renames src to dst. It refuses to replace an existing dst unless overwrite is
// set, in one atomic step where the OS and filesystem allow it.
func Move(src, dst string, overwrite bool) error {
	return moveWith(renameNoReplace, src, dst, overwrite)
}

// moveWith is Move with the OS's no-replace rename passed in, so a test can stand in
// for another OS's behaviour.
func moveWith(noReplace func(src, dst string) error, src, dst string, overwrite bool) error {
	defer changeLocks.lock(src, dst)()
	info, err := os.Lstat(src)
	if err != nil {
		return err
	}
	if overwrite {
		err = os.Rename(src, dst)
	} else {
		err = moveNoReplaceTo(noReplace, src, dst, info)
	}
	if errors.Is(err, syscall.EXDEV) {
		return fmt.Errorf("cannot move across filesystems: %w", err)
	}
	return err
}

// moveNoReplaceTo moves src to dst unless dst exists. Whether dst is src itself is
// settled before any rename, because macOS's no-replace rename reports a rename onto
// the same file as done and changes nothing. A dst that is src's own entry spelled in
// another case (a case-insensitive volume) is a case change: a plain rename does it, and
// cannot replace anything, since dst is src.
func moveNoReplaceTo(noReplace func(src, dst string) error, src, dst string, info fs.FileInfo) error {
	switch targetOf(src, dst, info) {
	case dstIsSource:
		return fmt.Errorf("%w: %s", ErrExists, dst)
	case dstIsCaseChange:
		return os.Rename(src, dst)
	}
	return moveNoReplaceWith(noReplace, src, dst)
}

// moveNoReplaceWith renames with an atomic no-replace rename. Where the OS or the
// filesystem has none, it falls back to a check then a rename, which only a writer
// outside the agent can race.
func moveNoReplaceWith(rename func(src, dst string) error, src, dst string) error {
	err := rename(src, dst)
	switch {
	case errors.Is(err, fs.ErrExist):
		return fmt.Errorf("%w: %s", ErrExists, dst)
	case errors.Is(err, errors.ErrUnsupported), errors.Is(err, syscall.EINVAL):
		return checkThenRename(src, dst)
	}
	return err
}

// moveTarget says what a move's destination is in relation to its source.
type moveTarget int

const (
	dstIsOther      moveTarget = iota // another name, existing or not
	dstIsSource                       // src itself: the same path, or another name for it such as a hard link
	dstIsCaseChange                   // src's own entry, reached by a name that differs only in letter case
)

// targetOf compares dst with src, whose Lstat is info.
func targetOf(src, dst string, info fs.FileInfo) moveTarget {
	if filepath.Clean(src) == filepath.Clean(dst) {
		return dstIsSource
	}
	dstInfo, err := os.Lstat(dst)
	if err != nil || !os.SameFile(info, dstInfo) {
		return dstIsOther
	}
	return sameFileTarget(src, dst, info)
}

// sameFileTarget tells a case change from a second name for the same file. Two paths
// that differ only in case reach the same entry when the file has one name (or is a
// directory, which cannot be hard-linked); with more names they may be two links.
func sameFileTarget(src, dst string, info fs.FileInfo) moveTarget {
	if strings.EqualFold(src, dst) && (info.IsDir() || linkCount(info) == 1) {
		return dstIsCaseChange
	}
	return dstIsSource
}

// linkCount is the number of names a file has, or 0 where the OS does not say.
func linkCount(info fs.FileInfo) uint64 {
	if st, ok := info.Sys().(*syscall.Stat_t); ok {
		return uint64(st.Nlink)
	}
	return 0
}

func checkThenRename(src, dst string) error {
	if _, err := os.Lstat(dst); err == nil {
		return fmt.Errorf("%w: %s", ErrExists, dst)
	}
	return os.Rename(src, dst)
}

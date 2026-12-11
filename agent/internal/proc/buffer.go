// Package proc runs PTY-backed process sessions for the agent's /v1/proc endpoints.
package proc

import (
	"bytes"
	"regexp"
	"strings"
)

var (
	ansiRe          = regexp.MustCompile(`\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]`)
	incompleteEscRe = regexp.MustCompile(`\x1b(?:\[[0-9;?]*[ -/]*|\][^\x07\x1b]*)?$`)
)

// Buffer holds one session's cleaned output. Byte and line offsets are absolute
// and stay valid after old output is dropped to respect maxBytes.
type Buffer struct {
	text         []byte
	pending      []byte // raw bytes held back: a split escape sequence or a trailing CR
	droppedBytes int64
	droppedLines int
	cursor       int64 // absolute offset already returned by NewText
	cursorLine   int   // number of the line that holds cursor, known after it is dropped
	written      int64 // cleaned bytes ever appended
	maxBytes     int
}

// Page is what one read returns. Asked is the number of the line the read asked to
// start at; First is greater when the buffer has dropped that line.
type Page struct {
	Text      string
	First     int // absolute number of the first line in Text
	Asked     int
	Lines     int // lines in Text
	Remaining int // lines after Text
}

// DroppedFrom is the first line asked for that the buffer no longer keeps, or nil
// when it kept every line asked for.
func (p Page) DroppedFrom() *int {
	if p.Asked >= p.First {
		return nil
	}
	asked := p.Asked
	return &asked
}

// NewBuffer keeps at most maxBytes of output (defaultBufferBytes when maxBytes is not
// positive).
func NewBuffer(maxBytes int) *Buffer {
	if maxBytes <= 0 {
		maxBytes = defaultBufferBytes
	}
	return &Buffer{maxBytes: maxBytes}
}

// Append adds raw terminal output: escape sequences are removed, CRLF becomes LF,
// and a lone CR rewrites the current line the way a terminal shows it.
func (b *Buffer) Append(raw []byte) {
	data := append(append([]byte(nil), b.pending...), raw...)
	b.pending = nil
	if loc := incompleteEscRe.FindIndex(data); loc != nil {
		b.pending, data = append([]byte(nil), data[loc[0]:]...), data[:loc[0]]
	} else if n := len(data); n > 0 && data[n-1] == '\r' {
		b.pending, data = []byte{'\r'}, data[:n-1]
	}
	clean := bytes.ReplaceAll(ansiRe.ReplaceAll(data, nil), []byte("\r\n"), []byte("\n"))
	b.written += int64(len(clean))
	b.write(clean)
	b.trim()
}

func (b *Buffer) write(s []byte) {
	for len(s) > 0 {
		i := bytes.IndexByte(s, '\r')
		if i < 0 {
			b.text = append(b.text, s...)
			return
		}
		b.text = append(b.text, s[:i]...)
		b.dropPartialLine()
		s = s[i+1:]
	}
}

// dropPartialLine forgets the unfinished last line, which a carriage return overwrites.
func (b *Buffer) dropPartialLine() {
	start := bytes.LastIndexByte(b.text, '\n') + 1
	b.text = b.text[:start]
	if abs := b.droppedBytes + int64(start); b.cursor > abs {
		b.setCursor(abs)
	}
}

// setCursor moves the NewText cursor to absolute offset abs, which the buffer holds.
func (b *Buffer) setCursor(abs int64) {
	b.cursor, b.cursorLine = abs, b.LineAt(abs)
}

func (b *Buffer) trim() {
	for len(b.text) > b.maxBytes {
		half := len(b.text) / 2
		cut := bytes.IndexByte(b.text[half:], '\n')
		if cut < 0 {
			cut = half
		} else {
			cut += half + 1
		}
		b.droppedLines += bytes.Count(b.text[:cut], []byte{'\n'})
		b.droppedBytes += int64(cut)
		b.text = append([]byte(nil), b.text[cut:]...)
	}
}

// End is the absolute offset just past the newest output.
func (b *Buffer) End() int64 { return b.droppedBytes + int64(len(b.text)) }

// Written counts the cleaned bytes ever appended, escape sequences left out. Unlike
// End it never goes back when a carriage return rewrites a line.
func (b *Buffer) Written() int64 { return b.written }

// HasNew reports whether output arrived since the last NewText call.
func (b *Buffer) HasNew() bool { return b.End() > b.cursor }

// String returns the retained output.
func (b *Buffer) String() string { return string(b.text) }

// LastLine returns the unfinished last line, where a prompt would be.
func (b *Buffer) LastLine() string {
	return string(b.text[bytes.LastIndexByte(b.text, '\n')+1:])
}

// TotalLines counts every line ever written, a final unfinished line included.
func (b *Buffer) TotalLines() int {
	return b.droppedLines + countLines(b.text)
}

// LineAt returns the absolute line number that contains absolute offset abs.
func (b *Buffer) LineAt(abs int64) int {
	return b.droppedLines + bytes.Count(b.text[:b.rel(abs)], []byte{'\n'})
}

func (b *Buffer) rel(abs int64) int {
	r := abs - b.droppedBytes
	return int(min(max(r, 0), int64(len(b.text))))
}

func (b *Buffer) lines() []string {
	if len(b.text) == 0 {
		return nil
	}
	return strings.Split(strings.TrimSuffix(string(b.text), "\n"), "\n")
}

// NewText returns output written since the previous NewText call, at most
// maxLines lines.
func (b *Buffer) NewText(maxLines int) Page {
	p, next := b.from(b.cursor, b.cursorLine, maxLines)
	b.setCursor(next)
	return p
}

// Since returns output written after absolute offset abs, which was on line asked,
// at most maxLines lines, and moves the NewText cursor past what it returned.
func (b *Buffer) Since(abs int64, asked, maxLines int) Page {
	p, next := b.from(abs, asked, maxLines)
	if next > b.cursor {
		b.setCursor(next)
	}
	return p
}

// from returns at most maxLines lines of output from absolute offset abs, which was
// on line asked, and the absolute offset just past them. Output before the oldest
// kept byte is gone: the page then starts there.
func (b *Buffer) from(abs int64, asked, maxLines int) (Page, int64) {
	start := b.rel(abs)
	chunk := b.text[start:]
	end := cutLines(chunk, maxLines)
	return Page{
		Text: string(chunk[:end]), First: b.LineAt(abs), Asked: asked,
		Lines: countLines(chunk[:end]), Remaining: countLines(chunk[end:]),
	}, b.droppedBytes + int64(start+end)
}

// Lines returns up to length lines starting at absolute line offset, or at the
// oldest kept line when offset has been dropped.
func (b *Buffer) Lines(offset, length int) Page {
	first := max(offset, b.droppedLines)
	all := b.lines()
	start := min(first-b.droppedLines, len(all))
	return b.slice(all, start, min(start+length, len(all)), first, offset)
}

// Tail returns lines starting n lines from the end, or at the oldest kept line when
// that line has been dropped, at most length lines when length is positive.
func (b *Buffer) Tail(n, length int) Page {
	all := b.lines()
	start, end := max(len(all)-n, 0), len(all)
	if length > 0 {
		end = min(start+length, end)
	}
	return b.slice(all, start, end, b.droppedLines+start, max(b.TotalLines()-n, 0))
}

// slice is the page of kept lines all[start:end], whose first line is number first,
// for a read that asked to start at line asked.
func (b *Buffer) slice(all []string, start, end, first, asked int) Page {
	n := end - start
	return Page{
		Text: strings.Join(all[start:end], "\n"), First: first, Asked: asked,
		Lines: n, Remaining: max(0, b.TotalLines()-first-n),
	}
}

// cutLines returns the length of the prefix of s that holds at most n lines.
func cutLines(s []byte, n int) int {
	if n <= 0 {
		return len(s)
	}
	seen := 0
	for i, c := range s {
		if c == '\n' {
			if seen++; seen == n {
				return i + 1
			}
		}
	}
	return len(s)
}

func countLines(s []byte) int {
	n := bytes.Count(s, []byte{'\n'})
	if len(s) > 0 && s[len(s)-1] != '\n' {
		n++
	}
	return n
}

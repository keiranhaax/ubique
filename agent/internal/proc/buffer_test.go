package proc

import (
	"fmt"
	"testing"
)

func TestBufferNormalizesLineEndingsAndANSI(t *testing.T) {
	b := NewBuffer(1 << 20)
	b.Append([]byte("\x1b[32mgreen\x1b[0m\r\nnext\r\n"))
	if got := b.String(); got != "green\nnext\n" {
		t.Fatalf("got %q", got)
	}
}

func TestBufferCarriageReturnOverwritesTheLine(t *testing.T) {
	b := NewBuffer(1 << 20)
	b.Append([]byte("10%\r20%\r30%\ndone\n"))
	if got := b.String(); got != "30%\ndone\n" {
		t.Fatalf("got %q", got)
	}
}

func TestBufferEscapeSplitAcrossChunks(t *testing.T) {
	b := NewBuffer(1 << 20)
	b.Append([]byte("abc\x1b["))
	b.Append([]byte("31mred\n"))
	if got := b.String(); got != "abcred\n" {
		t.Fatalf("got %q", got)
	}
}

func TestBufferNewTextAdvancesTheCursor(t *testing.T) {
	b := NewBuffer(1 << 20)
	b.Append([]byte("a\nb\nc\n"))
	p := b.NewText(2)
	if p.Text != "a\nb\n" || p.Lines != 2 || p.Remaining != 1 || p.First != 0 {
		t.Fatalf("first: %+v", p)
	}
	if p = b.NewText(10); p.Text != "c\n" || p.First != 2 || p.DroppedFrom() != nil {
		t.Fatalf("second: %+v", p)
	}
	if p = b.NewText(10); p.Text != "" {
		t.Fatalf("third: %+v", p)
	}
}

func TestBufferLinesTailAndSince(t *testing.T) {
	b := NewBuffer(1 << 20)
	b.Append([]byte("l0\nl1\nl2\nl3\nl4\n"))
	if p := b.Lines(2, 2); p.Text != "l2\nl3" || p.Lines != 2 || p.First != 2 || p.Remaining != 1 {
		t.Fatalf("lines: %+v", p)
	}
	if p := b.Lines(7, 2); p.Text != "" || p.Lines != 0 || p.First != 7 || p.Remaining != 0 || p.DroppedFrom() != nil {
		t.Fatalf("lines past the end: %+v", p)
	}
	if p := b.Tail(2, 0); p.Text != "l3\nl4" || p.Lines != 2 || p.First != 3 {
		t.Fatalf("tail: %+v", p)
	}
	if p := b.Tail(4, 1); p.Text != "l1" || p.Lines != 1 || p.First != 1 || p.Remaining != 3 {
		t.Fatalf("tail with length: %+v", p)
	}
	if p := b.Tail(9, 0); p.First != 0 || p.Lines != 5 || p.DroppedFrom() != nil {
		t.Fatalf("tail longer than the output: %+v", p)
	}
	end := b.End()
	b.Append([]byte(">>> "))
	if p := b.Since(end, b.LineAt(end), 100); p.Text != ">>> " || p.First != 5 || p.DroppedFrom() != nil {
		t.Fatalf("since: %+v", p)
	}
	if b.LastLine() != ">>> " || b.TotalLines() != 6 {
		t.Fatalf("last line %q total %d", b.LastLine(), b.TotalLines())
	}
}

func TestBufferTrimKeepsAbsoluteLineNumbers(t *testing.T) {
	b := NewBuffer(64)
	for i := 0; i < 20; i++ {
		b.Append([]byte(fmt.Sprintf("line-%02d\n", i)))
	}
	if b.TotalLines() != 20 {
		t.Fatalf("total %d", b.TotalLines())
	}
	if p := b.Lines(19, 1); p.Text != "line-19" {
		t.Fatalf("got %+v", p)
	}
}

// numbered appends lines line-00 to line-(n-1) after what b holds, one per Append.
func numbered(b *Buffer, from, n int) {
	for i := from; i < from+n; i++ {
		b.Append([]byte(fmt.Sprintf("line-%02d\n", i)))
	}
}

func dropped(p Page) int {
	if d := p.DroppedFrom(); d != nil {
		return *d
	}
	return -1
}

func TestBufferReadsOfDroppedLinesStartAtTheOldestKeptLine(t *testing.T) {
	b := NewBuffer(64)
	numbered(b, 0, 20)
	kept := b.droppedLines
	if kept < 3 {
		t.Fatalf("only %d lines dropped", kept)
	}
	line := func(n int) string { return fmt.Sprintf("line-%02d", n) }
	cases := []struct {
		name      string
		page      Page
		first     int
		text      string
		remaining int
		dropped   int
	}{
		{"range from a dropped line", b.Lines(2, 2), kept, line(kept) + "\n" + line(kept+1), 20 - kept - 2, 2},
		{"range from the oldest kept line", b.Lines(kept, 1), kept, line(kept), 20 - kept - 1, -1},
		{"tail longer than the kept lines", b.Tail(30, 1), kept, line(kept), 20 - kept - 1, 0},
		{"tail inside the kept lines", b.Tail(2, 0), 18, line(18) + "\n" + line(19), 0, -1},
		{"new text from a dropped cursor", b.NewText(1), kept, line(kept) + "\n", 20 - kept - 1, 0},
		{"new text after it", b.NewText(1), kept + 1, line(kept+1) + "\n", 20 - kept - 2, -1},
	}
	for _, c := range cases {
		p := c.page
		if p.First != c.first || p.Text != c.text || p.Remaining != c.remaining || dropped(p) != c.dropped {
			t.Errorf("%s: %+v, dropped from %d", c.name, p, dropped(p))
		}
	}
}

func TestBufferSaysWhichUnreadLinesWereDropped(t *testing.T) {
	b := NewBuffer(64)
	numbered(b, 0, 2)
	b.NewText(0)
	mark := b.End()
	numbered(b, 2, 20)
	if p := b.NewText(0); p.First != b.droppedLines || p.First <= 2 || dropped(p) != 2 || p.Remaining != 0 {
		t.Fatalf("new text: %+v, dropped from %d", p, dropped(p))
	}
	if p := b.Since(mark, 2, 0); p.First != b.droppedLines || dropped(p) != 2 {
		t.Fatalf("since: %+v, dropped from %d", p, dropped(p))
	}
}

func TestBufferCarriageReturnKeepsTheCursorLine(t *testing.T) {
	b := NewBuffer(1 << 20)
	b.Append([]byte("a\nprogress 10%"))
	if p := b.NewText(0); p.Text != "a\nprogress 10%" {
		t.Fatalf("first: %+v", p)
	}
	b.Append([]byte("\rprogress 20%\n"))
	if p := b.NewText(0); p.Text != "progress 20%\n" || p.First != 1 || p.DroppedFrom() != nil {
		t.Fatalf("after the rewrite: %+v", p)
	}
}

func TestIsPrompt(t *testing.T) {
	yes := []string{">>> ", "... ", "> ", "In [3]: ", "(Pdb) ", "postgres=# ", "sqlite> ", "user@host:~$ ", "% ", "Continue? [y/N] ", "Password: ", "irb(main):001:0> ", ">>> >>> ", "... ... ", ">>> ... >>> "}
	no := []string{"", "hello world", "compiling 42 files"}
	for _, l := range yes {
		if !IsPrompt(l, nil) {
			t.Errorf("IsPrompt(%q) = false", l)
		}
	}
	for _, l := range no {
		if IsPrompt(l, nil) {
			t.Errorf("IsPrompt(%q) = true", l)
		}
	}
}

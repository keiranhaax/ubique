package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

// send posts body to path; unlike post it is safe to call from any goroutine.
func (f *fixture) send(path string, body any) (int, map[string]any) {
	data, _ := json.Marshal(body)
	req := httptest.NewRequest(http.MethodPost, path, bytes.NewReader(data))
	req.RemoteAddr = "127.0.0.1:5555"
	req.Header.Set("Authorization", "Bearer "+f.token)
	rec := httptest.NewRecorder()
	f.h.ServeHTTP(rec, req)
	var out map[string]any
	_ = json.Unmarshal(rec.Body.Bytes(), &out)
	return rec.Code, out
}

// sendAll posts every body to path at once and returns the status codes in order.
func (f *fixture) sendAll(path string, bodies []map[string]any) []int {
	codes := make([]int, len(bodies))
	start := make(chan struct{})
	var wg sync.WaitGroup
	for i, body := range bodies {
		wg.Add(1)
		go func(i int, body map[string]any) {
			defer wg.Done()
			<-start
			codes[i], _ = f.send(path, body)
		}(i, body)
	}
	close(start)
	wg.Wait()
	return codes
}

func countCode(codes []int, want int) int {
	n := 0
	for _, c := range codes {
		if c == want {
			n++
		}
	}
	return n
}

func fileSum(t *testing.T, p string) string {
	t.Helper()
	data, err := os.ReadFile(p)
	if err != nil {
		t.Fatal(err)
	}
	h := sha256.Sum256(data)
	return hex.EncodeToString(h[:])
}

func mustWriteFile(t *testing.T, p, content string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

const racers = 8

func TestConcurrentMovesNeverReplaceTheDestination(t *testing.T) {
	f := newFixture(t)
	for round := 0; round < 40; round++ {
		dir := filepath.Join(f.home, fmt.Sprintf("move%d", round))
		dst := filepath.Join(dir, "dst")
		bodies := make([]map[string]any, racers)
		for i := range bodies {
			src := filepath.Join(dir, fmt.Sprintf("src%d", i))
			mustWriteFile(t, src, fmt.Sprint(i))
			bodies[i] = map[string]any{"source": src, "destination": dst}
		}
		codes := f.sendAll("/v1/fs/move", bodies)
		if countCode(codes, http.StatusOK) != 1 || countCode(codes, http.StatusConflict) != racers-1 {
			t.Fatalf("round %d: codes %v; exactly one no-replace move may win", round, codes)
		}
		left, err := filepath.Glob(filepath.Join(dir, "src*"))
		if err != nil || len(left) != racers-1 {
			t.Fatalf("round %d: %d sources left (%v), want %d", round, len(left), err, racers-1)
		}
	}
}

func TestConcurrentConditionalWritesLetOneWin(t *testing.T) {
	f := newFixture(t)
	p := filepath.Join(f.home, "w.txt")
	mustWriteFile(t, p, "v0\n")
	for round := 0; round < 5; round++ {
		base := fileSum(t, p)
		bodies := make([]map[string]any, racers)
		for i := range bodies {
			bodies[i] = map[string]any{"path": p, "content": fmt.Sprintf("round %d writer %d\n", round, i), "ifMatch": base}
		}
		codes := f.sendAll("/v1/fs/write", bodies)
		if countCode(codes, http.StatusOK) != 1 || countCode(codes, http.StatusConflict) != racers-1 {
			t.Fatalf("round %d: codes %v; writes with the same ifMatch must let exactly one win", round, codes)
		}
	}
}

func keyedFile(n int, value string) string {
	var b strings.Builder
	for i := 0; i < n; i++ {
		fmt.Fprintf(&b, "key%d=%s\n", i, value)
	}
	return b.String()
}

func editBodies(p, ifMatch string) []map[string]any {
	bodies := make([]map[string]any, racers)
	for i := range bodies {
		bodies[i] = map[string]any{"path": p, "old": fmt.Sprintf("key%d=old", i), "new": fmt.Sprintf("key%d=new", i)}
		if ifMatch != "" {
			bodies[i]["ifMatch"] = ifMatch
		}
	}
	return bodies
}

func TestConcurrentEditsLoseNoUpdate(t *testing.T) {
	f := newFixture(t)
	for round := 0; round < 5; round++ {
		p := filepath.Join(f.home, fmt.Sprintf("edit%d.txt", round))
		mustWriteFile(t, p, keyedFile(racers, "old"))
		codes := f.sendAll("/v1/fs/edit_text", editBodies(p, ""))
		got, err := os.ReadFile(p)
		if err != nil {
			t.Fatal(err)
		}
		if countCode(codes, http.StatusOK) != racers || string(got) != keyedFile(racers, "new") {
			t.Fatalf("round %d: codes %v, file:\n%s", round, codes, got)
		}
	}
}

func TestConcurrentConditionalEditsLetOneWin(t *testing.T) {
	f := newFixture(t)
	for round := 0; round < 5; round++ {
		p := filepath.Join(f.home, fmt.Sprintf("cedit%d.txt", round))
		mustWriteFile(t, p, keyedFile(racers, "old"))
		codes := f.sendAll("/v1/fs/edit_text", editBodies(p, fileSum(t, p)))
		if countCode(codes, http.StatusOK) != 1 || countCode(codes, http.StatusConflict) != racers-1 {
			t.Fatalf("round %d: codes %v; edits with the same ifMatch must let exactly one win", round, codes)
		}
	}
}

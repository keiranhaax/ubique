package server

import (
	"net/http"
	"path/filepath"
	"strings"
	"testing"
)

func TestSearchStartRefusesAMissingPathAndABadPatternWithoutASession(t *testing.T) {
	f := newFixture(t)
	if !f.srv.search.Available() {
		t.Skip("ripgrep not installed")
	}
	missing := filepath.Join(f.home, "nope")
	status, out := f.post(t, "/v1/search/start", map[string]any{"path": missing, "pattern": "x", "searchType": "content"})
	msg, _ := out["error"].(map[string]any)["message"].(string)
	if status != http.StatusNotFound || errCode(out) != "not_found" || !strings.Contains(msg, missing) {
		t.Fatalf("missing path: %d %v", status, out)
	}
	status, out = f.post(t, "/v1/search/start", map[string]any{"path": f.home, "pattern": "(", "searchType": "content"})
	msg, _ = out["error"].(map[string]any)["message"].(string)
	if status != http.StatusBadRequest || errCode(out) != "bad_request" || !strings.Contains(msg, "regex parse error") {
		t.Fatalf("bad pattern: %d %v", status, out)
	}
	if _, list := f.post(t, "/v1/search/list", nil); len(list["sessions"].([]any)) != 0 {
		t.Fatalf("a refused search left a session: %v", list)
	}
}

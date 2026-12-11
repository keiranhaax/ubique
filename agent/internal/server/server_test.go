package server

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

type fixture struct {
	srv   *Server
	h     http.Handler
	token string
	home  string
	cfg   Config
}

func newFixture(t *testing.T) *fixture {
	t.Helper()
	home, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	token := strings.Repeat("a1", 32)
	tokenFile := filepath.Join(home, "token")
	if err := os.WriteFile(tokenFile, []byte(token+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	policyFile := filepath.Join(home, "policy.json")
	pol := `{"allowedDirectories":[],"blockedCommands":["reboot"],"protectedPaths":["~/protected"]}`
	if err := os.WriteFile(policyFile, []byte(pol), 0o644); err != nil {
		t.Fatal(err)
	}
	cfg := Config{
		DeviceID:       "test",
		Listen:         "127.0.0.1:0",
		AllowedSources: []string{"127.0.0.1"},
		TokenFile:      tokenFile,
		PolicyFile:     policyFile,
		StateDir:       filepath.Join(home, "state"),
		Shell:          "/bin/sh",
		MaxWaitMs:      5000,
	}
	srv, err := New(cfg, Options{Home: home, SkipEnvCapture: true})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)
	return &fixture{srv: srv, h: srv.Handler(), token: token, home: home, cfg: cfg}
}

func (f *fixture) call(t *testing.T, method, path, token, remote string, body any) (int, map[string]any) {
	t.Helper()
	var buf bytes.Buffer
	if body != nil {
		if err := json.NewEncoder(&buf).Encode(body); err != nil {
			t.Fatal(err)
		}
	}
	req := httptest.NewRequest(method, path, &buf)
	req.RemoteAddr = remote + ":5555"
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	rec := httptest.NewRecorder()
	f.h.ServeHTTP(rec, req)
	var out map[string]any
	_ = json.Unmarshal(rec.Body.Bytes(), &out)
	return rec.Code, out
}

func (f *fixture) post(t *testing.T, path string, body any) (int, map[string]any) {
	return f.call(t, http.MethodPost, path, f.token, "127.0.0.1", body)
}

func errCode(out map[string]any) string {
	e, _ := out["error"].(map[string]any)
	s, _ := e["code"].(string)
	return s
}

func TestRefusesUnknownSource(t *testing.T) {
	f := newFixture(t)
	if code, _ := f.call(t, http.MethodGet, "/v1/health", f.token, "100.64.9.9", nil); code != http.StatusForbidden {
		t.Fatalf("code %d", code)
	}
}

func TestRefusesMissingAndWrongToken(t *testing.T) {
	f := newFixture(t)
	for _, tok := range []string{"", "wrong"} {
		if code, _ := f.call(t, http.MethodGet, "/v1/health", tok, "127.0.0.1", nil); code != http.StatusUnauthorized {
			t.Fatalf("token %q: code %d", tok, code)
		}
	}
}

func TestHealth(t *testing.T) {
	f := newFixture(t)
	code, out := f.call(t, http.MethodGet, "/v1/health", f.token, "127.0.0.1", nil)
	if code != 200 || out["deviceId"] != "test" || out["bootId"] == "" || out["disabled"] != false {
		t.Fatalf("code %d out %v", code, out)
	}
}

func TestWriteReadRoundTrip(t *testing.T) {
	f := newFixture(t)
	p := filepath.Join(f.home, "x.txt")
	if code, out := f.post(t, "/v1/fs/write", map[string]any{"path": p, "content": "a\nb\n"}); code != 200 {
		t.Fatalf("write: %d %v", code, out)
	}
	code, out := f.post(t, "/v1/fs/read_text", map[string]any{"path": p, "offset": -1})
	if code != 200 || out["content"] != "b" {
		t.Fatalf("read: %d %v", code, out)
	}
}

func TestProtectedPathAndBlockedCommand(t *testing.T) {
	f := newFixture(t)
	code, out := f.post(t, "/v1/fs/write", map[string]any{"path": "~/protected/y.txt", "content": "x"})
	if code != http.StatusForbidden || errCode(out) != "denied" {
		t.Fatalf("protected: %d %v", code, out)
	}
	code, out = f.post(t, "/v1/proc/start", map[string]any{"command": "reboot"})
	if code != http.StatusForbidden || errCode(out) != "denied" {
		t.Fatalf("blocked: %d %v", code, out)
	}
}

func TestEditNearMissReturnsTheResult(t *testing.T) {
	f := newFixture(t)
	p := filepath.Join(f.home, "e.txt")
	if err := os.WriteFile(p, []byte("hello world\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	code, out := f.post(t, "/v1/fs/edit_text", map[string]any{"path": p, "old": "helo world", "new": "x"})
	res, _ := out["result"].(map[string]any)
	if code != http.StatusUnprocessableEntity || errCode(out) != "no_match" || res["nearMiss"] == nil {
		t.Fatalf("code %d out %v", code, out)
	}
}

func TestBootMismatchAndUnknownField(t *testing.T) {
	f := newFixture(t)
	code, out := f.post(t, "/v1/proc/output", map[string]any{"pid": 1, "bootId": "other"})
	if code != http.StatusConflict || errCode(out) != "agent_restarted" {
		t.Fatalf("boot: %d %v", code, out)
	}
	code, out = f.post(t, "/v1/fs/stat", map[string]any{"path": f.home, "bogus": 1})
	if code != http.StatusBadRequest {
		t.Fatalf("unknown field: %d %v", code, out)
	}
}

// A supervisor (launchd, systemd) that restarts the agent after a shutdown must not bring access back:
// the new run reads the same flag and refuses every route but health.
func TestDisabledFlagSurvivesARestart(t *testing.T) {
	f := newFixture(t)
	if code, out := f.post(t, "/v1/shutdown", nil); code != 200 {
		t.Fatalf("shutdown: %d %v", code, out)
	}
	f.srv.Close()
	srv, err := New(f.cfg, Options{Home: f.home, SkipEnvCapture: true})
	if err != nil {
		t.Fatalf("a restart over a disabled flag must start, not exit: %v", err)
	}
	t.Cleanup(srv.Close)
	again := &fixture{srv: srv, h: srv.Handler(), token: f.token, home: f.home, cfg: f.cfg}
	if code, out := again.post(t, "/v1/proc/start", map[string]any{"command": "true"}); code != http.StatusServiceUnavailable || errCode(out) != "disabled" {
		t.Fatalf("restarted agent served a request: %d %v", code, out)
	}
	if code, out := again.call(t, http.MethodGet, "/v1/health", f.token, "127.0.0.1", nil); code != 200 || out["disabled"] != true {
		t.Fatalf("health after restart: %d %v", code, out)
	}
}

func TestShutdownDisablesUntilEnabled(t *testing.T) {
	f := newFixture(t)
	if code, out := f.post(t, "/v1/shutdown", nil); code != 200 {
		t.Fatalf("shutdown: %d %v", code, out)
	}
	if code, _ := f.post(t, "/v1/fs/stat", map[string]any{"path": f.home}); code != http.StatusServiceUnavailable {
		t.Fatalf("disabled stat: %d", code)
	}
	if code, out := f.call(t, http.MethodGet, "/v1/health", f.token, "127.0.0.1", nil); code != 200 || out["disabled"] != true {
		t.Fatalf("health while disabled: %d %v", code, out)
	}
	if err := Enable(f.cfg.StateDir); err != nil {
		t.Fatal(err)
	}
	if code, _ := f.post(t, "/v1/fs/stat", map[string]any{"path": f.home}); code != 200 {
		t.Fatalf("after enable: %d", code)
	}
}

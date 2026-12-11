package main

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"ubique/agent/internal/server"
)

// TestCheckerPassesAgainstARealAgent runs every check against an in-process agent,
// which also exercises each server handler the way the hub will call it.
func TestCheckerPassesAgainstARealAgent(t *testing.T) {
	home, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	tokenPath := filepath.Join(home, "token")
	if err := os.WriteFile(tokenPath, []byte(strings.Repeat("c3", 32)), 0o600); err != nil {
		t.Fatal(err)
	}
	policyPath := filepath.Join(home, "policy.json")
	if err := os.WriteFile(policyPath, []byte(`{"blockedCommands":["mkfs"]}`), 0o644); err != nil {
		t.Fatal(err)
	}
	srv, err := server.New(server.Config{
		DeviceID: "check", Listen: "127.0.0.1:0", AllowedSources: []string{"127.0.0.1"},
		TokenFile: tokenPath, PolicyFile: policyPath, StateDir: filepath.Join(home, "state"), Shell: "/bin/sh", MaxWaitMs: 15000,
	}, server.Options{Home: home, SkipEnvCapture: true, Logf: func(string, ...any) {}})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	agent := httptest.NewServer(srv.Handler())
	defer agent.Close()
	page := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/html")
		_, _ = w.Write([]byte("<h1>fetched</h1>"))
	}))
	defer page.Close()

	var out bytes.Buffer
	if code := run([]string{"--url", agent.URL, "--token-file", tokenPath, "--fetch-url", page.URL}, &out); code != 0 {
		t.Fatalf("checks failed:\n%s", out.String())
	}
	if !strings.Contains(out.String(), "25 of 25 checks passed") {
		t.Fatalf("unexpected summary:\n%s", out.String())
	}
}

func TestRunNeedsURLAndTokenFile(t *testing.T) {
	var out bytes.Buffer
	if code := run(nil, &out); code != 2 {
		t.Fatalf("code %d", code)
	}
	if code := run([]string{"--url", "http://x", "--token-file", filepath.Join(t.TempDir(), "missing")}, &out); code != 2 {
		t.Fatalf("missing token file: code %d", code)
	}
}

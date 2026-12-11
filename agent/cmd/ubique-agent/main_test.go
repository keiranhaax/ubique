package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"ubique/agent/internal/server"
)

func TestRunDispatch(t *testing.T) {
	var out, errb bytes.Buffer
	if code := run([]string{"version"}, &out, &errb); code != 0 || strings.TrimSpace(out.String()) != server.Version {
		t.Fatalf("version: code %d out %q", code, out.String())
	}
	for _, args := range [][]string{nil, {"bogus"}} {
		if code := run(args, &out, &errb); code != 2 {
			t.Fatalf("%v: code %d", args, code)
		}
	}
	errb.Reset()
	if code := run([]string{"gen-token"}, &out, &errb); code != 1 || !strings.Contains(errb.String(), "--out is required") {
		t.Fatalf("gen-token without --out: code %d stderr %q", code, errb.String())
	}
}

func TestGenTokenWritesAPrivateTokenOnce(t *testing.T) {
	p := filepath.Join(t.TempDir(), "sub", "token")
	var out bytes.Buffer
	if err := genToken([]string{"--out", p}, &out); err != nil {
		t.Fatal(err)
	}
	first, _ := os.ReadFile(p)
	info, _ := os.Stat(p)
	if len(strings.TrimSpace(string(first))) != 64 || info.Mode().Perm() != 0o600 {
		t.Fatalf("token %q mode %v", first, info.Mode())
	}
	if err := genToken([]string{"--out", p}, &out); err == nil {
		t.Fatal("a second write without --force should fail")
	}
	if err := genToken([]string{"--out", p, "--force"}, &out); err != nil {
		t.Fatal(err)
	}
	if second, _ := os.ReadFile(p); string(second) == string(first) {
		t.Fatal("--force did not replace the token")
	}
}

func writeConfig(t *testing.T) (string, server.Config, string) {
	t.Helper()
	dir := t.TempDir()
	tokenPath := filepath.Join(dir, "token")
	if err := writeToken(tokenPath, false); err != nil {
		t.Fatal(err)
	}
	cfg := server.Config{
		DeviceID: "test", Listen: "127.0.0.1:0", AllowedSources: []string{"127.0.0.1"},
		TokenFile: tokenPath, StateDir: filepath.Join(dir, "state"), Shell: "/bin/sh",
	}
	data, err := json.Marshal(cfg)
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, "config.json")
	if err := os.WriteFile(path, data, 0o600); err != nil {
		t.Fatal(err)
	}
	tok, _ := os.ReadFile(tokenPath)
	return path, cfg, strings.TrimSpace(string(tok))
}

func TestEnableRemovesTheDisabledFlag(t *testing.T) {
	path, cfg, _ := writeConfig(t)
	flagFile := filepath.Join(cfg.StateDir, "disabled")
	if err := os.MkdirAll(cfg.StateDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(flagFile, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	var out bytes.Buffer
	if err := enable([]string{"--config", path}, &out); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(flagFile); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("the disabled flag is still there")
	}
	if err := enable([]string{"--config", filepath.Join(t.TempDir(), "missing.json")}, &out); err == nil {
		t.Fatal("a missing config should fail")
	}
}

func TestServeContextAnswersHealthThenStops(t *testing.T) {
	_, cfg, token := writeConfig(t)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	addrs, done := make(chan net.Addr, 1), make(chan error, 1)
	go func() {
		done <- serveContext(ctx, cfg, server.Options{SkipEnvCapture: true, Logf: t.Logf}, func(a net.Addr) { addrs <- a })
	}()
	var addr net.Addr
	select {
	case addr = <-addrs:
	case err := <-done:
		t.Fatal(err)
	case <-time.After(10 * time.Second):
		t.Fatal("the agent did not start")
	}
	req, _ := http.NewRequest(http.MethodGet, "http://"+addr.String()+"/v1/health", nil)
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("health: %d", resp.StatusCode)
	}
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the agent did not stop")
	}
}

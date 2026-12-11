package server

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestLoadConfig(t *testing.T) {
	dir := t.TempDir()
	put := func(name, body string) string {
		p := filepath.Join(dir, name)
		if err := os.WriteFile(p, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
		return p
	}
	cfg, err := LoadConfig(put("good.json", `{"device_id":"d","listen":"127.0.0.1:1","allowed_sources":["127.0.0.1"],"token_file":"t","state_dir":"s"}`))
	if err != nil || cfg.MaxWaitMs != 60000 {
		t.Fatalf("good: %+v %v", cfg, err)
	}
	if _, err := LoadConfig(put("unknown.json", `{"device_id":"d","bogus":1}`)); err == nil {
		t.Error("an unknown key should fail")
	}
	_, err = LoadConfig(put("missing.json", `{"device_id":"d"}`))
	if err == nil || !strings.Contains(err.Error(), "allowed_sources, listen, state_dir, token_file") {
		t.Errorf("missing fields: %v", err)
	}
	if _, err := LoadConfig(filepath.Join(dir, "nope.json")); err == nil {
		t.Error("a missing file should fail")
	}
}

func TestListenWithRetry(t *testing.T) {
	ln, err := ListenWithRetry(context.Background(), "127.0.0.1:0", t.Logf)
	if err != nil {
		t.Fatal(err)
	}
	ln.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 300*time.Millisecond)
	defer cancel()
	if _, err := ListenWithRetry(ctx, "192.0.2.1:0", t.Logf); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("unassigned address: %v", err)
	}
	if _, err := ListenWithRetry(context.Background(), "not-an-address", t.Logf); err == nil {
		t.Fatal("a malformed address should fail at once")
	}
}

func TestNewRejectsBadSetup(t *testing.T) {
	f := newFixture(t)
	short := filepath.Join(f.home, "short-token")
	if err := os.WriteFile(short, []byte("abc"), 0o600); err != nil {
		t.Fatal(err)
	}
	cases := map[string]func(c *Config){
		"short token":    func(c *Config) { c.TokenFile = short },
		"missing policy": func(c *Config) { c.PolicyFile = filepath.Join(f.home, "missing.json") },
		"no device id":   func(c *Config) { c.DeviceID = "" },
	}
	for name, change := range cases {
		cfg := f.cfg
		change(&cfg)
		if _, err := New(cfg, Options{Home: f.home, SkipEnvCapture: true}); err == nil {
			t.Errorf("%s: expected an error", name)
		}
	}
}

func TestNewCapturesTheLoginShellEnvironment(t *testing.T) {
	bash, err := exec.LookPath("bash")
	if err != nil {
		t.Skip("bash not installed")
	}
	f := newFixture(t)
	cfg := f.cfg
	cfg.Shell = bash
	srv, err := New(cfg, Options{Home: f.home, Logf: t.Logf})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	if !srv.envOK {
		t.Fatal("the login-shell environment was not captured")
	}
}

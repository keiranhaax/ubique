// Package server is the agent's authenticated HTTP API over Tailscale.
package server

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"

	"ubique/agent/internal/policy"
	"ubique/agent/internal/proc"
	"ubique/agent/internal/search"
)

// Version is the agent's version, reported by /v1/health.
const Version = "0.3.0"

const maxBody = 64 << 20

// Options adjust New for tests and embedding.
type Options struct {
	Home           string
	SkipEnvCapture bool
	Logf           func(format string, args ...any)
}

// Server serves the agent API.
type Server struct {
	cfg      Config
	token    []byte
	allowed  map[string]bool
	policy   *policy.Checker
	policyOK bool
	procs    *proc.Manager
	search   *search.Manager
	bootID   string
	started  time.Time
	home     string
	shell    string
	envOK    bool
	logf     func(string, ...any)
}

// New loads the token and policy, captures the login-shell environment and
// prepares the session managers.
func New(cfg Config, opt Options) (*Server, error) {
	if err := cfg.validate(); err != nil {
		return nil, err
	}
	home := opt.Home
	if home == "" {
		h, err := os.UserHomeDir()
		if err != nil {
			return nil, err
		}
		home = h
	}
	token, err := readToken(cfg.TokenFile)
	if err != nil {
		return nil, err
	}
	pol, err := policy.Load(cfg.PolicyFile, home)
	if err != nil {
		return nil, err
	}
	if err := os.MkdirAll(cfg.StateDir, 0o700); err != nil {
		return nil, err
	}
	s := &Server{
		cfg: cfg, token: token, allowed: map[string]bool{}, policy: pol, policyOK: ownedByOther(cfg.PolicyFile),
		bootID: randomHex(8), started: time.Now(), home: home, shell: pickShell(cfg.Shell), logf: opt.Logf,
	}
	if s.logf == nil {
		s.logf = log.Printf
	}
	for _, a := range cfg.AllowedSources {
		s.allowed[a] = true
	}
	env := s.environment(opt.SkipEnvCapture)
	s.procs = proc.NewManager(proc.Config{Shell: s.shell, Home: home, Env: env, Check: pol.CheckCommand, BootID: s.bootID, Logf: s.logf})
	s.search = search.NewManager(search.FindRipgrepIn(cfg.RipgrepPath, lookupEnv(env, "PATH")))
	return s, nil
}

func (s *Server) environment(skipCapture bool) []string {
	env := os.Environ()
	if !skipCapture {
		ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		defer cancel()
		captured, err := proc.CaptureEnv(ctx, s.shell)
		if err != nil {
			s.logf("login-shell environment capture failed, using the agent's own: %v", err)
		} else {
			env, s.envOK = captured, true
		}
	}
	return proc.PrepareEnv(env)
}

// BootID changes every time the agent starts; sessions belong to one boot.
func (s *Server) BootID() string { return s.bootID }

// Close stops every process and search session.
func (s *Server) Close() {
	s.procs.StopAll()
	s.search.StopAll()
}

// Handler returns the routed, authenticated API.
func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.Handle("GET /v1/health", jsonHandler(s, s.health))
	routes := map[string]http.Handler{
		"GET /v1/policy":           jsonHandler(s, s.getPolicy),
		"POST /v1/shutdown":        jsonHandler(s, s.shutdown),
		"POST /v1/fs/stat":         jsonHandler(s, s.fsStat),
		"POST /v1/fs/list":         jsonHandler(s, s.fsList),
		"POST /v1/fs/mkdir":        jsonHandler(s, s.fsMkdir),
		"POST /v1/fs/move":         jsonHandler(s, s.fsMove),
		"POST /v1/fs/read_text":    jsonHandler(s, s.fsReadText),
		"POST /v1/fs/read_bytes":   jsonHandler(s, s.fsReadBytes),
		"POST /v1/fs/write":        jsonHandler(s, s.fsWrite),
		"POST /v1/fs/edit_text":    jsonHandler(s, s.fsEditText),
		"POST /v1/search/start":    jsonHandler(s, s.searchStart),
		"POST /v1/search/results":  jsonHandler(s, s.searchResults),
		"POST /v1/search/stop":     jsonHandler(s, s.searchStop),
		"POST /v1/search/list":     jsonHandler(s, s.searchList),
		"POST /v1/proc/start":      jsonHandler(s, s.procStart),
		"POST /v1/proc/input":      jsonHandler(s, s.procInput),
		"POST /v1/proc/output":     jsonHandler(s, s.procOutput),
		"POST /v1/proc/terminate":  jsonHandler(s, s.procTerminate),
		"POST /v1/proc/sessions":   jsonHandler(s, s.procSessions),
		"POST /v1/ps/list":         jsonHandler(s, s.psList),
		"POST /v1/ps/kill":         jsonHandler(s, s.psKill),
		"POST /v1/fetch":           jsonHandler(s, s.fetchURL),
	}
	for pattern, h := range routes {
		mux.Handle(pattern, s.requireEnabled(h))
	}
	return s.logRequests(s.authenticate(mux))
}

// jsonHandler decodes a POST body into T (unknown fields are refused), applies the
// request deadline and writes fn's result, or the error with any partial result.
func jsonHandler[T any](s *Server, fn func(context.Context, T) (any, error)) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req T
		if r.Method == http.MethodPost {
			dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxBody))
			dec.DisallowUnknownFields()
			if err := dec.Decode(&req); err != nil && !errors.Is(err, io.EOF) {
				writeError(w, badRequest(err), nil)
				return
			}
		}
		ctx, cancel := context.WithTimeout(r.Context(), s.requestTimeout(r))
		defer cancel()
		res, err := fn(ctx, req)
		if err != nil {
			writeError(w, err, res)
			return
		}
		writeJSON(w, http.StatusOK, res)
	})
}

// requestTimeout honours X-Ubique-Timeout-Ms, bounded by the configured maximum wait.
func (s *Server) requestTimeout(r *http.Request) time.Duration {
	maxWait := time.Duration(s.cfg.MaxWaitMs) * time.Millisecond
	if ms, err := strconv.Atoi(r.Header.Get("X-Ubique-Timeout-Ms")); err == nil && ms > 0 {
		return min(time.Duration(ms)*time.Millisecond, maxWait+30*time.Second)
	}
	return maxWait + 5*time.Second
}

func (s *Server) authenticate(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !s.allowed[remoteIP(r.RemoteAddr)] {
			writeError(w, apiErr(http.StatusForbidden, "source_not_allowed", "requests from this address are not allowed"), nil)
			return
		}
		if !s.validToken(r.Header.Get("Authorization")) {
			writeError(w, apiErr(http.StatusUnauthorized, "unauthorized", "missing or invalid token"), nil)
			return
		}
		next.ServeHTTP(w, r)
	})
}

func (s *Server) validToken(header string) bool {
	tok, ok := strings.CutPrefix(header, "Bearer ")
	return ok && subtle.ConstantTimeCompare([]byte(tok), s.token) == 1
}

func (s *Server) requireEnabled(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if s.disabled() {
			writeError(w, apiErr(http.StatusServiceUnavailable, "disabled", "remote access to this device is turned off; run 'ubique-agent enable' on the device"), nil)
			return
		}
		next.ServeHTTP(w, r)
	})
}

type statusRecorder struct {
	http.ResponseWriter
	status int
}

func (r *statusRecorder) WriteHeader(code int) {
	r.status = code
	r.ResponseWriter.WriteHeader(code)
}

func (s *Server) logRequests(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		rec := &statusRecorder{ResponseWriter: w, status: http.StatusOK}
		next.ServeHTTP(rec, r)
		s.logf("%s %s %d %dms from %s", r.Method, r.URL.Path, rec.status, time.Since(start).Milliseconds(), remoteIP(r.RemoteAddr))
	})
}

func (s *Server) disabledFlag() string { return filepath.Join(s.cfg.StateDir, "disabled") }

func (s *Server) disabled() bool {
	_, err := os.Stat(s.disabledFlag())
	return err == nil
}

// Enable removes the flag that shutdown leaves, turning remote access back on.
func Enable(stateDir string) error {
	err := os.Remove(filepath.Join(stateDir, "disabled"))
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	return err
}

// ListenWithRetry listens on addr, retrying while the address is not assigned yet
// (the tailnet interface can come up after the agent starts).
func ListenWithRetry(ctx context.Context, addr string, logf func(string, ...any)) (net.Listener, error) {
	for {
		ln, err := net.Listen("tcp", addr)
		if err == nil {
			return ln, nil
		}
		if !errors.Is(err, syscall.EADDRNOTAVAIL) {
			return nil, err
		}
		logf("waiting for %s to become available: %v", addr, err)
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(2 * time.Second):
		}
	}
}

func remoteIP(addr string) string {
	host, _, err := net.SplitHostPort(addr)
	if err != nil {
		host = addr
	}
	if i := strings.IndexByte(host, '%'); i >= 0 {
		host = host[:i]
	}
	return host
}

func readToken(path string) ([]byte, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read token: %w", err)
	}
	tok := strings.TrimSpace(string(data))
	if len(tok) < 32 {
		return nil, fmt.Errorf("token in %s is shorter than 32 characters", path)
	}
	return []byte(tok), nil
}

// ownedByOther reports whether the policy file is owned by another user and not
// writable by group or others, so this agent's user cannot change it.
func ownedByOther(path string) bool {
	if path == "" {
		return false
	}
	info, err := os.Stat(path)
	if err != nil {
		return false
	}
	st, ok := info.Sys().(*syscall.Stat_t)
	return ok && int(st.Uid) != os.Getuid() && info.Mode().Perm()&0o022 == 0
}

func pickShell(configured string) string {
	switch {
	case configured != "":
		return configured
	case os.Getenv("SHELL") != "":
		return os.Getenv("SHELL")
	}
	return "/bin/sh"
}

func lookupEnv(env []string, key string) string {
	for i := len(env) - 1; i >= 0; i-- {
		if k, v, ok := strings.Cut(env[i], "="); ok && k == key {
			return v
		}
	}
	return ""
}

func randomHex(n int) string {
	b := make([]byte, n)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

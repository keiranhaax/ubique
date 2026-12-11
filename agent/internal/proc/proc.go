//go:build darwin || linux

package proc

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/creack/pty"
	"golang.org/x/sys/unix"
)

// Errors the server maps to specific responses.
var (
	ErrNoSession = errors.New("no such process session")
	ErrTooMany   = errors.New("too many process sessions")
	// ErrExited refuses to signal a session whose process has ended: its PID may
	// already belong to another process.
	ErrExited = errors.New("process session has exited")
)

// State is what a session is doing, as Desktop Commander reports it.
type State string

// Session states.
const (
	Running State = "running"
	Waiting State = "waiting_for_input"
	Exited  State = "exited"
)

const (
	defaultStartWait  = 3 * time.Second
	defaultInputWait  = 8 * time.Second
	defaultOutputWait = 3 * time.Second
	promptQuiet       = 150 * time.Millisecond
	outputQuiet       = 300 * time.Millisecond
	pollInterval      = 25 * time.Millisecond
	maxSessions       = 64
	keepExited        = time.Hour
	maxExited         = 100
)

// Config sets up a Manager.
type Config struct {
	Shell          string
	Home           string
	Env            []string
	Check          func(command string) error
	BootID         string
	MaxBufferBytes int
	KeepExited     time.Duration // how long exited sessions stay readable (default 1h)
	MaxExited      int           // exited sessions kept at most (default 100)
	// KeepAwake runs once for each session, right after its process starts; it must return quickly. The
	// default keeps an idle Mac awake while the process runs (nothing on Linux). A failure is logged and
	// never fails the session.
	KeepAwake func(pid int) error
	Logf      func(format string, args ...any) // default: no logging
}

// Manager owns every process session on the device.
type Manager struct {
	cfg      Config
	mu       sync.Mutex
	sessions map[int]*Session
}

// NewManager returns an empty Manager.
func NewManager(cfg Config) *Manager {
	if cfg.Check == nil {
		cfg.Check = func(string) error { return nil }
	}
	if cfg.Shell == "" {
		cfg.Shell = "/bin/sh"
	}
	if cfg.KeepAwake == nil {
		cfg.KeepAwake = platformKeepAwake
	}
	if cfg.Logf == nil {
		cfg.Logf = func(string, ...any) {}
	}
	if cfg.KeepExited <= 0 {
		cfg.KeepExited = keepExited
	}
	if cfg.MaxExited <= 0 {
		cfg.MaxExited = maxExited
	}
	return &Manager{cfg: cfg, sessions: map[int]*Session{}}
}

// StartOptions follow start_process.
type StartOptions struct {
	Command string
	Shell   string
	Cwd     string
	WaitMs  int
	Length  int
	Prompts []string
}

// InputOptions follow interact_with_process.
type InputOptions struct {
	PID           int
	Input         string
	WaitMs        int
	WaitForPrompt *bool
	Prompts       []string
	Length        int
}

// OutputOptions follow read_process_output: offset 0 means new output since the last read.
type OutputOptions struct {
	PID    int
	Offset int
	Length int
	WaitMs int
}

// Result is a session's state plus the output a call returned.
type Result struct {
	BootID     string `json:"bootId"`
	PID        int    `json:"pid"`
	State      State  `json:"state"`
	ExitCode   *int   `json:"exitCode,omitempty"`
	Output     string `json:"output"`
	StartLine  int    `json:"startLine"`
	LinesRead  int    `json:"linesRead"`
	TotalLines int    `json:"totalLines"`
	Remaining  int    `json:"remaining"`
	RuntimeMs  int64  `json:"runtimeMs"`
	// AlreadyExited, in a terminate result, says that the process had ended before
	// the request came, so nothing was signalled.
	AlreadyExited bool `json:"alreadyExited,omitempty"`
	// DroppedFrom is the first line the read asked for that the buffer no longer
	// keeps: lines DroppedFrom to StartLine-1 are gone. Absent when the buffer kept
	// every line asked for.
	DroppedFrom *int `json:"droppedFrom,omitempty"`
}

// Info is one row of list_sessions.
type Info struct {
	PID       int       `json:"pid"`
	Command   string    `json:"command"`
	State     State     `json:"state"`
	Blocked   bool      `json:"blocked"`
	StartedAt time.Time `json:"startedAt"`
	RuntimeMs int64     `json:"runtimeMs"`
	ExitCode  *int      `json:"exitCode,omitempty"`
}

// Session is one command running in its own PTY and process group.
type Session struct {
	pid     int
	command string
	started time.Time
	cmd     *exec.Cmd
	ptmx    *os.File

	mu        sync.Mutex
	changed   chan struct{}
	out       *Buffer
	lastOut   time.Time
	inputMark int64 // out.Written() when input was last sent; -1 before any
	readDone  bool
	reaped    bool // the process was waited for, so its PID may be reused
	exited    bool
	exitCode  int
	ended     time.Time
}

// Start runs command through the shell and waits until it exits, shows a
// prompt, or the wait ends; the process keeps running after the call returns.
func (m *Manager) Start(ctx context.Context, o StartOptions) (Result, error) {
	if strings.TrimSpace(o.Command) == "" {
		return Result{}, errors.New("command is required")
	}
	if err := m.cfg.Check(o.Command); err != nil {
		return Result{}, err
	}
	prompts, err := CompilePrompts(o.Prompts)
	if err != nil {
		return Result{}, err
	}
	if err := m.reserve(); err != nil {
		return Result{}, err
	}
	shell, err := lookShell(firstNonEmpty(o.Shell, m.cfg.Shell), m.cfg.Env)
	if err != nil {
		return Result{}, err
	}
	s, err := spawn(shell, o.Command, firstNonEmpty(o.Cwd, m.cfg.Home), m.cfg.Env, m.cfg.MaxBufferBytes)
	if err != nil {
		return Result{}, err
	}
	m.mu.Lock()
	m.sessions[s.pid] = s
	m.mu.Unlock()
	if err := m.cfg.KeepAwake(s.pid); err != nil {
		m.cfg.Logf("keep-awake helper for pid %d failed: %v", s.pid, err)
	}
	s.waitUntil(ctx, deadline(o.WaitMs, defaultStartWait), promptOrExit(prompts, -1))
	return s.read(readMode{length: lineLimit(o.Length)}, prompts, m.cfg.BootID), nil
}

// Input writes a line to a session and returns the output it produced.
func (m *Manager) Input(ctx context.Context, o InputOptions) (Result, error) {
	s, err := m.get(o.PID)
	if err != nil {
		return Result{}, err
	}
	prompts, err := CompilePrompts(o.Prompts)
	if err != nil {
		return Result{}, err
	}
	exited, before, beforeLine := s.markInput()
	if exited {
		return s.read(readMode{length: lineLimit(o.Length)}, prompts, m.cfg.BootID), fmt.Errorf("process %d has exited", o.PID)
	}
	data := o.Input
	if !strings.HasSuffix(data, "\n") {
		data += "\n"
	}
	if _, err := s.ptmx.Write([]byte(data)); err != nil {
		return Result{}, err
	}
	if o.WaitForPrompt == nil || *o.WaitForPrompt {
		s.waitUntil(ctx, deadline(o.WaitMs, defaultInputWait), promptOrExit(prompts, before))
	} else {
		s.waitUntil(ctx, time.Now().Add(outputQuiet), func(v view) bool { return v.exited })
	}
	res := s.read(readMode{since: before, sinceLine: beforeLine, useSince: true, length: lineLimit(o.Length)}, prompts, m.cfg.BootID)
	res.Output = stripEcho(res.Output, o.Input)
	return res, nil
}

// Output reads a session's output. With offset 0 it waits for new output.
func (m *Manager) Output(ctx context.Context, o OutputOptions) (Result, error) {
	s, err := m.get(o.PID)
	if err != nil {
		return Result{}, err
	}
	if o.Offset == 0 {
		s.mu.Lock()
		cursor := s.out.cursor
		s.mu.Unlock()
		s.waitUntil(ctx, deadline(o.WaitMs, defaultOutputWait), newOutputOrExit(cursor))
	}
	return s.read(readMode{offset: o.Offset, length: lineLimit(o.Length)}, nil, m.cfg.BootID), nil
}

// Terminate sends SIGTERM to the session's process group, then SIGKILL if needed.
// When the process had already ended, nothing is signalled and the result says
// AlreadyExited.
func (m *Manager) Terminate(ctx context.Context, pid int) (Result, error) {
	s, err := m.get(pid)
	if err != nil {
		return Result{}, err
	}
	signalled := false
	for _, sig := range []syscall.Signal{syscall.SIGTERM, syscall.SIGKILL} {
		if s.isExited() {
			break
		}
		// Refused once the process is reaped; the wait then sees the exit.
		if s.signal(sig) == nil {
			signalled = true
		}
		s.waitUntil(ctx, time.Now().Add(3*time.Second), func(v view) bool { return v.exited })
	}
	res := s.read(readMode{length: lineLimit(0)}, nil, m.cfg.BootID)
	res.AlreadyExited = !signalled && res.State == Exited
	return res, nil
}

// Kill sends SIGKILL to a running session's process group. It returns ErrNoSession
// when pid is not a session, and ErrExited, signalling nothing, when the session's
// process has ended.
func (m *Manager) Kill(pid int) error {
	s, err := m.get(pid)
	if err != nil {
		return err
	}
	return s.signal(syscall.SIGKILL)
}

// List describes every session, oldest first.
func (m *Manager) List() []Info {
	m.mu.Lock()
	m.sweepLocked()
	all := make([]*Session, 0, len(m.sessions))
	for _, s := range m.sessions {
		all = append(all, s)
	}
	m.mu.Unlock()
	sort.Slice(all, func(i, j int) bool { return all[i].started.Before(all[j].started) })
	out := make([]Info, 0, len(all))
	for _, s := range all {
		out = append(out, s.info())
	}
	return out
}

// StopAll kills every running session.
func (m *Manager) StopAll() {
	m.mu.Lock()
	defer m.mu.Unlock()
	for _, s := range m.sessions {
		_ = s.signal(syscall.SIGKILL)
	}
}

func (m *Manager) get(pid int) (*Session, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	s, ok := m.sessions[pid]
	if !ok {
		return nil, fmt.Errorf("%w: pid %d", ErrNoSession, pid)
	}
	return s, nil
}

func (m *Manager) reserve() error {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.sweepLocked()
	active := 0
	for _, s := range m.sessions {
		if !s.isExited() {
			active++
		}
	}
	if active >= maxSessions {
		return ErrTooMany
	}
	return nil
}

// sweepLocked forgets exited sessions after keepExited, and the oldest beyond maxExited.
func (m *Manager) sweepLocked() {
	var exited []*Session
	for pid, s := range m.sessions {
		ended, ok := s.endedAt()
		if !ok {
			continue
		}
		if time.Since(ended) > m.cfg.KeepExited {
			delete(m.sessions, pid)
			continue
		}
		exited = append(exited, s)
	}
	if len(exited) <= m.cfg.MaxExited {
		return
	}
	sort.Slice(exited, func(i, j int) bool {
		a, _ := exited[i].endedAt()
		b, _ := exited[j].endedAt()
		return a.Before(b)
	})
	for _, s := range exited[:len(exited)-m.cfg.MaxExited] {
		delete(m.sessions, s.pid)
	}
}

func spawn(shell, command, cwd string, env []string, maxBuf int) (*Session, error) {
	ptmx, tty, err := pty.Open()
	if err != nil {
		return nil, err
	}
	defer tty.Close()
	if err := disableEcho(tty); err != nil {
		ptmx.Close()
		return nil, err
	}
	_ = pty.Setsize(tty, &pty.Winsize{Rows: 50, Cols: 200})
	cmd := exec.Command(shell, "-c", command)
	cmd.Dir, cmd.Env = cwd, env
	cmd.Stdin, cmd.Stdout, cmd.Stderr = tty, tty, tty
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true, Setctty: true}
	if err := cmd.Start(); err != nil {
		ptmx.Close()
		return nil, err
	}
	now := time.Now()
	s := &Session{
		pid: cmd.Process.Pid, command: command, started: now, lastOut: now, inputMark: -1,
		cmd: cmd, ptmx: ptmx, changed: make(chan struct{}), out: NewBuffer(maxBuf),
	}
	go s.readLoop()
	go s.waitLoop()
	return s, nil
}

func disableEcho(tty *os.File) error {
	fd := int(tty.Fd())
	t, err := unix.IoctlGetTermios(fd, getTermios)
	if err != nil {
		return err
	}
	t.Lflag &^= unix.ECHO | unix.ECHONL
	return unix.IoctlSetTermios(fd, setTermios, t)
}

func (s *Session) readLoop() {
	buf := make([]byte, 32*1024)
	for {
		n, err := s.ptmx.Read(buf)
		s.mu.Lock()
		if n > 0 {
			s.out.Append(buf[:n])
			s.lastOut = time.Now()
		}
		if err != nil {
			s.readDone = true
		}
		s.notifyLocked()
		s.mu.Unlock()
		if err != nil {
			return
		}
	}
}

func (s *Session) waitLoop() {
	_ = s.cmd.Wait()
	s.mu.Lock()
	s.reaped = true
	s.mu.Unlock()
	// Let the reader drain what the process wrote before it exited.
	drainBy := time.Now().Add(300 * time.Millisecond)
	for time.Now().Before(drainBy) && !s.isReadDone() {
		time.Sleep(10 * time.Millisecond)
	}
	_ = s.ptmx.Close()
	s.mu.Lock()
	s.exited, s.exitCode, s.ended = true, exitCodeOf(s.cmd.ProcessState), time.Now()
	s.notifyLocked()
	s.mu.Unlock()
}

func exitCodeOf(state *os.ProcessState) int {
	if state == nil {
		return -1
	}
	if ws, ok := state.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
		return 128 + int(ws.Signal())
	}
	return state.ExitCode()
}

func (s *Session) notifyLocked() {
	close(s.changed)
	s.changed = make(chan struct{})
}

// signal sends sig to the session's process group until its process is reaped;
// after that the PID may belong to another process, so it refuses with ErrExited.
func (s *Session) signal(sig syscall.Signal) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.reaped {
		return fmt.Errorf("%w: pid %d ended, and the PID may now belong to another process", ErrExited, s.pid)
	}
	_ = syscall.Kill(-s.pid, sig)
	return nil
}

// markInput records the output position at which input is being sent, and returns
// whether the session has exited, where its output ends and the number of that line.
func (s *Session) markInput() (bool, int64, int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.inputMark = s.out.Written()
	end := s.out.End()
	return s.exited, end, s.out.LineAt(end)
}

func (s *Session) isExited() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.exited
}

func (s *Session) isReadDone() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.readDone
}

func (s *Session) endedAt() (time.Time, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.ended, s.exited
}

type view struct {
	exited   bool
	end      int64
	lastLine string
	quiet    time.Duration
}

func (s *Session) view() (view, <-chan struct{}) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return view{exited: s.exited, end: s.out.End(), lastLine: s.out.LastLine(), quiet: time.Since(s.lastOut)}, s.changed
}

// waitUntil blocks until done holds, the deadline passes or ctx ends.
func (s *Session) waitUntil(ctx context.Context, until time.Time, done func(view) bool) {
	for {
		v, changed := s.view()
		if done(v) || !time.Now().Before(until) {
			return
		}
		t := time.NewTimer(min(time.Until(until), pollInterval))
		select {
		case <-ctx.Done():
			t.Stop()
			return
		case <-changed:
		case <-t.C:
		}
		t.Stop()
	}
}

func promptOrExit(prompts []*regexp.Regexp, after int64) func(view) bool {
	return func(v view) bool {
		return v.exited || (v.end > after && v.quiet >= promptQuiet && IsPrompt(v.lastLine, prompts))
	}
}

func newOutputOrExit(after int64) func(view) bool {
	return func(v view) bool {
		if v.exited {
			return true
		}
		if v.end <= after {
			return false
		}
		return v.quiet >= outputQuiet || (v.quiet >= promptQuiet && IsPrompt(v.lastLine, nil))
	}
}

type readMode struct {
	offset    int
	length    int
	since     int64
	sinceLine int // the number of the line that holds since
	useSince  bool
}

// page reads what r asks for: output after since, new output (offset 0), lines from
// offset, or the last -offset lines.
func (r readMode) page(b *Buffer) Page {
	switch {
	case r.useSince:
		return b.Since(r.since, r.sinceLine, r.length)
	case r.offset == 0:
		return b.NewText(r.length)
	case r.offset > 0:
		return b.Lines(r.offset, r.length)
	default:
		return b.Tail(-r.offset, r.length)
	}
}

func (s *Session) read(r readMode, prompts []*regexp.Regexp, bootID string) Result {
	s.mu.Lock()
	defer s.mu.Unlock()
	p := r.page(s.out)
	res := Result{
		BootID: bootID, PID: s.pid, Output: p.Text, StartLine: p.First, LinesRead: p.Lines,
		TotalLines: s.out.TotalLines(), Remaining: p.Remaining, DroppedFrom: p.DroppedFrom(),
	}
	res.State, res.ExitCode = s.stateLocked(prompts)
	res.RuntimeMs = s.runtimeLocked().Milliseconds()
	return res
}

func (s *Session) stateLocked(prompts []*regexp.Regexp) (State, *int) {
	if s.exited {
		code := s.exitCode
		return Exited, &code
	}
	if s.awaitsInputLocked(prompts) {
		return Waiting, nil
	}
	return Running, nil
}

// awaitsInputLocked reports a prompt on the last line after quiet output. Output must
// also have arrived since the last input: a busy REPL still shows the prompt it took
// that input at.
func (s *Session) awaitsInputLocked(prompts []*regexp.Regexp) bool {
	return s.out.Written() > s.inputMark && time.Since(s.lastOut) >= promptQuiet && IsPrompt(s.out.LastLine(), prompts)
}

func (s *Session) runtimeLocked() time.Duration {
	if s.exited {
		return s.ended.Sub(s.started)
	}
	return time.Since(s.started)
}

func (s *Session) info() Info {
	s.mu.Lock()
	defer s.mu.Unlock()
	state, code := s.stateLocked(nil)
	return Info{
		PID: s.pid, Command: s.command, State: state, Blocked: state == Waiting,
		StartedAt: s.started, RuntimeMs: s.runtimeLocked().Milliseconds(), ExitCode: code,
	}
}

func stripEcho(out, input string) string {
	line := strings.TrimSuffix(input, "\n")
	if line != "" && strings.HasPrefix(out, line+"\n") {
		return out[len(line)+1:]
	}
	return out
}

func deadline(waitMs int, def time.Duration) time.Time {
	if waitMs <= 0 {
		return time.Now().Add(def)
	}
	return time.Now().Add(time.Duration(waitMs) * time.Millisecond)
}

func lineLimit(n int) int {
	if n <= 0 {
		return 1000
	}
	return min(n, 10000)
}

func firstNonEmpty(a, b string) string {
	if a != "" {
		return a
	}
	return b
}

func lookShell(shell string, env []string) (string, error) {
	if filepath.IsAbs(shell) {
		return shell, nil
	}
	for _, dir := range filepath.SplitList(envValue(env, "PATH")) {
		p := filepath.Join(dir, shell)
		if info, err := os.Stat(p); err == nil && !info.IsDir() && info.Mode()&0o111 != 0 {
			return p, nil
		}
	}
	return "", fmt.Errorf("shell %q not found", shell)
}

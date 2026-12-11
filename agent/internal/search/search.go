// Package search runs ripgrep-backed search sessions for the agent's /v1/search endpoints.
package search

import (
	"bufio"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Errors the server maps to specific responses.
var (
	ErrNoSession = errors.New("no such search session")
	ErrNoRipgrep = errors.New("ripgrep (rg) is not installed on this device")
	ErrRefused   = errors.New("ripgrep refused the search")
)

// Why a search ended, in Snapshot.EndReason.
const (
	endCompleted = "completed" // ripgrep finished, or found the exact file name (earlyTermination)
	endLimit     = "limit"     // maxResults was reached
	endStopped   = "stopped"   // Stop or StopAll ended it before it finished
	endTimeout   = "timeout"   // it ran into its lifetime (Error says so)
	endError     = "error"     // ripgrep failed (Error has its message)
)

const (
	defaultMaxResults = 500
	maxMaxResults     = 10000
	defaultTimeout    = 30 * time.Second
	maxTimeout        = 10 * time.Minute
	defaultPageSize   = 100
	keepFinished      = 30 * time.Minute
	checkTimeout      = 10 * time.Second
)

// Options mirror Desktop Commander's start_search parameters.
type Options struct {
	Path             string `json:"path"`
	Pattern          string `json:"pattern"`
	SearchType       string `json:"searchType"`
	FilePattern      string `json:"filePattern,omitempty"`
	IgnoreCase       *bool  `json:"ignoreCase,omitempty"`
	MaxResults       int    `json:"maxResults,omitempty"`
	IncludeHidden    bool   `json:"includeHidden,omitempty"`
	ContextLines     int    `json:"contextLines,omitempty"`
	TimeoutMs        int    `json:"timeout_ms,omitempty"`
	EarlyTermination *bool  `json:"earlyTermination,omitempty"`
	LiteralSearch    bool   `json:"literalSearch,omitempty"`

	defaultMax bool // MaxResults was not given, so normalize set the default
}

// Result is one file name, or one matching or context line.
type Result struct {
	File string `json:"file"`
	Line int    `json:"line,omitempty"`
	Text string `json:"text,omitempty"`
	Kind string `json:"kind"`
}

// Snapshot is a session's state plus one page of its results.
type Snapshot struct {
	SessionID    string   `json:"sessionId"`
	Pattern      string   `json:"pattern"`
	SearchType   string   `json:"searchType"`
	Path         string   `json:"path"`
	Done         bool     `json:"done"`
	Error        string   `json:"error,omitempty"`
	TotalResults int      `json:"totalResults"`
	LimitReached bool     `json:"limitReached"`
	RuntimeMs    int64    `json:"runtimeMs"`
	Offset       int      `json:"offset"`
	Results      []Result `json:"results"`
	// Added in 0.3.0; a hub must not rely on them, since an older agent leaves them out.
	EndReason         string `json:"endReason,omitempty"`         // one of the end* values once Done, else empty
	MaxResults        int    `json:"maxResults,omitempty"`        // the limit in effect
	MaxResultsDefault bool   `json:"maxResultsDefault,omitempty"` // the caller gave no maxResults
}

type session struct {
	id      string
	opts    Options
	started time.Time
	cancel  context.CancelFunc
	done    chan struct{}

	mu       sync.Mutex
	results  []Result
	matches  int
	limit    bool
	stopping bool // Stop or StopAll asked for the end
	finished time.Time
	ended    string // why it ended (an end* value), set by finish
	errMsg   string
}

// Manager owns every search session on the device.
type Manager struct {
	rg       string
	mu       sync.Mutex
	sessions map[string]*session
}

// NewManager uses the ripgrep binary at rg; an empty path disables searching.
func NewManager(rg string) *Manager {
	return &Manager{rg: rg, sessions: map[string]*session{}}
}

// Available reports whether ripgrep was found.
func (m *Manager) Available() bool { return m.rg != "" }

// FindRipgrep looks for rg using the agent's own PATH.
func FindRipgrep(configured string) string {
	return FindRipgrepIn(configured, os.Getenv("PATH"))
}

// FindRipgrepIn returns configured if set, otherwise rg from pathList or a common location.
func FindRipgrepIn(configured, pathList string) string {
	if configured != "" {
		return configured
	}
	dirs := append(filepath.SplitList(pathList), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin")
	for _, d := range dirs {
		p := filepath.Join(d, "rg")
		if info, err := os.Stat(p); err == nil && !info.IsDir() && info.Mode()&0o111 != 0 {
			return p
		}
	}
	return ""
}

// Start launches a search and waits up to waitMs for it to finish before
// returning the first page of results.
func (m *Manager) Start(o Options, waitMs int) (Snapshot, error) {
	if m.rg == "" {
		return Snapshot{}, ErrNoRipgrep
	}
	o, err := m.prepare(o)
	if err != nil {
		return Snapshot{}, err
	}
	s, err := m.launch(o)
	if err != nil {
		return Snapshot{}, err
	}
	s.wait(time.Duration(waitMs) * time.Millisecond)
	return s.snapshot(0, defaultPageSize), nil
}

// prepare normalizes the options and refuses, before any session exists, a search that cannot run: a
// path that cannot be found, or a pattern or glob ripgrep does not accept.
func (m *Manager) prepare(o Options) (Options, error) {
	o, err := normalize(o)
	if err != nil {
		return o, err
	}
	if _, err := os.Stat(o.Path); err != nil {
		return o, err
	}
	return o, m.check(o)
}

// check runs ripgrep with the search's own arguments on empty standard input. ripgrep reads its
// pattern and globs before any input and exits 2 when it refuses one, so that is ErrRefused with its
// message; 0 and 1 (nothing matched) mean it accepts them.
func (m *Manager) check(o Options) error {
	args := buildArgs(o)
	args[len(args)-1] = "-"
	ctx, cancel := context.WithTimeout(context.Background(), checkTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, m.rg, args...)
	stderr := &limitedBuffer{}
	cmd.Stderr = stderr
	err := cmd.Run()
	switch cmd.ProcessState.ExitCode() {
	case 0, 1:
		return nil
	case 2:
		return fmt.Errorf("%w: %s", ErrRefused, errorText(stderr.String(), err))
	}
	return err
}

func normalize(o Options) (Options, error) {
	if o.Pattern == "" {
		return o, errors.New("pattern is required")
	}
	if o.Path == "" {
		return o, errors.New("path is required")
	}
	switch o.SearchType {
	case "":
		o.SearchType = "content"
	case "files", "content":
	default:
		return o, fmt.Errorf("unknown searchType %q (use files or content)", o.SearchType)
	}
	if o.IgnoreCase == nil {
		ic := true
		o.IgnoreCase = &ic
	}
	if o.EarlyTermination == nil {
		et := o.SearchType == "files"
		o.EarlyTermination = &et
	}
	if o.MaxResults <= 0 {
		o.MaxResults, o.defaultMax = defaultMaxResults, true
	}
	o.MaxResults = min(o.MaxResults, maxMaxResults)
	o.ContextLines = max(0, min(o.ContextLines, 20))
	return o, nil
}

func timeoutOf(o Options) time.Duration {
	if o.TimeoutMs <= 0 {
		return defaultTimeout
	}
	return min(time.Duration(o.TimeoutMs)*time.Millisecond, maxTimeout)
}

func (m *Manager) launch(o Options) (*session, error) {
	consume := (*session).consumeContent
	if o.SearchType == "files" {
		match, err := nameMatcher(o)
		if err != nil {
			return nil, err
		}
		consume = func(s *session, r io.Reader) { s.consumeFiles(r, match) }
	}
	ctx, cancel := context.WithTimeout(context.Background(), timeoutOf(o))
	cmd := exec.CommandContext(ctx, m.rg, buildArgs(o)...)
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		cancel()
		return nil, err
	}
	stderr := &limitedBuffer{}
	cmd.Stderr = stderr
	if err := cmd.Start(); err != nil {
		cancel()
		return nil, err
	}
	s := &session{id: newID(), opts: o, started: time.Now(), cancel: cancel, done: make(chan struct{})}
	m.mu.Lock()
	m.sweepLocked()
	m.sessions[s.id] = s
	m.mu.Unlock()
	go func() {
		consume(s, stdout)
		werr := cmd.Wait()
		s.finish(outcome{waitErr: werr, state: cmd.ProcessState, stderr: stderr.String(), ctxErr: ctx.Err()})
		cancel()
	}()
	return s, nil
}

func buildArgs(o Options) []string {
	var args []string
	if o.SearchType == "files" {
		args = append(args, "--files")
	} else {
		args = append(args, "--json", "--line-number", "--max-columns", "1000", "--max-columns-preview")
		if *o.IgnoreCase {
			args = append(args, "--ignore-case")
		} else {
			args = append(args, "--case-sensitive")
		}
		if o.LiteralSearch {
			args = append(args, "--fixed-strings")
		}
		if o.ContextLines > 0 {
			args = append(args, "--context", strconv.Itoa(o.ContextLines))
		}
	}
	args = append(args, filterArgs(o)...)
	if o.SearchType != "files" {
		args = append(args, "--regexp", o.Pattern)
	}
	return append(args, "--", o.Path)
}

// filterArgs chooses the files to search: --hidden and the filePattern globs. A --glob
// match overrides ripgrep's hidden-file filter, so without includeHidden a last glob
// (the last matching glob wins) leaves dot-files and dot-directories out again.
func filterArgs(o Options) []string {
	var args []string
	if o.IncludeHidden {
		args = append(args, "--hidden")
	}
	globs := splitGlobs(o.FilePattern)
	for _, g := range globs {
		args = append(args, "--glob", g)
	}
	if !o.IncludeHidden && len(globs) > 0 {
		args = append(args, "--glob", "!.*")
	}
	return args
}

func splitGlobs(fp string) []string {
	var out []string
	for _, g := range strings.FieldsFunc(fp, func(r rune) bool { return r == '|' || r == ',' || r == ';' }) {
		if g = strings.TrimSpace(g); g != "" {
			out = append(out, g)
		}
	}
	return out
}

// nameMatcher matches base names by glob (when the pattern has * ? or [),
// by substring for literal searches, and by regular expression otherwise.
func nameMatcher(o Options) (func(string) bool, error) {
	pat, ic := o.Pattern, *o.IgnoreCase
	fold := func(s string) string {
		if ic {
			return strings.ToLower(s)
		}
		return s
	}
	switch {
	case strings.ContainsAny(pat, "*?["):
		pat = fold(pat)
		if _, err := filepath.Match(pat, ""); err != nil {
			return nil, fmt.Errorf("bad file pattern %q: %w", o.Pattern, err)
		}
		return func(name string) bool { ok, _ := filepath.Match(pat, fold(name)); return ok }, nil
	case o.LiteralSearch:
		pat = fold(pat)
		return func(name string) bool { return strings.Contains(fold(name), pat) }, nil
	}
	if ic {
		pat = "(?i)" + pat
	}
	re, err := regexp.Compile(pat)
	if err != nil {
		return nil, fmt.Errorf("bad pattern %q: %w", o.Pattern, err)
	}
	return re.MatchString, nil
}

type rgMessage struct {
	Type string `json:"type"`
	Data struct {
		Path struct {
			Text string `json:"text"`
		} `json:"path"`
		Lines struct {
			Text string `json:"text"`
		} `json:"lines"`
		LineNumber int `json:"line_number"`
	} `json:"data"`
}

func (s *session) consumeContent(r io.Reader) {
	sc := bufio.NewScanner(r)
	sc.Buffer(make([]byte, 64*1024), 4<<20)
	for sc.Scan() {
		var msg rgMessage
		if json.Unmarshal(sc.Bytes(), &msg) != nil || (msg.Type != "match" && msg.Type != "context") {
			continue
		}
		res := Result{File: msg.Data.Path.Text, Line: msg.Data.LineNumber, Text: strings.TrimRight(msg.Data.Lines.Text, "\r\n"), Kind: msg.Type}
		if !s.add(res, msg.Type == "match") {
			break
		}
	}
	_, _ = io.Copy(io.Discard, r)
}

func (s *session) consumeFiles(r io.Reader, match func(string) bool) {
	sc := bufio.NewScanner(r)
	sc.Buffer(make([]byte, 64*1024), 1<<20)
	for sc.Scan() {
		path := sc.Text()
		name := filepath.Base(path)
		if !match(name) {
			continue
		}
		if !s.add(Result{File: path, Kind: "file"}, true) {
			break
		}
		if *s.opts.EarlyTermination && s.isExact(name) {
			s.cancel()
			break
		}
	}
	_, _ = io.Copy(io.Discard, r)
}

func (s *session) isExact(name string) bool {
	if *s.opts.IgnoreCase {
		return strings.EqualFold(name, s.opts.Pattern)
	}
	return name == s.opts.Pattern
}

// add stores a result and reports whether the search should go on.
func (s *session) add(r Result, counts bool) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.limit {
		return false
	}
	if counts && s.matches >= s.opts.MaxResults {
		s.limit = true
		s.cancel()
		return false
	}
	s.results = append(s.results, r)
	if counts {
		s.matches++
	}
	return true
}

// outcome is how ripgrep's run ended, plus what the session knew when it did.
type outcome struct {
	limit, stopping bool
	waitErr         error
	state           *os.ProcessState
	stderr          string
	ctxErr          error
}

// endOf says why a search ended and the error to show. When ripgrep exited by itself, even just as
// a cancel or the deadline came, its exit code decides; when it was killed, the context says why.
func endOf(o outcome) (reason, errMsg string) {
	if o.limit {
		return endLimit, ""
	}
	if o.state != nil && o.state.Exited() {
		return exitEnd(o)
	}
	return killedEnd(o)
}

// exitEnd: ripgrep exits 0 when it found matches, 1 when it found none, 2 on an error.
func exitEnd(o outcome) (string, string) {
	if o.state.ExitCode() <= 1 {
		return endCompleted, ""
	}
	return endError, errorText(o.stderr, o.waitErr)
}

// killedEnd: a cancel kills ripgrep for a stop or for earlyTermination's exact file name (the limit
// is endOf's), the deadline for the lifetime; anything else that killed it is an error.
func killedEnd(o outcome) (string, string) {
	switch {
	case errors.Is(o.ctxErr, context.DeadlineExceeded):
		return endTimeout, "search timed out"
	case errors.Is(o.ctxErr, context.Canceled) && o.stopping:
		return endStopped, ""
	case errors.Is(o.ctxErr, context.Canceled):
		return endCompleted, ""
	}
	return endError, errorText(o.stderr, o.waitErr)
}

// errorText is ripgrep's own message, or the wait error when it printed none.
func errorText(stderr string, waitErr error) string {
	if msg := strings.TrimSpace(stderr); msg != "" {
		return msg
	}
	if waitErr != nil {
		return waitErr.Error()
	}
	return "ripgrep failed"
}

func (s *session) finish(o outcome) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.finished = time.Now()
	o.limit, o.stopping = s.limit, s.stopping
	s.ended, s.errMsg = endOf(o)
	close(s.done)
}

// stop ends a running search; one that already ended keeps its end.
func (s *session) stop() {
	s.mu.Lock()
	s.stopping = true
	s.mu.Unlock()
	s.cancel()
}

func (s *session) wait(d time.Duration) {
	if d <= 0 {
		return
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-s.done:
	case <-t.C:
	}
}

func (s *session) isDone() bool {
	select {
	case <-s.done:
		return true
	default:
		return false
	}
}

func (s *session) snapshot(offset, length int) Snapshot {
	s.mu.Lock()
	defer s.mu.Unlock()
	done := s.isDone()
	end := s.finished
	if !done {
		end = time.Now()
	}
	snap := Snapshot{
		SessionID: s.id, Pattern: s.opts.Pattern, SearchType: s.opts.SearchType, Path: s.opts.Path,
		Done: done, Error: s.errMsg, TotalResults: len(s.results), LimitReached: s.limit,
		RuntimeMs: end.Sub(s.started).Milliseconds(),
		EndReason: s.ended, MaxResults: s.opts.MaxResults, MaxResultsDefault: s.opts.defaultMax,
	}
	snap.Offset, snap.Results = page(s.results, offset, length)
	return snap
}

func (s *session) finishedAt() (time.Time, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.finished, s.isDone()
}

// page returns results [offset, offset+length) or, for a negative offset, the last -offset results.
func page(all []Result, offset, length int) (int, []Result) {
	if length <= 0 {
		length = defaultPageSize
	}
	start, end := min(offset, len(all)), 0
	if offset < 0 {
		start, end = max(0, len(all)+offset), len(all)
	} else {
		end = min(start+length, len(all))
	}
	out := make([]Result, 0, end-start)
	return start, append(out, all[start:end]...)
}

func (m *Manager) get(id string) (*session, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	s, ok := m.sessions[id]
	if !ok {
		return nil, fmt.Errorf("%w: %s", ErrNoSession, id)
	}
	return s, nil
}

// Results returns a page of a session's results, following get_more_search_results.
func (m *Manager) Results(id string, offset, length int) (Snapshot, error) {
	s, err := m.get(id)
	if err != nil {
		return Snapshot{}, err
	}
	return s.snapshot(offset, length), nil
}

// Stop ends a running search and returns its final state.
func (m *Manager) Stop(id string) (Snapshot, error) {
	s, err := m.get(id)
	if err != nil {
		return Snapshot{}, err
	}
	s.stop()
	s.wait(5 * time.Second)
	return s.snapshot(0, defaultPageSize), nil
}

// List returns every session without results, oldest first.
func (m *Manager) List() []Snapshot {
	m.mu.Lock()
	m.sweepLocked()
	all := make([]*session, 0, len(m.sessions))
	for _, s := range m.sessions {
		all = append(all, s)
	}
	m.mu.Unlock()
	sort.Slice(all, func(i, j int) bool { return all[i].started.Before(all[j].started) })
	out := make([]Snapshot, 0, len(all))
	for _, s := range all {
		snap := s.snapshot(0, 1)
		snap.Results = []Result{}
		out = append(out, snap)
	}
	return out
}

// StopAll cancels every running search.
func (m *Manager) StopAll() {
	m.mu.Lock()
	defer m.mu.Unlock()
	for _, s := range m.sessions {
		s.stop()
	}
}

func (m *Manager) sweepLocked() {
	for id, s := range m.sessions {
		if at, done := s.finishedAt(); done && time.Since(at) > keepFinished {
			delete(m.sessions, id)
		}
	}
}

func newID() string {
	b := make([]byte, 8)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

// limitedBuffer keeps the first 4 KiB written to it.
type limitedBuffer struct {
	mu sync.Mutex
	b  []byte
}

func (l *limitedBuffer) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if room := 4096 - len(l.b); room > 0 {
		l.b = append(l.b, p[:min(room, len(p))]...)
	}
	return len(p), nil
}

func (l *limitedBuffer) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return string(l.b)
}

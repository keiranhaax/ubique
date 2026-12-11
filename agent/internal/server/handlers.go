package server

import (
	"context"
	"errors"
	"os"
	"runtime"
	"time"

	"ubique/agent/internal/fetch"
	"ubique/agent/internal/fsops"
	"ubique/agent/internal/proc"
	"ubique/agent/internal/ps"
	"ubique/agent/internal/search"
)

const (
	defaultFetchBytes = 10 << 20
	maxFetchBytes     = 32 << 20
	defaultSearchWait = 1500
)

type empty struct{}

func wrap[T any](v T, err error) (any, error) {
	if err != nil {
		return nil, err
	}
	return v, nil
}

func (s *Server) readable(p string) (string, error) {
	r, err := s.policy.Resolve(p)
	if err != nil {
		return "", badRequest(err)
	}
	return r, s.policy.CheckRead(r)
}

func (s *Server) writable(p string) (string, error) {
	r, err := s.policy.Resolve(p)
	if err != nil {
		return "", badRequest(err)
	}
	return r, s.policy.CheckWrite(r)
}

func (s *Server) movable(p string) (string, error) {
	r, err := s.policy.ResolveNoFollow(p)
	if err != nil {
		return "", badRequest(err)
	}
	return r, s.policy.CheckWrite(r)
}

func (s *Server) clampWait(ms int) int { return min(ms, s.cfg.MaxWaitMs) }

func (s *Server) checkBoot(id string) error {
	if id != "" && id != s.bootID {
		return errAgentRestarted
	}
	return nil
}

func (s *Server) health(context.Context, empty) (any, error) {
	host, _ := os.Hostname()
	return map[string]any{
		"deviceId": s.cfg.DeviceID, "hostname": host, "os": runtime.GOOS, "arch": runtime.GOARCH,
		"version": Version, "bootId": s.bootID, "startedAt": s.started, "uptimeS": int(time.Since(s.started).Seconds()),
		"disabled": s.disabled(), "ripgrep": s.search.Available(), "shell": s.shell, "envCaptured": s.envOK,
		"policyFile": s.cfg.PolicyFile, "policyOwnerOk": s.policyOK, "sessions": len(s.procs.List()),
	}, nil
}

func (s *Server) getPolicy(context.Context, empty) (any, error) {
	return map[string]any{
		"policy": s.policy.Policy(), "file": s.cfg.PolicyFile, "ownerOk": s.policyOK, "home": s.home,
		"limits": map[string]int{
			"defaultLineLimit": fsops.DefaultLineLimit, "maxLineLimit": fsops.MaxLineLimit,
			"maxReadBytes": fsops.MaxReadBytes, "maxWaitMs": s.cfg.MaxWaitMs,
		},
	}, nil
}

func (s *Server) shutdown(context.Context, empty) (any, error) {
	if err := os.WriteFile(s.disabledFlag(), []byte(time.Now().UTC().Format(time.RFC3339)+"\n"), 0o600); err != nil {
		return nil, err
	}
	s.Close()
	return map[string]any{"disabled": true}, nil
}

type pathReq struct {
	Path string `json:"path"`
}

type listReq struct {
	Path  string `json:"path"`
	Depth int    `json:"depth"`
}

type moveReq struct {
	Source      string `json:"source"`
	Destination string `json:"destination"`
	Overwrite   bool   `json:"overwrite"`
}

type readTextReq struct {
	Path   string `json:"path"`
	Offset int    `json:"offset"`
	Length int    `json:"length"`
}

type readBytesReq struct {
	Path   string `json:"path"`
	Offset int64  `json:"offset"`
	Length int64  `json:"length"`
	Hash   bool   `json:"hash"`
}

type writeReq struct {
	Path    string  `json:"path"`
	Content *string `json:"content"`
	Data    []byte  `json:"data"`
	Mode    string  `json:"mode"`
	IfMatch string  `json:"ifMatch"`
}

type editReq struct {
	Path     string `json:"path"`
	Old      string `json:"old"`
	New      string `json:"new"`
	Expected int    `json:"expected"`
	IfMatch  string `json:"ifMatch"`
}

func (s *Server) fsStat(_ context.Context, req pathReq) (any, error) {
	p, err := s.readable(req.Path)
	if err != nil {
		return nil, err
	}
	return wrap(fsops.Stat(p))
}

func (s *Server) fsList(_ context.Context, req listReq) (any, error) {
	p, err := s.readable(req.Path)
	if err != nil {
		return nil, err
	}
	return wrap(fsops.List(p, req.Depth))
}

func (s *Server) fsMkdir(_ context.Context, req pathReq) (any, error) {
	p, err := s.writable(req.Path)
	if err != nil {
		return nil, err
	}
	created, err := fsops.Mkdir(p)
	if err != nil {
		return nil, err
	}
	return map[string]any{"path": p, "created": created}, nil
}

func (s *Server) fsMove(_ context.Context, req moveReq) (any, error) {
	src, err := s.movable(req.Source)
	if err != nil {
		return nil, err
	}
	dst, err := s.movable(req.Destination)
	if err != nil {
		return nil, err
	}
	if err := fsops.Move(src, dst, req.Overwrite); err != nil {
		return nil, err
	}
	return map[string]any{"source": src, "destination": dst}, nil
}

func (s *Server) fsReadText(_ context.Context, req readTextReq) (any, error) {
	p, err := s.readable(req.Path)
	if err != nil {
		return nil, err
	}
	return wrap(fsops.ReadText(p, req.Offset, req.Length))
}

func (s *Server) fsReadBytes(_ context.Context, req readBytesReq) (any, error) {
	p, err := s.readable(req.Path)
	if err != nil {
		return nil, err
	}
	return wrap(fsops.ReadBytes(p, req.Offset, req.Length, req.Hash))
}

func (s *Server) fsWrite(_ context.Context, req writeReq) (any, error) {
	p, err := s.writable(req.Path)
	if err != nil {
		return nil, err
	}
	var content []byte
	switch {
	case req.Content != nil && req.Data != nil:
		return nil, badRequest(errors.New("send content or data, not both"))
	case req.Content != nil:
		content = []byte(*req.Content)
	case req.Data != nil:
		content = req.Data
	default:
		return nil, badRequest(errors.New("content or data is required"))
	}
	return wrap(fsops.Write(p, content, req.Mode, req.IfMatch))
}

func (s *Server) fsEditText(_ context.Context, req editReq) (any, error) {
	p, err := s.writable(req.Path)
	if err != nil {
		return nil, err
	}
	res, err := fsops.EditText(p, req.Old, req.New, req.Expected, req.IfMatch)
	if err != nil && res.NearMiss == nil && res.Found == 0 {
		return nil, err
	}
	return res, err
}

type searchStartReq struct {
	search.Options
	WaitMs int `json:"wait_ms"`
}

type searchResultsReq struct {
	SessionID string `json:"sessionId"`
	Offset    int    `json:"offset"`
	Length    int    `json:"length"`
}

type searchStopReq struct {
	SessionID string `json:"sessionId"`
}

func (s *Server) searchStart(_ context.Context, req searchStartReq) (any, error) {
	p, err := s.readable(req.Path)
	if err != nil {
		return nil, err
	}
	req.Options.Path = p
	wait := req.WaitMs
	if wait <= 0 {
		wait = defaultSearchWait
	}
	return wrap(s.search.Start(req.Options, s.clampWait(wait)))
}

func (s *Server) searchResults(_ context.Context, req searchResultsReq) (any, error) {
	return wrap(s.search.Results(req.SessionID, req.Offset, req.Length))
}

func (s *Server) searchStop(_ context.Context, req searchStopReq) (any, error) {
	return wrap(s.search.Stop(req.SessionID))
}

func (s *Server) searchList(context.Context, empty) (any, error) {
	return map[string]any{"sessions": s.search.List()}, nil
}

type procStartReq struct {
	Command string   `json:"command"`
	Shell   string   `json:"shell"`
	Cwd     string   `json:"cwd"`
	WaitMs  int      `json:"wait_ms"`
	Length  int      `json:"length"`
	Prompts []string `json:"prompts"`
}

type procInputReq struct {
	PID           int      `json:"pid"`
	BootID        string   `json:"bootId"`
	Input         string   `json:"input"`
	WaitMs        int      `json:"wait_ms"`
	WaitForPrompt *bool    `json:"wait_for_prompt"`
	Prompts       []string `json:"prompts"`
	Length        int      `json:"length"`
}

type procOutputReq struct {
	PID    int    `json:"pid"`
	BootID string `json:"bootId"`
	Offset int    `json:"offset"`
	Length int    `json:"length"`
	WaitMs int    `json:"wait_ms"`
}

type procPIDReq struct {
	PID    int    `json:"pid"`
	BootID string `json:"bootId"`
}

func (s *Server) procStart(ctx context.Context, req procStartReq) (any, error) {
	cwd := ""
	if req.Cwd != "" {
		var err error
		if cwd, err = s.readable(req.Cwd); err != nil {
			return nil, err
		}
	}
	return wrap(s.procs.Start(ctx, proc.StartOptions{
		Command: req.Command, Shell: req.Shell, Cwd: cwd, WaitMs: s.clampWait(req.WaitMs), Length: req.Length, Prompts: req.Prompts,
	}))
}

func (s *Server) procInput(ctx context.Context, req procInputReq) (any, error) {
	if err := s.checkBoot(req.BootID); err != nil {
		return nil, err
	}
	res, err := s.procs.Input(ctx, proc.InputOptions{
		PID: req.PID, Input: req.Input, WaitMs: s.clampWait(req.WaitMs), WaitForPrompt: req.WaitForPrompt, Prompts: req.Prompts, Length: req.Length,
	})
	if err != nil && res.PID == 0 {
		return nil, err
	}
	return res, err
}

func (s *Server) procOutput(ctx context.Context, req procOutputReq) (any, error) {
	if err := s.checkBoot(req.BootID); err != nil {
		return nil, err
	}
	return wrap(s.procs.Output(ctx, proc.OutputOptions{PID: req.PID, Offset: req.Offset, Length: req.Length, WaitMs: s.clampWait(req.WaitMs)}))
}

func (s *Server) procTerminate(ctx context.Context, req procPIDReq) (any, error) {
	if err := s.checkBoot(req.BootID); err != nil {
		return nil, err
	}
	return wrap(s.procs.Terminate(ctx, req.PID))
}

func (s *Server) procSessions(context.Context, empty) (any, error) {
	return map[string]any{"bootId": s.bootID, "sessions": s.procs.List()}, nil
}

type psKillReq struct {
	PID    int    `json:"pid"`
	Tree   *bool  `json:"tree"`
	BootID string `json:"bootId"`
}

func (s *Server) psList(ctx context.Context, _ empty) (any, error) {
	procs, err := ps.List(ctx)
	if err != nil {
		return nil, err
	}
	return map[string]any{"processes": procs}, nil
}

// psKill kills a process session's group, or any process by PID. A bootId says the
// PID is a session of that boot: the kill is refused when the agent has restarted
// since, or when the PID is not a session. A session whose process has ended is never
// signalled, because its PID may already belong to another process.
func (s *Server) psKill(ctx context.Context, req psKillReq) (any, error) {
	if err := s.checkBoot(req.BootID); err != nil {
		return nil, err
	}
	err := s.procs.Kill(req.PID)
	if err == nil {
		return map[string]any{"killed": []int{req.PID}, "session": true}, nil
	}
	if !errors.Is(err, proc.ErrNoSession) || req.BootID != "" {
		return nil, err
	}
	return s.killProcess(ctx, req)
}

func (s *Server) killProcess(ctx context.Context, req psKillReq) (any, error) {
	tree := req.Tree == nil || *req.Tree
	killed, err := ps.Kill(ctx, req.PID, tree, []int{os.Getpid(), os.Getppid()})
	if err != nil {
		return nil, err
	}
	return map[string]any{"killed": killed, "session": false}, nil
}

type fetchReq struct {
	URL       string `json:"url"`
	MaxBytes  int64  `json:"maxBytes"`
	TimeoutMs int    `json:"timeout_ms"`
}

func (s *Server) fetchURL(ctx context.Context, req fetchReq) (any, error) {
	maxBytes := req.MaxBytes
	if maxBytes <= 0 {
		maxBytes = defaultFetchBytes
	}
	timeout := 30 * time.Second
	if req.TimeoutMs > 0 {
		timeout = time.Duration(s.clampWait(req.TimeoutMs)) * time.Millisecond
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	return wrap(fetch.Fetch(ctx, req.URL, min(maxBytes, maxFetchBytes), "ubique-agent/"+Version))
}

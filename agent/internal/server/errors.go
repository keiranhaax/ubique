package server

import (
	"context"
	"encoding/json"
	"errors"
	"io/fs"
	"net/http"

	"ubique/agent/internal/fsops"
	"ubique/agent/internal/policy"
	"ubique/agent/internal/proc"
	"ubique/agent/internal/search"
)

type apiError struct {
	status int
	code   string
	msg    string
}

func (e *apiError) Error() string { return e.msg }

func apiErr(status int, code, msg string) *apiError {
	return &apiError{status: status, code: code, msg: msg}
}

func badRequest(err error) *apiError { return apiErr(http.StatusBadRequest, "bad_request", err.Error()) }

var errAgentRestarted = apiErr(http.StatusConflict, "agent_restarted", "the agent restarted since this session began; its sessions are gone")

var errorTable = []struct {
	target error
	status int
	code   string
}{
	{policy.ErrDenied, http.StatusForbidden, "denied"},
	{fsops.ErrConflict, http.StatusConflict, "conflict"},
	{fsops.ErrExists, http.StatusConflict, "exists"},
	{fsops.ErrBinary, http.StatusUnsupportedMediaType, "binary"},
	{fsops.ErrNoMatch, http.StatusUnprocessableEntity, "no_match"},
	{fsops.ErrCountMismatch, http.StatusUnprocessableEntity, "count_mismatch"},
	{proc.ErrNoSession, http.StatusNotFound, "no_session"},
	{search.ErrNoSession, http.StatusNotFound, "no_session"},
	{proc.ErrExited, http.StatusConflict, "exited"},
	{proc.ErrTooMany, http.StatusTooManyRequests, "too_many_sessions"},
	{search.ErrNoRipgrep, http.StatusNotImplemented, "unavailable"},
	{search.ErrRefused, http.StatusBadRequest, "bad_request"},
	{fs.ErrNotExist, http.StatusNotFound, "not_found"},
	{fs.ErrPermission, http.StatusForbidden, "permission"},
	{context.DeadlineExceeded, http.StatusGatewayTimeout, "timeout"},
}

func classify(err error) (int, string) {
	var ae *apiError
	if errors.As(err, &ae) {
		return ae.status, ae.code
	}
	for _, e := range errorTable {
		if errors.Is(err, e.target) {
			return e.status, e.code
		}
	}
	return http.StatusInternalServerError, "internal"
}

func writeError(w http.ResponseWriter, err error, result any) {
	status, code := classify(err)
	body := map[string]any{"error": map[string]string{"code": code, "message": err.Error()}}
	if result != nil {
		body["result"] = result
	}
	writeJSON(w, status, body)
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

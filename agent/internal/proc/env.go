package proc

import (
	"bytes"
	"context"
	"errors"
	"io"
	"os/exec"
	"regexp"
	"sort"
	"strings"
)

const envMarker = "__UBIQUE_ENV_START__"

var envName = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*=`)

// CaptureEnv runs shell as an interactive login shell and returns its environment,
// so commands see the same PATH as the user's terminal.
func CaptureEnv(ctx context.Context, shell string) ([]string, error) {
	script := "printf '\\000" + envMarker + "\\000'; env -0 2>/dev/null || env"
	cmd := exec.CommandContext(ctx, shell, "-l", "-i", "-c", script)
	cmd.Stderr = io.Discard
	out, err := cmd.Output()
	i := bytes.Index(out, []byte("\x00"+envMarker+"\x00"))
	if i < 0 {
		if err != nil {
			return nil, err
		}
		return nil, errors.New("environment marker not found in shell output")
	}
	return parseEnv(out[i+len(envMarker)+2:]), nil
}

func parseEnv(raw []byte) []string {
	sep := []byte{0}
	if !bytes.Contains(raw, sep) {
		sep = []byte{'\n'}
	}
	var env []string
	for _, kv := range bytes.Split(raw, sep) {
		if s := string(kv); envName.MatchString(s) {
			env = append(env, s)
		}
	}
	return env
}

// PrepareEnv returns env with settings that keep terminal output plain.
func PrepareEnv(env []string) []string {
	set := map[string]string{
		"TERM": "dumb", "NO_COLOR": "1", "PAGER": "cat", "GIT_PAGER": "cat",
		"UBIQUE_AGENT": "1", "PYTHON_BASIC_REPL": "1",
	}
	out := make([]string, 0, len(env)+len(set))
	for _, kv := range env {
		k, _, _ := strings.Cut(kv, "=")
		if _, override := set[k]; !override {
			out = append(out, kv)
		}
	}
	keys := make([]string, 0, len(set))
	for k := range set {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		out = append(out, k+"="+set[k])
	}
	return out
}

func envValue(env []string, key string) string {
	for i := len(env) - 1; i >= 0; i-- {
		if k, v, ok := strings.Cut(env[i], "="); ok && k == key {
			return v
		}
	}
	return ""
}

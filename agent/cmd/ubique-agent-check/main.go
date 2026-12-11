// Command ubique-agent-check calls every agent endpoint against a running agent,
// the way the hub will, and prints PASS or FAIL for each step.
package main

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"
)

type client struct {
	base  string
	token string
	hc    *http.Client
}

type reply struct {
	code int
	body map[string]any
}

func (c *client) call(method, path, token string, body any) (reply, error) {
	var buf bytes.Buffer
	if body != nil {
		if err := json.NewEncoder(&buf).Encode(body); err != nil {
			return reply{}, err
		}
	}
	req, err := http.NewRequest(method, c.base+path, &buf)
	if err != nil {
		return reply{}, err
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.hc.Do(req)
	if err != nil {
		return reply{}, err
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(resp.Body)
	r := reply{code: resp.StatusCode}
	_ = json.Unmarshal(data, &r.body)
	return r, nil
}

func (c *client) post(path string, body any) (reply, error) {
	return c.call(http.MethodPost, path, c.token, body)
}

// ok returns the body of a 200 reply, or an error describing any other reply.
func ok(r reply, err error) (map[string]any, error) {
	if err != nil {
		return nil, err
	}
	if r.code != http.StatusOK {
		return nil, fmt.Errorf("HTTP %d: %v", r.code, r.body["error"])
	}
	return r.body, nil
}

// want checks for a specific error reply.
func want(r reply, err error, code int, errCode string) (map[string]any, error) {
	if err != nil {
		return nil, err
	}
	got, _ := r.body["error"].(map[string]any)
	if r.code != code || got["code"] != errCode {
		return nil, fmt.Errorf("want HTTP %d %s, got %d %v", code, errCode, r.code, r.body)
	}
	return r.body, nil
}

func str(m map[string]any, key string) string {
	s, _ := m[key].(string)
	return s
}

func num(m map[string]any, key string) int {
	f, _ := m[key].(float64)
	return int(f)
}

func expect(cond bool, format string, args ...any) error {
	if cond {
		return nil
	}
	return fmt.Errorf(format, args...)
}

type step struct {
	name string
	run  func() error
}

type checker struct {
	c        *client
	out      io.Writer
	dir      string
	fetchURL string
	bootID   string
	policy   map[string]any
}

func (k *checker) steps() []step {
	return []step{
		{"health", k.health},
		{"wrong token refused", k.wrongToken},
		{"policy", k.getPolicy},
		{"fs mkdir", k.mkdir},
		{"fs write rewrite", k.writeRewrite},
		{"fs write append", k.writeAppend},
		{"fs read_text range+tail", k.readText},
		{"fs stat line info", k.stat},
		{"fs edit_text exact", k.editExact},
		{"fs edit_text near miss", k.editNearMiss},
		{"fs write ifMatch conflict", k.writeConflict},
		{"fs read_bytes", k.readBytes},
		{"fs move", k.move},
		{"fs list", k.list},
		{"search content", k.searchContent},
		{"search files", k.searchFiles},
		{"proc one-shot", k.procEcho},
		{"proc interactive", k.procInteractive},
		{"proc python REPL", k.procPython},
		{"proc long-running", k.procLong},
		{"proc sessions", k.procSessions},
		{"ps list", k.psList},
		{"ps kill", k.psKill},
		{"fetch on device", k.fetch},
		{"blocked command refused", k.blocked},
	}
}

func (k *checker) path(name string) string { return filepath.Join(k.dir, name) }

func (k *checker) health() error {
	b, err := ok(k.c.call(http.MethodGet, "/v1/health", k.c.token, nil))
	if err != nil {
		return err
	}
	k.bootID = str(b, "bootId")
	return expect(k.bootID != "" && b["disabled"] == false, "unexpected health %v", b)
}

func (k *checker) wrongToken() error {
	r, err := k.c.call(http.MethodGet, "/v1/health", "wrong-token", nil)
	_, err = want(r, err, http.StatusUnauthorized, "unauthorized")
	return err
}

func (k *checker) getPolicy() error {
	b, err := ok(k.c.call(http.MethodGet, "/v1/policy", k.c.token, nil))
	if err != nil {
		return err
	}
	k.policy, _ = b["policy"].(map[string]any)
	return expect(k.policy != nil, "no policy in %v", b)
}

func (k *checker) mkdir() error {
	b, err := ok(k.c.post("/v1/fs/mkdir", map[string]any{"path": k.dir}))
	if err != nil {
		return err
	}
	return expect(b["created"] == true, "directory already existed: %v", b)
}

func (k *checker) writeRewrite() error {
	b, err := ok(k.c.post("/v1/fs/write", map[string]any{"path": k.path("a.txt"), "content": "line1\nline2\nline3\n", "ifMatch": "absent"}))
	if err != nil {
		return err
	}
	return expect(num(b, "lines") == 3 && b["created"] == true, "got %v", b)
}

func (k *checker) writeAppend() error {
	b, err := ok(k.c.post("/v1/fs/write", map[string]any{"path": k.path("a.txt"), "content": "line4\n", "mode": "append"}))
	if err != nil {
		return err
	}
	return expect(num(b, "lines") == 4, "got %v", b)
}

func (k *checker) readText() error {
	b, err := ok(k.c.post("/v1/fs/read_text", map[string]any{"path": k.path("a.txt"), "offset": 1, "length": 2}))
	if err != nil {
		return err
	}
	if err := expect(str(b, "content") == "line2\nline3" && num(b, "totalLines") == 4, "range: %v", b); err != nil {
		return err
	}
	b, err = ok(k.c.post("/v1/fs/read_text", map[string]any{"path": k.path("a.txt"), "offset": -2}))
	if err != nil {
		return err
	}
	return expect(str(b, "content") == "line3\nline4", "tail: %v", b)
}

func (k *checker) stat() error {
	b, err := ok(k.c.post("/v1/fs/stat", map[string]any{"path": k.path("a.txt")}))
	if err != nil {
		return err
	}
	return expect(num(b, "lineCount") == 4 && num(b, "lastLine") == 3 && num(b, "appendPosition") == 4, "got %v", b)
}

func (k *checker) editExact() error {
	b, err := ok(k.c.post("/v1/fs/edit_text", map[string]any{"path": k.path("a.txt"), "old": "line2", "new": "LINE2"}))
	if err != nil {
		return err
	}
	return expect(num(b, "replacements") == 1, "got %v", b)
}

func (k *checker) editNearMiss() error {
	r, err := k.c.post("/v1/fs/edit_text", map[string]any{"path": k.path("a.txt"), "old": "lnie3", "new": "x"})
	b, err := want(r, err, http.StatusUnprocessableEntity, "no_match")
	if err != nil {
		return err
	}
	res, _ := b["result"].(map[string]any)
	nm, _ := res["nearMiss"].(map[string]any)
	return expect(str(nm, "found") == "line3", "near miss %v", nm)
}

func (k *checker) writeConflict() error {
	r, err := k.c.post("/v1/fs/write", map[string]any{"path": k.path("a.txt"), "content": "x", "ifMatch": strings.Repeat("0", 64)})
	_, err = want(r, err, http.StatusConflict, "conflict")
	return err
}

func (k *checker) readBytes() error {
	b, err := ok(k.c.post("/v1/fs/read_bytes", map[string]any{"path": k.path("a.txt"), "offset": 0, "length": 5}))
	if err != nil {
		return err
	}
	data, err := base64.StdEncoding.DecodeString(str(b, "data"))
	if err != nil {
		return err
	}
	return expect(string(data) == "line1", "got %q", data)
}

func (k *checker) move() error {
	if _, err := ok(k.c.post("/v1/fs/move", map[string]any{"source": k.path("a.txt"), "destination": k.path("b.txt")})); err != nil {
		return err
	}
	if _, err := ok(k.c.post("/v1/fs/write", map[string]any{"path": k.path("c.txt"), "content": "c\n"})); err != nil {
		return err
	}
	r, err := k.c.post("/v1/fs/move", map[string]any{"source": k.path("c.txt"), "destination": k.path("b.txt")})
	_, err = want(r, err, http.StatusConflict, "exists")
	return err
}

func (k *checker) list() error {
	b, err := ok(k.c.post("/v1/fs/list", map[string]any{"path": k.dir, "depth": 2}))
	if err != nil {
		return err
	}
	entries, _ := b["entries"].([]any)
	for _, e := range entries {
		m, _ := e.(map[string]any)
		if str(m, "path") == "b.txt" && str(m, "kind") == "FILE" {
			return nil
		}
	}
	return fmt.Errorf("b.txt not listed: %v", entries)
}

func (k *checker) searchContent() error {
	b, err := ok(k.c.post("/v1/search/start", map[string]any{"path": k.dir, "pattern": "LINE2", "searchType": "content", "ignoreCase": false, "wait_ms": 5000}))
	if err != nil {
		return err
	}
	id := str(b, "sessionId")
	results, _ := b["results"].([]any)
	if err := expect(len(results) == 1, "results %v", b); err != nil {
		return err
	}
	first, _ := results[0].(map[string]any)
	if err := expect(num(first, "line") == 2, "match %v", first); err != nil {
		return err
	}
	if _, err := ok(k.c.post("/v1/search/results", map[string]any{"sessionId": id, "offset": -1})); err != nil {
		return err
	}
	lb, err := ok(k.c.post("/v1/search/list", nil))
	if err != nil {
		return err
	}
	if sessions, _ := lb["sessions"].([]any); len(sessions) == 0 {
		return errors.New("search list is empty")
	}
	_, err = ok(k.c.post("/v1/search/stop", map[string]any{"sessionId": id}))
	return err
}

func (k *checker) searchFiles() error {
	b, err := ok(k.c.post("/v1/search/start", map[string]any{"path": k.dir, "pattern": "*.txt", "searchType": "files", "wait_ms": 5000}))
	if err != nil {
		return err
	}
	return expect(num(b, "totalResults") == 2 && b["done"] == true, "got %v", b)
}

func (k *checker) start(command string, waitMs int) (map[string]any, error) {
	return ok(k.c.post("/v1/proc/start", map[string]any{"command": command, "wait_ms": waitMs, "cwd": k.dir}))
}

func (k *checker) procEcho() error {
	b, err := k.start("echo hello-from-$(uname -s)", 5000)
	if err != nil {
		return err
	}
	return expect(str(b, "state") == "exited" && num(b, "exitCode") == 0 && strings.Contains(str(b, "output"), "hello-from-"), "got %v", b)
}

func (k *checker) procInteractive() error {
	b, err := k.start(`while printf '> '; read line; do echo "got:$line"; done`, 5000)
	if err != nil {
		return err
	}
	if err := expect(str(b, "state") == "waiting_for_input", "start %v", b); err != nil {
		return err
	}
	pid := num(b, "pid")
	b, err = ok(k.c.post("/v1/proc/input", map[string]any{"pid": pid, "bootId": k.bootID, "input": "hi", "wait_ms": 5000}))
	if err != nil {
		return err
	}
	if err := expect(strings.Contains(str(b, "output"), "got:hi"), "input %v", b); err != nil {
		return err
	}
	b, err = ok(k.c.post("/v1/proc/terminate", map[string]any{"pid": pid, "bootId": k.bootID}))
	if err != nil {
		return err
	}
	return expect(str(b, "state") == "exited", "terminate %v", b)
}

func (k *checker) procPython() error {
	b, err := k.start("command -v python3", 5000)
	if err != nil {
		return err
	}
	if num(b, "exitCode") != 0 {
		fmt.Fprintln(k.out, "     (python3 not installed, skipped)")
		return nil
	}
	b, err = k.start("python3 -i -q", 8000)
	if err != nil {
		return err
	}
	if err := expect(str(b, "state") == "waiting_for_input", "start %v", b); err != nil {
		return err
	}
	pid := num(b, "pid")
	b, err = ok(k.c.post("/v1/proc/input", map[string]any{"pid": pid, "bootId": k.bootID, "input": "6*7", "wait_ms": 8000}))
	if err != nil {
		return err
	}
	out := str(b, "output")
	_, terr := ok(k.c.post("/v1/proc/terminate", map[string]any{"pid": pid}))
	if err := expect(strings.Contains(out, "42"), "output %q", out); err != nil {
		return err
	}
	return terr
}

func (k *checker) procLong() error {
	b, err := k.start("sleep 2; echo done-long", 300)
	if err != nil {
		return err
	}
	if err := expect(str(b, "state") == "running", "start %v", b); err != nil {
		return err
	}
	b, err = ok(k.c.post("/v1/proc/output", map[string]any{"pid": num(b, "pid"), "bootId": k.bootID, "wait_ms": 8000}))
	if err != nil {
		return err
	}
	return expect(strings.Contains(str(b, "output"), "done-long"), "output %v", b)
}

func (k *checker) procSessions() error {
	b, err := ok(k.c.post("/v1/proc/sessions", nil))
	if err != nil {
		return err
	}
	sessions, _ := b["sessions"].([]any)
	return expect(len(sessions) >= 4 && str(b, "bootId") == k.bootID, "got %v", b)
}

func (k *checker) psList() error {
	b, err := ok(k.c.post("/v1/ps/list", nil))
	if err != nil {
		return err
	}
	procs, _ := b["processes"].([]any)
	return expect(len(procs) > 10, "only %d processes", len(procs))
}

func (k *checker) psKill() error {
	b, err := k.start("sleep 300", 300)
	if err != nil {
		return err
	}
	pid := num(b, "pid")
	kb, err := ok(k.c.post("/v1/ps/kill", map[string]any{"pid": pid}))
	if err != nil {
		return err
	}
	if err := expect(kb["session"] == true, "kill %v", kb); err != nil {
		return err
	}
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		ob, err := ok(k.c.post("/v1/proc/output", map[string]any{"pid": pid, "offset": -1}))
		if err != nil {
			return err
		}
		if str(ob, "state") == "exited" {
			return nil
		}
		time.Sleep(100 * time.Millisecond)
	}
	return errors.New("killed session never exited")
}

func (k *checker) fetch() error {
	b, err := ok(k.c.post("/v1/fetch", map[string]any{"url": k.fetchURL, "timeout_ms": 15000}))
	if err != nil {
		return err
	}
	return expect(num(b, "status") == 200 && str(b, "text") != "", "status %d, %d bytes of text", num(b, "status"), len(str(b, "text")))
}

func (k *checker) blocked() error {
	blocked, _ := k.policy["blockedCommands"].([]any)
	for _, v := range blocked {
		if v == "mkfs" {
			r, err := k.c.post("/v1/proc/start", map[string]any{"command": "mkfs.ubique-check-does-not-exist"})
			_, err = want(r, err, http.StatusForbidden, "denied")
			return err
		}
	}
	fmt.Fprintln(k.out, "     (mkfs is not in blockedCommands, skipped)")
	return nil
}

func (k *checker) cleanup() {
	if strings.HasPrefix(k.dir, "/tmp/ubique-agent-check-") {
		_, _ = k.start("rm -rf '"+k.dir+"'", 5000)
	}
}

func main() { os.Exit(run(os.Args[1:], os.Stdout)) }

func run(args []string, out io.Writer) int {
	fset := flag.NewFlagSet("ubique-agent-check", flag.ContinueOnError)
	fset.SetOutput(out)
	base := fset.String("url", "", "agent base URL, for example http://100.64.0.1:47331")
	tokenFile := fset.String("token-file", "", "file that holds the agent token")
	fetchURL := fset.String("fetch-url", "https://example.com/", "URL the agent should fetch")
	if err := fset.Parse(args); err != nil || *base == "" || *tokenFile == "" {
		fset.Usage()
		return 2
	}
	tok, err := os.ReadFile(*tokenFile)
	if err != nil {
		fmt.Fprintln(out, err)
		return 2
	}
	k := &checker{
		c:        &client{base: strings.TrimRight(*base, "/"), token: strings.TrimSpace(string(tok)), hc: &http.Client{Timeout: 90 * time.Second}},
		out:      out,
		dir:      fmt.Sprintf("/tmp/ubique-agent-check-%d", time.Now().UnixNano()),
		fetchURL: *fetchURL,
	}
	return k.runAll()
}

func (k *checker) runAll() int {
	steps, failed := k.steps(), 0
	for _, s := range steps {
		start := time.Now()
		if err := s.run(); err != nil {
			failed++
			fmt.Fprintf(k.out, "FAIL %-27s %v\n", s.name, err)
			continue
		}
		fmt.Fprintf(k.out, "PASS %-27s %dms\n", s.name, time.Since(start).Milliseconds())
	}
	k.cleanup()
	fmt.Fprintf(k.out, "%d of %d checks passed\n", len(steps)-failed, len(steps))
	if failed > 0 {
		return 1
	}
	return 0
}

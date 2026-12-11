// Package policy resolves user paths and applies the device's local policy file.
// The policy guards against accidents only: commands still run with the user's rights.
package policy

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

// ErrDenied marks a request the policy refuses.
var ErrDenied = errors.New("denied by policy")

// Policy is the on-disk policy document. An empty AllowedDirectories list allows every path.
type Policy struct {
	AllowedDirectories []string `json:"allowedDirectories"`
	BlockedCommands    []string `json:"blockedCommands"`
	ProtectedPaths     []string `json:"protectedPaths"`
}

// Checker applies a Policy relative to one user's home directory.
type Checker struct {
	raw       Policy
	home      string
	allowed   []string
	protected []string
	blocked   map[string]bool
}

// Load reads a policy file. An empty path means no policy, which allows everything.
func Load(path, home string) (*Checker, error) {
	if path == "" {
		return New(Policy{}, home)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read policy: %w", err)
	}
	var p Policy
	if err := json.Unmarshal(data, &p); err != nil {
		return nil, fmt.Errorf("parse policy %s: %w", path, err)
	}
	return New(p, home)
}

// New builds a Checker and resolves every configured path once.
func New(p Policy, home string) (*Checker, error) {
	c := &Checker{raw: p, home: home, blocked: map[string]bool{}}
	var err error
	if c.allowed, err = c.resolveAll(p.AllowedDirectories); err != nil {
		return nil, err
	}
	if c.protected, err = c.resolveAll(p.ProtectedPaths); err != nil {
		return nil, err
	}
	for _, b := range p.BlockedCommands {
		if b = strings.TrimSpace(b); b != "" {
			c.blocked[b] = true
		}
	}
	return c, nil
}

func (c *Checker) resolveAll(paths []string) ([]string, error) {
	out := make([]string, 0, len(paths))
	for _, p := range paths {
		r, err := c.Resolve(p)
		if err != nil {
			return nil, fmt.Errorf("policy path %q: %w", p, err)
		}
		out = append(out, r)
	}
	return out, nil
}

// Policy returns the policy as it was loaded.
func (c *Checker) Policy() Policy { return c.raw }

// Resolve turns a user path into an absolute path with symlinks resolved.
// Trailing components that do not exist yet are kept as given.
func (c *Checker) Resolve(p string) (string, error) {
	abs, err := c.expand(p)
	if err != nil {
		return "", err
	}
	if info, lerr := os.Lstat(abs); lerr == nil && info.Mode()&fs.ModeSymlink != 0 {
		if _, serr := os.Stat(abs); serr != nil {
			return "", fmt.Errorf("dangling symlink: %s", abs)
		}
	}
	return resolveExisting(abs)
}

// ResolveNoFollow resolves the parent directory but keeps the final component,
// so a symlink names itself rather than its target.
func (c *Checker) ResolveNoFollow(p string) (string, error) {
	abs, err := c.expand(p)
	if err != nil {
		return "", err
	}
	parent, err := resolveExisting(filepath.Dir(abs))
	if err != nil {
		return "", err
	}
	return filepath.Join(parent, filepath.Base(abs)), nil
}

func (c *Checker) expand(p string) (string, error) {
	if strings.TrimSpace(p) == "" {
		return "", errors.New("empty path")
	}
	switch {
	case p == "~":
		p = c.home
	case strings.HasPrefix(p, "~/"):
		p = filepath.Join(c.home, p[2:])
	case !filepath.IsAbs(p):
		p = filepath.Join(c.home, p)
	}
	return filepath.Clean(p), nil
}

func resolveExisting(p string) (string, error) {
	cur, rest := p, []string{}
	for {
		r, err := filepath.EvalSymlinks(cur)
		if err == nil {
			return filepath.Join(append([]string{r}, rest...)...), nil
		}
		if !errors.Is(err, fs.ErrNotExist) {
			return "", err
		}
		parent := filepath.Dir(cur)
		if parent == cur {
			return p, nil
		}
		rest = append([]string{filepath.Base(cur)}, rest...)
		cur = parent
	}
}

func within(path string, roots []string) bool {
	for _, r := range roots {
		prefix := strings.TrimSuffix(r, string(filepath.Separator)) + string(filepath.Separator)
		if path == r || strings.HasPrefix(path, prefix) {
			return true
		}
	}
	return false
}

// CheckRead allows any path when no allowed directories are configured.
func (c *Checker) CheckRead(resolved string) error {
	if len(c.allowed) == 0 || within(resolved, c.allowed) {
		return nil
	}
	return fmt.Errorf("%w: %s is outside the allowed directories", ErrDenied, resolved)
}

// CheckWrite applies CheckRead and also refuses protected paths.
func (c *Checker) CheckWrite(resolved string) error {
	if err := c.CheckRead(resolved); err != nil {
		return err
	}
	if within(resolved, c.protected) {
		return fmt.Errorf("%w: %s is a protected path", ErrDenied, resolved)
	}
	return nil
}

var (
	segmentSplit = regexp.MustCompile("\\|\\||&&|[;|&\\n]|\\$\\(|`")
	wrappers     = map[string]bool{"sudo": true, "doas": true, "env": true, "nohup": true, "time": true, "nice": true, "command": true, "exec": true, "xargs": true}
)

// CheckCommand refuses a command line that starts a blocked program.
// "mkfs" also blocks "mkfs.ext4".
func (c *Checker) CheckCommand(cmdline string) error {
	for _, prog := range Programs(cmdline) {
		base := strings.SplitN(prog, ".", 2)[0]
		if c.blocked[prog] || c.blocked[base] {
			return fmt.Errorf("%w: command %q is blocked", ErrDenied, prog)
		}
	}
	return nil
}

// Programs lists the program names a shell command line starts, including the
// program behind common wrappers such as sudo or env.
func Programs(cmdline string) []string {
	var out []string
	for _, seg := range segmentSplit.Split(cmdline, -1) {
		out = append(out, segmentPrograms(strings.Fields(seg))...)
	}
	return out
}

func segmentPrograms(words []string) []string {
	var out []string
	for _, word := range words {
		w := strings.Trim(word, "()'\"{}")
		if w == "" || isAssignment(w) || (strings.HasPrefix(w, "-") && len(out) > 0) {
			continue
		}
		name := filepath.Base(w)
		out = append(out, name)
		if !wrappers[name] {
			return out
		}
	}
	return out
}

func isAssignment(w string) bool {
	i := strings.IndexByte(w, '=')
	return i > 0 && !strings.ContainsAny(w[:i], "/.-")
}

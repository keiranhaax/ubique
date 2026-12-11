package policy

import (
	"errors"
	"os"
	"path/filepath"
	"testing"
)

func realDir(t *testing.T) string {
	t.Helper()
	d, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	return d
}

func mustChecker(t *testing.T, p Policy, home string) *Checker {
	t.Helper()
	c, err := New(p, home)
	if err != nil {
		t.Fatal(err)
	}
	return c
}

func TestResolveExpandsHomeAndRelativePaths(t *testing.T) {
	home := realDir(t)
	c := mustChecker(t, Policy{}, home)
	cases := map[string]string{
		"~":         home,
		"~/a/b.txt": filepath.Join(home, "a", "b.txt"),
		"notes.txt": filepath.Join(home, "notes.txt"),
		"~/x/../y":  filepath.Join(home, "y"),
	}
	for in, want := range cases {
		got, err := c.Resolve(in)
		if err != nil || got != want {
			t.Errorf("Resolve(%q) = %q, %v; want %q", in, got, err, want)
		}
	}
	if _, err := c.Resolve("  "); err == nil {
		t.Error("a blank path should fail")
	}
}

func TestResolveFollowsSymlinksButNoFollowKeepsTheLink(t *testing.T) {
	home := realDir(t)
	real := filepath.Join(home, "real")
	if err := os.Mkdir(real, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(real, filepath.Join(home, "link")); err != nil {
		t.Fatal(err)
	}
	c := mustChecker(t, Policy{}, home)
	if got, err := c.Resolve("~/link/new.txt"); err != nil || got != filepath.Join(real, "new.txt") {
		t.Fatalf("Resolve = %q, %v", got, err)
	}
	if got, err := c.ResolveNoFollow("~/link"); err != nil || got != filepath.Join(home, "link") {
		t.Fatalf("ResolveNoFollow = %q, %v", got, err)
	}
}

func TestResolveRejectsDanglingSymlink(t *testing.T) {
	home := realDir(t)
	if err := os.Symlink(filepath.Join(home, "missing"), filepath.Join(home, "dangling")); err != nil {
		t.Fatal(err)
	}
	c := mustChecker(t, Policy{}, home)
	if _, err := c.Resolve("~/dangling"); err == nil {
		t.Fatal("expected an error for a dangling symlink")
	}
}

func TestCheckReadWithoutAllowedDirectoriesAllowsAll(t *testing.T) {
	c := mustChecker(t, Policy{}, realDir(t))
	if err := c.CheckRead("/anything/at/all"); err != nil {
		t.Fatal(err)
	}
}

func TestCheckReadRefusesPathsOutsideAllowedDirectories(t *testing.T) {
	home := realDir(t)
	c := mustChecker(t, Policy{AllowedDirectories: []string{"~/allowed"}}, home)
	allowed := filepath.Join(home, "allowed")
	cases := map[string]bool{
		allowed:                              true,
		filepath.Join(allowed, "x.txt"):      true,
		filepath.Join(home, "allowedx", "y"): false,
		filepath.Join(home, "other"):         false,
	}
	for path, ok := range cases {
		err := c.CheckRead(path)
		if ok != (err == nil) {
			t.Errorf("CheckRead(%q) = %v, want allowed=%v", path, err, ok)
		}
		if err != nil && !errors.Is(err, ErrDenied) {
			t.Errorf("error should wrap ErrDenied: %v", err)
		}
	}
}

func TestCheckWriteRefusesProtectedPaths(t *testing.T) {
	home := realDir(t)
	c := mustChecker(t, Policy{ProtectedPaths: []string{"~/.ssh"}}, home)
	if err := c.CheckWrite(filepath.Join(home, ".ssh", "authorized_keys")); !errors.Is(err, ErrDenied) {
		t.Fatalf("CheckWrite = %v, want ErrDenied", err)
	}
	if err := c.CheckRead(filepath.Join(home, ".ssh", "config")); err != nil {
		t.Fatalf("reading a protected path should stay allowed: %v", err)
	}
	if err := c.CheckWrite(filepath.Join(home, "notes.txt")); err != nil {
		t.Fatal(err)
	}
}

func TestCheckCommand(t *testing.T) {
	c := mustChecker(t, Policy{BlockedCommands: []string{"mkfs", "reboot", "dd"}}, realDir(t))
	cases := map[string]bool{ // command -> allowed
		"ls -la":                     true,
		"echo reboot":                true,
		"cat dd.txt":                 true,
		"reboot":                     false,
		"echo hi && reboot":          false,
		"FOO=1 dd if=/dev/zero of=x": false,
		"sudo reboot":                false,
		"/sbin/reboot now":           false,
		"mkfs.ext4 /dev/sdz":         false,
		"ls | dd of=x":               false,
		"echo $(reboot)":             false,
	}
	for cmd, ok := range cases {
		err := c.CheckCommand(cmd)
		if ok != (err == nil) {
			t.Errorf("CheckCommand(%q) = %v, want allowed=%v", cmd, err, ok)
		}
	}
}

func TestLoadReadsPolicyFile(t *testing.T) {
	home := realDir(t)
	path := filepath.Join(home, "policy.json")
	body := `{"allowedDirectories":["~"],"blockedCommands":["reboot"],"protectedPaths":[]}`
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	c, err := Load(path, home)
	if err != nil {
		t.Fatal(err)
	}
	if got := c.Policy().BlockedCommands; len(got) != 1 || got[0] != "reboot" {
		t.Fatalf("blocked = %v", got)
	}
	if _, err := Load(filepath.Join(home, "missing.json"), home); err == nil {
		t.Fatal("expected an error for a missing policy file")
	}
}

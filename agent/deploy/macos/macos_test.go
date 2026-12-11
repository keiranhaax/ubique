// Package macos holds only a test: it checks the macOS deploy files as far as Linux allows. The LaunchAgent
// plist parses and has the keys the plan needs, its JavaScript for Automation (JXA) is valid JavaScript and
// builds a shell command that survives a home directory with spaces, the exit-status mapping gives back the
// agent's exit code, the scripts pass shellcheck and make no change in a dry run, and check-signing.sh
// tells a certificate-pinned signature from an ad hoc one (with stand-ins for codesign and security).
package macos

import (
	"bytes"
	"encoding/json"
	"encoding/xml"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"testing"

	"ubique/agent/internal/server"
)

const label = "dev.ubique.agent"

var scripts = []string{"install.sh", "uninstall.sh", "sign.sh", "check-signing.sh", "lib.sh"}

func readDeployFile(t *testing.T, name string) string {
	t.Helper()
	data, err := os.ReadFile(name)
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

// decodePlistValue reads one plist value whose start element was just read.
func decodePlistValue(d *xml.Decoder, start xml.StartElement) (any, error) {
	switch start.Name.Local {
	case "string":
		var s string
		return s, d.DecodeElement(&s, &start)
	case "integer":
		var n int
		return n, d.DecodeElement(&n, &start)
	case "true", "false":
		return start.Name.Local == "true", d.Skip()
	case "array", "dict":
		return decodePlistContainer(d, start.Name.Local == "dict")
	}
	return nil, fmt.Errorf("unsupported plist element <%s>", start.Name.Local)
}

func decodePlistContainer(d *xml.Decoder, isDict bool) (any, error) {
	dict, list, key := map[string]any{}, []any{}, ""
	for {
		tok, err := d.Token()
		if err != nil {
			return nil, err
		}
		switch el := tok.(type) {
		case xml.EndElement:
			if isDict {
				return dict, nil
			}
			return list, nil
		case xml.StartElement:
			if el.Name.Local == "key" {
				if err := d.DecodeElement(&key, &el); err != nil {
					return nil, err
				}
				continue
			}
			v, err := decodePlistValue(d, el)
			if err != nil {
				return nil, err
			}
			if isDict {
				dict[key] = v
			} else {
				list = append(list, v)
			}
		}
	}
}

func parsePlist(t *testing.T, text string) map[string]any {
	t.Helper()
	d := xml.NewDecoder(strings.NewReader(text))
	for {
		tok, err := d.Token()
		if err != nil {
			t.Fatalf("the plist is not well-formed XML: %v", err)
		}
		if el, ok := tok.(xml.StartElement); ok && el.Name.Local == "dict" {
			v, err := decodePlistValue(d, el)
			if err != nil {
				t.Fatalf("the plist does not parse: %v", err)
			}
			return v.(map[string]any)
		}
	}
}

func templatePlist(t *testing.T) map[string]any {
	return parsePlist(t, strings.ReplaceAll(readDeployFile(t, label+".plist"), "__HOME__", "/Users/test"))
}

func jxaOf(t *testing.T, plist map[string]any) string {
	t.Helper()
	args, _ := plist["ProgramArguments"].([]any)
	if len(args) != 5 || args[0] != "/usr/bin/osascript" || args[1] != "-l" || args[2] != "JavaScript" || args[3] != "-e" {
		t.Fatalf("ProgramArguments %v: want /usr/bin/osascript -l JavaScript -e <script>", args)
	}
	return args[4].(string)
}

func TestPlistHasTheKeysTheDesignNeeds(t *testing.T) {
	p := templatePlist(t)
	if got, _ := p["Label"].(string); got != label || !strings.Contains(got, "ubique") {
		t.Fatalf("Label %q, want %q", got, label)
	}
	if got, _ := p["LimitLoadToSessionType"].([]any); len(got) != 1 || got[0] != "Aqua" {
		t.Fatalf("LimitLoadToSessionType %v, want [Aqua]", got)
	}
	if p["RunAtLoad"] != true {
		t.Fatalf("RunAtLoad %v", p["RunAtLoad"])
	}
	if keep, _ := p["KeepAlive"].(map[string]any); len(keep) != 1 || keep["SuccessfulExit"] != false {
		t.Fatalf("KeepAlive %v: want only SuccessfulExit=false (restart a crash, not a clean exit)", p["KeepAlive"])
	}
	if n, _ := p["ThrottleInterval"].(int); n < 10 {
		t.Fatalf("ThrottleInterval %v: want 10 or more seconds", p["ThrottleInterval"])
	}
	for _, key := range []string{"StandardOutPath", "StandardErrorPath"} {
		if got, _ := p[key].(string); got != "/Users/test/Library/Logs/ubique-agent/launchd.log" {
			t.Fatalf("%s %q", key, got)
		}
	}
	if env, _ := p["EnvironmentVariables"].(map[string]any); env["HOME"] != "/Users/test" {
		t.Fatalf("EnvironmentVariables %v: the JXA's $HOME comes from here", p["EnvironmentVariables"])
	}
}

func TestPlistFileNameAndScriptsAgreeOnTheLabel(t *testing.T) {
	if _, err := os.Stat(label + ".plist"); err != nil {
		t.Fatalf("the plist file must be named after its label: %v", err)
	}
	m := regexp.MustCompile("(?m)^DEFAULT_LABEL=\"([^\"]+)\"").FindStringSubmatch(readDeployFile(t, "lib.sh"))
	if m == nil || m[1] != label {
		t.Fatalf("lib.sh DEFAULT_LABEL %v, want %q", m, label)
	}
}

func writeJXA(t *testing.T) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "agent.js")
	if err := os.WriteFile(path, []byte(jxaOf(t, templatePlist(t))), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func needNode(t *testing.T) string {
	t.Helper()
	node, err := exec.LookPath("node")
	if err != nil {
		t.Skip("node is not installed")
	}
	return node
}

func TestJXAIsValidJavaScript(t *testing.T) {
	node := needNode(t)
	if out, err := exec.Command(node, "--check", writeJXA(t)).CombinedOutput(); err != nil {
		t.Fatalf("node --check: %v\n%s", err, out)
	}
}

// The JXA with osascript's two globals replaced: ObjC.import does nothing, $.system records the command and
// returns the wait status given on the command line, $.exit records the exit code.
const jxaHarness = `
const fs = require("fs");
const [jxaPath, status] = process.argv.slice(2);
const out = {};
const dollar = { system(command) { out.command = command; return Number(status); }, exit(code) { out.exit = code; } };
new Function("ObjC", "$", fs.readFileSync(jxaPath, "utf8"))({ import() {} }, dollar);
process.stdout.write(JSON.stringify(out));
`

func runJXA(t *testing.T, jxa string, status int) (command string, exit int) {
	t.Helper()
	harness := filepath.Join(t.TempDir(), "harness.js")
	if err := os.WriteFile(harness, []byte(jxaHarness), 0o600); err != nil {
		t.Fatal(err)
	}
	out, err := exec.Command(needNode(t), harness, jxa, strconv.Itoa(status)).Output()
	if err != nil {
		t.Fatalf("running the JXA: %v", err)
	}
	var res struct {
		Command string `json:"command"`
		Exit    *int   `json:"exit"`
	}
	if err := json.Unmarshal(out, &res); err != nil || res.Exit == nil {
		t.Fatalf("harness output %q: %v", out, err)
	}
	return res.Command, *res.Exit
}

func TestJXAMapsAWaitStatusBackToAnExitCode(t *testing.T) {
	jxa := writeJXA(t)
	for _, c := range []struct {
		name         string
		status, exit int
	}{
		{"clean exit", 0, 0},
		{"exit 3", 3 << 8, 3},
		{"exit 255", 255 << 8, 255},
		{"SIGKILL", 9, 137},
		{"SIGTERM", 15, 143},
		{"SIGSEGV with a core dump", 11 | 0x80, 139},
		{"system() failed", -1, 1},
	} {
		if _, exit := runJXA(t, jxa, c.status); exit != c.exit {
			t.Errorf("%s: wait status %d gave exit code %d, want %d", c.name, c.status, exit, c.exit)
		}
	}
}

// fakeAgent installs a stand-in agent under home and returns the log it will write.
func fakeAgent(t *testing.T, home string) string {
	t.Helper()
	bin := filepath.Join(home, ".local", "bin")
	logs := filepath.Join(home, "Library", "Logs", "ubique-agent")
	for _, dir := range []string{bin, logs} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	script := "#!/bin/sh\necho \"pid=$$ args=$*\"\necho to-stderr >&2\nexit 7\n"
	if err := os.WriteFile(filepath.Join(bin, "ubique-agent"), []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	return filepath.Join(logs, "agent.log")
}

func TestJXACommandRunsTheAgentInAHomeWithSpaces(t *testing.T) {
	home := filepath.Join(t.TempDir(), "Alice's Home \"x\"")
	agentLog := fakeAgent(t, home)
	command, _ := runJXA(t, writeJXA(t), 0)
	if strings.Count(command, "$HOME") != strings.Count(command, "\"$HOME") {
		t.Fatalf("every $HOME in the shell command must open a double quote: %s", command)
	}
	cmd := exec.Command("/bin/sh", "-c", command)
	cmd.Env = append(os.Environ(), "HOME="+home)
	var stdout bytes.Buffer
	cmd.Stdout, cmd.Stderr = &stdout, &stdout
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	pid := cmd.Process.Pid
	err := cmd.Wait()
	var exitErr *exec.ExitError
	if !errors.As(err, &exitErr) || exitErr.ExitCode() != 7 {
		t.Fatalf("the agent's exit code did not reach the shell: %v", err)
	}
	if stdout.Len() != 0 {
		t.Fatalf("the agent's output leaked past the log: %q", stdout.String())
	}
	logged := readDeployFile(t, agentLog)
	want := fmt.Sprintf("pid=%d args=serve --config %s", pid, filepath.Join(home, ".config", "ubique-agent", "config.json"))
	if !strings.Contains(logged, want) || !strings.Contains(logged, "to-stderr") {
		t.Fatalf("log %q lacks %q and the stderr line; the agent must exec in the shell's own process", logged, want)
	}
	if _, exit := runJXA(t, writeJXA(t), exitErr.ExitCode()<<8); exit != 7 {
		t.Fatalf("exit code 7 came back as %d", exit)
	}
}

// run runs a script of this directory with bash and returns its output and exit code.
func run(t *testing.T, env []string, script string, args ...string) (string, int) {
	t.Helper()
	cmd := exec.Command("bash", append([]string{script}, args...)...)
	cmd.Env = append(os.Environ(), env...)
	out, err := cmd.CombinedOutput()
	var exitErr *exec.ExitError
	switch {
	case err == nil:
		return string(out), 0
	case errors.As(err, &exitErr):
		return string(out), exitErr.ExitCode()
	}
	t.Fatal(err)
	return "", -1
}

func emptyHome(t *testing.T) string {
	home := filepath.Join(t.TempDir(), "my home")
	if err := os.Mkdir(home, 0o755); err != nil {
		t.Fatal(err)
	}
	return home
}

func assertUntouched(t *testing.T, home string) {
	t.Helper()
	entries, err := os.ReadDir(home)
	if err != nil || len(entries) != 0 {
		t.Fatalf("a dry run changed %s: %v %v", home, entries, err)
	}
}

func TestInstallDryRunPrintsThePlanAndChangesNothing(t *testing.T) {
	home := emptyHome(t)
	out, code := run(t, []string{"HOME=" + home}, "install.sh", "--dry-run", "--binary", "/nonexistent/ubique-agent")
	if code != 0 {
		t.Fatalf("exit %d: %s", code, out)
	}
	for _, want := range []string{
		"launchctl bootstrap gui/", label, "Library/LaunchAgents/" + label + ".plist", "Library/Logs/ubique-agent",
		".local/bin/ubique-agent", "my\\ home", "Nothing was changed",
	} {
		if !strings.Contains(out, want) {
			t.Errorf("the plan lacks %q:\n%s", want, out)
		}
	}
	assertUntouched(t, home)
}

func TestInstallPrintPlistFillsInTheHome(t *testing.T) {
	home := emptyHome(t)
	out, code := run(t, []string{"HOME=" + home}, "install.sh", "--print-plist")
	if code != 0 || strings.Contains(out, "__HOME__") {
		t.Fatalf("exit %d: %s", code, out)
	}
	p := parsePlist(t, out)
	if p["StandardOutPath"] != home+"/Library/Logs/ubique-agent/launchd.log" {
		t.Fatalf("StandardOutPath %v", p["StandardOutPath"])
	}
	if env, _ := p["EnvironmentVariables"].(map[string]any); env["HOME"] != home {
		t.Fatalf("EnvironmentVariables %v", p["EnvironmentVariables"])
	}
	if jxaOf(t, p) != jxaOf(t, templatePlist(t)) {
		t.Fatal("rendering changed the JXA; only __HOME__ may differ")
	}
}

func TestInstallRefusesAHomeThePlistCannotCarry(t *testing.T) {
	for _, home := range []string{"relative/home", "/Users/a&b", "/Users/a<b", "/Users/a'b", "/Users/a|b"} {
		out, code := run(t, []string{"HOME=" + home}, "install.sh", "--print-plist")
		if code == 0 || !strings.Contains(out, "HOME") {
			t.Errorf("HOME=%q: exit %d, %s", home, code, out)
		}
	}
}

func TestARealRunRefusesToRunOffTheMac(t *testing.T) {
	if runtime.GOOS == "darwin" {
		t.Skip("this is the Linux guard")
	}
	for _, script := range []string{"install.sh", "uninstall.sh"} {
		home := emptyHome(t)
		out, code := run(t, []string{"HOME=" + home}, script)
		if code == 0 || !strings.Contains(out, "macOS only") {
			t.Errorf("%s: exit %d, %s", script, code, out)
		}
		assertUntouched(t, home)
	}
}

func TestUninstallDryRunRemovesOnlyThePlist(t *testing.T) {
	home := emptyHome(t)
	out, code := run(t, []string{"HOME=" + home}, "uninstall.sh", "--dry-run")
	if code != 0 {
		t.Fatalf("exit %d: %s", code, out)
	}
	wantRM := "  + rm -f " + strings.ReplaceAll(home, " ", "\\ ") + "/Library/LaunchAgents/" + label + ".plist\n"
	if n := strings.Count(out, "  + rm "); n != 1 || !strings.Contains(out, wantRM) {
		t.Fatalf("want exactly one rm, of the plist only (%q):\n%s", wantRM, out)
	}
	for _, kept := range []string{".local/bin/ubique-agent", "config.json", "token", ".local/state/ubique-agent", "policy.json"} {
		if !strings.Contains(out, "Left in place") || !strings.Contains(out, kept) {
			t.Errorf("the output does not say it leaves %s:\n%s", kept, out)
		}
	}
	assertUntouched(t, home)
}

const otherLabel = "com.example.my-agent"

func TestInstallLabelCanBeOverriddenWithAnEnvironmentVariable(t *testing.T) {
	home := emptyHome(t)
	env := []string{"HOME=" + home, "UBIQUE_AGENT_LABEL=" + otherLabel}
	out, code := run(t, env, "install.sh", "--print-plist")
	if code != 0 {
		t.Fatalf("exit %d: %s", code, out)
	}
	p := parsePlist(t, out)
	if p["Label"] != otherLabel {
		t.Fatalf("Label %v, want %q", p["Label"], otherLabel)
	}
	if jxaOf(t, p) != jxaOf(t, templatePlist(t)) {
		t.Fatal("the label override changed the JXA; only the Label and __HOME__ may differ")
	}
	plan, code := run(t, env, "install.sh", "--dry-run", "--binary", "/nonexistent/ubique-agent")
	if code != 0 || !strings.Contains(plan, "Library/LaunchAgents/"+otherLabel+".plist") || !strings.Contains(plan, "label "+otherLabel+",") || strings.Contains(plan, "LaunchAgents/"+label) || strings.Contains(plan, "label "+label) {
		t.Fatalf("exit %d, the plan must install under %q and not under %q:\n%s", code, otherLabel, label, plan)
	}
	assertUntouched(t, home)
}

func TestUninstallUsesTheOverriddenLabel(t *testing.T) {
	home := emptyHome(t)
	out, code := run(t, []string{"HOME=" + home, "UBIQUE_AGENT_LABEL=" + otherLabel}, "uninstall.sh", "--dry-run")
	want := "/Library/LaunchAgents/" + otherLabel + ".plist\n"
	if code != 0 || !strings.Contains(out, want) || strings.Contains(out, label) {
		t.Fatalf("exit %d, want the plist of %q only:\n%s", code, otherLabel, out)
	}
}

func TestAnUnsafeLabelIsRefused(t *testing.T) {
	for _, bad := range []string{"has space", "a|b", "a/b", "../x", "a&b", "-leading", "a<b>"} {
		for _, script := range []string{"install.sh", "uninstall.sh"} {
			out, code := run(t, []string{"HOME=" + emptyHome(t), "UBIQUE_AGENT_LABEL=" + bad}, script, "--dry-run")
			if code == 0 || !strings.Contains(out, "UBIQUE_AGENT_LABEL") {
				t.Errorf("%s with label %q: exit %d, %s", script, bad, code, out)
			}
		}
	}
}

// stubBin makes a directory of stand-ins for the macOS commands the signing scripts call.
func stubBin(t *testing.T) (dir, callLog string) {
	t.Helper()
	dir = t.TempDir()
	callLog = filepath.Join(dir, "calls.log")
	stubs := map[string]string{
		"uname":    "#!/bin/sh\necho Darwin\n",
		"security": "#!/bin/sh\nprintf '%s\\n' \"$STUB_IDENTITIES\"\n",
		"codesign": `#!/bin/sh
echo "$*" >> "$STUB_CALLS"
case "$1" in
  --verify)
    if [ "${STUB_VERIFY:-ok}" = ok ]; then echo "x: valid on disk" >&2; exit 0; fi
    echo "x: invalid signature (code or signature have been modified)" >&2
    exit 1 ;;
  -d)
    echo "Executable=/x" >&2
    printf '%s\n' "$STUB_DR" ;;
esac
`,
	}
	for name, body := range stubs {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	return dir, callLog
}

const oneIdentity = `  1) 0123456789ABCDEF0123456789ABCDEF01234567 "Ubique Agent Signing"
     1 valid identities found`

const noIdentity = "     0 valid identities found"

func stubEnv(dir, callLog, identities, dr string) []string {
	return []string{"PATH=" + dir + ":" + os.Getenv("PATH"), "STUB_CALLS=" + callLog, "STUB_IDENTITIES=" + identities, "STUB_DR=" + dr}
}

func TestCheckSigningReadsTheDesignatedRequirement(t *testing.T) {
	leaf := `designated => identifier "ubique-agent" and certificate leaf = H"0123456789abcdef0123456789abcdef01234567"`
	for _, c := range []struct {
		name, identities, dr, verify string
		want                         int
		message                      string
	}{
		{"pinned to the certificate leaf", oneIdentity, leaf, "ok", 0, "OK:"},
		{"pinned, on a Mac with no identity", noIdentity, leaf, "ok", 0, "OK:"},
		{"an Apple identity", oneIdentity, `designated => identifier "ubique-agent" and anchor apple generic and certificate leaf[subject.OU] = "TEAM123456"`, "ok", 0, "OK:"},
		{"ad hoc (a cdhash)", oneIdentity, `designated => cdhash H"0123456789abcdef0123456789abcdef01234567"`, "ok", 1, "FAIL: the designated requirement pins a cdhash"},
		{"a cdhash beside the identifier", oneIdentity, `designated => identifier "ubique-agent" and cdhash H"0123456789abcdef0123456789abcdef01234567"`, "ok", 1, "FAIL: the designated requirement pins a cdhash"},
		{"another identifier", oneIdentity, `designated => identifier "a.out" and certificate leaf = H"0123456789abcdef0123456789abcdef01234567"`, "ok", 1, "identifier"},
		{"no certificate in the requirement", oneIdentity, `designated => identifier "ubique-agent"`, "ok", 1, "pin a certificate"},
		{"no requirement at all", oneIdentity, "", "ok", 1, "identifier"},
		{"the signature does not verify", oneIdentity, leaf, "bad", 1, "does not verify"},
	} {
		dir, callLog := stubBin(t)
		env := append(stubEnv(dir, callLog, c.identities, c.dr), "STUB_VERIFY="+c.verify)
		out, code := run(t, env, "check-signing.sh", "/some/ubique-agent")
		if code != c.want || !strings.Contains(out, c.message) {
			t.Errorf("%s: exit %d, want %d with %q:\n%s", c.name, code, c.want, c.message, out)
		}
	}
}

func TestCheckSigningWithoutABinaryReportsIdentities(t *testing.T) {
	for identities, want := range map[string]int{oneIdentity: 0, noIdentity: 3} {
		dir, callLog := stubBin(t)
		out, code := run(t, stubEnv(dir, callLog, identities, ""), "check-signing.sh")
		if code != want || !strings.Contains(out, "valid identities") {
			t.Errorf("identities %q: exit %d, want %d:\n%s", identities, code, want, out)
		}
		if calls, _ := os.ReadFile(callLog); len(calls) != 0 {
			t.Errorf("no binary was given, yet codesign ran: %s", calls)
		}
	}
}

func TestSignRunsCodesignWithAStableIdentifierThenChecks(t *testing.T) {
	dir, callLog := stubBin(t)
	dr := `designated => identifier "ubique-agent" and certificate leaf = H"0123456789abcdef0123456789abcdef01234567"`
	binary := filepath.Join(t.TempDir(), "ubique-agent")
	if err := os.WriteFile(binary, []byte("not a real binary"), 0o755); err != nil {
		t.Fatal(err)
	}
	out, code := run(t, stubEnv(dir, callLog, oneIdentity, dr), "sign.sh", "Ubique Agent Signing", binary)
	if code != 0 || !strings.Contains(out, "OK:") {
		t.Fatalf("exit %d:\n%s", code, out)
	}
	calls := readDeployFile(t, callLog)
	if !strings.HasPrefix(calls, "--force --sign Ubique Agent Signing --identifier ubique-agent "+binary+"\n") {
		t.Fatalf("codesign calls:\n%s", calls)
	}
	if !strings.Contains(calls, "--verify --strict") || !strings.Contains(calls, "-d -r-") {
		t.Fatalf("the signature was not checked after signing:\n%s", calls)
	}
}

func TestSignRefusesTheAdHocIdentityAndDryRunsSafely(t *testing.T) {
	dir, callLog := stubBin(t)
	if out, code := run(t, stubEnv(dir, callLog, oneIdentity, ""), "sign.sh", "-", "/x"); code == 0 || !strings.Contains(out, "ad hoc") {
		t.Fatalf("exit %d: %s", code, out)
	}
	out, code := run(t, stubEnv(dir, callLog, oneIdentity, ""), "sign.sh", "--dry-run", "Ubique Agent Signing", "/x/ubique-agent")
	if code != 0 || !strings.Contains(out, "codesign --force --sign Ubique\\ Agent\\ Signing --identifier ubique-agent /x/ubique-agent") {
		t.Fatalf("exit %d: %s", code, out)
	}
	if calls, _ := os.ReadFile(callLog); len(calls) != 0 {
		t.Fatalf("a dry run called codesign: %s", calls)
	}
}

func TestScriptsAreStrictAndPassShellcheck(t *testing.T) {
	for _, name := range scripts[:4] {
		text := readDeployFile(t, name)
		if !strings.HasPrefix(text, "#!/usr/bin/env bash\n") || !strings.Contains(text, "\nset -euo pipefail\n") {
			t.Errorf("%s needs the env-bash shebang and set -euo pipefail", name)
		}
		if out, err := exec.Command("bash", "-n", name).CombinedOutput(); err != nil {
			t.Errorf("bash -n %s: %v\n%s", name, err, out)
		}
		if info, err := os.Stat(name); err != nil || info.Mode().Perm()&0o100 == 0 {
			t.Errorf("%s must be executable", name)
		}
	}
	shellcheck, err := exec.LookPath("shellcheck")
	if err != nil {
		t.Skip("shellcheck is not installed")
	}
	if out, err := exec.Command(shellcheck, append([]string{"-x"}, scripts...)...).CombinedOutput(); err != nil {
		t.Fatalf("shellcheck: %v\n%s", err, out)
	}
}

func TestMacConfigExampleLoadsAndAnswersOnlyTheVPS(t *testing.T) {
	cfg, err := server.LoadConfig("config.example.json")
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Shell != "/bin/zsh" || !strings.HasSuffix(cfg.Listen, ":47331") || len(cfg.AllowedSources) != 1 || cfg.AllowedSources[0] != "100.64.0.1" {
		t.Fatalf("config %+v: want zsh, port 47331 and only the VPS as a source", cfg)
	}
	if !strings.HasPrefix(cfg.TokenFile, "/") {
		t.Fatalf("token_file %q must be an absolute path: the agent does not expand ~", cfg.TokenFile)
	}
}

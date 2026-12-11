// Command crap reports the CRAP score of every function in one Go module:
// cyclomatic complexity weighed against test coverage, c*c*(1-cov)^3 + c.
// It runs the module's tests with cross-package coverage and exits 1 when any
// function scores 10 or more.
//
// Usage: go run . <module-dir>
package main

import (
	"bufio"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
)

const threshold = 10

type fn struct {
	file     string // relative to the module root
	name     string
	line     int
	cc       int
	cov      float64
	measured bool // false when the file was not built on this platform
}

func (f fn) crap() float64 {
	u := 1 - f.cov
	return float64(f.cc*f.cc)*u*u*u + float64(f.cc)
}

func main() {
	if len(os.Args) != 2 {
		fmt.Fprintln(os.Stderr, "usage: crap <module-dir>")
		os.Exit(2)
	}
	code, err := run(os.Args[1])
	if err != nil {
		fmt.Fprintln(os.Stderr, "crap:", err)
		os.Exit(2)
	}
	os.Exit(code)
}

func run(dir string) (int, error) {
	root, err := filepath.Abs(dir)
	if err != nil {
		return 0, err
	}
	module, err := modulePath(root)
	if err != nil {
		return 0, err
	}
	funcs, err := parseFuncs(root)
	if err != nil {
		return 0, err
	}
	report, err := coverage(root)
	if err != nil {
		return 0, err
	}
	applyCoverage(funcs, module, report)
	return print(funcs), nil
}

func modulePath(root string) (string, error) {
	data, err := os.ReadFile(filepath.Join(root, "go.mod"))
	if err != nil {
		return "", err
	}
	for _, line := range strings.Split(string(data), "\n") {
		if rest, ok := strings.CutPrefix(strings.TrimSpace(line), "module "); ok {
			return strings.TrimSpace(rest), nil
		}
	}
	return "", fmt.Errorf("no module line in %s/go.mod", root)
}

// parseFuncs maps "relative/file.go:line" to each function declared in the module.
func parseFuncs(root string) (map[string]*fn, error) {
	funcs := map[string]*fn{}
	fset := token.NewFileSet()
	err := filepath.WalkDir(root, func(p string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			if n := d.Name(); n == "vendor" || n == "testdata" || n == "bin" {
				return filepath.SkipDir
			}
			return nil
		}
		if !strings.HasSuffix(p, ".go") || strings.HasSuffix(p, "_test.go") {
			return nil
		}
		file, err := parser.ParseFile(fset, p, nil, 0)
		if err != nil {
			return err
		}
		rel, _ := filepath.Rel(root, p)
		for _, decl := range file.Decls {
			if fd, ok := decl.(*ast.FuncDecl); ok && fd.Body != nil {
				line := fset.Position(fd.Pos()).Line
				funcs[rel+":"+strconv.Itoa(line)] = &fn{file: rel, name: fd.Name.Name, line: line, cc: complexity(fd.Body)}
			}
		}
		return nil
	})
	return funcs, err
}

// complexity counts decision points: if, for, range, non-default case and
// select clauses, && and ||.
func complexity(body ast.Node) int {
	c := 1
	ast.Inspect(body, func(n ast.Node) bool {
		switch x := n.(type) {
		case *ast.IfStmt, *ast.ForStmt, *ast.RangeStmt:
			c++
		case *ast.CaseClause:
			if x.List != nil {
				c++
			}
		case *ast.CommClause:
			if x.Comm != nil {
				c++
			}
		case *ast.BinaryExpr:
			if x.Op == token.LAND || x.Op == token.LOR {
				c++
			}
		}
		return true
	})
	return c
}

// coverage runs the module's tests and returns "go tool cover -func" output.
func coverage(root string) (string, error) {
	tmp, err := os.MkdirTemp("", "crap-")
	if err != nil {
		return "", err
	}
	defer os.RemoveAll(tmp)
	profile := filepath.Join(tmp, "cover.out")
	test := exec.Command("go", "test", "-count=1", "-coverpkg=./...", "-coverprofile="+profile, "./...")
	test.Dir = root
	if out, err := test.CombinedOutput(); err != nil {
		return "", fmt.Errorf("go test failed:\n%s", out)
	}
	cover := exec.Command("go", "tool", "cover", "-func="+profile)
	cover.Dir = root
	out, err := cover.Output()
	return string(out), err
}

func applyCoverage(funcs map[string]*fn, module, report string) {
	sc := bufio.NewScanner(strings.NewReader(report))
	for sc.Scan() {
		f := strings.Fields(sc.Text())
		if len(f) < 3 || !strings.HasSuffix(f[2], "%") {
			continue
		}
		loc := strings.Split(strings.TrimSuffix(f[0], ":"), ":")
		if len(loc) < 2 {
			continue
		}
		key := strings.TrimPrefix(loc[0], module+"/") + ":" + loc[1]
		if x, ok := funcs[key]; ok {
			pct, _ := strconv.ParseFloat(strings.TrimSuffix(f[2], "%"), 64)
			x.cov, x.measured = pct/100, true
		}
	}
}

func print(funcs map[string]*fn) int {
	var measured, skipped, over []*fn
	for _, f := range funcs {
		switch {
		case !f.measured:
			skipped = append(skipped, f)
		case f.crap() >= threshold:
			over = append(over, f)
			measured = append(measured, f)
		default:
			measured = append(measured, f)
		}
	}
	sort.Slice(over, func(i, j int) bool { return over[i].crap() > over[j].crap() })
	sort.Slice(skipped, func(i, j int) bool { return skipped[i].file < skipped[j].file })
	fmt.Printf("%d functions measured, %d at CRAP %d or more\n", len(measured), len(over), threshold)
	for _, f := range over {
		fmt.Printf("%6.1f  complexity %-2d coverage %5.1f%%  %s  %s:%d\n", f.crap(), f.cc, f.cov*100, f.name, f.file, f.line)
	}
	if len(skipped) > 0 {
		fmt.Printf("%d functions not built on this platform (check them on the other OS):\n", len(skipped))
		for _, f := range skipped {
			fmt.Printf("        %s  %s:%d\n", f.name, f.file, f.line)
		}
	}
	if len(over) > 0 {
		return 1
	}
	return 0
}

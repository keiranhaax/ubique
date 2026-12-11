//go:build darwin || linux

// Package ps lists and kills processes for the agent's /v1/ps endpoints.
package ps

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"slices"
	"strconv"
	"strings"
	"syscall"
)

// Process is one row of list_processes.
type Process struct {
	PID     int     `json:"pid"`
	PPID    int     `json:"ppid"`
	CPU     float64 `json:"cpu"`
	Mem     float64 `json:"mem"`
	RSSKB   int64   `json:"rssKb"`
	User    string  `json:"user"`
	Command string  `json:"command"`
}

// List returns every process on the machine.
func List(ctx context.Context) ([]Process, error) {
	cmd := exec.CommandContext(ctx, "ps", "-A", "-o", "pid=,ppid=,pcpu=,pmem=,rss=,user=,comm=")
	cmd.Env = append(os.Environ(), "LC_ALL=C")
	out, err := cmd.Output()
	if err != nil {
		return nil, fmt.Errorf("ps: %w", err)
	}
	var procs []Process
	for _, line := range strings.Split(string(out), "\n") {
		if p, ok := parseLine(line); ok {
			procs = append(procs, p)
		}
	}
	return procs, nil
}

func parseLine(line string) (Process, bool) {
	f := strings.Fields(line)
	if len(f) < 7 {
		return Process{}, false
	}
	pid, err1 := strconv.Atoi(f[0])
	ppid, err2 := strconv.Atoi(f[1])
	if err1 != nil || err2 != nil {
		return Process{}, false
	}
	cpu, _ := strconv.ParseFloat(f[2], 64)
	mem, _ := strconv.ParseFloat(f[3], 64)
	rss, _ := strconv.ParseInt(f[4], 10, 64)
	return Process{PID: pid, PPID: ppid, CPU: cpu, Mem: mem, RSSKB: rss, User: f[5], Command: strings.Join(f[6:], " ")}, true
}

// Descendants lists root's descendants, deepest first, so children die before parents.
func Descendants(procs []Process, root int) []int {
	children := map[int][]int{}
	for _, p := range procs {
		if p.PID != p.PPID {
			children[p.PPID] = append(children[p.PPID], p.PID)
		}
	}
	var out []int
	seen := map[int]bool{root: true}
	var walk func(int)
	walk = func(pid int) {
		for _, c := range children[pid] {
			if seen[c] {
				continue
			}
			seen[c] = true
			walk(c)
			out = append(out, c)
		}
	}
	walk(root)
	return out
}

// Kill sends SIGKILL to pid and, when tree is set, to its descendants first.
// It refuses pid 1 and any pid in protect. A pid that is already gone is not an error.
func Kill(ctx context.Context, pid int, tree bool, protect []int) ([]int, error) {
	if pid <= 1 || slices.Contains(protect, pid) {
		return nil, fmt.Errorf("refusing to kill pid %d", pid)
	}
	targets, err := killTargets(ctx, pid, tree)
	if err != nil {
		return nil, err
	}
	return killAll(targets, pid, protect)
}

func killTargets(ctx context.Context, pid int, tree bool) ([]int, error) {
	if !tree {
		return []int{pid}, nil
	}
	procs, err := List(ctx)
	if err != nil {
		return nil, err
	}
	return append(Descendants(procs, pid), pid), nil
}

func killAll(targets []int, root int, protect []int) ([]int, error) {
	var killed []int
	for _, p := range targets {
		if slices.Contains(protect, p) {
			continue
		}
		err := syscall.Kill(p, syscall.SIGKILL)
		switch {
		case err == nil:
			killed = append(killed, p)
		case p == root && !errors.Is(err, syscall.ESRCH):
			return killed, fmt.Errorf("kill %d: %w", p, err)
		}
	}
	return killed, nil
}

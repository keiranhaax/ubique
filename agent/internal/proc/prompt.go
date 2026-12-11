package proc

import (
	"fmt"
	"regexp"
	"strings"
)

var defaultPrompts = mustCompileAll([]string{
	`^(>>>|\.\.\.) ?$`,                         // Python
	`^(?:(?:>>>|\.\.\.) )+$`,                   // Python, one prompt per line of a multi-line input
	`^In \[\d+\]: ?$`,                          // IPython
	`^\(Pdb\) ?$`,                              // pdb
	`^(irb|pry)\b.*[>*] ?$`,                    // Ruby
	`^[\w.-]*=?[#>] ?$`,                        // node, psql, mysql, sqlite, julia
	`[$#%❯➜] ?$`,                               // shells
	`(\?|\[[yYnN/]+\]|\([yYnN/]+\)) ?:? ?$`,    // questions
	`(?i)(password|passphrase|pin)[^:\n]*: ?$`, // secrets
})

func mustCompileAll(exprs []string) []*regexp.Regexp {
	out := make([]*regexp.Regexp, len(exprs))
	for i, e := range exprs {
		out[i] = regexp.MustCompile(e)
	}
	return out
}

// CompilePrompts compiles caller-supplied prompt patterns.
func CompilePrompts(exprs []string) ([]*regexp.Regexp, error) {
	out := make([]*regexp.Regexp, 0, len(exprs))
	for _, e := range exprs {
		re, err := regexp.Compile(e)
		if err != nil {
			return nil, fmt.Errorf("prompt pattern %q: %w", e, err)
		}
		out = append(out, re)
	}
	return out, nil
}

// IsPrompt reports whether an unfinished last line looks like a prompt waiting for input.
func IsPrompt(line string, extra []*regexp.Regexp) bool {
	if strings.TrimSpace(line) == "" || len(line) > 200 {
		return false
	}
	for _, re := range extra {
		if re.MatchString(line) {
			return true
		}
	}
	for _, re := range defaultPrompts {
		if re.MatchString(line) {
			return true
		}
	}
	return false
}

package fsops

import (
	"math"
	"sort"
	"strings"
)

// NearMiss is the closest text to a search string that was not found exactly.
type NearMiss struct {
	Line       int     `json:"line"`
	Similarity float64 `json:"similarity"`
	Found      string  `json:"found"`
	Diff       string  `json:"diff"`
}

const (
	nearMissMaxBytes    = 1 << 20
	nearMissCandidates  = 8
	levenshteinMaxRunes = 2000
)

// FindNearMiss returns the block of lines most similar to want, or nil when the
// content is empty or too large to search.
func FindNearMiss(content, want string) *NearMiss {
	if content == "" || len(content) > nearMissMaxBytes {
		return nil
	}
	var best *NearMiss
	bestSim := -1.0
	for _, c := range candidates(content, want) {
		if sim := similarity(want, c.text); sim > bestSim {
			bestSim = sim
			best = &NearMiss{Line: c.line + 1, Similarity: math.Round(sim*1000) / 1000, Found: c.text, Diff: CharDiff(want, c.text)}
		}
	}
	return best
}

type candidate struct {
	line  int
	text  string
	score float64
}

// candidates ranks windows of lines around the size of want by shared trigrams
// and keeps the best few for the slower edit-distance comparison.
func candidates(content, want string) []candidate {
	lines := strings.SplitAfter(content, "\n")
	grams := trigrams(want)
	size := strings.Count(strings.TrimSuffix(want, "\n"), "\n") + 1
	var all []candidate
	for w := max(1, size-1); w <= size+1; w++ {
		for i := 0; i+w <= len(lines); i++ {
			text := strings.Join(lines[i:i+w], "")
			if !strings.HasSuffix(want, "\n") {
				text = strings.TrimSuffix(text, "\n")
			}
			all = append(all, candidate{line: i, text: text, score: overlap(grams, text)})
		}
	}
	sort.SliceStable(all, func(a, b int) bool { return all[a].score > all[b].score })
	return all[:min(len(all), nearMissCandidates)]
}

func trigrams(s string) map[string]struct{} {
	r := []rune(s)
	set := make(map[string]struct{}, len(r))
	for i := 0; i+3 <= len(r); i++ {
		set[string(r[i:i+3])] = struct{}{}
	}
	return set
}

func overlap(want map[string]struct{}, text string) float64 {
	got := trigrams(text)
	if len(want) == 0 || len(got) == 0 {
		return 0
	}
	hits := 0
	for g := range got {
		if _, ok := want[g]; ok {
			hits++
		}
	}
	return float64(hits) / float64(max(len(want), len(got)))
}

func similarity(a, b string) float64 {
	ra, rb := truncRunes(a), truncRunes(b)
	longest := max(len(ra), len(rb))
	if longest == 0 {
		return 1
	}
	return 1 - float64(levenshtein(ra, rb))/float64(longest)
}

func truncRunes(s string) []rune {
	r := []rune(s)
	if len(r) > levenshteinMaxRunes {
		r = r[:levenshteinMaxRunes]
	}
	return r
}

func levenshtein(a, b []rune) int {
	prev := make([]int, len(b)+1)
	cur := make([]int, len(b)+1)
	for j := range prev {
		prev[j] = j
	}
	for i := 1; i <= len(a); i++ {
		cur[0] = i
		for j := 1; j <= len(b); j++ {
			cost := 1
			if a[i-1] == b[j-1] {
				cost = 0
			}
			cur[j] = min(prev[j]+1, cur[j-1]+1, prev[j-1]+cost)
		}
		prev, cur = cur, prev
	}
	return prev[len(b)]
}

// CharDiff marks where found differs from expected:
// common prefix, {-text only in expected-}, {+text only in found+}, common suffix.
func CharDiff(expected, found string) string {
	e, f := []rune(expected), []rune(found)
	p := 0
	for p < len(e) && p < len(f) && e[p] == f[p] {
		p++
	}
	s := 0
	for s < len(e)-p && s < len(f)-p && e[len(e)-1-s] == f[len(f)-1-s] {
		s++
	}
	var b strings.Builder
	b.WriteString(string(e[:p]))
	if removed := string(e[p : len(e)-s]); removed != "" {
		b.WriteString("{-" + removed + "-}")
	}
	if added := string(f[p : len(f)-s]); added != "" {
		b.WriteString("{+" + added + "+}")
	}
	b.WriteString(string(e[len(e)-s:]))
	return b.String()
}

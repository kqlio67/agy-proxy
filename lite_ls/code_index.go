package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode"
)

const (
	codeIndexMaxFileBytes = 512 * 1024 // 512 KiB per indexed text file
	codeIndexMaxFiles     = 15000
	codeIndexMaxSnippet   = 500
)

var codeIndexIgnoreDirs = map[string]bool{
	".git":          true,
	"node_modules":  true,
	".venv":         true,
	"venv":          true,
	"__pycache__":   true,
	".pytest_cache": true,
	".ruff_cache":   true,
	"dist":          true,
	"build":         true,
	".next":         true,
	".cache":        true,
}

// CodeIndexHit represents a single ranked match returned by SearchIndex.
type CodeIndexHit struct {
	Path  string `json:"path"`
	Line  int    `json:"line"`
	Text  string `json:"text"`
	Score int    `json:"score"`
}

// CodeIndexStatus reports the current state of the pure-Go inverted code index.
type CodeIndexStatus struct {
	Engine        string  `json:"engine"`
	FTSAvailable  bool    `json:"ftsAvailable"`
	Root          string  `json:"root"`
	IndexedFiles  int     `json:"indexedFiles"`
	UniqueTokens  int     `json:"uniqueTokens"`
	LastIndexedAt float64 `json:"lastIndexedAt"`
	Added         int     `json:"added,omitempty"`
	Updated       int     `json:"updated,omitempty"`
	Removed       int     `json:"removed,omitempty"`
	PersistedPath string  `json:"persistedPath,omitempty"`
}

type indexedFileMeta struct {
	MTimeNs int64          `json:"mtimeNs"`
	Size    int64          `json:"size"`
	Tokens  map[string]int `json:"tokens"`
}

type persistedCodeIndex struct {
	Root          string                     `json:"root"`
	LastIndexedAt float64                    `json:"lastIndexedAt"`
	Files         map[string]indexedFileMeta `json:"files"`
}

// CodeIndex is a thread-safe incremental pure-Go inverted token index for a workspace.
type CodeIndex struct {
	mu            sync.RWMutex
	persistPath   string
	root          string
	lastIndexedAt float64
	files         map[string]indexedFileMeta
	inverted      map[string]map[string]int // token -> relPath -> count
}

// NewCodeIndex creates a new in-memory CodeIndex with optional atomic JSON persistence.
func NewCodeIndex(persistPath string) *CodeIndex {
	ci := &CodeIndex{
		persistPath: persistPath,
		files:       make(map[string]indexedFileMeta),
		inverted:    make(map[string]map[string]int),
	}
	if persistPath != "" {
		_ = ci.Load(persistPath)
	}
	return ci
}

var (
	defaultCodeIndexOnce sync.Once
	defaultCodeIndexInst *CodeIndex
)

func getDefaultCodeIndex() *CodeIndex {
	defaultCodeIndexOnce.Do(func() {
		defaultCodeIndexInst = NewCodeIndex("")
	})
	return defaultCodeIndexInst
}

// IndexWorkspace incrementally indexes text files under root using the default code index.
func IndexWorkspace(root string) CodeIndexStatus {
	return getDefaultCodeIndex().IndexWorkspace(root)
}

// SearchIndex queries the default inverted code index for matching files and line snippets.
func SearchIndex(query string, limit int) []CodeIndexHit {
	return getDefaultCodeIndex().SearchIndex(query, limit)
}

// GetIndexStatus returns the status of the default code index.
func GetIndexStatus() CodeIndexStatus {
	return getDefaultCodeIndex().GetIndexStatus()
}

func isProbablyBinaryBytes(sample []byte) bool {
	if len(sample) > 4096 {
		sample = sample[:4096]
	}
	return bytes.IndexByte(sample, 0) >= 0
}

func tokenizeText(text string) map[string]int {
	counts := make(map[string]int)
	var b strings.Builder
	flush := func() {
		if b.Len() >= 2 {
			tok := b.String()
			if len(tok) > 64 {
				tok = tok[:64]
			}
			counts[tok]++
		}
		b.Reset()
	}
	for _, r := range text {
		if unicode.IsLetter(r) || unicode.IsDigit(r) || r == '_' {
			b.WriteRune(unicode.ToLower(r))
		} else {
			flush()
		}
	}
	flush()
	return counts
}

func tokenizeQuery(query string) []string {
	seen := make(map[string]bool)
	var out []string
	var b strings.Builder
	flush := func() {
		if b.Len() > 0 {
			tok := b.String()
			if len(tok) > 64 {
				tok = tok[:64]
			}
			if !seen[tok] {
				seen[tok] = true
				out = append(out, tok)
			}
		}
		b.Reset()
	}
	for _, r := range query {
		if unicode.IsLetter(r) || unicode.IsDigit(r) || r == '_' {
			b.WriteRune(unicode.ToLower(r))
		} else {
			flush()
		}
	}
	flush()
	return out
}

func (ci *CodeIndex) removeFileLocked(rel string) {
	meta, ok := ci.files[rel]
	if !ok {
		return
	}
	for tok := range meta.Tokens {
		if posting, exists := ci.inverted[tok]; exists {
			delete(posting, rel)
			if len(posting) == 0 {
				delete(ci.inverted, tok)
			}
		}
	}
	delete(ci.files, rel)
}

func (ci *CodeIndex) addFileLocked(rel string, mtimeNs, size int64, tokens map[string]int) {
	ci.removeFileLocked(rel)
	ci.files[rel] = indexedFileMeta{
		MTimeNs: mtimeNs,
		Size:    size,
		Tokens:  tokens,
	}
	for tok, cnt := range tokens {
		posting, exists := ci.inverted[tok]
		if !exists {
			posting = make(map[string]int)
			ci.inverted[tok] = posting
		}
		posting[rel] = cnt
	}
}

// IndexWorkspace incrementally indexes text files under root using mtime+size fingerprints.
func (ci *CodeIndex) IndexWorkspace(root string) CodeIndexStatus {
	root = strings.TrimSpace(root)
	if root == "" {
		return ci.GetIndexStatus()
	}
	absRoot, err := filepath.Abs(root)
	if err != nil {
		return ci.GetIndexStatus()
	}
	info, err := os.Stat(absRoot)
	if err != nil || !info.IsDir() {
		return ci.GetIndexStatus()
	}

	type pendingFile struct {
		rel     string
		mtimeNs int64
		size    int64
		tokens  map[string]int
	}

	// Snapshot existing fingerprints so disk I/O happens without holding the write lock.
	ci.mu.RLock()
	rootChanged := ci.root != "" && ci.root != absRoot
	existing := make(map[string][2]int64, len(ci.files))
	if !rootChanged {
		for rel, meta := range ci.files {
			existing[rel] = [2]int64{meta.MTimeNs, meta.Size}
		}
	}
	ci.mu.RUnlock()

	seen := make(map[string]bool)
	var updates []pendingFile
	scanned := 0

	_ = filepath.WalkDir(absRoot, func(p string, d fs.DirEntry, walkErr error) error {
		if walkErr != nil {
			return nil
		}
		if d.IsDir() {
			if p != absRoot && codeIndexIgnoreDirs[d.Name()] {
				return filepath.SkipDir
			}
			return nil
		}
		if d.Type()&fs.ModeSymlink != 0 || !d.Type().IsRegular() {
			return nil
		}
		if scanned >= codeIndexMaxFiles {
			return fs.SkipAll
		}
		scanned++

		fi, err := d.Info()
		if err != nil || fi.Size() > codeIndexMaxFileBytes {
			return nil
		}
		relFS, err := filepath.Rel(absRoot, p)
		if err != nil {
			return nil
		}
		rel := filepath.ToSlash(relFS)
		seen[rel] = true

		mtimeNs := fi.ModTime().UnixNano()
		size := fi.Size()
		if prev, ok := existing[rel]; ok && prev[0] == mtimeNs && prev[1] == size {
			return nil
		}

		raw, err := os.ReadFile(p)
		if err != nil || isProbablyBinaryBytes(raw) {
			return nil
		}
		tokens := tokenizeText(string(raw))
		updates = append(updates, pendingFile{
			rel:     rel,
			mtimeNs: mtimeNs,
			size:    size,
			tokens:  tokens,
		})
		return nil
	})

	added := 0
	updated := 0
	removed := 0

	ci.mu.Lock()
	if ci.root != "" && ci.root != absRoot {
		ci.files = make(map[string]indexedFileMeta)
		ci.inverted = make(map[string]map[string]int)
	}
	for _, u := range updates {
		if _, existed := ci.files[u.rel]; existed {
			updated++
		} else {
			added++
		}
		ci.addFileLocked(u.rel, u.mtimeNs, u.size, u.tokens)
	}
	var stale []string
	for rel := range ci.files {
		if !seen[rel] {
			stale = append(stale, rel)
		}
	}
	for _, rel := range stale {
		ci.removeFileLocked(rel)
		removed++
	}
	ci.root = absRoot
	ci.lastIndexedAt = float64(time.Now().UnixNano()) / 1e9
	st := CodeIndexStatus{
		Engine:        "go-inverted-index",
		FTSAvailable:  false,
		Root:          ci.root,
		IndexedFiles:  len(ci.files),
		UniqueTokens:  len(ci.inverted),
		LastIndexedAt: ci.lastIndexedAt,
		Added:         added,
		Updated:       updated,
		Removed:       removed,
		PersistedPath: ci.persistPath,
	}
	persistPath := ci.persistPath
	ci.mu.Unlock()

	if persistPath != "" {
		_ = ci.Save(persistPath)
	}
	return st
}

// SearchIndex queries the inverted index and returns ranked matching files with line snippets.
func (ci *CodeIndex) SearchIndex(query string, limit int) []CodeIndexHit {
	q := strings.TrimSpace(query)
	if q == "" {
		return []CodeIndexHit{}
	}
	if limit <= 0 {
		limit = 50
	}
	if limit > 200 {
		limit = 200
	}
	qLow := strings.ToLower(q)
	tokens := tokenizeQuery(q)

	type candidate struct {
		rel   string
		score int
	}

	ci.mu.RLock()
	root := ci.root
	scores := make(map[string]int)
	matchedTokens := make(map[string]int)

	if len(tokens) > 0 {
		for _, tok := range tokens {
			posting := ci.inverted[tok]
			if len(posting) == 0 {
				continue
			}
			for rel, cnt := range posting {
				scores[rel] += cnt
				matchedTokens[rel]++
			}
		}
	}
	// Boost or include path matches.
	for rel := range ci.files {
		if strings.Contains(strings.ToLower(rel), qLow) {
			scores[rel] += 10
		}
	}
	ci.mu.RUnlock()

	if len(scores) == 0 {
		return []CodeIndexHit{}
	}

	candidates := make([]candidate, 0, len(scores))
	for rel, sc := range scores {
		// Reward files matching all query tokens.
		if len(tokens) > 1 && matchedTokens[rel] == len(tokens) {
			sc += 20 * len(tokens)
		} else {
			sc += 5 * matchedTokens[rel]
		}
		candidates = append(candidates, candidate{rel: rel, score: sc})
	}
	sort.Slice(candidates, func(i, j int) bool {
		if candidates[i].score != candidates[j].score {
			return candidates[i].score > candidates[j].score
		}
		return candidates[i].rel < candidates[j].rel
	})

	// Scan more candidates than limit so exact phrase matches can bubble up.
	scanCap := limit * 3
	if scanCap > len(candidates) {
		scanCap = len(candidates)
	}
	hits := make([]CodeIndexHit, 0, limit)
	for _, c := range candidates[:scanCap] {
		lineNum, lineText, exact := findBestLineSnippet(filepath.Join(root, filepath.FromSlash(c.rel)), qLow, tokens)
		score := c.score
		if exact {
			score += 30
		}
		hits = append(hits, CodeIndexHit{
			Path:  c.rel,
			Line:  lineNum,
			Text:  lineText,
			Score: score,
		})
	}
	sort.Slice(hits, func(i, j int) bool {
		if hits[i].Score != hits[j].Score {
			return hits[i].Score > hits[j].Score
		}
		return hits[i].Path < hits[j].Path
	})
	if len(hits) > limit {
		hits = hits[:limit]
	}
	return hits
}

func findBestLineSnippet(fullPath, qLow string, tokens []string) (int, string, bool) {
	f, err := os.Open(fullPath)
	if err != nil {
		return 1, "", false
	}
	defer f.Close()

	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 0, 64*1024), 512*1024)
	firstLine := ""
	tokLine := 0
	tokText := ""
	lineNo := 0
	for sc.Scan() {
		lineNo++
		line := sc.Text()
		if lineNo == 1 {
			firstLine = truncateSnippet(strings.TrimSpace(line))
		}
		low := strings.ToLower(line)
		if strings.Contains(low, qLow) {
			return lineNo, truncateSnippet(strings.TrimSpace(line)), true
		}
		if tokLine == 0 {
			for _, tok := range tokens {
				if strings.Contains(low, tok) {
					tokLine = lineNo
					tokText = truncateSnippet(strings.TrimSpace(line))
					break
				}
			}
		}
	}
	if tokLine > 0 {
		return tokLine, tokText, false
	}
	return 1, firstLine, false
}

func truncateSnippet(s string) string {
	if len(s) <= codeIndexMaxSnippet {
		return s
	}
	return s[:codeIndexMaxSnippet]
}

// GetIndexStatus returns a snapshot of the index statistics.
func (ci *CodeIndex) GetIndexStatus() CodeIndexStatus {
	ci.mu.RLock()
	defer ci.mu.RUnlock()
	return CodeIndexStatus{
		Engine:        "go-inverted-index",
		FTSAvailable:  false,
		Root:          ci.root,
		IndexedFiles:  len(ci.files),
		UniqueTokens:  len(ci.inverted),
		LastIndexedAt: ci.lastIndexedAt,
		PersistedPath: ci.persistPath,
	}
}

// Clear removes all indexed files and tokens from memory.
func (ci *CodeIndex) Clear() {
	ci.mu.Lock()
	ci.root = ""
	ci.lastIndexedAt = 0
	ci.files = make(map[string]indexedFileMeta)
	ci.inverted = make(map[string]map[string]int)
	ci.mu.Unlock()
}

// Save atomically persists the inverted index metadata to disk as JSON.
func (ci *CodeIndex) Save(path string) error {
	if strings.TrimSpace(path) == "" {
		return nil
	}
	ci.mu.RLock()
	snap := persistedCodeIndex{
		Root:          ci.root,
		LastIndexedAt: ci.lastIndexedAt,
		Files:         make(map[string]indexedFileMeta, len(ci.files)),
	}
	for rel, meta := range ci.files {
		tokCopy := make(map[string]int, len(meta.Tokens))
		for k, v := range meta.Tokens {
			tokCopy[k] = v
		}
		snap.Files[rel] = indexedFileMeta{
			MTimeNs: meta.MTimeNs,
			Size:    meta.Size,
			Tokens:  tokCopy,
		}
	}
	ci.mu.RUnlock()

	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	raw, err := json.Marshal(snap)
	if err != nil {
		return err
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, raw, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

// Load restores index metadata from a JSON snapshot written by Save.
func (ci *CodeIndex) Load(path string) error {
	if strings.TrimSpace(path) == "" {
		return nil
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	var snap persistedCodeIndex
	if err := json.Unmarshal(raw, &snap); err != nil {
		return err
	}
	ci.mu.Lock()
	ci.root = snap.Root
	ci.lastIndexedAt = snap.LastIndexedAt
	ci.files = make(map[string]indexedFileMeta, len(snap.Files))
	ci.inverted = make(map[string]map[string]int)
	for rel, meta := range snap.Files {
		ci.addFileLocked(rel, meta.MTimeNs, meta.Size, meta.Tokens)
	}
	ci.mu.Unlock()
	return nil
}

// FindDefinitions returns indexed hits for symbol that resemble declarations.
func (ci *CodeIndex) FindDefinitions(symbol string, limit int) []CodeIndexHit {
	sym := strings.TrimSpace(symbol)
	if sym == "" {
		return []CodeIndexHit{}
	}
	if limit <= 0 {
		limit = 20
	}
	hits := ci.SearchIndex(sym, limit*4)
	if len(hits) == 0 {
		return []CodeIndexHit{}
	}
	declPrefixes := []string{
		"func ", "type ", "class ", "def ", "interface ", "struct ",
		"const ", "var ", "let ", "export ", "async function ", "function ",
	}
	var defs, others []CodeIndexHit
	symLower := strings.ToLower(sym)
	for _, h := range hits {
		trimmed := strings.TrimSpace(h.Text)
		lower := strings.ToLower(trimmed)
		if !strings.Contains(lower, symLower) {
			continue
		}
		isDecl := false
		for _, pfx := range declPrefixes {
			if strings.HasPrefix(lower, pfx) || strings.Contains(lower, pfx+symLower) {
				isDecl = true
				break
			}
		}
		if isDecl {
			defs = append(defs, h)
		} else {
			others = append(others, h)
		}
	}
	out := defs
	if len(out) == 0 {
		out = others
	}
	if len(out) > limit {
		out = out[:limit]
	}
	if out == nil {
		out = []CodeIndexHit{}
	}
	return out
}

// FindReferences returns indexed matches containing symbol.
func (ci *CodeIndex) FindReferences(symbol string, limit int) []CodeIndexHit {
	sym := strings.TrimSpace(symbol)
	if sym == "" {
		return []CodeIndexHit{}
	}
	if limit <= 0 {
		limit = 50
	}
	hits := ci.SearchIndex(sym, limit)
	if hits == nil {
		hits = []CodeIndexHit{}
	}
	return hits
}

// GetHoverInfo returns a lightweight hover snippet for a file/line or symbol definition.
func (ci *CodeIndex) GetHoverInfo(workspace, path string, line int, symbol string) map[string]any {
	if path != "" && line > 0 {
		full := path
		if !filepath.IsAbs(full) && workspace != "" {
			full = filepath.Join(workspace, full)
		}
		if raw, err := os.ReadFile(full); err == nil {
			lines := strings.Split(string(raw), "\n")
			if line <= len(lines) {
				start := line - 2
				if start < 0 {
					start = 0
				}
				end := line + 2
				if end > len(lines) {
					end = len(lines)
				}
				snippet := strings.Join(lines[start:end], "\n")
				return map[string]any{
					"found":    true,
					"path":     path,
					"line":     line,
					"contents": snippet,
				}
			}
		}
	}
	if symbol != "" {
		defs := ci.FindDefinitions(symbol, 1)
		if len(defs) > 0 {
			return map[string]any{
				"found":    true,
				"path":     defs[0].Path,
				"line":     defs[0].Line,
				"contents": defs[0].Text,
			}
		}
	}
	return map[string]any{"found": false, "contents": ""}
}

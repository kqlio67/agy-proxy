package main

import (
	"context"
	"encoding/json"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"io/fs"
	"math"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode"
)

type astSymbol struct {
	Name      string `json:"name"`
	Kind      string `json:"kind"` // "function", "method", "type", "class", "interface", "const", "var"
	Signature string `json:"signature,omitempty"`
	Line      int    `json:"line"`
	EndLine   int    `json:"endLine,omitempty"`
	File      string `json:"file,omitempty"`
}

type semanticDoc struct {
	Path    string
	ModTime time.Time
	Size    int64
	Lines   []string
	Symbols []astSymbol
	TF      map[string]float64
	DocLen  int
}

type semanticHit struct {
	Path    string      `json:"path"`
	Score   float64     `json:"score"`
	Line    int         `json:"line"`
	Snippet string      `json:"snippet"`
	Symbols []astSymbol `json:"symbols,omitempty"`
}

type semanticIndex struct {
	workspace string

	mu      sync.RWMutex
	docs    map[string]*semanticDoc
	df      map[string]int
	avgLen  float64
	builtAt time.Time
}

func newSemanticIndex(workspace string) *semanticIndex {
	return &semanticIndex{
		workspace: workspace,
		docs:      map[string]*semanticDoc{},
		df:        map[string]int{},
	}
}

func detectLangFromPath(p string) string {
	switch strings.ToLower(filepath.Ext(p)) {
	case ".go":
		return "go"
	case ".py":
		return "python"
	case ".ts", ".tsx":
		return "typescript"
	case ".js", ".jsx", ".mjs", ".cjs":
		return "javascript"
	case ".rs":
		return "rust"
	case ".c", ".h":
		return "c"
	case ".cpp", ".cc", ".cxx", ".hpp":
		return "cpp"
	case ".java":
		return "java"
	case ".rb":
		return "ruby"
	case ".sh", ".bash", ".zsh":
		return "shell"
	case ".json":
		return "json"
	case ".md":
		return "markdown"
	case ".html", ".htm":
		return "html"
	case ".css":
		return "css"
	default:
		return "text"
	}
}

func isIndexableExt(path string) bool {
	switch strings.ToLower(filepath.Ext(path)) {
	case ".go", ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".rs", ".c", ".h", ".cpp", ".hpp", ".java", ".rb", ".sh", ".md", ".yaml", ".yml", ".toml", ".sql":
		return true
	default:
		return false
	}
}

func shouldSkipDir(name string) bool {
	switch name {
	case ".git", "node_modules", "dist", "build", "target", ".venv", "venv", "__pycache__", ".next", ".agy_generated", "vendor":
		return true
	default:
		return false
	}
}

// tokenize splits identifiers (including camelCase and snake_case) into lowercase terms.
func tokenizeCode(s string) []string {
	var out []string
	var buf strings.Builder
	flush := func() {
		if buf.Len() >= 2 {
			out = append(out, strings.ToLower(buf.String()))
		}
		buf.Reset()
	}
	runes := []rune(s)
	for i, r := range runes {
		if !unicode.IsLetter(r) && !unicode.IsDigit(r) {
			flush()
			continue
		}
		if i > 0 && unicode.IsUpper(r) && unicode.IsLower(runes[i-1]) {
			flush()
		}
		buf.WriteRune(r)
	}
	flush()
	return out
}

func extractFileOutline(path string, src []byte) []astSymbol {
	ext := strings.ToLower(filepath.Ext(path))
	if ext == ".go" {
		if syms := extractGoOutline(path, src); len(syms) > 0 {
			return syms
		}
	}
	return extractStructuralOutline(ext, path, string(src))
}

func extractGoOutline(path string, src []byte) []astSymbol {
	fset := token.NewFileSet()
	f, err := parser.ParseFile(fset, path, src, 0)
	if err != nil {
		return nil
	}
	var out []astSymbol
	for _, decl := range f.Decls {
		switch d := decl.(type) {
		case *ast.FuncDecl:
			kind := "function"
			name := d.Name.Name
			if d.Recv != nil && len(d.Recv.List) > 0 {
				kind = "method"
			}
			pos := fset.Position(d.Pos()).Line
			end := fset.Position(d.End()).Line
			out = append(out, astSymbol{Name: name, Kind: kind, Line: pos, EndLine: end, File: path})
		case *ast.GenDecl:
			for _, spec := range d.Specs {
				switch sp := spec.(type) {
				case *ast.TypeSpec:
					kind := "type"
					switch sp.Type.(type) {
					case *ast.InterfaceType:
						kind = "interface"
					case *ast.StructType:
						kind = "struct"
					}
					pos := fset.Position(sp.Pos()).Line
					end := fset.Position(sp.End()).Line
					out = append(out, astSymbol{Name: sp.Name.Name, Kind: kind, Line: pos, EndLine: end, File: path})
				case *ast.ValueSpec:
					kind := "var"
					if d.Tok == token.CONST {
						kind = "const"
					}
					for _, id := range sp.Names {
						if id.Name == "_" {
							continue
						}
						pos := fset.Position(id.Pos()).Line
						out = append(out, astSymbol{Name: id.Name, Kind: kind, Line: pos, File: path})
					}
				}
			}
		}
	}
	return out
}

var (
	rePyDef    = regexp.MustCompile(`^\s*(async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(`)
	rePyClass  = regexp.MustCompile(`^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)`)
	reJSFunc   = regexp.MustCompile(`^\s*(export\s+)?(default\s+)?(async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\(`)
	reJSClass  = regexp.MustCompile(`^\s*(export\s+)?(abstract\s+)?class\s+([A-Za-z_$][A-Za-z0-9_$]*)`)
	reJSIface  = regexp.MustCompile(`^\s*(export\s+)?(interface|type)\s+([A-Za-z_$][A-Za-z0-9_$]*)`)
	reJSConst  = regexp.MustCompile(`^\s*(export\s+)?const\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(async\s+)?(\(|function)`)
	reRustFn   = regexp.MustCompile(`^\s*(pub(\([^)]+\))?\s+)?(async\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)`)
	reRustType = regexp.MustCompile(`^\s*(pub(\([^)]+\))?\s+)?(struct|enum|trait|impl)\s+([A-Za-z_][A-Za-z0-9_]*)`)
	reJavaType = regexp.MustCompile(`^\s*(public|private|protected)?\s*(abstract|final|static)?\s*(class|interface|enum|record)\s+([A-Za-z_][A-Za-z0-9_]*)`)
	reCFn      = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_\s\*]*\s+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*\)\s*\{?\s*$`)
	reRbDef    = regexp.MustCompile(`^\s*(def|class|module)\s+([A-Za-z_][A-Za-z0-9_?!:]*)`)
	reShFunc   = regexp.MustCompile(`^\s*(function\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*\)\s*\{`)
)

func extractStructuralOutline(ext, path, content string) []astSymbol {
	lines := strings.Split(content, "\n")
	var out []astSymbol
	for i, line := range lines {
		ln := i + 1
		switch ext {
		case ".py":
			if m := rePyDef.FindStringSubmatch(line); m != nil {
				out = append(out, astSymbol{Name: m[2], Kind: "function", Line: ln, File: path, Signature: strings.TrimSpace(line)})
			} else if m := rePyClass.FindStringSubmatch(line); m != nil {
				out = append(out, astSymbol{Name: m[1], Kind: "class", Line: ln, File: path, Signature: strings.TrimSpace(line)})
			}
		case ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs":
			if m := reJSFunc.FindStringSubmatch(line); m != nil {
				out = append(out, astSymbol{Name: m[4], Kind: "function", Line: ln, File: path, Signature: strings.TrimSpace(line)})
			} else if m := reJSClass.FindStringSubmatch(line); m != nil {
				out = append(out, astSymbol{Name: m[3], Kind: "class", Line: ln, File: path, Signature: strings.TrimSpace(line)})
			} else if m := reJSIface.FindStringSubmatch(line); m != nil {
				out = append(out, astSymbol{Name: m[3], Kind: m[2], Line: ln, File: path, Signature: strings.TrimSpace(line)})
			} else if m := reJSConst.FindStringSubmatch(line); m != nil {
				out = append(out, astSymbol{Name: m[2], Kind: "function", Line: ln, File: path, Signature: strings.TrimSpace(line)})
			}
		case ".rs":
			if m := reRustFn.FindStringSubmatch(line); m != nil {
				out = append(out, astSymbol{Name: m[4], Kind: "function", Line: ln, File: path, Signature: strings.TrimSpace(line)})
			} else if m := reRustType.FindStringSubmatch(line); m != nil {
				out = append(out, astSymbol{Name: m[4], Kind: m[3], Line: ln, File: path, Signature: strings.TrimSpace(line)})
			}
		case ".java":
			if m := reJavaType.FindStringSubmatch(line); m != nil {
				out = append(out, astSymbol{Name: m[4], Kind: m[3], Line: ln, File: path, Signature: strings.TrimSpace(line)})
			}
		case ".c", ".h", ".cpp", ".cc", ".hpp":
			if strings.HasPrefix(strings.TrimSpace(line), "if ") || strings.HasPrefix(strings.TrimSpace(line), "for ") || strings.HasPrefix(strings.TrimSpace(line), "while ") || strings.HasPrefix(strings.TrimSpace(line), "switch ") {
				continue
			}
			if m := reCFn.FindStringSubmatch(line); m != nil {
				out = append(out, astSymbol{Name: m[1], Kind: "function", Line: ln, File: path, Signature: strings.TrimSpace(line)})
			}
		case ".rb":
			if m := reRbDef.FindStringSubmatch(line); m != nil {
				kind := "function"
				if m[1] != "def" {
					kind = m[1]
				}
				out = append(out, astSymbol{Name: m[2], Kind: kind, Line: ln, File: path, Signature: strings.TrimSpace(line)})
			}
		case ".sh", ".bash", ".zsh":
			if m := reShFunc.FindStringSubmatch(line); m != nil {
				out = append(out, astSymbol{Name: m[2], Kind: "function", Line: ln, File: path, Signature: strings.TrimSpace(line)})
			}
		}
	}
	return out
}

func (si *semanticIndex) ensureFresh() {
	si.mu.RLock()
	recent := time.Since(si.builtAt) < 20*time.Second && len(si.docs) > 0
	ws := si.workspace
	si.mu.RUnlock()
	if recent || strings.TrimSpace(ws) == "" {
		return
	}
	si.refresh(ws)
}

func (si *semanticIndex) refresh(ws string) {
	if strings.TrimSpace(ws) == "" {
		return
	}
	seen := map[string]bool{}
	si.mu.Lock()
	defer si.mu.Unlock()
	maxFiles := 2500
	count := 0

	_ = filepath.WalkDir(ws, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return nil
		}
		if d.IsDir() {
			if shouldSkipDir(d.Name()) {
				return filepath.SkipDir
			}
			return nil
		}
		if count >= maxFiles || !isIndexableExt(path) {
			return nil
		}
		info, err := d.Info()
		if err != nil || info.Size() > 512*1024 {
			return nil
		}
		rel, err := filepath.Rel(ws, path)
		if err != nil {
			rel = path
		}
		seen[rel] = true
		count++
		if existing, ok := si.docs[rel]; ok && existing.ModTime.Equal(info.ModTime()) && existing.Size == info.Size() {
			return nil
		}
		b, err := os.ReadFile(path)
		if err != nil {
			return nil
		}
		content := string(b)
		syms := extractFileOutline(rel, b)
		toks := tokenizeCode(rel + " " + content)
		tf := map[string]float64{}
		for _, tok := range toks {
			tf[tok]++
		}
		// Boost symbol names in TF vector.
		for _, sym := range syms {
			for _, tok := range tokenizeCode(sym.Name) {
				tf[tok] += 3.0
			}
		}
		si.docs[rel] = &semanticDoc{
			Path:    rel,
			ModTime: info.ModTime(),
			Size:    info.Size(),
			Lines:   strings.Split(content, "\n"),
			Symbols: syms,
			TF:      tf,
			DocLen:  len(toks),
		}
		return nil
	})

	for rel := range si.docs {
		if !seen[rel] {
			delete(si.docs, rel)
		}
	}
	df := map[string]int{}
	totalLen := 0
	for _, doc := range si.docs {
		totalLen += doc.DocLen
		for tok := range doc.TF {
			df[tok]++
		}
	}
	si.df = df
	if len(si.docs) > 0 {
		si.avgLen = float64(totalLen) / float64(len(si.docs))
	}
	si.builtAt = time.Now()
}

func (si *semanticIndex) search(query string, limit int) []semanticHit {
	if limit <= 0 {
		limit = 10
	}
	if limit > 50 {
		limit = 50
	}
	qTokens := tokenizeCode(query)
	if len(qTokens) == 0 {
		return nil
	}
	si.ensureFresh()

	si.mu.RLock()
	defer si.mu.RUnlock()
	nDocs := float64(len(si.docs))
	if nDocs == 0 {
		return nil
	}
	avgLen := si.avgLen
	if avgLen <= 0 {
		avgLen = 1
	}
	const k1 = 1.2
	const b = 0.75

	var hits []semanticHit
	for _, doc := range si.docs {
		score := 0.0
		for _, qt := range qTokens {
			tf := doc.TF[qt]
			if tf <= 0 {
				continue
			}
			df := float64(si.df[qt])
			idf := math.Log(1.0 + (nDocs-df+0.5)/(df+0.5))
			bm25 := idf * ((tf * (k1 + 1.0)) / (tf + k1*(1.0-b+b*(float64(doc.DocLen)/avgLen))))
			score += bm25
		}
		if score <= 0 {
			continue
		}
		bestLine := 1
		bestSnippet := ""
		if len(doc.Lines) > 0 {
			bestMatch := -1
			for i, ln := range doc.Lines {
				low := strings.ToLower(ln)
				m := 0
				for _, qt := range qTokens {
					if strings.Contains(low, qt) {
						m++
					}
				}
				if m > bestMatch {
					bestMatch = m
					bestLine = i + 1
					bestSnippet = strings.TrimSpace(ln)
				}
			}
			if len(bestSnippet) > 180 {
				bestSnippet = bestSnippet[:180] + "..."
			}
		}
		hits = append(hits, semanticHit{
			Path:    doc.Path,
			Score:   math.Round(score*1000) / 1000,
			Line:    bestLine,
			Snippet: bestSnippet,
			Symbols: doc.Symbols,
		})
	}
	sort.Slice(hits, func(i, j int) bool { return hits[i].Score > hits[j].Score })
	if len(hits) > limit {
		hits = hits[:limit]
	}
	return hits
}

func (si *semanticIndex) fileOutline(workspace, filePath string) ([]astSymbol, error) {
	resolved := resolveSafePath(workspace, filePath)
	b, err := os.ReadFile(resolved)
	if err != nil {
		return nil, err
	}
	return extractFileOutline(filePath, b), nil
}

func (si *semanticIndex) toolSchemas() []map[string]any {
	return []map[string]any{
		{
			"type": "function",
			"function": map[string]any{
				"name":        "semantic_code_search",
				"description": "Search the workspace using hybrid BM25/TF-IDF ranking boosted by AST symbol names.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"query": map[string]any{"type": "string"},
						"limit": map[string]any{"type": "integer"},
					},
					"required": []string{"query"},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "file_outline",
				"description": "Extract functions, methods, classes, structs, and interfaces from a source file.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"path": map[string]any{"type": "string"},
					},
					"required": []string{"path"},
				},
			},
		},
	}
}

func (si *semanticIndex) execTool(workspace, name, argsJSON string) (string, bool) {
	args := map[string]any{}
	_ = json.Unmarshal([]byte(argsJSON), &args)
	switch name {
	case "semantic_code_search":
		q := compatFirstStr(args, "query")
		hits := si.search(q, toInt(args["limit"]))
		b, _ := json.Marshal(map[string]any{"query": q, "results": hits})
		return string(b), true
	case "file_outline":
		p := compatFirstStr(args, "path")
		syms, err := si.fileOutline(workspace, p)
		if err != nil {
			return "Error: " + err.Error(), true
		}
		b, _ := json.Marshal(map[string]any{"path": p, "symbols": syms})
		return string(b), true
	default:
		return "", false
	}
}

func (si *semanticIndex) handleSearchHTTP(w http.ResponseWriter, r *http.Request) {
	var body struct {
		Query string `json:"query"`
		Limit int    `json:"limit"`
	}
	_ = json.NewDecoder(r.Body).Decode(&body)
	if body.Query == "" {
		body.Query = r.URL.Query().Get("q")
	}
	hits := si.search(body.Query, body.Limit)
	writeJSON(w, http.StatusOK, map[string]any{"query": body.Query, "results": hits, "count": len(hits)})
}

func (si *semanticIndex) handleOutlineHTTP(w http.ResponseWriter, r *http.Request) {
	p := r.URL.Query().Get("path")
	if p == "" {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "path query param is required"})
		return
	}
	syms, err := si.fileOutline(si.workspace, p)
	if err != nil {
		writeJSON(w, http.StatusNotFound, map[string]any{"ok": false, "error": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "path": p, "symbols": syms})
}

func (si *semanticIndex) handleRPC(_ context.Context, method string, body map[string]any) (int, map[string]any, bool) {
	switch method {
	case "CodebaseSearch", "SemanticCodebaseSearch", "MQuery":
		q := compatFirstStr(body, "query", "searchQuery", "text")
		hits := si.search(q, toInt(body["limit"]))
		return 200, map[string]any{"results": hits, "hits": hits, "query": q}, true
	case "GetDocumentOutline":
		p := compatFirstStr(body, "path", "filePath", "uri")
		p = strings.TrimPrefix(p, "file://")
		syms, err := si.fileOutline(si.workspace, p)
		if err != nil {
			return 200, map[string]any{"symbols": []any{}, "error": err.Error()}, true
		}
		return 200, map[string]any{"path": p, "symbols": syms, "outline": syms}, true
	case "GetCodeItemDetails":
		p := compatFirstStr(body, "path", "filePath", "uri")
		p = strings.TrimPrefix(p, "file://")
		syms, _ := si.fileOutline(si.workspace, p)
		itemName := compatFirstStr(body, "name", "symbol")
		for _, sym := range syms {
			if sym.Name == itemName {
				return 200, map[string]any{"symbol": sym, "found": true}, true
			}
		}
		return 200, map[string]any{"symbols": syms, "found": false}, true
	default:
		return 0, nil, false
	}
}

func fmtErrJSON(err error) string {
	b, _ := json.Marshal(map[string]any{"ok": false, "error": fmt.Sprint(err)})
	return string(b)
}

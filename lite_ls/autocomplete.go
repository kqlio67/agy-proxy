package main

import (
	"container/list"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

type completionCacheEntry struct {
	key        string
	suggestion string
	createdAt  time.Time
}

type autocompleteManager struct {
	state    *serverState
	maxCache int

	mu       sync.Mutex
	cacheMap map[string]*list.Element
	lru      *list.List

	totalRequests atomic.Int64
	cacheHits     atomic.Int64
	accepted      atomic.Int64
}

func newAutocompleteManager(s *serverState) *autocompleteManager {
	return &autocompleteManager{
		state:    s,
		maxCache: 128,
		cacheMap: map[string]*list.Element{},
		lru:      list.New(),
	}
}

func fimCacheKey(model, lang, prefix, suffix string) string {
	h := sha256.New()
	_, _ = h.Write([]byte(model))
	_, _ = h.Write([]byte{0})
	_, _ = h.Write([]byte(lang))
	_, _ = h.Write([]byte{0})
	if len(prefix) > 1024 {
		prefix = prefix[len(prefix)-1024:]
	}
	if len(suffix) > 512 {
		suffix = suffix[:512]
	}
	_, _ = h.Write([]byte(prefix))
	_, _ = h.Write([]byte{0})
	_, _ = h.Write([]byte(suffix))
	return hex.EncodeToString(h.Sum(nil))
}

func (am *autocompleteManager) getCache(key string) (string, bool) {
	am.mu.Lock()
	defer am.mu.Unlock()
	el, ok := am.cacheMap[key]
	if !ok {
		return "", false
	}
	entry := el.Value.(*completionCacheEntry)
	if time.Since(entry.createdAt) > 5*time.Minute {
		am.lru.Remove(el)
		delete(am.cacheMap, key)
		return "", false
	}
	am.lru.MoveToFront(el)
	return entry.suggestion, true
}

func (am *autocompleteManager) putCache(key, suggestion string) {
	if suggestion == "" {
		return
	}
	am.mu.Lock()
	defer am.mu.Unlock()
	if el, ok := am.cacheMap[key]; ok {
		el.Value.(*completionCacheEntry).suggestion = suggestion
		el.Value.(*completionCacheEntry).createdAt = time.Now()
		am.lru.MoveToFront(el)
		return
	}
	el := am.lru.PushFront(&completionCacheEntry{key: key, suggestion: suggestion, createdAt: time.Now()})
	am.cacheMap[key] = el
	for am.lru.Len() > am.maxCache {
		back := am.lru.Back()
		if back == nil {
			break
		}
		am.lru.Remove(back)
		delete(am.cacheMap, back.Value.(*completionCacheEntry).key)
	}
}

func (am *autocompleteManager) complete(ctx context.Context, model, language, prefix, suffix string, super bool) (string, bool, error) {
	am.totalRequests.Add(1)
	if strings.TrimSpace(model) == "" {
		model = "gemini-2.5-flash-lite"
	}
	resolved := am.state.resolveProxyModel(model)
	keyPrefix := "fim:"
	if super {
		keyPrefix = "sup:"
	}
	key := keyPrefix + fimCacheKey(resolved, language, prefix, suffix)
	if cached, ok := am.getCache(key); ok {
		am.cacheHits.Add(1)
		return cached, true, nil
	}

	if len(prefix) > 4000 {
		prefix = prefix[len(prefix)-4000:]
	}
	if len(suffix) > 2000 {
		suffix = suffix[:2000]
	}

	sysPrompt := "You are an inline code autocomplete engine (FIM). Output ONLY the exact code to insert at <CURSOR> without markdown fences, explanations, or repeating surrounding text."
	if super {
		sysPrompt = "You are a Supercomplete multi-line code predictor. Predict the most likely next lines or edit at <CURSOR>. Output ONLY raw code without markdown fences or explanations."
	}
	userPrompt := fmt.Sprintf("Language: %s\n%s<CURSOR>%s", language, prefix, suffix)
	msgs := []map[string]any{
		{"role": "system", "content": sysPrompt},
		{"role": "user", "content": userPrompt},
	}

	cctx, cancel := context.WithTimeout(ctx, 12*time.Second)
	defer cancel()
	txt, _, err := am.state.proxy.StreamChat(cctx, resolved, msgs, nil)
	if err != nil {
		return "", false, err
	}
	suggestion := stripCodeFences(txt)
	am.putCache(key, suggestion)
	return suggestion, false, nil
}

func stripCodeFences(s string) string {
	s = strings.TrimPrefix(s, "\r\n")
	s = strings.TrimPrefix(s, "\n")
	if strings.HasPrefix(s, "```") {
		if idx := strings.IndexByte(s, '\n'); idx >= 0 {
			s = s[idx+1:]
		}
		if end := strings.LastIndex(s, "```"); end >= 0 {
			s = s[:end]
		}
	}
	return strings.TrimRight(s, "\r\n ")
}

func (am *autocompleteManager) tabState() map[string]any {
	am.mu.Lock()
	cacheSize := am.lru.Len()
	am.mu.Unlock()
	return map[string]any{
		"enabled":       true,
		"supercomplete": true,
		"cacheSize":     cacheSize,
		"totalRequests": am.totalRequests.Load(),
		"cacheHits":     am.cacheHits.Load(),
		"accepted":      am.accepted.Load(),
	}
}

func (am *autocompleteManager) handleHTTP(w http.ResponseWriter, r *http.Request, super bool) {
	if r.Method != http.MethodPost {
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	var body struct {
		Model    string `json:"model"`
		Language string `json:"language"`
		Prefix   string `json:"prefix"`
		Suffix   string `json:"suffix"`
		FilePath string `json:"filePath"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
		return
	}
	if body.Language == "" && body.FilePath != "" {
		body.Language = detectLangFromPath(body.FilePath)
	}
	sug, cached, err := am.complete(r.Context(), body.Model, body.Language, body.Prefix, body.Suffix, super)
	if err != nil {
		writeJSON(w, http.StatusBadGateway, map[string]any{"ok": false, "error": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":         true,
		"completion": sug,
		"cached":     cached,
		"mode":       map[bool]string{true: "supercomplete", false: "fim"}[super],
	})
}

func (am *autocompleteManager) handleRPC(ctx context.Context, method string, body map[string]any) (int, map[string]any, bool) {
	switch method {
	case "GetCompletions", "GetInlineCompletions", "Supercomplete":
		super := method == "Supercomplete"
		prefix := compatFirstStr(body, "prefix", "textBeforeCursor", "before")
		suffix := compatFirstStr(body, "suffix", "textAfterCursor", "after")
		lang := compatFirstStr(body, "language", "languageId")
		model := compatFirstStr(body, "model")
		if lang == "" {
			lang = detectLangFromPath(compatFirstStr(body, "filePath", "uri", "path"))
		}
		sug, cached, err := am.complete(ctx, model, lang, prefix, suffix, super)
		if err != nil {
			return 200, map[string]any{"completions": []any{}, "completion": "", "error": err.Error()}, true
		}
		var items []any
		if sug != "" {
			items = append(items, map[string]any{
				"text":       sug,
				"insertText": sug,
				"cached":     cached,
			})
		}
		return 200, map[string]any{
			"completions": items,
			"completion":  sug,
			"cached":      cached,
		}, true
	case "AcceptCompletion":
		am.accepted.Add(1)
		return 200, map[string]any{"ok": true, "accepted": am.accepted.Load()}, true
	case "GetTabAutocompleteState":
		return 200, am.tabState(), true
	default:
		return 0, nil, false
	}
}

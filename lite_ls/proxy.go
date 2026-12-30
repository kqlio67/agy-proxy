package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

type ProxyClient struct {
	BaseURL      string
	APIKey       string
	http         *http.Client
	streamHTTP   *http.Client
	direct       *DirectClient

	mu            sync.Mutex
	autoDiscover  bool
	lastMode      string
	qCache        map[string]any
	qCacheAt      time.Time
	qRefreshing   bool
	mCache        []map[string]any
	mCacheAt      time.Time
	mRefreshing   bool
	modCache      []map[string]any
	modCacheAt    time.Time
	modRefreshing bool
	enumMap       map[string]string
}

func newProxyClient(baseURL, apiKey string) *ProxyClient {
	return &ProxyClient{
		BaseURL:  strings.TrimRight(baseURL, "/"),
		APIKey:     strings.TrimSpace(apiKey),
		http:       &http.Client{Timeout: 120 * time.Second},
		streamHTTP: newStreamingHTTPClient(),
		direct:     newDirectClient(),
		lastMode: "proxy",
		enumMap:  map[string]string{},
	}
}

// GetModelEnumMap returns a shallow copy of the proxy's latest model_enum_map
// (mapping numeric enum strings and MODEL_PLACEHOLDER_M* to canonical model IDs).
func (p *ProxyClient) GetModelEnumMap() map[string]string {
	p.mu.Lock()
	defer p.mu.Unlock()
	out := make(map[string]string, len(p.enumMap))
	for k, v := range p.enumMap {
		out[k] = v
	}
	return out
}

// Mode returns the last active upstream mode ("proxy" or "direct").
func (p *ProxyClient) Mode() string {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.lastMode == "" {
		return "proxy"
	}
	return p.lastMode
}

func (p *ProxyClient) setMode(mode string) {
	p.mu.Lock()
	p.lastMode = mode
	p.mu.Unlock()
}

// InvalidateModelCache clears the cached model list so the next fetch pulls fresh data.
func (p *ProxyClient) InvalidateModelCache() {
	p.mu.Lock()
	p.modCache = nil
	p.modCacheAt = time.Time{}
	p.mu.Unlock()
}

func (p *ProxyClient) addHeaders(req *http.Request) {
	req.Header.Set("Content-Type", "application/json")
	if p.APIKey != "" {
		req.Header.Set("Authorization", "Bearer "+p.APIKey)
	}
}

func (p *ProxyClient) ListModels(ctx context.Context) ([]map[string]any, error) {
	return p.ListModelsForce(ctx, false)
}

func (p *ProxyClient) ListModelsForce(ctx context.Context, force bool) ([]map[string]any, error) {
	p.mu.Lock()
	if !force && p.modCache != nil {
		cp := append([]map[string]any(nil), p.modCache...)
		stale := time.Since(p.modCacheAt) >= 10*time.Second
		if stale && !p.modRefreshing {
			p.modRefreshing = true
			go func() {
				bgCtx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
				defer cancel()
				defer func() {
					p.mu.Lock()
					p.modRefreshing = false
					p.mu.Unlock()
				}()
				_, _ = p.fetchModels(bgCtx)
			}()
		}
		p.mu.Unlock()
		return cp, nil
	}
	p.mu.Unlock()
	return p.fetchModels(ctx)
}

func (p *ProxyClient) GetBaseURL() string {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.BaseURL
}

func (p *ProxyClient) SetBaseURL(url string) {
	p.mu.Lock()
	p.BaseURL = strings.TrimRight(strings.TrimSpace(url), "/")
	p.mu.Unlock()
}

func (p *ProxyClient) SetAutoDiscover(enabled bool) {
	p.mu.Lock()
	p.autoDiscover = enabled
	p.mu.Unlock()
}

func readJSONStringField(path, key string) string {
	if strings.TrimSpace(path) == "" {
		return ""
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	var m map[string]any
	if err := json.Unmarshal(b, &m); err != nil {
		return ""
	}
	v, _ := m[key].(string)
	return strings.TrimRight(strings.TrimSpace(v), "/")
}

func discoverRuntimeProxyURL() string {
	home := strings.TrimSpace(os.Getenv("HOME"))
	if home == "" {
		return ""
	}
	return readJSONStringField(filepath.Join(home, ".config", "agy-proxy", "runtime.json"), "url")
}

func discoverSidecarProxyURL() string {
	exe, err := os.Executable()
	if err != nil || exe == "" {
		return ""
	}
	if resolved, err := filepath.EvalSymlinks(exe); err == nil && resolved != "" {
		exe = resolved
	}
	marker := filepath.Join(filepath.Dir(exe), "."+filepath.Base(exe)+".lite-ls.json")
	return readJSONStringField(marker, "proxy_url")
}

var commonLocalProxyURLs = []string{
	"http://127.0.0.1:8000",
	"http://127.0.0.1:8082",
	"http://127.0.0.1:8083",
	"http://127.0.0.1:8080",
	"http://127.0.0.1:8001",
	"http://127.0.0.1:8002",
}

func (p *ProxyClient) probeProxyModels(ctx context.Context, baseURL string, allowV1Fallback bool) ([]map[string]any, map[string]string) {
	baseURL = strings.TrimRight(strings.TrimSpace(baseURL), "/")
	if baseURL == "" {
		return nil, nil
	}
	var out []map[string]any
	var parsedEnums map[string]string
	gotAPI404 := false

	// Prefer /api/models (real active models from enabled accounts & providers, no OpenAI alias bloat).
	if reqAPI, err := http.NewRequestWithContext(ctx, http.MethodGet, baseURL+"/api/models", nil); err == nil {
		p.addHeaders(reqAPI)
		if respAPI, err := p.http.Do(reqAPI); err == nil {
			if respAPI.StatusCode == 404 {
				gotAPI404 = true
			} else if respAPI.StatusCode == 200 {
				var payload struct {
					Models       map[string]map[string]any `json:"models"`
					ModelEnumMap map[string]int            `json:"model_enum_map"`
				}
				if json.NewDecoder(respAPI.Body).Decode(&payload) == nil {
					if len(payload.ModelEnumMap) > 0 {
						bestByEnum := map[int]string{}
						scoreKey := func(k string) int {
							if strings.Contains(k, " ") {
								return 0
							}
							if strings.Contains(k, "/") {
								return 3
							}
							if strings.Contains(k, "-") {
								return 2
							}
							return 1
						}
						for k, enumVal := range payload.ModelEnumMap {
							k = strings.TrimSpace(k)
							if k == "" || enumVal <= 0 {
								continue
							}
							cur, exists := bestByEnum[enumVal]
							if !exists || scoreKey(k) > scoreKey(cur) {
								bestByEnum[enumVal] = k
							}
						}
						parsedEnums = make(map[string]string, len(bestByEnum)*2)
						for enumVal, canonicalID := range bestByEnum {
							parsedEnums[strconv.Itoa(enumVal)] = canonicalID
							if enumVal >= 1000 {
								parsedEnums[fmt.Sprintf("MODEL_PLACEHOLDER_M%d", enumVal-1000)] = canonicalID
							}
						}
					}
					if len(payload.Models) > 0 {
						for id, info := range payload.Models {
							if strings.TrimSpace(id) == "" {
								continue
							}
							if dis, ok := info["disabled"].(bool); ok && dis {
								continue
							}
							if avail, ok := info["available_accounts"].(float64); ok && avail <= 0 {
								if total, ok2 := info["total_accounts"].(float64); ok2 && total > 0 {
									// Keep model visible even if currently rate-limited, quota reflects 0.
								}
							}
							name, _ := info["displayName"].(string)
							if name == "" {
								name = id
							}
							entry := map[string]any{
								"id":          id,
								"displayName": name,
								"fromProxy":   true,
							}
							for _, k := range []string{"source", "auth_method", "provider_id", "supports_thinking", "thinking_effort", "base_model_id", "tagTitle"} {
								if v, exists := info[k]; exists && v != nil {
									entry[k] = v
								}
							}
							if q, ok := info["pool_remaining_fraction"].(float64); ok {
								entry["remainingQuota"] = q
							} else if qi, ok := info["quotaInfo"].(map[string]any); ok {
								if q, ok := qi["remainingFraction"].(float64); ok {
									entry["remainingQuota"] = q
								}
							}
							out = append(out, entry)
						}
					}
				}
			}
			respAPI.Body.Close()
		}
	}

	// Fallback to /v1/models only if allowed (non-autodiscover or /api/models returned 404).
	if len(out) == 0 && (allowV1Fallback || gotAPI404) {
		if req, err := http.NewRequestWithContext(ctx, http.MethodGet, baseURL+"/v1/models", nil); err == nil {
			p.addHeaders(req)
			if resp, err := p.http.Do(req); err == nil {
				if resp.StatusCode == 200 {
					var payload struct {
						Data []map[string]any `json:"data"`
					}
					if json.NewDecoder(resp.Body).Decode(&payload) == nil {
						for _, m := range payload.Data {
							id, _ := m["id"].(string)
							if strings.TrimSpace(id) == "" {
								continue
							}
							name, _ := m["displayName"].(string)
							if name == "" {
								name, _ = m["name"].(string)
							}
							if name == "" {
								name = id
							}
							entry := map[string]any{
								"id":          id,
								"displayName": name,
							}
							if q, ok := m["remainingQuota"].(float64); ok {
								entry["remainingQuota"] = q
							}
							out = append(out, entry)
						}
					}
				}
				resp.Body.Close()
			}
		}
	}
	return out, parsedEnums
}

func (p *ProxyClient) fetchModels(ctx context.Context) ([]map[string]any, error) {
	var out []map[string]any
	p.mu.Lock()
	autoDisc := p.autoDiscover
	curBase := strings.TrimRight(strings.TrimSpace(p.BaseURL), "/")
	p.mu.Unlock()

	if autoDisc {
		tried := map[string]bool{}
		var primary []string
		for _, cand := range []string{discoverRuntimeProxyURL(), discoverSidecarProxyURL(), curBase} {
			cand = strings.TrimRight(strings.TrimSpace(cand), "/")
			if cand != "" && !tried[cand] {
				tried[cand] = true
				primary = append(primary, cand)
			}
		}
		for _, cand := range primary {
			cctx, cancel := context.WithTimeout(ctx, 2*time.Second)
			models, enums := p.probeProxyModels(cctx, cand, false)
			cancel()
			if len(models) > 0 {
				p.mu.Lock()
				p.BaseURL = cand
				if len(enums) > 0 {
					p.enumMap = enums
				}
				p.mu.Unlock()
				out = models
				break
			}
		}
		if len(out) == 0 {
			for _, cand := range commonLocalProxyURLs {
				if tried[cand] {
					continue
				}
				tried[cand] = true
				cctx, cancel := context.WithTimeout(ctx, 400*time.Millisecond)
				models, enums := p.probeProxyModels(cctx, cand, false)
				cancel()
				if len(models) > 0 {
					p.mu.Lock()
					p.BaseURL = cand
					if len(enums) > 0 {
						p.enumMap = enums
					}
					p.mu.Unlock()
					out = models
					break
				}
			}
		}
	} else if curBase != "" {
		cctx, cancel := context.WithTimeout(ctx, 4*time.Second)
		models, enums := p.probeProxyModels(cctx, curBase, true)
		cancel()
		if len(enums) > 0 {
			p.mu.Lock()
			p.enumMap = enums
			p.mu.Unlock()
		}
		out = models
	}

	if len(out) > 0 {
		p.setMode("proxy")
	} else if p.direct != nil {
		// Proxy is offline or returned no models: fall back to direct Google Cloud Code API.
		if directModels, err := p.direct.ListModels(ctx); err == nil && len(directModels) > 0 {
			p.setMode("direct")
			out = directModels
		} else if err != nil {
			return nil, fmt.Errorf("agy-proxy unreachable and direct mode failed: %w", err)
		}
	}
	if len(out) == 0 {
		return nil, fmt.Errorf("no models available from agy-proxy or direct mode")
	}
	p.mu.Lock()
	p.modCache = out
	p.modCacheAt = time.Now()
	p.mu.Unlock()
	return out, nil
}

func (p *ProxyClient) GetPooledQuota(ctx context.Context, force bool) map[string]any {
	p.mu.Lock()
	if !force && p.qCache != nil {
		cp := p.qCache
		stale := time.Since(p.qCacheAt) >= 30*time.Second
		if stale && !p.qRefreshing {
			p.qRefreshing = true
			go func() {
				bgCtx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
				defer cancel()
				defer func() {
					p.mu.Lock()
					p.qRefreshing = false
					p.mu.Unlock()
				}()
				_ = p.fetchPooledQuota(bgCtx, false)
			}()
		}
		p.mu.Unlock()
		return cp
	}
	p.mu.Unlock()
	return p.fetchPooledQuota(ctx, force)
}

func (p *ProxyClient) fallbackDirectQuota(ctx context.Context, force bool) map[string]any {
	if p.direct != nil {
		p.setMode("direct")
		res := p.direct.FetchQuotaSummary(ctx, force)
		p.mu.Lock()
		p.qCache = res
		p.qCacheAt = time.Now()
		p.mu.Unlock()
		return res
	}
	return map[string]any{"available": false, "groups": []any{}}
}

func (p *ProxyClient) fetchPooledQuota(ctx context.Context, force bool) map[string]any {
	p.mu.Lock()
	baseURL := strings.TrimRight(strings.TrimSpace(p.BaseURL), "/")
	mode := p.lastMode
	autoDisc := p.autoDiscover
	p.mu.Unlock()

	if autoDisc && mode == "direct" {
		if rtURL := discoverRuntimeProxyURL(); rtURL != "" {
			pctx, cancel := context.WithTimeout(ctx, 400*time.Millisecond)
			models, enums := p.probeProxyModels(pctx, rtURL, false)
			cancel()
			if len(models) > 0 {
				p.mu.Lock()
				p.BaseURL = rtURL
				p.lastMode = "proxy"
				if len(enums) > 0 {
					p.enumMap = enums
				}
				p.mu.Unlock()
				baseURL = rtURL
			} else {
				baseURL = ""
			}
		} else {
			baseURL = ""
		}
	}

	if strings.TrimSpace(baseURL) == "" {
		return p.fallbackDirectQuota(ctx, force)
	}
	cctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(cctx, http.MethodGet, baseURL+"/api/accounts", nil)
	if err != nil {
		return p.fallbackDirectQuota(ctx, force)
	}
	p.addHeaders(req)
	resp, err := p.http.Do(req)
	if err != nil || resp.StatusCode != 200 {
		if resp != nil {
			resp.Body.Close()
		}
		return p.fallbackDirectQuota(ctx, force)
	}
	defer resp.Body.Close()
	var body struct {
		Accounts []map[string]any `json:"accounts"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&body); err != nil || len(body.Accounts) == 0 {
		return p.fallbackDirectQuota(ctx, force)
	}
	p.setMode("proxy")

	var pool []map[string]any
	for _, a := range body.Accounts {
		if en, ok := a["enabled"].(bool); !ok || en {
			pool = append(pool, a)
		}
	}
	if len(pool) == 0 {
		pool = body.Accounts
	}

	var oauthN, apiN, webN int
	type bucketAgg struct {
		id     string
		name   string
		window string
		sum    float64
		count  int
		active int
		resets []string
	}
	type groupAgg struct {
		desc    string
		bOrder  []string
		buckets map[string]*bucketAgg
	}
	var gOrder []string
	groupsMap := map[string]*groupAgg{}

	for _, a := range pool {
		method := strings.ToLower(fmt.Sprint(a["auth_method"]))
		switch {
		case method == "consumer" || method == "oauth" || method == "antigravity":
			oauthN++
		case strings.Contains(method, "api_key"):
			apiN++
		case strings.Contains(method, "web"):
			webN++
		}
		qsum, ok := a["quota_summary"].(map[string]any)
		if !ok {
			continue
		}
		grps, _ := qsum["groups"].([]any)
		for _, gRaw := range grps {
			g, ok := gRaw.(map[string]any)
			if !ok {
				continue
			}
			gName := strings.TrimSpace(fmt.Sprint(g["displayName"]))
			if gName == "" || gName == "<nil>" {
				continue
			}
			ga, exists := groupsMap[gName]
			if !exists {
				gOrder = append(gOrder, gName)
				ga = &groupAgg{desc: fmt.Sprint(g["description"]), buckets: map[string]*bucketAgg{}}
				groupsMap[gName] = ga
			}
			bList, _ := g["buckets"].([]any)
			for _, bRaw := range bList {
				b, ok := bRaw.(map[string]any)
				if !ok {
					continue
				}
				bid := strings.TrimSpace(fmt.Sprint(b["bucketId"]))
				if bid == "" || bid == "<nil>" {
					continue
				}
				ba, ok := ga.buckets[bid]
				if !ok {
					ga.bOrder = append(ga.bOrder, bid)
					ba = &bucketAgg{
						id:     bid,
						name:   fmt.Sprint(b["displayName"]),
						window: fmt.Sprint(b["window"]),
					}
					ga.buckets[bid] = ba
				}
				if frac, ok := b["remainingFraction"].(float64); ok {
					if frac < 0 {
						frac = 0
					}
					if frac > 1 {
						frac = 1
					}
					ba.sum += frac
					ba.count++
					if frac > 0 {
						ba.active++
					}
				}
				if rt, ok := b["resetTime"].(string); ok && rt != "" {
					ba.resets = append(ba.resets, rt)
				}
			}
		}
	}

	var groups []any
	for _, gName := range gOrder {
		ga := groupsMap[gName]
		var outB []any
		for _, bid := range ga.bOrder {
			ba := ga.buckets[bid]
			if ba.count == 0 {
				continue
			}
			entry := map[string]any{
				"bucketId":          ba.id,
				"displayName":       ba.name,
				"window":            ba.window,
				"remainingFraction": ba.sum / float64(ba.count),
				"description":       fmt.Sprintf("Pooled across %d enabled OAuth account(s) (%d with remaining quota).", ba.count, ba.active),
			}
			if len(ba.resets) > 0 {
				sort.Strings(ba.resets)
				entry["resetTime"] = ba.resets[0]
			}
			outB = append(outB, entry)
		}
		if len(outB) > 0 {
			groups = append(groups, map[string]any{
				"displayName": gName,
				"description": ga.desc,
				"buckets":     outB,
			})
		}
	}

	var extra []string
	if apiN > 0 {
		extra = append(extra, fmt.Sprintf("%d API Key(s)", apiN))
	}
	if webN > 0 {
		extra = append(extra, fmt.Sprintf("%d Web", webN))
	}
	if len(extra) > 0 {
		groups = append(groups, map[string]any{
			"displayName": "Extra Providers",
			"description": "Additional active sources outside Antigravity OAuth quota.",
			"buckets": []any{
				map[string]any{
					"bucketId":    "pool-extra-providers",
					"displayName": strings.Join(extra, " · "),
					"window":      "pool",
					"description": fmt.Sprintf("%d total enabled source(s) (%d OAuth, %s).", len(pool), oauthN, strings.Join(extra, ", ")),
				},
			},
		})
	}

	label := fmt.Sprintf("%d active (%d OAuth", len(pool), oauthN)
	if apiN > 0 {
		label += fmt.Sprintf(" · %d API", apiN)
	}
	if webN > 0 {
		label += fmt.Sprintf(" · %d Web", webN)
	}
	label += ")"

	res := map[string]any{
		"available": true,
		"source":    "/api/accounts (pool)",
		"groups":    groups,
		"account": map[string]any{
			"name":     "agy-proxy Pool",
			"email":    label,
			"tierName": "Multi-Account Pool · " + label,
			"tierId":   "agy-proxy-pool",
		},
	}
	p.mu.Lock()
	p.qCache = res
	p.qCacheAt = time.Now()
	p.mu.Unlock()
	return res
}

func (p *ProxyClient) GetMendelFlags(ctx context.Context) []map[string]any {
	p.mu.Lock()
	if p.mCache != nil {
		cp := p.mCache
		stale := time.Since(p.mCacheAt) >= 30*time.Second
		if stale && !p.mRefreshing {
			p.mRefreshing = true
			go func() {
				bgCtx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
				defer cancel()
				defer func() {
					p.mu.Lock()
					p.mRefreshing = false
					p.mu.Unlock()
				}()
				_ = p.fetchMendelFlags(bgCtx)
			}()
		}
		p.mu.Unlock()
		return cp
	}
	p.mu.Unlock()
	return p.fetchMendelFlags(ctx)
}

func (p *ProxyClient) fetchMendelFlags(ctx context.Context) []map[string]any {
	p.mu.Lock()
	baseURL := strings.TrimRight(strings.TrimSpace(p.BaseURL), "/")
	mode := p.lastMode
	autoDisc := p.autoDiscover
	p.mu.Unlock()

	if autoDisc && mode == "direct" {
		if rtURL := discoverRuntimeProxyURL(); rtURL != "" {
			pctx, cancel := context.WithTimeout(ctx, 400*time.Millisecond)
			models, enums := p.probeProxyModels(pctx, rtURL, false)
			cancel()
			if len(models) > 0 {
				p.mu.Lock()
				p.BaseURL = rtURL
				p.lastMode = "proxy"
				if len(enums) > 0 {
					p.enumMap = enums
				}
				p.mu.Unlock()
				baseURL = rtURL
			} else {
				baseURL = ""
			}
		} else {
			baseURL = ""
		}
	}

	if strings.TrimSpace(baseURL) == "" {
		p.mu.Lock()
		p.mCache = nil
		p.mCacheAt = time.Now()
		p.mu.Unlock()
		return nil
	}
	cctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	var fetched []map[string]any
	req, err := http.NewRequestWithContext(
		cctx,
		http.MethodPost,
		baseURL+"/exa.language_server_pb.LanguageServerService/GetMendelFlags",
		bytes.NewReader([]byte("{}")),
	)
	if err == nil {
		p.addHeaders(req)
		if resp, err := p.http.Do(req); err == nil {
			defer resp.Body.Close()
			if resp.StatusCode == 200 {
				var data struct {
					ExperimentConfig struct {
						Experiments []map[string]any `json:"experiments"`
					} `json:"experimentConfig"`
				}
				if json.NewDecoder(resp.Body).Decode(&data) == nil {
					fetched = data.ExperimentConfig.Experiments
				}
			}
		}
	}
	p.mu.Lock()
	p.mCache = fetched
	p.mCacheAt = time.Now()
	p.mu.Unlock()
	return fetched
}

type toolCallAcc struct {
	ID   string
	Name string
	Args strings.Builder
}

func (p *ProxyClient) StreamChatWithTools(
	ctx context.Context,
	model string,
	messages []map[string]any,
	tools []map[string]any,
	onDelta func(text, thinking string),
) (string, string, []toolCallAcc, error) {
	return p.StreamChatWithToolsRetry(ctx, model, messages, tools, onDelta, nil)
}

// StreamChatWithToolsRetry streams a chat completion with automatic exponential
// backoff retry on transient network/upstream errors before the first emitted token.
func (p *ProxyClient) StreamChatWithToolsRetry(
	ctx context.Context,
	model string,
	messages []map[string]any,
	tools []map[string]any,
	onDelta func(text, thinking string),
	onRetry func(attempt, maxAttempts int, delay time.Duration, err error),
) (string, string, []toolCallAcc, error) {
	maxAttempts := streamRetryMaxAttempts
	if maxAttempts < 1 {
		maxAttempts = 1
	}
	for attempt := 1; attempt <= maxAttempts; attempt++ {
		emitted := false
		wrappedDelta := func(text, thinking string) {
			if text != "" || thinking != "" {
				emitted = true
			}
			if onDelta != nil {
				onDelta(text, thinking)
			}
		}
		txt, th, calls, err := p.streamChatOnce(ctx, model, messages, tools, wrappedDelta)
		if err == nil {
			return txt, th, calls, nil
		}
		if emitted || len(calls) > 0 || !isRetryableStreamErr(err) || attempt == maxAttempts || ctx.Err() != nil {
			return txt, th, calls, err
		}
		delay := retryBackoffDelay(attempt)
		debugLogf("stream error (%v), retrying (%d/%d) in %s", err, attempt+1, maxAttempts, delay.Round(10*time.Millisecond))
		if onRetry != nil {
			onRetry(attempt, maxAttempts, delay, err)
		}
		if werr := waitWithContext(ctx, delay); werr != nil {
			return txt, th, calls, werr
		}
	}
	return "", "", nil, fmt.Errorf("stream retry exhausted")
}

func (p *ProxyClient) streamChatOnce(
	ctx context.Context,
	model string,
	messages []map[string]any,
	tools []map[string]any,
	onDelta func(text, thinking string),
) (string, string, []toolCallAcc, error) {
	body := map[string]any{
		"model":    model,
		"messages": messages,
		"stream":   true,
	}
	if len(tools) > 0 {
		body["tools"] = tools
	}
	raw, err := json.Marshal(body)
	if err != nil {
		return "", "", nil, err
	}
	p.mu.Lock()
	baseURL := strings.TrimRight(strings.TrimSpace(p.BaseURL), "/")
	mode := p.lastMode
	autoDisc := p.autoDiscover
	p.mu.Unlock()

	if autoDisc && mode == "direct" {
		if rtURL := discoverRuntimeProxyURL(); rtURL != "" {
			pctx, cancel := context.WithTimeout(ctx, 400*time.Millisecond)
			models, enums := p.probeProxyModels(pctx, rtURL, false)
			cancel()
			if len(models) > 0 {
				p.mu.Lock()
				p.BaseURL = rtURL
				p.lastMode = "proxy"
				if len(enums) > 0 {
					p.enumMap = enums
				}
				p.mu.Unlock()
				baseURL = rtURL
			} else {
				baseURL = ""
			}
		} else {
			baseURL = ""
		}
	}

	if strings.TrimSpace(baseURL) == "" {
		if p.direct != nil {
			txt, th, calls, derr := p.direct.StreamChatWithTools(ctx, model, messages, tools, onDelta)
			if derr == nil {
				p.setMode("direct")
				return txt, th, calls, nil
			}
			return "", "", nil, fmt.Errorf("direct mode failed: %w", derr)
		}
		return "", "", nil, fmt.Errorf("no upstream proxy or direct credentials configured")
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, baseURL+"/v1/chat/completions", bytes.NewReader(raw))
	if err != nil {
		return "", "", nil, err
	}
	p.addHeaders(req)
	httpClient := p.streamHTTP
	if httpClient == nil {
		httpClient = p.http
	}
	resp, err := httpClient.Do(req)
	if err != nil {
		// agy-proxy is unreachable: fall back to direct Google Cloud Code API using local OAuth token.
		if p.direct != nil {
			txt, th, calls, derr := p.direct.StreamChatWithTools(ctx, model, messages, tools, onDelta)
			if derr == nil {
				p.setMode("direct")
				return txt, th, calls, nil
			}
			return "", "", nil, fmt.Errorf("agy-proxy unreachable (%v); direct fallback failed: %w", err, derr)
		}
		return "", "", nil, err
	}
	p.setMode("proxy")
	streamBody := newIdleTimeoutReader(ctx, resp.Body, streamIdleTimeout)
	defer streamBody.Close()
	if resp.StatusCode != 200 {
		msg, _ := io.ReadAll(io.LimitReader(streamBody, 400))
		return "", "", nil, fmt.Errorf("agy-proxy HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(msg)))
	}

	var fullText, fullThink strings.Builder
	tcMap := map[int]*toolCallAcc{}
	var tcOrder []int
	sc := bufio.NewScanner(streamBody)
	sc.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if !strings.HasPrefix(line, "data:") {
			continue
		}
		data := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
		if data == "" || data == "[DONE]" {
			continue
		}
		var chunk struct {
			Error *struct {
				Message string `json:"message"`
				Type    string `json:"type"`
			} `json:"error"`
			Choices []struct {
				Delta struct {
					Content          string `json:"content"`
					ReasoningContent string `json:"reasoning_content"`
					ToolCalls        []struct {
						Index    int    `json:"index"`
						ID       string `json:"id"`
						Function struct {
							Name      string `json:"name"`
							Arguments string `json:"arguments"`
						} `json:"function"`
					} `json:"tool_calls"`
				} `json:"delta"`
			} `json:"choices"`
		}
		if json.Unmarshal([]byte(data), &chunk) != nil {
			continue
		}
		if chunk.Error != nil && strings.TrimSpace(chunk.Error.Message) != "" {
			sort.Ints(tcOrder)
			var errCalls []toolCallAcc
			for _, idx := range tcOrder {
				errCalls = append(errCalls, *tcMap[idx])
			}
			return fullText.String(), fullThink.String(), errCalls, fmt.Errorf("upstream stream error: %s", strings.TrimSpace(chunk.Error.Message))
		}
		if len(chunk.Choices) == 0 {
			continue
		}
		d := chunk.Choices[0].Delta
		if d.Content != "" || d.ReasoningContent != "" {
			fullText.WriteString(d.Content)
			fullThink.WriteString(d.ReasoningContent)
			if onDelta != nil {
				onDelta(d.Content, d.ReasoningContent)
			}
		}
		for _, tc := range d.ToolCalls {
			acc, ok := tcMap[tc.Index]
			if !ok {
				acc = &toolCallAcc{}
				tcMap[tc.Index] = acc
				tcOrder = append(tcOrder, tc.Index)
			}
			if tc.ID != "" {
				acc.ID = tc.ID
			}
			if tc.Function.Name != "" {
				acc.Name = tc.Function.Name
			}
			if tc.Function.Arguments != "" {
				acc.Args.WriteString(tc.Function.Arguments)
			}
		}
	}
	sort.Ints(tcOrder)
	var calls []toolCallAcc
	for _, idx := range tcOrder {
		calls = append(calls, *tcMap[idx])
	}
	if err := sc.Err(); err != nil {
		return fullText.String(), fullThink.String(), calls, err
	}
	return fullText.String(), fullThink.String(), calls, nil
}

func (p *ProxyClient) StreamChat(
	ctx context.Context,
	model string,
	messages []map[string]any,
	onDelta func(text, thinking string),
) (string, string, error) {
	txt, th, _, err := p.StreamChatWithTools(ctx, model, messages, nil, onDelta)
	return txt, th, err
}

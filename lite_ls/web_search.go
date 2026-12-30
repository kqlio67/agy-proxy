package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"html"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"time"
)

var (
	webSearchHTMLURL    = "https://html.duckduckgo.com/html/"
	webSearchInstantURL = "https://api.duckduckgo.com/"

	reDDGResultLink    = regexp.MustCompile(`(?is)<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>`)
	reDDGResultSnippet = regexp.MustCompile(`(?is)<(?:a|div)[^>]*class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|div)>`)
	reHTMLTitle        = regexp.MustCompile(`(?is)<title[^>]*>(.*?)</title>`)
	reHTMLComments     = regexp.MustCompile(`(?s)<!--.*?-->`)
	reHTMLStripBlocks  = regexp.MustCompile(`(?is)<(script|style|noscript|svg)[^>]*>.*?</(script|style|noscript|svg)>`)
	reHTMLBlockTags    = regexp.MustCompile(`(?i)</?(?:p|div|br|li|tr|h[1-6]|section|article|header|footer|pre|blockquote|ul|ol|table)[^>]*>`)
	reHTMLTags         = regexp.MustCompile(`<[^>]+>`)
	reMultiBlankLines  = regexp.MustCompile(`\n{3,}`)
)

const webSearchUserAgent = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"

func stripHTMLToText(raw string) string {
	s := reHTMLComments.ReplaceAllString(raw, "")
	s = reHTMLStripBlocks.ReplaceAllString(s, " ")
	s = reHTMLBlockTags.ReplaceAllString(s, "\n")
	s = reHTMLTags.ReplaceAllString(s, " ")
	s = html.UnescapeString(s)
	lines := strings.Split(s, "\n")
	cleaned := make([]string, 0, len(lines))
	for _, ln := range lines {
		ln = strings.Join(strings.Fields(ln), " ")
		cleaned = append(cleaned, ln)
	}
	return strings.TrimSpace(reMultiBlankLines.ReplaceAllString(strings.Join(cleaned, "\n"), "\n\n"))
}

func unwrapDDGURL(raw string) string {
	raw = html.UnescapeString(strings.TrimSpace(raw))
	if strings.HasPrefix(raw, "//") {
		raw = "https:" + raw
	}
	if u, err := url.Parse(raw); err == nil {
		if uddg := u.Query().Get("uddg"); uddg != "" {
			if dec, derr := url.QueryUnescape(uddg); derr == nil && dec != "" {
				return dec
			}
			return uddg
		}
	}
	return raw
}

func parseDDGHTMLResults(body string, maxResults int) []map[string]string {
	links := reDDGResultLink.FindAllStringSubmatchIndex(body, -1)
	if len(links) == 0 {
		return nil
	}
	seen := map[string]bool{}
	out := make([]map[string]string, 0, maxResults)
	for i, idx := range links {
		if len(out) >= maxResults {
			break
		}
		href := unwrapDDGURL(body[idx[2]:idx[3]])
		title := stripHTMLToText(body[idx[4]:idx[5]])
		if href == "" || seen[href] {
			continue
		}
		seen[href] = true
		windowEnd := len(body)
		if i+1 < len(links) {
			windowEnd = links[i+1][0]
		}
		snippet := ""
		if idx[1] < windowEnd {
			if sm := reDDGResultSnippet.FindStringSubmatch(body[idx[1]:windowEnd]); len(sm) >= 2 {
				snippet = stripHTMLToText(sm[1])
			}
		}
		out = append(out, map[string]string{
			"title":   title,
			"url":     href,
			"snippet": snippet,
		})
	}
	return out
}

func searchWebInstantFallback(ctx context.Context, query string, maxResults int) ([]map[string]string, error) {
	u := webSearchInstantURL + "?q=" + url.QueryEscape(query) + "&format=json&no_html=1&skip_disambig=1"
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("User-Agent", webSearchUserAgent)
	resp, err := (&http.Client{Timeout: 10 * time.Second}).Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("instant search HTTP %d", resp.StatusCode)
	}
	var payload struct {
		Heading       string `json:"Heading"`
		AbstractText  string `json:"AbstractText"`
		AbstractURL   string `json:"AbstractURL"`
		RelatedTopics []struct {
			Text     string `json:"Text"`
			FirstURL string `json:"FirstURL"`
		} `json:"RelatedTopics"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 1024*1024)).Decode(&payload); err != nil {
		return nil, err
	}
	seen := map[string]bool{}
	var out []map[string]string
	if payload.AbstractURL != "" && payload.AbstractText != "" {
		seen[payload.AbstractURL] = true
		out = append(out, map[string]string{
			"title":   payload.Heading,
			"url":     payload.AbstractURL,
			"snippet": payload.AbstractText,
		})
	}
	for _, rt := range payload.RelatedTopics {
		if len(out) >= maxResults {
			break
		}
		if rt.FirstURL == "" || rt.Text == "" || seen[rt.FirstURL] {
			continue
		}
		seen[rt.FirstURL] = true
		out = append(out, map[string]string{
			"title":   rt.Text,
			"url":     rt.FirstURL,
			"snippet": rt.Text,
		})
	}
	return out, nil
}

func searchWeb(ctx context.Context, query, domain string, maxResults int) (map[string]any, error) {
	query = strings.TrimSpace(query)
	domain = strings.TrimSpace(domain)
	if query == "" {
		return nil, fmt.Errorf("query is required")
	}
	if maxResults <= 0 {
		maxResults = 8
	}
	if maxResults > 20 {
		maxResults = 20
	}
	effectiveQuery := query
	if domain != "" {
		effectiveQuery = query + " site:" + domain
	}

	cctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()

	form := url.Values{"q": {effectiveQuery}}.Encode()
	req, err := http.NewRequestWithContext(cctx, http.MethodPost, webSearchHTMLURL, strings.NewReader(form))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	req.Header.Set("User-Agent", webSearchUserAgent)
	req.Header.Set("Accept", "text/html,application/xhtml+xml")

	var results []map[string]string
	if resp, derr := (&http.Client{Timeout: 15 * time.Second}).Do(req); derr == nil {
		raw, _ := io.ReadAll(io.LimitReader(resp.Body, 2*1024*1024))
		_ = resp.Body.Close()
		if resp.StatusCode >= 200 && resp.StatusCode < 300 {
			results = parseDDGHTMLResults(string(raw), maxResults)
		}
	}
	if len(results) == 0 {
		if fb, ferr := searchWebInstantFallback(cctx, effectiveQuery, maxResults); ferr == nil {
			results = fb
		}
	}
	if results == nil {
		results = []map[string]string{}
	}
	return map[string]any{
		"ok":      true,
		"query":   query,
		"domain":  domain,
		"source":  "duckduckgo_fallback",
		"count":   len(results),
		"results": results,
	}, nil
}

func (s *serverState) searchWebWithGrounding(ctx context.Context, query, domain string, maxResults int) (map[string]any, error) {
	query = strings.TrimSpace(query)
	domain = strings.TrimSpace(domain)
	if query == "" {
		return nil, fmt.Errorf("query is required")
	}
	if maxResults <= 0 {
		maxResults = 8
	}
	if maxResults > 20 {
		maxResults = 20
	}

	cctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()

	// Priority 1: agy-proxy /api/web-search (uses pooled Google OAuth Grounding first).
	if s != nil && s.proxy != nil && strings.TrimSpace(s.proxy.BaseURL) != "" {
		body, _ := json.Marshal(map[string]any{
			"query":       query,
			"domain":      domain,
			"max_results": maxResults,
		})
		endpoint := strings.TrimRight(s.proxy.BaseURL, "/") + "/api/web-search"
		if req, err := http.NewRequestWithContext(cctx, http.MethodPost, endpoint, bytes.NewReader(body)); err == nil {
			s.proxy.addHeaders(req)
			if resp, derr := (&http.Client{Timeout: 15 * time.Second}).Do(req); derr == nil {
				raw, _ := io.ReadAll(io.LimitReader(resp.Body, 2*1024*1024))
				_ = resp.Body.Close()
				if resp.StatusCode >= 200 && resp.StatusCode < 300 {
					var payload struct {
						Results []map[string]string `json:"results"`
						Source  string              `json:"source"`
						Summary string              `json:"summary"`
					}
					if jerr := json.Unmarshal(raw, &payload); jerr == nil && (len(payload.Results) > 0 || strings.TrimSpace(payload.Summary) != "") {
						src := strings.TrimSpace(payload.Source)
						if src == "" {
							src = "google_grounding"
						}
						results := payload.Results
						if results == nil {
							results = []map[string]string{}
						}
						summary := strings.TrimSpace(payload.Summary)
						if summary != "" && !strings.HasPrefix(summary, "The search for ") {
							summary = fmt.Sprintf("The search for %q returned the following summary:\n%s", query, summary)
						}
						return map[string]any{
							"ok":      true,
							"query":   query,
							"domain":  domain,
							"source":  src,
							"summary": summary,
							"count":   len(results),
							"results": results,
						}, nil
					}
				}
			}
		}
	}

	// Priority 2: Direct Google CloudCode OAuth Grounding / Gemini API Key grounding.
	if s != nil && s.proxy != nil && s.proxy.direct != nil {
		effectiveQuery := query
		if domain != "" && !strings.Contains(strings.ToLower(effectiveQuery), "site:") {
			effectiveQuery = effectiveQuery + " site:" + domain
		}
		if summary, results, src, err := s.proxy.direct.SearchGoogleGrounding(cctx, effectiveQuery, maxResults); err == nil && (summary != "" || len(results) > 0) {
			if results == nil {
				results = []map[string]string{}
			}
			summary = strings.TrimSpace(summary)
			if summary != "" && !strings.HasPrefix(summary, "The search for ") {
				summary = fmt.Sprintf("The search for %q returned the following summary:\n%s", query, summary)
			}
			return map[string]any{
				"ok":      true,
				"query":   query,
				"domain":  domain,
				"source":  src,
				"summary": summary,
				"count":   len(results),
				"results": results,
			}, nil
		}
	}

	// Priority 3: Standalone DuckDuckGo HTML / Instant fallback.
	return searchWeb(ctx, query, domain, maxResults)
}

func formatFetchedContent(rawURL, rawContent, contentType, source string, statusCode, maxChars int) map[string]any {
	title := ""
	text := rawContent
	lowerCT := strings.ToLower(contentType)
	prefix := strings.ToLower(text[:minInt(len(text), 512)])
	if strings.Contains(lowerCT, "html") || strings.Contains(prefix, "<html") || strings.Contains(prefix, "<!doctype html") || strings.Contains(prefix, "<body") {
		if tm := reHTMLTitle.FindStringSubmatch(text); len(tm) >= 2 {
			title = stripHTMLToText(tm[1])
		}
		text = stripHTMLToText(text)
	} else {
		text = strings.TrimSpace(text)
	}
	truncated := false
	if len(text) > maxChars {
		text = text[:maxChars] + "\n... (truncated)"
		truncated = true
	}
	out := map[string]any{
		"ok":         statusCode >= 200 && statusCode < 400,
		"url":        rawURL,
		"title":      title,
		"statusCode": statusCode,
		"source":     source,
		"content":    text,
		"truncated":  truncated,
	}
	if contentType != "" {
		out["contentType"] = contentType
	}
	return out
}

func (s *serverState) readURLContentWithTrawler(ctx context.Context, rawURL string, maxChars int) (map[string]any, error) {
	rawURL = strings.TrimSpace(rawURL)
	if rawURL == "" {
		return nil, fmt.Errorf("url is required")
	}
	u, err := url.Parse(rawURL)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return nil, fmt.Errorf("invalid http/https url: %q", rawURL)
	}
	if maxChars <= 0 {
		maxChars = 24000
	}
	if maxChars < 500 {
		maxChars = 500
	}
	if maxChars > 100000 {
		maxChars = 100000
	}

	cctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()

	// Priority 1: agy-proxy /api/fetch-url (Google Trawler / Googlebot cache first).
	if s != nil && s.proxy != nil && strings.TrimSpace(s.proxy.BaseURL) != "" {
		body, _ := json.Marshal(map[string]any{"url": rawURL})
		endpoint := strings.TrimRight(s.proxy.BaseURL, "/") + "/api/fetch-url"
		if req, rerr := http.NewRequestWithContext(cctx, http.MethodPost, endpoint, bytes.NewReader(body)); rerr == nil {
			s.proxy.addHeaders(req)
			if resp, derr := (&http.Client{Timeout: 15 * time.Second}).Do(req); derr == nil {
				raw, _ := io.ReadAll(io.LimitReader(resp.Body, 4*1024*1024))
				_ = resp.Body.Close()
				if resp.StatusCode >= 200 && resp.StatusCode < 300 {
					var payload struct {
						Content string `json:"content"`
						Source  string `json:"source"`
					}
					if jerr := json.Unmarshal(raw, &payload); jerr == nil && strings.TrimSpace(payload.Content) != "" {
						src := strings.TrimSpace(payload.Source)
						if src == "" {
							src = "google-trawler"
						}
						return formatFetchedContent(rawURL, payload.Content, "", src, http.StatusOK, maxChars), nil
					}
				}
			}
		}
	}

	// Priority 2: Direct Google CloudCode OAuth Trawler.
	if s != nil && s.proxy != nil && s.proxy.direct != nil {
		if content, terr := s.proxy.direct.FetchURLViaTrawler(cctx, rawURL); terr == nil && strings.TrimSpace(content) != "" {
			return formatFetchedContent(rawURL, content, "", "google_trawler", http.StatusOK, maxChars), nil
		}
	}

	// Priority 3: Direct HTTP fallback.
	return readURLContent(ctx, rawURL, maxChars)
}

func readURLContent(ctx context.Context, rawURL string, maxChars int) (map[string]any, error) {
	rawURL = strings.TrimSpace(rawURL)
	if rawURL == "" {
		return nil, fmt.Errorf("url is required")
	}
	u, err := url.Parse(rawURL)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return nil, fmt.Errorf("invalid http/https url: %q", rawURL)
	}
	if maxChars <= 0 {
		maxChars = 24000
	}
	if maxChars < 500 {
		maxChars = 500
	}
	if maxChars > 100000 {
		maxChars = 100000
	}

	cctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(cctx, http.MethodGet, rawURL, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("User-Agent", webSearchUserAgent)
	req.Header.Set("Accept", "text/html,text/plain,application/json,*/*;q=0.8")

	resp, err := (&http.Client{Timeout: 20 * time.Second}).Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	raw, err := io.ReadAll(io.LimitReader(resp.Body, 2*1024*1024))
	if err != nil {
		return nil, err
	}
	ct := resp.Header.Get("Content-Type")
	return formatFetchedContent(rawURL, string(raw), ct, "direct_http", resp.StatusCode, maxChars), nil
}

func minInt(a, b int) int {
	if a < b {
		return a
	}
	return b
}

func webSearchToolSchemas() []map[string]any {
	return []map[string]any{
		{
			"type": "function",
			"function": map[string]any{
				"name":        "search_web",
				"description": "Search the live web and return titles, URLs, and snippets (optional domain filter).",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"query":      map[string]any{"type": "string"},
						"domain":     map[string]any{"type": "string"},
						"maxResults": map[string]any{"type": "integer"},
					},
					"required": []string{"query"},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "read_url_content",
				"description": "Fetch an http/https URL and extract readable text without launching a browser.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"url":      map[string]any{"type": "string"},
						"maxChars": map[string]any{"type": "integer"},
					},
					"required": []string{"url"},
				},
			},
		},
	}
}

func (s *serverState) execWebSearchTool(ctx context.Context, name, argsJSON string) (string, bool) {
	args := map[string]any{}
	_ = json.Unmarshal([]byte(argsJSON), &args)
	switch name {
	case "search_web":
		res, err := s.searchWebWithGrounding(ctx, compatFirstStr(args, "query"), compatFirstStr(args, "domain"), toInt(args["maxResults"]))
		if err != nil {
			return fmtErrJSON(err), true
		}
		b, _ := json.Marshal(res)
		return string(b), true
	case "read_url_content":
		res, err := s.readURLContentWithTrawler(ctx, compatFirstStr(args, "url"), toInt(args["maxChars"]))
		if err != nil {
			return fmtErrJSON(err), true
		}
		b, _ := json.Marshal(res)
		return string(b), true
	default:
		return "", false
	}
}

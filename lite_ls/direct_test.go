package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestConvertMessagesToGeminiAndTools(t *testing.T) {
	msgs := []map[string]any{
		{"role": "system", "content": "Be concise."},
		{"role": "user", "content": "Hi"},
		{
			"role":    "assistant",
			"content": "Checking.",
			"tool_calls": []any{
				map[string]any{
					"id": "c1",
					"function": map[string]any{
						"name":      "read_file",
						"arguments": `{"path":"a.txt"}`,
					},
				},
			},
		},
		{"role": "tool", "name": "read_file", "content": "hello"},
	}
	contents, sysInst := convertMessagesToGemini(msgs)
	if sysInst == nil {
		t.Fatal("expected systemInstruction")
	}
	if len(contents) != 3 {
		t.Fatalf("expected 3 contents, got %d", len(contents))
	}
	tools := convertToolsToGemini([]map[string]any{
		{"type": "function", "function": map[string]any{"name": "read_file", "description": "Read", "parameters": map[string]any{"type": "object"}}},
	})
	if len(tools) != 1 {
		t.Fatalf("expected 1 tool group, got %d", len(tools))
	}
}

func TestParseDirectSSE(t *testing.T) {
	sse := strings.Join([]string{
		`data: {"response":{"candidates":[{"content":{"parts":[{"text":"think","thought":true}]}}]}}`,
		`data: {"response":{"candidates":[{"content":{"parts":[{"text":"Hello "}]}}]}}`,
		`data: {"response":{"candidates":[{"content":{"parts":[{"text":"world"},{"functionCall":{"name":"ping","args":{"x":1}}}]}}]}}`,
		`data: [DONE]`,
	}, "\n")
	var gotText, gotThink strings.Builder
	txt, th, calls, err := parseDirectSSE(strings.NewReader(sse), func(d, td string) {
		gotText.WriteString(d)
		gotThink.WriteString(td)
	})
	if err != nil {
		t.Fatalf("parseDirectSSE error: %v", err)
	}
	if txt != "Hello world" || gotText.String() != "Hello world" {
		t.Fatalf("unexpected text: %q / %q", txt, gotText.String())
	}
	if th != "think" || gotThink.String() != "think" {
		t.Fatalf("unexpected thinking: %q / %q", th, gotThink.String())
	}
	if len(calls) != 1 || calls[0].Name != "ping" {
		t.Fatalf("unexpected calls: %+v", calls)
	}
}

func TestParseStandaloneTokenFile(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "tok.json")
	raw := `{"token":{"access_token":"at-123","refresh_token":"rt-456","expiry":"2099-01-01T00:00:00Z"},"id_token_email":"u@example.com"}`
	if err := os.WriteFile(p, []byte(raw), 0o600); err != nil {
		t.Fatal(err)
	}
	c := parseStandaloneTokenFile(p, "cid", "cs")
	if c == nil || c.AccessToken != "at-123" || c.RefreshToken != "rt-456" || c.Email != "u@example.com" {
		t.Fatalf("unexpected cred: %+v", c)
	}
}

func TestParseDirectSSEGeminiV1Beta(t *testing.T) {
	sse := strings.Join([]string{
		`data: {"candidates":[{"content":{"parts":[{"text":"deep","thought":true}]}}]}`,
		`data: {"candidates":[{"content":{"parts":[{"text":"3"}]}}]}`,
		`data: {"candidates":[{"content":{"parts":[{"functionCall":{"name":"lookup","args":{"k":"v"}}}]}}]}`,
		`data: [DONE]`,
	}, "\n")
	txt, th, calls, err := parseDirectSSE(strings.NewReader(sse), nil)
	if err != nil {
		t.Fatalf("parseDirectSSE v1beta error: %v", err)
	}
	if txt != "3" || th != "deep" || len(calls) != 1 || calls[0].Name != "lookup" {
		t.Fatalf("unexpected v1beta parse result: txt=%q th=%q calls=%+v", txt, th, calls)
	}
}

func TestSplitModelThinkingSuffixAndEffectiveProject(t *testing.T) {
	if base, lvl := splitModelThinkingSuffix("gemini-4-hydrogen-high"); base != "gemini-4-hydrogen" || lvl != "HIGH" {
		t.Fatalf("unexpected split: %q %q", base, lvl)
	}
	if base, lvl := splitModelThinkingSuffix("gemini-3.1-flash-lite"); base != "gemini-3.1-flash-lite" || lvl != "" {
		t.Fatalf("unexpected split: %q %q", base, lvl)
	}
	if got := effectiveProjectID(&oauthCred{IsGCPToS: false}, ""); got != "aicode-consumers" {
		t.Fatalf("expected aicode-consumers, got %q", got)
	}
	if got := effectiveProjectID(&oauthCred{IsGCPToS: true}, ""); got != "" {
		t.Fatalf("expected empty project for GCP ToS, got %q", got)
	}
}

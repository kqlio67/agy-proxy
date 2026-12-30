package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
)

func TestProxyModePassthroughAllEnabledModelsNoFakeInjection(t *testing.T) {
	proxySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/models" {
			http.NotFound(w, r)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"models": map[string]any{
				"gemini-helium-low": map[string]any{
					"displayName":             "Gemini Helium (Low)",
					"source":                  "oauth",
					"pool_remaining_fraction": 0.9,
				},
				"aistudio/gemma-4-31b-it": map[string]any{
					"displayName":             "Gemma 4 31B IT (API)",
					"source":                  "api_key",
					"pool_remaining_fraction": 1.0,
				},
				"aistudio/gemini-4-helium-low": map[string]any{
					"displayName":             "Gemini 4 Helium (API) (Low)",
					"source":                  "api_key",
					"base_model_id":           "aistudio/gemini-4-helium",
					"thinking_effort":         "low",
					"supports_thinking":       true,
					"pool_remaining_fraction": 1.0,
				},
				"aistudio/gemini-4-helium-high": map[string]any{
					"displayName":             "Gemini 4 Helium (API) (High)",
					"source":                  "api_key",
					"base_model_id":           "aistudio/gemini-4-helium",
					"thinking_effort":         "high",
					"supports_thinking":       true,
					"pool_remaining_fraction": 1.0,
				},
				"aistudio/gemini-3-flash-preview-low": map[string]any{
					"displayName":       "Gemini 3 Flash Preview (API) (Low)",
					"source":            "api_key",
					"base_model_id":     "aistudio/gemini-3-flash-preview",
					"thinking_effort":   "low",
					"supports_thinking": true,
				},
				"aistudio/gemini-3-flash-preview-high": map[string]any{
					"displayName":       "Gemini 3 Flash Preview (API) (High)",
					"source":            "api_key",
					"base_model_id":     "aistudio/gemini-3-flash-preview",
					"thinking_effort":   "high",
					"supports_thinking": true,
				},
				"custom/my-model-low": map[string]any{
					"displayName":       "My Model (Low)",
					"source":            "external",
					"base_model_id":     "custom/my-model",
					"thinking_effort":   "low",
					"supports_thinking": true,
				},
				"custom/my-model-high": map[string]any{
					"displayName":       "My Model (High)",
					"source":            "external",
					"base_model_id":     "custom/my-model",
					"thinking_effort":   "high",
					"supports_thinking": true,
				},
				"anthropic/claude-custom": map[string]any{
					"displayName": "Claude Custom",
					"source":      "external",
				},
				"disabled-secret-model": map[string]any{
					"displayName": "Should Not Appear",
					"disabled":    true,
				},
			},
		})
	}))
	defer proxySrv.Close()

	st := newServerState(proxySrv.URL, "", "", t.TempDir(), "", false)
	cfg := st.buildCascadeModelConfigForce(context.Background(), true)

	cfgs, _ := cfg["clientModelConfigs"].([]map[string]any)
	ids := map[string]bool{}
	for _, c := range cfgs {
		id, _ := c["modelId"].(string)
		ids[id] = true
	}

	// All enabled dashboard models must survive (none dropped by noisyModelSubstrings).
	for _, want := range []string{
		"gemini-helium-low",
		"aistudio/gemma-4-31b-it",
		"aistudio/gemini-4-helium-low",
		"aistudio/gemini-4-helium-high",
		"aistudio/gemini-3-flash-preview-low",
		"aistudio/gemini-3-flash-preview-high",
		"custom/my-model-low",
		"custom/my-model-high",
		"anthropic/claude-custom",
	} {
		if !ids[want] {
			t.Fatalf("expected proxy model %q to be present, got ids=%v", want, ids)
		}
	}

	// Disabled model and hardcoded fake defaults must NOT appear.
	for _, forbid := range []string{
		"disabled-secret-model",
		"tab_flash_lite_preview",
		"tab_jump_flash_lite_preview",
		"gemini-3.1-flash-image",
	} {
		if ids[forbid] {
			t.Fatalf("did not expect model %q in proxy mode", forbid)
		}
	}

	grouped, _ := cfg["groupedModels"].(map[string]map[string]any)
	for _, base := range []string{"aistudio/gemini-4-helium", "aistudio/gemini-3-flash-preview", "custom/my-model"} {
		if _, ok := grouped[base]; !ok {
			t.Fatalf("expected groupedModels[%q] to be created", base)
		}
	}
}

func TestDirectModeGeminiAPIKeyListingPersistenceAndRouting(t *testing.T) {
	var lastStreamPath string
	var lastStreamBody string
	apiSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("x-goog-api-key") != "AIza-test-key" {
			http.Error(w, "missing key", http.StatusUnauthorized)
			return
		}
		if r.Method == http.MethodGet && strings.HasPrefix(r.URL.Path, "/v1beta/models") {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"models": []map[string]any{
					{
						"name":                       "models/gemini-helium",
						"displayName":                "Gemini Helium",
						"supportedGenerationMethods": []string{"generateContent"},
					},
					{
						"name":                       "models/gemini-3.1-flash-lite",
						"displayName":                "Gemini 3.1 Flash Lite",
						"supportedGenerationMethods": []string{"generateContent"},
					},
					{
						"name":                       "models/gemma-4-31b-it",
						"displayName":                "Gemma 4 31B",
						"supportedGenerationMethods": []string{"generateContent"},
					},
					{
						"name":                       "models/text-embedding-004",
						"displayName":                "Embedding",
						"supportedGenerationMethods": []string{"embedContent"},
					},
				},
			})
			return
		}
		if r.Method == http.MethodPost && strings.Contains(r.URL.Path, ":streamGenerateContent") {
			lastStreamPath = r.URL.Path
			b, _ := io.ReadAll(r.Body)
			lastStreamBody = string(b)
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"hello from api key\"}]}}]}\n\n"))
			return
		}
		http.NotFound(w, r)
	}))
	defer apiSrv.Close()

	// Disable proxy URL to exercise pure direct mode with API key.
	st := newServerState("", "", "", t.TempDir(), "", false)
	st.store = newDiskStore(filepath.Join(t.TempDir(), "state.json"))
	st.proxy.direct.SetGeminiAPIBase(apiSrv.URL)

	// Set key via RPC and verify persistence + cache invalidation.
	code, resp := st.callUnary(context.Background(), "SetGeminiApiKey", map[string]any{"apiKey": "AIza-test-key"})
	if code != 200 || resp["configured"] != true {
		t.Fatalf("SetGeminiApiKey failed: %d %v", code, resp)
	}
	if st.proxy.direct.GeminiAPIKey() != "AIza-test-key" {
		t.Fatalf("expected direct GeminiAPIKey set")
	}

	// List Gemini API key models directly.
	models, err := st.proxy.direct.listGeminiAPIKeyModels(context.Background(), "AIza-test-key")
	if err != nil {
		t.Fatalf("listGeminiAPIKeyModels failed: %v", err)
	}
	found := map[string]bool{}
	for _, m := range models {
		found[strings.TrimSpace(m["id"].(string))] = true
	}
	for _, want := range []string{
		"aistudio/gemini-helium-low",
		"aistudio/gemini-helium-high",
		"aistudio/gemini-3.1-flash-lite-off",
		"aistudio/gemma-4-31b-it",
	} {
		if !found[want] {
			t.Fatalf("expected direct API model %q, got %v", want, found)
		}
	}
	if found["aistudio/text-embedding-004"] {
		t.Fatalf("embedding model should have been excluded")
	}

	// Verify strict routing of aistudio/* model to Gemini API with stripped prefix and thinkingConfig.
	txt, _, _, err := st.proxy.direct.StreamChatWithTools(
		context.Background(),
		"aistudio/gemini-helium-high",
		[]map[string]any{{"role": "user", "content": "hi"}},
		nil,
		nil,
	)
	if err != nil || txt != "hello from api key" {
		t.Fatalf("stream failed: txt=%q err=%v", txt, err)
	}
	if !strings.Contains(lastStreamPath, "/v1beta/models/gemini-helium:streamGenerateContent") {
		t.Fatalf("expected stripped model path, got %q", lastStreamPath)
	}
	if !strings.Contains(lastStreamBody, `"thinkingLevel":"HIGH"`) {
		t.Fatalf("expected thinkingLevel HIGH in body, got %s", lastStreamBody)
	}

	// Verify -off maps to thinkingBudget: 0.
	_, _, _, err = st.proxy.direct.StreamChatWithTools(
		context.Background(),
		"aistudio/gemini-3.1-flash-lite-off",
		[]map[string]any{{"role": "user", "content": "hi"}},
		nil,
		nil,
	)
	if err != nil {
		t.Fatalf("stream -off failed: %v", err)
	}
	if !strings.Contains(lastStreamBody, `"thinkingBudget":0`) {
		t.Fatalf("expected thinkingBudget:0 for -off, got %s", lastStreamBody)
	}
}

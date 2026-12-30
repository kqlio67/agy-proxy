package main

import (
	"archive/zip"
	"bufio"
	"bytes"
	"context"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestMain(m *testing.M) {
	tmpHome, err := os.MkdirTemp("", "lite-ls-test-home-*")
	if err == nil {
		_ = os.Setenv("HOME", tmpHome)
	}
	code := m.Run()
	if tmpHome != "" {
		_ = os.RemoveAll(tmpHome)
	}
	os.Exit(code)
}

func TestHealthAndAuthMintAndMendel(t *testing.T) {
	s := newServerState("http://127.0.0.1:9999", "", "", t.TempDir(), "test-csrf", true)
	ts := httptest.NewServer(s.handler())
	defer ts.Close()

	// healthz
	r, err := http.Get(ts.URL + "/healthz")
	if err != nil || r.StatusCode != 200 {
		t.Fatalf("healthz failed: %v %v", r, err)
	}
	r.Body.Close()

	// auth/mint rejects missing CSRF
	r, _ = http.Post(ts.URL+"/auth/mint", "application/json", bytes.NewReader([]byte("{}")))
	if r.StatusCode != 403 {
		t.Fatalf("expected 403 without CSRF, got %d", r.StatusCode)
	}
	r.Body.Close()

	// auth/mint succeeds with CSRF
	req, _ := http.NewRequest(http.MethodPost, ts.URL+"/auth/mint", bytes.NewReader([]byte("{}")))
	req.Header.Set("x-codeium-csrf-token", "test-csrf")
	r, err = http.DefaultClient.Do(req)
	if err != nil || r.StatusCode != 200 {
		t.Fatalf("mint failed: %v %v", r, err)
	}
	var mint struct {
		BootstrapToken string `json:"bootstrapToken"`
	}
	_ = json.NewDecoder(r.Body).Decode(&mint)
	r.Body.Close()
	if len(mint.BootstrapToken) < 16 {
		t.Fatalf("bad bootstrapToken: %q", mint.BootstrapToken)
	}

	// GetMendelFlags includes all 11 remote default flags
	req2, _ := http.NewRequest(http.MethodPost, ts.URL+servicePrefix+"/GetMendelFlags", bytes.NewReader([]byte("{}")))
	req2.Header.Set("Authorization", "Bearer "+mint.BootstrapToken)
	r, err = http.DefaultClient.Do(req2)
	if err != nil || r.StatusCode != 200 {
		t.Fatalf("GetMendelFlags failed: %v %v", r, err)
	}
	var mendel struct {
		ExperimentConfig struct {
			Experiments []struct {
				KeyString string `json:"keyString"`
			} `json:"experiments"`
		} `json:"experimentConfig"`
	}
	_ = json.NewDecoder(r.Body).Decode(&mendel)
	r.Body.Close()
	found := map[string]bool{}
	for _, e := range mendel.ExperimentConfig.Experiments {
		found[e.KeyString] = true
	}
	for _, k := range remoteDefaultMendelFlags {
		if !found[k] {
			t.Fatalf("missing remote mendel flag: %s", k)
		}
	}
}

func TestSystemPromptModes(t *testing.T) {
	ws := t.TempDir()
	if got := buildSystemPrompt(ws, PromptConfig{Mode: "empty", IncludeWorkspaceRules: false}); got != "" {
		t.Fatalf("expected empty prompt, got %q", got)
	}
	if got := buildSystemPrompt(ws, PromptConfig{Mode: "replace", Text: "CUSTOM", IncludeWorkspaceRules: false}); got != "CUSTOM" {
		t.Fatalf("expected CUSTOM, got %q", got)
	}
	got := buildSystemPrompt(ws, PromptConfig{Mode: "default", IncludeWorkspaceRules: false})
	if len(got) < 50 || !bytes.Contains([]byte(got), []byte("Environment:")) {
		t.Fatalf("unexpected default prompt: %q", got)
	}
}

func TestModelGroupingAndSubsystems(t *testing.T) {
	raw := []map[string]any{
		{"id": "gemini-helium-low", "displayName": "Gemini Helium (Low)"},
		{"id": "gemini-helium-medium", "displayName": "Gemini Helium (Medium)"},
		{"id": "gemini-helium-high", "displayName": "Gemini Helium (High)"},
		{"id": "gemini-nano-banana-3", "displayName": "Nano Banana 3"},
		{"id": "gemini-2.5-flash-preview-tts", "displayName": "TTS"},
		{"id": "gemma-4-31b-it", "displayName": "Gemma 4"},
	}
	data, mapping := buildCascadeModelConfigData(raw)
	cfgs, _ := data["clientModelConfigs"].([]map[string]any)
	nonSep := 0
	hasDefaultSep := false
	for _, c := range cfgs {
		if dis, _ := c["disabled"].(bool); dis {
			if c["modelId"] == "sep-default" {
				hasDefaultSep = true
			}
			continue
		}
		nonSep++
	}
	if nonSep != 4 || !hasDefaultSep {
		t.Fatalf("expected 3 grouped helium configs + gemini-nano-banana-3 + sep-default (noisy filtered), got nonSep=%d hasDefaultSep=%v", nonSep, hasDefaultSep)
	}
	if got := formatExternalLabel("chatgpt-web/gpt-6-luna", "raw"); got != "GPT-6 Luna [ChatGPT Web]" {
		t.Fatalf("unexpected external label: %q", got)
	}
	if got := formatExternalLabel("deepseek-web/deepseek-flash", "raw"); got != "DeepSeek Flash [DeepSeek Web]" {
		t.Fatalf("unexpected external label: %q", got)
	}
	grouped, _ := data["groupedModels"].(map[string]map[string]any)
	if _, ok := grouped["gemini-helium"]; !ok {
		t.Fatalf("expected gemini-helium group")
	}
	if mapping["gemini-helium-medium"] != "gemini-helium-medium" {
		t.Fatalf("unexpected mapping: %v", mapping)
	}

	s := newServerState("http://127.0.0.1:1", "", "", t.TempDir(), "tok", false)
	if code, _ := s.callUnary(context.Background(), "GetContribVariants", nil); code != 200 {
		t.Fatalf("GetContribVariants returned %d", code)
	}
	if code, _ := s.callUnary(context.Background(), "WriteFile", map[string]any{"path": "hello.txt", "content": "world"}); code != 200 {
		t.Fatalf("WriteFile returned %d", code)
	}
	code, readResp := s.callUnary(context.Background(), "ReadFile", map[string]any{"path": "hello.txt"})
	if code != 200 || readResp["content"] != "world" {
		t.Fatalf("ReadFile failed: %d %v", code, readResp)
	}
	code, searchResp := s.callUnary(context.Background(), "SearchFiles", map[string]any{"query": "world"})
	if code != 200 || searchResp["hits"] == nil {
		t.Fatalf("SearchFiles failed: %d %v", code, searchResp)
	}
	if code, _ := s.callUnary(context.Background(), "GetVersionControlState", nil); code != 200 {
		t.Fatalf("GetVersionControlState failed: %d", code)
	}
}

func TestExtendedModelGrouping(t *testing.T) {
	raw := []map[string]any{
		{"id": "gemini-4-neon-web-low", "displayName": "Gemini 4 Neon Low (Web)"},
		{"id": "gemini-4-neon-web-high", "displayName": "Gemini 4 Neon High (Web Thinking)"},
		{"id": "gemini-4-carbon-web-medium", "displayName": "Gemini 4 Carbon Medium (Web Thinking)"},
		{"id": "gemini-4-hydrogen-sonar", "displayName": "Gemini 4 Hydrogen (Sonar)"},
		{"id": "gemini-4-hydrogen-tiered-high", "displayName": "Gemini 4 Hydrogen (High)"},
		{"id": "gemini-4-hydrogen-tiered-xhigh", "displayName": "Gemini 4 Hydrogen (XHigh)"},
		{"id": "gemini-3.8-flash-web-medium", "displayName": "Gemini 3.8 Flash (Web) (Medium)"},
		{"id": "gemini-3.8-flash-tiered", "displayName": "Gemini 3.8 Flash (Tiered)"},
		{"id": "gemini-auto", "displayName": "Gemini Auto"},
		{"id": "gemini-auto-web-spark", "displayName": "Gemini Auto Spark (Web Agent)"},
		{"id": "groq/qwen/qwen3.8-27b", "displayName": "qwen/qwen3.8-27b"},
		{"id": "nvidia/minimaxai/minimax-m3.1-flash", "displayName": "minimaxai/minimax-m3.1-flash"},
		{"id": "tab_flash_lite_preview", "displayName": "Tab Flash Lite Preview"},
		{"id": "gemini-3.1-flash-image", "displayName": "Gemini 3.1 Flash Image"},
		{"id": "aistudio/gemini-4-neon-high", "displayName": "Gemini 4 Neon (API) (High)"},
	}
	data, mapping := buildCascadeModelConfigData(raw)
	grouped, _ := data["groupedModels"].(map[string]map[string]any)
	for _, key := range []string{"gemini-4-neon-web", "gemini-4-carbon-web", "gemini-3.8-flash-web", "gemini-4-hydrogen-tiered", "aistudio/gemini-4-neon"} {
		if _, ok := grouped[key]; !ok {
			t.Fatalf("expected groupedModels[%q]", key)
		}
	}
	if mapping["gemini-4-hydrogen-tiered-sonar"] != "gemini-4-hydrogen-sonar" {
		t.Fatalf("expected sonar routed to gemini-4-hydrogen-sonar, got %q", mapping["gemini-4-hydrogen-tiered-sonar"])
	}
	if got := formatExternalLabel("groq/qwen/qwen3.8-27b", "raw"); got != "qwen/qwen3.8-27b [Groq]" {
		t.Fatalf("expected raw Groq ID, got %q", got)
	}
	if got := formatExternalLabel("nvidia/minimaxai/minimax-m3.1-flash", "raw"); got != "minimaxai/minimax-m3.1-flash [NVIDIA NIM]" {
		t.Fatalf("expected raw NVIDIA NIM ID, got %q", got)
	}
	cfgs, _ := data["clientModelConfigs"].([]map[string]any)
	var hasTab, hasImg bool
	for _, c := range cfgs {
		if c["modelId"] == "tab_flash_lite_preview" {
			hasTab = true
		}
		if c["modelId"] == "gemini-3.1-flash-image" {
			hasImg = true
		}
		if lbl, _ := c["label"].(string); strings.Contains(lbl, "(2)") {
			t.Fatalf("unexpected duplicate collision label: %q", lbl)
		}
	}
	if !hasTab || !hasImg {
		t.Fatalf("expected tab=%v img=%v", hasTab, hasImg)
	}
}

func TestWebSocketPingPong(t *testing.T) {
	s := newServerState("http://127.0.0.1:9999", "", "", t.TempDir(), "test-csrf", false)
	ts := httptest.NewServer(s.handler())
	defer ts.Close()

	addr := strings.TrimPrefix(ts.URL, "http://")
	conn, err := net.DialTimeout("tcp", addr, 2*time.Second)
	if err != nil {
		t.Fatalf("dial failed: %v", err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(3 * time.Second))

	req := "GET /connect-websocket HTTP/1.1\r\n" +
		"Host: " + addr + "\r\n" +
		"Upgrade: websocket\r\n" +
		"Connection: Upgrade\r\n" +
		"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n" +
		"Sec-WebSocket-Version: 13\r\n\r\n"
	if _, err := conn.Write([]byte(req)); err != nil {
		t.Fatalf("write handshake: %v", err)
	}
	br := bufio.NewReader(conn)
	resp, err := http.ReadResponse(br, nil)
	if err != nil || resp.StatusCode != http.StatusSwitchingProtocols {
		t.Fatalf("expected 101, got %v err=%v", resp, err)
	}

	// Send masked text frame: {"streamId":"ping-1","type":"ping"}
	payload := []byte(`{"streamId":"ping-1","type":"ping"}`)
	mask := [4]byte{0x11, 0x22, 0x33, 0x44}
	frame := make([]byte, 2+4+len(payload))
	frame[0] = 0x81 // FIN + text
	frame[1] = 0x80 | byte(len(payload))
	copy(frame[2:6], mask[:])
	for i, b := range payload {
		frame[6+i] = b ^ mask[i%4]
	}
	if _, err := conn.Write(frame); err != nil {
		t.Fatalf("write ping frame: %v", err)
	}

	ws := &wsConn{conn: conn, br: br}
	reply, err := ws.ReadText()
	if err != nil {
		t.Fatalf("read pong frame: %v", err)
	}
	var got struct {
		StreamID string `json:"streamId"`
		Type     string `json:"type"`
	}
	if err := json.Unmarshal(reply, &got); err != nil {
		t.Fatalf("unmarshal pong: %v (%q)", err, string(reply))
	}
	if got.Type != "pong" || got.StreamID != "ping-1" {
		t.Fatalf("unexpected pong reply: %+v", got)
	}
}

func TestDefaultOverrideAndPatchMainJS(t *testing.T) {
	raw := []map[string]any{
		{"id": "gemini-helium-medium", "displayName": "Gemini Helium (Medium)"},
		{"id": "gemini-helium-high", "displayName": "Gemini Helium (High)"},
	}
	data, _ := buildCascadeModelConfigData(raw)
	def, ok := data["defaultOverrideModelConfig"].(map[string]any)
	if !ok || def["modelOrAlias"] == nil {
		t.Fatalf("expected defaultOverrideModelConfig to be set, got %#v", data["defaultOverrideModelConfig"])
	}
	cfgs, _ := data["clientModelConfigs"].([]map[string]any)
	moa, _ := def["modelOrAlias"].(map[string]any)
	for _, c := range cfgs {
		if c["modelOrAlias"] == nil {
			continue
		}
		if cmoa, _ := c["modelOrAlias"].(map[string]any); cmoa["model"] == moa["model"] {
			if mid, _ := c["modelId"].(string); strings.HasPrefix(mid, "sep-") {
				t.Fatalf("defaultOverrideModelConfig must not point to separator %q", mid)
			}
		}
	}

	sample := []byte(
		`var __enhanceUserStatus=function(b){var x=!(m.label&&m.label.toLowerCase().includes("haiku"))};` +
			`settingsFeature:{feature:a.settingsFeature??Dra,applyFirst:[{runtimeGating:{host:[ej.Extension]},feature:{openSettings:W=>{k?.openSettings({targetScreen:W?.targetScreen??"",targetProjectId:W?.targetProjectId??"",targetWorkspaceUri:W?.targetWorkspaceUri??""}).catch(Z=>{st(h.core.analyticsService,bh.IDE_OPEN_SETTINGS_FAILED,Z)})}}}]};`,
	)
	patched := string(patchMainJS(sample))
	if !bytes.Contains([]byte(patched), []byte(`startsWith("sep-")`)) {
		t.Fatalf("expected patchMainJS to add sep- filter to __enhanceUserStatus: %s", patched)
	}
	if !bytes.Contains([]byte(patched), []byte(`_agyFb`)) {
		t.Fatalf("expected patchMainJS to patch Extension openSettings fallback: %s", patched)
	}
}

func TestPluginManifestAndMCPDiscovery(t *testing.T) {
	tmp := t.TempDir()
	pdir := filepath.Join(tmp, "demo-plugin")
	if err := os.MkdirAll(filepath.Join(pdir, ".antigravity-plugin"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(pdir, ".antigravity-plugin", "plugin.json"), []byte(`{
		"name": "demo-plugin",
		"displayName": "Demo Plugin",
		"version": "1.2.3",
		"description": "Test plugin manifest"
	}`), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(pdir, "mcp_config.json"), []byte(`{
		"mcpServers": {
			"demo": {
				"command": "uv",
				"args": ["--project", "${PLUGIN_ROOT}", "serve"],
				"env": {"DATA_DIR": "${PLUGIN_DATA}/cache"}
			}
		}
	}`), 0o644); err != nil {
		t.Fatal(err)
	}

	info := readPluginInfoFromDir(pdir, "demo-plugin", map[string]bool{})
	if info.DisplayName != "Demo Plugin" || info.Version != "1.2.3" || info.Description != "Test plugin manifest" {
		t.Fatalf("unexpected plugin info: %+v", info)
	}

	pm := NewPluginManager(tmp)
	cfgs := discoverPluginMCPConfigs(pm)
	if len(cfgs) != 1 || cfgs[0].Name != "demo" {
		t.Fatalf("expected 1 plugin MCP server 'demo', got %+v", cfgs)
	}
	if len(cfgs[0].Args) < 2 || cfgs[0].Args[1] != pdir {
		t.Fatalf("expected ${PLUGIN_ROOT} expanded to %q, got %+v", pdir, cfgs[0].Args)
	}
	if bytes.Contains([]byte(cfgs[0].Env["DATA_DIR"]), []byte("${PLUGIN_DATA}")) {
		t.Fatalf("expected ${PLUGIN_DATA} expanded, got %q", cfgs[0].Env["DATA_DIR"])
	}
}

func TestForkConversationReturnsNewCascadeIdAndCopiesSteps(t *testing.T) {
	s := newServerState("http://127.0.0.1:1", "", "", t.TempDir(), "tok", false)
	srcID := "src-chat-1"
	s.mu.Lock()
	s.trajs[srcID] = &trajRec{
		CascadeID: srcID,
		Title:     "Original Chat",
		Model:     "gemini-helium-medium",
		Status:    "CASCADE_RUN_STATUS_IDLE",
		Steps: []stepRec{
			{Index: 0, Role: "user", Content: "step 0", Metadata: map[string]any{"k": "v0"}},
			{Index: 1, Role: "assistant", Content: "step 1", Metadata: map[string]any{"k": "v1"}},
			{Index: 2, Role: "user", Content: "step 2", Metadata: map[string]any{"k": "v2"}},
		},
	}
	s.mu.Unlock()

	code, resp := s.callUnary(context.Background(), "ForkConversation", map[string]any{
		"sourceCascadeId": srcID,
		"forkAtStepIndex": 1,
	})
	if code != 200 {
		t.Fatalf("ForkConversation returned %d: %+v", code, resp)
	}
	newID, _ := resp["newCascadeId"].(string)
	if newID == "" || newID == srcID {
		t.Fatalf("expected valid newCascadeId, got %+v", resp)
	}
	s.mu.RLock()
	forked := s.trajs[newID]
	s.mu.RUnlock()
	if forked == nil || len(forked.Steps) != 2 {
		t.Fatalf("expected 2 copied steps in fork, got %+v", forked)
	}
	if forked.Title != "Original Chat (Fork)" {
		t.Fatalf("unexpected forked title: %q", forked.Title)
	}
	// Mutating forked metadata must not affect source
	forked.Steps[0].Metadata["k"] = "mutated"
	if s.trajs[srcID].Steps[0].Metadata["k"] != "v0" {
		t.Fatalf("forked step metadata aliased source step metadata")
	}
}

func TestStreamAudioTranscriptionReadyAndCompleteEvents(t *testing.T) {
	s := newServerState("http://127.0.0.1:1", "", "", t.TempDir(), "tok", false)
	sid, ch := s.voice.openAudioStreamSession(map[string]any{"mimeType": "audio/pcm;rate=16000"})
	if sid == "" {
		t.Fatalf("expected non-empty sessionId")
	}
	select {
	case evt := <-ch:
		ready, ok := evt["ready"].(map[string]any)
		if !ok || ready["sessionId"] != sid {
			t.Fatalf("expected ready event with sessionId %q, got %+v", sid, evt)
		}
	default:
		t.Fatalf("expected immediate ready event on channel")
	}

	wav := wrapPCM16AsWAV([]byte{1, 2, 3, 4}, 16000)
	if len(wav) != 48 || string(wav[:4]) != "RIFF" || string(wav[8:12]) != "WAVE" {
		t.Fatalf("expected 48-byte RIFF/WAVE payload, got len=%d magic=%q", len(wav), string(wav[:4]))
	}

	// Send chunk then end session -> expect complete event and closed channel
	if code, _, ok := s.voice.handleRPC(context.Background(), "SendAudioChunk", map[string]any{
		"sessionId": sid,
		"data":      "AQIDBA==",
	}); !ok || code != 200 {
		t.Fatalf("SendAudioChunk failed: code=%d ok=%v", code, ok)
	}
	if code, _, ok := s.voice.handleRPC(context.Background(), "EndAudioSession", map[string]any{
		"sessionId": sid,
	}); !ok || code != 200 {
		t.Fatalf("EndAudioSession failed: code=%d ok=%v", code, ok)
	}
	sawComplete := false
	for evt := range ch {
		if _, ok := evt["complete"]; ok {
			sawComplete = true
		}
	}
	if !sawComplete {
		t.Fatalf("expected complete event before channel close")
	}
}

func TestAutomationScheduleArgsParsingAndSidecarStatus(t *testing.T) {
	am := NewAutomationManager(filepath.Join(t.TempDir(), "automations.json"))
	res := am.HandleManageSidecar(context.Background(), map[string]any{
		"sidecarId": "daily-check",
		"action":    5,
		"config": map[string]any{
			"builtin":     "schedule",
			"displayName": "Daily Check",
			"args": []any{
				"CRON_TZ=Europe/Kiev 0 9 * * *",
				"--reuse-conversation",
				"agentapi",
				"new-conversation",
				"--model=gemini-helium-high",
				"--",
				"check build status",
			},
		},
	})
	sidecar, ok := res["sidecar"].(map[string]any)
	if !ok || sidecar["status"] != "SIDECAR_STATUS_RUNNING" {
		t.Fatalf("expected SIDECAR_STATUS_RUNNING sidecar, got %+v", res)
	}
	a, found := am.GetAutomation("daily-check")
	if !found {
		t.Fatalf("automation daily-check not persisted")
	}
	if a.Cron != "0 9 * * *" || a.Timezone != "Europe/Kiev" || a.Model != "gemini-helium-high" || a.Prompt != "check build status" || !a.ReuseConversation {
		t.Fatalf("unexpected parsed automation fields: %+v", a)
	}
	infos := am.SidecarStatusInfos()
	if len(infos) != 1 || infos[0]["status"] != "SIDECAR_STATUS_RUNNING" {
		t.Fatalf("unexpected SidecarStatusInfos: %+v", infos)
	}
}

func TestGetAvailableModelsReturnsWrappedResponseMap(t *testing.T) {
	s := newServerState("http://127.0.0.1:1", "", "", t.TempDir(), "tok", false)
	raw := []map[string]any{
		{"id": "gemini-helium-medium", "displayName": "Gemini Helium (Medium)"},
		{"id": "gemini-4-neon-high", "displayName": "Gemini 4 Neon (High)"},
		{"id": "gemini-3.5-flash-lite", "displayName": "Gemini 3.5 Flash Lite"},
	}
	resp := buildAvailableModelsResponse(raw)
	modelsMap, ok := resp["models"].(map[string]any)
	if !ok || len(modelsMap) != 3 {
		t.Fatalf("expected models map of 3 entries, got %#v", resp["models"])
	}
	sorts, ok := resp["agentModelSorts"].([]any)
	if !ok || len(sorts) == 0 {
		t.Fatalf("expected agentModelSorts, got %#v", resp["agentModelSorts"])
	}
	tiered, ok := resp["tieredModelIds"].(map[string]any)
	if !ok || tiered["flash"] == nil || tiered["pro"] == nil {
		t.Fatalf("expected tieredModelIds, got %#v", resp["tieredModelIds"])
	}
	_ = s
}

func TestResolveProxyModelStaticWebPlaceholderFallback(t *testing.T) {
	s := newServerState("http://127.0.0.1:1", "", "", t.TempDir(), "tok", false)
	// s.modelMap is intentionally empty (simulates a resumed Gemini Web account after startup).
	cases := map[string]string{
		"MODEL_PLACEHOLDER_M513": "gemini-3.5-flash-lite-web-medium",
		"1513":                   "gemini-3.5-flash-lite-web-medium",
		"MODEL_PLACEHOLDER_M610": "gemini-helium-web-medium",
		"MODEL_PLACEHOLDER_M552": "gemini-4-hydrogen-web-medium",
		"MODEL_PLACEHOLDER_M581": "aistudio/gemini-helium-medium",
	}
	for raw, want := range cases {
		if got := s.resolveProxyModel(raw); got != want {
			t.Fatalf("resolveProxyModel(%q) = %q, want %q", raw, got, want)
		}
	}
}

func TestBuildCascadeGroupedExternalLabelClean(t *testing.T) {
	raw := []map[string]any{
		{"id": "chatgpt-web-guest/gpt-5-thinking-mini", "displayName": "ChatGPT Web (Zero-Auth Guest) - GPT-5 Thinking Mini", "source": "external"},
		{"id": "chatgpt-web-guest/gpt-5-thinking-mini-low", "displayName": "ChatGPT Web (Zero-Auth Guest) - GPT-5 Thinking Mini — Thinking Low", "base_model_id": "chatgpt-web-guest/gpt-5-thinking-mini", "thinking_effort": "low", "source": "external"},
		{"id": "chatgpt-web-guest/gpt-5-thinking-mini-medium", "displayName": "ChatGPT Web (Zero-Auth Guest) - GPT-5 Thinking Mini — Thinking Medium", "base_model_id": "chatgpt-web-guest/gpt-5-thinking-mini", "thinking_effort": "medium", "source": "external"},
	}
	data, _ := buildCascadeModelConfigDataWithMode(raw, true)
	grouped, _ := data["groupedModels"].(map[string]map[string]any)
	entry, ok := grouped["chatgpt-web-guest/gpt-5-thinking-mini"]
	if !ok {
		t.Fatalf("expected grouped entry for chatgpt-web-guest/gpt-5-thinking-mini, got %#v", data["groupedModels"])
	}
	want := "GPT-5 Thinking Mini [ChatGPT Guest]"
	if got := entry["displayName"]; got != want {
		t.Fatalf("grouped displayName = %q, want %q", got, want)
	}
}

func TestProxyModelEnumMapResolution(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/api/models" {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"models":{"deepseek-web/deepseek-flash":{"displayName":"DeepSeek Flash"}},"model_enum_map":{"deepseek-web/deepseek-flash":2019,"DeepSeek Flash":2019}}`))
			return
		}
		http.NotFound(w, r)
	}))
	defer srv.Close()

	s := newServerState(srv.URL, "", "", t.TempDir(), "tok", false)
	if _, err := s.proxy.fetchModels(context.Background()); err != nil {
		t.Fatalf("fetchModels failed: %v", err)
	}
	if got := s.resolveProxyModel("MODEL_PLACEHOLDER_M1019"); got != "deepseek-web/deepseek-flash" {
		t.Fatalf("resolveProxyModel(MODEL_PLACEHOLDER_M1019) = %q, want deepseek-web/deepseek-flash", got)
	}
	if got := s.resolveProxyModel("2019"); got != "deepseek-web/deepseek-flash" {
		t.Fatalf("resolveProxyModel(2019) = %q, want deepseek-web/deepseek-flash", got)
	}
}

func TestDiscoverExternalBrowserCDP(t *testing.T) {
	t.Setenv("AGY_BROWSER_WS_URL", "ws://127.0.0.1:9222/devtools/browser/abc")
	t.Setenv("AGY_BROWSER_ACTIVE_PORT_FILE", "")
	p, ws := discoverExternalBrowserCDP()
	if p != 9222 || ws != "ws://127.0.0.1:9222/devtools/browser/abc" {
		t.Fatalf("AGY_BROWSER_WS_URL got (%d, %q)", p, ws)
	}

	pf := filepath.Join(t.TempDir(), "DevToolsActivePort")
	if err := os.WriteFile(pf, []byte("9333\n/devtools/browser/xyz\n"), 0o600); err != nil {
		t.Fatalf("write port file: %v", err)
	}
	t.Setenv("AGY_BROWSER_WS_URL", "")
	t.Setenv("AGY_BROWSER_ACTIVE_PORT_FILE", pf)
	p, ws = discoverExternalBrowserCDP()
	if p != 9333 || ws != "ws://127.0.0.1:9333/devtools/browser/xyz" {
		t.Fatalf("AGY_BROWSER_ACTIVE_PORT_FILE got (%d, %q)", p, ws)
	}
}

func TestDebugLogfQuietByDefault(t *testing.T) {
	if debugLogging {
		t.Fatalf("expected debugLogging to default to false")
	}
}

func TestStreamChatWithToolsRetryTransient503(t *testing.T) {
	origBase := streamRetryBaseDelay
	origMax := streamRetryMaxDelay
	streamRetryBaseDelay = 5 * time.Millisecond
	streamRetryMaxDelay = 20 * time.Millisecond
	t.Cleanup(func() {
		streamRetryBaseDelay = origBase
		streamRetryMaxDelay = origMax
	})

	attempts := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		attempts++
		if attempts <= 2 {
			http.Error(w, "temporary unavailable", http.StatusServiceUnavailable)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"Recovered!\"}}]}\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer srv.Close()

	p := newProxyClient(srv.URL, "")
	p.direct = nil
	retries := 0
	reply, _, _, err := p.StreamChatWithToolsRetry(
		context.Background(),
		"test-model",
		[]map[string]any{{"role": "user", "content": "hi"}},
		nil,
		nil,
		func(attempt, maxAttempts int, delay time.Duration, err error) {
			retries++
		},
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if reply != "Recovered!" {
		t.Fatalf("reply = %q, want Recovered!", reply)
	}
	if attempts != 3 || retries != 2 {
		t.Fatalf("attempts=%d retries=%d, want 3 and 2", attempts, retries)
	}
}

func TestStreamChatWithToolsNoRetryOn401(t *testing.T) {
	attempts := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		attempts++
		http.Error(w, "unauthorized", http.StatusUnauthorized)
	}))
	defer srv.Close()

	p := newProxyClient(srv.URL, "")
	p.direct = nil
	retries := 0
	_, _, _, err := p.StreamChatWithToolsRetry(
		context.Background(),
		"test-model",
		[]map[string]any{{"role": "user", "content": "hi"}},
		nil,
		nil,
		func(attempt, maxAttempts int, delay time.Duration, err error) {
			retries++
		},
	)
	if err == nil {
		t.Fatalf("expected error on 401")
	}
	if attempts != 1 || retries != 0 {
		t.Fatalf("attempts=%d retries=%d, want 1 and 0", attempts, retries)
	}
}

func TestStreamChatWithToolsRetryRespectsContextCancel(t *testing.T) {
	origBase := streamRetryBaseDelay
	streamRetryBaseDelay = 2 * time.Second
	t.Cleanup(func() { streamRetryBaseDelay = origBase })

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, "temporary unavailable", http.StatusServiceUnavailable)
	}))
	defer srv.Close()

	p := newProxyClient(srv.URL, "")
	p.direct = nil
	ctx, cancel := context.WithCancel(context.Background())
	_, _, _, err := p.StreamChatWithToolsRetry(
		ctx,
		"test-model",
		[]map[string]any{{"role": "user", "content": "hi"}},
		nil,
		nil,
		func(attempt, maxAttempts int, delay time.Duration, err error) {
			cancel()
		},
	)
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("err = %v, want context.Canceled", err)
	}
}

func TestErrorMessageStepProtoSerialization(t *testing.T) {
	st := stepRec{
		Index:    1,
		Role:     "assistant",
		StepType: "CORTEX_STEP_TYPE_ERROR_MESSAGE",
		Content:  "network timeout",
	}
	got := toProtoStep("cid-err", 1, st)
	if got["type"] != "CORTEX_STEP_TYPE_ERROR_MESSAGE" {
		t.Fatalf("type = %v", got["type"])
	}
	if got["status"] != "CORTEX_STEP_STATUS_ERROR" {
		t.Fatalf("status = %v", got["status"])
	}
	em, _ := got["errorMessage"].(map[string]any)
	errObj, _ := em["error"].(map[string]any)
	if errObj["userErrorMessage"] != "network timeout" {
		t.Fatalf("userErrorMessage = %v", errObj["userErrorMessage"])
	}
}

func TestRevertToCascadeStepConversationOnlyAndReroll(t *testing.T) {
	ws := t.TempDir()
	s := newServerState("http://127.0.0.1:1", "", "", ws, "tok", false)
	targetFile := filepath.Join(ws, "demo.txt")
	if err := os.WriteFile(targetFile, []byte("original"), 0o600); err != nil {
		t.Fatalf("write original: %v", err)
	}
	cid := "conv-revert-1"
	s.mu.Lock()
	s.trajs[cid] = &trajRec{
		CascadeID: cid,
		Title:     "Revert Test",
		Steps: []stepRec{
			{Index: 0, Role: "user", StepType: "CORTEX_STEP_TYPE_USER_INPUT", Content: "hi"},
			{Index: 1, Role: "assistant", StepType: "CORTEX_STEP_TYPE_PLANNER_RESPONSE", Content: "edited"},
		},
	}
	s.mu.Unlock()
	s.execCtrl.recordFileCheckpoint(cid, 1, targetFile)
	if err := os.WriteFile(targetFile, []byte("modified"), 0o600); err != nil {
		t.Fatalf("write modified: %v", err)
	}

	// GetRevertPreview must return codeEditPreviews for Antigravity Web UI.
	code, prev, ok := s.callCompatUnary(context.Background(), "GetRevertPreview", map[string]any{"cascadeId": cid, "stepIndex": 0})
	if !ok || code != 200 {
		t.Fatalf("GetRevertPreview failed: ok=%v code=%d", ok, code)
	}
	previews, _ := prev["codeEditPreviews"].([]map[string]any)
	if len(previews) != 1 || previews[0]["actionType"] != "CODE_EDIT_REVERT_ACTION_TYPE_MODIFY" {
		t.Fatalf("unexpected codeEditPreviews: %#v", prev["codeEditPreviews"])
	}

	// conversationOnly: true must remove step 1 but keep modified file on disk.
	code, rev1, ok := s.callCompatUnary(context.Background(), "RevertToCascadeStep", map[string]any{"cascadeId": cid, "stepIndex": 0, "conversationOnly": true})
	if !ok || code != 200 || rev1["sentAsPrompt"] != false {
		t.Fatalf("RevertToCascadeStep(conversationOnly) failed: ok=%v code=%d resp=%#v", ok, code, rev1)
	}
	if b, _ := os.ReadFile(targetFile); string(b) != "modified" {
		t.Fatalf("expected file to stay modified on conversationOnly revert, got %q", string(b))
	}
	s.mu.RLock()
	left := len(s.trajs[cid].Steps)
	s.mu.RUnlock()
	if left != 1 {
		t.Fatalf("expected 1 step left, got %d", left)
	}

	// Full revert to stepIndex -1 (reroll/edit first message) removes all steps and restores file.
	code, _, ok = s.callCompatUnary(context.Background(), "RevertToCascadeStep", map[string]any{"cascadeId": cid, "stepIndex": -1, "conversationOnly": false})
	if !ok || code != 200 {
		t.Fatalf("RevertToCascadeStep(full) failed: ok=%v code=%d", ok, code)
	}
	if b, _ := os.ReadFile(targetFile); string(b) != "original" {
		t.Fatalf("expected file to be reverted to original, got %q", string(b))
	}
	s.mu.RLock()
	left = len(s.trajs[cid].Steps)
	s.mu.RUnlock()
	if left != 0 {
		t.Fatalf("expected 0 steps left, got %d", left)
	}
}

func TestParseSendMessageItemsSlashAndFileScope(t *testing.T) {
	ws := t.TempDir()
	fpath := filepath.Join(ws, "note.txt")
	if err := os.WriteFile(fpath, []byte("hello scope"), 0o600); err != nil {
		t.Fatalf("write note: %v", err)
	}
	known := map[string]bool{"compact": true, "status": true}

	// Structured slashCommand chip with no text field
	body1 := map[string]any{
		"items": []any{
			map[string]any{"item": map[string]any{"slashCommand": map[string]any{"info": map[string]any{"name": "compact", "type": 1}}}},
		},
	}
	p1 := parseSendMessageItems(body1, ws, known)
	if p1.SlashCommand != "compact" || p1.DisplayText != "/compact" {
		t.Fatalf("unexpected p1: %+v", p1)
	}

	// @file scope attaches file contents
	body2 := map[string]any{
		"items": []any{
			map[string]any{"item": map[string]any{"file": map[string]any{"absoluteUri": "file://" + fpath}}},
			map[string]any{"text": "check this"},
		},
	}
	p2 := parseSendMessageItems(body2, ws, known)
	if !strings.Contains(p2.PromptText, "hello scope") || !strings.Contains(p2.DisplayText, "@note.txt") {
		t.Fatalf("unexpected p2: %+v", p2)
	}

	// Unix path must NOT be misparsed as slashCommand
	body3 := map[string]any{"text": "/home/user/test.go is broken"}
	p3 := parseSendMessageItems(body3, ws, known)
	if p3.SlashCommand != "" {
		t.Fatalf("unix path misparsed as slashCommand: %+v", p3)
	}
}

func TestSlashCommandCompactStatusHelp(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/chat/completions" {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"Summary of goals and edits.\"}}]}\n\n"))
			_, _ = w.Write([]byte("data: [DONE]\n\n"))
			return
		}
		http.NotFound(w, r)
	}))
	defer srv.Close()

	s := newServerState(srv.URL, "", "", t.TempDir(), "tok", false)
	s.proxy.direct = nil
	cid := "conv-slash-1"

	// /status
	code, stResp := s.handleSendMessage(context.Background(), map[string]any{
		"cascadeId": cid,
		"items": []any{
			map[string]any{"item": map[string]any{"slashCommand": map[string]any{"info": map[string]any{"name": "status"}}}},
		},
	})
	if code != 200 || !strings.Contains(fmt.Sprint(stResp["reply"]), "lite_ls_go Status") {
		t.Fatalf("/status failed: code=%d resp=%#v", code, stResp)
	}

	// /help
	code, hResp := s.handleSendMessage(context.Background(), map[string]any{
		"cascadeId": cid,
		"text":      "/help",
	})
	if code != 200 || !strings.Contains(fmt.Sprint(hResp["reply"]), "/compact") {
		t.Fatalf("/help failed: code=%d resp=%#v", code, hResp)
	}

	// /compact condenses 4 steps down to 2
	code, cResp := s.handleSendMessage(context.Background(), map[string]any{
		"cascadeId": cid,
		"items": []any{
			map[string]any{"item": map[string]any{"slashCommand": map[string]any{"info": map[string]any{"name": "compact"}}}},
		},
	})
	if code != 200 || cResp["compacted"] != true || !strings.Contains(fmt.Sprint(cResp["reply"]), "Summary of goals and edits.") {
		t.Fatalf("/compact failed: code=%d resp=%#v", code, cResp)
	}
	s.mu.RLock()
	stepCount := len(s.trajs[cid].Steps)
	s.mu.RUnlock()
	if stepCount != 2 {
		t.Fatalf("expected 2 steps after /compact, got %d", stepCount)
	}
}

func TestExperimentalLocalFlagsEnabled(t *testing.T) {
	flags := defaultOriginalMendelFlags()
	byKey := map[string]bool{}
	for _, f := range flags {
		k, _ := f["keyString"].(string)
		d, _ := f["disabled"].(bool)
		byKey[k] = d
	}
	wantEnabled := []string{
		"enable-remote-conversation-side-question",
		"enable-jetski-spaces-sidebar",
		"enable-remote-conversation-preview",
		"enable-conversation-memory-monitor",
		"enable-terminal-setup-script",
		"enable-guided-model-selection",
		"enable-voice-remote-web",
		"enable-remote-agent-ui-plugins",
		"enable-remote-local-browser-hands",
	}
	for _, k := range wantEnabled {
		dis, ok := byKey[k]
		if !ok || dis {
			t.Fatalf("expected experimental local flag %q enabled (disabled=false), found ok=%v disabled=%v", k, ok, dis)
		}
	}
}

func TestSearchWebAndReadURLContent(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/ddg" {
			w.Header().Set("Content-Type", "text/html")
			_, _ = w.Write([]byte(`<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fdocs">Example Docs</a><a class="result__snippet">Fast &amp; clean guide.</a></div>`))
			return
		}
		if r.URL.Path == "/article" {
			w.Header().Set("Content-Type", "text/html; charset=utf-8")
			_, _ = w.Write([]byte(`<html><head><title>My Article</title><script>var secret=1;</script><style>.x{color:red}</style></head><body><h1>Hello</h1><p>World &amp; Go</p></body></html>`))
			return
		}
		http.NotFound(w, r)
	}))
	defer srv.Close()

	origURL := webSearchHTMLURL
	webSearchHTMLURL = srv.URL + "/ddg"
	t.Cleanup(func() { webSearchHTMLURL = origURL })

	sr, err := searchWeb(context.Background(), "go docs", "example.com", 5)
	if err != nil {
		t.Fatalf("searchWeb failed: %v", err)
	}
	resList, _ := sr["results"].([]map[string]string)
	if len(resList) != 1 || resList[0]["url"] != "https://example.com/docs" || resList[0]["title"] != "Example Docs" || !strings.Contains(resList[0]["snippet"], "Fast & clean guide.") {
		t.Fatalf("unexpected search results: %#v", sr)
	}

	pg, err := readURLContent(context.Background(), srv.URL+"/article", 5000)
	if err != nil {
		t.Fatalf("readURLContent failed: %v", err)
	}
	content := fmt.Sprint(pg["content"])
	if pg["title"] != "My Article" || strings.Contains(content, "secret") || !strings.Contains(content, "World & Go") {
		t.Fatalf("unexpected readURLContent result: %#v", pg)
	}
}

func TestGenerateImageDefaultModelAndDirectFallback(t *testing.T) {
	ws := t.TempDir()
	// Minimal 1x1 PNG bytes (base64)
	const pngB64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
	pngBytes, _ := base64.StdEncoding.DecodeString(pngB64)
	refPath := filepath.Join(ws, "ref.png")
	_ = os.WriteFile(refPath, pngBytes, 0o644)

	var seenModel string
	var seenStrict bool
	proxySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		seenModel = fmt.Sprint(body["model"])
		seenStrict, _ = body["strict"].(bool)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"data":[{"b64_json":"` + pngB64 + `","mime_type":"image/png","model":"gemini-nano-banana-3"}]}`))
	}))
	defer proxySrv.Close()

	s := newServerState(proxySrv.URL, "", "", ws, "tok", false)
	res, err := s.generateImage(context.Background(), "a red dot", "", "", "1:1", "red_dot_icon", nil)
	if err != nil {
		t.Fatalf("proxy generateImage failed: %v", err)
	}
	if seenModel != "gemini-nano-banana-3" || !seenStrict {
		t.Fatalf("default model = %q strict=%v, want gemini-nano-banana-3 strict=true", seenModel, seenStrict)
	}
	if !strings.HasPrefix(fmt.Sprint(res["uri"]), "file://") || !strings.Contains(filepath.Base(fmt.Sprint(res["path"])), "red_dot_icon_") {
		t.Fatalf("expected file:// uri with sanitized ImageName, got %#v", res)
	}

	// Direct Mode fallback when proxy URL is empty (Gemini API Key path)
	directSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"candidates":[{"content":{"parts":[{"inlineData":{"mimeType":"image/png","data":"` + pngB64 + `"}}]}}]}`))
	}))
	defer directSrv.Close()

	s2 := newServerState("", "", "", ws, "tok", false)
	s2.proxy.direct.SetGeminiAPIKey("test-key")
	s2.proxy.direct.SetGeminiAPIBase(directSrv.URL)
	res2, err := s2.generateImage(context.Background(), "a blue dot", "", "", "", "blue_dot", nil)
	if err != nil {
		t.Fatalf("direct generateImage failed: %v", err)
	}
	if res2["direct"] != true || !strings.HasPrefix(fmt.Sprint(res2["uri"]), "file://") {
		t.Fatalf("unexpected direct result: %#v", res2)
	}

	// Direct CloudCode OAuth path: exact image_gen wire format + ImagePaths inlineData + 503 fallback
	t.Setenv("HOME", t.TempDir())
	t.Setenv("LITE_LS_ACCESS_TOKEN", "")
	t.Setenv("GEMINI_API_KEY", "")
	var ccModels []string
	var ccReqType, ccUA, ccRatio string
	var ccCandCount int
	var ccHasInlineData bool
	ccImgSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1internal:generateContent" {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"cloudaicompanionProject":"aicode-consumers"}`))
			return
		}
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		m := fmt.Sprint(body["model"])
		ccModels = append(ccModels, m)
		ccReqType = fmt.Sprint(body["requestType"])
		ccUA = fmt.Sprint(body["userAgent"])
		if reqMap, ok := body["request"].(map[string]any); ok {
			if gc, ok := reqMap["generationConfig"].(map[string]any); ok {
				ccCandCount = toInt(gc["candidateCount"])
				if ic, ok := gc["imageConfig"].(map[string]any); ok {
					ccRatio = fmt.Sprint(ic["aspectRatio"])
				}
			}
			if contents, ok := reqMap["contents"].([]any); ok && len(contents) > 0 {
				if c0, ok := contents[0].(map[string]any); ok {
					if parts, ok := c0["parts"].([]any); ok {
						for _, p := range parts {
							if pm, ok := p.(map[string]any); ok && pm["inlineData"] != nil {
								ccHasInlineData = true
							}
						}
					}
				}
			}
		}
		w.Header().Set("Content-Type", "application/json")
		if m == "gemini-nano-banana-3" {
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = w.Write([]byte(`{"error":{"code":503,"message":"No capacity available for model gemini-nano-banana-3 on the server","status":"UNAVAILABLE"}}`))
			return
		}
		_, _ = w.Write([]byte(`{"response":{"candidates":[{"content":{"parts":[{"inlineData":{"mimeType":"image/png","data":"` + pngB64 + `"}}]}}]}}`))
	}))
	defer ccImgSrv.Close()

	s3 := newServerState("", "", "", ws, "tok", false)
	s3.proxy.direct.SetEndpointOverride(ccImgSrv.URL)
	s3.proxy.direct.SetCredential(&oauthCred{
		AccessToken: "oauth-img-tok",
		Expiry:      time.Now().Add(time.Hour),
		ProjectID:   "aicode-consumers",
		Source:      "test",
	})
	res3, err := s3.generateImage(context.Background(), "edit kitten", "", "", "4:3", "kitten_edit", []string{refPath})
	if err != nil {
		t.Fatalf("cloudcode oauth generateImage failed: %v", err)
	}
	if len(ccModels) != 2 || ccModels[0] != "gemini-nano-banana-3" || ccModels[1] != "gemini-3.1-flash-image" {
		t.Fatalf("expected 503 fallback from nano-banana-3 to 3.1-flash-image, got %v", ccModels)
	}
	if ccReqType != "image_gen" || ccUA != "antigravity" || ccCandCount != 1 || ccRatio != "4:3" || !ccHasInlineData {
		t.Fatalf("unexpected cloudcode image_gen payload: reqType=%q ua=%q candCount=%d ratio=%q hasInline=%v", ccReqType, ccUA, ccCandCount, ccRatio, ccHasInlineData)
	}
	if res3["model"] != "gemini-3.1-flash-image" || res3["direct"] != true {
		t.Fatalf("unexpected res3: %#v", res3)
	}
}

func TestTruncateRunesUTF8Safe(t *testing.T) {
	input := "Analyze this long multi-byte UTF-8 text: Привіт світ, це перевірка обрізки заголовка чату без битих символів"
	got := truncateRunes(input, 48)
	if !strings.HasPrefix(input, got) {
		t.Fatalf("truncateRunes produced non-prefix %q from %q", got, input)
	}
	if len([]rune(got)) > 48 {
		t.Fatalf("expected <= 48 runes, got %d", len([]rune(got)))
	}
	if strings.ContainsRune(got, '\uFFFD') {
		t.Fatalf("truncateRunes introduced replacement character: %q", got)
	}
}

func TestHandleUIMissingBundleServesSetupHTMLAndJSON(t *testing.T) {
	s := newServerState("http://127.0.0.1:8000", "", "", t.TempDir(), "tok", false)

	// Browser request gets 200 OK clean setup HTML
	reqHTML := httptest.NewRequest(http.MethodGet, "/", nil)
	reqHTML.Header.Set("Accept", "text/html")
	rwHTML := httptest.NewRecorder()
	s.handleUI(rwHTML, reqHTML)
	if rwHTML.Code != http.StatusOK {
		t.Fatalf("expected 200 HTML setup page, got %d", rwHTML.Code)
	}
	if !strings.Contains(rwHTML.Body.String(), "antigravity.google/download") {
		t.Fatalf("expected antigravity.google/download link in setup page")
	}

	// API/JSON request gets 503 JSON
	reqJSON := httptest.NewRequest(http.MethodGet, "/", nil)
	reqJSON.Header.Set("Accept", "application/json")
	rwJSON := httptest.NewRecorder()
	s.handleUI(rwJSON, reqJSON)
	if rwJSON.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 JSON for missing bundle, got %d", rwJSON.Code)
	}
}

func buildSyntheticPIEELF64WithWebUI(t *testing.T, zipBytes []byte) []byte {
	t.Helper()
	shstrtab := []byte("\x00.data\x00.rela.dyn\x00.noptrdata\x00.shstrtab\x00")
	// Layout:
	// [0..64)      ELF64 header
	// [64..64+N)   dummy padding (so downloaded bytes << total file size)
	// .data        24-byte Go PIE slice header: (0, len(zip), len(zip))
	// .rela.dyn    24-byte Elf64_Rela pointing .data addr -> .noptrdata addr
	// .noptrdata   zipBytes
	// .shstrtab    shstrtab
	// section hdrs 5 * 64 bytes
	pad := bytes.Repeat([]byte{0x90}, 4096)
	dataOff := uint64(64 + len(pad))
	dataAddr := uint64(0x10000)
	dataBuf := make([]byte, 24)
	binary.LittleEndian.PutUint64(dataBuf[0:8], 0)
	binary.LittleEndian.PutUint64(dataBuf[8:16], uint64(len(zipBytes)))
	binary.LittleEndian.PutUint64(dataBuf[16:24], uint64(len(zipBytes)))

	noptrOff := dataOff + uint64(len(dataBuf))
	noptrAddr := uint64(0x20000)

	relaOff := noptrOff + uint64(len(zipBytes))
	relaBuf := make([]byte, 24)
	binary.LittleEndian.PutUint64(relaBuf[0:8], dataAddr)
	binary.LittleEndian.PutUint64(relaBuf[8:16], 8) // R_X86_64_RELATIVE
	binary.LittleEndian.PutUint64(relaBuf[16:24], noptrAddr)

	strOff := relaOff + uint64(len(relaBuf))
	shOff := strOff + uint64(len(shstrtab))

	writeSH := func(out *bytes.Buffer, nameIdx uint32, shType uint32, addr, off, size uint64) {
		var sh [64]byte
		binary.LittleEndian.PutUint32(sh[0:4], nameIdx)
		binary.LittleEndian.PutUint32(sh[4:8], shType)
		binary.LittleEndian.PutUint64(sh[16:24], addr)
		binary.LittleEndian.PutUint64(sh[24:32], off)
		binary.LittleEndian.PutUint64(sh[32:40], size)
		out.Write(sh[:])
	}

	var out bytes.Buffer
	var ehdr [64]byte
	copy(ehdr[0:4], "\x7fELF")
	ehdr[4] = 2 // ELFCLASS64
	ehdr[5] = 1 // little-endian
	binary.LittleEndian.PutUint64(ehdr[40:48], shOff)
	binary.LittleEndian.PutUint16(ehdr[58:60], 64) // e_shentsize
	binary.LittleEndian.PutUint16(ehdr[60:62], 5)  // e_shnum
	binary.LittleEndian.PutUint16(ehdr[62:64], 4)  // e_shstrndx
	out.Write(ehdr[:])
	out.Write(pad)
	out.Write(dataBuf)
	out.Write(zipBytes)
	out.Write(relaBuf)
	out.Write(shstrtab)
	writeSH(&out, 0, 0, 0, 0, 0)                                     // NULL
	writeSH(&out, 1, 1, dataAddr, dataOff, uint64(len(dataBuf)))     // .data
	writeSH(&out, 7, 4, 0, relaOff, uint64(len(relaBuf)))            // .rela.dyn
	writeSH(&out, 17, 1, noptrAddr, noptrOff, uint64(len(zipBytes))) // .noptrdata
	writeSH(&out, 28, 3, 0, strOff, uint64(len(shstrtab)))           // .shstrtab
	return out.Bytes()
}

func TestFetchRemoteWebUIRangeAndHotReload(t *testing.T) {
	var zbuf bytes.Buffer
	zw := zip.NewWriter(&zbuf)
	f1, _ := zw.Create("index.html")
	_, _ = f1.Write([]byte("<!doctype html><html><head><title>OK</title></head><body>Fetched UI</body></html>"))
	f2, _ := zw.Create("main.js")
	_, _ = f2.Write(bytes.Repeat([]byte("//ok\n"), 64))
	_ = zw.Close()

	elfBytes := buildSyntheticPIEELF64WithWebUI(t, zbuf.Bytes())
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.ServeContent(w, r, "language_server-linux-x64", time.Time{}, bytes.NewReader(elfBytes))
	}))
	defer srv.Close()

	origMin := minWebUISliceBytes
	minWebUISliceBytes = 100
	t.Cleanup(func() { minWebUISliceBytes = origMin })

	// 1. Direct fetchRemoteWebUI extracts both files using far fewer bytes than total ELF.
	outDir := filepath.Join(t.TempDir(), "web_ui_lite_ls")
	res, err := fetchRemoteWebUI(context.Background(), srv.URL, outDir)
	if err != nil {
		t.Fatalf("fetchRemoteWebUI failed: %v", err)
	}
	if res.Files != 2 {
		t.Fatalf("expected 2 files extracted, got %d", res.Files)
	}
	if res.DownloadedBytes >= int64(len(elfBytes)) {
		t.Fatalf("expected Range download (%d) < full binary (%d)", res.DownloadedBytes, len(elfBytes))
	}

	// 2. POST /api/ui/fetch hot-reloads s.uiDir so GET / immediately serves the fetched index.html.
	t.Setenv("HOME", t.TempDir())
	s := newServerState("http://127.0.0.1:8000", "", "", t.TempDir(), "tok", false)
	ts := httptest.NewServer(s.handler())
	defer ts.Close()

	resp, err := http.Post(ts.URL+"/api/ui/fetch", "application/json", strings.NewReader(fmt.Sprintf(`{"url":%q}`, srv.URL)))
	if err != nil {
		t.Fatalf("POST /api/ui/fetch failed: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 from /api/ui/fetch, got %d", resp.StatusCode)
	}

	rUI, err := http.Get(ts.URL + "/")
	if err != nil {
		t.Fatalf("GET / after hot reload failed: %v", err)
	}
	defer rUI.Body.Close()
	var body bytes.Buffer
	_, _ = body.ReadFrom(rUI.Body)
	if !strings.Contains(body.String(), "Fetched UI") || !strings.Contains(body.String(), "__APP_CONFIG__") {
		t.Fatalf("expected hot-reloaded index.html with __APP_CONFIG__, got: %s", body.String())
	}
}

func TestPermissionPresetPersistsAcrossReloadAndRestart(t *testing.T) {
	tmpHome := t.TempDir()
	t.Setenv("HOME", tmpHome)
	ws := t.TempDir()

	callRPC := func(baseURL, method string, payload map[string]any) (int, map[string]any) {
		b, _ := json.Marshal(payload)
		req, _ := http.NewRequest(http.MethodPost, baseURL+servicePrefix+"/"+method, bytes.NewReader(b))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("x-codeium-csrf-token", "tok")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("%s failed: %v", method, err)
		}
		defer resp.Body.Close()
		var out map[string]any
		_ = json.NewDecoder(resp.Body).Decode(&out)
		return resp.StatusCode, out
	}

	s1 := newServerState("http://127.0.0.1:8000", "", "", ws, "tok", false)
	ts1 := httptest.NewServer(s1.handler())
	defer ts1.Close()

	// 1. Write Turbo (permissionPreset=3) via JetboxWriteState (exact main.js flow).
	code, resp := callRPC(ts1.URL, "JetboxWriteState", map[string]any{
		"userConfig": map[string]any{
			"userSettings": map[string]any{
				"permissionPreset": 3,
			},
		},
	})
	if code != 200 || resp["ok"] != true {
		t.Fatalf("JetboxWriteState failed: %d %#v", code, resp)
	}

	// 2. JetboxReadUserConfig returns permissionPreset=3.
	code, ucResp := callRPC(ts1.URL, "JetboxReadUserConfig", map[string]any{})
	if code != 200 {
		t.Fatalf("JetboxReadUserConfig failed: %d %#v", code, ucResp)
	}
	uc, _ := ucResp["userConfig"].(map[string]any)
	us, _ := uc["userSettings"].(map[string]any)
	if toInt(us["permissionPreset"]) != 3 {
		t.Fatalf("expected permissionPreset=3 in JetboxReadUserConfig, got %#v", ucResp)
	}

	// 3. GetPermissionSettings returns top-level globalPreset=3.
	code, psResp := callRPC(ts1.URL, "GetPermissionSettings", map[string]any{})
	if code != 200 || toInt(psResp["globalPreset"]) != 3 {
		t.Fatalf("expected globalPreset=3 in GetPermissionSettings, got %d %#v", code, psResp)
	}

	// 4. Simulated browser reload: JetboxSubscribeToState initial frame contains permissionPreset=3.
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	envReq := append([]byte{0, 0, 0, 0, 2}, []byte("{}")...)
	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, ts1.URL+servicePrefix+"/JetboxSubscribeToState", bytes.NewReader(envReq))
	req.Header.Set("Content-Type", "application/connect+json")
	req.Header.Set("x-codeium-csrf-token", "tok")
	subResp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("JetboxSubscribeToState failed: %v", err)
	}
	var hdr [5]byte
	if _, err := subResp.Body.Read(hdr[:]); err != nil {
		_ = subResp.Body.Close()
		t.Fatalf("reading connect frame header failed: %v", err)
	}
	frameLen := int(binary.BigEndian.Uint32(hdr[1:5]))
	frameBody := make([]byte, frameLen)
	_, _ = subResp.Body.Read(frameBody)
	_ = subResp.Body.Close()
	if !strings.Contains(string(frameBody), `"permissionPreset":3`) {
		t.Fatalf("expected permissionPreset:3 in JetboxSubscribeToState initial frame, got %q", string(frameBody))
	}

	// 5. Simulated full server restart: brand-new serverState loads persisted state from disk.
	s2 := newServerState("http://127.0.0.1:8000", "", "", ws, "tok", false)
	ts2 := httptest.NewServer(s2.handler())
	defer ts2.Close()
	_, psResp2 := callRPC(ts2.URL, "GetPermissionSettings", map[string]any{})
	if toInt(psResp2["globalPreset"]) != 3 {
		t.Fatalf("expected globalPreset=3 after restart, got %#v", psResp2)
	}

	// 6. UpdatePermissionSettings with {"preset": 6} (AUTO) syncs back to userConfig.userSettings.
	_, updResp := callRPC(ts2.URL, "UpdatePermissionSettings", map[string]any{"preset": 6})
	if toInt(updResp["globalPreset"]) != 6 {
		t.Fatalf("expected globalPreset=6 from UpdatePermissionSettings, got %#v", updResp)
	}
	_, ucResp2 := callRPC(ts2.URL, "JetboxReadUserConfig", map[string]any{})
	uc2, _ := ucResp2["userConfig"].(map[string]any)
	us2, _ := uc2["userSettings"].(map[string]any)
	if toInt(us2["permissionPreset"]) != 6 {
		t.Fatalf("expected synced permissionPreset=6 in JetboxReadUserConfig, got %#v", ucResp2)
	}
}

func TestSearchWebGoogleGroundingAndTrawlerPriority(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv("LITE_LS_ACCESS_TOKEN", "")
	t.Setenv("GEMINI_API_KEY", "")

	var ddgHits int
	ddgSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ddgHits++
		w.Header().Set("Content-Type", "text/html")
		_, _ = w.Write([]byte(`<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fddg.example%2F1">DDG Result</a><a class="result__snippet">From DDG.</a></div>`))
	}))
	defer ddgSrv.Close()
	origDDG := webSearchHTMLURL
	webSearchHTMLURL = ddgSrv.URL
	t.Cleanup(func() { webSearchHTMLURL = origDDG })

	// 1. Proxy mode hits /api/web-search and /api/fetch-url first (DDG never called).
	var seenSearchPath, seenFetchPath string
	proxySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/web-search":
			seenSearchPath = r.URL.Path
			_, _ = w.Write([]byte(`{"source":"google_grounding","summary":"Proxy grounding summary","results":[{"title":"Go Docs","url":"https://go.dev/doc","snippet":"Official docs","source":"google_grounding"}]}`))
		case "/api/fetch-url":
			seenFetchPath = r.URL.Path
			_, _ = w.Write([]byte(`{"status":"ok","source":"google-trawler","content":"<html><head><title>Trawler Page</title></head><body><p>Hello from Trawler</p></body></html>"}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer proxySrv.Close()

	sProxy := newServerState(proxySrv.URL, "", "", t.TempDir(), "tok", false)
	sr, err := sProxy.searchWebWithGrounding(context.Background(), "go docs", "go.dev", 5)
	if err != nil {
		t.Fatalf("proxy searchWebWithGrounding failed: %v", err)
	}
	if seenSearchPath != "/api/web-search" || sr["source"] != "google_grounding" || !strings.Contains(fmt.Sprint(sr["summary"]), "Proxy grounding summary") || !strings.HasPrefix(fmt.Sprint(sr["summary"]), `The search for "go docs" returned the following summary:`) || ddgHits != 0 {
		t.Fatalf("unexpected proxy search result: path=%q ddgHits=%d res=%#v", seenSearchPath, ddgHits, sr)
	}
	pr, err := sProxy.readURLContentWithTrawler(context.Background(), "https://go.dev/doc", 4000)
	if err != nil {
		t.Fatalf("proxy readURLContentWithTrawler failed: %v", err)
	}
	if seenFetchPath != "/api/fetch-url" || pr["source"] != "google-trawler" || pr["title"] != "Trawler Page" {
		t.Fatalf("unexpected proxy trawler result: path=%q res=%#v", seenFetchPath, pr)
	}

	// 2. Direct OAuth mode hits CloudCode v1internal:generateContent and v1internal:fetchFromTrawlerCache.
	var seenReqType, seenDirectModel string
	var seenMaxImg int
	var seenTrawler bool
	ccSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1internal:generateContent":
			var body map[string]any
			_ = json.NewDecoder(r.Body).Decode(&body)
			seenReqType = fmt.Sprint(body["requestType"])
			seenDirectModel = fmt.Sprint(body["model"])
			if reqMap, ok := body["request"].(map[string]any); ok {
				if tools, ok := reqMap["tools"].([]any); ok && len(tools) > 0 {
					if t0, ok := tools[0].(map[string]any); ok {
						if gs, ok := t0["googleSearch"].(map[string]any); ok {
							if ec, ok := gs["enhancedContent"].(map[string]any); ok {
								if im, ok := ec["imageSearch"].(map[string]any); ok {
									seenMaxImg = toInt(im["maxResultCount"])
								}
							}
						}
					}
				}
			}
			const directText = "Google’s Direct OAuth summary."
			endIdx := len([]byte("Google’s Direct OAuth"))
			respJSON := fmt.Sprintf(`{"response":{"candidates":[{"content":{"parts":[{"text":%q}]},"groundingMetadata":{"groundingChunks":[{"web":{"uri":"https://go.dev/blog","title":"Go Blog"}}],"groundingSupports":[{"segment":{"endIndex":%d},"groundingChunkIndices":[0]}]}}]}}`, directText, endIdx)
			_, _ = w.Write([]byte(respJSON))
		case "/v1internal:fetchFromTrawlerCache":
			seenTrawler = true
			_, _ = w.Write([]byte(`{"content":"Direct Trawler content"}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer ccSrv.Close()

	sDirect := newServerState("", "", "", t.TempDir(), "tok", false)
	sDirect.proxy.direct.SetEndpointOverride(ccSrv.URL)
	sDirect.proxy.direct.SetCredential(&oauthCred{
		AccessToken: "direct-oauth-tok",
		Expiry:      time.Now().Add(time.Hour),
		ProjectID:   "aicode-consumers",
		Source:      "test",
	})

	dr, err := sDirect.searchWebWithGrounding(context.Background(), "go blog", "go.dev", 5)
	if err != nil {
		t.Fatalf("direct searchWebWithGrounding failed: %v", err)
	}
	directSum := fmt.Sprint(dr["summary"])
	if seenReqType != "web_search" || seenDirectModel != "gemini-3.5-flash-lite" || seenMaxImg != 5 || dr["source"] != "google_grounding" || !strings.Contains(directSum, "Google’s Direct OAuth[1] summary.") || !strings.Contains(directSum, "Sources:\n[1] [Go Blog](https://go.dev/blog)") || ddgHits != 0 {
		t.Fatalf("unexpected direct search result: reqType=%q model=%q maxImg=%d ddgHits=%d res=%#v", seenReqType, seenDirectModel, seenMaxImg, ddgHits, dr)
	}
	dpr, err := sDirect.readURLContentWithTrawler(context.Background(), "https://go.dev/blog", 4000)
	if err != nil {
		t.Fatalf("direct readURLContentWithTrawler failed: %v", err)
	}
	if !seenTrawler || dpr["source"] != "google_trawler" || dpr["content"] != "Direct Trawler content" {
		t.Fatalf("unexpected direct trawler result: seen=%v res=%#v", seenTrawler, dpr)
	}

	// 3. No proxy & no OAuth/API key falls back cleanly to DuckDuckGo.
	sOffline := newServerState("", "", "", t.TempDir(), "tok", false)
	fr, err := sOffline.searchWebWithGrounding(context.Background(), "offline query", "", 5)
	if err != nil {
		t.Fatalf("offline fallback searchWebWithGrounding failed: %v", err)
	}
	if ddgHits != 1 || fr["source"] != "duckduckgo_fallback" {
		t.Fatalf("expected duckduckgo fallback, ddgHits=%d res=%#v", ddgHits, fr)
	}
}

func TestProjectsCRUDAndPersistence(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	ws := t.TempDir()
	projDir := filepath.Join(ws, "alpha")
	_ = os.MkdirAll(projDir, 0o755)

	callRPC := func(baseURL, method string, payload map[string]any) (int, map[string]any) {
		b, _ := json.Marshal(payload)
		req, _ := http.NewRequest(http.MethodPost, baseURL+servicePrefix+"/"+method, bytes.NewReader(b))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("x-codeium-csrf-token", "tok")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("%s failed: %v", method, err)
		}
		defer resp.Body.Close()
		var out map[string]any
		_ = json.NewDecoder(resp.Body).Decode(&out)
		return resp.StatusCode, out
	}

	s1 := newServerState("http://127.0.0.1:8000", "", "", ws, "tok", false)
	ts1 := httptest.NewServer(s1.handler())
	defer ts1.Close()

	// CreateProject stores into s.projects and returns deterministic projectIds.
	code, createResp := callRPC(ts1.URL, "CreateProject", map[string]any{
		"id":   "alpha",
		"name": "Alpha",
		"path": projDir,
	})
	if code != 200 {
		t.Fatalf("CreateProject failed: %d %#v", code, createResp)
	}
	proj, _ := createResp["project"].(map[string]any)
	if proj["id"] != "alpha" || proj["name"] != "Alpha" {
		t.Fatalf("unexpected created project: %#v", createResp)
	}

	// ListProjects / ReadProjects return both default workspace project and created project.
	for _, m := range []string{"ListProjects", "ReadProjects"} {
		code, listResp := callRPC(ts1.URL, m, map[string]any{})
		if code != 200 {
			t.Fatalf("%s failed: %d %#v", m, code, listResp)
		}
		projs, _ := listResp["projects"].([]any)
		found := false
		for _, item := range projs {
			if pm, ok := item.(map[string]any); ok && pm["id"] == "alpha" {
				found = true
			}
		}
		if !found {
			t.Fatalf("%s did not include created project alpha: %#v", m, listResp)
		}
	}

	// UpdateProject updates fields in s.projects.
	code, updResp := callRPC(ts1.URL, "UpdateProject", map[string]any{
		"id":   "alpha",
		"name": "Alpha Updated",
	})
	if code != 200 {
		t.Fatalf("UpdateProject failed: %d %#v", code, updResp)
	}

	// SetWorkingDirectories persists and GetWorkingDirectories returns it.
	code, swResp := callRPC(ts1.URL, "SetWorkingDirectories", map[string]any{
		"directories": []string{ws, projDir},
	})
	if code != 200 || swResp["ok"] != true {
		t.Fatalf("SetWorkingDirectories failed: %d %#v", code, swResp)
	}

	// Wait for asynchronous disk store write to flush before restarting serverState.
	statePath := defaultStatePath()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if raw, err := os.ReadFile(statePath); err == nil && strings.Contains(string(raw), projDir) && strings.Contains(string(raw), "Alpha Updated") && strings.Contains(string(raw), "workingDirectories") {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}

	// Restart serverState against same HOME/state file.
	s2 := newServerState("http://127.0.0.1:8000", "", "", ws, "tok", false)
	ts2 := httptest.NewServer(s2.handler())
	defer ts2.Close()

	code, listResp2 := callRPC(ts2.URL, "ListProjects", map[string]any{})
	if code != 200 {
		t.Fatalf("ListProjects after restart failed: %d %#v", code, listResp2)
	}
	projs2, _ := listResp2["projects"].([]any)
	foundUpdated := false
	for _, item := range projs2 {
		if pm, ok := item.(map[string]any); ok && pm["id"] == "alpha" && pm["name"] == "Alpha Updated" {
			foundUpdated = true
		}
	}
	if !foundUpdated {
		t.Fatalf("expected persisted Alpha Updated project after restart, got %#v", listResp2)
	}

	code, wdResp := callRPC(ts2.URL, "GetWorkingDirectories", map[string]any{})
	if code != 200 {
		t.Fatalf("GetWorkingDirectories failed: %d %#v", code, wdResp)
	}
	dirs, _ := wdResp["directories"].([]any)
	if len(dirs) != 2 || fmt.Sprint(dirs[0]) != ws || fmt.Sprint(dirs[1]) != projDir {
		t.Fatalf("expected persisted working directories [%s %s], got %#v", ws, projDir, wdResp)
	}

	// DeleteProject removes alpha.
	code, _ = callRPC(ts2.URL, "DeleteProject", map[string]any{"id": "alpha"})
	if code != 200 {
		t.Fatalf("DeleteProject failed: %d", code)
	}
	_, readDeleted := callRPC(ts2.URL, "ReadProject", map[string]any{"id": "alpha"})
	if _, ok := readDeleted["project"]; ok {
		t.Fatalf("expected alpha to be deleted, got %#v", readDeleted)
	}
}

func TestPermissionPresetControlsRequiresApproval(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv("LITE_LS_REQUIRE_APPROVAL", "")

	st := newServerState("", "", "", t.TempDir(), "tok", false)

	// Unset preset defaults to false.
	if st.execCtrl.requiresApproval("run_command") {
		t.Fatalf("expected requiresApproval=false when permissionPreset is unset")
	}

	setPreset := func(val any) {
		st.mu.Lock()
		st.userConfig = deepMergeMap(st.userConfig, map[string]any{
			"userSettings": map[string]any{"permissionPreset": val},
		})
		st.mu.Unlock()
	}

	// REQUEST_REVIEW (numeric 2 and string enum) requires approval on mutating tools only.
	for _, v := range []any{2, "2", "REQUEST_REVIEW", "PERMISSION_PRESET_REQUEST_REVIEW"} {
		setPreset(v)
		if !st.execCtrl.requiresApproval("run_command") {
			t.Fatalf("expected requiresApproval=true for preset %v on run_command", v)
		}
		if st.execCtrl.requiresApproval("read_file") {
			t.Fatalf("expected requiresApproval=false for preset %v on non-mutating read_file", v)
		}
	}

	// TURBO (3) and AUTO (6) do not require approval.
	for _, v := range []any{3, "3", "TURBO", "PERMISSION_PRESET_TURBO", 6, "6", "AUTO", "PERMISSION_PRESET_AUTO"} {
		setPreset(v)
		if st.execCtrl.requiresApproval("run_command") {
			t.Fatalf("expected requiresApproval=false for preset %v on run_command", v)
		}
	}

	// Env var overrides preset in both directions.
	setPreset(3) // TURBO
	t.Setenv("LITE_LS_REQUIRE_APPROVAL", "1")
	if !st.execCtrl.requiresApproval("run_command") {
		t.Fatalf("expected LITE_LS_REQUIRE_APPROVAL=1 to override TURBO")
	}
	setPreset(2) // REQUEST_REVIEW
	t.Setenv("LITE_LS_REQUIRE_APPROVAL", "0")
	if st.execCtrl.requiresApproval("run_command") {
		t.Fatalf("expected LITE_LS_REQUIRE_APPROVAL=0 to override REQUEST_REVIEW")
	}
}

func TestProxyAutoDiscoverFromRuntimeJSONAndNanoBanana3(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)

	brokenSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = w.Write([]byte("Error: Passthrough loop detected."))
	}))
	defer brokenSrv.Close()

	goodProxy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/models" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"models": map[string]any{
				"gemini-4-neon-high":          map[string]any{"displayName": "Gemini 4 Neon High"},
				"aistudio/gemini-helium-medium": map[string]any{"displayName": "Gemini Helium (API) (Medium)"},
				"gemini-4-neon-web-medium":    map[string]any{"displayName": "Gemini 4 Neon Medium (Web)"},
				"deepseek-web/deepseek-flash": map[string]any{"displayName": "DeepSeek Flash"},
				"gemini-nano-banana-3":        map[string]any{"displayName": "Gemini Nano Banana 3"},
			},
		})
	}))
	defer goodProxy.Close()

	cfgDir := filepath.Join(home, ".config", "agy-proxy")
	if err := os.MkdirAll(cfgDir, 0o755); err != nil {
		t.Fatalf("mkdir cfgDir failed: %v", err)
	}
	rtBytes, _ := json.Marshal(map[string]any{"url": goodProxy.URL, "port": 8082})
	if err := os.WriteFile(filepath.Join(cfgDir, "runtime.json"), rtBytes, 0o600); err != nil {
		t.Fatalf("write runtime.json failed: %v", err)
	}

	pc := newProxyClient(brokenSrv.URL, "")
	pc.SetAutoDiscover(true)

	models, err := pc.ListModelsForce(context.Background(), true)
	if err != nil {
		t.Fatalf("ListModelsForce failed: %v", err)
	}
	if pc.GetBaseURL() != goodProxy.URL {
		t.Fatalf("expected BaseURL to auto-switch to %s, got %s", goodProxy.URL, pc.GetBaseURL())
	}
	if len(models) != 5 {
		t.Fatalf("expected 5 models from discovered proxy, got %d: %#v", len(models), models)
	}

	catalog, _ := buildCascadeModelConfigDataWithMode(models, true)
	cfgs, _ := catalog["clientModelConfigs"].([]map[string]any)
	separators := map[string]bool{}
	hasNanoBanana := false
	for _, c := range cfgs {
		mid, _ := c["modelId"].(string)
		lbl, _ := c["label"].(string)
		if strings.HasPrefix(mid, "sep-") {
			separators[mid] = true
		}
		if mid == "gemini-nano-banana-3" || strings.Contains(lbl, "Nano Banana 3") {
			hasNanoBanana = true
		}
	}
	for _, wantSep := range []string{"sep-google-ai-studio", "sep-web", "sep-external-ai", "sep-image-generation"} {
		if !separators[wantSep] {
			t.Fatalf("expected separator %q in clientModelConfigs, got separators=%#v cfgs=%#v", wantSep, separators, cfgs)
		}
	}
	if !hasNanoBanana {
		t.Fatalf("expected Gemini Nano Banana 3 (Image) in clientModelConfigs, got cfgs=%#v", cfgs)
	}
}

func TestStreamChatDirectFallbackSkipsForeignServer(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("LITE_LS_ACCESS_TOKEN", "")
	t.Setenv("GEMINI_API_KEY", "")

	chatHits := 0
	foreignSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/chat/completions" {
			chatHits++
		}
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = w.Write([]byte("Error: Passthrough loop detected."))
	}))
	defer foreignSrv.Close()

	pc := newProxyClient(foreignSrv.URL, "")
	pc.SetAutoDiscover(true)
	pc.setMode("direct")

	_, _, _, err := pc.streamChatOnce(context.Background(), "gemini-4-neon-high", []map[string]any{
		{"role": "user", "content": "hi"},
	}, nil, nil)
	if err == nil {
		t.Fatalf("expected error without direct credentials or proxy")
	}
	if chatHits != 0 {
		t.Fatalf("expected foreign server /v1/chat/completions not to be hit in direct mode, got %d hits", chatHits)
	}
}

func TestSummaryTimestampsAndStepMetadataParity(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	s := newServerState("http://127.0.0.1:1", "", "", t.TempDir(), "tok", false)
	t1 := time.Date(2026, 12, 28, 10, 0, 0, 0, time.UTC)
	t2 := t1.Add(2 * time.Minute)
	s.mu.Lock()
	s.trajs["cid-old"] = &trajRec{
		CascadeID: "cid-old",
		Title:     "Older Chat",
		Status:    "CASCADE_RUN_STATUS_IDLE",
		CreatedAt: t1,
		UpdatedAt: t1,
		Steps: []stepRec{
			{Index: 0, Role: "user", StepType: "CORTEX_STEP_TYPE_USER_INPUT", Content: "hi", CreatedAt: t1},
		},
	}
	s.trajs["cid-new"] = &trajRec{
		CascadeID:     "cid-new",
		Title:         "Newer Chat",
		Status:        "CASCADE_RUN_STATUS_RUNNING",
		CreatedAt:     t2,
		UpdatedAt:     t2,
		TurnStartedAt: t2,
		CurrentExecID: "exec-1234",
		Steps: []stepRec{
			{Index: 0, Role: "user", StepType: "CORTEX_STEP_TYPE_USER_INPUT", Content: "1+2", CreatedAt: t2, Metadata: map[string]any{"executionId": "exec-1234"}},
		},
	}
	s.mu.Unlock()

	ts := httptest.NewServer(s.handler())
	defer ts.Close()

	req, _ := http.NewRequest(http.MethodPost, ts.URL+servicePrefix+"/GetAllCascadeTrajectories", bytes.NewReader([]byte("{}")))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("x-codeium-csrf-token", "tok")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("GetAllCascadeTrajectories failed: %v", err)
	}
	defer resp.Body.Close()
	var body map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&body)
	sums, _ := body["trajectorySummaries"].(map[string]any)
	newSum, _ := sums["cid-new"].(map[string]any)
	for _, k := range []string{"createdTime", "lastModifiedTime", "lastUserInputTime"} {
		if v, _ := newSum[k].(string); v == "" {
			t.Fatalf("expected non-empty %s in summary, got %#v", k, newSum)
		}
	}
	tm, _ := newSum["trajectoryMetadata"].(map[string]any)
	if v, _ := tm["createdAt"].(string); v == "" {
		t.Fatalf("expected trajectoryMetadata.createdAt in summary, got %#v", newSum)
	}
	trajs, _ := body["trajectories"].([]any)
	if len(trajs) != 2 || trajs[0].(map[string]any)["cascadeId"] != "cid-new" {
		t.Fatalf("expected newest trajectory first, got %#v", trajs)
	}

	upd := s.buildStateUpdate("cid-new", "CASCADE_RUN_STATUS_RUNNING", false, "", "thinking...")
	uObj := upd["update"].(map[string]any)
	mtu := uObj["mainTrajectoryUpdate"].(map[string]any)
	su := mtu["stepsUpdate"].(map[string]any)
	steps := su["steps"].([]any)
	if len(steps) != 2 {
		t.Fatalf("expected 2 steps (user + live thinking), got %d", len(steps))
	}
	live := steps[1].(map[string]any)
	if live["status"] != "CORTEX_STEP_STATUS_GENERATING" {
		t.Fatalf("expected GENERATING status for live thinking step, got %#v", live["status"])
	}
	meta := live["metadata"].(map[string]any)
	info := meta["sourceTrajectoryStepInfo"].(map[string]any)
	if toInt(info["stepIndex"]) != 1 || info["trajectoryId"] != "cid-new" {
		t.Fatalf("unexpected sourceTrajectoryStepInfo: %#v", info)
	}
	if meta["viewableAt"] == "" || meta["createdAt"] == "" || meta["executionId"] != "exec-1234" {
		t.Fatalf("missing required metadata fields: %#v", meta)
	}

	if got := baseDisplayName("Gemini 3.5 Flash Lite — Thinking No Thinking (AI Studio)", "off"); got != "Gemini 3.5 Flash Lite (AI Studio)" {
		t.Fatalf("unexpected cleaned baseDisplayName: %q", got)
	}
}

func TestStartCascadeRespectsClientIDAndNoDuplicates(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	mockProxy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/models":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"models": map[string]any{"gemini-4-neon-high": map[string]any{"displayName": "Gemini 4 Neon High"}},
			})
		case "/v1/chat/completions":
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"3\"}}]}\n\ndata: [DONE]\n\n"))
		default:
			http.NotFound(w, r)
		}
	}))
	defer mockProxy.Close()

	s := newServerState(mockProxy.URL, "", "", t.TempDir(), "tok", false)
	ts := httptest.NewServer(s.handler())
	defer ts.Close()

	callRPC := func(method string, payload map[string]any) (int, map[string]any) {
		b, _ := json.Marshal(payload)
		req, _ := http.NewRequest(http.MethodPost, ts.URL+servicePrefix+"/"+method, bytes.NewReader(b))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("x-codeium-csrf-token", "tok")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("%s failed: %v", method, err)
		}
		defer resp.Body.Close()
		var out map[string]any
		_ = json.NewDecoder(resp.Body).Decode(&out)
		return resp.StatusCode, out
	}

	const clientCID = "23503407-fb69-4f01-b468-aac190ba7d78"
	code, startResp := callRPC("StartCascade", map[string]any{"cascadeId": clientCID})
	if code != 200 || startResp["cascadeId"] != clientCID {
		t.Fatalf("expected StartCascade to keep client cascadeId %s, got %d %#v", clientCID, code, startResp)
	}

	_, _ = callRPC("JetboxWriteSummary", map[string]any{
		"cascadeId": clientCID,
		"summary":   map[string]any{"summary": "1+2"},
	})
	code, sendResp := callRPC("SendUserCascadeMessage", map[string]any{
		"cascadeId": clientCID,
		"items":     []any{map[string]any{"text": "1+2"}},
	})
	if code != 200 || sendResp["cascadeId"] != clientCID {
		t.Fatalf("SendUserCascadeMessage failed: %d %#v", code, sendResp)
	}

	_, listBefore := callRPC("GetAllCascadeTrajectories", map[string]any{})
	trajs, _ := listBefore["trajectories"].([]any)
	if len(trajs) != 1 {
		t.Fatalf("expected exactly 1 trajectory (no go-* duplicate), got %d: %#v", len(trajs), trajs)
	}
	sumsBefore, _ := listBefore["trajectorySummaries"].(map[string]any)
	modBefore := sumsBefore[clientCID].(map[string]any)["lastModifiedTime"].(string)

	// Wait briefly so any erroneous timestamp bump would be observable.
	time.Sleep(15 * time.Millisecond)

	code, _ = callRPC("UpdateConversationAnnotations", map[string]any{
		"cascadeIds": []string{clientCID},
		"annotations": map[string]any{
			"lastUserViewTime": "2026-12-28T21:15:00Z",
			"markedAsUnread":   false,
		},
	})
	if code != 200 {
		t.Fatalf("UpdateConversationAnnotations failed: %d", code)
	}

	_, listAfter := callRPC("GetAllCascadeTrajectories", map[string]any{})
	sumsAfter, _ := listAfter["trajectorySummaries"].(map[string]any)
	entry := sumsAfter[clientCID].(map[string]any)
	if entry["lastModifiedTime"].(string) != modBefore {
		t.Fatalf("expected lastModifiedTime unchanged on view annotation update: before=%s after=%s", modBefore, entry["lastModifiedTime"])
	}
	ann, _ := entry["annotations"].(map[string]any)
	if ann["lastUserViewTime"] != "2026-12-28T21:15:00Z" || ann["markedAsUnread"] != false {
		t.Fatalf("expected persisted annotations, got %#v", ann)
	}
}

func TestOriginalAntigravityHistoryAutoLoadAndFreshOptOut(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("LITE_LS_FRESH_HISTORY", "")
	t.Setenv("LITE_LS_STATE_FILE", filepath.Join(home, "custom_state.json"))

	const agyCID = "11111111-2222-3333-4444-555555555555"
	logDir := filepath.Join(home, ".gemini", "antigravity", "brain", agyCID, ".system_generated", "logs")
	if err := os.MkdirAll(logDir, 0o755); err != nil {
		t.Fatalf("mkdir logDir: %v", err)
	}
	txPath := filepath.Join(logDir, "transcript.jsonl")
	txContent := strings.Join([]string{
		`{"step_index":0,"type":"USER_INPUT","created_at":"2026-12-28T10:00:00Z","content":"<USER_REQUEST>\nHello original history\n</USER_REQUEST>\n<ADDITIONAL_METADATA>ignored</ADDITIONAL_METADATA>"}`,
		`{"step_index":1,"type":"PLANNER_RESPONSE","created_at":"2026-12-28T10:00:05Z","model":"gemini-4-neon-high","thinking":"Checking history","content":"Hi from original Antigravity!"}`,
	}, "\n") + "\n"
	if err := os.WriteFile(txPath, []byte(txContent), 0o600); err != nil {
		t.Fatalf("write transcript: %v", err)
	}

	// 1. Default mode auto-loads original Antigravity history lazily.
	s1 := newServerState("http://127.0.0.1:1", "", "", t.TempDir(), "tok", false)
	ts1 := httptest.NewServer(s1.handler())
	defer ts1.Close()

	callRPC := func(base, method string, payload map[string]any) (int, map[string]any) {
		b, _ := json.Marshal(payload)
		req, _ := http.NewRequest(http.MethodPost, base+servicePrefix+"/"+method, bytes.NewReader(b))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("x-codeium-csrf-token", "tok")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("%s failed: %v", method, err)
		}
		defer resp.Body.Close()
		var out map[string]any
		_ = json.NewDecoder(resp.Body).Decode(&out)
		return resp.StatusCode, out
	}

	_, listResp := callRPC(ts1.URL, "GetAllCascadeTrajectories", map[string]any{})
	sums, _ := listResp["trajectorySummaries"].(map[string]any)
	entry, ok := sums[agyCID].(map[string]any)
	if !ok {
		t.Fatalf("expected original chat %s to appear automatically, got %#v", agyCID, sums)
	}
	if entry["summary"] != "Hello original history" {
		t.Fatalf("unexpected imported summary title: %#v", entry["summary"])
	}

	// Lazy step loading parses USER_REQUEST cleanly and keeps thinking/model.
	_, trajResp := callRPC(ts1.URL, "GetCascadeTrajectory", map[string]any{"cascadeId": agyCID})
	trajObj, _ := trajResp["trajectory"].(map[string]any)
	steps, _ := trajObj["steps"].([]any)
	if len(steps) != 2 {
		t.Fatalf("expected 2 lazily loaded steps, got %d: %#v", len(steps), steps)
	}
	if steps[0].(map[string]any)["content"] != "Hello original history" {
		t.Fatalf("expected stripped USER_REQUEST text, got %#v", steps[0])
	}
	if steps[1].(map[string]any)["content"] != "Hi from original Antigravity!" {
		t.Fatalf("unexpected assistant step content: %#v", steps[1])
	}

	// Deleting hides it persistently without touching original transcript.jsonl.
	_, _ = callRPC(ts1.URL, "DeleteCascadeTrajectory", map[string]any{"cascadeId": agyCID})
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if b, err := os.ReadFile(defaultStatePath()); err == nil && strings.Contains(string(b), agyCID) {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if _, err := os.Stat(txPath); err != nil {
		t.Fatalf("original transcript.jsonl must remain untouched: %v", err)
	}

	s2 := newServerState("http://127.0.0.1:1", "", "", t.TempDir(), "tok", false)
	ts2 := httptest.NewServer(s2.handler())
	defer ts2.Close()
	_, listAfterDel := callRPC(ts2.URL, "GetAllCascadeTrajectories", map[string]any{})
	if _, stillThere := listAfterDel["trajectorySummaries"].(map[string]any)[agyCID]; stillThere {
		t.Fatalf("expected deleted imported chat %s to stay hidden after restart", agyCID)
	}

	// 2. Fresh history opt-out ignores original ~/.gemini/antigravity history.
	t.Setenv("LITE_LS_FRESH_HISTORY", "1")
	t.Setenv("LITE_LS_STATE_FILE", filepath.Join(home, "fresh_state.json"))
	sFresh := newServerState("http://127.0.0.1:1", "", "", t.TempDir(), "tok", false)
	tsFresh := httptest.NewServer(sFresh.handler())
	defer tsFresh.Close()
	_, listFresh := callRPC(tsFresh.URL, "GetAllCascadeTrajectories", map[string]any{})
	if _, found := listFresh["trajectorySummaries"].(map[string]any)[agyCID]; found {
		t.Fatalf("expected fresh-history mode to skip original Antigravity chat %s", agyCID)
	}
}

func TestTwoWayNativeAntigravitySQLiteSync(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("LITE_LS_FRESH_HISTORY", "")
	statePath := filepath.Join(home, "lite_state.json")
	t.Setenv("LITE_LS_STATE_FILE", statePath)

	mockProxy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/models":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"models": map[string]any{"gemini-4-neon-high": map[string]any{"displayName": "Gemini 4 Neon High"}},
			})
		case "/v1/chat/completions":
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: {\"choices\":[{\"delta\":{\"reasoning_content\":\"computing...\"}}]}\n\ndata: {\"choices\":[{\"delta\":{\"content\":\"3\"}}]}\n\ndata: [DONE]\n\n"))
		default:
			http.NotFound(w, r)
		}
	}))
	defer mockProxy.Close()

	s1 := newServerState(mockProxy.URL, "", "", t.TempDir(), "tok", false)
	ts1 := httptest.NewServer(s1.handler())
	defer ts1.Close()

	callRPC := func(base, method string, payload map[string]any) (int, map[string]any) {
		b, _ := json.Marshal(payload)
		req, _ := http.NewRequest(http.MethodPost, base+servicePrefix+"/"+method, bytes.NewReader(b))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("x-codeium-csrf-token", "tok")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("%s failed: %v", method, err)
		}
		defer resp.Body.Close()
		var out map[string]any
		_ = json.NewDecoder(resp.Body).Decode(&out)
		return resp.StatusCode, out
	}

	const cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
	code, _ := callRPC(ts1.URL, "StartCascade", map[string]any{"cascadeId": cid})
	if code != 200 {
		t.Fatalf("StartCascade failed: %d", code)
	}
	code, _ = callRPC(ts1.URL, "SendUserCascadeMessage", map[string]any{
		"cascadeId": cid,
		"items":     []any{map[string]any{"text": "1+2"}},
	})
	if code != 200 {
		t.Fatalf("SendUserCascadeMessage failed: %d", code)
	}
	// Run sync synchronously to verify all native files deterministically.
	s1.syncTrajectoryToAgy(cid)

	agyRoot := filepath.Join(home, ".gemini", "antigravity")
	convDB := filepath.Join(agyRoot, "conversations", cid+".db")
	sumDB := filepath.Join(agyRoot, "conversation_summaries.db")
	pbPath := filepath.Join(agyRoot, "agyhub_summaries_proto.pb")
	txPath := filepath.Join(agyRoot, "brain", cid, ".system_generated", "logs", "transcript.jsonl")

	for _, p := range []string{convDB, sumDB, pbPath, txPath} {
		if _, err := os.Stat(p); err != nil {
			t.Fatalf("expected native Antigravity file %s to exist: %v", p, err)
		}
	}
	pbBytes, _ := os.ReadFile(pbPath)
	if !bytes.Contains(pbBytes, []byte(cid)) {
		t.Fatalf("expected agyhub_summaries_proto.pb to contain %s", cid)
	}

	// Simulate switching away from lite_ls state & removing transcript.jsonl:
	// reload purely from native SQLite DBs!
	_ = os.Remove(statePath)
	_ = os.Remove(txPath)

	s2 := newServerState(mockProxy.URL, "", "", t.TempDir(), "tok", false)
	ts2 := httptest.NewServer(s2.handler())
	defer ts2.Close()

	_, trajResp := callRPC(ts2.URL, "GetCascadeTrajectory", map[string]any{"cascadeId": cid})
	trajObj, _ := trajResp["trajectory"].(map[string]any)
	steps, _ := trajObj["steps"].([]any)
	if len(steps) != 2 {
		t.Fatalf("expected 2 steps decoded from native SQLite DB, got %d: %#v", len(steps), steps)
	}
	if steps[0].(map[string]any)["content"] != "1+2" {
		t.Fatalf("unexpected decoded user step: %#v", steps[0])
	}
	aStep := steps[1].(map[string]any)
	if aStep["content"] != "3" {
		t.Fatalf("unexpected decoded assistant step: %#v", aStep)
	}
	if aStep["metadata"].(map[string]any)["thinking"] != "computing..." {
		t.Fatalf("expected thinking preserved in protobuf round-trip, got %#v", aStep["metadata"])
	}

	// Send second message and confirm append-safe sync results in 4 steps.
	code, _ = callRPC(ts2.URL, "SendUserCascadeMessage", map[string]any{
		"cascadeId": cid,
		"items":     []any{map[string]any{"text": "2+2"}},
	})
	if code != 200 {
		t.Fatalf("second SendUserCascadeMessage failed: %d", code)
	}
	s2.syncTrajectoryToAgy(cid)

	dbSteps := loadAntigravityStepsFromDB(cid)
	if len(dbSteps) != 4 {
		t.Fatalf("expected 4 appended steps in native SQLite DB, got %d: %#v", len(dbSteps), dbSteps)
	}

	// Delete removes from native SQLite DB as well.
	if err := deleteTrajectoryFromAntigravityDB(cid); err != nil {
		t.Fatalf("deleteTrajectoryFromAntigravityDB failed: %v", err)
	}
	if _, err := os.Stat(convDB); !os.IsNotExist(err) {
		t.Fatalf("expected %s to be deleted", convDB)
	}

	// Fresh-history mode must not touch ~/.gemini/antigravity.
	freshHome := t.TempDir()
	t.Setenv("HOME", freshHome)
	t.Setenv("LITE_LS_FRESH_HISTORY", "1")
	t.Setenv("LITE_LS_STATE_FILE", filepath.Join(freshHome, "fresh.json"))
	sFresh := newServerState(mockProxy.URL, "", "", t.TempDir(), "tok", false)
	sFresh.syncTrajectoryToAgy("fresh-cid")
	if _, err := os.Stat(filepath.Join(freshHome, ".gemini", "antigravity")); !os.IsNotExist(err) {
		t.Fatalf("expected fresh-history mode not to create ~/.gemini/antigravity")
	}
}

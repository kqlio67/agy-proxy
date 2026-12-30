package main

import (
	"archive/zip"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestMCPConfigParsingAndHTTPTransport(t *testing.T) {
	raw := []byte(`{"mcpServers":{"demo":{"command":"echo","args":["hi"],"env":{"A":"1"}},"web":{"url":"http://127.0.0.1:9/mcp","transport":"http","disabled":true}}}`)
	cfgs := parseMCPConfigFile(raw)
	if len(cfgs) != 2 {
		t.Fatalf("expected 2 configs, got %d", len(cfgs))
	}

	// Mock Streamable-HTTP MCP server returning SSE frame and Mcp-Session-Id.
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req map[string]any
		_ = json.NewDecoder(r.Body).Decode(&req)
		method, _ := req["method"].(string)
		id := req["id"]
		w.Header().Set("Mcp-Session-Id", "sess-test-123")
		if method == "notifications/initialized" {
			w.WriteHeader(http.StatusAccepted)
			return
		}
		var result map[string]any
		switch method {
		case "initialize":
			result = map[string]any{"protocolVersion": "2024-11-05"}
		case "tools/list":
			result = map[string]any{"tools": []any{map[string]any{"name": "ping", "description": "pong"}}}
		case "resources/list":
			result = map[string]any{"resources": []any{map[string]any{"uri": "file:///a.txt", "name": "a"}}}
		case "prompts/list":
			result = map[string]any{"prompts": []any{map[string]any{"name": "review"}}}
		case "tools/call":
			result = map[string]any{"content": []any{map[string]any{"type": "text", "text": "ok"}}}
		}
		payload, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": id, "result": result})
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte("event: message\ndata: " + string(payload) + "\n\n"))
	}))
	defer srv.Close()

	mm := newMcpManager()
	mm.add(mcpServerConfig{Name: "mock", URL: srv.URL, Transport: "http", Enabled: true})
	mm.refresh(context.Background())
	defer mm.closeAll()

	schemas := mm.toolSchemas()
	if len(schemas) != 1 {
		t.Fatalf("expected 1 MCP tool schema, got %d", len(schemas))
	}
	res, err := mm.listResources(context.Background(), "mock")
	if err != nil || len(res) != 1 {
		t.Fatalf("listResources failed: res=%v err=%v", res, err)
	}
	prompts, err := mm.listPrompts(context.Background(), "mock")
	if err != nil || len(prompts) != 1 {
		t.Fatalf("listPrompts failed: prompts=%v err=%v", prompts, err)
	}
}

func TestSubagentsAndSwarmBasics(t *testing.T) {
	st := newServerState("", "", "", t.TempDir(), "", false)
	defer st.subagents.closeAll()

	out, ok := st.subagents.execTool(context.Background(), "define_subagent", `{"name":"auditor","systemPrompt":"audit code","enableWriteTools":false}`)
	if !ok || !strings.Contains(out, `"ok":true`) {
		t.Fatalf("define_subagent failed: %s", out)
	}

	out, ok = st.subagents.execTool(context.Background(), "swarm", `{"action":"title","title":"Parallel Check"}`)
	if !ok || !strings.Contains(out, "Parallel Check") {
		t.Fatalf("swarm title failed: %s", out)
	}
	out, ok = st.subagents.execTool(context.Background(), "swarm", `{"action":"post","name":"coordinator","brief":"hello @worker-1"}`)
	if !ok || !strings.Contains(out, "worker-1") {
		t.Fatalf("swarm post failed: %s", out)
	}
	status := st.subagents.swarmStatus()
	if status["title"] != "Parallel Check" {
		t.Fatalf("unexpected swarm title: %v", status["title"])
	}

	// Verify compaction shrinks large intermediate history.
	msgs := []map[string]any{{"role": "system", "content": "sys"}, {"role": "user", "content": "start"}}
	for i := 0; i < 20; i++ {
		msgs = append(msgs, map[string]any{"role": "assistant", "content": strings.Repeat("x", 1000)})
	}
	comp := compactMessages(msgs, 5000)
	if len(comp) >= len(msgs) {
		t.Fatalf("expected compactMessages to shrink %d -> smaller, got %d", len(msgs), len(comp))
	}
}

func TestAutocompleteCacheAndHelpers(t *testing.T) {
	st := newServerState("", "", "", t.TempDir(), "", false)
	am := st.autocomplete
	key := fimCacheKey("m", "go", "func foo()", "{}")
	am.putCache(key, " return 1")
	got, ok := am.getCache(key)
	if !ok || got != " return 1" {
		t.Fatalf("expected cache hit, got %q (%v)", got, ok)
	}
	if stripCodeFences("```go\nfmt.Println()\n```") != "fmt.Println()" {
		t.Fatalf("stripCodeFences failed")
	}
	code, resp, handled := am.handleRPC(context.Background(), "AcceptCompletion", nil)
	if !handled || code != 200 || resp["accepted"].(int64) != 1 {
		t.Fatalf("AcceptCompletion RPC failed: code=%d resp=%v", code, resp)
	}
}

func TestSemanticIndexAndOutline(t *testing.T) {
	ws := t.TempDir()
	goSrc := "package demo\n\ntype TokenBucket struct{}\n\nfunc RefillBucket(tb *TokenBucket) int { return 42 }\n"
	pySrc := "class RateLimiter:\n    pass\n\ndef check_quota(user):\n    return True\n"
	tsSrc := "export interface AuthState { ok: boolean }\nexport function refreshToken() { return true }\n"
	_ = os.WriteFile(filepath.Join(ws, "bucket.go"), []byte(goSrc), 0o644)
	_ = os.WriteFile(filepath.Join(ws, "limiter.py"), []byte(pySrc), 0o644)
	_ = os.WriteFile(filepath.Join(ws, "auth.ts"), []byte(tsSrc), 0o644)

	si := newSemanticIndex(ws)
	si.refresh(ws)

	hits := si.search("RefillBucket token", 5)
	if len(hits) == 0 || hits[0].Path != "bucket.go" {
		t.Fatalf("expected bucket.go top hit, got %+v", hits)
	}
	goSyms, err := si.fileOutline(ws, "bucket.go")
	if err != nil || len(goSyms) < 2 {
		t.Fatalf("expected >=2 Go symbols, got %+v err=%v", goSyms, err)
	}
	pySyms, err := si.fileOutline(ws, "limiter.py")
	if err != nil || len(pySyms) != 2 {
		t.Fatalf("expected 2 Python symbols, got %+v err=%v", pySyms, err)
	}
	tsSyms, err := si.fileOutline(ws, "auth.ts")
	if err != nil || len(tsSyms) != 2 {
		t.Fatalf("expected 2 TS symbols, got %+v err=%v", tsSyms, err)
	}
}

func TestDesktopDisableAndState(t *testing.T) {
	t.Setenv("AGY_DESKTOP", "0")
	dm := newDesktopManager()
	st := dm.state()
	if st["enabled"] != false || st["available"] != false {
		t.Fatalf("expected disabled desktop state, got %+v", st)
	}
	if len(dm.toolSchemas()) != 0 {
		t.Fatalf("expected no desktop tool schemas when AGY_DESKTOP=0")
	}
}

func TestBrowserStreamHubPubSub(t *testing.T) {
	hub := newBrowserStreamHub(nil)
	defer hub.closeAll()
	ch := hub.subscribe(5)
	if hub.subscriberCount() != 1 {
		t.Fatalf("expected 1 subscriber, got %d", hub.subscriberCount())
	}
	hub.broadcast([]byte("jpegdata"))
	select {
	case got := <-ch:
		if string(got) != "jpegdata" {
			t.Fatalf("unexpected frame: %q", got)
		}
	case <-time.After(time.Second):
		t.Fatalf("timed out waiting for broadcast frame")
	}
	hub.unsubscribe(ch)
	if hub.subscriberCount() != 0 {
		t.Fatalf("expected 0 subscribers after unsubscribe")
	}
	code, resp, ok := hub.handleRPC("NegotiateBrowserWebRTC")
	if !ok || code != 200 || resp["fallback"] != "ws" {
		t.Fatalf("NegotiateBrowserWebRTC failed: %d %v", code, resp)
	}
}

func TestVoiceRecordingsAndNarration(t *testing.T) {
	st := newServerState("", "", "", t.TempDir(), "", false)
	vm := st.voice
	vm.storeDir = t.TempDir()

	rec, err := vm.saveRecording("test.wav", ".wav", []byte("RIFFmock"))
	if err != nil {
		t.Fatalf("saveRecording failed: %v", err)
	}
	recs, total := vm.listRecordings()
	if len(recs) != 1 || total != 8 {
		t.Fatalf("unexpected recordings list: %+v total=%d", recs, total)
	}
	if !vm.deleteRecording(rec.ID) {
		t.Fatalf("deleteRecording returned false")
	}

	_, startResp, ok := vm.handleRPC(context.Background(), "StartNarration", map[string]any{"cascadeId": "c1"})
	if !ok || startResp["sessionId"] == "" {
		t.Fatalf("StartNarration failed: %+v", startResp)
	}
	sid := startResp["sessionId"].(string)
	_, turnResp, ok := vm.handleRPC(context.Background(), "SendNarrationTurn", map[string]any{"sessionId": sid, "text": "hello"})
	if !ok || turnResp["turnCount"] != 1 {
		t.Fatalf("SendNarrationTurn failed: %+v", turnResp)
	}
	_, endResp, ok := vm.handleRPC(context.Background(), "EndNarration", map[string]any{"sessionId": sid})
	if !ok || endResp["ok"] != true {
		t.Fatalf("EndNarration failed: %+v", endResp)
	}
}

func TestOfficeDocxExtraction(t *testing.T) {
	ws := t.TempDir()
	docxPath := filepath.Join(ws, "sample.docx")
	f, err := os.Create(docxPath)
	if err != nil {
		t.Fatal(err)
	}
	zw := zip.NewWriter(f)
	w, err := zw.Create("word/document.xml")
	if err != nil {
		t.Fatal(err)
	}
	_, _ = w.Write([]byte(`<w:document><w:body><w:p><w:r><w:t>Hello World</w:t></w:r></w:p></w:body></w:document>`))
	_ = zw.Close()
	_ = f.Close()

	res, err := parseDocumentFile(context.Background(), ws, "sample.docx", 0, 0)
	if err != nil {
		t.Fatalf("parseDocumentFile failed: %v", err)
	}
	if !strings.Contains(res["text"].(string), "Hello World") {
		t.Fatalf("expected Hello World in docx text, got %q", res["text"])
	}
}

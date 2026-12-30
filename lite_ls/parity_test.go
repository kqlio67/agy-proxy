package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func postJSONRPC(t *testing.T, url string, headers map[string]string, body map[string]any) (int, map[string]any) {
	t.Helper()
	raw, err := json.Marshal(body)
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	req, err := http.NewRequest(http.MethodPost, url, bytes.NewReader(raw))
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	req.Header.Set("Content-Type", "application/json")
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("do request %s: %v", url, err)
	}
	defer resp.Body.Close()
	out := map[string]any{}
	_ = json.NewDecoder(resp.Body).Decode(&out)
	return resp.StatusCode, out
}

func TestParityAuthCORSAndBootstrapBurn(t *testing.T) {
	s := newServerState("http://127.0.0.1:9999", "", "", t.TempDir(), "secret-csrf", true)
	ts := httptest.NewServer(s.handler())
	defer ts.Close()

	// Cross-origin request from untrusted origin must be rejected when not remote_accessible.
	req, _ := http.NewRequest(http.MethodGet, ts.URL+"/healthz", nil)
	req.Header.Set("Origin", "https://evil.example.com")
	r, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("healthz cors check: %v", err)
	}
	r.Body.Close()
	if r.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 for untrusted origin, got %d", r.StatusCode)
	}

	// Loopback origin is allowed.
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/healthz", nil)
	req.Header.Set("Origin", "http://127.0.0.1:3000")
	r, err = http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("healthz loopback cors: %v", err)
	}
	r.Body.Close()
	if r.StatusCode != http.StatusOK || r.Header.Get("Access-Control-Allow-Origin") != "http://127.0.0.1:3000" {
		t.Fatalf("expected loopback CORS echo, got status=%d acao=%q", r.StatusCode, r.Header.Get("Access-Control-Allow-Origin"))
	}

	// Mint with x-antigravity-csrf-token.
	code, mint := postJSONRPC(t, ts.URL+"/auth/mint", map[string]string{"x-antigravity-csrf-token": "secret-csrf"}, map[string]any{})
	if code != 200 {
		t.Fatalf("mint with x-antigravity-csrf-token failed: %d %v", code, mint)
	}
	bt, _ := mint["bootstrapToken"].(string)
	if bt == "" {
		t.Fatalf("empty bootstrapToken")
	}

	// Exchange once -> 200, second exchange -> 403 (burned).
	code, ex := postJSONRPC(t, ts.URL+"/auth", nil, map[string]any{"bootstrapToken": bt})
	if code != 200 || ex["sessionToken"] == "" {
		t.Fatalf("first exchange failed: %d %v", code, ex)
	}
	code, _ = postJSONRPC(t, ts.URL+"/auth", nil, map[string]any{"bootstrapToken": bt})
	if code != http.StatusForbidden {
		t.Fatalf("expected burned bootstrapToken to return 403, got %d", code)
	}

	// X-Codeium-UI-Token is accepted.
	code, _ = postJSONRPC(t, ts.URL+servicePrefix+"/GetCapabilities", map[string]string{"X-Codeium-UI-Token": "secret-csrf"}, map[string]any{})
	if code != 200 {
		t.Fatalf("X-Codeium-UI-Token rejected: %d", code)
	}
}

func TestParityStaticArtifactsTraversal(t *testing.T) {
	ws := t.TempDir()
	artDir := filepath.Join(ws, ".artifacts")
	if err := os.MkdirAll(artDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(artDir, "hello.txt"), []byte("ok-artifact"), 0o644); err != nil {
		t.Fatal(err)
	}
	s := newServerState("http://127.0.0.1:9999", "", "", ws, "test-csrf", false)
	ts := httptest.NewServer(s.handler())
	defer ts.Close()

	resp, err := http.Get(ts.URL + "/static/artifacts/hello.txt")
	if err != nil {
		t.Fatal(err)
	}
	b, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != 200 || string(b) != "ok-artifact" {
		t.Fatalf("expected 200 ok-artifact, got %d %q", resp.StatusCode, string(b))
	}

	resp, err = http.Get(ts.URL + "/static/artifacts/..%2f..%2fetc%2fpasswd")
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("expected 404 on traversal, got %d", resp.StatusCode)
	}
}

func TestParityLocalServicesRoundtrip(t *testing.T) {
	s := newServerState("http://127.0.0.1:9999", "", "", t.TempDir(), "test-csrf", false)
	ts := httptest.NewServer(s.handler())
	defer ts.Close()

	// ConversationService
	code, cResp := postJSONRPC(t, ts.URL+productConversationPrefix+"/CreateConversation", nil, map[string]any{"title": "Parity Chat"})
	if code != 200 {
		t.Fatalf("CreateConversation failed: %d %v", code, cResp)
	}
	cid, _ := cResp["conversationId"].(string)
	if cid == "" {
		t.Fatalf("missing conversationId")
	}
	if code, _ := postJSONRPC(t, ts.URL+conversationServicePrefix+"/GetConversation", nil, map[string]any{"conversationId": cid}); code != 200 {
		t.Fatalf("GetConversation failed: %d", code)
	}
	if code, _ := postJSONRPC(t, ts.URL+jetskiConversationPrefix+"/UpdateConversation", nil, map[string]any{"conversationId": cid, "title": "Updated"}); code != 200 {
		t.Fatalf("UpdateConversation failed: %d", code)
	}
	if code, _ := postJSONRPC(t, ts.URL+productConversationPrefix+"/DeleteConversation", nil, map[string]any{"conversationId": cid}); code != 200 {
		t.Fatalf("DeleteConversation failed: %d", code)
	}

	// AgentService
	code, aResp := postJSONRPC(t, ts.URL+aiplatformAgentServicePrefix+"/CreateAgent", nil, map[string]any{"displayName": "Reviewer", "model": "gemini-2.5-flash"})
	if code != 200 {
		t.Fatalf("CreateAgent failed: %d %v", code, aResp)
	}
	aid := strings.TrimPrefix(aResp["name"].(string), "agents/")
	if code, lResp := postJSONRPC(t, ts.URL+aiplatformAgentServicePrefix+"/SearchAgents", nil, map[string]any{"query": "review"}); code != 200 || len(lResp["agents"].([]any)) != 1 {
		t.Fatalf("SearchAgents failed: %d %v", code, lResp)
	}
	if code, _ := postJSONRPC(t, ts.URL+aiplatformAgentServicePrefix+"/DeleteAgent", nil, map[string]any{"agentId": aid}); code != 200 {
		t.Fatalf("DeleteAgent failed: %d", code)
	}

	// TaskService
	code, tResp := postJSONRPC(t, ts.URL+aiplatformTaskServicePrefix+"/CreateTask", nil, map[string]any{"title": "Build job"})
	if code != 200 {
		t.Fatalf("CreateTask failed: %d %v", code, tResp)
	}
	tid := strings.TrimPrefix(tResp["name"].(string), "tasks/")
	if code, _ := postJSONRPC(t, ts.URL+aiplatformTaskServicePrefix+"/UploadTaskArtifact", nil, map[string]any{"taskId": tid, "name": "log.txt", "data": "done"}); code != 200 {
		t.Fatalf("UploadTaskArtifact failed: %d", code)
	}
	if code, dResp := postJSONRPC(t, ts.URL+aiplatformTaskServicePrefix+"/DownloadTaskArtifact", nil, map[string]any{"taskId": tid, "name": "log.txt"}); code != 200 || dResp["data"] != "done" {
		t.Fatalf("DownloadTaskArtifact failed: %d %v", code, dResp)
	}
	if code, _ := postJSONRPC(t, ts.URL+aiplatformTaskServicePrefix+"/SuspendTask", nil, map[string]any{"taskId": tid}); code != 200 {
		t.Fatalf("SuspendTask failed: %d", code)
	}
	if code, _ := postJSONRPC(t, ts.URL+aiplatformTaskServicePrefix+"/ResumeTask", nil, map[string]any{"taskId": tid}); code != 200 {
		t.Fatalf("ResumeTask failed: %d", code)
	}
	if code, _ := postJSONRPC(t, ts.URL+aiplatformTaskServicePrefix+"/CancelTask", nil, map[string]any{"taskId": tid}); code != 200 {
		t.Fatalf("CancelTask failed: %d", code)
	}
	if code, _ := postJSONRPC(t, ts.URL+aiplatformTaskServicePrefix+"/DeleteTask", nil, map[string]any{"taskId": tid}); code != 200 {
		t.Fatalf("DeleteTask failed: %d", code)
	}

	// ComputerViewerService & ComputerOutcomeService
	if code, _ := postJSONRPC(t, ts.URL+computerViewerServicePrefix+"/ListDesktops", nil, map[string]any{}); code != 200 {
		t.Fatalf("ListDesktops failed: %d", code)
	}
	if code, _ := postJSONRPC(t, ts.URL+computerOutcomeServicePrefix+"/GetSubagentTurnOutcome", nil, map[string]any{}); code != 200 {
		t.Fatalf("GetSubagentTurnOutcome failed: %d", code)
	}
}

func TestParityMemoryStorageMarketplacesAndCodeIntel(t *testing.T) {
	ws := t.TempDir()
	srcFile := filepath.Join(ws, "sample.go")
	if err := os.WriteFile(srcFile, []byte("package sample\n\nfunc HelloWorld() string {\n\treturn \"hi\"\n}\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	s := newServerState("http://127.0.0.1:9999", "", "", ws, "test-csrf", false)
	s.index.IndexWorkspace(ws)
	ts := httptest.NewServer(s.handler())
	defer ts.Close()

	// Native Memory CRUD
	code, mResp := postJSONRPC(t, ts.URL+servicePrefix+"/PutNativeMemory", nil, map[string]any{"id": "m1", "key": "pref", "content": "concise"})
	if code != 200 {
		t.Fatalf("PutNativeMemory failed: %d %v", code, mResp)
	}
	if code, _ := postJSONRPC(t, ts.URL+servicePrefix+"/GetNativeMemory", nil, map[string]any{"id": "m1"}); code != 200 {
		t.Fatalf("GetNativeMemory failed: %d", code)
	}
	if code, _ := postJSONRPC(t, ts.URL+servicePrefix+"/DeleteNativeMemory", nil, map[string]any{"id": "m1"}); code != 200 {
		t.Fatalf("DeleteNativeMemory failed: %d", code)
	}

	// Client Storage CRUD
	if code, _ := postJSONRPC(t, ts.URL+servicePrefix+"/UpdateClientStorageItems", nil, map[string]any{"items": map[string]any{"theme": "dark"}}); code != 200 {
		t.Fatalf("UpdateClientStorageItems failed: %d", code)
	}
	if code, cs := postJSONRPC(t, ts.URL+servicePrefix+"/GetClientStorageItems", nil, map[string]any{"keys": []string{"theme"}}); code != 200 || cs["items"].(map[string]any)["theme"] != "dark" {
		t.Fatalf("GetClientStorageItems failed: %d %v", code, cs)
	}

	// Custom Marketplaces CRUD
	if code, _ := postJSONRPC(t, ts.URL+servicePrefix+"/AddCustomMarketplace", nil, map[string]any{"id": "custom1", "name": "Local", "url": "http://127.0.0.1:1234/index.json"}); code != 200 {
		t.Fatalf("AddCustomMarketplace failed: %d", code)
	}
	if code, l := postJSONRPC(t, ts.URL+servicePrefix+"/ListCustomMarketplaces", nil, map[string]any{}); code != 200 || len(l["marketplaces"].([]any)) != 1 {
		t.Fatalf("ListCustomMarketplaces failed: %d %v", code, l)
	}
	if code, _ := postJSONRPC(t, ts.URL+servicePrefix+"/RemoveCustomMarketplace", nil, map[string]any{"id": "custom1"}); code != 200 {
		t.Fatalf("RemoveCustomMarketplace failed: %d", code)
	}

	// Code Intelligence
	if code, def := postJSONRPC(t, ts.URL+servicePrefix+"/GetDefinition", nil, map[string]any{"symbol": "HelloWorld"}); code != 200 || len(def["locations"].([]any)) == 0 {
		t.Fatalf("GetDefinition failed: %d %v", code, def)
	}
	if code, refs := postJSONRPC(t, ts.URL+servicePrefix+"/GetReferences", nil, map[string]any{"symbol": "HelloWorld"}); code != 200 || len(refs["locations"].([]any)) == 0 {
		t.Fatalf("GetReferences failed: %d %v", code, refs)
	}
	if code, hov := postJSONRPC(t, ts.URL+servicePrefix+"/GetHover", nil, map[string]any{"path": "sample.go", "line": 3}); code != 200 || hov["found"] != true {
		t.Fatalf("GetHover failed: %d %v", code, hov)
	}
}

func TestParityConnectStreamLiveFanOutAndCleanup(t *testing.T) {
	s := newServerState("http://127.0.0.1:9999", "", "", t.TempDir(), "test-csrf", false)
	ts := httptest.NewServer(s.handler())
	defer ts.Close()

	ctx, cancel := context.WithCancel(context.Background())
	reqBody := []byte(`{"conversationId":"cid-stream-1"}`)
	frame := make([]byte, 5+len(reqBody))
	binary.BigEndian.PutUint32(frame[1:5], uint32(len(reqBody)))
	copy(frame[5:], reqBody)

	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, ts.URL+servicePrefix+"/StreamAgentStateUpdates", bytes.NewReader(frame))
	req.Header.Set("Content-Type", "application/connect+json")
	req.Header.Set("Connect-Protocol-Version", "1")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("connect stream open: %v", err)
	}
	defer resp.Body.Close()

	readFrame := func() map[string]any {
		hdr := make([]byte, 5)
		if _, err := io.ReadFull(resp.Body, hdr); err != nil {
			t.Fatalf("read frame header: %v", err)
		}
		n := binary.BigEndian.Uint32(hdr[1:5])
		buf := make([]byte, n)
		if n > 0 {
			if _, err := io.ReadFull(resp.Body, buf); err != nil {
				t.Fatalf("read frame body: %v", err)
			}
		}
		out := map[string]any{}
		if n > 0 {
			if err := json.Unmarshal(buf, &out); err != nil {
				t.Fatalf("unmarshal frame: %v", err)
			}
		}
		return out
	}

	// Initial snapshot frame
	first := readFrame()
	if first["update"] == nil {
		t.Fatalf("expected initial update frame, got %v", first)
	}

	// Live broadcast frame
	s.broadcastStep("cid-stream-1", map[string]any{"update": map[string]any{"conversationId": "cid-stream-1", "marker": "live"}})
	second := readFrame()
	u, _ := second["update"].(map[string]any)
	if u == nil || u["marker"] != "live" {
		t.Fatalf("expected live broadcast frame, got %v", second)
	}

	// Cancel stream and verify subscriber cleanup.
	cancel()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		s.mu.RLock()
		rem := len(s.stepSubs["cid-stream-1"])
		s.mu.RUnlock()
		if rem == 0 {
			return
		}
		time.Sleep(15 * time.Millisecond)
	}
	s.mu.RLock()
	rem := len(s.stepSubs["cid-stream-1"])
	s.mu.RUnlock()
	t.Fatalf("expected 0 remaining stepSubs after cancel, got %d", rem)
}

func dialTestWS(t *testing.T, tsURL string) (net.Conn, *bufio.Reader) {
	t.Helper()
	addr := strings.TrimPrefix(tsURL, "http://")
	conn, err := net.DialTimeout("tcp", addr, 2*time.Second)
	if err != nil {
		t.Fatalf("ws dial: %v", err)
	}
	key := base64.StdEncoding.EncodeToString(func() []byte { b := make([]byte, 16); _, _ = rand.Read(b); return b }())
	req := "GET /connect-websocket HTTP/1.1\r\nHost: " + addr + "\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: " + key + "\r\nSec-WebSocket-Version: 13\r\nOrigin: http://127.0.0.1:3000\r\n\r\n"
	if _, err := conn.Write([]byte(req)); err != nil {
		conn.Close()
		t.Fatalf("ws handshake write: %v", err)
	}
	br := bufio.NewReader(conn)
	resp, err := http.ReadResponse(br, nil)
	if err != nil || resp.StatusCode != http.StatusSwitchingProtocols {
		conn.Close()
		t.Fatalf("ws handshake failed: resp=%v err=%v", resp, err)
	}
	return conn, br
}

func writeTestWSJSON(t *testing.T, conn net.Conn, v any) {
	t.Helper()
	payload, err := json.Marshal(v)
	if err != nil {
		t.Fatalf("marshal ws frame: %v", err)
	}
	var hdr []byte
	hdr = append(hdr, 0x81) // FIN + text
	n := len(payload)
	if n < 126 {
		hdr = append(hdr, byte(0x80|n))
	} else {
		hdr = append(hdr, 0x80|126, byte(n>>8), byte(n))
	}
	mask := [4]byte{1, 2, 3, 4}
	hdr = append(hdr, mask[:]...)
	masked := make([]byte, n)
	for i := 0; i < n; i++ {
		masked[i] = payload[i] ^ mask[i%4]
	}
	if _, err := conn.Write(append(hdr, masked...)); err != nil {
		t.Fatalf("write ws frame: %v", err)
	}
}

func readTestWSJSON(t *testing.T, br *bufio.Reader) map[string]any {
	t.Helper()
	var h [2]byte
	if _, err := io.ReadFull(br, h[:]); err != nil {
		t.Fatalf("read ws header: %v", err)
	}
	n := uint64(h[1] & 0x7f)
	if n == 126 {
		var ext [2]byte
		if _, err := io.ReadFull(br, ext[:]); err != nil {
			t.Fatalf("read ws ext16: %v", err)
		}
		n = uint64(binary.BigEndian.Uint16(ext[:]))
	} else if n == 127 {
		var ext [8]byte
		if _, err := io.ReadFull(br, ext[:]); err != nil {
			t.Fatalf("read ws ext64: %v", err)
		}
		n = binary.BigEndian.Uint64(ext[:])
	}
	buf := make([]byte, n)
	if _, err := io.ReadFull(br, buf); err != nil {
		t.Fatalf("read ws payload: %v", err)
	}
	var out map[string]any
	if err := json.Unmarshal(buf, &out); err != nil {
		t.Fatalf("unmarshal ws payload %q: %v", string(buf), err)
	}
	return out
}

func TestWebUIConnectWebSocketCompatibility(t *testing.T) {
	s := newServerState("http://127.0.0.1:9999", "", "", t.TempDir(), "ws-secret", true)
	ts := httptest.NewServer(s.handler())
	defer ts.Close()

	// 1. Non-upgrade GET priming probe must return 200 OK.
	resp, err := http.Get(ts.URL + "/connect-websocket")
	if err != nil {
		t.Fatalf("priming GET failed: %v", err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 OK for non-upgrade GET /connect-websocket, got %d", resp.StatusCode)
	}

	// 2. Open WS without cookie/query token (like embedded main.js lcc).
	conn, br := dialTestWS(t, ts.URL)
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(5 * time.Second))

	// 2a. Missing CSRF in frame.headers -> end frame with 403 and structured error.
	writeTestWSJSON(t, conn, map[string]any{
		"streamId":  "s-unauth",
		"type":      "start",
		"procedure": servicePrefix + "/GetCapabilities",
		"stream":    false,
		"headers":   map[string][]string{},
		"payload":   map[string]any{},
	})
	f := readTestWSJSON(t, br)
	if f["type"] != "end" || int(f["statusCode"].(float64)) != 403 {
		t.Fatalf("expected 403 end frame, got %v", f)
	}
	errObj, _ := f["error"].(map[string]any)
	if errObj == nil || errObj["code"] != "permission_denied" {
		t.Fatalf("expected structured permission_denied error, got %v", f)
	}

	// 2b. Valid CSRF inside frame.headers routes BrowserViewerService properly.
	writeTestWSJSON(t, conn, map[string]any{
		"streamId":  "s-bv",
		"type":      "start",
		"procedure": browserViewerPrefix + "/CloseBrowserView",
		"stream":    false,
		"headers":   map[string][]string{"x-codeium-csrf-token": {"ws-secret"}},
		"payload":   map[string]any{},
	})
	d := readTestWSJSON(t, br)
	e := readTestWSJSON(t, br)
	if d["type"] != "data" || e["type"] != "end" || int(e["statusCode"].(float64)) != 200 {
		t.Fatalf("expected BrowserViewerService data+end 200, got %v / %v", d, e)
	}

	// 2c. StreamAgentStateUpdates cancels cleanly on type="cancel".
	writeTestWSJSON(t, conn, map[string]any{
		"streamId":  "s-state",
		"type":      "start",
		"procedure": servicePrefix + "/StreamAgentStateUpdates",
		"stream":    true,
		"headers":   map[string][]string{"x-codeium-csrf-token": {"ws-secret"}},
		"payload":   map[string]any{"conversationId": "cid-cancel-test"},
	})
	initFrame := readTestWSJSON(t, br)
	if initFrame["type"] != "data" {
		t.Fatalf("expected initial data frame, got %v", initFrame)
	}
	writeTestWSJSON(t, conn, map[string]any{"streamId": "s-state", "type": "cancel"})
	deadline := time.Now().Add(2 * time.Second)
	for {
		s.mu.RLock()
		rem := len(s.stepSubs["cid-cancel-test"])
		s.mu.RUnlock()
		if rem == 0 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("expected stepSubs cleanup after WS cancel, still %d", rem)
		}
		time.Sleep(15 * time.Millisecond)
	}

	// 2d. Unknown stream=true subscription stays open (sends data, NOT end).
	writeTestWSJSON(t, conn, map[string]any{
		"streamId":  "s-unknown-stream",
		"type":      "start",
		"procedure": servicePrefix + "/SubscribeRemoteControlSessions",
		"stream":    true,
		"headers":   map[string][]string{"x-codeium-csrf-token": {"ws-secret"}},
		"payload":   map[string]any{},
	})
	sf := readTestWSJSON(t, br)
	if sf["type"] != "data" || sf["streamId"] != "s-unknown-stream" {
		t.Fatalf("expected open stream data frame, got %v", sf)
	}
	writeTestWSJSON(t, conn, map[string]any{"streamId": "s-unknown-stream", "type": "cancel"})
}

func TestWebUIPatchAndIndexInjection(t *testing.T) {
	// 1. patchMainJS must patch both old (Qf/H/kM) and new (Nf/I/TM) bundles without spanning across bestOfN.
	oldJS := `Qf(J.UserStatusSchema,a,b.payload);H.createElement(kM,{"data-testid":"model-selector-item","data-model-label":ba,selected:R,disabled:T,className:p?"gap-1.5!":void 0,onClick:()=>{b(a)}},H.createElement(n2,{iconDetails:v,reserveSlot:p}),V)`
	patchedOld := string(patchMainJS([]byte(oldJS)))
	if strings.Contains(patchedOld, "Qf(J.UserStatusSchema,a,b.payload)") || !strings.Contains(patchedOld, "model-selector-separator") {
		t.Fatalf("old main.js patch failed: %s", patchedOld)
	}

	newJS := `Nf(J.UserStatusSchema,a,b.payload);I.createElement(UM,{checked:R,"data-testid":"model-selector-item","data-model-label":a.label},I.createElement("span",null));I.createElement(TM,{"data-testid":"model-selector-item","data-model-label":ba,selected:S,disabled:z,className:p?"gap-1.5!":void 0,onClick:aa=>{t("v210",{anchor:aa.currentTarget});b(a)}},I.createElement(zX,{iconDetails:y,reserveSlot:p}),W)`
	patchedNew := string(patchMainJS([]byte(newJS)))
	if strings.Contains(patchedNew, "Nf(J.UserStatusSchema,a,b.payload)") {
		t.Fatalf("new UserStatusSchema patch failed: %s", patchedNew)
	}
	if !strings.Contains(patchedNew, "model-selector-separator") || strings.Count(patchedNew, "model-selector-separator") != 1 {
		t.Fatalf("expected exactly 1 model-selector-separator patch, got %s", patchedNew)
	}
	if strings.Contains(patchedNew, "typeof a.label") {
		t.Fatalf("bestOfN item should not be wrapped in separator check: %s", patchedNew)
	}

	// 2. handleUI must inject __APP_CONFIG__ immediately after <head> with all 10 keys.
	uiDir := t.TempDir()
	idxHTML := `<!doctype html><html><head><script>window.__BOOT_DEV__=window.__APP_CONFIG__?.devMode;</script></head><body><div id="root"></div></body></html>`
	if err := os.WriteFile(filepath.Join(uiDir, "index.html"), []byte(idxHTML), 0o644); err != nil {
		t.Fatal(err)
	}
	s := newServerState("http://127.0.0.1:9999", "", uiDir, t.TempDir(), "ui-csrf", false)
	s.devMode = true
	ts := httptest.NewServer(s.handler())
	defer ts.Close()

	resp, err := http.Get(ts.URL + "/")
	if err != nil {
		t.Fatal(err)
	}
	bodyBytes, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	body := string(bodyBytes)
	cfgPos := strings.Index(body, "window.__APP_CONFIG__=Object.assign(")
	bootPos := strings.Index(body, "window.__BOOT_DEV__=")
	if cfgPos < 0 || bootPos < 0 || cfgPos > bootPos {
		t.Fatalf("expected __APP_CONFIG__ injection BEFORE boot script, cfgPos=%d bootPos=%d", cfgPos, bootPos)
	}
	for _, key := range []string{
		`"productName"`, `"appVersion"`, `"csrfToken"`, `"locale"`, `"isRemoteControl"`,
		`"devMode":true`, `"releaseChannel"`, `"allowedDomains"`, `"isRemoteAgents"`, `"isRemoteAgentsEnterprise"`,
	} {
		if !strings.Contains(body, key) {
			t.Fatalf("missing key %s in injected __APP_CONFIG__: %s", key, body)
		}
	}

	// 3. Large payload windowed patchMainJS speed & correctness check.
	pad := strings.Repeat("var x=1;", 250000) // ~2 MB
	bigJS := pad + newJS + pad
	start := time.Now()
	patchedBig := string(patchMainJS([]byte(bigJS)))
	if elapsed := time.Since(start); elapsed > 500*time.Millisecond {
		t.Fatalf("windowed patchMainJS too slow: %v", elapsed)
	}
	if strings.Count(patchedBig, "model-selector-separator") != 1 || strings.Contains(patchedBig, "Nf(J.UserStatusSchema,a,b.payload)") {
		t.Fatalf("windowed patchMainJS produced wrong result on large payload")
	}

	// 4. Connect-Timeout-Ms helper check.
	tctx, tcancel := contextWithConnectTimeout(context.Background(), "250")
	defer tcancel()
	if dl, ok := tctx.Deadline(); !ok || time.Until(dl) > time.Second {
		t.Fatalf("expected ~250ms deadline from Connect-Timeout-Ms, ok=%v dl=%v", ok, time.Until(dl))
	}
	nctx, ncancel := contextWithConnectTimeout(context.Background(), "")
	defer ncancel()
	if _, ok := nctx.Deadline(); ok {
		t.Fatalf("expected no deadline for empty Connect-Timeout-Ms")
	}
}

func TestAgyProxyAndWebLauncherCompat(t *testing.T) {
	s := newServerState("", "", "", t.TempDir(), "launcher-csrf", true)
	ts := httptest.NewServer(s.handler())
	defer ts.Close()

	// 1. camelCase csrfToken query parameter used by agy_proxy/web_launcher.py.
	code, _ := postJSONRPC(t, ts.URL+servicePrefix+"/GetCapabilities?csrfToken=launcher-csrf", nil, map[string]any{})
	if code != 200 {
		t.Fatalf("expected 200 with ?csrfToken=, got %d", code)
	}

	// 2. DirectClient.SetEndpointOverride and SetCloudCodeURL RPC.
	if got := s.proxy.direct.baseURL(nil); got != cloudCodeConsumerBaseURL {
		t.Fatalf("expected default direct baseURL, got %q", got)
	}
	code, _ = postJSONRPC(t, ts.URL+servicePrefix+"/SetCloudCodeURL?csrfToken=launcher-csrf", nil, map[string]any{
		"url": "https://custom-endpoint.example.com/",
	})
	if code != 200 {
		t.Fatalf("SetCloudCodeURL failed: %d", code)
	}
	if got := s.proxy.direct.baseURL(nil); got != "https://custom-endpoint.example.com" {
		t.Fatalf("expected overridden direct baseURL, got %q", got)
	}

	// 3. Empty ProxyClient.BaseURL skips HTTP calls cleanly.
	if flags := s.proxy.fetchMendelFlags(context.Background()); flags != nil {
		t.Fatalf("expected nil mendel flags for empty BaseURL, got %v", flags)
	}
}

package main

import (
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

func TestBrowserDisabledViaAGYBrowser(t *testing.T) {
	t.Setenv("AGY_BROWSER", "0")
	if !isBrowserDisabled() {
		t.Fatalf("expected browser to be disabled for AGY_BROWSER=0")
	}
	if _, err := findChromiumBinary(); err == nil {
		t.Fatalf("expected error from findChromiumBinary when AGY_BROWSER=0")
	}
	bm := newBrowserManager()
	if schemas := bm.toolSchemas(); len(schemas) != 0 {
		t.Fatalf("expected 0 tool schemas when disabled, got %d", len(schemas))
	}
	state := bm.getState(context.Background())
	if enabled, _ := state["enabled"].(bool); enabled {
		t.Fatalf("expected enabled=false in getState")
	}

	t.Setenv("AGY_BROWSER", "off")
	if !isBrowserDisabled() {
		t.Fatalf("expected browser to be disabled for AGY_BROWSER=off")
	}
}

func TestBrowserCustomBinaryViaAGYBrowser(t *testing.T) {
	tmp := t.TempDir()
	fakeBin := filepath.Join(tmp, "my-browser")
	if err := os.WriteFile(fakeBin, []byte("#!/bin/sh\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("AGY_BROWSER", fakeBin)
	got, err := findChromiumBinary()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if got != fakeBin {
		t.Fatalf("got %q, want %q", got, fakeBin)
	}

	t.Setenv("AGY_BROWSER", "/nonexistent/agy-browser-xyz")
	if _, err := findChromiumBinary(); err == nil {
		t.Fatalf("expected error for nonexistent AGY_BROWSER binary")
	}
}

func TestBrowserToolSchemasHasAllEightTools(t *testing.T) {
	t.Setenv("AGY_BROWSER", "")
	t.Setenv("ANTIGRAVITY_BROWSER", "")
	bm := newBrowserManager()
	schemas := bm.toolSchemas()
	names := map[string]bool{}
	for _, s := range schemas {
		if fn, ok := s["function"].(map[string]any); ok {
			if n, ok := fn["name"].(string); ok {
				names[n] = true
			}
		}
	}
	want := []string{
		"browser_navigate",
		"browser_screenshot",
		"browser_eval",
		"browser_tabs",
		"browser_click",
		"browser_type",
		"browser_scroll",
		"browser_snapshot",
	}
	for _, w := range want {
		if !names[w] {
			t.Errorf("missing tool schema %q", w)
		}
	}
}

func TestBrowserLiveCDPWorkflow(t *testing.T) {
	t.Setenv("AGY_BROWSER", "")
	t.Setenv("ANTIGRAVITY_BROWSER", "")
	if _, err := findChromiumBinary(); err != nil {
		t.Skipf("no chromium binary available: %v", err)
	}

	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		_, _ = w.Write([]byte(`<!DOCTYPE html>
<html><head><title>AGY Browser Test</title></head>
<body style="min-height:2000px">
  <h1 id="hdr">Hello AGY</h1>
  <input id="nameInput" type="text" placeholder="Type name" />
  <button id="btn" onclick="window.__clicks=(window.__clicks||0)+1;document.getElementById('out').innerText='clicks:'+window.__clicks;">Click Me</button>
  <div id="out">clicks:0</div>
  <script>window.__clicks=0; console.log('page-ready');</script>
</body></html>`))
	}))
	defer ts.Close()

	bm := newBrowserManager()
	defer bm.closeAll()

	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()

	// 1. Navigate
	navJSON, ok := bm.execTool(ctx, "browser_navigate", `{"url":"`+ts.URL+`"}`)
	if !ok {
		t.Fatal("browser_navigate not handled")
	}
	var navRes map[string]any
	_ = json.Unmarshal([]byte(navJSON), &navRes)
	if navRes["ok"] != true {
		t.Fatalf("browser_navigate failed: %s", navJSON)
	}

	// 2. Snapshot
	snapJSON, ok := bm.execTool(ctx, "browser_snapshot", `{"maxChars":1000}`)
	if !ok || !strings.Contains(snapJSON, "Hello AGY") {
		t.Fatalf("browser_snapshot failed: %s", snapJSON)
	}

	// 3. Type into input
	typeJSON, ok := bm.execTool(ctx, "browser_type", `{"selector":"#nameInput","text":"Antigravity","clear":true}`)
	if !ok || !strings.Contains(typeJSON, `"ok":true`) {
		t.Fatalf("browser_type failed: %s", typeJSON)
	}

	// 4. Click button
	clickJSON, ok := bm.execTool(ctx, "browser_click", `{"selector":"#btn"}`)
	if !ok || !strings.Contains(clickJSON, `"ok":true`) {
		t.Fatalf("browser_click failed: %s", clickJSON)
	}

	// 5. Scroll
	scrollJSON, ok := bm.execTool(ctx, "browser_scroll", `{"deltaY":300}`)
	if !ok || !strings.Contains(scrollJSON, `"ok":true`) {
		t.Fatalf("browser_scroll failed: %s", scrollJSON)
	}

	// 6. Eval to verify click counter & input value
	evalJSON, ok := bm.execTool(ctx, "browser_eval", `{"expression":"document.getElementById('out').innerText + '|' + document.getElementById('nameInput').value"}`)
	if !ok || !strings.Contains(evalJSON, "clicks:1|Antigravity") {
		t.Fatalf("expected clicks:1|Antigravity, got: %s", evalJSON)
	}

	// 7. Reload via BrowserViewerService.ControlBrowserTab
	code, reloadRes := bm.handleBrowserViewerRPC(ctx, "ControlBrowserTab", map[string]any{"action": "reload"})
	if code != 200 || reloadRes["ok"] != true {
		t.Fatalf("ControlBrowserTab reload failed: code=%d res=%v", code, reloadRes)
	}

	// 8. ReadBrowserFrame returns non-empty JPEG base64
	fcode, frameRes := bm.handleBrowserViewerRPC(ctx, "ReadBrowserFrame", map[string]any{})
	if fcode != 200 || frameRes["ok"] != true {
		t.Fatalf("ReadBrowserFrame failed: code=%d res=%v", fcode, frameRes)
	}
	b64, _ := frameRes["dataBase64"].(string)
	if len(b64) < 100 {
		t.Fatalf("ReadBrowserFrame returned empty/short base64: len=%d", len(b64))
	}

	// 9. StopBrowser cleans up
	scode, stopRes := bm.handleActuatorRPC(ctx, "StopBrowser", map[string]any{})
	if scode != 200 || stopRes["running"] != false {
		t.Fatalf("StopBrowser failed: code=%d res=%v", scode, stopRes)
	}
}

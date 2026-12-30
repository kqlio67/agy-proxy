package main

import (
	"context"
	"encoding/base64"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestExecControlCancelApprovalAndRevert(t *testing.T) {
	ws := t.TempDir()
	st := newServerState("", "", "", ws, "", false)
	defer st.execCtrl.closeAll()

	// 1. Live cancellation
	ctx, cancel := st.execCtrl.registerRun(context.Background(), "cid-cancel")
	defer cancel()
	if !st.execCtrl.cancelRun("cid-cancel") {
		t.Fatalf("expected cancelRun to return true")
	}
	if ctx.Err() == nil {
		t.Fatalf("expected cancelled context")
	}

	// 2. Interactive approval resolve
	t.Setenv("LITE_LS_REQUIRE_APPROVAL", "1")
	done := make(chan bool, 1)
	go func() {
		ok, _, err := st.execCtrl.requestApproval(context.Background(), "cid-apr", "run_command", `{"command":"echo hi"}`)
		done <- (err == nil && ok)
	}()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if len(st.execCtrl.listPending()) == 1 {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	pending := st.execCtrl.listPending()
	if len(pending) != 1 {
		t.Fatalf("expected 1 pending approval, got %d", len(pending))
	}
	if !st.execCtrl.resolveApproval(pending[0].ID, true) {
		t.Fatalf("resolveApproval returned false")
	}
	if !<-done {
		t.Fatalf("expected approval to unblock with true")
	}

	// 3. File checkpoint & real disk revert (modify existing + delete newly created)
	existing := filepath.Join(ws, "hello.txt")
	created := filepath.Join(ws, "new.txt")
	_ = os.WriteFile(existing, []byte("v1"), 0o644)

	st.execCtrl.recordFileCheckpoint("cid-rev", 2, existing)
	_ = os.WriteFile(existing, []byte("v2"), 0o644)
	st.execCtrl.recordFileCheckpoint("cid-rev", 3, created)
	_ = os.WriteFile(created, []byte("temp"), 0o644)

	preview := st.execCtrl.previewRevert("cid-rev", 1)
	if len(preview) != 2 {
		t.Fatalf("expected 2 files in revert preview, got %+v", preview)
	}
	reverted, deleted, errs := st.execCtrl.applyRevert("cid-rev", 1)
	if len(errs) != 0 || len(reverted) != 1 || len(deleted) != 1 {
		t.Fatalf("unexpected revert result: reverted=%v deleted=%v errs=%v", reverted, deleted, errs)
	}
	got, _ := os.ReadFile(existing)
	if string(got) != "v1" {
		t.Fatalf("expected v1 restored, got %q", string(got))
	}
	if _, err := os.Stat(created); !os.IsNotExist(err) {
		t.Fatalf("expected newly created file to be deleted")
	}
}

func TestBackgroundTasksAndTimer(t *testing.T) {
	st := newServerState("", "", "", t.TempDir(), "", false)
	defer st.bgTasks.closeAll()

	task, err := st.bgTasks.startCommand("echo bg-ok", "test-cmd")
	if err != nil {
		t.Fatalf("startCommand failed: %v", err)
	}
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		got, _ := st.bgTasks.get(task.ID)
		if got.Status == "completed" {
			if !strings.Contains(got.Output, "bg-ok") {
				t.Fatalf("unexpected output: %q", got.Output)
			}
			break
		}
		time.Sleep(20 * time.Millisecond)
	}

	fired := make(chan string, 1)
	_, err = st.bgTasks.scheduleTimer(1, "ping-timer", func(_ context.Context, p string) {
		fired <- p
	})
	if err != nil {
		t.Fatalf("scheduleTimer failed: %v", err)
	}
	select {
	case p := <-fired:
		if p != "ping-timer" {
			t.Fatalf("unexpected timer prompt: %q", p)
		}
	case <-time.After(3 * time.Second):
		t.Fatalf("timer did not fire")
	}

	code, resp := st.callUnary(context.Background(), "ListBackgroundTasks", map[string]any{})
	if code != 200 || len(resp["tasks"].([]bgTaskView)) < 2 {
		t.Fatalf("ListBackgroundTasks failed: code=%d resp=%+v", code, resp)
	}
}

func TestStreamingSTTAndVoiceEngines(t *testing.T) {
	st := newServerState("", "", "", t.TempDir(), "", false)
	vm := st.voice

	chunk := base64.StdEncoding.EncodeToString([]byte("RIFFmock"))
	code, resp, ok := vm.handleRPC(context.Background(), "SendAudioChunk", map[string]any{
		"sessionId":   "s1",
		"audioBase64": chunk,
	})
	if !ok || code != 200 || resp["bytes"] != 8 {
		t.Fatalf("SendAudioChunk failed: code=%d resp=%+v", code, resp)
	}
	// EndAudioSession drains buffer even when no STT engine is installed.
	code, resp, ok = vm.handleRPC(context.Background(), "EndAudioSession", map[string]any{"sessionId": "s1"})
	if !ok || code != 200 || resp["bytes"] != 8 {
		t.Fatalf("EndAudioSession failed: code=%d resp=%+v", code, resp)
	}

	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodGet, "/voice/engines", nil)
	vm.handleHTTP(rec, req)
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), "installHints") {
		t.Fatalf("/voice/engines unexpected response: %d %s", rec.Code, rec.Body.String())
	}
}

func TestDesktopWaylandDetectionAndWebRTCSignaling(t *testing.T) {
	t.Setenv("WAYLAND_DISPLAY", "wayland-0")
	t.Setenv("DISPLAY", "")
	dm := newDesktopManager()
	st := dm.state()
	if st["backend"] != "wayland" {
		t.Fatalf("expected wayland backend, got %+v", st)
	}

	hub := newBrowserStreamHub(nil)
	defer hub.closeAll()
	sess := hub.createWebRTCSession("v=0 mock sdp")
	if sess.ID == "" || sess.OfferSDP != "v=0 mock sdp" {
		t.Fatalf("unexpected webrtc session: %+v", sess)
	}
	code, resp, ok := hub.handleRPC("NegotiateBrowserWebRTC")
	if !ok || code != 200 || resp["sessionId"] == "" {
		t.Fatalf("NegotiateBrowserWebRTC failed: %d %+v", code, resp)
	}
}

func TestExtendedVCSPluginAuthAndWorkflowRunner(t *testing.T) {
	// 1. Extended VCS in temp git repo
	ws := t.TempDir()
	runGit := func(args ...string) {
		cmd := exec.Command("git", args...)
		cmd.Dir = ws
		cmd.Env = append(os.Environ(),
			"GIT_AUTHOR_NAME=Test", "GIT_AUTHOR_EMAIL=t@example.com",
			"GIT_COMMITTER_NAME=Test", "GIT_COMMITTER_EMAIL=t@example.com",
		)
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("git %v failed: %s (%v)", args, string(out), err)
		}
	}
	runGit("init", "-b", "main")
	_ = os.WriteFile(filepath.Join(ws, "a.txt"), []byte("hello\n"), 0o644)
	runGit("add", ".")
	runGit("commit", "-m", "initial")

	logItems, err := gitLog(context.Background(), ws, 5)
	if err != nil || len(logItems) != 1 || logItems[0]["subject"] != "initial" {
		t.Fatalf("gitLog failed: %+v err=%v", logItems, err)
	}
	br, err := gitBranches(context.Background(), ws)
	if err != nil || br["current"] != "main" {
		t.Fatalf("gitBranches failed: %+v err=%v", br, err)
	}
	if _, err := gitCreateBranch(context.Background(), ws, "feat-1", true); err != nil {
		t.Fatalf("gitCreateBranch failed: %v", err)
	}

	// 2. Plugin OAuth persistence
	pm := newPluginAuthManager()
	pm.path = filepath.Join(t.TempDir(), "plugin_auth.json")
	pm.upsertAccount(pluginAccount{Provider: "github", Name: "default", Label: "work", Identity: "octocat"})
	pm.grantPermission("github", []string{"repo:read"})
	if len(pm.listProviders()) != 1 || len(pm.listPermissions()) != 1 {
		t.Fatalf("pluginAuthManager state mismatch")
	}

	// 3. Python run_workflow execution
	st := newServerState("", "", "", ws, "", false)
	run, err := st.workflows.run(context.Background(), "import agy_workflow\nagy_workflow.phase('demo')\nprint('WF_OK')", "unit test", "")
	if err != nil || !strings.Contains(run.Output, "WF_OK") {
		t.Fatalf("workflowRunner failed: run=%+v err=%v", run, err)
	}
}

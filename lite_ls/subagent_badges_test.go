package main

import (
	"archive/zip"
	"bytes"
	"os"
	"path/filepath"
	"testing"
)

func TestBuildGeneratorMetadataAndRPC(t *testing.T) {
	s := newServerState("http://127.0.0.1:8000", "", "", t.TempDir(), "test-csrf", false)
	s.trajs["c1"] = &trajRec{
		CascadeID: "c1",
		Title:     "Test",
		Steps: []stepRec{
			{Index: 0, Role: "user", Content: "hi"},
			{Index: 1, Role: "assistant", Content: "a1", Metadata: map[string]any{"model": "gemini-4-neon"}},
			{Index: 2, Role: "tool", Content: "ok", Metadata: map[string]any{"toolName": "run_command"}},
			{Index: 3, Role: "assistant", Content: "a2", Metadata: map[string]any{"model": "claude-opus-5-5"}},
		},
	}

	upd := s.buildStateUpdate("c1", "CASCADE_RUN_STATUS_IDLE", true, "", "")
	mtu := upd["update"].(map[string]any)["mainTrajectoryUpdate"].(map[string]any)
	if got := mtu["totalGeneratorMetadataLength"].(int); got != 2 {
		t.Fatalf("expected totalGeneratorMetadataLength=2, got %d", got)
	}
	inSlice := mtu["generatorMetadatasInSlice"].([]map[string]any)
	if got := inSlice[0]["chatModel"].(map[string]any)["responseModelFull"]; got != "gemini-4-neon" {
		t.Fatalf("unexpected first model: %v", got)
	}
	if got := inSlice[1]["stepIndices"].([]int)[0]; got != 3 {
		t.Fatalf("unexpected second stepIndex: %d", got)
	}

	code, resp := s.callUnary(t.Context(), "GetCascadeTrajectoryGeneratorMetadata", map[string]any{
		"cascadeId":               "c1",
		"generatorMetadataOffset": float64(1),
	})
	if code != 200 {
		t.Fatalf("expected 200, got %d", code)
	}
	list := resp["generatorMetadata"].([]map[string]any)
	if len(list) != 1 {
		t.Fatalf("expected 1 record after offset=1, got %d", len(list))
	}
	if got := list[0]["chatModel"].(map[string]any)["responseModelFull"]; got != "claude-opus-5-5" {
		t.Fatalf("unexpected offset model: %v", got)
	}
}

func TestExtractEmbeddedWebUI(t *testing.T) {
	var zbuf bytes.Buffer
	zw := zip.NewWriter(&zbuf)
	for name, body := range map[string]string{
		"index.html": "<html><body>ok</body></html>",
		"main.js":    "console.log('ui');",
	} {
		w, err := zw.Create(name)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := w.Write([]byte(body)); err != nil {
			t.Fatal(err)
		}
	}
	if err := zw.Close(); err != nil {
		t.Fatal(err)
	}

	dir := t.TempDir()
	fakeBin := filepath.Join(dir, "fake_ls")
	blob := append([]byte("ELF\x7fJUNK_PREFIX"), zbuf.Bytes()...)
	if err := os.WriteFile(fakeBin, blob, 0o644); err != nil {
		t.Fatal(err)
	}

	outDir := filepath.Join(dir, "out_ui")
	if err := extractEmbeddedWebUI(fakeBin, outDir); err != nil {
		t.Fatalf("extractEmbeddedWebUI failed: %v", err)
	}
	got, err := os.ReadFile(filepath.Join(outDir, "main.js"))
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != "console.log('ui');" {
		t.Fatalf("unexpected main.js content: %q", string(got))
	}
}

func TestWatchDirectorySnapshotDiff(t *testing.T) {
	dir := t.TempDir()
	f := filepath.Join(dir, "a.txt")
	if err := os.WriteFile(f, []byte("1"), 0o644); err != nil {
		t.Fatal(err)
	}
	prev := snapshotDirEntries(dir)
	if len(diffDirSnapshots(prev, prev)) != 0 {
		t.Fatal("expected empty diff for unchanged directory")
	}
	if err := os.WriteFile(filepath.Join(dir, "b.txt"), []byte("2"), 0o644); err != nil {
		t.Fatal(err)
	}
	curr := snapshotDirEntries(dir)
	diff := diffDirSnapshots(prev, curr)
	if len(diff) != 1 || diff[0] != "b.txt" {
		t.Fatalf("expected [b.txt], got %v", diff)
	}
}

package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

type workflowRun struct {
	ID          string    `json:"workflowId"`
	Description string    `json:"description"`
	Status      string    `json:"status"` // "running", "completed", "failed"
	Output      string    `json:"output"`
	Error       string    `json:"error,omitempty"`
	StartedAt   time.Time `json:"startedAt"`
	FinishedAt  time.Time `json:"finishedAt,omitempty"`
}

type workflowRunner struct {
	state *serverState

	mu   sync.RWMutex
	runs map[string]*workflowRun
}

func newWorkflowRunner(s *serverState) *workflowRunner {
	return &workflowRunner{
		state: s,
		runs:  map[string]*workflowRun{},
	}
}

const agyWorkflowHelperPy = `
import concurrent.futures
import json
import os
import urllib.request

_BASE = os.environ.get("AGY_WORKFLOW_BASE_URL", "")
_CSRF = os.environ.get("AGY_WORKFLOW_CSRF", "")

def _post(path, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(_BASE + path, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    if _CSRF:
        req.add_header("X-Codeium-Csrf-Token", _CSRF)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))

def call_tool(name, args=None):
    if not _BASE:
        raise RuntimeError("AGY_WORKFLOW_BASE_URL not set")
    return _post("/api/workflows/tool", {"name": name, "args": args or {}})

def agent(prompt, role="coder", type_name="coder"):
    return call_tool("invoke_subagent", {"typeName": type_name, "role": role, "prompt": prompt})

def parallel(*fns):
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(fns))) as ex:
        futs = [ex.submit(fn) for fn in fns]
        return [f.result() for f in futs]

def phase(name):
    print(f"[phase] {name}", flush=True)
`

func (wr *workflowRunner) run(ctx context.Context, script, desc, baseURL string) (*workflowRun, error) {
	if strings.TrimSpace(script) == "" {
		return nil, fmt.Errorf("workflow script is required")
	}
	pyBin, err := exec.LookPath("python3")
	if err != nil {
		return nil, fmt.Errorf("python3 not found on PATH")
	}
	id := "wf-" + randHex(5)
	run := &workflowRun{
		ID:          id,
		Description: desc,
		Status:      "running",
		StartedAt:   time.Now(),
	}
	wr.mu.Lock()
	wr.runs[id] = run
	wr.mu.Unlock()

	tmpDir, err := os.MkdirTemp("", "lite_ls_wf_*")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(tmpDir)

	helperPath := filepath.Join(tmpDir, "agy_workflow.py")
	scriptPath := filepath.Join(tmpDir, "workflow.py")
	if err := os.WriteFile(helperPath, []byte(agyWorkflowHelperPy), 0o600); err != nil {
		return nil, err
	}
	if err := os.WriteFile(scriptPath, []byte(script), 0o600); err != nil {
		return nil, err
	}

	cctx, cancel := context.WithTimeout(ctx, 120*time.Second)
	defer cancel()
	cmd := exec.CommandContext(cctx, pyBin, scriptPath)
	if wr.state != nil && wr.state.workspace != "" {
		cmd.Dir = wr.state.workspace
	}
	env := os.Environ()
	env = append(env, "PYTHONPATH="+tmpDir)
	if baseURL != "" {
		env = append(env, "AGY_WORKFLOW_BASE_URL="+strings.TrimRight(baseURL, "/"))
	}
	if wr.state != nil && wr.state.csrf != "" {
		env = append(env, "AGY_WORKFLOW_CSRF="+wr.state.csrf)
	}
	cmd.Env = env

	var buf bytes.Buffer
	cmd.Stdout = &buf
	cmd.Stderr = &buf
	runErr := cmd.Run()

	out := buf.String()
	if len(out) > 64*1024 {
		out = out[len(out)-64*1024:]
	}
	wr.mu.Lock()
	run.Output = out
	run.FinishedAt = time.Now()
	if runErr != nil {
		run.Status = "failed"
		run.Error = runErr.Error()
	} else {
		run.Status = "completed"
	}
	cp := *run
	wr.mu.Unlock()
	return &cp, runErr
}

func (wr *workflowRunner) get(id string) (*workflowRun, bool) {
	wr.mu.RLock()
	defer wr.mu.RUnlock()
	r, ok := wr.runs[id]
	if !ok {
		return nil, false
	}
	cp := *r
	return &cp, true
}

func workflowToolSchemas() []map[string]any {
	return []map[string]any{
		{
			"type": "function",
			"function": map[string]any{
				"name":        "run_workflow",
				"description": "Execute a Python 3 orchestration script with agy_workflow helpers (call_tool, agent, parallel, phase).",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"script":      map[string]any{"type": "string"},
						"description": map[string]any{"type": "string"},
					},
					"required": []string{"script"},
				},
			},
		},
	}
}

func (wr *workflowRunner) handleRunHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	var body struct {
		Script      string `json:"script"`
		Description string `json:"description"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
		return
	}
	baseURL := "http://" + r.Host
	res, err := wr.run(r.Context(), body.Script, body.Description, baseURL)
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]any{"ok": false, "run": res, "error": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "run": res})
}

func (wr *workflowRunner) handleGetHTTP(w http.ResponseWriter, _ *http.Request, id string) {
	res, ok := wr.get(id)
	if !ok {
		writeJSON(w, http.StatusNotFound, map[string]any{"ok": false, "error": "workflow run not found"})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "run": res})
}

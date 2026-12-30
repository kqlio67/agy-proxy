package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os/exec"
	"sort"
	"strings"
	"sync"
	"time"
)

type bgTask struct {
	ID            string    `json:"taskId"`
	Kind          string    `json:"kind"` // "command", "timer", "cron"
	Label         string    `json:"label"`
	Command       string    `json:"command,omitempty"`
	Cron          string    `json:"cron,omitempty"`
	Prompt        string    `json:"prompt,omitempty"`
	Status        string    `json:"status"` // "running", "completed", "failed", "killed"
	ExitCode      int       `json:"exitCode,omitempty"`
	Iterations    int       `json:"iterations,omitempty"`
	MaxIterations int       `json:"maxIterations,omitempty"`
	Output        string    `json:"output,omitempty"`
	Error         string    `json:"error,omitempty"`
	CreatedAt     time.Time `json:"createdAt"`
	UpdatedAt     time.Time `json:"updatedAt"`

	cancel context.CancelFunc
	stdin  io.WriteCloser
	mu     sync.Mutex
}

type bgTaskManager struct {
	state *serverState

	mu    sync.RWMutex
	tasks map[string]*bgTask
}

func newBGTaskManager(s *serverState) *bgTaskManager {
	return &bgTaskManager{
		state: s,
		tasks: map[string]*bgTask{},
	}
}

func (tm *bgTaskManager) startCommand(command, label string) (*bgTask, error) {
	if strings.TrimSpace(command) == "" {
		return nil, fmt.Errorf("command is required")
	}
	id := "task-" + randHex(5)
	if label == "" {
		label = truncateStr(command, 48)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cmd := exec.CommandContext(ctx, "bash", "-lc", command)
	if tm.state != nil && tm.state.workspace != "" {
		cmd.Dir = tm.state.workspace
	}
	stdin, _ := cmd.StdinPipe()
	var buf bytes.Buffer
	cmd.Stdout = &buf
	cmd.Stderr = &buf
	if err := cmd.Start(); err != nil {
		cancel()
		return nil, err
	}
	now := time.Now()
	t := &bgTask{
		ID:        id,
		Kind:      "command",
		Label:     label,
		Command:   command,
		Status:    "running",
		CreatedAt: now,
		UpdatedAt: now,
		cancel:    cancel,
		stdin:     stdin,
	}
	tm.mu.Lock()
	tm.tasks[id] = t
	tm.mu.Unlock()

	go func() {
		err := cmd.Wait()
		t.mu.Lock()
		out := buf.String()
		if len(out) > 32*1024 {
			out = out[len(out)-32*1024:]
		}
		t.Output = out
		t.UpdatedAt = time.Now()
		if t.Status == "killed" {
			t.mu.Unlock()
			return
		}
		if err != nil {
			t.Status = "failed"
			t.Error = err.Error()
			if cmd.ProcessState != nil {
				t.ExitCode = cmd.ProcessState.ExitCode()
			}
		} else {
			t.Status = "completed"
			t.ExitCode = 0
		}
		t.mu.Unlock()
	}()
	return t, nil
}

func (tm *bgTaskManager) scheduleTimer(durationSec int, prompt string, onFire func(ctx context.Context, prompt string)) (*bgTask, error) {
	if durationSec <= 0 {
		return nil, fmt.Errorf("durationSeconds must be > 0")
	}
	id := "timer-" + randHex(5)
	ctx, cancel := context.WithCancel(context.Background())
	now := time.Now()
	t := &bgTask{
		ID:            id,
		Kind:          "timer",
		Label:         fmt.Sprintf("Timer %ds: %s", durationSec, truncateStr(prompt, 32)),
		Prompt:        prompt,
		Status:        "running",
		MaxIterations: 1,
		CreatedAt:     now,
		UpdatedAt:     now,
		cancel:        cancel,
	}
	tm.mu.Lock()
	tm.tasks[id] = t
	tm.mu.Unlock()

	go func() {
		timer := time.NewTimer(time.Duration(durationSec) * time.Second)
		defer timer.Stop()
		select {
		case <-ctx.Done():
			t.mu.Lock()
			if t.Status == "running" {
				t.Status = "killed"
			}
			t.UpdatedAt = time.Now()
			t.mu.Unlock()
		case <-timer.C:
			if onFire != nil {
				onFire(ctx, prompt)
			}
			t.mu.Lock()
			t.Iterations = 1
			t.Output = "fired at " + time.Now().UTC().Format(time.RFC3339)
			t.Status = "completed"
			t.UpdatedAt = time.Now()
			t.mu.Unlock()
		}
	}()
	return t, nil
}

func (tm *bgTaskManager) scheduleCron(cronExpr, prompt string, maxIter int, onFire func(ctx context.Context, prompt string)) (*bgTask, error) {
	cronExpr = strings.TrimSpace(cronExpr)
	if len(strings.Fields(cronExpr)) != 5 {
		return nil, fmt.Errorf("cronExpression must have 5 fields")
	}
	id := "cron-" + randHex(5)
	ctx, cancel := context.WithCancel(context.Background())
	now := time.Now()
	t := &bgTask{
		ID:            id,
		Kind:          "cron",
		Label:         fmt.Sprintf("Cron (%s): %s", cronExpr, truncateStr(prompt, 28)),
		Cron:          cronExpr,
		Prompt:        prompt,
		Status:        "running",
		MaxIterations: maxIter,
		CreatedAt:     now,
		UpdatedAt:     now,
		cancel:        cancel,
	}
	tm.mu.Lock()
	tm.tasks[id] = t
	tm.mu.Unlock()

	go func() {
		ticker := time.NewTicker(20 * time.Second)
		defer ticker.Stop()
		lastMinute := ""
		for {
			select {
			case <-ctx.Done():
				t.mu.Lock()
				if t.Status == "running" {
					t.Status = "killed"
				}
				t.UpdatedAt = time.Now()
				t.mu.Unlock()
				return
			case now := <-ticker.C:
				utc := now.UTC()
				mk := utc.Format("2006-01-02 15:04")
				if mk == lastMinute {
					continue
				}
				if CronMatches(cronExpr, utc) {
					lastMinute = mk
					if onFire != nil {
						onFire(ctx, prompt)
					}
					t.mu.Lock()
					t.Iterations++
					t.Output = fmt.Sprintf("last fired at %s (iter %d)", utc.Format(time.RFC3339), t.Iterations)
					t.UpdatedAt = time.Now()
					done := t.MaxIterations > 0 && t.Iterations >= t.MaxIterations
					if done {
						t.Status = "completed"
					}
					t.mu.Unlock()
					if done {
						return
					}
				}
			}
		}
	}()
	return t, nil
}

type bgTaskView struct {
	ID            string    `json:"taskId"`
	Kind          string    `json:"kind"` // "command", "timer", "cron"
	Label         string    `json:"label"`
	Command       string    `json:"command,omitempty"`
	Cron          string    `json:"cron,omitempty"`
	Prompt        string    `json:"prompt,omitempty"`
	Status        string    `json:"status"` // "running", "completed", "failed", "killed"
	ExitCode      int       `json:"exitCode,omitempty"`
	Iterations    int       `json:"iterations,omitempty"`
	MaxIterations int       `json:"maxIterations,omitempty"`
	Output        string    `json:"output,omitempty"`
	Error         string    `json:"error,omitempty"`
	CreatedAt     time.Time `json:"createdAt"`
	UpdatedAt     time.Time `json:"updatedAt"`
}

func (t *bgTask) snapshotLocked() bgTaskView {
	return bgTaskView{
		ID:            t.ID,
		Kind:          t.Kind,
		Label:         t.Label,
		Command:       t.Command,
		Cron:          t.Cron,
		Prompt:        t.Prompt,
		Status:        t.Status,
		ExitCode:      t.ExitCode,
		Iterations:    t.Iterations,
		MaxIterations: t.MaxIterations,
		Output:        t.Output,
		Error:         t.Error,
		CreatedAt:     t.CreatedAt,
		UpdatedAt:     t.UpdatedAt,
	}
}

func (tm *bgTaskManager) list() []bgTaskView {
	tm.mu.RLock()
	defer tm.mu.RUnlock()
	out := make([]bgTaskView, 0, len(tm.tasks))
	for _, t := range tm.tasks {
		t.mu.Lock()
		out = append(out, t.snapshotLocked())
		t.mu.Unlock()
	}
	sort.Slice(out, func(i, j int) bool { return out[i].CreatedAt.After(out[j].CreatedAt) })
	return out
}

func (tm *bgTaskManager) get(id string) (bgTaskView, bool) {
	tm.mu.RLock()
	t, ok := tm.tasks[id]
	tm.mu.RUnlock()
	if !ok {
		return bgTaskView{}, false
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.snapshotLocked(), true
}

func (tm *bgTaskManager) sendInput(id, input string) error {
	tm.mu.RLock()
	t := tm.tasks[id]
	tm.mu.RUnlock()
	if t == nil {
		return fmt.Errorf("task not found: %s", id)
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.stdin == nil {
		return fmt.Errorf("task %s does not accept stdin", id)
	}
	_, err := io.WriteString(t.stdin, input)
	return err
}

func (tm *bgTaskManager) kill(id string) bool {
	tm.mu.RLock()
	t := tm.tasks[id]
	tm.mu.RUnlock()
	if t == nil {
		return false
	}
	t.mu.Lock()
	t.Status = "killed"
	t.UpdatedAt = time.Now()
	cancel := t.cancel
	stdin := t.stdin
	t.mu.Unlock()
	if stdin != nil {
		_ = stdin.Close()
	}
	if cancel != nil {
		cancel()
	}
	return true
}

func (tm *bgTaskManager) closeAll() {
	tm.mu.RLock()
	ids := make([]string, 0, len(tm.tasks))
	for id := range tm.tasks {
		ids = append(ids, id)
	}
	tm.mu.RUnlock()
	for _, id := range ids {
		tm.kill(id)
	}
}

func (tm *bgTaskManager) toolSchemas() []map[string]any {
	return []map[string]any{
		{
			"type": "function",
			"function": map[string]any{
				"name":        "schedule",
				"description": "Schedule a one-shot timer (durationSeconds) or recurring cron job (cronExpression) that triggers a prompt.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"durationSeconds": map[string]any{"type": "integer"},
						"cronExpression":  map[string]any{"type": "string"},
						"prompt":          map[string]any{"type": "string"},
						"maxIterations":   map[string]any{"type": "integer"},
					},
					"required": []string{"prompt"},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "manage_task",
				"description": "Manage background tasks/timers/crons: list, status, kill, send_input, or start.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"action":  map[string]any{"type": "string", "enum": []string{"list", "status", "kill", "send_input", "start"}},
						"taskId":  map[string]any{"type": "string"},
						"input":   map[string]any{"type": "string"},
						"command": map[string]any{"type": "string"},
					},
					"required": []string{"action"},
				},
			},
		},
	}
}

func (tm *bgTaskManager) execTool(name, argsJSON string) (string, bool) {
	args := map[string]any{}
	_ = json.Unmarshal([]byte(argsJSON), &args)
	switch name {
	case "schedule":
		prompt := compatFirstStr(args, "prompt", "Prompt")
		dur := toInt(args["durationSeconds"])
		cronExpr := compatFirstStr(args, "cronExpression", "cron")
		maxIter := toInt(args["maxIterations"])
		onFire := func(ctx context.Context, p string) {
			if tm.state != nil && tm.state.automations != nil {
				_, _ = tm.state.automations.CreateAutomation(Automation{
					Name:   "Scheduled: " + truncateStr(p, 32),
					Prompt: p,
					Cron:   cronExpr,
				})
			}
		}
		var (
			task *bgTask
			err  error
		)
		if cronExpr != "" {
			task, err = tm.scheduleCron(cronExpr, prompt, maxIter, onFire)
		} else {
			task, err = tm.scheduleTimer(dur, prompt, onFire)
		}
		if err != nil {
			return fmtErrJSON(err), true
		}
		b, _ := json.Marshal(map[string]any{"ok": true, "task": task})
		return string(b), true

	case "manage_task":
		action := strings.ToLower(compatFirstStr(args, "action", "Action"))
		id := compatFirstStr(args, "taskId", "id", "TaskId")
		switch action {
		case "list":
			b, _ := json.Marshal(map[string]any{"tasks": tm.list()})
			return string(b), true
		case "status":
			t, ok := tm.get(id)
			if !ok {
				return fmtErrJSON(fmt.Errorf("task not found: %s", id)), true
			}
			b, _ := json.Marshal(t)
			return string(b), true
		case "kill":
			b, _ := json.Marshal(map[string]any{"ok": tm.kill(id), "taskId": id})
			return string(b), true
		case "send_input":
			err := tm.sendInput(id, compatFirstStr(args, "input", "Input"))
			if err != nil {
				return fmtErrJSON(err), true
			}
			b, _ := json.Marshal(map[string]any{"ok": true, "taskId": id})
			return string(b), true
		case "start":
			t, err := tm.startCommand(compatFirstStr(args, "command"), compatFirstStr(args, "label"))
			if err != nil {
				return fmtErrJSON(err), true
			}
			b, _ := json.Marshal(map[string]any{"ok": true, "task": t})
			return string(b), true
		default:
			return fmtErrJSON(fmt.Errorf("unknown manage_task action: %s", action)), true
		}
	default:
		return "", false
	}
}

func (tm *bgTaskManager) handleTasksHTTP(w http.ResponseWriter, r *http.Request) {
	switch r.Method {
	case http.MethodGet:
		writeJSON(w, http.StatusOK, map[string]any{"tasks": tm.list()})
	case http.MethodPost:
		var body struct {
			Command string `json:"command"`
			Label   string `json:"label"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		t, err := tm.startCommand(body.Command, body.Label)
		if err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "task": t})
	default:
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
	}
}

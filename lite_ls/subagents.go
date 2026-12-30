package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

type subagentTypeDef struct {
	Name             string `json:"name"`
	Description      string `json:"description"`
	SystemPrompt     string `json:"systemPrompt"`
	EnableWriteTools bool   `json:"enableWriteTools"`
	EnableMCPTools   bool   `json:"enableMCPTools"`
}

type subagentMessage struct {
	ID        string    `json:"id"`
	From      string    `json:"from"`
	To        string    `json:"to"`
	Content   string    `json:"content"`
	Timestamp time.Time `json:"timestamp"`
}

type subagentInstance struct {
	ID          string            `json:"conversationId"`
	TypeName    string            `json:"typeName"`
	Role        string            `json:"role"`
	Model       string            `json:"model"`
	Workspace   string            `json:"workspace"`
	WorktreeDir string            `json:"worktreeDir,omitempty"`
	Status      string            `json:"status"` // "running", "completed", "failed", "killed"
	Outcome     string            `json:"outcome,omitempty"`
	Result      string            `json:"result,omitempty"`
	Error       string            `json:"error,omitempty"`
	Turns       int               `json:"turns"`
	CreatedAt   time.Time         `json:"createdAt"`
	UpdatedAt   time.Time         `json:"updatedAt"`
	Messages    []subagentMessage `json:"messages,omitempty"`

	inbox  chan subagentMessage
	cancel context.CancelFunc
}

type swarmBoardPost struct {
	ID        string    `json:"id"`
	Author    string    `json:"author"`
	Mentions  []string  `json:"mentions,omitempty"`
	Content   string    `json:"content"`
	Timestamp time.Time `json:"timestamp"`
}

type swarmWorker struct {
	Name           string `json:"name"`
	ConversationID string `json:"conversationId"`
	Model          string `json:"model"`
	Status         string `json:"status"`
	Brief          string `json:"brief"`
}

type subagentManager struct {
	state *serverState

	mu        sync.RWMutex
	defs      map[string]subagentTypeDef
	instances map[string]*subagentInstance
	board     []swarmBoardPost
	workers   map[string]*swarmWorker
	swarmGoal string
}

func newSubagentManager(s *serverState) *subagentManager {
	defs := map[string]subagentTypeDef{
		"self": {
			Name:             "self",
			Description:      "Full-capability subagent inheriting tools and workspace.",
			SystemPrompt:     "You are a focused autonomous subagent. Complete your assigned task and return a concise, verified summary.",
			EnableWriteTools: true,
			EnableMCPTools:   true,
		},
		"research": {
			Name:             "research",
			Description:      "Read-only research subagent for codebase exploration and analysis.",
			SystemPrompt:     "You are a read-only research subagent. Do not modify files. Inspect code and return concise findings with file paths and line numbers.",
			EnableWriteTools: false,
			EnableMCPTools:   false,
		},
		"browser": {
			Name:             "browser",
			Description:      "Browser automation subagent using headless/live Chromium CDP.",
			SystemPrompt:     "You are a browser subagent. Use browser_* tools to navigate, inspect, click, type, and verify pages.",
			EnableWriteTools: false,
			EnableMCPTools:   false,
		},
		"coder": {
			Name:             "coder",
			Description:      "Focused coding subagent for implementing and testing scoped changes.",
			SystemPrompt:     "You are a senior software engineer subagent. Make minimal, clean, verified edits to complete your assigned task.",
			EnableWriteTools: true,
			EnableMCPTools:   true,
		},
		"verifier": {
			Name:             "verifier",
			Description:      "Verification subagent that runs checks, tests, and reviews diffs.",
			SystemPrompt:     "You are a verification subagent. Run tests, inspect outputs, and report pass/fail evidence clearly.",
			EnableWriteTools: false,
			EnableMCPTools:   false,
		},
	}
	return &subagentManager{
		state:     s,
		defs:      defs,
		instances: map[string]*subagentInstance{},
		workers:   map[string]*swarmWorker{},
	}
}

func mainLoopMaxTurns() int {
	if raw := strings.TrimSpace(os.Getenv("LITE_LS_MAX_TURNS")); raw != "" {
		if n, err := strconv.Atoi(raw); err == nil && n > 0 && n <= 100 {
			return n
		}
	}
	return 24
}

func subagentMaxTurns() int {
	if raw := strings.TrimSpace(os.Getenv("LITE_LS_SUBAGENT_MAX_TURNS")); raw != "" {
		if n, err := strconv.Atoi(raw); err == nil && n > 0 && n <= 64 {
			return n
		}
	}
	return 16
}

// compactMessages keeps system prompt + first user message + recent messages within maxChars.
func compactMessages(msgs []map[string]any, maxChars int) []map[string]any {
	if maxChars <= 0 {
		maxChars = 120000
	}
	total := 0
	for _, m := range msgs {
		total += len(fmt.Sprint(m["content"]))
	}
	if total <= maxChars || len(msgs) <= 6 {
		return msgs
	}
	head := 0
	if len(msgs) > 0 && fmt.Sprint(msgs[0]["role"]) == "system" {
		head = 1
	}
	keepHead := msgs[:head]
	if head < len(msgs) {
		keepHead = append(keepHead, msgs[head])
		head++
	}
	// Keep as many trailing messages as fit in budget.
	tailBudget := maxChars * 3 / 4
	used := 0
	cut := len(msgs)
	for i := len(msgs) - 1; i >= head; i-- {
		sz := len(fmt.Sprint(msgs[i]["content"]))
		if used+sz > tailBudget && i < len(msgs)-2 {
			break
		}
		used += sz
		cut = i
	}
	dropped := cut - head
	if dropped <= 0 {
		return msgs
	}
	out := make([]map[string]any, 0, len(keepHead)+1+(len(msgs)-cut))
	out = append(out, keepHead...)
	out = append(out, map[string]any{
		"role":    "system",
		"content": fmt.Sprintf("[context compacted: %d earlier intermediate message(s) omitted to stay within token budget]", dropped),
	})
	out = append(out, msgs[cut:]...)
	return out
}

func (sm *subagentManager) toolSchemas() []map[string]any {
	return []map[string]any{
		{
			"type": "function",
			"function": map[string]any{
				"name":        "define_subagent",
				"description": "Define a reusable local subagent type.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"name":             map[string]any{"type": "string"},
						"description":      map[string]any{"type": "string"},
						"systemPrompt":     map[string]any{"type": "string"},
						"enableWriteTools": map[string]any{"type": "boolean"},
						"enableMCPTools":   map[string]any{"type": "boolean"},
					},
					"required": []string{"name", "systemPrompt"},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "invoke_subagent",
				"description": "Launch a local subagent goroutine to perform a scoped task asynchronously.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"typeName":  map[string]any{"type": "string", "description": "Subagent type (self, research, browser, coder, verifier, or custom)"},
						"role":      map[string]any{"type": "string", "description": "Short role label"},
						"prompt":    map[string]any{"type": "string", "description": "Task instructions for the subagent"},
						"model":     map[string]any{"type": "string", "description": "Optional model override"},
						"workspace": map[string]any{"type": "string", "description": "inherit (default) or branch (isolated git worktree)"},
					},
					"required": []string{"typeName", "prompt"},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "manage_subagents",
				"description": "List, inspect, or kill running local subagents.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"action":          map[string]any{"type": "string", "enum": []string{"list", "kill", "kill_all", "status"}},
						"conversationIds": map[string]any{"type": "array", "items": map[string]any{"type": "string"}},
					},
					"required": []string{"action"},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "send_message",
				"description": "Send a message to a running local subagent by conversationId.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"recipient": map[string]any{"type": "string"},
						"message":   map[string]any{"type": "string"},
					},
					"required": []string{"recipient", "message"},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "swarm",
				"description": "Coordinate parallel local swarm workers sharing a message board.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"action":    map[string]any{"type": "string", "enum": []string{"status", "title", "add", "kill", "post", "board"}},
						"name":      map[string]any{"type": "string"},
						"brief":     map[string]any{"type": "string"},
						"title":     map[string]any{"type": "string"},
						"model":     map[string]any{"type": "string"},
						"n":         map[string]any{"type": "integer"},
						"tasks":     map[string]any{"type": "array", "items": map[string]any{"type": "string"}},
						"workspace": map[string]any{"type": "string"},
					},
					"required": []string{"action"},
				},
			},
		},
	}
}

func (sm *subagentManager) define(def subagentTypeDef) error {
	name := strings.TrimSpace(def.Name)
	if name == "" {
		return fmt.Errorf("subagent name is required")
	}
	def.Name = name
	sm.mu.Lock()
	sm.defs[name] = def
	sm.mu.Unlock()
	return nil
}

func (sm *subagentManager) createWorktree(baseWS, cid string) (string, error) {
	if strings.TrimSpace(baseWS) == "" {
		return "", fmt.Errorf("empty workspace")
	}
	dir := filepath.Join(os.TempDir(), "lite_ls_wt_"+cid)
	cmd := exec.Command("git", "-C", baseWS, "worktree", "add", "--detach", dir, "HEAD")
	if out, err := cmd.CombinedOutput(); err != nil {
		return "", fmt.Errorf("git worktree add failed: %s (%w)", strings.TrimSpace(string(out)), err)
	}
	return dir, nil
}

func removeWorktree(baseWS, dir string) {
	if dir == "" {
		return
	}
	if baseWS != "" {
		_ = exec.Command("git", "-C", baseWS, "worktree", "remove", "--force", dir).Run()
	}
	_ = os.RemoveAll(dir)
}

func (sm *subagentManager) invoke(parentCtx context.Context, typeName, role, prompt, model, wsMode string) (*subagentInstance, error) {
	if strings.TrimSpace(typeName) == "" {
		typeName = "self"
	}
	if strings.TrimSpace(prompt) == "" {
		return nil, fmt.Errorf("prompt is required")
	}
	sm.mu.RLock()
	def, ok := sm.defs[typeName]
	sm.mu.RUnlock()
	if !ok {
		def = subagentTypeDef{
			Name:             typeName,
			Description:      "Custom subagent",
			SystemPrompt:     "You are a focused autonomous subagent.",
			EnableWriteTools: typeName != "research" && typeName != "verifier",
			EnableMCPTools:   true,
		}
	}

	cid := "sub-" + randHex(5)
	ws := sm.state.workspace
	wtDir := ""
	if strings.EqualFold(strings.TrimSpace(wsMode), "branch") {
		if d, err := sm.createWorktree(ws, cid); err == nil {
			wtDir = d
			ws = d
		}
	}
	if strings.TrimSpace(model) == "" {
		model = "gemini-2.5-flash"
	}
	if strings.TrimSpace(role) == "" {
		role = typeName
	}

	ctx, cancel := context.WithCancel(context.Background())
	if parentCtx != nil {
		if dl, ok := parentCtx.Deadline(); ok {
			ctx, cancel = context.WithDeadline(context.Background(), dl.Add(2*time.Minute))
		}
	}
	now := time.Now()
	inst := &subagentInstance{
		ID:          cid,
		TypeName:    def.Name,
		Role:        role,
		Model:       model,
		Workspace:   ws,
		WorktreeDir: wtDir,
		Status:      "running",
		Outcome:     "OUTCOME_PENDING",
		CreatedAt:   now,
		UpdatedAt:   now,
		inbox:       make(chan subagentMessage, 16),
		cancel:      cancel,
	}

	sm.mu.Lock()
	sm.instances[cid] = inst
	sm.mu.Unlock()

	// Create child trajectory record so UI/RPCs can inspect it.
	sm.state.mu.Lock()
	if sm.state.trajs == nil {
		sm.state.trajs = map[string]*trajRec{}
	}
	sm.state.trajs[cid] = &trajRec{
		CascadeID: cid,
		Title:     fmt.Sprintf("[%s] %s", role, truncateStr(prompt, 36)),
		Model:     model,
		Status:    "CASCADE_RUN_STATUS_RUNNING",
		Steps:     []stepRec{{Index: 0, Role: "user", StepType: "CORTEX_STEP_TYPE_USER_INPUT", Content: prompt, CreatedAt: now}},
		CreatedAt: now,
		UpdatedAt: now,
	}
	sm.state.mu.Unlock()

	go sm.runSubagent(ctx, inst, def, prompt)
	return inst, nil
}

func truncateStr(s string, max int) string {
	s = strings.TrimSpace(s)
	if len(s) <= max {
		return s
	}
	return s[:max] + "..."
}

func (sm *subagentManager) runSubagent(ctx context.Context, inst *subagentInstance, def subagentTypeDef, prompt string) {
	defer func() {
		inst.cancel()
		sm.mu.Lock()
		inst.UpdatedAt = time.Now()
		sm.mu.Unlock()
	}()

	resolvedModel := sm.state.resolveProxyModel(inst.Model)
	tools := sm.filterTools(def)
	msgs := []map[string]any{
		{"role": "system", "content": def.SystemPrompt + "\nWorkspace: " + inst.Workspace},
		{"role": "user", "content": prompt},
	}

	maxT := subagentMaxTurns()
	var finalReply string
	var runErr error
	for turn := 0; turn < maxT; turn++ {
		if ctx.Err() != nil {
			runErr = ctx.Err()
			break
		}
		// Drain any queued messages from parent/peers.
		for drained := true; drained; {
			select {
			case m := <-inst.inbox:
				msgs = append(msgs, map[string]any{
					"role":    "user",
					"content": fmt.Sprintf("[message from %s]: %s", m.From, m.Content),
				})
			default:
				drained = false
			}
		}

		msgs = compactMessages(msgs, 100000)
		reply, _, calls, err := sm.state.proxy.StreamChatWithTools(ctx, resolvedModel, msgs, tools, nil)
		if err != nil {
			runErr = err
			break
		}
		sm.mu.Lock()
		inst.Turns = turn + 1
		inst.UpdatedAt = time.Now()
		sm.mu.Unlock()

		if len(calls) == 0 {
			finalReply = reply
			break
		}
		var rawCalls []map[string]any
		for _, tc := range calls {
			id := tc.ID
			if id == "" {
				id = "subcall_" + randHex(4)
			}
			rawCalls = append(rawCalls, map[string]any{
				"id":   id,
				"type": "function",
				"function": map[string]any{
					"name":      tc.Name,
					"arguments": tc.Args.String(),
				},
			})
		}
		msgs = append(msgs, map[string]any{"role": "assistant", "content": reply, "tool_calls": rawCalls})
		for _, rc := range rawCalls {
			fn := rc["function"].(map[string]any)
			tName := fmt.Sprint(fn["name"])
			tArgs := fmt.Sprint(fn["arguments"])
			res := sm.state.executeAnyTool(ctx, inst.Workspace, tName, tArgs)
			msgs = append(msgs, map[string]any{
				"role":         "tool",
				"tool_call_id": fmt.Sprint(rc["id"]),
				"name":         tName,
				"content":      res,
			})
		}
	}

	sm.mu.Lock()
	if inst.Status == "killed" {
		sm.mu.Unlock()
		return
	}
	if runErr != nil {
		inst.Status = "failed"
		inst.Outcome = "OUTCOME_FAILURE"
		inst.Error = runErr.Error()
		finalReply = "Error: " + runErr.Error()
	} else {
		inst.Status = "completed"
		inst.Outcome = "OUTCOME_SUCCESS"
		inst.Result = finalReply
	}
	inst.UpdatedAt = time.Now()
	sm.mu.Unlock()

	sm.state.mu.Lock()
	if tr := sm.state.trajs[inst.ID]; tr != nil {
		tr.Steps = append(tr.Steps, stepRec{
			Index:     len(tr.Steps),
			Role:      "assistant",
			StepType:  "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
			Content:   finalReply,
			CreatedAt: time.Now(),
		})
		tr.Status = "CASCADE_RUN_STATUS_IDLE"
		tr.UpdatedAt = time.Now()
	}
	sm.state.mu.Unlock()
	sm.state.broadcastSummary(inst.ID)
}

func (sm *subagentManager) filterTools(def subagentTypeDef) []map[string]any {
	all := append(builtinToolSchemas(), webSearchToolSchemas()...)
	if def.EnableMCPTools && sm.state.mcp != nil {
		all = append(all, sm.state.mcp.toolSchemas()...)
	}
	if def.Name == "browser" && sm.state.browser != nil {
		all = append(all, sm.state.browser.toolSchemas()...)
	}
	if sm.state.semantic != nil {
		all = append(all, sm.state.semantic.toolSchemas()...)
	}
	if def.EnableWriteTools {
		return all
	}
	var out []map[string]any
	for _, t := range all {
		fn, _ := t["function"].(map[string]any)
		name := fmt.Sprint(fn["name"])
		if name == "write_file" || name == "edit_file" || name == "run_command" {
			continue
		}
		out = append(out, t)
	}
	return out
}

func (sm *subagentManager) sendMessage(recipient, from, content string) error {
	sm.mu.RLock()
	inst := sm.instances[recipient]
	sm.mu.RUnlock()
	if inst == nil {
		return fmt.Errorf("subagent not found: %s", recipient)
	}
	msg := subagentMessage{
		ID:        "msg-" + randHex(4),
		From:      from,
		To:        recipient,
		Content:   content,
		Timestamp: time.Now(),
	}
	sm.mu.Lock()
	inst.Messages = append(inst.Messages, msg)
	inst.UpdatedAt = time.Now()
	sm.mu.Unlock()
	select {
	case inst.inbox <- msg:
	default:
	}
	return nil
}

func (sm *subagentManager) list() []*subagentInstance {
	sm.mu.RLock()
	defer sm.mu.RUnlock()
	out := make([]*subagentInstance, 0, len(sm.instances))
	for _, inst := range sm.instances {
		cp := *inst
		out = append(out, &cp)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].CreatedAt.After(out[j].CreatedAt) })
	return out
}

func (sm *subagentManager) get(cid string) (*subagentInstance, bool) {
	sm.mu.RLock()
	defer sm.mu.RUnlock()
	inst, ok := sm.instances[cid]
	if !ok {
		return nil, false
	}
	cp := *inst
	return &cp, true
}

func (sm *subagentManager) kill(cid string) bool {
	sm.mu.Lock()
	inst, ok := sm.instances[cid]
	if !ok {
		sm.mu.Unlock()
		return false
	}
	inst.Status = "killed"
	inst.Outcome = "OUTCOME_CANCELLED"
	inst.UpdatedAt = time.Now()
	wt := inst.WorktreeDir
	cancel := inst.cancel
	sm.mu.Unlock()
	if cancel != nil {
		cancel()
	}
	if wt != "" {
		removeWorktree(sm.state.workspace, wt)
	}
	return true
}

func (sm *subagentManager) killAll() int {
	sm.mu.RLock()
	ids := make([]string, 0, len(sm.instances))
	for id := range sm.instances {
		ids = append(ids, id)
	}
	sm.mu.RUnlock()
	count := 0
	for _, id := range ids {
		if sm.kill(id) {
			count++
		}
	}
	return count
}

func (sm *subagentManager) closeAll() {
	sm.killAll()
}

func (sm *subagentManager) postBoard(author, content string) swarmBoardPost {
	var mentions []string
	for _, tok := range strings.Fields(content) {
		if strings.HasPrefix(tok, "@") && len(tok) > 1 {
			m := strings.Trim(strings.TrimPrefix(tok, "@"), ",.:;!?")
			if m != "" {
				mentions = append(mentions, m)
			}
		}
	}
	post := swarmBoardPost{
		ID:        "post-" + randHex(4),
		Author:    author,
		Mentions:  mentions,
		Content:   content,
		Timestamp: time.Now(),
	}
	sm.mu.Lock()
	sm.board = append(sm.board, post)
	if len(sm.board) > 200 {
		sm.board = sm.board[len(sm.board)-200:]
	}
	var notifyIDs []string
	for _, m := range mentions {
		if w, ok := sm.workers[m]; ok {
			notifyIDs = append(notifyIDs, w.ConversationID)
		}
	}
	sm.mu.Unlock()
	for _, cid := range notifyIDs {
		_ = sm.sendMessage(cid, author, content)
	}
	return post
}

func (sm *subagentManager) swarmStatus() map[string]any {
	sm.mu.RLock()
	defer sm.mu.RUnlock()
	workers := make([]map[string]any, 0, len(sm.workers))
	for _, w := range sm.workers {
		st := w.Status
		if inst, ok := sm.instances[w.ConversationID]; ok {
			st = inst.Status
		}
		workers = append(workers, map[string]any{
			"name":           w.Name,
			"conversationId": w.ConversationID,
			"model":          w.Model,
			"status":         st,
			"brief":          w.Brief,
		})
	}
	return map[string]any{
		"title":   sm.swarmGoal,
		"workers": workers,
		"board":   sm.board,
	}
}

func (sm *subagentManager) execTool(ctx context.Context, name, argsJSON string) (string, bool) {
	args := map[string]any{}
	_ = json.Unmarshal([]byte(argsJSON), &args)
	switch name {
	case "define_subagent":
		def := subagentTypeDef{
			Name:             compatFirstStr(args, "name"),
			Description:      compatFirstStr(args, "description"),
			SystemPrompt:     compatFirstStr(args, "systemPrompt", "system_prompt"),
			EnableWriteTools: toBoolDefault(args["enableWriteTools"], false),
			EnableMCPTools:   toBoolDefault(args["enableMCPTools"], false),
		}
		if err := sm.define(def); err != nil {
			return "Error: " + err.Error(), true
		}
		b, _ := json.Marshal(map[string]any{"ok": true, "defined": def.Name})
		return string(b), true

	case "invoke_subagent":
		inst, err := sm.invoke(
			ctx,
			compatFirstStr(args, "typeName", "type_name", "TypeName"),
			compatFirstStr(args, "role", "Role"),
			compatFirstStr(args, "prompt", "Prompt"),
			compatFirstStr(args, "model", "Model"),
			compatFirstStr(args, "workspace", "Workspace"),
		)
		if err != nil {
			return "Error: " + err.Error(), true
		}
		b, _ := json.Marshal(map[string]any{
			"ok":             true,
			"conversationId": inst.ID,
			"status":         inst.Status,
			"role":           inst.Role,
			"workspace":      inst.Workspace,
		})
		return string(b), true

	case "manage_subagents":
		action := strings.ToLower(compatFirstStr(args, "action", "Action"))
		switch action {
		case "list", "status":
			b, _ := json.Marshal(map[string]any{"subagents": sm.list()})
			return string(b), true
		case "kill":
			killed := 0
			if arr, ok := args["conversationIds"].([]any); ok {
				for _, v := range arr {
					if sm.kill(fmt.Sprint(v)) {
						killed++
					}
				}
			}
			b, _ := json.Marshal(map[string]any{"ok": true, "killed": killed})
			return string(b), true
		case "kill_all":
			b, _ := json.Marshal(map[string]any{"ok": true, "killed": sm.killAll()})
			return string(b), true
		default:
			return "Error: unknown manage_subagents action: " + action, true
		}

	case "send_message":
		rec := compatFirstStr(args, "recipient", "Recipient")
		msg := compatFirstStr(args, "message", "Message")
		if err := sm.sendMessage(rec, "coordinator", msg); err != nil {
			return "Error: " + err.Error(), true
		}
		b, _ := json.Marshal(map[string]any{"ok": true, "recipient": rec})
		return string(b), true

	case "swarm":
		action := strings.ToLower(compatFirstStr(args, "action"))
		switch action {
		case "status":
			b, _ := json.Marshal(sm.swarmStatus())
			return string(b), true
		case "board":
			sm.mu.RLock()
			b, _ := json.Marshal(map[string]any{"board": sm.board})
			sm.mu.RUnlock()
			return string(b), true
		case "title":
			sm.mu.Lock()
			sm.swarmGoal = compatFirstStr(args, "title")
			sm.mu.Unlock()
			b, _ := json.Marshal(map[string]any{"ok": true, "title": sm.swarmGoal})
			return string(b), true
		case "post":
			post := sm.postBoard(compatFirstStr(args, "name"), compatFirstStr(args, "brief", "message"))
			b, _ := json.Marshal(post)
			return string(b), true
		case "kill":
			wName := compatFirstStr(args, "name")
			sm.mu.Lock()
			w := sm.workers[wName]
			delete(sm.workers, wName)
			sm.mu.Unlock()
			if w != nil {
				sm.kill(w.ConversationID)
			}
			b, _ := json.Marshal(map[string]any{"ok": true, "killed": wName})
			return string(b), true
		case "add":
			baseName := compatFirstStr(args, "name")
			if baseName == "" {
				baseName = "worker"
			}
			brief := compatFirstStr(args, "brief")
			model := compatFirstStr(args, "model")
			wsMode := compatFirstStr(args, "workspace")
			var tasks []string
			if arr, ok := args["tasks"].([]any); ok {
				for _, t := range arr {
					tasks = append(tasks, fmt.Sprint(t))
				}
			}
			n := toInt(args["n"])
			var spawned []map[string]any
			if len(tasks) > 0 {
				for i, t := range tasks {
					wn := fmt.Sprintf("%s-%d", baseName, i+1)
					wb := brief + "\nTask slice: " + t
					inst, err := sm.invoke(ctx, "coder", wn, wb, model, wsMode)
					if err != nil {
						continue
					}
					sm.mu.Lock()
					sm.workers[wn] = &swarmWorker{Name: wn, ConversationID: inst.ID, Model: inst.Model, Status: inst.Status, Brief: wb}
					sm.mu.Unlock()
					sm.postBoard("coordinator", "@"+wn+" "+wb)
					spawned = append(spawned, map[string]any{"name": wn, "conversationId": inst.ID})
				}
			} else if n > 1 {
				for i := 0; i < n; i++ {
					wn := fmt.Sprintf("%s-%d", baseName, i+1)
					inst, err := sm.invoke(ctx, "coder", wn, brief, model, wsMode)
					if err != nil {
						continue
					}
					sm.mu.Lock()
					sm.workers[wn] = &swarmWorker{Name: wn, ConversationID: inst.ID, Model: inst.Model, Status: inst.Status, Brief: brief}
					sm.mu.Unlock()
					sm.postBoard("coordinator", "@"+wn+" "+brief)
					spawned = append(spawned, map[string]any{"name": wn, "conversationId": inst.ID})
				}
			} else {
				inst, err := sm.invoke(ctx, "coder", baseName, brief, model, wsMode)
				if err != nil {
					return "Error: " + err.Error(), true
				}
				sm.mu.Lock()
				sm.workers[baseName] = &swarmWorker{Name: baseName, ConversationID: inst.ID, Model: inst.Model, Status: inst.Status, Brief: brief}
				sm.mu.Unlock()
				sm.postBoard("coordinator", "@"+baseName+" "+brief)
				spawned = append(spawned, map[string]any{"name": baseName, "conversationId": inst.ID})
			}
			b, _ := json.Marshal(map[string]any{"ok": true, "spawned": spawned})
			return string(b), true
		default:
			return "Error: unknown swarm action: " + action, true
		}
	default:
		return "", false
	}
}

func toBoolDefault(v any, def bool) bool {
	if b, ok := v.(bool); ok {
		return b
	}
	return def
}

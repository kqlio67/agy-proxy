package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

type approvalRequest struct {
	ID         string    `json:"approvalId"`
	CascadeID  string    `json:"cascadeId"`
	ToolName   string    `json:"toolName"`
	ArgsJSON   string    `json:"argsJson"`
	Status     string    `json:"status"` // "pending", "approved", "denied", "cancelled"
	CreatedAt  time.Time `json:"createdAt"`
	ResolvedAt time.Time `json:"resolvedAt,omitempty"`
	ch         chan bool
}

type fileCheckpoint struct {
	CascadeID string
	StepIndex int
	AbsPath   string
	Existed   bool
	Data      []byte
	Mode      os.FileMode
	CreatedAt time.Time
}

type execControlManager struct {
	state *serverState

	mu          sync.Mutex
	activeRuns  map[string]context.CancelFunc
	approvals   map[string]*approvalRequest
	checkpoints map[string][]fileCheckpoint // cascadeId -> ordered list
}

func newExecControlManager(s *serverState) *execControlManager {
	return &execControlManager{
		state:       s,
		activeRuns:  map[string]context.CancelFunc{},
		approvals:   map[string]*approvalRequest{},
		checkpoints: map[string][]fileCheckpoint{},
	}
}

// --- Active run cancellation ---

func (ec *execControlManager) registerRun(parent context.Context, cid string) (context.Context, context.CancelFunc) {
	if parent == nil {
		parent = context.Background()
	}
	ctx, cancel := context.WithCancel(parent)
	if strings.TrimSpace(cid) == "" {
		return ctx, cancel
	}
	ec.mu.Lock()
	if prev, ok := ec.activeRuns[cid]; ok && prev != nil {
		prev()
	}
	ec.activeRuns[cid] = cancel
	ec.mu.Unlock()
	return ctx, func() {
		cancel()
		ec.mu.Lock()
		// Clear only if still pointing to this run.
		delete(ec.activeRuns, cid)
		ec.mu.Unlock()
	}
}

func (ec *execControlManager) cancelRun(cid string) bool {
	if strings.TrimSpace(cid) == "" {
		return false
	}
	ec.mu.Lock()
	cancel := ec.activeRuns[cid]
	delete(ec.activeRuns, cid)
	var deniedIDs []string
	for id, req := range ec.approvals {
		if req.CascadeID == cid && req.Status == "pending" {
			req.Status = "cancelled"
			req.ResolvedAt = time.Now()
			select {
			case req.ch <- false:
			default:
			}
			deniedIDs = append(deniedIDs, id)
		}
	}
	ec.mu.Unlock()
	if cancel != nil {
		cancel()
		return true
	}
	return len(deniedIDs) > 0
}

func (ec *execControlManager) forceStopTree(cid string) []string {
	var stopped []string
	if ec.cancelRun(cid) {
		stopped = append(stopped, cid)
	}
	if ec.state != nil && ec.state.subagents != nil {
		for _, inst := range ec.state.subagents.list() {
			if inst.Status == "running" {
				if ec.state.subagents.kill(inst.ID) {
					stopped = append(stopped, inst.ID)
				}
			}
		}
	}
	return stopped
}

func (ec *execControlManager) closeAll() {
	ec.mu.Lock()
	cancels := make([]context.CancelFunc, 0, len(ec.activeRuns))
	for id, c := range ec.activeRuns {
		cancels = append(cancels, c)
		delete(ec.activeRuns, id)
	}
	for _, req := range ec.approvals {
		if req.Status == "pending" {
			req.Status = "cancelled"
			req.ResolvedAt = time.Now()
			select {
			case req.ch <- false:
			default:
			}
		}
	}
	ec.mu.Unlock()
	for _, c := range cancels {
		c()
	}
}

// --- Interactive tool approvals ---

func isMutatingTool(name string) bool {
	switch name {
	case "run_command", "write_file", "edit_file", "desktop_action", "git_commit", "run_workflow":
		return true
	default:
		return false
	}
}

func permissionPresetRequiresApproval(val any) (requires bool, decided bool) {
	if val == nil {
		return false, false
	}
	if s, ok := val.(string); ok {
		norm := strings.ToUpper(strings.TrimSpace(s))
		switch norm {
		case "3", "TURBO", "PERMISSION_PRESET_TURBO":
			return false, true
		case "6", "AUTO", "PERMISSION_PRESET_AUTO":
			return false, true
		case "2", "REQUEST_REVIEW", "PERMISSION_PRESET_REQUEST_REVIEW":
			return true, true
		default:
			return false, false
		}
	}
	switch toInt(val) {
	case 3, 6:
		return false, true
	case 2:
		return true, true
	default:
		return false, false
	}
}

func (ec *execControlManager) requiresApproval(toolName string) bool {
	if !isMutatingTool(toolName) {
		return false
	}
	env := strings.ToLower(strings.TrimSpace(os.Getenv("LITE_LS_REQUIRE_APPROVAL")))
	if env == "1" || env == "true" || env == "yes" || env == "on" {
		return true
	}
	if env == "0" || env == "false" || env == "no" || env == "off" {
		return false
	}
	if ec.state != nil {
		ec.state.mu.RLock()
		us, _ := ec.state.userConfig["userSettings"].(map[string]any)
		preset, hasPreset := us["permissionPreset"]
		v, _ := ec.state.appState["requireToolApproval"].(bool)
		ec.state.mu.RUnlock()
		if hasPreset && preset != nil {
			if req, decided := permissionPresetRequiresApproval(preset); decided {
				return req
			}
		}
		return v
	}
	return false
}

func (ec *execControlManager) requestApproval(ctx context.Context, cid, toolName, argsJSON string) (bool, string, error) {
	if !ec.requiresApproval(toolName) {
		return true, "", nil
	}
	id := "apr-" + randHex(5)
	req := &approvalRequest{
		ID:        id,
		CascadeID: cid,
		ToolName:  toolName,
		ArgsJSON:  argsJSON,
		Status:    "pending",
		CreatedAt: time.Now(),
		ch:        make(chan bool, 1),
	}
	ec.mu.Lock()
	ec.approvals[id] = req
	ec.mu.Unlock()

	if ec.state != nil && cid != "" {
		ec.state.broadcastStep(cid, ec.state.buildStateUpdate(cid, "CORTEX_STEP_STATUS_WAITING_FOR_USER", false, "", ""))
	}

	timer := time.NewTimer(5 * time.Minute)
	defer timer.Stop()
	select {
	case approved := <-req.ch:
		return approved, id, nil
	case <-ctx.Done():
		ec.mu.Lock()
		if req.Status == "pending" {
			req.Status = "cancelled"
			req.ResolvedAt = time.Now()
		}
		ec.mu.Unlock()
		return false, id, ctx.Err()
	case <-timer.C:
		ec.mu.Lock()
		if req.Status == "pending" {
			req.Status = "denied"
			req.ResolvedAt = time.Now()
		}
		ec.mu.Unlock()
		return false, id, fmt.Errorf("approval %s timed out", id)
	}
}

func (ec *execControlManager) resolveApproval(approvalID string, approved bool) bool {
	ec.mu.Lock()
	defer ec.mu.Unlock()
	var req *approvalRequest
	if approvalID != "" {
		req = ec.approvals[approvalID]
	} else {
		// If caller didn't pass approvalId, resolve the most recent pending approval.
		for _, r := range ec.approvals {
			if r.Status == "pending" && (req == nil || r.CreatedAt.After(req.CreatedAt)) {
				req = r
			}
		}
	}
	if req == nil || req.Status != "pending" {
		return false
	}
	if approved {
		req.Status = "approved"
	} else {
		req.Status = "denied"
	}
	req.ResolvedAt = time.Now()
	select {
	case req.ch <- approved:
	default:
	}
	return true
}

func (ec *execControlManager) listPending() []approvalRequest {
	ec.mu.Lock()
	defer ec.mu.Unlock()
	var out []approvalRequest
	for _, r := range ec.approvals {
		if r.Status == "pending" {
			cp := *r
			cp.ch = nil
			out = append(out, cp)
		}
	}
	return out
}

// --- File checkpoints & real revert ---

const (
	maxCheckpointBytes   = 1024 * 1024 // 1 MB per file snapshot
	maxCheckpointsPerCID = 200
)

func (ec *execControlManager) recordFileCheckpoint(cid string, stepIdx int, absPath string) {
	if strings.TrimSpace(cid) == "" || strings.TrimSpace(absPath) == "" {
		return
	}
	cp := fileCheckpoint{
		CascadeID: cid,
		StepIndex: stepIdx,
		AbsPath:   filepath.Clean(absPath),
		CreatedAt: time.Now(),
	}
	info, err := os.Stat(cp.AbsPath)
	if err == nil && !info.IsDir() {
		cp.Existed = true
		cp.Mode = info.Mode()
		if info.Size() <= maxCheckpointBytes {
			if b, rerr := os.ReadFile(cp.AbsPath); rerr == nil {
				cp.Data = b
			}
		} else {
			return
		}
	}
	ec.mu.Lock()
	list := append(ec.checkpoints[cid], cp)
	if len(list) > maxCheckpointsPerCID {
		list = list[len(list)-maxCheckpointsPerCID:]
	}
	ec.checkpoints[cid] = list
	ec.mu.Unlock()
}

func (ec *execControlManager) previewRevert(cid string, stepIdx int) []map[string]any {
	ec.mu.Lock()
	list := append([]fileCheckpoint(nil), ec.checkpoints[cid]...)
	ec.mu.Unlock()
	seen := map[string]string{}
	for i := len(list) - 1; i >= 0; i-- {
		cp := list[i]
		if cp.StepIndex <= stepIdx {
			continue
		}
		action := "restore"
		if !cp.Existed {
			action = "delete"
		}
		seen[cp.AbsPath] = action
	}
	out := make([]map[string]any, 0, len(seen))
	for p, act := range seen {
		out = append(out, map[string]any{"path": p, "action": act})
	}
	return out
}

func (ec *execControlManager) applyRevert(cid string, stepIdx int) (reverted []string, deleted []string, errs []string) {
	reverted = []string{}
	deleted = []string{}
	errs = []string{}

	ec.mu.Lock()
	list := ec.checkpoints[cid]
	var keep, revert []fileCheckpoint
	for _, cp := range list {
		if cp.StepIndex > stepIdx {
			revert = append(revert, cp)
		} else {
			keep = append(keep, cp)
		}
	}
	ec.checkpoints[cid] = keep
	ec.mu.Unlock()

	// Replay in reverse order so multi-step edits to the same file restore to the earliest state after stepIdx.
	for i := len(revert) - 1; i >= 0; i-- {
		cp := revert[i]
		if !cp.Existed {
			if err := os.Remove(cp.AbsPath); err != nil && !os.IsNotExist(err) {
				errs = append(errs, cp.AbsPath+": "+err.Error())
			} else {
				deleted = append(deleted, cp.AbsPath)
			}
			continue
		}
		if err := os.MkdirAll(filepath.Dir(cp.AbsPath), 0o755); err != nil {
			errs = append(errs, cp.AbsPath+": "+err.Error())
			continue
		}
		mode := cp.Mode
		if mode == 0 {
			mode = 0o644
		}
		if err := os.WriteFile(cp.AbsPath, cp.Data, mode); err != nil {
			errs = append(errs, cp.AbsPath+": "+err.Error())
			continue
		}
		reverted = append(reverted, cp.AbsPath)
	}
	return reverted, deleted, errs
}

// --- HTTP endpoints ---

func (ec *execControlManager) handleListApprovalsHTTP(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, http.StatusOK, map[string]any{"approvals": ec.listPending()})
}

func (ec *execControlManager) handleResolveApprovalHTTP(w http.ResponseWriter, r *http.Request, id string) {
	if r.Method != http.MethodPost {
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	var body struct {
		Approved bool   `json:"approved"`
		Decision string `json:"decision"`
	}
	_ = json.NewDecoder(r.Body).Decode(&body)
	approved := body.Approved
	if dec := strings.ToLower(strings.TrimSpace(body.Decision)); dec == "approve" || dec == "approved" || dec == "allow" {
		approved = true
	} else if dec == "deny" || dec == "denied" || dec == "reject" || dec == "rejected" {
		approved = false
	}
	ok := ec.resolveApproval(id, approved)
	writeJSON(w, http.StatusOK, map[string]any{"ok": ok, "approvalId": id, "approved": approved})
}

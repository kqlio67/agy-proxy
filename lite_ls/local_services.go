package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/base64"
	"fmt"
	"math/big"
	"net"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

const (
	conversationServicePrefix      = "/exa.conversation_pb.ConversationService"
	jetskiConversationPrefix       = "/jetski.product.v1.ConversationService"
	productConversationPrefix      = "/product.v1.ConversationService"
	aiplatformAgentServicePrefix   = "/google.cloud.aiplatform.v1beta1.AgentService"
	aiplatformTaskServicePrefix    = "/google.cloud.aiplatform.v1beta1.TaskService"
	computerViewerServicePrefix    = "/exa.computer_viewer_pb.ComputerViewerService"
	computerOutcomeServicePrefix   = "/exa.computer_viewer_pb.ComputerOutcomeService"
)

// NativeMemoryRecord stores a persistent local memory entry.
type NativeMemoryRecord struct {
	ID        string         `json:"id"`
	Key       string         `json:"key,omitempty"`
	Content   string         `json:"content"`
	Metadata  map[string]any `json:"metadata,omitempty"`
	CreatedAt time.Time      `json:"createdAt"`
	UpdatedAt time.Time      `json:"updatedAt"`
}

// LocalAgentRecord stores a local AgentService definition.
type LocalAgentRecord struct {
	ID           string         `json:"id"`
	Name         string         `json:"name"`
	Description  string         `json:"description,omitempty"`
	SystemPrompt string         `json:"systemPrompt,omitempty"`
	Model        string         `json:"model,omitempty"`
	Enabled      bool           `json:"enabled"`
	Metadata     map[string]any `json:"metadata,omitempty"`
	CreatedAt    time.Time      `json:"createdAt"`
	UpdatedAt    time.Time      `json:"updatedAt"`
}

// LocalTaskRecord stores a local TaskService task lifecycle record.
type LocalTaskRecord struct {
	ID        string            `json:"id"`
	Title     string            `json:"title,omitempty"`
	Status    string            `json:"status"`
	Input     string            `json:"input,omitempty"`
	Output    string            `json:"output,omitempty"`
	Events    []map[string]any  `json:"events,omitempty"`
	Artifacts map[string]string `json:"artifacts,omitempty"` // name -> base64 or path
	Metadata  map[string]any    `json:"metadata,omitempty"`
	CreatedAt time.Time         `json:"createdAt"`
	UpdatedAt time.Time         `json:"updatedAt"`
}

// CustomMarketplaceConfig stores a user-registered custom marketplace source.
type CustomMarketplaceConfig struct {
	ID        string    `json:"id"`
	Name      string    `json:"name"`
	URL       string    `json:"url"`
	Enabled   bool      `json:"enabled"`
	AddedAt   time.Time `json:"addedAt"`
	SyncedAt  time.Time `json:"syncedAt,omitempty"`
}

// --- ConversationService (/exa.conversation_pb.ConversationService, /jetski.product.v1.*, /product.v1.*) ---

func (s *serverState) handleConversationServiceRPC(_ context.Context, method string, body map[string]any) (int, map[string]any) {
	if body == nil {
		body = map[string]any{}
	}
	switch method {
	case "CreateConversation":
		cid := compatFirstStr(body, "conversationId", "cascadeId", "id")
		if cid == "" {
			cid = "go-" + randHex(6)
		}
		title := compatFirstStr(body, "title", "name", "summary")
		if title == "" {
			title = "New conversation"
		}
		model := compatFirstStr(body, "model")
		if model == "" {
			model = "gemini-2.5-flash"
		}
		now := time.Now()
		tr := &trajRec{
			CascadeID: cid,
			Title:     title,
			Model:     model,
			Status:    "CASCADE_RUN_STATUS_IDLE",
			CreatedAt: now,
			UpdatedAt: now,
			Steps:     []stepRec{},
		}
		s.mu.Lock()
		s.trajs[cid] = tr
		s.mu.Unlock()
		s.persist()
		return 200, map[string]any{
			"conversation": trajToConversationMap(tr),
			"conversationId": cid,
		}

	case "GetConversation":
		cid := compatFirstStr(body, "conversationId", "cascadeId", "id", "name")
		cid = strings.TrimPrefix(cid, "conversations/")
		s.mu.RLock()
		tr := s.trajs[cid]
		var out map[string]any
		if tr != nil {
			out = trajToConversationMap(tr)
		}
		s.mu.RUnlock()
		if out == nil {
			return 404, map[string]any{"code": "not_found", "message": "conversation not found"}
		}
		return 200, map[string]any{"conversation": out}

	case "ListConversations":
		s.mu.RLock()
		list := make([]map[string]any, 0, len(s.trajs))
		for _, tr := range s.trajs {
			list = append(list, trajToConversationMap(tr))
		}
		s.mu.RUnlock()
		sort.Slice(list, func(i, j int) bool {
			return fmt.Sprint(list[i]["updatedAt"]) > fmt.Sprint(list[j]["updatedAt"])
		})
		return 200, map[string]any{"conversations": list}

	case "UpdateConversation":
		cid := compatFirstStr(body, "conversationId", "cascadeId", "id", "name")
		cid = strings.TrimPrefix(cid, "conversations/")
		s.mu.Lock()
		tr := s.trajs[cid]
		if tr == nil {
			s.mu.Unlock()
			return 404, map[string]any{"code": "not_found", "message": "conversation not found"}
		}
		if t := compatFirstStr(body, "title", "name", "summary"); t != "" {
			tr.Title = t
		}
		if m := compatFirstStr(body, "model"); m != "" {
			tr.Model = m
		}
		tr.UpdatedAt = time.Now()
		out := trajToConversationMap(tr)
		s.mu.Unlock()
		s.persist()
		go s.syncTrajectoryToAgy(cid)
		return 200, map[string]any{"conversation": out}

	case "DeleteConversation":
		cid := compatFirstStr(body, "conversationId", "cascadeId", "id", "name")
		cid = strings.TrimPrefix(cid, "conversations/")
		s.mu.Lock()
		s.deleteTrajectoryLocked(cid)
		s.mu.Unlock()
		s.persist()
		if !isFreshHistoryEnabled() {
			go func(id string) { _ = deleteTrajectoryFromAntigravityDB(id) }(cid)
		}
		return 200, map[string]any{"ok": true}

	default:
		return 501, map[string]any{"code": "unimplemented", "message": "ConversationService/" + method + " is not implemented"}
	}
}

func trajToConversationMap(tr *trajRec) map[string]any {
	return map[string]any{
		"name":           "conversations/" + tr.CascadeID,
		"conversationId": tr.CascadeID,
		"cascadeId":      tr.CascadeID,
		"title":          tr.Title,
		"model":          tr.Model,
		"status":         tr.Status,
		"stepCount":      len(tr.Steps),
		"createdAt":      tr.CreatedAt.Format(time.RFC3339),
		"updatedAt":      tr.UpdatedAt.Format(time.RFC3339),
	}
}

// --- AgentService (/google.cloud.aiplatform.v1beta1.AgentService) ---

func (s *serverState) handleAgentServiceRPC(_ context.Context, method string, body map[string]any) (int, map[string]any) {
	if body == nil {
		body = map[string]any{}
	}
	switch method {
	case "CreateAgent":
		id := compatFirstStr(body, "agentId", "id")
		if id == "" {
			id = "agent-" + randHex(5)
		}
		agentObj := body
		if nested, ok := body["agent"].(map[string]any); ok {
			agentObj = nested
		}
		name := compatFirstStr(agentObj, "displayName", "name")
		if name == "" {
			name = id
		}
		enabled := true
		if v, ok := agentObj["enabled"].(bool); ok {
			enabled = v
		}
		now := time.Now()
		rec := LocalAgentRecord{
			ID:           id,
			Name:         name,
			Description:  compatFirstStr(agentObj, "description"),
			SystemPrompt: compatFirstStr(agentObj, "systemPrompt", "instructions"),
			Model:        compatFirstStr(agentObj, "model"),
			Enabled:      enabled,
			Metadata:     map[string]any{},
			CreatedAt:    now,
			UpdatedAt:    now,
		}
		if md, ok := agentObj["metadata"].(map[string]any); ok {
			rec.Metadata = compatCloneMap(md)
		}
		s.mu.Lock()
		if s.agents == nil {
			s.agents = map[string]LocalAgentRecord{}
		}
		s.agents[id] = rec
		s.mu.Unlock()
		s.persist()
		return 200, map[string]any{"agent": rec, "name": "agents/" + id}

	case "GetAgent":
		id := strings.TrimPrefix(compatFirstStr(body, "agentId", "id", "name"), "agents/")
		s.mu.RLock()
		rec, ok := s.agents[id]
		s.mu.RUnlock()
		if !ok {
			return 404, map[string]any{"code": "not_found", "message": "agent not found"}
		}
		return 200, map[string]any{"agent": rec}

	case "ListAgents":
		s.mu.RLock()
		out := make([]LocalAgentRecord, 0, len(s.agents))
		for _, rec := range s.agents {
			out = append(out, rec)
		}
		s.mu.RUnlock()
		sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
		return 200, map[string]any{"agents": out}

	case "SearchAgents":
		q := strings.ToLower(strings.TrimSpace(compatFirstStr(body, "query", "q")))
		s.mu.RLock()
		out := []LocalAgentRecord{}
		for _, rec := range s.agents {
			if q == "" || strings.Contains(strings.ToLower(rec.Name), q) || strings.Contains(strings.ToLower(rec.Description), q) {
				out = append(out, rec)
			}
		}
		s.mu.RUnlock()
		sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
		return 200, map[string]any{"agents": out}

	case "UpdateAgent":
		agentObj := body
		if nested, ok := body["agent"].(map[string]any); ok {
			agentObj = nested
		}
		id := strings.TrimPrefix(compatFirstStr(body, "agentId", "id", "name"), "agents/")
		if id == "" {
			id = strings.TrimPrefix(compatFirstStr(agentObj, "id", "name"), "agents/")
		}
		s.mu.Lock()
		rec, ok := s.agents[id]
		if !ok {
			s.mu.Unlock()
			return 404, map[string]any{"code": "not_found", "message": "agent not found"}
		}
		if v := compatFirstStr(agentObj, "displayName", "name"); v != "" {
			rec.Name = v
		}
		if v := compatFirstStr(agentObj, "description"); v != "" {
			rec.Description = v
		}
		if v := compatFirstStr(agentObj, "systemPrompt", "instructions"); v != "" {
			rec.SystemPrompt = v
		}
		if v := compatFirstStr(agentObj, "model"); v != "" {
			rec.Model = v
		}
		if v, exists := agentObj["enabled"].(bool); exists {
			rec.Enabled = v
		}
		if md, ok := agentObj["metadata"].(map[string]any); ok {
			if rec.Metadata == nil {
				rec.Metadata = map[string]any{}
			}
			for k, v := range md {
				rec.Metadata[k] = v
			}
		}
		rec.UpdatedAt = time.Now()
		s.agents[id] = rec
		s.mu.Unlock()
		s.persist()
		return 200, map[string]any{"agent": rec}

	case "DeleteAgent":
		id := strings.TrimPrefix(compatFirstStr(body, "agentId", "id", "name"), "agents/")
		s.mu.Lock()
		delete(s.agents, id)
		s.mu.Unlock()
		s.persist()
		return 200, map[string]any{"ok": true}

	default:
		return 501, map[string]any{"code": "unimplemented", "message": "AgentService/" + method + " is not implemented"}
	}
}

// --- TaskService (/google.cloud.aiplatform.v1beta1.TaskService) ---

func (s *serverState) handleTaskServiceRPC(ctx context.Context, method string, body map[string]any) (int, map[string]any) {
	if body == nil {
		body = map[string]any{}
	}
	taskID := strings.TrimPrefix(compatFirstStr(body, "taskId", "id", "name"), "tasks/")

	switch method {
	case "CreateTask":
		if taskID == "" {
			taskID = "task-" + randHex(5)
		}
		now := time.Now()
		rec := LocalTaskRecord{
			ID:        taskID,
			Title:     compatFirstStr(body, "title", "displayName"),
			Status:    "RUNNING",
			Input:     compatFirstStr(body, "input", "prompt", "instruction"),
			Events:    []map[string]any{{"type": "created", "timestamp": now.Format(time.RFC3339)}},
			Artifacts: map[string]string{},
			Metadata:  map[string]any{},
			CreatedAt: now,
			UpdatedAt: now,
		}
		if md, ok := body["metadata"].(map[string]any); ok {
			rec.Metadata = compatCloneMap(md)
		}
		s.mu.Lock()
		if s.tasks == nil {
			s.tasks = map[string]LocalTaskRecord{}
		}
		s.tasks[taskID] = rec
		s.mu.Unlock()
		s.persist()
		return 200, map[string]any{"task": rec, "name": "tasks/" + taskID}

	case "GetTask":
		s.mu.RLock()
		rec, ok := s.tasks[taskID]
		s.mu.RUnlock()
		if !ok {
			return 404, map[string]any{"code": "not_found", "message": "task not found"}
		}
		return 200, map[string]any{"task": rec}

	case "ListTasks":
		s.mu.RLock()
		out := make([]LocalTaskRecord, 0, len(s.tasks))
		for _, rec := range s.tasks {
			out = append(out, rec)
		}
		s.mu.RUnlock()
		sort.Slice(out, func(i, j int) bool { return out[i].UpdatedAt.After(out[j].UpdatedAt) })
		return 200, map[string]any{"tasks": out}

	case "UpdateTask", "SteerTask":
		s.mu.Lock()
		rec, ok := s.tasks[taskID]
		if !ok {
			s.mu.Unlock()
			return 404, map[string]any{"code": "not_found", "message": "task not found"}
		}
		if v := compatFirstStr(body, "title", "displayName"); v != "" {
			rec.Title = v
		}
		if v := compatFirstStr(body, "status"); v != "" {
			rec.Status = v
		}
		if v := compatFirstStr(body, "output"); v != "" {
			rec.Output = v
		}
		if method == "SteerTask" {
			rec.Events = append(rec.Events, map[string]any{
				"type":      "steer",
				"message":   compatFirstStr(body, "message", "instruction", "input"),
				"timestamp": time.Now().Format(time.RFC3339),
			})
		}
		rec.UpdatedAt = time.Now()
		s.tasks[taskID] = rec
		s.mu.Unlock()
		s.persist()
		return 200, map[string]any{"task": rec}

	case "CancelTask", "CancelTaskLro":
		return s.setTaskStatus(taskID, "CANCELLED", "cancelled")
	case "SuspendTask":
		return s.setTaskStatus(taskID, "SUSPENDED", "suspended")
	case "ResumeTask":
		return s.setTaskStatus(taskID, "RUNNING", "resumed")

	case "DeleteTask":
		s.mu.Lock()
		delete(s.tasks, taskID)
		s.mu.Unlock()
		s.persist()
		return 200, map[string]any{"ok": true}

	case "ListTaskEvents":
		s.mu.RLock()
		rec, ok := s.tasks[taskID]
		var evts []map[string]any
		if ok {
			evts = append([]map[string]any(nil), rec.Events...)
		}
		s.mu.RUnlock()
		if !ok {
			return 404, map[string]any{"code": "not_found", "message": "task not found"}
		}
		if evts == nil {
			evts = []map[string]any{}
		}
		return 200, map[string]any{"events": evts}

	case "ListTaskArtifacts":
		s.mu.RLock()
		rec, ok := s.tasks[taskID]
		names := []map[string]any{}
		if ok {
			for k, v := range rec.Artifacts {
				names = append(names, map[string]any{"name": k, "size": len(v)})
			}
		}
		s.mu.RUnlock()
		if !ok {
			return 404, map[string]any{"code": "not_found", "message": "task not found"}
		}
		return 200, map[string]any{"artifacts": names}

	case "UploadTaskArtifact":
		artName := filepath.Base(compatFirstStr(body, "artifactName", "fileName", "name"))
		if artName == "" || artName == "." || artName == ".." {
			return 400, map[string]any{"code": "invalid_argument", "message": "artifact name is required"}
		}
		content := compatFirstStr(body, "content", "data")
		s.mu.Lock()
		rec, ok := s.tasks[taskID]
		if !ok {
			s.mu.Unlock()
			return 404, map[string]any{"code": "not_found", "message": "task not found"}
		}
		if rec.Artifacts == nil {
			rec.Artifacts = map[string]string{}
		}
		rec.Artifacts[artName] = content
		rec.UpdatedAt = time.Now()
		s.tasks[taskID] = rec
		s.mu.Unlock()
		s.persist()
		return 200, map[string]any{"ok": true, "name": artName}

	case "DownloadTaskArtifact":
		artName := filepath.Base(compatFirstStr(body, "artifactName", "fileName", "name"))
		s.mu.RLock()
		rec, ok := s.tasks[taskID]
		var val string
		var found bool
		if ok && rec.Artifacts != nil {
			val, found = rec.Artifacts[artName]
		}
		s.mu.RUnlock()
		if !ok || !found {
			return 404, map[string]any{"code": "not_found", "message": "task artifact not found"}
		}
		// Decode if caller expects bytes check; return stored string directly.
		_, _ = base64.StdEncoding.DecodeString(val)
		return 200, map[string]any{"name": artName, "data": val}

	case "DeleteTaskArtifact":
		artName := filepath.Base(compatFirstStr(body, "artifactName", "fileName", "name"))
		s.mu.Lock()
		rec, ok := s.tasks[taskID]
		if ok && rec.Artifacts != nil {
			delete(rec.Artifacts, artName)
			rec.UpdatedAt = time.Now()
			s.tasks[taskID] = rec
		}
		s.mu.Unlock()
		if !ok {
			return 404, map[string]any{"code": "not_found", "message": "task not found"}
		}
		s.persist()
		return 200, map[string]any{"ok": true}

	case "CallMcpTool":
		args, _ := body["arguments"].(map[string]any)
		res, err := s.mcp.callTool(ctx, compatFirstStr(body, "serverName"), compatFirstStr(body, "toolName"), args)
		if err != nil {
			return 500, map[string]any{"code": "internal", "message": err.Error()}
		}
		return 200, res

	case "ReadMcpAppResource":
		return 200, map[string]any{"contents": []any{}}

	case "StreamTask", "CreateTaskBidiStream":
		s.mu.RLock()
		rec, ok := s.tasks[taskID]
		s.mu.RUnlock()
		if ok {
			return 200, map[string]any{"task": rec}
		}
		return 200, map[string]any{"ok": true}

	case "AcquireEnvironmentControl", "ReleaseEnvironmentControl":
		return 200, map[string]any{"ok": true, "taskId": taskID}

	case "FetchEnvironmentIceConfig":
		return 200, map[string]any{"iceServers": []any{}}

	case "SendEnvironmentSdpOffer", "SendEnvironmentIceCandidates":
		return 200, map[string]any{"ok": true}

	default:
		return 501, map[string]any{"code": "unimplemented", "message": "TaskService/" + method + " is not implemented"}
	}
}

func (s *serverState) setTaskStatus(taskID, status, eventType string) (int, map[string]any) {
	s.mu.Lock()
	rec, ok := s.tasks[taskID]
	if !ok {
		s.mu.Unlock()
		return 404, map[string]any{"code": "not_found", "message": "task not found"}
	}
	rec.Status = status
	rec.Events = append(rec.Events, map[string]any{
		"type":      eventType,
		"timestamp": time.Now().Format(time.RFC3339),
	})
	rec.UpdatedAt = time.Now()
	s.tasks[taskID] = rec
	s.mu.Unlock()
	s.persist()
	return 200, map[string]any{"task": rec}
}

// --- ComputerViewerService & ComputerOutcomeService ---

func (s *serverState) handleComputerViewerRPC(_ context.Context, method string, body map[string]any) (int, map[string]any) {
	if body == nil {
		body = map[string]any{}
	}
	switch method {
	case "ListDesktops":
		if s.desktop != nil {
			return 200, map[string]any{"desktops": s.desktop.listDesktops()}
		}
		return 200, map[string]any{"desktops": []any{}}
	case "OpenView", "RenewView", "WatchView":
		return 200, map[string]any{"ok": true, "viewId": compatFirstStr(body, "viewId"), "available": s.desktop != nil && s.desktop.enabled}
	case "CloseView":
		return 200, map[string]any{"ok": true}
	case "GetSubagentTurnOutcome":
		if s.subagents != nil {
			cid := compatFirstStr(body, "conversationId", "subagentId", "id")
			if inst, ok := s.subagents.get(cid); ok {
				return 200, map[string]any{"outcome": inst.Outcome, "status": inst.Status, "result": inst.Result, "error": inst.Error, "ok": true}
			}
		}
		return 200, map[string]any{"outcome": "OUTCOME_UNSPECIFIED", "ok": true}
	default:
		return 200, map[string]any{"ok": true}
	}
}

// --- Native Memory helpers ---

func (s *serverState) listNativeMemories() []NativeMemoryRecord {
	s.mu.RLock()
	out := make([]NativeMemoryRecord, 0, len(s.memories))
	for _, m := range s.memories {
		out = append(out, m)
	}
	s.mu.RUnlock()
	sort.Slice(out, func(i, j int) bool { return out[i].UpdatedAt.After(out[j].UpdatedAt) })
	return out
}

func (s *serverState) getNativeMemory(id string) (NativeMemoryRecord, bool) {
	s.mu.RLock()
	m, ok := s.memories[id]
	s.mu.RUnlock()
	return m, ok
}

func (s *serverState) putNativeMemory(id, key, content string, md map[string]any) NativeMemoryRecord {
	if id == "" {
		id = "mem-" + randHex(5)
	}
	now := time.Now()
	s.mu.Lock()
	if s.memories == nil {
		s.memories = map[string]NativeMemoryRecord{}
	}
	rec, exists := s.memories[id]
	if !exists {
		rec = NativeMemoryRecord{ID: id, CreatedAt: now}
	}
	if key != "" {
		rec.Key = key
	}
	rec.Content = content
	if md != nil {
		rec.Metadata = compatCloneMap(md)
	}
	rec.UpdatedAt = now
	s.memories[id] = rec
	s.mu.Unlock()
	s.persist()
	return rec
}

func (s *serverState) deleteNativeMemory(id string) {
	s.mu.Lock()
	delete(s.memories, id)
	s.mu.Unlock()
	s.persist()
}

func (s *serverState) clearNativeMemories() {
	s.mu.Lock()
	s.memories = map[string]NativeMemoryRecord{}
	s.mu.Unlock()
	s.persist()
}

// --- Client Storage helpers ---

func (s *serverState) getClientStorageItems(keys []string) map[string]any {
	s.mu.RLock()
	defer s.mu.RUnlock()
	out := map[string]any{}
	if len(keys) == 0 {
		for k, v := range s.clientStorage {
			out[k] = v
		}
		return out
	}
	for _, k := range keys {
		if v, ok := s.clientStorage[k]; ok {
			out[k] = v
		}
	}
	return out
}

func (s *serverState) updateClientStorageItems(items map[string]any, deleteKeys []string) map[string]any {
	s.mu.Lock()
	if s.clientStorage == nil {
		s.clientStorage = map[string]any{}
	}
	for k, v := range items {
		if v == nil {
			delete(s.clientStorage, k)
		} else {
			s.clientStorage[k] = v
		}
	}
	for _, k := range deleteKeys {
		delete(s.clientStorage, k)
	}
	cp := compatCloneMap(s.clientStorage)
	s.mu.Unlock()
	s.persist()
	return cp
}

// --- Custom Marketplaces & Projects helpers ---

func (s *serverState) listCustomMarketplaces() []CustomMarketplaceConfig {
	s.mu.RLock()
	out := append([]CustomMarketplaceConfig(nil), s.customMarketplaces...)
	s.mu.RUnlock()
	if out == nil {
		out = []CustomMarketplaceConfig{}
	}
	return out
}

func (s *serverState) addCustomMarketplace(id, name, rawURL string) CustomMarketplaceConfig {
	if id == "" {
		id = "mkt-" + randHex(4)
	}
	if name == "" {
		name = id
	}
	rec := CustomMarketplaceConfig{
		ID:      id,
		Name:    name,
		URL:     rawURL,
		Enabled: true,
		AddedAt: time.Now(),
	}
	s.mu.Lock()
	updated := false
	for i := range s.customMarketplaces {
		if s.customMarketplaces[i].ID == id || (rawURL != "" && s.customMarketplaces[i].URL == rawURL) {
			rec.AddedAt = s.customMarketplaces[i].AddedAt
			s.customMarketplaces[i] = rec
			updated = true
			break
		}
	}
	if !updated {
		s.customMarketplaces = append(s.customMarketplaces, rec)
	}
	s.mu.Unlock()
	s.persist()
	return rec
}

func (s *serverState) removeCustomMarketplace(id string) {
	s.mu.Lock()
	filtered := s.customMarketplaces[:0]
	for _, m := range s.customMarketplaces {
		if m.ID != id && m.URL != id {
			filtered = append(filtered, m)
		}
	}
	s.customMarketplaces = filtered
	s.mu.Unlock()
	s.persist()
}

func (s *serverState) listProjects() ([]string, []map[string]any) {
	s.mu.RLock()
	merged := make(map[string]map[string]any, len(s.projects)+1)
	for id, p := range s.projects {
		if p != nil {
			merged[id] = compatCloneMap(p)
		}
	}
	ws := s.workspace
	s.mu.RUnlock()

	if ws != "" {
		defaultID := filepath.Base(ws)
		if _, exists := merged[defaultID]; !exists {
			merged[defaultID] = map[string]any{
				"id":   defaultID,
				"name": defaultID,
				"path": ws,
				"uri":  compatPathToURI(ws),
			}
		}
	}

	ids := make([]string, 0, len(merged))
	for id := range merged {
		ids = append(ids, id)
	}
	sort.Strings(ids)

	projects := make([]map[string]any, 0, len(ids))
	for _, id := range ids {
		projects = append(projects, merged[id])
	}
	return ids, projects
}

func (s *serverState) readProject(id string) (map[string]any, bool) {
	s.mu.RLock()
	p, ok := s.projects[id]
	var cp map[string]any
	if ok && p != nil {
		cp = compatCloneMap(p)
	}
	s.mu.RUnlock()
	return cp, ok
}

func (s *serverState) updateProject(id string, patch map[string]any) map[string]any {
	if id == "" {
		id = "proj-" + randHex(4)
	}
	s.mu.Lock()
	if s.projects == nil {
		s.projects = map[string]map[string]any{}
	}
	cur := s.projects[id]
	if cur == nil {
		cur = map[string]any{"id": id}
	}
	for k, v := range patch {
		cur[k] = v
	}
	cur["id"] = id
	cur["updatedAt"] = time.Now().Format(time.RFC3339)
	s.projects[id] = cur
	cp := compatCloneMap(cur)
	s.mu.Unlock()
	s.persist()
	return cp
}

func (s *serverState) deleteProject(id string) {
	s.mu.Lock()
	delete(s.projects, id)
	s.mu.Unlock()
	s.persist()
}

func (s *serverState) listEnvironments(projectID string) []any {
	s.mu.RLock()
	defer s.mu.RUnlock()
	p := s.projects[projectID]
	if p == nil {
		return []any{}
	}
	if envs, ok := p["environments"].([]any); ok {
		return append([]any(nil), envs...)
	}
	return []any{}
}

func (s *serverState) addEnvironmentToProject(projectID string, env map[string]any) map[string]any {
	if projectID == "" {
		projectID = "default"
	}
	if env == nil {
		env = map[string]any{}
	}
	if compatFirstStr(env, "id") == "" {
		env["id"] = "env-" + randHex(4)
	}
	s.mu.Lock()
	if s.projects == nil {
		s.projects = map[string]map[string]any{}
	}
	cur := s.projects[projectID]
	if cur == nil {
		cur = map[string]any{"id": projectID}
	}
	envs, _ := cur["environments"].([]any)
	envs = append(envs, env)
	cur["environments"] = envs
	cur["updatedAt"] = time.Now().Format(time.RFC3339)
	s.projects[projectID] = cur
	s.mu.Unlock()
	s.persist()
	return env
}

// --- Ephemeral Self-Signed TLS helper for --https_server_port ---

func generateLoopbackTLSConfig() (*tls.Config, error) {
	priv, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, err
	}
	serial, err := rand.Int(rand.Reader, new(big.Int).Lsh(big.NewInt(1), 128))
	if err != nil {
		return nil, err
	}
	tmpl := &x509.Certificate{
		SerialNumber: serial,
		Subject: pkix.Name{
			CommonName:   "localhost",
			Organization: []string{"lite_ls"},
		},
		NotBefore:             time.Now().Add(-time.Hour),
		NotAfter:              time.Now().Add(365 * 24 * time.Hour),
		KeyUsage:              x509.KeyUsageKeyEncipherment | x509.KeyUsageDigitalSignature,
		ExtKeyUsage:           []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
		BasicConstraintsValid: true,
		DNSNames:              []string{"localhost"},
		IPAddresses:           []net.IP{net.ParseIP("127.0.0.1"), net.ParseIP("::1")},
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &priv.PublicKey, priv)
	if err != nil {
		return nil, err
	}
	cert := tls.Certificate{
		Certificate: [][]byte{der},
		PrivateKey:  priv,
	}
	return &tls.Config{
		Certificates: []tls.Certificate{cert},
		MinVersion:   tls.VersionTLS12,
	}, nil
}

// ensureFileDir is a small helper to safely create parent directories for local artifacts.
func ensureFileDir(p string) error {
	return os.MkdirAll(filepath.Dir(p), 0o755)
}

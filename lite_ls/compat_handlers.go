package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/textproto"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"
)

// callCompatUnary handles LanguageServerService unary RPCs used by the
// Antigravity Hub UI that are not directly dispatched in main.go.
// It returns (statusCode, responsePayload, handled).
func (s *serverState) callCompatUnary(ctx context.Context, method string, body map[string]any) (int, map[string]any, bool) {
	if body == nil {
		body = map[string]any{}
	}

	switch method {
	// --- Health / Heartbeat ---
	case "Heartbeat":
		return 200, map[string]any{
			"ok":        true,
			"timestamp": float64(time.Now().UnixNano()) / 1e9,
		}, true

	// --- User & Permission Settings (persisted in s.userConfig + s.appState) ---
	case "GetUserSettings":
		s.mu.RLock()
		uc := s.cloneUserConfigLocked()
		s.mu.RUnlock()
		us, _ := uc["userSettings"].(map[string]any)
		return 200, map[string]any{
			"userSettings": us,
		}, true
	case "SetUserSettings":
		incoming := body
		if nested, ok := body["userSettings"].(map[string]any); ok {
			incoming = nested
		}
		s.mu.Lock()
		s.userConfig = deepMergeMap(s.userConfig, map[string]any{"userSettings": incoming})
		cpApp := s.cloneAppStateLocked()
		cpUC := s.cloneUserConfigLocked()
		s.mu.Unlock()
		s.persist()
		s.broadcastStateEvent(map[string]any{"appState": cpApp, "userConfig": cpUC})
		us, _ := cpUC["userSettings"].(map[string]any)
		return 200, map[string]any{"userSettings": us}, true
	case "GetPermissionSettings":
		s.mu.RLock()
		uc := s.cloneUserConfigLocked()
		s.mu.RUnlock()
		ps := s.compatGetMapSetting("permissionSettings")
		us, _ := uc["userSettings"].(map[string]any)
		var globalPreset any = 2 // REQUEST_REVIEW default
		if v, ok := us["permissionPreset"]; ok && v != nil {
			globalPreset = v
		} else if v, ok := ps["globalPreset"]; ok && v != nil {
			globalPreset = v
		} else if v, ok := ps["preset"]; ok && v != nil {
			globalPreset = v
		}
		globalGrants := map[string]any{}
		if v, ok := us["globalPermissionGrants"].(map[string]any); ok {
			globalGrants = compatCloneMap(v)
		} else if v, ok := ps["globalGrants"].(map[string]any); ok {
			globalGrants = compatCloneMap(v)
		}
		return 200, map[string]any{
			"globalPreset":       globalPreset,
			"globalGrants":       globalGrants,
			"settings":           ps,
			"permissionSettings": compatCloneMap(ps),
		}, true
	case "UpdatePermissionSettings":
		incoming := body
		if nested, ok := body["settings"].(map[string]any); ok {
			incoming = nested
		} else if nested, ok := body["permissionSettings"].(map[string]any); ok {
			incoming = nested
		}
		usPatch := map[string]any{}
		if v, ok := body["preset"]; ok {
			usPatch["permissionPreset"] = v
			incoming["globalPreset"] = v
		} else if v, ok := body["globalPreset"]; ok {
			usPatch["permissionPreset"] = v
			incoming["globalPreset"] = v
		} else if v, ok := incoming["permissionPreset"]; ok {
			usPatch["permissionPreset"] = v
			incoming["globalPreset"] = v
		}
		if v, ok := body["grants"].(map[string]any); ok {
			usPatch["globalPermissionGrants"] = compatCloneMap(v)
			incoming["globalGrants"] = compatCloneMap(v)
		} else if v, ok := body["globalGrants"].(map[string]any); ok {
			usPatch["globalPermissionGrants"] = compatCloneMap(v)
			incoming["globalGrants"] = compatCloneMap(v)
		}
		updated := s.compatMergeMapSetting("permissionSettings", incoming)
		s.mu.Lock()
		if len(usPatch) > 0 {
			s.userConfig = deepMergeMap(s.userConfig, map[string]any{"userSettings": usPatch})
		}
		cpApp := s.cloneAppStateLocked()
		cpUC := s.cloneUserConfigLocked()
		s.mu.Unlock()
		s.persist()
		s.broadcastStateEvent(map[string]any{"appState": cpApp, "userConfig": cpUC})
		us, _ := cpUC["userSettings"].(map[string]any)
		var globalPreset any = 2
		if v, ok := us["permissionPreset"]; ok && v != nil {
			globalPreset = v
		} else if v, ok := updated["globalPreset"]; ok && v != nil {
			globalPreset = v
		}
		globalGrants := map[string]any{}
		if v, ok := us["globalPermissionGrants"].(map[string]any); ok {
			globalGrants = compatCloneMap(v)
		} else if v, ok := updated["globalGrants"].(map[string]any); ok {
			globalGrants = compatCloneMap(v)
		}
		return 200, map[string]any{
			"globalPreset":       globalPreset,
			"globalGrants":       globalGrants,
			"settings":           updated,
			"permissionSettings": compatCloneMap(updated),
		}, true
	case "JetboxReadUserConfig":
		s.mu.RLock()
		uc := s.cloneUserConfigLocked()
		s.mu.RUnlock()
		return 200, map[string]any{
			"userConfig": uc,
		}, true
	case "JetboxWriteUserConfig":
		incoming := body
		if nested, ok := body["userConfig"].(map[string]any); ok {
			incoming = nested
		}
		s.mu.Lock()
		s.userConfig = deepMergeMap(s.userConfig, incoming)
		if _, ok := s.userConfig["userSettings"].(map[string]any); !ok {
			s.userConfig["userSettings"] = map[string]any{}
		}
		cpApp := s.cloneAppStateLocked()
		cpUC := s.cloneUserConfigLocked()
		s.mu.Unlock()
		s.persist()
		s.broadcastStateEvent(map[string]any{"appState": cpApp, "userConfig": cpUC})
		return 200, map[string]any{"userConfig": cpUC}, true

	// --- Workspace Trust ---
	case "GetWorkspaceTrust":
		rawPath := compatFirstStr(body, "workspaceUri", "uri", "path", "folderUri")
		key := s.compatNormalizeWorkspaceURI(rawPath)
		trustMap := s.compatGetMapSetting("workspaceTrust")
		trusted := true
		if key != "" {
			if v, ok := trustMap[key].(bool); ok {
				trusted = v
			}
		} else if v, ok := trustMap["__default__"].(bool); ok {
			trusted = v
		}
		return 200, map[string]any{
			"trusted":      trusted,
			"workspaceUri": key,
			"trust":        trustMap,
		}, true
	case "SetWorkspaceTrust":
		rawPath := compatFirstStr(body, "workspaceUri", "uri", "path", "folderUri")
		key := s.compatNormalizeWorkspaceURI(rawPath)
		if key == "" {
			key = "__default__"
		}
		trusted := true
		if v, ok := body["trusted"].(bool); ok {
			trusted = v
		}
		updated := s.compatMergeMapSetting("workspaceTrust", map[string]any{key: trusted})
		return 200, map[string]any{
			"ok":           true,
			"trusted":      trusted,
			"workspaceUri": key,
			"trust":        updated,
		}, true

	// --- Cascade Lifecycle / Editing / Revert ---
	case "CancelCascadeInvocation":
		cid := compatCascadeID(body)
		cancelled := false
		if s.execCtrl != nil {
			cancelled = s.execCtrl.cancelRun(cid)
		}
		changed := s.compatSetTrajectoryIdle(cid) || cancelled
		if cid != "" {
			s.broadcastStep(cid, s.buildStateUpdate(cid, "CASCADE_RUN_STATUS_IDLE", true, "", ""))
			s.broadcastSummary(cid)
		}
		return 200, map[string]any{"cancelled": changed, "cascadeId": cid}, true
	case "CancelCascadeSteps":
		cid := compatCascadeID(body)
		cancelled := false
		if s.execCtrl != nil {
			cancelled = s.execCtrl.cancelRun(cid)
		}
		changed := s.compatSetTrajectoryIdle(cid) || cancelled
		if cid != "" {
			s.broadcastStep(cid, s.buildStateUpdate(cid, "CASCADE_RUN_STATUS_IDLE", true, "", ""))
			s.broadcastSummary(cid)
		}
		return 200, map[string]any{"cancelled": changed, "cascadeId": cid}, true
	case "DeleteQueuedUserInputStep":
		return 200, map[string]any{"deleted": false}, true
	case "ForceStopCascadeTree":
		cid := compatCascadeID(body)
		stopped := []string{}
		if cid != "" {
			if s.execCtrl != nil {
				stopped = append(stopped, s.execCtrl.forceStopTree(cid)...)
			}
			if s.compatSetTrajectoryIdle(cid) && len(stopped) == 0 {
				stopped = append(stopped, cid)
			}
			s.broadcastStep(cid, s.buildStateUpdate(cid, "CASCADE_RUN_STATUS_IDLE", true, "", ""))
			s.broadcastSummary(cid)
		}
		return 200, map[string]any{"stopped": stopped, "cascadeId": cid}, true
	case "HandleCascadeUserInteraction":
		cid := compatCascadeID(body)
		approvalID := compatFirstStr(body, "approvalId", "interactionId", "id")
		approved := true
		if v, ok := body["approved"].(bool); ok {
			approved = v
		} else {
			dec := strings.ToLower(compatFirstStr(body, "decision", "action"))
			if dec == "deny" || dec == "denied" || dec == "reject" || dec == "rejected" || dec == "cancel" || dec == "false" || dec == "0" {
				approved = false
			}
		}
		resolved := false
		if s.execCtrl != nil {
			resolved = s.execCtrl.resolveApproval(approvalID, approved)
		}
		return 200, map[string]any{
			"accepted":   true,
			"resolved":   resolved,
			"approved":   approved,
			"cascadeId":  cid,
			"approvalId": approvalID,
		}, true
	case "AcknowledgeCascadeCodeEdit":
		return 200, map[string]any{
			"acknowledged": true,
			"cascadeId":    compatCascadeID(body),
		}, true
	case "GetRevertPreview":
		cid := compatCascadeID(body)
		stepIdx := compatStepIndex(body)
		toRemove := 0
		if cid != "" {
			s.mu.RLock()
			if tr := s.trajs[cid]; tr != nil {
				for _, st := range tr.Steps {
					if st.Index > stepIdx {
						toRemove++
					}
				}
			}
			s.mu.RUnlock()
		}
		fileChanges := []map[string]any{}
		if s.execCtrl != nil {
			fileChanges = s.execCtrl.previewRevert(cid, stepIdx)
		}
		codeEditPreviews := make([]map[string]any, 0, len(fileChanges))
		for _, fc := range fileChanges {
			p, _ := fc["path"].(string)
			act, _ := fc["action"].(string)
			actType := "CODE_EDIT_REVERT_ACTION_TYPE_MODIFY"
			if act == "delete" {
				actType = "CODE_EDIT_REVERT_ACTION_TYPE_DELETE"
			}
			codeEditPreviews = append(codeEditPreviews, map[string]any{
				"fileUri":    toFileURI(p),
				"actionType": actType,
			})
		}
		return 200, map[string]any{
			"cascadeId":        cid,
			"stepIndex":        stepIdx,
			"stepsToRemove":    toRemove,
			"fileChanges":      fileChanges,
			"codeEditPreviews": codeEditPreviews,
		}, true
	case "RevertToCascadeStep":
		cid := compatCascadeID(body)
		stepIdx := compatStepIndex(body)
		conversationOnly, _ := body["conversationOnly"].(bool)
		removed := 0
		revertedFiles, deletedFiles, revertErrs := []string{}, []string{}, []string{}
		if cid != "" {
			if s.execCtrl != nil {
				_ = s.execCtrl.cancelRun(cid)
				if !conversationOnly {
					revertedFiles, deletedFiles, revertErrs = s.execCtrl.applyRevert(cid, stepIdx)
				}
			}
			s.mu.Lock()
			if tr := s.trajs[cid]; tr != nil {
				kept := make([]stepRec, 0, len(tr.Steps))
				for _, st := range tr.Steps {
					if st.Index <= stepIdx {
						st.Index = len(kept)
						kept = append(kept, st)
					} else {
						removed++
					}
				}
				tr.Steps = kept
				tr.Status = "CASCADE_RUN_STATUS_IDLE"
				tr.UpdatedAt = time.Now()
			}
			s.mu.Unlock()
			s.persist()
			s.broadcastStep(cid, s.buildStateUpdate(cid, "CASCADE_RUN_STATUS_IDLE", true, "", ""))
			s.broadcastSummary(cid)
		}
		return 200, map[string]any{
			"cascadeId":    cid,
			"stepIndex":    stepIdx,
			"removedSteps": removed,
			"sentAsPrompt": false,
			"fileRevert": map[string]any{
				"revertedFiles": revertedFiles,
				"deletedFiles":  deletedFiles,
				"errors":        revertErrs,
			},
		}, true

	// --- Trajectory Metadata / Summaries ---
	case "RenameCascadeTrajectory":
		cid := compatCascadeID(body)
		title := compatFirstStr(body, "title", "name", "summary", "newTitle")
		if cid != "" && title != "" {
			s.mu.Lock()
			if tr := s.trajs[cid]; tr != nil {
				tr.Title = title
				tr.ImportedFromAgy = false
				tr.UpdatedAt = time.Now()
			}
			s.mu.Unlock()
			s.persist()
			s.broadcastSummary(cid)
			go s.syncTrajectoryToAgy(cid)
		}
		return 200, map[string]any{"ok": true, "cascadeId": cid, "title": title}, true
	case "UpdateConversationMetadata":
		cid := compatCascadeID(body)
		if cid != "" {
			title := compatFirstStr(body, "title", "summary")
			if meta, ok := body["metadata"].(map[string]any); ok && title == "" {
				title = compatFirstStr(meta, "title", "summary")
			}
			model := compatFirstStr(body, "model")
			s.mu.Lock()
			if tr := s.trajs[cid]; tr != nil {
				if title != "" {
					tr.Title = title
				}
				if model != "" {
					tr.Model = model
				}
				tr.ImportedFromAgy = false
				tr.UpdatedAt = time.Now()
			}
			s.mu.Unlock()
			s.persist()
			s.broadcastSummary(cid)
			go s.syncTrajectoryToAgy(cid)
		}
		return 200, map[string]any{"ok": true, "cascadeId": cid}, true
	case "UpdateConversationAnnotations":
		var cids []string
		if rawIDs, ok := body["cascadeIds"].([]any); ok {
			for _, id := range rawIDs {
				if str := strings.TrimSpace(fmt.Sprint(id)); str != "" && str != "<nil>" {
					cids = append(cids, str)
				}
			}
		} else if single := compatCascadeID(body); single != "" {
			cids = append(cids, single)
		}
		ann, _ := body["annotations"].(map[string]any)
		title := ""
		if ann != nil {
			title = compatFirstStr(ann, "title", "summary")
		}
		if len(cids) > 0 && (ann != nil || title != "") {
			s.mu.Lock()
			for _, cid := range cids {
				if tr := s.trajs[cid]; tr != nil {
					if ann != nil {
						if tr.Annotations == nil {
							tr.Annotations = map[string]any{}
						}
						for k, v := range ann {
							if v != nil {
								tr.Annotations[k] = v
							}
						}
						tr.ImportedFromAgy = false
					}
					if title != "" {
						tr.Title = title
						tr.ImportedFromAgy = false
						tr.UpdatedAt = time.Now()
					}
				}
			}
			s.mu.Unlock()
			s.persist()
			for _, cid := range cids {
				s.broadcastSummary(cid)
				if title != "" {
					go s.syncTrajectoryToAgy(cid)
				}
			}
		}
		return 200, map[string]any{}, true
	case "JetboxWriteSummary":
		cid := compatFirstStr(body, "cascadeId", "conversationId", "trajectoryId")
		title := ""
		var sumAnn map[string]any
		if sumObj, ok := body["summary"].(map[string]any); ok {
			title = compatFirstStr(sumObj, "summary", "title")
			sumAnn, _ = sumObj["annotations"].(map[string]any)
		} else if sVal, ok := body["summary"].(string); ok {
			title = strings.TrimSpace(sVal)
		} else {
			title = compatFirstStr(body, "title")
		}
		if cid != "" {
			now := time.Now()
			s.mu.Lock()
			tr := s.trajs[cid]
			if tr == nil {
				if title == "" {
					title = "New conversation"
				}
				model := "gemini-4-neon-high"
				if rawM, ok := s.appState["lastSelectedAgentModel"].(string); ok && strings.TrimSpace(rawM) != "" {
					model = rawM
				}
				var annCopy map[string]any
				if len(sumAnn) > 0 {
					annCopy = compatCloneMap(sumAnn)
				}
				s.trajs[cid] = &trajRec{
					CascadeID:   cid,
					Title:       title,
					Model:       model,
					Status:      "CASCADE_RUN_STATUS_IDLE",
					CreatedAt:   now,
					UpdatedAt:   now,
					Annotations: annCopy,
				}
			} else {
				if len(sumAnn) > 0 {
					if tr.Annotations == nil {
						tr.Annotations = map[string]any{}
					}
					for k, v := range sumAnn {
						if v != nil {
							tr.Annotations[k] = v
						}
					}
					tr.ImportedFromAgy = false
				}
				if title != "" && (tr.Title == "New Chat" || tr.Title == "New conversation" || tr.Title == "Chat" || len(tr.Steps) == 0) {
					tr.Title = title
					tr.ImportedFromAgy = false
					tr.UpdatedAt = now
				}
			}
			s.mu.Unlock()
			s.persist()
			s.broadcastSummary(cid)
		}
		return 200, map[string]any{}, true
	case "JetboxDeleteSummary":
		cid := compatFirstStr(body, "cascadeId", "conversationId", "trajectoryId")
		if cid != "" {
			s.mu.Lock()
			s.deleteTrajectoryLocked(cid)
			s.mu.Unlock()
			s.persist()
			s.broadcastSummaryDelete(cid)
			if !isFreshHistoryEnabled() {
				go func(id string) { _ = deleteTrajectoryFromAntigravityDB(id) }(cid)
			}
		}
		return 200, map[string]any{}, true

	// --- Filesystem / Workspace / Diff / Search ---
	case "ResolveFolder":
		folderURI := compatFirstStr(body, "folderUri", "uri", "path")
		folderPath := compatURIToPath(folderURI)
		if folderPath != "" {
			if _, err := os.Stat(filepath.Join(folderPath, ".git")); err == nil {
				return 200, map[string]any{"resourceType": 2, "vcsType": 4}, true
			}
		}
		return 200, map[string]any{"resourceType": 4, "vcsType": 0}, true
	case "ReadDir":
		rawURI := compatFirstStr(body, "uri", "path")
		dirPath := compatURIToPath(rawURI)
		if dirPath == "" {
			dirPath = s.workspace
		}
		entries, err := os.ReadDir(dirPath)
		if err != nil {
			return 200, map[string]any{"entries": []any{}}, true
		}
		sort.Slice(entries, func(i, j int) bool {
			di, dj := entries[i].IsDir(), entries[j].IsDir()
			if di != dj {
				return di
			}
			return strings.ToLower(entries[i].Name()) < strings.ToLower(entries[j].Name())
		})
		out := make([]map[string]any, 0, len(entries))
		for _, e := range entries {
			ft := 1
			if e.IsDir() {
				ft = 2
			}
			out = append(out, map[string]any{
				"uri":      compatPathToURI(filepath.Join(dirPath, e.Name())),
				"fileType": ft,
			})
		}
		return 200, map[string]any{"entries": out}, true
	case "StatUri", "StatFile":
		raw := compatFirstStr(body, "uri", "path")
		if raw == "" {
			return 400, map[string]any{"code": "invalid_argument", "message": "Missing path or uri"}, true
		}
		target := resolveSafePath(s.workspace, raw)
		st, err := os.Stat(target)
		if err != nil {
			return 404, map[string]any{"code": "not_found", "message": "Not found: " + raw}, true
		}
		ft := 1
		if st.IsDir() {
			ft = 2
		}
		return 200, map[string]any{
			"type":     ft,
			"fileType": ft,
			"isDir":    st.IsDir(),
			"size":     strconv.FormatInt(st.Size(), 10),
			"mtime":    st.ModTime().UTC().Format(time.RFC3339),
			"path":     target,
			"uri":      compatPathToURI(target),
		}, true
	case "CreateDirectory":
		raw := compatFirstStr(body, "uri", "path")
		if raw == "" {
			return 400, map[string]any{"code": "invalid_argument", "message": "Missing path/uri"}, true
		}
		target := resolveSafePath(s.workspace, raw)
		if err := os.MkdirAll(target, 0o755); err != nil {
			return 500, map[string]any{"code": "internal", "message": err.Error()}, true
		}
		return 200, map[string]any{"ok": true, "path": target, "uri": compatPathToURI(target)}, true
	case "DeleteFile", "DeleteFileOrDirectory":
		raw := compatFirstStr(body, "uri", "path")
		if raw == "" {
			return 400, map[string]any{"code": "invalid_argument", "message": "Missing path/uri"}, true
		}
		target := resolveSafePath(s.workspace, raw)
		wsClean := filepath.Clean(s.workspace)
		if filepath.Clean(target) == wsClean {
			return 400, map[string]any{"code": "invalid_argument", "message": "Refusing to delete workspace root"}, true
		}
		if _, err := os.Stat(target); os.IsNotExist(err) {
			return 200, map[string]any{"deleted": false, "path": target}, true
		}
		var err error
		if method == "DeleteFile" {
			err = os.Remove(target)
		} else {
			err = os.RemoveAll(target)
		}
		if err != nil {
			return 500, map[string]any{"code": "internal", "message": err.Error()}, true
		}
		return 200, map[string]any{"deleted": true, "path": target}, true
	case "GetFileDiff":
		raw := compatFirstStr(body, "path", "uri", "filePath")
		staged, _ := body["staged"].(bool)
		target := raw
		if strings.HasPrefix(target, "file://") {
			target = compatURIToPath(target)
		}
		if target != "" && filepath.IsAbs(target) {
			if rel, err := filepath.Rel(s.workspace, target); err == nil && !strings.HasPrefix(rel, "..") {
				target = rel
			}
		}
		out, err := gitDiff(ctx, s.workspace, target, staged)
		if err != nil {
			return 200, map[string]any{"diff": "", "path": target, "error": err.Error()}, true
		}
		return 200, map[string]any{"diff": out, "path": target}, true
	case "SearchCode":
		query := compatFirstStr(body, "query")
		if query == "" {
			return 200, map[string]any{"matches": []string{}, "results": []any{}, "totalResults": 0}, true
		}
		baseRaw := compatFirstStr(body, "path", "uri")
		base := s.workspace
		if baseRaw != "" {
			base = resolveSafePath(s.workspace, baseRaw)
		}
		maxResults := toInt(body["maxResults"])
		if maxResults <= 0 {
			maxResults = toInt(body["max_results"])
		}
		if maxResults <= 0 {
			maxResults = 200
		}
		hits, _ := searchWorkspace(ctx, base, query, maxResults)
		lines := make([]string, 0, len(hits))
		for _, h := range hits {
			lines = append(lines, fmt.Sprintf("%s:%d:%s", h.Path, h.Line, h.Text))
		}
		return 200, map[string]any{
			"matches":      lines,
			"results":      hits,
			"totalResults": len(hits),
		}, true
	case "GetRepoInfos":
		rawURIs, _ := body["repoUris"].([]any)
		repos := make([]map[string]any, 0, len(rawURIs))
		for _, ru := range rawURIs {
			uri := strings.TrimSpace(fmt.Sprint(ru))
			if info := compatReadGitRepoInfo(ctx, uri); info != nil {
				repos = append(repos, info)
			}
		}
		return 200, map[string]any{"repos": repos}, true
	case "AddTrackedWorkspace":
		raw := compatFirstStr(body, "workspaceUri", "uri", "path")
		uris := s.compatGetStringListSetting("trackedWorkspaces")
		if raw != "" {
			uri := s.compatNormalizeWorkspaceURI(raw)
			if uri != "" && !compatContainsStr(uris, uri) {
				uris = append(uris, uri)
				s.compatSetStringListSetting("trackedWorkspaces", uris)
			}
		}
		return 200, map[string]any{"workspaceUris": uris}, true
	case "RemoveTrackedWorkspace":
		raw := compatFirstStr(body, "workspaceUri", "uri", "path")
		uris := s.compatGetStringListSetting("trackedWorkspaces")
		if raw != "" {
			uri := s.compatNormalizeWorkspaceURI(raw)
			filtered := make([]string, 0, len(uris))
			changed := false
			for _, u := range uris {
				if u == uri {
					changed = true
					continue
				}
				filtered = append(filtered, u)
			}
			if changed {
				uris = filtered
				s.compatSetStringListSetting("trackedWorkspaces", uris)
			}
		}
		return 200, map[string]any{"workspaceUris": uris}, true
	case "CreateProject":
		rawPath := compatFirstStr(body, "path", "rootUri", "uri")
		projPath := s.workspace
		if rawPath != "" {
			projPath = resolveSafePath(s.workspace, rawPath)
		}
		pid := compatFirstStr(body, "id", "name")
		if pid == "" {
			pid = filepath.Base(projPath)
		}
		name := compatFirstStr(body, "name")
		if name == "" {
			name = filepath.Base(projPath)
		}
		proj := map[string]any{
			"id":   pid,
			"name": name,
			"path": projPath,
			"uri":  compatPathToURI(projPath),
		}
		saved := s.updateProject(pid, proj)
		ids, _ := s.listProjects()
		return 200, map[string]any{"project": saved, "projectIds": ids}, true

	// --- Customizations / Skills / Rules / Workflows / Slash Commands ---
	case "GetAllSkills":
		return 200, map[string]any{"skills": compatScanSkills(s.workspace)}, true
	case "GetAllRules":
		rules := compatScanWorkspaceFiles(filepath.Join(s.workspace, ".agents", "rules"), filepath.Join(s.workspace, ".agent", "rules"))
		return 200, map[string]any{"memories": rules, "rules": rules}, true
	case "GetAllWorkflows":
		workflows := compatScanWorkspaceFiles(filepath.Join(s.workspace, ".agents", "workflows"), filepath.Join(s.workspace, ".agent", "workflows"))
		return 200, map[string]any{"workflows": workflows}, true
	case "GetSlashCommands":
		workflows := compatScanWorkspaceFiles(filepath.Join(s.workspace, ".agents", "workflows"), filepath.Join(s.workspace, ".agent", "workflows"))
		cmds := compatBuildSlashCommands(workflows)
		seen := map[string]bool{}
		for _, c := range cmds {
			if info, ok := c["info"].(map[string]any); ok {
				if n, ok := info["name"].(string); ok {
					seen[strings.ToLower(n)] = true
				}
			}
		}
		if s.plugins != nil {
			for _, sk := range s.plugins.AllSkills() {
				key := strings.ToLower(strings.TrimSpace(sk.Name))
				if key == "" || seen[key] {
					continue
				}
				seen[key] = true
				cmds = append(cmds, map[string]any{
					"info":        map[string]any{"name": sk.Name, "type": 2},
					"description": "Skill: " + sk.Name,
				})
			}
		}
		return 200, map[string]any{"commands": cmds}, true
	case "GetAllCustomizations":
		skills := compatScanSkills(s.workspace)
		rules := compatScanWorkspaceFiles(filepath.Join(s.workspace, ".agents", "rules"), filepath.Join(s.workspace, ".agent", "rules"))
		workflows := compatScanWorkspaceFiles(filepath.Join(s.workspace, ".agents", "workflows"), filepath.Join(s.workspace, ".agent", "workflows"))
		plugins := s.plugins.GetAllPlugins()
		return 200, map[string]any{
			"skills":         skills,
			"rules":          rules,
			"workflows":      workflows,
			"plugins":        plugins,
			"customizations": []any{},
		}, true

	// --- Plugins & Marketplace (backed by plugins.go) ---
	case "GetAllPlugins":
		return 200, map[string]any{"plugins": s.plugins.GetAllPlugins()}, true
	case "GetPlugin", "GetCascadePluginById":
		pid := compatFirstStr(body, "pluginId", "id", "cascadePluginId", "name")
		if p, ok := s.plugins.GetPlugin(pid); ok {
			return 200, map[string]any{"plugin": p}, true
		}
		return 200, map[string]any{}, true
	case "ListRemotePlugins":
		res := s.plugins.SearchMarketplace(ctx, "", "")
		return 200, map[string]any{"plugins": res.Customizations}, true
	case "GetMarketplaceFeatured":
		return 200, s.plugins.GetMarketplaceFeatured(ctx), true
	case "GetMarketplaceBundles":
		return 200, map[string]any{"bundles": s.plugins.GetMarketplaceBundles(ctx)}, true
	case "SearchMarketplace":
		q := compatFirstStr(body, "query")
		gid := compatFirstStr(body, "groupId")
		res := s.plugins.SearchMarketplace(ctx, q, gid)
		return 200, map[string]any{
			"items":          res.Customizations,
			"customizations": res.Customizations,
			"groups":         res.Groups,
			"bundles":        res.Bundles,
			"nextPageToken":  res.NextPageToken,
			"total":          len(res.Customizations),
		}, true
	case "GetMarketplaceCustomization":
		id := compatFirstStr(body, "id", "pluginId")
		res := s.plugins.SearchMarketplace(ctx, id, "")
		for _, item := range res.Customizations {
			if item.ID == id || item.DisplayName == id {
				return 200, map[string]any{"customization": item}, true
			}
		}
		return 200, map[string]any{}, true
	case "InstallCustomization", "InstallPlugin":
		res := s.plugins.InstallPlugin(ctx, body)
		return 200, map[string]any{
			"success":    res.Success,
			"ok":         res.Success,
			"message":    res.Message,
			"installDir": res.InstallDir,
			"plugin":     res.Plugin,
		}, true
	case "TogglePlugin":
		pid := compatFirstStr(body, "pluginId", "id", "name")
		enabled := true
		if v, ok := body["enabled"].(bool); ok {
			enabled = v
		} else if d, ok := body["disabled"].(bool); ok {
			enabled = !d
		}
		p, err := s.plugins.TogglePlugin(pid, enabled)
		if err != nil {
			return 404, map[string]any{"code": "not_found", "message": err.Error()}, true
		}
		return 200, map[string]any{"plugin": p}, true
	case "DeletePlugin":
		pid := compatFirstStr(body, "pluginId", "id", "name")
		deleted := s.plugins.DeletePlugin(pid)
		return 200, map[string]any{"deleted": deleted}, true

	// --- Code Index (backed by code_index.go) ---
	case "IndexWorkspace":
		raw := compatFirstStr(body, "path", "uri")
		target := s.workspace
		if raw != "" {
			target = resolveSafePath(s.workspace, raw)
		}
		st := s.index.IndexWorkspace(target)
		return 200, compatCodeIndexStatusMap(st), true
	case "GetIndexStatus":
		st := s.index.GetIndexStatus()
		return 200, compatCodeIndexStatusMap(st), true
	case "SearchIndex":
		q := compatFirstStr(body, "query")
		limit := toInt(body["limit"])
		if limit <= 0 {
			limit = toInt(body["maxResults"])
		}
		hits := s.index.SearchIndex(q, limit)
		return 200, map[string]any{"hits": hits, "totalResults": len(hits)}, true

	// --- MCP Extended RPCs ---
	case "GetMcpServerTemplates":
		return 200, map[string]any{"templates": []any{}}, true
	case "ToggleMcpServer":
		name := compatFirstStr(body, "name", "serverName", "server")
		enabled := true
		if v, ok := body["enabled"].(bool); ok {
			enabled = v
		} else if d, ok := body["disabled"].(bool); ok {
			enabled = !d
		}
		var targetCfg mcpServerConfig
		found := false
		for _, cfg := range s.mcp.configs() {
			if cfg.Name == name {
				cfg.Enabled = enabled
				targetCfg = cfg
				found = true
				break
			}
		}
		if found {
			s.mcp.add(targetCfg)
			s.mcp.refresh(ctx)
			s.persist()
		}
		states := s.mcp.states()
		var st map[string]any
		for _, entry := range states {
			if entry["serverName"] == name {
				st = entry
				break
			}
		}
		if st == nil {
			st = map[string]any{"serverName": name, "status": "ERROR", "error": "Unknown MCP server"}
		}
		return 200, map[string]any{"state": st, "states": states}, true
	case "ListMcpPrompts":
		return 200, map[string]any{"prompts": s.compatListMcpItems(ctx, "prompts/list", "prompts")}, true
	case "GetMcpPrompt":
		srv := compatFirstStr(body, "server", "serverName")
		name := compatFirstStr(body, "name", "promptName")
		args, _ := body["arguments"].(map[string]any)
		res, err := s.compatMcpRPC(ctx, srv, "prompts/get", map[string]any{"name": name, "arguments": args})
		if err != nil {
			return 200, map[string]any{"error": err.Error(), "messages": []any{}}, true
		}
		return 200, res, true
	case "ListMcpResources":
		return 200, map[string]any{"resources": s.compatListMcpItems(ctx, "resources/list", "resources")}, true
	case "ReadMcpResource", "GetMcpAppResource":
		srv := compatFirstStr(body, "server", "serverName")
		uri := compatFirstStr(body, "uri", "resourceUri")
		res, err := s.compatMcpRPC(ctx, srv, "resources/read", map[string]any{"uri": uri})
		if err != nil {
			return 200, map[string]any{"error": err.Error(), "contents": []any{}}, true
		}
		return 200, res, true
	case "CallMcpAppTool":
		srv := compatFirstStr(body, "server", "serverName")
		tool := compatFirstStr(body, "tool", "toolName", "name")
		args, _ := body["arguments"].(map[string]any)
		if args == nil {
			args = map[string]any{}
		}
		res, err := s.mcp.callTool(ctx, srv, tool, args)
		if err != nil {
			return 200, map[string]any{
				"isError": true,
				"error":   err.Error(),
				"content": []any{map[string]any{"type": "text", "text": err.Error()}},
			}, true
		}
		return 200, res, true
	case "LaunchMcpApp":
		srv := compatFirstStr(body, "server", "serverName")
		uri := compatFirstStr(body, "uri", "resourceUri")
		return 200, map[string]any{"ok": true, "serverName": srv, "uri": uri}, true

	// --- Terminals ---
	case "CloseTerminal", "KillTerminal":
		tid := compatFirstStr(body, "terminalId")
		removed := s.pty.remove(tid)
		return 200, map[string]any{"closed": removed}, true
	case "ResizeTerminal":
		tid := compatFirstStr(body, "terminalId")
		ps := s.pty.get(tid)
		if ps == nil {
			return 200, map[string]any{"ok": false}, true
		}
		cols := toInt(body["cols"])
		rows := toInt(body["rows"])
		if cols <= 0 {
			cols = 80
		}
		if rows <= 0 {
			rows = 24
		}
		ps.resize(cols, rows)
		return 200, map[string]any{"ok": true}, true

	// --- Sidecars & Automations (backed by automations.go) ---
	case "ManageSidecar":
		return 200, s.automations.HandleManageSidecar(ctx, body), true
	case "GetSidecarEvents":
		sid := compatFirstStr(body, "sidecarId", "id")
		return 200, map[string]any{"events": s.automations.GetAutomationEvents(sid)}, true
	case "ResolveSidecarConfig":
		sid := compatFirstStr(body, "sidecarId", "id")
		if a, ok := s.automations.GetAutomation(sid); ok && a.Config != nil {
			return 200, map[string]any{"resolvedConfig": a.Config}, true
		}
		return 200, map[string]any{"resolvedConfig": map[string]any{}}, true
	case "ListAutomations":
		return 200, map[string]any{"automations": s.automations.ListAutomations()}, true
	case "CreateAutomation":
		raw, _ := json.Marshal(body)
		var a Automation
		_ = json.Unmarshal(raw, &a)
		created, err := s.automations.CreateAutomation(a)
		if err != nil {
			return 400, map[string]any{"code": "invalid_argument", "message": err.Error()}, true
		}
		return 200, map[string]any{"automation": created}, true
	case "UpdateAutomation":
		id := compatFirstStr(body, "id", "sidecarId")
		updated, err := s.automations.UpdateAutomation(id, body)
		if err != nil {
			return 404, map[string]any{"code": "not_found", "message": err.Error()}, true
		}
		return 200, map[string]any{"automation": updated}, true
	case "DeleteAutomation":
		id := compatFirstStr(body, "id", "sidecarId")
		return 200, map[string]any{"deleted": s.automations.DeleteAutomation(id)}, true
	case "ToggleAutomation":
		id := compatFirstStr(body, "id", "sidecarId")
		enabled := true
		if v, ok := body["enabled"].(bool); ok {
			enabled = v
		}
		updated, err := s.automations.ToggleAutomation(id, enabled)
		if err != nil {
			return 404, map[string]any{"code": "not_found", "message": err.Error()}, true
		}
		return 200, map[string]any{"automation": updated}, true
	case "RunAutomationNow":
		id := compatFirstStr(body, "id", "sidecarId")
		updated, err := s.automations.RunAutomationNow(ctx, id)
		if err != nil {
			return 404, map[string]any{"code": "not_found", "message": err.Error()}, true
		}
		return 200, map[string]any{"automation": updated}, true

	// --- Audio Transcription ---
	case "TranscribeAudio":
		return 200, s.compatTranscribeAudio(ctx, body), true

	// --- Clean read-only list probes matching server.py shapes ---
	case "ListSidecarLogFiles":
		var names []string
		if s.automations != nil {
			for _, a := range s.automations.ListAutomations() {
				if a.SidecarID != "" {
					names = append(names, a.SidecarID+".log")
				}
			}
		}
		if names == nil {
			names = []string{}
		}
		return 200, map[string]any{"logFilenames": names}, true
	case "ListConversationSidecars":
		if s.automations != nil {
			return 200, map[string]any{"sidecars": s.automations.SidecarStatusInfos()}, true
		}
		return 200, map[string]any{"sidecars": []any{}}, true
	case "ListBackgroundTasks":
		if s.bgTasks != nil {
			return 200, map[string]any{"tasks": s.bgTasks.list()}, true
		}
		return 200, map[string]any{"tasks": []any{}}, true
	case "GetCustomizationStates":
		return 200, map[string]any{"states": []any{}}, true
	case "ListPluginAuthProviders":
		if s.pluginAuth != nil {
			return 200, map[string]any{"providers": s.pluginAuth.listProviders(), "catalogMcpServers": []any{}}, true
		}
		return 200, map[string]any{"providers": []any{}, "catalogMcpServers": []any{}}, true
	case "ListPluginPermissionGrants":
		if s.pluginAuth != nil {
			return 200, map[string]any{"grants": s.pluginAuth.listPermissions()}, true
		}
		return 200, map[string]any{"grants": []any{}}, true
	case "GetMarketplacePluginUpdates":
		return 200, map[string]any{"updates": []any{}}, true
	case "ListContextProviders":
		return 200, map[string]any{"providers": []any{}}, true
	case "GetAgentScripts":
		return 200, map[string]any{"scripts": []any{}}, true
	case "GetInputCompletion":
		prefix := compatFirstStr(body, "prefix", "input", "text")
		suffix := compatFirstStr(body, "suffix")
		lang := compatFirstStr(body, "language", "languageId")
		if s.autocomplete != nil && prefix != "" {
			if sug, _, err := s.autocomplete.complete(ctx, compatFirstStr(body, "model"), lang, prefix, suffix, false); err == nil && sug != "" {
				return 200, map[string]any{"completions": []any{map[string]any{"text": sug, "insertText": sug}}}, true
			}
		}
		return 200, map[string]any{"completions": []any{}}, true
	case "GetRemoteControlInfo":
		return 200, map[string]any{"enabled": false}, true
	case "GetTokenBase":
		return 200, map[string]any{}, true

	// --- Capabilities, Panel Init, & Conversation Helpers ---
	case "GetCapabilities":
		return 200, map[string]any{
			"capabilities": map[string]any{
				"cascade":          true,
				"terminal":         true,
				"browser":          true,
				"mcp":              true,
				"vcs":              true,
				"codeIndex":        true,
				"automations":      true,
				"plugins":          true,
				"remoteAccessible": s.remoteAccessible,
			},
		}, true
	case "InitializeCascadePanelState":
		s.mu.RLock()
		cp := compatCloneMap(s.appState)
		s.mu.RUnlock()
		return 200, map[string]any{
			"appState":     cp,
			"userSettings": s.compatGetMapSetting("userSettings"),
			"workspace":    s.workspace,
		}, true
	case "GetConversationMetadata":
		cid := compatFirstStr(body, "cascadeId", "conversationId")
		s.mu.RLock()
		tr := s.trajs[cid]
		var meta map[string]any
		if tr != nil {
			meta = map[string]any{
				"cascadeId": tr.CascadeID,
				"title":     tr.Title,
				"model":     tr.Model,
				"status":    tr.Status,
				"createdAt": tr.CreatedAt.Format(time.RFC3339),
				"updatedAt": tr.UpdatedAt.Format(time.RFC3339),
				"stepCount": len(tr.Steps),
			}
		}
		s.mu.RUnlock()
		if meta == nil {
			return 404, map[string]any{"code": "not_found", "message": "trajectory not found"}, true
		}
		return 200, map[string]any{"metadata": meta}, true
	case "LoadTrajectory":
		cid := compatFirstStr(body, "cascadeId", "conversationId")
		s.mu.RLock()
		tr := s.trajs[cid]
		s.mu.RUnlock()
		if tr == nil {
			return 404, map[string]any{"code": "not_found", "message": "trajectory not found"}, true
		}
		return 200, map[string]any{"trajectory": tr}, true
	case "GetTrajectoryTurns":
		cid := compatFirstStr(body, "cascadeId", "conversationId")
		s.mu.RLock()
		tr := s.trajs[cid]
		var steps []stepRec
		if tr != nil {
			steps = append(steps, tr.Steps...)
		}
		s.mu.RUnlock()
		if tr == nil {
			return 404, map[string]any{"code": "not_found", "message": "trajectory not found"}, true
		}
		turns := make([]map[string]any, 0, len(steps))
		for _, st := range steps {
			turns = append(turns, map[string]any{
				"stepIndex": st.Index,
				"role":      st.Role,
				"stepType":  st.StepType,
				"content":   st.Content,
			})
		}
		return 200, map[string]any{"turns": turns}, true
	case "ConvertTrajectoryToMarkdown":
		cid := compatFirstStr(body, "cascadeId", "conversationId")
		s.mu.RLock()
		tr := s.trajs[cid]
		var md strings.Builder
		if tr != nil {
			md.WriteString("# " + tr.Title + "\n\n")
			for _, st := range tr.Steps {
				md.WriteString(fmt.Sprintf("## %s (step %d)\n\n%s\n\n", st.Role, st.Index, st.Content))
			}
		}
		s.mu.RUnlock()
		if tr == nil {
			return 404, map[string]any{"code": "not_found", "message": "trajectory not found"}, true
		}
		return 200, map[string]any{"markdown": md.String()}, true
	case "SearchConversations":
		q := strings.ToLower(strings.TrimSpace(compatFirstStr(body, "query", "q")))
		s.mu.RLock()
		results := []map[string]any{}
		for _, tr := range s.trajs {
			matched := q == "" || strings.Contains(strings.ToLower(tr.Title), q)
			if !matched {
				for _, st := range tr.Steps {
					if strings.Contains(strings.ToLower(st.Content), q) {
						matched = true
						break
					}
				}
			}
			if matched {
				results = append(results, map[string]any{
					"cascadeId": tr.CascadeID,
					"title":     tr.Title,
					"updatedAt": tr.UpdatedAt.Format(time.RFC3339),
					"stepCount": len(tr.Steps),
				})
			}
		}
		s.mu.RUnlock()
		return 200, map[string]any{"conversations": results}, true
	case "GetTrajectoryFileDiffs", "GetTurnDiff", "GetCodeActionDiff", "GetWorktreeDiff":
		diff, _ := gitDiff(ctx, s.workspace, compatFirstStr(body, "path", "filePath"), false)
		return 200, map[string]any{"diff": diff, "fileDiffs": []any{}}, true
	case "AcknowledgeCodeActionStep":
		return 200, map[string]any{"ok": true}, true
	case "DiscardFileChanges":
		var paths []string
		if arr, ok := body["paths"].([]any); ok {
			for _, p := range arr {
				if ps, ok := p.(string); ok && ps != "" {
					paths = append(paths, ps)
				}
			}
		} else if p := compatFirstStr(body, "path", "filePath"); p != "" {
			paths = append(paths, p)
		}
		if len(paths) == 0 {
			return 400, map[string]any{"code": "invalid_argument", "message": "paths required"}, true
		}
		res, err := gitDiscard(ctx, s.workspace, paths)
		if err != nil {
			return 500, map[string]any{"code": "internal", "message": err.Error()}, true
		}
		return 200, res, true
	case "GetSuggestedUserInput":
		return 200, map[string]any{"suggestions": []any{}}, true
	case "WaitForConversationFullyIdle":
		cid := compatFirstStr(body, "conversationId", "cascadeId")
		s.mu.RLock()
		tr := s.trajs[cid]
		running := tr != nil && tr.Status == "CASCADE_RUN_STATUS_RUNNING"
		s.mu.RUnlock()
		if !running {
			return 200, map[string]any{"idle": true}, true
		}
		ch := make(chan map[string]any, 16)
		s.mu.Lock()
		s.stepSubs[cid] = append(s.stepSubs[cid], ch)
		s.mu.Unlock()
		defer s.unsubscribeStep(cid, ch)
		waitCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		for {
			select {
			case <-waitCtx.Done():
				return 200, map[string]any{"idle": false}, true
			case evt := <-ch:
				if u, ok := evt["update"].(map[string]any); ok {
					if idle, _ := u["fullyIdle"].(bool); idle {
						return 200, map[string]any{"idle": true}, true
					}
				}
			}
		}

	// --- Extended VCS / Git / Worktree RPCs ---
	case "GetVersionControlFileContent":
		p := compatFirstStr(body, "path", "filePath")
		ref := compatFirstStr(body, "ref", "commit", "revision")
		out, err := gitShowFile(ctx, s.workspace, ref, p)
		if err != nil {
			return 404, map[string]any{"code": "not_found", "message": err.Error()}, true
		}
		return 200, map[string]any{"content": out}, true
	case "GitPush":
		res, err := gitPush(ctx, s.workspace, compatFirstStr(body, "remote"), compatFirstStr(body, "branch"))
		if err != nil {
			return 500, map[string]any{"code": "internal", "message": err.Error(), "output": res["output"]}, true
		}
		return 200, res, true
	case "CheckoutCommit", "CheckoutWorktree":
		ref := compatFirstStr(body, "commit", "branch", "ref", "worktreePath")
		res, err := gitCheckout(ctx, s.workspace, ref)
		if err != nil {
			return 500, map[string]any{"code": "internal", "message": err.Error(), "output": res["output"]}, true
		}
		return 200, res, true
	case "GetCommitDetails":
		res, err := gitCommitDetails(ctx, s.workspace, compatFirstStr(body, "commit", "hash", "sha"))
		if err != nil {
			return 404, map[string]any{"code": "not_found", "message": err.Error()}, true
		}
		return 200, res, true
	case "CreateWorktree":
		wtPath := compatFirstStr(body, "worktreePath", "path")
		branch := compatFirstStr(body, "branch")
		createBr, _ := body["createBranch"].(bool)
		res, err := gitCreateWorktree(ctx, s.workspace, wtPath, branch, createBr)
		if err != nil {
			return 500, map[string]any{"code": "internal", "message": err.Error(), "output": res["output"]}, true
		}
		return 200, res, true
	case "DeleteWorktree":
		wtPath := compatFirstStr(body, "worktreePath", "path")
		force, _ := body["force"].(bool)
		res, err := gitDeleteWorktree(ctx, s.workspace, wtPath, force)
		if err != nil {
			return 500, map[string]any{"code": "internal", "message": err.Error(), "output": res["output"]}, true
		}
		return 200, res, true
	case "GenerateCommitMessage":
		diff, _ := gitDiff(ctx, s.workspace, "", true)
		if strings.TrimSpace(diff) == "" {
			diff, _ = gitDiff(ctx, s.workspace, "", false)
		}
		if strings.TrimSpace(diff) == "" {
			return 200, map[string]any{"message": ""}, true
		}
		if len(diff) > 8000 {
			diff = diff[:8000]
		}
		msg := "chore: update workspace changes"
		if s.proxy != nil {
			gctx, cancel := context.WithTimeout(ctx, 10*time.Second)
			model := compatFirstStr(body, "model")
			if model == "" {
				model = "gemini-2.5-flash"
			}
			txt, _, _, err := s.proxy.StreamChatWithTools(gctx, model, []map[string]any{
				{"role": "system", "content": "Write a concise single-line conventional commit message for the diff. Reply with only the commit message."},
				{"role": "user", "content": diff},
			}, nil, nil)
			cancel()
			if err == nil {
				if line := strings.TrimSpace(strings.Split(txt, "\n")[0]); line != "" {
					msg = strings.Trim(line, "`\"'")
				}
			}
		}
		return 200, map[string]any{"message": msg}, true

	// --- Direct Command Execution & Terminal Helpers ---
	case "RunCommand", "HandleStreamingCommand", "StreamTerminalShellCommand":
		command := compatFirstStr(body, "command", "commandLine", "cmd")
		if command == "" {
			return 400, map[string]any{"code": "invalid_argument", "message": "command is required"}, true
		}
		cwd := compatFirstStr(body, "cwd", "workingDirectory")
		if cwd == "" {
			cwd = s.workspace
		}
		cctx, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		cmd := exec.CommandContext(cctx, "sh", "-c", command)
		cmd.Dir = cwd
		var stdout, stderr bytes.Buffer
		cmd.Stdout = &stdout
		cmd.Stderr = &stderr
		err := cmd.Run()
		exitCode := 0
		if err != nil {
			if ee, ok := err.(*exec.ExitError); ok {
				exitCode = ee.ExitCode()
			} else {
				exitCode = 1
			}
		}
		return 200, map[string]any{
			"ok":       exitCode == 0,
			"exitCode": exitCode,
			"stdout":   stdout.String(),
			"stderr":   stderr.String(),
		}, true
	case "ValidateTerminalSetupScript":
		return 200, map[string]any{"valid": true}, true

	// --- Browser & DevTools Helpers ---
	case "CaptureScreenshot":
		res, err := s.browser.screenshot(ctx, compatFirstStr(body, "tabId", "targetId"), compatFirstStr(body, "format"), body["fullPage"] == true, toInt(body["quality"]))
		if err != nil {
			return browserErrorStatus(err), map[string]any{"code": "unavailable", "message": err.Error()}, true
		}
		return 200, res, true
	case "CaptureConsoleLogs":
		res, _ := s.browser.captureConsoleLogs(ctx, compatFirstStr(body, "tabId", "targetId"))
		return 200, res, true
	case "SmartOpenBrowser":
		rawURL := compatFirstStr(body, "url", "targetUrl")
		if rawURL == "" {
			return 200, s.browser.getState(ctx), true
		}
		res, err := s.browser.navigate(ctx, compatFirstStr(body, "tabId", "targetId"), rawURL, true)
		if err != nil {
			return browserErrorStatus(err), map[string]any{"code": "unavailable", "message": err.Error()}, true
		}
		return 200, res, true
	case "SkipBrowserSubagent", "SetBrowserOpenConversation", "BrowserValidateCascadeOrCancelOverlay":
		return 200, map[string]any{"ok": true}, true
	case "CheckDevToolsActivePort":
		port := s.browser.currentPort()
		return 200, map[string]any{"active": port > 0, "port": port}, true

	// --- Customizations & MCP OAuth ---
	case "CreateCustomizationFile", "UpdateCustomization":
		kind := compatFirstStr(body, "kind", "type")
		name := compatFirstStr(body, "name", "id", "fileName")
		content, _ := body["content"].(string)
		p, err := s.plugins.CreateCustomizationFile(s.workspace, kind, name, content)
		if err != nil {
			return 400, map[string]any{"code": "invalid_argument", "message": err.Error()}, true
		}
		return 200, map[string]any{"ok": true, "path": p}, true
	case "DeleteSkill":
		name := compatFirstStr(body, "name", "skillName", "id")
		if err := s.plugins.DeleteSkill(name); err != nil {
			return 400, map[string]any{"code": "invalid_argument", "message": err.Error()}, true
		}
		return 200, map[string]any{"ok": true}, true
	case "CopyBuiltinWorkflowToWorkspace", "ScanSkillsConfigFile", "ListCustomizationPathsByFile", "UpdateCustomizationPathsFile":
		return 200, map[string]any{"ok": true, "paths": []any{}}, true
	case "ProbeMcpServerAuth":
		return 200, s.mcp.probeAuth(compatFirstStr(body, "serverName", "name")), true
	case "StartMcpOAuthSignIn", "CompleteMcpOAuth", "DisconnectMcpOAuth":
		return 200, map[string]any{"ok": true}, true

	// --- Model Response Helpers ---
	case "GetModelResponse", "StreamModelResponse":
		prompt := compatFirstStr(body, "prompt", "message", "text")
		model := compatFirstStr(body, "model")
		if model == "" {
			model = s.overrideModel
		}
		if model == "" {
			model = "gemini-2.5-flash"
		}
		var msgs []map[string]any
		if rawMsgs, ok := body["messages"].([]any); ok {
			for _, m := range rawMsgs {
				if mm, ok := m.(map[string]any); ok {
					msgs = append(msgs, mm)
				}
			}
		}
		if len(msgs) == 0 {
			if prompt == "" {
				return 400, map[string]any{"code": "invalid_argument", "message": "prompt or messages required"}, true
			}
			msgs = []map[string]any{{"role": "user", "content": prompt}}
		}
		txt, think, _, err := s.proxy.StreamChatWithTools(ctx, model, msgs, nil, nil)
		if err != nil {
			return 502, map[string]any{"code": "unavailable", "message": err.Error()}, true
		}
		return 200, map[string]any{"response": txt, "thinking": think, "model": model}, true

	// --- Native Memory ---
	case "ListNativeMemories":
		return 200, map[string]any{"memories": s.listNativeMemories()}, true
	case "GetNativeMemory":
		id := compatFirstStr(body, "id", "memoryId", "key")
		rec, ok := s.getNativeMemory(id)
		if !ok {
			return 404, map[string]any{"code": "not_found", "message": "memory not found"}, true
		}
		return 200, map[string]any{"memory": rec}, true
	case "PutNativeMemory":
		id := compatFirstStr(body, "id", "memoryId")
		key := compatFirstStr(body, "key")
		content := compatFirstStr(body, "content", "value", "text")
		md, _ := body["metadata"].(map[string]any)
		rec := s.putNativeMemory(id, key, content, md)
		return 200, map[string]any{"memory": rec}, true
	case "DeleteNativeMemory":
		s.deleteNativeMemory(compatFirstStr(body, "id", "memoryId", "key"))
		return 200, map[string]any{"ok": true}, true
	case "ClearNativeMemories":
		s.clearNativeMemories()
		return 200, map[string]any{"ok": true}, true

	// --- Client Storage ---
	case "GetClientStorageItems":
		var keys []string
		if arr, ok := body["keys"].([]any); ok {
			for _, k := range arr {
				if ks, ok := k.(string); ok {
					keys = append(keys, ks)
				}
			}
		}
		return 200, map[string]any{"items": s.getClientStorageItems(keys)}, true
	case "UpdateClientStorageItems":
		items, _ := body["items"].(map[string]any)
		var delKeys []string
		if arr, ok := body["deleteKeys"].([]any); ok {
			for _, k := range arr {
				if ks, ok := k.(string); ok {
					delKeys = append(delKeys, ks)
				}
			}
		}
		return 200, map[string]any{"items": s.updateClientStorageItems(items, delKeys)}, true

	// --- Code Intelligence / LSP ---
	case "GetDefinition":
		sym := compatFirstStr(body, "symbol", "query", "name")
		hits := s.index.FindDefinitions(sym, toInt(body["limit"]))
		return 200, map[string]any{"locations": hits, "hits": hits}, true
	case "GetReferences":
		sym := compatFirstStr(body, "symbol", "query", "name")
		hits := s.index.FindReferences(sym, toInt(body["limit"]))
		return 200, map[string]any{"locations": hits, "hits": hits}, true
	case "GetHover":
		info := s.index.GetHoverInfo(s.workspace, compatFirstStr(body, "path", "filePath", "uri"), toInt(body["line"]), compatFirstStr(body, "symbol", "name"))
		return 200, info, true
	case "StreamSearchCode", "SearchContext", "GetMatchingContextScopeItems":
		q := compatFirstStr(body, "query", "q", "prefix")
		hits := s.index.SearchIndex(q, toInt(body["limit"]))
		return 200, map[string]any{"hits": hits, "items": hits}, true
	case "ResolveContextUri":
		uri := compatFirstStr(body, "uri", "path")
		return 200, map[string]any{"uri": uri, "resolved": uri}, true
	case "GetCodeValidationStates":
		return 200, map[string]any{"states": []any{}}, true
	case "GetCodeFrequencyForRepo":
		return 200, map[string]any{"frequencies": []any{}}, true
	case "RecordUserGrep":
		return 200, map[string]any{}, true

	// --- Projects & Environments ---
	case "ReadProject":
		id := compatFirstStr(body, "projectId", "id")
		p, ok := s.readProject(id)
		if !ok {
			return 404, map[string]any{"code": "not_found", "message": "project not found"}, true
		}
		return 200, map[string]any{"project": p}, true
	case "UpdateProject":
		id := compatFirstStr(body, "projectId", "id")
		patch := body
		if nested, ok := body["project"].(map[string]any); ok {
			patch = nested
		}
		return 200, map[string]any{"project": s.updateProject(id, patch)}, true
	case "DeleteProject":
		s.deleteProject(compatFirstStr(body, "projectId", "id"))
		return 200, map[string]any{"ok": true}, true
	case "ValidateProject":
		return 200, map[string]any{"valid": true}, true
	case "SetProjectArchived":
		id := compatFirstStr(body, "projectId", "id")
		archived, _ := body["archived"].(bool)
		return 200, map[string]any{"project": s.updateProject(id, map[string]any{"archived": archived})}, true
	case "GetProjectTrustStatus":
		return 200, map[string]any{"trusted": true}, true
	case "GetDefaultProjectDir":
		return 200, map[string]any{"path": s.workspace}, true
	case "GetStandaloneDir":
		dir := s.standaloneDir
		if dir == "" {
			dir = s.workspace
		}
		return 200, map[string]any{"path": dir}, true
	case "GetWorkingDirectories":
		dirs := s.compatGetStringListSetting("workingDirectories")
		if len(dirs) == 0 && s.workspace != "" {
			dirs = []string{s.workspace}
		}
		return 200, map[string]any{"directories": dirs}, true
	case "SetWorkingDirectories":
		rawDirs, ok := body["directories"].([]any)
		if !ok {
			rawDirs, _ = body["workingDirectories"].([]any)
		}
		dirs := make([]string, 0, len(rawDirs))
		for _, item := range rawDirs {
			if ds := strings.TrimSpace(fmt.Sprint(item)); ds != "" && ds != "<nil>" {
				dirs = append(dirs, ds)
			}
		}
		s.compatSetStringListSetting("workingDirectories", dirs)
		return 200, map[string]any{"ok": true, "directories": dirs}, true
	case "CreateScratchProjectFolder":
		dir := filepath.Join(os.TempDir(), "lite_ls_scratch_"+randHex(4))
		if err := os.MkdirAll(dir, 0o755); err != nil {
			return 500, map[string]any{"code": "internal", "message": err.Error()}, true
		}
		return 200, map[string]any{"path": dir}, true
	case "ListEnvironments":
		return 200, map[string]any{"environments": s.listEnvironments(compatFirstStr(body, "projectId", "id"))}, true
	case "AddEnvironmentToProject":
		env, _ := body["environment"].(map[string]any)
		if env == nil {
			env = compatCloneMap(body)
		}
		return 200, map[string]any{"environment": s.addEnvironmentToProject(compatFirstStr(body, "projectId", "id"), env)}, true
	case "GenerateEnvironmentName":
		return 200, map[string]any{"name": "env-" + randHex(3)}, true
	case "SyncAgentEnvironment":
		return 200, map[string]any{"ok": true}, true

	// --- Custom Marketplaces & Plugin Auth ---
	case "ListCustomMarketplaces":
		return 200, map[string]any{"marketplaces": s.listCustomMarketplaces()}, true
	case "AddCustomMarketplace":
		rec := s.addCustomMarketplace(compatFirstStr(body, "id"), compatFirstStr(body, "name"), compatFirstStr(body, "url"))
		return 200, map[string]any{"marketplace": rec}, true
	case "RemoveCustomMarketplace":
		s.removeCustomMarketplace(compatFirstStr(body, "id", "url"))
		return 200, map[string]any{"ok": true}, true
	case "SyncCustomMarketplace":
		return 200, map[string]any{"ok": true, "marketplaces": s.listCustomMarketplaces()}, true
	case "GetAvailableCascadePlugins":
		return 200, map[string]any{"plugins": s.plugins.GetAllPlugins()}, true
	case "InstallCascadePlugin":
		res := s.plugins.InstallPlugin(ctx, body)
		return 200, map[string]any{
			"success":    res.Success,
			"ok":         res.Success,
			"message":    res.Message,
			"installDir": res.InstallDir,
			"plugin":     res.Plugin,
		}, true
	case "GetBuildWithGooglePlugins":
		return 200, map[string]any{"plugins": []any{}}, true
	case "DownloadBuildWithGooglePlugin":
		return 200, map[string]any{"ok": false, "message": "not available in offline lite_ls"}, true
	case "ResolveCommandPlugin":
		return 200, map[string]any{"found": false}, true
	case "RevokePluginPermissionGrant", "SignInPluginAuthProvider", "SignOutPluginAuthProvider",
		"StartPluginAuthSignIn", "SetDefaultPluginAuthAccount", "SetPluginAuthAccountLabel":
		return 200, map[string]any{"ok": true}, true
	case "SwitchLoginToAuthCode":
		openBr, _ := body["openBrowser"].(bool)
		return 200, s.auth.SwitchToAuthCode(openBr), true
	case "GetGrantedScopes":
		if s.auth != nil && s.auth.IsLoggedOut() {
			return 200, map[string]any{"scopes": []string{}}, true
		}
		return 200, map[string]any{"scopes": defaultOAuthScopes}, true
	case "GetLoginSession":
		return 200, s.auth.GetLoginSession(), true
	case "GetHubOAuthAccessToken":
		if s.auth != nil && s.auth.IsLoggedOut() {
			return 401, map[string]any{"code": "unauthenticated", "message": "not signed in"}, true
		}
		return 200, map[string]any{"hasToken": true}, true
	case "JetboxSubscribeToOAuthState":
		loggedOut := s.auth != nil && s.auth.IsLoggedOut()
		gen := "1"
		if s.auth != nil {
			gen = s.auth.SessionGeneration()
		}
		return 200, map[string]any{
			"authenticated":     !loggedOut,
			"hasAuthToken":      !loggedOut,
			"sessionGeneration": gen,
		}, true
	case "SetUserInfo":
		if us, ok := body["userSettings"].(map[string]any); ok {
			return 200, map[string]any{"userSettings": s.compatMergeMapSetting("userSettings", us)}, true
		}
		return 200, map[string]any{"userSettings": s.compatGetMapSetting("userSettings")}, true

	// --- Triggers (backed by AutomationManager) ---
	case "ListTriggers":
		return 200, map[string]any{"triggers": s.automations.ListAutomations()}, true
	case "CreateTrigger":
		raw, _ := json.Marshal(body)
		var a Automation
		_ = json.Unmarshal(raw, &a)
		rec, err := s.automations.CreateAutomation(a)
		if err != nil {
			return 400, map[string]any{"code": "invalid_argument", "message": err.Error()}, true
		}
		return 200, map[string]any{"trigger": rec}, true
	case "UpdateTrigger":
		id := compatFirstStr(body, "id", "triggerId", "sidecarId")
		rec, err := s.automations.UpdateAutomation(id, body)
		if err != nil {
			return 404, map[string]any{"code": "not_found", "message": err.Error()}, true
		}
		return 200, map[string]any{"trigger": rec}, true
	case "DeleteTrigger":
		id := compatFirstStr(body, "id", "triggerId", "sidecarId")
		return 200, map[string]any{"deleted": s.automations.DeleteAutomation(id)}, true
	case "RunTrigger":
		id := compatFirstStr(body, "id", "triggerId", "sidecarId")
		rec, err := s.automations.RunAutomationNow(ctx, id)
		if err != nil {
			return 404, map[string]any{"code": "not_found", "message": err.Error()}, true
		}
		return 200, map[string]any{"trigger": rec}, true
	case "ListTriggerOptions":
		return 200, map[string]any{"options": []any{}}, true
	case "SetAgentTriggerPaused":
		id := compatFirstStr(body, "id", "triggerId", "sidecarId")
		paused, _ := body["paused"].(bool)
		rec, err := s.automations.ToggleAutomation(id, !paused)
		if err != nil {
			return 404, map[string]any{"code": "not_found", "message": err.Error()}, true
		}
		return 200, map[string]any{"trigger": rec}, true

	// --- NUX, UI, Artifacts & Misc ---
	case "GetCascadeNuxes":
		return 200, map[string]any{"catalogLoaded": true, "nuxes": []any{}}, true
	case "DismissNuxEvent", "FocusUserPage", "SmartFocusConversation", "OpenUrl",
		"SendActionToChatPanel", "HandleScreenRecording", "RequestAgentStatePageUpdate",
		"SignalExecutableIdle", "ProvideCompletionFeedback", "SendInputCompletionFeedback",
		"ReconnectExtensionServer", "RefreshContextForIdeAction", "RegisterInteraction":
		return 200, map[string]any{"ok": true}, true
	case "GetArtifactSnapshots":
		return 200, map[string]any{"snapshots": []any{}}, true
	case "GetChapterTitles":
		return 200, map[string]any{"titles": []any{}}, true
	case "GetConversationSidecarLogs":
		return 200, map[string]any{"lines": []string{}}, true
	case "ManageConversationSidecar":
		return 200, map[string]any{"ok": true}, true
	case "GetCascadeTrajectoryExecutorMetadatas":
		return 200, map[string]any{"executorMetadatas": []any{}}, true
	case "GetUpdateStatus":
		return 200, map[string]any{"updateAvailable": false, "currentVersion": goVersionStr}, true
	case "ApplyUpdate":
		return 200, map[string]any{"ok": false, "message": "auto-update disabled in lite_ls"}, true
	case "GetChangelog":
		return 200, map[string]any{"changelog": ""}, true
	case "GetOperation":
		return 200, map[string]any{"done": true}, true
	case "GetUserTrajectoryDebug":
		s.mu.RLock()
		n := len(s.trajs)
		s.mu.RUnlock()
		return 200, map[string]any{"trajectories": n}, true
	case "ListAvailableResources":
		return 200, map[string]any{"resources": []any{}}, true
	case "ListPages":
		tabs, _ := s.browser.listTabsMap(ctx)
		if tabs == nil {
			tabs = []map[string]any{}
		}
		return 200, map[string]any{"pages": tabs}, true
	case "ListResourceProviders":
		return 200, map[string]any{"providers": []any{}}, true
	case "ResolveWorkspaceUrlPreview":
		return 200, map[string]any{"url": compatFirstStr(body, "url")}, true
	case "DeleteAllUserData":
		s.mu.Lock()
		s.trajs = map[string]*trajRec{}
		s.memories = map[string]NativeMemoryRecord{}
		s.agents = map[string]LocalAgentRecord{}
		s.tasks = map[string]LocalTaskRecord{}
		s.clientStorage = map[string]any{}
		s.mu.Unlock()
		s.persist()
		return 200, map[string]any{"ok": true}, true

	// --- Embedded web_ui local helpers & clone ---
	case "CloneGitHubRepo", "ImportProjectFromUrl":
		repoURL := compatFirstStr(body, "url", "repoUrl", "cloneUrl", "repositoryUrl")
		if repoURL == "" {
			if slug := compatFirstStr(body, "repo", "slug"); slug != "" {
				repoURL = "https://github.com/" + strings.TrimPrefix(slug, "/") + ".git"
			}
		}
		targetDir := compatFirstStr(body, "targetDir", "destination", "path")
		if targetDir == "" && repoURL != "" {
			base := strings.TrimSuffix(filepath.Base(strings.TrimRight(repoURL, "/")), ".git")
			if base != "" && base != "." && base != "/" {
				targetDir = filepath.Join(s.workspace, base)
			}
		}
		res, err := gitClone(ctx, repoURL, targetDir)
		if err != nil {
			return 400, map[string]any{"code": "invalid_argument", "message": err.Error(), "output": res["output"]}, true
		}
		return 200, res, true
	case "CreateDebugBundle":
		s.mu.RLock()
		trajN := len(s.trajs)
		s.mu.RUnlock()
		return 200, map[string]any{
			"ok":           true,
			"version":      goVersionStr,
			"uptimeSec":    time.Since(s.startedAt).Seconds(),
			"mode":         s.proxy.Mode(),
			"workspace":    s.workspace,
			"trajectories": trajN,
		}, true
	case "DetectExternalAgentMigrations", "ImportExternalAgentMigrations":
		return 200, map[string]any{"migrations": []any{}, "imported": 0, "ok": true}, true
	case "ListProfiles":
		return 200, map[string]any{"profiles": []any{}}, true
	case "GetFeedPost":
		return 200, map[string]any{"post": map[string]any{}}, true
	case "IncludeBundleMember":
		return 200, map[string]any{"ok": true}, true

	// --- Embedded web_ui offline cloud/enterprise/remote-agent compatibility responses (zero 501, zero outbound calls) ---
	case "ListLicenses":
		return 200, map[string]any{"licenses": []any{}}, true
	case "SearchGcpProjects":
		return 200, map[string]any{"projects": []any{}}, true
	case "GetUserDataDeletionStatus":
		return 200, map[string]any{"status": "NONE"}, true
	case "ListRemoteUserCredentials":
		return 200, map[string]any{"credentials": []any{}}, true
	case "FetchSandboxPort":
		return 200, map[string]any{"port": 0}, true
	case "GetLocalMachineBridgeStatus":
		return 200, map[string]any{"connected": false, "enabled": false}, true
	case "ListLocalMachines":
		return 200, map[string]any{"machines": []any{}}, true
	case "ListRemoteAgents":
		return 200, map[string]any{"agents": []any{}}, true
	case "ListRemoteAgentIdentities":
		return 200, map[string]any{"identities": []any{}}, true
	case "ListAgentRemoteSessions":
		return 200, map[string]any{"sessions": []any{}}, true
	case "ListAgentRemoteSessionMessages", "SearchAgentRemoteSessionMessages":
		return 200, map[string]any{"messages": []any{}}, true
	case "ListAgentParticipants":
		return 200, map[string]any{"participants": []any{}}, true
	case "GetChatskiNotificationCount":
		return 200, map[string]any{"count": 0}, true
	case "DetectBattleModeAutoTrigger":
		return 200, map[string]any{"triggered": false}, true
	case "GetGitHubPullRequests":
		return 200, map[string]any{"pullRequests": []any{}}, true
	case "GetJJWorktrees":
		return 200, map[string]any{"worktrees": []any{}}, true
	case "ListRiftWorkspaces":
		return 200, map[string]any{"workspaces": []any{}}, true
	case "SearchDriveFiles":
		return 200, map[string]any{"files": []any{}}, true
	case "SelectLicense", "SelfAssignLicense", "ClaimBankedQuotaReset",
		"GetRemoteUserCredentialsConfig", "SaveRemoteUserCredential", "DeleteRemoteUserCredential",
		"DisconnectRemotePlugin", "SetDefaultRemotePlugin", "UploadRemoteSkill", "DeleteRemoteSkill",
		"SetLocalMachineBridgeConnected", "MintRemoteControlPairingSecret", "UnpairRemoteControlDevice",
		"SubscribeRemoteControlSessions", "SubscribeToRemoteControlLocations",
		"CreateRemoteAgent", "CreateAgentRemoteSession", "GetAgentRemoteSession",
		"UpdateAgentRemoteSession", "UpdateAgentRemoteSessionViewerState",
		"AppendAgentRemoteSessionMessage", "CancelAgentRemoteSessionMessage",
		"SetAgentRemoteSessionMessageReaction", "GetAgentRemoteSessionAttachment",
		"UploadAgentRemoteSessionAttachment", "WatchAgentRemoteSession",
		"PreviewAgentRemoteTopicRoute", "StreamPreviewAgentRemoteTopicRoute",
		"CancelAgentTurn", "DeleteAgentMessage", "SendAgentMessage", "ReadAgentFile",
		"GenerateAgentAvatars", "SetupJetskiChat", "GetGoogleChatLinkInfo",
		"CreateTrajectoryShare", "LoadSharedTrajectory", "CreateMagicProject",
		"StartBattleMode", "EndBattleMode", "EliminateBattleModeArm", "GetBattleWorktreeDiff",
		"CreateCitcWorkspace", "GetChangelistStatus", "GetGerritChangeStatus",
		"OpenRiftWorkspace", "UploadToDrive",
		"FigAmend", "FigCommit", "FigSync", "FigUpload",
		"JjAbandon", "JjCommit", "JjSquash", "JjSync", "JjUpload",
		"CogCommit", "CogSquash", "CogSync", "CogUpload",
		"RepoAmend", "RepoCommit", "RepoSync", "RepoUpload":
		return 200, map[string]any{}, true

	// --- Telemetry / Optional Hub No-op Probes ---
	case "RecordAnalyticsEvent",
		"RecordError",
		"RecordObservabilityData",
		"RecordSidecarEvent",
		"WarmUpEnvironment",
		"DismissMarketplacePluginUpdates",
		"FetchAdminControls",
		"GetConversationAnnotations",
		"MarkConversationRead",
		"SetConversationRead",
		"Ping",
		"LogEvent",
		"ReportMetrics",
		"SyncUserSettings":
		return 200, map[string]any{}, true
	}

	return 0, nil, false
}

// --- Settings persistence helpers (backed by s.appState + s.persist()) ---

func compatCloneMap(src map[string]any) map[string]any {
	dst := make(map[string]any, len(src))
	for k, v := range src {
		dst[k] = v
	}
	return dst
}

func (s *serverState) compatGetMapSetting(key string) map[string]any {
	s.mu.RLock()
	defer s.mu.RUnlock()
	if cur, ok := s.appState[key].(map[string]any); ok {
		return compatCloneMap(cur)
	}
	return map[string]any{}
}

func (s *serverState) compatMergeMapSetting(key string, patch map[string]any) map[string]any {
	s.mu.Lock()
	cur, ok := s.appState[key].(map[string]any)
	if !ok || cur == nil {
		cur = map[string]any{}
	}
	for k, v := range patch {
		cur[k] = v
	}
	s.appState[key] = cur
	cp := compatCloneMap(cur)
	s.mu.Unlock()
	s.persist()
	return cp
}

func (s *serverState) compatGetStringListSetting(key string) []string {
	s.mu.RLock()
	defer s.mu.RUnlock()
	raw := s.appState[key]
	switch t := raw.(type) {
	case []string:
		return append([]string(nil), t...)
	case []any:
		out := make([]string, 0, len(t))
		for _, it := range t {
			if str := strings.TrimSpace(fmt.Sprint(it)); str != "" && str != "<nil>" {
				out = append(out, str)
			}
		}
		return out
	default:
		return []string{}
	}
}

func (s *serverState) compatSetStringListSetting(key string, items []string) {
	cp := append([]string(nil), items...)
	s.mu.Lock()
	s.appState[key] = cp
	s.mu.Unlock()
	s.persist()
}

func (s *serverState) compatSetTrajectoryIdle(cid string) bool {
	if cid == "" {
		return false
	}
	changed := false
	s.mu.Lock()
	if tr := s.trajs[cid]; tr != nil {
		if tr.Status != "CASCADE_RUN_STATUS_IDLE" {
			changed = true
		}
		tr.Status = "CASCADE_RUN_STATUS_IDLE"
		tr.UpdatedAt = time.Now()
	}
	s.mu.Unlock()
	if changed {
		s.persist()
	}
	return changed
}

func (s *serverState) broadcastSummaryDelete(cid string) {
	s.mu.RLock()
	subs := append([]chan map[string]any(nil), s.summarySubs...)
	s.mu.RUnlock()
	evt := map[string]any{"deletes": []string{cid}}
	for _, ch := range subs {
		select {
		case ch <- evt:
		default:
		}
	}
}

// --- Common parsing & URI helpers ---

func compatFirstStr(m map[string]any, keys ...string) string {
	for _, k := range keys {
		if v, ok := m[k]; ok && v != nil {
			if str, ok := v.(string); ok {
				if t := strings.TrimSpace(str); t != "" {
					return t
				}
			}
		}
	}
	return ""
}

func compatCascadeID(body map[string]any) string {
	return compatFirstStr(body, "cascadeId", "conversationId", "trajectoryId")
}

func compatStepIndex(body map[string]any) int {
	v, ok := body["stepIndex"]
	if !ok || v == nil {
		return -1
	}
	switch t := v.(type) {
	case float64:
		return int(t)
	case int:
		return t
	case string:
		if n, err := strconv.Atoi(strings.TrimSpace(t)); err == nil {
			return n
		}
	}
	return -1
}

func compatContainsStr(list []string, target string) bool {
	for _, item := range list {
		if item == target {
			return true
		}
	}
	return false
}

func compatURIToPath(raw string) string {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return ""
	}
	if strings.HasPrefix(raw, "file://") {
		if u, err := url.Parse(raw); err == nil && u.Path != "" {
			return filepath.Clean(u.Path)
		}
		return filepath.Clean(strings.TrimPrefix(raw, "file://"))
	}
	return filepath.Clean(raw)
}

func compatPathToURI(p string) string {
	abs, err := filepath.Abs(p)
	if err != nil {
		abs = p
	}
	u := url.URL{Scheme: "file", Path: filepath.ToSlash(abs)}
	return u.String()
}

func (s *serverState) compatNormalizeWorkspaceURI(raw string) string {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return ""
	}
	return compatPathToURI(resolveSafePath(s.workspace, raw))
}

// --- Git repo inspection ---

func compatReadGitRepoInfo(ctx context.Context, repoURI string) map[string]any {
	repoPath := compatURIToPath(repoURI)
	if repoPath == "" {
		return nil
	}
	if _, err := os.Stat(filepath.Join(repoPath, ".git")); err != nil {
		return nil
	}
	curOut, _ := gitRun(ctx, repoPath, "rev-parse", "--abbrev-ref", "HEAD")
	currentBranch := strings.TrimSpace(curOut)
	headOut, _ := gitRun(ctx, repoPath, "rev-parse", "HEAD")
	headCommit := strings.TrimSpace(headOut)
	brOut, _ := gitRun(ctx, repoPath, "branch", "--format=%(refname:short)")

	branches := make([]map[string]any, 0)
	hasCurrent := false
	for _, line := range strings.Split(brOut, "\n") {
		name := strings.TrimSpace(line)
		if name == "" {
			continue
		}
		isCur := name == currentBranch
		if isCur {
			hasCurrent = true
		}
		branches = append(branches, map[string]any{"name": name, "isCurrentBranch": isCur})
	}
	if currentBranch != "" && !hasCurrent {
		branches = append([]map[string]any{{"name": currentBranch, "isCurrentBranch": true}}, branches...)
	}
	info := map[string]any{
		"name":          filepath.Base(repoPath),
		"repoUri":       repoURI,
		"branches":      branches,
		"scmType":       4,
		"abfsWorkspace": false,
	}
	if headCommit != "" {
		info["headCommit"] = headCommit
	}
	return info
}

// --- Workspace customization scanners ---

func compatScanSkills(workspace string) []map[string]any {
	dirs := []string{
		filepath.Join(workspace, ".agents", "skills"),
		filepath.Join(workspace, ".agent", "skills"),
	}
	if home := os.Getenv("HOME"); home != "" {
		dirs = append(dirs,
			filepath.Join(home, ".gemini", "antigravity", "skills"),
			filepath.Join(home, ".gemini", "antigravity", "builtin", "skills"),
		)
	}
	seen := map[string]struct{}{}
	out := make([]map[string]any, 0)
	for _, dir := range dirs {
		entries, err := os.ReadDir(dir)
		if err != nil {
			continue
		}
		for _, e := range entries {
			if !e.IsDir() {
				continue
			}
			name := e.Name()
			if _, dup := seen[name]; dup {
				continue
			}
			skillPath := filepath.Join(dir, name, "SKILL.md")
			if st, err := os.Stat(skillPath); err != nil || st.IsDir() {
				continue
			}
			seen[name] = struct{}{}
			out = append(out, map[string]any{
				"name": name,
				"path": skillPath,
				"uri":  compatPathToURI(skillPath),
			})
		}
	}
	return out
}

func compatScanWorkspaceFiles(dirs ...string) []map[string]any {
	seen := map[string]struct{}{}
	out := make([]map[string]any, 0)
	for _, dir := range dirs {
		entries, err := os.ReadDir(dir)
		if err != nil {
			continue
		}
		for _, e := range entries {
			if e.IsDir() || !strings.HasSuffix(strings.ToLower(e.Name()), ".md") {
				continue
			}
			name := strings.TrimSuffix(e.Name(), filepath.Ext(e.Name()))
			if _, dup := seen[name]; dup {
				continue
			}
			seen[name] = struct{}{}
			full := filepath.Join(dir, e.Name())
			out = append(out, map[string]any{
				"name": name,
				"path": full,
				"uri":  compatPathToURI(full),
			})
		}
	}
	return out
}

func compatBuildSlashCommands(workflows []map[string]any) []map[string]any {
	builtins := []struct{ name, desc string }{
		{"goal", "Run until the specified goal is completely finished."},
		{"compact", "Compact the conversation now (summarize history to free up the context window)."},
		{"schedule", "Run an instruction on a recurring schedule or as a one-time timer."},
		{"plan", "Plan carefully before executing a task."},
		{"grill-me", "Interview me to align on a plan."},
		{"teamwork", "Invoke a team of agents to autonomously tackle large projects."},
		{"learn", "Reflect on recent successes or corrections to capture reusable skills or rules."},
		{"boost", "Deep reasoning, architecture review, and rigorous verification."},
		{"browser", "Navigate and interact with live web pages using built-in browser tools."},
		{"help", "Show lite_ls local agent capabilities."},
		{"status", "Show active workspace and proxy status."},
	}
	out := make([]map[string]any, 0, len(builtins)+len(workflows))
	for _, b := range builtins {
		out = append(out, map[string]any{
			"info":        map[string]any{"name": b.name, "type": 1},
			"description": b.desc,
		})
	}
	for _, wf := range workflows {
		name := compatFirstStr(wf, "name")
		if name == "" {
			continue
		}
		out = append(out, map[string]any{
			"info":        map[string]any{"name": name, "type": 2},
			"description": "Workflow: " + name,
		})
	}
	return out
}

// --- Code index helper ---

func compatCodeIndexStatusMap(st CodeIndexStatus) map[string]any {
	return map[string]any{
		"engine":        st.Engine,
		"ftsAvailable":  st.FTSAvailable,
		"indexed":       st.IndexedFiles > 0,
		"root":          st.Root,
		"indexedFiles":  st.IndexedFiles,
		"uniqueTokens":  st.UniqueTokens,
		"lastIndexedAt": st.LastIndexedAt,
		"added":         st.Added,
		"updated":       st.Updated,
		"removed":       st.Removed,
		"persistedPath": st.PersistedPath,
	}
}

// --- MCP extended helpers ---

func (s *serverState) compatMcpRPC(ctx context.Context, serverName, method string, params map[string]any) (map[string]any, error) {
	s.mcp.mu.RLock()
	rt := s.mcp.servers[serverName]
	s.mcp.mu.RUnlock()
	if rt == nil {
		return nil, fmt.Errorf("unknown mcp server: %s", serverName)
	}
	res, err := rt.rpc(ctx, method, params)
	if err != nil {
		return nil, err
	}
	if rObj, ok := res["result"].(map[string]any); ok {
		return rObj, nil
	}
	return res, nil
}

func (s *serverState) compatListMcpItems(ctx context.Context, method, field string) []map[string]any {
	s.mcp.mu.RLock()
	servers := make([]*mcpServerRuntime, 0, len(s.mcp.servers))
	for _, rt := range s.mcp.servers {
		if rt.status == "CONNECTED" {
			servers = append(servers, rt)
		}
	}
	s.mcp.mu.RUnlock()

	out := make([]map[string]any, 0)
	for _, rt := range servers {
		res, err := rt.rpc(ctx, method, map[string]any{})
		if err != nil {
			continue
		}
		rObj, _ := res["result"].(map[string]any)
		if rObj == nil {
			continue
		}
		items, _ := rObj[field].([]any)
		for _, it := range items {
			m, ok := it.(map[string]any)
			if !ok {
				continue
			}
			cp := compatCloneMap(m)
			cp["server"] = rt.cfg.Name
			out = append(out, cp)
		}
	}
	return out
}

// --- Audio transcription bridge ---

func (s *serverState) compatTranscribeAudio(ctx context.Context, body map[string]any) map[string]any {
	audioB64 := compatFirstStr(body, "audio", "audioBase64")
	if audioB64 == "" {
		return map[string]any{"ok": false, "text": "", "error": "No audio data provided"}
	}
	mimeType := compatFirstStr(body, "mimeType")
	if mimeType == "" {
		mimeType = "audio/webm"
	}
	rawAudio, err := base64.StdEncoding.DecodeString(audioB64)
	if err != nil {
		return map[string]any{"ok": false, "text": "", "error": "Invalid base64 audio: " + err.Error()}
	}
	ext := "mp3"
	switch {
	case strings.Contains(mimeType, "webm"):
		ext = "webm"
	case strings.Contains(mimeType, "wav"):
		ext = "wav"
	case strings.Contains(mimeType, "ogg"):
		ext = "ogg"
	}
	model := compatFirstStr(body, "model")
	if model == "" {
		model = "whisper-1"
	}

	var buf bytes.Buffer
	mw := multipart.NewWriter(&buf)
	hdr := make(textproto.MIMEHeader)
	hdr.Set("Content-Disposition", fmt.Sprintf(`form-data; name="file"; filename="audio.%s"`, ext))
	hdr.Set("Content-Type", mimeType)
	fw, err := mw.CreatePart(hdr)
	if err != nil {
		return map[string]any{"ok": false, "text": "", "error": err.Error()}
	}
	if _, err := fw.Write(rawAudio); err != nil {
		return map[string]any{"ok": false, "text": "", "error": err.Error()}
	}
	_ = mw.WriteField("model", model)
	_ = mw.Close()

	cctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(cctx, http.MethodPost, s.proxy.BaseURL+"/v1/audio/transcriptions", &buf)
	if err != nil {
		return map[string]any{"ok": false, "text": "", "error": err.Error()}
	}
	req.Header.Set("Content-Type", mw.FormDataContentType())
	if s.proxy.APIKey != "" {
		req.Header.Set("Authorization", "Bearer "+s.proxy.APIKey)
	}
	resp, err := (&http.Client{Timeout: 30 * time.Second}).Do(req)
	if err != nil {
		return map[string]any{"ok": false, "text": "", "error": err.Error()}
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return map[string]any{
			"ok":    false,
			"text":  "",
			"error": fmt.Sprintf("agy-proxy transcription HTTP %d", resp.StatusCode),
		}
	}
	respBody, _ := io.ReadAll(io.LimitReader(resp.Body, 2*1024*1024))
	var payload map[string]any
	if err := json.Unmarshal(respBody, &payload); err != nil {
		return map[string]any{"ok": false, "text": "", "error": "Invalid transcription JSON response"}
	}
	return map[string]any{
		"ok":   true,
		"text": compatFirstStr(payload, "text"),
		"raw":  payload,
	}
}

package main

import (
	"context"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

type parsedUserMessage struct {
	DisplayText   string
	PromptText    string
	SlashCommand  string
	SlashArgs     map[string]string
	RemainingText string
}

var builtinSlashDirectives = map[string]string{
	"plan":     "Plan mode: first analyze the task, outline a clear step-by-step plan with exact files and verification steps, and avoid making destructive changes until the plan is solid.",
	"goal":     "Autonomous goal mode: be extra thorough and keep iterating (inspect, edit, run tests/checks, fix failures) until the entire requested goal is verified complete.",
	"grill-me": "Interview mode: ask concise, focused clarifying questions to resolve design decisions and edge cases before implementing.",
	"teamwork": "Teamwork mode: decompose the task into independent workstreams and use subagents / swarm tools where helpful to execute in parallel.",
	"schedule": "Schedule mode: help set up a timer or recurring automation using the schedule / automation tools.",
	"learn":    "Learning mode: reflect on recent corrections or discoveries and propose reusable rules or SKILL.md updates.",
	"boost":    "Deep reasoning mode: think carefully through architecture, trade-offs, edge cases, and perform rigorous verification.",
	"browser":  "Browser mode: use the built-in browser tools (browser_navigate, browser_snapshot, browser_click, browser_type, browser_screenshot) to inspect and interact with live web pages.",
}

func uriToLocalPath(rawURI, workspace string) string {
	rawURI = strings.TrimSpace(rawURI)
	if rawURI == "" {
		return ""
	}
	if strings.HasPrefix(rawURI, "file://") {
		if u, err := url.Parse(rawURI); err == nil && u.Path != "" {
			if p, err := url.PathUnescape(u.Path); err == nil {
				rawURI = p
			} else {
				rawURI = u.Path
			}
		} else {
			rawURI = strings.TrimPrefix(rawURI, "file://")
		}
	}
	if filepath.IsAbs(rawURI) {
		return filepath.Clean(rawURI)
	}
	if workspace != "" {
		return resolveSafePath(workspace, rawURI)
	}
	return filepath.Clean(rawURI)
}

func parseSendMessageItems(body map[string]any, workspace string, knownCommands map[string]bool) parsedUserMessage {
	var out parsedUserMessage
	var displayParts []string
	var promptParts []string
	var remainingParts []string

	if items, ok := body["items"].([]any); ok {
		for _, rawItem := range items {
			m, ok := rawItem.(map[string]any)
			if !ok {
				continue
			}
			if t, ok := m["text"].(string); ok && t != "" {
				displayParts = append(displayParts, t)
				promptParts = append(promptParts, t)
				remainingParts = append(remainingParts, t)
				continue
			}
			scope, _ := m["item"].(map[string]any)
			if scope == nil {
				scope = m
			}
			if sc, ok := scope["slashCommand"].(map[string]any); ok {
				info, _ := sc["info"].(map[string]any)
				name := strings.ToLower(strings.TrimPrefix(strings.TrimSpace(compatFirstStr(info, "name")), "/"))
				if name != "" {
					if out.SlashCommand == "" {
						out.SlashCommand = name
					}
					if argMap, ok := sc["argumentValues"].(map[string]any); ok && len(argMap) > 0 {
						if out.SlashArgs == nil {
							out.SlashArgs = map[string]string{}
						}
						for k, v := range argMap {
							out.SlashArgs[k] = fmt.Sprint(v)
						}
					}
					displayParts = append(displayParts, "/"+name)
				}
				continue
			}
			if fobj, ok := scope["file"].(map[string]any); ok {
				rawURI := compatFirstStr(fobj, "absoluteUri", "uri", "path")
				localPath := uriToLocalPath(rawURI, workspace)
				if localPath != "" {
					base := filepath.Base(localPath)
					displayParts = append(displayParts, "@"+base)
					if data, err := os.ReadFile(localPath); err == nil {
						const maxBytes = 16 * 1024
						text := string(data)
						if len(text) > maxBytes {
							text = text[:maxBytes] + "\n... (truncated)"
						}
						promptParts = append(promptParts, fmt.Sprintf("<attached_file path=%q>\n%s\n</attached_file>", localPath, text))
					} else {
						promptParts = append(promptParts, fmt.Sprintf("@file %s", localPath))
					}
				}
				continue
			}
			if dobj, ok := scope["directory"].(map[string]any); ok {
				rawURI := compatFirstStr(dobj, "directoryUri", "uri", "path")
				localPath := uriToLocalPath(rawURI, workspace)
				if localPath != "" {
					base := filepath.Base(localPath)
					displayParts = append(displayParts, "@"+base+"/")
					if entries, err := os.ReadDir(localPath); err == nil {
						limit := len(entries)
						if limit > 60 {
							limit = 60
						}
						names := make([]string, 0, limit)
						for _, e := range entries[:limit] {
							n := e.Name()
							if e.IsDir() {
								n += "/"
							}
							names = append(names, n)
						}
						promptParts = append(promptParts, fmt.Sprintf("<attached_dir path=%q>\n%s\n</attached_dir>", localPath, strings.Join(names, "\n")))
					} else {
						promptParts = append(promptParts, fmt.Sprintf("@dir %s", localPath))
					}
				}
				continue
			}
			if cciWrap, ok := scope["cciWithSubrange"].(map[string]any); ok {
				cci, _ := cciWrap["cci"].(map[string]any)
				name := compatFirstStr(cci, "nodeName")
				uri := compatFirstStr(cci, "fileUri", "absoluteUri")
				if name != "" {
					displayParts = append(displayParts, "@"+name)
					promptParts = append(promptParts, fmt.Sprintf("@symbol %s (%s)", name, uri))
				}
				continue
			}
			if cci, ok := scope["codeContextItem"].(map[string]any); ok {
				name := compatFirstStr(cci, "nodeName")
				uri := compatFirstStr(cci, "fileUri", "absoluteUri")
				if name != "" {
					displayParts = append(displayParts, "@"+name)
					promptParts = append(promptParts, fmt.Sprintf("@symbol %s (%s)", name, uri))
				}
				continue
			}
			if tb, ok := scope["textBlock"].(map[string]any); ok {
				label := compatFirstStr(tb, "displayLabel")
				if label == "" {
					label = "Quote"
				}
				content := compatFirstStr(tb, "content")
				if content != "" {
					displayParts = append(displayParts, fmt.Sprintf("[%s]", label))
					promptParts = append(promptParts, fmt.Sprintf("<%s>\n%s\n</%s>", label, content, label))
				}
				continue
			}
			if lk, ok := scope["link"].(map[string]any); ok {
				u := compatFirstStr(lk, "url")
				lbl := compatFirstStr(lk, "displayLabel")
				if lbl == "" {
					lbl = u
				}
				if u != "" {
					displayParts = append(displayParts, lbl)
					promptParts = append(promptParts, fmt.Sprintf("Link: %s (%s)", lbl, u))
				}
				continue
			}
			if mr, ok := scope["mcpResource"].(map[string]any); ok {
				if u := compatFirstStr(mr, "uri"); u != "" {
					displayParts = append(displayParts, "@"+u)
					promptParts = append(promptParts, "MCP Resource: "+u)
				}
				continue
			}
			if dc, ok := scope["dynamicContext"].(map[string]any); ok {
				lbl := compatFirstStr(dc, "itemLabel", "uri")
				if lbl != "" {
					displayParts = append(displayParts, "@"+lbl)
					promptParts = append(promptParts, "Context: "+lbl)
				}
				continue
			}
			if term, ok := scope["terminal"].(map[string]any); ok {
				content := compatFirstStr(term, "content", "output")
				if content != "" {
					displayParts = append(displayParts, "@terminal")
					promptParts = append(promptParts, "<terminal>\n"+content+"\n</terminal>")
				}
				continue
			}
			if cl, ok := scope["consoleLog"].(map[string]any); ok {
				content := compatFirstStr(cl, "content", "output")
				if content != "" {
					displayParts = append(displayParts, "@console-logs")
					promptParts = append(promptParts, "<console_logs>\n"+content+"\n</console_logs>")
				}
				continue
			}
		}
	}

	if len(displayParts) == 0 && out.SlashCommand == "" {
		if rawText, ok := body["text"].(string); ok {
			t := strings.TrimSpace(rawText)
			if t != "" {
				displayParts = append(displayParts, t)
				promptParts = append(promptParts, t)
				remainingParts = append(remainingParts, t)
			}
		}
	}

	out.DisplayText = strings.TrimSpace(strings.Join(displayParts, " "))
	out.PromptText = strings.TrimSpace(strings.Join(promptParts, "\n\n"))
	out.RemainingText = strings.TrimSpace(strings.Join(remainingParts, " "))

	// Parse leading "/cmd ..." from plain text ONLY when cmd is a known slash command
	// (avoids misinterpreting Unix paths like /home/user/file.go).
	if out.SlashCommand == "" && strings.HasPrefix(out.DisplayText, "/") {
		fields := strings.Fields(out.DisplayText)
		if len(fields) > 0 {
			cand := strings.ToLower(strings.TrimPrefix(fields[0], "/"))
			if cand != "" && !strings.Contains(cand, "/") && knownCommands[cand] {
				out.SlashCommand = cand
				rest := strings.TrimSpace(strings.TrimPrefix(out.DisplayText, fields[0]))
				out.RemainingText = rest
				if out.PromptText == out.DisplayText {
					out.PromptText = rest
				}
			}
		}
	}
	return out
}

func (s *serverState) knownSlashCommands() map[string]bool {
	known := map[string]bool{
		"compact":  true,
		"status":   true,
		"help":     true,
		"plan":     true,
		"goal":     true,
		"grill-me": true,
		"teamwork": true,
		"schedule": true,
		"learn":    true,
		"boost":    true,
		"browser":  true,
	}
	workflows := compatScanWorkspaceFiles(
		filepath.Join(s.workspace, ".agents", "workflows"),
		filepath.Join(s.workspace, ".agent", "workflows"),
	)
	for _, wf := range workflows {
		if n := strings.ToLower(strings.TrimSpace(compatFirstStr(wf, "name"))); n != "" {
			known[n] = true
		}
	}
	if s.plugins != nil {
		for _, sk := range s.plugins.AllSkills() {
			if n := strings.ToLower(strings.TrimSpace(sk.Name)); n != "" {
				known[n] = true
			}
		}
	}
	return known
}

func (s *serverState) finishInstantSlashCommand(cid, userText, reply, model string, extraMeta map[string]any) (int, map[string]any) {
	now := time.Now()
	s.mu.Lock()
	tr := s.trajs[cid]
	if tr == nil {
		tr = &trajRec{CascadeID: cid, Title: userText, Model: model, Status: "CASCADE_RUN_STATUS_IDLE", CreatedAt: now}
		s.trajs[cid] = tr
	}
	tr.Steps = append(tr.Steps, stepRec{
		Index:     len(tr.Steps),
		Role:      "user",
		StepType:  "CORTEX_STEP_TYPE_USER_INPUT",
		Content:   userText,
		CreatedAt: now,
	})
	meta := map[string]any{
		"completedAt": now.UTC().Format(time.RFC3339),
		"model":       model,
	}
	for k, v := range extraMeta {
		meta[k] = v
	}
	tr.Steps = append(tr.Steps, stepRec{
		Index:     len(tr.Steps),
		Role:      "assistant",
		StepType:  "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
		Content:   reply,
		Metadata:  meta,
		CreatedAt: now,
	})
	tr.Status = "CASCADE_RUN_STATUS_IDLE"
	tr.UpdatedAt = now
	s.mu.Unlock()
	s.persist()
	s.broadcastStep(cid, s.buildStateUpdate(cid, "CASCADE_RUN_STATUS_IDLE", true, "", ""))
	s.broadcastSummary(cid)
	return 200, map[string]any{"cascadeId": cid, "reply": reply, "status": "CASCADE_RUN_STATUS_IDLE"}
}

func compactStepsLocally(steps []stepRec) string {
	var b strings.Builder
	b.WriteString("Previous conversation condensed locally (summary fallback):\n")
	for _, st := range steps {
		if st.StepType == "CORTEX_STEP_TYPE_ERROR_MESSAGE" {
			continue
		}
		txt := strings.TrimSpace(strings.ReplaceAll(st.Content, "\n", " "))
		if txt == "" {
			continue
		}
		if len(txt) > 180 {
			txt = txt[:180] + "..."
		}
		b.WriteString(fmt.Sprintf("- **%s**: %s\n", st.Role, txt))
	}
	return strings.TrimSpace(b.String())
}

func (s *serverState) handleInstantSlashCommand(ctx context.Context, cid string, parsed parsedUserMessage, resolvedModel string) (bool, int, map[string]any) {
	if parsed.SlashCommand == "" {
		return false, 0, nil
	}
	display := parsed.DisplayText
	if display == "" {
		display = "/" + parsed.SlashCommand
	}
	switch parsed.SlashCommand {
	case "status":
		s.mu.RLock()
		tr := s.trajs[cid]
		stepsCount := 0
		ctxChars := 0
		if tr != nil {
			stepsCount = len(tr.Steps)
			for _, st := range tr.Steps {
				ctxChars += len(st.Content)
			}
		}
		s.mu.RUnlock()
		mcpCount := 0
		if s.mcp != nil {
			s.mcp.mu.RLock()
			mcpCount = len(s.mcp.servers)
			s.mcp.mu.RUnlock()
		}
		autoCount := 0
		if s.automations != nil {
			autoCount = len(s.automations.ListAutomations())
		}
		skillCount := 0
		if s.plugins != nil {
			skillCount = len(s.plugins.AllSkills())
		}
		proxyMode := "unknown"
		proxyURL := ""
		if s.proxy != nil {
			proxyMode = s.proxy.Mode()
			proxyURL = s.proxy.BaseURL
		}
		reply := fmt.Sprintf(
			"### lite_ls_go Status\n- **Mode**: `%s` (%s)\n- **Model**: `%s`\n- **Workspace**: `%s`\n- **Conversation**: `%d` steps (~%d chars)\n- **MCP Servers**: `%d`\n- **Automations**: `%d`\n- **Local Skills**: `%d`",
			proxyMode, proxyURL, resolvedModel, s.workspace, stepsCount, ctxChars, mcpCount, autoCount, skillCount,
		)
		code, resp := s.finishInstantSlashCommand(cid, display, reply, resolvedModel, nil)
		return true, code, resp

	case "help":
		var b strings.Builder
		b.WriteString("### Available Slash Commands\n")
		cmds := []string{"compact", "status", "help", "plan", "goal", "grill-me", "teamwork", "schedule", "learn", "boost", "browser"}
		descs := map[string]string{
			"compact":  "Summarize conversation history and free context window.",
			"status":   "Show active mode, model, workspace, MCP, and context stats.",
			"help":     "Show this help message.",
			"plan":     "Plan carefully before editing.",
			"goal":     "Run autonomously until the full goal is verified.",
			"grill-me": "Ask focused clarifying questions first.",
			"teamwork": "Parallelize work using subagents/swarm.",
			"schedule": "Create a timer or recurring automation.",
			"learn":    "Capture reusable rules/skills from corrections.",
			"boost":    "Deep reasoning and rigorous verification.",
			"browser":  "Use built-in browser tools on live web pages.",
		}
		for _, c := range cmds {
			b.WriteString(fmt.Sprintf("- `/%s` — %s\n", c, descs[c]))
		}
		if s.plugins != nil {
			skills := s.plugins.AllSkills()
			if len(skills) > 0 {
				sort.Slice(skills, func(i, j int) bool { return skills[i].Name < skills[j].Name })
				b.WriteString("\n### Local Skills\n")
				limit := len(skills)
				if limit > 20 {
					limit = 20
				}
				for _, sk := range skills[:limit] {
					b.WriteString(fmt.Sprintf("- `/%s`\n", sk.Name))
				}
			}
		}
		code, resp := s.finishInstantSlashCommand(cid, display, strings.TrimSpace(b.String()), resolvedModel, nil)
		return true, code, resp

	case "compact":
		s.mu.RLock()
		tr := s.trajs[cid]
		var stepsCopy []stepRec
		if tr != nil {
			stepsCopy = append([]stepRec(nil), tr.Steps...)
		}
		s.mu.RUnlock()

		nonErr := make([]stepRec, 0, len(stepsCopy))
		for _, st := range stepsCopy {
			if st.StepType != "CORTEX_STEP_TYPE_ERROR_MESSAGE" {
				nonErr = append(nonErr, st)
			}
		}
		if len(nonErr) < 2 {
			code, resp := s.finishInstantSlashCommand(cid, display, "Conversation is already compact (nothing to summarize yet).", resolvedModel, map[string]any{"compacted": false})
			return true, code, resp
		}

		var transcript strings.Builder
		for _, st := range nonErr {
			if transcript.Len() > 80000 {
				break
			}
			role := strings.ToUpper(st.Role)
			if role == "" {
				role = "STEP"
			}
			transcript.WriteString(fmt.Sprintf("[%s] %s\n\n", role, st.Content))
		}
		focus := ""
		if parsed.RemainingText != "" {
			focus = "\nExtra user focus: " + parsed.RemainingText
		}
		sumPrompt := "Summarize this conversation concisely to free up the context window. Preserve: user goals, key decisions, modified files & exact paths/symbols, open errors, and exact next steps. Reply in the user's language." + focus + "\n\n" + transcript.String()

		s.mu.Lock()
		if t := s.trajs[cid]; t != nil {
			t.Status = "CASCADE_RUN_STATUS_RUNNING"
		}
		s.mu.Unlock()
		s.broadcastStep(cid, s.buildStateUpdate(cid, "CASCADE_RUN_STATUS_RUNNING", false, "", "Compacting conversation history..."))

		summary, _, _, err := s.proxy.StreamChatWithToolsRetry(
			ctx,
			resolvedModel,
			[]map[string]any{
				{"role": "system", "content": "You produce dense, factual conversation handoff summaries."},
				{"role": "user", "content": sumPrompt},
			},
			nil,
			nil,
			nil,
		)
		summary = strings.TrimSpace(summary)
		if err != nil || summary == "" {
			summary = compactStepsLocally(nonErr)
		}
		finalContent := "## Compacted Conversation Summary\n\n" + summary
		now := time.Now()
		s.mu.Lock()
		if t := s.trajs[cid]; t != nil {
			t.Steps = []stepRec{
				{
					Index:     0,
					Role:      "user",
					StepType:  "CORTEX_STEP_TYPE_USER_INPUT",
					Content:   display,
					CreatedAt: now,
				},
				{
					Index:    1,
					Role:     "assistant",
					StepType: "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
					Content:  finalContent,
					Metadata: map[string]any{
						"completedAt":        now.UTC().Format(time.RFC3339),
						"model":              resolvedModel,
						"compacted":          true,
						"compactedFromSteps": len(stepsCopy),
					},
					CreatedAt: now,
				},
			}
			t.Status = "CASCADE_RUN_STATUS_IDLE"
			t.UpdatedAt = now
		}
		s.mu.Unlock()
		s.persist()
		s.broadcastStep(cid, s.buildStateUpdate(cid, "CASCADE_RUN_STATUS_IDLE", true, "", ""))
		s.broadcastSummary(cid)
		return true, 200, map[string]any{
			"cascadeId":          cid,
			"reply":              finalContent,
			"compacted":          true,
			"compactedFromSteps": len(stepsCopy),
			"status":             "CASCADE_RUN_STATUS_IDLE",
		}
	}
	return false, 0, nil
}

func (s *serverState) expandSlashCommandPrompt(parsed parsedUserMessage) string {
	body := strings.TrimSpace(parsed.PromptText)
	if body == "" {
		body = strings.TrimSpace(parsed.RemainingText)
	}
	if parsed.SlashCommand == "" {
		return body
	}
	if dir, ok := builtinSlashDirectives[parsed.SlashCommand]; ok {
		if body == "" {
			return "[" + parsed.SlashCommand + "]\n" + dir
		}
		return "[" + parsed.SlashCommand + "]\n" + dir + "\n\n" + body
	}
	// Check matching local workflow file
	workflows := compatScanWorkspaceFiles(
		filepath.Join(s.workspace, ".agents", "workflows"),
		filepath.Join(s.workspace, ".agent", "workflows"),
	)
	for _, wf := range workflows {
		if strings.EqualFold(compatFirstStr(wf, "name"), parsed.SlashCommand) {
			if p := compatFirstStr(wf, "path"); p != "" {
				if data, err := os.ReadFile(p); err == nil {
					txt := strings.TrimSpace(string(data))
					if len(txt) > 8192 {
						txt = txt[:8192]
					}
					return fmt.Sprintf("<workflow name=%q>\n%s\n</workflow>\n\n%s", parsed.SlashCommand, txt, body)
				}
			}
		}
	}
	// Check matching local skill
	if s.plugins != nil {
		for _, sk := range s.plugins.AllSkills() {
			if strings.EqualFold(sk.Name, parsed.SlashCommand) {
				if data, err := os.ReadFile(sk.Path); err == nil {
					txt := strings.TrimSpace(string(data))
					if len(txt) > 8192 {
						txt = txt[:8192]
					}
					return fmt.Sprintf("<skill name=%q>\n%s\n</skill>\n\n%s", sk.Name, txt, body)
				}
			}
		}
	}
	return body
}

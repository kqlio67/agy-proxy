package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

func builtinToolSchemas() []map[string]any {
	return []map[string]any{
		{
			"type": "function",
			"function": map[string]any{
				"name":        "read_file",
				"description": "Read a text file from the local workspace.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"path": map[string]any{"type": "string", "description": "File path"},
					},
					"required": []string{"path"},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "write_file",
				"description": "Create or overwrite a file in the workspace.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"path":    map[string]any{"type": "string"},
						"content": map[string]any{"type": "string"},
					},
					"required": []string{"path", "content"},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "edit_file",
				"description": "Replace an exact string in a file.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"path":        map[string]any{"type": "string"},
						"target":      map[string]any{"type": "string"},
						"replacement": map[string]any{"type": "string"},
					},
					"required": []string{"path", "target", "replacement"},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "list_dir",
				"description": "List files and directories at a path.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"path": map[string]any{"type": "string"},
					},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "search_files",
				"description": "Search text across workspace files.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"query": map[string]any{"type": "string"},
					},
					"required": []string{"query"},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "run_command",
				"description": "Run a shell command inside the workspace.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"command": map[string]any{"type": "string"},
					},
					"required": []string{"command"},
				},
			},
		},
	}
}

func executeToolWithBrowser(ctx context.Context, workspace string, mcp *mcpManager, browser *browserManager, name string, argsJSON string) string {
	if browser != nil {
		if res, ok := browser.execTool(ctx, name, argsJSON); ok {
			return res
		}
	}
	return executeTool(ctx, workspace, mcp, name, argsJSON)
}

func executeTool(ctx context.Context, workspace string, mcp *mcpManager, name string, argsJSON string) string {
	args := map[string]any{}
	_ = json.Unmarshal([]byte(argsJSON), &args)

	if strings.HasPrefix(name, "mcp__") && mcp != nil {
		parts := strings.SplitN(strings.TrimPrefix(name, "mcp__"), "__", 2)
		if len(parts) == 2 {
			res, err := mcp.callTool(ctx, parts[0], parts[1], args)
			if err != nil {
				return "MCP error: " + err.Error()
			}
			b, _ := json.Marshal(res)
			return string(b)
		}
	}

	switch name {
	case "read_file":
		p := resolveSafePath(workspace, fmt.Sprint(args["path"]))
		b, err := os.ReadFile(p)
		if err != nil {
			return "Error: " + err.Error()
		}
		if len(b) > 64*1024 {
			return string(b[:64*1024]) + "\n... [truncated]"
		}
		return string(b)
	case "write_file":
		p := resolveSafePath(workspace, fmt.Sprint(args["path"]))
		content := fmt.Sprint(args["content"])
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			return "Error: " + err.Error()
		}
		if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
			return "Error: " + err.Error()
		}
		return fmt.Sprintf("Wrote %d bytes to %s", len(content), p)
	case "edit_file":
		p := resolveSafePath(workspace, fmt.Sprint(args["path"]))
		target := fmt.Sprint(args["target"])
		repl := fmt.Sprint(args["replacement"])
		b, err := os.ReadFile(p)
		if err != nil {
			return "Error: " + err.Error()
		}
		src := string(b)
		if !strings.Contains(src, target) {
			return "Error: target string not found in " + p
		}
		out := strings.Replace(src, target, repl, 1)
		if err := os.WriteFile(p, []byte(out), 0o644); err != nil {
			return "Error: " + err.Error()
		}
		return "Updated " + p
	case "list_dir":
		rawPath := fmt.Sprint(args["path"])
		if rawPath == "<nil>" {
			rawPath = ""
		}
		p := resolveSafePath(workspace, rawPath)
		entries, err := listDirectoryEntries(p)
		if err != nil {
			return "Error: " + err.Error()
		}
		b, _ := json.Marshal(entries)
		return string(b)
	case "search_files":
		hits, engine := searchWorkspace(ctx, workspace, fmt.Sprint(args["query"]), 40)
		b, _ := json.Marshal(map[string]any{"engine": engine, "hits": hits})
		return string(b)
	case "run_command":
		cmdStr := fmt.Sprint(args["command"])
		cctx, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		cmd := exec.CommandContext(cctx, "bash", "-lc", cmdStr)
		cmd.Dir = workspace
		var buf bytes.Buffer
		cmd.Stdout = &buf
		cmd.Stderr = &buf
		err := cmd.Run()
		out := buf.String()
		if len(out) > 32*1024 {
			out = out[:32*1024] + "\n... [truncated]"
		}
		if err != nil {
			return fmt.Sprintf("Exit error: %v\n%s", err, out)
		}
		return out
	default:
		return "Unknown tool: " + name
	}
}

func (s *serverState) executeAnyTool(ctx context.Context, workspace, name, argsJSON string) string {
	if s.bgTasks != nil {
		if res, ok := s.bgTasks.execTool(name, argsJSON); ok {
			return res
		}
	}
	if s.pluginAuth != nil && name == "list_plugin_accounts" {
		b, _ := json.Marshal(map[string]any{"providers": s.pluginAuth.listProviders()})
		return string(b)
	}
	if s.workflows != nil && name == "run_workflow" {
		args := map[string]any{}
		_ = json.Unmarshal([]byte(argsJSON), &args)
		res, err := s.workflows.run(ctx, compatFirstStr(args, "script"), compatFirstStr(args, "description"), "")
		if err != nil {
			b, _ := json.Marshal(map[string]any{"ok": false, "run": res, "error": err.Error()})
			return string(b)
		}
		b, _ := json.Marshal(map[string]any{"ok": true, "run": res})
		return string(b)
	}
	if res, ok := s.execVCSTool(ctx, workspace, name, argsJSON); ok {
		return res
	}
	if s.subagents != nil {
		if res, ok := s.subagents.execTool(ctx, name, argsJSON); ok {
			return res
		}
	}
	if s.semantic != nil {
		if res, ok := s.semantic.execTool(workspace, name, argsJSON); ok {
			return res
		}
	}
	if s.desktop != nil {
		if res, ok := s.desktop.execTool(ctx, name, argsJSON); ok {
			return res
		}
	}
	if res, ok := s.execWebSearchTool(ctx, name, argsJSON); ok {
		return res
	}
	if res, ok := s.execMediaDocsTool(ctx, workspace, name, argsJSON); ok {
		return res
	}
	return executeToolWithBrowser(ctx, workspace, s.mcp, s.browser, name, argsJSON)
}

func (s *serverState) execVCSTool(ctx context.Context, workspace, name, argsJSON string) (string, bool) {
	args := map[string]any{}
	_ = json.Unmarshal([]byte(argsJSON), &args)
	switch name {
	case "git_status":
		b, _ := json.Marshal(getVCSState(ctx, workspace))
		return string(b), true
	case "git_diff":
		out, err := gitDiff(ctx, workspace, compatFirstStr(args, "path"), toBoolDefault(args["staged"], false))
		if err != nil {
			return fmtErrJSON(err), true
		}
		return out, true
	case "git_commit":
		if toBoolDefault(args["stage"], true) {
			_, _ = gitStage(ctx, workspace, nil)
		}
		res, err := gitCommit(ctx, workspace, compatFirstStr(args, "message"))
		if err != nil {
			return fmtErrJSON(err), true
		}
		b, _ := json.Marshal(res)
		return string(b), true
	case "git_branch":
		act := strings.ToLower(compatFirstStr(args, "action"))
		switch act {
		case "create":
			res, err := gitCreateBranch(ctx, workspace, compatFirstStr(args, "name"), false)
			if err != nil {
				return fmtErrJSON(err), true
			}
			b, _ := json.Marshal(res)
			return string(b), true
		case "checkout":
			res, err := gitCheckout(ctx, workspace, compatFirstStr(args, "name"))
			if err != nil {
				return fmtErrJSON(err), true
			}
			b, _ := json.Marshal(res)
			return string(b), true
		default:
			res, err := gitBranches(ctx, workspace)
			if err != nil {
				return fmtErrJSON(err), true
			}
			b, _ := json.Marshal(res)
			return string(b), true
		}
	default:
		return "", false
	}
}

func (s *serverState) handleActuatorWithDesktop(ctx context.Context, method string, body map[string]any) (int, map[string]any) {
	if s.desktop != nil {
		if code, resp, ok := s.desktop.handleActuatorRPC(ctx, method, body); ok {
			return code, resp
		}
	}
	return s.browser.handleActuatorRPC(ctx, method, body)
}

package main

import (
	"bytes"
	"context"
	"os"
	"os/exec"
	"strings"
	"time"
)

func gitRun(ctx context.Context, cwd string, args ...string) (string, error) {
	cctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	cmd := exec.CommandContext(cctx, "git", args...)
	cmd.Dir = cwd
	var out bytes.Buffer
	cmd.Stdout = &out
	cmd.Stderr = &out
	err := cmd.Run()
	return out.String(), err
}

func getVCSState(ctx context.Context, workspace string) map[string]any {
	branch, err := gitRun(ctx, workspace, "rev-parse", "--abbrev-ref", "HEAD")
	if err != nil {
		return map[string]any{
			"vcsType":  0,
			"branch":   "",
			"staged":   []any{},
			"unstaged": []any{},
		}
	}
	statusOut, _ := gitRun(ctx, workspace, "status", "--porcelain=v1")
	staged := []any{}
	unstaged := []any{}
	for _, line := range strings.Split(statusOut, "\n") {
		if len(line) < 4 {
			continue
		}
		x := line[0]
		y := line[1]
		path := strings.TrimSpace(line[3:])
		if x != ' ' && x != '?' {
			staged = append(staged, map[string]any{"path": path, "status": string(x)})
		}
		if y != ' ' {
			unstaged = append(unstaged, map[string]any{"path": path, "status": string(y)})
		}
	}
	return map[string]any{
		"vcsType":  1,
		"branch":   strings.TrimSpace(branch),
		"staged":   staged,
		"unstaged": unstaged,
	}
}

func gitStage(ctx context.Context, workspace string, paths []string) (map[string]any, error) {
	args := []string{"add"}
	if len(paths) == 0 {
		args = append(args, "-A")
	} else {
		args = append(args, paths...)
	}
	out, err := gitRun(ctx, workspace, args...)
	return map[string]any{"ok": err == nil, "output": out}, err
}

func gitUnstage(ctx context.Context, workspace string, paths []string) (map[string]any, error) {
	args := []string{"reset", "HEAD"}
	if len(paths) > 0 {
		args = append(args, "--")
		args = append(args, paths...)
	}
	out, err := gitRun(ctx, workspace, args...)
	return map[string]any{"ok": err == nil, "output": out}, err
}

func gitCommit(ctx context.Context, workspace, message string) (map[string]any, error) {
	out, err := gitRun(ctx, workspace, "commit", "-m", message)
	return map[string]any{"ok": err == nil, "output": out}, err
}

func gitDiscard(ctx context.Context, workspace string, paths []string) (map[string]any, error) {
	args := []string{"checkout", "--"}
	args = append(args, paths...)
	out, err := gitRun(ctx, workspace, args...)
	return map[string]any{"ok": err == nil, "output": out}, err
}

func gitDiff(ctx context.Context, workspace, path string, staged bool) (string, error) {
	args := []string{"diff"}
	if staged {
		args = append(args, "--cached")
	}
	if path != "" {
		args = append(args, "--", path)
	}
	return gitRun(ctx, workspace, args...)
}

func gitShowFile(ctx context.Context, workspace, ref, path string) (string, error) {
	if ref == "" {
		ref = "HEAD"
	}
	return gitRun(ctx, workspace, "show", ref+":"+path)
}

func gitPush(ctx context.Context, workspace, remote, branch string) (map[string]any, error) {
	args := []string{"push"}
	if remote != "" {
		args = append(args, remote)
		if branch != "" {
			args = append(args, branch)
		}
	}
	out, err := gitRun(ctx, workspace, args...)
	return map[string]any{"ok": err == nil, "output": out}, err
}

func gitCheckout(ctx context.Context, workspace, ref string) (map[string]any, error) {
	out, err := gitRun(ctx, workspace, "checkout", ref)
	return map[string]any{"ok": err == nil, "output": out}, err
}

func gitCommitDetails(ctx context.Context, workspace, commitHash string) (map[string]any, error) {
	if commitHash == "" {
		commitHash = "HEAD"
	}
	out, err := gitRun(ctx, workspace, "show", "--stat", "--format=%H%n%an%n%ae%n%at%n%s", commitHash)
	if err != nil {
		return map[string]any{"ok": false, "error": out}, err
	}
	lines := strings.SplitN(out, "\n", 6)
	res := map[string]any{"ok": true, "raw": out}
	if len(lines) >= 5 {
		res["hash"] = lines[0]
		res["authorName"] = lines[1]
		res["authorEmail"] = lines[2]
		res["timestamp"] = lines[3]
		res["subject"] = lines[4]
	}
	return res, nil
}

func gitCreateWorktree(ctx context.Context, workspace, wtPath, branch string, createBranch bool) (map[string]any, error) {
	args := []string{"worktree", "add"}
	if createBranch && branch != "" {
		args = append(args, "-b", branch, wtPath)
	} else {
		args = append(args, wtPath)
		if branch != "" {
			args = append(args, branch)
		}
	}
	out, err := gitRun(ctx, workspace, args...)
	return map[string]any{"ok": err == nil, "worktreePath": wtPath, "output": out}, err
}

func gitDeleteWorktree(ctx context.Context, workspace, wtPath string, force bool) (map[string]any, error) {
	args := []string{"worktree", "remove"}
	if force {
		args = append(args, "--force")
	}
	args = append(args, wtPath)
	out, err := gitRun(ctx, workspace, args...)
	return map[string]any{"ok": err == nil, "output": out}, err
}

func gitClone(ctx context.Context, repoURL, targetDir string) (map[string]any, error) {
	u := strings.TrimSpace(repoURL)
	if u == "" || (!strings.HasPrefix(u, "https://") && !strings.HasPrefix(u, "http://") && !strings.HasPrefix(u, "git@")) {
		return map[string]any{"ok": false, "error": "invalid repository URL"}, os.ErrInvalid
	}
	cctx, cancel := context.WithTimeout(ctx, 60*time.Second)
	defer cancel()
	args := []string{"clone", u}
	if strings.TrimSpace(targetDir) != "" {
		args = append(args, targetDir)
	}
	cmd := exec.CommandContext(cctx, "git", args...)
	var out bytes.Buffer
	cmd.Stdout = &out
	cmd.Stderr = &out
	err := cmd.Run()
	return map[string]any{"ok": err == nil, "output": out.String(), "path": targetDir}, err
}

func gitLog(ctx context.Context, workspace string, limit int) ([]map[string]any, error) {
	if limit <= 0 || limit > 100 {
		limit = 20
	}
	cctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	cmd := exec.CommandContext(cctx, "git", "log", "-n", itoa(limit), "--pretty=format:%H%x1f%an%x1f%at%x1f%s")
	cmd.Dir = workspace
	raw, err := cmd.Output()
	if err != nil {
		return nil, err
	}
	var items []map[string]any
	for _, line := range strings.Split(strings.TrimSpace(string(raw)), "\n") {
		if line == "" {
			continue
		}
		parts := strings.SplitN(line, "\x1f", 4)
		if len(parts) < 4 {
			continue
		}
		items = append(items, map[string]any{
			"hash":      parts[0],
			"author":    parts[1],
			"timestamp": parts[2],
			"subject":   parts[3],
		})
	}
	return items, nil
}

func itoa(n int) string {
	if n == 0 {
		return "0"
	}
	neg := n < 0
	if neg {
		n = -n
	}
	var buf [20]byte
	i := len(buf)
	for n > 0 {
		i--
		buf[i] = byte('0' + n%10)
		n /= 10
	}
	if neg {
		i--
		buf[i] = '-'
	}
	return string(buf[i:])
}

func gitBranches(ctx context.Context, workspace string) (map[string]any, error) {
	cur, _ := gitRun(ctx, workspace, "rev-parse", "--abbrev-ref", "HEAD")
	raw, err := gitRun(ctx, workspace, "branch", "--format=%(refname:short)")
	if err != nil {
		return nil, err
	}
	var branches []string
	for _, line := range strings.Split(raw, "\n") {
		b := strings.TrimSpace(line)
		if b != "" {
			branches = append(branches, b)
		}
	}
	return map[string]any{"current": strings.TrimSpace(cur), "branches": branches}, nil
}

func gitCreateBranch(ctx context.Context, workspace, name string, checkout bool) (map[string]any, error) {
	name = strings.TrimSpace(name)
	if name == "" {
		return nil, os.ErrInvalid
	}
	args := []string{"branch", name}
	if checkout {
		args = []string{"checkout", "-b", name}
	}
	out, err := gitRun(ctx, workspace, args...)
	return map[string]any{"ok": err == nil, "branch": name, "output": out}, err
}

func gitStash(ctx context.Context, workspace, action, message string) (map[string]any, error) {
	action = strings.ToLower(strings.TrimSpace(action))
	var args []string
	switch action {
	case "pop":
		args = []string{"stash", "pop"}
	case "list":
		args = []string{"stash", "list"}
	default:
		args = []string{"stash", "push"}
		if message != "" {
			args = append(args, "-m", message)
		}
	}
	out, err := gitRun(ctx, workspace, args...)
	return map[string]any{"ok": err == nil, "action": action, "output": out}, err
}

func gitPull(ctx context.Context, workspace, remote, branch string) (map[string]any, error) {
	args := []string{"pull"}
	if remote != "" {
		args = append(args, remote)
		if branch != "" {
			args = append(args, branch)
		}
	}
	out, err := gitRun(ctx, workspace, args...)
	return map[string]any{"ok": err == nil, "output": out}, err
}

func gitMergeWorktree(ctx context.Context, workspace, ref string) (map[string]any, error) {
	ref = strings.TrimSpace(ref)
	if ref == "" {
		return nil, os.ErrInvalid
	}
	out, err := gitRun(ctx, workspace, "merge", "--no-ff", ref)
	return map[string]any{"ok": err == nil, "ref": ref, "output": out}, err
}

func vcsToolSchemas() []map[string]any {
	return []map[string]any{
		{
			"type": "function",
			"function": map[string]any{
				"name":        "git_status",
				"description": "Show current git branch, staged and unstaged files.",
				"parameters":  map[string]any{"type": "object", "properties": map[string]any{}},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "git_diff",
				"description": "Show git diff for the workspace or a specific file.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"path":   map[string]any{"type": "string"},
						"staged": map[string]any{"type": "boolean"},
					},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "git_commit",
				"description": "Stage all or specified paths and create a git commit.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"message": map[string]any{"type": "string"},
						"stage":   map[string]any{"type": "boolean"},
					},
					"required": []string{"message"},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "git_branch",
				"description": "List, create, or checkout git branches.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"action": map[string]any{"type": "string", "enum": []string{"list", "create", "checkout"}},
						"name":   map[string]any{"type": "string"},
					},
				},
			},
		},
	}
}

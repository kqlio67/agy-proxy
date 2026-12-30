package main

import (
	"bufio"
	"context"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
)

type searchHit struct {
	Path string `json:"path"`
	Line int    `json:"line"`
	Text string `json:"text"`
}

func searchWorkspace(ctx context.Context, root, query string, maxResults int) ([]searchHit, string) {
	if maxResults <= 0 || maxResults > 200 {
		maxResults = 50
	}
	query = strings.TrimSpace(query)
	if query == "" {
		return nil, "none"
	}
	if rg, err := exec.LookPath("rg"); err == nil {
		cmd := exec.CommandContext(ctx, rg, "--no-heading", "--line-number", "--smart-case",
			"--max-count", "5", "--glob", "!.git", "--glob", "!node_modules", "--glob", "!.venv", query, root)
		out, _ := cmd.Output()
		if len(out) > 0 {
			var hits []searchHit
			sc := bufio.NewScanner(strings.NewReader(string(out)))
			for sc.Scan() && len(hits) < maxResults {
				line := sc.Text()
				parts := strings.SplitN(line, ":", 3)
				if len(parts) < 3 {
					continue
				}
				ln, _ := strconv.Atoi(parts[1])
				hits = append(hits, searchHit{Path: parts[0], Line: ln, Text: parts[2]})
			}
			return hits, "rg"
		}
	}

	lowQ := strings.ToLower(query)
	var hits []searchHit
	_ = filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return nil
		}
		if d.IsDir() {
			name := d.Name()
			if name == ".git" || name == "node_modules" || name == ".venv" || name == "__pycache__" {
				return filepath.SkipDir
			}
			return nil
		}
		if len(hits) >= maxResults {
			return fs.SkipAll
		}
		info, err := d.Info()
		if err != nil || info.Size() > 1024*1024 {
			return nil
		}
		f, err := os.Open(p)
		if err != nil {
			return nil
		}
		defer f.Close()
		sc := bufio.NewScanner(f)
		ln := 0
		for sc.Scan() && len(hits) < maxResults {
			ln++
			txt := sc.Text()
			if strings.Contains(strings.ToLower(txt), lowQ) {
				hits = append(hits, searchHit{Path: p, Line: ln, Text: txt})
			}
		}
		return nil
	})
	return hits, "go-walk"
}

func resolveSafePath(workspace, target string) string {
	target = strings.TrimSpace(target)
	target = strings.TrimPrefix(target, "file://")
	if target == "" {
		return workspace
	}
	if filepath.IsAbs(target) {
		return filepath.Clean(target)
	}
	return filepath.Clean(filepath.Join(workspace, target))
}

func listDirectoryEntries(dir string) ([]map[string]any, error) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil, err
	}
	out := make([]map[string]any, 0, len(entries))
	for _, e := range entries {
		info, _ := e.Info()
		var size int64
		if info != nil {
			size = info.Size()
		}
		out = append(out, map[string]any{
			"name":  e.Name(),
			"path":  filepath.Join(dir, e.Name()),
			"isDir": e.IsDir(),
			"size":  size,
		})
	}
	return out, nil
}

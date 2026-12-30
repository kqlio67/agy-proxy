package main

import (
	"os"
	"path/filepath"
	"runtime"
	"strings"
)

type PromptConfig struct {
	Mode                  string `json:"mode"`
	Text                  string `json:"text"`
	IncludeWorkspaceRules bool   `json:"includeWorkspaceRules"`
}

func detectShell() string {
	raw := os.Getenv("SHELL")
	if raw == "" {
		raw = os.Getenv("COMSPEC")
	}
	if raw != "" {
		return filepath.Base(raw)
	}
	if runtime.GOOS == "windows" {
		return "cmd"
	}
	return "sh"
}

func readWorkspaceRules(workspace string) []string {
	candidates := []string{"AGENTS.md", "GEMINI.md", ".cursorrules", "CLAUDE.md"}
	var out []string
	for _, name := range candidates {
		if len(out) >= 3 {
			break
		}
		p := filepath.Join(workspace, name)
		b, err := os.ReadFile(p)
		if err != nil {
			continue
		}
		text := strings.TrimSpace(string(b))
		if text == "" {
			continue
		}
		if len(text) > 3000 {
			text = text[:3000]
		}
		out = append(out, "\n--- Project rule: "+name+" ---\n"+text)
	}
	return out
}

func buildSystemPrompt(workspace string, cfg PromptConfig) string {
	mode := strings.ToLower(strings.TrimSpace(cfg.Mode))
	if mode == "" {
		mode = "default"
	}
	custom := strings.TrimSpace(cfg.Text)
	var rules []string
	if cfg.IncludeWorkspaceRules {
		rules = readWorkspaceRules(workspace)
	}
	if mode == "empty" {
		return strings.TrimLeft(strings.Join(rules, "\n"), "\n")
	}
	if mode == "replace" {
		var parts []string
		if custom != "" {
			parts = append(parts, custom)
		}
		parts = append(parts, rules...)
		return strings.TrimSpace(strings.Join(parts, "\n"))
	}
	parts := []string{
		"You are a coding assistant working in a local workspace.",
		"Workspace: " + workspace,
		"Environment: " + runtime.GOOS + " (" + detectShell() + ")",
		"- Read files before editing; make minimal, focused changes.",
		"- Run relevant tests or commands to verify edits. Never fabricate outputs.",
		"- Be concise and reply in the user's language.",
	}
	parts = append(parts, rules...)
	if mode == "append" && custom != "" {
		parts = append(parts, "\n"+custom)
	}
	return strings.Join(parts, "\n")
}

// appendAvailableSkillsPrompt appends a compact index of installed SKILL.md paths
// from enabled plugins and ~/.gemini/config/skills.
func appendAvailableSkillsPrompt(basePrompt string, plugins *PluginManager) string {
	if plugins == nil {
		return basePrompt
	}
	skills := plugins.AllSkills()
	if len(skills) == 0 {
		return basePrompt
	}
	var b strings.Builder
	if strings.TrimSpace(basePrompt) != "" {
		b.WriteString(basePrompt)
		b.WriteString("\n\n")
	}
	b.WriteString("Available local skills (read SKILL.md before using):\n")
	limit := len(skills)
	if limit > 30 {
		limit = 30
	}
	for _, sk := range skills[:limit] {
		b.WriteString("- ")
		b.WriteString(sk.Name)
		b.WriteString(" (")
		b.WriteString(sk.Path)
		b.WriteString(")\n")
	}
	return strings.TrimSpace(b.String())
}

package main

import (
	"fmt"
	"sort"
	"strings"
)

type thinkingLevel struct {
	suffix string
	label  string
}

var thinkingSuffixOrder = []thinkingLevel{
	{"off", "Off"},
	{"minimal", "Minimal"},
	{"sonar", "Sonar"},
	{"low", "Low"},
	{"medium", "Medium"},
	{"high", "High"},
	{"xhigh", "XHigh"},
	{"max", "Max"},
	{"spark", "Spark"},
}

var newFamilyPrefixes = []string{
	"gemini-helium",
	"gemini-4-neon",
	"gemini-4-carbon",
	"gemini-4-hydrogen",
	"claude-opus-5-5",
	"claude-sonnet-5-5",
	"gemini-pro-orchestrator",
}

var flagshipOrder = []string{
	"gemini-pro-orchestrator-neon",
	"claude-opus-5-5",
	"claude-sonnet-5-5",
	"gemini-helium",
	"gemini-4-neon",
	"gemini-4-carbon",
	"gemini-4-hydrogen",
}

var exactModelEnums = map[string]string{
	"gemini-4-neon-high":             "MODEL_PLACEHOLDER_M532",
	"gemini-4-neon-medium":           "MODEL_PLACEHOLDER_M533",
	"gemini-4-neon-low":              "MODEL_PLACEHOLDER_M534",
	"gemini-4-neon-xhigh":            "MODEL_PLACEHOLDER_M535",
	"gemini-4-carbon-high":           "MODEL_PLACEHOLDER_M427",
	"gemini-4-carbon-medium":         "MODEL_PLACEHOLDER_M437",
	"gemini-4-carbon-low":            "MODEL_PLACEHOLDER_M438",
	"gemini-4-hydrogen-high":         "MODEL_PLACEHOLDER_M525",
	"gemini-4-hydrogen-medium":       "MODEL_PLACEHOLDER_M526",
	"gemini-4-hydrogen-low":          "MODEL_PLACEHOLDER_M527",
	"gemini-4-hydrogen-xhigh":        "MODEL_PLACEHOLDER_M528",
	"gemini-4-hydrogen-sonar":        "MODEL_PLACEHOLDER_M578",
	"gemini-4-hydrogen-tiered-high":  "MODEL_PLACEHOLDER_M530",
	"gemini-4-hydrogen-tiered-xhigh": "MODEL_PLACEHOLDER_M531",
	"gemini-helium-high":             "MODEL_PLACEHOLDER_M556",
	"gemini-helium-medium":           "MODEL_PLACEHOLDER_M557",
	"gemini-helium-low":              "MODEL_PLACEHOLDER_M558",
	"gemini-helium-xhigh":            "MODEL_PLACEHOLDER_M559",
	"gemini-helium-tiered-high":      "MODEL_PLACEHOLDER_M561",
	"gemini-helium-tiered-xhigh":     "MODEL_PLACEHOLDER_M562",
	"gemini-pro-orchestrator-neon":   "MODEL_PLACEHOLDER_M537",
	"gemini-pro-orchestrator":        "MODEL_PLACEHOLDER_M667",
	"claude-opus-5-5-low":            "MODEL_PLACEHOLDER_M400",
	"claude-opus-5-5-medium":         "MODEL_PLACEHOLDER_M401",
	"claude-opus-5-5-high":           "MODEL_PLACEHOLDER_M402",
	"claude-sonnet-5-5-low":          "MODEL_PLACEHOLDER_M403",
	"claude-sonnet-5-5-medium":       "MODEL_PLACEHOLDER_M404",
	"claude-sonnet-5-5-high":         "MODEL_PLACEHOLDER_M405",
	"tab_flash_lite_preview":           "MODEL_PLACEHOLDER_M19",
	"tab_jump_flash_lite_preview":      "MODEL_PLACEHOLDER_M28",
	"gemini-3.1-flash-image":           "MODEL_PLACEHOLDER_M21",
	"gemini-nano-banana-3":             "MODEL_PLACEHOLDER_M470",
	"gemini-3.5-flash-lite":            "MODEL_PLACEHOLDER_M198",
	"gemini-3.1-flash-lite":            "MODEL_PLACEHOLDER_M50",
	"gemini-3-flash":                   "MODEL_PLACEHOLDER_M18",
	"gemini-2.5-flash":                 "MODEL_PLACEHOLDER_M312",
	"gemini-2.5-flash-thinking":        "MODEL_PLACEHOLDER_M313",
	"gemini-2.5-flash-lite":            "MODEL_PLACEHOLDER_M330",
	"gemini-3.8-flash-high":            "MODEL_PLACEHOLDER_M318",
	"gemini-3.8-flash-medium":          "MODEL_PLACEHOLDER_M319",
	"gemini-3.8-flash-low":             "MODEL_PLACEHOLDER_M320",
	"gemini-3.8-flash-tiered":          "MODEL_PLACEHOLDER_M322",
	"gemini-3.8-flash-deepagent":       "MODEL_PLACEHOLDER_M522",
	"gemini-3.6-flash-high":            "MODEL_PLACEHOLDER_M524",
	"gemini-3.6-flash-medium":          "MODEL_PLACEHOLDER_M541",
	"gemini-3.6-flash-low":             "MODEL_PLACEHOLDER_M542",
	"gemini-3.6-flash-tiered":          "MODEL_PLACEHOLDER_M543",
	"gemini-3.5-flash-lite-high":       "MODEL_PLACEHOLDER_M544",
	"gemini-3.5-flash-lite-medium":     "MODEL_PLACEHOLDER_M545",
	"gemini-3.5-flash-lite-low":        "MODEL_PLACEHOLDER_M546",
	"gemini-4-argon-web-high":          "MODEL_PLACEHOLDER_M501",
	"gemini-4-argon-web-medium":        "MODEL_PLACEHOLDER_M502",
	"gemini-4-argon-web-low":           "MODEL_PLACEHOLDER_M503",
	"gemini-4-argon-web-spark":         "MODEL_PLACEHOLDER_M504",
	"gemini-3.8-flash-web-high":        "MODEL_PLACEHOLDER_M505",
	"gemini-3.8-flash-web-medium":      "MODEL_PLACEHOLDER_M506",
	"gemini-3.8-flash-web-low":         "MODEL_PLACEHOLDER_M507",
	"gemini-3.8-flash-web-spark":       "MODEL_PLACEHOLDER_M508",
	"gemini-3.1-pro-web-high":          "MODEL_PLACEHOLDER_M509",
	"gemini-3.1-pro-web-medium":        "MODEL_PLACEHOLDER_M510",
	"gemini-3.1-pro-web-low":           "MODEL_PLACEHOLDER_M511",
	"gemini-3.5-flash-lite-web-high":   "MODEL_PLACEHOLDER_M512",
	"gemini-3.5-flash-lite-web-medium": "MODEL_PLACEHOLDER_M513",
	"gemini-3.5-flash-lite-web-low":    "MODEL_PLACEHOLDER_M514",
	"gemini-4-hydrogen-web-high":       "MODEL_PLACEHOLDER_M551",
	"gemini-4-hydrogen-web-medium":     "MODEL_PLACEHOLDER_M552",
	"gemini-4-hydrogen-web-low":        "MODEL_PLACEHOLDER_M553",
	"gemini-4-hydrogen-web-xhigh":      "MODEL_PLACEHOLDER_M554",
	"gemini-4-hydrogen-web-spark":      "MODEL_PLACEHOLDER_M555",
	"gemini-4-neon-web-low":            "MODEL_PLACEHOLDER_M600",
	"gemini-4-neon-web-medium":         "MODEL_PLACEHOLDER_M601",
	"gemini-4-neon-web-high":           "MODEL_PLACEHOLDER_M602",
	"gemini-4-neon-web-xhigh":          "MODEL_PLACEHOLDER_M603",
	"gemini-4-neon-web-spark":          "MODEL_PLACEHOLDER_M604",
	"gemini-4-carbon-web-low":          "MODEL_PLACEHOLDER_M605",
	"gemini-4-carbon-web-medium":       "MODEL_PLACEHOLDER_M606",
	"gemini-4-carbon-web-high":         "MODEL_PLACEHOLDER_M607",
	"gemini-4-carbon-web-spark":        "MODEL_PLACEHOLDER_M608",
	"gemini-helium-web-low":            "MODEL_PLACEHOLDER_M609",
	"gemini-helium-web-medium":         "MODEL_PLACEHOLDER_M610",
	"gemini-helium-web-high":           "MODEL_PLACEHOLDER_M611",
	"gemini-helium-web-xhigh":          "MODEL_PLACEHOLDER_M612",
	"gemini-helium-web-spark":          "MODEL_PLACEHOLDER_M613",
	"aistudio/gemini-helium-high":            "MODEL_PLACEHOLDER_M580",
	"aistudio/gemini-helium-medium":          "MODEL_PLACEHOLDER_M581",
	"aistudio/gemini-helium-low":             "MODEL_PLACEHOLDER_M582",
	"aistudio/gemini-helium-xhigh":           "MODEL_PLACEHOLDER_M583",
	"aistudio/gemini-4-hydrogen-high":        "MODEL_PLACEHOLDER_M584",
	"aistudio/gemini-4-hydrogen-medium":      "MODEL_PLACEHOLDER_M585",
	"aistudio/gemini-4-hydrogen-low":         "MODEL_PLACEHOLDER_M586",
	"aistudio/gemini-4-hydrogen-xhigh":       "MODEL_PLACEHOLDER_M587",
	"aistudio/gemini-4-neon-high":            "MODEL_PLACEHOLDER_M588",
	"aistudio/gemini-4-neon-medium":          "MODEL_PLACEHOLDER_M589",
	"aistudio/gemini-4-neon-low":             "MODEL_PLACEHOLDER_M590",
	"aistudio/gemini-4-neon-xhigh":           "MODEL_PLACEHOLDER_M591",
	"aistudio/gemini-3.1-pro-preview-high":   "MODEL_PLACEHOLDER_M592",
	"aistudio/gemini-3.1-pro-preview-medium": "MODEL_PLACEHOLDER_M593",
	"aistudio/gemini-3.1-pro-preview-low":    "MODEL_PLACEHOLDER_M594",
	"aistudio/gemini-3.1-flash-lite-high":    "MODEL_PLACEHOLDER_M595",
	"aistudio/gemini-3.1-flash-lite-medium":  "MODEL_PLACEHOLDER_M596",
	"aistudio/gemini-3.1-flash-lite-low":     "MODEL_PLACEHOLDER_M597",
	"aistudio/gemini-3.1-flash-lite-off":     "MODEL_PLACEHOLDER_M598",
}

var staticPlaceholderReverse = func() map[string]string {
	rev := make(map[string]string, len(exactModelEnums)*2)
	for modelID, ph := range exactModelEnums {
		upper := strings.ToUpper(ph)
		rev[upper] = modelID
		if strings.HasPrefix(upper, "MODEL_PLACEHOLDER_M") {
			suffix := strings.TrimPrefix(upper, "MODEL_PLACEHOLDER_M")
			var n int
			if _, err := fmt.Sscanf(suffix, "%d", &n); err == nil && n >= 0 {
				rev[fmt.Sprintf("%d", 1000+n)] = modelID
			}
		}
	}
	return rev
}()

func resolveStaticPlaceholder(raw string) string {
	key := strings.ToUpper(strings.TrimSpace(raw))
	if key == "" {
		return ""
	}
	return staticPlaceholderReverse[key]
}

var noisyModelSubstrings = []string{
	"tts",
	"image",
	"nano-banana",
	"whisper",
	"tab_flash_lite",
	"tab_jump",
	"chat_20706",
	"chat_23310",
	"proactive-observer",
	"opusplan",
	"deepagent",
	"customtools",
	"gpt-oss",
	"claude-3-",
	"claude-3.5",
	"claude-3.7",
	"gemini-1.5",
	"gemini-2.0",
	"gemma-",
	"deepseek-r1",
	"deepseek-v3",
	"flash-latest",
	"pro-latest",
	"flash-lite-latest",
	"flash-agent",
	"antigravity-agent",
	"chatgpt-web-guest",
	"-worker",
	"gemini-pro-orchestrator-g1-pro",
	"gemini-pro-orchestrator-carbon",
	"gemini-pro-orchestrator-argon",
	"lyria-",
	"transcribe",
	"robotics",
	"computer-use",
	"antigravity-preview",
	"omni-",
	"gemini-4-argon",
	"gemini-4-helium",
	"gemini-2.5-pro",
	"gemini-3-flash-preview",
	"gemini-3.1-pro-preview",
	"gemini-3.1-pro-",
	"gemini-3.6-flash",
	"gemini-3.7-flash",
	"gemini-3.8-flash",
	"claude-haiku-4-5",
	"claude-sonnet-4-6",
	"claude-opus-4-6",
}

func stripThinkingSuffix(modelID string) (string, string) {
	for _, tl := range thinkingSuffixOrder {
		tok := "-" + tl.suffix
		if strings.HasSuffix(modelID, tok) && len(modelID) > len(tok) {
			return modelID[:len(modelID)-len(tok)], tl.suffix
		}
	}
	return modelID, ""
}

func thinkingLabel(suffix string) string {
	for _, tl := range thinkingSuffixOrder {
		if tl.suffix == suffix {
			return tl.label
		}
	}
	return suffix
}

func humanizeModelID(id string) string {
	known := map[string]string{
		"gemini-pro-orchestrator-neon":    "Orchestrator",
		"gemini-pro-orchestrator-carbon":  "Orchestrator (Carbon)",
		"gemini-pro-orchestrator-argon":   "Orchestrator (Argon)",
		"gemini-pro-orchestrator-g1-pro":  "Orchestrator (G1 Pro)",
		"gemini-pro-orchestrator":         "Orchestrator (Carbon)",
		"gemini-helium":                   "Gemini Helium",
		"gemini-helium-tiered":            "Gemini Helium (Tiered)",
		"gemini-4-neon":                   "Gemini 4 Neon",
		"gemini-4-carbon":                 "Gemini 4 Carbon",
		"gemini-4-hydrogen":               "Gemini 4 Hydrogen",
		"gemini-4-hydrogen-tiered":        "Gemini 4 Hydrogen (Tiered)",
		"gemini-4-hydrogen-sonar":         "Gemini 4 Hydrogen (Sonar)",
		"gemini-3.8-flash-tiered":         "Gemini 3.8 Flash (Tiered)",
		"gemini-3.5-flash-lite":           "Gemini 3.5 Flash Lite",
		"gemini-3.1-flash-lite":           "Gemini 3.1 Flash Lite",
		"gemini-3-flash":                  "Gemini 3 Flash",
		"gemini-2.5-flash":                "Gemini 2.5 Flash",
		"gemini-2.5-flash-lite":           "Gemini 2.5 Flash Lite",
		"gemini-2.5-flash-thinking":       "Gemini 2.5 Flash (Thinking)",
		"gemini-4-neon-web":               "Gemini 4 Neon (Web)",
		"gemini-helium-web":               "Gemini Helium (Web)",
		"gemini-4-carbon-web":             "Gemini 4 Carbon (Web)",
		"gemini-4-hydrogen-web":           "Gemini 4 Hydrogen (Web)",
		"gemini-3.8-flash-web":            "Gemini 3.8 Flash (Web)",
		"gemini-3.1-pro-web":              "Gemini 3.1 Pro (Web)",
		"gemini-3.5-flash-lite-web":       "Gemini 3.5 Flash-Lite (Web)",
		"gemini-auto-web":                 "Gemini Auto (Web)",
		"aistudio/gemini-helium":          "Gemini Helium (API)",
		"aistudio/gemini-4-hydrogen":      "Gemini 4 Hydrogen (API)",
		"aistudio/gemini-4-neon":          "Gemini 4 Neon (API)",
		"aistudio/gemini-3.1-pro-preview": "Gemini 3.1 Pro (API)",
		"aistudio/gemini-3.1-flash-lite":  "Gemini 3.1 Flash Lite (API)",
		"tab_flash_lite_preview":          "Tab Flash Lite Preview [Unlimited]",
		"tab_jump_flash_lite_preview":     "Tab Jump Prediction [Unlimited]",
		"gemini-nano-banana-3":            "Gemini Nano Banana 3 (Image)",
		"gemini-3.1-flash-image":          "Gemini 3.1 Flash (Image)",
		"claude-opus-5-5":                 "Claude Opus 5.5",
		"claude-sonnet-5-5":               "Claude Sonnet 5.5",
	}
	if v, ok := known[id]; ok {
		return v
	}
	parts := strings.Split(id, "-")
	for i, p := range parts {
		if p == "" {
			continue
		}
		if p == "web" {
			parts[i] = "(Web)"
		} else {
			parts[i] = strings.ToUpper(p[:1]) + p[1:]
		}
	}
	out := strings.Join(parts, " ")
	out = strings.ReplaceAll(out, "5 5", "5.5")
	out = strings.ReplaceAll(out, "4 6", "4.6")
	out = strings.ReplaceAll(out, "3 5", "3.5")
	out = strings.ReplaceAll(out, "3 1", "3.1")
	out = strings.ReplaceAll(out, "2 5", "2.5")
	return out
}

func baseDisplayName(rawName, suffix string) string {
	name := strings.TrimSpace(rawName)
	hadWeb := false
	for _, tl := range thinkingSuffixOrder {
		lbl := tl.label
		for _, tok := range []string{
			" — Thinking No Thinking",
			" – Thinking No Thinking",
			" - Thinking No Thinking",
			" — Thinking " + lbl,
			" – Thinking " + lbl,
			" - Thinking " + lbl,
			" — No Thinking",
			" – No Thinking",
			" - No Thinking",
		} {
			if idx := strings.Index(strings.ToLower(name), strings.ToLower(tok)); idx >= 0 {
				name = strings.TrimSpace(name[:idx] + name[idx+len(tok):])
			}
		}
	}
	if suffix != "" {
		label := thinkingLabel(suffix)
		webPatterns := []string{
			" " + label + " (Web Thinking)",
			" " + label + " (Web Agent)",
			" " + label + " (Web)",
		}
		for _, p := range webPatterns {
			if strings.HasSuffix(name, p) {
				name = strings.TrimSpace(strings.TrimSuffix(name, p))
				hadWeb = true
				break
			}
		}
		if !hadWeb {
			patterns := []string{
				" (" + label + ")",
				" (" + label + " Reasoning)",
				" (" + label + " Thinking)",
			}
			for _, p := range patterns {
				if strings.HasSuffix(name, p) {
					name = strings.TrimSpace(strings.TrimSuffix(name, p))
					break
				}
			}
			if strings.HasSuffix(name, " "+label) {
				name = strings.TrimSpace(strings.TrimSuffix(name, " "+label))
			}
		}
	}
	if strings.HasSuffix(name, " (Web Flagship)") {
		name = strings.TrimSpace(strings.TrimSuffix(name, " (Web Flagship)")) + " (Web)"
		hadWeb = false
	}
	if hadWeb && !strings.Contains(strings.ToLower(name), "(web") {
		name += " (Web)"
	}
	if !strings.Contains(name, " ") && strings.Contains(name, "-") {
		name = humanizeModelID(name)
	}
	return name
}

func isExternalAIModelID(mid string) bool {
	return strings.HasPrefix(mid, "chatgpt-web") ||
		strings.HasPrefix(mid, "deepseek-web") ||
		strings.HasPrefix(mid, "mistral-web") ||
		strings.HasPrefix(mid, "nvidia/") ||
		strings.HasPrefix(mid, "openrouter/") ||
		strings.HasPrefix(mid, "groq/") ||
		strings.HasPrefix(mid, "together/")
}

func isWebModelID(mid string) bool {
	if isExternalAIModelID(mid) {
		return false
	}
	return mid == "gemini-auto" ||
		strings.HasPrefix(mid, "gemini-auto-") ||
		strings.Contains(mid, "-web") ||
		strings.HasSuffix(mid, "-spark")
}

func isAPIModelID(mid string) bool {
	return strings.HasPrefix(mid, "aistudio/")
}

func formatExternalLabel(id, rawName string) string {
	provider := ""
	rest := id
	switch {
	case strings.HasPrefix(id, "chatgpt-web-guest/"):
		provider = "ChatGPT Guest"
		rest = strings.TrimPrefix(id, "chatgpt-web-guest/")
	case strings.HasPrefix(id, "chatgpt-web/"):
		provider = "ChatGPT Web"
		rest = strings.TrimPrefix(id, "chatgpt-web/")
	case strings.HasPrefix(id, "deepseek-web/"):
		provider = "DeepSeek Web"
		rest = strings.TrimPrefix(id, "deepseek-web/")
	case strings.HasPrefix(id, "mistral-web/"):
		provider = "Mistral Web"
		rest = strings.TrimPrefix(id, "mistral-web/")
	case strings.HasPrefix(id, "nvidia/"):
		provider = "NVIDIA NIM"
		rest = strings.TrimPrefix(id, "nvidia/")
	case strings.HasPrefix(id, "openrouter/"):
		provider = "OpenRouter"
		rest = strings.TrimPrefix(id, "openrouter/")
	case strings.HasPrefix(id, "groq/"):
		provider = "Groq"
		rest = strings.TrimPrefix(id, "groq/")
	case strings.HasPrefix(id, "together/"):
		provider = "Together"
		rest = strings.TrimPrefix(id, "together/")
	default:
		if idx := strings.IndexByte(id, '/'); idx > 0 && !strings.HasPrefix(id, "aistudio/") && !strings.HasPrefix(id, "models/") {
			provider = humanizeModelID(id[:idx])
			rest = id[idx+1:]
		}
	}
	if provider == "" {
		return rawName
	}
	isAPIProvider := provider == "NVIDIA NIM" || provider == "Groq" || provider == "OpenRouter" || provider == "Together"
	if !isAPIProvider && (strings.HasPrefix(id, "chatgpt-web") || strings.HasPrefix(id, "deepseek-web") || strings.HasPrefix(id, "mistral-web")) {
		if idx := strings.LastIndex(rest, "/"); idx >= 0 {
			rest = rest[idx+1:]
		}
		rest = humanizeModelID(rest)
		rest = strings.ReplaceAll(rest, "Gpt ", "GPT-")
		rest = strings.ReplaceAll(rest, "Glm ", "GLM-")
		rest = strings.ReplaceAll(rest, "Deepseek ", "DeepSeek ")
	}
	return fmt.Sprintf("%s [%s]", rest, provider)
}

func hasNewPrefix(baseID string) bool {
	for _, p := range newFamilyPrefixes {
		if strings.HasPrefix(baseID, p) {
			return true
		}
	}
	return false
}

var antigravityModelOrder = []string{
	"gemini-4-hydrogen-sonar",
	"gemini-4-hydrogen-tiered",
	"gemini-helium-tiered",
	"gemini-3.8-flash-tiered",
	"gemini-3.5-flash-lite",
	"gemini-3.1-flash-lite",
	"gemini-3-flash",
	"gemini-2.5-flash",
	"gemini-2.5-flash-lite",
	"gemini-2.5-flash-thinking",
	"gemini-3.1-pro",
	"gemini-pro-orchestrator",
}

func antigravityModelRank(baseID string) int {
	for i, id := range antigravityModelOrder {
		if id == baseID {
			return i
		}
	}
	return len(antigravityModelOrder) + 1
}

var webModelOrder = []string{
	"gemini-4-neon-web",
	"gemini-helium-web",
	"gemini-4-carbon-web",
	"gemini-4-hydrogen-web",
	"gemini-3.8-flash-web",
	"gemini-3.1-pro-web",
	"gemini-3.5-flash-lite-web",
	"gemini-auto-web",
}

func webModelRank(baseID string) int {
	for i, id := range webModelOrder {
		if id == baseID {
			return i
		}
	}
	return len(webModelOrder) + 1
}

func flagshipRank(baseID string) int {
	for i, id := range flagshipOrder {
		if id == baseID {
			return i
		}
	}
	return len(flagshipOrder) + 1
}

func classifySection(baseID string, hasThinkingGroup bool) string {
	if baseID == "tab_flash_lite_preview" || baseID == "tab_jump_flash_lite_preview" {
		return "Fast Completion (Unlimited)"
	}
	if baseID == "gemini-3.1-flash-image" || baseID == "gemini-nano-banana-3" {
		return "Image Generation"
	}
	if isAPIModelID(baseID) {
		return "Google AI Studio"
	}
	if isExternalAIModelID(baseID) {
		return "External AI"
	}
	if isWebModelID(baseID) {
		return "Web"
	}
	if strings.HasSuffix(baseID, "-tiered") || strings.HasSuffix(baseID, "-sonar") {
		return "Antigravity"
	}
	if flagshipRank(baseID) < len(flagshipOrder) || (hasThinkingGroup && hasNewPrefix(baseID)) {
		return "Default"
	}
	return "Antigravity"
}

func isNoisyModelID(mid, displayName string) bool {
	low := strings.ToLower(mid)
	if strings.HasPrefix(low, "aistudio/") ||
		low == "tab_flash_lite_preview" ||
		low == "tab_jump_flash_lite_preview" ||
		low == "gemini-nano-banana-3" ||
		low == "gemini-3.1-flash-image" {
		return false
	}
	if strings.HasPrefix(low, "anthropic/") || strings.HasPrefix(low, "anthropic.") || strings.HasPrefix(low, "models/") {
		return true
	}
	if strings.HasSuffix(low, "-disabled") {
		return true
	}
	for _, sep := range []string{"──", "——", "━━", "---"} {
		if strings.Contains(displayName, sep) || strings.Contains(mid, sep) {
			return true
		}
	}
	isWeb := strings.Contains(low, "-web")
	isTiered := strings.HasSuffix(low, "-tiered")
	for _, tok := range noisyModelSubstrings {
		if isWeb && (tok == "gemini-3.8-flash" || tok == "gemini-3.1-pro-") {
			continue
		}
		if isTiered && tok == "gemini-3.8-flash" {
			continue
		}
		if strings.Contains(low, tok) {
			return true
		}
	}
	return false
}

var aiStudioModelOrder = []string{
	"aistudio/gemini-helium",
	"aistudio/gemini-4-hydrogen",
	"aistudio/gemini-4-neon",
	"aistudio/gemini-3.1-pro-preview",
	"aistudio/gemini-3.1-flash-lite",
}

func aiStudioModelRank(baseID string) int {
	for i, id := range aiStudioModelOrder {
		if id == baseID {
			return i
		}
	}
	return len(aiStudioModelOrder) + 1
}

var defaultExtraWorkingModels = []map[string]any{
	{"id": "tab_flash_lite_preview", "displayName": "Tab Flash Lite Preview [Unlimited]"},
	{"id": "tab_jump_flash_lite_preview", "displayName": "Tab Jump Prediction [Unlimited]"},
	{"id": "gemini-nano-banana-3", "displayName": "Gemini Nano Banana 3 (Image)"},
	{"id": "gemini-3.1-flash-image", "displayName": "Gemini 3.1 Flash (Image)"},
}

var defaultAIStudioModels = []map[string]any{
	{"id": "aistudio/gemini-helium-low", "displayName": "Gemini Helium (API) (Low)"},
	{"id": "aistudio/gemini-helium-medium", "displayName": "Gemini Helium (API) (Medium)"},
	{"id": "aistudio/gemini-helium-high", "displayName": "Gemini Helium (API) (High)"},
	{"id": "aistudio/gemini-helium-xhigh", "displayName": "Gemini Helium (API) (XHigh)"},
	{"id": "aistudio/gemini-4-hydrogen-low", "displayName": "Gemini 4 Hydrogen (API) (Low)"},
	{"id": "aistudio/gemini-4-hydrogen-medium", "displayName": "Gemini 4 Hydrogen (API) (Medium)"},
	{"id": "aistudio/gemini-4-hydrogen-high", "displayName": "Gemini 4 Hydrogen (API) (High)"},
	{"id": "aistudio/gemini-4-hydrogen-xhigh", "displayName": "Gemini 4 Hydrogen (API) (XHigh)"},
	{"id": "aistudio/gemini-4-neon-low", "displayName": "Gemini 4 Neon (API) (Low)"},
	{"id": "aistudio/gemini-4-neon-medium", "displayName": "Gemini 4 Neon (API) (Medium)"},
	{"id": "aistudio/gemini-4-neon-high", "displayName": "Gemini 4 Neon (API) (High)"},
	{"id": "aistudio/gemini-4-neon-xhigh", "displayName": "Gemini 4 Neon (API) (XHigh)"},
	{"id": "aistudio/gemini-3.1-pro-preview-low", "displayName": "Gemini 3.1 Pro (API) (Low)"},
	{"id": "aistudio/gemini-3.1-pro-preview-medium", "displayName": "Gemini 3.1 Pro (API) (Medium)"},
	{"id": "aistudio/gemini-3.1-pro-preview-high", "displayName": "Gemini 3.1 Pro (API) (High)"},
	{"id": "aistudio/gemini-3.1-flash-lite-off", "displayName": "Gemini 3.1 Flash Lite (API) (Off)"},
	{"id": "aistudio/gemini-3.1-flash-lite-low", "displayName": "Gemini 3.1 Flash Lite (API) (Low)"},
	{"id": "aistudio/gemini-3.1-flash-lite-medium", "displayName": "Gemini 3.1 Flash Lite (API) (Medium)"},
	{"id": "aistudio/gemini-3.1-flash-lite-high", "displayName": "Gemini 3.1 Flash Lite (API) (High)"},
}

func isExternalModelEntry(id string, m map[string]any) bool {
	if m != nil {
		if src, _ := m["source"].(string); strings.EqualFold(src, "external") {
			return true
		}
	}
	if isExternalAIModelID(id) {
		return true
	}
	return strings.Contains(id, "/") && !strings.HasPrefix(id, "aistudio/") && !strings.HasPrefix(id, "models/")
}

func classifySectionWithMeta(baseID string, m map[string]any, hasThinkingGroup bool) string {
	if m != nil {
		switch strings.ToLower(strings.TrimSpace(fmt.Sprint(m["source"]))) {
		case "api_key":
			return "Google AI Studio"
		case "external":
			return "External AI"
		case "gemini_web":
			return "Web"
		}
	}
	if isExternalModelEntry(baseID, m) {
		return "External AI"
	}
	return classifySection(baseID, hasThinkingGroup)
}

func isProxySkippedModelID(mid, displayName string) bool {
	low := strings.ToLower(mid)
	if strings.HasPrefix(low, "models/") || strings.HasSuffix(low, "-disabled") {
		return true
	}
	if strings.Contains(low, "chat_20706") || strings.Contains(low, "chat_23310") {
		return true
	}
	for _, sep := range []string{"──", "——", "━━", "---"} {
		if strings.Contains(displayName, sep) || strings.Contains(mid, sep) {
			return true
		}
	}
	return false
}

func buildCascadeModelConfigData(rawModels []map[string]any) (map[string]any, map[string]string) {
	return buildCascadeModelConfigDataWithMode(rawModels, false)
}

func buildCascadeModelConfigDataWithMode(rawModels []map[string]any, proxyMode bool) (map[string]any, map[string]string) {
	seenIDs := map[string]bool{}
	var filtered []map[string]any
	for _, m := range rawModels {
		id := strings.TrimSpace(fmt.Sprint(m["id"]))
		dname := strings.TrimSpace(fmt.Sprint(m["displayName"]))
		if dname == "" || dname == "<nil>" {
			dname = id
		}
		if id == "" || id == "<nil>" || seenIDs[id] {
			continue
		}
		if fromProxy, _ := m["fromProxy"].(bool); proxyMode || fromProxy {
			if isProxySkippedModelID(id, dname) {
				continue
			}
		} else if isNoisyModelID(id, dname) {
			continue
		}
		seenIDs[id] = true
		filtered = append(filtered, m)
	}

	variantsByBase := map[string]map[string]map[string]any{}
	baseEntries := map[string]map[string]any{}
	baseDisplay := map[string]string{}
	baseMeta := map[string]map[string]any{}
	baseSet := map[string]bool{}

	for _, m := range filtered {
		id := strings.TrimSpace(fmt.Sprint(m["id"]))
		dname := strings.TrimSpace(fmt.Sprint(m["displayName"]))
		if dname == "" || dname == "<nil>" {
			dname = id
		}
		baseID, suf := stripThinkingSuffix(id)
		if mb, ok := m["base_model_id"].(string); ok && strings.TrimSpace(mb) != "" {
			if me, ok2 := m["thinking_effort"].(string); ok2 && strings.TrimSpace(me) != "" {
				baseID = strings.TrimSpace(mb)
				suf = strings.ToLower(strings.TrimSpace(me))
			}
		}
		if id == "gemini-4-hydrogen-sonar" {
			baseID = "gemini-4-hydrogen-tiered"
			suf = "sonar"
		}
		baseSet[baseID] = true
		if _, exists := baseMeta[baseID]; !exists {
			baseMeta[baseID] = m
		}
		if suf != "" {
			if variantsByBase[baseID] == nil {
				variantsByBase[baseID] = map[string]map[string]any{}
			}
			variantsByBase[baseID][suf] = m
			if flagshipRank(baseID) < len(flagshipOrder) || antigravityModelRank(baseID) < len(antigravityModelOrder) || webModelRank(baseID) < len(webModelOrder) || aiStudioModelRank(baseID) < len(aiStudioModelOrder) || strings.HasSuffix(baseID, "-tiered") {
				baseDisplay[baseID] = humanizeModelID(baseID)
			} else if _, ok := baseDisplay[baseID]; !ok {
				baseDisplay[baseID] = baseDisplayName(dname, suf)
			}
		} else {
			baseEntries[baseID] = m
			if flagshipRank(baseID) < len(flagshipOrder) || antigravityModelRank(baseID) < len(antigravityModelOrder) || webModelRank(baseID) < len(webModelOrder) || aiStudioModelRank(baseID) < len(aiStudioModelOrder) || strings.HasSuffix(baseID, "-tiered") {
				baseDisplay[baseID] = humanizeModelID(baseID)
			} else if _, hasVariants := variantsByBase[baseID]; !hasVariants {
				baseDisplay[baseID] = baseDisplayName(dname, "")
			}
		}
	}

	if baseSet["gemini-auto-web"] {
		delete(baseSet, "gemini-auto")
	}

	allBaseIDs := make([]string, 0, len(baseSet))
	for id := range baseSet {
		allBaseIDs = append(allBaseIDs, id)
	}
	sort.Slice(allBaseIDs, func(i, j int) bool {
		ri, rj := flagshipRank(allBaseIDs[i]), flagshipRank(allBaseIDs[j])
		if ri != rj {
			return ri < rj
		}
		gi, gj := antigravityModelRank(allBaseIDs[i]), antigravityModelRank(allBaseIDs[j])
		if gi != gj {
			return gi < gj
		}
		wi, wj := webModelRank(allBaseIDs[i]), webModelRank(allBaseIDs[j])
		if wi != wj {
			return wi < wj
		}
		ai, aj := aiStudioModelRank(allBaseIDs[i]), aiStudioModelRank(allBaseIDs[j])
		if ai != aj {
			return ai < aj
		}
		return allBaseIDs[i] < allBaseIDs[j]
	})

	var configs []map[string]any
	grouped := map[string]map[string]any{}
	enumToProxy := map[string]string{}
	usedLabels := map[string]bool{}
	sectionLabels := map[string][]string{
		"Default":                     {},
		"Antigravity":                 {},
		"Web":                         {},
		"Google AI Studio":            {},
		"External AI":                 {},
		"Fast Completion (Unlimited)": {},
		"Image Generation":            {},
	}

	placeholderIdx := 700
	nextPlaceholder := func(realID string) string {
		if exact, ok := exactModelEnums[realID]; ok {
			return exact
		}
		val := fmt.Sprintf("MODEL_PLACEHOLDER_M%d", placeholderIdx)
		placeholderIdx++
		return val
	}
	modelProviders := func(realID string) (string, string) {
		low := strings.ToLower(realID)
		if strings.Contains(low, "claude") {
			return "MODEL_PROVIDER_ANTHROPIC", "API_PROVIDER_ANTHROPIC_VERTEX"
		}
		if strings.Contains(low, "gemini") {
			return "MODEL_PROVIDER_GOOGLE", "API_PROVIDER_GOOGLE_GEMINI"
		}
		return "", ""
	}
	uniqueLabel := func(cand string) string {
		label := strings.TrimSpace(cand)
		if !usedLabels[label] {
			usedLabels[label] = true
			return label
		}
		for i := 2; ; i++ {
			try := fmt.Sprintf("%s (%d)", label, i)
			if !usedLabels[try] {
				usedLabels[try] = true
				return try
			}
		}
	}
	quotaFraction := func(m map[string]any) float64 {
		if q, ok := m["remainingQuota"].(float64); ok {
			return q
		}
		return 1.0
	}

	for _, baseID := range allBaseIDs {
		variants := variantsByBase[baseID]
		baseEntry := baseEntries[baseID]
		dname := baseDisplay[baseID]
		if dname == "" {
			dname = baseID
		}
		tagTitle := ""

		if len(variants) > 0 {
			if isExternalModelEntry(baseID, baseMeta[baseID]) {
				dname = formatExternalLabel(baseID, dname)
			}
			isWeb := isWebModelID(baseID)
			var ordered []thinkingLevel
			for _, tl := range thinkingSuffixOrder {
				if _, ok := variants[tl.suffix]; ok && (isWeb || tl.suffix != "spark") {
					ordered = append(ordered, tl)
				}
			}
			if len(ordered) == 0 {
				for _, tl := range thinkingSuffixOrder {
					if _, ok := variants[tl.suffix]; ok {
						ordered = append(ordered, tl)
					}
				}
			}
			defaultSuf := ordered[0].suffix
			for _, tl := range ordered {
				if tl.suffix == "medium" {
					defaultSuf = "medium"
					break
				}
				if tl.suffix == "high" {
					defaultSuf = "high"
				}
			}
			section := classifySectionWithMeta(baseID, baseMeta[baseID], true)
			supported := make([]map[string]any, 0, len(ordered))
			for _, tl := range ordered {
				supported = append(supported, map[string]any{
					"thinkingSuffix":      tl.suffix,
					"thinkingDisplayName": tl.label,
				})
			}
			grouped[baseID] = map[string]any{
				"displayName":             dname,
				"defaultThinkingSuffix":   defaultSuf,
				"supportedThinkingLevels": supported,
			}
			for _, tl := range ordered {
				m := variants[tl.suffix]
				realID := strings.TrimSpace(fmt.Sprint(m["id"]))
				uiID := baseID + "-" + tl.suffix
				label := uniqueLabel(fmt.Sprintf("%s (%s)", dname, tl.label))
				ph := nextPlaceholder(realID)
				enumToProxy[ph] = realID
				enumToProxy[uiID] = realID
				enumToProxy[label] = realID
				mp, ap := modelProviders(realID)
				cfg := map[string]any{
					"label":              label,
					"modelId":            uiID,
					"modelOrAlias":       map[string]any{"model": ph},
					"disabled":           false,
					"supportsImages":     true,
					"supportsThinking":   true,
					"recommended":        section == "Default",
					"supportedMimeTypes": map[string]any{},
					"quotaInfo":          map[string]any{"remainingFraction": quotaFraction(m)},
				}
				if mp != "" {
					cfg["modelProvider"] = mp
					cfg["apiProvider"] = ap
				}
				if tagTitle != "" {
					cfg["tagTitle"] = tagTitle
				}
				configs = append(configs, cfg)
				sectionLabels[section] = append(sectionLabels[section], label)
			}
		} else if baseEntry != nil {
			realID := strings.TrimSpace(fmt.Sprint(baseEntry["id"]))
			display := dname
			if isExternalModelEntry(realID, baseEntry) {
				display = formatExternalLabel(realID, dname)
			}
			label := uniqueLabel(display)
			ph := nextPlaceholder(realID)
			enumToProxy[ph] = realID
			enumToProxy[realID] = realID
			enumToProxy[label] = realID
			mp, ap := modelProviders(realID)
			supportsThink := strings.Contains(strings.ToLower(realID), "thinking") || strings.Contains(strings.ToLower(realID), "orchestrator")
			if st, ok := baseEntry["supports_thinking"].(bool); ok && st {
				supportsThink = true
			}
			section := classifySectionWithMeta(baseID, baseEntry, false)
			cfg := map[string]any{
				"label":              label,
				"modelId":            realID,
				"modelOrAlias":       map[string]any{"model": ph},
				"disabled":           false,
				"supportsImages":     true,
				"supportsThinking":   supportsThink,
				"recommended":        section == "Default",
				"supportedMimeTypes": map[string]any{},
				"quotaInfo":          map[string]any{"remainingFraction": quotaFraction(baseEntry)},
			}
			if mp != "" {
				cfg["modelProvider"] = mp
				cfg["apiProvider"] = ap
			}
			if tagTitle != "" {
				cfg["tagTitle"] = tagTitle
			}
			configs = append(configs, cfg)
			sectionLabels[section] = append(sectionLabels[section], label)
		}
	}

	var allLabels []string
	for _, sec := range []string{"Default", "Antigravity", "Web", "Google AI Studio", "External AI", "Fast Completion (Unlimited)", "Image Generation"} {
		labels := sectionLabels[sec]
		if len(labels) == 0 {
			continue
		}
		sepLabel := "── " + sec + " ──────────"
		ph := nextPlaceholder("sep-" + sec)
		configs = append(configs, map[string]any{
			"label":        sepLabel,
			"modelId":      "sep-" + strings.ReplaceAll(strings.ToLower(sec), " ", "-"),
			"modelOrAlias": map[string]any{"model": ph},
			"disabled":     true,
			"quotaInfo":    map[string]any{"remainingFraction": 1.0},
		})
		allLabels = append(allLabels, sepLabel)
		allLabels = append(allLabels, labels...)
	}
	var sorts []any
	if len(allLabels) > 0 {
		sorts = []any{map[string]any{
			"name": "Recommended",
			"groups": []any{map[string]any{
				"groupName":   "Models",
				"modelLabels": allLabels,
			}},
		}}
	}
	var orchestrators, executors []string
	orchCandidates := []string{
		"gemini-4-neon",
		"gemini-4-carbon",
		"gemini-4-argon",
		"claude-opus-5-5",
	}
	execCandidates := []string{
		"gemini-helium",
		"gemini-4-hydrogen",
		"gemini-4-neon",
		"claude-sonnet-5-5",
	}
	for _, id := range orchCandidates {
		if baseSet[id] {
			orchestrators = append(orchestrators, id)
		}
	}
	for _, id := range execCandidates {
		if baseSet[id] {
			executors = append(executors, id)
		}
	}
	res := map[string]any{
		"clientModelConfigs": configs,
		"groupedModels":      grouped,
		"clientModelSorts":   sorts,
	}
	var defaultCfg map[string]any
	defaultPriority := []string{
		"gemini-helium-medium",
		"gemini-helium",
		"gemini-4-neon-medium",
		"claude-sonnet-5-5-medium",
	}
	for _, pref := range defaultPriority {
		for _, c := range configs {
			if dis, _ := c["disabled"].(bool); dis {
				continue
			}
			mid, _ := c["modelId"].(string)
			if strings.HasPrefix(mid, "sep-") {
				continue
			}
			if mid == pref {
				defaultCfg = c
				break
			}
		}
		if defaultCfg != nil {
			break
		}
	}
	if defaultCfg == nil {
		for _, c := range configs {
			if dis, _ := c["disabled"].(bool); dis {
				continue
			}
			mid, _ := c["modelId"].(string)
			if strings.HasPrefix(mid, "sep-") {
				continue
			}
			defaultCfg = c
			break
		}
	}
	if defaultCfg != nil && defaultCfg["modelOrAlias"] != nil {
		res["defaultOverrideModelConfig"] = map[string]any{
			"modelOrAlias":      defaultCfg["modelOrAlias"],
			"overrideVersionId": "lite-ls-default-v1",
		}
	}
	if len(orchestrators) > 0 && len(executors) > 0 {
		res["orchestratorModelRoles"] = map[string]any{
			"orchestrators": orchestrators,
			"executors":     executors,
		}
	}
	return res, enumToProxy
}

// buildAvailableModelsResponse builds the protobuf-compatible GetAvailableModels
// response shape expected by main.js (map keyed by modelId + agentModelSorts + tieredModelIds).
func buildAvailableModelsResponse(raw []map[string]any) map[string]any {
	data, _ := buildCascadeModelConfigData(raw)
	cfgs, _ := data["clientModelConfigs"].([]map[string]any)
	modelsMap := make(map[string]any, len(cfgs))
	orderedIDs := make([]string, 0, len(cfgs))
	var flashLiteIDs, flashIDs, proIDs []string

	for _, c := range cfgs {
		if dis, _ := c["disabled"].(bool); dis {
			continue
		}
		mid, _ := c["modelId"].(string)
		if mid == "" || strings.HasPrefix(mid, "sep-") {
			continue
		}
		label, _ := c["label"].(string)
		if label == "" {
			label = mid
		}
		var enumVal any
		if moa, ok := c["modelOrAlias"].(map[string]any); ok {
			enumVal = moa["model"]
		}
		supportsThink, _ := c["supportsThinking"].(bool)
		modelsMap[mid] = map[string]any{
			"displayName":      label,
			"model":            enumVal,
			"disabled":         false,
			"supportsImages":   true,
			"supportsThinking": supportsThink,
		}
		orderedIDs = append(orderedIDs, mid)
		lower := strings.ToLower(mid)
		switch {
		case strings.Contains(lower, "flash-lite") || strings.Contains(lower, "flash_lite"):
			flashLiteIDs = append(flashLiteIDs, mid)
		case strings.Contains(lower, "helium") || strings.Contains(lower, "hydrogen") || strings.Contains(lower, "flash"):
			flashIDs = append(flashIDs, mid)
		case strings.Contains(lower, "neon") || strings.Contains(lower, "carbon") || strings.Contains(lower, "pro") || strings.Contains(lower, "opus"):
			proIDs = append(proIDs, mid)
		}
	}
	if len(flashLiteIDs) == 0 && len(orderedIDs) > 0 {
		flashLiteIDs = []string{orderedIDs[0]}
	}
	if len(flashIDs) == 0 && len(orderedIDs) > 0 {
		flashIDs = []string{orderedIDs[0]}
	}
	if len(proIDs) == 0 && len(orderedIDs) > 0 {
		proIDs = []string{orderedIDs[0]}
	}
	return map[string]any{
		"models": modelsMap,
		"agentModelSorts": []any{
			map[string]any{
				"displayName": "Recommended",
				"groups": []any{
					map[string]any{"modelIds": orderedIDs},
				},
			},
		},
		"tieredModelIds": map[string]any{
			"flashLite": flashLiteIDs,
			"flash":     flashIDs,
			"pro":       proIDs,
		},
	}
}

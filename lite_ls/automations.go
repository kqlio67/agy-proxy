package main

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

const maxAutomationEvents = 100

// AutomationEvent records a lifecycle event for a local scheduled task.
type AutomationEvent struct {
	Kind           string  `json:"kind"`
	Message        string  `json:"message"`
	ConversationID string  `json:"conversationId,omitempty"`
	Timestamp      float64 `json:"timestamp"`
}

// AutomationUserConfig stores user-editable automation settings matching sidecar schemas.
type AutomationUserConfig struct {
	Enabled        bool           `json:"enabled"`
	ProjectID      string         `json:"projectId,omitempty"`
	AllProjects    bool           `json:"allProjects,omitempty"`
	ArgumentValues map[string]any `json:"argumentValues,omitempty"`
}

// Automation represents a persisted local scheduled task / sidecar.
type Automation struct {
	SidecarID          string               `json:"sidecarId"`
	Name               string               `json:"name,omitempty"`
	Cron               string               `json:"cron,omitempty"`
	Timezone           string               `json:"timezone,omitempty"`
	Model              string               `json:"model,omitempty"`
	ReuseConversation  bool                 `json:"reuseConversation,omitempty"`
	Prompt             string               `json:"prompt,omitempty"`
	Status             string               `json:"status"`
	LastError          string               `json:"lastError,omitempty"`
	LastRunAt          float64              `json:"lastRunAt,omitempty"`
	LastConversationID string               `json:"lastConversationId,omitempty"`
	CreatedAt          float64              `json:"createdAt"`
	UpdatedAt          float64              `json:"updatedAt"`
	Config             map[string]any       `json:"config"`
	UserConfig         AutomationUserConfig `json:"userConfig"`
	Events             []AutomationEvent    `json:"events,omitempty"`
}

type persistedAutomations struct {
	Automations map[string]*Automation `json:"automations"`
}

// AutomationManager provides CRUD, JSON persistence, and cron execution for local automations.
type AutomationManager struct {
	mu              sync.Mutex
	path            string
	items           map[string]*Automation
	running         map[string]bool
	lastFiredMinute map[string]string
	runner          func(ctx context.Context, a Automation) (string, error)
	onChange        func()
}

// DefaultAutomationsPath returns ~/.config/agy-proxy/lite_ls_go_automations.json.
func DefaultAutomationsPath() string {
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		home = os.Getenv("HOME")
	}
	if home == "" {
		return ""
	}
	return filepath.Join(home, ".config", "agy-proxy", "lite_ls_go_automations.json")
}

// NewAutomationManager creates an AutomationManager backed by the JSON file at path.
func NewAutomationManager(path string) *AutomationManager {
	am := &AutomationManager{
		path:            path,
		items:           make(map[string]*Automation),
		running:         make(map[string]bool),
		lastFiredMinute: make(map[string]string),
	}
	am.loadLocked()
	return am
}

var (
	defaultAutomationOnce sync.Once
	defaultAutomationInst *AutomationManager
)

func getDefaultAutomationManager() *AutomationManager {
	defaultAutomationOnce.Do(func() {
		defaultAutomationInst = NewAutomationManager(DefaultAutomationsPath())
	})
	return defaultAutomationInst
}

// ListAutomations returns all automations from the default manager.
func ListAutomations() []Automation {
	return getDefaultAutomationManager().ListAutomations()
}

// CreateAutomation creates and persists a new automation in the default manager.
func CreateAutomation(a Automation) (Automation, error) {
	return getDefaultAutomationManager().CreateAutomation(a)
}

// UpdateAutomation updates fields of an existing automation in the default manager.
func UpdateAutomation(id string, patch map[string]any) (Automation, error) {
	return getDefaultAutomationManager().UpdateAutomation(id, patch)
}

// DeleteAutomation deletes an automation by ID from the default manager.
func DeleteAutomation(id string) bool {
	return getDefaultAutomationManager().DeleteAutomation(id)
}

// ToggleAutomation enables or disables an automation in the default manager.
func ToggleAutomation(id string, enabled bool) (Automation, error) {
	return getDefaultAutomationManager().ToggleAutomation(id, enabled)
}

// RunAutomationNow executes an automation immediately via the default manager.
func RunAutomationNow(ctx context.Context, id string) (Automation, error) {
	return getDefaultAutomationManager().RunAutomationNow(ctx, id)
}

// SetRunner registers an optional callback executed when an automation runs.
func (am *AutomationManager) SetRunner(fn func(ctx context.Context, a Automation) (string, error)) {
	am.mu.Lock()
	am.runner = fn
	am.mu.Unlock()
}

// SetOnChange registers a callback invoked after any mutation (outside am.mu).
func (am *AutomationManager) SetOnChange(fn func()) {
	am.mu.Lock()
	am.onChange = fn
	am.mu.Unlock()
}

func (am *AutomationManager) emitChange() {
	am.mu.Lock()
	fn := am.onChange
	am.mu.Unlock()
	if fn != nil {
		fn()
	}
}

func (am *AutomationManager) loadLocked() {
	if strings.TrimSpace(am.path) == "" {
		return
	}
	raw, err := os.ReadFile(am.path)
	if err != nil {
		return
	}
	var data persistedAutomations
	if err := json.Unmarshal(raw, &data); err != nil {
		return
	}
	if data.Automations != nil {
		for id, a := range data.Automations {
			if a == nil {
				continue
			}
			if a.SidecarID == "" {
				a.SidecarID = id
			}
			normalizeAutomationFields(a)
			am.items[id] = a
		}
	}
}

func (am *AutomationManager) saveLocked() error {
	if strings.TrimSpace(am.path) == "" {
		return nil
	}
	if err := os.MkdirAll(filepath.Dir(am.path), 0o755); err != nil {
		return err
	}
	payload := persistedAutomations{Automations: am.items}
	raw, err := json.MarshalIndent(payload, "", "  ")
	if err != nil {
		return err
	}
	tmp := am.path + ".tmp"
	if err := os.WriteFile(tmp, raw, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, am.path)
}

func nowUnixFloat() float64 {
	return float64(time.Now().UnixNano()) / 1e9
}

func newAutomationID() string {
	b := make([]byte, 6)
	_, _ = rand.Read(b)
	return "auto-" + hex.EncodeToString(b)
}

func cloneAutomation(a *Automation) Automation {
	cp := *a
	if a.Config != nil {
		cp.Config = make(map[string]any, len(a.Config))
		for k, v := range a.Config {
			cp.Config[k] = v
		}
	} else {
		cp.Config = map[string]any{}
	}
	if a.UserConfig.ArgumentValues != nil {
		cp.UserConfig.ArgumentValues = make(map[string]any, len(a.UserConfig.ArgumentValues))
		for k, v := range a.UserConfig.ArgumentValues {
			cp.UserConfig.ArgumentValues[k] = v
		}
	}
	if len(a.Events) > 0 {
		cp.Events = append([]AutomationEvent(nil), a.Events...)
	}
	return cp
}

func appendAutomationEvent(a *Automation, kind, message, conversationID string) {
	a.Events = append(a.Events, AutomationEvent{
		Kind:           kind,
		Message:        message,
		ConversationID: conversationID,
		Timestamp:      nowUnixFloat(),
	})
	if len(a.Events) > maxAutomationEvents {
		a.Events = append([]AutomationEvent(nil), a.Events[len(a.Events)-maxAutomationEvents:]...)
	}
}

func extractCronFromConfig(cfg map[string]any) string {
	if cfg == nil {
		return ""
	}
	checkMap := func(m map[string]any) string {
		for _, key := range []string{"cronExpression", "cron", "schedule"} {
			val, ok := m[key]
			if !ok || val == nil {
				continue
			}
			switch t := val.(type) {
			case string:
				s := strings.TrimSpace(t)
				if len(strings.Fields(s)) == 5 {
					return s
				}
			case map[string]any:
				for _, ik := range []string{"cronExpression", "cron", "expression"} {
					if s, ok := t[ik].(string); ok {
						s = strings.TrimSpace(s)
						if len(strings.Fields(s)) == 5 {
							return s
						}
					}
				}
			}
		}
		return ""
	}
	if expr := checkMap(cfg); expr != "" {
		return expr
	}
	if sched, ok := cfg["scheduledTask"].(map[string]any); ok {
		return checkMap(sched)
	}
	return ""
}

func extractPromptFromConfig(cfg map[string]any, sidecarID string) string {
	if cfg != nil {
		for _, key := range []string{"prompt", "instruction", "command"} {
			if s, ok := cfg[key].(string); ok && strings.TrimSpace(s) != "" {
				return strings.TrimSpace(s)
			}
		}
		if sched, ok := cfg["scheduledTask"].(map[string]any); ok {
			for _, key := range []string{"prompt", "instruction"} {
				if s, ok := sched[key].(string); ok && strings.TrimSpace(s) != "" {
					return strings.TrimSpace(s)
				}
			}
		}
		for _, key := range []string{"displayName", "description"} {
			if s, ok := cfg[key].(string); ok && strings.TrimSpace(s) != "" {
				return "Run scheduled automation: " + strings.TrimSpace(s)
			}
		}
	}
	return "Run scheduled automation: " + sidecarID
}

func parseScheduleArgs(cfg map[string]any) (cronExpr, tz, model, prompt string, reuseConv bool, hasArgs bool) {
	if cfg == nil {
		return "", "", "", "", false, false
	}
	rawArgs, ok := cfg["args"]
	if !ok || rawArgs == nil {
		return "", "", "", "", false, false
	}
	var args []string
	switch v := rawArgs.(type) {
	case []string:
		args = v
	case []any:
		args = make([]string, 0, len(v))
		for _, item := range v {
			if s, ok := item.(string); ok {
				args = append(args, s)
			} else if item != nil {
				args = append(args, fmt.Sprint(item))
			}
		}
	default:
		return "", "", "", "", false, false
	}
	if len(args) == 0 {
		return "", "", "", "", false, false
	}
	hasArgs = true

	// args[0]: optional "CRON_TZ=<tz> " or "TZ=<tz> " prefix followed by 5-field cron expression
	sched := strings.TrimSpace(args[0])
	if strings.HasPrefix(sched, "CRON_TZ=") || strings.HasPrefix(sched, "TZ=") {
		if sp := strings.IndexAny(sched, " \t"); sp > 0 {
			prefix := sched[:sp]
			if _, tzVal, found := strings.Cut(prefix, "="); found {
				tz = strings.TrimSpace(tzVal)
			}
			sched = strings.TrimSpace(sched[sp+1:])
		}
	}
	if len(strings.Fields(sched)) == 5 {
		cronExpr = sched
	}

	// Remaining args before "--" carry flags; everything after "--" is the prompt.
	sepIdx := -1
	for i := 1; i < len(args); i++ {
		if args[i] == "--" {
			sepIdx = i
			break
		}
		tok := strings.TrimSpace(args[i])
		switch {
		case tok == "--reuse-conversation":
			reuseConv = true
		case strings.HasPrefix(tok, "--model="):
			model = strings.TrimSpace(strings.TrimPrefix(tok, "--model="))
		case strings.HasPrefix(tok, "-model="):
			model = strings.TrimSpace(strings.TrimPrefix(tok, "-model="))
		case (tok == "--model" || tok == "-model") && i+1 < len(args):
			i++
			model = strings.TrimSpace(args[i])
		}
	}
	if sepIdx >= 0 && sepIdx+1 < len(args) {
		prompt = strings.TrimSpace(strings.Join(args[sepIdx+1:], " "))
	}
	return cronExpr, tz, model, prompt, reuseConv, hasArgs
}

func toSidecarStatusInfo(a Automation) map[string]any {
	status := "SIDECAR_STATUS_RUNNING"
	if !a.UserConfig.Enabled || strings.EqualFold(a.Status, "STOPPED") {
		status = "SIDECAR_STATUS_STOPPED"
	} else if strings.EqualFold(a.Status, "ERRORED") {
		status = "SIDECAR_STATUS_ERRORED"
	}
	cfgClone := make(map[string]any, len(a.Config))
	for k, v := range a.Config {
		cfgClone[k] = v
	}
	// Ensure main.js sees mode:{case:"builtin",value:"schedule"} when builtin is set.
	if b, ok := cfgClone["builtin"].(string); ok && b != "" {
		if _, hasMode := cfgClone["mode"]; !hasMode {
			cfgClone["mode"] = map[string]any{"case": "builtin", "value": b}
		}
	}
	uc := map[string]any{
		"enabled":     a.UserConfig.Enabled,
		"allProjects": a.UserConfig.AllProjects,
	}
	if a.UserConfig.ProjectID != "" {
		uc["projectId"] = a.UserConfig.ProjectID
	}
	if a.UserConfig.ArgumentValues != nil {
		uc["argumentValues"] = a.UserConfig.ArgumentValues
	}
	out := map[string]any{
		"sidecarId":   a.SidecarID,
		"status":      status,
		"startTimeMs": int64(a.CreatedAt * 1000),
		"config":      cfgClone,
		"userConfig":  uc,
	}
	if a.LastError != "" {
		out["lastError"] = a.LastError
	}
	return out
}

// SidecarStatusInfos returns all automations formatted as protobuf SidecarStatusInfo objects.
func (am *AutomationManager) SidecarStatusInfos() []map[string]any {
	list := am.ListAutomations()
	out := make([]map[string]any, 0, len(list))
	for _, a := range list {
		out = append(out, toSidecarStatusInfo(a))
	}
	return out
}

func normalizeAutomationFields(a *Automation) {
	if a.Config == nil {
		a.Config = map[string]any{}
	}
	if cronExpr, tz, model, prompt, reuseConv, hasArgs := parseScheduleArgs(a.Config); hasArgs {
		if cronExpr != "" {
			a.Cron = cronExpr
		}
		if tz != "" {
			a.Timezone = tz
		}
		if model != "" {
			a.Model = model
		}
		if prompt != "" {
			a.Prompt = prompt
		}
		a.ReuseConversation = reuseConv
	}
	if a.Cron == "" {
		a.Cron = extractCronFromConfig(a.Config)
	} else if _, ok := a.Config["cronExpression"]; !ok {
		a.Config["cronExpression"] = a.Cron
	}
	if a.Prompt == "" {
		a.Prompt = extractPromptFromConfig(a.Config, a.SidecarID)
	} else if _, ok := a.Config["prompt"]; !ok {
		a.Config["prompt"] = a.Prompt
	}
	if a.Name == "" {
		if dn, ok := a.Config["displayName"].(string); ok && strings.TrimSpace(dn) != "" {
			a.Name = strings.TrimSpace(dn)
		} else {
			a.Name = a.SidecarID
		}
	} else if _, ok := a.Config["displayName"]; !ok {
		a.Config["displayName"] = a.Name
	}
	if a.Status == "" {
		if a.UserConfig.Enabled {
			a.Status = "IDLE"
		} else {
			a.Status = "STOPPED"
		}
	}
}

// ListAutomations returns a sorted snapshot of all persisted automations.
func (am *AutomationManager) ListAutomations() []Automation {
	am.mu.Lock()
	defer am.mu.Unlock()
	out := make([]Automation, 0, len(am.items))
	for _, a := range am.items {
		out = append(out, cloneAutomation(a))
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].CreatedAt != out[j].CreatedAt {
			return out[i].CreatedAt < out[j].CreatedAt
		}
		return out[i].SidecarID < out[j].SidecarID
	})
	return out
}

// GetAutomation retrieves a single automation by ID.
func (am *AutomationManager) GetAutomation(id string) (Automation, bool) {
	id = strings.TrimSpace(id)
	am.mu.Lock()
	defer am.mu.Unlock()
	a, ok := am.items[id]
	if !ok {
		return Automation{}, false
	}
	return cloneAutomation(a), true
}

// CreateAutomation creates and persists a new automation.
func (am *AutomationManager) CreateAutomation(a Automation) (Automation, error) {
	am.mu.Lock()
	defer am.mu.Unlock()

	id := strings.TrimSpace(a.SidecarID)
	if id == "" {
		id = newAutomationID()
	}
	if _, exists := am.items[id]; exists {
		return Automation{}, fmt.Errorf("automation %q already exists", id)
	}
	now := nowUnixFloat()
	rec := a
	rec.SidecarID = id
	if rec.Config == nil {
		rec.Config = map[string]any{}
	}
	if !rec.UserConfig.Enabled && rec.Status == "" {
		rec.UserConfig.Enabled = true
	}
	rec.CreatedAt = now
	rec.UpdatedAt = now
	normalizeAutomationFields(&rec)
	appendAutomationEvent(&rec, "created", "Automation created", "")
	am.items[id] = &rec
	if err := am.saveLocked(); err != nil {
		return Automation{}, err
	}
	out := cloneAutomation(&rec)
	fn := am.onChange
	am.mu.Unlock()
	if fn != nil {
		fn()
	}
	am.mu.Lock()
	return out, nil
}

// UpdateAutomation patches an existing automation and persists the updated state.
func (am *AutomationManager) UpdateAutomation(id string, patch map[string]any) (Automation, error) {
	id = strings.TrimSpace(id)
	if id == "" {
		return Automation{}, errors.New("missing automation id")
	}
	am.mu.Lock()
	defer am.mu.Unlock()

	a, ok := am.items[id]
	if !ok {
		return Automation{}, fmt.Errorf("automation %q not found", id)
	}
	if patch != nil {
		if name, ok := patch["name"].(string); ok {
			a.Name = strings.TrimSpace(name)
			a.Config["displayName"] = a.Name
		}
		if cron, ok := patch["cron"].(string); ok {
			a.Cron = strings.TrimSpace(cron)
			a.Config["cronExpression"] = a.Cron
		}
		if prompt, ok := patch["prompt"].(string); ok {
			a.Prompt = strings.TrimSpace(prompt)
			a.Config["prompt"] = a.Prompt
		}
		if cfg, ok := patch["config"].(map[string]any); ok {
			if a.Config == nil {
				a.Config = map[string]any{}
			}
			for k, v := range cfg {
				a.Config[k] = v
			}
			if expr := extractCronFromConfig(a.Config); expr != "" {
				a.Cron = expr
			}
			if p := extractPromptFromConfig(a.Config, a.SidecarID); p != "" {
				a.Prompt = p
			}
		}
		if pid, ok := patch["projectId"].(string); ok {
			a.UserConfig.ProjectID = strings.TrimSpace(pid)
		}
		if ap, ok := patch["allProjects"].(bool); ok {
			a.UserConfig.AllProjects = ap
		}
		if av, ok := patch["argumentValues"].(map[string]any); ok {
			a.UserConfig.ArgumentValues = av
		}
		if en, ok := patch["enabled"].(bool); ok {
			a.UserConfig.Enabled = en
			if en {
				a.Status = "IDLE"
			} else {
				a.Status = "STOPPED"
			}
		}
	}
	a.UpdatedAt = nowUnixFloat()
	normalizeAutomationFields(a)
	appendAutomationEvent(a, "updated", "Automation updated", "")
	if err := am.saveLocked(); err != nil {
		return Automation{}, err
	}
	out := cloneAutomation(a)
	fn := am.onChange
	am.mu.Unlock()
	if fn != nil {
		fn()
	}
	am.mu.Lock()
	return out, nil
}

// DeleteAutomation deletes an automation by ID and persists the change.
func (am *AutomationManager) DeleteAutomation(id string) bool {
	id = strings.TrimSpace(id)
	am.mu.Lock()
	if _, ok := am.items[id]; !ok {
		am.mu.Unlock()
		return false
	}
	delete(am.items, id)
	delete(am.running, id)
	delete(am.lastFiredMinute, id)
	_ = am.saveLocked()
	fn := am.onChange
	am.mu.Unlock()
	if fn != nil {
		fn()
	}
	return true
}

// ToggleAutomation enables or disables an automation and persists its state.
func (am *AutomationManager) ToggleAutomation(id string, enabled bool) (Automation, error) {
	id = strings.TrimSpace(id)
	am.mu.Lock()
	a, ok := am.items[id]
	if !ok {
		am.mu.Unlock()
		return Automation{}, fmt.Errorf("automation %q not found", id)
	}
	a.UserConfig.Enabled = enabled
	if enabled {
		a.Status = "IDLE"
		appendAutomationEvent(a, "enabled", "Automation enabled", "")
	} else {
		a.Status = "STOPPED"
		appendAutomationEvent(a, "disabled", "Automation disabled", "")
	}
	a.UpdatedAt = nowUnixFloat()
	if err := am.saveLocked(); err != nil {
		am.mu.Unlock()
		return Automation{}, err
	}
	out := cloneAutomation(a)
	fn := am.onChange
	am.mu.Unlock()
	if fn != nil {
		fn()
	}
	return out, nil
}

// RunAutomationNow executes an automation immediately, recording status and lifecycle events.
func (am *AutomationManager) RunAutomationNow(ctx context.Context, id string) (Automation, error) {
	id = strings.TrimSpace(id)
	am.mu.Lock()
	a, ok := am.items[id]
	if !ok {
		am.mu.Unlock()
		return Automation{}, fmt.Errorf("automation %q not found", id)
	}
	if am.running[id] {
		cp := cloneAutomation(a)
		am.mu.Unlock()
		return cp, fmt.Errorf("automation %q is already running", id)
	}
	am.running[id] = true
	a.Status = "RUNNING"
	a.LastError = ""
	a.UpdatedAt = nowUnixFloat()
	prompt := a.Prompt
	if len(prompt) > 160 {
		prompt = prompt[:160]
	}
	appendAutomationEvent(a, "started", "Triggered (manual): "+prompt, "")
	runner := am.runner
	snap := cloneAutomation(a)
	_ = am.saveLocked()
	am.mu.Unlock()
	am.emitChange()

	var (
		convID string
		runErr error
	)
	if runner != nil {
		convID, runErr = runner(ctx, snap)
	}

	am.mu.Lock()
	delete(am.running, id)
	a, ok = am.items[id]
	if !ok {
		am.mu.Unlock()
		return snap, runErr
	}
	a.LastRunAt = nowUnixFloat()
	a.UpdatedAt = a.LastRunAt
	if runErr != nil {
		a.Status = "ERRORED"
		a.LastError = runErr.Error()
		appendAutomationEvent(a, "error", runErr.Error(), convID)
	} else {
		a.Status = "IDLE"
		a.LastError = ""
		if convID != "" {
			a.LastConversationID = convID
		}
		appendAutomationEvent(a, "completed", "Run completed", convID)
	}
	_ = am.saveLocked()
	out := cloneAutomation(a)
	am.mu.Unlock()
	am.emitChange()
	return out, runErr
}

// GetAutomationEvents returns a copy of lifecycle events for an automation.
func (am *AutomationManager) GetAutomationEvents(id string) []AutomationEvent {
	id = strings.TrimSpace(id)
	am.mu.Lock()
	defer am.mu.Unlock()
	a, ok := am.items[id]
	if !ok || len(a.Events) == 0 {
		return []AutomationEvent{}
	}
	return append([]AutomationEvent(nil), a.Events...)
}

// StartScheduler launches a lightweight background cron loop that stops when ctx is cancelled.
func (am *AutomationManager) StartScheduler(ctx context.Context) {
	go func() {
		ticker := time.NewTicker(20 * time.Second)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case now := <-ticker.C:
				am.mu.Lock()
				var due []string
				for id, a := range am.items {
					if !a.UserConfig.Enabled || a.Cron == "" || am.running[id] {
						continue
					}
					loc := time.Local
					if tz := strings.TrimSpace(a.Timezone); tz != "" {
						if loaded, err := time.LoadLocation(tz); err == nil {
							loc = loaded
						}
					}
					localNow := now.In(loc)
					minuteKey := localNow.Format("2006-01-02 15:04")
					if am.lastFiredMinute[id] == minuteKey {
						continue
					}
					if CronMatches(a.Cron, localNow) {
						am.lastFiredMinute[id] = minuteKey
						due = append(due, id)
					}
				}
				am.mu.Unlock()
				for _, id := range due {
					go func(sid string) {
						_, _ = am.RunAutomationNow(ctx, sid)
					}(id)
				}
			}
		}
	}()
}

// HandleManageSidecar dispatches LanguageServerService ManageSidecar RPC actions.
func (am *AutomationManager) HandleManageSidecar(ctx context.Context, body map[string]any) map[string]any {
	id := strings.TrimSpace(fmt.Sprint(body["sidecarId"]))
	if id == "" || id == "<nil>" {
		return map[string]any{"ok": false, "error": "Missing sidecarId"}
	}
	rawAction := body["action"]
	action := ""
	switch v := rawAction.(type) {
	case float64:
		action = strconv.Itoa(int(v))
	case int:
		action = strconv.Itoa(v)
	case string:
		action = strings.TrimSpace(v)
	}

	switch action {
	case "5", "SIDECAR_ACTION_CREATE":
		cfg, _ := body["config"].(map[string]any)
		pid, _ := body["projectId"].(string)
		a, err := am.CreateAutomation(Automation{
			SidecarID: id,
			Config:    cfg,
			UserConfig: AutomationUserConfig{
				Enabled:   true,
				ProjectID: pid,
			},
		})
		if err != nil {
			// Upsert behavior matches the Python sidecar manager.
			a, err = am.UpdateAutomation(id, map[string]any{"config": cfg, "enabled": true, "projectId": pid})
			if err != nil {
				return map[string]any{"ok": false, "error": err.Error()}
			}
		}
		return map[string]any{"sidecar": toSidecarStatusInfo(a)}
	case "7", "SIDECAR_ACTION_UPDATE":
		cfg, _ := body["config"].(map[string]any)
		a, err := am.UpdateAutomation(id, map[string]any{"config": cfg})
		if err != nil {
			return map[string]any{"ok": false, "error": err.Error()}
		}
		return map[string]any{"sidecar": toSidecarStatusInfo(a)}
	case "1", "SIDECAR_ACTION_DISABLE":
		a, err := am.ToggleAutomation(id, false)
		if err != nil {
			return map[string]any{"ok": false, "error": err.Error()}
		}
		return map[string]any{"sidecar": toSidecarStatusInfo(a)}
	case "2", "SIDECAR_ACTION_ENABLE":
		a, err := am.ToggleAutomation(id, true)
		if err != nil {
			return map[string]any{"ok": false, "error": err.Error()}
		}
		return map[string]any{"sidecar": toSidecarStatusInfo(a)}
	case "3", "SIDECAR_ACTION_DELETE":
		deleted := am.DeleteAutomation(id)
		return map[string]any{"deleted": deleted, "sidecarId": id}
	case "4", "SIDECAR_ACTION_RESTART":
		a, err := am.UpdateAutomation(id, map[string]any{"enabled": true})
		if err != nil {
			return map[string]any{"ok": false, "error": err.Error()}
		}
		return map[string]any{"ok": true, "sidecarId": id, "sidecar": toSidecarStatusInfo(a)}
	case "6", "SIDECAR_ACTION_SET_PROJECT":
		pid, _ := body["projectId"].(string)
		a, err := am.UpdateAutomation(id, map[string]any{"projectId": pid})
		if err != nil {
			return map[string]any{"ok": false, "error": err.Error()}
		}
		return map[string]any{"sidecar": toSidecarStatusInfo(a)}
	case "8", "SIDECAR_ACTION_SET_ALL_PROJECTS":
		ap, _ := body["allProjects"].(bool)
		a, err := am.UpdateAutomation(id, map[string]any{"allProjects": ap})
		if err != nil {
			return map[string]any{"ok": false, "error": err.Error()}
		}
		return map[string]any{"sidecar": toSidecarStatusInfo(a)}
	case "9", "SIDECAR_ACTION_UPDATE_ARGS":
		vals, _ := body["argumentValues"].(map[string]any)
		a, err := am.UpdateAutomation(id, map[string]any{"argumentValues": vals})
		if err != nil {
			return map[string]any{"ok": false, "error": err.Error()}
		}
		return map[string]any{"sidecar": toSidecarStatusInfo(a)}
	case "10", "SIDECAR_ACTION_RUN_NOW":
		a, err := am.RunAutomationNow(ctx, id)
		if err != nil {
			return map[string]any{"ok": false, "sidecarId": id, "error": err.Error(), "sidecar": toSidecarStatusInfo(a)}
		}
		return map[string]any{"ok": true, "sidecarId": id, "sidecar": toSidecarStatusInfo(a)}
	default:
		return map[string]any{"ok": false, "error": fmt.Sprintf("Unsupported action: %v", rawAction)}
	}
}

func cronFieldMatches(expr string, value int) bool {
	expr = strings.TrimSpace(expr)
	if expr == "*" {
		return true
	}
	for _, part := range strings.Split(expr, ",") {
		part = strings.TrimSpace(part)
		if part == "" {
			continue
		}
		if strings.HasPrefix(part, "*/") {
			step, err := strconv.Atoi(strings.TrimSpace(part[2:]))
			if err == nil && step > 0 && value%step == 0 {
				return true
			}
			continue
		}
		if loStr, hiStr, ok := strings.Cut(part, "-"); ok {
			lo, err1 := strconv.Atoi(strings.TrimSpace(loStr))
			hi, err2 := strconv.Atoi(strings.TrimSpace(hiStr))
			if err1 == nil && err2 == nil && value >= lo && value <= hi {
				return true
			}
			continue
		}
		if exact, err := strconv.Atoi(part); err == nil && value == exact {
			return true
		}
	}
	return false
}

// CronMatches checks whether a standard 5-field cron expression matches t.
func CronMatches(expr string, t time.Time) bool {
	fields := strings.Fields(expr)
	if len(fields) != 5 {
		return false
	}
	minute, hour, dom, month, dow := fields[0], fields[1], fields[2], fields[3], fields[4]
	cronDow := int(t.Weekday()) // Go: Sunday=0 .. Saturday=6
	return cronFieldMatches(minute, t.Minute()) &&
		cronFieldMatches(hour, t.Hour()) &&
		cronFieldMatches(dom, t.Day()) &&
		cronFieldMatches(month, int(t.Month())) &&
		(cronFieldMatches(dow, cronDow) || (cronDow == 0 && cronFieldMatches(dow, 7)))
}

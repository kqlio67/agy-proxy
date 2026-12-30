package main

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

type pluginAccount struct {
	Provider  string `json:"provider"`
	Name      string `json:"name"`
	Label     string `json:"label,omitempty"`
	Identity  string `json:"identity,omitempty"`
	Token     string `json:"token,omitempty"`
	ExpiresAt string `json:"expiresAt,omitempty"`
	IsDefault bool   `json:"isDefault,omitempty"`
	Connected bool   `json:"connected"`
}

type pluginPermissionGrant struct {
	PluginID  string   `json:"pluginId"`
	Scopes    []string `json:"scopes"`
	GrantedAt string   `json:"grantedAt"`
}

type pluginAuthStore struct {
	Accounts    []pluginAccount         `json:"accounts"`
	Permissions []pluginPermissionGrant `json:"permissions"`
}

type pluginAuthManager struct {
	path string

	mu    sync.RWMutex
	store pluginAuthStore
}

func newPluginAuthManager() *pluginAuthManager {
	p := ""
	if home := strings.TrimSpace(os.Getenv("HOME")); home != "" {
		p = filepath.Join(home, ".config", "agy-proxy", "lite_ls_plugin_auth.json")
	}
	pm := &pluginAuthManager{
		path: p,
		store: pluginAuthStore{
			Accounts:    []pluginAccount{},
			Permissions: []pluginPermissionGrant{},
		},
	}
	pm.load()
	return pm
}

func (pm *pluginAuthManager) load() {
	if pm.path == "" {
		return
	}
	b, err := os.ReadFile(pm.path)
	if err != nil {
		return
	}
	var st pluginAuthStore
	if json.Unmarshal(b, &st) == nil {
		if st.Accounts == nil {
			st.Accounts = []pluginAccount{}
		}
		if st.Permissions == nil {
			st.Permissions = []pluginPermissionGrant{}
		}
		pm.mu.Lock()
		pm.store = st
		pm.mu.Unlock()
	}
}

func (pm *pluginAuthManager) saveLocked() {
	if pm.path == "" {
		return
	}
	_ = os.MkdirAll(filepath.Dir(pm.path), 0o700)
	b, err := json.MarshalIndent(pm.store, "", "  ")
	if err != nil {
		return
	}
	_ = os.WriteFile(pm.path, b, 0o600)
}

func (pm *pluginAuthManager) listProviders() []map[string]any {
	pm.mu.RLock()
	defer pm.mu.RUnlock()
	grouped := map[string][]map[string]any{}
	for _, acc := range pm.store.Accounts {
		grouped[acc.Provider] = append(grouped[acc.Provider], map[string]any{
			"name":      acc.Name,
			"label":     acc.Label,
			"identity":  acc.Identity,
			"connected": acc.Connected,
			"isDefault": acc.IsDefault,
			"expiresAt": acc.ExpiresAt,
		})
	}
	out := make([]map[string]any, 0, len(grouped))
	for prov, accs := range grouped {
		out = append(out, map[string]any{
			"provider": prov,
			"accounts": accs,
		})
	}
	return out
}

func (pm *pluginAuthManager) upsertAccount(acc pluginAccount) {
	acc.Provider = strings.TrimSpace(acc.Provider)
	acc.Name = strings.TrimSpace(acc.Name)
	if acc.Provider == "" || acc.Name == "" {
		return
	}
	acc.Connected = true
	pm.mu.Lock()
	defer pm.mu.Unlock()
	found := false
	for i := range pm.store.Accounts {
		if pm.store.Accounts[i].Provider == acc.Provider && pm.store.Accounts[i].Name == acc.Name {
			pm.store.Accounts[i] = acc
			found = true
			break
		}
	}
	if !found {
		pm.store.Accounts = append(pm.store.Accounts, acc)
	}
	pm.saveLocked()
}

func (pm *pluginAuthManager) listPermissions() []pluginPermissionGrant {
	pm.mu.RLock()
	defer pm.mu.RUnlock()
	return append([]pluginPermissionGrant(nil), pm.store.Permissions...)
}

func (pm *pluginAuthManager) grantPermission(pluginID string, scopes []string) pluginPermissionGrant {
	g := pluginPermissionGrant{
		PluginID:  strings.TrimSpace(pluginID),
		Scopes:    scopes,
		GrantedAt: time.Now().UTC().Format(time.RFC3339),
	}
	pm.mu.Lock()
	defer pm.mu.Unlock()
	found := false
	for i := range pm.store.Permissions {
		if pm.store.Permissions[i].PluginID == g.PluginID {
			pm.store.Permissions[i] = g
			found = true
			break
		}
	}
	if !found {
		pm.store.Permissions = append(pm.store.Permissions, g)
	}
	pm.saveLocked()
	return g
}

func pluginAuthToolSchemas() []map[string]any {
	return []map[string]any{
		{
			"type": "function",
			"function": map[string]any{
				"name":        "list_plugin_accounts",
				"description": "List connected plugin OAuth providers and accounts.",
				"parameters":  map[string]any{"type": "object", "properties": map[string]any{}},
			},
		},
	}
}

func (pm *pluginAuthManager) handleAuthHTTP(w http.ResponseWriter, r *http.Request) {
	switch r.Method {
	case http.MethodGet:
		writeJSON(w, http.StatusOK, map[string]any{"providers": pm.listProviders()})
	case http.MethodPost:
		var acc pluginAccount
		if err := json.NewDecoder(r.Body).Decode(&acc); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		pm.upsertAccount(acc)
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "providers": pm.listProviders()})
	default:
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
	}
}

func (pm *pluginAuthManager) handlePermissionsHTTP(w http.ResponseWriter, r *http.Request) {
	switch r.Method {
	case http.MethodGet:
		writeJSON(w, http.StatusOK, map[string]any{"grants": pm.listPermissions()})
	case http.MethodPost:
		var body struct {
			PluginID string   `json:"pluginId"`
			Scopes   []string `json:"scopes"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		g := pm.grantPermission(body.PluginID, body.Scopes)
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "grant": g})
	default:
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
	}
}

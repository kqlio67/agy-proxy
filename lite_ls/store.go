package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"sync"
)

type persistedState struct {
	PromptCfg          PromptConfig                `json:"promptConfig"`
	AppState           map[string]any              `json:"appState"`
	UserConfig         map[string]any              `json:"userConfig,omitempty"`
	MendelOv           map[string]any              `json:"mendelOverrides"`
	Trajs              map[string]*trajRec         `json:"trajectories"`
	McpServers         []mcpServerConfig           `json:"mcpServers"`
	Memories           map[string]NativeMemoryRecord `json:"memories,omitempty"`
	Agents             map[string]LocalAgentRecord   `json:"agents,omitempty"`
	Tasks              map[string]LocalTaskRecord    `json:"tasks,omitempty"`
	ClientStorage      map[string]any              `json:"clientStorage,omitempty"`
	CustomMarketplaces []CustomMarketplaceConfig   `json:"customMarketplaces,omitempty"`
	Projects           map[string]map[string]any   `json:"projects,omitempty"`
	DeletedTrajIDs     []string                    `json:"deletedTrajIds,omitempty"`
	GeminiAPIKey       string                      `json:"geminiApiKey,omitempty"`
}

func defaultStatePath() string {
	if custom := strings.TrimSpace(os.Getenv("LITE_LS_STATE_FILE")); custom != "" {
		return custom
	}
	home := os.Getenv("HOME")
	if home == "" {
		return ""
	}
	return filepath.Join(home, ".config", "agy-proxy", "lite_ls_go_state.json")
}

type diskStore struct {
	path string
	mu   sync.Mutex
}

func newDiskStore(path string) *diskStore {
	return &diskStore{path: path}
}

func (ds *diskStore) load() *persistedState {
	if ds.path == "" {
		return nil
	}
	ds.mu.Lock()
	defer ds.mu.Unlock()
	b, err := os.ReadFile(ds.path)
	if err != nil {
		return nil
	}
	var st persistedState
	if err := json.Unmarshal(b, &st); err != nil {
		return nil
	}
	return &st
}

func (ds *diskStore) save(st persistedState) error {
	b, err := json.MarshalIndent(st, "", "  ")
	if err != nil {
		return err
	}
	return ds.saveBytes(b)
}

func (ds *diskStore) saveBytes(b []byte) error {
	if ds.path == "" {
		return nil
	}
	ds.mu.Lock()
	defer ds.mu.Unlock()
	if err := os.MkdirAll(filepath.Dir(ds.path), 0o755); err != nil {
		return err
	}
	tmp := ds.path + ".tmp"
	if err := os.WriteFile(tmp, b, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, ds.path)
}

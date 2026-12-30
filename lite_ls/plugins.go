package main

import (
	"archive/zip"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
)

const (
	pluginStateFileName       = ".lite_ls_state.json"
	pluginMetaFileName        = ".lite_ls_meta.json"
	pluginMaxArchiveBytes     = 64 * 1024 * 1024 // 64 MiB download limit
	pluginMaxExtractedBytes   = 128 * 1024 * 1024
	pluginMaxReadmeBytes      = 16000
	aicodeMarketplaceBase     = "https://aicode.googleapis.com"
	aicodeSearchExtPath       = "/v1alpha/remote:searchExtensions?catalogs=antigravity-plugins-official&catalogs=antigravity-plugins-partners&order=ENABLED_USERS&pageSize=100"
	aicodeListPluginsPath     = "/v1alpha/remote:listPlugins?returnToApp=antigravity"
	gstaticOfficialCatalogURL = "https://www.gstatic.com/antigravity/plugins/marketplace.json"
	gstaticPartnersCatalogURL = "https://www.gstatic.com/antigravity/plugins-partners/marketplace.json"
)

// PluginSkill describes a SKILL.md entry bundled inside a local plugin.
type PluginSkill struct {
	Name string `json:"name"`
	Path string `json:"path"`
	URI  string `json:"uri"`
}

// PluginInfo represents an installed local plugin.
type PluginInfo struct {
	Name             string            `json:"name"`
	ID               string            `json:"id"`
	DisplayName      string            `json:"displayName"`
	Description      string            `json:"description"`
	Version          string            `json:"version"`
	Logo             string            `json:"logo"`
	Path             string            `json:"path"`
	InstallDir       string            `json:"installDir"`
	PluginPath       string            `json:"pluginPath"`
	Marketplace      string            `json:"marketplace"`
	Enabled          bool              `json:"enabled"`
	InstalledFrom    map[string]string `json:"installedFrom"`
	Author           map[string]string `json:"author,omitempty"`
	SuggestedPrompts []string          `json:"suggestedPrompts,omitempty"`
	HomepageURL      string            `json:"homepageUrl,omitempty"`
	RepositoryURL    string            `json:"repositoryUrl,omitempty"`
	Readme           string            `json:"readme,omitempty"`
	Skills           []PluginSkill     `json:"skills,omitempty"`
}

// MarketplaceItem represents a plugin entry returned by SearchMarketplace.
type MarketplaceItem struct {
	ID               string            `json:"id"`
	DisplayName      string            `json:"displayName"`
	Description      string            `json:"description"`
	Version          string            `json:"version"`
	Logo             string            `json:"logo"`
	HomepageURL      string            `json:"homepageUrl,omitempty"`
	RepositoryURL    string            `json:"repositoryUrl,omitempty"`
	Marketplace      string            `json:"marketplace"`
	Plugin           map[string]string `json:"plugin"`
	EnabledUserCount string            `json:"enabledUserCount,omitempty"`
	InstallCount     string            `json:"installCount,omitempty"`
	Installed        bool              `json:"installed"`
	AuthRequired     bool              `json:"authRequired,omitempty"`
	Author           map[string]string `json:"author,omitempty"`
	Keywords         []string          `json:"keywords,omitempty"`
}

// MarketplaceGroup groups marketplace items by catalog tier.
type MarketplaceGroup struct {
	ID            string   `json:"id"`
	DisplayName   string   `json:"displayName"`
	Description   string   `json:"description"`
	MemberIDs     []string `json:"memberIds"`
	NextPageToken string   `json:"nextPageToken"`
}

// MarketplaceBundle represents a curated collection of plugins.
type MarketplaceBundle struct {
	ID          string   `json:"id"`
	DisplayName string   `json:"displayName"`
	Description string   `json:"description"`
	MemberIDs   []string `json:"memberIds"`
	Tags        []string `json:"tags,omitempty"`
}

// MarketplaceSearchResult is returned by SearchMarketplace.
type MarketplaceSearchResult struct {
	Customizations []MarketplaceItem   `json:"customizations"`
	Groups         []MarketplaceGroup  `json:"groups"`
	Bundles        []MarketplaceBundle `json:"bundles"`
	NextPageToken  string              `json:"nextPageToken"`
}

// InstallPluginResult reports the outcome of InstallPlugin.
type InstallPluginResult struct {
	Success    bool        `json:"success"`
	Message    string      `json:"message"`
	InstallDir string      `json:"installDir"`
	Plugin     *PluginInfo `json:"plugin,omitempty"`
}

type pluginStateFile struct {
	Enabled map[string]bool `json:"enabled"`
}

// PluginManager manages local plugins under ~/.config/agy-proxy/plugins (plus ~/.gemini/config/plugins) and marketplace queries.
type PluginManager struct {
	mu           sync.Mutex
	pluginsDir   string
	extraDirs    []string
	cacheTTL     time.Duration
	catalogCache []MarketplaceItem
	catalogTS    time.Time
	httpClient   *http.Client
}

// DefaultGeminiPluginsDir returns ~/.gemini/config/plugins.
func DefaultGeminiPluginsDir() string {
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		home = os.Getenv("HOME")
	}
	if home == "" {
		return ""
	}
	return filepath.Join(home, ".gemini", "config", "plugins")
}

// DefaultPluginsDir returns ~/.config/agy-proxy/plugins.
func DefaultPluginsDir() string {
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		home = os.Getenv("HOME")
	}
	if home == "" {
		return ""
	}
	return filepath.Join(home, ".config", "agy-proxy", "plugins")
}

// NewPluginManager creates a PluginManager rooted at pluginsDir.
func NewPluginManager(pluginsDir string) *PluginManager {
	if strings.TrimSpace(pluginsDir) == "" {
		pluginsDir = DefaultPluginsDir()
	}
	pm := &PluginManager{
		pluginsDir: pluginsDir,
		cacheTTL:   5 * time.Minute,
		httpClient: &http.Client{Timeout: 30 * time.Second},
	}
	if pluginsDir == DefaultPluginsDir() {
		if geminiDir := DefaultGeminiPluginsDir(); geminiDir != "" && geminiDir != pluginsDir {
			pm.extraDirs = append(pm.extraDirs, geminiDir)
		}
	}
	return pm
}

var (
	defaultPluginOnce sync.Once
	defaultPluginInst *PluginManager
)

func getDefaultPluginManager() *PluginManager {
	defaultPluginOnce.Do(func() {
		defaultPluginInst = NewPluginManager(DefaultPluginsDir())
	})
	return defaultPluginInst
}

// GetAllPlugins lists all locally installed plugins from the default plugin directory.
func GetAllPlugins() []PluginInfo {
	return getDefaultPluginManager().GetAllPlugins()
}

// InstallPlugin installs a plugin into the default plugin directory.
func InstallPlugin(ctx context.Context, req map[string]any) InstallPluginResult {
	return getDefaultPluginManager().InstallPlugin(ctx, req)
}

// TogglePlugin enables or disables a locally installed plugin in the default manager.
func TogglePlugin(id string, enabled bool) (PluginInfo, error) {
	return getDefaultPluginManager().TogglePlugin(id, enabled)
}

// DeletePlugin removes a locally installed plugin from the default manager.
func DeletePlugin(id string) bool {
	return getDefaultPluginManager().DeletePlugin(id)
}

// SearchMarketplace searches the marketplace catalog (with local/offline fallback).
func SearchMarketplace(ctx context.Context, query string, groupID string) MarketplaceSearchResult {
	return getDefaultPluginManager().SearchMarketplace(ctx, query, groupID)
}

// GetMarketplaceBundles returns curated plugin bundles from the default manager.
func GetMarketplaceBundles(ctx context.Context) []MarketplaceBundle {
	return getDefaultPluginManager().GetMarketplaceBundles(ctx)
}

func (pm *PluginManager) statePath() string {
	return filepath.Join(pm.pluginsDir, pluginStateFileName)
}

func (pm *PluginManager) loadStateLocked() pluginStateFile {
	st := pluginStateFile{Enabled: make(map[string]bool)}
	raw, err := os.ReadFile(pm.statePath())
	if err != nil {
		return st
	}
	var parsed pluginStateFile
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return st
	}
	if parsed.Enabled != nil {
		st.Enabled = parsed.Enabled
	}
	return st
}

func (pm *PluginManager) saveStateLocked(st pluginStateFile) error {
	if err := os.MkdirAll(pm.pluginsDir, 0o755); err != nil {
		return err
	}
	raw, err := json.MarshalIndent(st, "", "  ")
	if err != nil {
		return err
	}
	tmp := pm.statePath() + ".tmp"
	if err := os.WriteFile(tmp, raw, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, pm.statePath())
}

func sanitizePluginName(raw string) string {
	var b strings.Builder
	for _, r := range strings.TrimSpace(raw) {
		if (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') || r == '-' || r == '_' {
			b.WriteRune(r)
		}
	}
	out := b.String()
	if out == "" {
		return "plugin"
	}
	return out
}

func isWithinDir(root, candidate string) bool {
	absRoot, err1 := filepath.Abs(root)
	absCand, err2 := filepath.Abs(candidate)
	if err1 != nil || err2 != nil {
		return false
	}
	if absCand == absRoot {
		return false
	}
	return strings.HasPrefix(absCand, absRoot+string(filepath.Separator))
}

func readPluginInfoFromDir(entryPath, entryName string, enabledMap map[string]bool) PluginInfo {
	meta := map[string]any{}
	// Load fallback manifests first, then Antigravity-specific manifest so it wins.
	manifestCandidates := []string{
		".codex-plugin/plugin.json",
		".claude-plugin/plugin.json",
		"plugin.json",
		pluginMetaFileName,
		".antigravity-plugin/plugin.json",
	}
	for _, fname := range manifestCandidates {
		raw, err := os.ReadFile(filepath.Join(entryPath, filepath.FromSlash(fname)))
		if err != nil {
			continue
		}
		var loaded map[string]any
		if json.Unmarshal(raw, &loaded) == nil {
			for k, v := range loaded {
				if v == nil {
					continue
				}
				if s, ok := v.(string); ok && strings.TrimSpace(s) == "" {
					continue
				}
				meta[k] = v
			}
		}
	}
	strMeta := func(keys ...string) string {
		for _, k := range keys {
			if s, ok := meta[k].(string); ok && strings.TrimSpace(s) != "" {
				return strings.TrimSpace(s)
			}
		}
		return ""
	}
	name := strMeta("name")
	if name == "" {
		name = entryName
	}
	id := strMeta("id")
	if id == "" {
		id = name
	}
	catalog := strMeta("catalog", "marketplace")
	if catalog == "" {
		if prefix, _, ok := strings.Cut(id, "/"); ok {
			catalog = prefix
		} else {
			catalog = "antigravity-plugins-official"
		}
	}
	displayName := strMeta("displayName")
	if displayName == "" {
		displayName = name
	}
	enabled := true
	if v, ok := enabledMap[name]; ok {
		enabled = v
	} else if v, ok := enabledMap[id]; ok {
		enabled = v
	} else if v, ok := enabledMap[entryName]; ok {
		enabled = v
	}

	info := PluginInfo{
		Name:          name,
		ID:            id,
		DisplayName:   displayName,
		Description:   strMeta("description"),
		Version:       strMeta("version"),
		Logo:          strMeta("logo", "logoUrl"),
		Path:          entryPath,
		InstallDir:    entryPath,
		PluginPath:    entryPath,
		Marketplace:   catalog,
		Enabled:       enabled,
		InstalledFrom: map[string]string{"id": id, "marketplace": catalog},
		HomepageURL:   strMeta("homepage", "homepageUrl"),
		RepositoryURL: strMeta("repository", "repositoryUrl"),
	}
	if author, ok := meta["author"].(map[string]any); ok {
		am := make(map[string]string)
		for k, v := range author {
			if s, ok := v.(string); ok && s != "" {
				am[k] = s
			}
		}
		if len(am) > 0 {
			info.Author = am
		}
	}
	if prompts, ok := meta["suggestedPrompts"].([]any); ok {
		for _, p := range prompts {
			if s, ok := p.(string); ok && s != "" {
				info.SuggestedPrompts = append(info.SuggestedPrompts, s)
			}
		}
	}
	if readmeRaw, err := os.ReadFile(filepath.Join(entryPath, "README.md")); err == nil {
		if len(readmeRaw) > pluginMaxReadmeBytes {
			readmeRaw = readmeRaw[:pluginMaxReadmeBytes]
		}
		info.Readme = string(readmeRaw)
	}
	skillsDir := filepath.Join(entryPath, "skills")
	if entries, err := os.ReadDir(skillsDir); err == nil {
		for _, se := range entries {
			if !se.IsDir() {
				continue
			}
			skillMD := filepath.Join(skillsDir, se.Name(), "SKILL.md")
			if fi, err := os.Stat(skillMD); err == nil && !fi.IsDir() {
				u := url.URL{Scheme: "file", Path: filepath.ToSlash(skillMD)}
				info.Skills = append(info.Skills, PluginSkill{
					Name: se.Name(),
					Path: skillMD,
					URI:  u.String(),
				})
			}
		}
		sort.Slice(info.Skills, func(i, j int) bool {
			return info.Skills[i].Name < info.Skills[j].Name
		})
	}
	return info
}

// GetAllPlugins scans pluginsDir and returns all installed plugins with persisted enabled states.
func (pm *PluginManager) GetAllPlugins() []PluginInfo {
	pm.mu.Lock()
	defer pm.mu.Unlock()
	return pm.listPluginsLocked()
}

// AllSkills returns skills discovered from enabled plugins and ~/.gemini/config/skills.
func (pm *PluginManager) AllSkills() []PluginSkill {
	seen := make(map[string]bool)
	out := make([]PluginSkill, 0)
	if pm != nil {
		for _, p := range pm.GetAllPlugins() {
			if !p.Enabled {
				continue
			}
			for _, sk := range p.Skills {
				if sk.Name == "" || seen[sk.Name] {
					continue
				}
				seen[sk.Name] = true
				out = append(out, sk)
			}
		}
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		home = os.Getenv("HOME")
	}
	if home != "" {
		skillsDir := filepath.Join(home, ".gemini", "config", "skills")
		if entries, err := os.ReadDir(skillsDir); err == nil {
			for _, se := range entries {
				if !se.IsDir() || strings.HasPrefix(se.Name(), ".") || seen[se.Name()] {
					continue
				}
				skillMD := filepath.Join(skillsDir, se.Name(), "SKILL.md")
				if fi, err := os.Stat(skillMD); err == nil && !fi.IsDir() {
					u := url.URL{Scheme: "file", Path: filepath.ToSlash(skillMD)}
					seen[se.Name()] = true
					out = append(out, PluginSkill{
						Name: se.Name(),
						Path: skillMD,
						URI:  u.String(),
					})
				}
			}
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	return out
}

func (pm *PluginManager) listPluginsLocked() []PluginInfo {
	dirs := make([]string, 0, 1+len(pm.extraDirs))
	dirs = append(dirs, pm.pluginsDir)
	dirs = append(dirs, pm.extraDirs...)

	st := pm.loadStateLocked()
	seen := make(map[string]bool)
	out := make([]PluginInfo, 0)
	for _, dir := range dirs {
		entries, err := os.ReadDir(dir)
		if err != nil {
			continue
		}
		for _, e := range entries {
			if !e.IsDir() || strings.HasPrefix(e.Name(), ".") {
				continue
			}
			entryPath := filepath.Join(dir, e.Name())
			info := readPluginInfoFromDir(entryPath, e.Name(), st.Enabled)
			if seen[info.Name] || (info.ID != "" && seen[info.ID]) {
				continue
			}
			seen[info.Name] = true
			if info.ID != "" {
				seen[info.ID] = true
			}
			out = append(out, info)
		}
	}
	sort.Slice(out, func(i, j int) bool {
		return out[i].Name < out[j].Name
	})
	return out
}

// GetPlugin finds a single installed plugin by name, ID, directory name, or install path.
func (pm *PluginManager) GetPlugin(id string) (PluginInfo, bool) {
	id = strings.TrimSpace(id)
	if id == "" {
		return PluginInfo{}, false
	}
	for _, p := range pm.GetAllPlugins() {
		if p.Name == id || p.ID == id || p.InstallDir == id || filepath.Base(p.InstallDir) == id {
			return p, true
		}
	}
	return PluginInfo{}, false
}

// TogglePlugin enables or disables an installed plugin and persists the state.
func (pm *PluginManager) TogglePlugin(id string, enabled bool) (PluginInfo, error) {
	id = strings.TrimSpace(id)
	if id == "" {
		return PluginInfo{}, errors.New("missing plugin id")
	}
	pm.mu.Lock()
	defer pm.mu.Unlock()

	plugins := pm.listPluginsLocked()
	var matched *PluginInfo
	for i := range plugins {
		p := &plugins[i]
		if p.Name == id || p.ID == id || p.InstallDir == id || filepath.Base(p.InstallDir) == id {
			matched = p
			break
		}
	}
	if matched == nil {
		return PluginInfo{}, fmt.Errorf("plugin %q not found", id)
	}
	st := pm.loadStateLocked()
	st.Enabled[matched.Name] = enabled
	st.Enabled[matched.ID] = enabled
	st.Enabled[filepath.Base(matched.InstallDir)] = enabled
	if err := pm.saveStateLocked(st); err != nil {
		return PluginInfo{}, err
	}
	matched.Enabled = enabled
	return *matched, nil
}

// DeletePlugin deletes a plugin directory safely inside pluginsDir.
func (pm *PluginManager) DeletePlugin(id string) bool {
	raw := strings.TrimSpace(id)
	if raw == "" {
		return false
	}
	pm.mu.Lock()
	defer pm.mu.Unlock()

	var target string
	if filepath.IsAbs(raw) || strings.ContainsRune(raw, filepath.Separator) {
		target = filepath.Clean(raw)
	} else {
		target = filepath.Join(pm.pluginsDir, raw)
	}
	if !isWithinDir(pm.pluginsDir, target) {
		return false
	}
	fi, err := os.Stat(target)
	if err != nil || !fi.IsDir() {
		return false
	}
	if err := os.RemoveAll(target); err != nil {
		return false
	}
	st := pm.loadStateLocked()
	base := filepath.Base(target)
	delete(st.Enabled, base)
	delete(st.Enabled, raw)
	_ = pm.saveStateLocked(st)
	return true
}

func extractZipSafely(rawZip []byte, targetDir string) error {
	zr, err := zip.NewReader(bytes.NewReader(rawZip), int64(len(rawZip)))
	if err != nil {
		return err
	}
	absTarget, err := filepath.Abs(targetDir)
	if err != nil {
		return err
	}
	var totalExtracted int64
	for _, f := range zr.File {
		cleanName := filepath.Clean(f.Name)
		if cleanName == "." || filepath.IsAbs(cleanName) || strings.HasPrefix(cleanName, "..") {
			continue
		}
		dest := filepath.Join(absTarget, cleanName)
		if !strings.HasPrefix(dest, absTarget+string(filepath.Separator)) {
			continue
		}
		if f.FileInfo().IsDir() {
			if err := os.MkdirAll(dest, 0o755); err != nil {
				return err
			}
			continue
		}
		if err := os.MkdirAll(filepath.Dir(dest), 0o755); err != nil {
			return err
		}
		rc, err := f.Open()
		if err != nil {
			return err
		}
		remaining := pluginMaxExtractedBytes - totalExtracted
		if remaining <= 0 {
			_ = rc.Close()
			return errors.New("plugin archive exceeds maximum extracted size")
		}
		data, err := io.ReadAll(io.LimitReader(rc, remaining+1))
		_ = rc.Close()
		if err != nil {
			return err
		}
		if int64(len(data)) > remaining {
			return errors.New("plugin archive exceeds maximum extracted size")
		}
		totalExtracted += int64(len(data))
		mode := f.Mode()
		if mode == 0 {
			mode = 0o644
		}
		if err := os.WriteFile(dest, data, mode&0o755); err != nil {
			return err
		}
	}
	return nil
}

func copyDirRecursive(src, dst string) error {
	return filepath.WalkDir(src, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(src, p)
		if err != nil {
			return err
		}
		target := filepath.Join(dst, rel)
		if d.IsDir() {
			return os.MkdirAll(target, 0o755)
		}
		if d.Type()&fs.ModeSymlink != 0 {
			return nil
		}
		data, err := os.ReadFile(p)
		if err != nil {
			return err
		}
		info, err := d.Info()
		mode := os.FileMode(0o644)
		if err == nil {
			mode = info.Mode() & 0o755
		}
		return os.WriteFile(target, data, mode)
	})
}

func (pm *PluginManager) downloadArchive(ctx context.Context, archiveURL, expectedSHA string) ([]byte, error) {
	parsed, err := url.Parse(archiveURL)
	if err != nil || (parsed.Scheme != "http" && parsed.Scheme != "https") {
		return nil, fmt.Errorf("unsupported archive URL scheme: %s", archiveURL)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, archiveURL, nil)
	if err != nil {
		return nil, err
	}
	resp, err := pm.httpClient.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, fmt.Errorf("download returned HTTP %d", resp.StatusCode)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, pluginMaxArchiveBytes+1))
	if err != nil {
		return nil, err
	}
	if len(raw) > pluginMaxArchiveBytes {
		return nil, errors.New("plugin archive exceeds maximum download size")
	}
	if expectedSHA = strings.ToLower(strings.TrimSpace(expectedSHA)); expectedSHA != "" {
		sum := sha256.Sum256(raw)
		if hex.EncodeToString(sum[:]) != expectedSHA {
			return nil, errors.New("SHA-256 verification failed")
		}
	}
	return raw, nil
}

// InstallPlugin installs a plugin from localPath (dir/zip), archiveUrl, or a marketplace item ID.
func (pm *PluginManager) InstallPlugin(ctx context.Context, req map[string]any) InstallPluginResult {
	strVal := func(keys ...string) string {
		for _, k := range keys {
			if s, ok := req[k].(string); ok && strings.TrimSpace(s) != "" {
				return strings.TrimSpace(s)
			}
		}
		return ""
	}

	cid := strVal("id", "pluginId", "customizationId")
	localPath := strVal("localPath", "sourcePath")
	archiveURL := strVal("archiveUrl")
	expectedSHA := strVal("archiveSha256", "sha256")
	displayName := strVal("displayName")
	description := strVal("description")
	version := strVal("version")
	logo := strVal("logo", "logoUrl")
	catalog := strVal("marketplace", "catalog")

	if localPath == "" && archiveURL == "" && cid != "" {
		items := pm.fetchCatalog(ctx, false)
		for _, it := range items {
			if it.ID == cid || it.Plugin["pluginId"] == cid {
				archiveURL = it.Plugin["archiveUrl"]
				if expectedSHA == "" {
					expectedSHA = it.Plugin["archiveSha256"]
				}
				if displayName == "" {
					displayName = it.DisplayName
				}
				if description == "" {
					description = it.Description
				}
				if version == "" {
					version = it.Version
				}
				if logo == "" {
					logo = it.Logo
				}
				if catalog == "" {
					catalog = it.Marketplace
				}
				if it.Plugin["pluginId"] != "" {
					cid = it.ID
				}
				break
			}
		}
	}

	if localPath == "" && archiveURL == "" {
		if cid == "" {
			return InstallPluginResult{Success: false, Message: "Missing plugin id, localPath, or archiveUrl"}
		}
		return InstallPluginResult{Success: false, Message: fmt.Sprintf("Plugin not found in marketplace: %s", cid)}
	}

	rawName := strVal("name")
	if rawName == "" {
		if cid != "" {
			parts := strings.Split(cid, "/")
			rawName = parts[len(parts)-1]
		} else if localPath != "" {
			base := filepath.Base(localPath)
			rawName = strings.TrimSuffix(base, ".zip")
		}
	}
	safeName := sanitizePluginName(rawName)
	targetDir := filepath.Join(pm.pluginsDir, safeName)
	if !isWithinDir(pm.pluginsDir, targetDir) {
		return InstallPluginResult{Success: false, Message: "Invalid plugin target directory"}
	}

	var zipBytes []byte
	var copyFromDir string
	if localPath != "" {
		fi, err := os.Stat(localPath)
		if err != nil {
			return InstallPluginResult{Success: false, Message: fmt.Sprintf("Source path error: %v", err)}
		}
		if fi.IsDir() {
			copyFromDir = localPath
		} else {
			b, err := os.ReadFile(localPath)
			if err != nil {
				return InstallPluginResult{Success: false, Message: fmt.Sprintf("Failed to read archive: %v", err)}
			}
			zipBytes = b
		}
	} else {
		b, err := pm.downloadArchive(ctx, archiveURL, expectedSHA)
		if err != nil {
			return InstallPluginResult{Success: false, Message: fmt.Sprintf("Download failed: %v", err)}
		}
		zipBytes = b
	}

	pm.mu.Lock()
	defer pm.mu.Unlock()

	if err := os.MkdirAll(pm.pluginsDir, 0o755); err != nil {
		return InstallPluginResult{Success: false, Message: fmt.Sprintf("Failed to create plugins dir: %v", err)}
	}
	_ = os.RemoveAll(targetDir)
	if err := os.MkdirAll(targetDir, 0o755); err != nil {
		return InstallPluginResult{Success: false, Message: fmt.Sprintf("Failed to prepare target dir: %v", err)}
	}

	if copyFromDir != "" {
		if err := copyDirRecursive(copyFromDir, targetDir); err != nil {
			_ = os.RemoveAll(targetDir)
			return InstallPluginResult{Success: false, Message: fmt.Sprintf("Copy failed: %v", err)}
		}
	} else {
		if err := extractZipSafely(zipBytes, targetDir); err != nil {
			_ = os.RemoveAll(targetDir)
			return InstallPluginResult{Success: false, Message: fmt.Sprintf("Extract failed: %v", err)}
		}
	}

	if cid == "" {
		cid = safeName
	}
	if displayName == "" {
		displayName = safeName
	}
	meta := map[string]any{
		"id":          cid,
		"name":        safeName,
		"displayName": displayName,
		"description": description,
		"version":     version,
		"logo":        logo,
		"catalog":     catalog,
	}
	if metaRaw, err := json.MarshalIndent(meta, "", "  "); err == nil {
		_ = os.WriteFile(filepath.Join(targetDir, pluginMetaFileName), metaRaw, 0o644)
	}

	st := pm.loadStateLocked()
	st.Enabled[safeName] = true
	st.Enabled[cid] = true
	_ = pm.saveStateLocked(st)

	info := readPluginInfoFromDir(targetDir, safeName, st.Enabled)
	return InstallPluginResult{
		Success:    true,
		Message:    "Installed " + safeName,
		InstallDir: targetDir,
		Plugin:     &info,
	}
}

func (pm *PluginManager) fetchCatalog(ctx context.Context, forceRefresh bool) []MarketplaceItem {
	pm.mu.Lock()
	if !forceRefresh && len(pm.catalogCache) > 0 && time.Since(pm.catalogTS) < pm.cacheTTL {
		cp := append([]MarketplaceItem(nil), pm.catalogCache...)
		pm.mu.Unlock()
		return cp
	}
	pm.mu.Unlock()

	var items []MarketplaceItem
	// Query authenticated remote marketplace when an explicit access token is supplied.
	token := strings.TrimSpace(os.Getenv("LITE_LS_ACCESS_TOKEN"))
	if token != "" {
		items = pm.fetchRemoteExtensions(ctx, token)
		if len(items) == 0 {
			items = pm.fetchRemotePlugins(ctx, token)
		}
	}
	// Load public Google Antigravity official + partners catalogs from gstatic.com (no token needed).
	if len(items) == 0 {
		items = pm.fetchGstaticCatalogs(ctx)
	}
	if len(items) > 0 {
		// Merge any locally installed plugins that aren't in the remote catalog.
		seen := make(map[string]bool, len(items))
		for _, it := range items {
			seen[it.ID] = true
			if pid := it.Plugin["pluginId"]; pid != "" {
				seen[pid] = true
			}
		}
		for _, loc := range pm.localCatalogItems() {
			if !seen[loc.ID] && !seen[loc.Plugin["pluginId"]] {
				items = append(items, loc)
			}
		}
		pm.mu.Lock()
		pm.catalogCache = append([]MarketplaceItem(nil), items...)
		pm.catalogTS = time.Now()
		pm.mu.Unlock()
		return items
	}

	pm.mu.Lock()
	cached := append([]MarketplaceItem(nil), pm.catalogCache...)
	pm.mu.Unlock()
	if len(cached) > 0 {
		return cached
	}
	return pm.localCatalogItems()
}

func (pm *PluginManager) fetchGstaticCatalogs(ctx context.Context) []MarketplaceItem {
	type catalogSpec struct {
		url     string
		catalog string
	}
	specs := []catalogSpec{
		{url: gstaticOfficialCatalogURL, catalog: "antigravity-plugins-official"},
		{url: gstaticPartnersCatalogURL, catalog: "antigravity-plugins-partners"},
	}
	var out []MarketplaceItem
	seen := make(map[string]bool)
	for _, spec := range specs {
		items := pm.fetchSingleGstaticCatalog(ctx, spec.url, spec.catalog)
		for _, it := range items {
			if seen[it.ID] {
				continue
			}
			seen[it.ID] = true
			out = append(out, it)
		}
	}
	return out
}

func (pm *PluginManager) fetchSingleGstaticCatalog(ctx context.Context, catalogURL, defaultCatalog string) []MarketplaceItem {
	reqCtx, cancel := context.WithTimeout(ctx, 12*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(reqCtx, http.MethodGet, catalogURL, nil)
	if err != nil {
		return nil
	}
	req.Header.Set("Accept", "application/json")
	resp, err := pm.httpClient.Do(req)
	if err != nil {
		return nil
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil
	}
	var payload struct {
		Name    string           `json:"name"`
		Plugins []map[string]any `json:"plugins"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 8*1024*1024)).Decode(&payload); err != nil {
		return nil
	}
	catalog := strings.TrimSpace(payload.Name)
	if catalog == "" {
		catalog = defaultCatalog
	}
	out := make([]MarketplaceItem, 0, len(payload.Plugins))
	for _, p := range payload.Plugins {
		pluginID := strFromMap(p, "name")
		if pluginID == "" {
			continue
		}
		id := strFromMap(p, "id")
		if id == "" {
			id = catalog + "/" + pluginID
		}
		displayName := strFromMap(p, "displayName")
		if displayName == "" {
			displayName = pluginID
		}
		src, _ := p["source"].(map[string]any)
		archiveURL := strFromMap(src, "url")
		archiveSHA := strFromMap(src, "sha256")
		item := MarketplaceItem{
			ID:            id,
			DisplayName:   displayName,
			Description:   strFromMap(p, "description"),
			Version:       strFromMap(p, "version"),
			Logo:          strFromMap(p, "logo"),
			HomepageURL:   strFromMap(p, "homepage"),
			RepositoryURL: strFromMap(p, "repository"),
			Marketplace:   catalog,
			Plugin: map[string]string{
				"pluginId":      pluginID,
				"archiveUrl":    archiveURL,
				"archiveSha256": archiveSHA,
			},
		}
		if author, ok := p["author"].(map[string]any); ok {
			am := make(map[string]string)
			for k, v := range author {
				if s := strings.TrimSpace(fmt.Sprint(v)); s != "" && s != "<nil>" {
					am[k] = s
				}
			}
			if len(am) > 0 {
				item.Author = am
			}
		}
		if kws, ok := p["keywords"].([]any); ok {
			for _, kw := range kws {
				if s, ok := kw.(string); ok && s != "" {
					item.Keywords = append(item.Keywords, s)
				}
			}
		}
		out = append(out, item)
	}
	return out
}

func (pm *PluginManager) fetchRemoteExtensions(ctx context.Context, token string) []MarketplaceItem {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, aicodeMarketplaceBase+aicodeSearchExtPath, nil)
	if err != nil {
		return nil
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("X-Aicode-Account-Track", "consumer")
	req.Header.Set("Accept", "application/json")
	resp, err := pm.httpClient.Do(req)
	if err != nil {
		return nil
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil
	}
	var payload struct {
		Extensions []map[string]any `json:"extensions"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil {
		return nil
	}
	out := make([]MarketplaceItem, 0, len(payload.Extensions))
	for _, ext := range payload.Extensions {
		details, _ := ext["details"].(map[string]any)
		metrics, _ := ext["metrics"].(map[string]any)
		pluginID := fmt.Sprint(ext["name"])
		id := fmt.Sprint(ext["id"])
		displayName := fmt.Sprint(details["displayName"])
		if displayName == "" || displayName == "<nil>" {
			displayName = pluginID
		}
		item := MarketplaceItem{
			ID:               id,
			DisplayName:      displayName,
			Description:      strFromMap(details, "description"),
			Version:          strFromMap(details, "version"),
			Logo:             strFromMap(details, "logoUrl"),
			HomepageURL:      strFromMap(details, "homepageUrl"),
			RepositoryURL:    strFromMap(details, "repositoryUrl"),
			Marketplace:      strFromMap(ext, "catalog"),
			EnabledUserCount: strFromMap(metrics, "enabledUserCount"),
			InstallCount:     strFromMap(metrics, "installCount"),
			Plugin: map[string]string{
				"pluginId":      pluginID,
				"archiveUrl":    strFromMap(details, "archiveUrl"),
				"archiveSha256": strFromMap(details, "archiveSha256"),
			},
		}
		if an := strFromMap(details, "authorName"); an != "" {
			item.Author = map[string]string{"name": an}
			if au := strFromMap(details, "authorUrl"); au != "" {
				item.Author["url"] = au
			}
		}
		if kws, ok := details["keywords"].([]any); ok {
			for _, kw := range kws {
				if s, ok := kw.(string); ok && s != "" {
					item.Keywords = append(item.Keywords, s)
				}
			}
		}
		out = append(out, item)
	}
	return out
}

func (pm *PluginManager) fetchRemotePlugins(ctx context.Context, token string) []MarketplaceItem {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, aicodeMarketplaceBase+aicodeListPluginsPath, nil)
	if err != nil {
		return nil
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("X-Aicode-Account-Track", "consumer")
	req.Header.Set("Accept", "application/json")
	resp, err := pm.httpClient.Do(req)
	if err != nil {
		return nil
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil
	}
	var payload struct {
		Plugins []map[string]any `json:"plugins"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil {
		return nil
	}
	out := make([]MarketplaceItem, 0, len(payload.Plugins))
	for _, p := range payload.Plugins {
		pluginID := strFromMap(p, "pluginId")
		cid := strFromMap(p, "catalogId")
		if cid == "" {
			cid = pluginID
		}
		catalog := "antigravity-plugins-official"
		if prefix, _, ok := strings.Cut(cid, "/"); ok {
			catalog = prefix
		}
		displayName := strFromMap(p, "displayName")
		if displayName == "" {
			displayName = pluginID
		}
		installed, _ := p["remoteInstalled"].(bool)
		authReq, _ := p["authRequired"].(bool)
		out = append(out, MarketplaceItem{
			ID:           cid,
			DisplayName:  displayName,
			Description:  strFromMap(p, "description"),
			Version:      strFromMap(p, "version"),
			Logo:         strFromMap(p, "logoUri"),
			Marketplace:  catalog,
			Installed:    installed,
			AuthRequired: authReq,
			Plugin: map[string]string{
				"pluginId":  pluginID,
				"bundleUri": strFromMap(p, "bundleUri"),
			},
		})
	}
	return out
}

func (pm *PluginManager) localCatalogItems() []MarketplaceItem {
	installed := pm.GetAllPlugins()
	out := make([]MarketplaceItem, 0, len(installed))
	for _, p := range installed {
		out = append(out, MarketplaceItem{
			ID:            p.ID,
			DisplayName:   p.DisplayName,
			Description:   p.Description,
			Version:       p.Version,
			Logo:          p.Logo,
			HomepageURL:   p.HomepageURL,
			RepositoryURL: p.RepositoryURL,
			Marketplace:   p.Marketplace,
			Installed:     true,
			Author:        p.Author,
			Plugin: map[string]string{
				"pluginId": p.Name,
			},
		})
	}
	return out
}

func strFromMap(m map[string]any, key string) string {
	if m == nil {
		return ""
	}
	v, ok := m[key]
	if !ok || v == nil {
		return ""
	}
	s := strings.TrimSpace(fmt.Sprint(v))
	if s == "<nil>" {
		return ""
	}
	return s
}

func buildMarketplaceGroups(items []MarketplaceItem) []MarketplaceGroup {
	var officialIDs, partnerIDs, otherIDs []string
	for _, it := range items {
		switch it.Marketplace {
		case "antigravity-plugins-official":
			officialIDs = append(officialIDs, it.ID)
		case "antigravity-plugins-partners":
			partnerIDs = append(partnerIDs, it.ID)
		default:
			otherIDs = append(otherIDs, it.ID)
		}
	}
	var groups []MarketplaceGroup
	if len(officialIDs) > 0 {
		groups = append(groups, MarketplaceGroup{
			ID:          "official",
			DisplayName: "Official",
			Description: "Official Antigravity plugins",
			MemberIDs:   officialIDs,
		})
	}
	if len(partnerIDs) > 0 {
		groups = append(groups, MarketplaceGroup{
			ID:          "partners",
			DisplayName: "Partners",
			Description: "Partner plugins and integrations",
			MemberIDs:   partnerIDs,
		})
	}
	if len(otherIDs) > 0 {
		groups = append(groups, MarketplaceGroup{
			ID:          "community",
			DisplayName: "More Plugins",
			Description: "Additional plugins",
			MemberIDs:   otherIDs,
		})
	}
	if groups == nil {
		groups = []MarketplaceGroup{}
	}
	return groups
}

func buildMarketplaceBundles(items []MarketplaceItem) []MarketplaceBundle {
	groups := buildMarketplaceGroups(items)
	bundles := make([]MarketplaceBundle, 0, len(groups))
	for _, g := range groups {
		bundles = append(bundles, MarketplaceBundle{
			ID:          g.ID + "-bundle",
			DisplayName: g.DisplayName + " Bundle",
			Description: g.Description,
			MemberIDs:   append([]string(nil), g.MemberIDs...),
			Tags:        []string{g.ID},
		})
	}
	return bundles
}

// SearchMarketplace searches available plugins, groups, and bundles.
func (pm *PluginManager) SearchMarketplace(ctx context.Context, query string, groupID string) MarketplaceSearchResult {
	q := strings.ToLower(strings.TrimSpace(query))
	gid := strings.ToLower(strings.TrimSpace(groupID))

	rawItems := pm.fetchCatalog(ctx, false)
	installedMap := make(map[string]bool)
	for _, p := range pm.GetAllPlugins() {
		installedMap[p.ID] = true
		installedMap[p.Name] = true
	}

	filtered := make([]MarketplaceItem, 0, len(rawItems))
	for _, it := range rawItems {
		if installedMap[it.ID] || installedMap[it.Plugin["pluginId"]] {
			it.Installed = true
		}
		if q != "" {
			match := strings.Contains(strings.ToLower(it.ID), q) ||
				strings.Contains(strings.ToLower(it.DisplayName), q) ||
				strings.Contains(strings.ToLower(it.Description), q) ||
				strings.Contains(strings.ToLower(it.Plugin["pluginId"]), q)
			if !match {
				for _, kw := range it.Keywords {
					if strings.Contains(strings.ToLower(kw), q) {
						match = true
						break
					}
				}
			}
			if !match {
				continue
			}
		}
		filtered = append(filtered, it)
	}

	groups := buildMarketplaceGroups(filtered)
	bundles := buildMarketplaceBundles(filtered)

	if gid != "" {
		var matched *MarketplaceGroup
		for i := range groups {
			if groups[i].ID == gid {
				matched = &groups[i]
				break
			}
		}
		if matched != nil {
			allowed := make(map[string]bool, len(matched.MemberIDs))
			for _, id := range matched.MemberIDs {
				allowed[id] = true
			}
			narrowed := make([]MarketplaceItem, 0, len(matched.MemberIDs))
			for _, it := range filtered {
				if allowed[it.ID] {
					narrowed = append(narrowed, it)
				}
			}
			filtered = narrowed
			groups = []MarketplaceGroup{*matched}
			bundles = buildMarketplaceBundles(filtered)
		} else {
			filtered = []MarketplaceItem{}
			groups = []MarketplaceGroup{}
			bundles = []MarketplaceBundle{}
		}
	}

	return MarketplaceSearchResult{
		Customizations: filtered,
		Groups:         groups,
		Bundles:        bundles,
		NextPageToken:  "",
	}
}

// GetMarketplaceBundles returns curated plugin bundles derived from the active catalog.
func (pm *PluginManager) GetMarketplaceBundles(ctx context.Context) []MarketplaceBundle {
	items := pm.fetchCatalog(ctx, false)
	return buildMarketplaceBundles(items)
}

// GetMarketplaceFeatured returns up to 12 featured marketplace items in Hub UI format.
func (pm *PluginManager) GetMarketplaceFeatured(ctx context.Context) map[string]any {
	items := pm.fetchCatalog(ctx, false)
	if len(items) > 12 {
		items = items[:12]
	}
	featured := []map[string]any{}
	if len(items) > 0 {
		ids := make([]string, 0, len(items))
		for _, it := range items {
			ids = append(ids, it.ID)
		}
		featured = append(featured, map[string]any{
			"id":        "popular",
			"eyebrow":   "Popular",
			"memberIds": ids,
		})
	}
	return map[string]any{
		"customizations": items,
		"featured":       featured,
	}
}

// CreateCustomizationFile writes a skill/rule/workflow markdown file into the workspace or global dir.
func (pm *PluginManager) CreateCustomizationFile(workspace, kind, name, content string) (string, error) {
	cleanName := filepath.Base(strings.TrimSpace(name))
	if cleanName == "" || cleanName == "." || cleanName == ".." {
		return "", fmt.Errorf("invalid customization name")
	}
	configRoot := filepath.Dir(pm.pluginsDir)
	var dir string
	switch strings.ToLower(strings.TrimSpace(kind)) {
	case "skill", "skills":
		base := filepath.Join(configRoot, "skills")
		if workspace != "" {
			base = filepath.Join(workspace, ".agent", "skills")
		}
		dir = filepath.Join(base, strings.TrimSuffix(cleanName, ".md"))
		cleanName = "SKILL.md"
	case "workflow", "workflows":
		if workspace != "" {
			dir = filepath.Join(workspace, ".agent", "workflows")
		} else {
			dir = filepath.Join(configRoot, "workflows")
		}
		if !strings.HasSuffix(cleanName, ".md") {
			cleanName += ".md"
		}
	default:
		if workspace != "" {
			dir = filepath.Join(workspace, ".agent", "rules")
		} else {
			dir = filepath.Join(configRoot, "rules")
		}
		if !strings.HasSuffix(cleanName, ".md") {
			cleanName += ".md"
		}
	}
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return "", err
	}
	target := filepath.Join(dir, cleanName)
	if err := os.WriteFile(target, []byte(content), 0o644); err != nil {
		return "", err
	}
	return target, nil
}

// DeleteSkill removes a skill directory from the skills root.
func (pm *PluginManager) DeleteSkill(name string) error {
	cleanName := filepath.Base(strings.TrimSpace(name))
	if cleanName == "" || cleanName == "." || cleanName == ".." {
		return fmt.Errorf("invalid skill name")
	}
	target := filepath.Join(filepath.Dir(pm.pluginsDir), "skills", cleanName)
	return os.RemoveAll(target)
}

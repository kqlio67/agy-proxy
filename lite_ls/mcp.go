package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

type mcpServerConfig struct {
	Name      string            `json:"name"`
	Command   string            `json:"command,omitempty"`
	Args      []string          `json:"args,omitempty"`
	URL       string            `json:"url,omitempty"`
	Transport string            `json:"transport,omitempty"` // "stdio", "http", "sse"
	Env       map[string]string `json:"env,omitempty"`
	Headers   map[string]string `json:"headers,omitempty"`
	Enabled   bool              `json:"enabled"`
	Disabled  bool              `json:"disabled,omitempty"`
}

func (c mcpServerConfig) isEnabled() bool {
	if c.Disabled {
		return false
	}
	return c.Enabled
}

type mcpServerRuntime struct {
	cfg       mcpServerConfig
	status    string
	errMsg    string
	tools     []map[string]any
	resources []map[string]any
	prompts   []map[string]any
	cmd       *exec.Cmd
	stdin     io.WriteCloser
	stdout    *bufio.Reader
	sessionID string
	mu        sync.Mutex
	nextID    atomic.Int64
	httpCli   *http.Client
}

func newMCPRuntime(cfg mcpServerConfig) *mcpServerRuntime {
	return &mcpServerRuntime{
		cfg:     cfg,
		status:  "DISCONNECTED",
		httpCli: &http.Client{Timeout: 30 * time.Second},
	}
}

func (mr *mcpServerRuntime) isHTTP() bool {
	return strings.TrimSpace(mr.cfg.URL) != "" ||
		strings.EqualFold(mr.cfg.Transport, "http") ||
		strings.EqualFold(mr.cfg.Transport, "sse")
}

func (mr *mcpServerRuntime) closeLocked() {
	if mr.stdin != nil {
		_ = mr.stdin.Close()
		mr.stdin = nil
	}
	if mr.cmd != nil && mr.cmd.Process != nil {
		_ = mr.cmd.Process.Kill()
		_, _ = mr.cmd.Process.Wait()
		mr.cmd = nil
	}
	mr.stdout = nil
	mr.status = "DISCONNECTED"
}

func (mr *mcpServerRuntime) startStdioLocked() error {
	if mr.cmd != nil && mr.cmd.Process != nil && mr.stdin != nil && mr.stdout != nil {
		return nil
	}
	mr.closeLocked()
	if strings.TrimSpace(mr.cfg.Command) == "" {
		return fmt.Errorf("mcp server %s missing command", mr.cfg.Name)
	}
	cmd := exec.Command(mr.cfg.Command, mr.cfg.Args...)
	env := os.Environ()
	for k, v := range mr.cfg.Env {
		env = append(env, k+"="+v)
	}
	cmd.Env = env
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return err
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		_ = stdin.Close()
		return err
	}
	if err := cmd.Start(); err != nil {
		_ = stdin.Close()
		return err
	}
	mr.cmd = cmd
	mr.stdin = stdin
	mr.stdout = bufio.NewReaderSize(stdout, 256*1024)
	return nil
}

func (mr *mcpServerRuntime) notify(ctx context.Context, method string, params any) error {
	reqObj := map[string]any{
		"jsonrpc": "2.0",
		"method":  method,
	}
	if params != nil {
		reqObj["params"] = params
	}
	raw, err := json.Marshal(reqObj)
	if err != nil {
		return err
	}
	if mr.isHTTP() {
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, mr.cfg.URL, bytes.NewReader(raw))
		if err != nil {
			return err
		}
		mr.applyHTTPHeaders(req)
		resp, err := mr.httpCli.Do(req)
		if err != nil {
			return err
		}
		_ = resp.Body.Close()
		return nil
	}
	mr.mu.Lock()
	defer mr.mu.Unlock()
	if mr.stdin == nil {
		return fmt.Errorf("mcp server %s not running", mr.cfg.Name)
	}
	_, err = mr.stdin.Write(append(raw, '\n'))
	return err
}

func (mr *mcpServerRuntime) applyHTTPHeaders(req *http.Request) {
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/event-stream")
	mr.mu.Lock()
	sid := mr.sessionID
	mr.mu.Unlock()
	if sid != "" {
		req.Header.Set("Mcp-Session-Id", sid)
	}
	for k, v := range mr.cfg.Headers {
		if strings.TrimSpace(k) != "" {
			req.Header.Set(k, v)
		}
	}
}

func parseMCPSSEOrJSON(ctype string, body io.Reader, targetID int64) (map[string]any, error) {
	raw, err := io.ReadAll(io.LimitReader(body, 8*1024*1024))
	if err != nil {
		return nil, err
	}
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return map[string]any{}, nil
	}
	if strings.Contains(strings.ToLower(ctype), "text/event-stream") || bytes.HasPrefix(trimmed, []byte("data:")) || bytes.HasPrefix(trimmed, []byte("event:")) {
		sc := bufio.NewScanner(bytes.NewReader(trimmed))
		sc.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
		var last map[string]any
		for sc.Scan() {
			line := strings.TrimSpace(sc.Text())
			if !strings.HasPrefix(line, "data:") {
				continue
			}
			data := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
			if data == "" || data == "[DONE]" {
				continue
			}
			var obj map[string]any
			if json.Unmarshal([]byte(data), &obj) != nil {
				continue
			}
			last = obj
			if idMatches(obj["id"], targetID) {
				return obj, nil
			}
		}
		if last != nil {
			return last, nil
		}
		return nil, fmt.Errorf("empty SSE response from MCP server")
	}
	var out map[string]any
	if err := json.Unmarshal(trimmed, &out); err != nil {
		return nil, err
	}
	return out, nil
}

func idMatches(raw any, target int64) bool {
	switch v := raw.(type) {
	case float64:
		return int64(v) == target
	case int64:
		return v == target
	case int:
		return int64(v) == target
	case string:
		return strings.TrimSpace(v) == fmt.Sprintf("%d", target)
	default:
		return false
	}
}

func (mr *mcpServerRuntime) rpc(ctx context.Context, method string, params any) (map[string]any, error) {
	id := mr.nextID.Add(1)
	if params == nil {
		params = map[string]any{}
	}
	reqObj := map[string]any{
		"jsonrpc": "2.0",
		"id":      id,
		"method":  method,
		"params":  params,
	}
	raw, err := json.Marshal(reqObj)
	if err != nil {
		return nil, err
	}
	if mr.isHTTP() {
		if mr.httpCli == nil {
			mr.httpCli = &http.Client{Timeout: 30 * time.Second}
		}
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, mr.cfg.URL, bytes.NewReader(raw))
		if err != nil {
			return nil, err
		}
		mr.applyHTTPHeaders(req)
		resp, err := mr.httpCli.Do(req)
		if err != nil {
			return nil, err
		}
		defer resp.Body.Close()
		if sid := strings.TrimSpace(resp.Header.Get("Mcp-Session-Id")); sid != "" {
			mr.mu.Lock()
			mr.sessionID = sid
			mr.mu.Unlock()
		}
		if resp.StatusCode < 200 || resp.StatusCode >= 300 {
			msg, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
			return nil, fmt.Errorf("mcp HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(msg)))
		}
		return parseMCPSSEOrJSON(resp.Header.Get("Content-Type"), resp.Body, id)
	}

	mr.mu.Lock()
	defer mr.mu.Unlock()
	if err := mr.startStdioLocked(); err != nil {
		return nil, err
	}
	out, err := mr.stdioRoundTripLocked(ctx, raw, id)
	if err != nil {
		// One reconnect attempt for crashed stdio servers (skip on context cancellation).
		if ctx.Err() == nil && (err == io.EOF || strings.Contains(err.Error(), "broken pipe") || strings.Contains(err.Error(), "closed")) {
			mr.closeLocked()
			if rerr := mr.startStdioLocked(); rerr == nil {
				return mr.stdioRoundTripLocked(ctx, raw, id)
			}
		}
		return nil, err
	}
	return out, nil
}

func (mr *mcpServerRuntime) stdioRoundTripLocked(ctx context.Context, raw []byte, id int64) (map[string]any, error) {
	if mr.stdin == nil || mr.stdout == nil {
		return nil, fmt.Errorf("mcp server %s not running", mr.cfg.Name)
	}
	if _, err := mr.stdin.Write(append(raw, '\n')); err != nil {
		return nil, err
	}
	// Read lines until we find a response matching our JSON-RPC id (skip notifications).
	type readResult struct {
		line []byte
		err  error
	}
	for attempts := 0; attempts < 64; attempts++ {
		ch := make(chan readResult, 1)
		stdout := mr.stdout
		go func() {
			line, err := stdout.ReadBytes('\n')
			ch <- readResult{line: line, err: err}
		}()
		var res readResult
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case res = <-ch:
		}
		if res.err != nil {
			return nil, res.err
		}
		trimmed := bytes.TrimSpace(res.line)
		if len(trimmed) == 0 {
			continue
		}
		var out map[string]any
		if err := json.Unmarshal(trimmed, &out); err != nil {
			continue
		}
		if _, hasID := out["id"]; !hasID {
			// Server-initiated notification; ignore and keep reading.
			continue
		}
		if idMatches(out["id"], id) {
			return out, nil
		}
	}
	return nil, fmt.Errorf("mcp server %s: timed out waiting for response id=%d", mr.cfg.Name, id)
}

func discoverMCPConfigs(workspace string) []mcpServerConfig {
	var paths []string
	if home := strings.TrimSpace(os.Getenv("HOME")); home != "" {
		paths = append(paths,
			filepath.Join(home, ".gemini", "antigravity", "mcp_config.json"),
			filepath.Join(home, ".gemini", "config", "mcp_config.json"),
			filepath.Join(home, ".config", "agy-proxy", "mcp_config.json"),
		)
	}
	if ws := strings.TrimSpace(workspace); ws != "" {
		paths = append(paths, filepath.Join(ws, ".mcp.json"))
	}
	seen := map[string]bool{}
	var out []mcpServerConfig
	for _, p := range paths {
		b, err := os.ReadFile(p)
		if err != nil {
			continue
		}
		for _, cfg := range parseMCPConfigFile(b) {
			if cfg.Name == "" || seen[cfg.Name] {
				continue
			}
			seen[cfg.Name] = true
			out = append(out, cfg)
		}
	}
	return out
}

func expandPluginVars(s, pluginRoot, pluginData string) string {
	s = strings.ReplaceAll(s, "${PLUGIN_ROOT}", pluginRoot)
	s = strings.ReplaceAll(s, "${PLUGIN_DATA}", pluginData)
	return s
}

func resolvePluginDataDir(pluginName string) string {
	home := strings.TrimSpace(os.Getenv("HOME"))
	if home == "" {
		if h, err := os.UserHomeDir(); err == nil {
			home = h
		}
	}
	if home != "" {
		gemData := filepath.Join(home, ".gemini", "antigravity", "plugin_data", pluginName)
		if fi, err := os.Stat(gemData); err == nil && fi.IsDir() {
			return gemData
		}
		return filepath.Join(home, ".config", "agy-proxy", "plugin_data", pluginName)
	}
	return filepath.Join(os.TempDir(), "agy-proxy-plugin-data", pluginName)
}

func discoverPluginMCPConfigs(plugins *PluginManager) []mcpServerConfig {
	if plugins == nil {
		return nil
	}
	var out []mcpServerConfig
	seen := map[string]bool{}
	mcpFiles := []string{
		"mcp_config.json",
		".mcp.json",
		".antigravity-plugin/mcp.json",
		".codex-plugin/mcp.json",
	}
	for _, p := range plugins.GetAllPlugins() {
		if !p.Enabled || strings.TrimSpace(p.Path) == "" {
			continue
		}
		pRoot := p.Path
		pData := resolvePluginDataDir(sanitizePluginName(p.Name))
		for _, rel := range mcpFiles {
			b, err := os.ReadFile(filepath.Join(pRoot, filepath.FromSlash(rel)))
			if err != nil {
				continue
			}
			for _, cfg := range parseMCPConfigFile(b) {
				if cfg.Name == "" {
					continue
				}
				cfg.Command = expandPluginVars(cfg.Command, pRoot, pData)
				cfg.URL = expandPluginVars(cfg.URL, pRoot, pData)
				if len(cfg.Args) > 0 {
					args := make([]string, len(cfg.Args))
					for i, a := range cfg.Args {
						args[i] = expandPluginVars(a, pRoot, pData)
					}
					cfg.Args = args
				}
				if len(cfg.Env) > 0 {
					env := make(map[string]string, len(cfg.Env))
					for k, v := range cfg.Env {
						env[k] = expandPluginVars(v, pRoot, pData)
					}
					cfg.Env = env
				}
				if len(cfg.Headers) > 0 {
					hdrs := make(map[string]string, len(cfg.Headers))
					for k, v := range cfg.Headers {
						hdrs[k] = expandPluginVars(v, pRoot, pData)
					}
					cfg.Headers = hdrs
				}
				name := cfg.Name
				if seen[name] {
					name = sanitizePluginName(p.Name) + "_" + name
				}
				if seen[name] {
					continue
				}
				cfg.Name = name
				seen[name] = true
				out = append(out, cfg)
			}
		}
	}
	return out
}

func parseMCPConfigFile(raw []byte) []mcpServerConfig {
	var out []mcpServerConfig
	var wrapped struct {
		MCPServers map[string]mcpServerConfig `json:"mcpServers"`
		Servers    []mcpServerConfig          `json:"servers"`
	}
	if json.Unmarshal(raw, &wrapped) == nil {
		for name, cfg := range wrapped.MCPServers {
			if cfg.Name == "" {
				cfg.Name = name
			}
			if !cfg.Disabled && !cfg.Enabled {
				cfg.Enabled = true
			}
			out = append(out, cfg)
		}
		for _, cfg := range wrapped.Servers {
			if !cfg.Disabled && !cfg.Enabled {
				cfg.Enabled = true
			}
			out = append(out, cfg)
		}
		if len(out) > 0 {
			return out
		}
	}
	var arr []mcpServerConfig
	if json.Unmarshal(raw, &arr) == nil {
		for _, cfg := range arr {
			if !cfg.Disabled && !cfg.Enabled {
				cfg.Enabled = true
			}
			out = append(out, cfg)
		}
	}
	return out
}

type mcpManager struct {
	mu      sync.RWMutex
	servers map[string]*mcpServerRuntime
}

func newMcpManager() *mcpManager {
	return &mcpManager{servers: map[string]*mcpServerRuntime{}}
}

func (mm *mcpManager) loadConfigs(cfgs []mcpServerConfig) {
	mm.mu.Lock()
	defer mm.mu.Unlock()
	for _, c := range cfgs {
		if c.Name == "" {
			continue
		}
		if _, ok := mm.servers[c.Name]; !ok {
			mm.servers[c.Name] = newMCPRuntime(c)
		}
	}
}

func (mm *mcpManager) autoDiscover(workspace string) int {
	cfgs := discoverMCPConfigs(workspace)
	mm.loadConfigs(cfgs)
	return len(cfgs)
}

func (mm *mcpManager) autoDiscoverWithPlugins(workspace string, plugins *PluginManager) int {
	cfgs := discoverMCPConfigs(workspace)
	pc := discoverPluginMCPConfigs(plugins)
	seen := make(map[string]bool, len(cfgs))
	for _, c := range cfgs {
		seen[c.Name] = true
	}
	for _, c := range pc {
		if seen[c.Name] {
			continue
		}
		seen[c.Name] = true
		cfgs = append(cfgs, c)
	}
	mm.loadConfigs(cfgs)
	return len(cfgs)
}

func (mm *mcpManager) configs() []mcpServerConfig {
	mm.mu.RLock()
	defer mm.mu.RUnlock()
	out := make([]mcpServerConfig, 0, len(mm.servers))
	for _, s := range mm.servers {
		out = append(out, s.cfg)
	}
	return out
}

func (mm *mcpManager) add(cfg mcpServerConfig) {
	mm.mu.Lock()
	old := mm.servers[cfg.Name]
	if cfg.Name != "" {
		if !cfg.Disabled && !cfg.Enabled {
			cfg.Enabled = true
		}
		mm.servers[cfg.Name] = newMCPRuntime(cfg)
	}
	mm.mu.Unlock()
	if old != nil {
		old.mu.Lock()
		old.closeLocked()
		old.mu.Unlock()
	}
}

func (mm *mcpManager) remove(name string) {
	mm.mu.Lock()
	s := mm.servers[name]
	delete(mm.servers, name)
	mm.mu.Unlock()
	if s != nil {
		s.mu.Lock()
		s.closeLocked()
		s.mu.Unlock()
	}
}

func (mm *mcpManager) closeAll() {
	mm.mu.Lock()
	list := make([]*mcpServerRuntime, 0, len(mm.servers))
	for _, s := range mm.servers {
		list = append(list, s)
	}
	mm.mu.Unlock()
	for _, s := range list {
		s.mu.Lock()
		s.closeLocked()
		s.mu.Unlock()
	}
}

func (mm *mcpManager) states() []map[string]any {
	mm.mu.RLock()
	defer mm.mu.RUnlock()
	out := make([]map[string]any, 0, len(mm.servers))
	for _, s := range mm.servers {
		s.mu.Lock()
		entry := map[string]any{
			"serverName": s.cfg.Name,
			"status":     s.status,
			"error":      s.errMsg,
			"tools":      s.tools,
			"resources":  s.resources,
			"prompts":    s.prompts,
			"enabled":    s.cfg.isEnabled(),
			"transport":  s.cfg.Transport,
			"url":        s.cfg.URL,
		}
		s.mu.Unlock()
		out = append(out, entry)
	}
	return out
}

func (mm *mcpManager) refresh(ctx context.Context) {
	mm.mu.RLock()
	list := make([]*mcpServerRuntime, 0, len(mm.servers))
	for _, s := range mm.servers {
		list = append(list, s)
	}
	mm.mu.RUnlock()
	for _, s := range list {
		if !s.cfg.isEnabled() {
			s.mu.Lock()
			s.status = "DISABLED"
			s.mu.Unlock()
			continue
		}
		if _, err := s.rpc(ctx, "initialize", map[string]any{
			"protocolVersion": "2024-11-05",
			"capabilities":    map[string]any{},
			"clientInfo":      map[string]any{"name": "lite_ls_go", "version": goVersionStr},
		}); err != nil {
			s.mu.Lock()
			s.status = "ERROR"
			s.errMsg = err.Error()
			s.mu.Unlock()
			continue
		}
		_ = s.notify(ctx, "notifications/initialized", map[string]any{})

		res, err := s.rpc(ctx, "tools/list", map[string]any{})
		if err != nil {
			s.mu.Lock()
			s.status = "ERROR"
			s.errMsg = err.Error()
			s.mu.Unlock()
			continue
		}
		var tools, resources, prompts []map[string]any
		if rObj, ok := res["result"].(map[string]any); ok {
			if tList, ok := rObj["tools"].([]any); ok {
				for _, t := range tList {
					if m, ok := t.(map[string]any); ok {
						tools = append(tools, m)
					}
				}
			}
		}
		if rRes, rErr := s.rpc(ctx, "resources/list", map[string]any{}); rErr == nil {
			if rObj, ok := rRes["result"].(map[string]any); ok {
				if rList, ok := rObj["resources"].([]any); ok {
					for _, it := range rList {
						if m, ok := it.(map[string]any); ok {
							resources = append(resources, m)
						}
					}
				}
			}
		}
		if pRes, pErr := s.rpc(ctx, "prompts/list", map[string]any{}); pErr == nil {
			if pObj, ok := pRes["result"].(map[string]any); ok {
				if pList, ok := pObj["prompts"].([]any); ok {
					for _, it := range pList {
						if m, ok := it.(map[string]any); ok {
							prompts = append(prompts, m)
						}
					}
				}
			}
		}
		s.mu.Lock()
		s.status = "CONNECTED"
		s.errMsg = ""
		s.tools = tools
		s.resources = resources
		s.prompts = prompts
		s.mu.Unlock()
	}
}

func (mm *mcpManager) callTool(ctx context.Context, serverName, toolName string, args map[string]any) (map[string]any, error) {
	mm.mu.RLock()
	s := mm.servers[serverName]
	mm.mu.RUnlock()
	if s == nil {
		return nil, fmt.Errorf("unknown mcp server: %s", serverName)
	}
	return s.rpc(ctx, "tools/call", map[string]any{
		"name":      toolName,
		"arguments": args,
	})
}

func (mm *mcpManager) listResources(ctx context.Context, serverName string) ([]map[string]any, error) {
	mm.mu.RLock()
	s := mm.servers[serverName]
	mm.mu.RUnlock()
	if s == nil {
		return nil, fmt.Errorf("unknown mcp server: %s", serverName)
	}
	res, err := s.rpc(ctx, "resources/list", map[string]any{})
	if err != nil {
		return nil, err
	}
	var out []map[string]any
	if rObj, ok := res["result"].(map[string]any); ok {
		if rList, ok := rObj["resources"].([]any); ok {
			for _, it := range rList {
				if m, ok := it.(map[string]any); ok {
					out = append(out, m)
				}
			}
		}
	}
	return out, nil
}

func (mm *mcpManager) readResource(ctx context.Context, serverName, uri string) (map[string]any, error) {
	mm.mu.RLock()
	s := mm.servers[serverName]
	mm.mu.RUnlock()
	if s == nil {
		return nil, fmt.Errorf("unknown mcp server: %s", serverName)
	}
	return s.rpc(ctx, "resources/read", map[string]any{"uri": uri})
}

func (mm *mcpManager) listPrompts(ctx context.Context, serverName string) ([]map[string]any, error) {
	mm.mu.RLock()
	s := mm.servers[serverName]
	mm.mu.RUnlock()
	if s == nil {
		return nil, fmt.Errorf("unknown mcp server: %s", serverName)
	}
	res, err := s.rpc(ctx, "prompts/list", map[string]any{})
	if err != nil {
		return nil, err
	}
	var out []map[string]any
	if rObj, ok := res["result"].(map[string]any); ok {
		if pList, ok := rObj["prompts"].([]any); ok {
			for _, it := range pList {
				if m, ok := it.(map[string]any); ok {
					out = append(out, m)
				}
			}
		}
	}
	return out, nil
}

func (mm *mcpManager) toolSchemas() []map[string]any {
	mm.mu.RLock()
	defer mm.mu.RUnlock()
	var out []map[string]any
	for name, s := range mm.servers {
		s.mu.Lock()
		connected := s.status == "CONNECTED"
		tools := s.tools
		s.mu.Unlock()
		if !connected {
			continue
		}
		for _, t := range tools {
			tName := strings.TrimSpace(fmt.Sprint(t["name"]))
			if tName == "" {
				continue
			}
			desc := fmt.Sprint(t["description"])
			schema, _ := t["inputSchema"].(map[string]any)
			if schema == nil {
				schema = map[string]any{"type": "object", "properties": map[string]any{}}
			}
			out = append(out, map[string]any{
				"type": "function",
				"function": map[string]any{
					"name":        fmt.Sprintf("mcp__%s__%s", name, tName),
					"description": desc,
					"parameters":  schema,
				},
			})
		}
	}
	return out
}

func (mm *mcpManager) probeAuth(serverName string) map[string]any {
	mm.mu.RLock()
	s := mm.servers[serverName]
	mm.mu.RUnlock()
	if s == nil {
		return map[string]any{"serverName": serverName, "requiresAuth": false, "authenticated": false}
	}
	s.mu.Lock()
	status := s.status
	s.mu.Unlock()
	return map[string]any{
		"serverName":    serverName,
		"requiresAuth":  false,
		"authenticated": status == "CONNECTED",
		"status":        status,
	}
}

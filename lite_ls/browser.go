package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha1"
	"crypto/tls"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	browserDefaultWidth    = 1280
	browserDefaultHeight   = 800
	browserMaxWSFrameBytes = 64 * 1024 * 1024 // 64 MiB for large PNG screenshots
	browserLaunchTimeout   = 15 * time.Second
	browserCDPTimeout      = 20 * time.Second
	browserLoadWaitTimeout = 10 * time.Second
	browserMaxToolBase64   = 256 * 1024
)

var browserDevToolsPortRe = regexp.MustCompile(`DevTools listening on (ws://127\.0\.0\.1:(\d+)/\S+)`)

type cdpTarget struct {
	ID                   string `json:"id"`
	Type                 string `json:"type"`
	Title                string `json:"title"`
	URL                  string `json:"url"`
	Description          string `json:"description,omitempty"`
	WebSocketDebuggerURL string `json:"webSocketDebuggerUrl,omitempty"`
	DevToolsFrontendURL  string `json:"devtoolsFrontendUrl,omitempty"`
}

type browserLaunchOptions struct {
	URL      string
	Width    int
	Height   int
	Headless bool
}

type browserManager struct {
	mu           sync.Mutex
	cmd          *exec.Cmd
	done         chan struct{}
	binaryPath   string
	userDataDir  string
	port         int
	browserWSURL string
	external     bool
	headless     bool
	width        int
	height       int
	startedAt    time.Time
	lastURL      string
	lastErr      string
	httpClient   *http.Client
}

func newBrowserManager() *browserManager {
	return &browserManager{
		headless: true,
		width:    browserDefaultWidth,
		height:   browserDefaultHeight,
		httpClient: &http.Client{
			Timeout: browserCDPTimeout,
		},
	}
}

func isBrowserDisabled() bool {
	val := strings.TrimSpace(os.Getenv("AGY_BROWSER"))
	if val == "" {
		val = strings.TrimSpace(os.Getenv("ANTIGRAVITY_BROWSER"))
	}
	switch strings.ToLower(val) {
	case "0", "false", "off", "none", "disabled", "no":
		return true
	default:
		return false
	}
}

func defaultBrowserHeadless() bool {
	switch strings.ToLower(strings.TrimSpace(os.Getenv("AGY_BROWSER_HEADLESS"))) {
	case "0", "false", "off", "no":
		return false
	default:
		return true
	}
}

func findChromiumBinary() (string, error) {
	if isBrowserDisabled() {
		return "", errors.New("browser automation disabled via AGY_BROWSER")
	}
	// Respect explicit env overrides in priority order.
	for _, envKey := range []string{"AGY_BROWSER", "ANTIGRAVITY_BROWSER", "CHROME_BIN", "CHROMIUM_BIN"} {
		val := strings.TrimSpace(os.Getenv(envKey))
		if val == "" {
			continue
		}
		if info, err := os.Stat(val); err == nil && !info.IsDir() && info.Mode()&0o111 != 0 {
			return val, nil
		}
		if p, err := exec.LookPath(val); err == nil && p != "" {
			return p, nil
		}
		return "", fmt.Errorf("%s binary %q not found", envKey, val)
	}
	candidates := []string{"chromium", "chromium-browser", "google-chrome", "brave-browser", "microsoft-edge", "helium"}
	for _, name := range candidates {
		if p, err := exec.LookPath(name); err == nil && p != "" {
			return p, nil
		}
	}
	fallbackPaths := []string{
		"/usr/local/bin/chromium",
		"/opt/helium/helium",
		"/usr/bin/chromium",
		"/usr/bin/chromium-browser",
		"/usr/bin/google-chrome",
		"/usr/bin/google-chrome-stable",
		"/snap/bin/chromium",
	}
	for _, p := range fallbackPaths {
		info, err := os.Stat(p)
		if err == nil && !info.IsDir() && info.Mode()&0o111 != 0 {
			return p, nil
		}
	}
	return "", errors.New("no Chromium or Google Chrome binary found (checked AGY_BROWSER, chromium, chromium-browser, google-chrome)")
}

func discoverExternalBrowserCDP() (int, string) {
	if rawWS := strings.TrimSpace(os.Getenv("AGY_BROWSER_WS_URL")); rawWS != "" {
		if u, err := url.Parse(rawWS); err == nil && (u.Scheme == "ws" || u.Scheme == "wss") {
			if pStr := u.Port(); pStr != "" {
				if p, err := strconv.Atoi(pStr); err == nil && p > 0 {
					return p, rawWS
				}
			}
		}
	}
	if portFile := strings.TrimSpace(os.Getenv("AGY_BROWSER_ACTIVE_PORT_FILE")); portFile != "" {
		if data, err := os.ReadFile(portFile); err == nil {
			lines := strings.Split(strings.TrimSpace(string(data)), "\n")
			if len(lines) > 0 {
				if p, err := strconv.Atoi(strings.TrimSpace(lines[0])); err == nil && p > 0 {
					wsPath := "/devtools/browser"
					if len(lines) > 1 && strings.HasPrefix(strings.TrimSpace(lines[1]), "/") {
						wsPath = strings.TrimSpace(lines[1])
					}
					return p, fmt.Sprintf("ws://127.0.0.1:%d%s", p, wsPath)
				}
			}
		}
	}
	return 0, ""
}

func (bm *browserManager) runningLocked() bool {
	if bm.external && bm.port > 0 {
		return true
	}
	if bm.cmd == nil || bm.cmd.Process == nil || bm.port <= 0 {
		return false
	}
	if bm.done == nil {
		return false
	}
	select {
	case <-bm.done:
		return false
	default:
		return true
	}
}

func (bm *browserManager) cleanupLocked() {
	if bm.external {
		bm.external = false
		bm.port = 0
		bm.browserWSURL = ""
		return
	}
	if bm.cmd != nil && bm.cmd.Process != nil {
		pid := bm.cmd.Process.Pid
		alive := false
		if bm.done != nil {
			select {
			case <-bm.done:
			default:
				alive = true
			}
		}
		if alive {
			// Signal the entire process group so helper/renderer processes exit cleanly.
			killProcessGroup(pid, false)
			select {
			case <-bm.done:
			case <-time.After(3 * time.Second):
				killProcessGroup(pid, true)
				select {
				case <-bm.done:
				case <-time.After(2 * time.Second):
				}
			}
		}
	}
	if bm.userDataDir != "" {
		_ = os.RemoveAll(bm.userDataDir)
	}
	bm.cmd = nil
	bm.done = nil
	bm.userDataDir = ""
	bm.port = 0
	bm.browserWSURL = ""
}

func (bm *browserManager) closeAll() {
	bm.mu.Lock()
	defer bm.mu.Unlock()
	bm.cleanupLocked()
}

func (bm *browserManager) ensureRunning(ctx context.Context, opts browserLaunchOptions) (int, error) {
	bm.mu.Lock()
	defer bm.mu.Unlock()

	if bm.runningLocked() {
		return bm.port, nil
	}
	if extPort, extWS := discoverExternalBrowserCDP(); extPort > 0 {
		probeCtx, probeCancel := context.WithTimeout(ctx, 1500*time.Millisecond)
		probeReq, err := http.NewRequestWithContext(probeCtx, http.MethodGet, fmt.Sprintf("http://127.0.0.1:%d/json/version", extPort), nil)
		if err == nil {
			resp, derr := bm.httpClient.Do(probeReq)
			if derr == nil {
				_ = resp.Body.Close()
				if resp.StatusCode == http.StatusOK {
					probeCancel()
					bm.port = extPort
					bm.browserWSURL = extWS
					bm.external = true
					bm.startedAt = time.Now()
					bm.lastErr = ""
					return bm.port, nil
				}
			}
		}
		probeCancel()
	}
	// Clean up any stale state from a previously exited browser process.
	if bm.cmd != nil || bm.userDataDir != "" || bm.port != 0 {
		bm.cleanupLocked()
	}

	binPath, err := findChromiumBinary()
	if err != nil {
		bm.lastErr = err.Error()
		return 0, err
	}

	width := opts.Width
	if width <= 0 {
		width = browserDefaultWidth
	}
	height := opts.Height
	if height <= 0 {
		height = browserDefaultHeight
	}
	initialURL := strings.TrimSpace(opts.URL)
	if initialURL == "" {
		initialURL = "about:blank"
	}

	userDataDir, err := os.MkdirTemp("", "lite-ls-browser-*")
	if err != nil {
		bm.lastErr = err.Error()
		return 0, fmt.Errorf("create browser user-data-dir: %w", err)
	}

	args := []string{
		"--remote-debugging-port=0",
		"--remote-debugging-address=127.0.0.1",
		"--remote-allow-origins=*",
		"--no-sandbox",
		"--disable-gpu",
		"--disable-dev-shm-usage",
		"--no-first-run",
		"--no-default-browser-check",
		"--disable-background-networking",
		"--disable-sync",
		"--metrics-recording-only",
		"--user-data-dir=" + userDataDir,
		fmt.Sprintf("--window-size=%d,%d", width, height),
	}
	if opts.Headless {
		args = append(args, "--headless=new")
	}
	args = append(args, initialURL)

	// Intentionally do not tie the browser process lifetime to the caller's ctx;
	// it stays alive until StopBrowser or closeAll().
	cmd := exec.Command(binPath, args...)
	setProcessGroup(cmd)
	var stderrBuf browserLockedBuffer
	stderrPipe, err := cmd.StderrPipe()
	if err != nil {
		_ = os.RemoveAll(userDataDir)
		bm.lastErr = err.Error()
		return 0, fmt.Errorf("open browser stderr: %w", err)
	}
	cmd.Stdout = io.Discard

	if err := cmd.Start(); err != nil {
		_ = os.RemoveAll(userDataDir)
		bm.lastErr = err.Error()
		return 0, fmt.Errorf("start browser %s: %w", binPath, err)
	}

	done := make(chan struct{})
	portCh := make(chan int, 1)
	wsCh := make(chan string, 1)

	go func() {
		sc := bufio.NewScanner(stderrPipe)
		sc.Buffer(make([]byte, 0, 64*1024), 256*1024)
		for sc.Scan() {
			line := sc.Text()
			stderrBuf.appendLine(line)
			if m := browserDevToolsPortRe.FindStringSubmatch(line); len(m) == 3 {
				if p, convErr := strconv.Atoi(m[2]); convErr == nil && p > 0 {
					select {
					case wsCh <- m[1]:
					default:
					}
					select {
					case portCh <- p:
					default:
					}
				}
			}
		}
	}()

	go func() {
		_ = cmd.Wait()
		close(done)
	}()

	bm.cmd = cmd
	bm.done = done
	bm.binaryPath = binPath
	bm.userDataDir = userDataDir
	bm.headless = opts.Headless
	bm.width = width
	bm.height = height
	bm.startedAt = time.Now()
	bm.lastURL = initialURL
	bm.lastErr = ""

	waitCtx, cancel := context.WithTimeout(ctx, browserLaunchTimeout)
	defer cancel()

	port, wsURL, err := bm.waitForDevTools(waitCtx, userDataDir, portCh, wsCh, done)
	if err != nil {
		errMsg := err.Error()
		if tail := stderrBuf.tail(1500); tail != "" {
			errMsg = fmt.Sprintf("%s (stderr: %s)", errMsg, tail)
		}
		bm.lastErr = errMsg
		bm.cleanupLocked()
		return 0, errors.New(errMsg)
	}

	bm.port = port
	if wsURL != "" {
		bm.browserWSURL = wsURL
	}
	return port, nil
}

func (bm *browserManager) waitForDevTools(
	ctx context.Context,
	userDataDir string,
	portCh <-chan int,
	wsCh <-chan string,
	done <-chan struct{},
) (int, string, error) {
	ticker := time.NewTicker(80 * time.Millisecond)
	defer ticker.Stop()

	activePortFile := filepath.Join(userDataDir, "DevToolsActivePort")
	var port int
	var wsURL string

	for {
		if port == 0 {
			select {
			case p := <-portCh:
				port = p
			default:
			}
		}
		if wsURL == "" {
			select {
			case u := <-wsCh:
				wsURL = u
			default:
			}
		}
		if port == 0 {
			if data, err := os.ReadFile(activePortFile); err == nil {
				lines := strings.Split(strings.TrimSpace(string(data)), "\n")
				if len(lines) > 0 {
					if p, convErr := strconv.Atoi(strings.TrimSpace(lines[0])); convErr == nil && p > 0 {
						port = p
						if len(lines) > 1 && strings.TrimSpace(lines[1]) != "" {
							wsURL = fmt.Sprintf("ws://127.0.0.1:%d%s", port, strings.TrimSpace(lines[1]))
						}
					}
				}
			}
		}

		if port > 0 {
			ver, err := bm.cdpGetVersionOnPort(ctx, port)
			if err == nil {
				if u := browserStr(ver["webSocketDebuggerUrl"]); u != "" {
					wsURL = u
				}
				return port, wsURL, nil
			}
		}

		select {
		case <-done:
			return 0, "", errors.New("browser exited before DevTools endpoint became ready")
		case <-ctx.Done():
			return 0, "", fmt.Errorf("timed out waiting for browser DevTools endpoint: %w", ctx.Err())
		case <-ticker.C:
		}
	}
}

func (bm *browserManager) currentPort() int {
	bm.mu.Lock()
	defer bm.mu.Unlock()
	if !bm.runningLocked() {
		return 0
	}
	return bm.port
}

func (bm *browserManager) cdpGetJSON(ctx context.Context, port int, method, path string, out any) error {
	endpoint := fmt.Sprintf("http://127.0.0.1:%d%s", port, path)
	req, err := http.NewRequestWithContext(ctx, method, endpoint, nil)
	if err != nil {
		return err
	}
	resp, err := bm.httpClient.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()

	if resp.StatusCode == http.StatusMethodNotAllowed && method == http.MethodPut {
		// Older Chromium versions expect GET for /json/new and /json/close.
		return bm.cdpGetJSON(ctx, port, http.MethodGet, path, out)
	}
	bodyBytes, err := io.ReadAll(io.LimitReader(resp.Body, 4*1024*1024))
	if err != nil {
		return err
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return fmt.Errorf("CDP HTTP %s %s returned %d: %s", method, path, resp.StatusCode, strings.TrimSpace(string(bodyBytes)))
	}
	if out != nil && len(bytes.TrimSpace(bodyBytes)) > 0 {
		if err := json.Unmarshal(bodyBytes, out); err != nil {
			return fmt.Errorf("decode CDP response from %s: %w", path, err)
		}
	}
	return nil
}

func (bm *browserManager) cdpGetVersionOnPort(ctx context.Context, port int) (map[string]any, error) {
	var out map[string]any
	if err := bm.cdpGetJSON(ctx, port, http.MethodGet, "/json/version", &out); err != nil {
		return nil, err
	}
	return out, nil
}

func (bm *browserManager) cdpVersion(ctx context.Context) (map[string]any, error) {
	port := bm.currentPort()
	if port == 0 {
		return nil, errors.New("browser is not running")
	}
	return bm.cdpGetVersionOnPort(ctx, port)
}

func (bm *browserManager) cdpListTabs(ctx context.Context) ([]cdpTarget, error) {
	port := bm.currentPort()
	if port == 0 {
		return nil, errors.New("browser is not running")
	}
	var targets []cdpTarget
	if err := bm.cdpGetJSON(ctx, port, http.MethodGet, "/json/list", &targets); err != nil {
		return nil, err
	}
	return targets, nil
}

func (bm *browserManager) cdpNewTab(ctx context.Context, rawURL string) (cdpTarget, error) {
	port, err := bm.ensureRunning(ctx, browserLaunchOptions{Headless: true})
	if err != nil {
		return cdpTarget{}, err
	}
	path := "/json/new"
	if strings.TrimSpace(rawURL) != "" {
		path = "/json/new?" + url.QueryEscape(strings.TrimSpace(rawURL))
	}
	var target cdpTarget
	if err := bm.cdpGetJSON(ctx, port, http.MethodPut, path, &target); err != nil {
		return cdpTarget{}, err
	}
	return target, nil
}

func (bm *browserManager) cdpCloseTab(ctx context.Context, tabID string) error {
	tabID = strings.TrimSpace(tabID)
	if tabID == "" {
		return errors.New("tabId is required")
	}
	port := bm.currentPort()
	if port == 0 {
		return errors.New("browser is not running")
	}
	return bm.cdpGetJSON(ctx, port, http.MethodPut, "/json/close/"+url.PathEscape(tabID), nil)
}

func (bm *browserManager) resolvePageTarget(ctx context.Context, tabID string, createIfMissing bool) (cdpTarget, error) {
	if _, err := bm.ensureRunning(ctx, browserLaunchOptions{Headless: true}); err != nil {
		return cdpTarget{}, err
	}
	targets, err := bm.cdpListTabs(ctx)
	if err != nil {
		return cdpTarget{}, err
	}
	tabID = strings.TrimSpace(tabID)
	if tabID != "" {
		for _, t := range targets {
			if t.ID == tabID && t.WebSocketDebuggerURL != "" {
				return t, nil
			}
		}
		return cdpTarget{}, fmt.Errorf("tab %q not found", tabID)
	}
	for _, t := range targets {
		if t.Type == "page" && t.WebSocketDebuggerURL != "" {
			return t, nil
		}
	}
	if !createIfMissing {
		return cdpTarget{}, errors.New("no open page tabs")
	}
	return bm.cdpNewTab(ctx, "about:blank")
}

func normalizeBrowserURL(raw string) (string, error) {
	u := strings.TrimSpace(raw)
	if u == "" {
		return "", errors.New("url is required")
	}
	lower := strings.ToLower(u)
	if strings.HasPrefix(lower, "javascript:") || strings.HasPrefix(lower, "vbscript:") {
		return "", fmt.Errorf("disallowed URL scheme in %q", u)
	}
	if strings.Contains(u, "://") || strings.HasPrefix(lower, "about:") || strings.HasPrefix(lower, "data:") {
		return u, nil
	}
	if strings.HasPrefix(u, "localhost") || strings.HasPrefix(u, "127.0.0.1") || strings.HasPrefix(u, "[::1]") {
		return "http://" + u, nil
	}
	return "https://" + u, nil
}

func (bm *browserManager) withTabCDP(ctx context.Context, tabID string, createIfMissing bool, fn func(target cdpTarget, client *cdpWSClient) error) error {
	target, err := bm.resolvePageTarget(ctx, tabID, createIfMissing)
	if err != nil {
		return err
	}
	client, err := dialCDPWS(ctx, target.WebSocketDebuggerURL)
	if err != nil {
		return fmt.Errorf("connect CDP websocket for tab %s: %w", target.ID, err)
	}
	defer client.close()
	return fn(target, client)
}

func (bm *browserManager) waitForDocumentReady(ctx context.Context, client *cdpWSClient) {
	deadline := time.Now().Add(browserLoadWaitTimeout)
	if d, ok := ctx.Deadline(); ok && d.Before(deadline) {
		deadline = d
	}
	for time.Now().Before(deadline) {
		res, err := client.call(ctx, "Runtime.evaluate", map[string]any{
			"expression":    "document.readyState",
			"returnByValue": true,
		})
		if err == nil {
			if state := browserExtractEvalValue(res); state == "complete" || state == "interactive" {
				if state == "complete" {
					return
				}
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(150 * time.Millisecond):
		}
	}
}

func (bm *browserManager) navigate(ctx context.Context, tabID, rawURL string, waitForLoad bool) (map[string]any, error) {
	targetURL, err := normalizeBrowserURL(rawURL)
	if err != nil {
		return nil, err
	}
	var out map[string]any
	err = bm.withTabCDP(ctx, tabID, true, func(target cdpTarget, client *cdpWSClient) error {
		_, _ = client.call(ctx, "Page.enable", nil)
		navRes, err := client.call(ctx, "Page.navigate", map[string]any{
			"url": targetURL,
		})
		if err != nil {
			return err
		}
		if errText := browserStr(navRes["errorText"]); errText != "" {
			return fmt.Errorf("navigation failed: %s", errText)
		}
		if waitForLoad {
			bm.waitForDocumentReady(ctx, client)
		}
		pageURL := targetURL
		pageTitle := ""
		if evalRes, evalErr := client.call(ctx, "Runtime.evaluate", map[string]any{
			"expression":    "({url: location.href, title: document.title})",
			"returnByValue": true,
		}); evalErr == nil {
			if m, ok := browserExtractEvalValue(evalRes).(map[string]any); ok {
				if u := browserStr(m["url"]); u != "" {
					pageURL = u
				}
				pageTitle = browserStr(m["title"])
			}
		}
		bm.mu.Lock()
		bm.lastURL = pageURL
		bm.lastErr = ""
		bm.mu.Unlock()

		out = map[string]any{
			"ok":       true,
			"tabId":    target.ID,
			"url":      pageURL,
			"title":    pageTitle,
			"frameId":  browserStr(navRes["frameId"]),
			"loaderId": browserStr(navRes["loaderId"]),
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

func (bm *browserManager) evalJS(ctx context.Context, tabID, expression string) (map[string]any, error) {
	expression = strings.TrimSpace(expression)
	if expression == "" {
		return nil, errors.New("expression is required")
	}
	var out map[string]any
	err := bm.withTabCDP(ctx, tabID, true, func(target cdpTarget, client *cdpWSClient) error {
		res, err := client.call(ctx, "Runtime.evaluate", map[string]any{
			"expression":    expression,
			"returnByValue": true,
			"awaitPromise":  true,
		})
		if err != nil {
			return err
		}
		if exc, ok := res["exceptionDetails"].(map[string]any); ok && len(exc) > 0 {
			msg := browserStr(exc["text"])
			if exObj, ok := exc["exception"].(map[string]any); ok {
				if desc := browserStr(exObj["description"]); desc != "" {
					msg = desc
				}
			}
			if msg == "" {
				msg = "JavaScript evaluation exception"
			}
			return errors.New(msg)
		}
		resultObj, _ := res["result"].(map[string]any)
		out = map[string]any{
			"ok":    true,
			"tabId": target.ID,
			"type":  browserStr(resultObj["type"]),
			"value": browserExtractEvalValue(res),
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

func (bm *browserManager) screenshot(ctx context.Context, tabID, format string, fullPage bool, quality int) (map[string]any, error) {
	fmtLower := strings.ToLower(strings.TrimSpace(format))
	if fmtLower == "" || fmtLower == "png" {
		fmtLower = "png"
	} else if fmtLower == "jpg" || fmtLower == "jpeg" {
		fmtLower = "jpeg"
	} else {
		return nil, fmt.Errorf("unsupported screenshot format %q (expected png or jpeg)", format)
	}

	var out map[string]any
	err := bm.withTabCDP(ctx, tabID, true, func(target cdpTarget, client *cdpWSClient) error {
		_, _ = client.call(ctx, "Page.enable", nil)
		params := map[string]any{
			"format": fmtLower,
		}
		if fmtLower == "jpeg" {
			if quality <= 0 || quality > 100 {
				quality = 80
			}
			params["quality"] = quality
		}
		if fullPage {
			params["captureBeyondViewport"] = true
		}
		res, err := client.call(ctx, "Page.captureScreenshot", params)
		if err != nil {
			return err
		}
		dataB64 := browserStr(res["data"])
		if dataB64 == "" {
			return errors.New("CDP returned empty screenshot data")
		}
		rawLen := base64.StdEncoding.DecodedLen(len(dataB64))
		mimeType := "image/png"
		if fmtLower == "jpeg" {
			mimeType = "image/jpeg"
		}
		var width, height int
		if metrics, mErr := client.call(ctx, "Page.getLayoutMetrics", nil); mErr == nil {
			if cssLayout, ok := metrics["cssLayoutViewport"].(map[string]any); ok {
				width = toInt(cssLayout["clientWidth"])
				height = toInt(cssLayout["clientHeight"])
			}
		}
		pageURL := target.URL
		if evalRes, evalErr := client.call(ctx, "Runtime.evaluate", map[string]any{
			"expression":    "location.href",
			"returnByValue": true,
		}); evalErr == nil {
			if u := browserStr(browserExtractEvalValue(evalRes)); u != "" {
				pageURL = u
			}
		}
		out = map[string]any{
			"ok":         true,
			"tabId":      target.ID,
			"url":        pageURL,
			"format":     fmtLower,
			"mimeType":   mimeType,
			"bytes":      rawLen,
			"width":      width,
			"height":     height,
			"dataBase64": dataB64,
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

func (bm *browserManager) click(ctx context.Context, tabID, selector string, x, y float64, hasCoords bool) (map[string]any, error) {
	selector = strings.TrimSpace(selector)
	if selector == "" && !hasCoords {
		return nil, errors.New("selector or x/y coordinates are required")
	}
	var out map[string]any
	err := bm.withTabCDP(ctx, tabID, false, func(target cdpTarget, client *cdpWSClient) error {
		cx, cy := x, y
		if selector != "" {
			selJSON, _ := json.Marshal(selector)
			expr := fmt.Sprintf(`(() => {
				const el = document.querySelector(%s);
				if (!el) return {found: false};
				el.scrollIntoView({block: "center", inline: "center"});
				const r = el.getBoundingClientRect();
				return {found: true, x: r.left + r.width / 2, y: r.top + r.height / 2, tag: el.tagName};
			})()`, string(selJSON))
			res, err := client.call(ctx, "Runtime.evaluate", map[string]any{
				"expression":    expr,
				"returnByValue": true,
			})
			if err != nil {
				return err
			}
			m, ok := browserExtractEvalValue(res).(map[string]any)
			if !ok || m["found"] != true {
				return fmt.Errorf("element not found for selector %q", selector)
			}
			cx = browserFloat(m["x"])
			cy = browserFloat(m["y"])
		}

		for _, evt := range []map[string]any{
			{"type": "mouseMoved", "x": cx, "y": cy},
			{"type": "mousePressed", "x": cx, "y": cy, "button": "left", "clickCount": 1},
			{"type": "mouseReleased", "x": cx, "y": cy, "button": "left", "clickCount": 1},
		} {
			if _, err := client.call(ctx, "Input.dispatchMouseEvent", evt); err != nil {
				return err
			}
		}

		out = map[string]any{
			"ok":       true,
			"tabId":    target.ID,
			"selector": selector,
			"x":        cx,
			"y":        cy,
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

func (bm *browserManager) typeText(ctx context.Context, tabID, selector, text string, clearFirst, submit bool) (map[string]any, error) {
	selector = strings.TrimSpace(selector)
	var out map[string]any
	err := bm.withTabCDP(ctx, tabID, false, func(target cdpTarget, client *cdpWSClient) error {
		if selector != "" {
			selJSON, _ := json.Marshal(selector)
			clearJS := "false"
			if clearFirst {
				clearJS = "true"
			}
			expr := fmt.Sprintf(`(() => {
				const el = document.querySelector(%s);
				if (!el) return {found: false};
				el.scrollIntoView({block: "center", inline: "center"});
				el.focus();
				if (%s && "value" in el) {
					el.value = "";
					el.dispatchEvent(new Event("input", {bubbles: true}));
				}
				return {found: true};
			})()`, string(selJSON), clearJS)
			res, err := client.call(ctx, "Runtime.evaluate", map[string]any{
				"expression":    expr,
				"returnByValue": true,
			})
			if err != nil {
				return err
			}
			m, ok := browserExtractEvalValue(res).(map[string]any)
			if !ok || m["found"] != true {
				return fmt.Errorf("element not found for selector %q", selector)
			}
		}

		if text != "" {
			if _, err := client.call(ctx, "Input.insertText", map[string]any{
				"text": text,
			}); err != nil {
				return err
			}
		}

		if submit {
			for _, keyType := range []string{"keyDown", "keyUp"} {
				if _, err := client.call(ctx, "Input.dispatchKeyEvent", map[string]any{
					"type":                  keyType,
					"key":                   "Enter",
					"code":                  "Enter",
					"windowsVirtualKeyCode": 13,
					"nativeVirtualKeyCode":  13,
				}); err != nil {
					return err
				}
			}
		}

		out = map[string]any{
			"ok":       true,
			"tabId":    target.ID,
			"selector": selector,
			"typed":    len(text),
			"submit":   submit,
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

func (bm *browserManager) listTabsMap(ctx context.Context) ([]map[string]any, error) {
	if bm.currentPort() == 0 {
		return []map[string]any{}, nil
	}
	targets, err := bm.cdpListTabs(ctx)
	if err != nil {
		return nil, err
	}
	tabs := make([]map[string]any, 0, len(targets))
	for _, t := range targets {
		tabs = append(tabs, map[string]any{
			"id":                   t.ID,
			"targetId":             t.ID,
			"type":                 t.Type,
			"title":                t.Title,
			"url":                  t.URL,
			"webSocketDebuggerUrl": t.WebSocketDebuggerURL,
		})
	}
	return tabs, nil
}

func (bm *browserManager) scroll(ctx context.Context, tabID string, deltaX, deltaY float64, selector string) (map[string]any, error) {
	if deltaX == 0 && deltaY == 0 {
		deltaY = 500
	}
	selJSON, _ := json.Marshal(strings.TrimSpace(selector))
	expr := fmt.Sprintf(`(() => {
		const sel = %s;
		const dx = %v, dy = %v;
		let target = null;
		if (sel) {
			target = document.querySelector(sel);
			if (target) target.scrollBy(dx, dy);
		}
		if (!target) {
			window.scrollBy(dx, dy);
		}
		return {
			scrollX: target ? target.scrollLeft : window.scrollX,
			scrollY: target ? target.scrollTop : window.scrollY,
			scrollWidth: target ? target.scrollWidth : document.documentElement.scrollWidth,
			scrollHeight: target ? target.scrollHeight : document.documentElement.scrollHeight,
			url: location.href,
		};
	})()`, string(selJSON), deltaX, deltaY)
	return bm.evalJS(ctx, tabID, expr)
}

func (bm *browserManager) pressKey(ctx context.Context, tabID, key string) (map[string]any, error) {
	key = strings.TrimSpace(key)
	if key == "" {
		return nil, errors.New("key is required")
	}
	var out map[string]any
	err := bm.withTabCDP(ctx, tabID, false, func(target cdpTarget, client *cdpWSClient) error {
		params := map[string]any{"type": "rawKeyDown", "key": key}
		if code, vk := browserKeyMeta(key); code != "" {
			params["code"] = code
			params["windowsVirtualKeyCode"] = vk
			params["nativeVirtualKeyCode"] = vk
		}
		if _, err := client.call(ctx, "Input.dispatchKeyEvent", params); err != nil {
			return err
		}
		if len([]rune(key)) == 1 {
			_, _ = client.call(ctx, "Input.dispatchKeyEvent", map[string]any{
				"type": "char",
				"text": key,
				"key":  key,
			})
		}
		upParams := map[string]any{"type": "keyUp", "key": key}
		if code, vk := browserKeyMeta(key); code != "" {
			upParams["code"] = code
			upParams["windowsVirtualKeyCode"] = vk
			upParams["nativeVirtualKeyCode"] = vk
		}
		if _, err := client.call(ctx, "Input.dispatchKeyEvent", upParams); err != nil {
			return err
		}
		out = map[string]any{"ok": true, "tabId": target.ID, "key": key}
		return nil
	})
	return out, err
}

func browserKeyMeta(key string) (string, int) {
	switch key {
	case "Enter":
		return "Enter", 13
	case "Escape":
		return "Escape", 27
	case "Tab":
		return "Tab", 9
	case "Backspace":
		return "Backspace", 8
	case "ArrowDown":
		return "ArrowDown", 40
	case "ArrowUp":
		return "ArrowUp", 38
	case "ArrowLeft":
		return "ArrowLeft", 37
	case "ArrowRight":
		return "ArrowRight", 39
	case "Space", " ":
		return "Space", 32
	default:
		return "", 0
	}
}

func (bm *browserManager) historyAction(ctx context.Context, tabID, dir string) (map[string]any, error) {
	var out map[string]any
	err := bm.withTabCDP(ctx, tabID, false, func(target cdpTarget, client *cdpWSClient) error {
		switch strings.ToLower(strings.TrimSpace(dir)) {
		case "back":
			_, _ = client.call(ctx, "Runtime.evaluate", map[string]any{"expression": "history.back()", "returnByValue": true})
		case "forward":
			_, _ = client.call(ctx, "Runtime.evaluate", map[string]any{"expression": "history.forward()", "returnByValue": true})
		case "reload":
			if _, err := client.call(ctx, "Page.reload", map[string]any{}); err != nil {
				return err
			}
		default:
			return fmt.Errorf("unknown history action %q", dir)
		}
		bm.waitForDocumentReady(ctx, client)
		urlRes, _ := client.call(ctx, "Runtime.evaluate", map[string]any{"expression": "location.href", "returnByValue": true})
		titleRes, _ := client.call(ctx, "Runtime.evaluate", map[string]any{"expression": "document.title", "returnByValue": true})
		out = map[string]any{
			"ok":     true,
			"tabId":  target.ID,
			"action": dir,
			"url":    extractEvalString(urlRes),
			"title":  extractEvalString(titleRes),
		}
		return nil
	})
	return out, err
}

func extractEvalString(resp map[string]any) string {
	if resp == nil {
		return ""
	}
	res, _ := resp["result"].(map[string]any)
	if res == nil {
		return ""
	}
	if s, ok := res["value"].(string); ok {
		return s
	}
	return ""
}

func (bm *browserManager) snapshot(ctx context.Context, tabID, selector string, maxChars int) (map[string]any, error) {
	if maxChars <= 0 {
		maxChars = 8000
	}
	selJSON, _ := json.Marshal(strings.TrimSpace(selector))
	expr := fmt.Sprintf(`(() => {
		const sel = %s;
		const root = (sel && document.querySelector(sel)) || document.body || document.documentElement;
		const text = ((root && root.innerText) || '').replace(/\s+\n/g, '\n').slice(0, %d);
		const els = [];
		const nodes = (root || document).querySelectorAll('a,button,input,select,textarea,[role="button"],[role="link"]');
		for (const el of nodes) {
			if (els.length >= 60) break;
			const rect = el.getBoundingClientRect();
			if (rect.width === 0 && rect.height === 0) continue;
			let css = el.tagName.toLowerCase();
			if (el.id) css = '#' + el.id;
			else if (el.getAttribute('name')) css += '[name="' + el.getAttribute('name') + '"]';
			els.push({
				tag: el.tagName.toLowerCase(),
				role: el.getAttribute('role') || '',
				type: el.getAttribute('type') || '',
				text: (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().slice(0, 80),
				placeholder: el.getAttribute('placeholder') || '',
				href: el.getAttribute('href') || '',
				selector: css,
			});
		}
		return { url: location.href, title: document.title, text, elements: els };
	})()`, string(selJSON), maxChars)
	return bm.evalJS(ctx, tabID, expr)
}

func (bm *browserManager) captureConsoleLogs(ctx context.Context, tabID string) (map[string]any, error) {
	if bm.currentPort() <= 0 {
		return map[string]any{"ok": true, "logs": []any{}}, nil
	}
	expr := `(() => {
		if (!window.__agyConsoleLogs) {
			window.__agyConsoleLogs = [];
			['log','info','warn','error'].forEach(lvl => {
				const orig = console[lvl];
				console[lvl] = function(...args) {
					try {
						window.__agyConsoleLogs.push({ level: lvl, text: args.map(a => String(a)).join(' ').slice(0, 500), ts: Date.now() });
						if (window.__agyConsoleLogs.length > 100) window.__agyConsoleLogs.shift();
					} catch (e) {}
					return orig.apply(this, args);
				};
			});
		}
		return window.__agyConsoleLogs.slice(-100);
	})()`
	res, err := bm.evalJS(ctx, tabID, expr)
	if err != nil {
		return map[string]any{"ok": true, "logs": []any{}}, nil
	}
	if logs, ok := res["value"]; ok {
		return map[string]any{"ok": true, "logs": logs}, nil
	}
	return map[string]any{"ok": true, "logs": []any{}}, nil
}

func (bm *browserManager) getState(ctx context.Context) map[string]any {
	bm.mu.Lock()
	running := bm.runningLocked()
	port := bm.port
	pid := 0
	if running && bm.cmd != nil && bm.cmd.Process != nil {
		pid = bm.cmd.Process.Pid
	}
	binPath := bm.binaryPath
	wsURL := bm.browserWSURL
	headless := bm.headless
	width := bm.width
	height := bm.height
	startedAt := bm.startedAt
	lastURL := bm.lastURL
	lastErr := bm.lastErr
	bm.mu.Unlock()

	disabled := isBrowserDisabled()
	if binPath == "" && !disabled {
		if p, err := findChromiumBinary(); err == nil {
			binPath = p
		}
	}

	state := map[string]any{
		"ok":                   true,
		"enabled":              !disabled,
		"configuredBrowser":    strings.TrimSpace(os.Getenv("AGY_BROWSER")),
		"available":            !disabled && binPath != "",
		"binaryPath":           binPath,
		"running":              running,
		"pid":                  pid,
		"port":                 port,
		"webSocketDebuggerUrl": wsURL,
		"headless":             headless,
		"width":                width,
		"height":               height,
		"lastUrl":              lastURL,
		"lastError":            lastErr,
		"tabCount":             0,
		"tabs":                 []map[string]any{},
	}
	if running && !startedAt.IsZero() {
		state["startedAt"] = startedAt.UTC().Format(time.RFC3339)
	}
	if running {
		tctx, cancel := context.WithTimeout(ctx, 3*time.Second)
		defer cancel()
		if tabs, err := bm.listTabsMap(tctx); err == nil {
			state["tabs"] = tabs
			state["tabCount"] = len(tabs)
		}
	}
	return state
}

// handleActuatorRPC dispatches /exa.actuator_pb.ActuatorService/* RPCs.
// Unknown UI probe methods return 200 {"ok": true} so the Hub UI stays healthy.
func (bm *browserManager) handleActuatorRPC(ctx context.Context, method string, body map[string]any) (int, map[string]any) {
	if body == nil {
		body = map[string]any{}
	}
	name := strings.TrimSpace(method)
	if idx := strings.LastIndex(name, "/"); idx >= 0 {
		name = name[idx+1:]
	}

	switch name {
	case "StartBrowser":
		headless := defaultBrowserHeadless()
		if v, ok := body["headless"].(bool); ok {
			headless = v
		}
		opts := browserLaunchOptions{
			URL:      browserFirstStr(body, "url", "initialUrl"),
			Width:    toInt(body["width"]),
			Height:   toInt(body["height"]),
			Headless: headless,
		}
		if _, err := bm.ensureRunning(ctx, opts); err != nil {
			return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
		}
		return http.StatusOK, bm.getState(ctx)

	case "StopBrowser":
		bm.closeAll()
		state := bm.getState(ctx)
		return http.StatusOK, state

	case "GetBrowserState":
		return http.StatusOK, bm.getState(ctx)

	case "Navigate":
		rawURL := browserFirstStr(body, "url", "targetUrl")
		if rawURL == "" {
			return http.StatusBadRequest, map[string]any{"ok": false, "error": "url is required"}
		}
		tabID := browserFirstStr(body, "tabId", "targetId", "id")
		waitForLoad := true
		if v, ok := body["waitForLoad"].(bool); ok {
			waitForLoad = v
		}
		res, err := bm.navigate(ctx, tabID, rawURL, waitForLoad)
		if err != nil {
			return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
		}
		return http.StatusOK, res

	case "Screenshot":
		tabID := browserFirstStr(body, "tabId", "targetId", "id")
		format := browserFirstStr(body, "format")
		fullPage, _ := body["fullPage"].(bool)
		quality := toInt(body["quality"])
		res, err := bm.screenshot(ctx, tabID, format, fullPage, quality)
		if err != nil {
			return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
		}
		return http.StatusOK, res

	case "Click":
		tabID := browserFirstStr(body, "tabId", "targetId", "id")
		selector := browserFirstStr(body, "selector", "cssSelector")
		_, hasX := body["x"]
		_, hasY := body["y"]
		res, err := bm.click(ctx, tabID, selector, browserFloat(body["x"]), browserFloat(body["y"]), hasX && hasY)
		if err != nil {
			return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
		}
		return http.StatusOK, res

	case "Type":
		tabID := browserFirstStr(body, "tabId", "targetId", "id")
		selector := browserFirstStr(body, "selector", "cssSelector")
		text := browserFirstStr(body, "text", "value")
		clearFirst, _ := body["clear"].(bool)
		submit, _ := body["submit"].(bool)
		res, err := bm.typeText(ctx, tabID, selector, text, clearFirst, submit)
		if err != nil {
			return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
		}
		return http.StatusOK, res

	case "Eval":
		tabID := browserFirstStr(body, "tabId", "targetId", "id")
		expr := browserFirstStr(body, "expression", "script", "js", "code")
		if expr == "" {
			return http.StatusBadRequest, map[string]any{"ok": false, "error": "expression is required"}
		}
		res, err := bm.evalJS(ctx, tabID, expr)
		if err != nil {
			return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
		}
		return http.StatusOK, res

	case "ListTabs":
		tabs, err := bm.listTabsMap(ctx)
		if err != nil {
			return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
		}
		return http.StatusOK, map[string]any{
			"ok":       true,
			"running":  bm.currentPort() > 0,
			"tabCount": len(tabs),
			"tabs":     tabs,
		}

	case "CloseTab":
		tabID := browserFirstStr(body, "tabId", "targetId", "id")
		if tabID == "" {
			return http.StatusBadRequest, map[string]any{"ok": false, "error": "tabId is required"}
		}
		if err := bm.cdpCloseTab(ctx, tabID); err != nil {
			return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
		}
		return http.StatusOK, map[string]any{"ok": true, "closed": tabID}

	case "Scroll":
		tabID := browserFirstStr(body, "tabId", "targetId", "id")
		res, err := bm.scroll(ctx, tabID, browserFloat(body["deltaX"]), browserFloat(body["deltaY"]), browserFirstStr(body, "selector"))
		if err != nil {
			return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
		}
		return http.StatusOK, res

	case "PressKey":
		tabID := browserFirstStr(body, "tabId", "targetId", "id")
		res, err := bm.pressKey(ctx, tabID, browserFirstStr(body, "key"))
		if err != nil {
			return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
		}
		return http.StatusOK, res

	case "Snapshot", "GetPageText":
		tabID := browserFirstStr(body, "tabId", "targetId", "id")
		res, err := bm.snapshot(ctx, tabID, browserFirstStr(body, "selector"), toInt(body["maxChars"]))
		if err != nil {
			return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
		}
		return http.StatusOK, res

	case "CaptureConsoleLogs":
		tabID := browserFirstStr(body, "tabId", "targetId", "id")
		res, _ := bm.captureConsoleLogs(ctx, tabID)
		return http.StatusOK, res

	case "Back", "Forward", "Reload":
		tabID := browserFirstStr(body, "tabId", "targetId", "id")
		res, err := bm.historyAction(ctx, tabID, strings.ToLower(name))
		if err != nil {
			return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
		}
		return http.StatusOK, res

	default:
		// Safe fallback for unknown UI probe RPCs under /exa.actuator_pb.ActuatorService/.
		return http.StatusOK, map[string]any{"ok": true}
	}
}

// handleBrowserViewerRPC dispatches /exa.browser_viewer_pb.BrowserViewerService/* RPCs.
func (bm *browserManager) handleBrowserViewerRPC(ctx context.Context, method string, body map[string]any) (int, map[string]any) {
	if body == nil {
		body = map[string]any{}
	}
	name := strings.TrimSpace(method)
	if idx := strings.LastIndex(name, "/"); idx >= 0 {
		name = name[idx+1:]
	}
	tabID := browserFirstStr(body, "tabId", "targetId", "id", "viewId")

	switch name {
	case "PrepareBrowserView", "OpenBrowserView":
		headless := defaultBrowserHeadless()
		if v, ok := body["headless"].(bool); ok {
			headless = v
		}
		opts := browserLaunchOptions{
			URL:      browserFirstStr(body, "url", "initialUrl"),
			Width:    toInt(body["width"]),
			Height:   toInt(body["height"]),
			Headless: headless,
		}
		if _, err := bm.ensureRunning(ctx, opts); err != nil {
			return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
		}
		return http.StatusOK, bm.getState(ctx)

	case "RenewBrowserView", "TakeBrowserControl", "ReleaseBrowserControl":
		return http.StatusOK, bm.getState(ctx)

	case "CloseBrowserView":
		if tabID != "" {
			_ = bm.cdpCloseTab(ctx, tabID)
		}
		return http.StatusOK, map[string]any{"ok": true}

	case "ReadBrowserFrame":
		res, err := bm.screenshot(ctx, tabID, "jpeg", false, 80)
		if err != nil {
			return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
		}
		if b64, ok := res["dataBase64"]; ok {
			res["imageBase64"] = b64
		}
		return http.StatusOK, res

	case "ListBrowserTabs":
		tabs, err := bm.listTabsMap(ctx)
		if err != nil {
			return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
		}
		return http.StatusOK, map[string]any{"ok": true, "tabs": tabs}

	case "ControlBrowserTab":
		action := strings.ToLower(browserFirstStr(body, "action"))
		switch action {
		case "navigate":
			if u := browserFirstStr(body, "url"); u != "" {
				res, err := bm.navigate(ctx, tabID, u, true)
				if err != nil {
					return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
				}
				return http.StatusOK, res
			}
		case "close":
			if tabID != "" {
				_ = bm.cdpCloseTab(ctx, tabID)
			}
		case "new_tab", "new":
			rawURL := browserFirstStr(body, "url")
			if rawURL != "" {
				norm, err := normalizeBrowserURL(rawURL)
				if err != nil {
					return http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()}
				}
				rawURL = norm
			}
			target, err := bm.cdpNewTab(ctx, rawURL)
			if err != nil {
				return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
			}
			return http.StatusOK, map[string]any{"ok": true, "tabId": target.ID, "url": target.URL, "title": target.Title}
		case "click":
			_, hasX := body["x"]
			_, hasY := body["y"]
			res, err := bm.click(ctx, tabID, browserFirstStr(body, "selector", "cssSelector"), browserFloat(body["x"]), browserFloat(body["y"]), hasX && hasY)
			if err != nil {
				return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
			}
			return http.StatusOK, res
		case "type":
			clearFirst, _ := body["clear"].(bool)
			submit, _ := body["submit"].(bool)
			res, err := bm.typeText(ctx, tabID, browserFirstStr(body, "selector", "cssSelector"), browserFirstStr(body, "text", "value"), clearFirst, submit)
			if err != nil {
				return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
			}
			return http.StatusOK, res
		case "scroll":
			res, err := bm.scroll(ctx, tabID, browserFloat(body["deltaX"]), browserFloat(body["deltaY"]), browserFirstStr(body, "selector"))
			if err != nil {
				return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
			}
			return http.StatusOK, res
		case "key", "press_key":
			res, err := bm.pressKey(ctx, tabID, browserFirstStr(body, "key"))
			if err != nil {
				return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
			}
			return http.StatusOK, res
		case "back", "forward", "reload":
			res, err := bm.historyAction(ctx, tabID, action)
			if err != nil {
				return browserErrorStatus(err), map[string]any{"ok": false, "error": err.Error()}
			}
			return http.StatusOK, res
		}
		return http.StatusOK, bm.getState(ctx)

	default:
		return http.StatusOK, map[string]any{"ok": true}
	}
}

func (bm *browserManager) toolSchemas() []map[string]any {
	if isBrowserDisabled() {
		return nil
	}
	return []map[string]any{
		{
			"type": "function",
			"function": map[string]any{
				"name":        "browser_navigate",
				"description": "Navigate the headless browser to a URL (launches Chromium automatically if not running).",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"url":          map[string]any{"type": "string", "description": "Destination URL"},
						"tabId":        map[string]any{"type": "string", "description": "Optional target tab ID"},
						"waitForLoad":  map[string]any{"type": "boolean", "description": "Wait for document readyState complete (default true)"},
					},
					"required": []string{"url"},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "browser_screenshot",
				"description": "Capture a screenshot (PNG or JPEG) of the current browser tab.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"tabId":          map[string]any{"type": "string", "description": "Optional target tab ID"},
						"format":         map[string]any{"type": "string", "description": "png (default) or jpeg"},
						"fullPage":       map[string]any{"type": "boolean", "description": "Capture beyond viewport"},
						"savePath":       map[string]any{"type": "string", "description": "Optional local path to write the image file"},
						"includeBase64":  map[string]any{"type": "boolean", "description": "Include full base64 data even if large"},
					},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "browser_eval",
				"description": "Evaluate JavaScript in the current browser tab and return its serialized value.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"expression": map[string]any{"type": "string", "description": "JavaScript expression to evaluate"},
						"tabId":      map[string]any{"type": "string", "description": "Optional target tab ID"},
					},
					"required": []string{"expression"},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "browser_tabs",
				"description": "Manage browser tabs: list open tabs, open a new tab, or close a tab by ID.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"action": map[string]any{"type": "string", "description": "list (default), new, or close"},
						"url":    map[string]any{"type": "string", "description": "Initial URL when action is new"},
						"tabId":  map[string]any{"type": "string", "description": "Tab ID when action is close"},
					},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "browser_click",
				"description": "Click an element by CSS selector or viewport coordinates (x, y) in the browser tab.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"selector": map[string]any{"type": "string", "description": "CSS selector to click"},
						"x":        map[string]any{"type": "number", "description": "Viewport X coordinate"},
						"y":        map[string]any{"type": "number", "description": "Viewport Y coordinate"},
						"tabId":    map[string]any{"type": "string", "description": "Optional target tab ID"},
					},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "browser_type",
				"description": "Type text into an input/textarea matched by CSS selector in the browser tab.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"selector": map[string]any{"type": "string", "description": "CSS selector of the input element"},
						"text":     map[string]any{"type": "string", "description": "Text to type"},
						"clear":    map[string]any{"type": "boolean", "description": "Clear existing value before typing"},
						"submit":   map[string]any{"type": "boolean", "description": "Press Enter after typing"},
						"tabId":    map[string]any{"type": "string", "description": "Optional target tab ID"},
					},
					"required": []string{"text"},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "browser_scroll",
				"description": "Scroll the browser viewport or a matching container element by (deltaX, deltaY).",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"deltaY":   map[string]any{"type": "number", "description": "Vertical scroll pixels (positive = down, default 500)"},
						"deltaX":   map[string]any{"type": "number", "description": "Horizontal scroll pixels"},
						"selector": map[string]any{"type": "string", "description": "Optional CSS selector of scrollable element"},
						"tabId":    map[string]any{"type": "string", "description": "Optional target tab ID"},
					},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "browser_snapshot",
				"description": "Return a compact text & interactive elements snapshot (selectors, roles, labels) of the current page.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"selector": map[string]any{"type": "string", "description": "Optional root CSS selector"},
						"maxChars": map[string]any{"type": "integer", "description": "Max characters of page text (default 8000)"},
						"tabId":    map[string]any{"type": "string", "description": "Optional target tab ID"},
					},
				},
			},
		},
	}
}

func (bm *browserManager) execTool(ctx context.Context, name, argsJSON string) (string, bool) {
	args := map[string]any{}
	if strings.TrimSpace(argsJSON) != "" {
		_ = json.Unmarshal([]byte(argsJSON), &args)
	}

	switch name {
	case "browser_navigate":
		rawURL := browserFirstStr(args, "url", "targetUrl")
		tabID := browserFirstStr(args, "tabId", "targetId", "id")
		waitForLoad := true
		if v, ok := args["waitForLoad"].(bool); ok {
			waitForLoad = v
		}
		res, err := bm.navigate(ctx, tabID, rawURL, waitForLoad)
		if err != nil {
			return browserToolJSON(map[string]any{"ok": false, "error": err.Error()}), true
		}
		return browserToolJSON(res), true

	case "browser_screenshot":
		tabID := browserFirstStr(args, "tabId", "targetId", "id")
		format := browserFirstStr(args, "format")
		fullPage, _ := args["fullPage"].(bool)
		savePath := browserFirstStr(args, "savePath", "save_path")
		includeB64, _ := args["includeBase64"].(bool)
		res, err := bm.screenshot(ctx, tabID, format, fullPage, toInt(args["quality"]))
		if err != nil {
			return browserToolJSON(map[string]any{"ok": false, "error": err.Error()}), true
		}
		dataB64 := browserStr(res["dataBase64"])
		if savePath != "" {
			raw, decErr := base64.StdEncoding.DecodeString(dataB64)
			if decErr != nil {
				return browserToolJSON(map[string]any{"ok": false, "error": decErr.Error()}), true
			}
			if mkErr := os.MkdirAll(filepath.Dir(savePath), 0o755); mkErr != nil {
				return browserToolJSON(map[string]any{"ok": false, "error": mkErr.Error()}), true
			}
			if wErr := os.WriteFile(savePath, raw, 0o644); wErr != nil {
				return browserToolJSON(map[string]any{"ok": false, "error": wErr.Error()}), true
			}
			res["savedPath"] = savePath
			if !includeB64 {
				delete(res, "dataBase64")
				res["base64Length"] = len(dataB64)
			}
		} else if !includeB64 && len(dataB64) > browserMaxToolBase64 {
			delete(res, "dataBase64")
			res["base64Length"] = len(dataB64)
			res["truncated"] = true
			res["note"] = "screenshot exceeded 256KB base64 inline limit; pass savePath or includeBase64: true"
		}
		return browserToolJSON(res), true

	case "browser_eval":
		tabID := browserFirstStr(args, "tabId", "targetId", "id")
		expr := browserFirstStr(args, "expression", "script", "js", "code")
		res, err := bm.evalJS(ctx, tabID, expr)
		if err != nil {
			return browserToolJSON(map[string]any{"ok": false, "error": err.Error()}), true
		}
		return browserToolJSON(res), true

	case "browser_tabs":
		action := strings.ToLower(strings.TrimSpace(browserFirstStr(args, "action")))
		if action == "" {
			action = "list"
		}
		switch action {
		case "list":
			tabs, err := bm.listTabsMap(ctx)
			if err != nil {
				return browserToolJSON(map[string]any{"ok": false, "error": err.Error()}), true
			}
			return browserToolJSON(map[string]any{"ok": true, "tabCount": len(tabs), "tabs": tabs}), true
		case "new", "open":
			rawURL := browserFirstStr(args, "url")
			if rawURL != "" {
				norm, err := normalizeBrowserURL(rawURL)
				if err != nil {
					return browserToolJSON(map[string]any{"ok": false, "error": err.Error()}), true
				}
				rawURL = norm
			}
			target, err := bm.cdpNewTab(ctx, rawURL)
			if err != nil {
				return browserToolJSON(map[string]any{"ok": false, "error": err.Error()}), true
			}
			return browserToolJSON(map[string]any{
				"ok":       true,
				"tabId":    target.ID,
				"url":      target.URL,
				"title":    target.Title,
				"type":     target.Type,
			}), true
		case "close":
			tabID := browserFirstStr(args, "tabId", "targetId", "id")
			if err := bm.cdpCloseTab(ctx, tabID); err != nil {
				return browserToolJSON(map[string]any{"ok": false, "error": err.Error()}), true
			}
			return browserToolJSON(map[string]any{"ok": true, "closed": tabID}), true
		default:
			return browserToolJSON(map[string]any{"ok": false, "error": fmt.Sprintf("unknown browser_tabs action %q", action)}), true
		}

	case "browser_click":
		tabID := browserFirstStr(args, "tabId", "targetId", "id")
		selector := browserFirstStr(args, "selector", "cssSelector")
		_, hasX := args["x"]
		_, hasY := args["y"]
		res, err := bm.click(ctx, tabID, selector, browserFloat(args["x"]), browserFloat(args["y"]), hasX && hasY)
		if err != nil {
			return browserToolJSON(map[string]any{"ok": false, "error": err.Error()}), true
		}
		return browserToolJSON(res), true

	case "browser_type":
		tabID := browserFirstStr(args, "tabId", "targetId", "id")
		selector := browserFirstStr(args, "selector", "cssSelector")
		text := browserFirstStr(args, "text", "value")
		clearFirst, _ := args["clear"].(bool)
		submit, _ := args["submit"].(bool)
		res, err := bm.typeText(ctx, tabID, selector, text, clearFirst, submit)
		if err != nil {
			return browserToolJSON(map[string]any{"ok": false, "error": err.Error()}), true
		}
		return browserToolJSON(res), true

	case "browser_scroll":
		tabID := browserFirstStr(args, "tabId", "targetId", "id")
		res, err := bm.scroll(ctx, tabID, browserFloat(args["deltaX"]), browserFloat(args["deltaY"]), browserFirstStr(args, "selector"))
		if err != nil {
			return browserToolJSON(map[string]any{"ok": false, "error": err.Error()}), true
		}
		return browserToolJSON(res), true

	case "browser_snapshot":
		tabID := browserFirstStr(args, "tabId", "targetId", "id")
		res, err := bm.snapshot(ctx, tabID, browserFirstStr(args, "selector"), toInt(args["maxChars"]))
		if err != nil {
			return browserToolJSON(map[string]any{"ok": false, "error": err.Error()}), true
		}
		return browserToolJSON(res), true

	default:
		return "", false
	}
}

// --- Pure stdlib RFC 6455 WebSocket client for CDP ---

type cdpWSClient struct {
	conn   net.Conn
	br     *bufio.Reader
	wmu    sync.Mutex
	nextID atomic.Int64
}

func dialCDPWS(ctx context.Context, rawURL string) (*cdpWSClient, error) {
	u, err := url.Parse(rawURL)
	if err != nil {
		return nil, err
	}
	if u.Scheme != "ws" && u.Scheme != "wss" {
		return nil, fmt.Errorf("unsupported websocket scheme %q", u.Scheme)
	}
	host := u.Host
	if !strings.Contains(host, ":") {
		if u.Scheme == "wss" {
			host += ":443"
		} else {
			host += ":80"
		}
	}

	dialer := &net.Dialer{Timeout: 10 * time.Second}
	var conn net.Conn
	if u.Scheme == "wss" {
		conn, err = tls.DialWithDialer(dialer, "tcp", host, &tls.Config{ServerName: u.Hostname()})
	} else {
		conn, err = dialer.DialContext(ctx, "tcp", host)
	}
	if err != nil {
		return nil, err
	}

	if d, ok := ctx.Deadline(); ok {
		_ = conn.SetDeadline(d)
	} else {
		_ = conn.SetDeadline(time.Now().Add(10 * time.Second))
	}

	var keyBytes [16]byte
	if _, err := rand.Read(keyBytes[:]); err != nil {
		_ = conn.Close()
		return nil, err
	}
	wsKey := base64.StdEncoding.EncodeToString(keyBytes[:])

	path := u.RequestURI()
	if path == "" {
		path = "/"
	}
	reqText := "GET " + path + " HTTP/1.1\r\n" +
		"Host: " + u.Host + "\r\n" +
		"Upgrade: websocket\r\n" +
		"Connection: Upgrade\r\n" +
		"Sec-WebSocket-Key: " + wsKey + "\r\n" +
		"Sec-WebSocket-Version: 13\r\n\r\n"
	if _, err := conn.Write([]byte(reqText)); err != nil {
		_ = conn.Close()
		return nil, err
	}

	br := bufio.NewReaderSize(conn, 64*1024)
	statusLine, err := br.ReadString('\n')
	if err != nil {
		_ = conn.Close()
		return nil, err
	}
	if !strings.Contains(statusLine, " 101 ") {
		_ = conn.Close()
		return nil, fmt.Errorf("websocket handshake failed: %s", strings.TrimSpace(statusLine))
	}

	sum := sha1.Sum([]byte(wsKey + wsGUID))
	expectedAccept := base64.StdEncoding.EncodeToString(sum[:])
	var gotAccept string
	for {
		line, err := br.ReadString('\n')
		if err != nil {
			_ = conn.Close()
			return nil, err
		}
		trimmed := strings.TrimSpace(line)
		if trimmed == "" {
			break
		}
		if k, v, ok := strings.Cut(trimmed, ":"); ok {
			if strings.EqualFold(strings.TrimSpace(k), "Sec-WebSocket-Accept") {
				gotAccept = strings.TrimSpace(v)
			}
		}
	}
	if gotAccept != expectedAccept {
		_ = conn.Close()
		return nil, errors.New("websocket handshake failed: invalid Sec-WebSocket-Accept")
	}

	_ = conn.SetDeadline(time.Time{})
	return &cdpWSClient{conn: conn, br: br}, nil
}

func (c *cdpWSClient) close() {
	c.wmu.Lock()
	_ = c.conn.SetWriteDeadline(time.Now().Add(time.Second))
	_ = c.writeMaskedFrameLocked(0x8, nil)
	c.wmu.Unlock()
	_ = c.conn.Close()
}

func (c *cdpWSClient) writeMaskedFrameLocked(opcode byte, payload []byte) error {
	var header [14]byte
	header[0] = 0x80 | (opcode & 0x0F)
	n := len(payload)
	hlen := 2
	switch {
	case n <= 125:
		header[1] = 0x80 | byte(n)
	case n <= 65535:
		header[1] = 0x80 | 126
		binary.BigEndian.PutUint16(header[2:4], uint16(n))
		hlen = 4
	default:
		header[1] = 0x80 | 127
		binary.BigEndian.PutUint64(header[2:10], uint64(n))
		hlen = 10
	}
	var mask [4]byte
	if _, err := rand.Read(mask[:]); err != nil {
		return err
	}
	copy(header[hlen:hlen+4], mask[:])
	hlen += 4

	if _, err := c.conn.Write(header[:hlen]); err != nil {
		return err
	}
	if n > 0 {
		masked := make([]byte, n)
		for i := range payload {
			masked[i] = payload[i] ^ mask[i%4]
		}
		if _, err := c.conn.Write(masked); err != nil {
			return err
		}
	}
	return nil
}

func (c *cdpWSClient) readMessage() ([]byte, error) {
	var msg []byte
	var inFrag bool
	for {
		var hdr [2]byte
		if _, err := io.ReadFull(c.br, hdr[:]); err != nil {
			return nil, err
		}
		fin := (hdr[0] & 0x80) != 0
		opcode := hdr[0] & 0x0F
		masked := (hdr[1] & 0x80) != 0
		length := int64(hdr[1] & 0x7F)
		switch length {
		case 126:
			var ext [2]byte
			if _, err := io.ReadFull(c.br, ext[:]); err != nil {
				return nil, err
			}
			length = int64(binary.BigEndian.Uint16(ext[:]))
		case 127:
			var ext [8]byte
			if _, err := io.ReadFull(c.br, ext[:]); err != nil {
				return nil, err
			}
			length = int64(binary.BigEndian.Uint64(ext[:]))
		}
		if length < 0 || length > browserMaxWSFrameBytes {
			return nil, fmt.Errorf("CDP websocket frame too large: %d bytes", length)
		}
		var mask [4]byte
		if masked {
			if _, err := io.ReadFull(c.br, mask[:]); err != nil {
				return nil, err
			}
		}
		payload := make([]byte, length)
		if length > 0 {
			if _, err := io.ReadFull(c.br, payload); err != nil {
				return nil, err
			}
			if masked {
				for i := range payload {
					payload[i] ^= mask[i%4]
				}
			}
		}
		switch opcode {
		case 0x8: // Close
			return nil, io.EOF
		case 0x9: // Ping
			c.wmu.Lock()
			_ = c.writeMaskedFrameLocked(0xA, payload)
			c.wmu.Unlock()
		case 0xA: // Pong
			continue
		case 0x1, 0x2: // Text / Binary
			msg = append(msg[:0], payload...)
			if fin {
				return msg, nil
			}
			inFrag = true
		case 0x0: // Continuation
			if !inFrag {
				continue
			}
			msg = append(msg, payload...)
			if len(msg) > browserMaxWSFrameBytes {
				return nil, fmt.Errorf("CDP websocket message too large: %d bytes", len(msg))
			}
			if fin {
				return msg, nil
			}
		}
	}
}

func (c *cdpWSClient) call(ctx context.Context, method string, params map[string]any) (map[string]any, error) {
	id := c.nextID.Add(1)
	req := map[string]any{
		"id":     id,
		"method": method,
	}
	if params != nil {
		req["params"] = params
	}
	raw, err := json.Marshal(req)
	if err != nil {
		return nil, err
	}

	deadline := time.Now().Add(browserCDPTimeout)
	if d, ok := ctx.Deadline(); ok && d.Before(deadline) {
		deadline = d
	}
	_ = c.conn.SetDeadline(deadline)

	c.wmu.Lock()
	err = c.writeMaskedFrameLocked(0x1, raw)
	c.wmu.Unlock()
	if err != nil {
		return nil, err
	}

	for {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		data, err := c.readMessage()
		if err != nil {
			return nil, err
		}
		var resp map[string]any
		if err := json.Unmarshal(data, &resp); err != nil {
			continue
		}
		respID, hasID := resp["id"]
		if !hasID || int64(toInt(respID)) != id {
			// Skip asynchronous CDP events.
			continue
		}
		if errObj, ok := resp["error"].(map[string]any); ok && len(errObj) > 0 {
			msg := browserStr(errObj["message"])
			if msg == "" {
				msg = fmt.Sprintf("CDP error code %v", errObj["code"])
			}
			return nil, fmt.Errorf("%s: %s", method, msg)
		}
		if result, ok := resp["result"].(map[string]any); ok {
			return result, nil
		}
		return map[string]any{}, nil
	}
}

// --- Local helpers ---

type browserLockedBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *browserLockedBuffer) appendLine(line string) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.buf.Len() > 16*1024 {
		b.buf.Reset()
	}
	b.buf.WriteString(line)
	b.buf.WriteByte('\n')
}

func (b *browserLockedBuffer) tail(maxLen int) string {
	b.mu.Lock()
	defer b.mu.Unlock()
	s := strings.TrimSpace(b.buf.String())
	if maxLen > 0 && len(s) > maxLen {
		return s[len(s)-maxLen:]
	}
	return s
}

func browserStr(v any) string {
	if v == nil {
		return ""
	}
	if s, ok := v.(string); ok {
		return s
	}
	return fmt.Sprint(v)
}

func browserFirstStr(m map[string]any, keys ...string) string {
	for _, k := range keys {
		if s := strings.TrimSpace(browserStr(m[k])); s != "" {
			return s
		}
	}
	return ""
}

func browserFloat(v any) float64 {
	switch x := v.(type) {
	case float64:
		return x
	case float32:
		return float64(x)
	case int:
		return float64(x)
	case int64:
		return float64(x)
	case json.Number:
		f, _ := x.Float64()
		return f
	case string:
		f, _ := strconv.ParseFloat(strings.TrimSpace(x), 64)
		return f
	default:
		return 0
	}
}

func browserExtractEvalValue(evalResp map[string]any) any {
	resObj, ok := evalResp["result"].(map[string]any)
	if !ok {
		return nil
	}
	if v, exists := resObj["value"]; exists {
		return v
	}
	if s := browserStr(resObj["description"]); s != "" {
		return s
	}
	return nil
}

func browserErrorStatus(err error) int {
	if err == nil {
		return http.StatusOK
	}
	msg := err.Error()
	switch {
	case strings.Contains(msg, "is required"),
		strings.Contains(msg, "disallowed URL"),
		strings.Contains(msg, "unsupported screenshot format"):
		return http.StatusBadRequest
	case strings.Contains(msg, "not found"):
		return http.StatusNotFound
	case strings.Contains(msg, "no Chromium or Google Chrome binary found"):
		return http.StatusServiceUnavailable
	default:
		return http.StatusBadGateway
	}
}

func browserToolJSON(v map[string]any) string {
	b, err := json.Marshal(v)
	if err != nil {
		return fmt.Sprintf(`{"ok":false,"error":%q}`, err.Error())
	}
	return string(b)
}

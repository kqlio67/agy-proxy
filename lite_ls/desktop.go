package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

type desktopManager struct {
	enabled bool
}

func newDesktopManager() *desktopManager {
	env := strings.ToLower(strings.TrimSpace(os.Getenv("AGY_DESKTOP")))
	enabled := env != "0" && env != "false" && env != "off" && env != "no"
	return &desktopManager{enabled: enabled}
}

func (dm *desktopManager) toolsAvailable() map[string]bool {
	out := map[string]bool{}
	for _, bin := range []string{"xdotool", "scrot", "import", "xclip", "ffmpeg", "grim", "ydotool", "wtype", "wl-copy", "wl-paste"} {
		_, err := exec.LookPath(bin)
		out[bin] = err == nil
	}
	return out
}

func (dm *desktopManager) detectBackend(tools map[string]bool) string {
	wl := os.Getenv("WAYLAND_DISPLAY")
	x11 := os.Getenv("DISPLAY")
	if wl != "" && (tools["grim"] || tools["ydotool"] || tools["wtype"] || tools["wl-copy"] || x11 == "") {
		return "wayland"
	}
	if x11 != "" {
		return "x11"
	}
	if wl != "" {
		return "wayland"
	}
	return "none"
}

func (dm *desktopManager) state() map[string]any {
	display := os.Getenv("DISPLAY")
	wlDisplay := os.Getenv("WAYLAND_DISPLAY")
	tools := dm.toolsAvailable()
	backend := dm.detectBackend(tools)
	hasTool := tools["scrot"] || tools["import"] || tools["ffmpeg"] || tools["xdotool"] ||
		tools["grim"] || tools["ydotool"] || tools["wtype"] || tools["wl-copy"]
	available := dm.enabled && backend != "none" && hasTool
	return map[string]any{
		"enabled":        dm.enabled,
		"available":      available,
		"backend":        backend,
		"display":        display,
		"waylandDisplay": wlDisplay,
		"tools":          tools,
	}
}

func (dm *desktopManager) listDesktops() []map[string]any {
	st := dm.state()
	if avail, _ := st["available"].(bool); !avail {
		return []map[string]any{}
	}
	backend, _ := st["backend"].(string)
	disp := os.Getenv("DISPLAY")
	if backend == "wayland" {
		disp = os.Getenv("WAYLAND_DISPLAY")
	}
	tools := st["tools"].(map[string]bool)
	w, h := dm.screenSize()
	interactive := tools["xdotool"] || tools["ydotool"] || tools["wtype"]
	return []map[string]any{
		{
			"id":          backend + "-" + strings.TrimPrefix(disp, ":"),
			"backend":     backend,
			"display":     disp,
			"name":        fmt.Sprintf("Primary %s Display (%s)", strings.ToUpper(backend), disp),
			"width":       w,
			"height":      h,
			"interactive": interactive,
		},
	}
}

func (dm *desktopManager) screenSize() (int, int) {
	if _, err := exec.LookPath("xdotool"); err != nil {
		return 0, 0
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, "xdotool", "getdisplaygeometry").Output()
	if err != nil {
		return 0, 0
	}
	fields := strings.Fields(string(out))
	if len(fields) >= 2 {
		w, _ := strconv.Atoi(fields[0])
		h, _ := strconv.Atoi(fields[1])
		return w, h
	}
	return 0, 0
}

func (dm *desktopManager) screenshot(ctx context.Context) ([]byte, string, error) {
	if !dm.enabled {
		return nil, "", fmt.Errorf("desktop control disabled (AGY_DESKTOP=0)")
	}
	tools := dm.toolsAvailable()
	backend := dm.detectBackend(tools)
	if backend == "none" {
		return nil, "", fmt.Errorf("no DISPLAY or WAYLAND_DISPLAY set for desktop capture")
	}
	tmp := filepath.Join(os.TempDir(), fmt.Sprintf("lite_ls_desktop_%d.png", time.Now().UnixNano()))
	defer os.Remove(tmp)

	cctx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()

	var cmd *exec.Cmd
	if backend == "wayland" && tools["grim"] {
		cmd = exec.CommandContext(cctx, "grim", tmp)
	} else if tools["scrot"] && os.Getenv("DISPLAY") != "" {
		cmd = exec.CommandContext(cctx, "scrot", "-o", tmp)
	} else if tools["import"] && os.Getenv("DISPLAY") != "" {
		cmd = exec.CommandContext(cctx, "import", "-window", "root", tmp)
	} else if tools["ffmpeg"] && os.Getenv("DISPLAY") != "" {
		disp := os.Getenv("DISPLAY")
		cmd = exec.CommandContext(cctx, "ffmpeg", "-y", "-f", "x11grab", "-i", disp, "-frames:v", "1", tmp)
	} else {
		return nil, "", fmt.Errorf("no screenshot tool found (install grim for Wayland, or scrot/imagemagick/ffmpeg for X11)")
	}
	if out, err := cmd.CombinedOutput(); err != nil {
		return nil, "", fmt.Errorf("desktop screenshot failed: %s (%w)", strings.TrimSpace(string(out)), err)
	}
	b, err := os.ReadFile(tmp)
	if err != nil {
		return nil, "", err
	}
	return b, "image/png", nil
}

func (dm *desktopManager) action(ctx context.Context, act string, params map[string]any) (map[string]any, error) {
	if !dm.enabled {
		return nil, fmt.Errorf("desktop control disabled (AGY_DESKTOP=0)")
	}
	if os.Getenv("DISPLAY") == "" {
		return nil, fmt.Errorf("no DISPLAY set for desktop action")
	}
	cctx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()

	act = strings.ToLower(strings.TrimSpace(act))
	switch act {
	case "move", "mousemove":
		if _, err := exec.LookPath("xdotool"); err != nil {
			return nil, fmt.Errorf("xdotool not installed")
		}
		x := toInt(params["x"])
		y := toInt(params["y"])
		if out, err := exec.CommandContext(cctx, "xdotool", "mousemove", strconv.Itoa(x), strconv.Itoa(y)).CombinedOutput(); err != nil {
			return nil, fmt.Errorf("xdotool mousemove failed: %s (%w)", strings.TrimSpace(string(out)), err)
		}
		return map[string]any{"ok": true, "action": "move", "x": x, "y": y}, nil

	case "click", "left_click", "right_click", "double_click":
		if _, err := exec.LookPath("xdotool"); err != nil {
			return nil, fmt.Errorf("xdotool not installed")
		}
		if _, hasX := params["x"]; hasX {
			if _, hasY := params["y"]; hasY {
				_ = exec.CommandContext(cctx, "xdotool", "mousemove", strconv.Itoa(toInt(params["x"])), strconv.Itoa(toInt(params["y"]))).Run()
			}
		}
		btn := "1"
		switch act {
		case "right_click":
			btn = "3"
		case "click":
			if strings.EqualFold(fmt.Sprint(params["button"]), "right") {
				btn = "3"
			} else if strings.EqualFold(fmt.Sprint(params["button"]), "middle") {
				btn = "2"
			}
		}
		args := []string{"click"}
		if act == "double_click" {
			args = append(args, "--repeat", "2", "--delay", "60")
		}
		args = append(args, btn)
		if out, err := exec.CommandContext(cctx, "xdotool", args...).CombinedOutput(); err != nil {
			return nil, fmt.Errorf("xdotool click failed: %s (%w)", strings.TrimSpace(string(out)), err)
		}
		return map[string]any{"ok": true, "action": act}, nil

	case "type":
		if _, err := exec.LookPath("xdotool"); err != nil {
			return nil, fmt.Errorf("xdotool not installed")
		}
		text := compatFirstStr(params, "text")
		if out, err := exec.CommandContext(cctx, "xdotool", "type", "--clearmodifiers", "--delay", "12", "--", text).CombinedOutput(); err != nil {
			return nil, fmt.Errorf("xdotool type failed: %s (%w)", strings.TrimSpace(string(out)), err)
		}
		return map[string]any{"ok": true, "action": "type", "length": len(text)}, nil

	case "key", "hotkey":
		if _, err := exec.LookPath("xdotool"); err != nil {
			return nil, fmt.Errorf("xdotool not installed")
		}
		key := compatFirstStr(params, "key", "keys", "combo")
		if key == "" {
			return nil, fmt.Errorf("key is required")
		}
		if out, err := exec.CommandContext(cctx, "xdotool", "key", "--clearmodifiers", key).CombinedOutput(); err != nil {
			return nil, fmt.Errorf("xdotool key failed: %s (%w)", strings.TrimSpace(string(out)), err)
		}
		return map[string]any{"ok": true, "action": "key", "key": key}, nil

	case "scroll":
		if _, err := exec.LookPath("xdotool"); err != nil {
			return nil, fmt.Errorf("xdotool not installed")
		}
		delta := toInt(params["deltaY"])
		if delta == 0 {
			delta = toInt(params["amount"])
		}
		btn := "5" // down
		if delta < 0 {
			btn = "4" // up
		}
		repeat := 3
		if n := toInt(params["repeat"]); n > 0 && n <= 20 {
			repeat = n
		}
		if out, err := exec.CommandContext(cctx, "xdotool", "click", "--repeat", strconv.Itoa(repeat), btn).CombinedOutput(); err != nil {
			return nil, fmt.Errorf("xdotool scroll failed: %s (%w)", strings.TrimSpace(string(out)), err)
		}
		return map[string]any{"ok": true, "action": "scroll", "direction": map[bool]string{true: "up", false: "down"}[delta < 0]}, nil

	case "clipboard_set":
		if _, err := exec.LookPath("xclip"); err != nil {
			return nil, fmt.Errorf("xclip not installed")
		}
		text := compatFirstStr(params, "text")
		cmd := exec.CommandContext(cctx, "xclip", "-selection", "clipboard")
		cmd.Stdin = strings.NewReader(text)
		if out, err := cmd.CombinedOutput(); err != nil {
			return nil, fmt.Errorf("xclip set failed: %s (%w)", strings.TrimSpace(string(out)), err)
		}
		return map[string]any{"ok": true, "action": "clipboard_set"}, nil

	case "clipboard_get":
		if _, err := exec.LookPath("xclip"); err != nil {
			return nil, fmt.Errorf("xclip not installed")
		}
		out, err := exec.CommandContext(cctx, "xclip", "-selection", "clipboard", "-o").Output()
		if err != nil {
			return nil, fmt.Errorf("xclip get failed: %w", err)
		}
		return map[string]any{"ok": true, "action": "clipboard_get", "text": string(out)}, nil

	case "geometry":
		w, h := dm.screenSize()
		return map[string]any{"ok": true, "width": w, "height": h}, nil

	default:
		return nil, fmt.Errorf("unsupported desktop action: %s", act)
	}
}

func (dm *desktopManager) toolSchemas() []map[string]any {
	if !dm.enabled {
		return nil
	}
	return []map[string]any{
		{
			"type": "function",
			"function": map[string]any{
				"name":        "desktop_screenshot",
				"description": "Capture a PNG screenshot of the host Linux desktop (requires DISPLAY and scrot/import/ffmpeg).",
				"parameters":  map[string]any{"type": "object", "properties": map[string]any{}},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "desktop_action",
				"description": "Perform a desktop input or clipboard action (move, click, double_click, right_click, type, key, scroll, clipboard_get, clipboard_set, geometry).",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"action": map[string]any{"type": "string"},
						"x":      map[string]any{"type": "integer"},
						"y":      map[string]any{"type": "integer"},
						"text":   map[string]any{"type": "string"},
						"key":    map[string]any{"type": "string"},
						"deltaY": map[string]any{"type": "integer"},
					},
					"required": []string{"action"},
				},
			},
		},
	}
}

func (dm *desktopManager) execTool(ctx context.Context, name, argsJSON string) (string, bool) {
	args := map[string]any{}
	_ = json.Unmarshal([]byte(argsJSON), &args)
	switch name {
	case "desktop_screenshot":
		img, mime, err := dm.screenshot(ctx)
		if err != nil {
			return fmtErrJSON(err), true
		}
		b, _ := json.Marshal(map[string]any{
			"ok":          true,
			"mimeType":    mime,
			"bytes":       len(img),
			"imageBase64": base64.StdEncoding.EncodeToString(img),
		})
		return string(b), true
	case "desktop_action":
		res, err := dm.action(ctx, compatFirstStr(args, "action"), args)
		if err != nil {
			return fmtErrJSON(err), true
		}
		b, _ := json.Marshal(res)
		return string(b), true
	default:
		return "", false
	}
}

func (dm *desktopManager) handleScreenshotHTTP(w http.ResponseWriter, r *http.Request) {
	img, mime, err := dm.screenshot(r.Context())
	if err != nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]any{"ok": false, "error": err.Error()})
		return
	}
	w.Header().Set("Content-Type", mime)
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(img)
}

func (dm *desktopManager) handleActionHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	var body map[string]any
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
		return
	}
	res, err := dm.action(r.Context(), compatFirstStr(body, "action"), body)
	if err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, res)
}

func (dm *desktopManager) handleActuatorRPC(ctx context.Context, method string, body map[string]any) (int, map[string]any, bool) {
	switch method {
	case "DesktopScreenshot":
		img, mime, err := dm.screenshot(ctx)
		if err != nil {
			return http.StatusServiceUnavailable, map[string]any{"ok": false, "error": err.Error()}, true
		}
		return http.StatusOK, map[string]any{
			"ok":          true,
			"mimeType":    mime,
			"imageBase64": base64.StdEncoding.EncodeToString(img),
		}, true
	case "DesktopAction", "DesktopClick", "DesktopType", "DesktopKey", "DesktopScroll":
		act := compatFirstStr(body, "action")
		if act == "" {
			act = strings.ToLower(strings.TrimPrefix(method, "Desktop"))
		}
		res, err := dm.action(ctx, act, body)
		if err != nil {
			return http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()}, true
		}
		return http.StatusOK, res, true
	case "GetDesktopState":
		return http.StatusOK, dm.state(), true
	default:
		return 0, nil, false
	}
}

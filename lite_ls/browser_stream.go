package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"
)

type webrtcSession struct {
	ID            string    `json:"sessionId"`
	OfferSDP      string    `json:"offerSdp,omitempty"`
	AnswerSDP     string    `json:"answerSdp,omitempty"`
	ICECandidates []string  `json:"iceCandidates,omitempty"`
	State         string    `json:"state"`
	Transport     string    `json:"transport"`
	CreatedAt     time.Time `json:"createdAt"`
	UpdatedAt     time.Time `json:"updatedAt"`
}

type browserStreamHub struct {
	browser *browserManager

	mu       sync.Mutex
	subs     map[chan []byte]struct{}
	sessions map[string]*webrtcSession
	cancel   context.CancelFunc
	fps      int
}

func newBrowserStreamHub(bm *browserManager) *browserStreamHub {
	return &browserStreamHub{
		browser:  bm,
		subs:     map[chan []byte]struct{}{},
		sessions: map[string]*webrtcSession{},
		fps:      4,
	}
}

func (h *browserStreamHub) subscribe(fps int) chan []byte {
	ch := make(chan []byte, 2)
	h.mu.Lock()
	if fps >= 1 && fps <= 15 {
		h.fps = fps
	}
	h.subs[ch] = struct{}{}
	if h.cancel == nil {
		ctx, cancel := context.WithCancel(context.Background())
		h.cancel = cancel
		go h.pump(ctx)
	}
	h.mu.Unlock()
	return ch
}

func (h *browserStreamHub) unsubscribe(ch chan []byte) {
	h.mu.Lock()
	delete(h.subs, ch)
	close(ch)
	if len(h.subs) == 0 && h.cancel != nil {
		h.cancel()
		h.cancel = nil
	}
	h.mu.Unlock()
}

func (h *browserStreamHub) closeAll() {
	h.mu.Lock()
	if h.cancel != nil {
		h.cancel()
		h.cancel = nil
	}
	for ch := range h.subs {
		delete(h.subs, ch)
		close(ch)
	}
	h.mu.Unlock()
}

func (h *browserStreamHub) pump(ctx context.Context) {
	for {
		h.mu.Lock()
		fps := h.fps
		nSubs := len(h.subs)
		h.mu.Unlock()
		if nSubs == 0 || ctx.Err() != nil {
			return
		}
		if fps < 1 {
			fps = 1
		}
		interval := time.Second / time.Duration(fps)

		if h.browser != nil {
			sctx, cancel := context.WithTimeout(ctx, 2*time.Second)
			res, err := h.browser.screenshot(sctx, "", "jpeg", false, 65)
			cancel()
			if err == nil {
				if b64, ok := res["data"].(string); ok && b64 != "" {
					if raw, derr := base64.StdEncoding.DecodeString(b64); derr == nil && len(raw) > 0 {
						h.broadcast(raw)
					}
				}
			}
		}

		select {
		case <-ctx.Done():
			return
		case <-time.After(interval):
		}
	}
}

func (h *browserStreamHub) broadcast(frame []byte) {
	h.mu.Lock()
	defer h.mu.Unlock()
	for ch := range h.subs {
		select {
		case ch <- frame:
		default:
			// Drop oldest frame if subscriber is slow so stream stays live.
			select {
			case <-ch:
			default:
			}
			select {
			case ch <- frame:
			default:
			}
		}
	}
}

func (h *browserStreamHub) subscriberCount() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return len(h.subs)
}

func (h *browserStreamHub) handleMJPEG(w http.ResponseWriter, r *http.Request) {
	fps := 4
	if raw := r.URL.Query().Get("fps"); raw != "" {
		if n, err := strconv.Atoi(raw); err == nil && n >= 1 && n <= 15 {
			fps = n
		}
	}
	boundary := "agyframe"
	w.Header().Set("Content-Type", "multipart/x-mixed-replace; boundary="+boundary)
	w.Header().Set("Cache-Control", "no-store, no-cache, must-revalidate")
	w.Header().Set("Connection", "close")
	fl, canFlush := w.(http.Flusher)

	ch := h.subscribe(fps)
	defer h.unsubscribe(ch)

	for {
		select {
		case <-r.Context().Done():
			return
		case frame, ok := <-ch:
			if !ok {
				return
			}
			hdr := fmt.Sprintf("--%s\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n", boundary, len(frame))
			if _, err := w.Write([]byte(hdr)); err != nil {
				return
			}
			if _, err := w.Write(frame); err != nil {
				return
			}
			if _, err := w.Write([]byte("\r\n")); err != nil {
				return
			}
			if canFlush {
				fl.Flush()
			}
		}
	}
}

const agyBrowserSelectionOverlayJS = `(() => {
  if (window.__AGY_BROWSER_SELECTION__) return true;
  const el = document.createElement('div');
  el.id = '__agy_selection_overlay__';
  el.style.cssText = 'position:fixed;border:2px solid #6366f1;background:rgba(99,102,241,0.14);pointer-events:none;z-index:2147483647;display:none;border-radius:4px;';
  document.documentElement.appendChild(el);
  window.__AGY_BROWSER_SELECTION__ = {
    highlight(x, y, w, h) {
      el.style.left = x + 'px'; el.style.top = y + 'px';
      el.style.width = w + 'px'; el.style.height = h + 'px';
      el.style.display = 'block';
    },
    clear() { el.style.display = 'none'; }
  };
  return true;
})()`

func (h *browserStreamHub) handleWS(w http.ResponseWriter, r *http.Request) {
	conn, err := upgradeWS(w, r)
	if err != nil {
		http.Error(w, "websocket upgrade failed: "+err.Error(), http.StatusBadRequest)
		return
	}
	defer conn.Close()

	fps := 4
	if raw := r.URL.Query().Get("fps"); raw != "" {
		if n, err := strconv.Atoi(raw); err == nil && n >= 1 && n <= 15 {
			fps = n
		}
	}
	ch := h.subscribe(fps)
	defer h.unsubscribe(ch)

	done := make(chan struct{})
	defer close(done)

	// Outbound frame writer goroutine.
	go func() {
		for {
			select {
			case <-done:
				return
			case frame, ok := <-ch:
				if !ok {
					return
				}
				msg, _ := json.Marshal(map[string]any{
					"type":   "frame",
					"format": "jpeg",
					"data":   base64.StdEncoding.EncodeToString(frame),
					"ts":     time.Now().UnixMilli(),
				})
				if err := conn.WriteText(msg); err != nil {
					return
				}
			}
		}
	}()

	// Inbound control messages (click, type, scroll, navigate, overlay).
	for {
		raw, err := conn.ReadText()
		if err != nil {
			return
		}
		var cmd map[string]any
		if json.Unmarshal(raw, &cmd) != nil {
			continue
		}
		if h.browser == nil {
			continue
		}
		action := strings.ToLower(compatFirstStr(cmd, "action", "type"))
		ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
		var resp map[string]any
		var actErr error
		switch action {
		case "click":
			resp, actErr = h.browser.click(ctx, compatFirstStr(cmd, "tabId"), compatFirstStr(cmd, "selector"), browserFloat(cmd["x"]), browserFloat(cmd["y"]), cmd["x"] != nil && cmd["y"] != nil)
		case "type":
			resp, actErr = h.browser.typeText(ctx, compatFirstStr(cmd, "tabId"), compatFirstStr(cmd, "selector"), compatFirstStr(cmd, "text"), false, false)
		case "scroll":
			resp, actErr = h.browser.scroll(ctx, compatFirstStr(cmd, "tabId"), browserFloat(cmd["deltaX"]), browserFloat(cmd["deltaY"]), compatFirstStr(cmd, "selector"))
		case "navigate":
			resp, actErr = h.browser.navigate(ctx, compatFirstStr(cmd, "tabId"), compatFirstStr(cmd, "url"), true)
		case "overlay_init":
			resp, actErr = h.browser.evalJS(ctx, compatFirstStr(cmd, "tabId"), agyBrowserSelectionOverlayJS)
		case "ping":
			resp = map[string]any{"type": "pong", "ts": time.Now().UnixMilli()}
		}
		cancel()
		out := map[string]any{"type": "ack", "action": action, "ok": actErr == nil}
		if actErr != nil {
			out["error"] = actErr.Error()
		} else if resp != nil {
			out["result"] = resp
		}
		b, _ := json.Marshal(out)
		if conn.WriteText(b) != nil {
			return
		}
	}
}

func (h *browserStreamHub) createWebRTCSession(offerSDP string) *webrtcSession {
	id := "rtc-" + randHex(5)
	now := time.Now()
	sess := &webrtcSession{
		ID:        id,
		OfferSDP:  offerSDP,
		State:     "signaling_ws_fallback",
		Transport: "ws+mjpeg",
		CreatedAt: now,
		UpdatedAt: now,
	}
	h.mu.Lock()
	h.sessions[id] = sess
	h.mu.Unlock()
	return sess
}

func (h *browserStreamHub) handleWebRTCOfferHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	var body struct {
		SDP string `json:"sdp"`
	}
	_ = json.NewDecoder(r.Body).Decode(&body)
	sess := h.createWebRTCSession(body.SDP)
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":       true,
		"session":  sess,
		"fallback": "ws",
		"wsUrl":    "/api/browser/ws",
		"mjpegUrl": "/api/browser/stream.mjpeg",
	})
}

func (h *browserStreamHub) handleWebRTCICEHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	var body struct {
		SessionID string `json:"sessionId"`
		Candidate string `json:"candidate"`
	}
	_ = json.NewDecoder(r.Body).Decode(&body)
	h.mu.Lock()
	sess := h.sessions[body.SessionID]
	if sess != nil && body.Candidate != "" {
		sess.ICECandidates = append(sess.ICECandidates, body.Candidate)
		sess.UpdatedAt = time.Now()
	}
	h.mu.Unlock()
	if sess == nil {
		writeJSON(w, http.StatusNotFound, map[string]any{"ok": false, "error": "webrtc session not found"})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "sessionId": sess.ID, "candidates": len(sess.ICECandidates)})
}

func (h *browserStreamHub) handleWebRTCSessionHTTP(w http.ResponseWriter, _ *http.Request, id string) {
	h.mu.Lock()
	sess := h.sessions[id]
	h.mu.Unlock()
	if sess == nil {
		writeJSON(w, http.StatusNotFound, map[string]any{"ok": false, "error": "webrtc session not found"})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "session": sess})
}

func (h *browserStreamHub) handleRPC(method string) (int, map[string]any, bool) {
	switch method {
	case "StreamBrowserView":
		return http.StatusOK, map[string]any{
			"ok":          true,
			"mjpegUrl":    "/api/browser/stream.mjpeg",
			"wsUrl":       "/api/browser/ws",
			"subscribers": h.subscriberCount(),
			"transport":   "mjpeg+ws",
		}, true
	case "NegotiateBrowserWebRTC":
		sess := h.createWebRTCSession("")
		return http.StatusOK, map[string]any{
			"ok":        true,
			"sessionId": sess.ID,
			"state":     sess.State,
			"fallback":  "ws",
			"wsUrl":     "/api/browser/ws",
			"mjpegUrl":  "/api/browser/stream.mjpeg",
			"supported": false,
		}, true
	default:
		return 0, nil, false
	}
}

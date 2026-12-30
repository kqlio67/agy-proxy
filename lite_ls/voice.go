package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
)

type voiceRecording struct {
	ID        string    `json:"id"`
	Name      string    `json:"name"`
	MimeType  string    `json:"mimeType"`
	Bytes     int64     `json:"bytes"`
	CreatedAt time.Time `json:"createdAt"`
}

type narrationSession struct {
	ID        string    `json:"id"`
	CascadeID string    `json:"cascadeId,omitempty"`
	Turns     []string  `json:"turns"`
	Active    bool      `json:"active"`
	CreatedAt time.Time `json:"createdAt"`
	UpdatedAt time.Time `json:"updatedAt"`
}

type audioStreamSession struct {
	ID        string
	Filename  string
	MimeType  string
	Chunks    [][]byte
	TotalSize int
	Events    chan map[string]any
	Closed    bool
	CreatedAt time.Time
}

func parsePCMSampleRate(mimeType string) int {
	lower := strings.ToLower(mimeType)
	if idx := strings.Index(lower, "rate="); idx >= 0 {
		rest := lower[idx+5:]
		n := 0
		for _, ch := range rest {
			if ch >= '0' && ch <= '9' {
				n = n*10 + int(ch-'0')
			} else {
				break
			}
		}
		if n >= 8000 && n <= 192000 {
			return n
		}
	}
	return 16000
}

func wrapPCM16AsWAV(pcm []byte, sampleRate int) []byte {
	if len(pcm) >= 4 {
		magic4 := string(pcm[:4])
		if magic4 == "RIFF" || magic4 == "OggS" || magic4 == "fLaC" {
			return pcm
		}
		if pcm[0] == 0x1A && pcm[1] == 0x45 && pcm[2] == 0xDF && pcm[3] == 0xA3 {
			return pcm
		}
		if magic4[:3] == "ID3" || (pcm[0] == 0xFF && (pcm[1]&0xE0) == 0xE0) {
			return pcm
		}
	}
	if sampleRate <= 0 {
		sampleRate = 16000
	}
	dataLen := uint32(len(pcm))
	byteRate := uint32(sampleRate * 2) // mono, 16-bit
	out := make([]byte, 44+len(pcm))
	copy(out[0:4], "RIFF")
	binary.LittleEndian.PutUint32(out[4:8], 36+dataLen)
	copy(out[8:12], "WAVE")
	copy(out[12:16], "fmt ")
	binary.LittleEndian.PutUint32(out[16:20], 16)
	binary.LittleEndian.PutUint16(out[20:22], 1) // PCM
	binary.LittleEndian.PutUint16(out[22:24], 1) // mono
	binary.LittleEndian.PutUint32(out[24:28], uint32(sampleRate))
	binary.LittleEndian.PutUint32(out[28:32], byteRate)
	binary.LittleEndian.PutUint16(out[32:34], 2)  // block align
	binary.LittleEndian.PutUint16(out[34:36], 16) // bits per sample
	copy(out[36:40], "data")
	binary.LittleEndian.PutUint32(out[40:44], dataLen)
	copy(out[44:], pcm)
	return out
}

func (vm *voiceManager) openAudioStreamSession(body map[string]any) (string, chan map[string]any) {
	sid := compatFirstStr(body, "sessionId", "id")
	if sid == "" {
		sid = "stt-" + randHex(6)
	}
	mt := compatFirstStr(body, "mimeType", "mime_type")
	if mt == "" {
		mt = "audio/pcm;rate=16000"
	}
	fname := "stream.wav"
	if strings.Contains(strings.ToLower(mt), "webm") {
		fname = "stream.webm"
	} else if strings.Contains(strings.ToLower(mt), "ogg") {
		fname = "stream.ogg"
	}
	ch := make(chan map[string]any, 16)
	ch <- map[string]any{"ready": map[string]any{"sessionId": sid}}
	vm.mu.Lock()
	vm.streams[sid] = &audioStreamSession{
		ID:        sid,
		Filename:  fname,
		MimeType:  mt,
		Events:    ch,
		CreatedAt: time.Now(),
	}
	vm.mu.Unlock()
	return sid, ch
}

func (vm *voiceManager) closeAudioStreamSession(sid string) {
	vm.mu.Lock()
	st := vm.streams[sid]
	delete(vm.streams, sid)
	if st != nil && !st.Closed && st.Events != nil {
		st.Closed = true
		close(st.Events)
	}
	vm.mu.Unlock()
}

type voiceManager struct {
	state    *serverState
	storeDir string

	mu        sync.RWMutex
	sessions  map[string]*narrationSession
	streams   map[string]*audioStreamSession
	lastDebug map[string]any
}

func newVoiceManager(s *serverState) *voiceManager {
	dir := ""
	if home := strings.TrimSpace(os.Getenv("HOME")); home != "" {
		dir = filepath.Join(home, ".config", "agy-proxy", "lite_ls_voice")
	} else {
		dir = filepath.Join(os.TempDir(), "lite_ls_voice")
	}
	return &voiceManager{
		state:     s,
		storeDir:  dir,
		sessions:  map[string]*narrationSession{},
		streams:   map[string]*audioStreamSession{},
		lastDebug: map[string]any{"status": "idle"},
	}
}

func (vm *voiceManager) availableEngines() map[string]string {
	out := map[string]string{}
	for _, bin := range []string{"espeak-ng", "espeak", "spd-say", "piper", "whisper", "ffmpeg"} {
		if p, err := exec.LookPath(bin); err == nil {
			out[bin] = p
		}
	}
	return out
}

func (vm *voiceManager) listVoices() []map[string]any {
	engines := vm.availableEngines()
	voices := []map[string]any{
		{"id": "alloy", "name": "Alloy (Proxy/Cloud)", "provider": "proxy", "language": "multi"},
		{"id": "nova", "name": "Nova (Proxy/Cloud)", "provider": "proxy", "language": "multi"},
		{"id": "echo", "name": "Echo (Proxy/Cloud)", "provider": "proxy", "language": "multi"},
	}
	if _, ok := engines["espeak-ng"]; ok {
		voices = append(voices, map[string]any{"id": "espeak-ng:default", "name": "espeak-ng Local", "provider": "local", "language": "en"})
	} else if _, ok := engines["espeak"]; ok {
		voices = append(voices, map[string]any{"id": "espeak:default", "name": "espeak Local", "provider": "local", "language": "en"})
	}
	if _, ok := engines["piper"]; ok {
		voices = append(voices, map[string]any{"id": "piper:default", "name": "Piper Local", "provider": "local", "language": "multi"})
	}
	return voices
}

func (vm *voiceManager) ensureDir() error {
	return os.MkdirAll(vm.storeDir, 0o755)
}

func (vm *voiceManager) listRecordings() ([]voiceRecording, int64) {
	entries, err := os.ReadDir(vm.storeDir)
	if err != nil {
		return []voiceRecording{}, 0
	}
	var out []voiceRecording
	var totalBytes int64
	for _, e := range entries {
		if e.IsDir() {
			continue
		}
		info, err := e.Info()
		if err != nil {
			continue
		}
		name := e.Name()
		id := strings.TrimSuffix(name, filepath.Ext(name))
		mime := "audio/wav"
		switch strings.ToLower(filepath.Ext(name)) {
		case ".mp3":
			mime = "audio/mpeg"
		case ".ogg", ".opus":
			mime = "audio/ogg"
		case ".webm":
			mime = "audio/webm"
		case ".m4a":
			mime = "audio/mp4"
		}
		totalBytes += info.Size()
		out = append(out, voiceRecording{
			ID:        id,
			Name:      name,
			MimeType:  mime,
			Bytes:     info.Size(),
			CreatedAt: info.ModTime(),
		})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].CreatedAt.After(out[j].CreatedAt) })
	return out, totalBytes
}

func (vm *voiceManager) saveRecording(name, ext string, data []byte) (voiceRecording, error) {
	if err := vm.ensureDir(); err != nil {
		return voiceRecording{}, err
	}
	if ext == "" {
		ext = ".wav"
	}
	if !strings.HasPrefix(ext, ".") {
		ext = "." + ext
	}
	id := "rec-" + randHex(5)
	if strings.TrimSpace(name) == "" {
		name = id + ext
	}
	fname := filepath.Base(id + ext)
	dst := filepath.Join(vm.storeDir, fname)
	if err := os.WriteFile(dst, data, 0o644); err != nil {
		return voiceRecording{}, err
	}
	return voiceRecording{
		ID:        id,
		Name:      fname,
		MimeType:  "audio/" + strings.TrimPrefix(ext, "."),
		Bytes:     int64(len(data)),
		CreatedAt: time.Now(),
	}, nil
}

func (vm *voiceManager) deleteRecording(id string) bool {
	entries, err := os.ReadDir(vm.storeDir)
	if err != nil {
		return false
	}
	for _, e := range entries {
		if e.IsDir() {
			continue
		}
		base := strings.TrimSuffix(e.Name(), filepath.Ext(e.Name()))
		if base == id || e.Name() == id {
			if os.Remove(filepath.Join(vm.storeDir, e.Name())) == nil {
				return true
			}
		}
	}
	return false
}

func (vm *voiceManager) synthesize(ctx context.Context, text, voice string) ([]byte, string, error) {
	text = strings.TrimSpace(text)
	if text == "" {
		return nil, "", fmt.Errorf("text is required")
	}
	if voice == "" {
		voice = "alloy"
	}

	// 1. Try local espeak-ng / espeak if explicitly requested or available.
	engines := vm.availableEngines()
	if strings.HasPrefix(voice, "espeak") || strings.TrimSpace(vm.state.proxy.BaseURL) == "" {
		bin := ""
		if p, ok := engines["espeak-ng"]; ok {
			bin = p
		} else if p, ok := engines["espeak"]; ok {
			bin = p
		}
		if bin != "" {
			tmp := filepath.Join(os.TempDir(), fmt.Sprintf("lite_ls_tts_%d.wav", time.Now().UnixNano()))
			defer os.Remove(tmp)
			cctx, cancel := context.WithTimeout(ctx, 15*time.Second)
			defer cancel()
			cmd := exec.CommandContext(cctx, bin, "-w", tmp, text)
			if out, err := cmd.CombinedOutput(); err == nil {
				if b, rerr := os.ReadFile(tmp); rerr == nil {
					return b, "audio/wav", nil
				}
			} else {
				return nil, "", fmt.Errorf("espeak failed: %s (%w)", strings.TrimSpace(string(out)), err)
			}
		}
	}

	// 2. Fallback to proxy OpenAI-compatible /v1/audio/speech.
	if base := strings.TrimRight(vm.state.proxy.BaseURL, "/"); base != "" {
		payload, _ := json.Marshal(map[string]any{
			"model": "tts-1",
			"input": text,
			"voice": voice,
		})
		cctx, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		req, err := http.NewRequestWithContext(cctx, http.MethodPost, base+"/v1/audio/speech", bytes.NewReader(payload))
		if err == nil {
			vm.state.proxy.addHeaders(req)
			resp, err := (&http.Client{Timeout: 30 * time.Second}).Do(req)
			if err == nil {
				defer resp.Body.Close()
				if resp.StatusCode == http.StatusOK {
					b, rerr := io.ReadAll(io.LimitReader(resp.Body, 16*1024*1024))
					if rerr == nil && len(b) > 0 {
						ct := resp.Header.Get("Content-Type")
						if ct == "" {
							ct = "audio/mpeg"
						}
						return b, ct, nil
					}
				}
			}
		}
	}

	return nil, "", fmt.Errorf("no TTS engine available (install espeak-ng/espeak or configure proxy /v1/audio/speech)")
}

func (vm *voiceManager) transcribe(ctx context.Context, audioData []byte, filename string) (string, error) {
	if len(audioData) == 0 {
		return "", fmt.Errorf("empty audio data")
	}
	if filename == "" {
		filename = "audio.wav"
	}

	// 1. Try proxy OpenAI-compatible /v1/audio/transcriptions.
	if base := strings.TrimRight(vm.state.proxy.BaseURL, "/"); base != "" {
		var buf bytes.Buffer
		mw := multipart.NewWriter(&buf)
		_ = mw.WriteField("model", "whisper-1")
		fw, err := mw.CreateFormFile("file", filename)
		if err == nil {
			_, _ = fw.Write(audioData)
			_ = mw.Close()
			cctx, cancel := context.WithTimeout(ctx, 30*time.Second)
			defer cancel()
			req, rerr := http.NewRequestWithContext(cctx, http.MethodPost, base+"/v1/audio/transcriptions", &buf)
			if rerr == nil {
				req.Header.Set("Content-Type", mw.FormDataContentType())
				if vm.state.proxy.APIKey != "" {
					req.Header.Set("Authorization", "Bearer "+vm.state.proxy.APIKey)
				}
				resp, derr := (&http.Client{Timeout: 30 * time.Second}).Do(req)
				if derr == nil {
					defer resp.Body.Close()
					if resp.StatusCode == http.StatusOK {
						var res struct {
							Text string `json:"text"`
						}
						if json.NewDecoder(resp.Body).Decode(&res) == nil && res.Text != "" {
							return res.Text, nil
						}
					}
				}
			}
		}
	}

	// 2. Try local whisper CLI if installed.
	if bin, err := exec.LookPath("whisper"); err == nil {
		tmpDir := filepath.Join(os.TempDir(), fmt.Sprintf("lite_ls_stt_%d", time.Now().UnixNano()))
		_ = os.MkdirAll(tmpDir, 0o755)
		defer os.RemoveAll(tmpDir)
		inPath := filepath.Join(tmpDir, filepath.Base(filename))
		if os.WriteFile(inPath, audioData, 0o644) == nil {
			cctx, cancel := context.WithTimeout(ctx, 60*time.Second)
			defer cancel()
			if err := exec.CommandContext(cctx, bin, inPath, "--output_format", "txt", "--output_dir", tmpDir).Run(); err == nil {
				txtPath := filepath.Join(tmpDir, strings.TrimSuffix(filepath.Base(filename), filepath.Ext(filename))+".txt")
				if b, rerr := os.ReadFile(txtPath); rerr == nil {
					return strings.TrimSpace(string(b)), nil
				}
			}
		}
	}

	return "", fmt.Errorf("no STT engine available (install whisper CLI or configure proxy /v1/audio/transcriptions)")
}

func (vm *voiceManager) handleVoicesHTTP(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, http.StatusOK, map[string]any{
		"voices":  vm.listVoices(),
		"engines": vm.availableEngines(),
	})
}

func (vm *voiceManager) handleHTTP(w http.ResponseWriter, r *http.Request) {
	sub := strings.TrimPrefix(r.URL.Path, "/voice/")
	switch {
	case sub == "engines":
		engines := vm.availableEngines()
		hints := []string{}
		if _, ok := engines["espeak-ng"]; !ok {
			if _, ok2 := engines["espeak"]; !ok2 {
				hints = append(hints, "TTS: install espeak-ng or piper for offline synthesis")
			}
		}
		if _, ok := engines["whisper"]; !ok {
			hints = append(hints, "STT: install whisper CLI for offline transcription")
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":            true,
			"engines":       engines,
			"proxyFallback": strings.TrimSpace(vm.state.proxy.BaseURL) != "",
			"installHints":  hints,
		})

	case sub == "status":
		recs, bytesTotal := vm.listRecordings()
		engines := vm.availableEngines()
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":         true,
			"available":  len(engines) > 0 || vm.state.proxy.BaseURL != "",
			"engines":    engines,
			"count":      len(recs),
			"bytes":      bytesTotal,
			"recordings": recs,
		})

	case sub == "tts" || sub == "synthesize":
		if r.Method != http.MethodPost {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		var body struct {
			Text  string `json:"text"`
			Voice string `json:"voice"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		audio, mime, err := vm.synthesize(r.Context(), body.Text, body.Voice)
		if err != nil {
			writeJSON(w, http.StatusServiceUnavailable, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		if r.URL.Query().Get("format") == "json" {
			writeJSON(w, http.StatusOK, map[string]any{
				"ok":          true,
				"mimeType":    mime,
				"audioBase64": base64.StdEncoding.EncodeToString(audio),
				"bytes":       len(audio),
			})
			return
		}
		w.Header().Set("Content-Type", mime)
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write(audio)

	case sub == "stt" || sub == "transcribe":
		if r.Method != http.MethodPost {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		var audioData []byte
		filename := "audio.wav"
		if strings.HasPrefix(strings.ToLower(r.Header.Get("Content-Type")), "multipart/form-data") {
			if err := r.ParseMultipartForm(16 << 20); err == nil {
				if f, fh, ferr := r.FormFile("file"); ferr == nil {
					defer f.Close()
					filename = fh.Filename
					audioData, _ = io.ReadAll(io.LimitReader(f, 16<<20))
				}
			}
		} else {
			var body struct {
				AudioBase64 string `json:"audioBase64"`
				Filename    string `json:"filename"`
			}
			raw, _ := io.ReadAll(io.LimitReader(r.Body, 16<<20))
			if json.Unmarshal(raw, &body) == nil && body.AudioBase64 != "" {
				audioData, _ = base64.StdEncoding.DecodeString(body.AudioBase64)
				if body.Filename != "" {
					filename = body.Filename
				}
			} else {
				audioData = raw
			}
		}
		text, err := vm.transcribe(r.Context(), audioData, filename)
		if err != nil {
			writeJSON(w, http.StatusServiceUnavailable, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "text": text})

	case sub == "recordings":
		switch r.Method {
		case http.MethodGet:
			recs, total := vm.listRecordings()
			writeJSON(w, http.StatusOK, map[string]any{"ok": true, "recordings": recs, "count": len(recs), "bytes": total})
		case http.MethodPost:
			raw, err := io.ReadAll(io.LimitReader(r.Body, 32<<20))
			if err != nil {
				writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
				return
			}
			var body struct {
				Name        string `json:"name"`
				Ext         string `json:"ext"`
				AudioBase64 string `json:"audioBase64"`
			}
			var data []byte
			ext := ".wav"
			name := ""
			if json.Unmarshal(raw, &body) == nil && body.AudioBase64 != "" {
				data, err = base64.StdEncoding.DecodeString(body.AudioBase64)
				if err != nil {
					writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "invalid base64"})
					return
				}
				name = body.Name
				if body.Ext != "" {
					ext = body.Ext
				}
			} else {
				data = raw
			}
			rec, err := vm.saveRecording(name, ext, data)
			if err != nil {
				writeJSON(w, http.StatusInternalServerError, map[string]any{"ok": false, "error": err.Error()})
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{"ok": true, "recording": rec})
		default:
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		}

	case strings.HasPrefix(sub, "recordings/"):
		id := strings.TrimPrefix(sub, "recordings/")
		switch r.Method {
		case http.MethodDelete:
			if vm.deleteRecording(id) {
				writeJSON(w, http.StatusOK, map[string]any{"ok": true, "deleted": id})
				return
			}
			writeJSON(w, http.StatusNotFound, map[string]any{"ok": false, "error": "recording not found"})
		case http.MethodGet:
			entries, err := os.ReadDir(vm.storeDir)
			if err == nil {
				for _, e := range entries {
					if e.IsDir() {
						continue
					}
					if strings.TrimSuffix(e.Name(), filepath.Ext(e.Name())) == id || e.Name() == id {
						http.ServeFile(w, r, filepath.Join(vm.storeDir, e.Name()))
						return
					}
				}
			}
			writeJSON(w, http.StatusNotFound, map[string]any{"ok": false, "error": "recording not found"})
		default:
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		}

	default:
		recs, total := vm.listRecordings()
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":         true,
			"available":  len(vm.availableEngines()) > 0 || vm.state.proxy.BaseURL != "",
			"recordings": recs,
			"chats":      []any{},
			"bytes":      total,
			"count":      len(recs),
		})
	}
}

func (vm *voiceManager) handleRPC(ctx context.Context, method string, body map[string]any) (int, map[string]any, bool) {
	switch method {
	case "SendAudioChunk":
		sid := compatFirstStr(body, "sessionId", "id")
		if sid == "" {
			sid = "stt-default"
		}
		fname := compatFirstStr(body, "filename")
		if fname == "" {
			fname = "stream.wav"
		}
		b64 := compatFirstStr(body, "audioBase64", "chunk", "data")
		var chunk []byte
		if b64 != "" {
			decoded, err := base64.StdEncoding.DecodeString(b64)
			if err != nil {
				return 400, map[string]any{"ok": false, "error": "invalid base64 audio chunk"}, true
			}
			chunk = decoded
		}
		vm.mu.Lock()
		st, ok := vm.streams[sid]
		if !ok {
			st = &audioStreamSession{ID: sid, Filename: fname, CreatedAt: time.Now()}
			vm.streams[sid] = st
		}
		if len(chunk) > 0 && st.TotalSize+len(chunk) <= 32*1024*1024 {
			st.Chunks = append(st.Chunks, chunk)
			st.TotalSize += len(chunk)
		}
		total := st.TotalSize
		count := len(st.Chunks)
		vm.mu.Unlock()
		return 200, map[string]any{"ok": true, "sessionId": sid, "chunks": count, "bytes": total}, true

	case "EndAudioSession":
		sid := compatFirstStr(body, "sessionId", "id")
		if sid == "" {
			sid = "stt-default"
		}
		vm.mu.Lock()
		st := vm.streams[sid]
		delete(vm.streams, sid)
		vm.mu.Unlock()
		emitAndClose := func(s *audioStreamSession, text string) {
			if s == nil || s.Events == nil {
				return
			}
			vm.mu.Lock()
			if s.Closed {
				vm.mu.Unlock()
				return
			}
			s.Closed = true
			if text != "" {
				select {
				case s.Events <- map[string]any{"transcription": map[string]any{"text": text, "isFinal": true}}:
				default:
				}
			}
			select {
			case s.Events <- map[string]any{"complete": map[string]any{}}:
			default:
			}
			close(s.Events)
			vm.mu.Unlock()
		}
		if st == nil || st.TotalSize == 0 {
			emitAndClose(st, "")
			return 200, map[string]any{"ok": true, "sessionId": sid, "text": "", "bytes": 0}, true
		}
		joined := make([]byte, 0, st.TotalSize)
		for _, c := range st.Chunks {
			joined = append(joined, c...)
		}
		payload := joined
		if strings.Contains(strings.ToLower(st.MimeType), "pcm") || st.Filename == "stream.wav" {
			payload = wrapPCM16AsWAV(joined, parsePCMSampleRate(st.MimeType))
		}
		text, err := vm.transcribe(ctx, payload, st.Filename)
		if err != nil {
			emitAndClose(st, "")
			return 200, map[string]any{"ok": false, "sessionId": sid, "bytes": len(joined), "error": err.Error()}, true
		}
		emitAndClose(st, text)
		return 200, map[string]any{"ok": true, "sessionId": sid, "bytes": len(joined), "text": text}, true

	case "StreamAudioTranscription":
		b64 := compatFirstStr(body, "audioBase64", "audio", "data")
		fname := compatFirstStr(body, "filename")
		if fname == "" {
			fname = "stream.wav"
		}
		if b64 == "" {
			return 200, map[string]any{"ok": true, "available": len(vm.availableEngines()) > 0 || vm.state.proxy.BaseURL != "", "text": ""}, true
		}
		raw, err := base64.StdEncoding.DecodeString(b64)
		if err != nil {
			return 400, map[string]any{"ok": false, "error": "invalid base64 audio"}, true
		}
		text, err := vm.transcribe(ctx, raw, fname)
		if err != nil {
			return 200, map[string]any{"ok": false, "error": err.Error()}, true
		}
		return 200, map[string]any{"ok": true, "text": text}, true

	case "StartNarration":
		id := "nar-" + randHex(5)
		now := time.Now()
		sess := &narrationSession{
			ID:        id,
			CascadeID: compatFirstStr(body, "cascadeId"),
			Active:    true,
			CreatedAt: now,
			UpdatedAt: now,
		}
		vm.mu.Lock()
		vm.sessions[id] = sess
		vm.lastDebug = map[string]any{"status": "active", "sessionId": id, "updatedAt": now.UTC().Format(time.RFC3339)}
		vm.mu.Unlock()
		return 200, map[string]any{"ok": true, "sessionId": id, "session": sess}, true

	case "SendNarrationTurn":
		id := compatFirstStr(body, "sessionId", "id")
		text := compatFirstStr(body, "text", "transcript")
		vm.mu.Lock()
		sess := vm.sessions[id]
		if sess != nil {
			sess.Turns = append(sess.Turns, text)
			sess.UpdatedAt = time.Now()
		}
		vm.mu.Unlock()
		if sess == nil {
			return 404, map[string]any{"ok": false, "error": "narration session not found"}, true
		}
		return 200, map[string]any{"ok": true, "sessionId": id, "turnCount": len(sess.Turns)}, true

	case "EndNarration":
		id := compatFirstStr(body, "sessionId", "id")
		vm.mu.Lock()
		sess := vm.sessions[id]
		if sess != nil {
			sess.Active = false
			sess.UpdatedAt = time.Now()
		}
		vm.lastDebug = map[string]any{"status": "ended", "sessionId": id, "updatedAt": time.Now().UTC().Format(time.RFC3339)}
		vm.mu.Unlock()
		return 200, map[string]any{"ok": true, "sessionId": id}, true

	case "GetVoiceCallDebug":
		vm.mu.RLock()
		dbg := vm.lastDebug
		n := len(vm.sessions)
		vm.mu.RUnlock()
		return 200, map[string]any{"ok": true, "debug": dbg, "sessions": n, "engines": vm.availableEngines()}, true

	default:
		return 0, nil, false
	}
}

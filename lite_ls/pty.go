package main

import (
	"bytes"
	"encoding/base64"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"sync"
	"time"
)

type ptySession struct {
	id          string
	title       string
	cwd         string
	master      *os.File
	stdinWriter io.WriteCloser
	cmd         *exec.Cmd
	mu          sync.Mutex
	scrollback  bytes.Buffer
	offset      int64
	exited      bool
	exitCode    int
	subs        []chan map[string]any
}

func (ps *ptySession) emit(evt map[string]any) {
	ps.mu.Lock()
	subs := append([]chan map[string]any(nil), ps.subs...)
	ps.mu.Unlock()
	for _, ch := range subs {
		select {
		case ch <- evt:
		default:
		}
	}
}

func (ps *ptySession) meta() map[string]any {
	ps.mu.Lock()
	defer ps.mu.Unlock()
	status := "RUNNING"
	if ps.exited {
		status = "EXITED"
	}
	return map[string]any{
		"terminalId": ps.id,
		"title":      ps.title,
		"cwd":        ps.cwd,
		"status":     status,
		"exitCode":   ps.exitCode,
		"offset":     ps.offset,
	}
}

func (ps *ptySession) writeBytes(data []byte) (int64, error) {
	if len(data) == 0 {
		ps.mu.Lock()
		off := ps.offset
		ps.mu.Unlock()
		return off, nil
	}
	_, err := ps.stdinWriter.Write(data)
	ps.mu.Lock()
	ps.offset += int64(len(data))
	off := ps.offset
	ps.mu.Unlock()
	return off, err
}

func (ps *ptySession) close() {
	ps.mu.Lock()
	if ps.cmd != nil && ps.cmd.Process != nil && !ps.exited {
		_ = ps.cmd.Process.Kill()
	}
	if ps.stdinWriter != nil && ps.stdinWriter != ps.master {
		_ = ps.stdinWriter.Close()
	}
	if ps.master != nil {
		_ = ps.master.Close()
	}
	ps.mu.Unlock()
}

type ptyManager struct {
	mu       sync.RWMutex
	sessions map[string]*ptySession
}

func newPtyManager() *ptyManager {
	return &ptyManager{sessions: map[string]*ptySession{}}
}

func (pm *ptyManager) create(cwd, title string, cols, rows int) (*ptySession, error) {
	if cwd == "" {
		cwd, _ = os.Getwd()
	}
	if st, err := os.Stat(cwd); err != nil || !st.IsDir() {
		cwd = filepath.Dir(cwd)
	}
	ps, reader, err := startShellProcess(cwd, title, cols, rows)
	if err != nil {
		return nil, err
	}
	id := ps.id

	pm.mu.Lock()
	pm.sessions[id] = ps
	pm.mu.Unlock()

	go func() {
		defer func() {
			if reader != nil {
				_ = reader.Close()
			}
		}()
		buf := make([]byte, 16384)
		for {
			n, err := reader.Read(buf)
			if n > 0 {
				chunk := make([]byte, n)
				copy(chunk, buf[:n])
				ps.mu.Lock()
				ps.scrollback.Write(chunk)
				if ps.scrollback.Len() > 256*1024 {
					b := ps.scrollback.Bytes()
					keep := b[len(b)-256*1024:]
					ps.scrollback.Reset()
					ps.scrollback.Write(keep)
				}
				ps.mu.Unlock()
				ps.emit(map[string]any{
					"terminalId": id,
					"event": map[string]any{
						"case":  "output",
						"value": base64.StdEncoding.EncodeToString(chunk),
					},
					"output": base64.StdEncoding.EncodeToString(chunk),
				})
			}
			if err != nil {
				break
			}
		}
		exitCode := 0
		if err := ps.cmd.Wait(); err != nil {
			if ee, ok := err.(*exec.ExitError); ok {
				exitCode = ee.ExitCode()
			} else {
				exitCode = -1
			}
		}
		ps.mu.Lock()
		ps.exited = true
		ps.exitCode = exitCode
		ps.mu.Unlock()
		ps.emit(map[string]any{
			"terminalId": id,
			"event": map[string]any{
				"case":  "exitCode",
				"value": exitCode,
			},
			"exitCode": exitCode,
		})
	}()

	return ps, nil
}

func (pm *ptyManager) get(id string) *ptySession {
	pm.mu.RLock()
	defer pm.mu.RUnlock()
	return pm.sessions[id]
}

func (pm *ptyManager) list() []map[string]any {
	pm.mu.RLock()
	defer pm.mu.RUnlock()
	out := make([]map[string]any, 0, len(pm.sessions))
	for _, ps := range pm.sessions {
		out = append(out, ps.meta())
	}
	return out
}

func (pm *ptyManager) remove(id string) bool {
	pm.mu.Lock()
	ps := pm.sessions[id]
	delete(pm.sessions, id)
	pm.mu.Unlock()
	if ps == nil {
		return false
	}
	ps.close()
	return true
}

func (pm *ptyManager) closeAll() {
	pm.mu.Lock()
	all := make([]*ptySession, 0, len(pm.sessions))
	for id, ps := range pm.sessions {
		all = append(all, ps)
		delete(pm.sessions, id)
	}
	pm.mu.Unlock()
	for _, ps := range all {
		ps.close()
	}
}

func (ps *ptySession) subscribe() (chan map[string]any, []byte, string, string, bool, int) {
	ch := make(chan map[string]any, 64)
	ps.mu.Lock()
	ps.subs = append(ps.subs, ch)
	sb := append([]byte(nil), ps.scrollback.Bytes()...)
	title, cwd, exited, exitCode := ps.title, ps.cwd, ps.exited, ps.exitCode
	ps.mu.Unlock()
	return ch, sb, title, cwd, exited, exitCode
}

func (ps *ptySession) unsubscribe(ch chan map[string]any) {
	ps.mu.Lock()
	defer ps.mu.Unlock()
	for i, s := range ps.subs {
		if s == ch {
			ps.subs = append(ps.subs[:i], ps.subs[i+1:]...)
			return
		}
	}
}

func parseInputBytes(body map[string]any) ([]byte, int, int) {
	var raw []byte
	var cols, rows int
	if s, ok := body["input"].(string); ok && s != "" {
		if b, err := base64.StdEncoding.DecodeString(s); err == nil {
			raw = b
		} else {
			raw = []byte(s)
		}
	}
	if r, ok := body["resize"].(map[string]any); ok {
		cols = toInt(r["cols"])
		rows = toInt(r["rows"])
	}
	if act, ok := body["action"].(map[string]any); ok {
		c, _ := act["case"].(string)
		switch c {
		case "input":
			if s, ok := act["value"].(string); ok {
				if b, err := base64.StdEncoding.DecodeString(s); err == nil {
					raw = b
				} else {
					raw = []byte(s)
				}
			}
		case "resize":
			if r, ok := act["value"].(map[string]any); ok {
				cols = toInt(r["cols"])
				rows = toInt(r["rows"])
			}
		}
	}
	return raw, cols, rows
}

func toInt(v any) int {
	switch t := v.(type) {
	case float64:
		return int(t)
	case int:
		return t
	default:
		return 0
	}
}

var _ = time.Second

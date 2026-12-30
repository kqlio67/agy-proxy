package main

import (
	"bufio"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

type agySummaryRow struct {
	ConversationID    string
	Title             string
	StepCount         int
	LastModifiedTime  time.Time
	LastUserInputTime time.Time
	Status            string
}

func antigravityRoot() string {
	home := os.Getenv("HOME")
	if home == "" {
		return ""
	}
	return filepath.Join(home, ".gemini", "antigravity")
}

func isFreshHistoryEnabled() bool {
	v := strings.ToLower(strings.TrimSpace(os.Getenv("LITE_LS_FRESH_HISTORY")))
	return v == "1" || v == "true" || v == "yes" || v == "on"
}

func parseAgyTimestamp(raw string) time.Time {
	s := strings.TrimSpace(raw)
	if s == "" {
		return time.Time{}
	}
	layouts := []string{
		time.RFC3339Nano,
		time.RFC3339,
		"2006-01-02 15:04:05.999999999-07:00",
		"2006-01-02 15:04:05-07:00",
		"2006-01-02 15:04:05.999999999Z07:00",
		"2006-01-02 15:04:05Z07:00",
		"2006-01-02 15:04:05.999999999",
		"2006-01-02 15:04:05",
	}
	for _, layout := range layouts {
		if t, err := time.Parse(layout, s); err == nil {
			if t.Year() <= 1 {
				return time.Time{}
			}
			return t
		}
	}
	return time.Time{}
}

func extractUserRequestText(raw string) string {
	s := strings.TrimSpace(raw)
	if s == "" {
		return ""
	}
	const startTag = "<USER_REQUEST>"
	const endTag = "</USER_REQUEST>"
	if i := strings.Index(s, startTag); i >= 0 {
		rest := s[i+len(startTag):]
		if j := strings.Index(rest, endTag); j >= 0 {
			return strings.TrimSpace(rest[:j])
		}
		return strings.TrimSpace(rest)
	}
	for _, tag := range []string{"<ADDITIONAL_METADATA>", "<USER_SETTINGS_CHANGE>", "<CONTEXT_SUMMARY>"} {
		if idx := strings.Index(s, tag); idx >= 0 {
			s = strings.TrimSpace(s[:idx])
		}
	}
	return s
}

func decodeAgySummaryJSON(raw []byte) []agySummaryRow {
	var rows []map[string]any
	if len(raw) == 0 || json.Unmarshal(raw, &rows) != nil {
		return nil
	}
	out := make([]agySummaryRow, 0, len(rows))
	for _, r := range rows {
		cid := strings.TrimSpace(compatFirstStr(r, "conversation_id"))
		if cid == "" || strings.Contains(cid, "..") || strings.ContainsAny(cid, "/\\") {
			continue
		}
		title := strings.TrimSpace(compatFirstStr(r, "title"))
		if title == "" {
			title = "Imported Chat"
		}
		stepCount := toInt(r["step_count"])
		modTime := parseAgyTimestamp(compatFirstStr(r, "last_modified_time"))
		lastUser := parseAgyTimestamp(compatFirstStr(r, "last_user_input_time"))
		status := strings.TrimSpace(compatFirstStr(r, "status"))
		if status == "" {
			status = "CASCADE_RUN_STATUS_IDLE"
		}
		out = append(out, agySummaryRow{
			ConversationID:    cid,
			Title:             title,
			StepCount:         stepCount,
			LastModifiedTime:  modTime,
			LastUserInputTime: lastUser,
			Status:            status,
		})
	}
	return out
}

func queryAgySQLiteViaCLI(dbPath string) []agySummaryRow {
	sqliteBin, err := exec.LookPath("sqlite3")
	if err != nil {
		return nil
	}
	const q = "SELECT conversation_id, title, step_count, last_modified_time, last_user_input_time, status FROM conversation_summaries WHERE IFNULL(parent_conversation_id,'') = '' AND IFNULL(nesting_depth, 0) = 0 ORDER BY last_modified_time DESC LIMIT 200;"
	out, err := exec.Command(sqliteBin, "-readonly", "-json", dbPath, q).Output()
	if err != nil {
		return nil
	}
	return decodeAgySummaryJSON(out)
}

func queryAgySQLiteViaPython(dbPath string) []agySummaryRow {
	const pyScript = `
import json, sqlite3, sys
uri = "file:" + sys.argv[1] + "?mode=ro"
con = sqlite3.connect(uri, uri=True, timeout=2.0)
con.row_factory = sqlite3.Row
rows = con.execute(
    "SELECT conversation_id, title, step_count, last_modified_time, last_user_input_time, status "
    "FROM conversation_summaries "
    "WHERE IFNULL(parent_conversation_id,'') = '' AND IFNULL(nesting_depth, 0) = 0 "
    "ORDER BY last_modified_time DESC LIMIT 200;"
).fetchall()
print(json.dumps([dict(r) for r in rows]))
`
	for _, bin := range []string{"python3", "python"} {
		pyBin, err := exec.LookPath(bin)
		if err != nil {
			continue
		}
		out, err := exec.Command(pyBin, "-c", pyScript, dbPath).Output()
		if err == nil && len(out) > 0 {
			if rows := decodeAgySummaryJSON(out); len(rows) > 0 {
				return rows
			}
		}
	}
	return nil
}

func scanAgyBrainTranscripts(root string) []agySummaryRow {
	brainDir := filepath.Join(root, "brain")
	entries, err := os.ReadDir(brainDir)
	if err != nil {
		return nil
	}
	var out []agySummaryRow
	for _, e := range entries {
		if !e.IsDir() {
			continue
		}
		cid := e.Name()
		if strings.Contains(cid, "..") || strings.ContainsAny(cid, "/\\") || cid == "tempmediaStorage" {
			continue
		}
		txPath := filepath.Join(brainDir, cid, ".system_generated", "logs", "transcript.jsonl")
		info, err := os.Stat(txPath)
		if err != nil || info.IsDir() {
			continue
		}
		f, err := os.Open(txPath)
		if err != nil {
			continue
		}
		var (
			lineCount int
			title     string
			hasUser   bool
			lastTS    time.Time
			lastUser  time.Time
		)
		sc := bufio.NewScanner(f)
		sc.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
		for sc.Scan() {
			line := sc.Bytes()
			if len(line) == 0 {
				continue
			}
			lineCount++
			var row map[string]any
			if json.Unmarshal(line, &row) != nil {
				continue
			}
			ts := parseAgyTimestamp(compatFirstStr(row, "created_at"))
			if ts.After(lastTS) {
				lastTS = ts
			}
			if compatFirstStr(row, "type") == "USER_INPUT" {
				txt := extractUserRequestText(compatFirstStr(row, "content"))
				if txt != "" {
					hasUser = true
					if title == "" {
						title = truncateRunes(txt, 60)
					}
					if ts.After(lastUser) {
						lastUser = ts
					}
				}
			}
		}
		_ = f.Close()
		if !hasUser {
			continue
		}
		if lastTS.IsZero() {
			lastTS = info.ModTime()
		}
		if lastUser.IsZero() {
			lastUser = lastTS
		}
		out = append(out, agySummaryRow{
			ConversationID:    cid,
			Title:             title,
			StepCount:         lineCount,
			LastModifiedTime:  lastTS,
			LastUserInputTime: lastUser,
			Status:            "CASCADE_RUN_STATUS_IDLE",
		})
	}
	return out
}

func listAntigravitySummaries() []agySummaryRow {
	root := antigravityRoot()
	if root == "" {
		return nil
	}
	byID := map[string]agySummaryRow{}
	dbPath := filepath.Join(root, "conversation_summaries.db")
	if st, err := os.Stat(dbPath); err == nil && !st.IsDir() {
		rows := queryAgySQLiteViaCLI(dbPath)
		if len(rows) == 0 {
			rows = queryAgySQLiteViaPython(dbPath)
		}
		for _, r := range rows {
			byID[r.ConversationID] = r
		}
	}
	for _, r := range scanAgyBrainTranscripts(root) {
		if _, exists := byID[r.ConversationID]; !exists {
			byID[r.ConversationID] = r
		}
	}
	if len(byID) == 0 {
		return nil
	}
	out := make([]agySummaryRow, 0, len(byID))
	for _, r := range byID {
		out = append(out, r)
	}
	sort.Slice(out, func(i, j int) bool {
		return out[i].LastModifiedTime.After(out[j].LastModifiedTime)
	})
	return out
}

func loadAntigravityTranscriptSteps(convID string) []stepRec {
	root := antigravityRoot()
	if root == "" || convID == "" || strings.Contains(convID, "..") || strings.ContainsAny(convID, "/\\") {
		return nil
	}
	var txSteps []stepRec
	p := filepath.Join(root, "brain", convID, ".system_generated", "logs", "transcript.jsonl")
	if f, err := os.Open(p); err == nil {
		defer f.Close()
		sc := bufio.NewScanner(f)
		sc.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
		for sc.Scan() {
			var row map[string]any
			if json.Unmarshal(sc.Bytes(), &row) != nil {
				continue
			}
			rowType := compatFirstStr(row, "type")
			ts := parseAgyTimestamp(compatFirstStr(row, "created_at"))
			if ts.IsZero() {
				ts = time.Now()
			}
			tsStr := ts.UTC().Format(time.RFC3339Nano)
			switch rowType {
			case "USER_INPUT":
				text := extractUserRequestText(compatFirstStr(row, "content"))
				if text == "" {
					continue
				}
				txSteps = append(txSteps, stepRec{
					Index:    len(txSteps),
					Role:     "user",
					StepType: "CORTEX_STEP_TYPE_USER_INPUT",
					Content:  text,
					Metadata: map[string]any{
						"completedAt": tsStr,
					},
					CreatedAt: ts,
				})
			case "PLANNER_RESPONSE":
				content := compatFirstStr(row, "content")
				thinking := compatFirstStr(row, "thinking")
				model := compatFirstStr(row, "model")
				if strings.TrimSpace(content) == "" && strings.TrimSpace(thinking) == "" {
					continue
				}
				meta := map[string]any{
					"completedAt": tsStr,
				}
				if thinking != "" {
					meta["thinking"] = thinking
				}
				if model != "" {
					meta["model"] = model
				}
				txSteps = append(txSteps, stepRec{
					Index:     len(txSteps),
					Role:      "assistant",
					StepType:  "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
					Content:   content,
					Metadata:  meta,
					CreatedAt: ts,
				})
			}
		}
	}
	// Prefer native SQLite DB steps when transcript is missing or behind.
	dbSteps := loadAntigravityStepsFromDB(convID)
	if len(dbSteps) > len(txSteps) {
		return dbSteps
	}
	return txSteps
}

// listAntigravityChats provides backwards-compatible JSON rows for /v1/lite/antigravity-chats.
func listAntigravityChats() []map[string]any {
	rows := listAntigravitySummaries()
	out := make([]map[string]any, 0, len(rows))
	for _, r := range rows {
		out = append(out, map[string]any{
			"conversation_id":      r.ConversationID,
			"title":                r.Title,
			"step_count":           r.StepCount,
			"updated_at":           r.LastModifiedTime.UTC().Format(time.RFC3339Nano),
			"last_modified_time":   r.LastModifiedTime.UTC().Format(time.RFC3339Nano),
			"last_user_input_time": r.LastUserInputTime.UTC().Format(time.RFC3339Nano),
			"status":               r.Status,
		})
	}
	return out
}

// readAntigravityChatSteps returns raw transcript.jsonl records for /v1/lite/antigravity-chats/<id>.
func readAntigravityChatSteps(convID string) []map[string]any {
	root := antigravityRoot()
	if root == "" || convID == "" || strings.Contains(convID, "..") || strings.ContainsAny(convID, "/\\") {
		return []map[string]any{}
	}
	p := filepath.Join(root, "brain", convID, ".system_generated", "logs", "transcript.jsonl")
	f, err := os.Open(p)
	if err != nil {
		return []map[string]any{}
	}
	defer f.Close()
	var steps []map[string]any
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for sc.Scan() {
		var row map[string]any
		if json.Unmarshal(sc.Bytes(), &row) == nil {
			steps = append(steps, row)
		}
	}
	return steps
}

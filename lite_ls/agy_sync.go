package main

import (
	"bytes"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

var agySyncMu sync.Mutex

// --- Minimal zero-dependency protobuf wire encoder ---

type pbBuf struct {
	b []byte
}

func (p *pbBuf) appendVarint(v uint64) {
	var tmp [binary.MaxVarintLen64]byte
	n := binary.PutUvarint(tmp[:], v)
	p.b = append(p.b, tmp[:n]...)
}

func (p *pbBuf) tag(field int, wt int) {
	p.appendVarint(uint64(field<<3 | wt))
}

func (p *pbBuf) varint(field int, val uint64) {
	p.tag(field, 0)
	p.appendVarint(val)
}

func (p *pbBuf) bytes(field int, data []byte) {
	p.tag(field, 2)
	p.appendVarint(uint64(len(data)))
	p.b = append(p.b, data...)
}

func (p *pbBuf) str(field int, s string) {
	if s == "" {
		return
	}
	p.bytes(field, []byte(s))
}

func (p *pbBuf) timestamp(field int, t time.Time) {
	if t.IsZero() {
		return
	}
	var sub pbBuf
	sub.varint(1, uint64(t.Unix()))
	if ns := t.Nanosecond(); ns > 0 {
		sub.varint(2, uint64(ns))
	}
	p.bytes(field, sub.b)
}

func (p *pbBuf) duration(field int, d time.Duration) {
	if d <= 0 {
		return
	}
	var sub pbBuf
	sec := int64(d / time.Second)
	ns := int64(d % time.Second)
	if sec > 0 {
		sub.varint(1, uint64(sec))
	}
	if ns > 0 {
		sub.varint(2, uint64(ns))
	}
	p.bytes(field, sub.b)
}

// --- Minimal zero-dependency protobuf wire decoder ---

type pbField struct {
	num    int
	wt     int
	varint uint64
	bytes  []byte
}

func pbDecodeFields(data []byte) []pbField {
	var out []pbField
	i := 0
	n := len(data)
	for i < n {
		key, kn := binary.Uvarint(data[i:])
		if kn <= 0 {
			break
		}
		i += kn
		fnum := int(key >> 3)
		wt := int(key & 7)
		switch wt {
		case 0:
			v, vn := binary.Uvarint(data[i:])
			if vn <= 0 {
				return out
			}
			i += vn
			out = append(out, pbField{num: fnum, wt: wt, varint: v})
		case 1:
			if i+8 > n {
				return out
			}
			i += 8
		case 2:
			ln, lnN := binary.Uvarint(data[i:])
			if lnN <= 0 {
				return out
			}
			i += lnN
			if ln > uint64(n-i) {
				return out
			}
			end := i + int(ln)
			out = append(out, pbField{num: fnum, wt: wt, bytes: data[i:end]})
			i = end
		case 5:
			if i+4 > n {
				return out
			}
			i += 4
		default:
			return out
		}
	}
	return out
}

func pbDecodeTimestamp(data []byte) time.Time {
	var sec int64
	var nsec int64
	for _, f := range pbDecodeFields(data) {
		switch f.num {
		case 1:
			if f.wt == 0 {
				sec = int64(f.varint)
			}
		case 2:
			if f.wt == 0 {
				nsec = int64(f.varint)
			}
		}
	}
	if sec <= 0 {
		return time.Time{}
	}
	t := time.Unix(sec, nsec).UTC()
	if t.Year() <= 1 {
		return time.Time{}
	}
	return t
}

// --- Native Antigravity 2.43.1 protobuf encoders ---

func encodeAgyStepProto(trajID, cid, execID string, idx int, st stepRec) (stepType, status int, metaBytes, payloadBytes []byte) {
	created := st.CreatedAt
	if created.IsZero() {
		created = time.Now().UTC()
	}
	completed := created
	if st.Metadata != nil {
		if raw, ok := st.Metadata["completedAt"].(string); ok {
			if parsed := parseAgyTimestamp(raw); !parsed.IsZero() {
				completed = parsed
			}
		}
		if e, ok := st.Metadata["executionId"].(string); ok && strings.TrimSpace(e) != "" {
			execID = strings.TrimSpace(e)
		}
	}
	if execID == "" {
		execID = "lite-ls-" + cid
	}

	var srcInfo pbBuf
	srcInfo.str(1, trajID)
	srcInfo.varint(2, uint64(idx))
	srcInfo.str(4, cid)

	var source int
	switch {
	case st.Role == "user":
		stepType = 14 // USER_INPUT
		status = 3    // DONE
		source = 4    // USER_EXPLICIT
	case st.StepType == "CORTEX_STEP_TYPE_ERROR_MESSAGE":
		stepType = 17 // ERROR_MESSAGE
		status = 7    // ERROR
		source = 2    // MODEL
	default:
		stepType = 15 // PLANNER_RESPONSE
		status = 3    // DONE
		source = 2    // MODEL
	}

	var meta pbBuf
	meta.timestamp(1, created)
	meta.varint(3, uint64(source))
	meta.timestamp(6, created)
	meta.timestamp(7, completed)
	meta.timestamp(8, completed)
	meta.str(12, execID)
	meta.bytes(20, srcInfo.b)
	metaBytes = meta.b

	var payload pbBuf
	payload.varint(1, uint64(stepType))
	payload.varint(4, uint64(status))
	payload.bytes(5, metaBytes)

	switch stepType {
	case 14: // USER_INPUT
		var item pbBuf
		item.str(1, st.Content)
		var ui pbBuf
		ui.str(2, st.Content)
		ui.bytes(3, item.b)
		payload.bytes(19, ui.b)
	case 15: // PLANNER_RESPONSE
		var pr pbBuf
		pr.str(1, st.Content)
		if st.Metadata != nil {
			if th, ok := st.Metadata["thinking"].(string); ok && th != "" {
				pr.str(3, th)
			}
		}
		pr.str(8, st.Content)
		if st.Metadata != nil {
			if td, ok := st.Metadata["thinkingDuration"].(string); ok && td != "" {
				if d, err := time.ParseDuration(strings.TrimSpace(td)); err == nil && d > 0 {
					pr.duration(11, d)
				}
			}
		}
		pr.varint(12, 2)
		payload.bytes(20, pr.b)
	case 17: // ERROR_MESSAGE
		var errBody pbBuf
		errBody.str(1, st.Content)
		payload.bytes(21, errBody.b)
	}
	payloadBytes = payload.b
	return stepType, status, metaBytes, payloadBytes
}

func encodeAgySummaryAndMetaProto(
	trajID, cid, title, workspaceURI, projectID string,
	stepCount, lastUserIdx int,
	created, modified, lastUser time.Time,
) (rawSummary, trajMeta []byte) {
	if created.IsZero() {
		created = time.Now().UTC()
	}
	if modified.IsZero() {
		modified = created
	}
	if lastUser.IsZero() {
		lastUser = modified
	}
	if projectID == "" {
		projectID = "outside-of-project"
	}

	var ws pbBuf
	if workspaceURI != "" {
		ws.str(1, workspaceURI)
		ws.str(2, workspaceURI)
	}

	var tm pbBuf
	if len(ws.b) > 0 {
		tm.bytes(1, ws.b)
	}
	tm.timestamp(2, created)
	tm.str(6, cid)
	if workspaceURI != "" {
		tm.str(7, workspaceURI)
	}
	tm.str(18, projectID)
	tm.varint(25, 1)
	trajMeta = tm.b

	var ann pbBuf
	ann.str(1, title)

	var rs pbBuf
	rs.str(1, title)
	rs.varint(2, uint64(stepCount))
	rs.timestamp(3, modified)
	rs.str(4, trajID)
	rs.varint(5, 1) // IDLE
	rs.timestamp(7, created)
	if len(ws.b) > 0 {
		rs.bytes(9, ws.b)
	}
	rs.timestamp(10, lastUser)
	rs.bytes(15, ann.b)
	if lastUserIdx >= 0 {
		rs.varint(16, uint64(lastUserIdx))
	}
	rs.bytes(17, trajMeta)
	rs.varint(22, 4)
	rs.varint(28, 1)
	rawSummary = rs.b
	return rawSummary, trajMeta
}

func decodeAgyStepPayload(stepType int, metaBytes, payloadBytes []byte) (stepRec, bool) {
	var created time.Time
	for _, f := range pbDecodeFields(metaBytes) {
		if f.num == 1 && f.wt == 2 {
			created = pbDecodeTimestamp(f.bytes)
			break
		}
	}
	if created.IsZero() {
		for _, f := range pbDecodeFields(payloadBytes) {
			if f.num == 5 && f.wt == 2 {
				for _, mf := range pbDecodeFields(f.bytes) {
					if mf.num == 1 && mf.wt == 2 {
						created = pbDecodeTimestamp(mf.bytes)
						break
					}
				}
			}
		}
	}
	if created.IsZero() {
		created = time.Now().UTC()
	}
	tsStr := created.UTC().Format(time.RFC3339Nano)

	switch stepType {
	case 14: // USER_INPUT
		text := ""
		for _, f := range pbDecodeFields(payloadBytes) {
			if f.num == 19 && f.wt == 2 {
				var itemTexts []string
				for _, uf := range pbDecodeFields(f.bytes) {
					if uf.num == 2 && uf.wt == 2 && text == "" {
						text = string(uf.bytes)
					} else if uf.num == 3 && uf.wt == 2 {
						for _, itf := range pbDecodeFields(uf.bytes) {
							if itf.num == 1 && itf.wt == 2 {
								itemTexts = append(itemTexts, string(itf.bytes))
							}
						}
					}
				}
				if strings.TrimSpace(text) == "" && len(itemTexts) > 0 {
					text = strings.Join(itemTexts, "")
				}
			}
		}
		text = extractUserRequestText(text)
		if strings.TrimSpace(text) == "" {
			return stepRec{}, false
		}
		return stepRec{
			Role:      "user",
			StepType:  "CORTEX_STEP_TYPE_USER_INPUT",
			Content:   text,
			Metadata:  map[string]any{"completedAt": tsStr},
			CreatedAt: created,
		}, true

	case 15: // PLANNER_RESPONSE
		var content, thinking string
		for _, f := range pbDecodeFields(payloadBytes) {
			if f.num == 20 && f.wt == 2 {
				for _, pf := range pbDecodeFields(f.bytes) {
					switch pf.num {
					case 1:
						if pf.wt == 2 && content == "" {
							content = string(pf.bytes)
						}
					case 3:
						if pf.wt == 2 && thinking == "" {
							thinking = string(pf.bytes)
						}
					case 8:
						if pf.wt == 2 && content == "" {
							content = string(pf.bytes)
						}
					}
				}
			}
		}
		if strings.TrimSpace(content) == "" && strings.TrimSpace(thinking) == "" {
			return stepRec{}, false
		}
		meta := map[string]any{"completedAt": tsStr}
		if thinking != "" {
			meta["thinking"] = thinking
		}
		return stepRec{
			Role:      "assistant",
			StepType:  "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
			Content:   content,
			Metadata:  meta,
			CreatedAt: created,
		}, true
	}
	return stepRec{}, false
}

// --- SQLite helpers via python3 stdlib sqlite3 (WAL + busy_timeout) ---

func findPythonForSQLite() string {
	for _, bin := range []string{"python3", "python"} {
		if p, err := exec.LookPath(bin); err == nil {
			return p
		}
	}
	return ""
}

func isSyncableStep(st stepRec) bool {
	return st.Role == "user" || st.Role == "assistant" || st.StepType == "CORTEX_STEP_TYPE_ERROR_MESSAGE"
}

func syncTrajectoryToAntigravityDB(
	cid, title, workspace string,
	created, modified, lastUser time.Time,
	steps []stepRec,
	startFromIdx int,
) (int, error) {
	agySyncMu.Lock()
	defer agySyncMu.Unlock()
	return syncTrajectoryToAntigravityDBLocked(cid, title, workspace, created, modified, lastUser, steps, startFromIdx)
}

func syncTrajectoryToAntigravityDBLocked(
	cid, title, workspace string,
	created, modified, lastUser time.Time,
	steps []stepRec,
	startFromIdx int,
) (int, error) {
	if isFreshHistoryEnabled() {
		return len(steps), nil
	}
	root := antigravityRoot()
	if root == "" || cid == "" || strings.Contains(cid, "..") || strings.ContainsAny(cid, "/\\") {
		return len(steps), nil
	}
	pyBin := findPythonForSQLite()
	if pyBin == "" {
		return startFromIdx, nil
	}

	if startFromIdx < 0 {
		startFromIdx = 0
	}
	if startFromIdx > len(steps) {
		startFromIdx = len(steps)
	}
	if created.IsZero() {
		created = time.Now().UTC()
	}
	if modified.IsZero() {
		modified = created
	}
	if lastUser.IsZero() {
		lastUser = modified
	}
	workspaceURI := ""
	if strings.TrimSpace(workspace) != "" {
		workspaceURI = toFileURI(workspace)
	}

	// Build JSON payload for Python helper to perform WAL-safe append + summary upsert + pb refresh.
	type rawStepPayload struct {
		StepType    int    `json:"step_type"`
		Status      int    `json:"status"`
		MetaB64     string `json:"meta_b64"`
		PayloadB64  string `json:"payload_b64"`
		Role        string `json:"role"`
		TypeName    string `json:"type_name"`
		CreatedAt   string `json:"created_at"`
		Content     string `json:"content"`
		Thinking    string `json:"thinking,omitempty"`
		Model       string `json:"model,omitempty"`
		IsUser      bool   `json:"is_user"`
		IsAssistant bool   `json:"is_assistant"`
	}

	newSteps := make([]rawStepPayload, 0, len(steps)-startFromIdx)
	for i := startFromIdx; i < len(steps); i++ {
		st := steps[i]
		if !isSyncableStep(st) {
			continue
		}
		execID := ""
		thinking := ""
		model := ""
		if st.Metadata != nil {
			execID, _ = st.Metadata["executionId"].(string)
			thinking, _ = st.Metadata["thinking"].(string)
			model, _ = st.Metadata["model"].(string)
		}
		stType, stStatus, metaB, payB := encodeAgyStepProto(cid, cid, execID, i, st)
		ts := st.CreatedAt
		if ts.IsZero() {
			ts = time.Now().UTC()
		}
		typeName := "PLANNER_RESPONSE"
		if st.Role == "user" {
			typeName = "USER_INPUT"
		} else if st.StepType == "CORTEX_STEP_TYPE_ERROR_MESSAGE" {
			typeName = "ERROR_MESSAGE"
		}
		newSteps = append(newSteps, rawStepPayload{
			StepType:    stType,
			Status:      stStatus,
			MetaB64:     base64.StdEncoding.EncodeToString(metaB),
			PayloadB64:  base64.StdEncoding.EncodeToString(payB),
			Role:        st.Role,
			TypeName:    typeName,
			CreatedAt:   ts.UTC().Format(time.RFC3339Nano),
			Content:     st.Content,
			Thinking:    thinking,
			Model:       model,
			IsUser:      st.Role == "user",
			IsAssistant: st.Role == "assistant",
		})
	}

	// Also build fallback raw_summary & traj_meta in Go so Python can store them directly
	// or update step_count/title cleanly.
	lastUserIdx := -1
	for i := len(steps) - 1; i >= 0; i-- {
		if steps[i].Role == "user" {
			lastUserIdx = i
			if !steps[i].CreatedAt.IsZero() {
				lastUser = steps[i].CreatedAt
			}
			break
		}
	}
	rawSummary, trajMeta := encodeAgySummaryAndMetaProto(
		cid, cid, title, workspaceURI, "outside-of-project",
		len(steps), lastUserIdx, created, modified, lastUser,
	)

	req := map[string]any{
		"root":            root,
		"cid":             cid,
		"title":           title,
		"workspace_uri":   workspaceURI,
		"created_at":      created.UTC().Format("2006-01-02 15:04:05.999999999+00:00"),
		"modified_at":     modified.UTC().Format("2006-01-02 15:04:05.999999999+00:00"),
		"last_user_at":    lastUser.UTC().Format("2006-01-02 15:04:05.999999999+00:00"),
		"total_steps":     len(steps),
		"last_user_idx":   lastUserIdx,
		"raw_summary_b64": base64.StdEncoding.EncodeToString(rawSummary),
		"traj_meta_b64":   base64.StdEncoding.EncodeToString(trajMeta),
		"new_steps":       newSteps,
	}
	reqBytes, err := json.Marshal(req)
	if err != nil {
		return startFromIdx, err
	}

	const pySyncScript = `
import base64, json, os, sqlite3, sys

payload = json.loads(sys.stdin.read())
root = payload["root"]
cid = payload["cid"]
title = payload["title"]
ws_uri = payload["workspace_uri"]
mod_at = payload["modified_at"]
last_user_at = payload["last_user_at"]
last_user_idx = int(payload["last_user_idx"])
raw_summary = base64.b64decode(payload["raw_summary_b64"])
traj_meta_blob = base64.b64decode(payload["traj_meta_b64"])
new_steps = payload["new_steps"]

conv_dir = os.path.join(root, "conversations")
os.makedirs(conv_dir, exist_ok=True)
conv_db = os.path.join(conv_dir, f"{cid}.db")
sum_db = os.path.join(root, "conversation_summaries.db")
pb_path = os.path.join(root, "agyhub_summaries_proto.pb")

# 1. Per-conversation SQLite DB (append-safe, never overwrites existing steps)
con = sqlite3.connect(conv_db, timeout=5.0)
try:
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    con.executescript("""
        CREATE TABLE IF NOT EXISTS trajectory_meta (
            trajectory_id text,
            cascade_id text,
            trajectory_type integer,
            source integer,
            PRIMARY KEY (trajectory_id)
        );
        CREATE TABLE IF NOT EXISTS steps (
            idx integer,
            step_type integer NOT NULL DEFAULT 0,
            status integer NOT NULL DEFAULT 0,
            has_subtrajectory numeric NOT NULL DEFAULT false,
            metadata blob,
            error_details blob,
            permissions blob,
            task_details blob,
            render_info blob,
            step_payload blob,
            step_format integer NOT NULL DEFAULT 0,
            PRIMARY KEY (idx)
        );
        CREATE TABLE IF NOT EXISTS gen_metadata (
            idx integer,
            data blob,
            size integer NOT NULL DEFAULT 0,
            PRIMARY KEY (idx)
        );
        CREATE TABLE IF NOT EXISTS executor_metadata (
            idx integer,
            data blob,
            PRIMARY KEY (idx)
        );
        CREATE TABLE IF NOT EXISTS parent_references (
            idx integer,
            data blob,
            PRIMARY KEY (idx)
        );
        CREATE TABLE IF NOT EXISTS trajectory_metadata_blob (
            id text DEFAULT "main",
            data blob,
            PRIMARY KEY (id)
        );
        CREATE TABLE IF NOT EXISTS battle_mode_infos (
            idx integer,
            data blob,
            PRIMARY KEY (idx)
        );
    """)
    con.execute("BEGIN IMMEDIATE")
    row = con.execute("SELECT trajectory_id FROM trajectory_meta LIMIT 1").fetchone()
    if not row:
        con.execute(
            "INSERT INTO trajectory_meta (trajectory_id, cascade_id, trajectory_type, source) VALUES (?, ?, 4, 1)",
            (cid, cid),
        )
    has_tm = con.execute("SELECT 1 FROM trajectory_metadata_blob WHERE id='main'").fetchone()
    if not has_tm:
        con.execute(
            "INSERT INTO trajectory_metadata_blob (id, data) VALUES ('main', ?)",
            (traj_meta_blob,),
        )
    max_idx = con.execute("SELECT COALESCE(MAX(idx), -1) FROM steps").fetchone()[0]
    next_idx = int(max_idx) + 1
    appended_records = []
    for st in new_steps:
        meta_b = base64.b64decode(st["meta_b64"])
        pay_b = base64.b64decode(st["payload_b64"])
        con.execute(
            "INSERT OR IGNORE INTO steps (idx, step_type, status, has_subtrajectory, metadata, step_payload, step_format) VALUES (?, ?, ?, 0, ?, ?, 0)",
            (next_idx, int(st["step_type"]), int(st["status"]), meta_b, pay_b),
        )
        rec = {
            "step_index": next_idx,
            "source": "USER_EXPLICIT" if st["is_user"] else "MODEL",
            "type": st["type_name"],
            "status": "DONE" if st["type_name"] != "ERROR_MESSAGE" else "ERROR",
            "created_at": st["created_at"],
            "content": st["content"],
        }
        if st.get("thinking"):
            rec["thinking"] = st["thinking"]
        if st.get("model"):
            rec["model"] = st["model"]
        appended_records.append(rec)
        next_idx += 1
    final_count = max(next_idx, int(payload["total_steps"]))
    con.commit()
finally:
    con.close()

# 2. Append to transcript.jsonl for immediate read compatibility
if appended_records:
    tx_dir = os.path.join(root, "brain", cid, ".system_generated", "logs")
    os.makedirs(tx_dir, exist_ok=True)
    tx_path = os.path.join(tx_dir, "transcript.jsonl")
    with open(tx_path, "a", encoding="utf-8") as fh:
        for rec in appended_records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

# 3. Upsert conversation_summaries.db
scon = sqlite3.connect(sum_db, timeout=5.0)
try:
    scon.execute("PRAGMA journal_mode=WAL")
    scon.execute("PRAGMA busy_timeout=5000")
    scon.execute("""
        CREATE TABLE IF NOT EXISTS conversation_summaries (
            conversation_id text,
            title text NOT NULL DEFAULT "",
            preview text NOT NULL DEFAULT "",
            step_count integer NOT NULL DEFAULT 0,
            last_modified_time datetime NOT NULL,
            workspace_uris text NOT NULL,
            status text NOT NULL DEFAULT "",
            source text NOT NULL DEFAULT "",
            project_id text NOT NULL DEFAULT "",
            agent_name text NOT NULL DEFAULT "",
            parent_conversation_id text NOT NULL DEFAULT "",
            nesting_depth integer NOT NULL DEFAULT 0,
            battle_id text NOT NULL DEFAULT "",
            winning_conversation_id text NOT NULL DEFAULT "",
            not_fully_idle numeric NOT NULL DEFAULT false,
            killed numeric NOT NULL DEFAULT false,
            last_user_input_time datetime NOT NULL,
            last_user_input_step_index integer NOT NULL DEFAULT -1,
            app_data_dir text NOT NULL DEFAULT "",
            raw_summary blob,
            group_id text NOT NULL DEFAULT "",
            PRIMARY KEY (conversation_id)
        )
    """)
    scon.execute("BEGIN IMMEDIATE")
    existing = scon.execute(
        "SELECT workspace_uris, project_id, raw_summary FROM conversation_summaries WHERE conversation_id=?",
        (cid,),
    ).fetchone()
    ws_json = json.dumps([ws_uri] if ws_uri else [])
    proj_id = "outside-of-project"
    if existing:
        if existing[0]:
            ws_json = existing[0]
        if existing[1]:
            proj_id = existing[1]
        scon.execute(
            """UPDATE conversation_summaries
               SET title=?, preview=?, step_count=?, last_modified_time=?, status='CASCADE_RUN_STATUS_IDLE',
                   last_user_input_time=?, last_user_input_step_index=?, raw_summary=?
               WHERE conversation_id=?""",
            (title, title, final_count, mod_at, last_user_at, last_user_idx, raw_summary, cid),
        )
    else:
        scon.execute(
            """INSERT INTO conversation_summaries (
                conversation_id, title, preview, step_count, last_modified_time,
                workspace_uris, status, source, project_id, agent_name,
                parent_conversation_id, nesting_depth, battle_id, winning_conversation_id,
                not_fully_idle, killed, last_user_input_time, last_user_input_step_index,
                app_data_dir, raw_summary, group_id
            ) VALUES (?, ?, ?, ?, ?, ?, 'CASCADE_RUN_STATUS_IDLE', '', ?, '', '', 0, '', '', 0, 0, ?, ?, 'antigravity', ?, '')""",
            (cid, title, title, final_count, mod_at, ws_json, proj_id, last_user_at, last_user_idx, raw_summary),
        )
    scon.commit()

    # 4. Atomically rebuild agyhub_summaries_proto.pb (repeated field 1: {1: cid, 2: raw_summary})
    def enc_varint(v):
        out = bytearray()
        while True:
            b = v & 0x7F
            v >>= 7
            if v:
                out.append(b | 0x80)
            else:
                out.append(b)
                break
        return bytes(out)

    def enc_bytes(field, data):
        return enc_varint((field << 3) | 2) + enc_varint(len(data)) + data

    pb_out = bytearray()
    for r_cid, r_sum in scon.execute(
        "SELECT conversation_id, raw_summary FROM conversation_summaries WHERE raw_summary IS NOT NULL"
    ):
        if r_cid and r_sum:
            entry = enc_bytes(1, r_cid.encode("utf-8")) + enc_bytes(2, bytes(r_sum))
            pb_out.extend(enc_bytes(1, entry))
    tmp_pb = pb_path + ".tmp"
    with open(tmp_pb, "wb") as fh:
        fh.write(pb_out)
    os.replace(tmp_pb, pb_path)
finally:
    scon.close()
`
	cmd := exec.Command(pyBin, "-c", pySyncScript)
	cmd.Stdin = bytes.NewReader(reqBytes)
	out, err := cmd.CombinedOutput()
	if err != nil {
		return startFromIdx, fmt.Errorf("agy sqlite sync failed: %v: %s", err, strings.TrimSpace(string(out)))
	}
	return len(steps), nil
}

func deleteTrajectoryFromAntigravityDB(cid string) error {
	if isFreshHistoryEnabled() {
		return nil
	}
	root := antigravityRoot()
	if root == "" || cid == "" || strings.Contains(cid, "..") || strings.ContainsAny(cid, "/\\") {
		return nil
	}
	pyBin := findPythonForSQLite()
	if pyBin == "" {
		return nil
	}

	agySyncMu.Lock()
	defer agySyncMu.Unlock()

	const pyDelScript = `
import os, sqlite3, sys
root, cid = sys.argv[1], sys.argv[2]
sum_db = os.path.join(root, "conversation_summaries.db")
pb_path = os.path.join(root, "agyhub_summaries_proto.pb")
conv_db = os.path.join(root, "conversations", f"{cid}.db")

if os.path.isfile(sum_db):
    scon = sqlite3.connect(sum_db, timeout=5.0)
    try:
        scon.execute("PRAGMA journal_mode=WAL")
        scon.execute("PRAGMA busy_timeout=5000")
        scon.execute("DELETE FROM conversation_summaries WHERE conversation_id=?", (cid,))
        scon.commit()

        def enc_varint(v):
            out = bytearray()
            while True:
                b = v & 0x7F
                v >>= 7
                if v:
                    out.append(b | 0x80)
                else:
                    out.append(b)
                    break
            return bytes(out)

        def enc_bytes(field, data):
            return enc_varint((field << 3) | 2) + enc_varint(len(data)) + data

        pb_out = bytearray()
        for r_cid, r_sum in scon.execute(
            "SELECT conversation_id, raw_summary FROM conversation_summaries WHERE raw_summary IS NOT NULL"
        ):
            if r_cid and r_sum:
                entry = enc_bytes(1, r_cid.encode("utf-8")) + enc_bytes(2, bytes(r_sum))
                pb_out.extend(enc_bytes(1, entry))
        tmp_pb = pb_path + ".tmp"
        with open(tmp_pb, "wb") as fh:
            fh.write(pb_out)
        os.replace(tmp_pb, pb_path)
    finally:
        scon.close()

for suffix in ("", "-wal", "-shm"):
    p = conv_db + suffix
    if os.path.isfile(p):
        try:
            os.remove(p)
        except OSError:
            pass
`
	cmd := exec.Command(pyBin, "-c", pyDelScript, root, cid)
	out, err := cmd.CombinedOutput()
	if err != nil {
		return fmt.Errorf("agy sqlite delete failed: %v: %s", err, strings.TrimSpace(string(out)))
	}
	return nil
}

func loadAntigravityStepsFromDB(convID string) []stepRec {
	root := antigravityRoot()
	if root == "" || convID == "" || strings.Contains(convID, "..") || strings.ContainsAny(convID, "/\\") {
		return nil
	}
	convDB := filepath.Join(root, "conversations", convID+".db")
	if st, err := os.Stat(convDB); err != nil || st.IsDir() {
		return nil
	}
	pyBin := findPythonForSQLite()
	if pyBin == "" {
		return nil
	}
	const pyReadScript = `
import base64, json, sqlite3, sys
uri = "file:" + sys.argv[1] + "?mode=ro"
con = sqlite3.connect(uri, uri=True, timeout=2.0)
rows = con.execute(
    "SELECT idx, step_type, metadata, step_payload FROM steps WHERE step_type IN (14, 15) ORDER BY idx ASC"
).fetchall()
con.close()
out = []
for idx, st, meta, pay in rows:
    out.append({
        "idx": idx,
        "step_type": st,
        "meta_b64": base64.b64encode(meta).decode("ascii") if meta else "",
        "payload_b64": base64.b64encode(pay).decode("ascii") if pay else "",
    })
print(json.dumps(out))
`
	raw, err := exec.Command(pyBin, "-c", pyReadScript, convDB).Output()
	if err != nil || len(raw) == 0 {
		return nil
	}
	var rows []struct {
		Idx        int    `json:"idx"`
		StepType   int    `json:"step_type"`
		MetaB64    string `json:"meta_b64"`
		PayloadB64 string `json:"payload_b64"`
	}
	if json.Unmarshal(raw, &rows) != nil {
		return nil
	}
	steps := make([]stepRec, 0, len(rows))
	for _, r := range rows {
		metaB, _ := base64.StdEncoding.DecodeString(r.MetaB64)
		payB, _ := base64.StdEncoding.DecodeString(r.PayloadB64)
		if st, ok := decodeAgyStepPayload(r.StepType, metaB, payB); ok {
			st.Index = len(steps)
			steps = append(steps, st)
		}
	}
	return steps
}

package main

import (
	"archive/zip"
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"encoding/xml"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

// extractXMLText walks an XML stream and collects visible text tokens separated by spaces/newlines.
func extractXMLText(r io.Reader) (string, error) {
	dec := xml.NewDecoder(r)
	var out strings.Builder
	for {
		tok, err := dec.Token()
		if err == io.EOF {
			break
		}
		if err != nil {
			return out.String(), err
		}
		switch t := tok.(type) {
		case xml.CharData:
			s := strings.TrimSpace(string(t))
			if s != "" {
				if out.Len() > 0 {
					out.WriteByte(' ')
				}
				out.WriteString(s)
			}
		case xml.EndElement:
			switch t.Name.Local {
			case "p", "tr", "row", "br", "h":
				out.WriteByte('\n')
			}
		}
	}
	return strings.TrimSpace(out.String()), nil
}

func extractOfficeZipText(path, ext string) (string, int, error) {
	zr, err := zip.OpenReader(path)
	if err != nil {
		return "", 0, err
	}
	defer zr.Close()

	var targets []*zip.File
	for _, f := range zr.File {
		n := f.Name
		switch ext {
		case ".docx":
			if n == "word/document.xml" || strings.HasPrefix(n, "word/header") || strings.HasPrefix(n, "word/footer") {
				targets = append(targets, f)
			}
		case ".pptx":
			if strings.HasPrefix(n, "ppt/slides/slide") && strings.HasSuffix(n, ".xml") {
				targets = append(targets, f)
			}
		case ".xlsx":
			if n == "xl/sharedStrings.xml" || (strings.HasPrefix(n, "xl/worksheets/sheet") && strings.HasSuffix(n, ".xml")) {
				targets = append(targets, f)
			}
		case ".odt", ".odp", ".ods":
			if n == "content.xml" {
				targets = append(targets, f)
			}
		}
	}
	sort.Slice(targets, func(i, j int) bool { return targets[i].Name < targets[j].Name })

	var buf strings.Builder
	for _, f := range targets {
		rc, err := f.Open()
		if err != nil {
			continue
		}
		txt, _ := extractXMLText(io.LimitReader(rc, 4*1024*1024))
		_ = rc.Close()
		if txt != "" {
			if buf.Len() > 0 {
				buf.WriteString("\n\n")
			}
			buf.WriteString(txt)
		}
	}
	return buf.String(), len(targets), nil
}

func extractPDFText(ctx context.Context, path string, startPage, endPage int) (string, int, error) {
	bin, err := exec.LookPath("pdftotext")
	if err != nil {
		return "", 0, fmt.Errorf("pdftotext not installed")
	}
	args := []string{}
	if startPage > 0 {
		args = append(args, "-f", fmt.Sprintf("%d", startPage))
	}
	if endPage > 0 {
		args = append(args, "-l", fmt.Sprintf("%d", endPage))
	}
	args = append(args, "-layout", path, "-")
	cctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	out, err := exec.CommandContext(cctx, bin, args...).Output()
	if err != nil {
		return "", 0, fmt.Errorf("pdftotext failed: %w", err)
	}
	text := string(out)
	pages := strings.Count(text, "\f")
	if pages == 0 && len(strings.TrimSpace(text)) > 0 {
		pages = 1
	}
	return strings.TrimSpace(strings.ReplaceAll(text, "\f", "\n--- page ---\n")), pages, nil
}

func parseDocumentFile(ctx context.Context, workspace, rawPath string, startPage, endPage int) (map[string]any, error) {
	resolved := resolveSafePath(workspace, rawPath)
	ext := strings.ToLower(filepath.Ext(resolved))
	if _, err := os.Stat(resolved); err != nil {
		return nil, err
	}
	var text string
	var units int
	var err error
	switch ext {
	case ".pdf":
		text, units, err = extractPDFText(ctx, resolved, startPage, endPage)
	case ".docx", ".pptx", ".xlsx", ".odt", ".odp", ".ods":
		text, units, err = extractOfficeZipText(resolved, ext)
	case ".txt", ".md", ".csv", ".json", ".xml", ".html", ".log":
		b, rerr := os.ReadFile(resolved)
		if rerr != nil {
			return nil, rerr
		}
		text = string(b)
		units = 1
	default:
		return nil, fmt.Errorf("unsupported document extension: %s", ext)
	}
	if err != nil {
		return nil, err
	}
	truncated := false
	if len(text) > 128*1024 {
		text = text[:128*1024]
		truncated = true
	}
	return map[string]any{
		"ok":        true,
		"path":      resolved,
		"format":    strings.TrimPrefix(ext, "."),
		"units":     units,
		"text":      text,
		"truncated": truncated,
	}, nil
}

func imageExtFromMime(mimeType string) string {
	low := strings.ToLower(strings.TrimSpace(mimeType))
	switch {
	case strings.Contains(low, "jpeg"), strings.Contains(low, "jpg"):
		return ".jpg"
	case strings.Contains(low, "webp"):
		return ".webp"
	default:
		return ".png"
	}
}

func sanitizeImageFileName(name string) string {
	var b strings.Builder
	for _, r := range strings.TrimSpace(name) {
		if (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') || r == '_' || r == '-' {
			b.WriteRune(r)
		} else if r == ' ' {
			b.WriteByte('_')
		}
		if b.Len() >= 64 {
			break
		}
	}
	return strings.Trim(b.String(), "_-")
}

func (s *serverState) saveGeneratedImage(imgBytes []byte, mimeType, imageName string) string {
	if len(imgBytes) == 0 {
		return ""
	}
	outDir := filepath.Join(s.workspace, ".agy_generated")
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		return ""
	}
	base := sanitizeImageFileName(imageName)
	var filename string
	if base != "" {
		filename = fmt.Sprintf("%s_%d%s", base, time.Now().UnixMilli(), imageExtFromMime(mimeType))
	} else {
		filename = fmt.Sprintf("generated_%d%s", time.Now().UnixMilli(), imageExtFromMime(mimeType))
	}
	savedPath := filepath.Join(outDir, filename)
	if err := os.WriteFile(savedPath, imgBytes, 0o644); err != nil {
		return ""
	}
	return savedPath
}

func detectImageMime(path string, data []byte) string {
	ext := strings.ToLower(filepath.Ext(path))
	switch ext {
	case ".png":
		return "image/png"
	case ".jpg", ".jpeg":
		return "image/jpeg"
	case ".webp":
		return "image/webp"
	case ".gif":
		return "image/gif"
	}
	if ct := http.DetectContentType(data); strings.HasPrefix(ct, "image/") {
		return ct
	}
	return "image/png"
}

func loadImagePartsForGen(workspace string, paths []string) ([]map[string]any, []string) {
	var inlineParts []map[string]any
	var dataURIs []string
	for _, p := range paths {
		if len(inlineParts) >= 3 {
			break
		}
		p = strings.TrimSpace(p)
		if p == "" {
			continue
		}
		resolved := p
		if !filepath.IsAbs(resolved) && workspace != "" {
			resolved = filepath.Join(workspace, resolved)
		}
		data, err := os.ReadFile(resolved)
		if err != nil || len(data) == 0 || len(data) > 16*1024*1024 {
			continue
		}
		mime := detectImageMime(resolved, data)
		b64 := base64.StdEncoding.EncodeToString(data)
		inlineParts = append(inlineParts, map[string]any{
			"inlineData": map[string]any{
				"mimeType": mime,
				"data":     b64,
			},
		})
		dataURIs = append(dataURIs, fmt.Sprintf("data:%s;base64,%s", mime, b64))
	}
	return inlineParts, dataURIs
}

func extractInlineImageBytes(raw []byte) ([]byte, string, error) {
	var parsed struct {
		Candidates []struct {
			Content struct {
				Parts []struct {
					InlineData struct {
						MimeType string `json:"mimeType"`
						Data     string `json:"data"`
					} `json:"inlineData"`
				} `json:"parts"`
			} `json:"content"`
		} `json:"candidates"`
		Response struct {
			Candidates []struct {
				Content struct {
					Parts []struct {
						InlineData struct {
							MimeType string `json:"mimeType"`
							Data     string `json:"data"`
						} `json:"inlineData"`
					} `json:"parts"`
				} `json:"content"`
			} `json:"candidates"`
		} `json:"response"`
	}
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return nil, "", fmt.Errorf("invalid direct image response: %w", err)
	}
	cands := parsed.Candidates
	if len(cands) == 0 {
		cands = parsed.Response.Candidates
	}
	for _, cand := range cands {
		for _, pt := range cand.Content.Parts {
			if pt.InlineData.Data != "" {
				imgBytes, derr := base64.StdEncoding.DecodeString(pt.InlineData.Data)
				if derr == nil && len(imgBytes) > 0 {
					mime := pt.InlineData.MimeType
					if mime == "" {
						mime = "image/png"
					}
					return imgBytes, mime, nil
				}
			}
		}
	}
	return nil, "", fmt.Errorf("direct image response contained no inlineData image")
}

func toStringSlice(v any) []string {
	switch tv := v.(type) {
	case []string:
		return tv
	case []any:
		out := make([]string, 0, len(tv))
		for _, item := range tv {
			if s, ok := item.(string); ok && strings.TrimSpace(s) != "" {
				out = append(out, strings.TrimSpace(s))
			}
		}
		return out
	case string:
		if strings.TrimSpace(tv) != "" {
			return []string{strings.TrimSpace(tv)}
		}
	}
	return nil
}

func (s *serverState) generateImageDirect(ctx context.Context, prompt, model, aspectRatio string, imagePaths []string) ([]byte, string, string, error) {
	if s.proxy == nil || s.proxy.direct == nil {
		return nil, "", model, fmt.Errorf("direct image generation client unavailable")
	}
	d := s.proxy.direct
	if aspectRatio == "" {
		aspectRatio = "1:1"
	}
	parts := []map[string]any{{"text": prompt}}
	inlineParts, _ := loadImagePartsForGen(s.workspace, imagePaths)
	parts = append(parts, inlineParts...)

	cctx, cancel := context.WithTimeout(ctx, 90*time.Second)
	defer cancel()

	// Gemini AI Studio API key path (uses responseModalities: ["IMAGE", "TEXT"]).
	if apiKey := d.GeminiAPIKey(); apiKey != "" {
		inner := map[string]any{
			"contents": []map[string]any{
				{"role": "user", "parts": parts},
			},
			"generationConfig": map[string]any{
				"responseModalities": []string{"IMAGE", "TEXT"},
				"imageConfig":        map[string]any{"aspectRatio": aspectRatio},
			},
		}
		endpoint := d.geminiBaseURL() + "/v1beta/models/" + url.PathEscape(model) + ":generateContent"
		bodyBytes, err := json.Marshal(inner)
		if err != nil {
			return nil, "", model, err
		}
		req, err := http.NewRequestWithContext(cctx, http.MethodPost, endpoint, bytes.NewReader(bodyBytes))
		if err != nil {
			return nil, "", model, err
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("x-goog-api-key", apiKey)
		resp, err := (&http.Client{Timeout: 90 * time.Second}).Do(req)
		if err != nil {
			return nil, "", model, err
		}
		raw, _ := io.ReadAll(io.LimitReader(resp.Body, 24*1024*1024))
		_ = resp.Body.Close()
		if resp.StatusCode < 200 || resp.StatusCode >= 300 {
			return nil, "", model, fmt.Errorf("direct image generation HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(raw)))
		}
		imgBytes, mime, eerr := extractInlineImageBytes(raw)
		return imgBytes, mime, model, eerr
	}

	// CloudCode OAuth path — exact Antigravity Hub v2.43.0 image_gen wire format
	// with automatic fallback between gemini-nano-banana-3 and gemini-3.1-flash-image on 503/429/404.
	cred, cerr := d.getCredential(cctx)
	if cerr != nil {
		return nil, "", model, fmt.Errorf("no Gemini API key or CloudCode OAuth credentials for direct image generation: %w", cerr)
	}
	candidateModels := []string{model}
	if model == "gemini-nano-banana-3" {
		candidateModels = append(candidateModels, "gemini-3.1-flash-image")
	} else if model == "gemini-3.1-flash-image" {
		candidateModels = append(candidateModels, "gemini-nano-banana-3")
	}

	var lastErr error
	for _, candModel := range candidateModels {
		outer := map[string]any{
			"requestId": fmt.Sprintf("image_gen/%d/%s/1", time.Now().UnixMilli(), randHex(8)),
			"request": map[string]any{
				"contents": []map[string]any{
					{"role": "user", "parts": parts},
				},
				"generationConfig": map[string]any{
					"candidateCount": 1,
					"imageConfig":    map[string]any{"aspectRatio": aspectRatio},
				},
			},
			"model":       candModel,
			"userAgent":   "antigravity",
			"requestType": "image_gen",
		}
		if pid := effectiveProjectID(cred, d.ensureProjectID(cctx, cred)); pid != "" {
			outer["project"] = pid
		}
		bodyBytes, err := json.Marshal(outer)
		if err != nil {
			lastErr = err
			continue
		}
		endpoint := d.baseURL(cred) + "/v1internal:generateContent"
		req, err := http.NewRequestWithContext(cctx, http.MethodPost, endpoint, bytes.NewReader(bodyBytes))
		if err != nil {
			lastErr = err
			continue
		}
		d.setCloudCodeHeaders(req, cred)
		resp, err := (&http.Client{Timeout: 90 * time.Second}).Do(req)
		if err != nil {
			lastErr = err
			continue
		}
		raw, _ := io.ReadAll(io.LimitReader(resp.Body, 24*1024*1024))
		_ = resp.Body.Close()
		if resp.StatusCode >= 200 && resp.StatusCode < 300 {
			imgBytes, mime, eerr := extractInlineImageBytes(raw)
			if eerr == nil {
				return imgBytes, mime, candModel, nil
			}
			lastErr = eerr
			continue
		}
		lastErr = fmt.Errorf("direct image generation HTTP %d (%s): %s", resp.StatusCode, candModel, strings.TrimSpace(string(raw)))
		if resp.StatusCode != http.StatusServiceUnavailable && resp.StatusCode != http.StatusTooManyRequests && resp.StatusCode != http.StatusNotFound {
			break
		}
	}
	return nil, "", model, lastErr
}

func (s *serverState) generateImage(ctx context.Context, prompt, model, size, aspectRatio, imageName string, imagePaths []string) (map[string]any, error) {
	prompt = strings.TrimSpace(prompt)
	if prompt == "" {
		return nil, fmt.Errorf("prompt is required")
	}
	if model == "" {
		model = "gemini-nano-banana-3"
	}
	if size == "" {
		size = "1024x1024"
	}
	aspectRatio = strings.TrimSpace(aspectRatio)
	if aspectRatio == "" {
		aspectRatio = "1:1"
	}

	var lastErr error
	if strings.TrimSpace(s.proxy.BaseURL) != "" {
		_, dataURIs := loadImagePartsForGen(s.workspace, imagePaths)
		reqBody := map[string]any{
			"model":           model,
			"prompt":          prompt,
			"size":            size,
			"aspect_ratio":    aspectRatio,
			"response_format": "b64_json",
			"strict":          true,
		}
		if len(dataURIs) > 0 {
			reqBody["images"] = dataURIs
		}
		body, _ := json.Marshal(reqBody)
		cctx, cancel := context.WithTimeout(ctx, 60*time.Second)
		req, err := http.NewRequestWithContext(cctx, http.MethodPost, strings.TrimRight(s.proxy.BaseURL, "/")+"/v1/images/generations", bytes.NewReader(body))
		if err == nil {
			s.proxy.addHeaders(req)
			resp, derr := (&http.Client{Timeout: 60 * time.Second}).Do(req)
			if derr == nil {
				raw, _ := io.ReadAll(io.LimitReader(resp.Body, 24*1024*1024))
				_ = resp.Body.Close()
				cancel()
				if resp.StatusCode >= 200 && resp.StatusCode < 300 {
					var payload struct {
						Data []struct {
							B64JSON  string `json:"b64_json"`
							URL      string `json:"url"`
							MimeType string `json:"mime_type"`
							Model    string `json:"model"`
						} `json:"data"`
					}
					if jerr := json.Unmarshal(raw, &payload); jerr == nil && len(payload.Data) > 0 {
						item := payload.Data[0]
						mime := item.MimeType
						if mime == "" {
							mime = "image/png"
						}
						usedModel := item.Model
						if usedModel == "" {
							usedModel = model
						}
						savedPath := ""
						if item.B64JSON != "" {
							if imgBytes, berr := base64.StdEncoding.DecodeString(item.B64JSON); berr == nil {
								savedPath = s.saveGeneratedImage(imgBytes, mime, imageName)
							}
						}
						return map[string]any{
							"ok":          true,
							"path":        savedPath,
							"uri":         toFileURI(savedPath),
							"url":         item.URL,
							"model":       usedModel,
							"size":        size,
							"aspectRatio": aspectRatio,
							"imageName":   imageName,
							"mimeType":    mime,
						}, nil
					}
					lastErr = fmt.Errorf("invalid image generation response")
				} else {
					lastErr = fmt.Errorf("image generation HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(raw)))
				}
			} else {
				cancel()
				lastErr = derr
			}
		} else {
			cancel()
			lastErr = err
		}
	}

	// Fallback to Direct Gemini API / CloudCode OAuth when agy-proxy is absent or unreachable.
	imgBytes, mime, usedModel, derr := s.generateImageDirect(ctx, prompt, model, aspectRatio, imagePaths)
	if derr != nil {
		if lastErr != nil {
			return nil, fmt.Errorf("%v (direct fallback failed: %w)", lastErr, derr)
		}
		return nil, derr
	}
	savedPath := s.saveGeneratedImage(imgBytes, mime, imageName)
	return map[string]any{
		"ok":          true,
		"path":        savedPath,
		"uri":         toFileURI(savedPath),
		"url":         "",
		"model":       usedModel,
		"size":        size,
		"aspectRatio": aspectRatio,
		"imageName":   imageName,
		"mimeType":    mime,
		"direct":      true,
	}, nil
}

func mediaDocsToolSchemas() []map[string]any {
	return []map[string]any{
		{
			"type": "function",
			"function": map[string]any{
				"name":        "read_document",
				"description": "Extract text from PDF, DOCX, PPTX, XLSX, ODT, ODP, or ODS documents.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"path":      map[string]any{"type": "string"},
						"startPage": map[string]any{"type": "integer"},
						"endPage":   map[string]any{"type": "integer"},
					},
					"required": []string{"path"},
				},
			},
		},
		{
			"type": "function",
			"function": map[string]any{
				"name":        "generate_image",
				"description": "Generate an image, or edit existing images, from a text prompt.",
				"parameters": map[string]any{
					"type": "object",
					"properties": map[string]any{
						"Prompt":      map[string]any{"type": "string", "description": "What the image should depict, or how to edit the given images."},
						"ImageName":   map[string]any{"type": "string", "description": "Short descriptive name for the saved file."},
						"AspectRatio": map[string]any{"type": "string", "description": "Defaults to 1:1.", "enum": []string{"1:1", "2:3", "3:2", "3:4", "4:3", "9:16", "16:9"}},
						"ImagePaths":  map[string]any{"type": "array", "description": "Images to edit, combine, or use as references (max 3).", "items": map[string]any{"type": "string"}},
						"model":       map[string]any{"type": "string"},
						"size":        map[string]any{"type": "string"},
					},
					"required": []string{"Prompt"},
				},
			},
		},
	}
}

func (s *serverState) execMediaDocsTool(ctx context.Context, workspace, name, argsJSON string) (string, bool) {
	args := map[string]any{}
	_ = json.Unmarshal([]byte(argsJSON), &args)
	switch name {
	case "read_document":
		res, err := parseDocumentFile(ctx, workspace, compatFirstStr(args, "path"), toInt(args["startPage"]), toInt(args["endPage"]))
		if err != nil {
			return fmtErrJSON(err), true
		}
		b, _ := json.Marshal(res)
		return string(b), true
	case "generate_image":
		imgPaths := toStringSlice(args["ImagePaths"])
		if len(imgPaths) == 0 {
			imgPaths = toStringSlice(args["imagePaths"])
		}
		if len(imgPaths) == 0 {
			imgPaths = toStringSlice(args["image_paths"])
		}
		res, err := s.generateImage(
			ctx,
			compatFirstStr(args, "Prompt", "prompt"),
			compatFirstStr(args, "model"),
			compatFirstStr(args, "size"),
			compatFirstStr(args, "AspectRatio", "aspectRatio", "aspect_ratio"),
			compatFirstStr(args, "ImageName", "imageName", "image_name"),
			imgPaths,
		)
		if err != nil {
			return fmtErrJSON(err), true
		}
		b, _ := json.Marshal(res)
		return string(b), true
	default:
		return "", false
	}
}

func (s *serverState) handleDocsParseHTTP(w http.ResponseWriter, r *http.Request) {
	var body struct {
		Path      string `json:"path"`
		StartPage int    `json:"startPage"`
		EndPage   int    `json:"endPage"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
		return
	}
	res, err := parseDocumentFile(r.Context(), s.workspace, body.Path, body.StartPage, body.EndPage)
	if err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, res)
}

func (s *serverState) handleGenerateImageHTTP(w http.ResponseWriter, r *http.Request) {
	var body map[string]any
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
		return
	}
	imgPaths := toStringSlice(body["ImagePaths"])
	if len(imgPaths) == 0 {
		imgPaths = toStringSlice(body["imagePaths"])
	}
	if len(imgPaths) == 0 {
		imgPaths = toStringSlice(body["image_paths"])
	}
	res, err := s.generateImage(
		r.Context(),
		compatFirstStr(body, "Prompt", "prompt"),
		compatFirstStr(body, "model"),
		compatFirstStr(body, "size"),
		compatFirstStr(body, "AspectRatio", "aspectRatio", "aspect_ratio"),
		compatFirstStr(body, "ImageName", "imageName", "image_name"),
		imgPaths,
	)
	if err != nil {
		writeJSON(w, http.StatusBadGateway, map[string]any{"ok": false, "error": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, res)
}

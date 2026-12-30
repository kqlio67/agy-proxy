package main

import (
	"archive/zip"
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"
)

const (
	maxEmbeddedMainJSSize = 128 << 20
	hubReleasesAPIURL     = "https://antigravity-hub-auto-updater-974169037036.us-central1.run.app/releases"
	hubPublicBaseURL      = "https://storage.googleapis.com/antigravity-public/antigravity-hub"
)

var (
	minWebUISliceBytes int64 = 4_000_000
	maxWebUISliceBytes int64 = 64_000_000
	relaChunkBytes     int64 = 2 * 1024 * 1024
)

type remoteWebUIResult struct {
	URL             string `json:"url"`
	Tag             string `json:"tag"`
	OutDir          string `json:"uiDir"`
	Files           int    `json:"files"`
	ZipBytes        int64  `json:"zipBytes"`
	DownloadedBytes int64  `json:"downloadedBytes"`
	Requests        int    `json:"requests"`
}

// findEmbeddedWebUI locates an embedded web UI ZIP archive (containing exactly one
// index.html and one main.js) inside a binary by scanning for PK\x05\x06 EOCD records.
func findEmbeddedWebUI(f *os.File) (*zip.Reader, error) {
	buf := make([]byte, 1<<20)
	endMarker := []byte("PK\x05\x06")
	for offset := int64(0); ; {
		n, err := f.ReadAt(buf, offset)
		if err != nil && err != io.EOF {
			return nil, err
		}
		for start := 0; start < n; {
			pos := bytes.Index(buf[start:n], endMarker)
			if pos < 0 {
				break
			}
			end := offset + int64(start+pos)
			start += pos + len(endMarker)
			if z := embeddedWebUIAt(f, end); z != nil {
				return z, nil
			}
		}
		if err == io.EOF {
			break
		}
		if n < len(endMarker) {
			break
		}
		offset += int64(n - len(endMarker) + 1)
	}
	return nil, fmt.Errorf("embedded web UI archive (index.html + main.js) not found in %s", f.Name())
}

func embeddedWebUIAt(f *os.File, end int64) *zip.Reader {
	var record [22]byte
	if _, err := f.ReadAt(record[:], end); err != nil {
		return nil
	}
	directorySize := int64(binary.LittleEndian.Uint32(record[12:16]))
	directoryOffset := int64(binary.LittleEndian.Uint32(record[16:20]))
	commentSize := int64(binary.LittleEndian.Uint16(record[20:22]))
	begin := end - directorySize - directoryOffset
	if begin < 0 {
		return nil
	}
	var sig [4]byte
	if _, err := f.ReadAt(sig[:], begin); err != nil || string(sig[:]) != "PK\x03\x04" {
		return nil
	}
	size := end - begin + 22 + commentSize
	z, err := zip.NewReader(io.NewSectionReader(f, begin, size), size)
	if err != nil {
		return nil
	}
	if !zipHasWebUI(z) {
		return nil
	}
	return z
}

func zipHasWebUI(z *zip.Reader) bool {
	var indexCount, mainCount int
	for _, entry := range z.File {
		switch entry.Name {
		case "index.html":
			indexCount++
		case "main.js":
			mainCount++
		}
	}
	return indexCount == 1 && mainCount == 1
}

// openEmbeddedWebUI opens an embedded web UI ZIP directly from a language_server binary
// without extracting it to disk. The caller must close the returned *os.File when done.
func openEmbeddedWebUI(binPath string) (*zip.Reader, *os.File, error) {
	f, err := os.Open(binPath)
	if err != nil {
		return nil, nil, err
	}
	z, err := findEmbeddedWebUI(f)
	if err != nil {
		_ = f.Close()
		return nil, nil, err
	}
	return z, f, nil
}

// extractWebUIZipReader extracts a validated web UI zip.Reader into outDir with strict
// path traversal, symlink, and main.js size checks.
func extractWebUIZipReader(z *zip.Reader, outDir string) (int, error) {
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		return 0, err
	}
	count := 0
	for _, entry := range z.File {
		rel := filepath.FromSlash(entry.Name)
		if !filepath.IsLocal(rel) || strings.Contains(entry.Name, "\\") || entry.Mode()&os.ModeSymlink != 0 {
			return count, fmt.Errorf("invalid archive path %q", entry.Name)
		}
		target := filepath.Join(outDir, rel)
		if entry.FileInfo().IsDir() {
			if err := os.MkdirAll(target, 0o755); err != nil {
				return count, err
			}
			continue
		}
		if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
			return count, err
		}
		r, err := entry.Open()
		if err != nil {
			return count, err
		}
		var reader io.Reader = r
		if entry.Name == "main.js" {
			reader = io.LimitReader(r, maxEmbeddedMainJSSize+1)
		}
		w, err := os.OpenFile(target, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o644)
		if err != nil {
			r.Close()
			return count, err
		}
		written, copyErr := io.Copy(w, reader)
		closeErr := w.Close()
		r.Close()
		if copyErr != nil {
			return count, copyErr
		}
		if closeErr != nil {
			return count, closeErr
		}
		if entry.Name == "main.js" && written > maxEmbeddedMainJSSize {
			return count, fmt.Errorf("main.js exceeds %d bytes", maxEmbeddedMainJSSize)
		}
		count++
	}
	return count, nil
}

// extractEmbeddedWebUI extracts the embedded web UI ZIP from binPath into outDir
// with strict path traversal and symlink checks.
func extractEmbeddedWebUI(binPath, outDir string) error {
	f, err := os.Open(binPath)
	if err != nil {
		return err
	}
	defer f.Close()
	z, err := findEmbeddedWebUI(f)
	if err != nil {
		return err
	}
	_, err = extractWebUIZipReader(z, outDir)
	return err
}

func fetchLatestHubBuildTag(ctx context.Context, client *http.Client) string {
	rctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(rctx, http.MethodGet, hubReleasesAPIURL, nil)
	if err != nil {
		return testedAntigravityVersion
	}
	req.Header.Set("User-Agent", "Antigravity-AutoUpdater/2.0")
	resp, err := client.Do(req)
	if err != nil {
		return testedAntigravityVersion
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return testedAntigravityVersion
	}
	var releases []struct {
		Version     string `json:"version"`
		ExecutionID string `json:"execution_id"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 256*1024)).Decode(&releases); err != nil || len(releases) == 0 {
		return testedAntigravityVersion
	}
	v := strings.TrimSpace(releases[0].Version)
	eid := strings.TrimSpace(releases[0].ExecutionID)
	if v == "" || eid == "" {
		return testedAntigravityVersion
	}
	return v + "-" + eid
}

type elfSectionInfo struct {
	addr   uint64
	offset uint64
	size   uint64
}

// fetchRemoteWebUI downloads ONLY the embedded web_ui ZIP (~16 MB total instead of ~285 MB)
// from an unsigned Linux ELF64 language_server binary using HTTP Range requests.
func fetchRemoteWebUI(ctx context.Context, binaryURL, outDir string) (*remoteWebUIResult, error) {
	client := &http.Client{Timeout: 90 * time.Second}
	tag := testedAntigravityVersion
	targetURL := strings.TrimSpace(binaryURL)
	if targetURL == "" {
		tag = fetchLatestHubBuildTag(ctx, client)
		targetURL = fmt.Sprintf("%s/%s/unsigned/language_server-linux-x64", hubPublicBaseURL, tag)
	}

	var totalDownloaded int64
	var reqCount int
	fetchRange := func(start, length int64) ([]byte, error) {
		if start < 0 || length <= 0 {
			return nil, fmt.Errorf("invalid range %d+%d", start, length)
		}
		end := start + length - 1
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, targetURL, nil)
		if err != nil {
			return nil, err
		}
		req.Header.Set("Range", fmt.Sprintf("bytes=%d-%d", start, end))
		resp, err := client.Do(req)
		if err != nil {
			return nil, err
		}
		defer resp.Body.Close()
		reqCount++
		if resp.StatusCode == http.StatusPartialContent {
			data, rerr := io.ReadAll(io.LimitReader(resp.Body, length+1))
			if rerr != nil {
				return nil, rerr
			}
			totalDownloaded += int64(len(data))
			if int64(len(data)) > length {
				data = data[:length]
			}
			return data, nil
		}
		if resp.StatusCode == http.StatusOK {
			// Server ignored Range header; read only up to end+1 if small.
			if end+1 > 128<<20 {
				return nil, fmt.Errorf("server returned HTTP 200 instead of 206 Partial Content")
			}
			all, rerr := io.ReadAll(io.LimitReader(resp.Body, end+2))
			if rerr != nil {
				return nil, rerr
			}
			totalDownloaded += int64(len(all))
			if int64(len(all)) <= start {
				return nil, fmt.Errorf("range start %d beyond response length %d", start, len(all))
			}
			stop := end + 1
			if stop > int64(len(all)) {
				stop = int64(len(all))
			}
			return all[start:stop], nil
		}
		return nil, fmt.Errorf("HTTP %d fetching range %d-%d from %s", resp.StatusCode, start, end, targetURL)
	}

	// 1. Read ELF64 header (64 bytes).
	ehdr, err := fetchRange(0, 64)
	if err != nil {
		return nil, err
	}
	if len(ehdr) < 64 || string(ehdr[:4]) != "\x7fELF" || ehdr[4] != 2 {
		return nil, fmt.Errorf("remote binary is not a valid ELF64 file")
	}
	shOff := int64(binary.LittleEndian.Uint64(ehdr[40:48]))
	shEntSize := int64(binary.LittleEndian.Uint16(ehdr[58:60]))
	shNum := int64(binary.LittleEndian.Uint16(ehdr[60:62]))
	shStrIdx := int64(binary.LittleEndian.Uint16(ehdr[62:64]))
	if shOff <= 0 || shEntSize < 40 || shNum <= 0 || shStrIdx >= shNum {
		return nil, fmt.Errorf("invalid ELF64 section header table metadata")
	}

	// 2. Read section headers and .shstrtab.
	shData, err := fetchRange(shOff, shEntSize*shNum)
	if err != nil {
		return nil, err
	}
	strEnt := shData[shStrIdx*shEntSize : (shStrIdx+1)*shEntSize]
	strOff := int64(binary.LittleEndian.Uint64(strEnt[24:32]))
	strSz := int64(binary.LittleEndian.Uint64(strEnt[32:40]))
	strTab, err := fetchRange(strOff, strSz)
	if err != nil {
		return nil, err
	}

	secs := make(map[string]elfSectionInfo, shNum)
	for i := int64(0); i < shNum; i++ {
		ent := shData[i*shEntSize : (i+1)*shEntSize]
		nameIdx := int(binary.LittleEndian.Uint32(ent[0:4]))
		if nameIdx < 0 || nameIdx >= len(strTab) {
			continue
		}
		nul := bytes.IndexByte(strTab[nameIdx:], 0)
		var name string
		if nul >= 0 {
			name = string(strTab[nameIdx : nameIdx+nul])
		} else {
			name = string(strTab[nameIdx:])
		}
		secs[name] = elfSectionInfo{
			addr:   binary.LittleEndian.Uint64(ent[16:24]),
			offset: binary.LittleEndian.Uint64(ent[24:32]),
			size:   binary.LittleEndian.Uint64(ent[32:40]),
		}
	}

	dataSec, ok := secs[".data"]
	if !ok || dataSec.size < 24 {
		return nil, fmt.Errorf("ELF .data section not found")
	}
	// Data sections hosting embedded byte slices.
	var blobSecs []elfSectionInfo
	if s, ok := secs[".noptrdata"]; ok && s.size > 0 {
		blobSecs = append(blobSecs, s)
	}
	if s, ok := secs[".rodata"]; ok && s.size > 0 {
		blobSecs = append(blobSecs, s)
	}
	if len(blobSecs) == 0 {
		return nil, fmt.Errorf("ELF .noptrdata/.rodata section not found")
	}

	// 3. Scan .data for Go slice headers pointing to large embedded blobs.
	dBuf, err := fetchRange(int64(dataSec.offset), int64(dataSec.size))
	if err != nil {
		return nil, err
	}
	type sliceCand struct {
		fileOff int64
		length  int64
	}
	pieTargets := map[uint64]int64{}
	var resolved []sliceCand
	for o := 0; o+24 <= len(dBuf); o += 8 {
		ptr := binary.LittleEndian.Uint64(dBuf[o : o+8])
		slen := int64(binary.LittleEndian.Uint64(dBuf[o+8 : o+16]))
		scap := int64(binary.LittleEndian.Uint64(dBuf[o+16 : o+24]))
		if slen != scap || slen < minWebUISliceBytes || slen > maxWebUISliceBytes {
			continue
		}
		if ptr == 0 {
			pieTargets[dataSec.addr+uint64(o)] = slen
		} else {
			for _, bs := range blobSecs {
				if ptr >= bs.addr && ptr+uint64(slen) <= bs.addr+bs.size {
					resolved = append(resolved, sliceCand{
						fileOff: int64(bs.offset + (ptr - bs.addr)),
						length:  slen,
					})
					break
				}
			}
		}
	}

	// 4. Resolve PIE relocations by scanning .rela.dyn backwards in chunks.
	if len(pieTargets) > 0 {
		if relaSec, ok := secs[".rela.dyn"]; ok && relaSec.size >= 24 {
			cursor := int64(relaSec.size)
			seenRela := map[uint64]bool{}
			for cursor > 0 && len(seenRela) < len(pieTargets) {
				startRel := cursor - relaChunkBytes
				if startRel < 0 {
					startRel = 0
				}
				startRel -= startRel % 24
				rBuf, rerr := fetchRange(int64(relaSec.offset)+startRel, cursor-startRel)
				if rerr != nil {
					return nil, rerr
				}
				for o := 0; o+24 <= len(rBuf); o += 24 {
					rOff := binary.LittleEndian.Uint64(rBuf[o : o+8])
					slen, wanted := pieTargets[rOff]
					if !wanted || seenRela[rOff] {
						continue
					}
					addend := binary.LittleEndian.Uint64(rBuf[o+16 : o+24])
					for _, bs := range blobSecs {
						if addend >= bs.addr && addend+uint64(slen) <= bs.addr+bs.size {
							seenRela[rOff] = true
							resolved = append(resolved, sliceCand{
								fileOff: int64(bs.offset + (addend - bs.addr)),
								length:  slen,
							})
							break
						}
					}
				}
				cursor = startRel
			}
		}
	}

	if len(resolved) == 0 {
		return nil, fmt.Errorf("no embedded web UI slice candidates found in %s", targetURL)
	}

	// 5. Probe 4-byte magic of each candidate, download & extract the matching web_ui ZIP.
	for _, cand := range resolved {
		magic, merr := fetchRange(cand.fileOff, 4)
		if merr != nil || string(magic) != "PK\x03\x04" {
			continue
		}
		zipBytes, zerr := fetchRange(cand.fileOff, cand.length)
		if zerr != nil {
			return nil, zerr
		}
		zr, oerr := zip.NewReader(bytes.NewReader(zipBytes), int64(len(zipBytes)))
		if oerr != nil || !zipHasWebUI(zr) {
			continue
		}
		filesCount, eerr := extractWebUIZipReader(zr, outDir)
		if eerr != nil {
			return nil, eerr
		}
		absOut, _ := filepath.Abs(outDir)
		return &remoteWebUIResult{
			URL:             targetURL,
			Tag:             tag,
			OutDir:          absOut,
			Files:           filesCount,
			ZipBytes:        int64(len(zipBytes)),
			DownloadedBytes: totalDownloaded,
			Requests:        reqCount,
		}, nil
	}
	return nil, fmt.Errorf("no candidate slice contained a valid web UI ZIP (index.html + main.js)")
}

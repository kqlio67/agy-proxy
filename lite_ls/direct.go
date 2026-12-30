package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	oauthTokenURL            = "https://oauth2.googleapis.com/token"
	cloudCodeConsumerBaseURL = "https://daily-cloudcode-pa.googleapis.com"
	cloudCodeGCPBaseURL      = "https://cloudcode-pa.googleapis.com"
	defaultOAuthClientID     = "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com"
	defaultOAuthClientSecret = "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"
	gcpToSOAuthClientID      = "884354919052-36trc1jjb3tguiac32ov6cod268c5blh.apps.googleusercontent.com"
	gcpToSOAuthClientSecret  = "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"
)

type oauthCred struct {
	AccessToken  string
	RefreshToken string
	ClientID     string
	ClientSecret string
	Expiry       time.Time
	ProjectID    string
	Email        string
	Name         string
	IsGCPToS     bool
	Source       string
}

// DirectClient talks directly to Google Cloud Code API using local OAuth credentials
// when agy-proxy is offline or unavailable. All token refreshes stay in memory (read-only).
type DirectClient struct {
	http         *http.Client
	streamHTTP   *http.Client
	mu           sync.Mutex
	cred         *oauthCred
	credAt       time.Time
	projectID    string
	tierID       string
	tierName     string
	tierFetched  bool
	quotaCache       map[string]any
	quotaCacheAt     time.Time
	userAgent        string
	endpointOverride atomic.Value // string
	geminiAPIKey     atomic.Value // string
	geminiAPIBase    atomic.Value // string (optional override for tests)
}

func newDirectClient() *DirectClient {
	ua := strings.TrimSpace(os.Getenv("AGY_USER_AGENT"))
	if ua == "" {
		ua = "antigravity/hub/2.43.1 (aidev_client; os_type=linux; arch=amd64; cl=1051944599)"
	}
	dc := &DirectClient{
		http:       &http.Client{Timeout: 120 * time.Second},
		streamHTTP: newStreamingHTTPClient(),
		userAgent:  ua,
	}
	if k := strings.TrimSpace(os.Getenv("GEMINI_API_KEY")); k != "" {
		dc.geminiAPIKey.Store(k)
	}
	return dc
}

func (d *DirectClient) SetGeminiAPIKey(key string) {
	d.geminiAPIKey.Store(strings.TrimSpace(key))
}

func (d *DirectClient) GeminiAPIKey() string {
	if v, ok := d.geminiAPIKey.Load().(string); ok {
		return v
	}
	return ""
}

func (d *DirectClient) SetGeminiAPIBase(u string) {
	d.geminiAPIBase.Store(strings.TrimRight(strings.TrimSpace(u), "/"))
}

func (d *DirectClient) geminiBaseURL() string {
	if v, ok := d.geminiAPIBase.Load().(string); ok && v != "" {
		return v
	}
	return "https://generativelanguage.googleapis.com"
}

func effectiveProjectID(c *oauthCred, projectID string) string {
	if p := strings.TrimSpace(projectID); p != "" {
		return p
	}
	if c == nil || !c.IsGCPToS {
		return "aicode-consumers"
	}
	return ""
}

func splitModelThinkingSuffix(model string) (string, string) {
	m := strings.TrimSpace(model)
	for _, s := range []struct {
		suffix string
		level  string
	}{
		{"-xhigh", "HIGH"},
		{"-high", "HIGH"},
		{"-medium", "MEDIUM"},
		{"-low", "LOW"},
		{"-minimal", "MINIMAL"},
		{"-off", "OFF"},
	} {
		if strings.HasSuffix(strings.ToLower(m), s.suffix) {
			return m[:len(m)-len(s.suffix)], s.level
		}
	}
	return m, ""
}

func (d *DirectClient) SetEndpointOverride(u string) {
	d.endpointOverride.Store(strings.TrimRight(strings.TrimSpace(u), "/"))
}

func (d *DirectClient) baseURL(c *oauthCred) string {
	if override := strings.TrimSpace(os.Getenv("CLOUDFLARE_UPSTREAM_URL")); override != "" {
		return strings.TrimRight(override, "/")
	}
	if v, ok := d.endpointOverride.Load().(string); ok && v != "" {
		return v
	}
	if c != nil && c.IsGCPToS {
		proj := strings.TrimSpace(c.ProjectID)
		if proj != "" && proj != "aicode-consumers" {
			return cloudCodeGCPBaseURL
		}
	}
	return cloudCodeConsumerBaseURL
}

func (d *DirectClient) setCloudCodeHeaders(req *http.Request, c *oauthCred) {
	req.Header.Set("Authorization", "Bearer "+c.AccessToken)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("User-Agent", d.userAgent)
	proj := strings.TrimSpace(c.ProjectID)
	if !c.IsGCPToS || proj == "" || proj == "aicode-consumers" {
		req.Header.Set("X-Aicode-Account-Track", "consumer")
	}
}

func (d *DirectClient) loadCredentialsLocked() []*oauthCred {
	var creds []*oauthCred
	// 1. Explicit env bearer token (highest priority).
	if tok := strings.TrimSpace(os.Getenv("LITE_LS_ACCESS_TOKEN")); tok != "" {
		creds = append(creds, &oauthCred{
			AccessToken: tok,
			Expiry:      time.Now().Add(30 * time.Minute),
			Source:      "env",
		})
	}

	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		home = os.Getenv("HOME")
	}
	if home == "" {
		return creds
	}

	clientID := strings.TrimSpace(os.Getenv("AGY_OAUTH_CLIENT_ID"))
	if clientID == "" {
		clientID = defaultOAuthClientID
	}
	clientSecret := strings.TrimSpace(os.Getenv("AGY_OAUTH_CLIENT_SECRET"))
	if clientSecret == "" {
		clientSecret = defaultOAuthClientSecret
	}

	// 2. Parse agy-proxy accounts.json (if present) so we can match the Hub Active account's
	// freshest refreshed token/name/projectId AND use it as fallback.
	accPath := filepath.Join(home, ".config", "agy-proxy", "accounts.json")
	accCreds := parseAllAccountsJSONTokens(accPath, clientID, clientSecret)

	// 3. lite_ls own persisted OAuth token (highest priority after explicit env token),
	// followed by Antigravity Hub / CLI standalone token files.
	standaloneFiles := []string{
		filepath.Join(home, ".config", "agy-proxy", "lite_ls_oauth_token.json"),
		filepath.Join(home, ".gemini", "jetski-standalone-oauth-token-unified"),
		filepath.Join(home, ".gemini", "antigravity-cli", "antigravity-oauth-token"),
	}
	for _, path := range standaloneFiles {
		if c := parseStandaloneTokenFile(path, clientID, clientSecret); c != nil {
			if c.Email != "" {
				for _, ac := range accCreds {
					if strings.EqualFold(ac.Email, c.Email) {
						if c.Name == "" {
							c.Name = ac.Name
						}
						if c.ProjectID == "" {
							c.ProjectID = ac.ProjectID
						}
						// Prefer fresher access_token from accounts.json if standalone is older/expired.
						acFresh := ac.AccessToken != "" && (ac.Expiry.IsZero() || time.Until(ac.Expiry) > 2*time.Minute)
						cExpired := c.AccessToken == "" || (!c.Expiry.IsZero() && time.Until(c.Expiry) < 2*time.Minute)
						if acFresh && (cExpired || ac.Expiry.After(c.Expiry)) {
							c.AccessToken = ac.AccessToken
							c.Expiry = ac.Expiry
						}
						if c.RefreshToken == "" {
							c.RefreshToken = ac.RefreshToken
						}
						c.IsGCPToS = ac.IsGCPToS
						if ac.ClientID != "" {
							c.ClientID = ac.ClientID
							if ac.ClientID == gcpToSOAuthClientID {
								c.ClientSecret = gcpToSOAuthClientSecret
							}
						} else if ac.IsGCPToS {
							c.ClientID = gcpToSOAuthClientID
							c.ClientSecret = gcpToSOAuthClientSecret
						}
						break
					}
				}
			}
			creds = append(creds, c)
		}
	}

	// 4. Remaining accounts.json entries (primary first, then enabled).
	creds = append(creds, accCreds...)
	return creds
}

func parseStandaloneTokenFile(path, clientID, clientSecret string) *oauthCred {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var doc struct {
		AccessToken  string `json:"access_token"`
		RefreshToken string `json:"refresh_token"`
		Expiry       string `json:"expiry"`
		Email        string `json:"id_token_email"`
		Token        struct {
			AccessToken  string `json:"access_token"`
			RefreshToken string `json:"refresh_token"`
			Expiry       string `json:"expiry"`
		} `json:"token"`
	}
	if json.Unmarshal(raw, &doc) != nil {
		return nil
	}
	at := strings.TrimSpace(doc.Token.AccessToken)
	if at == "" {
		at = strings.TrimSpace(doc.AccessToken)
	}
	rt := strings.TrimSpace(doc.Token.RefreshToken)
	if rt == "" {
		rt = strings.TrimSpace(doc.RefreshToken)
	}
	if at == "" && rt == "" {
		return nil
	}
	expStr := strings.TrimSpace(doc.Token.Expiry)
	if expStr == "" {
		expStr = strings.TrimSpace(doc.Expiry)
	}
	var exp time.Time
	if expStr != "" {
		if t, err := time.Parse(time.RFC3339Nano, expStr); err == nil {
			exp = t
		} else if t, err := time.Parse(time.RFC3339, expStr); err == nil {
			exp = t
		}
	}
	return &oauthCred{
		AccessToken:  at,
		RefreshToken: rt,
		ClientID:     clientID,
		ClientSecret: clientSecret,
		Expiry:       exp,
		Email:        strings.TrimSpace(doc.Email),
		Source:       filepath.Base(path),
	}
}

func parseAllAccountsJSONTokens(path, defaultCID, defaultCS string) []*oauthCred {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var doc struct {
		Accounts []struct {
			Email        string  `json:"email"`
			Name         string  `json:"name"`
			AccessToken  string  `json:"access_token"`
			RefreshToken string  `json:"refresh_token"`
			ExpiryTS     float64 `json:"expiry_timestamp"`
			ProjectID    string  `json:"project_id"`
			Enabled      *bool   `json:"enabled"`
			IsPrimary    bool    `json:"is_primary"`
			IsGCPToS     bool    `json:"is_gcp_tos"`
			ClientID     string  `json:"client_id"`
		} `json:"accounts"`
	}
	if json.Unmarshal(raw, &doc) != nil {
		return nil
	}
	var primary, rest []*oauthCred
	for _, a := range doc.Accounts {
		if a.Enabled != nil && !*a.Enabled {
			continue
		}
		if strings.TrimSpace(a.AccessToken) == "" && strings.TrimSpace(a.RefreshToken) == "" {
			continue
		}
		cid := strings.TrimSpace(a.ClientID)
		cs := defaultCS
		if cid == gcpToSOAuthClientID || (cid == "" && a.IsGCPToS) {
			cid = gcpToSOAuthClientID
			cs = gcpToSOAuthClientSecret
		} else if cid == "" {
			cid = defaultCID
		}
		var exp time.Time
		if a.ExpiryTS > 0 {
			exp = time.Unix(int64(a.ExpiryTS), 0)
		}
		c := &oauthCred{
			AccessToken:  strings.TrimSpace(a.AccessToken),
			RefreshToken: strings.TrimSpace(a.RefreshToken),
			ClientID:     cid,
			ClientSecret: cs,
			Expiry:       exp,
			ProjectID:    strings.TrimSpace(a.ProjectID),
			Email:        strings.TrimSpace(a.Email),
			Name:         strings.TrimSpace(a.Name),
			IsGCPToS:     a.IsGCPToS,
			Source:       "accounts.json",
		}
		if a.IsPrimary {
			primary = append(primary, c)
		} else {
			rest = append(rest, c)
		}
	}
	return append(primary, rest...)
}

func parseAccountsJSONToken(path, defaultCID, defaultCS string) *oauthCred {
	all := parseAllAccountsJSONTokens(path, defaultCID, defaultCS)
	if len(all) == 0 {
		return nil
	}
	return all[0]
}

func (d *DirectClient) getCredential(ctx context.Context) (*oauthCred, error) {
	d.mu.Lock()
	if d.cred != nil && time.Since(d.credAt) <= 2*time.Minute {
		c := d.cred
		fresh := c.AccessToken != "" && (c.Expiry.IsZero() || time.Until(c.Expiry) >= 2*time.Minute)
		d.mu.Unlock()
		if fresh {
			return c, nil
		}
	} else {
		d.mu.Unlock()
	}

	d.mu.Lock()
	cands := d.loadCredentialsLocked()
	d.mu.Unlock()
	if len(cands) == 0 {
		return nil, errors.New("no local OAuth credentials found for direct mode")
	}

	var lastErr error
	for _, c := range cands {
		isExpired := c.AccessToken == "" || (!c.Expiry.IsZero() && time.Until(c.Expiry) < 2*time.Minute)
		if !isExpired {
			d.mu.Lock()
			d.cred = c
			d.credAt = time.Now()
			d.mu.Unlock()
			return c, nil
		}
		if c.RefreshToken != "" {
			if err := d.refreshToken(ctx, c); err == nil && c.AccessToken != "" {
				d.mu.Lock()
				d.cred = c
				d.credAt = time.Now()
				d.mu.Unlock()
				return c, nil
			} else if err != nil {
				lastErr = err
			}
		}
	}

	// Fallback: return first candidate with an access token (or report refresh error).
	for _, c := range cands {
		if c.AccessToken != "" {
			d.mu.Lock()
			d.cred = c
			d.credAt = time.Now()
			d.mu.Unlock()
			return c, nil
		}
	}
	if lastErr != nil {
		return nil, fmt.Errorf("direct OAuth refresh failed: %w", lastErr)
	}
	return nil, errors.New("empty access token for direct mode")
}

func (d *DirectClient) refreshToken(ctx context.Context, c *oauthCred) error {
	type pair struct{ cid, cs string }
	pairs := []pair{{cid: c.ClientID, cs: c.ClientSecret}}
	if c.ClientID != gcpToSOAuthClientID {
		pairs = append(pairs, pair{cid: gcpToSOAuthClientID, cs: gcpToSOAuthClientSecret})
	}
	if c.ClientID != defaultOAuthClientID {
		pairs = append(pairs, pair{cid: defaultOAuthClientID, cs: defaultOAuthClientSecret})
	}

	var lastErr error
	for _, p := range pairs {
		form := url.Values{
			"client_id":     {p.cid},
			"client_secret": {p.cs},
			"refresh_token": {c.RefreshToken},
			"grant_type":    {"refresh_token"},
		}
		rctx, cancel := context.WithTimeout(ctx, 10*time.Second)
		req, err := http.NewRequestWithContext(rctx, http.MethodPost, oauthTokenURL, strings.NewReader(form.Encode()))
		if err != nil {
			cancel()
			lastErr = err
			continue
		}
		req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		resp, err := d.http.Do(req)
		if err != nil {
			cancel()
			lastErr = err
			continue
		}
		if resp.StatusCode != http.StatusOK {
			b, _ := io.ReadAll(io.LimitReader(resp.Body, 256))
			resp.Body.Close()
			cancel()
			lastErr = fmt.Errorf("HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(b)))
			continue
		}
		var tr struct {
			AccessToken string `json:"access_token"`
			ExpiresIn   int    `json:"expires_in"`
		}
		err = json.NewDecoder(resp.Body).Decode(&tr)
		resp.Body.Close()
		cancel()
		if err != nil {
			lastErr = err
			continue
		}
		if strings.TrimSpace(tr.AccessToken) == "" {
			lastErr = errors.New("oauth response missing access_token")
			continue
		}
		d.mu.Lock()
		c.AccessToken = strings.TrimSpace(tr.AccessToken)
		c.ClientID = p.cid
		c.ClientSecret = p.cs
		if p.cid == gcpToSOAuthClientID {
			c.IsGCPToS = true
		}
		if tr.ExpiresIn > 0 {
			c.Expiry = time.Now().Add(time.Duration(tr.ExpiresIn) * time.Second)
		} else {
			c.Expiry = time.Now().Add(50 * time.Minute)
		}
		d.mu.Unlock()
		return nil
	}
	return lastErr
}

func (d *DirectClient) ensureProjectID(ctx context.Context, c *oauthCred) string {
	d.mu.Lock()
	if d.tierFetched {
		pid := d.projectID
		d.mu.Unlock()
		return pid
	}
	d.mu.Unlock()

	rctx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	body, _ := json.Marshal(map[string]any{
		"metadata": map[string]any{
			"ideType": "ANTIGRAVITY",
		},
	})
	req, err := http.NewRequestWithContext(rctx, http.MethodPost, d.baseURL(c)+"/v1internal:loadCodeAssist", bytes.NewReader(body))
	if err != nil {
		return c.ProjectID
	}
	d.setCloudCodeHeaders(req, c)
	resp, err := d.http.Do(req)
	if err != nil {
		return c.ProjectID
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return c.ProjectID
	}
	var out struct {
		CloudAICompanionProject string `json:"cloudaicompanionProject"`
		CurrentTier             *struct {
			ID   string `json:"id"`
			Name string `json:"name"`
		} `json:"currentTier"`
		PaidTier *struct {
			ID   string `json:"id"`
			Name string `json:"name"`
		} `json:"paidTier"`
	}
	if json.NewDecoder(resp.Body).Decode(&out) == nil {
		d.mu.Lock()
		d.tierFetched = true
		if pid := strings.TrimSpace(out.CloudAICompanionProject); pid != "" {
			d.projectID = pid
		} else if c.ProjectID != "" {
			d.projectID = c.ProjectID
		}
		if out.PaidTier != nil && strings.TrimSpace(out.PaidTier.Name) != "" {
			d.tierID = strings.TrimSpace(out.PaidTier.ID)
			d.tierName = strings.TrimSpace(out.PaidTier.Name)
		} else if out.CurrentTier != nil && strings.TrimSpace(out.CurrentTier.Name) != "" {
			d.tierID = strings.TrimSpace(out.CurrentTier.ID)
			d.tierName = strings.TrimSpace(out.CurrentTier.Name)
		}
		pid := d.projectID
		d.mu.Unlock()
		return pid
	}
	return c.ProjectID
}

// TierInfo returns the real Google plan tier (id, name) from loadCodeAssist if available.
func (d *DirectClient) TierInfo(ctx context.Context) (tierID, tierName string) {
	c, err := d.getCredential(ctx)
	if err != nil {
		return "", ""
	}
	d.ensureProjectID(ctx, c)
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.tierID, d.tierName
}

func (d *DirectClient) AccountInfo(ctx context.Context) (name, email string) {
	c, err := d.getCredential(ctx)
	if err != nil {
		return "", ""
	}
	d.mu.Lock()
	name = strings.TrimSpace(c.Name)
	email = strings.TrimSpace(c.Email)
	d.mu.Unlock()

	if email == "" || name == "" {
		rctx, cancel := context.WithTimeout(ctx, 5*time.Second)
		defer cancel()
		if req, err := http.NewRequestWithContext(rctx, http.MethodGet, "https://www.googleapis.com/oauth2/v2/userinfo", nil); err == nil {
			req.Header.Set("Authorization", "Bearer "+c.AccessToken)
			if resp, err := d.http.Do(req); err == nil {
				defer resp.Body.Close()
				if resp.StatusCode == http.StatusOK {
					var ui struct {
						Email string `json:"email"`
						Name  string `json:"name"`
					}
					if json.NewDecoder(resp.Body).Decode(&ui) == nil {
						d.mu.Lock()
						if strings.TrimSpace(ui.Email) != "" {
							c.Email = strings.TrimSpace(ui.Email)
							email = c.Email
						}
						if strings.TrimSpace(ui.Name) != "" {
							c.Name = strings.TrimSpace(ui.Name)
							name = c.Name
						}
						d.mu.Unlock()
					}
				}
			}
		}
	}
	if name == "" && email != "" {
		if local, _, ok := strings.Cut(email, "@"); ok {
			name = local
		} else {
			name = email
		}
	}
	return name, email
}

func (d *DirectClient) SetCredential(c *oauthCred) {
	d.mu.Lock()
	d.cred = c
	d.credAt = time.Now()
	d.projectID = ""
	d.tierID = ""
	d.tierName = ""
	d.tierFetched = false
	d.quotaCache = nil
	d.quotaCacheAt = time.Time{}
	d.mu.Unlock()
}

func (d *DirectClient) ClearCredential() {
	d.mu.Lock()
	d.cred = nil
	d.credAt = time.Time{}
	d.projectID = ""
	d.tierID = ""
	d.tierName = ""
	d.tierFetched = false
	d.quotaCache = nil
	d.quotaCacheAt = time.Time{}
	d.mu.Unlock()
}

// FetchQuotaSummary retrieves the real account quota summary directly from Google Cloud Code
// (v1internal:retrieveUserQuotaSummary), falling back to fetchAvailableModels quotaInfo buckets.
func (d *DirectClient) FetchQuotaSummary(ctx context.Context, force bool) map[string]any {
	d.mu.Lock()
	if !force && d.quotaCache != nil && time.Since(d.quotaCacheAt) < 30*time.Second {
		cp := d.quotaCache
		d.mu.Unlock()
		return cp
	}
	d.mu.Unlock()

	c, err := d.getCredential(ctx)
	if err != nil {
		return map[string]any{"available": false, "source": "direct-cloudcode", "groups": []any{}}
	}
	projectID := d.ensureProjectID(ctx, c)
	name, email := d.AccountInfo(ctx)
	tierID, tierName := d.TierInfo(ctx)
	if tierID == "" {
		tierID = "direct-oauth"
	}
	if tierName == "" {
		tierName = "Direct Google OAuth"
	}

	payload := map[string]any{}
	if pid := effectiveProjectID(c, projectID); pid != "" {
		payload["project"] = pid
	}
	raw, _ := json.Marshal(payload)

	var res map[string]any
	rctx, cancel := context.WithTimeout(ctx, 8*time.Second)
	req, err := http.NewRequestWithContext(rctx, http.MethodPost, d.baseURL(c)+"/v1internal:retrieveUserQuotaSummary", bytes.NewReader(raw))
	if err == nil {
		d.setCloudCodeHeaders(req, c)
		if resp, err := d.http.Do(req); err == nil {
			if resp.StatusCode == http.StatusOK {
				var parsed map[string]any
				if json.NewDecoder(resp.Body).Decode(&parsed) == nil {
					if grps, ok := parsed["groups"].([]any); ok && len(grps) > 0 {
						res = parsed
					}
				}
			}
			resp.Body.Close()
		}
	}
	cancel()

	// Fallback: derive basic quota bucket from fetchAvailableModels quotaInfo if summary is empty.
	if res == nil {
		if groups := d.deriveQuotaGroupsFromModels(ctx, c, projectID); len(groups) > 0 {
			res = map[string]any{"groups": groups}
		}
	}
	if res == nil {
		return map[string]any{"available": false, "source": "direct-cloudcode", "groups": []any{}}
	}

	res["available"] = true
	res["source"] = "direct-cloudcode"
	if _, ok := res["account"]; !ok {
		res["account"] = map[string]any{
			"name":     name,
			"email":    email,
			"tierName": tierName,
			"tierId":   tierID,
		}
	}
	d.mu.Lock()
	d.quotaCache = res
	d.quotaCacheAt = time.Now()
	d.mu.Unlock()
	return res
}

func (d *DirectClient) deriveQuotaGroupsFromModels(ctx context.Context, c *oauthCred, projectID string) []any {
	payload := map[string]any{}
	if pid := effectiveProjectID(c, projectID); pid != "" {
		payload["project"] = pid
	}
	raw, _ := json.Marshal(payload)

	rctx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(rctx, http.MethodPost, d.baseURL(c)+"/v1internal:fetchAvailableModels", bytes.NewReader(raw))
	if err != nil {
		return nil
	}
	d.setCloudCodeHeaders(req, c)
	resp, err := d.http.Do(req)
	if err != nil {
		return nil
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil
	}
	var data struct {
		Models map[string]map[string]any `json:"models"`
	}
	if json.NewDecoder(resp.Body).Decode(&data) != nil || len(data.Models) == 0 {
		return nil
	}
	type bucketInfo struct {
		found bool
		frac  float64
		reset string
	}
	gemini := bucketInfo{frac: 1.0}
	other := bucketInfo{frac: 1.0}
	for id, info := range data.Models {
		qi, ok := info["quotaInfo"].(map[string]any)
		if !ok {
			continue
		}
		frac, ok := qi["remainingFraction"].(float64)
		if !ok {
			continue
		}
		reset, _ := qi["resetTime"].(string)
		lid := strings.ToLower(id)
		target := &other
		if strings.Contains(lid, "gemini") {
			target = &gemini
		}
		if !target.found || frac < target.frac {
			target.found = true
			target.frac = frac
			if reset != "" {
				target.reset = reset
			}
		}
	}
	var groups []any
	if gemini.found {
		b := map[string]any{
			"bucketId":          "gemini-models",
			"displayName":       "Gemini",
			"window":            "rolling",
			"remainingFraction": gemini.frac,
		}
		if gemini.reset != "" {
			b["resetTime"] = gemini.reset
		}
		groups = append(groups, map[string]any{
			"displayName": "Gemini",
			"description": "Derived from available Gemini model quotas.",
			"buckets":     []any{b},
		})
	}
	if other.found {
		b := map[string]any{
			"bucketId":          "other-models",
			"displayName":       "Claude & GPT",
			"window":            "rolling",
			"remainingFraction": other.frac,
		}
		if other.reset != "" {
			b["resetTime"] = other.reset
		}
		groups = append(groups, map[string]any{
			"displayName": "Claude & GPT",
			"description": "Derived from available third-party model quotas.",
			"buckets":     []any{b},
		})
	}
	return groups
}

func (d *DirectClient) Email() string {
	_, email := d.AccountInfo(context.Background())
	return email
}

// ListModels fetches available models directly from Google Cloud Code API.
func isThinkingCapableGeminiModel(id string) bool {
	low := strings.ToLower(id)
	if strings.HasPrefix(low, "gemma-") || strings.HasPrefix(low, "gemini-1.5") || strings.HasPrefix(low, "gemini-2.0") {
		return false
	}
	for _, p := range []string{"gemini-2.5", "gemini-3", "gemini-4", "gemini-helium", "gemini-hydrogen", "gemini-neon", "gemini-carbon", "gemini-flash", "gemini-pro"} {
		if strings.HasPrefix(low, p) {
			return true
		}
	}
	return false
}

func (d *DirectClient) listGeminiAPIKeyModels(ctx context.Context, apiKey string) ([]map[string]any, error) {
	rctx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	endpoint := d.geminiBaseURL() + "/v1beta/models?pageSize=200"
	req, err := http.NewRequestWithContext(rctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("x-goog-api-key", apiKey)
	resp, err := d.http.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		b, _ := io.ReadAll(io.LimitReader(resp.Body, 256))
		return nil, fmt.Errorf("Gemini API models HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(b)))
	}
	var data struct {
		Models []struct {
			Name                       string   `json:"name"`
			DisplayName                string   `json:"displayName"`
			SupportedGenerationMethods []string `json:"supportedGenerationMethods"`
		} `json:"models"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&data); err != nil {
		return nil, err
	}
	skipTokens := []string{"embedding", "aqa", "imagen", "veo", "tts", "lyria", "transcribe"}
	var out []map[string]any
	for _, m := range data.Models {
		supportsGen := false
		for _, meth := range m.SupportedGenerationMethods {
			if meth == "generateContent" {
				supportsGen = true
				break
			}
		}
		if !supportsGen {
			continue
		}
		id := strings.TrimPrefix(strings.TrimSpace(m.Name), "models/")
		if id == "" {
			continue
		}
		low := strings.ToLower(id)
		skip := false
		for _, tok := range skipTokens {
			if strings.Contains(low, tok) {
				skip = true
				break
			}
		}
		if skip {
			continue
		}
		dname := strings.TrimSpace(m.DisplayName)
		if dname == "" {
			dname = id
		}
		if !strings.Contains(strings.ToLower(dname), "(api)") {
			dname += " (API)"
		}
		emitBase := "aistudio/" + id
		if isThinkingCapableGeminiModel(id) {
			suffixes := []string{"low", "medium", "high", "xhigh"}
			if strings.Contains(low, "flash") || strings.Contains(low, "lite") {
				suffixes = append([]string{"off"}, suffixes...)
			}
			for _, suf := range suffixes {
				out = append(out, map[string]any{
					"id":                emitBase + "-" + suf,
					"displayName":       fmt.Sprintf("%s (%s)", dname, thinkingLabel(suf)),
					"source":            "api_key",
					"auth_method":       "api_key",
					"base_model_id":     emitBase,
					"thinking_effort":   suf,
					"supports_thinking": true,
					"remainingQuota":    1.0,
				})
			}
		} else {
			out = append(out, map[string]any{
				"id":             emitBase,
				"displayName":    dname,
				"source":         "api_key",
				"auth_method":    "api_key",
				"remainingQuota": 1.0,
			})
		}
	}
	return out, nil
}

func (d *DirectClient) ListModels(ctx context.Context) ([]map[string]any, error) {
	var out []map[string]any
	var oauthErr error
	if c, err := d.getCredential(ctx); err != nil {
		oauthErr = err
	} else {
		projectID := d.ensureProjectID(ctx, c)
		payload := map[string]any{}
		if pid := effectiveProjectID(c, projectID); pid != "" {
			payload["project"] = pid
		}
		raw, _ := json.Marshal(payload)

		rctx, cancel := context.WithTimeout(ctx, 8*time.Second)
		req, rerr := http.NewRequestWithContext(rctx, http.MethodPost, d.baseURL(c)+"/v1internal:fetchAvailableModels", bytes.NewReader(raw))
		if rerr != nil {
			oauthErr = rerr
			cancel()
		} else {
			d.setCloudCodeHeaders(req, c)
			resp, derr := d.http.Do(req)
			if derr != nil {
				oauthErr = derr
				cancel()
			} else {
				if resp.StatusCode != http.StatusOK {
					b, _ := io.ReadAll(io.LimitReader(resp.Body, 256))
					oauthErr = fmt.Errorf("direct fetchAvailableModels HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(b)))
				} else {
					var data struct {
						Models map[string]map[string]any `json:"models"`
					}
					if err := json.NewDecoder(resp.Body).Decode(&data); err != nil {
						oauthErr = err
					} else {
						for id, info := range data.Models {
							if strings.TrimSpace(id) == "" {
								continue
							}
							name, _ := info["displayName"].(string)
							if name == "" {
								name = id
							}
							entry := map[string]any{
								"id":          id,
								"displayName": name,
								"source":      "oauth",
								"auth_method": "oauth",
							}
							if qi, ok := info["quotaInfo"].(map[string]any); ok {
								if q, ok := qi["remainingFraction"].(float64); ok {
									entry["remainingQuota"] = q
								}
							}
							out = append(out, entry)
						}
					}
				}
				_ = resp.Body.Close()
				cancel()
			}
		}
	}

	var apiErr error
	if apiKey := d.GeminiAPIKey(); apiKey != "" {
		if apiModels, err := d.listGeminiAPIKeyModels(ctx, apiKey); err == nil {
			out = append(out, apiModels...)
		} else {
			apiErr = err
		}
	}

	if len(out) == 0 {
		if oauthErr != nil && apiErr != nil {
			return nil, fmt.Errorf("oauth: %v; api_key: %v", oauthErr, apiErr)
		}
		if oauthErr != nil {
			return nil, oauthErr
		}
		if apiErr != nil {
			return nil, apiErr
		}
		return nil, fmt.Errorf("no direct OAuth credentials or Gemini API key configured")
	}
	return out, nil
}

func convertMessagesToGemini(messages []map[string]any) ([]map[string]any, *map[string]any) {
	var sysParts []map[string]any
	var contents []map[string]any

	for _, m := range messages {
		role, _ := m["role"].(string)
		text := extractMessageText(m["content"])
		switch role {
		case "system":
			if text != "" {
				sysParts = append(sysParts, map[string]any{"text": text})
			}
		case "assistant":
			var parts []map[string]any
			if text != "" {
				parts = append(parts, map[string]any{"text": text})
			}
			if tcs, ok := m["tool_calls"].([]any); ok {
				for _, tcRaw := range tcs {
					tc, _ := tcRaw.(map[string]any)
					fn, _ := tc["function"].(map[string]any)
					name, _ := fn["name"].(string)
					if name == "" {
						continue
					}
					args := map[string]any{}
					if argStr, ok := fn["arguments"].(string); ok && strings.TrimSpace(argStr) != "" {
						_ = json.Unmarshal([]byte(argStr), &args)
					}
					parts = append(parts, map[string]any{
						"functionCall": map[string]any{"name": name, "args": args},
					})
				}
			}
			if len(parts) > 0 {
				contents = append(contents, map[string]any{"role": "model", "parts": parts})
			}
		case "tool":
			name, _ := m["name"].(string)
			if name == "" {
				name = "tool"
			}
			contents = append(contents, map[string]any{
				"role": "user",
				"parts": []map[string]any{{
					"functionResponse": map[string]any{
						"name":     name,
						"response": map[string]any{"result": text},
					},
				}},
			})
		default:
			if text != "" {
				contents = append(contents, map[string]any{
					"role":  "user",
					"parts": []map[string]any{{"text": text}},
				})
			}
		}
	}
	var sysInst *map[string]any
	if len(sysParts) > 0 {
		inst := map[string]any{"parts": sysParts}
		sysInst = &inst
	}
	return contents, sysInst
}

func extractMessageText(content any) string {
	switch v := content.(type) {
	case string:
		return v
	case []any:
		var b strings.Builder
		for _, part := range v {
			if pm, ok := part.(map[string]any); ok {
				if t, ok := pm["text"].(string); ok {
					b.WriteString(t)
				}
			}
		}
		return b.String()
	default:
		if v == nil {
			return ""
		}
		return fmt.Sprint(v)
	}
}

func convertToolsToGemini(tools []map[string]any) []map[string]any {
	if len(tools) == 0 {
		return nil
	}
	var decls []map[string]any
	for _, t := range tools {
		fn, _ := t["function"].(map[string]any)
		if fn == nil {
			continue
		}
		name, _ := fn["name"].(string)
		if strings.TrimSpace(name) == "" {
			continue
		}
		decl := map[string]any{"name": name}
		if desc, ok := fn["description"].(string); ok && desc != "" {
			decl["description"] = desc
		}
		if params, ok := fn["parameters"].(map[string]any); ok && len(params) > 0 {
			decl["parameters"] = params
		}
		decls = append(decls, decl)
	}
	if len(decls) == 0 {
		return nil
	}
	return []map[string]any{{"functionDeclarations": decls}}
}

func parseDirectSSE(r io.Reader, onDelta func(text, thinking string)) (string, string, []toolCallAcc, error) {
	var fullText, fullThink strings.Builder
	var calls []toolCallAcc
	sc := bufio.NewScanner(r)
	sc.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if !strings.HasPrefix(line, "data:") {
			continue
		}
		data := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
		if data == "" || data == "[DONE]" {
			continue
		}
		type sseCandidate struct {
			Content struct {
				Parts []struct {
					Text         string `json:"text"`
					Thought      bool   `json:"thought"`
					FunctionCall *struct {
						ID   string         `json:"id"`
						Name string         `json:"name"`
						Args map[string]any `json:"args"`
					} `json:"functionCall"`
				} `json:"parts"`
			} `json:"content"`
		}
		var env struct {
			Candidates []sseCandidate `json:"candidates"`
			Response   struct {
				Candidates []sseCandidate `json:"candidates"`
			} `json:"response"`
		}
		if json.Unmarshal([]byte(data), &env) != nil {
			continue
		}
		cands := env.Response.Candidates
		if len(cands) == 0 {
			cands = env.Candidates
		}
		if len(cands) == 0 {
			continue
		}
		for _, part := range cands[0].Content.Parts {
			if part.FunctionCall != nil && part.FunctionCall.Name != "" {
				argBytes, _ := json.Marshal(part.FunctionCall.Args)
				acc := toolCallAcc{
					ID:   part.FunctionCall.ID,
					Name: part.FunctionCall.Name,
				}
				if acc.ID == "" {
					acc.ID = fmt.Sprintf("call_direct_%d", len(calls)+1)
				}
				acc.Args.Write(argBytes)
				calls = append(calls, acc)
				continue
			}
			if part.Text == "" {
				continue
			}
			if part.Thought {
				fullThink.WriteString(part.Text)
				if onDelta != nil {
					onDelta("", part.Text)
				}
			} else {
				fullText.WriteString(part.Text)
				if onDelta != nil {
					onDelta(part.Text, "")
				}
			}
		}
	}
	return fullText.String(), fullThink.String(), calls, sc.Err()
}

func (d *DirectClient) streamGeminiAPIKey(
	ctx context.Context,
	apiKey string,
	model string,
	messages []map[string]any,
	tools []map[string]any,
	onDelta func(text, thinking string),
) (string, string, []toolCallAcc, error) {
	cleaned := strings.TrimSpace(model)
	cleaned = strings.TrimPrefix(cleaned, "aistudio/")
	cleaned = strings.TrimPrefix(cleaned, "models/")
	baseModel, thinkLevel := splitModelThinkingSuffix(cleaned)
	contents, sysInst := convertMessagesToGemini(messages)
	body := map[string]any{
		"contents": contents,
	}
	if sysInst != nil {
		body["systemInstruction"] = *sysInst
	}
	if gTools := convertToolsToGemini(tools); len(gTools) > 0 {
		body["tools"] = gTools
	}
	if thinkLevel == "OFF" {
		body["generationConfig"] = map[string]any{
			"thinkingConfig": map[string]any{
				"thinkingBudget": 0,
			},
		}
	} else if thinkLevel != "" {
		body["generationConfig"] = map[string]any{
			"thinkingConfig": map[string]any{
				"thinkingLevel": thinkLevel,
			},
		}
	}
	raw, err := json.Marshal(body)
	if err != nil {
		return "", "", nil, err
	}
	endpoint := d.geminiBaseURL() + "/v1beta/models/" + url.PathEscape(baseModel) + ":streamGenerateContent?alt=sse"
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(raw))
	if err != nil {
		return "", "", nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("x-goog-api-key", apiKey)
	httpClient := d.streamHTTP
	if httpClient == nil {
		httpClient = d.http
	}
	resp, err := httpClient.Do(req)
	if err != nil {
		return "", "", nil, err
	}
	streamBody := newIdleTimeoutReader(ctx, resp.Body, streamIdleTimeout)
	defer streamBody.Close()
	if resp.StatusCode != http.StatusOK {
		msg, _ := io.ReadAll(io.LimitReader(streamBody, 400))
		return "", "", nil, fmt.Errorf("Gemini API HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(msg)))
	}
	return parseDirectSSE(streamBody, onDelta)
}

// StreamChatWithTools streams directly against Google Cloud Code API when agy-proxy is offline,
// strictly isolating aistudio/* models to generativelanguage.googleapis.com using GEMINI_API_KEY.
func (d *DirectClient) StreamChatWithTools(
	ctx context.Context,
	model string,
	messages []map[string]any,
	tools []map[string]any,
	onDelta func(text, thinking string),
) (string, string, []toolCallAcc, error) {
	apiKey := d.GeminiAPIKey()
	if strings.HasPrefix(strings.TrimSpace(model), "aistudio/") {
		if apiKey == "" {
			return "", "", nil, fmt.Errorf("Gemini API key not configured for aistudio/* model")
		}
		return d.streamGeminiAPIKey(ctx, apiKey, model, messages, tools, onDelta)
	}
	c, err := d.getCredential(ctx)
	if err != nil {
		if apiKey != "" {
			return d.streamGeminiAPIKey(ctx, apiKey, model, messages, tools, onDelta)
		}
		return "", "", nil, err
	}
	contents, sysInst := convertMessagesToGemini(messages)
	inner := map[string]any{
		"contents": contents,
	}
	if sysInst != nil {
		inner["systemInstruction"] = *sysInst
	}
	if gTools := convertToolsToGemini(tools); len(gTools) > 0 {
		inner["tools"] = gTools
	}
	projectID := effectiveProjectID(c, d.ensureProjectID(ctx, c))
	outer := map[string]any{
		"model":   model,
		"request": inner,
	}
	if projectID != "" {
		outer["project"] = projectID
	}
	raw, err := json.Marshal(outer)
	if err != nil {
		return "", "", nil, err
	}
	endpoint := d.baseURL(c) + "/v1internal:streamGenerateContent?alt=sse"
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(raw))
	if err != nil {
		return "", "", nil, err
	}
	d.setCloudCodeHeaders(req, c)
	httpClient := d.streamHTTP
	if httpClient == nil {
		httpClient = d.http
	}
	resp, err := httpClient.Do(req)
	if err != nil {
		if apiKey != "" {
			return d.streamGeminiAPIKey(ctx, apiKey, model, messages, tools, onDelta)
		}
		return "", "", nil, err
	}
	streamBody := newIdleTimeoutReader(ctx, resp.Body, streamIdleTimeout)
	defer streamBody.Close()
	if resp.StatusCode != http.StatusOK {
		if apiKey != "" && (resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden) {
			return d.streamGeminiAPIKey(ctx, apiKey, model, messages, tools, onDelta)
		}
		msg, _ := io.ReadAll(io.LimitReader(streamBody, 400))
		return "", "", nil, fmt.Errorf("direct CloudCode HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(msg)))
	}
	return parseDirectSSE(streamBody, onDelta)
}

type groundingWebChunk struct {
	URI   string
	Title string
}

type groundingSupportItem struct {
	EndIndex              int
	GroundingChunkIndices []int
}

func injectGroundingCitations(
	summary string,
	chunks []groundingWebChunk,
	supports []groundingSupportItem,
	maxResults int,
	sourceLabel string,
) (string, []map[string]string) {
	var results []map[string]string
	var sourcesLines []string
	seen := map[string]bool{}
	chunkIdxToNum := map[int]int{}
	snippet := summary
	if len(snippet) > 500 {
		snippet = snippet[:500]
	}

	for origIdx, ch := range chunks {
		uri := strings.TrimSpace(ch.URI)
		if uri == "" || seen[uri] {
			continue
		}
		if maxResults > 0 && len(results) >= maxResults {
			break
		}
		seen[uri] = true
		title := strings.TrimSpace(ch.Title)
		if title == "" {
			title = "Google Grounding Result"
		}
		citeNum := len(results) + 1
		chunkIdxToNum[origIdx] = citeNum
		sourcesLines = append(sourcesLines, fmt.Sprintf("[%d] [%s](%s)", citeNum, title, uri))
		results = append(results, map[string]string{
			"title":   title,
			"url":     uri,
			"snippet": snippet,
			"source":  sourceLabel,
		})
	}

	cited := summary
	if summary != "" && len(supports) > 0 && len(chunkIdxToNum) > 0 {
		raw := []byte(summary)
		byEnd := map[int][]int{}
		for _, sup := range supports {
			endIdx := sup.EndIndex
			if endIdx <= 0 || endIdx > len(raw) {
				continue
			}
			// Never split a UTF-8 multi-byte rune.
			if endIdx < len(raw) && (raw[endIdx]&0xC0) == 0x80 {
				continue
			}
			for _, ci := range sup.GroundingChunkIndices {
				cnum, ok := chunkIdxToNum[ci]
				if !ok {
					continue
				}
				exists := false
				for _, prev := range byEnd[endIdx] {
					if prev == cnum {
						exists = true
						break
					}
				}
				if !exists {
					byEnd[endIdx] = append(byEnd[endIdx], cnum)
				}
			}
		}
		if len(byEnd) > 0 {
			offsets := make([]int, 0, len(byEnd))
			for k := range byEnd {
				offsets = append(offsets, k)
			}
			sort.Sort(sort.Reverse(sort.IntSlice(offsets)))
			for _, off := range offsets {
				var mb strings.Builder
				for _, n := range byEnd[off] {
					fmt.Fprintf(&mb, "[%d]", n)
				}
				marker := []byte(mb.String())
				next := make([]byte, 0, len(raw)+len(marker))
				next = append(next, raw[:off]...)
				next = append(next, marker...)
				next = append(next, raw[off:]...)
				raw = next
			}
			cited = string(raw)
		}
	}

	if len(sourcesLines) > 0 {
		return cited + "\n\nSources:\n" + strings.Join(sourcesLines, "\n"), results
	}
	return cited, results
}

func parseGroundingCandidates(raw []byte, maxResults int, sourceLabel string) (string, []map[string]string) {
	type rawCandidate struct {
		Content struct {
			Parts []struct {
				Text string `json:"text"`
			} `json:"parts"`
		} `json:"content"`
		GroundingMetadata struct {
			GroundingChunks []struct {
				Web struct {
					URI   string `json:"uri"`
					Title string `json:"title"`
				} `json:"web"`
			} `json:"groundingChunks"`
			GroundingSupports []struct {
				Segment struct {
					EndIndex int `json:"endIndex"`
				} `json:"segment"`
				GroundingChunkIndices []int `json:"groundingChunkIndices"`
			} `json:"groundingSupports"`
		} `json:"groundingMetadata"`
	}
	var envelope struct {
		Response struct {
			Candidates []rawCandidate `json:"candidates"`
		} `json:"response"`
		Candidates []rawCandidate `json:"candidates"`
	}
	if err := json.Unmarshal(raw, &envelope); err != nil {
		return "", nil
	}
	var cand *rawCandidate
	if len(envelope.Response.Candidates) > 0 {
		cand = &envelope.Response.Candidates[0]
	} else if len(envelope.Candidates) > 0 {
		cand = &envelope.Candidates[0]
	}
	if cand == nil {
		return "", nil
	}
	var summaryParts []string
	for _, p := range cand.Content.Parts {
		if strings.TrimSpace(p.Text) != "" {
			summaryParts = append(summaryParts, p.Text)
		}
	}
	summary := strings.TrimSpace(strings.Join(summaryParts, "\n"))
	chunks := make([]groundingWebChunk, 0, len(cand.GroundingMetadata.GroundingChunks))
	for _, gc := range cand.GroundingMetadata.GroundingChunks {
		chunks = append(chunks, groundingWebChunk{URI: gc.Web.URI, Title: gc.Web.Title})
	}
	supports := make([]groundingSupportItem, 0, len(cand.GroundingMetadata.GroundingSupports))
	for _, gs := range cand.GroundingMetadata.GroundingSupports {
		supports = append(supports, groundingSupportItem{
			EndIndex:              gs.Segment.EndIndex,
			GroundingChunkIndices: gs.GroundingChunkIndices,
		})
	}
	return injectGroundingCitations(summary, chunks, supports, maxResults, sourceLabel)
}

// SearchGoogleGrounding runs live web search using Google CloudCode OAuth googleSearch
// grounding first, falling back to Gemini API key google_search grounding if available.
func (d *DirectClient) SearchGoogleGrounding(ctx context.Context, query string, maxResults int) (string, []map[string]string, string, error) {
	query = strings.TrimSpace(query)
	if query == "" {
		return "", nil, "", fmt.Errorf("query is required")
	}
	if maxResults <= 0 {
		maxResults = 8
	}

	var lastErr error
	if cred, cerr := d.getCredential(ctx); cerr == nil && cred != nil {
		projectID := effectiveProjectID(cred, d.ensureProjectID(ctx, cred))
		base := d.baseURL(cred)
		models := []string{"gemini-3.5-flash-lite", "gemini-2.5-flash", "gemini-3.1-flash-lite", "gemini-2.0-flash-lite"}
		for _, model := range models {
			payload := map[string]any{
				"project": projectID,
				"request": map[string]any{
					"contents": []map[string]any{
						{
							"role":  "user",
							"parts": []map[string]any{{"text": query}},
						},
					},
					"systemInstruction": map[string]any{
						"role": "user",
						"parts": []map[string]any{
							{"text": "You are a search engine bot. You will be given a query from a user. Your task is to search the web for relevant information that will help the user. You MUST perform a web search. Do not respond or interact with the user, please respond as if they typed the query into a search bar."},
						},
					},
					"tools": []map[string]any{
						{
							"googleSearch": map[string]any{
								"enhancedContent": map[string]any{
									"imageSearch": map[string]any{
										"maxResultCount": 5,
									},
								},
							},
						},
					},
					"generationConfig": map[string]any{
						"candidateCount": 1,
					},
				},
				"model":       model,
				"userAgent":   "antigravity",
				"requestType": "web_search",
			}
			body, _ := json.Marshal(payload)
			req, rerr := http.NewRequestWithContext(ctx, http.MethodPost, base+"/v1internal:generateContent", bytes.NewReader(body))
			if rerr != nil {
				lastErr = rerr
				continue
			}
			d.setCloudCodeHeaders(req, cred)
			resp, derr := d.http.Do(req)
			if derr != nil {
				lastErr = derr
				continue
			}
			raw, _ := io.ReadAll(io.LimitReader(resp.Body, 4*1024*1024))
			_ = resp.Body.Close()
			if resp.StatusCode != http.StatusOK {
				lastErr = fmt.Errorf("CloudCode grounding HTTP %d (%s)", resp.StatusCode, model)
				continue
			}
			summary, results := parseGroundingCandidates(raw, maxResults, "google_grounding")
			if summary != "" || len(results) > 0 {
				return summary, results, "google_grounding", nil
			}
		}
	} else if cerr != nil {
		lastErr = cerr
	}

	if apiKey := d.GeminiAPIKey(); apiKey != "" {
		payload := map[string]any{
			"contents": []map[string]any{
				{
					"role":  "user",
					"parts": []map[string]any{{"text": query}},
				},
			},
			"tools": []map[string]any{
				{"google_search": map[string]any{}},
			},
		}
		body, _ := json.Marshal(payload)
		endpoint := d.geminiBaseURL() + "/v1beta/models/gemini-2.5-flash:generateContent?key=" + url.QueryEscape(apiKey)
		req, rerr := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(body))
		if rerr != nil {
			return "", nil, "", rerr
		}
		req.Header.Set("Content-Type", "application/json")
		resp, derr := d.http.Do(req)
		if derr != nil {
			return "", nil, "", derr
		}
		raw, _ := io.ReadAll(io.LimitReader(resp.Body, 4*1024*1024))
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			return "", nil, "", fmt.Errorf("Gemini API grounding HTTP %d", resp.StatusCode)
		}
		summary, results := parseGroundingCandidates(raw, maxResults, "gemini_api_grounding")
		if summary != "" || len(results) > 0 {
			return summary, results, "gemini_api_grounding", nil
		}
	}

	if lastErr == nil {
		lastErr = fmt.Errorf("no Google OAuth credential or Gemini API key available for grounding")
	}
	return "", nil, "", lastErr
}

// FetchURLViaTrawler fetches cached page content from Google's CloudCode OAuth Trawler endpoint.
func (d *DirectClient) FetchURLViaTrawler(ctx context.Context, rawURL string) (string, error) {
	cred, err := d.getCredential(ctx)
	if err != nil || cred == nil {
		if err == nil {
			err = fmt.Errorf("no OAuth credential available for trawler")
		}
		return "", err
	}
	body, _ := json.Marshal(map[string]any{"url": rawURL})
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, d.baseURL(cred)+"/v1internal:fetchFromTrawlerCache", bytes.NewReader(body))
	if err != nil {
		return "", err
	}
	d.setCloudCodeHeaders(req, cred)
	resp, err := d.http.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("trawler HTTP %d", resp.StatusCode)
	}
	var data struct {
		Content string `json:"content"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 4*1024*1024)).Decode(&data); err != nil {
		return "", err
	}
	if strings.TrimSpace(data.Content) == "" {
		return "", fmt.Errorf("trawler returned empty content")
	}
	return data.Content, nil
}

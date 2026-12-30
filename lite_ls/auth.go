package main

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"html"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"
)

var defaultOAuthScopes = []string{
	"https://www.googleapis.com/auth/cloud-platform",
	"https://www.googleapis.com/auth/userinfo.email",
	"https://www.googleapis.com/auth/userinfo.profile",
	"https://www.googleapis.com/auth/cclog",
	"https://www.googleapis.com/auth/experimentsandconfigs",
	"https://www.googleapis.com/auth/aicode",
	"openid",
}

func liteLSOAuthTokenPath() string {
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		home = os.Getenv("HOME")
	}
	if home == "" {
		return ""
	}
	return filepath.Join(home, ".config", "agy-proxy", "lite_ls_oauth_token.json")
}

func randomURLSafe(nBytes int) (string, error) {
	b := make([]byte, nBytes)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	return base64.RawURLEncoding.EncodeToString(b), nil
}

func pkceChallenge(verifier string) string {
	sum := sha256.Sum256([]byte(verifier))
	return base64.RawURLEncoding.EncodeToString(sum[:])
}

func openBrowserURL(rawURL string) {
	var cmd *exec.Cmd
	switch runtime.GOOS {
	case "darwin":
		cmd = exec.Command("open", rawURL)
	case "windows":
		cmd = exec.Command("rundll32", "url.dll,FileProtocolHandler", rawURL)
	default:
		cmd = exec.Command("xdg-open", rawURL)
	}
	_ = cmd.Start()
}

type activeLoginSession struct {
	cancel      context.CancelFunc
	codeCh      chan string
	redirectURI string
	state       string
	verifier    string
	clientID    string
	clientSec   string
	isGCPToS    bool
	authURL     string
	mode        int // 0=none, 1=loopback, 2=authCode
	scopes      []string
}

type authFlowManager struct {
	mu         sync.Mutex
	active     *activeLoginSession
	loggedOut  bool
	sessionGen int64
}

func newAuthFlowManager() *authFlowManager {
	return &authFlowManager{sessionGen: 1}
}

func (a *authFlowManager) SessionGeneration() string {
	a.mu.Lock()
	defer a.mu.Unlock()
	return strconv.FormatInt(a.sessionGen, 10)
}

func (a *authFlowManager) IsLoggedOut() bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.loggedOut
}

func (a *authFlowManager) CancelLogin() {
	a.mu.Lock()
	sess := a.active
	a.active = nil
	a.mu.Unlock()
	if sess != nil && sess.cancel != nil {
		sess.cancel()
	}
}

func (a *authFlowManager) GetLoginSession() map[string]any {
	a.mu.Lock()
	defer a.mu.Unlock()
	gen := strconv.FormatInt(a.sessionGen, 10)
	if a.active == nil {
		return map[string]any{
			"active":            false,
			"mode":              0,
			"authUrl":           "",
			"sessionGeneration": gen,
		}
	}
	return map[string]any{
		"active":            true,
		"mode":              a.active.mode,
		"authUrl":           a.active.authURL,
		"sessionGeneration": gen,
	}
}

func (a *authFlowManager) SwitchToAuthCode(openBrowser bool) map[string]any {
	a.mu.Lock()
	if a.active == nil {
		a.mu.Unlock()
		return map[string]any{
			"active":  false,
			"mode":    0,
			"authUrl": "",
		}
	}
	a.active.mode = 2
	u := a.active.authURL
	a.mu.Unlock()
	if openBrowser && u != "" {
		openBrowserURL(u)
	}
	return map[string]any{
		"active":  true,
		"mode":    2,
		"authUrl": u,
	}
}

func (a *authFlowManager) SubmitAuthCode(code string) (bool, string) {
	code = strings.TrimSpace(code)
	if code == "" {
		return false, "Authorization code cannot be empty."
	}
	if strings.HasPrefix(code, "http://") || strings.HasPrefix(code, "https://") {
		if u, err := url.Parse(code); err == nil {
			if extracted := strings.TrimSpace(u.Query().Get("code")); extracted != "" {
				code = extracted
			}
		}
	}
	a.mu.Lock()
	sess := a.active
	a.mu.Unlock()
	if sess == nil {
		return false, "No active login session. Please click Sign In first."
	}
	select {
	case sess.codeCh <- code:
		return true, ""
	default:
		return false, "Authorization code already submitted."
	}
}

func (a *authFlowManager) Logout(d *DirectClient) {
	a.CancelLogin()
	if p := liteLSOAuthTokenPath(); p != "" {
		_ = os.Remove(p)
	}
	if d != nil {
		d.ClearCredential()
	}
	a.mu.Lock()
	a.loggedOut = true
	a.sessionGen++
	a.mu.Unlock()
}

func (a *authFlowManager) saveTokenFile(c *oauthCred) error {
	p := liteLSOAuthTokenPath()
	if p == "" {
		return errors.New("home directory unavailable")
	}
	if err := os.MkdirAll(filepath.Dir(p), 0o700); err != nil {
		return err
	}
	doc := map[string]any{
		"token": map[string]any{
			"access_token":  c.AccessToken,
			"token_type":    "Bearer",
			"refresh_token": c.RefreshToken,
			"expiry":        c.Expiry.UTC().Format(time.RFC3339),
		},
		"id_token_email": c.Email,
		"name":           c.Name,
		"client_id":      c.ClientID,
		"is_gcp_tos":     c.IsGCPToS,
		"unified":        true,
	}
	raw, err := json.MarshalIndent(doc, "", "  ")
	if err != nil {
		return err
	}
	tmp := p + ".tmp"
	if err := os.WriteFile(tmp, raw, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, p)
}

func (a *authFlowManager) Login(ctx context.Context, d *DirectClient, isGCPToS bool, extraScopes []string) (map[string]any, error) {
	a.CancelLogin()

	state, err := randomURLSafe(16)
	if err != nil {
		return nil, err
	}
	verifier, err := randomURLSafe(32)
	if err != nil {
		return nil, err
	}
	challenge := pkceChallenge(verifier)

	clientID, clientSec := defaultOAuthClientID, defaultOAuthClientSecret
	if isGCPToS {
		clientID, clientSec = gcpToSOAuthClientID, gcpToSOAuthClientSecret
	}

	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return nil, fmt.Errorf("failed to start oauth callback listener: %w", err)
	}
	redirectURI := fmt.Sprintf("http://127.0.0.1:%d/oauth-callback", ln.Addr().(*net.TCPAddr).Port)

	scopes := append([]string(nil), defaultOAuthScopes...)
	for _, sc := range extraScopes {
		sc = strings.TrimSpace(sc)
		if sc == "" {
			continue
		}
		found := false
		for _, ex := range scopes {
			if ex == sc {
				found = true
				break
			}
		}
		if !found {
			scopes = append(scopes, sc)
		}
	}

	q := url.Values{
		"client_id":             {clientID},
		"redirect_uri":          {redirectURI},
		"response_type":         {"code"},
		"scope":                 {strings.Join(scopes, " ")},
		"access_type":           {"offline"},
		"prompt":                {"consent select_account"},
		"code_challenge":        {challenge},
		"code_challenge_method": {"S256"},
		"state":                 {state},
	}
	authURL := "https://accounts.google.com/o/oauth2/v2/auth?" + q.Encode()

	loginCtx, cancel := context.WithTimeout(ctx, 3*time.Minute)
	defer cancel()

	sess := &activeLoginSession{
		cancel:      cancel,
		codeCh:      make(chan string, 1),
		redirectURI: redirectURI,
		state:       state,
		verifier:    verifier,
		clientID:    clientID,
		clientSec:   clientSec,
		isGCPToS:    isGCPToS,
		authURL:     authURL,
		mode:        1,
		scopes:      scopes,
	}
	a.mu.Lock()
	a.active = sess
	a.mu.Unlock()
	defer func() {
		a.mu.Lock()
		if a.active == sess {
			a.active = nil
		}
		a.mu.Unlock()
	}()

	cbMux := http.NewServeMux()
	cbMux.HandleFunc("/oauth-callback", func(w http.ResponseWriter, r *http.Request) {
		if errMsg := r.URL.Query().Get("error"); errMsg != "" {
			w.Header().Set("Content-Type", "text/html; charset=utf-8")
			w.WriteHeader(http.StatusBadRequest)
			_, _ = fmt.Fprintf(w, "<html><body><h3>Sign-in failed: %s</h3><p>You can close this tab.</p></body></html>", html.EscapeString(errMsg))
			cancel()
			return
		}
		if r.URL.Query().Get("state") != state {
			http.Error(w, "Invalid OAuth state", http.StatusBadRequest)
			return
		}
		code := strings.TrimSpace(r.URL.Query().Get("code"))
		if code == "" {
			http.Error(w, "Missing authorization code", http.StatusBadRequest)
			return
		}
		select {
		case sess.codeCh <- code:
		default:
		}
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		_, _ = io.WriteString(w, "<html><body style='font-family:sans-serif;background:#0f172a;color:#e2e8f0;display:flex;align-items:center;justify-content:center;height:100vh;margin:0'><div><h2>Sign-in complete</h2><p>You can close this browser tab and return to Antigravity.</p></div></body></html>")
	})

	cbSrv := &http.Server{Handler: cbMux}
	go func() {
		_ = cbSrv.Serve(ln)
	}()
	defer func() {
		shutCtx, shutCancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer shutCancel()
		_ = cbSrv.Shutdown(shutCtx)
	}()

	fmt.Fprintf(os.Stderr, "[lite_ls_go] Opening browser for Google OAuth sign-in: %s\n", redirectURI)
	openBrowserURL(authURL)

	var code string
	select {
	case code = <-sess.codeCh:
	case <-loginCtx.Done():
		return nil, errors.New("login cancelled or timed out")
	}

	cred, err := exchangeOAuthCode(loginCtx, code, sess)
	if err != nil {
		return nil, err
	}
	if d != nil {
		d.SetCredential(cred)
		name, email := d.AccountInfo(loginCtx)
		if name != "" {
			cred.Name = name
		}
		if email != "" {
			cred.Email = email
		}
	}
	if err := a.saveTokenFile(cred); err != nil {
		fmt.Fprintf(os.Stderr, "[lite_ls_go] Warning: failed to persist OAuth token: %v\n", err)
	}
	a.mu.Lock()
	a.loggedOut = false
	a.sessionGen++
	gen := strconv.FormatInt(a.sessionGen, 10)
	a.mu.Unlock()

	return map[string]any{
		"hasValidAuth":      true,
		"authenticated":     true,
		"email":             cred.Email,
		"sessionGeneration": gen,
		"authUrl":           authURL,
		"authResult": map[string]any{
			"hasValidAuth":      true,
			"email":             cred.Email,
			"sessionGeneration": gen,
			"grantedScopes":     scopes,
		},
	}, nil
}

func exchangeOAuthCode(ctx context.Context, code string, sess *activeLoginSession) (*oauthCred, error) {
	form := url.Values{
		"code":          {code},
		"client_id":     {sess.clientID},
		"client_secret": {sess.clientSec},
		"redirect_uri":  {sess.redirectURI},
		"grant_type":    {"authorization_code"},
		"code_verifier": {sess.verifier},
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, oauthTokenURL, strings.NewReader(form.Encode()))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	cli := &http.Client{Timeout: 15 * time.Second}
	resp, err := cli.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		b, _ := io.ReadAll(io.LimitReader(resp.Body, 400))
		return nil, fmt.Errorf("oauth token exchange HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(b)))
	}
	var tr struct {
		AccessToken  string `json:"access_token"`
		RefreshToken string `json:"refresh_token"`
		ExpiresIn    int    `json:"expires_in"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&tr); err != nil {
		return nil, err
	}
	if strings.TrimSpace(tr.AccessToken) == "" {
		return nil, errors.New("oauth token exchange returned empty access_token")
	}
	exp := time.Now().Add(50 * time.Minute)
	if tr.ExpiresIn > 0 {
		exp = time.Now().Add(time.Duration(tr.ExpiresIn) * time.Second)
	}
	return &oauthCred{
		AccessToken:  strings.TrimSpace(tr.AccessToken),
		RefreshToken: strings.TrimSpace(tr.RefreshToken),
		ClientID:     sess.clientID,
		ClientSecret: sess.clientSec,
		Expiry:       exp,
		IsGCPToS:     sess.isGCPToS,
		Source:       "lite_ls_oauth_token.json",
	}, nil
}

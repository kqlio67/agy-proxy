package main

import (
	"net/http/httptest"
	"testing"
)

func TestPKCEChallengeAndAuthFlowState(t *testing.T) {
	ch := pkceChallenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk")
	want := "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
	if ch != want {
		t.Fatalf("pkceChallenge mismatch: got %q, want %q", ch, want)
	}

	af := newAuthFlowManager()
	if af.IsLoggedOut() {
		t.Fatal("expected initially logged in state")
	}
	if af.SessionGeneration() != "1" {
		t.Fatalf("expected generation 1, got %q", af.SessionGeneration())
	}
	if ok, _ := af.SubmitAuthCode("abc"); ok {
		t.Fatal("expected SubmitAuthCode to fail without active session")
	}
	idle := af.GetLoginSession()
	if idle["active"] != false || idle["mode"] != 0 {
		t.Fatalf("expected idle GetLoginSession mode=0, got %v", idle)
	}
	// Simulate an active loopback session and verify SwitchToAuthCode + callback URL code extraction.
	sess := &activeLoginSession{
		codeCh:  make(chan string, 1),
		authURL: "https://accounts.google.com/o/oauth2/v2/auth?state=abc",
		mode:    1,
	}
	af.active = sess
	act := af.GetLoginSession()
	if act["active"] != true || act["mode"] != 1 || act["authUrl"] != sess.authURL {
		t.Fatalf("unexpected active GetLoginSession: %v", act)
	}
	sw := af.SwitchToAuthCode(false)
	if sw["active"] != true || sw["mode"] != 2 || sw["authUrl"] != sess.authURL {
		t.Fatalf("unexpected SwitchToAuthCode result: %v", sw)
	}
	if ok, msg := af.SubmitAuthCode("http://127.0.0.1:12345/oauth-callback?code=EXTRACTED_CODE&state=abc"); !ok {
		t.Fatalf("SubmitAuthCode with callback URL failed: %s", msg)
	}
	if got := <-sess.codeCh; got != "EXTRACTED_CODE" {
		t.Fatalf("expected EXTRACTED_CODE, got %q", got)
	}
	af.CancelLogin() // must be safe
	af.Logout(nil)
	if !af.IsLoggedOut() {
		t.Fatal("expected IsLoggedOut after Logout")
	}
	if af.SessionGeneration() != "2" {
		t.Fatalf("expected generation 2 after Logout, got %q", af.SessionGeneration())
	}
}

func TestAuthRPCShapesAndSetUserInfo(t *testing.T) {
	s := newServerState("http://127.0.0.1:9999", "", "", t.TempDir(), "auth-csrf", false)
	ts := httptest.NewServer(s.handler())
	defer ts.Close()

	// SetUserInfo persists and returns userSettings (required by main.js setUserAccountSettings).
	code, resp := postJSONRPC(t, ts.URL+servicePrefix+"/SetUserInfo", nil, map[string]any{
		"userSettings": map[string]any{"telemetryEnabled": false},
	})
	if code != 200 || resp["userSettings"] == nil {
		t.Fatalf("SetUserInfo failed: %d %v", code, resp)
	}
	us := resp["userSettings"].(map[string]any)
	if us["telemetryEnabled"] != false {
		t.Fatalf("expected telemetryEnabled=false, got %v", us)
	}

	// GetAuthStatus includes grantedScopes inside authResult and respects Logout.
	code, st := postJSONRPC(t, ts.URL+servicePrefix+"/GetAuthStatus", nil, map[string]any{})
	if code != 200 {
		t.Fatalf("GetAuthStatus failed: %d %v", code, st)
	}
	ar := st["authResult"].(map[string]any)
	if ar["hasValidAuth"] != true {
		t.Fatalf("expected hasValidAuth=true, got %v", ar)
	}
	scopes, ok := ar["grantedScopes"].([]any)
	if !ok || len(scopes) == 0 {
		t.Fatalf("expected non-empty grantedScopes, got %v", ar["grantedScopes"])
	}

	s.auth.Logout(nil)
	code, st2 := postJSONRPC(t, ts.URL+servicePrefix+"/GetAuthStatus", nil, map[string]any{})
	if code != 200 || st2["authResult"].(map[string]any)["hasValidAuth"] != false {
		t.Fatalf("expected hasValidAuth=false after Logout, got %d %v", code, st2)
	}
	code, _ = postJSONRPC(t, ts.URL+servicePrefix+"/GetHubOAuthAccessToken", nil, map[string]any{})
	if code != 401 {
		t.Fatalf("expected 401 for GetHubOAuthAccessToken after Logout, got %d", code)
	}
}

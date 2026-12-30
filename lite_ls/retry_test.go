package main

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestStreamChatOnceReturnsRetryableErrorOnSSEErrorEvent(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("data: {\"error\":{\"message\":\"connection reset by peer\",\"type\":\"upstream_error\"}}\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer srv.Close()

	pc := newProxyClient(srv.URL, "")
	_, _, _, err := pc.streamChatOnce(context.Background(), "gemini-4-hydrogen-low", []map[string]any{
		{"role": "user", "content": "hi"},
	}, nil, nil)
	if err == nil {
		t.Fatalf("expected error on SSE error chunk, got nil")
	}
	if !strings.Contains(err.Error(), "connection reset by peer") {
		t.Fatalf("unexpected error message: %v", err)
	}
	if !isRetryableStreamErr(err) {
		t.Fatalf("expected error %q to be retryable", err)
	}
}

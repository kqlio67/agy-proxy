package main

import (
	"context"
	"crypto/rand"
	"errors"
	"io"
	"net"
	"net/http"
	"strings"
	"sync"
	"time"
)

var (
	streamRetryMaxAttempts = 5
	streamRetryBaseDelay   = 1 * time.Second
	streamRetryMaxDelay    = 16 * time.Second
	streamIdleTimeout      = 60 * time.Second
	errStreamIdleTimeout   = errors.New("stream idle timeout: no data received from upstream")
)

// newStreamingHTTPClient creates an HTTP client suitable for long-running SSE
// generations: no hard cap on total request duration, while bounding dial, TLS
// handshake, and response-header wait times. Per-chunk hangs are handled by
// idleTimeoutReader.
func newStreamingHTTPClient() *http.Client {
	return &http.Client{
		Timeout: 0,
		Transport: &http.Transport{
			DialContext: (&net.Dialer{
				Timeout:   15 * time.Second,
				KeepAlive: 15 * time.Second,
			}).DialContext,
			TLSHandshakeTimeout:   15 * time.Second,
			ResponseHeaderTimeout: 60 * time.Second,
			IdleConnTimeout:       90 * time.Second,
			MaxIdleConns:          16,
		},
	}
}

func isRetryableStreamErr(err error) bool {
	if err == nil || errors.Is(err, context.Canceled) {
		return false
	}
	if errors.Is(err, errStreamIdleTimeout) ||
		errors.Is(err, context.DeadlineExceeded) ||
		errors.Is(err, io.EOF) ||
		errors.Is(err, io.ErrUnexpectedEOF) {
		return true
	}
	var ne net.Error
	if errors.As(err, &ne) {
		return true
	}
	if isRetryableSyscallErr(err) {
		return true
	}
	low := strings.ToLower(err.Error())
	for _, perm := range []string{"http 400", "http 401", "http 403", "http 404", "http 422", "is disabled"} {
		if strings.Contains(low, perm) {
			return false
		}
	}
	for _, trans := range []string{
		"connection reset",
		"connection refused",
		"broken pipe",
		"no such host",
		"network is unreachable",
		"i/o timeout",
		"tls handshake timeout",
		"unexpected eof",
		"eof",
		"upstream stream error",
		"stream error",
		"readtimeout",
		"timed out",
		"http 408",
		"http 429",
		"http 500",
		"http 502",
		"http 503",
		"http 504",
		"http 520",
		"http 522",
		"http 524",
	} {
		if strings.Contains(low, trans) {
			return true
		}
	}
	return false
}

func retryBackoffDelay(attempt int) time.Duration {
	if attempt < 1 {
		attempt = 1
	}
	delay := streamRetryBaseDelay
	for i := 1; i < attempt; i++ {
		if delay >= streamRetryMaxDelay {
			delay = streamRetryMaxDelay
			break
		}
		delay *= 2
	}
	if delay > streamRetryMaxDelay {
		delay = streamRetryMaxDelay
	}
	// Apply ±20% jitter using crypto/rand (zero external deps).
	var b [1]byte
	if _, err := rand.Read(b[:]); err == nil {
		// Map [0..255] -> [-0.20..+0.20]
		factor := 0.8 + (float64(b[0])/255.0)*0.4
		delay = time.Duration(float64(delay) * factor)
	}
	if delay < 0 {
		delay = 0
	}
	return delay
}

func waitWithContext(ctx context.Context, d time.Duration) error {
	if d <= 0 {
		return ctx.Err()
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-t.C:
		return nil
	}
}

type idleTimeoutReader struct {
	ctx  context.Context
	rc   io.ReadCloser
	idle time.Duration

	mu     sync.Mutex
	closed bool
}

func newIdleTimeoutReader(ctx context.Context, rc io.ReadCloser, idle time.Duration) io.ReadCloser {
	if rc == nil || idle <= 0 {
		return rc
	}
	return &idleTimeoutReader{
		ctx:  ctx,
		rc:   rc,
		idle: idle,
	}
}

func (r *idleTimeoutReader) Read(p []byte) (int, error) {
	timedOut := make(chan struct{})
	timer := time.AfterFunc(r.idle, func() {
		close(timedOut)
		r.mu.Lock()
		if !r.closed {
			r.closed = true
			_ = r.rc.Close()
		}
		r.mu.Unlock()
	})
	n, err := r.rc.Read(p)
	stopped := timer.Stop()
	if !stopped {
		select {
		case <-timedOut:
			if r.ctx != nil && r.ctx.Err() != nil {
				return n, r.ctx.Err()
			}
			return n, errStreamIdleTimeout
		default:
		}
	}
	return n, err
}

func (r *idleTimeoutReader) Close() error {
	r.mu.Lock()
	if r.closed {
		r.mu.Unlock()
		return nil
	}
	r.closed = true
	r.mu.Unlock()
	return r.rc.Close()
}

//go:build windows

package main

import (
	"errors"
	"os"
	"os/exec"
	"syscall"
)

const (
	wsaeConnRefused = syscall.Errno(10061)
	wsaeTimedOut    = syscall.Errno(10060)
)

func setProcessGroup(cmd *exec.Cmd) {}

func killProcessGroup(pid int, force bool) {
	if p, err := os.FindProcess(pid); err == nil {
		_ = p.Kill()
	}
}

func isRetryableSyscallErr(err error) bool {
	return errors.Is(err, syscall.WSAECONNRESET) ||
		errors.Is(err, wsaeConnRefused) ||
		errors.Is(err, wsaeTimedOut)
}

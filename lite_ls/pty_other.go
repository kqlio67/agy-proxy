//go:build !linux

package main

import (
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
)

func startShellProcess(cwd, title string, cols, rows int) (*ptySession, io.ReadCloser, error) {
	shell := os.Getenv("SHELL")
	args := []string{"-i"}
	if runtime.GOOS == "windows" {
		if shell == "" {
			shell = "cmd.exe"
		}
		args = nil
	} else {
		if shell == "" {
			shell = "/bin/sh"
		}
		if _, err := os.Stat(shell); err != nil {
			shell = "/bin/sh"
		}
	}
	cmd := exec.Command(shell, args...)
	cmd.Dir = cwd
	cmd.Env = append(os.Environ(), "TERM=xterm-256color", "COLORTERM=truecolor")
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return nil, nil, err
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		_ = stdin.Close()
		return nil, nil, err
	}
	cmd.Stderr = cmd.Stdout
	if err := cmd.Start(); err != nil {
		_ = stdin.Close()
		_ = stdout.Close()
		return nil, nil, err
	}
	if title == "" {
		title = filepath.Base(shell)
	}
	ps := &ptySession{
		id:          "term-" + randHex(4),
		title:       title,
		cwd:         cwd,
		stdinWriter: stdin,
		cmd:         cmd,
	}
	return ps, stdout, nil
}

func (ps *ptySession) resize(cols, rows int) {}

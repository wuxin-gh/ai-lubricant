//go:build !windows

package agent

import (
	"fmt"
	"os"
	"path/filepath"
	"syscall"
)

// tryPlatformLock takes an exclusive flock on the host lock file. The lock is
// advisory but kernel-held, so it is released automatically if the process dies —
// no stale-PID cleanup needed. Returns (release, held, err).
func tryPlatformLock() (func() error, bool, error) {
	path, err := LockPath()
	if err != nil {
		return nil, false, err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return nil, false, fmt.Errorf("create state dir: %w", err)
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, false, fmt.Errorf("open host lock: %w", err)
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		f.Close()
		if err == syscall.EWOULDBLOCK || err == syscall.EAGAIN {
			return nil, false, nil // another node holds it
		}
		return nil, false, fmt.Errorf("lock host lock: %w", err)
	}
	release := func() error {
		_ = syscall.Flock(int(f.Fd()), syscall.LOCK_UN)
		return f.Close()
	}
	return release, true, nil
}

// stopProcess asks the old node to exit gracefully so it can quiesce sessions.
func stopProcess(pid int) error {
	proc, err := os.FindProcess(pid)
	if err != nil {
		return err
	}
	return proc.Signal(syscall.SIGTERM)
}

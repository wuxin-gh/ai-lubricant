//go:build windows

package agent

import (
	"fmt"
	"os"
	"path/filepath"

	"golang.org/x/sys/windows"
)

// tryPlatformLock takes an exclusive, OS-held lock by opening the lock file with
// no share mode. Windows releases the handle when the process dies, so a crashed
// node never leaves a stale lock behind. Returns (release, held, err).
func tryPlatformLock() (func() error, bool, error) {
	path, err := LockPath()
	if err != nil {
		return nil, false, err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return nil, false, fmt.Errorf("create state dir: %w", err)
	}
	p, err := windows.UTF16PtrFromString(path)
	if err != nil {
		return nil, false, err
	}
	handle, err := windows.CreateFile(
		p,
		windows.GENERIC_READ|windows.GENERIC_WRITE,
		0, // no sharing: a second opener fails with ERROR_SHARING_VIOLATION
		nil,
		windows.OPEN_ALWAYS,
		windows.FILE_ATTRIBUTE_NORMAL,
		0,
	)
	if err != nil {
		if err == windows.ERROR_SHARING_VIOLATION || err == windows.ERROR_LOCK_VIOLATION || err == windows.ERROR_ACCESS_DENIED {
			return nil, false, nil // another node holds it
		}
		return nil, false, fmt.Errorf("open host lock: %w", err)
	}
	release := func() error { return windows.CloseHandle(handle) }
	return release, true, nil
}

// stopProcess terminates the old node. Windows has no SIGTERM for another
// process, so we open just the rights needed and terminate it.
func stopProcess(pid int) error {
	handle, err := windows.OpenProcess(windows.PROCESS_TERMINATE|windows.SYNCHRONIZE, false, uint32(pid))
	if err != nil {
		return fmt.Errorf("open process %d: %w", pid, err)
	}
	defer windows.CloseHandle(handle)
	if err := windows.TerminateProcess(handle, 0); err != nil {
		return fmt.Errorf("terminate process %d: %w", pid, err)
	}
	_, _ = windows.WaitForSingleObject(handle, 10_000)
	return nil
}

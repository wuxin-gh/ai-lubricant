//go:build darwin

package main

// macOS：launchd 用户级 agent，RunAtLoad + KeepAlive（系统负责保活，不自己守护进程）。

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
)

const launchdLabel = "dev.marvis.exec"

func plistPath() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(home, "Library", "LaunchAgents", launchdLabel+".plist"), nil
}

func serviceInstall(exe string, boot bool) (string, error) {
	path, err := plistPath()
	if err != nil {
		return "", err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return "", err
	}
	logPath, _ := logDir()
	plist := `<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>dev.marvis.exec</string>
  <key>ProgramArguments</key><array>
    <string>EXE_PATH</string>
    <string>run</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>LOG_PATH/out.log</string>
  <key>StandardErrorPath</key><string>LOG_PATH/err.log</string>
</dict></plist>
`
	plist = replaceAll(plist, "EXE_PATH", exe)
	plist = replaceAll(plist, "LOG_PATH", logPath)
	if err := os.WriteFile(path, []byte(plist), 0o644); err != nil {
		return "", err
	}
	_ = exec.Command("launchctl", "unload", path).Run()
	if out, err := exec.Command("launchctl", "load", path).CombinedOutput(); err != nil {
		return "", fmt.Errorf("launchctl load 失败: %v: %s", err, string(out))
	}
	return path, nil
}

func serviceUninstall() error {
	path, err := plistPath()
	if err != nil {
		return err
	}
	_ = exec.Command("launchctl", "unload", path).Run()
	if err := os.Remove(path); err != nil && !os.IsNotExist(err) {
		return err
	}
	return nil
}

func serviceStart() error {
	path, err := plistPath()
	if err != nil {
		return err
	}
	if _, err := os.Stat(path); err != nil {
		return fmt.Errorf("还没安装服务：先执行 marvis-exec install")
	}
	out, err := exec.Command("launchctl", "load", path).CombinedOutput()
	if err != nil {
		return fmt.Errorf("launchctl load 失败: %v: %s", err, string(out))
	}
	return nil
}

func serviceStop() error {
	path, err := plistPath()
	if err != nil {
		return err
	}
	out, err := exec.Command("launchctl", "unload", path).CombinedOutput()
	if err != nil {
		return fmt.Errorf("launchctl unload 失败: %v: %s", err, string(out))
	}
	return nil
}

func serviceStatus() (bool, string) {
	out, err := exec.Command("launchctl", "list").Output()
	if err != nil {
		return false, "launchctl 不可用"
	}
	for _, line := range splitLines(string(out)) {
		if len(line) > 0 && containsStr(line, launchdLabel) {
			return true, "launchd: " + line
		}
	}
	return false, "launchd: 未运行"
}


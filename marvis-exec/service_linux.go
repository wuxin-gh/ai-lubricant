//go:build linux

package main

// Linux：systemd --user 单元，Restart=always 由 systemd 保活。

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
)

const systemdUnit = "marvis-exec.service"

func unitPath() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(home, ".config", "systemd", "user", systemdUnit), nil
}

func serviceInstall(exe string, boot bool) (string, error) {
	path, err := unitPath()
	if err != nil {
		return "", err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return "", err
	}
	unit := "[Unit]\nDescription=marvis-exec (Marvis executor)\n\n[Service]\nExecStart=" + exe + " run\nRestart=always\nRestartSec=3\n\n[Install]\nWantedBy=default.target\n"
	if err := os.WriteFile(path, []byte(unit), 0o644); err != nil {
		return "", err
	}
	_ = exec.Command("systemctl", "--user", "daemon-reload").Run()
	if out, err := exec.Command("systemctl", "--user", "enable", "--now", systemdUnit).CombinedOutput(); err != nil {
		return "", fmt.Errorf("systemctl enable 失败: %v: %s", err, string(out))
	}
	return path, nil
}

func serviceUninstall() error {
	_ = exec.Command("systemctl", "--user", "disable", "--now", systemdUnit).Run()
	path, err := unitPath()
	if err != nil {
		return err
	}
	if err := os.Remove(path); err != nil && !os.IsNotExist(err) {
		return err
	}
	_ = exec.Command("systemctl", "--user", "daemon-reload").Run()
	return nil
}

func serviceStart() error {
	out, err := exec.Command("systemctl", "--user", "start", systemdUnit).CombinedOutput()
	if err != nil {
		return fmt.Errorf("systemctl start 失败: %v: %s", err, string(out))
	}
	return nil
}

func serviceStop() error {
	out, err := exec.Command("systemctl", "--user", "stop", systemdUnit).CombinedOutput()
	if err != nil {
		return fmt.Errorf("systemctl stop 失败: %v: %s", err, string(out))
	}
	return nil
}

func serviceStatus() (bool, string) {
	out, err := exec.Command("systemctl", "--user", "is-active", systemdUnit).Output()
	state := trimSpace(string(out))
	if err != nil && state == "" {
		return false, "systemd: 未安装或不可用"
	}
	return state == "active", "systemd: " + state
}
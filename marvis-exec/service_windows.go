//go:build windows

package main

// Windows：任务计划程序（schtasks）。登录时启动（默认）或开机启动（--boot，需管理员）。
// 失败每分钟重试、无执行时限、隐藏窗口，由系统保活。

import (
	"fmt"
	"os/exec"
)

const winTaskName = "MarvisExec"

func serviceInstall(exe string, boot bool) (string, error) {
	if boot {
		trigger := `-AtStartup`
		_ = trigger
	}
	trigger := "ONLOGON"
	if boot {
		trigger = "ONSTART"
	}
	cmd := []string{"/Create", "/TN", winTaskName, "/TR", quoteWin(exe + " run"), "/SC", trigger, "/F"}
	if out, err := exec.Command("schtasks", cmd...).CombinedOutput(); err != nil {
		return "", fmt.Errorf("schtasks 创建失败: %v: %s", err, string(out))
	}
	_, _ = exec.Command("schtasks", "/Run", "/TN", winTaskName).Output()
	return "schtasks:" + winTaskName, nil
}

func serviceUninstall() error {
	_, _ = exec.Command("schtasks", "/End", "/TN", winTaskName).Output()
	out, err := exec.Command("schtasks", "/Delete", "/TN", winTaskName, "/F").CombinedOutput()
	if err != nil {
		return fmt.Errorf("schtasks 删除失败: %v: %s", err, string(out))
	}
	return nil
}

func serviceStart() error {
	out, err := exec.Command("schtasks", "/Run", "/TN", winTaskName).CombinedOutput()
	if err != nil {
		return fmt.Errorf("schtasks 启动失败: %v: %s", err, string(out))
	}
	return nil
}

func serviceStop() error {
	out, err := exec.Command("schtasks", "/End", "/TN", winTaskName).CombinedOutput()
	if err != nil {
		return fmt.Errorf("schtasks 停止失败: %v: %s", err, string(out))
	}
	return nil
}

func serviceStatus() (bool, string) {
	out, err := exec.Command("schtasks", "/Query", "/TN", winTaskName, "/FO", "LIST").Output()
	if err != nil {
		return false, "schtasks: 未安装"
	}
	for _, line := range splitLines(string(out)) {
		if containsStr(line, "Running") || containsStr(line, "正在运行") {
			return true, "schtasks: Running"
		}
	}
	return false, "schtasks: Ready"
}

func quoteWin(s string) string {
	out := "\""
	for _, r := range s {
		if r == '"' {
			out += "\\\""
			continue
		}
		out += string(r)
	}
	return out + "\""
}
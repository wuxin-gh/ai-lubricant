package main

// macOS 钥匙串免授权：把「Marvis Safe Storage」条目的 ACL 分区列表加上 apple-tool。
//
// 为什么必须做：执行器读客户端登录态要解密 Chromium v10 cookie，密钥在登录钥匙串里。
// 每次用 /usr/bin/security 取值，系统都会弹一次授权框问用户「允许吗」。
// 平台是自动轮询的，用户被弹几十次（2026-12-09 实报）。
//
// 加了 apple-tool 分区后，Apple 签名的 /usr/bin/security 属于可信工具，
// 读取不再询问——而且这个授权跟执行器二进制的签名无关，以后重编也不会失效。
//
// 这条命令本身需要用户输一次登录密码（macOS 强制），所以放在安装流程里做，
// 而不是等第一次导入时才弹框。

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"runtime"
	"strings"
	"time"
)

const (
	keychainService = "Marvis Safe Storage"
	keychainAccount = "Marvis Key"
)

func cmdKeychainTrust() int {
	if runtime.GOOS != "darwin" {
		fmt.Println("非 macOS，无需处理钥匙串（跳过）")
		return 0
	}

	// 1) 条目不存在 = 客户端还没登录过，没什么可授权的
	if !keychainItemExists() {
		fmt.Printf("未找到钥匙串条目「%s」：客户端还没登录过，等登录后再执行本命令即可\n", keychainService)
		return 0
	}

	// 2) 已经能免授权读到 → 直接成功（幂等，重复执行不弹框）
	if keychainReadable() {
		fmt.Println("钥匙串已可免授权读取（无需再授权）")
		return 0
	}

	// 3) 加 apple-tool 分区
	fmt.Printf("正在给「%s」加免授权分区（会要求输入一次登录密码）…\n", keychainService)
	cmd := exec.Command("security", "set-generic-password-partition-list",
		"-S", "apple-tool:,apple:",
		"-a", keychainAccount,
		"-s", keychainService,
		"-k", "")
	// -k 空值让 security 自己提示密码；把 stdin/stdout/stderr 都接到终端
	cmd.Stdin = os.Stdin
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	if err := cmd.Run(); err != nil {
		fmt.Fprintf(os.Stderr, "授权失败：%v\n", err)
		fmt.Fprintln(os.Stderr, "可以稍后手动执行：")
		fmt.Fprintf(os.Stderr, "  security set-generic-password-partition-list -S apple-tool:,apple: -s \"%s\"\n", keychainService)
		return 1
	}

	// 4) 复验
	if keychainReadable() {
		fmt.Println("完成：以后读取客户端登录态不会再弹授权框")
		return 0
	}
	fmt.Fprintln(os.Stderr, "授权命令已执行，但仍无法免授权读取；请手动确认条目权限")
	return 1
}

// keychainItemExists 只查元数据，不取值（取值会弹框）。
func keychainItemExists() bool {
	cmd := exec.Command("security", "find-generic-password",
		"-a", keychainAccount, "-s", keychainService)
	out, err := cmd.CombinedOutput()
	if err != nil {
		return false
	}
	return strings.Contains(string(out), keychainService)
}

// keychainReadable 试探能否免授权读取。带 6 秒超时：
// 一旦需要交互，security 会挂住（等用户点弹框），我们不等它，直接判定为不可读。
func keychainReadable() bool {
	ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "security", "find-generic-password",
		"-a", keychainAccount, "-s", keychainService, "-w")
	// 关键：把 stdin 关掉，避免 security 在非交互环境里等待输入而永久挂起
	cmd.Stdin = nil
	out, err := cmd.Output()
	if err != nil {
		return false
	}
	return len(strings.TrimSpace(string(out))) > 0
}

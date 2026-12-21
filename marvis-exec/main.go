package main

// marvis-exec：Marvis 执行器（登录导入 / 出票 / 出站）。
//
// 生命周期与节点程序同一套手感：配置存一次，之后所有命令不带参数；
// 进程由系统服务（launchd / systemd / 计划任务）保活，程序自己不做守护。
//
//	marvis-exec config --server wss://host --id <exec_id> [--name mac-mini]
//	marvis-exec install [--boot]
//	marvis-exec start | stop | restart | status | logs | uninstall | version | run

import (
	"flag"
	"fmt"
	"os"
)

const version = "0.1.0"

func main() {
	args := os.Args[1:]
	if len(args) == 0 {
		printHelp()
		return
	}
	switch args[0] {
	case "config":
		os.Exit(cmdConfig(args[1:]))
	case "install":
		os.Exit(cmdInstall(args[1:]))
	case "uninstall":
		os.Exit(cmdUninstall())
	case "start":
		os.Exit(cmdStart())
	case "stop":
		os.Exit(cmdStop())
	case "restart":
		os.Exit(cmdRestart())
	case "status":
		os.Exit(cmdStatus())
	case "logs":
		os.Exit(cmdLogs(args[1:]))
	case "keychain-trust":
		os.Exit(cmdKeychainTrust())
	case "run":
		os.Exit(cmdRun(args[1:]))
	case "version", "-v", "--version":
		fmt.Println(version)
	case "help", "-h", "--help":
		printHelp()
	default:
		fmt.Fprintf(os.Stderr, "未知命令: %s\n\n", args[0])
		printHelp()
		os.Exit(2)
	}
}

func printHelp() {
	fmt.Println("marvis-exec — Marvis 执行器")
	fmt.Println()
	fmt.Println("用法:")
	fmt.Println("  marvis-exec config --server <平台地址> --id <exec_id> --secret <密钥> [--name <名称>]   写配置（一次）")
	fmt.Println("  marvis-exec config                         查看当前配置")
	fmt.Println("  marvis-exec install [--boot]               注册自启动（launchd / systemd --user / 计划任务）")
	fmt.Println("  marvis-exec uninstall                      移除自启动")
	fmt.Println("  marvis-exec start                          启动服务")
	fmt.Println("  marvis-exec stop                           停止服务")
	fmt.Println("  marvis-exec restart                        重启服务")
	fmt.Println("  marvis-exec status                         查看配置与运行状态")
	fmt.Println("  marvis-exec keychain-trust                 免授权读取客户端钥匙串（装一次即可）")
	fmt.Println("  marvis-exec logs [-n 50]                   查看日志尾部")
	fmt.Println("  marvis-exec run                            前台运行（服务单元调用的就是它）")
	fmt.Println("  marvis-exec version                        版本")
}

func cmdConfig(args []string) int {
	fs := flag.NewFlagSet("config", flag.ExitOnError)
	server := fs.String("server", "", "平台地址，如 wss://llm.example.com")
	id := fs.String("id", "", "执行器 id（平台「添加执行器」生成）")
	secret := fs.String("secret", "", "执行器密钥（同一次创建时给出）")
	name := fs.String("name", "", "节点显示名（可选）")
	_ = fs.Parse(args)
	cfg, err := LoadConfig()
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	if *server == "" && *id == "" && *name == "" && *secret == "" {
		fmt.Printf("config : %s\n", mustConfigPath())
		fmt.Printf("server : %s\n", orEmpty(cfg.Server))
		fmt.Printf("id     : %s\n", orEmpty(cfg.ID))
		fmt.Printf("secret : %s\n", maskSecret(cfg.Secret))
		fmt.Printf("name   : %s\n", orEmpty(cfg.Name))
		return 0
	}
	if *server != "" {
		cfg.Server = *server
	}
	if *secret != "" {
		cfg.Secret = *secret
	}
	if *id != "" {
		cfg.ID = *id
	}
	if *name != "" {
		cfg.Name = *name
	}
	path, err := SaveConfig(cfg)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	fmt.Printf("已写入 %s\n", path)
	fmt.Printf("server : %s\n", cfg.Server)
	fmt.Printf("id     : %s\n", cfg.ID)
	if cfg.Name != "" {
		fmt.Printf("name   : %s\n", cfg.Name)
	}
	return 0
}

func cmdInstall(args []string) int {
	fs := flag.NewFlagSet("install", flag.ExitOnError)
	boot := fs.Bool("boot", false, "开机启动（Windows 需要管理员）")
	_ = fs.Parse(args)
	cfg, err := LoadConfig()
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	if err := cfg.Ready(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	exe, err := exePath()
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	path, err := serviceInstall(exe, *boot)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	fmt.Printf("已安装服务: %s\n", path)
	fmt.Printf("程序      : %s\n", exe)
	fmt.Printf("server    : %s\n", cfg.Server)
	fmt.Printf("id        : %s\n", cfg.ID)
	fmt.Printf("secret    : %s\n", maskSecret(cfg.Secret))
	fmt.Println("之后直接: marvis-exec status | start | stop | restart | logs")
	return 0
}

func cmdUninstall() int {
	if err := serviceUninstall(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	fmt.Println("已移除自启动")
	return 0
}

func cmdStart() int {
	if err := serviceStart(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	fmt.Println("已启动")
	return 0
}

func cmdStop() int {
	if err := serviceStop(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	fmt.Println("已停止")
	return 0
}

func cmdRestart() int {
	_ = serviceStop()
	if err := serviceStart(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	fmt.Println("已重启")
	return 0
}

func cmdStatus() int {
	cfg, err := LoadConfig()
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	running, detail := serviceStatus()
	fmt.Printf("config  : %s\n", mustConfigPath())
	fmt.Printf("server  : %s\n", orEmpty(cfg.Server))
	fmt.Printf("id      : %s\n", orEmpty(cfg.ID))
	fmt.Printf("secret  : %s\n", maskSecret(cfg.Secret))
	fmt.Printf("name    : %s\n", orEmpty(cfg.Name))
	fmt.Printf("running : %v (%s)\n", running, detail)
	fmt.Printf("platform: %s  version: %s\n", platformName(), version)
	return 0
}

func cmdLogs(args []string) int {
	fs := flag.NewFlagSet("logs", flag.ExitOnError)
	n := fs.Int("n", 50, "显示最后 n 行")
	_ = fs.Parse(args)
	if err := tailLogs(*n); err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	return 0
}

func cmdRun(args []string) int {
	cfg, err := LoadConfig()
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	if err := cfg.Ready(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	stop, err := initLogging()
	if err == nil {
		defer stop()
	}
	return runAgent(cfg)
}

func mustConfigPath() string {
	p, err := configPath()
	if err != nil {
		return "?"
	}
	return p
}

func orEmpty(s string) string {
	if s == "" {
		return "(未配置)"
	}
	return s
}
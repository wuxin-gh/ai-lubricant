package main

// 日志：按天切分写 <state>/logs/marvis-exec-YYYYMMDD.log；日志同时写 stdout（前台运行时可见）。
// 服务模式下 stdout 被 launchd/systemd 丢弃，磁盘日志是唯一现场。

import (
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sync"
	"time"
)

type dailyWriter struct {
	mu   sync.Mutex
	file *os.File
	day  string
}

func newDailyWriter() (*dailyWriter, error) {
	dir, err := logDir()
	if err != nil {
		return nil, err
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, err
	}
	w := &dailyWriter{}
	if err := w.open(filepath.Join(dir, "marvis-exec-"+time.Now().Format("20060102")+".log")); err != nil {
		return nil, err
	}
	return w, nil
}

func (w *dailyWriter) open(path string) error {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		return err
	}
	if w.file != nil {
		_ = w.file.Close()
	}
	w.file = f
	w.day = time.Now().Format("20060102")
	return nil
}

func (w *dailyWriter) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if d := time.Now().Format("20060102"); d != w.day {
		dir, _ := logDir()
		_ = w.open(filepath.Join(dir, "marvis-exec-"+d+".log"))
	}
	return w.file.Write(p)
}

func (w *dailyWriter) Close() error {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.file != nil {
		return w.file.Close()
	}
	return nil
}

var logger = func() io.Writer { return os.Stdout }()

// initLogging 把日志同时写磁盘与 stdout。
func initLogging() (func(), error) {
	w, err := newDailyWriter()
	if err != nil {
		return func() {}, err
	}
	logger = io.MultiWriter(os.Stdout, w)
	return func() { _ = w.Close() }, nil
}

func logf(format string, args ...any) {
	fmt.Fprintf(logger, time.Now().Format("2006-01-02 15:04:05")+" "+format+"\n", args...)
}

// tailLogs 打印最近 n 行（跨天日志按文件名倒序拼）。
func tailLogs(n int) error {
	dir, err := logDir()
	if err != nil {
		return err
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return fmt.Errorf("还没有日志（服务未启动过？）")
	}
	var files []string
	for _, e := range entries {
		if !e.IsDir() {
			files = append(files, filepath.Join(dir, e.Name()))
		}
	}
	if len(files) == 0 {
		return fmt.Errorf("还没有日志（服务未启动过？）")
	}
	last := files[len(files)-1]
	raw, err := os.ReadFile(last)
	if err != nil {
		return err
	}
	lines := splitLines(string(raw))
	if len(lines) > n {
		lines = lines[len(lines)-n:]
	}
	for _, l := range lines {
		fmt.Println(l)
	}
	return nil
}

func splitLines(s string) []string {
	var out []string
	cur := ""
	for _, r := range s {
		if r == 0x0a {
			out = append(out, cur)
			cur = ""
			continue
		}
		cur += string(r)
	}
	if cur != "" {
		out = append(out, cur)
	}
	return out
}
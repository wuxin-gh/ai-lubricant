package main

// 配置读写：与节点程序同一套思路——一次 config 落盘，之后所有命令不带参数。
// 文件在 ~/.marvis-exec/config.json（0600），内容是扁平 kv，避免结构体 tag 带来的迁移负担。

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
)

const stateDirName = ".marvis-exec"

func stateDir() (string, error) {
	if v := os.Getenv("MARVIS_EXEC_HOME"); v != "" {
		return v, nil
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(home, stateDirName), nil
}

func configPath() (string, error) {
	dir, err := stateDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(dir, "config.json"), nil
}

func logDir() (string, error) {
	dir, err := stateDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(dir, "logs"), nil
}

type Config struct {
	Server string `json:"server"`
	ID     string `json:"id"`
	Secret string `json:"secret,omitempty"`
	Name   string `json:"name,omitempty"`
}

func LoadConfig() (*Config, error) {
	path, err := configPath()
	if err != nil {
		return nil, err
	}
	raw, err := os.ReadFile(path)
	if os.IsNotExist(err) {
		return &Config{}, nil
	}
	if err != nil {
		return nil, err
	}
	var cfg Config
	if err := json.Unmarshal(raw, &cfg); err != nil {
		return nil, fmt.Errorf("解析 %s 失败: %w", path, err)
	}
	return &cfg, nil
}

func SaveConfig(cfg *Config) (string, error) {
	path, err := configPath()
	if err != nil {
		return "", err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return "", err
	}
	raw, err := json.MarshalIndent(cfg, "", "  ")
	if err != nil {
		return "", err
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, append(raw, 0x0a), 0o600); err != nil {
		return "", err
	}
	if err := os.Rename(tmp, path); err != nil {
		return "", err
	}
	return path, nil
}

// Ready 判断配置是否够启动：server + id 必填。
func (c *Config) Ready() error {
	if c == nil || c.Server == "" || c.ID == "" || c.Secret == "" {
		return fmt.Errorf("未配置：先执行 marvis-exec config --server <平台地址> --id <exec_id> --secret <密钥>")
	}
	return nil
}
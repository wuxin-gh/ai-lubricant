package main

// 常驻运行体：连平台 WS → hello → 收 task → 执行 → 回 result/chunk。
// 连接断开由外层重试（指数退避），进程保活交给系统服务。

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"
)

type frame struct {
	Type     string          `json:"type"`
	TaskID   string          `json:"task_id,omitempty"`
	Action   string          `json:"action,omitempty"`
	Payload  json.RawMessage `json:"payload,omitempty"`
	OK       *bool           `json:"ok,omitempty"`
	Data     any             `json:"data,omitempty"`
	Code     string          `json:"code,omitempty"`
	Message  string          `json:"message,omitempty"`

	TS       int64           `json:"ts,omitempty"`
	HelloID  string          `json:"exec_id,omitempty"`
	Version  string          `json:"version,omitempty"`
	Platform string          `json:"platform,omitempty"`
	Name     string          `json:"name,omitempty"`
	Caps     any             `json:"capabilities,omitempty"`
	Heartbeat int            `json:"heartbeat_interval_s,omitempty"`
}

func wsURL(cfg *Config) string {
	s := strings.TrimRight(cfg.Server, "/")
	if !strings.HasPrefix(s, "ws://") && !strings.HasPrefix(s, "wss://") {
		s = "wss://" + strings.TrimPrefix(strings.TrimPrefix(s, "https://"), "http://")
	}
	return s + "/marvis-exec/ws?id=" + cfg.ID + "&secret=" + cfg.Secret
}

func pingFrame(kind string) string {
	return fmt.Sprintf(`{"type":"%s","ts":%d}`, kind, time.Now().Unix())
}

func runAgent(cfg *Config) int {
	backoff := 2
	for {
		if err := runSession(cfg); err != nil {
			logf("连接结束: %v（%ds 后重连）", err, backoff)
		}
		time.Sleep(time.Duration(backoff) * time.Second)
		if backoff < 60 {
			backoff *= 2
		}
	}
}

func runAgentOnce(cfg *Config) {
	_ = runSession(cfg)
}

func runSession(cfg *Config) error {
	conn, err := wsDial(wsURL(cfg), nil, 15)
	if err != nil {
		return err
	}
	defer conn.Close()
	logf("已连接 %s", wsURL(cfg))
	hello := map[string]any{
		"type":     "hello",
		"exec_id":  cfg.ID,
		"name":     cfg.Name,
		"version":  version,
		"platform": platformName(),
		"capabilities": map[string]any{
			"actions":   []string{"status", "import", "models", "chat", "mint"},
			"streaming": true,
		},
	}
	b, _ := json.Marshal(hello)
	if err := conn.WriteText(string(b)); err != nil {
		return err
	}
	lastPing := time.Now()
	for {
		msg, err := conn.ReadMessage()
		if err != nil {
			return err
		}
		var f frame
		if json.Unmarshal([]byte(msg), &f) != nil {
			continue
		}
		switch f.Type {
		case "ping":
			_ = conn.WriteText(pingFrame("pong"))
		case "hello_ok":
			if f.Heartbeat > 0 {
				_ = f.Heartbeat
			}
			logf("握手成功 exec_id=%s", f.HelloID)
		case "task":
			handleTask(conn, &f)
		}
		if time.Since(lastPing) > 25*time.Second {
			_ = conn.WriteText(pingFrame("ping"))
			lastPing = time.Now()
		}
	}
}

func sendResult(conn *wsConn, taskID string, ok bool, data any, code, msg string) {
	f := map[string]any{"type": "result", "task_id": taskID, "ok": ok}
	if ok {
		f["data"] = data
	} else {
		f["code"] = code
		f["message"] = msg
	}
	b, _ := json.Marshal(f)
	_ = conn.WriteText(string(b))
}

func handleTask(conn *wsConn, f *frame) {
	switch f.Action {
	case "status":
		sendResult(conn, f.TaskID, true, statusPayload(), "", "")
	case "models":
		sendResult(conn, f.TaskID, true, modelsPayload(), "", "")
	case "mint":
		uskey, err := mintUskey(f.Payload)
		if err != nil {
			sendResult(conn, f.TaskID, false, nil, "MINT_FAILED", err.Error())
			return
		}
		sendResult(conn, f.TaskID, true, map[string]any{"uskey": uskey}, "", "")
	case "import":
		creds, err := importCreds()
		if err != nil {
			sendResult(conn, f.TaskID, false, nil, "IMPORT_FAILED", err.Error())
			return
		}
		sendResult(conn, f.TaskID, true, creds, "", "")
	case "chat":
		runChat(conn, f)
	default:
		sendResult(conn, f.TaskID, false, nil, "UNKNOWN_ACTION", "未支持的动作: "+f.Action)
	}
}

// statusPayload 只做**不碰钥匙串**的探测。
//
// 早先这里直接调 importCreds()，于是每问一次状态就读一次钥匙串：
// 平台每 5 秒轮询一次 status，用户就被弹一次授权框——几十次弹框全是这么来的。
// 现在只看文件系统（客户端装没装、Cookies 文件在不在），登录态由 import 那一步
// 真正取凭据时才知道；状态查询保持零副作用。
func statusPayload() map[string]any {
	installed := clientInstalled()
	// Cookies 文件存在 = 客户端登录过（首次登录后才会生成），不读内容、不解密
	cookiesAt := cookieFileHint()
	return map[string]any{
		"installed":  installed,
		"running":    true,
		"logged_in":  installed && cookiesAt != "", // 仅表示"看起来登录过"，权威判断在 import
		"openid":     "",                           // 不为了填这个字段去读钥匙串
		"cookies_at": cookiesAt,
		"platform":   runtime.GOOS,
		"version":    version,
		"backends":   []string{"node"},
	}
}

// cookieFileHint 返回客户端 Cookies 文件路径（存在时），纯文件系统操作。
func cookieFileHint() string {
	if runtime.GOOS != "darwin" {
		return ""
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	p := filepath.Join(home, "Library/Application Support/com.tencent.mac.marvis/Cookies")
	if st, err := os.Stat(p); err == nil && st.Size() > 0 {
		return p
	}
	return ""
}

func clientInstalled() bool {
	if runtime.GOOS != "darwin" {
		return true
	}
	_, err := os.Stat("/Applications/Marvis.app")
	return err == nil
}

// nodeBin 找本机 Node：环境变量 > PATH > 客户端自带。
func nodeBin() string {
	if v := os.Getenv("MARVIS_NODE"); v != "" {
		return v
	}
	if p, err := exec.LookPath("node"); err == nil {
		return p
	}
	for _, p := range []string{"/opt/homebrew/bin/node", "/usr/local/bin/node", "/usr/bin/node"} {
		if _, err := os.Stat(p); err == nil {
			return p
		}
	}
	return ""
}

// beaconEnv 返回运行 node 脚本时需要注入的动态链接器环境变量。
// 只在 macOS 且客户端已安装时才有内容，其他平台返回 nil。
func beaconEnv() []string {
	if runtime.GOOS != "darwin" {
		return nil
	}
	app := "/Applications/Marvis.app/Contents"
	if _, err := os.Stat(app + "/Frameworks"); err != nil {
		return nil
	}
	return []string{"DYLD_FRAMEWORK_PATH=" + app + "/Frameworks"}
}

func beaconModule() string {
	if v := os.Getenv("MARVIS_BEACON_MODULE"); v != "" {
		return v
	}
	cands := []string{
		"/Applications/Marvis.app/Contents/Resources/native/beacon/beacon_napi.node",
	}
	for _, p := range cands {
		if _, err := os.Stat(p); err == nil {
			return p
		}
	}
	return ""
}

func runNodeScript(script string, args []string, timeout time.Duration) (string, error) {
	node := nodeBin()
	if node == "" {
		return "", fmt.Errorf("找不到 node（设置 MARVIS_NODE 或安装 Node.js）")
	}
	dir, err := stateDir()
	if err != nil {
		return "", err
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return "", err
	}
	path := filepath.Join(dir, "runner.js")
	if err := os.WriteFile(path, []byte(script), 0o600); err != nil {
		return "", err
	}
	cmd := exec.Command(node, append([]string{path}, args...)...)
	// macOS：beacon_napi.node 用 @rpath 引用 BeaconAPI_Base.framework，
	// 但那个 framework 在 Marvis.app/Contents/Frameworks 下，而 @executable_path
	// 指向的是 node 自己，rpath 解析不到 → dlopen 失败：
	//   Library not loaded: @rpath/BeaconAPI_Base.framework/... Reason: tried: ... (no such file)
	// （2026-12-09 实报，出票直接 exit 3）。注入 DYLD_FRAMEWORK_PATH 让动态链接器能查到。
	// 用户已有的 DYLD_FRAMEWORK_PATH 保留，追加而不是覆盖。
	if env := beaconEnv(); len(env) > 0 {
		cmd.Env = append(os.Environ(), env...)
	}
	var out strings.Builder
	cmd.Stdout = &out
	var errBuf strings.Builder
	cmd.Stderr = &errBuf
	done := make(chan error, 1)
	if err := cmd.Start(); err != nil {
		return "", err
	}
	go func() { done <- cmd.Wait() }()
	select {
	case <-time.After(timeout):
		_ = cmd.Process.Kill()
		return "", fmt.Errorf("node 脚本超时")
	case err := <-done:
		if err != nil {
			return "", fmt.Errorf("%v: %s", err, trimSpace(errBuf.String()))
		}
		return out.String(), nil
	}
}

func mintUskey(payload json.RawMessage) (string, error) {
	var p struct {
		BusInfo  string `json:"bus_info"`
		GUID     string `json:"guid"`
		Qimei36  string `json:"qimei36"`
	}
	if err := json.Unmarshal(payload, &p); err != nil {
		return "", err
	}
	if p.BusInfo == "" {
		return "", fmt.Errorf("缺少 bus_info")
	}
	mod := beaconModule()
	if mod == "" {
		return "", fmt.Errorf("找不到客户端的 beacon_napi.node")
	}
	out, err := runNodeScript(mintScript, []string{mod, "0WIN06Y06DKV1IUQ", "1.60.3400.35", "marvis", p.BusInfo}, 25*time.Second)
	if err != nil {
		return "", err
	}
	return trimSpace(out), nil
}

// importCreds 读客户端登录态。**带缓存**——这是关键。
//
// 读凭据要过 macOS 钥匙串（"Marvis Safe Storage"），系统会对每个"新程序"弹一次
// 授权框。平台轮询 / 用户反复点「重试」都会重复触发，用户就被弹几十次。
// 现实约束：Cookie 文件没变时，凭据不可能变，所以按 Cookies 的 mtime+size 缓存，
// 命中就直接返回，一次都不碰钥匙串。
const importCacheTTL = 10 * time.Minute

type importCache struct {
	CookiesMtime int64          `json:"cookies_mtime"`
	CookiesSize  int64          `json:"cookies_size"`
	FetchedAt    int64          `json:"fetched_at"`
	Creds        map[string]any `json:"creds"`
}

func importCachePath() string {
	dir, err := stateDir()
	if err != nil {
		return ""
	}
	return filepath.Join(dir, "import-cache.json")
}

// cookiesFingerprint 返回 Cookie 文件的 mtime/size；取不到就是 0/0（此时不缓存）。
func cookiesFingerprint() (int64, int64) {
	p := cookieFileHint()
	if p == "" {
		return 0, 0
	}
	st, err := os.Stat(p)
	if err != nil {
		return 0, 0
	}
	return st.ModTime().UnixNano(), st.Size()
}

func loadImportCache() *importCache {
	path := importCachePath()
	if path == "" {
		return nil
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var c importCache
	if err := json.Unmarshal(b, &c); err != nil {
		return nil
	}
	return &c
}

func saveImportCache(creds map[string]any) {
	path := importCachePath()
	if path == "" {
		return
	}
	mt, sz := cookiesFingerprint()
	c := importCache{CookiesMtime: mt, CookiesSize: sz,
		FetchedAt: time.Now().Unix(), Creds: creds}
	b, err := json.Marshal(c)
	if err != nil {
		return
	}
	_ = os.MkdirAll(filepath.Dir(path), 0o700)
	// 0600：缓存里有 token，只给属主读
	_ = os.WriteFile(path, b, 0o600)
}

// invalidateImportCache 清缓存（换号 / 用户要求重新导入时用）。
func invalidateImportCache() {
	if path := importCachePath(); path != "" {
		_ = os.Remove(path)
	}
}

func importCreds() (map[string]any, error) {
	mt, sz := cookiesFingerprint()
	cached := loadImportCache()
	// Cookie 文件没变 + 没过期 → 直接用缓存，完全不碰钥匙串
	if cached != nil && mt != 0 && cached.CookiesMtime == mt && cached.CookiesSize == sz &&
		time.Since(time.Unix(cached.FetchedAt, 0)) < importCacheTTL {
		return cached.Creds, nil
	}

	out, err := runNodeScript(importScript, nil, 40*time.Second)
	if err != nil {
		return nil, err
	}
	var creds map[string]any
	if err := json.Unmarshal([]byte(out), &creds); err != nil {
		return nil, err
	}
	saveImportCache(creds)
	return creds, nil
}

// importCredsFresh 强制重新读（用户显式点「重新导入」时才用）。
func importCredsFresh() (map[string]any, error) {
	invalidateImportCache()
	return importCreds()
}

func runChat(conn *wsConn, f *frame) {
	var p struct {
		Creds map[string]any `json:"creds"`
		Body  map[string]any `json:"body"`
	}
	if err := json.Unmarshal(f.Payload, &p); err != nil {
		sendResult(conn, f.TaskID, false, nil, "BAD_REQUEST", err.Error())
		return
	}
	if err := streamChat(conn, f.TaskID, p.Creds, p.Body); err != nil {
		sendResult(conn, f.TaskID, false, nil, "UPSTREAM_ERROR", err.Error())
	}
}

func writeChunk(conn *wsConn, taskID, data string) {
	b, _ := json.Marshal(map[string]any{"type": "chunk", "task_id": taskID, "data": data})
	_ = conn.WriteText(string(b))
}

func writeDone(conn *wsConn, taskID string) {
	b, _ := json.Marshal(map[string]any{"type": "done", "task_id": taskID})
	_ = conn.WriteText(string(b))
}

func modelsPayload() map[string]any {
	type m struct {
		ID   string `json:"id"`
		Name string `json:"name"`
		Desc string `json:"desc"`
	}
	list := []m{
		{"main-auto", "Marvis 自动路由", "服务端按账号路由，实际模型看响应头"},
		{"deepseek-v4-pro-external", "DeepSeek V4.1 Flash（防降级槽）", "路由同 main-auto"},
		{"hy3-preview-agent", "DeepSeek V4 Flash（hy3 槽）", "旧快照槽位"},
		{"hy3-preview-agent-real", "混元 Hy3", "思考型"},
		{"claude-sonnet-4-6", "Claude Sonnet 4.6", "思考型 + 识图"},
		{"claude-opus-4-6", "Claude Opus 4.6", "思考型 + 识图"},
		{"gpt-5.4", "GPT-5.4", "思考型 + 识图"},
		{"hunyuan-turbos-vision", "HY-Vision 2.0 instruct", "识图"},
	}
	rows := make([]map[string]any, 0, len(list))
	now := time.Now().Unix()
	for _, x := range list {
		rows = append(rows, map[string]any{
			"id": x.ID, "name": x.Name, "object": "model", "owned_by": "marvis",
			"created": now, "_model_name": x.Name, "_model_desc": x.Desc,
		})
	}
	return map[string]any{"models": rows, "default": "main-auto"}
}

var _ = io.EOF
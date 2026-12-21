package main

// 聊天出站：Go 原生 net/http，按 bus_info 现签 uskey 后直连上游，边读边回 chunk。

import (
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"runtime"
	"strings"
	"time"
)

const upstreamURL = "https://yybadaccess.3g.qq.com/v1/chat/completions"

func newID(prefix string) string {
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	return prefix + hex.EncodeToString(b)
}

func clientPlatform() string {
	switch runtime.GOOS {
	case "darwin":
		return "Mac"
	case "windows":
		return "Windows"
	default:
		return "Linux"
	}
}

func buildExt(creds map[string]any, uskey, nonce string) map[string]any {
	ext := map[string]any{
		"osVersion":              str(creds, "os_version", "Mac OS X 15.5"),
		"guid":                   str(creds, "device_guid", ""),
		"uskey":                  uskey,
		"nonce":                  nonce,
		"reqScene":               1,
		"taskType":               "user",
		"clientVersion":          str(creds, "client_version", "1.60.3400.795"),
		"clientPlatform":         str(creds, "client_platform", clientPlatform()),
		"clientPlatformVersion":  str(creds, "client_platform_version", "1.60.3400.35"),
		"isIoa":                  false,
	}
	if q := str(creds, "qimei36", ""); q != "" {
		ext["qimei36"] = q
	}
	return ext
}

func str(m map[string]any, k, def string) string {
	if m == nil {
		return def
	}
	if v, ok := m[k]; ok && v != nil {
		s := fmt.Sprint(v)
		if s != "" {
			return s
		}
	}
	return def
}

func loginTypeCode(v string) string {
	switch strings.ToUpper(strings.TrimSpace(v)) {
	case "QC":
		return "1"
	case "WX":
		return "2"
	}
	if strings.TrimSpace(v) == "" {
		return "1"
	}
	return strings.TrimSpace(v)
}

func streamChat(conn *wsConn, taskID string, creds, body map[string]any) error {
	openid := str(creds, "openid", "")
	token := str(creds, "access_token", "")
	if openid == "" || token == "" {
		return fmt.Errorf("账号缺少 openid / access_token")
	}
	model := str(body, "model", "main-auto")
	conv := newID("conv_")
	resp := newID("resp_")
	nonce := newID("")
	busInfo := "marvisAgentTag=main&marvisConversationID=" + conv +
		"&marvisResponseID=" + resp + "&marvisScene=agent_chat&model=" + model +
		"&nonce=" + nonce + "&originOpenID=" + openid
	uskey, err := mintUskey(json.RawMessage(mustJSON(map[string]any{
		"bus_info": busInfo,
		"guid":     str(creds, "device_guid", ""),
		"qimei36":  str(creds, "qimei36", ""),
	})))
	if err != nil {
		return err
	}
	ext := buildExt(creds, uskey, nonce)
	extJSON, _ := json.Marshal(ext)
	payload, err := json.Marshal(body)
	if err != nil {
		return err
	}
	req, err := http.NewRequest(http.MethodPost, upstreamURL, bytes.NewReader(payload))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")
	req.Header.Set("Authorization", "Bearer placeholder")
	req.Header.Set("User-Agent", "AsyncOpenAI/Python 2.32.0")
	req.Header.Set("Ual-Access-Openid", openid)
	req.Header.Set("Ual-Access-Access-Token", token)
	req.Header.Set("Ual-Access-Login-Type", loginTypeCode(str(creds, "login_type", "")))
	req.Header.Set("Ual-Access-Guid", str(creds, "device_guid", ""))
	req.Header.Set("X-Device-GUID", str(creds, "device_guid", ""))
	req.Header.Set("Ual-Access-MarvisExt", string(extJSON))
	req.Header.Set("Marvis-AgentTag", "main")
	req.Header.Set("Marvis-Scene", "agent_chat")
	req.Header.Set("Marvis-Model-Level", "1")
	req.Header.Set("Marvis-Protocol-Version", "1000")
	req.Header.Set("Marvis-Conversation-ID", conv)
	req.Header.Set("Marvis-Response-ID", resp)
	req.Header.Set("Ual-Access-Requestid", resp)
	client := &http.Client{Timeout: 300 * time.Second}
	res, err := client.Do(req)
	if err != nil {
		return err
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK {
		b, _ := io.ReadAll(io.LimitReader(res.Body, 4096))
		return fmt.Errorf("上游 %d: %s", res.StatusCode, string(b))
	}
	buf := make([]byte, 4096)
	for {
		n, err := res.Body.Read(buf)
		if n > 0 {
			writeChunk(conn, taskID, string(buf[:n]))
		}
		if err == io.EOF {
			break
		}
		if err != nil {
			return err
		}
	}
	writeDone(conn, taskID)
	return nil
}

func mustJSON(v any) []byte {
	b, _ := json.Marshal(v)
	return b
}
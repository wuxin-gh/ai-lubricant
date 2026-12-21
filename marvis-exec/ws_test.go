package main

// 用一个最小 WS 服务端跑通：握手 → hello → 下发 task → 收到 result。

import (
	"bufio"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"strings"
	"testing"
	"time"
)

func TestHandshakeAndStatusTask(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	got := make(chan string, 8)
	go func() {
		conn, err := ln.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		br := bufio.NewReader(conn)
		key := ""
		for {
			line, err := br.ReadString(0x0a)
			if err != nil {
				return
			}
			if strings.HasPrefix(strings.ToLower(line), "sec-websocket-key:") {
				key = strings.TrimSpace(line[len("sec-websocket-key:"):])
			}
			if line == "\r\n" || line == "\n" {
				break
			}
		}
		fmt.Fprintf(conn, "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n", wsAcceptKey(key))
		// 读客户端 hello
		if msg, err := readFrame(br); err == nil {
			got <- msg
		}
		// 回 hello_ok + 一条 status 任务
		_ = writeFrame(conn, `{"type":"hello_ok","exec_id":"e1","heartbeat_interval_s":30}`)
		_ = writeFrame(conn, `{"type":"task","task_id":"t1","action":"status"}`)
		for i := 0; i < 3; i++ {
			msg, err := readFrame(br)
			if err != nil {
				return
			}
			got <- msg
		}
	}()

	cfg := &Config{Server: "ws://" + ln.Addr().String(), ID: "e1", Name: "test"}
	go runAgentOnce(cfg)

	var first string
	select {
		case first = <-got:
		case <-time.After(5 * time.Second):
			t.Fatal("超时：没有收到 hello")
	}
	if !strings.Contains(first, "hello") {
		t.Fatalf("第一条不是 hello: %s", first)
	}
	deadline := time.After(5 * time.Second)
	for {
		select {
		case msg := <-got:
			if strings.Contains(msg, `"t1"`) && strings.Contains(msg, `"ok":true`) {
				return
			}
		case <-deadline:
			t.Fatal("没有收到 status 的 result")
		}
	}
}

// 客户端帧解码（服务端视角，客户端帧带掩码）
func readFrame(r *bufio.Reader) (string, error) {
	b1, err := r.ReadByte()
	if err != nil {
		return "", err
	}
	b2, err := r.ReadByte()
	if err != nil {
		return "", err
	}
	ln := int(b2 & 0x7f)
	switch ln {
	case 126:
		var b [2]byte
		if _, err := io.ReadFull(r, b[:]); err != nil {
			return "", err
		}
		ln = int(binary.BigEndian.Uint16(b[:]))
	case 127:
		var b [8]byte
		if _, err := io.ReadFull(r, b[:]); err != nil {
			return "", err
		}
		ln = int(binary.BigEndian.Uint64(b[:]))
	}
	_ = b1
	var mask []byte
	if b2&0x80 != 0 {
		mask = make([]byte, 4)
		if _, err := io.ReadFull(r, mask); err != nil {
			return "", err
		}
	}
	data := make([]byte, ln)
	if _, err := io.ReadFull(r, data); err != nil {
		return "", err
	}
	for i := range data {
		if len(mask) == 4 {
			data[i] ^= mask[i%4]
		}
	}
	return string(data), nil
}

func writeFrame(w io.Writer, s string) error {
	b := []byte(s)
	h := []byte{0x81}
	if len(b) < 126 {
		h = append(h, byte(len(b)))
	} else {
		h = append(h, 126, byte(len(b)>>8), byte(len(b)))
	}
	_, err := w.Write(append(h, b...))
	return err
}

var _ = base64.StdEncoding
var _ = json.Marshal
var _ = http.StatusOK
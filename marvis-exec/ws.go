package main

// 极简 WebSocket 客户端（标准库实现）。
// 只用 text / ping / pong / close 四类帧；不引第三方库，保证离线可构建。

import (
	"bufio"
	"crypto/rand"
	"crypto/sha1"
	"crypto/tls"
	"encoding/base64"
	"encoding/binary"
	"fmt"
	"io"
	"net"
	"net/url"
	"strings"
	"time"
)

const wsGUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

type wsConn struct {
	conn net.Conn
	r    *bufio.Reader
}

func wsDial(rawURL string, header map[string]string, timeoutSec int) (*wsConn, error) {
	u, err := url.Parse(rawURL)
	if err != nil {
		return nil, err
	}
	if u.Scheme != "ws" && u.Scheme != "wss" {
		return nil, fmt.Errorf("只支持 ws/wss: %s", rawURL)
	}
	host := u.Host
	if !strings.Contains(host, ":") {
		if u.Scheme == "wss" {
			host += ":443"
		} else {
			host += ":80"
		}
	}
	var conn net.Conn
	if u.Scheme == "wss" {
		conn, err = tls.Dial("tcp", host, &tls.Config{ServerName: u.Hostname()})
	} else {
		conn, err = net.DialTimeout("tcp", host, time.Duration(timeoutSec)*time.Second)
	}
	if err != nil {
		return nil, err
	}
	keyBytes := make([]byte, 16)
	_, _ = rand.Read(keyBytes)
	key := base64.StdEncoding.EncodeToString(keyBytes)
	path := u.RequestURI()
	req := "GET " + path + " HTTP/1.1\r\nHost: " + u.Host + "\r\n" +
		"Upgrade: websocket\r\nConnection: Upgrade\r\n" +
		"Sec-WebSocket-Key: " + key + "\r\nSec-WebSocket-Version: 13\r\n"
	for k, v := range header {
		req += k + ": " + v + "\r\n"
	}
	req += "\r\n"
	if _, err := conn.Write([]byte(req)); err != nil {
		_ = conn.Close()
		return nil, err
	}
	br := bufio.NewReader(conn)
	status, err := br.ReadString(0x0a)
	if err != nil {
		_ = conn.Close()
		return nil, err
	}
	if !strings.Contains(status, " 101 ") {
		_ = conn.Close()
		return nil, fmt.Errorf("握手失败: %s", trimSpace(status))
	}
	for {
		line, err := br.ReadString(0x0a)
		if err != nil {
			_ = conn.Close()
			return nil, err
		}
		if line == "\r\n" || line == "\n" {
			break
		}
	}
	return &wsConn{conn: conn, r: br}, nil
}

func (c *wsConn) WriteText(s string) error {
	payload := []byte(s)
	header := []byte{0x81}
	mask := make([]byte, 4)
	_, _ = rand.Read(mask)
	n := len(payload)
	switch {
	case n < 126:
		header = append(header, 0x80|byte(n))
	case n < 65536:
		header = append(header, 0x80|126, byte(n>>8), byte(n))
	default:
		var b [8]byte
		binary.BigEndian.PutUint64(b[:], uint64(n))
		header = append(header, 0x80|127)
		header = append(header, b[:]...)
	}
	header = append(header, mask...)
	masked := make([]byte, n)
	for i := 0; i < n; i++ {
		masked[i] = payload[i] ^ mask[i%4]
	}
	if _, err := c.conn.Write(append(header, masked...)); err != nil {
		return err
	}
	return nil
}

// ReadMessage 返回下一条文本消息；连接关闭返回 io.EOF。
func (c *wsConn) ReadMessage() (string, error) {
	var parts []byte
	for {
		b1, err := c.r.ReadByte()
		if err != nil {
			return "", err
		}
		b2, err := c.r.ReadByte()
		if err != nil {
			return "", err
		}
		fin := b1&0x80 != 0
		opcode := b1 & 0x0f
		masked := b2&0x80 != 0
		ln := int(b2 & 0x7f)
		switch ln {
		case 126:
			var b [2]byte
			if _, err := io.ReadFull(c.r, b[:]); err != nil {
				return "", err
			}
			ln = int(binary.BigEndian.Uint16(b[:]))
		case 127:
			var b [8]byte
			if _, err := io.ReadFull(c.r, b[:]); err != nil {
				return "", err
			}
			ln = int(binary.BigEndian.Uint64(b[:]))
		}
		var mask []byte
		if masked {
			mask = make([]byte, 4)
			if _, err := io.ReadFull(c.r, mask); err != nil {
				return "", err
			}
		}
		data := make([]byte, ln)
		if _, err := io.ReadFull(c.r, data); err != nil {
			return "", err
		}
		if masked {
			for i := range data {
				data[i] ^= mask[i%4]
			}
		}
		switch opcode {
		case 0x8:
			return "", io.EOF
		case 0x9:
			_ = c.writeControl(0xa, data)
			continue
		case 0xa:
			continue
		}
		parts = append(parts, data...)
		if fin {
			return string(parts), nil
		}
	}
}

func (c *wsConn) writeControl(opcode byte, data []byte) error {
	mask := make([]byte, 4)
	_, _ = rand.Read(mask)
	header := []byte{0x80 | opcode, 0x80 | byte(len(data))}
	header = append(header, mask...)
	masked := make([]byte, len(data))
	for i := range data {
		masked[i] = data[i] ^ mask[i%4]
	}
	_, err := c.conn.Write(append(header, masked...))
	return err
}

func (c *wsConn) Close() error {
	_ = c.writeControl(0x8, nil)
	return c.conn.Close()
}

func wsAcceptKey(key string) string {
	h := sha1.New()
	h.Write([]byte(key + wsGUID))
	return base64.StdEncoding.EncodeToString(h.Sum(nil))
}
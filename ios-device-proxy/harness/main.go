// Command ios-proxy-harness is the server side of the "device-side proxy"
// feasibility spike (docs/ios-device-proxy-remote-control.md).
//
// The iOS app (ios-device-proxy/) is a dumb TCP relay that dials OUT to this
// harness and then byte-pipes between us and a port on the device's OWN network
// stack. This harness answers the question the spec asks: can go-ios reach a
// device's RemotePairing / RSD service through that relay, with no USB and no
// shared LAN?
//
// Two modes:
//
//	harness                 — probe mode (V1–V3). Waits for one app connection,
//	                          performs the RSD handshake over the pipe using
//	                          go-ios's exported API, prints the UDID + service
//	                          list, and optionally opens the untrusted tunnel
//	                          service (the V4 surface).
//	harness --bridge-listen — bridge mode. Opens a local TCP listener; every
//	                          connection is relayed to the device through the app.
//	                          An UNMODIFIED `ios` CLI can then drive V4–V7 through
//	                          it: the bridge is the "wire" go-ios thinks is a
//	                          local device. No fork of go-ios required.
//
// App control protocol (one newline-terminated JSON line each way):
//
//	app  → harness: {"hello":"device-proxy/1","ips":["192.168.1.23"]}
//	harness → app:  {"target_host":"192.168.1.23","target_port":58783}
//	app  → harness: {"ok":true}                       (or {"ok":false,"errno":..})
//	then: raw bytes, no framing, until either side closes.
//
// Everything here uses go-ios's EXPORTED API only (v1.3.2): the RSD handshake is
// reachable over any io.ReadWriteCloser via http.NewHttpConnection +
// ios.CreateXpcConnection, which is the linchpin that makes this spike possible
// without patching go-ios.
package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"strings"
	"time"

	ios "github.com/danielpaulus/go-ios/ios"
	"github.com/danielpaulus/go-ios/ios/http"
)

// rsdPortDefault is the port the device's Remote Service Discovery (RSD) service
// listens on, and the port the app relays to for V2/V3. It is the value the spec
// cites (58783); the app may also be told the mDNS-advertised port instead.
const rsdPortDefault = 58783

// untrustedTunnelService is the RSD service name of the CoreDevice untrusted
// tunnel service — the one pairing (V4) is performed against. Same constant as
// go-ios's tunnel package (untrusted.go).
const untrustedTunnelService = "com.apple.internal.dt.coredevice.untrusted.tunnelservice"

func main() {
	log.SetFlags(log.Ltime | log.Lmicroseconds)

	var (
		listenAddr   = flag.String("listen", ":9999", "address the harness listens on for the app's dial-out connection")
		bridgeListen = flag.String("bridge-listen", "", "if set, run as a local bridge for an unmodified `ios` CLI instead of the one-shot probe")
		bridgeTarget = flag.Int("bridge-target-port", rsdPortDefault, "device port the bridge relays every connection to")
		targetPort   = flag.Int("target-port", rsdPortDefault, "device port to relay to in probe mode (V2/V3 uses the RSD port)")
		deviceIP     = flag.String("device-ip", "", "device LAN IP to hand the app as target_host (default: use the first IP the app reports)")
		probePair    = flag.Bool("probe-pair", false, "after the RSD handshake, also open the untrusted tunnel service (V4 surface)")
		timeout      = flag.Duration("timeout", 30*time.Second, "per-connection I/O deadline")
	)
	flag.Parse()

	if *bridgeListen != "" {
		if err := runBridge(*listenAddr, *bridgeListen, *bridgeTarget, *deviceIP, *timeout); err != nil {
			log.Fatalf("bridge: %v", err)
		}
		return
	}
	if err := runProbe(*listenAddr, *targetPort, *deviceIP, *probePair, *timeout); err != nil {
		log.Fatalf("probe: %v", err)
	}
}

// runProbe accepts ONE app connection and drives the RSD handshake over it.
// This is the V1–V3 path: if the handshake returns a UDID and a service list,
// hypothesis H holds for the discovery half.
func runProbe(listenAddr string, targetPort int, deviceIP string, probePair bool, timeout time.Duration) error {
	ln, err := net.Listen("tcp", listenAddr)
	if err != nil {
		return fmt.Errorf("listen %s: %w", listenAddr, err)
	}
	defer ln.Close()
	log.Printf("[V1] waiting for the app to dial out on %s", ln.Addr())

	conn, err := ln.Accept()
	if err != nil {
		return err
	}
	defer conn.Close()
	log.Printf("[V1] app connected from %s", conn.RemoteAddr())

	info, err := negotiate(conn, targetPort, deviceIP, timeout)
	if err != nil {
		log.Printf("[V2] relay negotiation FAILED: %v", err)
		log.Printf("[V2] verdict: H is FALSIFIED at V2 — the app could not reach the device's own port %d", targetPort)
		return err
	}
	log.Printf("[V2] relay established → device %s:%d (app-reported IPs: %v)", info.Host, info.Port, info.IPs)

	// The pipe is now transparent to the device's RSD service. Perform the RSD
	// handshake over it (V3) using go-ios's own HTTP/2 + XPC stack.
	handshake, err := rsdHandshake(info.Conn, timeout)
	if err != nil {
		log.Printf("[V3] RSD handshake FAILED: %v", err)
		log.Printf("[V3] verdict: relay works (V2 ok) but the RSD protocol did not complete — likely a wrong target port, not a sandbox block")
		return err
	}
	log.Printf("[V3] RSD handshake OK: udid=%s services=%d", handshake.Udid, len(handshake.Services))
	for name, entry := range handshake.Services {
		log.Printf("        service %-62s port %d", name, entry.Port)
	}
	if _, ok := handshake.Services[untrustedTunnelService]; ok {
		log.Printf("[V3] untrusted tunnel service IS advertised → V4 (pair-verify) is reachable")
	} else {
		log.Printf("[V3] WARNING: untrusted tunnel service NOT advertised; pairing (V4) may not be reachable on this port")
	}

	if !probePair {
		log.Printf("[V3] verdict: H HOLDS for V1–V3. Run with -probe-pair to open the tunnel service (V4 surface).")
		return nil
	}

	// V4 surface: open the untrusted tunnel service over a SECOND app connection.
	// The app carries exactly one device connection per server connection and only
	// redials after the first closes, so close the RSD relay before asking for the
	// tunnel one — the listener stays open across both.
	entry, ok := handshake.Services[untrustedTunnelService]
	if !ok {
		return errors.New("untrusted tunnel service not advertised")
	}
	_ = conn.Close()
	log.Printf("[V4] untrusted tunnel service is on port %d; waiting for the app to redial …", entry.Port)
	conn2, err := dialRelay(ln, info.Host, int(entry.Port), deviceIP, timeout)
	if err != nil {
		log.Printf("[V4] tunnel service relay FAILED: %v", err)
		return err
	}
	defer conn2.Close()
	// Confirm the device accepts the RSD checkin on the tunnel service — this is
	// the exact precondition go-ios's ManualPair runs against.
	if err := ios.RsdCheckin(conn2); err != nil {
		log.Printf("[V4] tunnel service RSD checkin FAILED: %v", err)
		return err
	}
	log.Printf("[V4] tunnel service RSD checkin ACCEPTED — the pairing surface is reachable through the relay")
	log.Printf("[V4] verdict: H HOLDS for V1–V4 plumbing. The pair-verify/Trust prompt itself needs the go-ios tunnel package (use -bridge-listen + `ios` CLI).")
	return nil
}

// runBridge exposes a local listener that relays each connection to a device
// port through the app, so an unmodified `ios` CLI can drive V4–V7. Each local
// connection consumes one fresh app relay (the app reconnects after each).
func runBridge(listenAddr, bridgeListen string, targetPort int, deviceIP string, timeout time.Duration) error {
	appLn, err := net.Listen("tcp", listenAddr)
	if err != nil {
		return fmt.Errorf("app listen %s: %w", listenAddr, err)
	}
	defer appLn.Close()
	brLn, err := net.Listen("tcp", bridgeListen)
	if err != nil {
		return fmt.Errorf("bridge listen %s: %w", bridgeListen, err)
	}
	defer brLn.Close()
	log.Printf("bridge ready: `ios` CLI dials %s; the app dials %s (device port %d)", brLn.Addr(), appLn.Addr(), targetPort)

	appCh := make(chan net.Conn, 8)
	go func() {
		for {
			c, err := appLn.Accept()
			if err != nil {
				close(appCh)
				return
			}
			log.Printf("app connected from %s", c.RemoteAddr())
			appCh <- c
		}
	}()

	for {
		local, err := brLn.Accept()
		if err != nil {
			return err
		}
		log.Printf("bridge connection from %s", local.RemoteAddr())
		go func(local net.Conn) {
			defer local.Close()
			var app net.Conn
			select {
			case app = <-appCh:
			case <-time.After(timeout):
				log.Printf("bridge: no app connection available within %s", timeout)
				return
			}
			defer app.Close()
			info, err := negotiate(app, targetPort, deviceIP, timeout)
			if err != nil {
				log.Printf("bridge: relay negotiation failed: %v", err)
				return
			}
			pipe(local, info.Conn)
		}(local)
	}
}

// relayInfo is what negotiate learned about the relay target. Conn is the
// relay connection ready for raw piping; any bytes the control-line reader
// buffered past the ack (a device that speaks first) are preserved.
type relayInfo struct {
	Host string
	Port int
	IPs  []string
	Conn net.Conn
}

// negotiate performs the one-line control handshake with the app and returns the
// connection ready for raw byte piping to the device. targetPort is the device
// port to reach; deviceIP overrides the app-reported IP when non-empty.
func negotiate(conn net.Conn, targetPort int, deviceIP string, timeout time.Duration) (*relayInfo, error) {
	_ = conn.SetDeadline(time.Now().Add(timeout))
	rd := bufio.NewReader(conn)

	hello, err := readJSONLine(rd)
	if err != nil {
		return nil, fmt.Errorf("read hello: %w", err)
	}
	ips := toStrings(hello["ips"])
	host := strings.TrimSpace(deviceIP)
	if host == "" {
		host = firstNonLoopback(ips)
	}
	if host == "" {
		return nil, errors.New("app reported no usable IP and -device-ip was not set")
	}

	req, _ := json.Marshal(map[string]any{"target_host": host, "target_port": targetPort})
	if _, err := conn.Write(append(req, '\n')); err != nil {
		return nil, fmt.Errorf("write control: %w", err)
	}
	resp, err := readJSONLine(rd)
	if err != nil {
		return nil, fmt.Errorf("read ack: %w", err)
	}
	if ok, _ := resp["ok"].(bool); !ok {
		errno := int(toFloat(resp["errno"]))
		return nil, fmt.Errorf("app could not connect to %s:%d (errno=%d %v)", host, targetPort, errno, resp["error"])
	}
	_ = conn.SetDeadline(time.Time{})
	// bufio may have read bytes past the ack line — a device that speaks first
	// (RSD's server can) would lose them if we dropped the buffer. Wrap the conn
	// so the pipe drains those bytes first.
	return &relayInfo{Host: host, Port: targetPort, IPs: ips, Conn: newPrefixConn(conn, rd)}, nil
}

// dialRelay accepts the next app connection off ln and negotiates a relay to
// host:port. The app redials after each relay, so the caller keeps ln open
// across relays. Used by the probe's optional V4 step.
func dialRelay(ln net.Listener, host string, port int, deviceIP string, timeout time.Duration) (net.Conn, error) {
	if t, ok := ln.(*net.TCPListener); ok {
		_ = t.SetDeadline(time.Now().Add(timeout))
	}
	conn, err := ln.Accept()
	if err != nil {
		return nil, err
	}
	info, err := negotiate(conn, port, deviceIP, timeout)
	if err != nil {
		_ = conn.Close()
		return nil, err
	}
	return info.Conn, nil
}

// rsdHandshake performs the Remote Service Discovery handshake over conn using
// go-ios's own HTTP/2 + XPC stack — the same code path go-ios uses for a real
// device, just fed our relay pipe instead of a socket it dialed itself.
func rsdHandshake(conn net.Conn, timeout time.Duration) (ios.RsdHandshakeResponse, error) {
	// http.NewHttpConnection writes the HTTP/2 client preface and settings; it
	// needs a ReadWriteCloser, which a net.Conn is.
	h, err := http.NewHttpConnection(conn)
	if err != nil {
		return ios.RsdHandshakeResponse{}, fmt.Errorf("http2 init: %w", err)
	}
	xpcConn, err := ios.CreateXpcConnection(h)
	if err != nil {
		return ios.RsdHandshakeResponse{}, fmt.Errorf("xpc init: %w", err)
	}
	_ = timeout
	m, err := xpcConn.ReceiveOnClientServerStream()
	if err != nil {
		return ios.RsdHandshakeResponse{}, fmt.Errorf("handshake read: %w", err)
	}
	return parseHandshake(m)
}

// parseHandshake turns the raw RSD handshake XPC message into the typed
// response. Mirrors go-ios's RsdService.Handshake parsing (ios/rsd.go).
func parseHandshake(m map[string]interface{}) (ios.RsdHandshakeResponse, error) {
	udid := ""
	if props, ok := m["Properties"].(map[string]interface{}); ok {
		if u, ok := props["UniqueDeviceID"].(string); ok {
			udid = u
		}
	}
	if udid == "" {
		return ios.RsdHandshakeResponse{}, errors.New("handshake: no UniqueDeviceID (not an RSD service?)")
	}
	if mt, _ := m["MessageType"].(string); mt != "Handshake" {
		return ios.RsdHandshakeResponse{}, fmt.Errorf("handshake: unexpected MessageType %q", mt)
	}
	rawServices, ok := m["Services"].(map[string]interface{})
	if !ok {
		return ios.RsdHandshakeResponse{}, errors.New("handshake: no Services map")
	}
	out := make(map[string]ios.RsdServiceEntry, len(rawServices))
	for name, raw := range rawServices {
		entry, ok := raw.(map[string]interface{})
		if !ok {
			continue
		}
		portStr, _ := entry["Port"].(string)
		var port int
		if _, err := fmt.Sscanf(portStr, "%d", &port); err != nil {
			continue
		}
		out[name] = ios.RsdServiceEntry{Port: uint32(port)}
	}
	return ios.RsdHandshakeResponse{Udid: udid, Services: out}, nil
}

// readJSONLine reads one newline-terminated JSON object.
func readJSONLine(rd *bufio.Reader) (map[string]any, error) {
	line, err := rd.ReadString('\n')
	if err != nil {
		return nil, err
	}
	out := map[string]any{}
	if err := json.Unmarshal([]byte(strings.TrimSpace(line)), &out); err != nil {
		return nil, fmt.Errorf("invalid JSON %q: %w", strings.TrimSpace(line), err)
	}
	return out, nil
}

// pipe copies bytes in both directions until either side closes.
func pipe(a, b net.Conn) {
	done := make(chan struct{}, 2)
	go func() { _, _ = io.Copy(a, b); done <- struct{}{} }()
	go func() { _, _ = io.Copy(b, a); done <- struct{}{} }()
	<-done
	_ = a.Close()
	_ = b.Close()
	<-done
}

// prefixConn is a net.Conn whose first Read returns bytes already buffered by
// the control-line reader before falling through to the underlying conn. This
// preserves any bytes the device sent immediately after the app's ack line.
type prefixConn struct {
	net.Conn
	prefix []byte
}

func newPrefixConn(conn net.Conn, rd *bufio.Reader) net.Conn {
	if n := rd.Buffered(); n > 0 {
		buf := make([]byte, n)
		if _, err := io.ReadFull(rd, buf); err == nil {
			return &prefixConn{Conn: conn, prefix: buf}
		}
	}
	return conn
}

func (c *prefixConn) Read(p []byte) (int, error) {
	if len(c.prefix) > 0 {
		n := copy(p, c.prefix)
		c.prefix = c.prefix[n:]
		return n, nil
	}
	return c.Conn.Read(p)
}

func toStrings(v any) []string {
	raw, _ := v.([]any)
	out := make([]string, 0, len(raw))
	for _, r := range raw {
		if s, ok := r.(string); ok {
			out = append(out, s)
		}
	}
	return out
}

func toFloat(v any) float64 {
	if f, ok := v.(float64); ok {
		return f
	}
	return 0
}

func firstNonLoopback(ips []string) string {
	for _, ip := range ips {
		if ip != "" && !strings.HasPrefix(ip, "127.") {
			return ip
		}
	}
	if len(ips) > 0 {
		return ips[0]
	}
	return ""
}

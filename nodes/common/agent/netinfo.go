package agent

import (
	"context"
	"io"
	"net"
	"net/http"
	"strings"
	"time"
)

// localIPv4 returns this host's primary private IPv4 address (the source
// address the OS would use to reach an external host), or "" if it can't be
// determined. No packet is actually sent — a UDP socket's local address is
// resolved from the routing table.
func localIPv4() string {
	conn, err := net.Dial("udp", "8.8.8.8:80")
	if err != nil {
		return ""
	}
	defer conn.Close()
	if addr, ok := conn.LocalAddr().(*net.UDPAddr); ok && addr.IP != nil {
		return addr.IP.String()
	}
	return ""
}

// publicIPv4 best-effort resolves this host's public IPv4 via a short-timeout
// HTTP echo service. Returns "" on any failure (offline, blocked, timeout) so a
// missing public IP never delays or fails registration.
func publicIPv4(ctx context.Context) string {
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "https://api.ipify.org", nil)
	if err != nil {
		return ""
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return ""
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return ""
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 64))
	if err != nil {
		return ""
	}
	ip := strings.TrimSpace(string(body))
	if net.ParseIP(ip) == nil {
		return ""
	}
	return ip
}

// NetworkLabels probes this node's internal (LAN) and public IPv4 addresses and
// returns them as capability labels (internal_ip / public_ip). Each probe is
// best-effort: a value that can't be read is simply omitted. The public probe
// makes one short outbound HTTP request and is skipped cheaply when offline.
func NetworkLabels(ctx context.Context) map[string]string {
	labels := map[string]string{}
	if ip := localIPv4(); ip != "" {
		labels["internal_ip"] = ip
	}
	if ip := publicIPv4(ctx); ip != "" {
		labels["public_ip"] = ip
	}
	return labels
}

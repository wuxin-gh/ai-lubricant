import Foundation
import Darwin

/// TCPProxy — dials OUT to a remote control server, then acts as a raw byte pipe
/// between that server and a port on THIS device's own network stack
/// (e.g. remoted/RSD on 58783 or testmanagerd). No entitlement required.
///
/// Control protocol — one device-side connection per server connection:
///   1. connect TCP to serverHost:serverPort
///   2. emit  {"hello":"device-proxy/1","ips":["<ip1>",...]}\n
///   3. read  {"target_host":"<ip>","target_port":<int>}\n
///   4. connect target; on success emit {"ok":true}\n then a raw byte pipe;
///      on failure emit {"ok":false,"errno":<n>,"error":"<msg>"}\n, close, reconnect.
final class TCPProxy {

    private let EV_IN = Int16(POLLIN), EV_OUT = Int16(POLLOUT)
    private let EV_HUP = Int16(POLLHUP), EV_ERR = Int16(POLLERR)
    private let connectTimeoutSec: Int32 = 10
    private let reconnectDelaySec: UInt32 = 2
    private let ioBufSize = 65536

    private let lock = NSLock()
    private var stopped = true
    private var serverFD: Int32 = -1
    private var deviceFD: Int32 = -1
    private let queue = DispatchQueue(label: "device-proxy.loop")
    private var log: (String) -> Void = { _ in }
    private var serverHost = ""
    private var serverPort: UInt16 = 0

    // MARK: - Public API

    func start(serverHost: String, serverPort: UInt16, onLog: @escaping (String) -> Void) {
        self.log = onLog
        self.serverHost = serverHost
        self.serverPort = serverPort
        lock.lock(); stopped = false; lock.unlock()
        queue.async { [weak self] in self?.runLoop() }
    }

    func stop() {
        lock.lock()
        stopped = true
        let s = serverFD, d = deviceFD
        serverFD = -1; deviceFD = -1
        lock.unlock()
        // Closing the fds unblocks any in-flight read()/poll() on the loop thread.
        if s >= 0 { close(s) }
        if d >= 0 { close(d) }
    }

    // MARK: - Reconnect loop

    private func runLoop() {
        while !isStopped() {
            let (sfd, serr) = connectTCP(host: serverHost, port: serverPort, timeoutSec: connectTimeoutSec)
            if sfd < 0 {
                log("服务器连接失败 errno=\(serr) (\(errnoText(serr)))，\(reconnectDelaySec)s 后重试")
                sleep(reconnectDelaySec); continue
            }
            storeServer(sfd); setBlocking(sfd, true)

            // hello — advertise our own IPv4s so the server can pick target_host.
            let ips = TCPProxy.deviceIPv4Addresses()
            log("已连接服务器 \(serverHost):\(serverPort)，本机 IPv4: [\(ips.joined(separator: ", "))]")
            let hello = "{\"hello\":\"device-proxy/1\",\"ips\":[\(ips.map { "\"\($0)\"" }.joined(separator: ","))]}\n"
            if !writeAll(sfd, hello) { log("发送 hello 失败，重连"); closeSession(sfd, -1); continue }
            log("→ \(hello.trimmingCharacters(in: .newlines))")

            guard let ctlData = readLine(sfd) else { log("读取控制行失败，重连"); closeSession(sfd, -1); continue }
            log("← \(String(decoding: ctlData, as: UTF8.self))")
            guard let obj = try? JSONSerialization.jsonObject(with: ctlData) as? [String: Any],
                  let tHost = obj["target_host"] as? String,
                  let tPortNum = obj["target_port"] as? NSNumber else {
                log("控制行格式错误，重连"); closeSession(sfd, -1); continue
            }
            let tPort = UInt16(truncating: tPortNum)
            log("目标 = \(tHost):\(tPort)，尝试连接…")

            let (dfd, derr) = connectTCP(host: tHost, port: tPort, timeoutSec: connectTimeoutSec)
            if dfd < 0 {
                let fail = "{\"ok\":false,\"errno\":\(derr),\"error\":\"\(escape(errnoText(derr)))}\"\n"
                _ = writeAll(sfd, fail)
                log("目标连接失败 errno=\(derr) (\(errnoText(derr))) → \(fail.trimmingCharacters(in: .newlines))")
                closeSession(sfd, -1); continue
            }
            storeDevice(dfd)
            _ = writeAll(sfd, "{\"ok\":true}\n")
            log("目标连接成功 → {\"ok\":true}，进入字节管道")

            pipe(sfd, dfd)
            log("管道关闭，准备重连")
            closeSession(sfd, dfd)
            if !isStopped() { sleep(reconnectDelaySec) }
        }
        log("代理已停止")
    }

    // MARK: - Byte pipe (poll-based, non-blocking, partial-write safe)

    private func pipe(_ a: Int32, _ b: Int32) {
        setBlocking(a, false); setBlocking(b, false)
        var toB = [UInt8](), toA = [UInt8]()   // pending: server→device, device→server
        var eofA = false, eofB = false
        while !isStopped() && !eofA && !eofB {
            var aEv = EV_IN, bEv = EV_IN
            if !toA.isEmpty { aEv |= EV_OUT }
            if !toB.isEmpty { bEv |= EV_OUT }
            var fds = [pollfd(fd: a, events: aEv, revents: 0), pollfd(fd: b, events: bEv, revents: 0)]
            let pr = poll(&fds, 2, 1000)
            if isStopped() { return }
            if pr < 0 { if errno == EINTR { continue }; break }
            if pr == 0 { continue }
            if fds[0].revents & EV_IN != 0, !readInto(a, &toB) { eofA = true }
            if fds[1].revents & EV_IN != 0, !readInto(b, &toA) { eofB = true }
            if !toB.isEmpty, fds[1].revents & EV_OUT != 0, !writeFrom(b, &toB) { eofB = true }
            if !toA.isEmpty, fds[0].revents & EV_OUT != 0, !writeFrom(a, &toA) { eofA = true }
            if fds[0].revents & (EV_HUP | EV_ERR) != 0, toA.isEmpty { eofA = true }
            if fds[1].revents & (EV_HUP | EV_ERR) != 0, toB.isEmpty { eofB = true }
        }
    }

    /// Read available bytes into buf; false on EOF/hard error.
    private func readInto(_ fd: Int32, _ buf: inout [UInt8]) -> Bool {
        var tmp = [UInt8](repeating: 0, count: ioBufSize)
        let n = read(fd, &tmp, tmp.count)
        if n > 0 { buf.append(contentsOf: tmp[0..<n]); return true }
        return n < 0 && (errno == EAGAIN || errno == EINTR)
    }

    /// Write as much of buf as possible; false on hard error.
    private func writeFrom(_ fd: Int32, _ buf: inout [UInt8]) -> Bool {
        let n = buf.withUnsafeBytes { Darwin.write(fd, $0.baseAddress, buf.count) }
        if n > 0 { buf.removeFirst(n); return true }
        return n < 0 && (errno == EAGAIN || errno == EINTR)
    }

    // MARK: - BSD socket helpers

    /// Non-blocking connect with a timeout. Returns (fd, 0) on success, or
    /// (-1, errno) on failure — errno is the real POSIX error from connect()
    /// (recovered via SO_ERROR), the spike's key output.
    private func connectTCP(host: String, port: UInt16, timeoutSec: Int32) -> (Int32, Int32) {
        var hints = addrinfo()
        hints.ai_family = AF_INET
        hints.ai_socktype = SOCK_STREAM
        hints.ai_protocol = IPPROTO_TCP
        var res: UnsafeMutablePointer<addrinfo>?
        let gr = getaddrinfo(host, String(port), &hints, &res)
        guard gr == 0, let first = res else { return (-1, Int32(gr)) }  // EAI_* (name resolution)
        defer { freeaddrinfo(res) }

        var lastErr: Int32 = ECONNREFUSED
        var ai: UnsafeMutablePointer<addrinfo>? = first
        while let cur = ai {
            let fd = socket(cur.pointee.ai_family, cur.pointee.ai_socktype, cur.pointee.ai_protocol)
            if fd < 0 { lastErr = errno; ai = cur.pointee.ai_next; continue }
            let flags = fcntl(fd, F_GETFL, 0)
            _ = fcntl(fd, F_SETFL, flags | O_NONBLOCK)
            if Darwin.connect(fd, cur.pointee.ai_addr, cur.pointee.ai_addrlen) == 0 { return (fd, 0) }
            if errno != EINPROGRESS { lastErr = errno; close(fd); ai = cur.pointee.ai_next; continue }
            var pfd = pollfd(fd: fd, events: EV_OUT, revents: 0)
            let pr = poll(&pfd, 1, timeoutSec * 1000)
            if pr <= 0 { lastErr = (pr == 0 ? ETIMEDOUT : errno); close(fd); ai = cur.pointee.ai_next; continue }
            var soErr: Int32 = 0
            var len = socklen_t(MemoryLayout<Int32>.size)
            getsockopt(fd, SOL_SOCKET, SO_ERROR, &soErr, &len)
            if soErr != 0 { lastErr = soErr; close(fd); ai = cur.pointee.ai_next; continue }
            return (fd, 0)
        }
        return (-1, lastErr)
    }

    /// Blocking read of exactly one '\n'-terminated line (control lines are tiny).
    private func readLine(_ fd: Int32) -> Data? {
        var out = [UInt8]()
        var one = [UInt8](repeating: 0, count: 1)
        while out.count < 1 << 16 {
            let n = read(fd, &one, 1)
            if n == 1 {
                if one[0] == 0x0A { return Data(out) }
                out.append(one[0])
            } else if n == 0 {
                return out.isEmpty ? nil : Data(out)
            } else if errno == EINTR {
                continue
            } else {
                return nil
            }
        }
        return Data(out)
    }

    /// Blocking write-all (used for handshake lines on a blocking fd).
    private func writeAll(_ fd: Int32, _ s: String) -> Bool {
        let bytes = Array(s.utf8)
        var off = 0
        while off < bytes.count {
            let n = bytes.withUnsafeBytes { Darwin.write(fd, $0.baseAddress!.advanced(by: off), bytes.count - off) }
            if n > 0 { off += n } else if n < 0 && errno == EINTR { continue } else { return false }
        }
        return true
    }

    private func setBlocking(_ fd: Int32, _ blocking: Bool) {
        let flags = fcntl(fd, F_GETFL, 0)
        guard flags >= 0 else { return }
        _ = fcntl(fd, F_SETFL, blocking ? (flags & ~O_NONBLOCK) : (flags | O_NONBLOCK))
    }

    /// Active, non-loopback IPv4 addresses of this device (for the server to
    /// pick a LAN target_host). Uses getifaddrs.
    static func deviceIPv4Addresses() -> [String] {
        var head: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&head) == 0, let first = head else { return [] }
        defer { freeifaddrs(head) }
        var result: [String] = []
        var ptr: UnsafeMutablePointer<ifaddrs>? = first
        while let cur = ptr {
            let ifa = cur.pointee
            if let sa = ifa.ifa_addr, sa.pointee.sa_family == UInt8(AF_INET),
               String(cString: ifa.ifa_name) != "lo0" {
                var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
                if getnameinfo(sa, socklen_t(sa.pointee.sa_len), &host, socklen_t(host.count),
                               nil, 0, NI_NUMERICHOST) == 0 {
                    let ip = String(cString: host)
                    if !ip.hasPrefix("127.") { result.append(ip) }
                }
            }
            ptr = ifa.ifa_next
        }
        return result
    }

    // MARK: - Small helpers

    private func storeServer(_ fd: Int32) { lock.lock(); serverFD = fd; lock.unlock() }
    private func storeDevice(_ fd: Int32) { lock.lock(); deviceFD = fd; lock.unlock() }
    private func isStopped() -> Bool { lock.lock(); defer { lock.unlock() }; return stopped }

    private func closeSession(_ s: Int32, _ d: Int32) {
        lock.lock()
        if serverFD == s { serverFD = -1 }
        if deviceFD == d { deviceFD = -1 }
        lock.unlock()
        if s >= 0 { close(s) }
        if d >= 0 { close(d) }
    }

    private func errnoText(_ e: Int32) -> String {
        guard let c = strerror(e) else { return "errno \(e)" }
        return String(cString: c)
    }

    private func escape(_ s: String) -> String {
        s.replacingOccurrences(of: "\\", with: "\\\\").replacingOccurrences(of: "\"", with: "\\\"")
    }
}

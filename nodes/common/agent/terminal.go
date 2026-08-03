// Host-shell terminal support for nodes.
//
// A node can open an interactive PTY shell on its OWN host (not a session
// sandbox) so the management console can drive it like an SSH session. The
// server pushes NodeTerminalOpen/Input/Resize/Close down the NodeConnect
// stream, keyed by terminal_id; the node streams PTY output back up as
// NodeTerminalOutput and reports the shell exit as NodeTerminalExit.
//
// This file is platform-agnostic: it owns the terminal registry, the
// output-pump goroutine, and the upstream framing. The actual PTY is created by
// startPlatformPTY, implemented per-OS (creack/pty on unix, ConPTY on windows).
package agent

import (
	"io"
	"log/slog"
	"os"
	"strings"
	"sync"

	agentcomposev2 "model-api/nodes/common/proto/agentcompose/v2"
)

// resolveTerminalCwd returns the working directory a shell should start in.
// An explicit cwd wins; empty means the node user's home directory
// (os.UserHomeDir()), matching the product decision that a terminal defaults to
// the user directory. If the home directory cannot be resolved, "" is returned
// so the OS picks its own default (never fatal).
func resolveTerminalCwd(cwd string) (string, error) {
	if c := strings.TrimSpace(cwd); c != "" {
		return c, nil
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return "", nil
	}
	return home, nil
}

// Default PTY window used when the open frame carries no (or a zero) size. A
// real terminal is unusable at 0x0, so we clamp to the classic 80x24.
const (
	defaultTermCols uint16 = 80
	defaultTermRows uint16 = 24
	// termReadChunk bounds one PTY read; output is streamed, so a modest buffer
	// keeps latency low without oversized frames.
	termReadChunk = 32 * 1024
)

// ptyHandle abstracts a live pseudo-terminal across platforms. Read yields the
// shell's combined output; Write feeds its stdin; Resize changes the window;
// Close kills the shell and releases the PTY; Wait blocks for the exit code.
type ptyHandle interface {
	io.ReadWriteCloser
	Resize(cols, rows uint16) error
	Wait() (exitCode int, err error)
}

// terminalSession is one open host shell.
type terminalSession struct {
	id        string
	pty       ptyHandle
	closeOnce sync.Once
}

// TerminalManager owns all host-shell terminals for one node connection,
// keyed by terminal_id, and pumps their output up the shared stream. It is
// safe for concurrent use: dispatch delivers open/input/resize/close frames
// from the single dispatch loop, while each terminal's read pump runs in its
// own goroutine.
type TerminalManager struct {
	emit   func(*agentcomposev2.NodeUpstreamFrame) error
	logger *slog.Logger

	mu    sync.Mutex
	terms map[string]*terminalSession
}

// NewTerminalManager builds a manager that emits upstream frames through emit
// (the client's EmitUpstream). logger may be nil.
func NewTerminalManager(emit func(*agentcomposev2.NodeUpstreamFrame) error, logger *slog.Logger) *TerminalManager {
	return &TerminalManager{
		emit:   emit,
		logger: logger,
		terms:  make(map[string]*terminalSession),
	}
}

// Open starts a new host shell for terminalID. shell/cwd empty pick the
// platform defaults (see startPlatformPTY). A duplicate terminalID is a no-op
// (the existing terminal stays). On failure it emits a NodeTerminalExit with
// the error so the server can close the websocket.
func (m *TerminalManager) Open(spec *agentcomposev2.NodeTerminalOpen) {
	id := spec.GetTerminalId()
	if id == "" {
		return
	}
	m.mu.Lock()
	if _, exists := m.terms[id]; exists {
		m.mu.Unlock()
		return
	}
	m.mu.Unlock()

	cols, rows := defaultTermCols, defaultTermRows
	if size := spec.GetTerminalSize(); size != nil {
		if c := uint16(size.GetCols()); c > 0 {
			cols = c
		}
		if r := uint16(size.GetRows()); r > 0 {
			rows = r
		}
	}

	pty, err := startPlatformPTY(spec.GetShell(), spec.GetCwd(), cols, rows)
	if err != nil {
		if m.logger != nil {
			m.logger.Warn("terminal open failed", "terminal_id", id, "error", err)
		}
		m.emitExit(id, -1, err.Error())
		return
	}

	sess := &terminalSession{id: id, pty: pty}
	m.mu.Lock()
	// Re-check: a racing Open for the same id could have won; if so, close ours.
	if _, exists := m.terms[id]; exists {
		m.mu.Unlock()
		_ = pty.Close()
		return
	}
	m.terms[id] = sess
	m.mu.Unlock()

	go m.pump(sess)
}

// pump streams one terminal's output up until the shell exits or the PTY
// closes, then reports the exit and removes the terminal.
func (m *TerminalManager) pump(sess *terminalSession) {
	buf := make([]byte, termReadChunk)
	for {
		n, err := sess.pty.Read(buf)
		if n > 0 {
			data := make([]byte, n)
			copy(data, buf[:n])
			if emitErr := m.emit(&agentcomposev2.NodeUpstreamFrame{
				Frame: &agentcomposev2.NodeUpstreamFrame_TerminalOutput{
					TerminalOutput: &agentcomposev2.NodeTerminalOutput{
						TerminalId: sess.id,
						Data:       data,
					},
				},
			}); emitErr != nil {
				// Stream gone (connection dropped): stop pumping. StopAll on the
				// connection drop will close the PTY.
				if m.logger != nil {
					m.logger.Debug("terminal output emit failed", "terminal_id", sess.id, "error", emitErr)
				}
				return
			}
		}
		if err != nil {
			break
		}
	}

	// The read loop ended: the shell closed its side. Reap the exit code and
	// report it, then drop the terminal from the registry.
	exitCode, waitErr := sess.pty.Wait()
	errMsg := ""
	if waitErr != nil {
		errMsg = waitErr.Error()
	}
	m.remove(sess.id)
	m.emitExit(sess.id, exitCode, errMsg)
}

// Input feeds stdin bytes to an open terminal (no-op if unknown/closed).
func (m *TerminalManager) Input(spec *agentcomposev2.NodeTerminalInput) {
	sess := m.get(spec.GetTerminalId())
	if sess == nil {
		return
	}
	if _, err := sess.pty.Write(spec.GetData()); err != nil {
		if m.logger != nil {
			m.logger.Debug("terminal input write failed", "terminal_id", sess.id, "error", err)
		}
	}
}

// Resize changes an open terminal's PTY window (no-op if unknown/closed).
func (m *TerminalManager) Resize(spec *agentcomposev2.NodeTerminalResize) {
	sess := m.get(spec.GetTerminalId())
	if sess == nil {
		return
	}
	size := spec.GetTerminalSize()
	if size == nil {
		return
	}
	cols, rows := uint16(size.GetCols()), uint16(size.GetRows())
	if cols == 0 || rows == 0 {
		return
	}
	if err := sess.pty.Resize(cols, rows); err != nil {
		if m.logger != nil {
			m.logger.Debug("terminal resize failed", "terminal_id", sess.id, "error", err)
		}
	}
}

// Close kills an open terminal's shell and releases its PTY. The pump goroutine
// then observes the closed PTY, reaps the exit, and emits NodeTerminalExit.
func (m *TerminalManager) Close(spec *agentcomposev2.NodeTerminalClose) {
	sess := m.get(spec.GetTerminalId())
	if sess == nil {
		return
	}
	sess.close()
}

// CloseAll kills every open terminal. Called on a connection drop (StopAll) so
// no orphan shells linger on the host.
func (m *TerminalManager) CloseAll() {
	m.mu.Lock()
	sessions := make([]*terminalSession, 0, len(m.terms))
	for _, sess := range m.terms {
		sessions = append(sessions, sess)
	}
	m.terms = make(map[string]*terminalSession)
	m.mu.Unlock()
	for _, sess := range sessions {
		sess.close()
	}
}

func (m *TerminalManager) get(id string) *terminalSession {
	if id == "" {
		return nil
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.terms[id]
}

func (m *TerminalManager) remove(id string) {
	m.mu.Lock()
	delete(m.terms, id)
	m.mu.Unlock()
}

func (m *TerminalManager) emitExit(id string, exitCode int, errMsg string) {
	_ = m.emit(&agentcomposev2.NodeUpstreamFrame{
		Frame: &agentcomposev2.NodeUpstreamFrame_TerminalExit{
			TerminalExit: &agentcomposev2.NodeTerminalExit{
				TerminalId: id,
				ExitCode:   int32(exitCode),
				Error:      errMsg,
			},
		},
	})
}

func (s *terminalSession) close() {
	s.closeOnce.Do(func() { _ = s.pty.Close() })
}

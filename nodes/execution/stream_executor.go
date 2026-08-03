package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"strings"
	"sync"
	"time"

	"model-api/nodes/common/agent"
	agentcomposev2 "model-api/nodes/common/proto/agentcompose/v2"
)

// hotConfigureTimeout bounds how long we wait for the runtime to ack a live
// model/mode switch before falling back to a restart. The provider control
// request (claude set_model / codex turn override / opencode session/set_mode)
// is a local stdio round-trip, so this is generous.
const hotConfigureTimeout = 15 * time.Second

// hotConfigureResult mirrors the runtime's configure_ack frame: what the
// provider actually applied, and whether it took effect without a restart.
type hotConfigureResult struct {
	appliedImmediately bool
	model              string
	mode               string
	// errMsg is the provider's own refusal reason, if any; a non-empty value
	// means the switch could not be confirmed and the caller should restart.
	errMsg string
}

// streamExecutor runs agent-compose-runtime in its long-lived "stream" mode: the
// provider process stays alive across turns, reading NDJSON input frames on
// stdin and emitting NDJSON output on stdout. This backs single-session
// multi-turn conversations. The runtime's stream mode currently supports the
// codex provider; other providers should use the one-shot localExecutor.
//
// Unlike the one-shot executors, the stream process does not exit when a turn
// finishes — it waits for the next human_message (or eof). Input frames arrive
// out-of-band via NodeSessionInput and are written to stdin through the pipe
// held here.
type streamExecutor struct {
	mgr *sessionManager

	mu     sync.Mutex
	stdin  io.WriteCloser
	seq    int
	closed bool

	// pendingAcks routes configure_ack frames (parsed off stdout) back to the
	// hotConfigure call that sent the matching configure frame, keyed by the
	// input seq that frame carried.
	acksMu      sync.Mutex
	pendingAcks map[int]chan hotConfigureResult
}

func (e *streamExecutor) start(ctx context.Context, session *nodeSession) (*execution, error) {
	runtimeBin, err := agent.LookPath("agent-compose-runtime")
	if err != nil {
		return nil, fmt.Errorf("agent-compose-runtime not found on node: %w", err)
	}
	stateRoot := session.stateRoot
	home := session.home
	for _, dir := range []string{stateRoot, home} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			return nil, fmt.Errorf("prepare %s: %w", dir, err)
		}
	}

	cmd := exec.CommandContext(ctx, runtimeBin, "stream")
	cmd.Dir = session.workDir
	cmd.Env = e.mgr.buildEnv(session)

	stdin, err := cmd.StdinPipe()
	if err != nil {
		return nil, fmt.Errorf("stdin pipe: %w", err)
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return nil, fmt.Errorf("stdout pipe: %w", err)
	}
	stderr, err := cmd.StderrPipe()
	if err != nil {
		return nil, fmt.Errorf("stderr pipe: %w", err)
	}
	if err := cmd.Start(); err != nil {
		return nil, fmt.Errorf("start provider stream: %w", err)
	}

	e.mu.Lock()
	e.stdin = stdin
	e.pendingAcks = make(map[int]chan hotConfigureResult)
	e.mu.Unlock()

	// The start frame configures the provider/model/paths for the whole session.
	// Subsequent turns arrive via deliverInput → sendFrame.
	startFrame := map[string]any{
		"v":               1,
		"seq":             e.nextSeq(),
		"type":            "start",
		"provider":        session.provider,
		"stateRoot":       stateRoot,
		"workspace":       session.workDir,
		"home":            home,
		"sessionId":       session.id,
		"editorId":        session.editorID,
		"editorSessionId": session.editorSessionID,
	}
	if model := strings.TrimSpace(session.spec.GetModel()); model != "" {
		startFrame["model"] = model
	}
	session.mu.Lock()
	mode := session.mode
	session.mu.Unlock()
	if mode != "" {
		startFrame["mode"] = mode
	}
	if err := e.writeFrame(startFrame); err != nil {
		return nil, fmt.Errorf("send start frame: %w", err)
	}

	return &execution{
		stdout: stdout,
		stderr: stderr,
		wait: func() (int, error) {
			waitErr := cmd.Wait()
			e.mu.Lock()
			e.closed = true
			e.mu.Unlock()
			// The process is gone, so no configure_ack can ever arrive. Drop every
			// waiter now (closing its channel yields the zero value =
			// appliedImmediately:false) so an in-flight switch fails over to a
			// restart immediately instead of stalling for the full ack timeout.
			e.acksMu.Lock()
			for seq, ch := range e.pendingAcks {
				close(ch)
				delete(e.pendingAcks, seq)
			}
			e.acksMu.Unlock()
			if waitErr == nil {
				return 0, nil
			}
			if exitErr, ok := waitErr.(*exec.ExitError); ok {
				return exitErr.ExitCode(), waitErr
			}
			return 1, waitErr
		},
		cleanup: func() {
			e.mu.Lock()
			if e.stdin != nil {
				_ = e.stdin.Close()
			}
			e.mu.Unlock()
		},
	}, nil
}

// deliver relays a caller input frame into the running stream process. It maps
// the NodeSessionInput kind onto the runtime's NDJSON input protocol.
func (e *streamExecutor) deliver(input *agentcomposev2.NodeSessionInput) error {
	kind := strings.TrimSpace(input.GetKind())
	switch kind {
	case "human_message", "":
		return e.writeFrame(map[string]any{
			"v":       1,
			"seq":     e.nextSeq(),
			"type":    "human_message",
			"message": input.GetText(),
		})
	case "eof":
		return e.writeFrame(map[string]any{"v": 1, "seq": e.nextSeq(), "type": "eof"})
	case "cancel":
		return e.writeFrame(map[string]any{"v": 1, "seq": e.nextSeq(), "type": "cancel"})
	default:
		return fmt.Errorf("unknown session input kind %q", kind)
	}
}

// hotConfigure sends a configure frame to the runtime and waits for its ack. The
// stdout parser routes configure_ack frames back here through pendingAcks. It
// reports what the provider actually applied and whether the change took effect
// without a restart; a timeout, write failure, or provider refusal is surfaced so
// the caller can fall back to restarting the editor.
//
// kind is "model" or "mode"; an empty kind sends a bare configure frame, which
// the runtime answers as a pure state query.
func (e *streamExecutor) hotConfigure(kind, value string) (hotConfigureResult, error) {
	frame := map[string]any{"v": 1, "type": "configure"}
	if kind != "" {
		frame[kind] = value
	}

	e.mu.Lock()
	if e.closed || e.stdin == nil {
		e.mu.Unlock()
		return hotConfigureResult{}, fmt.Errorf("stream process is not accepting input")
	}
	seq := e.seq
	e.seq++
	frame["seq"] = seq
	data, err := json.Marshal(frame)
	if err != nil {
		e.mu.Unlock()
		return hotConfigureResult{}, err
	}
	// Register the waiter before writing so an immediate ack cannot race past it.
	ackCh := make(chan hotConfigureResult, 1)
	e.acksMu.Lock()
	if e.pendingAcks == nil {
		e.pendingAcks = make(map[int]chan hotConfigureResult)
	}
	e.pendingAcks[seq] = ackCh
	e.acksMu.Unlock()
	_, writeErr := e.stdin.Write(append(data, '\n'))
	e.mu.Unlock()
	if writeErr != nil {
		e.forgetAck(seq)
		return hotConfigureResult{}, writeErr
	}

	select {
	case result := <-ackCh:
		if result.errMsg != "" {
			return result, fmt.Errorf("provider refused configure: %s", result.errMsg)
		}
		return result, nil
	case <-time.After(hotConfigureTimeout):
		e.forgetAck(seq)
		return hotConfigureResult{}, fmt.Errorf("configure ack timed out after %s", hotConfigureTimeout)
	}
}

// deliverConfigureAck hands a configure_ack frame (parsed off stdout) to the
// hotConfigure call waiting on its inputSeq. Unmatched acks are dropped: the
// waiter may have already timed out, and an ack is never load-bearing on its own.
func (e *streamExecutor) deliverConfigureAck(frame map[string]json.RawMessage) {
	raw, ok := frame["inputSeq"]
	if !ok {
		return
	}
	var inputSeq int
	if err := json.Unmarshal(raw, &inputSeq); err != nil {
		return
	}
	e.acksMu.Lock()
	ackCh, waiting := e.pendingAcks[inputSeq]
	if waiting {
		delete(e.pendingAcks, inputSeq)
	}
	e.acksMu.Unlock()
	if !waiting {
		return
	}
	result := hotConfigureResult{
		model:  jsonStringField(frame, "model"),
		mode:   jsonStringField(frame, "mode"),
		errMsg: jsonStringField(frame, "error"),
	}
	if appliedRaw, ok := frame["appliedImmediately"]; ok {
		_ = json.Unmarshal(appliedRaw, &result.appliedImmediately)
	}
	// Buffered channel with a single waiter; the default arm just guards against
	// a duplicate ack for the same seq.
	select {
	case ackCh <- result:
	default:
	}
}

func (e *streamExecutor) forgetAck(seq int) {
	e.acksMu.Lock()
	delete(e.pendingAcks, seq)
	e.acksMu.Unlock()
}

func (e *streamExecutor) writeFrame(frame map[string]any) error {
	data, err := json.Marshal(frame)
	if err != nil {
		return err
	}
	data = append(data, '\n')
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.closed || e.stdin == nil {
		return fmt.Errorf("stream process is not accepting input")
	}
	_, err = e.stdin.Write(data)
	return err
}

func (e *streamExecutor) nextSeq() int {
	e.mu.Lock()
	defer e.mu.Unlock()
	seq := e.seq
	e.seq++
	return seq
}

package main

import (
	"context"
	"errors"
	"log/slog"
	"os"

	"model-api/nodes/common/agent"
	agentcomposev2 "model-api/nodes/common/proto/agentcompose/v2"
)

// Handler is the iOS host's downstream command handler. An iOS host is a real
// NodeConnect node but runs no coding sessions and launches no nodes — it dials
// in for identity/heartbeat/version-report/self-upgrade only, and drives its
// paired iPhones over a separate device-control WebSocket. So this handler
// accepts only the upgrade frames and explicitly rejects everything else with
// an error ack, rather than letting the server's ack future time out on a
// dropped frame.
type Handler struct {
	logger *slog.Logger
}

// NewHandler builds the iOS host downstream handler.
func NewHandler(c *agent.Client) *Handler {
	return &Handler{logger: c.Logger()}
}

// ActiveSessionIDs implements agent.DownstreamHandler: an iOS host runs no
// sessions.
func (h *Handler) ActiveSessionIDs() []string { return nil }

// ActiveToolRuns implements agent.DownstreamHandler: an iOS host hosts no tunnel
// clients.
func (h *Handler) ActiveToolRuns() []*agentcomposev2.NodeActiveToolRun { return nil }

// StopAll implements agent.DownstreamHandler: nothing to quiesce — the device-
// control sidecars have their own lifecycle and reconnect independently.
func (h *Handler) StopAll() {}

// errNotSupported is the ack error returned for any frame an iOS host does not
// serve. It is a typed error so the server can distinguish "unsupported on this
// role" from a transient handler failure if it ever inspects ack errors.
var errNotSupported = errors.New("iOS host does not run sessions or launch nodes")

// HandleFrame implements agent.DownstreamHandler: accept the two upgrade frames
// (copied verbatim in shape from management/handler.go), explicitly reject the
// session/launch/terminal/host-exec frames so the server does not wait on an ack
// that never comes, and log-and-drop anything unknown.
func (h *Handler) HandleFrame(ctx context.Context, c *agent.Client, frame *agentcomposev2.NodeDownstreamFrame) {
	frameID := frame.GetServerFrameId()
	switch payload := frame.GetFrame().(type) {
	case *agentcomposev2.NodeDownstreamFrame_SelfUpgrade:
		// Download a replacement binary and restart. Ack "accepted" first (the
		// connection drops when we restart, so a post-restart ack is impossible);
		// the server confirms success by the reconnect reporting the new version.
		c.Logger().Info("self-upgrade: received command from server",
			"frame_id", frameID,
			"target_version", payload.SelfUpgrade.GetTargetVersion(),
			"download_url", payload.SelfUpgrade.GetDownloadUrl())
		c.SendAck(frameID, nil, nil)
		go func(spec *agentcomposev2.NodeSelfUpgrade) {
			if err := agent.SelfUpgrade(ctx, spec, c.Logger(), c.DownloadProxy()); err != nil {
				if agent.IsRestartExit(err) {
					c.Logger().Info("self-upgrade: restarting into new binary")
					os.Exit(0)
				}
				c.Logger().Error("self-upgrade failed", "error", err)
			}
		}(payload.SelfUpgrade)
	case *agentcomposev2.NodeDownstreamFrame_RuntimeUpgrade:
		go func(spec *agentcomposev2.NodeRuntimeUpgrade) {
			err := agent.RuntimeUpgrade(ctx, spec, c.Logger(), c.DownloadProxy())
			c.SendAck(frameID, err, nil)
		}(payload.RuntimeUpgrade)
	case *agentcomposev2.NodeDownstreamFrame_CreateSession,
		*agentcomposev2.NodeDownstreamFrame_DeleteSession,
		*agentcomposev2.NodeDownstreamFrame_ListSessions,
		*agentcomposev2.NodeDownstreamFrame_CreateExecutionNode,
		*agentcomposev2.NodeDownstreamFrame_DeleteExecutionNode,
		*agentcomposev2.NodeDownstreamFrame_TerminalOpen,
		*agentcomposev2.NodeDownstreamFrame_HostExec,
		*agentcomposev2.NodeDownstreamFrame_FileUpload,
		*agentcomposev2.NodeDownstreamFrame_ToolRunRequest:
		// These frames expect an ack. An iOS host serves none of them, so reply
		// with an error ack instead of silently dropping (which would leave the
		// server's await_ack future hanging until its timeout).
		c.SendAck(frameID, errNotSupported, nil)
	default:
		c.Logger().Warn("unexpected downstream frame for ios host", "frame_id", frameID)
	}
}

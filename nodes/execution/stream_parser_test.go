package main

import (
	"encoding/json"
	"testing"

	agentcomposev2 "model-api/nodes/common/proto/agentcompose/v2"
)

func TestEmitStructuredEventExtractsAgentID(t *testing.T) {
	var got *agentcomposev2.NodeUpstreamFrame
	m := newSessionManager(sessionOptions{}, testLogger(), noopEmit, noopEmit, func(frame *agentcomposev2.NodeUpstreamFrame) error {
		got = frame
		return nil
	}, noopEmit)
	session := &nodeSession{id: "session-1"}
	// Verbatim-SDK-message shape (Claude): agent_id lifted to the frame top
	// level, the untouched SDK message under "message".
	rawLine := `{"type":"agent_event","agent_id":"call_abc","message":{"type":"assistant","parent_tool_use_id":"call_abc","subagent_type":"claude","uuid":"u1"}}`
	var frame map[string]json.RawMessage
	if err := json.Unmarshal([]byte(rawLine), &frame); err != nil {
		t.Fatal(err)
	}

	m.emitStructuredEvent(session, "agent_event", frame, rawLine)

	if got == nil || got.GetSessionEvent() == nil {
		t.Fatal("expected structured session event")
	}
	evt := got.GetSessionEvent()
	if evt.GetSessionId() != "session-1" {
		t.Fatalf("session id = %q, want session-1", evt.GetSessionId())
	}
	if evt.GetEventType() != "agent_event" {
		t.Fatalf("event type = %q, want agent_event", evt.GetEventType())
	}
	if evt.GetItemType() != "assistant" {
		t.Fatalf("item type = %q, want assistant (SDK message type)", evt.GetItemType())
	}
	if evt.GetAgentId() != "call_abc" {
		t.Fatalf("agent id = %q, want call_abc", evt.GetAgentId())
	}
	if evt.GetPayloadJson() != rawLine {
		t.Fatalf("payload json changed")
	}
}

// Root-agent frames carry an empty agent_id; Codex-shaped item frames still
// resolve item_type from event.item.type.
func TestEmitStructuredEventRootAndCodexShapes(t *testing.T) {
	for _, tc := range []struct {
		name         string
		rawLine      string
		wantAgentID  string
		wantItemType string
	}{
		{
			name:         "root agent verbatim message",
			rawLine:      `{"type":"agent_event","agent_id":"","message":{"type":"stream_event","parent_tool_use_id":null}}`,
			wantAgentID:  "",
			wantItemType: "stream_event",
		},
		{
			name:         "codex shaped item",
			rawLine:      `{"type":"agent_event","event":{"item":{"id":"i1","type":"command_execution"}}}`,
			wantAgentID:  "",
			wantItemType: "command_execution",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var got *agentcomposev2.NodeUpstreamFrame
			m := newSessionManager(sessionOptions{}, testLogger(), noopEmit, noopEmit, func(frame *agentcomposev2.NodeUpstreamFrame) error {
				got = frame
				return nil
			}, noopEmit)
			var frame map[string]json.RawMessage
			if err := json.Unmarshal([]byte(tc.rawLine), &frame); err != nil {
				t.Fatal(err)
			}

			m.emitStructuredEvent(&nodeSession{id: "s"}, "agent_event", frame, tc.rawLine)

			if got == nil || got.GetSessionEvent() == nil {
				t.Fatal("expected structured session event")
			}
			if id := got.GetSessionEvent().GetAgentId(); id != tc.wantAgentID {
				t.Fatalf("agent id = %q, want %q", id, tc.wantAgentID)
			}
			if it := got.GetSessionEvent().GetItemType(); it != tc.wantItemType {
				t.Fatalf("item type = %q, want %q", it, tc.wantItemType)
			}
		})
	}
}

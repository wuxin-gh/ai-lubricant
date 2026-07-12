"""Test content-detection helpers against the user's LITERAL pasted chunks."""
import sys
sys.path.insert(0, ".")

from main import _chunk_has_stream_content, _response_has_content, _usage_has_zero_completion, _extract_usage_payload, _stream_payloads

# User's literal chunks (as our server would receive them from upstream, one SSE event each)
LITERAL = [
    'data: {"id":"chatcmpl-9682a32d","choices":[{"index":0,"delta":{"content":"The","role":"assistant"},"finish_reason":null,"logprobs":null}],"created":1783734249,"model":"z-ai/glm-5.2","service_tier":null,"system_fingerprint":null,"object":"chat.completion.chunk","usage":null}\n\n',
    'data: {"id":"chatcmpl-9682a32d","choices":[{"index":0,"delta":{"content":" classifier is temporarily","role":"assistant"},"finish_reason":null,"logprobs":null}],"created":1783734249,"model":"z-ai/glm-5.2","object":"chat.completion.chunk","usage":null}\n\n',
    'data: {"id":"chatcmpl-9682a32d","choices":[{"index":0,"delta":{"content":"","tool_calls":[{"index":0,"id":"62ded5f5","type":"function","function":{"name":"Read","arguments":"{}"}}],"role":"assistant"},"finish_reason":"tool_calls","logprobs":null}],"created":1783734249,"model":"z-ai/glm-5.2","object":"chat.completion.chunk","usage":null}\n\n',
    'data: [DONE]\n\n',
]

print("Per-chunk detection on user's LITERAL upstream SSE:")
any_content = False
for i, ev in enumerate(LITERAL):
    has_stream = _chunk_has_stream_content(ev)
    # also test _response_has_content on the parsed dict payloads
    resp = any(_response_has_content(d) for d in _stream_payloads(ev))
    usage_zero = []
    for d in _stream_payloads(ev):
        u = _extract_usage_payload(d)
        usage_zero.append(None if u is None else _usage_has_zero_completion(u))
    any_content = any_content or has_stream
    tag = ev.split("delta")[0][:35] if "delta" in ev else ev.strip()[:20]
    print(f"  [{i}] stream_content={has_stream}  response_content={resp}  usage_zero={usage_zero}")

print(f"\nAny chunk detected as content: {any_content}")
print("=> If True, stream_had_content=True in _chat_with_retry, so _validate_stream_completion can NOT raise.")

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DeepSeek /api/v0 client (Python)

Features:
- create_session()
- get_pow_for_target() -> compute answer, build x-ds-pow-response
- upload_file() -> multipart upload with required headers
- call_completion_stream()/call_completion_non_stream()
- Completion payload format aligned with promptcompat.CompletionPayload
"""

import base64
import json
import math
import requests
import time
from typing import Any, Dict, List, Optional, Tuple

# -------------------------
# Config / Endpoints
# -------------------------
DEEPSEEK_HOST = "chat.deepseek.com"
DEEPSEEK_BASE = f"https://{DEEPSEEK_HOST}"
CREATE_SESSION_URL = DEEPSEEK_BASE + "/api/v0/chat_session/create"
CREATE_POW_URL = DEEPSEEK_BASE + "/api/v0/chat/create_pow_challenge"
COMPLETION_URL = DEEPSEEK_BASE + "/api/v0/chat/completion"
CONTINUE_URL = DEEPSEEK_BASE + "/api/v0/chat/continue"
UPLOAD_FILE_URL = DEEPSEEK_BASE + "/api/v0/file/upload_file"

# Replace with your token
DEEPSEEK_TOKEN = "W0aozP9fimyNYQiBkldCjFYrULn1ycx9A+O2QdCye16iUyhLTY5CtAOzO8/9shOJ"

# Base headers from constants_shared.json
BASE_HEADERS = {
    "Host": DEEPSEEK_HOST,
    "Accept": "application/json",
    "Content-Type": "application/json",
    "accept-charset": "UTF-8",
    # The library sets x-client-* and User-Agent; mirrors constants_shared.json
    "User-Agent": "DeepSeek/2.0.4 Android/35",
    "x-client-platform": "android",
    "x-client-version": "2.0.4",
    "x-client-locale": "zh_CN",
}


def auth_headers(token: str, pow_header: Optional[str] = None, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    h = dict(BASE_HEADERS)
    h["Authorization"] = "Bearer " + token
    if pow_header:
        h["x-ds-pow-response"] = pow_header
    if extra:
        h.update(extra)
    return h


# -------------------------
# Utilities: payload builder consistent with promptcompat.StandardRequest.CompletionPayload
# -------------------------
def build_completion_payload(
    session_id: str,
    final_prompt: str,
    resolved_model: Optional[str] = None,
    thinking: bool = False,
    search: bool = False,
    ref_file_ids: Optional[List[str]] = None,
    pass_through: Optional[Dict[str, Any]] = None,
    parent_message_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Build payload similar to promptcompat.StandardRequest.CompletionPayload(sessionID)
    model_type is derived simply from resolved_model naming convention here (mirror of config.GetModelType).
    For simplicity, we map common model name patterns:
      - contains 'pro' -> expert
      - contains 'vision' -> vision
      - default -> default
    """
    model_id = resolved_model or ""
    model_type = "default"
    if model_id:
        mid = model_id.lower()
        if "pro" in mid:
            model_type = "expert"
        elif "vision" in mid:
            model_type = "vision"
        elif mid.endswith("-nothinking"):
            model_type = "default"

    ref_file_ids_out: List[Any] = []
    if ref_file_ids:
        for fid in ref_file_ids:
            if fid:
                ref_file_ids_out.append(fid)

    payload: Dict[str, Any] = {
        "chat_session_id": session_id,
        "model_type": model_type,
        "parent_message_id": parent_message_id,  # null/None will be serialized as JSON null
        "prompt": final_prompt,
        "ref_file_ids": ref_file_ids_out,
        "thinking_enabled": bool(thinking),
        "search_enabled": bool(search),
    }
    if pass_through:
        payload.update(pass_through)
    return payload


# -------------------------
# PoW solver ported from pow/deepseek_pow.go (DeepSeekHashV1 variant)
# -------------------------
# We port keccakF23 and SolvePow logic. This is a direct translation; correctness depends on exactness.

MASK64 = (1 << 64) - 1


def rotl64(x: int, n: int) -> int:
    n &= 63
    return ((x << n) & MASK64) | ((x & MASK64) >> (64 - n))


def keccak_f23_state_transform(s: List[int]) -> None:
    """
    In-place transform s (list of 25 uint64) following keccak-f but skipping round 0 (do rounds 1..23).
    Port of keccakF23 from Go.
    """
    # temporary locals
    for r in range(1, 24):  # 1..23 inclusive
        # compute c0..c4
        c0 = s[0] ^ s[5] ^ s[10] ^ s[15] ^ s[20]
        c1 = s[1] ^ s[6] ^ s[11] ^ s[16] ^ s[21]
        c2 = s[2] ^ s[7] ^ s[12] ^ s[17] ^ s[22]
        c3 = s[3] ^ s[8] ^ s[13] ^ s[18] ^ s[23]
        c4 = s[4] ^ s[9] ^ s[14] ^ s[19] ^ s[24]
        d0 = c4 ^ rotl64(c1, 1)
        d1 = c0 ^ rotl64(c2, 1)
        d2 = c1 ^ rotl64(c3, 1)
        d3 = c2 ^ rotl64(c4, 1)
        d4 = c3 ^ rotl64(c0, 1)
        s[0] ^= d0
        s[5] ^= d0
        s[10] ^= d0
        s[15] ^= d0
        s[20] ^= d0
        s[1] ^= d1
        s[6] ^= d1
        s[11] ^= d1
        s[16] ^= d1
        s[21] ^= d1
        s[2] ^= d2
        s[7] ^= d2
        s[12] ^= d2
        s[17] ^= d2
        s[22] ^= d2
        s[3] ^= d3
        s[8] ^= d3
        s[13] ^= d3
        s[18] ^= d3
        s[23] ^= d3
        s[4] ^= d4
        s[9] ^= d4
        s[14] ^= d4
        s[19] ^= d4
        s[24] ^= d4

        # theta + rho+pi (inline)
        b = [0] * 25
        b[0] = s[0]
        b[10] = rotl64(s[1], 1)
        b[20] = rotl64(s[2], 62)
        b[5] = rotl64(s[3], 28)
        b[15] = rotl64(s[4], 27)
        b[16] = rotl64(s[5], 36)
        b[1] = rotl64(s[6], 44)
        b[11] = rotl64(s[7], 6)
        b[21] = rotl64(s[8], 55)
        b[6] = rotl64(s[9], 20)
        b[7] = rotl64(s[10], 3)
        b[17] = rotl64(s[11], 10)
        b[2] = rotl64(s[12], 43)
        b[12] = rotl64(s[13], 25)
        b[22] = rotl64(s[14], 39)
        b[23] = rotl64(s[15], 41)
        b[13] = rotl64(s[16], 45)
        b[3] = rotl64(s[17], 15)
        b[14] = rotl64(s[18], 21)
        b[24] = rotl64(s[19], 8)
        b[4] = rotl64(s[20], 18)
        b[9] = rotl64(s[21], 2)
        b[19] = rotl64(s[22], 61)
        b[18] = rotl64(s[23], 56)
        b[8] = rotl64(s[24], 14)

        # chi step (nonlinear)
        for i in range(25):
            s[i] = b[i] ^ ((~b[(i + 5) % 25]) & b[(i + 10) % 25]) & MASK64


def build_prefix(salt: str, expire_at: int) -> bytes:
    return f"{salt}_{expire_at}_".encode("utf-8")


def deepseek_hash_v1(input_bytes: bytes) -> bytes:
    # This function reproduces the parts used by SolvePow; but we implement SolvePow directly.
    # Provided for completeness; not used separately here.
    raise NotImplementedError("Use SolvePow which computes hash via keccak_f23 path.")


def solve_pow(challenge_hex: str, salt: str, expire_at: int, difficulty: int) -> int:
    """
    Port of SolvePow from Go to Python.
    Returns answer (nonce) such that DeepSeekHashV1(prefix + str(answer)) == challenge (hex).
    """
    if len(challenge_hex) != 64:
        raise ValueError("challenge must be 64 hex chars")
    target = bytes.fromhex(challenge_hex)
    # break target into four little-endian uint64s
    t0 = int.from_bytes(target[0:8], "little")
    t1 = int.from_bytes(target[8:16], "little")
    t2 = int.from_bytes(target[16:24], "little")
    t3 = int.from_bytes(target[24:32], "little")

    prefix = build_prefix(salt, expire_at)
    rate = 136
    base_state = [0] * 25
    off = 0
    # absorb full rate-sized chunks
    while off + rate <= len(prefix):
        for i in range(rate // 8):
            chunk = prefix[off + i * 8: off + (i + 1) * 8]
            base_state[i] ^= int.from_bytes(chunk, "little")
        keccak_f23_state_transform(base_state)
        off += rate
    tail_len = len(prefix) - off
    tail = bytearray(rate)
    if tail_len > 0:
        tail[:tail_len] = prefix[off:]
    # preallocate numBuf 20 bytes right-aligned decimal representation
    num_buf = bytearray(20)

    # iterate nonce n in [0, difficulty)
    for n in range(0, difficulty):
        # check cancel yields in Go; here we don't have context cancellation.
        v = n
        pos = 20
        if v == 0:
            pos -= 1
            num_buf[pos] = ord('0')
        else:
            vv = v
            while vv > 0:
                pos -= 1
                num_buf[pos] = ord('0') + (vv % 10)
                vv //= 10
        num_len = 20 - pos
        s = list(base_state)  # copy
        total_tail = tail_len + num_len
        if total_tail < rate:
            buf = bytearray(rate)
            if tail_len > 0:
                buf[0:tail_len] = tail[0:tail_len]
            buf[tail_len:total_tail] = num_buf[pos:pos + num_len]
            buf[total_tail] = 0x06
            buf[rate - 1] |= 0x80
            for i in range(rate // 8):
                s[i] ^= int.from_bytes(buf[i * 8:(i + 1) * 8], "little")
            keccak_f23_state_transform(s)
        else:
            buf = bytearray(rate)
            if tail_len > 0:
                buf[0:tail_len] = tail[0:tail_len]
            # fill to rate from num_buf
            need = rate - tail_len
            buf[tail_len:rate] = num_buf[pos:pos + need]
            for i in range(rate // 8):
                s[i] ^= int.from_bytes(buf[i * 8:(i + 1) * 8], "little")
            keccak_f23_state_transform(s)
            buf2 = bytearray(rate)
            rem = total_tail - rate
            buf2[0:rem] = num_buf[pos + need: pos + need + rem]
            buf2[rem] = 0x06
            buf2[rate - 1] |= 0x80
            for i in range(rate // 8):
                s[i] ^= int.from_bytes(buf2[i * 8:(i + 1) * 8], "little")
            keccak_f23_state_transform(s)
        # compare first 4 words
        if s[0] == t0 and s[1] == t1 and s[2] == t2 and s[3] == t3:
            return n
    raise RuntimeError("pow: no solution within difficulty")


def build_pow_header(challenge_obj: Dict[str, Any], answer: int) -> str:
    payload = {
        "algorithm": challenge_obj.get("algorithm"),
        "challenge": challenge_obj.get("challenge"),
        "salt": challenge_obj.get("salt"),
        "answer": answer,
        "signature": challenge_obj.get("signature"),
        "target_path": challenge_obj.get("target_path"),
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


# -------------------------
# DeepSeek HTTP helpers
# -------------------------
def create_session(token: str) -> str:
    headers = auth_headers(token)
    body = {"agent": "chat"}
    r = requests.post(CREATE_SESSION_URL, headers=headers, json=body, timeout=15)
    r.raise_for_status()
    j = r.json()
    # extractCreateSessionID compatibility
    data = j.get("data", {})
    biz = data.get("biz_data", {}) if isinstance(data, dict) else {}
    sid = biz.get("id", "")
    if sid and str(sid).strip():
        return str(sid).strip()
    chat_session = biz.get("chat_session", {})
    if isinstance(chat_session, dict):
        s2 = chat_session.get("id", "")
        if s2 and str(s2).strip():
            return str(s2).strip()
    raise RuntimeError("create_session: no session id in response")


def get_pow_for_target(token: str, target_path: str = "/api/v0/chat/completion") -> Tuple[str, Dict[str, Any]]:
    """
    Calls create_pow_challenge then solves challenge locally and returns pow_header and the raw challenge object.
    """
    headers = auth_headers(token)
    body = {"target_path": target_path}
    r = requests.post(CREATE_POW_URL, headers=headers, json=body, timeout=15)
    r.raise_for_status()
    j = r.json()
    data = (j.get("data") or {})
    biz = data.get("biz_data") or {}
    challenge = biz.get("challenge")
    if not challenge:
        raise RuntimeError("create_pow_challenge returned no challenge")
    # challenge expected to be object with algorithm/challenge/salt/expire_at/difficulty/signature/target_path
    alg = challenge.get("algorithm")
    if alg != "DeepSeekHashV1":
        raise RuntimeError(f"unsupported algorithm: {alg}")
    ch_hex = challenge.get("challenge")
    salt = challenge.get("salt")
    expire_at = int(challenge.get("expire_at", 0) or 0)
    difficulty = int(challenge.get("difficulty", 0) or 0)
    if difficulty == 0:
        difficulty = 144000
    # Compute answer (this may be slow)
    answer = solve_pow(ch_hex, salt, expire_at, difficulty)
    pow_header = build_pow_header(challenge, answer)
    return pow_header, challenge


# -------------------------
# Upload file flow
# -------------------------
def upload_file(token: str, filepath: str, purpose: str = "assistants", model_type: Optional[str] = None, thinking_enabled: bool = True) -> Dict[str, Any]:
    # read file
    with open(filepath, "rb") as f:
        data = f.read()
    # get pow for upload target path
    pow_header, _challenge = get_pow_for_target(token, "/api/v0/file/upload_file")
    # build headers: authHeaders + x-ds-pow-response + x-file-size + x-thinking-enabled + optional x-model-type
    extra = {
        "x-ds-pow-response": pow_header,
        "x-file-size": str(len(data)),
        "x-thinking-enabled": "1" if thinking_enabled else "0",
    }
    if model_type:
        extra["x-model-type"] = model_type
    headers = auth_headers(token, None)  # requests prepares Content-Type via files
    # merge custom headers (but do not override Content-Type that requests will set)
    for k, v in extra.items():
        headers[k] = v
    # do multipart upload via requests
    files = {
        "file": (filepath.split("/")[-1], data),
    }
    # Note: requests will set Content-Type multipart/form-data automatically
    resp = requests.post(UPLOAD_FILE_URL, headers=headers, files=files, timeout=120)
    resp.raise_for_status()
    return resp.json()


# -------------------------
# Completion calls (stream / non-stream)
# -------------------------
def call_completion_non_stream(token: str, pow_header: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    headers = auth_headers(token, pow_header)
    r = requests.post(COMPLETION_URL, headers=headers, json=payload, timeout=60)
    r.raise_for_status()
    # Non-stream API may still be SSE-like; but when stream=false, assume JSON
    try:
        return r.json()
    finally:
        r.close()


def call_completion_stream(token: str, pow_header: str, payload: Dict[str, Any], on_chunk=None, timeout: Optional[int] = None):
    """
    Stream handler: yields parsed JSON chunk objects for lines 'data: {...}\n\n' and stops on [DONE]
    on_chunk is optional callback(chunk_obj)
    """
    headers = auth_headers(token, pow_header)
    with requests.post(COMPLETION_URL, headers=headers, json=payload, stream=True, timeout=timeout or 0) as r:
        r.raise_for_status()
        # iterate lines; SSE format uses "data: <payload>\n\n"
        for raw_line in r.iter_lines(decode_unicode=True):
            if raw_line is None:
                continue
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("data:"):
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    # final
                    return
                try:
                    obj = json.loads(data)
                except Exception:
                    # Non-JSON data frame
                    if on_chunk:
                        on_chunk({"raw": data})
                    else:
                        print("SSE raw:", data)
                    continue
                if on_chunk:
                    on_chunk(obj)
                else:
                    print("SSE chunk:", json.dumps(obj, ensure_ascii=False))
            else:
                # other SSE fields
                pass


# -------------------------
# Example usage
# -------------------------
def example_usage_stream():
    token = DEEPSEEK_TOKEN
    # 1. create session
    session_id = create_session(token)
    print("session:", session_id)
    # 2. get pow header for completion
    pow_header, challenge = get_pow_for_target(token, "/api/v0/chat/completion")
    print("pow header:", pow_header[:32], "... (len", len(pow_header), ")")
    # 3. build payload following promptcompat.CompletionPayload
    final_prompt = "请用一句话总结广州今天的天气。"
    payload = build_completion_payload(
        session_id=session_id,
        final_prompt=final_prompt,
        resolved_model="deepseek-v4-flash",
        thinking=False,
        search=False,
        ref_file_ids=None,
        pass_through={"temperature": 0.2},
    )
    payload["stream"] = True  # DS expects stream mode if we want SSE, but in server path the wrapper may handle it
    # 4. call stream
    def on_chunk(c):
        print("CHUNK:", c)
    call_completion_stream(token, pow_header, payload, on_chunk=on_chunk)


def example_upload_and_completion():
    token = DEEPSEEK_TOKEN
    # upload file and get returned info
    up = upload_file(token, "example.txt", purpose="assistants", model_type="vision", thinking_enabled=True)
    print("upload resp:", json.dumps(up, ensure_ascii=False))
    # Extract file id if present (response shapes vary)
    file_id = None
    try:
        data = up.get("data") or {}
        biz = data.get("biz_data") or {}
        # try nested keys commonly used
        if "file" in biz:
            file_id = biz["file"].get("file_id") or biz["file"].get("id")
        elif "file_id" in biz:
            file_id = biz.get("file_id")
    except Exception:
        file_id = None
    print("file_id:", file_id)


if __name__ == "__main__":
    # Uncomment to run examples:
    example_usage_stream()
    # example_upload_and_completion()
    pass
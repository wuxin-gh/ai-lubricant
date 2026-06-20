"""
DeepSeek API Client - Python implementation
Based on ds2api Go project, translated to Python for direct API calling.

This module provides a pure Python client for interacting with DeepSeek chat API,
including authentication, chat completion, session management, and file upload.
"""

import base64
import contextlib
import hashlib
import json
import struct
import time
import zlib
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union
from urllib.parse import urlencode, urljoin, urlparse, quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# =============================================================================
# Constants and Configuration
# =============================================================================

DEEPSEEK_HOST = "chat.deepseek.com"
DEEPSEEK_BASE_URL = "https://chat.deepseek.com"

# API Endpoints
DEEPSEEK_LOGIN_URL = f"{DEEPSEEK_BASE_URL}/api/v0/users/login"
DEEPSEEK_CREATE_SESSION_URL = f"{DEEPSEEK_BASE_URL}/api/v0/chat_session/create"
DEEPSEEK_CREATE_POW_URL = f"{DEEPSEEK_BASE_URL}/api/v0/chat/create_pow_challenge"
DEEPSEEK_COMPLETION_URL = f"{DEEPSEEK_BASE_URL}/api/v0/chat/completion"
DEEPSEEK_CONTINUE_URL = f"{DEEPSEEK_BASE_URL}/api/v0/chat/continue"
DEEPSEEK_UPLOAD_FILE_URL = f"{DEEPSEEK_BASE_URL}/api/v0/file/upload_file"
DEEPSEEK_FETCH_FILES_URL = f"{DEEPSEEK_BASE_URL}/api/v0/file/fetch_files"
DEEPSEEK_FETCH_SESSION_URL = f"{DEEPSEEK_BASE_URL}/api/v0/chat_session/fetch_page"
DEEPSEEK_DELETE_SESSION_URL = f"{DEEPSEEK_BASE_URL}/api/v0/chat_session/delete"
DEEPSEEK_DELETE_ALL_SESSIONS_URL = f"{DEEPSEEK_BASE_URL}/api/v0/chat_session/delete_all"

DEEPSEEK_COMPLETION_TARGET_PATH = "/api/v0/chat/completion"
DEEPSEEK_UPLOAD_TARGET_PATH = "/api/v0/file/upload_file"

# Client Constants
CLIENT_VERSION = "2.0.4"
CLIENT_PLATFORM = "android"
ANDROID_API_LEVEL = "35"
CLIENT_LOCALE = "zh_CN"

# Base Headers
BASE_HEADERS = {
    "Host": DEEPSEEK_HOST,
    "Accept": "application/json",
    "Content-Type": "application/json",
    "accept-charset": "UTF-8",
    "User-Agent": f"DeepSeek/{CLIENT_VERSION} Android/{ANDROID_API_LEVEL}",
    "x-client-platform": CLIENT_PLATFORM,
    "x-client-version": CLIENT_VERSION,
    "x-client-locale": CLIENT_LOCALE,
}


# =============================================================================
# Data Classes
# =============================================================================

@dataclass
class Account:
    """Account credentials for DeepSeek login."""
    email: str = ""
    mobile: str = ""
    password: str = ""
    token: str = ""
    proxy_id: str = ""


@dataclass
class ProxyConfig:
    """Proxy configuration."""
    id: str = ""
    type: str = ""  # "socks5" or "http"
    host: str = ""
    port: int = 0
    username: str = ""
    password: str = ""


@dataclass
class SessionInfo:
    """Chat session information."""
    id: str = ""
    title: str = ""
    title_type: str = ""
    pinned: bool = False
    updated_at: float = 0.0


@dataclass
class SessionStats:
    """Session statistics."""
    account_id: str = ""
    first_page_count: int = 0
    pinned_count: int = 0
    has_more: bool = False
    success: bool = False
    error_message: str = ""


@dataclass
class UploadFileRequest:
    """File upload request."""
    filename: str = ""
    content_type: str = ""
    purpose: str = ""
    model_type: str = ""
    data: bytes = b""


@dataclass
class UploadFileResult:
    """File upload result."""
    id: str = ""
    filename: str = ""
    bytes: int = 0
    status: str = ""
    purpose: str = ""
    account_id: str = ""
    is_image: bool = False
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class DeleteSessionResult:
    """Session deletion result."""
    session_id: str = ""
    success: bool = False
    error_message: str = ""


@dataclass
class RequestFailure:
    """Request failure details."""
    op: str = ""
    kind: str = ""  # "direct_unauthorized" or "managed_unauthorized"
    message: str = ""

    def __str__(self) -> str:
        if self.op and self.message:
            return f"{self.op}: {self.message}"
        elif self.op:
            return f"{self.op} failed"
        elif self.message:
            return self.message
        return "request failed"


# =============================================================================
# Proof of Work (DeepSeekHashV1)
# =============================================================================

# Keccak-f[1600] round constants (rounds 1-23, skipping round 0)
KECCAK_RC = [
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000,
    0x000000000000808B, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
]


def rotl64(v: int, k: int) -> int:
    """Rotate left 64-bit value."""
    return ((v << k) | (v >> (64 - k))) & 0xFFFFFFFFFFFFFFFF


def keccak_f23(state: List[int]) -> None:
    """
    Keccak-f[1600] permutation, but only rounds 1-23 (skipping round 0).
    This is the DeepSeekHashV1 modification of SHA3-256.
    """
    # Unpack state (25 uint64s)
    a = state.copy()

    for r in range(1, 24):
        # Theta step
        c = [a[0] ^ a[5] ^ a[10] ^ a[15] ^ a[20],
             a[1] ^ a[6] ^ a[11] ^ a[16] ^ a[21],
             a[2] ^ a[7] ^ a[12] ^ a[17] ^ a[22],
             a[3] ^ a[8] ^ a[13] ^ a[18] ^ a[23],
             a[4] ^ a[9] ^ a[14] ^ a[19] ^ a[24]]

        d = [c[4] ^ rotl64(c[1], 1),
             c[0] ^ rotl64(c[2], 1),
             c[1] ^ rotl64(c[3], 1),
             c[2] ^ rotl64(c[4], 1),
             c[3] ^ rotl64(c[0], 1)]

        for i in range(5):
            a[i] ^= d[0]
            a[i + 5] ^= d[1]
            a[i + 10] ^= d[2]
            a[i + 15] ^= d[3]
            a[i + 20] ^= d[4]

        # Rho and Pi steps
        b = [0] * 25
        b[0] = a[0]
        b[10] = rotl64(a[1], 1)
        b[20] = rotl64(a[2], 62)
        b[5] = rotl64(a[3], 28)
        b[15] = rotl64(a[4], 27)
        b[16] = rotl64(a[5], 36)
        b[1] = rotl64(a[6], 44)
        b[11] = rotl64(a[7], 6)
        b[21] = rotl64(a[8], 55)
        b[6] = rotl64(a[9], 20)
        b[7] = rotl64(a[10], 3)
        b[17] = rotl64(a[11], 10)
        b[2] = rotl64(a[12], 43)
        b[12] = rotl64(a[13], 25)
        b[22] = rotl64(a[14], 39)
        b[23] = rotl64(a[15], 41)
        b[8] = rotl64(a[16], 45)
        b[18] = rotl64(a[17], 15)
        b[3] = rotl64(a[18], 21)
        b[13] = rotl64(a[19], 8)
        b[14] = rotl64(a[20], 18)
        b[24] = rotl64(a[21], 2)
        b[9] = rotl64(a[22], 61)
        b[19] = rotl64(a[23], 56)
        b[4] = rotl64(a[24], 14)

        # Chi step
        for y in range(5):
            for x in range(5):
                idx = y * 5 + x
                a[idx] = b[idx] ^ ((~b[(y * 5 + (x + 1) % 5)] & b[(y * 5 + (x + 2) % 5)]))

        # Iota step
        a[0] ^= KECCAK_RC[r]

    # Update state
    for i in range(25):
        state[i] = a[i]


def deepseek_hash_v1(data: bytes) -> bytes:
    """
    DeepSeekHashV1 - Modified SHA3-256 that skips round 0 of Keccak-f[1600].
    Returns 32-byte hash.
    """
    rate = 136  # 1088 bits / 8 = 136 bytes for SHA3-256
    state = [0] * 25  # 25 uint64s (1600 bits)

    # Absorb phase
    offset = 0
    while offset + rate <= len(data):
        for i in range(rate // 8):
            state[i] ^= struct.unpack('<Q', data[offset + i * 8:offset + i * 8 + 8])[0]
        keccak_f23(state)
        offset += rate

    # Padding
    remaining = len(data) - offset
    final_block = bytearray(rate)
    final_block[:remaining] = data[offset:]
    final_block[remaining] = 0x06  # SHA3 domain separator
    final_block[rate - 1] |= 0x80  # Padding

    for i in range(rate // 8):
        state[i] ^= struct.unpack('<Q', final_block[i * 8:i * 8 + 8])[0]
    keccak_f23(state)

    # Squeeze phase - output 32 bytes (256 bits)
    output = bytearray(32)
    for i in range(4):
        struct.pack_into('<Q', output, i * 8, state[i])

    return bytes(output)


def build_pow_prefix(salt: str, expire_at: int) -> str:
    """Build prefix string for PoW computation."""
    return f"{salt}_{expire_at}_"


def solve_pow(challenge_hex: str, salt: str, expire_at: int, difficulty: int = 144000) -> int:
    """
    Solve DeepSeek Proof of Work challenge.
    Searches for nonce in [0, difficulty) such that:
    DeepSeekHashV1(prefix + str(nonce)) == challenge

    Args:
        challenge_hex: 64-character hex string (32 bytes)
        salt: Salt string from challenge
        expire_at: Expiration timestamp
        difficulty: Maximum nonce to try (default 144000)

    Returns:
        The nonce that satisfies the challenge

    Raises:
        ValueError: If no solution found or invalid challenge
    """
    if len(challenge_hex) != 64:
        raise ValueError("Challenge must be 64 hex characters")

    target = bytes.fromhex(challenge_hex)
    t0, t1, t2, t3 = struct.unpack('<QQQQ', target)

    prefix = build_pow_prefix(salt, expire_at).encode('utf-8')
    rate = 136

    # Pre-absorb prefix into base state
    base_state = [0] * 25
    offset = 0
    while offset + rate <= len(prefix):
        for i in range(rate // 8):
            base_state[i] ^= struct.unpack('<Q', prefix[offset + i * 8:offset + i * 8 + 8])[0]
        keccak_f23(base_state)
        offset += rate

    tail_len = len(prefix) - offset
    tail = bytearray(rate)
    tail[:tail_len] = prefix[offset:]

    # Search for nonce
    for nonce in range(difficulty):
        nonce_bytes = str(nonce).encode('utf-8')
        state = base_state.copy()
        total_tail = tail_len + len(nonce_bytes)

        if total_tail < rate:
            buf = bytearray(rate)
            buf[:tail_len] = tail[:tail_len]
            buf[tail_len:total_tail] = nonce_bytes
            buf[total_tail] = 0x06
            buf[rate - 1] |= 0x80
            for i in range(rate // 8):
                state[i] ^= struct.unpack('<Q', buf[i * 8:i * 8 + 8])[0]
            keccak_f23(state)
        else:
            # Two blocks needed
            buf1 = bytearray(rate)
            buf1[:tail_len] = tail[:tail_len]
            buf1[tail_len:rate] = nonce_bytes[:rate - tail_len]
            for i in range(rate // 8):
                state[i] ^= struct.unpack('<Q', buf1[i * 8:i * 8 + 8])[0]
            keccak_f23(state)

            buf2 = bytearray(rate)
            remaining_nonce = nonce_bytes[rate - tail_len:]
            buf2[:len(remaining_nonce)] = remaining_nonce
            buf2[len(remaining_nonce)] = 0x06
            buf2[rate - 1] |= 0x80
            for i in range(rate // 8):
                state[i] ^= struct.unpack('<Q', buf2[i * 8:i * 8 + 8])[0]
            keccak_f23(state)

        if state[0] == t0 and state[1] == t1 and state[2] == t2 and state[3] == t3:
            return nonce

    raise ValueError(f"No solution found within difficulty {difficulty}")


def build_pow_header(challenge: Dict[str, Any], answer: int) -> str:
    """
    Build the x-ds-pow-response header from challenge and answer.

    Args:
        challenge: Challenge dict with algorithm, challenge, salt, signature, target_path
        answer: The nonce solution

    Returns:
        Base64-encoded JSON string for x-ds-pow-response header
    """
    payload = {
        "algorithm": challenge.get("algorithm"),
        "challenge": challenge.get("challenge"),
        "salt": challenge.get("salt"),
        "answer": answer,
        "signature": challenge.get("signature"),
        "target_path": challenge.get("target_path"),
    }
    json_bytes = json.dumps(payload).encode('utf-8')
    return base64.b64encode(json_bytes).decode('utf-8')


# =============================================================================
# DeepSeek Client
# =============================================================================

class DeepSeekClient:
    """
    DeepSeek API Client for interacting with DeepSeek chat services.

    Provides methods for:
    - Authentication (login)
    - Chat completion (streaming)
    - Session management (create, list, delete)
    - File upload and status checking
    - Proof of Work handling
    """

    def __init__(
        self,
        token: str = "",
        proxy: Optional[ProxyConfig] = None,
        timeout: int = 60,
        stream_timeout: int = 0,  # 0 means no timeout for streams
        max_retries: int = 3,
    ):
        """
        Initialize DeepSeek client.

        Args:
            token: DeepSeek authentication token (optional, can be obtained via login)
            proxy: Proxy configuration (optional)
            timeout: HTTP timeout in seconds for regular requests
            stream_timeout: HTTP timeout for streaming requests (0 = no timeout)
            max_retries: Maximum retry attempts for failed requests
        """
        self.token = token
        self.proxy = proxy
        self.timeout = timeout
        self.stream_timeout = stream_timeout
        self.max_retries = max_retries

        # Create HTTP session with retry strategy
        self.session = requests.Session()
        retry_strategy = Retry(
            total=max_retries,
            backoff_factor=0.5,
            status_forcelist=[500, 502, 503, 504],
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

        # Configure proxy if provided
        if proxy:
            proxy_url = self._build_proxy_url(proxy)
            self.session.proxies = {
                "http": proxy_url,
                "https": proxy_url,
            }

    def _build_proxy_url(self, proxy: ProxyConfig) -> str:
        """Build proxy URL from configuration."""
        auth = ""
        if proxy.username or proxy.password:
            auth = f"{proxy.username}:{proxy.password}@"
        return f"{proxy.type}://{auth}{proxy.host}:{proxy.port}"

    def _get_headers(self, include_auth: bool = True, custom_headers: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """Build request headers."""
        headers = BASE_HEADERS.copy()
        if include_auth and self.token:
            headers["authorization"] = f"Bearer {self.token}"
        if custom_headers:
            headers.update(custom_headers)
        return headers

    def _post_json(
        self,
        url: str,
        payload: Dict[str, Any],
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
    ) -> Tuple[Dict[str, Any], int]:
        """
        POST JSON request and return parsed response.

        Args:
            url: API endpoint URL
            payload: JSON payload
            headers: Optional custom headers
            timeout: Optional timeout override

        Returns:
            Tuple of (response_dict, status_code)

        Raises:
            RequestFailure: On request failure
        """
        if headers is None:
            headers = self._get_headers()
        if timeout is None:
            timeout = self.timeout

        response = self.session.post(
            url,
            json=payload,
            headers=headers,
            timeout=timeout,
        )

        # Parse response body
        body = self._read_response_body(response)
        result = {}
        if body:
            try:
                result = json.loads(body)
            except json.JSONDecodeError:
                pass

        return result, response.status_code

    def _get_json(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
    ) -> Tuple[Dict[str, Any], int]:
        """
        GET JSON request and return parsed response.

        Args:
            url: API endpoint URL
            headers: Optional custom headers
            timeout: Optional timeout override

        Returns:
            Tuple of (response_dict, status_code)
        """
        if headers is None:
            headers = self._get_headers()
        if timeout is None:
            timeout = self.timeout

        response = self.session.get(
            url,
            headers=headers,
            timeout=timeout,
        )

        body = self._read_response_body(response)
        result = {}
        if body:
            try:
                result = json.loads(body)
            except json.JSONDecodeError:
                pass

        return result, response.status_code

    def _post_stream(
        self,
        url: str,
        payload: Dict[str, Any],
        headers: Optional[Dict[str, str]] = None,
    ) -> requests.Response:
        """
        POST request for streaming response.

        Args:
            url: API endpoint URL
            payload: JSON payload
            headers: Optional custom headers

        Returns:
            Raw Response object for streaming
        """
        if headers is None:
            headers = self._get_headers()

        response = self.session.post(
            url,
            json=payload,
            headers=headers,
            timeout=self.stream_timeout,
            stream=True,
        )
        return response

    def _read_response_body(self, response: requests.Response) -> str:
        """Read and decompress response body."""
        encoding = response.headers.get("Content-Encoding", "").lower()

        if encoding == "gzip":
            return zlib.decompress(response.content, wbits=zlib.MAX_WBITS | 16).decode('utf-8')
        elif encoding == "br":
            # Brotli requires additional library
            try:
                import brotli
                return brotli.decompress(response.content).decode('utf-8')
            except ImportError:
                # Fallback to raw content if brotli not installed
                return response.content.decode('utf-8')
        else:
            return response.content.decode('utf-8')

    # =========================================================================
    # Authentication Methods
    # =========================================================================

    def login(self, email: str = "", mobile: str = "", password: str = "") -> str:
        """
        Login to DeepSeek and obtain authentication token.

        Args:
            email: Email address (optional if mobile provided)
            mobile: Mobile phone number (optional if email provided)
            password: Account password

        Returns:
            Authentication token string

        Raises:
            ValueError: If credentials invalid or login fails
        """
        email = email.strip()
        mobile = mobile.strip()
        password = password.strip()

        payload = {
            "password": password,
            "device_id": "deepseek_to_api",
            "os": "android",
        }

        if email:
            payload["email"] = email
        elif mobile:
            # Normalize mobile number
            normalized, area_code = self._normalize_mobile(mobile)
            payload["mobile"] = normalized
            if area_code:
                payload["area_code"] = area_code
        else:
            raise ValueError("Missing email or mobile")

        response, status = self._post_json(DEEPSEEK_LOGIN_URL, payload)

        code = response.get("code", 0)
        if code != 0:
            raise ValueError(f"Login failed: {response.get('msg', 'unknown error')}")

        data = response.get("data", {})
        biz_code = data.get("biz_code", 0)
        if biz_code != 0:
            raise ValueError(f"Login failed: {data.get('biz_msg', 'unknown error')}")

        biz_data = data.get("biz_data", {})
        user = biz_data.get("user", {})
        token = user.get("token", "")

        if not token.strip():
            raise ValueError("Missing login token in response")

        self.token = token
        return token

    def _normalize_mobile(self, raw: str) -> Tuple[str, Optional[int]]:
        """Normalize mobile phone number for login."""
        s = raw.strip()
        if not s:
            return "", None

        has_plus = s.startswith("+")
        digits = "".join(c for c in s if c.isdigit())

        if not digits:
            return "", None

        # Handle Chinese numbers (+86 or 86 prefix)
        if (has_plus or digits.startswith("86")) and digits.startswith("86") and len(digits) == 13:
            return digits[2:], None

        return digits, None

    # =========================================================================
    # Proof of Work Methods
    # =========================================================================

    def get_pow(self, target_path: str = DEEPSEEK_COMPLETION_TARGET_PATH) -> str:
        """
        Get Proof of Work challenge and solve it.

        Args:
            target_path: Target API path for PoW

        Returns:
            x-ds-pow-response header value

        Raises:
            RequestFailure: If PoW fails
        """
        target_path = target_path.strip() or DEEPSEEK_COMPLETION_TARGET_PATH

        headers = self._get_headers()
        payload = {"target_path": target_path}

        response, status = self._post_json(DEEPSEEK_CREATE_POW_URL, payload, headers)

        code = response.get("code", 0)
        msg = response.get("msg", "")
        data = response.get("data", {})
        biz_code = data.get("biz_code", 0)
        biz_msg = data.get("biz_msg", "")

        if status != 200 or code != 0 or biz_code != 0:
            error_msg = biz_msg.strip() or msg.strip() or "get pow failed"
            raise RequestFailure(op="get pow", kind="", message=error_msg)

        biz_data = data.get("biz_data", {})
        challenge = biz_data.get("challenge", {})

        # Solve the PoW
        algorithm = challenge.get("algorithm", "")
        if algorithm != "DeepSeekHashV1":
            raise ValueError(f"Unsupported PoW algorithm: {algorithm}")

        challenge_hex = challenge.get("challenge", "")
        salt = challenge.get("salt", "")
        expire_at = challenge.get("expire_at", 0)
        difficulty = challenge.get("difficulty", 144000)

        answer = solve_pow(challenge_hex, salt, expire_at, difficulty)
        return build_pow_header(challenge, answer)

    # =========================================================================
    # Session Methods
    # =========================================================================

    def create_session(self, agent: str = "chat") -> str:
        """
        Create a new chat session.

        Args:
            agent: Agent type (default "chat")

        Returns:
            Session ID string

        Raises:
            RequestFailure: If session creation fails
        """
        headers = self._get_headers()
        payload = {"agent": agent}

        response, status = self._post_json(DEEPSEEK_CREATE_SESSION_URL, payload, headers)

        code = response.get("code", 0)
        msg = response.get("msg", "")
        data = response.get("data", {})
        biz_code = data.get("biz_code", 0)
        biz_msg = data.get("biz_msg", "")

        if status == 200 and code == 0 and biz_code == 0:
            biz_data = data.get("biz_data", {})
            # Session ID may be in biz_data.id or biz_data.chat_session.id
            session_id = biz_data.get("id", "")
            if not session_id.strip():
                chat_session = biz_data.get("chat_session", {})
                session_id = chat_session.get("id", "")
            if session_id.strip():
                return session_id.strip()

        error_msg = biz_msg.strip() or msg.strip() or "create session failed"
        raise RequestFailure(op="create session", kind="", message=error_msg)

    def get_session_count(self) -> SessionStats:
        """
        Get session count for current account.

        Returns:
            SessionStats with count information
        """
        headers = self._get_headers()
        url = f"{DEEPSEEK_FETCH_SESSION_URL}?lte_cursor.pinned=false"

        response, status = self._get_json(url, headers)

        stats = SessionStats()
        code = response.get("code", 0)
        msg = response.get("msg", "")
        data = response.get("data", {})
        biz_code = data.get("biz_code", 0)
        biz_msg = data.get("biz_msg", "")

        if status == 200 and code == 0 and biz_code == 0:
            biz_data = data.get("biz_data", {})
            chat_sessions = biz_data.get("chat_sessions", [])
            has_more = biz_data.get("has_more", False)

            stats.first_page_count = len(chat_sessions)
            stats.has_more = has_more
            stats.success = True

            # Count pinned sessions
            for session in chat_sessions:
                if isinstance(session, dict) and session.get("pinned"):
                    stats.pinned_count += 1

            return stats

        stats.success = False
        stats.error_message = f"status={status}, code={code}, msg={biz_msg or msg}"
        return stats

    def fetch_session_page(self, cursor: str = "") -> Tuple[List[SessionInfo], bool]:
        """
        Fetch session list page.

        Args:
            cursor: Pagination cursor (optional)

        Returns:
            Tuple of (session_list, has_more)
        """
        headers = self._get_headers()
        params = {"lte_cursor.pinned": "false"}
        if cursor:
            params["lte_cursor"] = cursor

        url = f"{DEEPSEEK_FETCH_SESSION_URL}?{urlencode(params)}"
        response, status = self._get_json(url, headers)

        code = response.get("code", 0)
        if status != 200 or code != 0:
            msg = response.get("msg", "")
            raise RequestFailure(op="fetch sessions", message=f"status={status}, code={code}, msg={msg}")

        data = response.get("data", {})
        biz_data = data.get("biz_data", {})
        chat_sessions = biz_data.get("chat_sessions", [])
        has_more = biz_data.get("has_more", False)

        sessions = []
        for s in chat_sessions:
            if isinstance(s, dict):
                sessions.append(SessionInfo(
                    id=s.get("id", ""),
                    title=s.get("title", ""),
                    title_type=s.get("title_type", ""),
                    pinned=s.get("pinned", False),
                    updated_at=s.get("updated_at", 0.0),
                ))

        return sessions, has_more

    def delete_session(self, session_id: str) -> DeleteSessionResult:
        """
        Delete a single session.

        Args:
            session_id: Session ID to delete

        Returns:
            DeleteSessionResult
        """
        if not session_id.strip():
            return DeleteSessionResult(session_id=session_id, success=False, error_message="session_id is required")

        headers = self._get_headers()
        payload = {"chat_session_id": session_id}

        response, status = self._post_json(DEEPSEEK_DELETE_SESSION_URL, payload, headers)

        result = DeleteSessionResult(session_id=session_id)
        code = response.get("code", 0)

        if status == 200 and code == 0:
            result.success = True
            return result

        msg = response.get("msg", "")
        data = response.get("data", {})
        biz_msg = data.get("biz_msg", "")
        result.error_message = f"status={status}, code={code}, msg={biz_msg or msg}"
        return result

    def delete_all_sessions(self) -> bool:
        """
        Delete all sessions for current account.

        Returns:
            True if successful

        Raises:
            RequestFailure: On failure
        """
        headers = self._get_headers()
        payload = {}

        response, status = self._post_json(DEEPSEEK_DELETE_ALL_SESSIONS_URL, payload, headers)

        code = response.get("code", 0)
        if status != 200 or code != 0:
            msg = response.get("msg", "")
            raise RequestFailure(op="delete all sessions", message=f"status={status}, code={code}, msg={msg}")

        return True

    # =========================================================================
    # Chat Completion Methods
    # =========================================================================

    def chat_completion(
        self,
        messages: List[Dict[str, Any]],
        session_id: str,
        model: str = "deepseek",
        stream: bool = True,
        **kwargs,
    ) -> Union[Dict[str, Any], Iterator[str]]:
        """
        Send chat completion request.

        Args:
            messages: List of message dicts with "role" and "content"
            session_id: Chat session ID
            model: Model name (default "deepseek")
            stream: Whether to stream response (default True)
            **kwargs: Additional parameters (temperature, max_tokens, etc.)

        Returns:
            If stream=False: response dict
            If stream=True: iterator of SSE data lines
        """
        # Get PoW header
        pow_header = self.get_pow(DEEPSEEK_COMPLETION_TARGET_PATH)

        headers = self._get_headers()
        headers["x-ds-pow-response"] = pow_header

        payload = {
            "chat_session_id": session_id,
            "messages": messages,
            "model": model,
            "stream": stream,
            **kwargs,
        }

        if stream:
            response = self._post_stream(DEEPSEEK_COMPLETION_URL, payload, headers)
            if response.status_code != 200:
                raise RequestFailure(
                    op="chat completion",
                    message=f"status={response.status_code}",
                )
            return self._iterate_sse(response)
        else:
            response, status = self._post_json(DEEPSEEK_COMPLETION_URL, payload, headers)
            if status != 200:
                raise RequestFailure(op="chat completion", message=f"status={status}")
            return response

    def _iterate_sse(self, response: requests.Response) -> Iterator[str]:
        """
        Iterate over SSE stream lines.

        Handles auto-continue logic - when response indicates INCOMPLETE,
        automatically calls continue endpoint and splices continuation.
        """
        session_id = ""
        message_id = 0
        last_status = ""
        finished = False

        for line in response.iter_lines(decode_unicode=True):
            if not line:
                continue

            line = line.strip()
            if not line.startswith("data:"):
                yield line
                continue

            data = line[5:].strip()
            if data == "[DONE]":
                # Check if we need to auto-continue
                if self._should_auto_continue(session_id, message_id, last_status, finished):
                    # Call continue endpoint and splice
                    yield from self._auto_continue(session_id, message_id)
                    # Emit final [DONE]
                    yield "data: [DONE]"
                else:
                    yield line
                return

            # Parse SSE data to extract state
            try:
                chunk = json.loads(data)
                # Extract session_id and message_id for auto-continue
                if chunk.get("chat_session_id"):
                    session_id = chunk["chat_session_id"]
                if chunk.get("response_message_id"):
                    message_id = chunk["response_message_id"]
                # Extract status from response object
                response_obj = chunk.get("response", {})
                if response_obj.get("message_id"):
                    message_id = response_obj["message_id"]
                last_status = response_obj.get("status", last_status)
                if response_obj.get("auto_continue"):
                    last_status = "AUTO_CONTINUE"
                if last_status in ("FINISHED", "CONTENT_FILTER"):
                    finished = True
            except json.JSONDecodeError:
                pass

            yield line

        # Handle end-of-stream auto-continue
        if self._should_auto_continue(session_id, message_id, last_status, finished):
            yield from self._auto_continue(session_id, message_id)
            yield "data: [DONE]"

    def _should_auto_continue(self, session_id: str, message_id: int, status: str, finished: bool) -> bool:
        """Check if auto-continue should be triggered."""
        if finished or not session_id.strip() or message_id <= 0:
            return False
        return status.strip().upper() in ("INCOMPLETE", "AUTO_CONTINUE")

    def _auto_continue(self, session_id: str, message_id: int, max_rounds: int = 8) -> Iterator[str]:
        """
        Call continue endpoint to resume generation.

        Args:
            session_id: Chat session ID
            message_id: Response message ID
            max_rounds: Maximum continuation rounds

        Yields:
            SSE data lines from continuation stream
        """
        pow_header = self.get_pow(DEEPSEEK_COMPLETION_TARGET_PATH)
        headers = self._get_headers()
        headers["x-ds-pow-response"] = pow_header

        payload = {
            "chat_session_id": session_id,
            "message_id": message_id,
            "fallback_to_resume": True,
        }

        for round_num in range(max_rounds):
            response = self._post_stream(DEEPSEEK_CONTINUE_URL, payload, headers)
            if response.status_code != 200:
                return

            new_message_id = message_id
            new_status = ""
            new_finished = False

            for line in response.iter_lines(decode_unicode=True):
                if not line:
                    continue

                line = line.strip()
                if not line.startswith("data:"):
                    yield line
                    continue

                data = line[5:].strip()
                if data == "[DONE]":
                    # Check if another continue needed
                    if self._should_auto_continue(session_id, new_message_id, new_status, new_finished):
                        payload["message_id"] = new_message_id
                        break  # Continue to next round
                    return

                # Parse and update state
                try:
                    chunk = json.loads(data)
                    if chunk.get("response_message_id"):
                        new_message_id = chunk["response_message_id"]
                    response_obj = chunk.get("response", {})
                    if response_obj.get("message_id"):
                        new_message_id = response_obj["message_id"]
                    new_status = response_obj.get("status", new_status)
                    if response_obj.get("auto_continue"):
                        new_status = "AUTO_CONTINUE"
                    if new_status in ("FINISHED", "CONTENT_FILTER"):
                        new_finished = True
                except json.JSONDecodeError:
                    pass

                yield line

            # Prepare for next round
            message_id = new_message_id
            if new_finished:
                return

            # Get new PoW for next round
            pow_header = self.get_pow(DEEPSEEK_COMPLETION_TARGET_PATH)
            headers["x-ds-pow-response"] = pow_header

    # =========================================================================
    # File Upload Methods
    # =========================================================================

    def upload_file(
        self,
        filename: str,
        data: bytes,
        content_type: str = "application/octet-stream",
        purpose: str = "",
        model_type: str = "",
        wait_for_ready: bool = True,
    ) -> UploadFileResult:
        """
        Upload a file to DeepSeek.

        Args:
            filename: File name
            data: File content bytes
            content_type: MIME type
            purpose: Upload purpose
            model_type: Model type hint
            wait_for_ready: Whether to poll until file is ready

        Returns:
            UploadFileResult with file metadata
        """
        if not data:
            raise ValueError("File data is required")

        filename = filename.strip() or "upload.bin"
        content_type = content_type.strip() or "application/octet-stream"

        # Get PoW header for upload
        pow_header = self.get_pow(DEEPSEEK_UPLOAD_TARGET_PATH)

        # Build multipart form data
        files = {
            "file": (filename, data, content_type),
        }

        headers = self._get_headers()
        headers["x-ds-pow-response"] = pow_header
        headers["x-file-size"] = str(len(data))
        headers["x-thinking-enabled"] = "1"
        if model_type:
            headers["x-model-type"] = model_type.strip().lower()
        # Remove Content-Type header to let requests set multipart boundary
        headers.pop("Content-Type", None)

        response = self.session.post(
            DEEPSEEK_UPLOAD_FILE_URL,
            files=files,
            headers=headers,
            timeout=self.timeout,
        )

        body = self._read_response_body(response)
        parsed = {}
        if body:
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError:
                pass

        code = parsed.get("code", 0)
        msg = parsed.get("msg", "")
        data_obj = parsed.get("data", {})
        biz_code = data_obj.get("biz_code", 0)
        biz_msg = data_obj.get("biz_msg", "")

        if response.status_code != 200 or code != 0 or biz_code != 0:
            error_msg = biz_msg.strip() or msg.strip() or "upload file failed"
            raise RequestFailure(op="upload file", message=error_msg)

        result = self._extract_upload_file_result(parsed)
        result.raw = parsed

        if result.filename == "":
            result.filename = filename
        if result.bytes == 0:
            result.bytes = len(data)
        if result.purpose == "":
            result.purpose = purpose

        if not result.id.strip():
            raise ValueError("Upload succeeded but no file ID returned")

        # Poll for file readiness if requested
        if wait_for_ready and not self._is_file_ready(result.status):
            result = self._wait_for_file_ready(result.id)

        return result

    def _extract_upload_file_result(self, response: Dict[str, Any]) -> UploadFileResult:
        """Extract file metadata from upload response."""
        result = UploadFileResult(status="uploaded")

        # Search nested structures
        search_maps = [
            response,
            response.get("data", {}),
            response.get("data", {}).get("biz_data", {}),
        ]

        # Add nested structures
        for parent in [response, response.get("data", {}), response.get("data", {}).get("biz_data", {})]:
            if not parent:
                continue
            for key in ["file", "biz_data", "data"]:
                nested = parent.get(key)
                if isinstance(nested, dict):
                    search_maps.append(nested)

        for m in search_maps:
            if not m:
                continue
            if not result.id:
                result.id = m.get("id") or m.get("file_id") or ""
            if not result.filename:
                result.filename = m.get("name") or m.get("filename") or m.get("file_name") or ""
            if result.status == "uploaded":
                status = m.get("status") or m.get("file_status")
                if status:
                    result.status = status
            if not result.is_image:
                result.is_image = bool(m.get("is_image") or m.get("isImage"))
            if not result.purpose:
                result.purpose = m.get("purpose") or ""
            if not result.account_id:
                result.account_id = m.get("account_id") or m.get("accountId") or ""
            if not result.bytes:
                result.bytes = int(m.get("bytes") or m.get("size") or m.get("file_size") or 0)

        return result

    def _is_file_ready(self, status: str) -> bool:
        """Check if file status indicates ready state."""
        return status.strip().lower() in (
            "processed", "ready", "done", "available", "success", "completed", "finished"
        )

    def _wait_for_file_ready(self, file_id: str, timeout: int = 65) -> UploadFileResult:
        """
        Poll file status until ready.

        Args:
            file_id: File ID to check
            timeout: Maximum wait time in seconds

        Returns:
            UploadFileResult when ready
        """
        start_time = time.time()
        last_result = None

        while time.time() - start_time < timeout:
            result = self.fetch_uploaded_file(file_id)
            last_result = result

            if self._is_file_ready(result.status):
                return result

            time.sleep(1)

        raise RequestFailure(
            op="wait for file",
            message=f"File {file_id} did not become ready within {timeout}s, status={last_result.status if last_result else 'unknown'}"
        )

    def fetch_uploaded_file(self, file_id: str) -> UploadFileResult:
        """
        Fetch uploaded file metadata.

        Args:
            file_id: File ID to fetch

        Returns:
            UploadFileResult with file metadata
        """
        file_id = file_id.strip()
        if not file_id:
            raise ValueError("file_id is required")

        headers = self._get_headers()
        url = f"{DEEPSEEK_FETCH_FILES_URL}?file_ids={quote(file_id)}"

        response, status = self._get_json(url, headers)

        code = response.get("code", 0)
        msg = response.get("msg", "")
        data = response.get("data", {})
        biz_code = data.get("biz_code", 0)
        biz_msg = data.get("biz_msg", "")

        if status != 200 or code != 0 or biz_code != 0:
            error_msg = biz_msg.strip() or msg.strip() or f"status={status}"
            raise RequestFailure(op="fetch file", message=error_msg)

        result = self._extract_fetched_file_result(response, file_id)
        if not result or not result.id.strip():
            raise ValueError(f"File {file_id} not found")

        result.raw = response
        return result

    def _extract_fetched_file_result(self, response: Dict[str, Any], target_id: str) -> Optional[UploadFileResult]:
        """Extract file result from fetch response."""
        target_id = target_id.strip().lower()

        def walk(obj: Any) -> Optional[UploadFileResult]:
            if isinstance(obj, dict):
                # Check if this dict has matching file ID
                file_id = (obj.get("id") or obj.get("file_id") or "")
                if file_id.strip().lower() == target_id:
                    return UploadFileResult(
                        id=file_id,
                        filename=obj.get("name") or obj.get("filename") or obj.get("file_name") or "",
                        status=obj.get("status") or obj.get("file_status") or "uploaded",
                        purpose=obj.get("purpose") or "",
                        is_image=bool(obj.get("is_image") or obj.get("isImage")),
                        bytes=int(obj.get("bytes") or obj.get("size") or obj.get("file_size") or 0),
                    )
                # Recursively search nested structures
                for nested in obj.values():
                    result = walk(nested)
                    if result:
                        return result
            elif isinstance(obj, list):
                for item in obj:
                    result = walk(item)
                    if result:
                        return result
            return None

        return walk(response)

    # =========================================================================
    # Utility Methods
    # =========================================================================

    def close(self):
        """Close the HTTP session."""
        self.session.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


# =============================================================================
# SSE Parser for Stream Processing
# =============================================================================

def parse_sse_stream(stream: Iterator[str]) -> Iterator[Dict[str, Any]]:
    """
    Parse SSE stream into JSON chunks.

    Args:
        stream: Iterator of SSE data lines

    Yields:
        Parsed JSON dict objects from "data:" lines
    """
    for line in stream:
        line = line.strip()
        if not line.startswith("data:"):
            continue

        data = line[5:].strip()
        if data == "[DONE]":
            return

        try:
            yield json.loads(data)
        except json.JSONDecodeError:
            continue


# =============================================================================
# Example Usage
# =============================================================================

if __name__ == "__main__":
    # Example: Login and chat
    client = DeepSeekClient()

    try:
        # Login (use your credentials)
        token = client.login(email="ph8@comic.xin", password="wuxin@123")
        # Or use existing token
        # client.token = "your_existing_token"

        # Create session
        session_id = client.create_session()

        # Chat completion
        messages = [{"role": "user", "content": "Hello, DeepSeek!"}]
        for chunk in client.chat_completion(messages, session_id, stream=True):
            print(chunk)

        print("DeepSeek API Client initialized successfully")
        print("Use client.login() to authenticate, then client.chat_completion() to chat")

    finally:
        client.close()

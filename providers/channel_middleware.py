"""渠道级请求/响应中间件 —— 对齐 Magpie 网关中间件（param-override /
system-prompt / word-guard / required-array / think-tags）。

设计约束：
- **零配置零开销**：渠道没配任何一个键时，调用方直接拿到原 payload（同一对象），
  不做任何遍历、不产生副本；
- **纯函数**：不读全局状态、不写库，便于单测与复用；
- **失败不毁请求**：param_override 里不适用的一步跳过（对齐 Magpie：move 找不到源
  就跳过），只有显式 return_error / 敏感词 reject 才拒绝请求；
- **协议无关**：system_prompt / required_array 按出站协议自己找落点（openai / anthropic /
  responses / gemini）。

配置键（渠道原始配置即可，_channel_get 会回落读到）：
- param_override: dict，New API 同款：扁平 set 表，或 {"operations": [...]}；
- system_prompt: str | {"text": str, "override": bool, "position": "append|prepend"}；
- sensitive_words: {"words": [...], "patterns": [...], "action": "reject|mask"}；
- required_array: bool，工具参数 schema 补显式 required；
- think_tags: bool | {"mode": "strip"}，剥回复里的 think/thinking/thought 块。

源码里不写反斜杠字面量（用 _BACKSLASH = chr(92)），便于脚本生成与审阅。
"""
from __future__ import annotations

import re
from typing import Any, Iterable

_BACKSLASH = chr(92)
# 文本字段白名单：只在这些键上做敏感词/think 处理，避免误伤 model id、工具名等。
_TEXT_KEYS = frozenset({"content", "text", "instructions", "system", "input", "prompt"})


class MiddlewareReject(Exception):
    """中间件主动拒绝请求（敏感词 / return_error）。上层转 HTTPException。"""

    def __init__(self, message: str, status_code: int = 400, code: str = "middleware_rejected"):
        super().__init__(message)
        self.message = message
        self.status_code = int(status_code)
        self.code = code


# ==================== 路径解析（gjson 精简版）====================

def _tokens(path: str) -> list[str]:
    """按未转义的 . 切分；反斜杠转义的 . 表示键名里的点。"""
    parts: list[str] = []
    cur: list[str] = []
    escaped = False
    for ch in str(path or ""):
        if escaped:
            cur.append(ch)
            escaped = False
        elif ch == _BACKSLASH:
            escaped = True
        elif ch == ".":
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


def _index(token: str, length: int) -> list[int]:
    try:
        idx = int(token)
    except (TypeError, ValueError):
        return []
    if idx < 0:
        idx += length
    return [idx] if 0 <= idx < length else []


def _walk(container: Any, parts: list[str]) -> Iterable[tuple[Any, Any]]:
    """产出路径末段的 (parent, key)。* 展开全部子项，负下标从尾部数。"""
    if not parts:
        return
    head, rest = parts[0], parts[1:]
    if isinstance(container, list):
        indexes = range(len(container)) if head == "*" else _index(head, len(container))
        for idx in indexes:
            if rest:
                yield from _walk(container[idx], rest)
            else:
                yield container, idx
        return
    if isinstance(container, dict):
        keys = list(container.keys()) if head == "*" else ([head] if head in container else [])
        for key in keys:
            if rest:
                yield from _walk(container[key], rest)
            else:
                yield container, key


def get_path(payload: Any, path: str) -> list[Any]:
    """取路径上的全部值（* 可能返回多个）。"""
    return [parent[key] for parent, key in _walk(payload, _tokens(path))]


def _assign(parent: Any, key: Any, value: Any) -> None:
    if isinstance(parent, dict):
        parent[key] = value
    elif isinstance(parent, list):
        try:
            parent[int(key)] = value
        except (TypeError, ValueError, IndexError):
            pass


def _set_path(payload: Any, path: str, value: Any, *, keep_origin: bool = False) -> bool:
    """写路径；父级不存在时按 dict 逐级创建。返回是否写过。"""
    parts = _tokens(path)
    if not parts or not parts[0]:
        return False
    node = payload
    for token in parts[:-1]:
        if isinstance(node, dict):
            nxt = node.get(token)
            if not isinstance(nxt, (dict, list)):
                nxt = {}
                node[token] = nxt
            node = nxt
        elif isinstance(node, list):
            indexes = _index(token, len(node))
            if not indexes:
                return False
            node = node[indexes[0]]
        else:
            return False
    last = parts[-1]
    if last == "*":
        if isinstance(node, list):
            for idx in range(len(node)):
                if not keep_origin or node[idx] is None:
                    node[idx] = value
            return True
        if isinstance(node, dict):
            for key in list(node.keys()):
                if not keep_origin or node[key] is None:
                    node[key] = value
            return True
        return False
    if isinstance(node, dict):
        if keep_origin and node.get(last) is not None:
            return False
        node[last] = value
        return True
    if isinstance(node, list):
        indexes = _index(last, len(node))
        if not indexes:
            return False
        if keep_origin and node[indexes[0]] is not None:
            return False
        node[indexes[0]] = value
        return True
    return False


def _delete_path(payload: Any, path: str) -> bool:
    leaves = list(_walk(payload, _tokens(path)))
    deleted = False
    for parent, key in leaves:
        if isinstance(parent, dict):
            parent.pop(key, None)
            deleted = True
        elif isinstance(parent, list):
            try:
                parent.pop(int(key))
                deleted = True
            except (TypeError, ValueError, IndexError):
                continue
    return deleted


# ==================== 条件与操作 ====================

def _cond_value(payload: dict, ctx: dict, path: str) -> Any:
    if path in ctx:
        return ctx.get(path)
    values = get_path(payload, path)
    return values[0] if values else None


def _cond_match(actual: Any, mode: str, expected: Any) -> bool:
    mode = str(mode or "full").lower()
    if mode == "full":
        return actual == expected
    if actual is None:
        return False
    if mode == "prefix":
        return str(actual).startswith(str(expected))
    if mode == "suffix":
        return str(actual).endswith(str(expected))
    if mode == "contains":
        return str(expected) in str(actual)
    try:
        left = float(actual)
        right = float(expected)
    except (TypeError, ValueError):
        return False
    if mode == "gt":
        return left > right
    if mode == "gte":
        return left >= right
    if mode == "lt":
        return left < right
    if mode == "lte":
        return left <= right
    return False


def _conditions_pass(payload: dict, ctx: dict, conditions: Any, logic: str = "OR") -> bool:
    conditions = [c for c in (conditions or []) if isinstance(c, dict)]
    if not conditions:
        return True
    results = []
    for cond in conditions:
        actual = _cond_value(payload, ctx, str(cond.get("path") or ""))
        hit = _cond_match(actual, cond.get("mode"), cond.get("value"))
        if cond.get("invert"):
            hit = not hit
        results.append(hit)
    return all(results) if str(logic or "OR").upper() == "AND" else any(results)


def _apply_operation(payload: dict, op: dict, ctx: dict) -> None:
    if not _conditions_pass(payload, ctx, op.get("conditions"), str(op.get("logic") or "OR")):
        return
    mode = str(op.get("mode") or "set").lower()
    path = str(op.get("path") or "")
    if mode == "return_error":
        value = op.get("value")
        if isinstance(value, dict):
            raise MiddlewareReject(str(value.get("message") or "请求被渠道中间件拒绝"),
                                   int(value.get("status_code") or 400))
        raise MiddlewareReject(str(value or "请求被渠道中间件拒绝"), 400)
    if mode == "set":
        _set_path(payload, path, op.get("value"), keep_origin=bool(op.get("keep_origin")))
        return
    if mode == "delete":
        _delete_path(payload, path)
        return
    if mode in ("move", "copy"):
        source = str(op.get("from") or "")
        target = str(op.get("to") or "")
        values = get_path(payload, source)
        if not values or not target:
            return
        _set_path(payload, target, values[0])
        if mode == "move":
            _delete_path(payload, source)
        return
    value = op.get("value")
    for parent, key in list(_walk(payload, _tokens(path))):
        current = parent[key]
        updated = current
        if mode in ("prepend", "append"):
            if isinstance(current, list):
                extra = value if isinstance(value, list) else [value]
                updated = (extra + current) if mode == "prepend" else (current + extra)
            elif isinstance(current, dict) and isinstance(value, dict):
                updated = {**value, **current} if mode == "prepend" else {**current, **value}
            elif isinstance(current, str):
                updated = (str(value) + current) if mode == "prepend" else (current + str(value))
            else:
                continue
            _assign(parent, key, updated)
            continue
        if not isinstance(current, str):
            continue
        text = str(value if value is not None else "")
        if mode == "trim_prefix":
            if text and current.startswith(text):
                updated = current[len(text):]
        elif mode == "trim_suffix":
            if text and current.endswith(text):
                updated = current[: -len(text)]
        elif mode == "ensure_prefix":
            if text and not current.startswith(text):
                updated = text + current
        elif mode == "ensure_suffix":
            if text and not current.endswith(text):
                updated = current + text
        elif mode == "trim_space":
            updated = current.strip()
        elif mode == "to_lower":
            updated = current.lower()
        elif mode == "to_upper":
            updated = current.upper()
        elif mode == "replace":
            updated = current.replace(str(op.get("from") or ""), str(op.get("to") or ""))
        elif mode == "regex_replace":
            try:
                updated = re.sub(str(op.get("from") or ""), str(op.get("to") or ""), current)
            except re.error:
                continue
        _assign(parent, key, updated)


def apply_param_override(payload: dict, rules: Any, ctx: dict | None = None) -> dict:
    """New API 同款参数覆盖。扁平表 = 逐键 set；{operations: [...]} = 顺序执行。"""
    if not isinstance(rules, dict) or not isinstance(payload, dict):
        return payload
    ctx = dict(ctx or {})
    for key, value in rules.items():
        if key == "operations":
            continue
        _set_path(payload, key, value)
    operations = rules.get("operations")
    if isinstance(operations, list):
        for op in operations:
            if not isinstance(op, dict):
                continue
            try:
                _apply_operation(payload, op, ctx)
            except MiddlewareReject:
                raise
            except Exception:  # noqa: BLE001 - 一步失败跳过，请求照发
                continue
    return payload


# ==================== 客户端指纹去除（strip） ====================
# 客户端（Claude Code / Codex / Cursor / DSH / WorkBuddy …）会在 system 开头放一句
# 固定身份句，例如：
#   "You are Claude Code, Anthropic's official CLI for Claude. …"
#   "You are an AI agent powered by DeepSeek Harness. You are a coding agent …"
# 有些上游会按这句话判断「请求来自哪个客户端」，从而拒绝或限流（codar 实测 403
# client_not_supported）。这个中间件在出站前把开头的身份句**剥掉**，其余内容
# （功能提示词、工具描述）一律不动，避免影响模型行为。
#
# 由 spec 声明开关 STRIP_CLIENT_FINGERPRINT = True 启用；渠道配置
# strip_client_fingerprint 可覆盖。不启用时完全不动 payload。
#
# 口径与 specs/channels/codar_code_channel.py 的 _strip_identity_line 一致：
# 上游只按 system **开头**匹配，所以只剥开头；句中出现的同样句子实测不触发，不动。
_NL = chr(10)

CLIENT_IDENTITY_PREFIXES: tuple[str, ...] = (
    # Claude Code（身份是两句：句首声明 + 紧接着的角色句，两句都要剥）
    "You are Claude Code, Anthropic's official CLI for Claude",
    "You are Claude Code",
    "Anthropic's official CLI for Claude",
    "You are an interactive agent that helps users with software engineering tasks",
    # Claude Code 子代理（Explore / Plan / Task 等，开头独立触发）
    "You are a Claude agent, built on Anthropic's Claude Agent SDK",
    # Codex
    "You are Codex, a coding agent based on GPT-5",
    "You are Codex",
    # Cursor / Cline / Roo / Gemini CLI
    "You are an AI coding assistant",
    "You are Cline",
    "You are Roo",
    "You are Gemini CLI",
    # DSH（DeepSeek Harness）
    "You are an AI agent powered by DeepSeek Harness",
    "You are a coding agent powered by the opus model",
    # opencode 的标题生成请求
    "You are a title generator",
)

# 首行即身份声明的客户端（句子随模型变化，只能按行前缀匹配、整行剥）
CLIENT_IDENTITY_LINE_PREFIXES: tuple[str, ...] = (
    "This conversation is powered by",
)


def _first_sentence_end(text: str, start: int) -> int:
    """从 start 起找第一个句末（句点后跟空白/引号/结尾，或换行）的位置。"""
    for idx in range(start, len(text)):
        ch = text[idx]
        if ch == _NL:
            return idx
        if ch == "." and (idx + 1 >= len(text) or text[idx + 1].isspace()
                          or text[idx + 1] in "'\"\u201d\u2019"):
            return idx + 1
    return len(text)


def strip_identity_text(text: str) -> str:
    """剥掉文本开头的客户端身份句；其余原样返回。"""
    if not isinstance(text, str) or not text:
        return text
    for prefix in CLIENT_IDENTITY_LINE_PREFIXES:
        if text.startswith(prefix):
            newline = text.find(_NL)
            return text[newline + 1:].lstrip() if newline >= 0 else ""
    for prefix in CLIENT_IDENTITY_PREFIXES:
        if text.startswith(prefix):
            end = _first_sentence_end(text, len(prefix))
            rest = text[end:].lstrip()
            # 身份句后紧跟另一条身份句（DSH / Claude Code 都有两句）→ 继续剥
            for again in CLIENT_IDENTITY_PREFIXES:
                if rest.startswith(again):
                    rest = rest[_first_sentence_end(rest, len(again)):].lstrip()
                    break
            return rest
    return text


def _fix_identity_value(value):
    """对 str / list[{"text":…}] 两种 system 形态剥身份句。返回 (新值, 是否改动)。"""
    if isinstance(value, str):
        new = strip_identity_text(value)
        return new, new != value
    if isinstance(value, list):
        hit = False
        for item in value:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                new = strip_identity_text(item["text"])
                if new != item["text"]:
                    item["text"] = new
                    hit = True
        return value, hit
    return value, False


def apply_client_fingerprint_strip(payload: dict, endpoint: str) -> dict:
    """按协议在 system 落点剥掉客户端身份句（幂等；没匹配到则原样返回）。"""
    if not isinstance(payload, dict):
        return payload
    endpoint = (endpoint or "").lower()
    if endpoint in ("openai", "chat"):
        for msg in (payload.get("messages") or []):
            if isinstance(msg, dict) and msg.get("role") in ("system", "developer"):
                new, hit = _fix_identity_value(msg.get("content"))
                if hit:
                    msg["content"] = new
    elif endpoint == "anthropic":
        if "system" in payload:
            new, hit = _fix_identity_value(payload.get("system"))
            if hit:
                payload["system"] = new
    elif endpoint == "responses":
        if isinstance(payload.get("instructions"), str):
            new = strip_identity_text(payload["instructions"])
            if new != payload["instructions"]:
                payload["instructions"] = new
    elif endpoint == "gemini":
        holder = payload.get("systemInstruction")
        if isinstance(holder, dict) and isinstance(holder.get("parts"), list):
            for part in holder["parts"]:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    new = strip_identity_text(part["text"])
                    if new != part["text"]:
                        part["text"] = new
    return payload


# ==================== system_prompt ====================

def _normalize_system_prompt(config: Any) -> dict | None:
    if isinstance(config, str):
        text = config.strip()
        return {"text": text, "override": False, "position": "append"} if text else None
    if not isinstance(config, dict):
        return None
    text = str(config.get("text") or config.get("prompt") or "").strip()
    if not text:
        return None
    return {
        "text": text,
        "override": bool(config.get("override")),
        "position": "prepend" if str(config.get("position") or "").lower() == "prepend" else "append",
    }


def _merge_text(existing: str, extra: str, position: str) -> str:
    return extra + existing if position == "prepend" else existing + extra


def apply_system_prompt(payload: dict, config: Any, endpoint: str) -> dict:
    """按出站协议注入系统提示词；已有提示词且 override=False 时不动。"""
    spec = _normalize_system_prompt(config)
    if not spec or not isinstance(payload, dict):
        return payload
    text, override, position = spec["text"], spec["override"], spec["position"]
    endpoint = (endpoint or "").lower()
    if endpoint in ("openai", "chat"):
        messages = payload.get("messages")
        if not isinstance(messages, list):
            return payload
        for msg in messages:
            if isinstance(msg, dict) and msg.get("role") in ("system", "developer"):
                if not override:
                    return payload
                content = msg.get("content")
                if isinstance(content, str):
                    msg["content"] = _merge_text(content, text, position)
                elif isinstance(content, list):
                    part = {"type": "text", "text": text}
                    content.insert(0, part) if position == "prepend" else content.append(part)
                else:
                    msg["content"] = text
                return payload
        messages.insert(0, {"role": "system", "content": text})
        return payload
    if endpoint == "anthropic":
        system = payload.get("system")
        if system is None or system == "":
            payload["system"] = text
        elif override:
            if isinstance(system, str):
                payload["system"] = _merge_text(system, text, position)
            elif isinstance(system, list):
                block = {"type": "text", "text": text}
                system.insert(0, block) if position == "prepend" else system.append(block)
        return payload
    if endpoint == "responses":
        instructions = payload.get("instructions")
        if not instructions:
            payload["instructions"] = text
        elif override and isinstance(instructions, str):
            payload["instructions"] = _merge_text(instructions, text, position)
        return payload
    if endpoint == "gemini":
        holder = payload.get("systemInstruction")
        if not holder:
            payload["systemInstruction"] = {"parts": [{"text": text}]}
        elif override and isinstance(holder, dict):
            parts = holder.get("parts")
            if not isinstance(parts, list):
                parts = []
                holder["parts"] = parts
            part = {"text": text}
            parts.insert(0, part) if position == "prepend" else parts.append(part)
        return payload
    return payload


# ==================== required_array ====================

def _ensure_required(schema: Any) -> None:
    if not isinstance(schema, dict):
        return
    if isinstance(schema.get("properties"), dict) and "required" not in schema:
        schema["required"] = []
    for value in list(schema.values()):
        if isinstance(value, dict):
            _ensure_required(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    _ensure_required(item)


def apply_required_array(payload: dict) -> dict:
    """工具参数 schema 缺 required 时补空数组（部分中转直接 400）。"""
    if not isinstance(payload, dict):
        return payload
    for key in ("tools", "functions"):
        tools = payload.get(key)
        if isinstance(tools, list):
            for tool in tools:
                if not isinstance(tool, dict):
                    continue
                fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
                _ensure_required(fn.get("parameters") or fn.get("input_schema"))
    action = payload.get("action")
    if isinstance(action, dict):
        _ensure_required(action.get("input_schema"))
    return payload


# ==================== 敏感词 ====================

def _normalize_words(config: Any) -> dict | None:
    if not isinstance(config, dict):
        return None
    words = [str(w) for w in (config.get("words") or []) if str(w)]
    patterns = [str(p) for p in (config.get("patterns") or []) if str(p)]
    if not words and not patterns:
        return None
    return {
        "words": words,
        "patterns": patterns,
        "action": "mask" if str(config.get("action") or "").lower() == "mask" else "reject",
    }


def _text_slots(node: Any) -> Iterable[tuple[Any, Any]]:
    """遍历白名单文本字段的 (parent, key)，只认字符串值。"""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _TEXT_KEYS and isinstance(value, str):
                yield node, key
            else:
                yield from _text_slots(value)
    elif isinstance(node, list):
        for item in node:
            yield from _text_slots(item)


def apply_sensitive_words(payload: dict, config: Any) -> dict:
    """请求体敏感词：reject 直接拒绝；mask 打码后继续发。"""
    spec = _normalize_words(config)
    if not spec or not isinstance(payload, dict):
        return payload
    regexes = []
    for pattern in spec["patterns"]:
        try:
            regexes.append(re.compile(pattern))
        except re.error:
            continue
    words = spec["words"]

    def hit(text: str) -> bool:
        return any(word in text for word in words) or any(regex.search(text) for regex in regexes)

    def mask(text: str) -> str:
        for word in words:
            text = text.replace(word, "***")
        for regex in regexes:
            text = regex.sub("***", text)
        return text

    for parent, key in list(_text_slots(payload)):
        value = parent[key]
        if not hit(value):
            continue
        if spec["action"] == "reject":
            raise MiddlewareReject("请求包含渠道敏感词", 400, "sensitive_word")
        parent[key] = mask(value)
    return payload


# ==================== think-tags ====================

_THINK_OPEN = re.compile("<(?:think|thinking|thought)[^>]*>", re.I)
_THINK_CLOSE = re.compile("</(?:think|thinking|thought)[ ]*>", re.I)
_THINK_BLOCK = re.compile("<(?:think|thinking|thought)[^>]*>.*?</(?:think|thinking|thought)[ ]*>", re.I | re.S)


def strip_think_tags(text: str) -> str:
    return _THINK_BLOCK.sub("", text or "")


def _partial_tag_suffix(text: str) -> int:
    """返回可能是 <think 开头截断的最长后缀长度（0 = 不扣）。"""
    lowered = text.lower()
    for size in range(min(len(lowered), 9), 0, -1):
        suffix = lowered[-size:]
        for full in ("<think", "<thinking", "<thought"):
            if full.startswith(suffix):
                return size
    return 0


class ThinkTagStreamStripper:
    """流式安全剥离：把跨 chunk 的半截标签扣在缓冲里，闭合后再决定去留。"""

    def __init__(self) -> None:
        self._buf = ""
        self._inside = False

    def feed(self, text: str) -> str:
        if not text:
            return ""
        self._buf += text
        out: list[str] = []
        while self._buf:
            if self._inside:
                match = _THINK_CLOSE.search(self._buf)
                if not match:
                    keep = 24  # 可能是不完整的闭合标签，留尾巴
                    if len(self._buf) > keep:
                        self._buf = self._buf[-keep:]
                    return "".join(out)
                self._buf = self._buf[match.end():]
                self._inside = False
                continue
            match = _THINK_OPEN.search(self._buf)
            if not match:
                hold = _partial_tag_suffix(self._buf)
                if hold:
                    out.append(self._buf[: len(self._buf) - hold])
                    self._buf = self._buf[len(self._buf) - hold:]
                else:
                    out.append(self._buf)
                    self._buf = ""
                return "".join(out)
            out.append(self._buf[: match.start()])
            self._buf = self._buf[match.end():]
            self._inside = True
        return "".join(out)

    def flush(self) -> str:
        text, self._buf = self._buf, ""
        if self._inside:
            return ""
        return text


# ==================== 统一入口 ====================

def has_request_middleware(config: dict) -> bool:
    return any(config.get(key) for key in (
        "param_override", "system_prompt", "sensitive_words", "required_array",
        "strip_client_fingerprint"))


def apply_request_middleware(payload: dict, *, endpoint: str, model_id: str, stream: bool,
                             config: dict, request_path: str = "") -> dict:
    """按渠道配置依次套中间件；无配置时原样返回。可能抛 MiddlewareReject。"""
    if not isinstance(payload, dict) or not config:
        return payload
    # 客户端提示词指纹去除：spec 声明 STRIP_CLIENT_FINGERPRINT = True 才生效。
    # 放在其他中间件之前——先把身份句剥掉，后面的 system_prompt 再按自己的规则拼。
    if config.get("strip_client_fingerprint"):
        apply_client_fingerprint_strip(payload, endpoint)
    if config.get("sensitive_words"):
        apply_sensitive_words(payload, config.get("sensitive_words"))
    if config.get("system_prompt"):
        apply_system_prompt(payload, config.get("system_prompt"), endpoint)
    if config.get("required_array"):
        apply_required_array(payload)
    if config.get("param_override"):
        apply_param_override(payload, config.get("param_override"),
                             {"model": model_id, "protocol": endpoint,
                              "stream": bool(stream), "request_path": request_path})
    return payload


def think_tags_enabled(config: dict) -> bool:
    value = config.get("think_tags") if isinstance(config, dict) else None
    if isinstance(value, dict):
        return str(value.get("mode") or "strip").lower() == "strip"
    return bool(value)

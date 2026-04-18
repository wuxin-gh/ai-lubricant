import asyncio
import hashlib
import json
import re
import time
import uuid
import datetime

import aiohttp

from loguru import logger


user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


class XiaoMiModel:

    BASE_URL = "https://aistudio.xiaomimimo.com"

    # --- 默认配置 ---
    DEFAULT_HEADERS = {
        'User-Agent': user_agent,
        "Cookie": 'userId=1487335090;xiaomichatbot_ph="exkn64nftCW+y7OaGR5MCg==";serviceToken="/vjQa88K2JeX+vuUvl6J6D7OJjJnXc8Dy0BUKuMHdGC19Vw2/Px05O45FmL9acggQaRFO8K2lBKaYZUCL3RAKYvhE7611K3Uq4AoAYmDluxYprvpwHMCGL1Wfb0BWoU0ttTeoGQ8utA8RkfRZvGiJOhzTgJrpSDEe554r9IKBELEq+kHSmOjYxht2SCHextyRDpjnEmFSlgRXCFErauZ39dpkW+A3Rv58kUk4qL74kljqmnqmLskm/8tooxA+qsu9vYisr/hzw3DhSNVbHD5bWQpuFf28Txg6NiSNrJwd4jTMxOTX5D6zIUV+v1aBHihLNfRlgTdAIMXQC5/R2a0zayBeWgaSmsnu949ruBNY+w=";',
        'Source': 'web',
        'Version': '0.2.27',
        'X-Timezone': 'Asia/Shanghai',
        'Referer': 'https://aistudio.xiaomimimo.com/',
    }

    def __init__(self, username, password, proxy=None):
        self.proxy = proxy
        self.username = username
        self.token = None
        self.password = hashlib.sha256(password.encode('utf-8')).hexdigest()

    def _get_dynamic_headers(self, referer_mode=None):
        """生成包含动态字段的 Header"""
        headers = {
            'X-Request-Id': str(uuid.uuid4()),
            'Timezone': datetime.datetime.now().strftime('%a %b %d %Y %H:%M:%S GMT+0800')
        }
        if referer_mode:
            headers['Referer'] = f"{self.BASE_URL}/auth?mode={referer_mode}"
        return headers

    async def sign_in(self):
        data = {
            "email": self.username,
            "password": self.password
        }
        headers = {
            'Origin': self.BASE_URL,
            "Content-Type": "application/json",
            'User-Agent': user_agent,
            'Source': 'web',
            'Version': '0.2.27',
            'X-Request-Id': str(uuid.uuid4()),
            'Timezone': datetime.datetime.now().strftime('%a %b %d %Y %H:%M:%S GMT+0800')
        }
        async with aiohttp.ClientSession() as session:
            async with session.post(self.API_SIGNIN, json=data, headers=headers, proxy=self.proxy) as r:
                logger.debug(await r.text())
                resp = json.loads(await r.text())
                self.token = r.cookies.get('token').value

    async def send_request(self, method, path, **kwargs) -> dict:
        headers = dict(self.DEFAULT_HEADERS)
        headers.update(kwargs.pop('headers', {}))
        kwargs.pop('chunked', False)
        async with aiohttp.ClientSession() as session:
            async with session.request(method, self.BASE_URL + path, headers=headers, **kwargs, proxy=self.proxy) as r:
                logger.debug(f"send {method} request, path: {path}, \n{headers = }, \nkwargs: {kwargs}, \nresp:{await r.text()}")
                return json.loads(await r.text())

    async def send_chunk_request(self, method, path, **kwargs):
        headers = dict(self.DEFAULT_HEADERS, )
        headers.update(kwargs.pop('headers', {}))
        kwargs.pop('chunked', True)
        buffer = b''
        async with aiohttp.ClientSession() as session:
            async with session.request(method, self.BASE_URL + path, headers=headers, **kwargs, chunked=True,
                                       proxy=self.proxy) as r:
                async for chunk in r.content.iter_any():
                    buffer += chunk
                    # 按 SSE 事件边界 (\n\n) 分割，确保完整事件
                    while b'\n\n' in buffer:
                        idx = buffer.find(b'\n\n')
                        event_bytes = buffer[:idx + 2]
                        buffer = buffer[idx + 2:]
                        yield event_bytes.decode('utf-8')
                # 处理剩余数据（流结束时）
                if buffer:
                    decoded = buffer.decode('utf-8', errors='ignore')
                    if decoded.strip():
                        yield decoded

    async def get_model_list(self):
        resp = await self.send_request("GET", "/open-apis/bot/config")
        return [{"id": m["model"], "name": m.get("name", m["model"])} for m in resp['data']['modelConfigListNg']]

    async def get_new_chat(self):
        conversationId = uuid.uuid4().hex
        data = {
            "conversationId": conversationId,
            "title": "新对话",
            "type": "chat"
        }
        params = {
            'xiaomichatbot_ph': 'exkn64nftCW+y7OaGR5MCg==',
        }
        resp = await self.send_request("POST", "/open-apis/chat/conversation/save", json=data, params=params)
        assert resp['code'] == 0, resp
        return conversationId

    async def success_chat(self, conversationId, content):
        data = {
            "conversationId": conversationId,
            "content": content
        }
        resp = await self.send_request("POST", "/open-apis/chat/conversation/genTitle", data=json.dumps(data))
        assert resp['code'] == 0, resp

    def _generate_tools_prompt(self, tools: list[dict]) -> str:
        """根据 OpenAI tools 格式生成工具描述 prompt。"""
        if not tools:
            return ""

        tool_descriptions = []
        for i, tool in enumerate(tools):
            if tool.get("type") == "function":
                func = tool.get("function", {})
                name = func.get("name", "")
                desc = func.get("description", "")
                params = func.get("parameters", {})

                params_desc = ""
                if params:
                    props = params.get("properties", {})
                    required = params.get("required", [])
                    for prop_name, prop_info in props.items():
                        prop_type = prop_info.get("type", "any")
                        prop_desc = prop_info.get("description", "")
                        req_mark = " (必需)" if prop_name in required else " (可选)"
                        params_desc += f"    - {prop_name}: {prop_type}{req_mark} - {prop_desc}\n"

                tool_descriptions.append(f"{i+1}. {name}: {desc}\n   参数:\n{params_desc}")

        tools_prompt = """你可以使用以下工具来帮助回答问题：

{tool_list}

当你需要使用工具时，请严格按照以下 JSON 格式输出，不要输出其他内容：
```tool_call
{{"name": "工具名称", "arguments": {{参数对象}}}}
```

重要规则：
1. 如果需要调用工具，必须使用上述格式，不要输出其他内容
2. 参数必须是有效的 JSON 格式
3. 如果不需要调用工具，直接回答用户问题即可
4. 可以同时调用多个工具，每个工具调用单独一行
""".format(tool_list="\n".join(tool_descriptions))

        return tools_prompt

    def _parse_tool_calls_from_content(self, content: str) -> tuple[str, list[dict]]:
        """从模型输出中解析工具调用。"""
        tool_calls = []
        pattern = r'```tool_call\s*(\{.*?\})\s*```'
        matches = re.findall(pattern, content, re.DOTALL)

        for i, match in enumerate(matches):
            try:
                tool_data = json.loads(match)
                tool_calls.append({
                    "id": f"call_{uuid.uuid4().hex[:24]}",
                    "type": "function",
                    "function": {
                        "name": tool_data.get("name", ""),
                        "arguments": json.dumps(tool_data.get("arguments", {}))
                    }
                })
            except json.JSONDecodeError:
                logger.warning(f"无法解析工具调用: {match}")
                continue

        cleaned_content = re.sub(pattern, '', content, flags=re.DOTALL).strip()
        return cleaned_content, tool_calls

    def _combine_messages(self, messages: list[dict], tools_prompt: str = "") -> str:
        """将多轮对话消息拼接成一条完整的对话上下文。"""
        if not messages:
            return tools_prompt

        parts = []

        if tools_prompt:
            parts.append(f"[系统]: {tools_prompt}")

        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")

            if not content:
                continue

            if role == "assistant" and msg.get("tool_calls"):
                tool_calls_str = []
                for tc in msg["tool_calls"]:
                    func = tc.get("function", {})
                    tool_calls_str.append(f"{func.get('name', '')}({func.get('arguments', '')})")
                content = f"[工具调用: {', '.join(tool_calls_str)}]"

            if role == "tool":
                tool_name = msg.get("name", "unknown")
                content = f"[工具结果({tool_name}): {content}]"

            role_name = {"user": "用户", "assistant": "助手", "system": "系统", "tool": "工具"}.get(role, role)
            parts.append(f"[{role_name}]: {content}")

        return "\n\n".join(parts)

    def _make_openai_chunk(self, completion_id: str, model: str, delta: dict, finish_reason: str = None) -> str:
        """生成 OpenAI 格式的 SSE chunk"""
        chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [{
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason
            }]
        }
        return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

    def _parse_xiaomi_event(self, event_str: str) -> tuple[str, dict]:
        """解析小米 SSE 事件，返回 (event_type, data)"""
        event_type = ""
        data = {}

        for line in event_str.strip().split('\n'):
            if line.startswith("event:"):
                event_type = line[6:].strip()
            elif line.startswith("data:"):
                try:
                    data = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    pass

        return event_type, data

    async def send_message(self, model_id, messages: list[dict], stream=True, **kwargs):
        """
        发送消息，返回 OpenAI 格式的响应。

        参数:
            model_id: 模型ID
            messages: 消息列表
            stream: 是否流式输出
            tools: OpenAI 格式的工具列表（可选）
        """
        tools = kwargs.pop('tools', None)

        conversationId = await self.get_new_chat()

        tools_prompt = ""
        if tools:
            tools_prompt = self._generate_tools_prompt(tools)

        combined_content = self._combine_messages(messages, tools_prompt)

        data = {
            "msgId": uuid.uuid4().hex,
            "conversationId": conversationId,
            "query": combined_content,
            "isEditedQuery": False,
            "modelConfig": {
                "enableThinking": False,
                "webSearchStatus": "disabled",
                "model": model_id
            },
            "multiMedias": []
        }
        params = {
            'xiaomichatbot_ph': 'exkn64nftCW+y7OaGR5MCg==',
        }

        # 生成 completion_id
        completion_id = f"chatcmpl-{uuid.uuid4().hex[:29]}"

        if stream:
            # 流式模式：转换为 OpenAI 格式
            # 首先发送 role chunk
            yield self._make_openai_chunk(completion_id, model_id, {"role": "assistant"})

            full_content = ""
            full_thinking = ""
            in_thinking = False

            async for message in self.send_chunk_request("POST", "/open-apis/bot/chat", params=params, json=data):
                event_type, event_data = self._parse_xiaomi_event(message)

                if event_type == "message":
                    content = event_data.get("content", "")
                    msg_type = event_data.get("type", "")

                    if not content:
                        continue

                    # 检测思考内容（以 \u0000 开头表示思考内容）
                    if "\u0000" in content:
                        # 思考内容
                        thinking_content = content.replace("\u0000", "")
                        if thinking_content:
                            full_thinking += thinking_content
                            yield self._make_openai_chunk(completion_id, model_id, {"reasoning_content": thinking_content})
                    else:
                        # 普通内容
                        full_content += content
                        yield self._make_openai_chunk(completion_id, model_id, {"content": content})

                elif event_type == "finish":
                    # 发送结束 chunk
                    yield self._make_openai_chunk(completion_id, model_id, {}, "stop")
                    yield "data: [DONE]\n\n"

            await self.success_chat(conversationId, combined_content)

        else:
            # 非流式模式
            full_content = ""
            full_thinking = ""
            full_tool_calls = []

            async for message in self.send_chunk_request("POST", "/open-apis/bot/chat", json=data):
                event_type, event_data = self._parse_xiaomi_event(message)

                if event_type == "message":
                    content = event_data.get("content", "")
                    if content:
                        if "\u0000" in content:
                            thinking_content = content.replace("\u0000", "")
                            full_thinking += thinking_content
                        else:
                            full_content += content

            # 从内容中解析工具调用
            cleaned_content, parsed_tool_calls = self._parse_tool_calls_from_content(full_content)

            result = {"content": cleaned_content, "thinking": full_thinking}

            all_tool_calls = parsed_tool_calls
            if all_tool_calls:
                result["tool_calls"] = all_tool_calls

            yield result

            await self.success_chat(conversationId, combined_content)


async def main():
    qwen = XiaoMiModel('wuxin@comic.xin', 'wuxin@123')

    logger.debug(await qwen.get_model_list())

    messages = [{'role': 'user', 'content': '北京今天天气怎么样？'}]

    print("\n" + "=" * 60)
    print("  OpenAI 格式流式输出")
    print("=" * 60 + "\n")

    # async for chunk in qwen.send_message("mimo-v2-pro", messages, stream=True):
    #     # 直接打印 OpenAI 格式的 chunk
    #     print(chunk, end="")


if __name__ == "__main__":
    asyncio.run(main())

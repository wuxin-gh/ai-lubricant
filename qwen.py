"""通义千问模型 - 兼容旧导入"""
# 从 providers 导入以兼容旧代码
from providers.qwen import QwenProvider, Qwen

__all__ = ["QwenProvider", "Qwen"]


class Qwen:

    BASE_URL = "https://chat.qwen.ai"
    API_SIGNUP = f"{BASE_URL}/api/v1/auths/signup"
    API_SIGNIN = f"{BASE_URL}/api/v2/auths/signin"
    API_AUTHORIZE = f"{BASE_URL}/api/v2/oauth2/authorize"

    # --- 默认配置 ---
    DEFAULT_HEADERS = {
        'User-Agent': user_agent,
        'Source': 'web',
        'Version': '0.2.27'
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
        if self.token is None:
            await self.sign_in()
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.token}",
            'Cookie': f"token={self.token}",
            'User-Agent': user_agent,
            'Source': 'web',
            'Version': '0.2.27',
            'X-Request-Id': str(uuid.uuid4()),
            'Timezone': datetime.datetime.now().strftime('%a %b %d %Y %H:%M:%S GMT+0800')
        }
        headers.update(kwargs.pop('headers', {}))
        kwargs.pop('chunked', False)
        async with aiohttp.ClientSession() as session:
            async with session.request(method, self.BASE_URL + path, headers=headers, **kwargs, proxy=self.proxy) as r:
                return json.loads(await r.text())

    async def send_chunk_request(self, method, path, **kwargs):
        if self.token is None:
            await self.sign_in()
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.token}",
            'Cookie': f"token={self.token}",
            'User-Agent': user_agent,
            'Source': 'web',
            'Version': '0.2.27',
            'X-Request-Id': str(uuid.uuid4()),
            'Timezone': datetime.datetime.now().strftime('%a %b %d %Y %H:%M:%S GMT+0800')
        }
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
        resp = await self.send_request("GET", "/api/models")
        return [{"id": m["id"], "name": m.get("name", m["id"])} for m in resp['data']]

    async def get_new_chat(self, model_id):
        data = {
            "title": "新建对话",
            "models": [
                model_id
            ],
            "chat_mode": "normal",
            "chat_type": "t2t",
        }
        resp = await self.send_request("POST", "/api/v2/chats/new", data=json.dumps(data))
        return resp['data']['id']

    async def send_message(self, model_id, messages: list[dict], stream=True, **kwargs):
        """
        发送消息。

        参数:
            model_id: 模型ID
            messages: 消息列表（客户端传入完整的对话历史）
            stream: 是否流式输出
            tools: OpenAI 格式的工具列表（可选）

        feature_config 参数（可选）:
            thinking_enabled, auto_thinking, thinking_mode, thinking_format, auto_search, research_mode

        多轮对话处理:
            将所有历史消息拼接成一条完整的对话上下文发送给 Qwen
        """
        tools = kwargs.pop('tools', None)

        # 每次请求创建新的 chat_id（无状态设计）
        chat_id = await self.get_new_chat(model_id)

        # 从 kwargs 获取 feature_config，如果没有则使用默认值
        feature_config = kwargs.pop('feature_config', {
            "thinking_enabled": False,
            "output_schema": "phase",
            "research_mode": "normal",
            "auto_thinking": False,
            "thinking_mode": "Disabled",
            "thinking_format": "summary",
            "auto_search": False
        })

        # 生成工具 prompt（如果有 tools）
        tools_prompt = ""
        if tools:
            tools_prompt = generate_tools_prompt(tools)

        # 拼接多轮对话为一条消息
        combined_content = combine_messages(messages, tools_prompt)

        # 构建单条用户消息
        processed_messages = [{
            "role": "user",
            "content": combined_content,
            "chat_type": "t2t",
            "feature_config": feature_config
        }]

        data = {
            "chat_id": chat_id,
            "model": model_id,
            "messages": processed_messages,
            "stream": True,
        }

        kwargs.setdefault('temperature', 0.7)
        kwargs.setdefault('incremental_output', True)
        data.update(kwargs)
        params = {'chat_id': chat_id}

        if stream:
            async for message in self.send_chunk_request("POST", "/api/v2/chat/completions", params=params, data=json.dumps(data)):
                yield message
        else:
            full_content = ""
            full_thinking = ""
            full_tool_calls = []
            async for message in self.send_chunk_request("POST", "/api/v2/chat/completions", params=params, data=json.dumps(data)):
                # 处理多行 SSE 数据
                for line in message.strip().split('\n'):
                    if not line.startswith("data:"):
                        continue
                    line_data = line[5:].strip()
                    if line_data == "[DONE]" or not line_data:
                        continue
                    try:
                        event = json.loads(line_data)
                        logger.debug(event)

                        # 提取思考内容
                        if "data" in event and isinstance(event["data"], dict):
                            d = event["data"]
                            if "thinking" in d and d["thinking"]:
                                full_thinking += d["thinking"]
                            if "reasoning_content" in d and d["reasoning_content"]:
                                full_thinking += d["reasoning_content"]
                            if "text" in d and d["text"]:
                                full_content += d["text"]
                            if "tool_calls" in d and d["tool_calls"]:
                                full_tool_calls.extend(d["tool_calls"])

                        # 提取普通内容
                        if "choices" in event:
                            for choice in event["choices"]:
                                delta = choice.get("delta", {})
                                if "content" in delta and delta["content"]:
                                    full_content += delta["content"]
                                if "tool_calls" in delta and delta["tool_calls"]:
                                    full_tool_calls.extend(delta["tool_calls"])
                    except json.JSONDecodeError:
                        continue

            # 从内容中解析工具调用
            cleaned_content, parsed_tool_calls = parse_tool_calls_from_content(full_content)

            result = {"content": cleaned_content, "thinking": full_thinking}

            # 合并解析出的工具调用和原有的工具调用
            all_tool_calls = full_tool_calls + parsed_tool_calls
            if all_tool_calls:
                result["tool_calls"] = all_tool_calls

            yield result


async def main():
    qwen = Qwen('wuxin@comic.xin', 'wuxin@123')

    # 测试工具调用
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "获取指定城市的天气信息",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "city": {
                            "type": "string",
                            "description": "城市名称"
                        }
                    },
                    "required": ["city"]
                }
            }
        }
    ]

    messages = [{'role': 'user', 'content': '北京今天天气怎么样？'}]

    async for i in qwen.send_message("qwen3.6-plus", messages, tools=tools):
        print(i)


if __name__ == "__main__":
    asyncio.run(main())

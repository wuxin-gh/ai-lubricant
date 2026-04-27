"""小米 AI Studio 模型 - 兼容旧导入"""
# 从 providers 导入以兼容旧代码
from providers.xiaomi import XiaomiProvider, XiaoMiModel

__all__ = ["XiaomiProvider", "XiaoMiModel"]


class XiaoMiModel:

    BASE_URL = "https://aistudio.xiaomimimo.com"

    # --- 默认配置 ---
    DEFAULT_HEADERS = {
        'User-Agent': user_agent,
        'X-Timezone': 'Asia/Shanghai',
        'Referer': 'https://aistudio.xiaomimimo.com/',
        'Origin': 'https://aistudio.xiaomimimo.com/',
    }

    def __init__(self, username, password, proxy=None, cookies=None):
        self.proxy = proxy
        self.username = username
        self.password = password
        self.cookie_key = f"xiaomi:aistudio:{username}"
        self.cookies = cookies
        self.xiaomichatbot_ph = None

    async def _init_cookies(self):
        """初始化 cookies，从 Redis 或远程获取。"""
        if self.cookies is not None:
            return

        await JdbcClient.ping()
        cookies = await JdbcClient.redis.get(self.cookie_key)
        if cookies is None:
            cookies = await AutoTool.get_aistudio_cookies(self.username, self.password)
        await JdbcClient.redis.set(self.cookie_key, cookies)
        self.cookies = cookies

        cookie = SimpleCookie()
        cookie.load(self.cookies)
        cookie_dict = {k: v.value for k, v in cookie.items()}
        self.xiaomichatbot_ph = cookie_dict['xiaomichatbot_ph'].replace('"', '')

    async def send_request(self, method, path, **kwargs) -> dict:
        await self._init_cookies()

        params = kwargs.pop('params', {})
        params['xiaomichatbot_ph'] = self.xiaomichatbot_ph
        kwargs['params'] = params
        headers = dict(self.DEFAULT_HEADERS)
        headers['Cookie'] = self.cookies
        headers.update(kwargs.pop('headers', {}))
        kwargs.pop('chunked', False)
        async with aiohttp.ClientSession() as session:
            async with session.request(method, self.BASE_URL + path, headers=headers, **kwargs, proxy=self.proxy) as r:
                if config.is_debug:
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
        resp = await self.send_request("POST", "/open-apis/chat/conversation/save", json=data)
        assert resp['code'] == 0, resp
        return conversationId

    async def success_chat(self, conversationId, content):
        data = {
            "conversationId": conversationId,
            "content": content
        }
        resp = await self.send_request("POST", "/open-apis/chat/conversation/genTitle", json=data)
        assert resp['code'] == 0, resp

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

        tools_prompt = generate_tools_prompt(tools) if tools else ""
        combined_content = combine_messages(messages, tools_prompt)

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

        completion_id = generate_completion_id()

        if stream:
            # 流式模式：转换为 OpenAI 格式
            yield self._make_openai_chunk(completion_id, model_id, {"role": "assistant"})

            full_content = ""
            full_thinking = ""

            async for message in self.send_chunk_request("POST", "/open-apis/bot/chat", json=data):
                event_type, event_data = parse_sse_event(message)

                if event_type == "message":
                    content = event_data.get("content", "")
                    if not content:
                        continue

                    # 检测思考内容（以 \u0000 开头表示思考内容）
                    if "\u0000" in content:
                        thinking_content = content.replace("\u0000", "")
                        if thinking_content:
                            full_thinking += thinking_content
                            yield self._make_openai_chunk(completion_id, model_id, {"reasoning_content": thinking_content})
                    else:
                        full_content += content
                        yield self._make_openai_chunk(completion_id, model_id, {"content": content})

                elif event_type == "finish":
                    yield self._make_openai_chunk(completion_id, model_id, {}, "stop")
                    yield "data: [DONE]\n\n"

            await self.success_chat(conversationId, combined_content)

        else:
            # 非流式模式
            full_content = ""
            full_thinking = ""

            async for message in self.send_chunk_request("POST", "/open-apis/bot/chat", json=data):
                event_type, event_data = parse_sse_event(message)

                if event_type == "message":
                    content = event_data.get("content", "")
                    if content:
                        if "\u0000" in content:
                            thinking_content = content.replace("\u0000", "")
                            full_thinking += thinking_content
                        else:
                            full_content += content

            # 从内容中解析工具调用
            cleaned_content, parsed_tool_calls = parse_tool_calls_from_content(full_content)

            result = make_openai_response(
                completion_id, model_id, cleaned_content,
                thinking=full_thinking, tool_calls=parsed_tool_calls if parsed_tool_calls else None
            )
            yield result

            await self.success_chat(conversationId, combined_content)

    def _make_openai_chunk(self, completion_id: str, model: str, delta: dict, finish_reason: str = None) -> str:
        """兼容旧方法名，调用公共方法。"""
        return make_openai_chunk(completion_id, model, delta, finish_reason)


async def main():
    qwen = XiaoMiModel('18668178362', 'xiongrun@123')

    logger.debug(await qwen.get_model_list())

    messages = [{'role': 'user', 'content': '北京今天天气怎么样？'}]

    print("\n" + "=" * 60)
    print("  OpenAI 格式流式输出")
    print("=" * 60 + "\n")

    async for chunk in qwen.send_message("mimo-v2-pro", messages, stream=True):
        # 直接打印 OpenAI 格式的 chunk
        print(chunk, end="")


if __name__ == "__main__":
    asyncio.run(main())

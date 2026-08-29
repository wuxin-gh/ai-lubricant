"""本地探针: 用真实 EaiChat 账号实测 JSON 形态工具提示词。

需要本地 redis 在跑 (docker compose up -d redis), 因为 eaichat login 把
ticket/token/ssid 存 redis。跑起来后:

  python _probe_eai_json.py

打印模型本轮实际吐出的 raw content 与解析后的 tool_calls delta, 验证:
1) 模型是否按 fenced json 块吐工具调用 (而非变形 XML)
2) parse 侧是否正确切成 tool_calls delta, 不泄漏工具块到可见文本
"""
import asyncio
import json

from providers.eaichat import EaiChatProvider
from rd import JdbcClient


def _one_tool():
    return [{
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "查询指定城市的天气",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string", "description": "城市名"}},
                "required": ["city"],
            },
        },
    }]


async def run():
    # 初始化 redis (config 从 .env 读连接)
    try:
        await JdbcClient.ping()
        print("[probe] redis ok")
    except Exception as e:
        print(f"[probe] redis 不可用, eaichat login 需要它: {e}")
        return

    p = EaiChatProvider("19273417155", "A@1866817")
    try:
        ok = await p.init_auth()
        print(f"[probe] init_auth={ok}")
        if not ok:
            return
        await p.fetch_upstream_model_list()
        model_map = dict(EaiChatProvider._model_key_map)
        if not model_map:
            print("[probe] 拿不到模型列表")
            return
        model_id = next(iter(model_map))
        print(f"[probe] 用模型: {model_id} -> keyModel {model_map[model_id]}")

        msgs = [{"role": "user", "content": "帮我查一下北京今天天气"}]
        raw_content = []
        tool_calls = []
        async for piece in p.chat(model_id, msgs, stream=True, tools=_one_tool()):
            if not isinstance(piece, str):
                continue
            for line in piece.splitlines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    continue
                for ch in obj.get("choices") or []:
                    delta = ch.get("delta") or {}
                    if delta.get("content"):
                        raw_content.append(delta["content"])
                    if delta.get("tool_calls"):
                        tool_calls.extend(delta["tool_calls"])
                    if ch.get("finish_reason"):
                        print("finish_reason:", ch["finish_reason"])
    finally:
        try:
            await p.close()
        except Exception:
            pass
        await JdbcClient.close()

    print("=== RAW CONTENT (client-visible) ===")
    print("".join(raw_content))
    print("=== TOOL CALLS PARSED ===")
    print(json.dumps(tool_calls, ensure_ascii=False, indent=2))


asyncio.run(run())

"""marvis-agent：Marvis 执行器（独立部署的常驻小程序）。

由节点负责安装/升级/守护；自身通过 WS 连平台 llm 服务，接受
「起停客户端 / 截图二维码 / 提取凭据 / 聊天出站」任务。
协议契约见 docs/marvis-agent-ws-contract.md。
"""
__version__ = "1.1.0"  # 1.1.0：登录改节点手动登录（login_state）+ macOS 导入/出票通道

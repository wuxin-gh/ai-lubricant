"""Bot 通道适配器契约（``user_platform/bots`` 插件架构）。

每个通道（微信 / 飞书 / 未来钉钉…）只实现三件事：

1. **接受消息**：``start/stop`` 起停监听（内部自己管 asyncio 任务/线程）；
   收到文本后调用 ``bots.framework.on_message`` —— 绑定校验、会话定位、跑
   agent 回合全在框架管线里，通道不写业务逻辑。
2. **发送消息**：``send_text`` —— 回复、通知投递、主动推送共用这一个口；
   分片/重试/通道私有状态（如微信 context_token）由通道自理。
3. **接入**：``validate_and_create/revalidate``（表单型）；扫码型接入流程由
   通道模块自己的登录会话函数配合通道路由完成，最终也落到框架的持久化口。

其余一切（统一表、绑定 agent、会话隔离、用途提示词、通知中心）由框架负责。
新增一个通道 = 实现本契约 + ``registry.register`` 一行，框架/页面/通知中心零改动。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class BotNoPeer(Exception):
    """该通道需要既定对端才能发送，但 bot 还没聊过天（通知投递 → skipped）。"""


class BotNotReady(Exception):
    """凭据缺失/解封失败等「接入未就绪」，用户需要重新接入（发送 → 409）。"""


class BotTokenInvalid(Exception):
    """通道凭据已失效（微信 -14 / 飞书 token 错误）→ 框架置状态并停监听。"""


class BotSendError(Exception):
    """通道侧发送失败（网络/对端拒绝等瞬态错误，发送 → 502、通知 → failed）。"""


class BotChannel(ABC):
    """通道适配器。实例化一次做单例，注册进 ``registry``。"""

    kind: str = ""
    label: str = ""
    connect_mode: str = "form"  # "scan"（扫码）| "form"（表单填凭据）
    prompt_hint: str = ""  # 组合会话 system_prompt 的渠道提示（英文，带前导空行）

    def capabilities(self, bot: Any) -> dict[str, bool]:
        """该 bot 在本通道下支持的能力（webhook 型 bot 无收消息/会话）。"""
        return {"receive": True, "conversations": True}

    def public_view(self, bot: Any) -> dict[str, Any]:
        """脱敏展示字段（绝不包含凭据明文），并入 API 出参。"""
        return {}

    def start(self, bot: Any) -> None:
        """开始接受消息。须幂等：已在监听则 no-op。同步方法（内部起任务/线程）。"""

    def stop(self, bot_id: str) -> None:
        """停止接受消息。须幂等。"""

    @abstractmethod
    async def send_text(self, bot: Any, text: str, *, peer: str = "") -> int:
        """发送一条文本（分片通道自理），返回发送片数。

        无对端抛 ``BotNoPeer``；凭据失效抛 ``BotTokenInvalid``；未就绪抛
        ``BotNotReady``；瞬态失败抛 ``BotSendError``。
        """

    async def validate_and_create(self, owner_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """表单型接入：校验凭据并返回落库字段。

        返回 ``{"name", "external_id", "credentials", "status", "status_info"}``；
        校验失败抛 ``HTTPException(400)``。扫码型通道不用实现。
        """
        raise NotImplementedError

    async def apply_edit(self, bot: Any, patch: dict[str, Any]) -> None:
        """编辑定型（可选实现）：改通道私有参数（如 a11y 的监听群/触发方式/绑定设备）。

        ``patch`` 来自 API 的 ``params`` 字段，通道自己解释并校验；不实现 =
        该通道不支持编辑参数（仅名称/启停/用途可改）。
        """
        raise NotImplementedError

    async def revalidate(self, bot: Any) -> None:
        """重新校验凭据并就地刷新 bot（凭据/status/status_info）。可选实现。"""

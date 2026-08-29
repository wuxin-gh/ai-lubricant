"""FX Gateway Proxy 代码渠道样例 —— 演示「上游已是兼容接口时，代码渠道只写认证 + 请求头」。

上游 [fx-gateway-proxy](https://github.com/Xeron2000/fx-gateway-proxy) 是 Vercel AI Gateway
免费 GLM 池的 OpenAI 兼容反代（自带多 Key 轮换与 429 冷却退避）。它对外暴露标准
`/v1/chat/completions`、`/v1/models`，所以聊天链路一行都不用写：URL 拼接、payload 构造、
SSE 解析、非流式聚合、工具调用、重试、限流、代理出口全部回落 CustomProvider 配置驱动实现。

本样例只写两个钩子：

1. `init_auth` —— 反代无账号体系，有渠道地址即可用（凭据校验交给真实请求）。
2. `headers`   —— 把账号密钥塞进 Authorization；顺带按 FX 的免费池识别规则加 UA。

## 两种密钥不要混（这是接这个上游最容易踩的一处）

| 位置 | 填什么 |
| --- | --- |
| 本渠道账号的密码 | 反代的**客户端访问密码**（FX 的 `PROXY_API_KEY`）；FX 没设就填 `dummy` |
| FX 自己的环境变量 | Vercel 的真实 `vck_...`（`AI_GATEWAY_API_KEYS`），**不要**填到本渠道账号里 |

真实 `vck_...` 只存在于 FX 进程侧，本渠道拿到的是「进反代的门票」。把 `vck_...` 填进账号
虽然也能跑（FX 允许请求头直传 key），但那样多 Key 轮换与冷却退避就全废了——FX 会用你
传的那一把，负载路由形同虚设。

## 渠道配置怎么填

- 渠道地址：`http://127.0.0.1:18080`（FX 监听地址；跨机换成实际可达地址）
- 协议行：`openai` / 路径 `/v1/chat/completions` / 上游流式开
- 模型路径：`/v1/models`
- 模型：`zai/glm-5.2`、`zai/glm-5.2-fast`

`FX_FORCE_FREE_POOL_MARKERS` 见下方常量注释：正常接反代时保持 False，反代已经代你打好
免费池标记了；只有把渠道地址直接指向 `https://ai-gateway.vercel.sh` 绕过反代时才需要 True。

下面 import 的 logger 等，加载器已注入 exec 命名空间，保留 import 只为让本文件在编辑器里
也是合法 Python。不要写 PROVIDER_NAME：加载器强制覆盖为渠道 id。
"""
from loguru import logger

# 免费池识别标记。FX 反代自己会给上游请求打 `User-Agent: fx/x.y.z` + body.headers
# （`user-agent` 与 `x-title` 必须同时存在），缺任一标记 Vercel 就回
# customer_verification_required（要求绑卡）。经反代走时这层已经打好了，本渠道再打一遍
# 只是覆盖出站 UA、无害但无用，故默认 False。
# 改成 True 的唯一场景：渠道地址直连 https://ai-gateway.vercel.sh、不经反代——那时标记
# 得由本渠道自己打，但同时也就没有多 Key 轮换了（那是反代提供的能力）。
FX_FORCE_FREE_POOL_MARKERS = False

# UA 前缀是大小写敏感的，且只校验前缀（`fx/` 或 `eve/`），具体版本号不影响识别。
FX_USER_AGENT = "fx/0.0.3"
FX_TITLE = "fx"


class FxGatewayChannel:
    """FX Gateway Proxy：认证 + 请求头两个钩子，聊天全走渠道配置。"""

    # 反代侧的密码是静态的，不会过期，也没有 refresh 语义。
    SUPPORTS_TOKEN_AUTO_REFRESH = False

    # 反代地址必须由用户在「渠道配置 → 渠道地址」填写，不写死。
    REQUIRES_BASE_URL = True

    # 关掉 opencode / claude-code 那套伪装头。FX 反代按 OpenAI 标准解析请求，
    # 伪装头对它无意义；更要紧的是伪装头会覆盖 User-Agent，把免费池标记冲掉。
    APPLY_CLIENT_PRESET = False

    # 不写 account_schema：账号就是默认的用户名 + 密码两栏（用户名仅用于区分多账号，
    # 密码放反代访问密码）。多字段 / OAuth 才需要 account_schema，见 device_auth 样例。

    @staticmethod
    async def init_auth(p, is_check: bool = False) -> bool:
        """有渠道地址即视为可用。

        不在这里探测上游：反代的 /v1/models 是要转发到 Vercel 的，体检打它等于白烧一次
        上游配额；凭据是否有效会在真实请求里暴露，由框架的冻结 / 冷却机制接管。
        """
        if not p.base_url:
            logger.warning("[fx-gateway] 渠道地址为空，先在渠道配置里填 FX 的监听地址")
            return False
        return True

    @staticmethod
    def headers(p, base: dict, kwargs: dict) -> dict:
        """后处理：框架已按 openai 协议算好头，这里只补 Authorization（+ 可选免费池 UA）。"""
        # p.api_key 就是账号密码（CustomProvider 把 password 兜到 _api_key）。
        token = p.api_key or p.password
        if token:
            base["Authorization"] = f"Bearer {token}"
        elif not FX_FORCE_FREE_POOL_MARKERS:
            # FX 未设 PROXY_API_KEY 时它不校验 Authorization，缺头也能跑；记一条便于排查。
            logger.debug("[fx-gateway] 账号未填密码，按 FX 未启用 PROXY_API_KEY 处理")

        if FX_FORCE_FREE_POOL_MARKERS:
            base["User-Agent"] = FX_USER_AGENT
            base["X-Title"] = FX_TITLE
            base["HTTP-Referer"] = "github.com/vercel-labs/fx"
        return base

    @staticmethod
    def payload(p, endpoint: str, model_id: str, messages: list, stream: bool, kwargs: dict) -> dict:
        """后处理请求体。只在直连 Vercel（绕过反代）时才需要注入 body.headers 标记。

        经 FX 反代走时返回未改动的 body —— 反代自己会加这一段。
        """
        body = dict(kwargs["_base_payload"])
        if FX_FORCE_FREE_POOL_MARKERS:
            # Vercel 靠「HTTP UA 前缀」+「body.headers 同时含 user-agent 与 x-title」
            # 两个标记共同识别促销请求，缺一即要求绑卡。
            body["headers"] = {"user-agent": FX_USER_AGENT, "x-title": FX_TITLE}
        return body

import json
import asyncio
from tencentcloud.common import credential
from tencentcloud.common.profile.client_profile import ClientProfile
from tencentcloud.common.profile.http_profile import HttpProfile
# 💡 注意：导入的是带有 .async_client 的异步客户端
from tencentcloud.teo.v20220901 import models
from tencentcloud.teo.v20220901 import teo_client, models


def get_edgeone_preview_url():
    # 1. 认证信息，请替换为您的真实 SecretId 和 SecretKey
    cred = credential.Credential("IKIDxkW7VhfT4To5B8uWxIfsNhoiPvDNPL7q", "mMakn6FE0ZxJbondKrDoDQQCpGBzc2OX")

    # 2. 配置客户端
    httpProfile = HttpProfile()
    httpProfile.endpoint = "teo.tencentcloudapi.com"  # EdgeOne API 端点

    clientProfile = ClientProfile()
    clientProfile.httpProfile = httpProfile

    # 3. 初始化客户端，地域参数示例为上海（华东地区）
    client = teo_client.TeoClient(cred, "ap-shanghai", clientProfile)

    # 4. 构造 API 请求参数
    req = models.CreatePrefetchTaskRequest()

    # 关键参数说明：
    # ZoneId: 您的站点 ID，可在 EdgeOne 控制台获取
    # Targets: 需要预热（预览）的 URL 列表
    # EncodeUrl: 是否对 URL 进行编码，通常为 False
    params = {
        "ZoneId": "zone-3r1v2auma7df",
        "Targets": ["https://deepseek-v4-3qq8bikh.edgeone.dev"],  # 替换为您想预览的具体页面URL
        "EncodeUrl": False
    }
    req.from_json_string(json.dumps(params))

    # 5. 发起调用并获取响应
    try:
        resp = client.CreatePrefetchTask(req)
        # 响应中包含 TaskId，可用于查询预热（预览）状态
        print(f"预热（预览）任务创建成功！任务 ID: {resp.TaskId}")
        print(f"您可以通过此任务 ID 在控制台或使用查询API检查状态。")

        # 注意：预热任务本身不直接返回一个“预览URL”。
        # 预览的本质是让特定URL的内容提前缓存至边缘节点。
        # 您可以直接在浏览器中访问上述 Targets 中的 URL 来验证缓存是否生效（通常需携带特定参数或等待片刻）。
        # 更精确的“测试URL”功能可能需要通过规则引擎的“测试规则”接口实现。

    except Exception as err:
        print(f"调用失败: {err}")


if __name__ == '__main__':
    import json

    get_edgeone_preview_url()

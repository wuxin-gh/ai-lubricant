"""探测 NewAPI / 自定义渠道 /v1/models 上游返回的模型对象到底带哪些字段。

用法：
  1. 把下面的 BASE_URL / API_KEY 改成你 NewAPI 渠道的实际值
  2. python probe_upstream_models.py
  3. 看输出：
     - 单个模型对象的全部字段名（看有没有 context_length / max_tokens / model_info 等）
     - 一个完整示例对象
     - 统计每个字段在多少个模型上出现
"""
import json
import sys
import urllib.request

# ===== 改成你的实际值 =====
BASE_URL = "https://api.stepfun.com/step_plan/v1/models"   # 末尾 /v1/models
API_KEY = "c1BNWI4lv8bZuV2d4AK57tjbHsdtNC7Fv2OKHmrHxDgYT9dD3sQSs3NqcSH2RA9R"                            # 渠道里某个账号的 key
# =========================


def main():
    url = BASE_URL
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except Exception as e:
        print(f"[请求失败] {e}", file=sys.stderr)
        sys.exit(1)

    try:
        data = json.loads(raw)
    except Exception as e:
        print(f"[非 JSON] {e}\n前 500 字:\n{raw[:500]}", file=sys.stderr)
        sys.exit(1)

    # 兼容 {"data": [...]} 或裸数组
    models = data.get("data") if isinstance(data, dict) else data
    if not isinstance(models, list):
        print(f"[结构异常] 顶层类型={type(data).__name__}\n{raw[:500]}", file=sys.stderr)
        sys.exit(1)

    print(f"模型总数: {len(models)}")
    if not models:
        print("上游返回空列表。")
        return

    # 统计每个字段出现次数
    from collections import Counter
    field_counts = Counter()
    for m in models:
        if isinstance(m, dict):
            field_counts.update(m.keys())

    print("\n=== 字段出现频次 ===")
    for k, c in field_counts.most_common():
        print(f"  {k:30s} {c}/{len(models)}")

    # 打印第一个带最多字段的模型作为示例
    richest = max(models, key=lambda m: len(m) if isinstance(m, dict) else 0)
    print("\n=== 最完整的一条模型对象 ===")
    print(json.dumps(richest, ensure_ascii=False, indent=2))

    # 专门看我们关心的 token / 能力字段
    want = [
        "context_length", "context_window", "max_context_tokens", "max_input_tokens",
        "max_tokens", "max_output_tokens", "max_completion_tokens", "output_limit",
        "model_info", "pricing", "capabilities", "reasoning", "tools",
        "input_modalities", "output_modalities", "supported_endpoints",
        "function_calling", "supports_tool_calls",
    ]
    print("\n=== 关键字段是否出现 ===")
    for k in want:
        print(f"  {k:28s} {'有' if k in field_counts else '无'}")


if __name__ == "__main__":
    main()

import hashlib
import json
import re
from collections import OrderedDict
from pathlib import Path
from typing import Callable

from loguru import logger


# ── 可选分词依赖：进程内解析一次，绝不在热路径上反复 import ──────────
#
# 为什么不在函数里写 `import tiktoken`：模块不存在时，每次 import 都要遍历
# sys.meta_path 的所有 finder 去文件系统找一遍，实测 10.8us/次；而模块已缓存时
# 只要 0.034us——相差 317 倍。token 估算在一次请求里会被调用多次（入口校验、选路
# 预占、收尾补 usage、每个 part 一次），生产上只要有一个进程没装 tiktoken /
# tokenizers，这些反复失败的 import 就会变成持续的纯 CPU 消耗（2026-12-11 实测复现）。
#
# 现在改成模块导入期探测一次，结果钉在模块级常量上：装了就拿到对象，没装就是 None，
# 热路径只做一次 `is None` 判断。
def _probe_module(name: str):
    """探测可选依赖，返回模块对象；不可用返回 None。只在模块导入期调用一次。"""
    try:
        return __import__(name)
    except Exception:  # noqa: BLE001 - 依赖缺失/损坏都按「不可用」处理
        return None


_TIKTOKEN = _probe_module("tiktoken")
_TOKENIZERS = _probe_module("tokenizers")


def _tiktoken_encoding(encoding_name: str):
    """取 tiktoken 编码器，进程内按名字缓存。

    tiktoken 自己有 ENCODINGS 缓存，但它内部要拿锁、查构造器表；这里再包一层直接命中
    本地 dict，热路径上少一次函数调用与加锁。
    """
    if _TIKTOKEN is None:
        return None
    cached = _ENCODING_CACHE.get(encoding_name)
    if cached is not None:
        return cached
    try:
        encoding = _TIKTOKEN.get_encoding(encoding_name)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"tiktoken encoding 不可用: encoding={encoding_name}, error={e}")
        return None
    _ENCODING_CACHE[encoding_name] = encoding
    return encoding


_ENCODING_CACHE: dict[str, object] = {}


# SSE 解析器同样只解析一次。message_utils 在模块级导入 usage_utils，所以这里不能在
# 顶层硬导入（会循环）；改成首次使用时解析一次并缓存，之后每个 chunk 只做一次布尔判断。
_SSE_PAYLOAD_PARSER = None
_SSE_PARSER_RESOLVED = False


def _resolve_sse_parser() -> None:
    """首次调用时解析 SSE 解析器并缓存。线程/协程安全：只写一次，之后是读。"""
    global _SSE_PAYLOAD_PARSER, _SSE_PARSER_RESOLVED
    if _SSE_PARSER_RESOLVED:
        return
    _SSE_PARSER_RESOLVED = True
    try:
        from message_utils import iter_sse_payloads  # noqa: PLC0415 - 有意延迟，规避循环导入
        _SSE_PAYLOAD_PARSER = iter_sse_payloads
    except Exception:  # noqa: BLE001
        _SSE_PAYLOAD_PARSER = None


# ── Tokenizer 估算规则 ────────────────────────────────────────────
# 规则自上而下用 re.search 匹配模型 ID，首个命中生效；自定义规则优先于内置规则。
#
# type:
#   chars        字符估算。chars_per_token 管非 CJK 字符，cjk_chars_per_token 管 CJK。
#   tiktoken     OpenAI BPE，encoding 指定编码器。失败降级为 chars。
#   huggingface  真实词表，repo 指定 HF 仓库。词表由管理端预热落盘，运行时只读本地文件；
#                缺词表时降级到 encoding（若配了）再到 chars，绝不在请求链路联网。
#
# calibration: 计数结果乘的系数。闭源模型（claude/gemini 等）拿不到真词表，只能用近似
#              分词器加系数贴合上游真实口径。实测这是最有效的一档修正。
# structural:  是否为 messages 列表叠加每条固定结构开销（OpenAI 口径每条 +3、整体 +3）。
#              默认关闭：实测叠加校准系数后它对准确度几乎无增益。
_BUILTIN_TOKENIZER_RULES = [
    # 顺序敏感：legacy 必须在通用 OpenAI 规则之前，否则 gpt-4-turbo 会被 o200k 抢走。
    {
        "name": "OpenAI legacy",
        "enabled": True,
        "pattern": r"(?i)gpt-(?:3\.5|4(?![o.]))",
        "type": "tiktoken",
        "encoding": "cl100k_base",
    },
    {
        "name": "OpenAI",
        "enabled": True,
        "pattern": r"(?i)(?:gpt-|chatgpt|\bo[134]-)",
        "type": "tiktoken",
        "encoding": "o200k_base",
        # 0.87 由 script/test_data 下 8 条已知真实 prompt_tokens 的 gpt-5.5 请求体标定：
        # 未校准时中位比值 1.152（o200k 平铺对结构化请求偏高），乘 0.87 后中位 ≈ 1.00。
        "calibration": 0.87,
    },
    # 闭源：无公开词表，用 o200k 近似 + 系数贴合上游真实口径。
    {
        "name": "Claude",
        "enabled": True,
        "pattern": r"(?i)(?:claude|anthropic|opus|sonnet|haiku)",
        "type": "tiktoken",
        "encoding": "o200k_base",
        # Claude 口径随上游/中转/缓存差异波动较大，不写死系数；后台试算后按真实日志手动填 calibration。
        "calibration": 1.0,
    },
    {
        "name": "Gemini",
        "enabled": True,
        "pattern": r"(?i)gemini",
        "type": "tiktoken",
        "encoding": "o200k_base",
        "calibration": 1.0,
    },
    # 开源：有公开词表，预热后走真实分词器；未预热时降级到 o200k 近似。
    {
        "name": "GLM",
        "enabled": True,
        "pattern": r"(?i)(?:glm|chatglm|z-ai)",
        "type": "huggingface",
        "repo": "zai-org/GLM-5.2",
        "encoding": "o200k_base",
    },
    {
        "name": "Qwen",
        "enabled": True,
        "pattern": r"(?i)(?:qwen|tongyi)",
        "type": "huggingface",
        "repo": "Qwen/Qwen3.8-27B",
        "encoding": "o200k_base",
    },
    {
        "name": "DeepSeek",
        "enabled": True,
        "pattern": r"(?i)deepseek",
        "type": "huggingface",
        "repo": "deepseek-ai/DeepSeek-V4-Pro",
        "encoding": "o200k_base",
    },
    {
        "name": "MiniMax",
        "enabled": True,
        "pattern": r"(?i)minimax",
        "type": "huggingface",
        "repo": "MiniMaxAI/MiniMax-M3",
        "encoding": "o200k_base",
    },
    # 其余国产/兼容模型：暂无核实过的公开词表，统一用 o200k 近似，好过裸字符估算。
    {
        "name": "OpenAI-compatible",
        "enabled": True,
        "pattern": r"(?i)(?:kimi|moonshot|hunyuan|hy\d|longcat|doubao|yi-|ernie|baichuan|spark|step-)",
        "type": "tiktoken",
        "encoding": "o200k_base",
    },
]
# 兜底：未命中任何规则的未知模型。按实测真实请求体的字符/token 比取值——
# 旧的 chars_per_token=2 对拉丁文本高估约 2 倍，是「预测入」虚高的主因之一。
_DEFAULT_TOKENIZER_RULE = {"type": "chars", "chars_per_token": 3.5, "cjk_chars_per_token": 1.5}
_tokenizer_rules_getter: Callable[[], list[dict]] | None = None

# CJK 及全角标点：BPE 下每字符约占 1 个 token，远高于拉丁文本，必须分开计权。
_CJK_RE = re.compile(
    r"[　-〿぀-ヿ㐀-䶿一-鿿"
    r"豈-﫿＀-￯\U00020000-\U0002ebef]"
)

# 预热后的 HF 词表落盘位置。运行时只读，不联网。
# 仅用于迁移期：本地已有词表先导入 PG，之后本地文件不再被读取。
from project_paths import data_dir as _data_dir

HF_TOKENIZER_DIR = _data_dir() / "tokenizers"
_HF_TOKENIZER_CACHE: dict[str, object] = {}
_HF_TOKENIZER_CACHE_MAX = 8
_hf_warned: set[str] = set()

# PG 词表在进程内的快照。启动时由 load_hf_tokenizers_from_pg() 预载，热路径只读这两个 dict。
# _HF_VOCAB_TEXT: repo → tokenizer.json 原文；_HF_VOCAB_META: repo → {etag, bytes, downloaded_at, updated_at}
_HF_VOCAB_TEXT: dict[str, str] = {}
_HF_VOCAB_META: dict[str, dict] = {}


def set_tokenizer_rules_getter(getter: Callable[[], list[dict]] | None) -> None:
    global _tokenizer_rules_getter
    _tokenizer_rules_getter = getter


def tokenizer_rules() -> list[dict]:
    custom_rules = []
    if _tokenizer_rules_getter is not None:
        try:
            rules = _tokenizer_rules_getter()
        except Exception as e:
            logger.warning(f"tokenizer 规则读取失败: error={e}")
            rules = []
        custom_rules = rules if isinstance(rules, list) else []
    return [*custom_rules, *_BUILTIN_TOKENIZER_RULES]


def resolve_tokenizer_rule(model: str, rules: list[dict] | None = None) -> dict:
    """按模型名解析生效规则。

    rules 显式传入时用它替代「配置里的自定义规则」（内置规则仍作兜底），语义与生产一致。
    管理端试算靠这个参数跑候选规则，避免改全局 getter——那样会污染正在服务的真实请求。
    """
    model = model or ""
    for rule in (tokenizer_rules() if rules is None else [*rules, *_BUILTIN_TOKENIZER_RULES]):
        if not isinstance(rule, dict) or rule.get("enabled") is False:
            continue
        pattern = str(rule.get("pattern") or "")
        if not pattern:
            continue
        try:
            if re.search(pattern, model):
                return rule
        except re.error as e:
            logger.warning(f"tokenizer 规则正则无效: name={rule.get('name')}, pattern={pattern}, error={e}")
            continue
    return dict(_DEFAULT_TOKENIZER_RULE)


def _rule_float(rule: dict, key: str, default: float) -> float:
    try:
        value = float(rule.get(key) or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def estimate_chars_tokens(text: str, rule: dict) -> int:
    """字符估算。CJK 与非 CJK 分开计权——两者的字符/token 比差一个数量级。

    未配 cjk_chars_per_token 时退化为单一比值，保持与历史行为一致。
    """
    chars_per_token = _rule_float(rule, "chars_per_token", 2)
    cjk_raw = rule.get("cjk_chars_per_token")
    if cjk_raw is None:
        return max(1, int((len(text) + chars_per_token - 1) // chars_per_token))
    cjk_per_token = _rule_float(rule, "cjk_chars_per_token", chars_per_token)
    # finditer 让 CJK 计数走正则引擎的 C 循环——逐字符 _CJK_RE.match 是纯 Python，
    # 实测 1MB 中文要 300ms+，而 finditer 只要 ~30ms。这是长上下文热路径上的大头。
    cjk_chars = sum(1 for _ in _CJK_RE.finditer(text))
    other_chars = len(text) - cjk_chars
    tokens = cjk_chars / cjk_per_token + other_chars / chars_per_token
    return max(1, int(tokens + 0.999))


def estimate_tiktoken_tokens(text: str, rule: dict) -> int | None:
    """tiktoken 真分词。依赖在模块导入期已探测一次（见 _TIKTOKEN），热路径不 import。"""
    if _TIKTOKEN is None:
        return None
    encoding_name = str(rule.get("encoding") or "cl100k_base")
    encoding = _tiktoken_encoding(encoding_name)
    if encoding is None:
        return None
    return len(encoding.encode(text))


def hf_tokenizer_path(repo: str) -> Path:
    """预热词表的落盘路径。repo 里的 / 会造成子目录，保持与 HF 仓库结构一致。"""
    return HF_TOKENIZER_DIR / repo / "tokenizer.json"


def _parse_hf_tokenizer(repo: str, text: str):
    """从 tokenizer.json 文本解析 Tokenizer。失败返回 None，不抛——热路径不能崩。

    tokenizers 依赖在模块导入期已探测一次（见 _TOKENIZERS），热路径不 import。
    """
    if _TOKENIZERS is None:
        if "__pkg__" not in _hf_warned:
            _hf_warned.add("__pkg__")
            logger.warning("tokenizers 包未安装，huggingface 规则降级估算")
        return None
    try:
        return _TOKENIZERS.Tokenizer.from_str(text)
    except Exception as e:
        logger.warning(f"HF 词表加载失败: repo={repo}, error={e}")
        return None


def _load_hf_tokenizer(repo: str):
    """加载预热过的词表。同步、只读进程内内存，永不联网、永不查 PG。

    词表 JSON 可达 20MB，解析昂贵，因此进程内缓存；但有界，避免规则配多吃满内存。
    查找顺序：缓存 → PG 预载的内存文本 → 本地文件（迁移期回退）。
    """
    if repo in _HF_TOKENIZER_CACHE:
        return _HF_TOKENIZER_CACHE[repo]
    text = _HF_VOCAB_TEXT.get(repo)
    if text is None:
        # PG 中无此 repo：迁移期可能本地文件还在，兜底一次。
        path = hf_tokenizer_path(repo)
        if not path.is_file():
            return None
        try:
            text = path.read_text(encoding="utf-8")
        except Exception as e:
            logger.warning(f"HF 词表本地文件读取失败: repo={repo}, error={e}")
            return None
    tokenizer = _parse_hf_tokenizer(repo, text)
    if tokenizer is None:
        return None
    if len(_HF_TOKENIZER_CACHE) >= _HF_TOKENIZER_CACHE_MAX:
        _HF_TOKENIZER_CACHE.pop(next(iter(_HF_TOKENIZER_CACHE)), None)
    _HF_TOKENIZER_CACHE[repo] = tokenizer
    return tokenizer


def load_hf_tokenizer(repo: str):
    """公开入口：加载词表，成功返回 tokenizer，否则 None。供管理端预热后自检使用。"""
    return _load_hf_tokenizer(repo)


def invalidate_hf_tokenizer_cache(repo: str | None = None) -> None:
    """清掉进程内词表缓存。管理端重新预热后必须调用，否则仍用旧词表。

    同时清掉告警记录，让降级告警在重新预热失败后还能再报一次。
    """
    if repo:
        _HF_TOKENIZER_CACHE.pop(repo, None)
        _hf_warned.discard(repo)
    else:
        _HF_TOKENIZER_CACHE.clear()
        _hf_warned.clear()
    # 词表更换会改变 HF 规则的估算结果，估算结果缓存一并清——否则预热后
    # 仍然返回旧词表算出的 token 数，直到 LRU 自然挤出。
    _token_estimate_cache.clear()


async def load_hf_tokenizers_from_pg() -> int:
    """启动预载：把 PG 里所有词表文本拉进进程内存。

    PG 未就绪时直接返回 0（测试环境无 DB 也能跑）。解析失败只告警，不抛——词表只是
    估算降级，绝不能拖死启动。解析这里做一次，热路径就只读缓存了。
    调用多次是幂等的（每次重新从 PG 拉取）。
    """
    from db import PostgresClient
    if not PostgresClient.pool:
        return len(_HF_VOCAB_TEXT) or 0
    try:
        rows = await PostgresClient.get_tokenizer_vocabs()
    except Exception as e:
        logger.warning(f"[tokenizer-vocab] 启动预载读 PG 失败，估算将降级: {type(e).__name__}: {e}")
        return len(_HF_VOCAB_TEXT) or 0
    _HF_VOCAB_TEXT.clear()
    _HF_VOCAB_META.clear()
    for row in rows:
        repo = row.get("repo")
        content = row.get("content")
        if not repo or not content:
            continue
        _HF_VOCAB_TEXT[repo] = content
        _HF_VOCAB_META[repo] = {
            "etag": row.get("etag"),
            "bytes": row.get("bytes") or 0,
            "mirror": row.get("mirror"),
            "downloaded_at": row.get("downloaded_at"),
            "updated_at": row.get("updated_at"),
        }
    if _HF_VOCAB_TEXT:
        logger.info(f"[tokenizer-vocab] 已从 PG 预载 {len(_HF_VOCAB_TEXT)} 个词表")
    return len(_HF_VOCAB_TEXT)


async def load_hf_tokenizer_from_pg(repo: str) -> bool:
    """单条重载：预热后自检 / 收到广播后刷新本实例内存。

    只刷新文本与 meta，缓存里的旧 Tokenizer 对象由调用方先 invalidate 清掉。
    """
    from db import PostgresClient
    if not PostgresClient.pool:
        return False
    try:
        row = await PostgresClient.get_tokenizer_vocab(repo)
    except Exception as e:
        logger.warning(f"[tokenizer-vocab] 单条重载失败: repo={repo}, error={e}")
        return False
    if row is None:
        # PG 里也没了（被删？），清掉内存残留，避免用旧文本。
        _HF_VOCAB_TEXT.pop(repo, None)
        _HF_VOCAB_META.pop(repo, None)
        return False
    _HF_VOCAB_TEXT[repo] = row["content"]
    _HF_VOCAB_META[repo] = {
        "etag": row.get("etag"),
        "bytes": row.get("bytes") or 0,
        "mirror": row.get("mirror"),
        "downloaded_at": row.get("downloaded_at"),
        "updated_at": row.get("updated_at"),
    }
    return True


async def migrate_local_vocabs_to_pg() -> int:
    """一次性迁移：把本地磁盘已有词表导入 PG（ON CONFLICT DO NOTHING）。

    在 load_hf_tokenizers_from_pg() 之前调用。PG 已有同名 repo 时不覆盖，
    多实例同时迁移也安全。迁移后本地文件保留作回退，不主动删。
    """
    from db import PostgresClient
    if not PostgresClient.pool:
        return 0
    import json as _json
    # 内置 HF repo 集合：只迁这些，避免乱写无关文件进 PG。
    repos = []
    for rule in _BUILTIN_TOKENIZER_RULES:
        if rule.get("enabled") is False or str(rule.get("type") or "") != "huggingface":
            continue
        repo = str(rule.get("repo") or "").strip()
        if repo and repo not in repos:
            repos.append(repo)
    migrated = 0
    for repo in repos:
        path = hf_tokenizer_path(repo)
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8")
            _json.loads(content)  # 校验，写坏的文件不进 PG
        except Exception as e:
            logger.warning(f"[tokenizer-vocab] 迁移跳过坏文件: repo={repo}, error={e}")
            continue
        meta_path = path.parent / "meta.json"
        etag = size = mirror = None
        if meta_path.is_file():
            try:
                meta = _json.loads(meta_path.read_text(encoding="utf-8"))
                etag = meta.get("etag")
                size = meta.get("bytes")
                mirror = meta.get("mirror")
            except Exception:
                pass
        try:
            await PostgresClient.insert_tokenizer_vocab_if_absent(
                repo, content, etag=etag, size=int(size or len(content)), mirror=mirror
            )
            migrated += 1
        except Exception as e:
            logger.warning(f"[tokenizer-vocab] 迁移写入失败: repo={repo}, error={e}")
    if migrated:
        logger.info(f"[tokenizer-vocab] 从本地磁盘迁移 {migrated} 个词表到 PG")
    return migrated


def estimate_hf_tokens(text: str, rule: dict) -> int | None:
    repo = str(rule.get("repo") or "").strip()
    if not repo:
        return None
    tokenizer = _load_hf_tokenizer(repo)
    if tokenizer is None:
        # 每个 repo 只告警一次，否则每请求一条日志会淹掉日志系统。
        if repo not in _hf_warned:
            _hf_warned.add(repo)
            logger.warning(f"HF 词表未预热，降级估算: repo={repo}")
        return None
    try:
        return len(tokenizer.encode(text, add_special_tokens=False).ids)
    except Exception as e:
        logger.warning(f"HF 分词失败: repo={repo}, error={e}")
        return None


def request_part_to_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _apply_calibration(tokens: int, rule: dict) -> int:
    """按规则系数校准。闭源模型只能用近似分词器 + 系数贴合上游真实口径。"""
    factor = _rule_float(rule, "calibration", 1.0)
    if factor == 1.0:
        return max(1, tokens)
    return max(1, int(tokens * factor + 0.5))


_TOKEN_ESTIMATE_CACHE_MAX = 256
# (规则口径, 文本sha1) → token 数。同一个请求生命周期里，入口校验 / token 预占 / 选路评分 /
# 流式兜底会把**同一段 prompt 文本反复编码 3~4 遍**（py-spy 实测占主线程 50%+ CPU），
# 这里按「生效规则口径 + 文本指纹」去重：命中率 100%（同一请求内），跨请求的长 system prompt
# 也命中。只缓存真分词结果，跳过短文本（缓存簿记不值）。上限有界防内存膨胀。
_token_estimate_cache: OrderedDict[tuple, int] = OrderedDict()


def _rule_cache_key(rule: dict) -> tuple:
    """规则口径指纹：所有影响 token 计数的字段都要进 key。

    只看 name 不够——管理端试算会传同名不同参数的候选规则（不同 calibration 等），
    用 name 做 key 会把试算结果串到线上口径。
    """
    return (
        str(rule.get("name") or ""),
        str(rule.get("type") or "chars").strip().lower(),
        str(rule.get("encoding") or ""),
        str(rule.get("repo") or ""),
        _rule_float(rule, "calibration", 1.0),
        _rule_float(rule, "chars_per_token", 2),
        _rule_float(rule, "cjk_chars_per_token", 2),
    )


def estimate_text_tokens_by_rule(text: str, rule: dict) -> int:
    """按规则统计一段文本的 token。

    降级链：huggingface → tiktoken（若配了 encoding）→ chars。任一环节不可用都不抛异常，
    因为本函数在 token 预占与上下文校验的热路径上，估算失败绝不能影响请求本身。
    """
    if not text:
        return 0
    # 短文本直接算：编码本身 <1ms，缓存查找反而更贵。长文本先查缓存。
    key = None
    cached = None
    if len(text) >= 1024:
        key = (_rule_cache_key(rule), hashlib.sha1(text.encode("utf-8", "replace")).hexdigest())
        cached = _token_estimate_cache.get(key)
    if cached is not None:
        _token_estimate_cache.move_to_end(key)
        return cached
    rule_type = str(rule.get("type") or "chars").strip().lower()
    if rule_type == "huggingface":
        tokens = estimate_hf_tokens(text, rule)
        if tokens is not None:
            result = _apply_calibration(tokens, rule)
        elif rule.get("encoding"):
            tokens = estimate_tiktoken_tokens(text, rule)
            if tokens is not None:
                result = _apply_calibration(tokens, rule)
            else:
                result = _apply_calibration(estimate_chars_tokens(text, rule), rule)
        else:
            result = _apply_calibration(estimate_chars_tokens(text, rule), rule)
    elif rule_type == "tiktoken":
        tokens = estimate_tiktoken_tokens(text, rule)
        result = _apply_calibration(tokens, rule) if tokens is not None else _apply_calibration(estimate_chars_tokens(text, rule), rule)
    else:
        result = _apply_calibration(estimate_chars_tokens(text, rule), rule)
    if len(text) >= 1024:
        _token_estimate_cache[key] = result
        _token_estimate_cache.move_to_end(key)
        while len(_token_estimate_cache) > _TOKEN_ESTIMATE_CACHE_MAX:
            _token_estimate_cache.popitem(last=False)
    return result


def estimate_request_part_tokens(model: str, value, rules: list[dict] | None = None) -> int:
    text = request_part_to_text(value)
    if not text:
        return 0
    rule = resolve_tokenizer_rule(model, rules)
    tokens = estimate_text_tokens_by_rule(text, rule)
    # 结构开销：OpenAI 口径下每条 message 有固定包装开销（role 标记等），
    # 长对话里这部分不可忽略。只对 messages 列表生效，默认关闭。
    if rule.get("structural") and isinstance(value, list):
        tokens += 3 * len(value) + 3
    return max(1, tokens)


def estimate_tokens_from_text(text: str, model: str = "") -> int:
    return estimate_request_part_tokens(model, text)


def request_input_parts(body: dict | None, endpoint: str = "chat") -> list[tuple[str, object]]:
    if not isinstance(body, dict):
        return []
    if endpoint == "responses":
        keys = ("instructions", "input", "tools", "tool_choice", "text", "response_format")
    elif endpoint == "anthropic":
        keys = ("system", "messages", "tools", "tool_choice", "thinking", "metadata", "stop_sequences")
    elif endpoint == "upstream":
        keys = (
            "system", "messages", "input", "instructions", "tools", "functions",
            "tool_choice", "function_call", "thinking", "text", "response_format", "prediction",
        )
    else:
        keys = (
            "system", "messages", "tools", "functions", "tool_choice",
            "function_call", "response_format", "prediction",
        )
    return [(key, body.get(key)) for key in keys]


def estimate_input_token_parts(
    model: str, body: dict | None, endpoint: str = "chat", rules: list[dict] | None = None
) -> dict[str, int]:
    return {
        name: estimate_request_part_tokens(model, value, rules)
        for name, value in request_input_parts(body, endpoint)
        if value is not None
    }


# ── 分级估算：先用字节数做上下界判断，只有灰区才真分词 ──────────────
#
# 依据：UTF-8 字节数天然区分 CJK（3 字节/字）与拉丁（1 字节/字），实测 bytes/token
# 的区间是 [1.914, 5.5]（符号/JSON 密集最紧、纯中文最松）。因此对任意文本：
#
#     bytes / K_MAX <= 真实 token <= bytes / K_MIN
#
# 两个边界都是**严格**成立的（取自实测极值再各放 3% 余量），所以：
#   - 上界 < 窗口  => 真实值必然 < 窗口，可以放心跳过精算；
#   - 下界 > 窗口  => 真实值必然 > 窗口，可以直接判定超限；
#   - 其余（灰区） => 才走 tiktoken 真分词。
#
# 收益：长上下文下 tiktoken 约 20MB/s（1.4MB 要 70ms），而字节统计是 C 层 memcpy
# 级别的操作（同尺寸 0.01ms），差三个数量级。安全区/超限区直接省掉整段分词。
def estimate_input_tokens(
    model: str, body: dict | None, endpoint: str = "chat", rules: list[dict] | None = None
) -> int:
    """精确估算输入 token（真分词）。保留给需要精确值的场景（计费/统计/选路窗口）。"""
    return sum(estimate_input_token_parts(model, body, endpoint, rules).values())


_BYTES_PER_TOKEN_MIN = 1.85   # 实测最小 1.914（符号/JSON 密集），再放 3% 余量（算 token 上界）
_BYTES_PER_TOKEN_MAX = 5.60   # 实测最大 5.5（纯中文），再放 2% 余量（算 token 下界）


def estimate_input_tokens_tiered(
    model: str, body: dict | None, endpoint: str = "chat", rules: list[dict] | None = None
) -> tuple[int, str, dict[str, int]]:
    """分级估算输入 token，返回 ``(tokens, mode, part_tokens)``。

    mode 取值：
      - ``coarse_safe``  字节上界仍小于窗口 → 未分词，返回**上界**（保守偏高）；
      - ``coarse_over``  字节下界已超窗口   → 未分词，返回**下界**（保守偏低）；
      - ``exact``        灰区，走真分词，返回值与 estimate_input_tokens 完全一致。
      - ``no_window``    没有窗口信息，直接精算（无法做边界判断）。

    调用方拿到的 tokens 在 safe/over 两档是**边界值**而非精确值：判断「超没超窗口」
    这个用途下它足够（结论一定正确），但**不能**拿它当计费/统计的精确 token 数。
    """
    # 公开包装：无窗口信息时等价于精算（window=0 走 no_window 分支）。
    return _estimate_input_tokens_tiered(model, body, endpoint, rules, window=0)


def _estimate_input_tokens_tiered(
    model: str, body: dict | None, endpoint: str, rules: list[dict] | None, window: int
) -> tuple[int, str, dict[str, int]]:
    """分级估算实现，返回 ``(tokens, mode, part_tokens)``。

    window<=0 表示没有窗口信息，直接精算。part_tokens 只在 exact 档非空——coarse 档
    没有付出分词成本，就不假装知道各字段占比。
    """
    if window <= 0:
        parts = estimate_input_token_parts(model, body, endpoint, rules)
        return sum(parts.values()), "no_window", parts
    # 只统计非空输入的字节数：省掉序列化，直接量各 part 的 UTF-8 长度。
    # 上界用**全部**字节，下界用**去首尾空白**后的字节：空白字符几乎不产生 token，
    # 却占字节。若下界也按全部字节算，纯空白长文本会被严重高估，落到「必然超限」
    # 分支而误拒一个其实只有百来 token 的请求。strip 是 C 层操作，成本可忽略。
    total_bytes = 0
    lower_bytes = 0
    for _name, value in request_input_parts(body, endpoint):
        if value is None:
            continue
        try:
            raw = request_part_to_text(value).encode("utf-8")
        except Exception:  # noqa: BLE001 - 量不出来就退回精算，不能因估算失败丢请求
            parts = estimate_input_token_parts(model, body, endpoint, rules)
            return sum(parts.values()), "exact", parts
        total_bytes += len(raw)
        lower_bytes += len(raw.strip())
    if total_bytes <= 0:
        return 0, "coarse_safe", {}
    upper = int(total_bytes / _BYTES_PER_TOKEN_MIN) + 1
    lower = int(lower_bytes / _BYTES_PER_TOKEN_MAX)
    if upper < window:
        return upper, "coarse_safe", {}
    if lower > window:
        return lower, "coarse_over", {}
    parts = estimate_input_token_parts(model, body, endpoint, rules)
    return sum(parts.values()), "exact", parts


def _requested_output_tokens(body: dict | None) -> int:
    """从请求体里取客户端显式声明的输出上限（max_tokens/max_completion_tokens）。

    纯函数：只读 body，不依赖模型元数据；返回 0 表示客户端未显式声明。
    """
    if not isinstance(body, dict):
        return 0
    for key in ("max_tokens", "max_completion_tokens"):
        value = body.get(key)
        if value is not None:
            try:
                return max(0, int(value))
            except (TypeError, ValueError):
                return 0
    return 0


def estimate_request_tokens(
    model: str, body: dict | None, endpoint: str = "chat", rules: list[dict] | None = None
) -> dict[str, int]:
    """请求 token 纯测算（公共计算层）。

    返回 ``{part_tokens, input_tokens, output_tokens, total_tokens}``，不读模型窗口上限、
    不抛异常。入口校验、上游校验、选路预估都复用本函数，保证口径一致。

    - input_tokens：请求各输入部分（messages/system/tools 等）token 之和。
    - output_tokens：客户端显式声明的输出上限（max_tokens/max_completion_tokens）；
      未声明则 0。
    - total_tokens：input + output，入口/上游校验用这个跟 max_context_tokens 比。
    """
    part_tokens = estimate_input_token_parts(model, body, endpoint, rules)
    input_tokens = sum(part_tokens.values())
    output_tokens = _requested_output_tokens(body)
    return {
        "part_tokens": part_tokens,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
    }


def content_to_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or item.get("input") or ""))
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False)


def estimate_usage(request_body: dict | None, response_body: dict | None, model: str = "", *, estimated_prompt_tokens: int = 0) -> dict:
    # 输入口径不分协议：request_input_parts(..., "upstream") 读 body 里实际存在的
    # 输入键（messages / input / instructions / system ...），同一份内容无论落在哪个
    # 键上都估出同一个值。写死读 system/messages 会让 Responses 端点恒估出 0。
    #
    # estimated_prompt_tokens：调用方已在请求级算好的输入 token（入口校验/选路预占同源）。
    # 传进来就跳过「拼 prompt 文本 + 整段分词」——收尾补 usage 时这段 prompt 与请求级是
    # 同一份内容，重新 json.dumps + 分词纯属重复，长会话下是纯 CPU 大头。0 表示没有现成
    # 值，回退本地估算，行为与改动前完全一致。
    prompt_text = ""
    if estimated_prompt_tokens <= 0 and isinstance(request_body, dict):
        for _, value in request_input_parts(request_body, "upstream"):
            if value is not None:
                prompt_text += "\n" + request_part_to_text(value)

    completion_text = ""
    if isinstance(response_body, dict):
        choices = response_body.get("choices") or []
        if choices:
            message = (choices[0] or {}).get("message") or {}
            completion_text += content_to_text(message.get("content"))
            completion_text += content_to_text(message.get("reasoning_content"))
            if message.get("tool_calls"):
                completion_text += "\n" + json.dumps(message.get("tool_calls"), ensure_ascii=False)
        for block in response_body.get("content") or []:
            if isinstance(block, dict):
                completion_text += content_to_text(block.get("text") or block.get("content") or block.get("input"))
        for event in response_body.get("events") or []:
            for data in _stream_payloads(event):
                delta = data.get("delta") or {}
                completion_text += content_to_text(delta.get("text") or delta.get("partial_json"))
                if data.get("content_block"):
                    completion_text += content_to_text(data.get("content_block"))
                if data.get("message"):
                    completion_text += content_to_text((data.get("message") or {}).get("content"))

    prompt = estimated_prompt_tokens if estimated_prompt_tokens > 0 else estimate_tokens_from_text(prompt_text, model)
    completion = estimate_tokens_from_text(completion_text, model)
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion, "cached_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0}


def _stream_payloads(chunk) -> list[dict]:
    if isinstance(chunk, dict):
        return [chunk]
    if not isinstance(chunk, str):
        return []
    # 解析器只解析一次并缓存（见 _resolve_sse_parser）。原来这里每个 chunk 都
    # `from message_utils import iter_sse_payloads`：一次流的每个分片都要走一遍
    # import 协议（模块缺失时 10.8us/次，还要吞一次异常）。
    _resolve_sse_parser()
    if _SSE_PAYLOAD_PARSER is None:
        return []
    return [payload for payload in _SSE_PAYLOAD_PARSER(chunk) if isinstance(payload, dict)]


def _usage_value_with_key(usage: dict, *keys: str) -> tuple[int, str | None]:
    """同 usage_value，但额外返回命中的 key（便于判断 token 来源口径）。"""
    for key in keys:
        value = usage
        for part in key.split("."):
            if not isinstance(value, dict):
                value = None
                break
            value = value.get(part)
        if value is not None:
            try:
                return int(value), key
            except (TypeError, ValueError):
                return 0, key
    return 0, None


def _usage_sum_value_with_key(usage: dict, *keys: str) -> tuple[int, str | None]:
    """同 usage_sum_value，但额外返回命中的 key。"""
    for key in keys:
        value = usage
        for part in key.split("."):
            if not isinstance(value, dict):
                value = None
                break
            value = value.get(part)
        if value is None:
            continue
        if isinstance(value, dict):
            total = 0
            stack = list(value.values())
            while stack:
                item = stack.pop()
                if isinstance(item, dict):
                    stack.extend(item.values())
                    continue
                try:
                    total += int(item)
                except (TypeError, ValueError):
                    continue
            if total:
                return total, key
            continue
        try:
            scalar = int(value)
        except (TypeError, ValueError):
            scalar = 0
        if scalar:
            return scalar, key
    return 0, None


def usage_value(usage: dict, *keys: str) -> int:
    value, _ = _usage_value_with_key(usage, *keys)
    return value


def usage_sum_value(usage: dict, *keys: str) -> int:
    """Return the first non-zero scalar value, or sum numeric leaves of a dict value.

    Some upstreams expose cache write as a scalar (cache_creation_tokens), while
    Anthropic-style payloads may expose cache_creation as a breakdown object, e.g.
    {ephemeral_5m_input_tokens, ephemeral_1h_input_tokens}.
    """
    for key in keys:
        value = usage
        for part in key.split("."):
            if not isinstance(value, dict):
                value = None
                break
            value = value.get(part)
        if value is None:
            continue
        if isinstance(value, dict):
            total = 0
            stack = list(value.values())
            while stack:
                item = stack.pop()
                if isinstance(item, dict):
                    stack.extend(item.values())
                    continue
                try:
                    total += int(item)
                except (TypeError, ValueError):
                    continue
            if total:
                return total
            continue
        try:
            scalar = int(value)
        except (TypeError, ValueError):
            scalar = 0
        if scalar:
            return scalar
    return 0


def _input_field_is_total_input(input_key: str | None, cached_key: str | None, cache_creation_key: str | None) -> bool:
    """判断命中的 input 字段是否已经是“总输入”。

    口径：total_tokens = 总输入 + 输出。

    - OpenAI chat: prompt_tokens 本身就是总输入，prompt_tokens_details.* 只是明细。
    - OpenAI Responses: input_tokens 本身是总输入，input_tokens_details.* 只是明细。
    - Anthropic: input_tokens 不含 cache_read/cache_creation；顶层
      cache_read_input_tokens/cache_creation_input_tokens 是并列输入块，需要加回。
    """
    if input_key in ("prompt_tokens", "promptTokens"):
        return True
    if input_key in ("input_tokens", "inputTokens"):
        # input_tokens_details.* 表示 input_tokens 已经是总输入（OpenAI Responses 风格）。
        return any(
            key is not None and key.startswith("input_tokens_details.")
            for key in (cached_key, cache_creation_key)
        )
    return False


def normalize_usage(usage: dict | None) -> dict:
    usage = usage or {}
    native_usage = usage.get("nativeUsage") if isinstance(usage.get("nativeUsage"), dict) else {}
    source = {**native_usage, **usage}
    # raw 分量 + 命中 key（用于判断上游是否已经提供“总输入”）
    input_val, input_key = _usage_value_with_key(
        source, "prompt_tokens", "input_tokens", "promptTokens", "inputTokens"
    )
    completion = usage_value(
        source, "completion_tokens", "output_tokens", "completionTokens", "outputTokens"
    )
    cached, cached_key = _usage_value_with_key(
        source,
        "cached_tokens",
        "cache_read_input_tokens",
        "prompt_tokens_details.cached_tokens",
        "input_tokens_details.cached_tokens",
    )
    cache_creation, cache_creation_key = _usage_sum_value_with_key(
        source,
        "cache_creation_tokens",
        "cache_creation_input_tokens",
        "cache_write_tokens",
        "prompt_cache_miss_tokens",
        "cache_creation",
        "prompt_tokens_details.cache_creation_input_tokens",
        "prompt_tokens_details.cache_creation_tokens",
        "prompt_tokens_details.cache_write_tokens",
        "prompt_tokens_details.prompt_cache_miss_tokens",
        "prompt_tokens_details.cache_creation",
        "input_tokens_details.cache_creation_tokens",
        "input_tokens_details.cache_creation_input_tokens",
        "input_tokens_details.cache_write_tokens",
        "input_tokens_details.prompt_cache_miss_tokens",
        "input_tokens_details.cache_creation",
    )
    reasoning = usage_value(
        source,
        "reasoning_tokens",
        "completion_tokens_details.reasoning_tokens",
        "output_tokens_details.reasoning_tokens",
    )

    # 缓存 = 缓存读 + 缓存写（两者都属于输入 token）。
    cache_total = cached + cache_creation

    # DeepSeek 风格分量对：prompt_cache_hit_tokens + prompt_cache_miss_tokens 恒等于
    # prompt_tokens，即上游已把「总输入」按命中/未命中拆开给出，prompt_tokens 就是总输入。
    # 用 key 是否命中判断（值为 0 也算存在），冷缓存全 miss 时同样成立。
    has_deepseek_cache_split = (
        _usage_value_with_key(source, "prompt_cache_hit_tokens")[1] is not None
        and _usage_value_with_key(source, "prompt_cache_miss_tokens")[1] is not None
    )

    if _input_field_is_total_input(input_key, cached_key, cache_creation_key):
        # 上游声称给了总输入（OpenAI 风格），缓存本应是这份输入里的明细子集。
        # 但部分渠道把缓存从 input 里扣掉了：当 输入 < 缓存 时，说明缓存并未计入
        # 该 input，需要把缓存加回，令 输入 = 缓存 + 输入。缓存为 0 时不触发。
        if has_deepseek_cache_split:
            # 分量对是总输入的权威拆分，prompt_tokens 已是总输入，不能再加回。
            prompt = input_val
        elif cache_total > 0 and input_val < cache_total:
            # 严格小于才是「缓存未计入」的证据。相等是「全部命中缓存」——
            # 此时 input 已是总输入（解释 A），加回会把 prompt_tokens 精确翻倍。
            prompt = input_val + cache_total
        else:
            prompt = input_val
    else:
        # 上游只有输入分量（典型 Anthropic）：常规输入 + 缓存读 + 缓存写 = 总输入。
        prompt = input_val + cache_total

    # total 恒等于 总输入 + 输出，不再采信上游自报 total（上游 total 可能漏缓存或口径不一致）。
    total = prompt + completion
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        "cached_tokens": cached,
        "cache_creation_tokens": cache_creation,
        "reasoning_tokens": reasoning,
    }


def merge_usage(current: dict | None, incoming: dict | None) -> dict:
    """合并两个 usage 字典，仅用 incoming 中的非零值更新 current。

    语义是「incoming 覆盖 current」，供**累计真实上游 usage** 用（每帧全量递增的
    Kimi/vLLM 等，后到的帧就是更新的真值）。不要用它合并估算值——估算的非零小值会
    盖掉上游的真实大值，见 `fill_usage_with_estimate`。
    """
    if not isinstance(incoming, dict):
        return dict(current or {})
    merged = dict(current or {})
    for key, value in incoming.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge_usage(merged[key], value)
        elif value is not None and value != 0:
            merged[key] = value
    return merged


def fill_usage_with_estimate(real_usage: dict | None, estimated_usage: dict | None) -> dict:
    """真实 usage 优先，仅用估算值补真实值缺失（为 0）的分量，返回归一化口径。

    用于上游 usage 残缺时兜底：典型是 eaichat 这类只给 ``{prompt:N, completion:0}``
    甚至完全不发 usage 帧的渠道。

    不能用 `merge_usage(real, estimated)` 替代，有两个原因：
    1. 方向相反——`merge_usage` 让 incoming 覆盖 current，估算出的 ``prompt_tokens=1``
       会盖掉上游真实的 ``prompt_tokens=12345``，total 随之崩成个位数；
    2. 键名跨协议不同——上游可能给 Anthropic 风格 ``input_tokens``，估算给 OpenAI 风格
       ``prompt_tokens``，裸字典合并后两个键并存，`normalize_usage` 优先取
       ``prompt_tokens``（估算值）仍然选错。

    故先把双方各自 `normalize_usage` 到统一口径再按分量取值，绕开键名歧义。
    total 由 `normalize_usage` 按 总输入 + 输出 重算，不单独拼。
    """
    real = normalize_usage(real_usage)
    estimated = normalize_usage(estimated_usage)
    filled = {
        key: (real[key] or estimated[key])
        for key in ("prompt_tokens", "completion_tokens", "cached_tokens",
                    "cache_creation_tokens", "reasoning_tokens")
    }
    # prompt_tokens 此时已是「总输入」（含缓存明细），再过一遍 normalize 时不能让缓存
    # 被二次加回，故显式声明成 OpenAI 风格明细：prompt_tokens_details 的存在会让
    # _input_field_is_total_input 认定 prompt_tokens 就是总输入。
    return normalize_usage({
        "prompt_tokens": filled["prompt_tokens"],
        "completion_tokens": filled["completion_tokens"],
        "prompt_tokens_details": {
            "cached_tokens": filled["cached_tokens"],
            "cache_creation_tokens": filled["cache_creation_tokens"],
        },
        "completion_tokens_details": {"reasoning_tokens": filled["reasoning_tokens"]},
    })

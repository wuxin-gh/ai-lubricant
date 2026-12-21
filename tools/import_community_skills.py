"""把社区高星 Skill 包批量导入技能库（global scope）。

走服务同款 SkillDomainService.import_skill（zip 解析/版本发布/存储路径与
API 完全一致），导入完成后把 scope 从 user 提到 global，让所有用户可见。

用法（仓库根目录）：
    python tools/import_community_skills.py --dir D:/temp/skill-import/packages

幂等：按 name 去重，已存在的跳过。
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server"))

from dotenv_loader import load_project_env  # noqa: E402

load_project_env()

from pathlib import Path


async def main() -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True, help="存放 skill zip 的目录")
    args = ap.parse_args()

    src_dir = Path(args.dir)
    packages = sorted(src_dir.glob("*.zip"))
    if not packages:
        print(f"!! {src_dir} 下没有 zip")
        return 1

    from user_platform.database import init_database
    await init_database()

    # 导入者为系统兜底 admin（deps._EMERGENCY_ADMIN_ID 同款固定 id），保证
    # _get_owned 校验与后续管理操作可用。
    from user_platform.deps import _EMERGENCY_ADMIN_ID
    from user_platform.models_skill import AgentSkill
    from user_platform.skill_domain import skill_domain

    # 系统级说明文案（admin_description 展示用）
    DESC = {
        "docx.zip": "官方文档技能：Word(docx) 创建/编辑/批注/修订，OOXML 级精确操作（anthropics/skills）",
        "xlsx.zip": "官方表格技能：Excel(xlsx) 读写/公式/图表/数据清洗（anthropics/skills）",
        "pdf.zip": "官方 PDF 技能：表单填写/提取/拆分合并/转图片（anthropics/skills）",
        "webapp-testing.zip": "官方 Web 测试技能：Playwright 驱动本地 Web 应用做 UI 验证/截图/控制台日志（anthropics/skills）",
        "skill-creator.zip": "官方 meta 技能：交互式引导创建/评估/打包新 skill（anthropics/skills）",
        "sql-expert.zip": "SQL 专家：多方言(PostgreSQL/MySQL/SQLite/SQLServer) 查询优化/执行计划/Schema 设计/索引（ClaudeSkills）",
        "superpowers-core.zip": "superpowers 流程纪律合集(10个)：TDD/系统化调试/执行计划/脑暴/写计划/完成前验证/代码评审 等（obra/superpowers）",
        "postman.zip": "Postman API 全生命周期：Collection 发现/测试执行/Monitor/Schema 校验（SterlingChin/postman-claude-skill）",
    }

    imported, skipped = [], []
    for pkg in packages:
        name = pkg.stem
        existing = await AgentSkill.get_or_none(name=name, is_deleted=False)
        if existing is not None:
            skipped.append(name)
            continue
        data = pkg.read_bytes()
        resource = await skill_domain.import_skill(
            user_id=str(_EMERGENCY_ADMIN_ID),
            data=data,
            filename=pkg.name,
            source_type="upload",
            source_url=None,
            name_override=name,
            description_override=DESC.get(pkg.name),
            enabled=True,
            is_force_delivery=False,
        )
        # user scope → global：社区通用能力全平台可见
        row = await AgentSkill.get(id=resource["id"])
        row.scope_type = "global"
        row.scope_id = "global"
        row.admin_description = DESC.get(pkg.name)
        await row.save(update_fields=["scope_type", "scope_id", "admin_description", "updated_at"])
        imported.append(name)
        print(f"  + {name}  ({len(data)//1024}KB, id={resource['id'][:8]})")

    print(f"\n导入 {len(imported)} 个：{', '.join(imported) or '无'}")
    if skipped:
        print(f"跳过（已存在）{len(skipped)} 个：{', '.join(skipped)}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

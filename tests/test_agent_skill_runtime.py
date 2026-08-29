from pathlib import Path

from agent.skill_runtime import EffectiveSkill, build_skill_index


def test_platform_skill_index_does_not_treat_experience_as_sop(tmp_path: Path):
    skill = EffectiveSkill(
        id="skill-1",
        name="demo",
        description="Demo platform skill",
        version="1",
        root=tmp_path / "demo",
    )

    index = build_skill_index([skill])

    assert "demo (id=skill-1): Demo platform skill" in index
    assert "experience:" not in index
    assert "SOP" not in index

"""node_upgrade_status：runtime 未安装必须判「需要升级」（安装入口不消失）。

实测 node-04dea00b（节点程序已最新、runtime 缺失）：旧逻辑把 runtime 线跟随
节点线判成不需要升级 → can_upgrade=false → 前端升级卡整块隐藏，用户面对一个
没有按钮的「未安装」死局。修复后「缺失」与「版本空间不可比（存量 semver）」
分流：缺失恒报需要，semver 才跟随节点线。
"""
import sys

import pytest

sys.path.insert(0, "server")
import node_release_catalog as nrc  # noqa: E402


def _latest(version: str = "20261105-1049", runtime_version: str | None = None) -> dict:
    assets: list[dict] = [
        {
            "role": "execution", "component": "node", "platform": "darwin", "arch": "amd64",
            "filename": "node-execution-darwin-amd64", "format": "executable",
            "digest": "sha256:" + "a" * 64, "size_bytes": 1024, "version": version,
        }
    ]
    if runtime_version is not None:
        assets.append({
            "role": "runtime", "component": "runtime", "platform": "any", "arch": "any",
            "filename": "node-runtime.tar.gz", "format": "tar.gz",
            "digest": "sha256:" + "b" * 64, "size_bytes": 2048, "version": runtime_version,
        })
    return {"version": version, "stale": False, "assets": assets}


def test_runtime_missing_needs_upgrade_even_when_node_program_current():
    """节点程序已最新 + runtime 未上报 → runtime 线必须报需要（can_upgrade 打开）。"""
    status = nrc.node_upgrade_status(
        _latest(), node_role="execution", os_name="darwin", arch="amd64",
        current_node_version="20261105-1049", current_runtime_version="",
    )
    assert status["node_program"]["installed"] is True
    assert status["node_program"]["needs_upgrade"] is False
    assert status["runtime"]["installed"] is False
    assert status["runtime"]["needs_upgrade"] is True
    assert status["can_upgrade"] is True


def test_runtime_semver_still_follows_node_line():
    """存量 semver（0.6.0，与发布号不可比）保持旧行为：跟随节点线，不恒报升级。"""
    status = nrc.node_upgrade_status(
        _latest(), node_role="execution", os_name="darwin", arch="amd64",
        current_node_version="20261105-1049", current_runtime_version="0.6.0",
    )
    assert status["runtime"]["needs_upgrade"] is False
    assert status["can_upgrade"] is False


def test_runtime_release_tag_compares_directly():
    """双方都是发布号时直接比：runtime 落后即报升级。"""
    status = nrc.node_upgrade_status(
        _latest(runtime_version="20261105-1049"), node_role="execution",
        os_name="darwin", arch="amd64",
        current_node_version="20261105-1049", current_runtime_version="20261001-0000",
    )
    assert status["runtime"]["installed"] is True
    assert status["runtime"]["needs_upgrade"] is True
    assert status["can_upgrade"] is True


def test_runtime_up_to_date_no_upgrade():
    """runtime 已最新（发布号相等）不报升级，can_upgrade 关闭。"""
    status = nrc.node_upgrade_status(
        _latest(runtime_version="20261105-1049"), node_role="execution",
        os_name="darwin", arch="amd64",
        current_node_version="20261105-1049", current_runtime_version="20261105-1049",
    )
    assert status["runtime"]["needs_upgrade"] is False
    assert status["can_upgrade"] is False


def test_node_program_missing_needs_upgrade():
    """节点程序未上报：两条线都报需要。"""
    status = nrc.node_upgrade_status(
        _latest(), node_role="execution", os_name="darwin", arch="amd64",
        current_node_version="", current_runtime_version="",
    )
    assert status["node_program"]["needs_upgrade"] is True
    assert status["runtime"]["needs_upgrade"] is True
    assert status["can_upgrade"] is True


@pytest.mark.parametrize("latest", [_latest()], ids=["no-runtime-asset"])
def test_runtime_missing_without_runtime_asset_still_flags(latest):
    """latest 里没有 runtime 资产也照样报需要——升级弹窗如实展示「该版本未提供」，
    比整块消失好。"""
    status = nrc.node_upgrade_status(
        latest, node_role="execution", os_name="darwin", arch="amd64",
        current_node_version="20261105-1049", current_runtime_version="",
    )
    assert status["runtime"]["needs_upgrade"] is True
    assert status["runtime"]["latest"] == ""
    assert status["can_upgrade"] is True

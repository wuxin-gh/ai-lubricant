"""Tests for the cross-platform one-click node installer renderers.

These are pure string-contract tests: they make sure repeated installs converge
on one fixed launcher/task/container and that startup entries never embed the
node secret. The actual node binary owns persisted config + the host lock.
"""
from __future__ import annotations

import re

from user_platform import nodes_service
from user_platform.nodes_service import render_install_bat, render_install_script
from node_server import scripts


def test_ios_host_installer_uses_node_ios_binary():
    bootstrap = {**BOOTSTRAP, "role": "ios_host"}
    assets = {
        ("linux", "amd64"): {
            "version": "20260813-1430",
            "url": "https://github.com/o/r/d/node-ios-linux-amd64",
            "sha256": "a" * 64,
        },
    }
    body = render_install_script(
        bootstrap,
        public_base_url="https://model.example.test",
        agent_image="",
        assets=assets,
        ios_host_assets=assets,
    )
    assert 'binary="$bindir/node-ios"' in body
    assert "https://github.com/o/r/d/node-ios-linux-amd64" in body
    assert 'binary="$bindir/node-execution"' not in body


def test_ios_host_selects_ios_release_asset():
    from server.node_release_catalog import select_upgrade_assets

    latest = {
        "version": "20260813-1430",
        "assets": [
            {"role": "execution", "platform": "linux", "arch": "amd64", "version": "20260812-1200"},
            {"role": "ios_host", "platform": "linux", "arch": "amd64", "version": "20260813-1430"},
        ],
    }
    selected = select_upgrade_assets(latest, node_role="ios_host", os_name="linux", arch="amd64")
    assert selected["node"]["role"] == "ios_host"


BOOTSTRAP = {
    "node_id": "node-11111111-2222-3333-4444-555555555555",
    "secret": "JBSWY3DPEHPK3PXP",
    "server_url": "https://nodes.example.test",
    "role": "execution",
    "startup_method": "standalone",
}


def test_versioned_release_directory_is_used_for_public_installer_binary(tmp_path, monkeypatch):
    release = tmp_path / "20260813-1138"
    release.mkdir()
    binary = release / "node-execution-windows-amd64.exe"
    binary.write_bytes(b"node")
    monkeypatch.setattr(nodes_service, "_default_node_bin_candidates", lambda: [tmp_path])

    assert nodes_service.resolve_node_bin_dir() == release
    assert nodes_service.resolve_node_binary(binary.name) == binary


def test_windows_installer_uses_one_fixed_entry_and_migrates_legacy_tasks():
    body = render_install_bat(BOOTSTRAP, public_base_url="https://model.example.test")
    assert 'set "TASK=agent-compose-node"' in body
    assert 'set "RUNNER=%ROOT%\\start-node.cmd"' in body
    assert "agent-compose-node-node-" in body  # legacy task migration matcher
    assert 'run-node-*.bat' in body
    # PATH 注册 + agent-compose-node.cmd shim 经 PowerShell -EncodedCommand（中文名
    # 不再产生，桌面快捷方式已移除）。编码命令存在代表 PATH/shim 链路在。
    assert "-EncodedCommand" in body
    assert "schtasks.exe /Create /F /SC ONLOGON" in body
    # 不再 PowerShell Stop-Process -Force 强杀旧节点：二进制换绑自带优雅停止。
    assert "Stop-Process" not in body
    # 现代一键：不再烘服务端地址/凭证，不再 --install 落配置（改 setup 交互录入）。
    assert 'set "SERVER=' not in body
    assert 'set "NODE_SECRET=' not in body
    assert "--install --install-only" not in body
    assert "agent-compose-node setup" in body  # 完成提示指向 setup
    # 不再创建桌面快捷方式。
    assert "CreateShortcut" not in body
    # 海外默认（不传 mirror_fields）不得烘焙任何国内镜像源。
    assert "NPM_CONFIG_REGISTRY" not in body


def test_windows_runner_and_task_do_not_embed_secret():
    body = render_install_bat(BOOTSTRAP, public_base_url="https://model.example.test")
    # The install command necessarily receives the one-time secret. Restrict the
    # assertion to generated runner/task/shortcut statements.
    runner_lines = [
        line
        for line in body.splitlines()
        if line.startswith('>"%RUNNER%"')
        or line.startswith('>>"%RUNNER%"')
        or "schtasks.exe /Create" in line
        or "CreateShortcut" in line
    ]
    rendered_entries = "\n".join(runner_lines)
    assert BOOTSTRAP["secret"] not in rendered_entries
    assert "NODE_SECRET" not in rendered_entries
    assert "--node-id" not in rendered_entries


def test_windows_management_installer_selects_management_binary():
    bootstrap = {**BOOTSTRAP, "role": "management"}
    body = render_install_bat(
        bootstrap,
        public_base_url="https://model.example.test",
        assets={
            ("windows", "amd64"): {
                "version": "20260813-1430",
                "url": "https://github.com/e/d/agent-compose-node-management-windows-amd64.exe",
                "sha256": "a" * 64,
            },
        },
    )
    # The binary is named after the role; the download URL comes from version.json.
    assert "agent-compose-node-management.exe" in body
    assert "agent-compose-node-management-windows-amd64.exe" in body
    assert "node-execution-windows-amd64.exe" not in body


def test_windows_installer_picks_arch_and_errors_without_a_release():
    """安装脚本在下载时自检架构；没有该架构的版本就报错，不回退服务端镜像。"""
    with_amd64 = render_install_bat(
        BOOTSTRAP,
        public_base_url="https://model.example.test",
        assets={
            ("windows", "amd64"): {
                "version": "20260813-1430",
                "url": "https://github.com/e/d/node-execution-windows-amd64.exe",
                "sha256": "f" * 64,
            },
        },
    )
    # 架构自检 + 两个架构各自的 URL 槽位
    assert 'if /I "%PROCESSOR_ARCHITECTURE%"=="AMD64"' in with_amd64
    assert 'if /I "%PROCESSOR_ARCHITECTURE%"=="ARM64"' in with_amd64
    assert 'set "URL_AMD64=https://github.com/e/d/node-execution-windows-amd64.exe"' in with_amd64
    # arm64 没有资产 → 槽位为空，脚本运行时报错
    assert 'set "URL_ARM64="' in with_amd64
    assert "no published node release covers Windows" in with_amd64
    # sha256 校验（与升级链路同口径）
    assert 'set "SHA_AMD64=' + "f" * 64 + '"' in with_amd64
    assert "certutil.exe -hashfile" in with_amd64
    # 不再走服务端二进制镜像
    assert "/api/v1/public/nodes/binaries/" not in with_amd64

    # 空 catalog：脚本仍生成，但两个架构都会报"无对应版本"
    empty = render_install_bat(BOOTSTRAP, public_base_url="https://model.example.test")
    assert 'set "URL_AMD64="' in empty
    assert 'set "URL_ARM64="' in empty
    assert "no published node release covers Windows" in empty


def test_windows_installer_downloads_runtime_before_register():
    """install.bat 在下载节点程序后、注册前下载 agent-compose runtime 到 Go 的 stateDir，
    这样节点首次注册就带 runtime_version，避免「批准需要 runtime / runtime 需要批准后才下发」的死锁。"""
    body = render_install_bat(
        BOOTSTRAP,
        public_base_url="https://model.example.test",
        assets={
            ("windows", "amd64"): {
                "version": "20260813-1430",
                "url": "https://github.com/e/d/node-execution-windows-amd64.exe",
                "sha256": "f" * 64,
            },
        },
        runtime_assets={
            ("windows", "amd64"): {
                "url": "https://gitee.com/e/r/raw/main/node-releases/v1/files/node-runtime.tar.gz",
                "sha256": "r" * 64,
            },
        },
    )
    # runtime 是平台无关的通用包：一个 URL/SHA 槽位覆盖所有 Windows 架构。
    assert 'set "RT_URL=https://gitee.com/e/r/raw/main/node-releases/v1/files/node-runtime.tar.gz"' in body
    assert 'set "RT_SHA=' + "r" * 64 + '"' in body
    assert 'RT_URL_AMD64' not in body
    assert 'RT_URL_ARM64' not in body
    assert "no published agent-compose runtime archive" in body
    # 解压到 Go 的 stateDir (%APPDATA%\agent-compose\node) 下的 runtime/，对上 RuntimeDir()
    assert "set \"RT_DIR=%STATE_DIR%\\runtime\"" in body
    assert "set \"STATE_DIR=%APPDATA%\\agent-compose\\node\"" in body
    assert "tar.exe -xzf" in body
    # 校验 runtime/dist/cli.js 存在（pack-release.sh 产出的 archive 顶层就是 runtime/）
    assert "runtime\\dist\\cli.js" in body
    # tar.exe 必须存在——没有就报明确错误，而不是静默失败
    assert "where tar.exe" in body


def test_unix_standalone_downloads_from_release_and_errors_without_platform():
    body = render_install_script(
        BOOTSTRAP,
        public_base_url="https://model.example.test",
        agent_image="example/node:latest",
        execution_assets={
            ("linux", "amd64"): {
                "version": "20260813-1430",
                "url": "https://github.com/e/d/node-execution-linux-amd64",
                "sha256": "e" * 64,
            },
            ("darwin", "arm64"): {
                "version": "20260801-1000",
                "url": "https://github.com/e/d/node-execution-darwin-arm64",
                "sha256": "9" * 64,
            },
        },
    )
    # 各平台 URL 内嵌 + 运行时自检 os/arch 选一条
    assert "URL_LINUX_AMD64='https://github.com/e/d/node-execution-linux-amd64'" in body
    assert "URL_DARWIN_ARM64='https://github.com/e/d/node-execution-darwin-arm64'" in body
    assert "URL_LINUX_ARM64=''" in body  # 缺该平台
    assert 'case "$os/$arch" in' in body
    assert 'linux/amd64)   url="$URL_LINUX_AMD64"' in body
    assert "当前没有支持 $os/$arch 的节点发行版本" in body
    # sha256 校验
    assert "sha256sum" in body
    # 不再走服务端二进制镜像
    assert "/api/v1/public/nodes/binaries/" not in body


def test_unix_standalone_has_fixed_launcher_no_baked_credentials():
    body = render_install_script(
        BOOTSTRAP,
        public_base_url="https://model.example.test",
        agent_image="example/node:latest",
    )
    # 现代一键：不再 --install 落配置/凭证；改由操作者随后跑 setup 交互录入。
    assert "--install --install-only" not in body
    assert "SERVER=" not in body
    assert "NODE_SECRET=" not in body
    assert "agent-compose-node setup" in body
    # 交互式安装目录提示：默认 ~/.agent-compose，回车=用默认，tty 才提示；
    # AGENT_COMPOSE_NODE_HOME env 绕过提示（自动化）。docker 形态不走这段。
    assert 'default_root="$HOME/.agent-compose"' in body
    assert "安装目录（回车用默认" in body
    assert 'read -r _answer </dev/tty' in body
    assert "${AGENT_COMPOSE_NODE_HOME" in body
    assert 'start-node.sh' in body
    assert "agent-compose-node.service" in body
    # 不再 --now 启动（config.json 尚未存在，setup 后才 start）；只 enable 登录自启。
    assert "systemctl --user enable agent-compose-node.service" in body
    assert "systemctl --user enable --now" not in body
    # crontab @reboot 已移除：无 systemd 用户会话时不装 cron 行。
    assert "@reboot" not in body
    # 不再创建桌面入口。
    assert ".command" not in body
    assert "ai-lubricant-node.desktop" not in body
    # 海外默认（不传 mirror_fields）不得烘焙任何国内镜像源。
    assert "NPM_CONFIG_REGISTRY" not in body
    # launcher 导出 AGENT_COMPOSE_NODE_STATE_DIR，占位符 sed 注入实际路径。
    assert 'export AGENT_COMPOSE_NODE_STATE_DIR="__STATE_DIR__"' in body
    assert 's#__STATE_DIR__#$state_dir#g' in body
    # launcher 自愈 + 缺 config 时的提示指向 setup。
    assert 'cd "$(dirname "$0")"' in body
    assert 'config=$AGENT_COMPOSE_NODE_STATE_DIR/config.json' in body
    assert "agent-compose-node setup" in body
    assert 'exec "./bin/node-execution"' in body
    # 安装目录选择把 bin/state/work 都收到一个根下（默认 ~/.agent-compose）。
    assert 'state_dir="${AGENT_COMPOSE_NODE_STATE_DIR:-$root/state}"' in body
    assert 'work_root="${AGENT_COMPOSE_NODE_WORK_ROOT:-$root/work}"' in body
    # 末尾打印实际落点
    assert "agent-compose node program installed to: $root" in body


def test_one_click_docker_uses_fixed_container_name():
    bootstrap = {**BOOTSTRAP, "startup_method": "docker"}
    exec_assets = {
        ("linux", "amd64"): {"version": "v1", "url": "https://github.com/e/d/node-execution-linux-amd64", "sha256": "a" * 64},
        ("linux", "arm64"): {"version": "v1", "url": "https://github.com/e/d/node-execution-linux-arm64", "sha256": "b" * 64},
    }
    mgmt_assets = {
        ("linux", "amd64"): {"version": "v1", "url": "https://github.com/e/d/agent-compose-node-management-linux-amd64", "sha256": "c" * 64},
        ("linux", "arm64"): {"version": "v1", "url": "https://github.com/e/d/agent-compose-node-management-linux-arm64", "sha256": "d" * 64},
    }
    body = render_install_script(
        bootstrap,
        public_base_url="https://model.example.test",
        agent_image="example/node:latest",
        execution_assets=exec_assets,
        management_assets=mgmt_assets,
        runtime_assets={
            ("linux", "amd64"): {
                "version": "20260828-1118",
                "url": "https://github.com/e/d/node-runtime.tar.gz",
                "sha256": "e" * 64,
            },
        },
    )
    # Host-wide uniqueness: role does not appear in the container name.
    assert 'CONTAINER="agent-compose-node"' in body
    assert 'agent-compose-${NODE_ROLE}-node' not in body
    assert "--restart always" in body
    # The one-click docker script BUILDS the image locally from the two role
    # binaries plus the Dockerfile, and reuses it for the child execution nodes.
    assert "docker build" in body
    # Both role binaries come from version.json GitHub direct links (per arch).
    assert "https://github.com/e/d/node-execution-linux-amd64" in body
    assert "https://github.com/e/d/agent-compose-node-management-linux-arm64" in body
    assert "/api/v1/public/nodes/docker/Dockerfile" in body
    assert "/api/v1/public/nodes/docker/entrypoint.sh" in body
    # Management nodes forward the image tag to children so the locally-built image is reused.
    assert "AGENT_COMPOSE_AGENT_IMAGE=" in body
    # Missing-platform error path exists (empty URL → clear error, no mirror fallback).
    assert "当前没有支持 linux/" in body
    # 镜像 bake runtime：docker 形态首次 build 下载通用 runtime 归档并 docker build，
    # Dockerfile 把它解压进镜像 state 目录，装齐编辑器 CLI。镜像存在即跳过。
    assert "RT_URL='https://github.com/e/d/node-runtime.tar.gz'" in body
    assert "RT_SHA='" + "e" * 64 + "'" in body
    assert 'download "$RT_URL" "$build_dir/node-runtime.tar.gz"' in body
    assert 'sha256sum "$build_dir/node-runtime.tar.gz"' in body
    assert "bakes runtime + editor CLIs" in body
    # 第二次（镜像存在）跳过下载与 build。
    assert "already present; skipping build" in body


def test_installers_show_download_progress_and_step_counter():
    """入驻脚本要有一条实时下载进度条 + 整体「第 n/总 步」进度提示 + 出口代理打印。

    进度条来自 ``curl --progress-bar``（同时去掉 -s，-s 会把进度表一起静默）；
    整体进度来自 ``step`` 计数函数（standalone）与 ``[n/6]`` 前缀（Windows）。
    出口代理行是入驻排障第一现场：打印实际生效的 mode/url/prefix，network URL
    的凭据必须抹成 ``****``（且必须是纯 bash 参数展开——写 sed 的反向引用会被
    Python f-string 当八进制转义吃掉）。
    """
    proxy = {
        "proxy_mode": "network",
        "proxy_url": "http://alice:s3cret@10.0.0.5:7890",
        "proxy_url_prefix": "",
    }
    standalone = render_install_script(
        BOOTSTRAP,
        public_base_url="https://model.example.test",
        agent_image="example/node:latest",
        execution_assets={
            ("linux", "amd64"): {"version": "v1", "url": "https://github.com/e/d/node-execution-linux-amd64", "sha256": "e" * 64},
        },
        runtime_assets={
            ("linux", "amd64"): {"version": "v1", "url": "https://github.com/e/d/node-runtime.tar.gz", "sha256": "f" * 64},
        },
        proxy_fields=proxy,
    )
    # 每条下载都走 --progress-bar；-fsSL 已不再出现（-s 会吞掉进度条）。
    assert "--progress-bar" in standalone
    assert "-fsSL" not in standalone
    # 整体入驻进度：固定总步数 + step 计数函数 + 每个阶段一条 step 调用。
    # 现代流程 4 步：检测架构 / 下载节点程序 / runtime / 注册自启。
    assert "STEP_TOTAL=4" in standalone
    assert "STEP_NO=$((STEP_NO + 1))" in standalone
    assert standalone.count("step \"") >= 4
    assert "install complete" in standalone
    # 凭证换绑完全交给节点二进制（setup/rebind 自带优雅停止），脚本绝不 pkill。
    assert "pkill" not in standalone
    # 出口代理打印 + 凭据脱敏（渲染出的 bash 执行结果必须是 scheme://****@host）。
    assert "egress proxy:" in standalone
    assert "download: $url" in standalone
    _assert_egress_mask(standalone, "http://****@10.0.0.5:7890")
    # 绝不能把 sed 反向引用写进 f-string（会退化成 chr(1) 静默坏掉脱敏）。
    assert "sed -E" not in standalone

    win = render_install_bat(
        BOOTSTRAP,
        public_base_url="https://model.example.test",
        assets={("windows", "amd64"): {"version": "v1", "url": "https://github.com/e/d/node-execution-windows-amd64.exe", "sha256": "a" * 64}},
        runtime_assets={("windows", "amd64"): {"version": "v1", "url": "https://github.com/e/d/node-runtime.tar.gz", "sha256": "b" * 64}},
        proxy_fields=proxy,
    )
    assert "--progress-bar" in win
    # Windows 步骤前缀是纯 ASCII：cmd 用 OEM 码页解析 .bat，中文会乱码。
    assert "[1/4] detect system arch" in win
    assert "install complete" in win
    assert "egress proxy:" in win
    assert "download: %DL_URL%" in win


def _assert_egress_mask(script: str, want: str) -> None:
    """Run the rendered egress-proxy block verbatim in bash and assert masking.

    The block is pure bash (case + parameter expansion), so extracting it from
    the rendered script and executing it proves the shipping behaviour instead
    of re-implementing it in the test.
    """
    import subprocess

    lines = script.splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith("PROXY_MODE="))
    end = next(i for i, l in enumerate(lines) if "egress proxy:" in l)
    block = "#!/usr/bin/env bash\n" + "\n".join(lines[start : end + 1]) + "\n"
    out = subprocess.run(["bash", "-c", block], capture_output=True, text=True).stdout
    assert want in out, out


def test_installers_print_egress_proxy_before_download():
    """url_prefix 形态：代理行显示 prefix，下载行显示改写后的最终 URL。"""
    body = render_install_script(
        BOOTSTRAP,
        public_base_url="https://model.example.test",
        agent_image="example/node:latest",
        execution_assets={
            ("linux", "amd64"): {"version": "v1", "url": "https://github.com/e/d/node-execution-linux-amd64", "sha256": "e" * 64},
        },
        runtime_assets={
            ("linux", "amd64"): {"version": "v1", "url": "https://github.com/e/d/node-runtime.tar.gz", "sha256": "f" * 64},
        },
        proxy_fields={"proxy_mode": "url_prefix", "proxy_url": "", "proxy_url_prefix": "https://ghfast.top"},
    )
    import subprocess

    lines = body.splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith("PROXY_MODE="))
    end = next(i for i, l in enumerate(lines) if "egress proxy:" in l)
    out = subprocess.run(
        ["bash", "-c", "#!/usr/bin/env bash\n" + "\n".join(lines[start : end + 1])],
        capture_output=True,
        text=True,
    ).stdout
    assert "mode=url_prefix" in out
    assert "https://ghfast.top" in out


def test_server_templates_use_fixed_persisted_entries():
    standalone = scripts.render(
        "standalone",
        role="execution",
        server_url="https://nodes.example.test",
        script_url="https://nodes.example.test/install.sh",
    )
    assert "--install --install-only" in standalone
    assert "start-node.sh" in standalone

    systemd = scripts.render(
        "systemd",
        role="execution",
        server_url="https://nodes.example.test",
        script_url="https://nodes.example.test/install.sh",
    )
    assert "--install --install-only --yes" in systemd
    unit = systemd.split("cat > /etc/systemd/system/", 1)[1]
    assert "AGENT_COMPOSE_NODE_SECRET" not in unit
    assert "ExecStart=$binary" in unit

    docker = scripts.render(
        "docker",
        role="execution",
        server_url="https://nodes.example.test",
        script_url="https://nodes.example.test/install.sh",
        agent_image="example/node:latest",
    )
    assert 'CONTAINER_NAME="${AGENT_COMPOSE_NODE_CONTAINER:-agent-compose-node}"' in docker
    assert "AGENT_COMPOSE_NODE_REPLACE" in docker
    assert "docker build" in docker
    assert "/api/v1/public/nodes/binaries/node-execution-linux-" in docker
    assert "/api/v1/public/nodes/binaries/agent-compose-node-management-linux-" in docker
    assert "/api/v1/public/nodes/docker/Dockerfile" in docker
    assert '-e AGENT_COMPOSE_AGENT_IMAGE="$IMAGE"' in docker

    compose = scripts.render(
        "docker-compose",
        role="management",
        server_url="https://nodes.example.test",
        script_url="https://nodes.example.test/install.sh",
        agent_image="example/node:latest",
    )
    assert "container_name: agent-compose-node" in compose
    assert "$HOME/.agent-compose/compose" in compose
    assert "agent-compose-management-node" not in compose
    assert "docker build" in compose
    assert "AGENT_COMPOSE_AGENT_IMAGE=$IMAGE" in compose
    assert "/api/v1/public/nodes/docker/entrypoint.sh" in compose


def test_rendered_windows_has_no_per_node_task_assignment():
    body = render_install_bat(BOOTSTRAP, public_base_url="https://model.example.test")
    assignments = re.findall(r'^set "TASK=(.+)"$', body, flags=re.MULTILINE)
    assert assignments == ["agent-compose-node"]


def test_public_install_routes_pull_release_and_embed_github_urls(monkeypatch):
    """install.sh / install.bat 路由渲染前读 node_release_catalog，把 GitHub 直链烧进脚本。"""
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    import node_release_catalog
    from user_platform import routes_node_bootstrap

    router = routes_node_bootstrap.router

    release = {
        "version": "20260813-1430",
        "assets": [
            {
                "role": "execution", "platform": "linux", "arch": "amd64",
                "version": "20260813-1430",
                "download_url": "https://github.com/o/r/d/node-execution-linux-amd64",
                "digest": "sha256:" + "1" * 64, "size_bytes": 1024,
            },
            {
                "role": "management", "platform": "windows", "arch": "amd64",
                "version": "20260813-1430",
                "download_url": "https://github.com/o/r/d/agent-compose-node-management-windows-amd64.exe",
                "digest": "sha256:" + "2" * 64, "size_bytes": 1024,
            },
        ],
    }
    async def _bootstrap(node_id):
        return {"node_id": node_id, "secret": "JBSWY3DPEHPK3PXP",
                "server_url": "https://nodes.example.test", "role": "execution",
                "startup_method": "standalone", "proxy_config_id": "proxy-test"}

    async def _proxy_fields(_proxy_config_id):
        return {"proxy_mode": "url_prefix", "proxy_url_prefix": "https://mirror.example.test"}

    monkeypatch.setattr(node_release_catalog, "get_latest_release", lambda: _async(release))
    monkeypatch.setattr(routes_node_bootstrap, "get_node_bootstrap", _bootstrap)
    monkeypatch.setattr(routes_node_bootstrap.nodes_service, "resolved_proxy_fields_for", _proxy_fields)

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    sh = client.get("/api/v1/public/nodes/node-x/install.sh")
    assert sh.status_code == 200
    assert "https://github.com/o/r/d/node-execution-linux-amd64" in sh.text
    assert "/api/v1/public/nodes/binaries/" not in sh.text
    # 节点绑定的代理必须烘进脚本：直连 GitHub 在多数网络会无限挂起下载。
    assert "PROXY_MODE='url_prefix'" in sh.text
    assert "PROXY_URL_PREFIX='https://mirror.example.test'" in sh.text
    assert 'url="${PROXY_URL_PREFIX%/}/${url#/}"' in sh.text

    async def _mgmt_bootstrap(node_id):
        return {**await _bootstrap(node_id), "role": "management"}

    monkeypatch.setattr(routes_node_bootstrap, "get_node_bootstrap", _mgmt_bootstrap)
    bat = client.get("/api/v1/public/nodes/node-x/install.bat")
    assert bat.status_code == 200
    assert "https://github.com/o/r/d/agent-compose-node-management-windows-amd64.exe" in bat.text
    assert "/api/v1/public/nodes/binaries/" not in bat.text


def _async(value):
    import asyncio

    async def _coro():
        return value

    return _coro()


# ── 国内镜像源烘焙（MIRROR_MODE=cn）──────────────────────────────────────────
# 三个渲染形态只在显式传入非空 mirror_fields 时才注入国内源；不传（海外）时
# 渲染结果不含任何镜像字样。这些用例如实覆盖这两条契约。

_MIRROR = {
    "docker_registry_prefix": "docker.1ms.run/",
    "npm_registry": "https://registry.npmmirror.com",
    "apk_mirror": "mirrors.aliyun.com",
}

_LINUX_ASSETS = {
    ("linux", "amd64"): {"url": "https://github.com/o/r/d/node-execution-linux-amd64", "sha256": "a" * 64},
    ("linux", "arm64"): {"url": "https://github.com/o/r/d/node-execution-linux-arm64", "sha256": "b" * 64},
}


def test_docker_installer_bakes_mirror_build_args_and_env():
    body = render_install_script(
        {**BOOTSTRAP, "startup_method": "docker"},
        public_base_url="https://model.example.test",
        agent_image="example/node:latest",
        execution_assets=_LINUX_ASSETS,
        management_assets=_LINUX_ASSETS,
        mirror_fields=_MIRROR,
    )
    # 节点镜像三层海外源各注入一个 build-arg（本地 build 时生效）。
    assert "--build-arg ALPINE_BASE='docker.1ms.run/alpine:3.22'" in body
    assert "--build-arg APK_MIRROR='mirrors.aliyun.com'" in body
    assert "--build-arg NPM_REGISTRY='https://registry.npmmirror.com'" in body
    # 容器运行时注入 npm 源，manageEditor 装/升级编辑器 CLI 才走国内源。
    assert '-e NPM_CONFIG_REGISTRY="https://registry.npmmirror.com"' in body


def test_standalone_installer_exports_npm_registry_in_launcher():
    body = render_install_script(
        BOOTSTRAP,
        public_base_url="https://model.example.test",
        agent_image="example/node:latest",
        assets=_LINUX_ASSETS,
        mirror_fields=_MIRROR,
    )
    # launcher 持久化导出（重启后由 systemd/后台拉起的节点进程也继承 npm 源）。
    assert "export NPM_CONFIG_REGISTRY='https://registry.npmmirror.com'" in body
    # standalone 不 docker build，因此不含 build-arg。
    assert "--build-arg" not in body


def test_windows_installer_persists_npm_registry_in_runner():
    body = render_install_bat(
        BOOTSTRAP,
        public_base_url="https://model.example.test",
        mirror_fields=_MIRROR,
    )
    assert 'set "NPM_CONFIG_REGISTRY=https://registry.npmmirror.com"' in body
    # 该 set 行必须写进固定 runner（重启后由计划任务拉起），不是临时 set。
    assert '>>"%RUNNER%" echo set "NPM_CONFIG_REGISTRY=https://registry.npmmirror.com"' in body


def test_overseas_default_omits_all_mirror_lines():
    # 不传 mirror_fields（海外默认）：三种形态都不得出现任何镜像源字样。
    for method in ("standalone", "docker", "docker-compose"):
        body = render_install_script(
            {**BOOTSTRAP, "startup_method": method},
            public_base_url="https://model.example.test",
            agent_image="example/node:latest",
            assets=_LINUX_ASSETS,
            execution_assets=_LINUX_ASSETS,
            management_assets=_LINUX_ASSETS,
        )
        for token in ("docker.1ms.run", "npmmirror", "mirrors.aliyun.com", "NPM_CONFIG_REGISTRY", "--build-arg"):
            assert token not in body, f"{method} leaked {token}"
    bat = render_install_bat(BOOTSTRAP, public_base_url="https://model.example.test")
    for token in ("docker.1ms.run", "npmmirror", "mirrors.aliyun.com", "NPM_CONFIG_REGISTRY"):
        assert token not in bat, f"bat leaked {token}"


def test_windows_bat_is_pure_ascii():
    """cmd.exe 用 OEM 码页解析 .bat：UTF-8 中文/全角字符会让行边界错乱，把注释
    尾巴当成命令执行（`'...不是内部或外部命令'`，用户实测复现）。中文用户可见
    文案一律走 PowerShell -EncodedCommand（UTF-16LE Base64），.bat 源码必须
    纯 ASCII——这是硬约束，任何后续改动引入一个非 ASCII 字节都算回归。
    控制字符同样禁止：f-string 里 `\\agent` 会被 Python 吃成 BEL 静默写坏路径。"""
    body = render_install_bat(BOOTSTRAP, public_base_url="https://model.example.test")
    bad = [
        (i, line)
        for i, line in enumerate(body.splitlines(), 1)
        if not line.isascii() or any(ord(ch) < 32 for ch in line)
    ]
    assert bad == [], f"non-ASCII/control lines leaked into the .bat: {bad[:5]}"


def test_windows_installer_retries_transient_download_failures():
    """GitHub 直连下载会抽风（curl 52 Empty reply / 55-56 reset，代理抖动同因）。
    两个下载（节点程序 + runtime）各自都要有重试回路 + 放弃路径，半截 .new 文件
    必须在重试前删掉，绝不能流进后续的 certutil 校验。"""
    body = render_install_bat(BOOTSTRAP, public_base_url="https://model.example.test")
    # 每个下载一段独立的 重试→间隔→放弃 标签回路。
    for label in ("nx_bin_retry", "nx_bin_giveup", "nx_rt_retry", "nx_rt_giveup"):
        assert f":{label}" in body, f"missing retry label {label}"
    assert body.count("ping -n 4 127.0.0.1") == 2  # 每段下载一个 3s 重试间隔
    assert "curl.exe -fL --progress-bar --connect-timeout 30 --max-time 1800" in body
    # 每次重试先删半截文件；放弃路径也清掉，绝不流进后续 certutil 校验。
    assert body.count('del /q "%BINARY%.new"') == 3  # 循环内 1 + 放弃 1 + 校验失败 1
    assert body.count('del /q "%RT_ARCHIVE%"') >= 3  # 循环内 + 放弃 + 校验失败等


def test_windows_installer_exposes_agent_compose_node_command():
    """手动启动入口：BIN 目录写一个 agent-compose-node.cmd shim（转发角色二进制
    并透传参数），BIN 目录加进用户 PATH。详情页离线提示展示的就是这条命令。"""
    body = render_install_bat(BOOTSTRAP, public_base_url="https://model.example.test")
    # shim + PATH 注册走 PowerShell -EncodedCommand（.bat 纯 ASCII；cmd 的
    # %%* 写不进生成的 .cmd——实测会被再次执行）。桌面快捷方式已移除，只剩一个。
    assert body.count("-EncodedCommand") == 1
    # 注册失败只警告，不中断安装。
    assert "warning: could not add the node bin dir to the user PATH" in body
    # 安装完成摘要里报出这条命令与 setup 三步。
    assert "command:  agent-compose-node" in body
    assert "agent-compose-node setup" in body
    assert "agent-compose-node start" in body

    # 解出 PATH 注册那段 PowerShell，验证它真的：把 bin 目录前置到用户 PATH
    # （幂等、大小写不敏感），并落一个转发角色二进制、透传参数的 .cmd shim。
    import base64

    payloads = [m.group(1) for m in re.finditer(r"-EncodedCommand ([A-Za-z0-9+/=]+)", body)]
    ps = base64.b64decode(payloads[-1]).decode("utf-16-le")
    assert "SetEnvironmentVariable('Path'" in ps
    assert "'User'" in ps
    assert "-ieq $bin" in ps  # 大小写不敏感去重
    assert "agent-compose\\bin" in ps
    assert "agent-compose-node.cmd" in ps
    assert '"%~dp0node-execution.exe" %*' in ps
    assert "-Encoding ASCII" in ps

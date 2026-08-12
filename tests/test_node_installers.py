"""Tests for the cross-platform one-click node installer renderers.

These are pure string-contract tests: they make sure repeated installs converge
on one fixed launcher/task/container and that startup entries never embed the
node secret. The actual node binary owns persisted config + the host lock.
"""
from __future__ import annotations

import re

from monkeycode_compat.nodes_service import render_install_bat, render_install_script
from node_server import scripts


BOOTSTRAP = {
    "node_id": "node-11111111-2222-3333-4444-555555555555",
    "secret": "JBSWY3DPEHPK3PXP",
    "server_url": "https://nodes.example.test",
    "role": "execution",
    "startup_method": "standalone",
}


def test_windows_installer_uses_one_fixed_entry_and_migrates_legacy_tasks():
    body = render_install_bat(BOOTSTRAP, public_base_url="https://model.example.test")
    assert 'set "TASK=agent-compose-node"' in body
    assert 'set "RUNNER=%ROOT%\\start-node.cmd"' in body
    assert "agent-compose-node-node-" in body  # legacy task migration matcher
    assert 'run-node-*.bat' in body
    assert "Agent Compose Node.lnk" in body
    assert "--install --install-only --yes" in body
    assert "schtasks.exe /Create /F /SC ONLOGON" in body
    assert "StartsWith($root" in body  # process cleanup is path-scoped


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
    body = render_install_bat(bootstrap, public_base_url="https://model.example.test")
    assert "agent-compose-node-management-windows-amd64.exe" in body
    assert "node-execution-windows-amd64.exe" not in body


def test_unix_standalone_persists_config_and_has_fixed_launcher():
    body = render_install_script(
        BOOTSTRAP,
        public_base_url="https://model.example.test",
        agent_image="example/node:latest",
    )
    assert "--install --install-only --yes" in body
    assert 'root="$HOME/.agent-compose"' in body
    assert 'start-node.sh' in body
    assert "agent-compose-node.service" in body
    assert "@reboot" in body
    assert "exec \"$(dirname \"$0\")/bin/node-execution\"" in body


def test_one_click_docker_uses_fixed_container_name():
    bootstrap = {**BOOTSTRAP, "startup_method": "docker"}
    body = render_install_script(
        bootstrap,
        public_base_url="https://model.example.test",
        agent_image="example/node:latest",
    )
    # Host-wide uniqueness: role does not appear in the container name.
    assert 'CONTAINER="agent-compose-node"' in body
    assert 'agent-compose-${NODE_ROLE}-node' not in body
    assert "--restart always" in body
    # The one-click docker script BUILDS the image locally from the two role
    # binaries plus the Dockerfile, and reuses it for the child execution nodes.
    assert "docker build" in body
    assert "/api/v1/public/nodes/binaries/node-execution-linux-" in body
    assert "/api/v1/public/nodes/binaries/agent-compose-node-management-linux-" in body
    assert "/api/v1/public/nodes/docker/Dockerfile" in body
    assert "/api/v1/public/nodes/docker/entrypoint.sh" in body
    # Management nodes forward the image tag to children so the locally-built image is reused.
    assert "AGENT_COMPOSE_AGENT_IMAGE=" in body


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

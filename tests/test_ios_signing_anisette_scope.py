"""Apple ID 的 anisette 来源必须「随账号」持久化并按账号恢复。

故障背景（2026-11-12）：登录弹框里本来就能选远程 anisette 服务器（候选/
自部署），但选择只活在登录那一瞬间的进程级全局里，没写进签名配置的
secret_data。几小时后（或进程重启后）初始化/自动重登再取 anisette 头时，
全局早已回到默认的本地库——本地虚拟指纹被 Apple 风控 403，表现为
「Apple ID 已过期」+ 自动续签死掉。

这里锁定三件事：
1. 登录产物（`_apple_secret_from_session`）带 anisette_server；
2. 物化/自动重登外层按 secret 的值切换来源，退出恢复原值（不污染并发账号）；
3. 富化响应回显 anisette_server（前端编辑回填/详情展示）。
"""
import asyncio

from user_platform import routes_ios


def test_secret_from_session_persists_anisette_server():
    session = {
        "email": "a@b.c",
        "adsid": "adsid-1",
        "auth_token": "tok",
        "auth_token_expiry": 123,
    }
    secret = routes_ios._apple_secret_from_session(
        session, anisette_server="ani.example.test"
    )
    assert secret["anisette_server"] == "ani.example.test"

    # 空 = 本地库：不写字段（旧行为/本地来源账号的现状）。
    secret_local = routes_ios._apple_secret_from_session(session)
    assert "anisette_server" not in secret_local


def test_anisette_scope_switches_and_restores():
    from user_platform.apple_signing import anisette

    previous = anisette.get_remote_server()
    try:
        anisette.set_remote_server("original.example.test")

        async def run():
            async with routes_ios._apple_anisette_scope("per-account.example.test"):
                assert anisette.get_remote_server() == "per-account.example.test"
            # 退出后恢复原值：别的账号/请求不受影响。
            assert anisette.get_remote_server() == "original.example.test"

            # 空值 = 本地库（None），退出同样恢复。
            async with routes_ios._apple_anisette_scope(""):
                assert anisette.get_remote_server() is None
            assert anisette.get_remote_server() == "original.example.test"

        asyncio.run(run())
    finally:
        anisette.set_remote_server(previous)


def test_enrich_profile_exposes_anisette_server():
    row = {
        "id": 1,
        "owner_user_id": "u1",
        "name": "acc",
        "kind": "apple_id",
        "secret_data": {
            "team_id": "TEAM",
            "email": "user@example.test",
            "anisette_server": "ani.example.test",
        },
    }
    out = routes_ios._enrich_profile(row)
    assert out["anisette_server"] == "ani.example.test"
    # 邮箱回显（重新登录表单预填）。密码密文绝不回显。
    assert out["email"] == "user@example.test"
    assert "password_enc" not in out

    # 本地来源账号回显 None（前端展示「本地库」）。
    row["secret_data"] = {"team_id": "TEAM"}
    assert routes_ios._enrich_profile(row)["anisette_server"] is None


def test_materialize_uses_account_anisette_scope():
    """物化入口必须包 scope（按账号切换），不是只在登录时临时设置。"""
    import inspect

    src = inspect.getsource(routes_ios._materialize_apple_id)
    assert "_apple_anisette_scope" in src, (
        "物化（初始化/续签）必须按账号恢复 anisette 来源，否则会话过期后自动重登"
        "仍会落回本地库并继续 403"
    )
    assert 'secret.get("anisette_server")' in src, (
        "scope 的来源必须取自该账号的 secret，而不是进程级残留"
    )

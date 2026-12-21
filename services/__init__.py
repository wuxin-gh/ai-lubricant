"""按域拆分的独立进程入口包（``services.<domain>``）。

每个子包是一个「入口即角色」的独立进程，形如 ``python -m services.<domain>``，
与 ``tunnel_server`` / ``llm.scheduler`` / ``agent_service_v2.workflow_worker``
同一模式：主服务（main.py lifespan）**默认不内嵌**各域循环，由独立进程承载；
``*_ENABLED=true`` 的域由独立进程接管，其余内嵌 main。
不需要 SERVICE_ROLE。
"""
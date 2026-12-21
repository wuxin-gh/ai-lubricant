"""入口：``python -m gateway_lite``。"""

from __future__ import annotations

import logging
import sys

import uvicorn

from .app import _default_config_path, app
from .config import ConfigError, load_config


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        config = load_config(_default_config_path())
    except (ConfigError, OSError) as exc:
        print(f"gateway-lite 启动失败：{exc}", file=sys.stderr)
        return 2
    uvicorn.run(app, host=config.server.host, port=config.server.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
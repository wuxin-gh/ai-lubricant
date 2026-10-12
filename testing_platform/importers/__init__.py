"""接口导入（swagger/apifox 等）：把 OpenAPI 规格变成传输层记录。

* :mod:`~testing_platform.importers.openapi_importer` —— 解析 OpenAPI 3.0
  JSON/YAML（纯 Python，不引三方），为每个 endpoint 生成一条
  ``mc_test_transport`` 记录。
* :mod:`~testing_platform.importers.route_scanner` —— 从代码快照扫 HTTP 路由
  （go/java/python/js/ts）。
* :mod:`~testing_platform.importers.repo_import` —— 扫描 + OpenAPI 规格 → 传输层。
"""
from .openapi_importer import (
    OpenAPIImportError,
    fetch_spec_url,
    import_openapi,
    load_openapi_spec,
)
from .repo_import import import_from_snapshot
from .route_scanner import Route, scan as scan_routes

__all__ = [
    "OpenAPIImportError",
    "Route",
    "fetch_spec_url",
    "import_from_snapshot",
    "import_openapi",
    "load_openapi_spec",
    "scan_routes",
]
"""接口导入（swagger/apifox 等）：把 OpenAPI 规格变成传输层记录。

* :mod:`~testing_platform.importers.openapi_importer` —— 解析 OpenAPI 3.0
  JSON/YAML（纯 Python，不引三方），为每个 endpoint 生成一条
  ``mc_test_transport`` 记录。
"""
from .openapi_importer import (
    OpenAPIImportError,
    import_openapi,
    load_openapi_spec,
)

__all__ = ["OpenAPIImportError", "import_openapi", "load_openapi_spec"]
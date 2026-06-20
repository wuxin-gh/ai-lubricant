# 静态页面、脚本和辅助目录

对应目录：`static/`、`script/`、`wispbyte/`

## static

包含：

- `admin.html`：管理端单页页面。
- `docs-viewer.html`：项目 Markdown 文档查看器。

`docs-viewer.html` 支持：

- 本地 `file://` 打开时读取相对 Markdown。
- 服务端 `/project-docs` 打开时通过 `/project-docs/raw/...` 读取 Markdown。

## script

包含手工测试、临时工具和 API 调用脚本，例如：

- OpenAI 兼容接口测试。
- 创建 API Key。
- Excel 转换脚本。
- 管理页面修改脚本。

## wispbyte

包含 Playwright/CDP 探索脚本、Redback/Wispbyte 相关静态页面和数据。它目前不属于模型 API 主链路。


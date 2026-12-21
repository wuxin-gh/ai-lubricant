---
name: lark-cli
version: 1.0.100
description: 使用飞书官方 CLI（@larksuite/cli）操作飞书全部资源——文档/Wiki/画板/思维导图/多维表格/电子表格/通讯录/审批等。需要读或写飞书内容时调用此 skill；全程走 lark-cli 命令行，不用 MCP。按资源类型读对应内置指南：lark-doc（文档）、lark-base（多维表格）、lark-sheets（电子表格）、lark-contact（通讯录/用户）、lark-approval（审批）等。
---

# 飞书 CLI（lark-cli）

## Platform

- 官方包：`@larksuite/cli`（npm 全局安装，当前 v1.0.100）。**不走 MCP**——lark-mcp 不安装、不依赖。
- 内置 skill 体系：每次做一类操作前先现读对应指南，再执行命令。按需现读、不预加载：
  - `lark-cli skills read lark-doc` —— 文档读写总指南（references：`lark-doc-create-workflow`、`lark-doc-whiteboard`、`lark-doc-xml`）
  - `lark-cli skills read lark-base` —— 多维表格（Base）读写/建表/字段/记录/视图
  - `lark-cli skills read lark-sheets` —— 电子表格
  - `lark-cli skills read lark-contact` —— 通讯录 / 用户名→open_id 解析
  - `lark-cli skills read lark-shared` —— 鉴权与身份选择、权限报错修复
- 鉴权：OAuth 用户授权（人工一次性完成授权，凭据留在使用者本机，不进 prompt）。

## 安装与检查

1. 检查 CLI 可用：`lark-cli --version`（无输出/报错 → `npm install -g @larksuite/cli`，装完重新验证）。
2. 检查授权状态：`lark-cli auth status`。
   - `user` 段 `status: needs_refresh` 会在下次 API 调用自动刷新；`refreshExpiresAt` 已过则需重新登录。
   - 未授权/刷新失效时 `lark-cli auth login --recommend`，把输出的授权链接交人工确认。
3. 首次配置：`lark-cli config init --new`（建 App 凭证）。整体体检 `lark-cli doctor`。
4. 官方 agent skill 包（可选增强）：
   ```bash
   npx -y skills add https://open.feishu.cn --skill -y
   ```
   若被权限策略拦截，提示人工在终端手动执行一次，不要绕过。

## 身份选择（Base/文档/通讯录通用）

涉及个人权限的资源（Base 表、通讯录按名找人）优先 `--as user`；只有明确要求应用身份才 `--as bot`。权限失败不要擅自换身份：先按 `lark-cli skills read lark-shared` 用原身份修。

## 读文档

```bash
lark-cli docs +fetch <文档标识>
```
用于读取需求文档、Wiki 页面、设计说明，并作为产出中的引用来源。

## 创建/更新文档（XML 工作流）

先 `lark-cli skills read lark-doc` + `lark-doc-create-workflow` 取最新语法，然后按四步走：

1. `docs +create` 的 **init-draft** —— 初始化草稿
2. 写草稿 —— 按 `lark-doc-xml` 语法组织内容
3. **parse 校验** —— 先校验再创建，非法 XML 直接报错修正
4. 创建 —— 校验通过后落库

> 流程顺序不可跳：init-draft → 写草稿 → parse 校验 → 创建。校验失败就改草稿，不要带着错误往下走。

## 多维表格（Base）

业务数据（bug 表、需求表等）走 `lark-cli base` 命令：`+record-list/search/get`（读）、
`+record-batch-create/update/upsert/delete`（写）、`+field-list/create`、`+table-create`、
`+view-list`、`+data-query`。写前一定先 `lark-cli skills read lark-base` 确认命令与 CellValue 规则。

## 画板 / 思维导图

文档里用 `lark-doc-whiteboard` 的语法内嵌：

```xml
<whiteboard type="mermaid">
flowchart LR
  A[需求] --> B[设计] --> C[实现]
</whiteboard>
```

先 `lark-cli skills read lark-doc-whiteboard` 确认当前支持的图类型与写法。

## 通讯录

```bash
lark-cli contact +search-user --query "张帅" --as user   # 姓名 → open_id（写 user 字段用）
```

## Rule

- 所有飞书操作只经 lark-cli；不引入其他飞书 MCP/社区 CLI。
- 写操作（文档 parse 校验 / Base 写前 field-list）先校验再提交；失败上报，不静默重试。
- 授权链接、App Secret、访问令牌等凭据只走人工侧，绝不出现在 prompt 或产出中。
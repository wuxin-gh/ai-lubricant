# D13 产物/评论/关系

> 域：Deliverables（版本化）+ Comments + Relations。
> 依赖：D4（任务）。

## 1. 现状坐标

- 评论/附件散落各域；无统一的产物版本化；无重复标记/阻塞关系。

## 2. 目标

对齐 Multica：Deliverables（评论上传文件，重传=新版本）+ Comments（含 @mention）+ Relations（重复标记等）。

## 3. 改动清单

1. **Deliverables**：任务评论上传文件收集在任务侧栏；重传同名同类型 = 同一产物的**新版本**（v2/v3）；详情可按版本切换。
2. **Comments**：任务/issue 评论流；@mention 触发（D12）；**后置行内评论**（Tiptap decoration）。
3. **Relations**：
   - **重复标记**（Mark as duplicate，status→cancelled + 记 original；原任务侧栏 Duplicates 区）。
   - 父子关系（D4 已有）。
   - 阻塞关系（blocked by）。
4. 任务详情侧栏：Deliverables + Relations 区。

## 4. 风险

| 风险 | 级 | 对策 |
|---|---|---|
| 行内评论锚点定位成本高 | 中 | P2 后置（Tiptap decoration） |
| 重复标记的链深限制 | 低 | 一层深（duplicate 不能再做主项） |

## 5. 验收

- 评论上传文件 → 侧栏 Deliverables 出现 → 重传 → v2 → 切版本查看 → @agent 触发 run → 标重复 → 原 issue 侧栏出现 Duplicates → 撤销标记回 todo。

## 6. 分期与工作量

Deliverables 版本化（2-3d）→ Comments + @mention（2d）→ Relations（1-2d）≈ **5-7 人天**；行内评论后置。
# 私有任务状态与历史工具

范围：POSIX规范Runtime，语义已获用户确认。外层ToolAction/ToolResult、App/Cloud响应、PLE帧和continuation版本不变；实现见[runtime_knowledge.py](../../src/saiworks/runtime_knowledge.py)，机制见[资源与上下文](../runtime/resource-budget.md)。两工具沿用可信内部私有操作授权，包括DefaultPolicy readonly中自己的认知数据；外部文件写规则、自定义Policy及完成门槛不变。

| 工具 | 参数 | 行为 |
| --- | --- | --- |
| task_state | action=read | 返回当前revision和完整当前状态；不能带update参数 |
| task_state | action=update、expected_revision、changes | 按版本原子更新所列字段；旧版本拒绝，未列字段保留 |
| runtime_history | action=search、query、可选limit（1–16，默认8） | 当前任务历史的有界字面检索及引用/片段 |
| runtime_history | action=read、id、可选offset（默认0）、max_chars（1–8000，默认4000） | 根据SHA身份分页读取历史，不是当前外部文件；JSON/字节界限可能提前分页 |

changes只接受goal（最多4000字符）及constraints、plan、completed_work、verification_results、unresolved、deliverables（各最多16项，每项512字符），总正文最多24000 UTF-8字节。模型填写的验证/完成是自述，独立trusted_checkpoint仅来自Runtime；不能写预算、权限、可信状态或另一个任务。原始目标另有历史引用，目标投影过长明确标Partial。无最低更新量或每轮记忆义务。

状态首次读取revision=0，此时初始目标也已持久化。冲突、配额及存储错误复用既有notebook_conflict/notebook_quota_exceeded/invalid_argument_value/tool_failed；工具自述错误不能清除外部证据。普通已返回资料不自动反复注入，调用返回仍保留Provider配对；Task State当前视图独立持续投影。

原始历史按内容SHA存储，每项最多2MiB、最多2048项且总量约128MiB；超限明确失败，保留内存/已存原材料，不自动遗忘旧材料换容量。检索最多返回16项、片段200字符；读取序列化正文最多约12000字节，通过next_offset续读。不可变原历史和模型可编辑Task State互不覆盖。不存在跨任务/跨会话查询、外部路径或执行代码参数。

当前额度按任务计，不代表部署全局存储上限；全局TTL清理、同UID强隔离和Windows尚未验收。工具原文留私有存储，公开事件不投影正文或认证字段。回归见[资源/状态/历史](../../tests/test_runtime_resources.py)。

# 执行策略与授权

状态：领域基线与当前实现。执行权限回答某个主体在给定条件下是否可以对某个资源执行某个操作；可访问连接只是输入事实。

## 决策边界

目标策略消费主体、Agent、Task、Capability、Operation、Resource、Target、Risk 与 Context。允许、拒绝、请求人介入、受限执行和沙盒执行是目标决策语义，不是新增的现行返回枚举。

当前 PolicyDecision 仍使用 allowed、requires_confirmation、reason、risk_level、error_code；本轮不变更这些字段。身份、设备、凭据和短期票据的归属见[共享信任设计](../design/trust-domain.md)。

## 当前风险与模式

| 模式 | 直接允许 | 请求确认 | 阻断 |
| --- | --- | --- | --- |
| readonly | read | 无 | 其他风险 |
| confirm | read | write、execute、test、network、destructive、confirm | 未知风险 |
| auto | read、write | execute、test、network、destructive、confirm | 未知风险 |

Shell 的明显破坏性命令会提升风险。当前识别是有限规则，不是任意命令语义分析。同一 Run 内仅对相同动作及参数复用非破坏性批准；命令或目标变化时重新确认，破坏性动作每次单独确认。拒绝与策略阻断保留现有错误语义。

经用户确认，Runtime发行的[私有Notebook工具](working-notebook.md)在DefaultPolicy四种模式中均可读写自己的任务笔记，包含readonly中的私有持久修改；这是独立认知权限，不改变表中外部资源权限。只有真实NotebookTool和任务绑定取得该准入，同名MCP工具或metadata不能声明；自定义Policy仍可拒绝。

## 多层约束

动作同时受能力可见性、参数预检、路径范围、风险 policy、内容检查和委派合同约束。一个层面的批准不覆盖其他层面的拒绝。激活能力不自动授予权限，用户批准写入也不解除内容安全阻断。

当前工作空间外访问先获得实际路径授权，后续操作仍检查路径与风险。子代理有效权限取用户授权、父会话委派、任务合同及当前策略的交集。任务文本或公共状态不能扩大合同。

## 内容保护与执行限制

当前写入检查覆盖 patch 新增行和 Shell 命令字面文本，识别高置信度凭据。命中返回 blocked_by_security_policy，诊断记录类别与位置，不回显秘密。占位值与环境变量引用按现有规则处理。

字面扫描不是完整防泄漏系统；进程组不是隔离；日志脱敏不是执行前阻断。Shell 目前只验证工作目录和执行后的所在目录，不限制命令读取或写入工作区外的路径；批准执行命令不能被解释为获得工作区沙盒保护。Sandbox 是目标执行约束，不因本页描述而成为已有能力。

## 人的决定与无感运行

策略允许时自动运行，不应无故增加确认。需要人的决定时，展示具体动作和授权范围；人的决定由 Runtime 校验，不由界面自行解释或扩大。审批传递与代理是交互机制，不能让模型代替人扩大授权。

当前审批与用户决策等待先持久化，再释放执行槽。前台同步兼容回调在槽外收集人的决定；无界面调用可查询等待并显式推进。批准消费与取消在任务库事务排序；单动作批准不扩大为风险组授权。机制见[等待与续跑](agent-runtime.md#等待与续跑)，跨设备授权仍见[授权交互](../design/approval.md)。

## 目标与差距

尚缺统一主体与目标的策略输入、可验证共享身份、跨设备撤销和恢复闭环；工作状态统一见[路线图](../roadmap.md)。来源信任、artifact 访问与注入抵抗需要完整闭环验证，不能把本页原则全部标记为已实现保护。

实现依据：[policy.py](../../src/saiworks/safety/policy.py)、[guardrails.py](../../src/saiworks/safety/guardrails.py)。

回归入口：[test_tool_risk_policy.py](../../tests/test_tool_risk_policy.py)、[test_content_safety_interceptor.py](../../tests/test_content_safety_interceptor.py)。

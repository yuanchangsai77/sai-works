# 资源预算、上下文与任务持续推进

状态：当前实验实现，已做Mock与历史回放验证；真实模型30分钟对照尚未验收。任务状态只维护[路线图](../roadmap.md)。原理与结果不得混淆：请求变少不等于交付或得分改善。

## 证据与调用链

部署侧第二次wind-diaphragm-shear运行：58主请求、457摘要请求；压缩观测请求时间21310.529秒、输出1281805 Token，占输出99.146%，最终Checks=0且无工程交付。部署RUN_ANALYSIS.md和acceptance/engineering-long-01.json保留脱敏来源。

调用链是ModelTurn.request → OpenAICompatibleModelClient.respond → ModelPromptBuilder.build_messages → ContextPackager.package_segments/_compress_working_set → _compress_context_segment → _request_context_summary → CompetitionModelClient._post_json → 官方egress → Model Core → 上游。旧算法按24000字符切块，逐块摘要再合并，8层循环和末端重试放大请求。workspace_revision使未变历史的缓存失效。原日志没有每次缓存失效标签；回放可解释切块/合并机制，不能倒造精确调用栈。

## 当前压缩与缓存

[打包器](../../src/saiworks/context/packager.py)按消息/观察内容身份保留摘要前缀，仅摘要新增材料；缓存身份包含策略、配置模型、端点及已报告模型版本，撤销全局工作区版本对历史摘要的失效。外部文件读缓存与证据的版本校验仍保留，历史摘要只描述过去，不代表来源现在有效。无法从模型别名推断未报告的上游权重版本。

[模型客户端](../../src/saiworks/model/client.py)每次respond最多一次辅助摘要，不递归切块。已有摘要与新增原始块用平面表示组合，避免把前一份JSON反复作为字符串再编码。原内容已能容纳时直接保留，不额外合并；超长材料选择有界片段时，返回结果强制带Partial及源投影SHA（原始交换另行保留），不把未处理的中间部分说成完整摘要。超时、超限、空摘要、配额拒绝或递归进入后使用[确定性部分视图](../../src/saiworks/context/reduction.py)，不再调用另一模型。原始消息与签名/调用返回配对不原地修改，必需系统/用户内容继续完整保留；必需内容放不下仍明确失败，不删约束凑预算。

普通摘要最多一次。实验对照可在独立副本运行旧切块策略，另强制每次构建最多两请求且受相同全局预算；不能拿它冒充无保护的原六小时基线。按新任务/提交切换回退，禁止热改正在执行的任务。

## 资源所有权与恢复

[BudgetManager/BudgetLimits](../../src/saiworks/resources.py)共享main/compression/memory/child/auxiliary账本。默认512次总模型请求准入、256次私有操作、200万Token准入、64摘要请求、每摘要30秒；压缩累计时间上限为任务总时限5%。无任务时限时摘要默认60秒。最终窗口保留总时限5%且最多300秒。探索阶段的模型请求也不能跨过收尾窗口；该窗口拒绝新摘要与子任务，主请求单次最多30秒，并向模型提示交付/验证，不能自动证明工程正确。

Token已知时记录输入+输出，推理只作输出子集，缓存同理；未知用量保留输入UTF-8字节加输出预留，明确unknown，不能把失败请求写成0。上游可忽略生成参数或加入隐藏Token；实际超额照实计账并阻止后续准入，不宣称金额硬上限或能追回服务端已发生的消耗。每次传输使用任务剩余时间，压缩还取剩余5%配额与单次上限的最小值。

资源快照保留在既有Checkpoint内部runtime_state扩展及独立私有资源旁存；普通Runtime保留等待审批不计执行时间的现有语义，PLE显式启用不可延长的墙钟截止；已准入但未完成的请求在恢复时保守扣除预留时间和Token，不能崩溃后免费重试。恢复预留时间放在estimated_seconds，与已观测seconds分开；未知推理详情单独计数，不把观察到的0冒充完整0。子运行继承同一对象/截止时间，不能换新账本；不支持继承的自定义子Runtime拒绝启动。私有记忆I/O计入memory并合作响应取消/截止时间；自定义Provider或工具若忽略传输超时/取消，不能据此宣称可硬抢占任意Python代码。

## 五种生命周期

| 内容 | 所有者与保留方式 | 权威性 |
| --- | --- | --- |
| 原始历史 | 当前任务内容寻址档案与既有ObservationArchive，私有目录/哈希校验；按需检索 | 历史资料，不能替代当前外部版本 |
| 当前上下文 | 每轮有限投影，保留配对和必要Provider字段 | 摘要/部分视图有明确标记 |
| Notebook | 模型自主CRUD/固定；独立存储，不强迫使用 | 模型认知，非证据 |
| Task State | 独立版本化JSON，目标/约束/计划/自述工作/验证/未解项/位置，可恢复 | 模型字段与可信Checkpoint事实分开 |
| 工程交付物 | 外部执行环境的实际文件，受既有工具/完成策略与评测验证 | 状态中的路径或“完成”不能证明文件存在 |

[状态与原始历史](../../src/saiworks/runtime_knowledge.py)基于已确认的[工具契约](../reference/private-runtime-tools.md)，不改App/Cloud响应或PLE帧。原始历史不可变，检索有页/项/总容量上限；超过归档配额明确拒绝，不能静默删除材料。初始目标在首次模型更新前也持久化。私有状态不增加外部workspace_revision、不清无关缓存，不放宽外部readonly规则。POSIX目录隔离不抵御同UID任意Shell；PLE的Task/Harness容器隔离才提供执行边界。

## 有界监督与可观测性

[RuntimeSupervisor](../../src/saiworks/orchestration/supervision.py)消费可信工具/预算事件，观察指令重复读取、同请求/正文重复、连续工具错误、10轮无新外部观察、超时、资源接近上限及截止窗口。最多3次普通提示，另保留1次截止提示；不额外调用模型，不自动执行工程动作，不因参数重复就拒绝必要的新鲜读取。模型仍决定计划、重试策略、记忆和下一工具。重启保留干预计数；效果事件记录后续外部观察、交付/证据数量及模型自述done，明确因果关系未建立。

context.cache_*/fallback、budget.reserved/dispatch/charged/denied、runtime_state.*和supervisor.*为审计入口，部署仅投影安全数字/枚举。请求准入/派发/响应/失败/未知用量分别可观察；Monitor仍是只读观察者，不能通过解析终端文字控制Agent。不能将任意扩展绕过该入口自行发起的网络模型调用算作已受统一预算保护。

回归入口：[资源与恢复](../../tests/test_runtime_resources.py)、[工作集](../../tests/test_context_working_set.py)、[故障回退](../../tests/test_context_runtime_recovery.py)、[协议](../../tests/test_model_client_prompt_and_parser_protocol.py)、[Notebook](../../tests/test_notebook_runtime.py)。真实模型对照另需费用授权及Docker环境，不以Mock结果声称修复成功。

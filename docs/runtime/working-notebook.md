# 自主工作笔记

状态：POSIX上的当前Runtime机制，已有无模型费用回归，未宣称真实模型收益或完整跨平台/多租户安全。工具参数与返回口径见[工具参考](../reference/working-notebook.md)，剩余验收仅维护在[路线图](../roadmap.md)。

## 自主性与所有权

模型自主选择查看、检索、创建、完整替换、删除及固定笔记，也可全程不操作。没有每轮维护、最低数量或写入频率要求。正文支持简洁的自由文本、Markdown、公式、代码、表格和Mermaid，不执行正文，不从Reasoning Content自动生成笔记，不调用额外记忆模型。

Notebook是模型维护的任务数据，独立于历史摘要、原始Observation及可信执行账本。模型标签和正文不能改权限、预算、Task State或交付证据。Harness只管理存储、事务、配额、版本、投影与已知来源版本，不推断笔记科学含义。

## 基础Loop装配与任务绑定

[Runtime](../../src/saiworks/runtime.py)默认给实际ExecutionEngine及ToolRegistry安装私有Notebook服务，任务开始前注册四个常驻工具；既有App和手工Headless装配复用同一路径，不经warehouse激活。单独直接调用Engine而未使用Runtime不会自动安装。Python嵌入参数notebook_enabled=False可作消融控制，不是模型可更改的状态或新增App/Cloud字段。

[NotebookRuntime.bind](../../src/saiworks/notebook_runtime.py)用可信请求的会话身份和已选TaskCheckpoint任务身份绑定私有快照；没有会话时仍按任务隔离。模型参数没有Notebook作用域、owner或任意文件路径。显式同任务恢复可重新绑定同一快照，新任务/其他会话不会读取它。现有请求身份由调用方负责授权，不等于新增多租户身份系统。

存储根为logger.base_dir父目录下的notebooks专用私有目录，不在Task工程目录中。PLE中它位于Harness；源资料和交付仍通过既有远程执行边界。容器删除后持久性依赖受控卷或导出，目前不自动配置跨容器恢复。

当前快照由可信调用方保留/清理，不自动跨任务共享或晋升为长期记忆；尚无全局Notebook容量配额和自动TTL回收。每任务额度不能被当作整个部署的存储上限。

## 权限、缓存与可信状态

经确认，DefaultPolicy四种模式都允许Runtime授予的任务私有笔记操作，包括readonly中的私有持久修改；外部读写规则不变。自定义Policy仍可拒绝。工具在既有风险字段中为read，表示没有外部工作区写效果；私有修改权限由真实NotebookTool类型及Runtime绑定授予，不能由模型参数、同名MCP工具或metadata声明。

私有操作不用普通动作缓存去重，不增加workspace_revision、不清无关动作缓存、不产生artifact/workspace_change/test证据、不重置外部进展反馈。它们不计作real_tool_actions，但单独计量并消耗既有模型轮次/总时间预算。Notebook提交有自己的版本和幂等回执，不写外部副作用journal。改删同一ID多次仍合法。

注册表和ActionFlow清除外部工具伪造的_notebook_control标记。保留名字冲突时拒绝运行，不把外部工具覆盖成私有权限。来源观察为控制类，笔记中的“已完成”不能满足CompletionPolicy。可选笔记操作失败不会单独阻塞外部任务完成；持久化是否成功必须核对操作回执与当前快照，不能仅凭整个任务的completed状态判断。

## 存储、原子性与恢复

[NotebookStore/Notebook](../../src/saiworks/notebook.py)使用私有JSON快照、POSIX文件锁、预期版本比较、批量校验及原子替换。锁获取有截止时间并响应任务取消；替换后目录同步失败返回提交结果不确定，重开后可核对同一操作身份，不能反称未提交。正文、元数据、固定内容、批量与提交回执均有上限；损坏或软链接状态不静默重建为空。

独立create使用随机身份，Runtime按owner/task组合稳定派生作用域并核对快照身份；不扫描其他Notebook。回执保留到任务提交配额上限，达到后明确拒绝新提交，不通过遗忘旧操作继续无限写入。

Notebook不进入SessionStore、TaskCheckpoint或continuation的新增字段。等待续跑重新绑定独立存储；已有TaskStore及授权恢复流程不变。固定内容恢复不等于恢复任意执行栈、外部进程或未确定副作用。

## 每轮投影与旧内容治理

[ModelPromptBuilder](../../src/saiworks/model/prompt.py)每轮读取一个已提交快照，投影轻量目录、固定笔记及主动读取/检索内容，明确标为模型自有数据。固定内容按预算完整保留，不放system权限层、不交给历史摘要改写。修改后显示最新版本，删除后当前视图和检索不再返回旧正文。

主动请求的最近一页目录也从当前快照重新投影（序列化entries最多8000字符，可能少于limit，按next_offset续读），不依赖已移除的工具历史。失败回执保留有界错误说明供参数纠正。读取/检索工具返回短回执，正文由当前视图提供；长内容通过next_offset按需读取。纯Notebook调用/返回组从工作历史中整组退出，由有界操作回执替代，原始日志仍保留。观察归档与旧轨迹不自动回灌私有笔记参数；关闭Notebook的控制组也不经归档重新取得它的正文。

混合Notebook/外部工具的同组历史仍保持原子和必要Provider字段，可能保留旧笔记参数文字；不能声称删除后所有模型输入已抹除。当前视图明确是最新笔记，混合旧内容为历史。用户已发送的事实或模型主动写进自然语言回答的内容，也不因删除笔记被改写。

来源引用是模型数据。只有实际收到的完整、可信同请求观察版本变化，才机械标记source_changed；未观察到的变化不假装实时感知。observed_version只表示已知观察版本，不代表结论已验证或文件此刻仍新鲜，不每轮轮询全部源文件。

## 资源与可观测性

全部Schema、索引、固定项、读取、检索、回执及Provider字段使用统一上下文预算，不额外扩大窗口。固定配额包含序列化元数据；读取和检索片段限制JSON转义后的字符，避免控制字符膨胀。存储、操作次数和当前投影均有独立上限，没有最低使用量。

notebook.operation、notebook.result、notebook.projection提供操作、成败、版本、数量、字符和耗时核对入口；公开投影不应包含正文、来源敏感文本或认证信息。模型调用数包含笔记交互引起的回合，但不能把Mock usage或字符差值当实际费用。

## 验证与限制

实现依据：[服务与历史过滤](../../src/saiworks/notebook_runtime.py)、[常驻工具](../../src/saiworks/tools/notebook.py)、[观察注册](../../src/saiworks/tools/registry.py)、[权限](../../src/saiworks/safety/guardrails.py)、[动作处理](../../src/saiworks/orchestration/actions.py)。回归入口：[真实Loop与两种模型协议](../../tests/test_notebook_runtime.py)、[存储](../../tests/test_notebook_storage.py)、[投影](../../tests/test_notebook_projection.py)。链接不表示真实模型验收已完成。

当前只在POSIX存储路径启用，非POSIX及非标准嵌入注册表不自动安装。私有目录/API作用域隔离不抵御同UID full-access Shell直接访问文件；需要执行环境权限边界才能宣称强隔离。实际知识保留率、重读率、费用及工程得分尚需授权后的独立消融；Notebook不是空转、预算失衡或空交付的全部修复。

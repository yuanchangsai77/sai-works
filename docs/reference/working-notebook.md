# 自主笔记工具参考

范围：POSIX规范Runtime装配中的四个任务私有工具，外层ToolAction/ToolResult、App/Cloud任务字段及PLE协议不变。机制与权限边界见[自主工作笔记](../runtime/working-notebook.md)。模型不能选择owner、任务、Notebook作用域或文件路径。

## 参数与返回

| 工具 | 参数 | 结果 |
| --- | --- | --- |
| notebook_index | offset默认0且非负；limit默认16，范围1–32 | 当前revision、有界entries、total/next_offset、可信limits/usage；最近请求页进入当前投影；entries序列化最多8000字符，可能少于limit，不返回全部正文 |
| notebook_read | id必需；offset默认0且非负；max_chars默认8000，范围1–32000 | 短回执含id/note_revision/revision/offset/next_offset；正文进入下一请求的当前Notebook视图 |
| notebook_search | query必需且1–256字符；limit默认8，范围1–16 | 命中ID/版本及截断回执；片段进入当前Notebook视图 |
| notebook_apply | expected_revision非负整数、operation_id为1–160字符、operations为1–16项有序操作，三者必需 | 全部成功才一次提交；返回版本和批量回执；失败不产生部分新状态 |

所有Schema拒绝未声明字段。id仅允许1–64个ASCII字母、数字、下划线或连字符。创建/替换正文通过UTF-8字节配额再次核验，Schema字符上限不能替代字节限制。

operations中op取create、replace、delete、pin、unpin，id必需。create/replace必须提供body；可选title（最多160字符）、format（64字符）、labels（最多8项，每项64字符）、sources（最多8项，每项256字符）。replace完整替换正文，未提供的其他元数据保留。delete/pin/unpin只接受op和id。正文可为空，不受固定知识结构限制；sources和labels不是可信验证结果。

同operation_id重试只允许完全相同的expected_revision和操作，返回原回执；不同请求冲突。新操作必须使用当前版本。不要为已成功操作更换ID盲重放；结果不确定时沿用原ID和参数重试。

## 错误与权限

| error_code | 含义与处理 |
| --- | --- |
| notebook_conflict | 版本变化、已存在ID或提交身份冲突；查看当前索引再规划 |
| notebook_quota_exceeded | 存储、固定、批量、操作或输出配额不足；减少/调整操作，不自动增加预算 |
| notebook_commit_uncertain | 替换完成但同步未确认；核对状态或用相同身份及参数重试 |
| invalid_argument_value | 无效笔记、操作或内容；原模型Schema拒绝仍使用既有模型纠错路径 |
| tool_failed | 私有存储不可用或锁忙等运行问题；不代表外部动作发生 |

DefaultPolicy的readonly、confirm、auto、full-access都可修改自己的私有笔记，不逐次人工审批；外部write/execute等权限不变，自定义Policy仍可拒绝。只有Runtime发行的NotebookTool取得内部准入，同名工具或返回metadata不能自封。

## 默认资源上限与当前视图

| 项目 | 当前默认上限 |
| --- | --- |
| 活动笔记/单篇正文/活动正文总量 | 64篇 / 32KiB UTF-8 / 256KiB UTF-8 |
| 固定投影/普通目录 | 8000字符（含序列化元数据）/ 2000字符 |
| 批量请求/提交次数 | 16操作且64KiB序列化UTF-8 / 每任务256次提交，保留全部回执 |
| 快照/锁等待 | 4MiB / 5秒并检查取消 |
| 私有操作次数 | 每Run256，批量按操作项数累计；也受既有模型轮次与时间约束 |
| 等待投影的读取/检索 | 同轮最多两段读取、一个检索；每段读取最多8000个JSON编码后字符，检索片段每项最多240个编码后字符 |
| 最近操作回执/完整当前视图 | 最多16项且4000字符 / 50000字符 |

max_chars是读取上限，不保证一次返回全部字符；以实际next_offset为准。每轮重新读取最新快照，固定项保持原文；普通读取是有界临时视图，新读取可替代已投影的旧读取。完整视图仍纳入模型总预算，不能容纳时明确失败，不截断原任务或固定笔记。

原始私有操作日志留作审计，纯Notebook历史组由当前视图和回执替代；混合外部工具组可能仍有旧参数文字，不承诺彻底遗忘。source_status的observed_version/source_changed/unverified只描述已知来源观察，不授予权限或工程正确性。

实现依据：[工具Schema](../../src/saiworks/tools/notebook.py)、[服务与投影](../../src/saiworks/notebook_runtime.py)、[存储配额](../../src/saiworks/notebook.py)。回归入口：[两种动作协议与权限](../../tests/test_notebook_runtime.py)、[事务及资源](../../tests/test_notebook_storage.py)。实际模型效果未验收。

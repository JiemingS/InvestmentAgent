# Phase 8 — LangGraph Production Cutover

> Historical phase notes. For current configuration, see the [README](../../README.md).

## 执行器配置

LangGraph Multi-Agent 现在由标准依赖安装，Windows 启动脚本使用 `uv sync --locked`。本阶段没有增加或修改 SQLite 迁移。默认数据库位置和 API 保持兼容。

| `INVESTMENT_AGENT_EXECUTOR` | 执行方式 |
|---|---|
| 未设置或 `langgraph` | 默认使用 LangGraph。初始化失败或找不到支持的工作流时，可走有审计记录的 Legacy 兼容路径。 |
| `langgraph-strict` | 禁止自动回退。初始化失败会停止启动，未支持的请求返回 HTTP 422 或终止流的错误事件。 |
| `legacy` | 显式启用临时兼容路径。PowerShell 中设置 `$env:INVESTMENT_AGENT_EXECUTOR = 'legacy'` 后重启。清除变量并重启可恢复默认。 |

## 回退与诊断

Agent activity 显示实际执行器，自动回退在本地日志写入 `request_id`、`fallback_reason`、`failed_workflow_stage`、`original_execution_path`、`error_type` 与 `actual_executor`。启动级诊断发生在请求生成前，按请求回退时会补记请求 ID。Windows 启动脚本打印 `.data` 下对应的日志路径。日志字段使用稳定诊断值，不写入问题、账号数据或异常原文。

已开始的 LangGraph 工作流不会在运行时失败后交给 Legacy 重放。已保存的审批或检查点只能在 LangGraph 下继续。切到 Legacy 期间，已完成的聊天结果仍可读取。原有工具权限与出站验证依然生效，历史外部预测市场内容也不会被当成本地市场数据重新交给可使用工具的模型。

## 兼容性验收

| 检查 | 结果 |
|---|---|
| 锁文件与默认启动 | `uv lock --check` 通过。在干净的锁定环境中清除执行器变量后启动，API 报告 LangGraph。 |
| 真实 Ollama | 默认路径的混合聊天流约 3.26 秒，返回 7 条可核验来源。图表 API 返回 20 个估值点，均有数值。 |
| 旧数据兼容 | 同一隔离 SQLite 中，先在显式 Legacy 下写入合成账本与会话，再以默认模式启动。账本相同，旧消息重放与原结果一致。未写入实际用户数据库。 |
| 审批与断点恢复 | 停在待审批点时强制结束测试子进程，重启后用同一消息 ID 批准，约 3.29 秒恢复。已完成的经济研究分支未重跑，结果可原样重放。 |
| 后台同步 | Portfolio 完成。Economic 有两项正式读数刷新失败，状态为 `partial_refresh`，聊天仍返回已取得的经济日历证据。 |
| 自动化 | 锁定环境下后端 164 项通过，包括严格模式、回退诊断、审批和隐私保护。前端 Playwright 5 项通过，包括回退标识和来源引用。生产构建和 PowerShell 启动脚本语法检查通过。 |

实际启动及恢复测试可从 `backend` 运行 `uv run --locked python validation/phase8_smoke.py`。测试使用本机 Ollama 和隔离数据库，未重复长时间压测。

## 日常使用中继续观察

- Legacy 自由格式会话引用及复杂时间窗口。
- 新闻评估语料扩充、相关性标签的独立复核、RAG 排序及高级摘要质量。
- 多会话推理队列效率与长期资源稳定性。

本阶段保留 Legacy，并且没有开始 Phase 9。Legacy 可在日常使用验证后再进入退役与清理阶段。

# Personal Investment Intelligence Agent 项目总结

这是一个本地运行的美元投资研究应用。它把投资账本、组合估值、美国经济日历、预测市场和公开新闻连接到本地 Gemma 对话。用户可以在独立页面查看原始数据，也可以让 Agent 把多个来源组合成带引用的回答。确定性服务负责账本、价格和计算，本地模型负责理解意图、分配工作与解释证据。

## 1. 应用结构

| 层 | 实现 | 设计原因 |
| --- | --- | --- |
| 浏览器 | React、TypeScript、Vite。页面包括 Holdings、Economic Calendar、Local Agent 和 Settings。Local Agent 提供对话与 News Search，设置支持深海蓝和浅色主题并在浏览器保存偏好。 | 将可独立使用的数据页面和对话放在同一个界面。前端负责交互、格式化和绘图，统一消费后端计算结果。 |
| 本地 API | FastAPI、Pydantic 和 Uvicorn。Vite 将 `/api` 代理到本机后端。 | 统一验证输入，给前端、后台刷新和 Agent 提供可复用的数据服务。 |
| 数据层 | Python `Decimal` 和 SQLite。投资、研究、会话与工作流检查点分开存储。 | 保留精确金额，按用途管理缓存和会话，并允许流程中断后恢复。 |
| 推理与调度 | Ollama 默认运行 `gemma4:31b`。LangGraph 执行任务图，News 检索默认使用本地 `bge-m3`。 | 让模型解释自然语言，提交结构化计划。服务端负责校验、依赖、资源预算和外部调用。 |

入口见 [前端](../frontend/src/main.tsx)、[应用初始化](../backend/app/main.py) 和 [启动器](../Start-InvestmentAgent.cmd)。

## 2. 投资账本、行情和图表

- **交易与账户。** 支持新增、编辑、删除买卖交易，记录美元价格、分数股、买卖费用和可选账户。Holdings 可查看全部账户、指定账户或无账户记录。每次写入按交易日和同日记录 ID 重放账本，在同一个 SQLite 事务里拒绝任何导致历史超卖的更改。这样补录或编辑旧交易时，后续持仓仍能通过校验。
- **成本与盈亏。** 买入费用计入成本，卖出费用从收入扣除，卖出以加权平均成本分配成本基础。完全平仓时分配剩余成本。净投入、剩余成本、已实现和未实现盈亏分别计算。API 用十进制字符串传值，界面显示金额时才舍入。拆股先调整生效日前已有股份，并保留总成本，再处理生效日交易。
- **行情与缓存。** 共用的 `MarketDataService` 优先读取 SQLite，再从 Yahoo 获取缺失或过期的 USD 日线和公司行动。按纽约交易所日历处理休市、提前收盘和最终收盘状态。未完成日线和供应商失败后的自动重试分别使用 15 分钟窗口。刷新最新最终区段时重叠最多两个旧交易日，以吸收修订。支持强制刷新和陈旧报价提示。拆股调整过的 OHLC 转换为交易当日股份口径，估值采用 Close，Adj Close 留作参考。
- **组合与图表。** 当前估值可使用较旧或临时报价并显示时间和状态。缺少报价时，受影响的总估值及配置比例可能不可用。历史曲线按每日交易后的持仓乘以最终收盘价，缺完整报价的交易日留空。ECharts 绘制历史市值和配置比例，Lightweight Charts 绘制单标的日 K 线并叠加买卖点。Agent 比较价格时支持对齐已完成交易日，组合区间表现可结合区间买卖现金流解释市值变化。历史市值曲线本身受交易影响，应与投资收益分开解读。

实现见 [交易账本](../backend/app/transactions.py)、[组合服务](../backend/app/portfolio_service.py)、[行情](../backend/app/market.py)、[估值](../backend/app/valuation.py) 和 [Holdings 页面](design/HOLDINGS_PAGE.md)。

## 3. 经济日历和预测市场

- **官方事件。** Fed 接入 FOMC 会议及相关发布，BEA 接入 GDP 和含 PCE 的收入与支出发布，BLS 接入 CPI、PPI 和就业报告。日历支持历史与未来范围、机构和类型筛选，以及人工刷新。已知时间存为 UTC，界面按 America/Chicago 展示，只有日期的事件保留日期精度。定时和按需刷新均保留失败来源的旧数据及来源状态。BLS 自动访问受限时可导入官方 `.ics`。
- **日程与指标。** 日历回答何时公布，指标适配器提供支持范围内的实值。分别保留数据日期、来源和核验信息，方便区分发布安排、已公布结果与后来修订。
- **Polymarket。** 支持按公开主题查找合约，在可用时返回历史价格，也可先发现官方事件，再匹配对应合约。事件发现与概率匹配通过任务依赖衔接，保留未匹配提示，并区分经济事件日期与合约目标日期。市场价格作为隐含概率展示。

实现见 [研究 API](../backend/app/research/routes.py)、[官方日历](../backend/app/research/calendars.py)、[指标](../backend/app/research/economic_readings.py)、[Polymarket 适配器](../backend/app/research/polymarket.py) 和 [日历界面](design/ECONOMIC_CALENDAR_PAGE.md)。

## 4. 新闻、正文和本地研究库

- **独立新闻搜索。** News Search 将公开主题或证券代码与 7、30、90 天选项传给 Exa MCP 新闻检索，可从研究库查看近期结果、抓取正文摘录、生成文章摘要并收藏。搜索、发布时间和正文抓取分别记录时间。搜索缓存采用 30 分钟期限，正文摘录缓存采用一天期限。服务商暂时失败时可复用已有数据，并标注陈旧状态。
- **聊天中的 News。** 在候选新闻中结合公开检索、本地索引和语义排序查找相关片段。清洗后的片段、内容指纹和带模型标记的向量保存在研究库，切换嵌入模型时按需重建。宽基综述会筛选适合解释整体市场的报道。抽取式摘要保留原文引用，无法生成摘要时仍可附上有用摘录。
- **正文访问。** 对已发现的公开来源检查 HTTPS URL、跳转、公开 IP 与 robots 规则，按范围抓取摘录。站点拒绝或正文不可读时保留搜索证据和警告。这样用户可以从回答回到证据，并知道看到的是标题、搜索片段还是正文。

实现见 [研究服务](../backend/app/research/research_service.py)、[新闻索引](../backend/app/research/news_index.py)、[文章摘要](../backend/app/research/article_summary.py) 和 [News Search 页面](design/NEWS_SEARCH_PAGE.md)。

## 5. Agent 注册、委派和生成

### 注册表与分工

[Agent Registry](../backend/app/agent/registry.py) 集中定义名称、简介、能力、限制、工具、输入与输出 Schema，以及适用的执行系统提示词。简介供 Supervisor 选择任务，执行提示词供负责生成内容的模型调用。工作流阶段也有定义，便于核对它们的输入和输出。

| Agent | 职责 |
| --- | --- |
| General | 公开网页搜索和引文、当前日期与时间、稳定概念及问候。公开检索需要经校验的本轮主题。 |
| Portfolio | 只读查询账本、交易、估值、历史曲线、区间表现、指定证券行情和美国宽基指数。 |
| Economic | 官方日历、已支持指标和用于后续概率匹配的事件发现。 |
| News | 查找与主题或美国宽基市场相关的报道和正文证据。 |
| Polymarket | 检索市场和价格历史，将已发现事件与受支持的合约匹配。 |
| Synthesis | 独立评估证据是否充分，提交结构化缺口，并生成带引用的事实、推断、预测与条件建议。也可复核无工具的直接回答。 |
| Final Output | 校验数字、引用和分析中的事实归因，反馈问题供 Synthesis 修正，按原顺序呈现有效段落、引用、图表和缺失提示。 |

### 一轮请求如何执行

1. **Supervisor 规划。** 每次规划及修复计划时，从注册表动态提供当前能力、适用条件和限制。模型结合当前请求、近期对话与已验证的历史任务参数生成有向任务图。语义相关的任务可以同时选中，缺少关键输入时返回澄清。程序校验能力、参数、公开查询、依赖关系和预算。旧检查点可按原任务 ID 顺序恢复。
2. **LangGraph 执行。** 独立任务并行执行，有依赖的任务接收前置产物。默认并行度为 4，研究流程的默认时间预算为 150 秒，搜索预算为 12 个单位，补研最多两轮。任务超时、有限重试、人工审批和检查点均由工作流管理。比如“未来两周有哪些重要发布，对应赔率如何”会先发现官方事件，再查合约。
3. **证据与补研。** 后端为来源注册稳定证据 ID。Synthesis 用独立的模型调用判断充分性，记录缺失信息、重要性、待解决子问题和补研方向。Supervisor 根据缺口选择专门 Agent 或 General。即使首轮没有获准的公开搜索，General 仍可使用预先定义的公开范围补研。LangGraph 检查重复搜索和预算，将新证据合并后交回 Synthesis。
4. **交付。** Final Output 保留模型生成的自然语言顺序，关联图表和引用。达到预算或仍缺可靠证据时，界面显示有依据的部分结果及未解决的缺口；如果后轮只形成缺口说明，可保留上一轮带引用的分析。美股综述可并行查询指数、市场新闻和经济日历，显示同一交易期间的数据，并将新闻解释归因给来源。

实现见 [Supervisor](../backend/app/agent/planner.py)、[LangGraph](../backend/app/agent/workflow.py) 和 [研究执行](../backend/app/agent/research_agents.py)。

## 6. 对话、实时状态和后台工作

- **会话与快捷提示。** 对话支持创建、恢复、重命名和删除，保存原始消息、回答、证据、图表、失败尝试和工具活动。重复提交相同完成消息 ID 时返回已有结果。中断后可恢复原任务或继续审批。Quick Prompts 支持增删改和排序，按钮通过标准发送流程执行完整正文，并保留未提交的草稿。
- **实时状态。** 聊天按 NDJSON 流接收计划阶段、任务进度、最终结果或错误。右下角 Agent status 固定悬浮，向上展开，独立滚动。提交新请求时立即显示 Planning，随后用流事件显示本轮的排队、执行、重试和完成情况。未赶上流事件的轮询快照不会覆盖本轮进度。完成后显示最新一轮结果，未参与该轮的 Agent 不沿用更早的失败标签。
- **后台刷新。** Portfolio 预热行情、估值和标准历史曲线，Economic 更新日历、受支持指标和预测市场。启动无需等待外部服务，调度与用户请求共享服务和缓存。通过 `INVESTMENT_BACKGROUND_ENABLED=0` 可关闭后台刷新。新闻按需获取。状态面板单独展示后台任务、审批数、Ollama 连接和推理队列，便于区分聊天任务与后台刷新。
- **推理调度。** 本地推理默认逐个执行。队列优先处理前台请求，限制等候时间。这样后台工作在模型资源有限时仍能运行，用户请求也有明确的等待与失败状态。

实现见 [会话持久化](../backend/app/agent/conversations.py)、[聊天界面](../frontend/src/AgentPanel.tsx)、[状态面板](../frontend/src/AgentStatus.tsx)、[后台调度](../backend/app/background.py) 和 [推理队列](../backend/app/agent/inference_queue.py)。

## 7. 数据位置、接口和使用边界

| 默认文件 | 内容 |
| --- | --- |
| `.data/portfolio.sqlite3` | 交易、历史价格、公司行动和价格同步状态。 |
| `.data/research.sqlite3` | 官方经济事件、公开新闻与摘录、搜索缓存、收藏和新闻索引。 |
| `.data/agent.sqlite3` | 会话、消息快照、已验证的任务参数、审批状态和快捷提示词。 |
| `.data/workflow.sqlite3` | LangGraph 检查点，位于投资数据库同目录，用于恢复持久化任务。 |

应用启动时逐库迁移，通过 `PRAGMA user_version` 记录版本。组合、研究和会话路径可独立配置。需要备份可恢复流程时，先停止后端，再一起复制会话与工作流库。外部搜索限于当前问题获准的公开主题，账本数量、成本、账户、历史对话和凭据留在本地。行情刷新可传公开证券代码与日期范围。本机 API 没有登录层，账本与会话 API 应保持在回环地址。该版本的范围是 USD 证券、本地投资记录和研究。FRED 全量历史序列、券商接入、自动下单、股息现金和再投资仍在现有实现范围之外。

| 功能 | API 路径 |
| --- | --- |
| 交易、组合与行情 | `/api/transactions`、`/api/portfolio/*`、`/api/market/{symbol}/*` |
| 官方事件与概率 | `/api/events`、`/api/events/refresh`、`/api/events/bls/import`、`/api/events/prediction-markets` |
| 公开研究 | `/api/research/search`、`/api/research/recent`、`/api/research/saved`、`/api/research/articles/{article_id}/*` |
| 对话与状态 | `/api/agent/chat`、`/api/agent/status`、`/api/agent/conversations/*`、`/api/agent/quick-prompts` |

配置与恢复细节见 [数据存储说明](DATA_STORAGE.md) 和 [出站网关](technical-guide/LANGGRAPH_PHASE_4.md)。

## 8. 启动与验证

Windows 安装 Python 3.14、uv、Node.js 24 与 npm 后，运行 [Start-InvestmentAgent.cmd](../Start-InvestmentAgent.cmd)。开发界面默认在 `127.0.0.1:5173`，FastAPI 文档默认在 `127.0.0.1:8000/docs`，Ollama 默认在 `127.0.0.1:11434`。Ollama 缺失时，组合与数据页面仍可使用。依赖安装、端口覆盖和可选 Exa 凭据见 [README](../README.md)。

在仓库根目录运行以下检查。后端回归测试通过模拟模型和数据供应商验证策略与异常行为。前端浏览器测试使用已安装的 Chrome，覆盖快捷提示、流式状态和历史失败清除。真实模型与数据源的历史验证记录见 [Phase 9](technical-guide/LANGGRAPH_PHASE_9.md)。

```powershell
uv --directory backend run --locked pytest
npm.cmd --prefix frontend run build
npm.cmd --prefix frontend test
```

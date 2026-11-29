# Phase 7.2 — Migration Readiness & Final Reliability Validation

> Historical phase notes. For current configuration, see the [README](../../README.md).

测试日期为 2026-11-28（America/Chicago）。真实环境为 Windows、Python 3.14、Ollama、Gemma 4 31B 和 BGE-M3。使用隔离 SQLite 文件和合成账本。Phase 7.1 的冷启动与持续压力样本保留作基线。本轮只复测新增及受影响场景。

## 1. Supervisor 上下文与参数

Supervisor 优先运行既有确定性匹配，明确的时区、日窗口和命名行情请求可直接转成类型化任务。复杂问题使用无工具权限的本地 Gemma。解析只读取当前会话最近六条已完成消息的结构化任务，带参任务在执行前与请求 ID 一起保存。旧会话中可确定性重新识别的任务也能作为上下文。行情支持自然日及已完成交易日；比较会使用同一窗口。经济事件引用只能落在官方事件的现有分类。模型不能提供外部请求正文、URL 或任意供应商参数。提交前校验会话版本，避免等待模型期间引用已变更的状态。

首次真实复测发现命名行情错误地路由到全组合历史，比较漏掉 VOO，更新日期窗口时多带入 VOO，时钟被交给无工具直答。已增加类型校验、当前标的继承、比较完整性检查和确定性时钟入口。结构化请求若缺少必要参数，返回澄清问题。近期多个经济事件并列时需要明确选择。对于早期 Legacy 自由格式消息、未纳入结构化范围的公开主题、绝对日期或复合窗口，仍可能需要用户明确重述。

真实同会话覆盖 VOO 30 天、QQQM 继承 30 天、QQQM 改为 90 天、同窗比较、持仓影响和 CPI 的 Polymarket 追问，也验证了无工具概念回答及 IANA 时区。最终持仓影响复测在约 1.54 秒内结合实际持仓与两只 ETF 行情，返回带引用的综合发现。早期错误作为回归条件保留。

## 2. 新闻 RAG

保留 BGE-M3。使用预先阅读来源并标注的公开文档和查询评估，标签固定于 `backend/validation/phase72_news.py`。测试通过真实 Gateway 获取网页正文并使用 Ollama 嵌入，再用 NewsIndex 同一路由排序。未获取的标注正文仍进入召回分母。Precision@3 的分母固定为 3。MRR 使用首个相关排序的倒数。样本用于发现覆盖与排序缺口，尚不足以估计生产总体效果。相关性由本轮按来源逐项标注，尚未进行独立人工复核。

语料涵盖原生中英文、公司财报、宏观经济、AI 技术、政府政策、国际航天及一般公共卫生。出版方与时间过滤发生在排序前。规范化 URL 删除跟踪参数，重复链接按同一来源处理。相同模型下，文章发生局部变化时复用字面完全相同的块，只嵌入新块。更换模型仍保留向量隔离。

News Agent 保留抽取式证据。混合摘要第一版仅允许在完整原句前加入中性出处说明，保留原句的事实和限定词。任何重写、因果或确定性变化自动回退到原句。遇到无法取得足量证据的正文，显示检索片段和说明。更自由的生成式重述未进入默认路径；跨源解释由 Synthesis Agent 承担。

实际索引成功 8/9 个文档，7 篇产出可校验的原句摘要，国家统计局 CPI 保留了正文片段，ECB 获取失败。用原生标题评估 12 条查询的总体 Recall@3 为 **87.5%**，Precision@3 为 **30.6%**，MRR 为 **0.917**。中→中 2/2、英→中 2/2、英→英 4/4 的查询相关文档排在第一位。中→英 3 条的 Recall@3 为 66.7%。跨主题央行查询召回两篇标注文档中的一篇。ECB 未索引同时影响了两条查询，发起者无法用该结果区分 ECB 的候选召回和语义排序表现。NBS 的出版方过滤、日期过滤和带跟踪参数的重复 URL 在真实向量上检查通过。

主要来源如下。[国家统计局 CPI](https://www.stats.gov.cn/sj/zxfbhjd/202511/t20251109_1961826.html) · [新华网神舟二十一号](https://www.news.cn/20251030/91313dd37dce453da72c6f87413ad66f/c.html) · [Federal Reserve FOMC](https://www.federalreserve.gov/newsevents/pressreleases/monetary20250917a.htm) · [European Central Bank](https://www.ecb.europa.eu/press/pr/date/2025/html/ecb.mp250605~3b5f67d007.en.html) · [BIS 规则公告](https://media.bis.gov/press-release/department-commerce-announces-rescission-biden-era-artificial-intelligence-diffusion-rule-strengthens) · [WHO 疟疾报告](https://www.who.int/teams/global-Malaria-programme/reports/world-Malaria-report-2025) · [Apple 财报](https://www.apple.com/newsroom/2025/10/apple-reports-fourth-quarter-results/) · [NVIDIA 公告](https://nvidianews.nvidia.com/news/nvidia-debuts-nemotron-3-family-of-open-models/)。

## 3. 资源管理与定向真实测试

独立 I/O 继续由工作流并行调度。应用共用一个有界 Ollama 队列。默认单推理，用户请求优先于等待中的后台推理，同优先级 FIFO。正在进行的推理允许完成、被取消或超时。队列等待和推理运行分别计时；取消和错误释放容量。配置项是 `INVESTMENT_INFERENCE_CONCURRENCY`、`INVESTMENT_INFERENCE_QUEUE_TIMEOUT` 和 `INVESTMENT_OLLAMA_CONTEXT_SIZE`。后台同步仍按配置运行，News 没有默认后台调度。

| 场景 | 结果 |
|---|---|
| 两会话与四会话，各提交一个混合请求 | 6/6 成功。两会话 P50/P95/最大为 3.16/6.25/6.25 秒，四会话为 6.40/12.63/12.63 秒，使用 nearest-rank。最长队列等待约 9.25 秒，单次 Gemma 约 3.0–3.2 秒。 |
| News Embedding 与 Gemma 同时提交 | 两者共用单推理队列，均完成。Gemma 等待/执行 0/1,383 ms，BGE-M3 为 1,281/111 ms。 |
| 用户请求与后台同步 | HTTP 验证启动期间正常完成 Portfolio 和 Economic 刷新并返回各自状态。 |
| Ollama 暂时不可用 | 隔离测试应用临时指向关闭的 loopback 端口。混合请求保留七条来源并显示综合分析不可用。恢复真实端点后，下一请求正常综合。 |
| 用户取消 | 在真实综合分析开始时关闭流，保存状态为 interrupted。同消息恢复后只重跑综合分析。 |
| 强制终止应用 | 真实 Gemma 前的检查点与审批两条路径成功恢复，分别约 3.21 秒和 3.33 秒。复用已新启用的推理队列。 |
| 外部来源失败 | ECB 正文获取失败，评测保留缺失标签；其他来源继续索引。Gateway 超时、隐私和提供方错误的行为由回归测试补充。 |

Phase 7.1 的约两分钟并发压力段在此次工作中复用，未重跑。此次并发样本不适合长期 CPU、RAM、显存或锁竞争趋势估计。新代码针对队列容量、取消、用户优先以及外部失败做了局部验证。

## 4. Legacy Migration Coverage Matrix

通过 `INVESTMENT_AGENT_EXECUTOR=langgraph-strict` 关闭 Legacy 自动回退。未支持请求会返回明确的 HTTP 422，工作流初始化失败会中止启动。普通显式启用模式继续回退，默认仍为 Legacy。

| 请求类型 | Legacy 入口或职责 | LangGraph 路径 | 状态和测试 | 剩余依赖或限制 |
|---|---|---|---|---|
| 持仓、成本、交易、估值与历史 | LocalAgent 工具循环，Portfolio 系列 | Portfolio Agent，复用同一服务和参数模型 | 核心已迁移，自动化及真实混合请求 | 跨账户规则、完整投资历程叙事和高级归因尚未证明等价。 |
| 指定证券、交易日、自然日与比较 | get_market_history | Supervisor → HistoryArgs → Portfolio | 真实 VOO/QQQM 与多轮比较 | 任意日期对、复合多个窗口、自由格式旧历史的参数继承覆盖有限。 |
| 省略式追问、范围覆盖和持仓影响 | 历史上下文进入工具型模型 | 同会话结构化参考、类型化参数和综合 | 真实多轮、歧义回应、符号/窗口保护测试 | 跨旧会话语义引用、模糊多实体及全量历史尚未证明等价。 |
| 经济日历、官方读数、预测市场 | get_economic_events 及公开研究 | Economic 和 Polymarket，受约束事件分类 | 真实 CPI 事件和后续概率 | 原事件的跨日精确实例仍需要持久事件 ID，支持分类以现有官方类型为界。 |
| 当前日期、时间、时区 | get_local_datetime | 确定性 ClockArgs 用本机时钟 | 真实 IANA 时区通过 | 复杂时区自然语言目前依赖解析或澄清。 |
| 问候和概念解释 | 直答和合成 | 局部无工具直答 | 真实概念问题，严格模式路径 | 是生成式知识回答，广覆盖事实准确性仍需抽样。 |
| 一般公开搜索与正文引用 | web_search、web_fetch、语义扩展 | General，Supervisor 控制补研 | 既有安全回归和 Phase 7.1 真实样本 | 隐式公开主题再查询与宽泛历史指代缺少等价覆盖。 |
| 新闻查找与摘要 | 通用搜索/Fetch，独立新闻 API | News Agent、BGE-M3、证据抽取与中性表述 | 本轮多语言真实金样 | 排序、地域样本、发布源可用性、自由改写和大样本覆盖仍有限。 |
| 复杂多 Agent 研究输出 | Legacy 计划与工具调用、综合和段落输出 | Graph 并行 I/O，带预算补研与 Final Output | 真实混合请求与结构完整性回归 | 极端组合和旧推荐段落尚有行为差别。 |
| 无状态与有状态 HTTP | /chat、会话 /messages 及流式返回 | 同入口，稳定 ID 的有状态检查点 | 全部接口回归、真实取消和重启 | 无状态入口没有恢复键，已保存消息用原消息 ID 恢复。 |

## 5. 安全回归

局部结构化历史来自同一个会话和已完成轮次。解析模型只有本机推理权限；外部搜索以当前原始公开文本或固定公开事件类别为输入，不接收继承的私有持仓和账户值。新闻网页正文始终是低信任数据，不具备调度、出站或改变系统指令的权限。原有 Gateway、角色、一致性测试与历史隔离继续纳入全量回归。检查点含本机证据，和 Phase 7.1 一样在成功提交后清理，错误向用户使用固定消息。

## 6. Cutover Readiness Assessment

**继续 LangGraph 明确启用和严格测试，默认切换暂缓。** 对常见带参行情、澄清、并发与降级的覆盖已提高。任意旧会话引用、复杂意图变体和全部 Legacy 输出合同仍缺少通过严格模式的等价证据。Phase 8 建议先扩大严格模式兼容语料和新闻相关性样本，再用日常本地运行观察推理排队与长时间资源变化。达到门槛后单独确认切换和回退方案。本阶段没有启动 Phase 8。


后端 163 项和前端 4 项自动化测试通过。TypeScript 检查、生产构建和 `git diff --check` 均通过。后端和前端测试的运行命令分别为 `python -m pytest -q` 与 `npm test`。可在带工作流依赖的后端环境下运行 `python validation/phase72_news.py` 复现新闻评估。脚本仅写入隔离的临时 SQLite，拒取和正文变化可能改变真实指标。

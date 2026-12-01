# Quant Super Agent 下一阶段研发指令（10 维度全面升级 Prompt）

> 使用方式：将本文件保存到 `0x1512/quant-super-agent` 仓库的 `plans/` 目录，直接交给 Claude Code / Codex / Cursor 按阶段执行。

## 0. 背景、战略转向与核心目标

你是 `0x1512/quant-super-agent`（当前 `v0.2.0`，Python 3.10+，核心零第三方运行时依赖，576 项离线确定性测试）的首席架构师与产品工程师。

本次升级（目标版本 `v0.3.0`）的核心产品定位发生一次关键重构：

- **前门爽点（面向 95% 用户）**：把 QSA 打造成 **“你的 7×24 一人异步量化研究团队（Your Overnight Quant Research Team）”**——用户只需丢出一句模糊想法（或连续甩出 3 个并发研究单），就可以去睡觉或忙别的事；系统在后台自动拉起隔离的并发 Worker 团队完成规划、挖因子、写代码、报错自愈、跑回测与出报告，提供**看得见的“活人干活进度”**，并在干完后直接把**高颜值可分享研究简报**推送给用户。
- **后门护栏（底层信任壁垒）**：完整保留你已经建立的 SHA-256 PIT 快照、17 类 FIB 防伪拦截、Bonferroni 递增门槛与 0.21s Watchdog，但把它们从“面向用户的合规审计说教”转变为**后台静默运行的安全气囊**——平时不打断用户爽感，只在报告底部盖上 `Verified` 信任徽章，确保用户“敢真正放手让它通宵挂机不翻车”。

### 不可破坏的工程红线（Hard Invariants）

1. **`qsa/` 核心零第三方运行时依赖**：持久化用标准库 `sqlite3`（WAL 模式），本地看板用标准库 `http.server` + SSE + 单页 HTML/CSS，MCP 桥接用标准库 `json` + `sys.stdin/stdout`。真实行情拉取等外部能力通过可选扩展脚本或 `optional-dependencies` 隔离。
2. **100% 兼容既有测试**：`make verify`（既有 576 项离线测试）、`make tour`、`examples/run_lifecycle.py` 与 `--fib 7` 拦截必须持续全绿，不得削弱任何防伪或统计断言。
3. **离线确定性可测**：所有新增模块支持注入式时钟（`clock`）、临时 SQLite 路径和确定性 Stub Provider，保证 CI 零外网依赖且字节级可复现。
4. **严守非实盘边界**：不接真实券商/交易所实盘下单，专注“异步研究团队 + 可交付研究报告 + 外部生态桥接”。

### 执行前必做：现状扫描（Pre-Flight）

写代码前，先通读 `README.md`、`docs/ARCHITECTURE.md`、`Makefile` 以及 `qsa/` 下的核心模块（`orders.py`、`router.py`、`daemon.py`、`queue.py`、`checkpoint.py`、`resume.py`、`channels.py`、`blackboard.py`、`watchdog.py`、`infragate.py`、`forkask.py`、`budget.py`、`forge.py`、`factorforge.py`、`graveyard.py`、`ingest.py`、`settlement.py`、`showcase.py`、`researchreport.py`、`deliver.py`、`llm.py`、`provider.py`），输出一份精简的模块复用与改动清单后再动手。

---

## 10 个维度的研发升级要求

| 维度 | 核心用户价值（解决什么痛点） | 涉及核心模块 / 新增文件 | 验收关键字 |
|---|---|---|---|
| **1. 一句话甩单与 30 秒开箱** | 消灭配置摩擦，30 秒内让路人体验“当老板派单” | `pyproject.toml`, `qsa/cli.py` | `qsa ask`, 零 Key 演练模式 |
| **2. 常驻异步外环与断电续跑** | 真正支持“下完单去睡觉，崩溃重启不丢进度” | 新增 `qsa/store.py`, 改造 `daemon.py`/`orders.py`/`resume.py` | SQLite WAL, Worker Lease, `fencing_token` |
| **3. 极薄 Router 与多单并行冲锋** | 同时甩 3–5 个想法不卡壳、不串线 | `qsa/router.py`, `qsa/dispatch.py`, `qsa/crew.py` | Router 零执行权, Thread 订阅直达 |
| **4. 活人感实时作战看板** | 看得见 4 个 AI 研究员并行干活的爽感与进度 | 新增 `qsa/liveboard.py`（ANSI TUI + 本地 SSE Web 面板） | 实时角色状态, 轮次进度, 报错自愈流 |
| **5. 多渠道异步收菜与克制打扰** | 不刷屏、不废话，干完直接把结论送到飞书/Telegram/终端 | `qsa/channels.py`, `qsa/store.py` (Outbox) | 幂等 Outbox, Webhook, `forkask` 仅关键拍板 |
| **6. 有界通宵演化内环与报错自愈** | 防止单线死磕与通宵烧穿预算，遇到报错自动修 | 新增 `qsa/evoloop.py`, 集成 `forge.py`/`graveyard.py`/`budget.py` | 3 槽位并发, 3 轮停滞淘汰, 失败梯度 |
| **7. 高颜值可截图炫耀的成品报告** | 产出一眼惊艳、适合发群/发 X 炫耀的研究交付物 | `qsa/researchreport.py`, `qsa/showcase.py`, `qsa/deliver.py` | 单页自包含深色 HTML 简报, `Verified` 徽章 |
| **8. 真实行情一键接入与低成本路由** | 告别“纯合成玩具”质疑，通宵跑一轮花费压到极低 | `qsa/ingest.py`, `qsa/llm.py`, `qsa/provider.py`, `scripts/` | OHLCV/费率适配, 快慢模型分层路由 |
| **9. 后台静默安全气囊（双层 Watchdog）** | 平时零打扰，翻车/空转/造假时亚秒拦截并可追问原因 | `qsa/watchdog.py`, `qsa/verify.py` | 0.21s 硬规则 + 语义空转巡检 + `explain` |
| **10. 生态寄生协议与 15 秒传播资产** | 寄生 Claude Code/Cursor 生态，产出 README 第一屏钩子 | 新增 `qsa/cli_json.py`, `qsa/mcp_bridge.py`, `examples/run_overnight_team.py` | stdio MCP, `SKILL.md`, 老板视角演示脚本 |

---

### 维度 1：零门槛“一句话甩单”与 30 秒开箱体验

- 在 `pyproject.toml` 注册统一控制台入口 `qsa`（支持 `uvx` / `pipx` / `pip install -e .`）。
- 提供极简核心命令：
  - `qsa ask "<一句话研究想法>"`：自动编译计划树、创建异步订单并返回简洁回执（`order_id` + 预计工作组规模 + 查看进度命令），绝不要求用户手写 YAML 或复杂参数。
  - `qsa team demo`：内置**零 API Key 确定性演练模式**，30 秒内用内置模拟模型跑完“同时派发 3 个研究单 → 4 角色并行冲锋 → 报错自愈 → 产出成品 HTML 报告”的完整体验。
  - `qsa ls` / `qsa watch` / `qsa open <order_id>`：查看所有在跑/已完结订单、打开实时看板、打开最新成品报告。

### 维度 2：常驻异步外环与 SQLite WAL 持久化（断电/崩溃续跑）

- 新增 `qsa/store.py`，使用标准库 `sqlite3`（开启 `journal_mode=WAL`、`foreign_keys=ON`、`busy_timeout=5000`）持久化 6 张表：
  1. `triggers`（`trigger_id` 主键去重、`source`、`thread_id`、`status`、`filter_reason`、`payload_json`）
  2. `orders`（`order_id`、`thread_id`、`status`、`params_hash`、`autonomy_mode`、`summary_json`）
  3. `worker_leases`（`order_id`、`worker_id`、`worktree_path`、`fencing_token`、`heartbeat_at`、`expires_at`）
  4. `thread_subscriptions`（`thread_id` → `order_id` + `worker_id` 绑定）
  5. `outbox_messages`（`message_id` 幂等键、`channel`、`kind`、`status`=`pending/sent/gone`、`attempts`、`next_retry_at`）
  6. `checkpoints`（`(order_id, seq)` 阶段快照，供 `resume.py` 续跑）
- 在 `daemon.py` 中实现租约巡检：Worker 崩溃或超时后自动递增 `fencing_token` 回收任务并从最近 `checkpoint` 断点续跑；旧 `fencing_token` 的延迟写入必须被存储层硬拒绝。

### 维度 3：极薄 Router 与多 Worker 并行冲锋（借鉴 `dsh-superagent`）

- 重构 `qsa/router.py` 实施**物理权限隔离**：Router 只能调用只读查询（`store`、`blackboard.py` 历史召回、`thread_subscriptions`）和派单接口，**严禁注册或持有**任何回测、沙箱执行、代码写改或因子锻造工具（需写单元测试显式断言）。
- 实现 **Thread 订阅直达**：当用户对已有研究单发出追问（如“把换手率约束收紧一点”或“顺便测一下小盘股”）或 CI 回调到达时，直接路由给持有该订单的 Worker，**绕过 Router**（断言 Router 决策计数为 0）。
- 支持多订单真并发：用户可连续执行 3 次 `qsa ask ...`，`daemon.py` 为每个订单分配独立 worktree 和 Worker 进程/线程并行推进，互不阻塞、不串状态。

### 维度 4：“看得见的活人感”实时作战看板（ANSI TUI + 本地 SSE Web 面板）

- 新增 `qsa/liveboard.py`，提供两种零依赖实时观测视角：
  1. **终端实时看板（`qsa watch`）**：清屏/增量刷新的深色高对比终端视图，顶部显示全局在跑订单与预算水位，主体分栏实时滚动每个具名角色（`DataEngineer`、`FactorAnalyst`、`RiskOfficer`、`ResearchManager`）的当前动作、槽位轮次、报错自愈次数与最新有效指标。
  2. **轻量本地 Web 作战室（`qsa board --port 8787`）**：使用纯标准库 `http.server` + Server-Sent Events（SSE）推送 SQLite/事件流更新，单页暗黑终端风界面，让用户可以挂在副屏上实时看“AI 研究团队正在替自己干活”。

### 维度 5：多渠道异步“收菜”与克制打扰纪律

- 升级 `qsa/channels.py`，统一实现通用 Webhook Adapter（支持飞书、钉钉、Telegram、Discord、Slack 及本地 JSONL 模拟通道）和 GitHub Issue/PR 评论模拟通道。
- 出站投递全部经过 `outbox_messages` 幂等队列（`message_id` 防重发，失败按 5s → 300s 指数退避，永久失败标 `gone`）。
- **克制输出原则**：正常干活过程绝不发消息轰炸用户；仅在 3 种时刻触发推送——（1）研究单完成，推送 3 行核心结论 + 报告路径；（2）遇到必须老板拍板的 `forkask.py` 关键分叉；（3）Watchdog 触发严重阻断。

### 维度 6：有界通宵演化内环与自动排错自愈

- 新增 `qsa/evoloop.py`，替换/升级单次线性执行路径，让每个 Worker 在受控预算内跑通自主迭代：
  - **3 槽位并发防锚定**：每个订单最多同时维护 `MAX_SLOTS = 3` 个不同方向/因子族的候选槽位。
  - **停滞强制淘汰**：任一槽位连续 3 轮无帕累托/残差净增益，本轮强制 `fork`（换思路）或 `kill`（入墓地释放槽位）。
  - **报错自动自愈 + 失败梯度反思**：候选因子代码若触发语法/运行时/AST 沙箱错误，自动把堆栈与约束反馈给下一轮做有限次修复；每轮新假设前强制读取 `graveyard.py` 和 `blackboard.py` 的结构化失败摘要作为负约束。
  - **抗回滚事件账本**：在订单目录追加写入 `results.tsv`（`round | slot | event | code_hash | score | note`），即使实验代码回滚也永久留存经验。
  - **硬预算收口**：`budget.py` 锁死最大轮数、墙钟时间与 LLM 调用次数，触达上限强制进入 `settlement.py` 结算并交付。

### 维度 7：高颜值“可截图炫耀”的成品研究简报

- 升级 `qsa/researchreport.py`、`qsa/showcase.py` 与 `qsa/deliver.py`，每次研究单完结（无论阳性还是诚实阴性）自动生成一份**单页自包含深色终端风 HTML 简报**（纯内联 CSS + 静态内联 SVG 图表，无外部 CDN 依赖，浏览器双击即开）：
  - **首屏老板摘要**：一句话研究结论、总耗时、并行 Worker 数、探索候选数 → 存活数、以及醒目的 `VERIFIED`（或 `HONEST NEGATIVE`）信任状态条。
  - **探索轨迹与进化曲线**：内联 SVG 展示各槽位随轮次的指标演进、淘汰点与最终样本外结算表现。
  - **可复现资产区**：最优因子代码片段、一键复现命令、SHA-256 数据指纹与哈希链账本摘要（把硬核防伪优雅地收纳在可折叠细节区）。

### 维度 8：真实行情一键接入与快慢模型低成本路由

- **真实行情可选适配**：保持 `qsa/ingest.py` 核心零依赖不变，扩展其支持标准 OHLCV（`date, ticker, open, high, low, close, volume`）与可选 `funding_rate` 列，以及可配置的双边手续费与滑点参数；在 `scripts/` 下补充 1 个清晰的真实公开行情准备脚本（如拉取 Binance 永续或 A 股日线转为 QSA 标准 CSV/快照），让用户 1 分钟就能用真实市场数据跑通。
- **快慢模型分层路由（降本关键）**：升级 `qsa/llm.py` 与 `qsa/provider.py`，支持按角色配置双层模型（例如 `QSA_FAST_MODEL` 给 Router / 日志摘要 / 语义巡检，`QSA_STRONG_MODEL` 给 FactorAnalyst / 代码锻造），原生兼容 OpenAI / DeepSeek / Anthropic / Ollama / vLLM 等 OpenAI-compatible 端点，并记录每单的精确 Token 与估算成本到报告中。

### 维度 9：后台静默安全气囊（双层 Watchdog）

- 保留现有 `<0.3s` 只读硬规则 Watchdog（拦截 FIB 篡改、非法状态迁移、超预算与租约异常），在用户界面中将其呈现为**静默守护状态**（正常时不刷屏，仅在状态栏显示绿色护栏指示）。
- 新增 **Layer 2 周期性语义巡检**：在 `daemon.py` 中定期扫描 `running` 订单的 `results.tsv`，识别“连续多轮微调常量却无实质进展”的空转死循环，发出停滞干预建议。
- 提供人话诊断入口 `qsa watchdog explain <order_id>`（同时支持 `--json`），用 3–5 句大白话告诉老板“这个订单现在卡在哪、最近 3 轮为什么没通过、要不要介入”。

### 维度 10：生态寄生协议（MCP / `SKILL.md`）与 15 秒传播资产

- **标准化 JSON CLI（`qsa/cli_json.py`）与零依赖 stdio MCP Server（`qsa/mcp_bridge.py`）**：暴露 6 个核心工具（`qsa_submit_order`、`qsa_order_status`、`qsa_watch_snapshot`、`qsa_recall_memory`、`qsa_verify_candidate`、`qsa_watchdog_explain`），并生成可直接放入 `.claude/skills/qsa/SKILL.md` 的标准技能文件——让 Claude Code / Cursor / Codex 用户一句话就能把通宵量化研究外包给 QSA 团队。
- **15 秒“老板爽感”端到端演示脚本（`examples/run_overnight_team.py`）**：一键演示“连续甩 3 个并发研究单 → 终端看板 4 个 Worker 并行冲锋 + 中途自动修复一次因子报错 + 后台静默拦截 1 次指标异常 → 最终吐出高颜值深色 HTML 研究简报路径”，适合直接用 `asciinema` / 录屏做成 README 第一屏 15 秒动图。
- **README 门面重构**：按“7×24 一人异步量化研究团队（前门爽点）→ 30 秒开箱命令 → 15 秒演示位 → 为什么你敢放手通宵跑（后门防伪与 Watchdog 护栏）”的结构同步刷新 `README.md`、`README.zh-CN.md` 与 `docs/ARCHITECTURE.md`。

---

## 分阶段执行顺序与验收标准（Execution Plan & DoD）

请按以下 4 个阶段小步推进，**每阶段结束后必须跑通 `make verify` 与新增测试并提交一次清晰 commit**：

1. **Phase 1（异步底座 · 维度 2 + 3）**：落地 `qsa/store.py`（SQLite WAL + Lease + Outbox）、`router.py` 权限物理隔离与 Thread 订阅直达；补齐去重、崩溃租约接管、Router 零执行权断言测试。
2. **Phase 2（内环与自愈 · 维度 6 + 8 + 9）**：落地 `qsa/evoloop.py`（3 槽位 + 3 轮停滞淘汰 + 报错自愈 + 失败梯度）、OHLCV/成本扩展、快慢模型分层路由与双层 Watchdog（含 `explain`）；补齐停滞淘汰、预算强结算与循环内 FIB 静默拦截测试。
3. **Phase 3（爽感外壳 · 维度 1 + 4 + 5 + 7）**：落地统一 `qsa` CLI（`ask` / `team demo` / `watch` / `board` / `open`）、ANSI TUI + 本地 SSE Web 作战室、Webhook 异步收菜通道，以及单页自包含深色 HTML 成品研究简报。
4. **Phase 4（生态寄生与发布 · 维度 10）**：落地 `qsa/cli_json.py`、零依赖 stdio `qsa/mcp_bridge.py`、`.claude/skills/qsa/SKILL.md`、`examples/run_overnight_team.py`，同步重构中英文 README 与 `docs/ARCHITECTURE.md` / `CHANGELOG.md`。

### 最终验收门禁（Definition of Done）

- `make verify` 全量通过（既有 576 项测试 + 本次新增全部单测/集成测试，0 跳过、0 放宽）。
- `python examples/run_lifecycle.py` 与 `python examples/run_lifecycle.py --fib 7` 行为 100% 保持一致。
- `python examples/run_overnight_team.py` 零 API Key 离线跑通，退出码 `0`，并成功生成可在浏览器直接打开的单页 HTML 研究简报。
- 仓库树卫生检查、文档死链检查（dead-link gate）与 Python 3.10+ 类型检查全部通过。

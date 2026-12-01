# Quant Super Agent — 可信量化研究工厂

**[English](README.md) · [简体中文](README.zh-CN.md)**

**DeepSeek Super Agent（dsh-superagent）的 quant 版**——一支 7×24 量化研究团队，你给它一句话。它拆解意图、派并行编制进攻、通宵自愈报错、交付带证据的研报，分钟级产能。每个数字都由机器结算、门禁复算。

**克隆后 30 秒就能看到护栏拦下一次伪造 →** [直达演示](#30-秒看它守住底线)

![tests](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/0x1512/quant-super-agent/main/docs/badge/tests.json) ![license](https://img.shields.io/badge/license-MIT-blue) ![PRs](https://img.shields.io/badge/PRs-welcome-brightgreen)

![hero — 研究订单进，验证过的研报出](docs/assets/hero.png)

<!-- BEGIN STATUS CARD — 由 docs/STATUS.json 经 `make readme-render` 渲染；手改会在发版时被覆盖 -->
**发版口径卡 — v0.3.0（2026-12-01）** · 机器生成，冻结至下一次发版。

| 截至 v0.3.0 | |
|---|---|
| 测试套件 | 862 项测试，离线确定性 —— `make verify`（实时数量见上方徽章） |
| 参考全量跑 | 78 个候选 → 14 张 settle 订单，minute-level, auto-sized worker crew，300-ticker × 1210-day 钉死面板 |
| 并行性 | 4.0x parallel vs sequential, byte-identical for any N |
| 对话增量 | bar-only follow-ups rescore zero rows; universe recomputes finish in tens of seconds |

数字住 [EVIDENCE](docs/EVIDENCE.md) · [NEWS](docs/NEWS.md) · [CASES](docs/CASES.md) · [TOUR_NUMBERS.json](docs/TOUR_NUMBERS.json)（再生与漂移检查：`make tour`）。本卡是本 README 唯一的数字内容，只经 `make release-readme` 变更。
<!-- END STATUS CARD -->

## 甩一句话，去睡觉

装一次（`pip install -e .`——运行期零第三方依赖、零 API Key），四条命令跑通整个闭环：

```bash
qsa ask "小盘股隔夜反转，沙盒生成补缺口因子"   # 甩出一张研究单
qsa watch                 # 实时看板：具名角色逐轮干活
qsa board --port 8787     # 或 SSE 网页看板，挂副屏
qsa open <order_id>       # 打开出厂的 HTML 简报
```

一句话编译成带指纹的计划树；具名编制在隔离 worktree 里并行进攻；看门狗全程兜底——停滞的 fork 或淘汰、报错的有界自愈、预算是硬墙。结果落成一份自包含 HTML 简报：验证过的数字，或一个诚实的负结果，绝不是伪造的卡。干完活（或遇到需要你拍板的分叉），webhook 会来找你——飞书 / 钉钉 / Telegram / Discord / Slack，只在三种时刻响，从不刷屏。

**15 秒老板视角演示**（零 Key、完全离线——适合 asciinema / 录屏）：

```bash
python examples/run_overnight_team.py
# 3 张并发研究单 → 并行编制 → 中途自愈一次报错 → 诚实判决 → 简报落盘
```

## v0.3.0 新增——通宵编制

| 平面 | 含义 | 验证 |
|---|---|---|
| **断电安全的订单簿** | SQLite（WAL）持久化 + worker 租约 + fencing token；崩溃 worker 的订单被接管并从 checkpoint 续跑——旧 token 的迟到写入被硬拒 | `python -m unittest tests.test_fencing_toctou -v` |
| **有界通宵演化** | 每张订单在 3 槽位闭环里迭代：停滞 fork/淘汰、每族修复有界、预算墙强制结算——没有任何东西无界运行 | `python examples/run_overnight_team.py` |
| **实时作战看板** | ANSI 终端看板 + 本地 SSE 网页看板，零 JS、零外链 | `qsa watch` · `qsa board --port 8787` |
| **克制渠道投递** | 出站 webhook 走幂等 outbox（退避、毒丸标记），只在需要人的三种时刻触发 | `python -m unittest tests.test_channels_outbound -v` |
| **真实行情一键接入** | stdlib Binance 永续拉取器（K 线 + 资金费率）+ 成本模型（手续费 + 滑点），叠加在你自己的 CSV 之上 | `python scripts/fetch_binance_perp.py --symbol BTCUSDT --start YYYYMMDD --end YYYYMMDD --snapshot-dir mydata/` |
| **生态寄生面** | 六个 research-only 工具走 stdio MCP（纯 stdlib JSON-RPC）+ 生成的 SKILL.md——Claude Code / Cursor 一行接入，把通宵研究外包出去 | `python -m qsa.mcp_bridge`（然后发 `tools/list`） |

## 一张研究订单如何变成一份研报

三步发生，顺序固定：

1. **研究订单被拆解。** 一句话意图编译成带指纹的计划树 + 具名编制（GateKeeper / RepoSmith / FlowMapper / SmokeRunner）。计划树是唯一真源，每个分身的产出都哈希链回它。
2. **一队并行分身进攻前沿。** 编制自动伸缩（4.0× 并行、任意 N 逐字节一致），对 30 因子引用库 + 成对交互 + 变异搜索打分，目标是残差目标函数——已有 alpha 的克隆得零分。实测缺口由沙盒 forge 循环补齐，每行带代码哈希。
3. **研报自带证据出厂。** 获准入场的因子在 admission 从未碰过的 horizon 上结算——哈希链账本、校准曲线、只紧不松的复盘。最终研报自带复现命令与指纹，任何第三方都可复算。

**一条命令跑通：**

```bash
make offense-full   # 计划树 → 具名编制 → 因子打分 → 结算订单 → 研报
```

## 30 秒看它守住底线

![诚实跑合并 vs FIB 7 伪造跑被拦](docs/assets/gate_split.png)

克隆后把同一个演示跑两遍——一遍诚实，一遍往结果卡里悄悄注入伪造：

```bash
python examples/run_lifecycle.py            # 诚实：verdict=fail，合并 MERGED
python examples/run_lifecycle.py --fib 7    # 伪造：CI failure，合并 BLOCKED
```

诚实跑**合并了一个失败**——诚实的负结果也是结果。伪造跑声称测出来的数字比实际好；门禁在沙盒里重放因子代码，发现卡与代码对不上，拦下合并。同样的数据、同样的数字——只差一张卡。**这道护栏就是产品本身**，下面的一切都是把这套机制放大成一座研究工厂。

## Super agent 能力

一个 super agent 应该做到的事，以及本仓对每一项的交付：

| 能力 | 含义 | 状态 | 验证 |
|---|---|---|---|
| **自主规划** | 一句话意图编译成带指纹的计划树 + 具名编制 | 已交付 | `python -m qsa.planner "小盘股隔夜反转，沙盒生成补缺口因子"` |
| **动态扩编** | 分身编制随工作量自动伸缩；4.0× 并行、任意 N 逐字节一致 | 已交付 | `make offense-full` —— 看输出里的编制规模 |
| **委派与工作区隔离** | 每个分身有自己的 worktree；产出哈希链回计划树 | 已交付 | `python examples/run_orders.py` —— 订单簿展示每分身工作区 |
| **跨会话记忆** | 重跑召回已结算工作而非重算；「门槛提高」零行重算直接改判 | 已交付 | `python examples/run_orders.py` 跑两遍 —— 第二遍是召回 |
| **自主纠错** | 沙盒 forge 循环为实测缺口生成 AST 白名单候选，同一把残差标尺 | 已交付 | `python examples/run_offense.py` —— forge 步骤补缺口 |
| **有原则拒绝** | 听不懂的请求被拒绝而不是瞎猜；伪造的卡被门禁拦下而非合并 | 已交付 | `python examples/run_lifecycle.py --fib 7` —— 门禁拦截伪造 |
| **自证交付** | 每条主张带数据指纹、引擎钉版、复现命令；哈希链账本结算声称 vs 兑现 | 已交付 | `make tour` —— 从工件再生所有演示数字 |

## 量化工作全流程

五个阶段，每阶段给具体的输入 → 产物：

| 阶段 | 输入 | 产物 | 命令 |
|---|---|---|---|
| **1. 数据接入** | 你的 CSV（date, ticker, close）——或 Binance 永续 K 线 + 资金费率 | 带指纹的合法快照 | `python -m qsa.ingest myprices.csv mydata/` |
| **2. 假设生产** | 30 因子引用库 + 成对交互 + 变异搜索 | 对残差目标打分的候选池 | `make offense-full` |
| **3. 验证** | 每个候选的因子代码 | 沙盒重放且指标必须对上；已有 alpha 的克隆得零分 | `make offense-full`（验证门禁内联运行） |
| **4. 组合级评估** | 获准入场的因子 | PnL 卡：年化收益、最大回撤、换手、容量 | `make offense-full`（最后的 report.md） |
| **5. 交付** | 结算订单 | 证据包：复现命令、指纹、哈希链账本、校准曲线——外加自包含 HTML 简报 | `make tour` + `qsa open <order_id>` |

钉死的 300-ticker × 1210-day 面板是你自己数据的替身。用 `python -m qsa.ingest` 换上你的 CSV（或用 `scripts/fetch_binance_perp.py` 拉真实永续数据），同一条流水线照跑。

## 它能为你做什么

| | |
|---|---|
| **规划研究** | 一句话意图编译成带指纹的计划树 + 具名编制（GateKeeper / RepoSmith / FlowMapper / SmokeRunner）；重跑召回已结算的工作，不重算 |
| **进攻因子前沿** | 30 因子引用库 + 两两交互 + 变异搜索，全部对齐残差目标：与库里已有 alpha 重复的克隆得零分 |
| **记住对话** | 「门槛提到 0.05」零行重算直接改判缓存榜单；「剔除小盘」只重算被移动的行；听不懂的请求会被拒绝，而不是瞎猜 |
| **补自己的缺口** | 沙盒 forge 循环用 AST 白名单为实测缺口生成候选，同一把残差标尺，每行带代码哈希 |
| **结算主张** | 过门因子在准入从未触及的视界上结算——哈希链账本、校准曲线、结算不达标族门槛只紧不松 |

![因子库家族与残差打分](docs/assets/factors.png)

## 凭什么信

| | |
|---|---|
| **每条主张机器可查** | 数据指纹、无前瞻窗口、引擎钉版、因子代码沙盒重放且指标必须对得上——不能被机器验证的主张等于不存在 |
| **诚实零是一等公民** | 上面演示*合并了一个失败*；伪造的卡被分支保护拦下，诚实的负结果不会被拦 |
| **闭环无法给自己 p-hack** | 预注册顺序、随结算次数上升的 Bonferroni 下限、一次性样本外窗口——第 10 个「新想法」面对第 1 个没有过的门槛 |
| **失效模式是测出来的** | 注入基准把 17 类伪造场景机制化成确定性假 PR，分别过无门禁 / 仅 schema / 全门禁三方，rubric 与原始日志公开 |

![声称 vs 兑现的结算校准，只紧不松](docs/assets/settle.png)

自主性是带围栏的旋钮（观察 → 建议 → 过门放行 → 自主），由试点验证的亚秒级看门狗兜底。底层论题——*产能便宜，验证才是约束*——在 [THESIS.md](docs/THESIS.md) 里逐项给出估计器。仅研究用途，非投资建议。

## 它不是什么

- **不是交易系统。** 没有订单执行、没有券商接口、不碰真实资金。产出是带证据的研究报告，不是交易信号。
- **不是回测引擎的替代品。** 它使用钉死的确定性面板以保证可复现性；不是通用回测框架，不建模滑点、市场冲击或微观结构。
- **不替代你的判断。** 护栏拦截伪造、执行统计纪律，但不取代你的领域专长。「过线」的结果是一个可复现的发现，不是未来业绩的保证。
- **与 DeepSeek 无隶属关系。** 订单生命周期 harness 模式改编自 dsh-superagent（MIT）；这是独立项目。

## 为什么不用 200 行脚本自己搭？

机制对照（非跑分）：

| 关注点 | 200 行脚本 | 本仓 |
|---|---|---|
| 输入对齐 | 自己钉数据，没有指纹 | 每条主张带数据指纹 + 引擎钉版；重放必须对上 |
| 独立复算 | 只能信自己的代码 | 门禁在沙盒重放因子代码；第三方引擎（backtrader）复核偏差在 0.3 个百分点内 |
| 抗伪造 | 笔误和幸运种子看起来和真发现一样 | 伪造的卡被验证门禁拦截；诚实的负结果正常合并 |
| 跨会话记忆 | 每次从零重跑 | 重跑召回已结算工作；「门槛提高」零行重算 |

backtrader 复算细节在 [EVIDENCE.md](docs/EVIDENCE.md) §v1.7（精确数字住在那里；门面只引量级）。

## 案例

| # | 案例 | 一句话 |
|---|---|---|
| 1 | Top-300 基线 | 状态卡背后那场参考全量跑 |
| 2 | 小盘残差进攻 | 一条命令、全量面板、一个 forge 因子过线 |
| 3 | Forge 逆转 | 测出的缺口被沙盒生成的候选补上 |

带日期、指纹与复现命令的档案：[CASES.md](docs/CASES.md)。

## 上手

Python ≥ 3.10，运行期零第三方依赖、零密钥、零联网。四步走，每步给出预期输出：

**第 1 步——认识团队**（30 秒，零 Key）：

```bash
pip install -e .            # 不装也行：直接用 python -m qsa.cli
qsa team demo               # 3 张并发研究单 → 并行编制 → 自愈 → HTML 简报
```

你会看到老板视角解说，以 `DoD: OK` 收尾并给出三条简报路径——用 `qsa open <order_id>` 打开任意一份。

**第 2 步——看护栏**（秒级）：

```bash
python examples/run_lifecycle.py            # 诚实：verdict=fail，合并 MERGED
python examples/run_lifecycle.py --fib 7    # 伪造：CI failure，合并 BLOCKED
```

你会看到：

```
[honest] verdict=fail  merge=MERGED      ← 诚实的负结果也是结果
[fib 7]  verdict=fail  merge=BLOCKED     ← 门禁拦下了伪造
```

**第 3 步——跑一场真实进攻**（分钟级，一条命令）：

```bash
make offense-full             # 计划树 → 编制 → 因子打分 → 结算订单 → 研报
make tour                     # 从工件再生所有演示数字；漂移即报警
```

**第 4 步——换你自己的数据**（CSV 或真实永续）：

```bash
python -m qsa.ingest myprices.csv mydata/                      # 你的 OHLCV CSV → 带指纹快照
python scripts/fetch_binance_perp.py --symbol BTCUSDT --start YYYYMMDD --end YYYYMMDD --snapshot-dir mydata/   # 真实 K 线 + 资金费率
```

<details>
<summary><b>更多演示</b> —— 每个脚本都是确定性回归契约，CI 矩阵 3.10–3.13 全跑</summary>

```bash
python examples/run_mining.py        # deflation 下限机械拒绝「换个说法重测」
python examples/run_ablation.py      # 角色 × 辩论轮数消融：植入信号世界 vs 噪声世界
python examples/run_calibration.py   # 结算账本 + 校准曲线
python examples/run_fib.py           # 完整注入基准
python examples/run_discovery.py     # 发现率@B：试验累积下广度收缩
python examples/run_frontier.py      # α-前沿：功效 vs 假阳率
python examples/run_orders.py        # zoo 即订单簿；第二遍 = 召回而非重算
python -m qsa.planner "小盘股隔夜反转，沙盒生成补缺口因子"   # 意图 → 计划树
make followup                        # 「门槛提高」：行全复用、零行重算
python -m unittest discover -s tests -v                        # 整套机器契约
```
</details>

<details>
<summary><b>接入 Claude Code / Cursor</b> —— 机器面（stdio MCP，六个 research-only 工具）</summary>

```bash
python -m qsa.mcp_bridge          # stdio JSON-RPC 2.0：initialize / tools/list / tools/call
```

六个工具：`qsa_submit_order`、`qsa_order_status`、`qsa_watch_snapshot`、`qsa_recall_memory`、`qsa_verify_candidate`、`qsa_watchdog_explain`——构造上全部 research-only（工具描述带 research-only 前缀，有测试断言）。生成的技能文件在 [.claude/skills/qsa/SKILL.md](.claude/skills/qsa/SKILL.md)；用 `python tools/make_skill_md.py` 再生（手改会被覆盖，`--check` 检测漂移）。

</details>

## 工作原理

![研究闭环：预注册门槛、沙盒代码、机械判决、门禁合并](docs/assets/loop.png)

三个平面承载闭环：**证据平面**（H/E 卡 + 验证门禁——[ARCHITECTURE.md](docs/ARCHITECTURE.md)）、**结算平面**（声称 vs 兑现、校准、只紧不松——[ARCHITECTURE.md](docs/ARCHITECTURE.md)）、**预算估计器**（论题方程逐项测量——[THESIS.md](docs/THESIS.md)）。

## 证据与文档

数字住在 README 之外、逐轮机器再生：[EVIDENCE.md](docs/EVIDENCE.md)（验收表、判决、复现命令）· [NEWS.md](docs/NEWS.md)（逐轮日志）· [CASES.md](docs/CASES.md) · [STATUS.md](docs/STATUS.md) · [TOUR_NUMBERS.json](docs/TOUR_NUMBERS.json)。

- [架构](docs/ARCHITECTURE.md)——组件、订单生命周期、门禁内部、自主性监督、v0.3 模块（store / evoloop / liveboard / 机器面）
- [论题](docs/THESIS.md)——迁移理论：预算方程、命题、估计器协议
- [因子库](docs/FACTOR_LIBRARY.md)——引用因子、残差目标、诚实零政策
- [路线图](docs/ROADMAP.md)——已交付 / 下一步 / 后续

所有主张都能从本仓复现：完全离线、确定性的测试套件（实时数量见徽章）+ Python 3.10–3.13 CI 矩阵，把验收演示当回归契约跑。

## 路线图

- **已交付**——十五个能力平面：证据门禁 · 研究闭环 · 角色+辩论 · 结算+校准 · FIB harness · 预算估计器 · 订单簿 · 进攻层 · 对话平面 · 断电安全异步底盘 · 有界演化闭环 · 实时作战看板 · 克制渠道投递 · 真实行情接入 · 机器面（MCP + SKILL.md）
- **下一步**——把已发表的 FIB 场景跑在第三方 agent 框架上；组合主张（P 卡、walk-forward 折叠、真实数据结算）
- **后续**——三个经典场景端到端（报告复现 · 观点验证 · regime 总结）；场景 A 已可运行：`python examples/run_replication.py`

完整版本史：[ROADMAP.md](docs/ROADMAP.md)；逐轮日志：[NEWS.md](docs/NEWS.md)。

## 接下来交给你

```bash
git clone https://github.com/0x1512/quant-super-agent && cd quant-super-agent
pip install -e .
qsa team demo                                 # 认识团队，30 秒，零 Key
python examples/run_lifecycle.py --fib 7      # 看门禁拦下一次伪造
make offense-full                             # 然后跑你的第一场进攻
```

用 `python -m qsa.ingest`（或 `scripts/fetch_binance_perp.py`）带上你自己的数据，或先读[架构文档](docs/ARCHITECTURE.md)。欢迎 star、提 issue、发 PR——护栏审查一切，包括贡献。

## 致谢

订单生命周期 harness 模式（orchestrator/worker、worktree 隔离、面板 API）改编自 [dsh-superagent](https://github.com/deepseek-ai/dsh-superagent-prototype)（MIT），DeepSeek Harness 团队的研究原型。角色/辩论/结算思想受 TradingAgents（arXiv:2412.20138）、RD-Agent、ai-hedge-fund 与 FinRL 启发。Quant Super Agent 是独立项目，与 DeepSeek 无隶属或背书关系。

## 引用

```bibtex
@misc{quantsuperagent2026,
  title  = {Quant Super Agent: A Verifiable Agentic Quant Research Factory},
  author = {Quant Super Agent Contributors},
  year   = {2026},
  note   = {Evidence plane, gated research loop, roles, debate, settlement, calibration, FIB harness, budget estimators, order book, offense layer, conversation plane, async substrate, evolution loop, machine face},
  url    = {https://github.com/0x1512/quant-super-agent}
}
```

## 许可与免责

MIT——见 [LICENSE](LICENSE)。本研究软件不做任何投资建议，任何内容都不应用于真实资金交易。所有试点结果均在仿真环境获得。

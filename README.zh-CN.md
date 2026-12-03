# SmartMoney-Cub

<img src="assets/smartmoney-cub-mark.png" alt="SmartMoney-Cub" width="72" height="72" align="right" />

[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Read-only](https://img.shields.io/badge/mode-read--only-brightgreen)](docs/safety.md)
[![No financial advice](https://img.shields.io/badge/no-financial%20advice-critical)](docs/safety.md)
[![Human-in-the-loop](https://img.shields.io/badge/human--in--the--loop-required-blueviolet)](docs/harness-contract.md)
[![Agent-ready](https://img.shields.io/badge/agent--ready-offline%20artifacts-success)](docs/agent-integration.md)

**SmartMoney-Cub 是面向个人交易者与 AI Agent 的本地优先交易复盘和规则进化引擎。** 它能写入你的交易日志，对市场与交易执行严格只读。导入交割单或接入 Agent，做 30 秒交易体检和无未来函数的点时评估，再签名封存证据、静默观察挑战者规则，最后由人决定是否晋级。

`READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE`

[English](README.md) · [v1.2.0 发布页](https://github.com/myc0576/SmartMoney-Cub/releases/tag/v1.2.0)

![SmartMoney-Cub 中英双语封面](assets/smartmoney-cub-harness-cover.png)

## 为什么用 SmartMoney-Cub

普通交易日志记录你做了哪些交易，聊天助手可以帮你回顾思路。SmartMoney-Cub 把每次复盘与原始成交、决策时已知的证据和人工规则审批串起来，让你查清问题出在哪里、凭什么调整规则。

1. **30 秒交割单极速体检。** 在本地 Web 工作台拖入 CSV、TSV、XLSX 或 PDF。截图走导入页，启用可选的本地 OCR，确认识别结果后对工作区成交运行体检。Decimal FIFO 按先入先出重建从开仓到清仓的 `PositionEpisode`，保留部分成交和未闭仓状态。机构 7 类决策归因涵盖选股、入场择时、初始仓位、加仓、调仓、减仓和出场择时。缺行情、基准、账户净值或费用时会标出缺口，缺乏依据的指标留空。按可用证据查看闭仓处置效应、亏损加仓 Tilt、过度交易和盈利回吐，小样本风格画像用样本数、中位数和四分位距做描述。 [持仓归因与证据输入](docs/phase2-analysis.md)
2. **无未来函数的科学评估 v2。** 决策时点的行情输入需要 13 个溯源字段，强制校验 `bar_end_at <= available_at <= decision_asof`。模拟成交使用 `next_open_sim`，跳空越过失效边界时拒绝成交，A 股触发 T+1 限制时锁存退出条件，直到首个符合条件的可卖开盘。Triple Barrier 三屏障记录止盈、止损或到期结果。报告给出净超额收益、R 倍数和风险缩放超额收益，分别呈现过程质量、结果质量、概率校准和运行可信度。 [v1.2.0 更新日志](CHANGELOG.md)
3. **可验证证据与人工规则治理。** `capture-run` 探测 macOS `sandbox-exec` 或 Linux `bwrap`，验证网络阻断、写入限制在工作目录内、受保护凭据路径禁止读取。平台不支持或探测失败时，记录为 `declarative`，验证状态为假。`--sandbox` 用于选择产物输出目录。`evidence_pack.sha256` 提供完整性封条，可选 `[signing]` 用 Ed25519 签名并通过预先信任的公钥验签。SQLite 任务账本记录步骤与恢复检查点。

   离线 RSI 使用封闭、零 `eval` 的 `dsl.v2`，原子 Holdout 账本拒收重叠样本并将封存数据访问限制为一次。静默 Shadow 必须同时满足观察交易日数和对齐事件数，还要通过效果与风险门槛。切换或回滚须人工确认并签批，v2 晋级权威在同一 SQLite 事务内更新 Champion 和审计记录。 [RSI 与晋级治理手册](docs/phase3-4-rsi-governance.md)
4. **纯 CLI 驱动的 Agent 外挂与 MycEvo 协同。** 执行 `smcub skill install --target codex` 安装 Skill，也可选 `claude` 或 `deepseek-harness`。Skill 通过 18 个稳定的顶层 JSON CLI 命令驱动复盘，禁止 Agent 直接访问 SQLite、凭据或原始附件。v2 脱敏桥接在本地验签和回放，只把白名单聚合值及溯源摘要导出到授权目录，供 [MycEvo](https://github.com/myc0576/MycEvo) 审阅，结果始终为 `promotion_performed=false`。

## 30 秒上手

### 1. 个人交易者 · 打开本地 Web 工作台

已安装 Python 包时，一行命令启动工作台。

```bash
smcub workbench
```

若浏览器未自动打开，访问 `http://127.0.0.1:8787`。在**导入**页试用交割单体检，也可以先把成交导入日志，再做持续复盘。安装 wheel 时启用 `[ocr]` 扩展，即可在本地解析 PDF、识别截图与扫描版 PDF。

首次安装请从 [GitHub Releases v1.2.0](https://github.com/myc0576/SmartMoney-Cub/releases/tag/v1.2.0) 下载 wheel，再执行 `python -m pip install ./smartmoney_cub_harness-1.2.0-py3-none-any.whl`。发布页也提供源码包和 npm 启动器压缩包。Python 包目前尚未上架 PyPI。`npx smartmoney-cub` 需要所用 npm 注册表已发布启动器。公共 npm 注册表尚无此包，可用 GitHub wheel 配合 `smcub workbench` 启动。

### 2. 开发者与 AI Agent · 安装 CLI 和 Skill

离线核心不绑定任何 Agent，也无需第三方 Python 运行时依赖。在源码仓库中，进入 Python 3.10+ 虚拟环境后运行以下命令。

```bash
python -m pip install .
smcub --version
smcub doctor
smcub skill install --target codex
smcub loop --preset toy --agent-trigger "自进化"
```

macOS/Linux 可用 `python -m venv .venv` 创建隔离环境，Windows 使用 `py -m venv .venv`。如用 pipx，可将下载的 wheel 或带版本标签的 Git URL 交给 `pipx install`。各渠道的更新方式见[版本与升级指南](docs/versioning.md)。

把本地成交日志和行情切片按文档准备成 JSON，再运行 v2 分析与评估。计算超额收益时，使用 `--benchmark-source` 提供对齐的基准数据。v2 评估用于科学预览，规则晋级须通过封存 Holdout 裁决和签名版 Shadow 审批。

```bash
smcub analyze-episodes review.json
smcub analyze-style review.json
smcub build-outcome --version v2 run --horizon d3 --price-source market.json
smcub evaluate-run --version v2 run --horizon d3
```

<details>
<summary>用离线玩具数据打包并回放证据</summary>

请在干净的源码检出中运行。命令使用固定决策时刻，首次执行时产物路径可预知。

```bash
smcub capture-run --mode after-close --preset toy --sandbox --decision-time "2026-06-01T15:31:00+08:00"
smcub validate-envelope tmp/sandbox/20260601/20260601_153100-after-close/run_envelope.json
smcub build-outcome tmp/sandbox/20260601/20260601_153100-after-close --horizon d1 --price-source smartmoney_cub_harness:data/sample_prices.json
smcub build-evidence-pack tmp/toy-evidence-pack --sample tmp/sandbox/20260601/20260601_153100-after-close --rule-candidate examples/toy_strategy/sample_rule_candidate.json --horizon d1
smcub replay-evidence-pack tmp/toy-evidence-pack
```

如需签名版 v2 证据，安装 `[signing]` 扩展，打包时传入 `--pack-version v2 --signing-key`，回放时传入 `--trusted-key` 和 `--require-signature`。 [治理手册](docs/phase3-4-rsi-governance.md)

</details>

### 3. 团队 · 自部署 Hosted Mode 与 Postgres

使用 `smcub trader serve --mode hosted` 启用多租户模式，由平台身份认证隔离租户，日志写入 Postgres。Docker Compose、托管 Postgres 和 systemd + nginx 三条路径见[部署指南](deploy/README.md)。部署范围和插件生态见 [Trader 产品指南](docs/trader-product.md)及[集成文档](docs/integrations.md)。

## 安全红线与隐私

- **交易执行永远只读。** 不下单、不撤单、不修改账户、不连接券商实盘交易接口、不自动交易，也不荐股或提供财务建议。可选的账户导入需用户授权且仅读取数据。
- **Champion 变更须人工确认。** Agent 和插件只可提出 Challenger 规则。Champion 切换与回滚都必须由操作者明确确认。
- **原始文件留在本机或你选用的租户部署内。** 本地工作台解析和 OCR 不外传原始交割单。核心不内置 LLM，可离线运行。启用可选复盘助手时，只有脱敏后的结构化字段会发往你配置的模型服务。
- **每条观察都有证据边界。** 非静默观察必带失效位、时间止损、放弃条件、数据来源、可用时间和数据质量。数据晚于决策时点才可用时，校验会拒绝。公开示例只使用玩具数据。

`smcub doctor` 会输出 `READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE`，运行清单、决策、结果、评估和规则登记也带有此声明。 [安全契约](docs/harness-contract.md) · [隐私说明](docs/privacy.md)

<details>
<summary>系统流程与产物契约</summary>

![SmartMoney-Cub 中英双语系统流程](assets/smartmoney-cub-system-flow-bilingual.png)

[系统架构](docs/architecture.md) · [运行信封 Schema](schemas/run-envelope.schema.json) · [证据包 Schema](schemas/evidence-pack.schema.json)

</details>

## 收录的开源项目

插件安装须逐项确认。集成文档说明各项目的安装方式和复盘边界，其中 [wbh604/UZI-Skill](https://github.com/wbh604/UZI-Skill) 可独立搭配使用，[TradingAgents](docs/tradingagents-adapter.md) 可通过可选适配器接入。 [集成文档](docs/integrations.md) · [插件指南](docs/plugins.md)

<details>
<summary>查看工作台插件目录</summary>

### 数据

| 项目 | 上游 | 安装方式 | 许可证 | 安全边界 |
| --- | --- | --- | --- | --- |
| AKShare | [https://github.com/akfamily/akshare](https://github.com/akfamily/akshare) | `pip install akshare` | MIT | 只读行情/财务数据，输出仅作为复盘证据，不连接券商、不下单、不改账户。 |
| TuShare Pro | [https://tushare.pro](https://tushare.pro) | `pip install tushare` | BSD-3-Clause | 只读行情/财务数据，输出仅作为复盘证据，不连接券商、不下单、不改账户。 |
| BaoStock | [http://www.baostock.com](http://www.baostock.com) | `pip install baostock` | Apache-2.0 | 只读行情/财务数据，输出仅作为复盘证据，不连接券商、不下单、不改账户。 |
| 东方财富行情 | [https://github.com/Micro-sheep/efinance](https://github.com/Micro-sheep/efinance) | `pip install efinance` | MIT | 只读行情/财务数据，输出仅作为复盘证据，不连接券商、不下单、不改账户。 |
| Yahoo Finance | [https://github.com/ranaroussi/yfinance](https://github.com/ranaroussi/yfinance) | `pip install yfinance` | Apache-2.0 | 只读行情/财务数据，输出仅作为复盘证据，不连接券商、不下单、不改账户。 |
| Stooq 行情 | [https://github.com/pydata/pandas-datareader](https://github.com/pydata/pandas-datareader) | `pip install pandas-datareader` | BSD-3-Clause | 只读行情/财务数据，输出仅作为复盘证据，不连接券商、不下单、不改账户。 |
| FRED 宏观数据 | [https://github.com/mortada/fredapi](https://github.com/mortada/fredapi) | `pip install fredapi` | Apache-2.0 | 只读行情/财务数据，输出仅作为复盘证据，不连接券商、不下单、不改账户。 |
| 腾讯行情快照 | [https://gu.qq.com/](https://gu.qq.com/) | 内置 | builtin | 只读行情/财务数据，输出仅作为复盘证据，不连接券商、不下单、不改账户。 |

### 绩效与风险

| 项目 | 上游 | 安装方式 | 许可证 | 安全边界 |
| --- | --- | --- | --- | --- |
| QuantStats | [https://github.com/ranaroussi/quantstats](https://github.com/ranaroussi/quantstats) | `pip install quantstats` | Apache-2.0 | 只读计算结果与报表，不产生买卖指令，不写入账户与订单。 |
| Empyrical Reloaded | [https://github.com/stefan-jansen/empyrical-reloaded](https://github.com/stefan-jansen/empyrical-reloaded) | `pip install empyrical-reloaded` | Apache-2.0 | 只读计算结果与报表，不产生买卖指令，不写入账户与订单。 |
| Pyfolio Reloaded | [https://github.com/stefan-jansen/pyfolio-reloaded](https://github.com/stefan-jansen/pyfolio-reloaded) | `pip install pyfolio-reloaded` | Apache-2.0 | 只读计算结果与报表，不产生买卖指令，不写入账户与订单。 |
| Riskfolio-Lib | [https://github.com/dcajasn/Riskfolio-Lib](https://github.com/dcajasn/Riskfolio-Lib) | `pip install riskfolio-lib` | BSD-3-Clause | 只读计算结果与报表，不产生买卖指令，不写入账户与订单。 |
| PyPortfolioOpt | [https://github.com/pyportfolio/pyportfolioopt](https://github.com/pyportfolio/pyportfolioopt) | `pip install pyportfolioopt` | MIT | 只读计算结果与报表，不产生买卖指令，不写入账户与订单。 |
| skfolio | [https://github.com/skfolio/skfolio](https://github.com/skfolio/skfolio) | `pip install skfolio` | BSD-3-Clause | 只读计算结果与报表，不产生买卖指令，不写入账户与订单。 |

### 研究与评估

| 项目 | 上游 | 安装方式 | 许可证 | 安全边界 |
| --- | --- | --- | --- | --- |
| pandas-ta-classic | [https://github.com/xgboosted/pandas-ta-classic](https://github.com/xgboosted/pandas-ta-classic) | `pip install pandas-ta-classic` | MIT | 只读计算结果与报表，不产生买卖指令，不写入账户与订单。 |
| pandas-market-calendars | [https://github.com/rsheftel/pandas_market_calendars](https://github.com/rsheftel/pandas_market_calendars) | `pip install pandas-market-calendars` | MIT | 只读计算结果与报表，不产生买卖指令，不写入账户与订单。 |
| Qlib 因子评估 | [https://github.com/microsoft/qlib](https://github.com/microsoft/qlib) | `pip install pyqlib` | MIT | 只读计算结果与报表，不产生买卖指令，不写入账户与订单。 |
| vectorbt 证据检查 | [https://github.com/polakowo/vectorbt](https://github.com/polakowo/vectorbt) | `pip install vectorbt` | Apache-2.0 | 只读计算结果与报表，不产生买卖指令，不写入账户与订单。 |
| backtesting.py | [https://github.com/kernc/backtesting.py](https://github.com/kernc/backtesting.py) | `pip install backtesting` | AGPL-3.0 | 只读计算结果与报表，不产生买卖指令，不写入账户与订单。 |
| Backtrader | [https://github.com/mementum/backtrader](https://github.com/mementum/backtrader) | `pip install backtrader` | GPL-3.0 | 只读计算结果与报表，不产生买卖指令，不写入账户与订单。 |
| ZVT | [https://github.com/zvtvz/zvt](https://github.com/zvtvz/zvt) | `pip install zvt` | MIT | 只读行情/财务数据，输出仅作为复盘证据，不连接券商、不下单、不改账户。 |

### Agent

| 项目 | 上游 | 安装方式 | 许可证 | 安全边界 |
| --- | --- | --- | --- | --- |
| 多 Agent 复盘 | harness 内置 | 内置 | builtin | 只生成 challenger 候选与复盘观察，champion 变更必须人工确认。 |
| 反方规则质询 | harness 内置 | 内置 | builtin | 只提出候选与反例，不自动晋级 champion，不改写规则库。 |
| TradingAgents | [https://github.com/TauricResearch/TradingAgents](https://github.com/TauricResearch/TradingAgents) | `git clone --depth 1 https://github.com/TauricResearch/TradingAgents` | Apache-2.0 | 用户自备 LLM/API key 并在本仓库之外配置，harness 不保存、不收集、不上传密钥，其输出只能作为复盘证据，不得转成订单意图或执行计划。 |
| UZI-Skill | [https://github.com/wbh604/UZI-Skill](https://github.com/wbh604/UZI-Skill) | `git clone --depth 1 https://github.com/wbh604/UZI-Skill` | unverified | 只能描述为推荐搭配与生态接入位，不得称为内置依赖，不得把结论变成买卖指令。 |
| tick-stock-panel | [https://github.com/shy3130/tick-stock-panel](https://github.com/shy3130/tick-stock-panel) | `git clone --depth 1 https://github.com/shy3130/tick-stock-panel` | unverified | 只读行情/财务数据，输出仅作为复盘证据，不连接券商、不下单、不改账户。 |

</details>

## 官方 API 网关

[![SmartMoney-Cub 官方 API 网关](assets/smartmoney-cub-alphatech-banner.png)](https://alphatech.net.cn/)

[alphatech.net.cn](https://alphatech.net.cn/) 提供 OpenAI 兼容的模型访问端点 `https://alphatech.net.cn/v1`。该网关是可选的，使用网关不授予交易权限。 [复盘助手设置](docs/review-agent.md)

## 许可证

[MIT](LICENSE)

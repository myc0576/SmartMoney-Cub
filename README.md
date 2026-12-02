# smartmoney-cub-harness

<img src="assets/smartmoney-cub-mark.png" alt="SmartMoney-Cub" width="64" height="64" align="right" />

[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Read-only](https://img.shields.io/badge/mode-read--only-brightgreen)](docs/safety.md)
[![Local-first](https://img.shields.io/badge/local--first-no%20telemetry-success)](docs/privacy.md)
[![Release](https://img.shields.io/badge/release-v1.1.0-informational)](docs/versioning.md)

[简体中文](README.zh-CN.md) · `READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE`

**For subjective traders tired of scattered fills and hindsight notes:** turn past trades into an auditable local review journal and human-gated rule loop.

- **Read-only by design** — Local-first SQLite/Markdown journal; zero broker automation, zero order placement or cancellation, and mandatory local parsing with default PII/size redaction before any opt-in model call.
- **Anti-future-leakage provenance** — Every non-silent observation requires invalidation, time stop, give-up conditions, data source, `available_at <= decision_time`, and data quality; deterministic replay rejects tampered or leaky evidence packs.
- **Challenger → Champion human gate** — Delayed D1/D3 outcomes and AI review only propose challenger rule candidates; promoting any rule to champion requires an explicit written human confirmation note.

![SmartMoney-Cub Review Workbench Overview (Toy Offline Data)](assets/screenshots/workbench-overview.png)
*Local review workbench running on synthetic toy data (`TOY.CUB` / `TOY.ALPHA` / `TOY.BETA`): Today focus cards, KPI strip, cumulative P&L curve, and docked read-only review assistant.*

### Copy-Paste Quickstart

Latest release: `v1.1.0` (wheel, source archive, and npm launcher via GitHub Releases; not on PyPI).

```bash
# Option A: Launch the local review workbench (no Python setup required)
npx smartmoney-cub
# Open http://127.0.0.1:8787 -> Import -> "Load offline toy sample (4 round-trips)"

# Option B: Run the 30-second deterministic offline CLI loop (toy data)
git clone https://github.com/myc0576/SmartMoney-Cub.git && cd SmartMoney-Cub
pip install -e ".[dev]"
smcub doctor
smcub capture-run --mode after-close --preset toy --sandbox --decision-time "2026-06-01T15:31:00+08:00"
smcub build-outcome tmp/sandbox/20260601/20260601_153100-after-close --horizon d1 --price-source smartmoney_cub_harness:data/sample_prices.json
smcub build-evidence-pack tmp/toy-evidence-pack --sample tmp/sandbox/20260601/20260601_153100-after-close --rule-candidate examples/toy_strategy/sample_rule_candidate.json --horizon d1
smcub replay-evidence-pack tmp/toy-evidence-pack
```

---

## Workbench Tour (Toy Offline Data)

| Local Import & Extraction Review | Evidence-Backed Pattern Insights |
| --- | --- |
| ![Local Import and Extraction Review](assets/screenshots/workbench-import-review.png) | ![Pattern Profile and Observation Conditions](assets/screenshots/workbench-insights.png) |
| *Broker CSV/PDF/screenshots are parsed locally—or test with the built-in offline toy sample—and verified row by row before writing to your local SQLite ledger.* | *Every inferred pattern carries explicit invalidation, time stop, give-up conditions, data source, `available_at`, and human confirm/reject controls.* |

`smartmoney-cub-harness` is a **local-first, agent-agnostic trading journal and review harness**: read-only over markets and execution, writable over your own journal. It turns an external caller's offline run into portable, reviewable artifacts without taking trading authority.

It has **no embedded LLM** in its core, **no broker connection**, and
**no automatic trading**: the control plane runs entirely offline. External Agent or CLI caller → Run Envelope → frozen Benchmark/Evidence Pack → deterministic replay → explicit human promotion gate. The review assistant
is a separate, opt-in surface that calls the provider you configure and sends only
redacted structured fields. The project does not place, cancel, or execute trades;
select stocks; mutate accounts; run a background autonomous trading Agent; or
automatically mutate core rules.

## Jev Reasoning Layer & Four-Track Financial Benchmark

![Finance-JEV Benchmark Hero](assets/benchmark/benchmark-hero-1200x630.png)

SmartMoney-Cub supports Jev ([TypeSafe](https://typesafe.ai/) | [OpenRouter](https://openrouter.ai/typesafe/jev)) as an optional typed-judgment layer with two pluggable backends: TypeSafe direct and OpenRouter. Jev evaluates only structured `noul`, `choice`, and `score` judgments, while all arithmetic, date comparisons, and strict temporal boundary validation (`available_at <= decision_time`) remain enforced in deterministic Python code.

The repository ships `finance-jev-v1`, an **early-stage synthetic offline benchmark** containing 240 frozen cases across four tracks (`trading-review`, `financial-filings`, `industry-events`, `macro-policy`) and 1,020 evaluated items per system. The reference run ([assets/benchmark/run.json](assets/benchmark/run.json), completed 2026-09-29 from a resumed checkpoint) records the deterministic baseline at **83.33%** accuracy, **[81.57%, 85.10%]** 95% CI and macro F1 **0.7792**; TypeSafe **`jev-1.13.0`** records **78.43%** accuracy, **[76.08%, 80.69%]** 95% CI and macro F1 **0.7350**. Both intervals use case-level, track-stratified bootstrap (seed `20260927`, 10,000 resamples), carrying all questions from each sampled case. TypeSafe completed all **240 cases / 1,020 items**, with recorded usage of 218,438 input and 43,836 output tokens and usage-derived cost **$0.009175**, below the $4.00 cap; this is the cost recorded for successful evaluations, not a provider billing statement. The strict TypeSafe public-artifact gate passes. These toy-suite results do not establish generalization to real markets; the legacy item-level McNemar field is not a case-adjusted significance claim. OpenRouter was not evaluated. All benchmark behavior preserves `READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE`.

## Official API Gateway

[![SmartMoney-Cub official API gateway](assets/smartmoney-cub-alphatech-banner.png)](https://alphatech.net.cn/)

[alphatech.net.cn](https://alphatech.net.cn/) is this project's own hosted gateway for OpenAI-compatible model access. Point a provider at its endpoint when you prefer a managed relay over configuring an upstream yourself:

```text
https://alphatech.net.cn/v1
```

The gateway is optional. The core harness runs fully offline and read-only, and it works with any provider you configure yourself; using the gateway grants no trading authority and does not change the execution ban. Provider and custom-gateway settings are documented in [docs/review-agent.md](docs/review-agent.md).

## Bilingual System Flow

![SmartMoney-Cub bilingual cover](assets/smartmoney-cub-harness-cover.png)

![SmartMoney-Cub bilingual system flow](assets/smartmoney-cub-system-flow-bilingual.png)

Read-only inputs feed the SmartMoney-Cub control plane. Optional, user-selected open-source tools are kept outside the trusted core and enter only as review evidence. The control plane freezes manifests and evidence packs, and delayed D1/D3 outcomes flow through deterministic replay, evaluation, memory, challenger rules, and an explicit human promotion gate before any rule candidate can return to the next plan.

See [docs/architecture.md](docs/architecture.md) for the text and Mermaid representation of the same flow.

## Toy/offline control-plane workflow

Install the package, then capture one deterministic toy run with external-Agent metadata:

```bash
git clone https://github.com/myc0576/SmartMoney-Cub.git
cd SmartMoney-Cub
python -m pip install -e ".[dev]"
smcub capture-run --mode after-close --preset toy --sandbox --decision-time "2026-06-01T15:31:00+08:00" --agent-name "toy-doc-agent" --agent-version "1.0" --agent-interface "cli"
smcub validate-envelope tmp/sandbox/20260601/20260601_153100-after-close/run_envelope.json
smcub build-outcome tmp/sandbox/20260601/20260601_153100-after-close --horizon d1 --price-source smartmoney_cub_harness:data/sample_prices.json
smcub build-evidence-pack tmp/toy-evidence-pack --sample tmp/sandbox/20260601/20260601_153100-after-close --rule-candidate examples/toy_strategy/sample_rule_candidate.json --horizon d1
smcub replay-evidence-pack tmp/toy-evidence-pack
```

Run this sequence in a clean checkout; if you reuse the fixed decision time, `capture-run` adds a numeric suffix to avoid overwriting the earlier run. All inputs are toy/offline. The machine contracts are [Run Envelope](schemas/run-envelope.schema.json) and [Evidence Pack](schemas/evidence-pack.schema.json).

The workflow states are review states, never trading actions: a Run Envelope is `completed`, `pending_review`, or `blocked`; an Evidence Pack is `challenger`, `ready_for_review`, `pending_review`, or `blocked`; a replay report is `verified`, `pending_review`, or `blocked`. Only `action_label` describes a recorded observation such as `SILENT` or `ALERT`.

Run Envelope permissions are a **declarative, unverified policy record** (`enforcement: declarative`, `verified: false`), not a subprocess sandbox or proof that an external command obeyed the policy. The CLI's `--sandbox` flag only selects the disposable `tmp/sandbox` output namespace; it does not isolate the process. Run untrusted commands inside an OS/container sandbox. `evidence_pack.sha256` seals the exact pack manifest for local tamper detection; it is not an authenticated signature. Replay rejects a missing, malformed, mismatched, or structurally invalid seal/manifest as `pending_review`.

Optional ecosystem integrations remain outside the trusted core. See [docs/integrations.md](docs/integrations.md), including the recommended companion [wbh604/UZI-Skill](https://github.com/wbh604/UZI-Skill), and [the TradingAgents adapter boundary](docs/tradingagents-adapter.md). External LLM/network credentials stay outside this repository, and imported reports remain review evidence rather than trading authority.

### Isolated installation and upgrades

Keep the CLI in an isolated environment and verify the executable you are using:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\smcub.exe --version
```

```bash
python -m venv .venv
./.venv/bin/python -m pip install -e ".[dev]"
./.venv/bin/smcub --version
pipx install smartmoney-cub-harness
pipx upgrade smartmoney-cub-harness
```

Existing installations do not update automatically. See [docs/versioning.md](docs/versioning.md) for Git, pip, pipx, tags, and GitHub Release update paths.

The existing toy Agent Loop remains supported:

```bash
smcub loop --preset toy --agent-trigger "自进化"
```

Example loop output:

```json
{
  "status": "ok",
  "loop_name": "observe_candidate_plan_position_outcome_review_rule_update",
  "preset": "toy",
  "safety": "READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE",
  "champion_mutated": false
}
```

AI decision harness for subjective A-share traders.  
Read-only. Human-in-the-loop. Built for review, discipline, and rule evolution.

**聪明资金幼年体 / 游资幼年体：陪你复盘，不替你下单。**  
**把“小资金做大的神话”，拆成每天可记录、可验证、可进化的交易系统。**

**Not a stock-picking bot. A semi-quant AI decision harness where human traders and agents evolve through evidence.**

## Safety & Disclaimer

This project is for research, journaling, review, and educational workflow design only. It is not financial advice, not a stock recommendation service, not price prediction, and not a trading execution system. Any account, screenshot, or trading-record input is used only for the user's own journal and structured review.

The harness is permanently read-only with respect to markets and execution, and
writable with respect to your own journal. Your trades, notes, and backtest runs
live in your local or tenant store and are never committed to this repository.

Every manifest, decision, outcome, evaluation, registry, and doctor output carries:

```text
READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE
```

The declaration asserts the execution ban, and nothing more. It does not mean the
harness cannot write: it writes your journal and your reports, and it never places
or cancels orders, modifies a broker account, or automates trading.

## The Story

很多人都听过 A 股江湖里“小资金做大”的神话。

有人记住了龙头，有人记住了情绪，有人记住了分歧转一致，有人记住了“高手买入龙头，超级高手卖出龙头”。但真正难的不是背下这些语录，而是在自己的账户里，把每一次冲动、犹豫、误判、错过、格局和撤退，变成可以复盘的证据链。

`smartmoney-cub-harness` 想做的不是一个告诉你明天买什么的机器人。它是一只还在长大的“聪明资金幼年体”：它只读你的账户导出、截图、日志或 toy data，只记录你的计划和证据，只在结果出来之后和你一起复盘。

It does not ask "what is tomorrow's winner?" It asks:

- Why did you act at that time?
- Where was the invalidation point?
- Was this a repeatable pattern, or luck?
- Did the cycle offer opportunity, or did emotion take over?
- After D1/D3 review, should this rule be promoted, downgraded, or deleted?

In the AI era, good review does not have to depend on randomly meeting a mentor. A large model can become a sparring partner, challenger, reviewer, archivist, and systems-engineering assistant. But your pattern still has to grow out of your own feedback loop.

## What It Is

- A subjective trading decision harness.
- A read-only account/screenshot review companion.
- A trading journal with provenance and invalidation discipline.
- A D1/D3 outcome review engine.
- A rule evolution loop.
- An agent-ready review framework.
- A personal pattern discovery system.
- A semi-quantitative bridge between human discretion and machine-audited review.

## What It Is Not

- Not a quantitative alpha factory.
- Not a single trading strategy.
- Not a stock-picking bot.
- Not a signal-selling system.
- Not a broker or execution bot, and not a broker trading channel: it never connects to live execution.
- Not an automated trading system.
- Not financial advice.
- Not a promise that small capital will grow large.

## Account & Screenshot Input

`smartmoney-cub-harness` can work with different levels of input:

- Read-only broker/account export.
- Trading journal CSV.
- TongHuaShun or broker screenshots of positions, orders, and daily review.
- Manually written trading notes.

The journal import accepts CSV, TSV, PDF, and screenshots. A watchlist or a
broker automation described in earlier drafts is not an input this project reads:
there is no broker account integration and no QMT adapter in the code, and naming
one would promise a connection the product deliberately does not make.

All inputs are for review and journal generation only. The public core does not connect to live execution by default. It does not place orders, cancel orders, or modify accounts.

Screenshots are often the safer path for ordinary users: lower setup cost, smaller permission surface, and less chance of confusing review with execution. Even without an API, you can provide position screenshots, broker fill screenshots, and trading-plan text; the harness can still act as an AI review partner that structures the plan, risk, invalidation, and later outcome.

哪怕你没有 API，也可以把同花顺持仓截图、券商成交截图、交易计划文本丢给它，它依然可以作为 AI 复盘陪练，帮你整理当时的计划、风险、失效位和后续结果。

## Core Loop

The bilingual system flow above summarizes the control-plane pipeline. The maintainable text and Mermaid source for this loop live in [Architecture](docs/architecture.md).

## Where the 易经 Thinking Lives

This project does not use 易经 as fortune telling, symbol prediction, or price forecasting. The useful engineering translation is a review language for cycle, timing, position, change, restraint, and opposing evidence.

| 易经思想 | Harness module | Engineering meaning |
| --- | --- | --- |
| Market Regime / Sentiment Cycle | `decision.json`, outcome tags, Markdown memory | Label whether the market felt like early probing, mainline growth, crowded acceleration, widening divergence, or retreat/waiting. |
| Timing & Position | `decision_time`, `available_at`, D1/D3 horizon | Ask not only "can this pattern work?" but "where is it inside the current cycle?" |
| Change vs Invariance | `manifest.py`, `evaluator.py`, `registry.py` | Themes, leaders, emotion, and preferences change; risk boundaries, review, invalidation, discipline, and sample validation stay. |
| Advance / Retreat / Restraint | `WATCH`, `AVOID`, `EMPTY_POSITION`, risk contract | When the state is unsupported, the system should record restraint. Empty position is also a decision. |
| Opposing Evidence | Agent challenger prompts and failure tags | Every bullish thesis should generate an opposing thesis so the trader does not collect only confirming evidence. |

The retreat phase matters. In a cooldown or drawdown state, the goal is not offense; it is preserving the right to act next time.

## Where Systems Engineering Lives

Qian Xuesen-style systems engineering appears here as modules and loops, not decorative philosophy.

| Systems engineering idea | Harness module | Engineering meaning |
| --- | --- | --- |
| Goal Tree | Future goal records, review notes, rule registry | Separate annual goals, monthly goals, single-trade goals, and review goals; do not define the system by one win or loss. |
| Decomposition & Integration | `manifest`, `decision`, `outcome`, `evaluation` | Break market state, theme, recognizability, position, risk, psychology, and outcome into inspectable fields, then integrate them into decision/evaluation artifacts. |
| Feedback Loop | Plan -> Observe -> Decide -> Record -> Outcome -> Evaluate -> Evolve | Review happens after evidence arrives, not during emotional heat. |
| Human-Machine Collaboration | `docs/agent-integration.md` | Human makes final judgment; AI challenges, structures, archives, reviews, and detects drift. |
| Qualitative-to-Quantitative Review | D1/D3 outcomes and challenger -> champion registry | Subjective judgment becomes structured, then scored, then eligible for rule promotion only after evidence. |

## Not Quant Trading. Not Pure Discretion. A Semi-Quant AI Decision Harness.

Traditional quant systems usually define a strategy first, backtest historical data, seek repeatable signals, and may automate execution. `smartmoney-cub-harness` starts from subjective trading experience and makes that experience auditable.

| Dimension | Traditional Quant System | smartmoney-cub-harness |
| --- | --- | --- |
| Starting point | Strategy definition and historical data | Human decision, thesis, context, and evidence chain |
| Main question | Does this signal repeat? | Why did I act, and did the evidence later support it? |
| Execution | May automate | Never executes; read-only review only |
| Strategy shape | Relatively fixed | Evolves through D1/D3 review and rule governance |
| AI role | Often signal generation or optimization | Challenger, reviewer, archivist, drift detector |
| Output | Signal, portfolio, backtest metrics | Manifest, decision, outcome, evaluation, memory, rule candidate |
| Human role | Often reduced | Preserved and made inspectable |

It is not the strategy itself. It is the container where a strategy grows up. It does not replace the trader; it trains the trader. It does not remove human experience; it makes that experience recordable, reviewable, and iterable.

## Human × Agent Co-Evolution

AI is not an oracle. In this harness, an agent is a training partner that helps you ask the opposing question, review delayed outcomes, archive evidence, notice rule drift, and extract patterns from logs.

The human remains responsible for final judgment.

> The edge is not inside the model. The edge emerges from the feedback loop between the trader, the market, and the memory of past decisions.

## Quick Start

```bash
git clone https://github.com/myc0576/SmartMoney-Cub.git
cd SmartMoney-Cub
python -m pip install -e ".[dev]"
smcub doctor
smcub capture-run --mode after-close --preset toy --sandbox --decision-time "2026-06-01T15:31:00+08:00"
smcub build-outcome tmp/sandbox/20260601/20260601_153100-after-close --horizon d1 --price-source smartmoney_cub_harness:data/sample_prices.json
smcub build-evidence-pack tmp/toy-evidence-pack --sample tmp/sandbox/20260601/20260601_153100-after-close --rule-candidate examples/toy_strategy/sample_rule_candidate.json --horizon d1
smcub replay-evidence-pack tmp/toy-evidence-pack
```

The fixed decision time above creates the shown sandbox path in a clean checkout. Local absolute paths are redacted from CLI JSON output, so choose another decision time before repeating the exact sequence.

## Demo Output

Toy decision:

```json
{
  "schema": "smartmoney_cub_decision.v1",
  "action_label": "ALERT",
  "symbol": "TOY.CUB",
  "invalidation_price": 9.4,
  "time_stop": "D1/D3 review",
  "give_up_conditions": [
    "observation thesis is no longer supported by recorded evidence",
    "price below invalidation_price 9.4000"
  ],
  "data_source": "toy_strategy",
  "available_at": "2026-06-01T15:30:00+08:00",
  "data_quality_flag": "ok",
  "safety": "READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE"
}
```

Toy evaluation:

```json
{
  "grade": "useful_alert",
  "failure_tags": [],
  "scores": {
    "valid_contract": 1,
    "false_alert": 0,
    "missed_opportunity": 0,
    "risk_contract_violation": 0
  },
  "safety": "READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE"
}
```

## Everything Is a Plugin

The harness ships a stable plugin protocol, a reference plugin, and a curated
catalog. External trading projects stay out of the core release and are mounted by
installing a plugin, not by editing the core. See [docs/plugins.md](docs/plugins.md)
and [docs/plugin-development.md](docs/plugin-development.md).

```bash
smcub plugin inspect examples/toy_plugin/plugin.json
smcub plugin doctor  --plugin-dir examples/toy_plugin
smcub plugin run     toy.review-tagger \
  --request request.json \
  --decision-time 2026-09-10T15:00:00+08:00 \
  --available-at  2026-09-10T14:00:00+08:00
smcub plugin catalog
smcub profile show a-share-review
```

Discovery, validation, dependency injection, activation, and evidence wrapping are
automatic. Installation, network access, external models, and credentials are never
automatic. The workbench can perform installations on the user's behalf into a dedicated virtual environment upon explicit per-item confirmation, and high-risk projects are never installed; network access and external model access are never automatic or silent. Every plugin output is wrapped in an evidence envelope that records the
plugin version, source reference, input and output hashes, time semantics, and data
quality, and an output whose data became available after the decision time is
refused as future leakage.

## Curated Open-Source Projects

> This table shares the same source as the workbench "Plugin Marketplace". Installation is triggered only after per-item user confirmation in the workbench.
> The workbench can perform installations on the user's behalf into a dedicated virtual environment upon explicit per-item confirmation, and high-risk projects are never installed; network access and external model access are never automatic or silent.

### 数据

| 项目 | 上游 | 安装方式 | 许可证 | 安全边界 |
| --- | --- | --- | --- | --- |
| AKShare | [https://github.com/akfamily/akshare](https://github.com/akfamily/akshare) | `pip install akshare` | MIT | 只读行情/财务数据，输出仅作为复盘证据；不连接券商、不下单、不改账户。 |
| TuShare Pro | [https://tushare.pro](https://tushare.pro) | `pip install tushare` | BSD-3-Clause | 只读行情/财务数据，输出仅作为复盘证据；不连接券商、不下单、不改账户。 |
| BaoStock | [http://www.baostock.com](http://www.baostock.com) | `pip install baostock` | Apache-2.0 | 只读行情/财务数据，输出仅作为复盘证据；不连接券商、不下单、不改账户。 |
| 东方财富行情 | [https://github.com/Micro-sheep/efinance](https://github.com/Micro-sheep/efinance) | `pip install efinance` | MIT | 只读行情/财务数据，输出仅作为复盘证据；不连接券商、不下单、不改账户。 |
| Yahoo Finance | [https://github.com/ranaroussi/yfinance](https://github.com/ranaroussi/yfinance) | `pip install yfinance` | Apache-2.0 | 只读行情/财务数据，输出仅作为复盘证据；不连接券商、不下单、不改账户。 |
| Stooq 行情 | [https://github.com/pydata/pandas-datareader](https://github.com/pydata/pandas-datareader) | `pip install pandas-datareader` | BSD-3-Clause | 只读行情/财务数据，输出仅作为复盘证据；不连接券商、不下单、不改账户。 |
| FRED 宏观数据 | [https://github.com/mortada/fredapi](https://github.com/mortada/fredapi) | `pip install fredapi` | Apache-2.0 | 只读行情/财务数据，输出仅作为复盘证据；不连接券商、不下单、不改账户。 |
| 腾讯行情快照 | [https://gu.qq.com/](https://gu.qq.com/) | Built-in | builtin | 只读行情/财务数据，输出仅作为复盘证据；不连接券商、不下单、不改账户。 |

### 绩效与风险

| 项目 | 上游 | 安装方式 | 许可证 | 安全边界 |
| --- | --- | --- | --- | --- |
| QuantStats | [https://github.com/ranaroussi/quantstats](https://github.com/ranaroussi/quantstats) | `pip install quantstats` | Apache-2.0 | 只读计算结果与报表；不产生买卖指令，不写入账户与订单。 |
| Empyrical Reloaded | [https://github.com/stefan-jansen/empyrical-reloaded](https://github.com/stefan-jansen/empyrical-reloaded) | `pip install empyrical-reloaded` | Apache-2.0 | 只读计算结果与报表；不产生买卖指令，不写入账户与订单。 |
| Pyfolio Reloaded | [https://github.com/stefan-jansen/pyfolio-reloaded](https://github.com/stefan-jansen/pyfolio-reloaded) | `pip install pyfolio-reloaded` | Apache-2.0 | 只读计算结果与报表；不产生买卖指令，不写入账户与订单。 |
| Riskfolio-Lib | [https://github.com/dcajasn/Riskfolio-Lib](https://github.com/dcajasn/Riskfolio-Lib) | `pip install riskfolio-lib` | BSD-3-Clause | 只读计算结果与报表；不产生买卖指令，不写入账户与订单。 |
| PyPortfolioOpt | [https://github.com/pyportfolio/pyportfolioopt](https://github.com/pyportfolio/pyportfolioopt) | `pip install pyportfolioopt` | MIT | 只读计算结果与报表；不产生买卖指令，不写入账户与订单。 |
| skfolio | [https://github.com/skfolio/skfolio](https://github.com/skfolio/skfolio) | `pip install skfolio` | BSD-3-Clause | 只读计算结果与报表；不产生买卖指令，不写入账户与订单。 |

### 研究与评估

| 项目 | 上游 | 安装方式 | 许可证 | 安全边界 |
| --- | --- | --- | --- | --- |
| pandas-ta-classic | [https://github.com/xgboosted/pandas-ta-classic](https://github.com/xgboosted/pandas-ta-classic) | `pip install pandas-ta-classic` | MIT | 只读计算结果与报表；不产生买卖指令，不写入账户与订单。 |
| pandas-market-calendars | [https://github.com/rsheftel/pandas_market_calendars](https://github.com/rsheftel/pandas_market_calendars) | `pip install pandas-market-calendars` | MIT | 只读计算结果与报表；不产生买卖指令，不写入账户与订单。 |
| Qlib 因子评估 | [https://github.com/microsoft/qlib](https://github.com/microsoft/qlib) | `pip install pyqlib` | MIT | 只读计算结果与报表；不产生买卖指令，不写入账户与订单。 |
| vectorbt 证据检查 | [https://github.com/polakowo/vectorbt](https://github.com/polakowo/vectorbt) | `pip install vectorbt` | Apache-2.0 | 只读计算结果与报表；不产生买卖指令，不写入账户与订单。 |
| backtesting.py | [https://github.com/kernc/backtesting.py](https://github.com/kernc/backtesting.py) | `pip install backtesting` | AGPL-3.0 | 只读计算结果与报表；不产生买卖指令，不写入账户与订单。 |
| Backtrader | [https://github.com/mementum/backtrader](https://github.com/mementum/backtrader) | `pip install backtrader` | GPL-3.0 | 只读计算结果与报表；不产生买卖指令，不写入账户与订单。 |
| ZVT | [https://github.com/zvtvz/zvt](https://github.com/zvtvz/zvt) | `pip install zvt` | MIT | 只读行情/财务数据，输出仅作为复盘证据；不连接券商、不下单、不改账户。 |

### Agent

| 项目 | 上游 | 安装方式 | 许可证 | 安全边界 |
| --- | --- | --- | --- | --- |
| 多 Agent 复盘 | harness built-in | Built-in | builtin | 只生成 challenger 候选与复盘观察；champion 变更必须人工确认。 |
| 反方规则质询 | harness built-in | Built-in | builtin | 只提出候选与反例；不自动晋级 champion，不改写规则库。 |
| TradingAgents | [https://github.com/TauricResearch/TradingAgents](https://github.com/TauricResearch/TradingAgents) | `git clone --depth 1 https://github.com/TauricResearch/TradingAgents` | Apache-2.0 | 用户自备 LLM/API key 并在本仓库之外配置；harness 不保存、不收集、不上传密钥；其输出只能作为复盘证据，不得转成订单意图或执行计划。 |
| UZI-Skill | [https://github.com/wbh604/UZI-Skill](https://github.com/wbh604/UZI-Skill) | `git clone --depth 1 https://github.com/wbh604/UZI-Skill` | unverified | 只能描述为推荐搭配与生态接入位；不得称为内置依赖，不得把结论变成买卖指令。 |
| tick-stock-panel | [https://github.com/shy3130/tick-stock-panel](https://github.com/shy3130/tick-stock-panel) | `git clone --depth 1 https://github.com/shy3130/tick-stock-panel` | unverified | 只读行情/财务数据，输出仅作为复盘证据；不连接券商、不下单、不改账户。 |

## Review Workspace and Share Pack

```bash
smcub workspace import-csv exports/fills.csv
smcub workspace list-cases --action AVOID
smcub workspace summary
smcub share-pack --csv exports/fills.csv --output tmp/share-pack --write
```

The workspace stores cases, D1/D3 outcomes, plugin evidence, and rule state. The
share pack is a static offline HTML summary whose security codes, names, amounts,
and intraday timestamps are reduced, then audited for identifiers and local paths.
It is never uploaded; see [docs/share-pack.md](docs/share-pack.md) and
[docs/review-workspace.md](docs/review-workspace.md).

## Review Workbench (1.0)

The workbench is the local-first interface: import a broker export or a screenshot,
correct what the local parser read, and review the result with an assistant that
only sees redacted fields.

```bash
npx smartmoney-cub                 # no Python setup needed on the user's side
npx smartmoney-cub doctor
npx smartmoney-cub install --with-ocr   # local OCR for screenshots and scanned PDFs
smcub workbench                    # or run it straight from the Python package
smcub skill install --target codex # install the agent skill
```

The interface has a left navigation rail, a middle working page, and a docked
review assistant on the right. Pages: overview with an equity curve and calendar
heatmap, trade log with a detail drawer and fill revision history, review calendar,
performance analytics, rule library, import, plugins, and settings.

### Rule evolution from the review conversation

The assistant can propose a challenger rule from the reviewed evidence, and that
proposal lands in the same rule library the rule-library page reads: its blockers
are recorded, an entry is appended to `evolution_ledger.jsonl`, and a readable
fragment is appended to `memory.md` beside the workspace database.

Promotion is a separate, human step and the only write that can create a champion:

```bash
smcub workspace rules
smcub workspace promote-rule RULE-1 --note "sample 24, false-alert 0.12, confirmed"
```

The note is the gate. A blank or missing note is refused and nothing is written, in
the CLI and on the interface's promote route alike. Two gates stay separate on
purpose: the sample and risk thresholds decide whether a recommendation is offered,
and the written confirmation is what authorizes the rule to become champion. An
assistant, a plugin, or an imported report can never substitute for it.

### Default desensitization

The assistant is redaction-first, and this is on by default with no switch to turn
it off:

- Broker screenshots, PDFs, and CSV originals are parsed **on this machine only**
  and are **never uploaded** to AlphaTech or any other model API.
- Account numbers, names, and direct identifiers are removed or replaced with a
  device-stable pseudonym.
- Security codes, portfolio names, exact quantities, exact amounts, and exact
  timestamps are replaced with pseudonyms, range bands, or 15-minute time buckets.
- Returns, holding periods, execution deviation, and statistical features are kept,
  because the review is meaningless without them.
- Every outbound request is written to a local audit table listing which fields were
  sent and how many values were replaced. There is no override switch in the UI.

When no provider key is configured, the assistant answers from local data and sends
nothing.

Providers come from a catalog: add a built-in one, add a custom gateway with its
protocol, fetch the endpoint's model list, and pick the model and reasoning effort
from the composer. See [docs/review-agent.md](docs/review-agent.md) and
[docs/convergence.md](docs/convergence.md).

## Where to open the interface

The interface is served by the local workbench, not opened from disk:

```bash
npx smartmoney-cub        # or: smcub workbench
# then open http://127.0.0.1:8787
```

Opening `gui/index.html` directly in a browser shows a blank page on
purpose. That file is the build entry, so it points at uncompiled sources and there
is no local API to talk to. The served page carries the same explanation, so an
accidental `file://` open tells you what to do instead of showing an
empty screen.

For live editing, run the development server, which proxies `/api` to the
local service:

```bash
cd gui && npm install && npm run dev
```

## Trader Product (hosted)

The same package also ships the hosted trader product: a multi-tenant trading
journal and review surface that joins the alphatech platform at
[alphatech.net.cn/trader](https://alphatech.net.cn/trader), beside Alpha Canvas
and the Commerce Workbench. It imports your own executions, computes performance
analytics, scores your playbooks, backtests a JSON strategy DSL, and replays
historical bars.

Model access for the hosted product is served by the gateway at [alphatech.net.cn](https://alphatech.net.cn/).

One command serves both products from one process and one port:

```bash
pip install "smartmoney-cub-harness[hosted]"   # hosted extra: psycopg for Postgres
smcub trader serve --mode local                # single offline user, SQLite
smcub trader serve --mode hosted \
  --database-url "postgresql://user:pass@host:5432/smcub" \
  --host 0.0.0.0 --token "$TRADER_ACCESS_TOKEN" --no-browser
```

`smcub trader serve` mounts the trader API at `/api/trader/*` and the review
workbench on the same socket. `smcub workbench` is the local single-user front
door and mounts the same `/api/trader/*` surface for one offline user; `smcub
trader serve --mode hosted` is the one that resolves a platform identity per
request.
Hosted mode requires a `postgresql://` URL and never falls back to a local file,
and binding beyond loopback requires `--token`.

The product does not place orders, cancel orders, modify a broker account, or
automate execution, and it is not financial advice. What v1 covers, the
non-goals, and the features deferred past v1 are documented in
[the trader product README](docs/trader-product.md); the HTTP surface is in
[docs/trader-api.md](docs/trader-api.md) and the three deployment routes are in
[deploy/README.md](deploy/README.md).

## Development Checks

```bash
python -m pip install -e ".[dev]"
pytest -q
python -m smartmoney_cub_harness.cli doctor
python -m smartmoney_cub_harness.cli --help
```

## Contributing

Contributions are welcome when they preserve the safety contract. Keep examples offline and toy-only. Do not add live trading execution, broker automation, order placement, order cancellation, account modification, private watchlists, credentials, cookies, local absolute paths, or committed personal trading records.

## License

MIT. See [LICENSE](LICENSE).

Official services: [API gateway](https://alphatech.net.cn/) · [Hosted trader product](https://alphatech.net.cn/trader)

## Safety & Disclaimer

This project is for research, journaling, review, and educational workflow design only. It is not financial advice, not a stock recommendation service, not price prediction, and not a trading execution system. Any account, screenshot, or trading-record input is used only for the user's own journal and structured review.

The product keeps your journal in your own local or tenant store, never in this
repository. It is read-only with respect to markets and execution: it does not
place orders, cancel orders, modify a broker account, or automate execution. Every
manifest, decision, outcome, evaluation, registry, doctor output, and generated
report still carries the safety declaration
`READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE`, which asserts the execution ban and
nothing more.

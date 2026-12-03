# Lab 01 · Agent Harness 架构基线

- Worktree 分支 `myc0576/lab01-harness-baseline`，起始提交 `757717ded5c75f430384b2c461ad73ed7c4ce7fa`，与当时本地 `main`、`origin/main` 相同。
- 本地 refs 中另有维护分支 `codex/benchmark-v2-maintenance`，与 `origin/codex/benchmark-v2-maintenance` 都指向 `be87c4179ed98c5d9c326ce98b87fd8c7d035107`。`git rev-list --left-right --count HEAD...codex/benchmark-v2-maintenance` 在起点输出 `5  12`。这是一条分叉维护线。本实验读取 refs，使用原起点完成复现。
- 2026-12-03，macOS arm64，Git `2.50.1 (Apple Git-155)`，Python `3.12.14`，`smcub 1.1.0`，pytest `9.2.0`，Node `22.22.2`，Playwright `1.63.0`。默认解释器的可编辑安装指向另一份代码，实验前改用当前 checkout 的 `.venv`。起点已有一处根目录 `package-lock.json` 名称改动，本次提交只包含 Lab 01 文件。
- 使用仓库 toy fixture 和本机临时存储。安全声明为 `READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE`。本报告随修复提交，交付提交可用 `git log -1 --format=%H -- artifacts/lab01-agent-harness-baseline.md` 查询。

## 1. 运行现有 Demo 与测试

依次运行捕获、D1 结果、证据包和回放，另跑 CI 使用的 `loop`。以下命令使用仓库根目录和激活后的 `.venv`。实测分别使用 `tmp/lab01/before` 和 `tmp/lab01/after`，每轮使用新目录即可复用固定决策时间。[README 快速开始](../README.md#quick-start)

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --no-cache-dir -e '.[dev]'
trial=tmp/lab01/repro
mkdir -p "$trial/loop" "$trial/custom"
run="$trial/tmp/sandbox/20260601/20260601_153100-after-close"
pack="$trial/evidence"

/usr/bin/time -p python examples/toy_strategy/leader_pullback_demo.py
/usr/bin/time -p smcub capture-run --root "$trial" --mode after-close --preset toy \
  --sandbox --decision-time '2026-06-01T15:31:00+08:00' --agent-name lab01 --agent-interface cli
/usr/bin/time -p smcub validate-envelope "$run/run_envelope.json"
/usr/bin/time -p smcub build-outcome "$run" --horizon d1 \
  --price-source smartmoney_cub_harness:data/sample_prices.json
/usr/bin/time -p smcub evaluate-run "$run" --horizon d1
/usr/bin/time -p smcub build-evidence-pack "$pack" --sample "$run" \
  --rule-candidate examples/toy_strategy/sample_rule_candidate.json --horizon d1
/usr/bin/time -p smcub replay-evidence-pack "$pack"
/usr/bin/time -p bash -c 'cd "$1" && smcub loop --preset toy --agent-trigger 自进化 --json' bash "$trial/loop"
/usr/bin/time -p smcub loop --root "$trial/custom" --preset toy --agent-trigger loop --json
```

| 命令 | 起点 `real` | 修复后 `real` | 实测要点 |
| --- | ---: | ---: | --- |
| `leader_pullback_demo.py` | 0.11 s | 0.11 s | 输出 `TOY.CUB` toy 观察材料 |
| `capture-run` | 2.68 s | 0.47 s | `run_id=20260601_153100-after-close`，`status=completed`，`action_label=ALERT`，失败数 0 |
| `validate-envelope` | 0.20 s | 0.23 s | `valid=true`，`permission_scope_verified=false` |
| `build-outcome` | 0.26 s | 0.28 s | 本地 `outcome_d1.json` 写入 toy `d1_return_pct=5.0` |
| `evaluate-run` | 0.25 s | 0.34 s | `status=evaluated`，`grade=useful_alert` |
| `build-evidence-pack` | 0.20 s | 0.37 s | 1 条样本，`review_status=challenger`，人工审查资格为 false |
| `replay-evidence-pack` | 0.21 s | 0.27 s | `evidence_status=verified`，哈希与重算差异均为空，`champion_mutated=false` |
| `loop`，在输出根启动 | 0.41 s | 0.50 s | `run_id=20260601_153000-after-close`，`status=ok`，`grade=useful_alert` |
| `loop --root`，从仓库根启动 | 0.39 s | 0.52 s | 退出码 1 → 0，生成报告、14 条 trace、案例、记忆及本地 challenger 记录 |

MycEvo 核查使用 `git ls-files | rg -i 'myc[- ]?evo'` 和 `git grep -il -e mycevo -e myc-evo -e 'myc evo' 757717d -- .`，均退出 1 且无匹配。额外的 `myc_evo` 内容查询结果相同。当前快照没有 MycEvo Demo 或其路径线索。仓库自己的经验候选由 `loop` 生成，`self-evolve` 也支持本地 CSV、候选包和恢复运行。本实验另外用测试生成的两条 toy CSV 记录验证了恢复行为。

```bash
PYTHONPATH=tests python -c 'import sys; from pathlib import Path; from test_self_evolve import write_private_csv; write_private_csv(Path(sys.argv[1]), 2)' "$trial/cases.csv"
/usr/bin/time -p smcub self-evolve --input-csv "$trial/cases.csv" --max-iterations 1 \
  --time-budget-min 1 --state-root "$trial/evolution" --workspace-db "$trial/evolution.sqlite" > "$trial/evolution.json"
loop_id=$(jq -r .loop_id "$trial/evolution.json")
/usr/bin/time -p smcub self-evolve --input-csv "$trial/cases.csv" --max-iterations 1 \
  --time-budget-min 1 --state-root "$trial/evolution" --workspace-db "$trial/evolution.sqlite" --resume "$loop_id"
```

首次 0.69 s 完成 1 个案例，恢复 0.21 s 在同一 `loop_id` 下新增 1 个案例。结束时 `loop_state.json` 为 `complete`，`current_stage=archivist_memory`，累计 2 个完成、0 个失败。候选包为 `blocked_challenger`，原因 `sample_count_below_20`，没有 champion 变更。

### 自动化测试记录

以下命令从当前 checkout 执行，`/usr/bin/time -p` 提供墙钟时间。完整复现包含已有的 Python 和 Chromium 测试套件。

| 阶段 | 命令 | 结果 |
| --- | --- | --- |
| 起点，仅文档中的 `.[dev]` 安装 | `PYTEST_ADDOPTS=-rs /usr/bin/time -p ./scripts/dev-env.sh test` | 退出 1，1116 通过、4 失败、12 跳过，pytest 57.38 s，墙钟 58.36 s |
| 起点，补齐依赖和真实临时 Postgres | `PYTEST_ADDOPTS=-rs /usr/bin/time -p python tmp/lab01/with_pg.py bash -c 'cd tmp/lab01/baseline-src && ./scripts/dev-env.sh test'` | 退出 1，1132 通过、1 失败、5 跳过，pytest 63.44 s，含起服墙钟 83.07 s |
| 起点，Chromium | `CI=1 /usr/bin/time -p ./scripts/dev-env.sh test e2e` | 退出 1，33 通过、2 失败，墙钟 87.96 s，包含失败重试 |
| 修复后，Python 与 Doctor 门禁 | `PYTEST_ADDOPTS=-rs /usr/bin/time -p python tmp/lab01/with_pg.py ./scripts/dev-env.sh verify` | 退出 0，1143 通过、0 失败、5 跳过，pytest 53.83 s，含起服墙钟 59.38 s |
| 修复后，干净的 `[dev]` 安装 | `/usr/bin/time -p tmp/lab01/dev-only/bin/python -m pytest tests/test_trader_deploy.py -q --tb=short` | 退出 0，25 通过，pytest 2.75 s，墙钟 3.06 s |
| 修复后，Chromium | `CI=1 /usr/bin/time -p ./scripts/dev-env.sh test e2e` | 退出 0，35 通过、0 失败，墙钟 42.76 s |
| 修复后，前端编译与实服视觉检查 | `npm --prefix gui run typecheck`，`npm --prefix gui run build`，`/usr/bin/time -p ./scripts/visual-check.sh 18531` | TypeScript 与 Vite 通过。视觉 25/25，0 失败、0 横向溢出、0 控制台错误，墙钟 43.78 s |
| 修复后，Python 打包 | `/usr/bin/time -p ./scripts/dev-env.sh build package` | 退出 0，生成 `1.1.0` 的 wheel 和 sdist，墙钟 8.86 s。setuptools 报告现有的 license 表写法弃用提示 |

完整 Python 运行通过 Postgres 16.2 执行了 3 个 hosted store 用例，Pillow 相关测试也已启用。5 个跳过来自 1 个 TypeSafe/Jev 真实服务和 4 个实盘行情端点的显式 opt-in。Doctor 返回 `status=ok`、`network_required=false`、`execution_integrations=disabled` 和完整安全声明。视觉检查的 `artifacts/visual/report.json` 中 `summary.failed` 为空，覆盖助手和 403 信任边界。

### 可复现的本机测试环境

全量 Python 依赖通过 `python -m pip install -e '.[dev,benchmark,hosted]' crossplane PyYAML pgserver build` 安装。起点的 `[dev]` 缺两项部署测试依赖，必须显式补齐才可单独比较应用测试。复现前端需 `npm ci`、`npm ci --prefix gui` 和 Playwright Chromium。实验机器已有根目录依赖和 Chromium，实际执行了第二个安装命令。临时文件放在当前 checkout 内。

```bash
mkdir -p tmp/lab01/baseline-src
git archive 757717ded5c75f430384b2c461ad73ed7c4ce7fa | tar -xf - -C tmp/lab01/baseline-src
export TMPDIR="$PWD/tmp/lab01"
# 对起点快照的测试，给该命令设为其源码目录，确保子进程导入同一个版本。
PYTHONPATH="$PWD/tmp/lab01/baseline-src/src" PYTEST_ADDOPTS=-rs /usr/bin/time -p \
  python tmp/lab01/with_pg.py bash -c 'cd tmp/lab01/baseline-src && ./scripts/dev-env.sh test'
```

将下列临时 Postgres 运行器存为 `tmp/lab01/with_pg.py`。它为本次测试创建本机数据库并在结束后清理。

```python
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import fasteners
import pgserver
import psycopg

root = Path(__file__).resolve().parents[2]
pgserver.PostgresServer.runtime_path = root / "tmp/lab01"
pgserver.PostgresServer._lock = fasteners.InterProcessLock(root / "tmp/lab01/pg.lock")
with tempfile.TemporaryDirectory(dir=root / "tmp", prefix="pg.") as scratch:
    server = pgserver.get_server(Path(scratch) / "db", cleanup_mode="delete")
    try:
        with psycopg.connect(server.get_uri(), autocommit=True) as admin:
            print("PostgreSQL", admin.execute("SHOW server_version").fetchone()[0], flush=True)
            admin.execute("CREATE DATABASE smcub_lab01")
        env = dict(os.environ, SMARTMONEY_TEST_DATABASE_URL=server.get_uri(database="smcub_lab01"))
        code = subprocess.run(sys.argv[1:], env=env, check=False).returncode
    finally:
        server.cleanup()
raise SystemExit(code)
```

## 2. 真实代码索引

先执行 `./scripts/dev-env.sh graph query 'capture_run run_envelope build_outcome build_evidence_pack replay_evidence_pack'`。起点需要 `./scripts/dev-env.sh graph update` 生成本地忽略的图谱。代码扫描得到 5,042 个节点、14,766 条边，未抽取文档、前端打包目录和缺少解析器的 SQL。以下连接以源码和实测落盘结果核对。

| 角色 | 仓库文件与符号 |
| --- | --- |
| CLI / 示例脚本 | `pyproject.toml` 的 `smcub` → `src/smartmoney_cub_harness/cli.py:build_parser, main`。`examples/toy_strategy/leader_pullback_demo.py` → `src/smartmoney_cub_harness/toy_strategy.py:main`。本实验的入口是 CLI。仓库中另有 `src/smartmoney_cub_harness/trader/connections/snaptrade.py` 的可选只读 MCP 客户端接入 |
| 捕获与身份 | `src/smartmoney_cub_harness/run_capture.py:capture_run, run_command, unique_run_dir`，`run_envelope.py:build_run_envelope, validate_run_envelope, _failure_state`，`schemas/run-envelope.schema.json` |
| 来源、观察与评估 | `src/smartmoney_cub_harness/manifest.py:validate_run_manifest`，`decision.py:derive_decision`，`outcome.py:build_outcome`，`evaluator.py:evaluate_decision`，`cli.py:evaluate_run` |
| 证据与校验 | `src/smartmoney_cub_harness/evidence_pack.py:build_evidence_pack, _write_frozen, _pack_validation_errors, replay_evidence_pack`，`safety.py:redact, is_relative_artifact_path, safety_envelope`，`schemas/evidence-pack.schema.json` |
| 复盘与候选 | `src/smartmoney_cub_harness/loop.py:run_agent_loop, _write_trace`，`case_bank.py:collect_offline_case`，`memory.py:save_memory_record`，`evolution_ledger.py:append_ledger_event`，`registry.py:register_candidate, promotion_blockers` |
| 本地持久化、恢复与人工确认 | `src/smartmoney_cub_harness/self_evolve.py:run_self_evolve, confirm_promotion`，`loop_state.py:write_state, mark_stage`，`workspace_cli.py:sync_registry_candidate_to_workspace, confirm_promotion_with_workspace`，`workspace.py:Workspace.set_rule_state` |

## 3. 端到端调用链

| 步骤 | 真实调用 | 核对到的产物或记录 |
| --- | --- | --- |
| 1. 捕获 | `smcub capture-run → cli.main → capture_run → run_command → toy_strategy.main`。然后生成 manifest、decision、envelope | `$run/artifacts/toy_strategy.{stdout.txt,stderr.txt,meta.json}`，`run_manifest.json`、`manifest_validation.json`、`decision.json`、`run_envelope.json` |
| 2. 校验 | `smcub validate-envelope → validate_run_envelope`。捕获阶段会调用 `validate_run_manifest` | JSON 校验结果，字段、状态和证据路径可机器检查 |
| 3. 延迟复盘 | `build-outcome → resolve_price_source → build_outcome`，`evaluate-run → evaluate_run → evaluate_decision` | `$run/outcome_d1.json`、`$run/eval.json` |
| 4. 固化与回放 | `build-evidence-pack → build_evidence_pack → validate_run_manifest / evaluate_decision / _write_frozen`，`replay-evidence-pack → replay_evidence_pack` | `$pack/evidence_pack.json`、`evidence_pack.sha256`、`samples/<sample_id>/{run_manifest,decision,outcome_d1,evaluation}.json`、`replay_report.json` |
| 5. 自动归档经验 | `smcub loop → run_agent_loop → capture_run → build_outcome → evaluate_decision → collect_offline_case → save_memory_record → append_ledger_event → register_candidate` | `case_record.json`、`memory.md`、`evolution_ledger.jsonl`、`proposed_challenger_rule.json`、`rule_registry.json`、`loop_report.md`、`trace.jsonl` |
| 6. 登记候选 | `smcub register-candidate → register_candidate → sync_registry_candidate_to_workspace → Workspace.set_rule_state` | toy `registry.json`，SQLite `rule_state` 中一行 `promotion_recommended`，JSON `champions={}`。无人工确认或空确认备注的实测见下一节 |

## 4. 任务状态模型

| 核查项 | 已有实现及实测 | 缺失或边界 |
| --- | --- | --- |
| 运行标识 | `manifest.run_id`、`decision.run_id`、`envelope.run_id` 对应运行目录名。同根目录同决策时间再运行，生成 `20260601_153100-after-close-2`。`self-evolve` 的 `loop_id` 带随机后缀，恢复复用原 ID | capture ID 在输出根内防重，两个新根目录都产生了原 `20260601_153100-after-close`。跨根全局关联 ID 待补 |
| 状态 | Envelope 有 `completed / pending_review / blocked`，工具有 `succeeded / failed`。Pack 有评审状态，Replay 有 `verified / pending_review / blocked`。CSV loop 有检查点、已处理 ID 和恢复游标 | 通用捕获与回放任务没有共享的排队、执行中、取消及重启恢复状态表 |
| 失败原因 | 工具保存结束码、超时标记、stderr 路径、失败数与连续失败数。toy 子进程 `raise SystemExit(7)` 的 CLI 退出 0，产物为 `pending_review`、`failure_count=1`、`returncode=7`、`action_label=ERROR`。回放报告提供哈希和复算差异，CSV loop 记录阶段错误与失败案例 | 调用方要检查 Envelope 状态。子进程未能启动等异常缺少统一的结构化运行失败记录 |
| 时间与耗时 | `decision_time`、来源 `fetch_time / available_at`，每次工具调用的 `started_at / finished_at`。CSV loop 有 `created_at / updated_at` 和单调用的单调钟预算 | 运行与步骤缺少统一持久化耗时或高精度单调时钟指标。此次成功捕获的工具起止落在同一秒，表中耗时来自外部计时 |

失败子进程可用如下命令重现，重复 ID 则用第 1 节的 `capture-run` 对同一个 `trial` 目录再运行一次。

```bash
smcub capture-run --root "$trial" --mode after-close --sandbox \
  --decision-time '2026-06-01T15:32:00+08:00' --command 'toy_fail=python|-c|raise SystemExit(7)'
```

## 5. 失败复现与修复对照

| 检查 | 起点行为 | 修复后行为 |
| --- | --- | --- |
| 用独立 `--root` 跑 toy loop | 把相对展示路径传进 `build_outcome`，从进程工作目录错误查找 `decision.json`，退出 1 | 用实际路径读写、继续输出可移植相对路径，支持新输出目录。退出 0 并完成所有步骤 |
| toy manifest 时间戳混用有无偏移 | 比较时抛 `TypeError`，退出 1，无 JSON。非法数组/对象质量标记同样抛异常，`data_sources: null` 被接受 | CLI 退出 2，返回 `timezone_mismatch_fetch_time:toy_strategy` 和 `timezone_mismatch_decision_time:toy_strategy`，两类错误形状也返回明确原因。同一时刻的不同偏移及一致的旧式无偏移时间仍可比较 |
| 缺失 `data_quality_flag` 或有效时间晚于决策 | 退出 2，分别为 `missing_data_quality_flag:toy_strategy`、`future_leakage:toy_strategy` | 两项防线保持生效 |
| 证据包中的 toy `decision.json` 加一个空格 | 退出 2，`pending_review`，该路径在 `hash_mismatches` | 仍拒绝，产出 `replay_report.json`，`champion_mutated=false` |
| 20 样本的合格 toy 候选，缺人工确认或备注 | 无确认参数时只登记 `promotion_recommended`。有参数、无备注时退出 2。JSON `champions` 为空，SQLite 无 champion 行 | 两个门禁结果一致 |
| 全新开发安装 | `[dev]` 只声明 pytest，缺 YAML 和 Nginx 解析依赖，3 个部署测试失败 | `[dev]` 声明 PyYAML 与 crossplane。已校验安装包的 extra 元数据，并保留现有部署断言 |
| 本机 mock 返回配额 403 | 两次全量运行出现 `authentication`。独立 128 次探针记录 8 次读取响应体的 TCP reset，对应 8 次误分类 | mock 读取 POST 请求体后才结束连接。相同探针 128/128 为 `insufficient_quota`，新增长 POST 回归 |
| 洞察浏览器场景 | 后端 `holding_seconds` 被 UI 显示为「其他」。另一条测试仍点击旧「Edge 库」文案。两项客观失败 | 三个持仓时间字段有可读标签，测试检查值与 503 错误提示。导航测试通过当前的「优势线索」并验证选中状态 |

失败输入可以直接从第 1 节的 toy 产物复制生成。命令分别运行并读取退出码。

```bash
python -c 'import json,sys; p=json.load(open(sys.argv[1])); p["data_sources"][0]["available_at"]="2026-06-02T15:31:00"; print(json.dumps(p))' \
  "$run/run_manifest.json" > "$trial/mixed-zone.json"
python -c 'import json,sys; p=json.load(open(sys.argv[1])); del p["data_sources"][0]["data_quality_flag"]; print(json.dumps(p))' \
  "$run/run_manifest.json" > "$trial/missing-quality.json"
python -c 'import json,sys; p=json.load(open(sys.argv[1])); p["data_sources"][0]["available_at"]="2026-06-02T15:31:00+08:00"; print(json.dumps(p))' \
  "$run/run_manifest.json" > "$trial/future-source.json"
smcub validate-manifest "$trial/mixed-zone.json"
smcub validate-manifest "$trial/missing-quality.json"
smcub validate-manifest "$trial/future-source.json"

cp -R "$pack" "$trial/tamper"
printf ' ' >> "$trial/tamper/samples/20260601_153100-after-close/decision.json"
smcub replay-evidence-pack "$trial/tamper"

printf '%s\n' '{"rule_id":"lab01-toy-strong","family":"lab01-toy","metrics":{"sample_count":20,"false_alert_rate":0,"missed_opportunity_rate":0,"future_leakage_count":0,"risk_contract_violation_rate":0}}' > "$trial/eligible.json"
smcub register-candidate "$trial/registry.json" "$trial/eligible.json" --workspace-db "$trial/rules.sqlite"
smcub register-candidate "$trial/registry.json" "$trial/eligible.json" --workspace-db "$trial/rules.sqlite" --confirm-promote
```

五项修复与回归文件

1. `src/smartmoney_cub_harness/loop.py` 路径修复，`tests/test_loop_cli.py` 新增存在及新建输出根的回归。
2. `src/smartmoney_cub_harness/manifest.py` 校验形状及时间偏移，`tests/test_manifest.py` 覆盖 CLI 错误、跨偏移相等、旧输入和非法 JSON 字段。
3. `pyproject.toml`、`uv.lock`、`.github/workflows/ci.yml` 统一开发测试依赖，`tests/test_trader_deploy.py` 核对安装元数据。干净 `[dev]` 安装可直接跑部署测试。
4. `tests/test_provider_route_chain.py` 修复本机 HTTP fixture，扩展现有 403 用例，覆盖普通和长请求。
5. `gui/src/locales/insight.ts` 补持仓时间字段标签，重新构建发行包内 `src/smartmoney_cub_harness/workbench/web/`。 `e2e/insight-patterns.spec.ts` 回归证据值和失败确认，`e2e/workbench.spec.ts` 回归导航。打包前后安全关键词的 13 个上下文一致。

修复后针对性回归 243 通过，pytest 12.05 s，墙钟 12.84 s。

```bash
/usr/bin/time -p python -m pytest tests/test_loop_cli.py tests/test_manifest.py \
  tests/test_run_capture.py tests/test_run_envelope.py tests/test_evidence_pack.py \
  tests/test_registry.py tests/test_rule_library_closure.py tests/test_provider_route_chain.py \
  tests/test_trader_deploy.py -q --tb=short
```

## 6. 基线结论与项目现状

SmartMoney-Cub 可以把自己的成交、交易计划和复盘记录连起来。它先记下当时有哪些资料和可用时间，再用 D1/D3 的延迟结果做复盘。证据装包后可以重算并校验文件有没有被改过。得到的经验可以登记为候选规则，是否成为正式规则由人确认。市场与执行权限始终受 `READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE` 约束。

这个起点发布包版本为 1.1.0，包元数据标为 Alpha。本机复现了离线捕获、评估、回放、记忆、候选登记和 CSV 续跑，浏览器工作台及 Postgres 租户隔离也有新鲜测试证据。toy 样本用于复盘流程验证，真实行情、外部模型服务和托管生产环境未参加本次实验。

以下第 7 至 9 节记录从 `e7ee07e5fd18d47a17330d221a84c56a274a5e98` 开始的第二轮实验。第 1 至 6 节保留原始基线，包括当时的权限声明、缺口与测试统计。第二轮的日志、键对、数据库、MycEvo checkout 和浏览器截图都保存在本地忽略目录。

## 7. MycEvo Lab 01 基线

真实 checkout 来自 `myc0576/MycEvo`，版本 `0.2.0rc1`，实测提交 `eb95617ee4488ec8739545b4e1947c1ea6ecc406`。测试使用独立 Python 3.12.14 venv、临时 MycEvo 用户目录和临时工作区。[MycEvo 源码快照](https://github.com/myc0576/MycEvo/tree/eb95617ee4488ec8739545b4e1947c1ea6ecc406)

```bash
lab="$PWD/tmp/lab01"
git clone https://github.com/myc0576/MycEvo "$lab/mycevo"
git -C "$lab/mycevo" switch --detach eb95617ee4488ec8739545b4e1947c1ea6ecc406
python3 -m venv "$lab/mycevo-venv"
"$lab/mycevo-venv/bin/python" -m pip install -e "$lab/mycevo" pytest jsonschema
export MYCEVO_USER_ROOT="$lab/mycevo-user"
evo="$lab/mycevo-venv/bin/mycevo"
workspace="$lab/mycevo-baseline-workspace"

"$evo" --root "$workspace" init --json
"$evo" --root "$workspace" demo --json
"$evo" --root "$workspace" doctor --json
"$evo" --root "$workspace" status --json
"$evo" --root "$workspace" provenance
"$evo" --root "$workspace" mcp install codex --dry-run
(cd "$lab/mycevo" && "$lab/mycevo-venv/bin/python" -m pytest -q)

"$evo" --root "$workspace" evolve apply --workflow-id lab01-toy \
  --champion-score 0.8 --candidate-score 0.81
"$evo" --root "$workspace" evolve promote --workflow-id lab01-toy
```

| 命令 | 退出码 | 墙钟 | 产物及状态 |
| --- | ---: | ---: | --- |
| `init --json` | 0 | 5.421 s | 创建用户配置、工作区配置和种子目录 |
| `demo --json` | 0 | 0.684 s | task → intake → candidate writeback → validation → closeout → recall。候选 `pending validation`，recall 1 条，`promotion_performed=false` |
| `doctor --json` | 0 | 0.961 s | 工作区、引擎、Python 包、FastMCP 和 MCP 入口等 7 项检查全部通过 |
| `status --json` | 0 | 0.511 s | `workspace_configured=true`。新工作区的 compatibility lock 和 engine version 为 null |
| `provenance` | 0 | 0.426 s | 新增 `.mycevo/runs/<run_id>`，空参数场景下 `artifact_count=0` |
| `mcp install codex --dry-run` | 0 | 0.289 s | `status=dry_run`，仅预览 Codex 配置 |
| `pytest -q` | 0 | 24.614 s | 447 通过、3 跳过。pytest 计时 23.40 s |
| `evolve apply` | 1 | 0.262 s | 改进 0.01 低于 0.05，留出测试未通过。状态 `reverted`，`apply_allowed=false`，`champion_preserved=true` |
| `evolve promote` | 2 | 0.339 s | `human_confirmation_required` |

| 链路 | MycEvo 代码位置与状态 |
| --- | --- |
| 初始化与诊断 | `src/mycevo/cli.py:main, init_command, doctor_command, status_command` → `core.py:resolve_paths` → `services.py:init_workspace, doctor, status` |
| Demo 与回忆 | `services.py:run_demo` → `registry/knowledge.yaml` → `examples/demo-paper/{validation,closeout,recall}.json`。工作区的原生候选状态为 `pending validation`。真实 recall 入口走 `scripts/self_evolution_loop.py:recall` |
| 溯源 | `cli.py:dispatch` → `services.py:record_provenance` → `provenance.py:record_run`。每次运行独立投递 `run.json`、`artifact_manifest.json` 与 `decision_record.json` |
| 晋级门禁 | `cli.py:dispatch` → `evolution.py:evaluate_guard`。候选通过分数和留出测试后可进入实验，正式晋级仍需要人工决策 |
| MCP 配置 | `cli.py:dispatch` → `mcp_installer.py:install`，实测使用 dry-run |

## 8. 四项修复与验证

### 8.1 统一任务和运行身份

`src/smartmoney_cub_harness/task_ledger.py` 统一六个入口的任务数据。任务和步骤均保存状态、起止单调钟、耗时以及结构化失败原因。每次调用有独立 `task_id`。逻辑运行的 `execution_id` 串起 manifest、decision、envelope、证据样本和 loop。证据包有独立执行身份，回放复用它。CSV 续跑复用逻辑执行身份并沿用已完成案例，案例 manifest 还有各自的 ID 和 `parent_execution_id`。

默认账本路径为 `<root>/state/tasks.sqlite3`。capture 和 loop 使用 `--root`，evaluate 从运行目录推导根目录，build 和 replay 使用证据包的父目录，self-evolve 使用 `--state-root`。六条入口均可使用 `--task-root` 汇入同一账本。

```bash
smcub list-tasks --root "$trial"
smcub list-tasks --root "$trial" --status blocked
smcub show-task "$task_id" --root "$trial"
```

实测两个不同输出根使用相同决策时间，目录名同为 `20260601_153100-after-close`，UUID 分别为 `2af763fa-c45f-43a7-a5e1-5431a96ab394`、`f5f161fb-cb54-4a3a-98c5-aef3091454a0`。二者各自评估为 `useful_alert`，回放的样本身份与原始 manifest 一致。启动缺失、超时和非零退出测试得到 `ENOENT`、`TimeoutExpired` 和退出 7，逐步保留 stderr 引用。POSIX 进程异常退出测试保留案例检查点，将任务和步骤标记为失败，实际结束时刻未知时保留空值。CSV 通过原有 `--resume <loop_id>` 继续，其他入口按检查点和失败原因重新执行。

### 8.2 证据包签发与信任

`src/smartmoney_cub_harness/evidence_signing.py` 使用 Ed25519 签发 `evidence_pack.sig.json`。签名覆盖规范化 manifest、总 SHA-256、签名者字段及 manifest 中的全部样本哈希。公钥的 DER SubjectPublicKeyInfo SHA-256 同时作为 `key_id` 和指纹。私钥由本地调用方保管，`keygen` 在 POSIX 上创建权限为 `0600` 的私钥文件。`[signing]` 提供可选加密依赖，基本离线安装可继续构建及回放无签名证据。

```bash
smcub keygen --private-key "$trial/keys/lab.key" --public-key "$trial/keys/lab.pub"
smcub build-evidence-pack "$pack" --sample "$run" \
  --rule-candidate examples/toy_strategy/sample_rule_candidate.json \
  --signing-key "$trial/keys/lab.key" --signer "Lab 01"
smcub replay-evidence-pack "$pack" --trusted-key "$trial/keys/lab.pub" --require-signature
```

两条 toy 样本的干净 wheel 实测签发 0.443 s、受信回放 0.315 s。回放的 `signature_status=verified`，SHA-256 与重算均通过，样本计数 2，误报率、漏报率、未来泄漏数、风险契约违规率均为 0。受信公钥也可通过 `--trusted-keys-dir` 提供。

| 负面场景 | 回放退出码 | 签名与完整性结果 |
| --- | ---: | --- |
| 样本字节变化 | 2 | 原清单签名仍可验，文件哈希不匹配使证据进入 `pending_review` |
| 签名字节变化 | 2 | `invalid_signature` |
| 公钥未受信任 | 2 | `untrusted_key` |
| 强制签名时包未签发 | 2 | `unsigned`，原因 `signature_required` |

所有拒绝场景均为 `champion_mutated=false`。回归另覆盖删除已签清单的签名文件、重新封条后声明其他签名者，以及尝试信任包内公钥。

### 8.3 进程隔离

`src/smartmoney_cub_harness/process_isolation.py` 用固定环境白名单启动子进程，以 `resource.setrlimit` 限制 CPU、单文件大小、文件描述符和 core dump。macOS 使用 `sandbox-exec` 拒绝网络和敏感目录读取，写入限定在运行目录的 `work/`。Linux 探测 `bwrap`，使用网络命名空间、只读绑定及 socket 系统调用过滤补齐文件和网络约束，并按探针结果报告实际等级。`unshare` 单独可用时按未验证处理。

macOS 26.6.2 arm64 的真实捕获测试使用一个可达的本机监听端口、目录外写入目标和合成 `.ssh` 文件。三项尝试都被内核拒绝，`errno=1`（`EPERM`）。broker、LLM、云凭据、SSH agent 和代理的五类环境变量均未传入。允许目录写入成功，子进程实测 CPU 为 10 s、文件上限为 8 MiB、文件描述符上限为 128。Envelope 上报 `enforcement_mode=os_sandbox`、`permission_scope_verified=true`，证据含 profile 摘要与 SHA-256。回归另强制验证无可用后端时的 `declarative` 和 `false`。内核拦截的实测平台为 macOS。

### 8.4 MycEvo 候选桥接

`src/smartmoney_cub_harness/mycevo_bridge.py` 先重放证据，再按已核定哈希读取同一条规则。L0 写 JSON 候选、证据和 MycEvo 格式的溯源记录。L1 使用 `[mycevo]` extra 读写已初始化工作区的 `registry/knowledge.yaml`，同时在 `.mycevo/runs/` 写溯源产物。候选保留安全声明、执行 UUID、签名状态、公钥指纹和样本统计，状态固定为 `pending validation`，`promotion_performed=false`。相同证据的重复导出复用产物及候选条目。

```bash
smcub export-mycevo-candidate "$pack" --output-dir "$trial/candidate" \
  --trusted-key "$trial/keys/lab.pub" --require-signature
smcub export-mycevo-candidate "$pack" --mycevo-workspace "$workspace" \
  --trusted-key "$trial/keys/lab.pub" --require-signature
MYCEVO_LAB01_CLI="$evo" python -m pytest tests/test_mycevo_bridge.py -q
```

独立联调共 4 通过，pytest 3.83 s，墙钟 4.41 s。真实 MycEvo 用例耗时 2.55 s，先执行 `registry validate`，再用 `recall` 找到已导入的 pending candidate，并用原生 `provenance` 对候选和证据重新计算 2 条哈希。尝试未经批准晋级仍退出 2。

## 9. 评分与晋级只读核查

| 源码 | 当前计算与规则 |
| --- | --- |
| `src/smartmoney_cub_harness/outcome.py:108`、`:126` | D1/D3 以决策日加 1/3 个自然日为目标，取首个达到目标的后续可用日，数据不足时用最后一个后续日。收益为 `round((exit_close / entry_close - 1) * 100, 2)`，最大不利变动为 `round((min_low / entry_close - 1) * 100, 2)`，最低价取决策日之后至退出日（含）。形态标记取退出日 fixture 字段。 |
| `src/smartmoney_cub_harness/evaluator.py:8`、`:15` | 收益键按 D1 → D3 → 通用收益读取，缺失为 0。SILENT 且形态命中、收益 ≥3% 时记一次漏报。ERROR 返回 `not_evaluated`。其余观察若安全声明或所需字段缺失，记一次风险契约违规并标为 `invalid`。其余观察在收益 <0 且最大不利变动 ≤−3% 时记一次误报，其余为 `useful_alert`。 |
| `src/smartmoney_cub_harness/registry.py:33`、`:48` | 样本 ≥20、误报率 ≤0.20、漏报率 ≤0.25、泄漏数和违规率均为 0。候选的证据失败数 >0 或评审状态 `blocked/pending_review` 也会阻塞。通过后可推荐，冠军变更要求显式确认。 |
| `src/smartmoney_cub_harness/self_evolve.py:223`、`:284`、`:307`、`:331`、`:866` | 聚合以评估条数为分母，按 grade 计算误报、漏报，按风险评分位计算违规率，三率四舍五入到 4 位。泄漏计数基于含 `future_leakage` 的失败标签。复盘质量等权平均 thesis（≥10 字符）、风险字段完整性、数据质量（1 或 0.5）和可复现性，四舍五入到 3 位。候选用 registry 门槛形成 `blocked_challenger` 或 `promotion_recommended`，人工晋级路径重新检查门槛。 |

前三个文件与起始提交逐字节一致，`self_evolve.py` 的评分、指标聚合、候选门槛及人工确认函数通过 AST 比对。

## 10. 提交前门禁

| 门禁 | 命令与结果 |
| --- | --- |
| 差异、语法、锁文件 | `git diff --check`、`git diff --cached --check`、Python `compileall` 和 `uv lock --check` 退出 0。旧版及真实隔离 envelope、签名和无签名 pack 均通过 JSON Schema 检查。 |
| 全量 Python 与 Doctor | `MYCEVO_LAB01_CLI="$evo" PYTEST_ADDOPTS=-rs python tmp/lab01/with_pg.py ./scripts/dev-env.sh verify`，启用临时 PostgreSQL 16.2 和真实 MycEvo 联调。1163 通过、5 跳过，pytest 111.12 s，墙钟 117.25 s。Doctor 为 `ok`、`network_required=false`、`execution_integrations=disabled`，安全声明为 `READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE`。 |
| Chromium 与视觉 | `CI=1 ./scripts/dev-env.sh test e2e` 35 通过，墙钟 57.46 s。`./scripts/visual-check.sh 18531` 25/25，0 横向溢出、0 控制台错误，`artifacts/visual/report.json` 的 `summary.failed=[]`。TypeScript `tsc --noEmit` 退出 0。 |
| 打包与离线安装 | `./scripts/dev-env.sh build package` 生成 1.1.0 wheel 和 sdist，墙钟 17.29 s。使用新建 venv 从本地 wheelhouse 以 `--no-index` 分别安装核心包与 `[signing,mycevo]`，两套 `pip check` 均通过。离线 smoke 总耗时 30.54 s。另原样抽取并执行了 CI 的 wheel 步骤，37.56 s 退出 0，覆盖 Doctor、捕获、签发、验签与候选导出。 |
| MycEvo 真实联调 | 独立 MycEvo 套件 447 通过、3 跳过，桥接套件 4 通过。回忆、2 条工件哈希和人工晋级门禁均由该 checkout 的原生命令核对。 |

Python 门禁的 5 个跳过来自 1 个外部 TypeSafe/Jev 调用和 4 个真实行情调用，均为显式 opt-in。打包仍会显示 setuptools 的现有 license 元数据弃用提示。第二轮的工作树日志位于 `tmp/lab01/hardening/`，交付提交可用 `git log -1 --format=%H -- artifacts/lab01-agent-harness-baseline.md` 查询。

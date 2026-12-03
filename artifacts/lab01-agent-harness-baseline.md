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

仍待实现或验证的能力

- 通用任务级运行标识、状态、失败原因与计时，以及 capture/replay 的统一恢复机制。CSV loop 已有自己的本地检查点。
- 证据包的身份签名与外部验证信任链。现有 SHA-256 封条用于本地字节一致性。
- 外部命令的进程级权限隔离。Envelope 将权限记录为 `declarative` 和 `verified=false`，依赖调用环境落实进程限制。
- MycEvo 经验 Demo 和对接在本工作树中尚无可运行入口。

报告沿用 `artifacts/` 中的工程记录位置。测试、浏览器截图、数据库与 toy 运行日志均为本地生成物。交付核对使用 `git diff --check`、上述门禁输出以及提交后的文件清单。

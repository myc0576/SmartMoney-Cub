from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from smartmoney_cub_harness.schemas import SAFETY_DECLARATION

# The agent skill lets a coding agent drive the local review harness without
# touching the database, the credentials, or the attachments directly. The skill
# only calls the stable JSON CLI.

SKILL_NAME = "smartmoney-cub"
SKILL_DIR_NAME = "smartmoney-cub"

TARGET_DIRS: dict[str, tuple[str, ...]] = {
    "codex": (".codex", "skills"),
    "claude": (".claude", "skills"),
    "deepseek-harness": (".deepseek", "skills"),
}

SKILL_BODY = r'''---
name: smartmoney-cub
description: >
  Review trades and broker exports locally. Use for journal and discipline review,
  episode attribution, offline strategy evaluation, evidence replay, and
  preparing challenger rules for human review.
---

# SmartMoney-Cub review harness

Use the stable `smcub` JSON CLI for every harness operation. Report review
evidence and sample sizes. Keep market access and execution read-only.

Every response and artifact must carry `READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE`.

## Rules

- Never place, modify, or cancel orders, connect to a broker, modify an account,
  pick stocks, or give financial advice.
- Never open SQLite databases, credential files, private keys, or raw attachment
  directories. Pass user-authorized paths to the CLI and use its JSON results.
- Keep original screenshots, PDFs, CSVs, and unredacted evidence packs local.
  Never bypass redaction or send private journal data to an external service.
- Report ledger blockers, input errors, and unsupported metrics before giving a
  conclusion. Use decision-time inputs with `available_at <= decision_time`.
  Include invalidation, time stop, give-up conditions, data source, availability,
  and quality with every non-silent observation.
- Prepare challengers for review. Leave champion changes and signed approvals to
  the human operator, with explicit confirmation for each transition.

The paths and IDs below are examples. Use the user's approved local inputs and
the actual IDs returned by the CLI. Stop and report a failed safety or
validation check before continuing the dependent workflow.

## Review the journal

```sh
smcub store status --json
smcub import file statement.csv --json
smcub import commit "$extraction_id" --json
smcub workspace summary
smcub workspace list-cases --action AVOID
smcub workspace show-case "$case_id"
```

Check store health first. For a new file, show the staged extraction's rows and
confidence to the user. Commit fills only after the user confirms the rows. If
`ledger_status` is `needs_review`, list `blocking_issues` and pause conclusions.
Use workspace summaries and case details to review existing cases.

## Attribute fills and simulate a strategy

```sh
smcub analyze-episodes journal.json
smcub analyze-style journal.json
smcub backtest-v2 simulation.json
```

Use a local JSON object with `fills`. Review episode IDs, FIFO PnL, and fill
issues before adding episode-keyed `evidence` for benchmark, entry, NAV, and
holding-path attribution. Set `observation_asof` for retrospective evidence.
For style fitting, supply point-in-time history and label availability. Report
fold support and held-out errors before proposing a candidate. Backtest with a
v2 DSL `strategy`, ordered point-in-time `bars`, and `initial_cash`. Report
next-open fills, fees, slippage, and sellability constraints in the simulation.

## Evaluate a run and replay signed evidence

```sh
smcub build-outcome --version v2 run --horizon d3 --price-source market.json
smcub evaluate-run --version v2 run --horizon d3
smcub keygen --private-key local/signer.key --public-key local/signer.pub
smcub build-evidence-pack --pack-version v2 pack --sample run \
  --rule-candidate candidate.json --horizon d3 --signing-key local/signer.key --task-root .
smcub replay-evidence-pack pack --trusted-key local/signer.pub --require-signature --task-root .
```

Use an existing run with a decision and manifest, a frozen market slice, and an
optional synchronized `--benchmark-source`. Keep the horizon consistent. Report
outcome quality, missing evidence, and calibration support, including any sample
limits. Use the optional signing extra and an authorized local signer. Run key
generation only to provision a new key pair. For replay, use the public key
pinned by the operator and require verified evidence and a verified signature.
Scientific preview evidence alone grants no promotion authority.

## Inspect the task ledger

```sh
smcub list-tasks --root . --limit 20
smcub show-task "$task_id" --root .
```

Match `--root` to the tracked command's task root. Use `--status` to filter the
list. Check steps and the recovery checkpoint before retrying a failed task.

## Evolve a challenger and review governance

```sh
smcub rsi run local/dev.sqlite3 dev.json --max-steps 1
smcub rsi resume local/dev.sqlite3 dev.json
smcub promotion-authority --root local register candidate.json
smcub promotion-authority --root local status "$scope" "$family"
smcub holdout --root local reserve reservation.json
smcub holdout --root local query "$reservation_id"
smcub promotion-authority --root local evaluate evaluation.json
smcub shadow --root local --trust-policy trust.json start session.json
smcub shadow --root local --trust-policy trust.json observe "$session_id" observation.json
smcub shadow --root local --trust-policy trust.json status "$session_id"
```

- Evolve only on Dev data. Use a fixed baseline, a frozen input with `seed`,
  `baseline`, `data`, and a bounded `plan`, and the same journal when resuming.
- Register the immutable candidate and use the Authority's returned hash to bind
  the reservation and evidence. Preregister the window, lineage, candidate, and
  pass criteria using `reserve` or `lock-forward` for a future window. The
  independent verifier records `begin-read` before its one sealed access, then a
  coarse `verdict` of `pass`, `fail`, or `inconclusive`. Never read sealed data,
  retry a consumed read, or claim isolation on the verifier's behalf.
- Record the evaluation with the candidate and incumbent hashes, reservation,
  verified pack digest, dataset lineage, trust-policy hash, gate version, and
  paired metrics. Use a verifier-signed session spec to start Shadow. Once the
  operator approves activation, record paired observations silently. Report
  readiness only from the JSON status and keep the decision with the operator.

The operator alone runs the following commands after explicit confirmation.
Bootstrap requires a vacant champion family. Each Shadow transition requires a
current signed approval artifact and the pinned trust policy.

```sh
smcub promotion-authority --root local bootstrap bootstrap.json --confirm
smcub shadow --root local --trust-policy trust.json approve "$session_id" approval.json --confirm
smcub shadow --root local --trust-policy trust.json cutover "$session_id" cutover.json --confirm
smcub shadow --root local --trust-policy trust.json rollback "$session_id" rollback.json --confirm
```

## Export a redacted candidate for MycEvo review

```sh
smcub export-mycevo-candidate pack --redacted-v2 --trusted-key local/signer.pub \
  --allow-dest authorized --output-dir authorized/candidate
```

First obtain approval for the destination. Use only the redacted v2 export with
a verified signed pack and an authorized root. For authorized MycEvo workspace
registration, use `--mycevo-workspace` in place of `--output-dir`. A successful
export is `pending validation` with `promotion_performed=false`.
'''


def target_directory(target: str, *, home: Path | None = None) -> Path:
    """Resolve the install directory for a host, or accept an explicit path."""
    if target in TARGET_DIRS:
        base = (home or Path.home()).joinpath(*TARGET_DIRS[target])
        return base / SKILL_DIR_NAME
    return Path(target).expanduser()


def install_skill(
    *,
    target: str = "codex",
    force: bool = False,
    home: Path | None = None,
) -> dict[str, Any]:
    destination = target_directory(target, home=home)
    skill_file = destination / "SKILL.md"
    if skill_file.exists() and not force:
        return {
            "status": "exists",
            "destination": str(destination),
            "error": "skill already installed; pass --force to overwrite",
            "safety": SAFETY_DECLARATION,
        }
    destination.mkdir(parents=True, exist_ok=True)
    skill_file.write_text(SKILL_BODY, encoding="utf-8")
    return {
        "status": "ok",
        "target": target,
        "destination": str(destination),
        "files": ["SKILL.md"],
        "safety": SAFETY_DECLARATION,
    }


def uninstall_skill(*, target: str = "codex", home: Path | None = None) -> dict[str, Any]:
    destination = target_directory(target, home=home)
    if not destination.is_dir():
        return {"status": "absent", "destination": str(destination), "safety": SAFETY_DECLARATION}
    shutil.rmtree(destination)
    return {"status": "ok", "destination": str(destination), "safety": SAFETY_DECLARATION}


def skill_text() -> str:
    return SKILL_BODY


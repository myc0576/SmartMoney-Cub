# Offline RSI and promotion governance

Safety declaration: `READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE`.

The local workflow connects [episode attribution and PIT style analysis](phase2-analysis.md)
to RSI evolution, sealed Holdout verification, signed Shadow review and a
versioned champion pointer. Market data and account ingestion remain read-only.
Install the `signing` extra for Ed25519 and the `mycevo` extra for MycEvo workspace
registration. The core runs offline with zero required third-party dependencies.

## Evolve a Dev candidate and preregister Holdout

```sh
smcub rsi run runtime/rsi.sqlite3 dev.json --max-steps 1
smcub rsi resume runtime/rsi.sqlite3 dev.json
smcub holdout --root runtime reserve reservation.json
smcub holdout --root runtime query toy-holdout
smcub holdout --root runtime begin-read toy-holdout
smcub holdout --root runtime verdict toy-holdout verdict.json
```

- Rebuild episodes from fills and fit the point-in-time style model before compiling
  its candidate stump with `compile_stump_to_dsl_v2`. Use the compiled DSL as
  `seed` and a frozen v2 strategy as `baseline` in `dev.json`.
- The Dev input also carries `data: {"split_id": "toy-dev", "partition": "dev",
  "rows": [...]}` and `plan` with `rng_seed`, `max_evaluations` and
  `deadline_monotonic_s`. Compute the deadline once on the running machine
  using `time.monotonic() + seconds`. Optional `thresholds` and `costs`
  override the defaults. Resume with the original input and journal. The saved
  wall deadline also bounds resumed runs. Interrupted attempts consume budget.
- RSI scores a shared opportunity clock over purged forward blocks. Signals,
  abstentions, unfilled attempts and censored positions stay aligned with the
  baseline. Risk and holding limits, coverage, active blocks, execution
  completeness and duplicate fingerprints gate eligibility.
- A reservation binds `reservation_id`, `scope`, `data_lineage`,
  `window_start`, `window_end`, `canonical_event_ids`, `candidate_hashes`,
  `gate_version`, `baseline_ref`, `primary_metric` and `min_effect`.
  Use `lock-forward` with the same fields for a future window. SQLite rejects
  overlaps by window and event membership within the scope and lineage.
- The trusted verifier only sets `has_independent_read_isolation: true` when an
  independent read boundary actually exists. It commits `begin-read` before
  opening the sealed data. The one read attempt remains consumed on failure.
  The verifier records the fixed coarse verdict in a JSON object with
  `verdict` set to `pass`, `fail` or `inconclusive` and optional
  `blocker_codes`. Dev evolution cannot consume Holdout rows.

## Register evidence and enter Shadow

```sh
smcub promotion-authority --root runtime register candidate.json
smcub promotion-authority --root runtime evaluate evaluation.json
smcub promotion-authority --root runtime status toy-scope toy-family
smcub shadow --root runtime --trust-policy trust.json start session.json
smcub promotion-authority --root runtime approve toy-session approve.json --trust-policy trust.json --confirm
smcub shadow --root runtime --trust-policy trust.json observe toy-session observation.json
smcub shadow --root runtime --trust-policy trust.json status toy-session
```

Registration accepts `{"payload": {…}, "parent_hash": "…"}`, with an optional
parent for a baseline. Use the Authority's returned `candidate_hash` for the
reservation and signed artifacts. RSI uses its own lineage hash for the Dev journal.
An evaluation binds the candidate, `incumbent_hash`, `gate_version`,
`dataset_lineage`, `pack_digest`, `trust_policy` hash, `reservation_id` and
`metrics`. Use passing paired Holdout metrics including `paired_ci_lower`
and the preregistered `min_effect` for signed cutover.

For a vacant family, the operator can assign an evaluated baseline with
`promotion-authority --root runtime bootstrap bootstrap.json --confirm`.
Include candidate and evidence bindings plus `scope`, `family`, `actor`,
`note`, `operation_id`, `expires_at`, `incumbent_hash: null` and
`expected_version: 0`. A scope with a champion already assigned requires the
signed Shadow path for CLI replacements.

Provision `trust.json` locally with a `keys` array of `TrustedKeyEntry` fields
including the pinned Ed25519 key ID and public PEM, role, status, validity dates,
and scope. Build each signed artifact using `ShadowSpec.approval_context` and
`sign_promotion_artifact`. Keep private keys in the signer's local environment.
The verifier signs the `verify` stage for `session.json`, which contains
`spec` (the `ShadowSpec` fields including its nested window) and `artifact`.
An approver signs `approve_shadow` with the current Shadow session version.
The `shadow approve` command provides the same transition.

Each `observe` input is one `ShadowObservation` with the canonical event ID,
trading day, both internal actions and net metrics, and the hard violation and
drift flags. Shadow records paired observations for review without emitting
market actions. It becomes eligible only after reaching both the minimum
trading days and minimum aligned events, meeting the net-delta floor, and
staying free of hard violations and drift.

## Confirm cutover, roll back, and export

```sh
smcub shadow --root runtime --trust-policy trust.json cutover toy-session cutover.json --confirm
smcub promotion-authority --root runtime rollback toy-session rollback.json --trust-policy trust.json --confirm
smcub export-mycevo-candidate runtime/pack --redacted-v2 --trusted-key verifier.pub \
  --allow-dest authorized --output-dir authorized/candidate
```

Sign a fresh `cutover` or `rollback` approval with the approver key and current
Shadow version. The authority checks the champion hash and version under the
same SQLite write transaction that saves the Shadow transition, champion pointer,
approval, promotion event and outbox record. A stale compare-and-swap or a failed
write aborts the whole transaction. Rollback is a separate signed decision that
returns to the recorded incumbent and advances the champion version. The
`shadow rollback` alias uses the same path.

Redacted v2 export verifies signatures and replays evidence locally. It
requires the destination to sit within at least one explicitly authorized
`--allow-dest` directory. Use `--mycevo-workspace` for optional workspace
registration. The export emits allowlisted aggregate metrics and provenance
digests, suppresses small cells and publishes a pending review candidate with
`promotion_performed: false`. The default export command retains its v1
interface.

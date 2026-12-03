# Offline episode analysis and strategy simulation

The commands read local JSON and print results carrying
`READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE`.

```sh
smcub analyze-episodes review.json
smcub analyze-style review.json
smcub backtest-v2 simulation.json
```

## Journal review input

Both analysis commands accept an object with a `fills` array of journal rows
in the existing fill-ledger format. Exact quantity, price and fee strings are
accepted. Include currency, account and instrument identity, precise
execution timestamps and declared fees wherever available. Optional
`market` provides the default market, and `allow_shorts` enables explicit
`SELL_OPEN` and `BUY_CLOSE` rows. A fill can declare `left_truncated`,
`corporate_action_flag` or `adjustment_basis`.

A position episode continues until recorded inventory returns to zero. Partial
realizations appear once in FIFO matches. An open episode's booked PnL covers
realized matches only. Decimal amounts in serialized position episodes are
strings. `total_fees` covers recorded fills, and `realized_fees` covers
matched quantities. Fee estimates and missing values limit actual-net results.
Truncated or corporate-action-flagged lifecycles stay visible for audit.

Run `analyze-episodes` with fills alone to get episode IDs and a capability
matrix. Optional `evidence` is keyed by those IDs. Supply a timezone-aware
`observation_asof` at the input root for retrospective market slices and
risk-set observations.

| Evidence key | Shape |
|---|---|
| `benchmark` | Phase 1 benchmark object with `instrument_id`, `currency`, `adjustment_basis` and two PIT price marks named `entry` and `exit`. Their end times match the episode boundaries. |
| `entry_references` | Object keyed by entry fill ID. Each has `method`, `session_id`, `session_open_at`, `session_close_at` and a PIT price `mark`. Use `session_open` or `vwap`. VWAP also declares `window_declared_at`, `window_start_at` and `window_end_at`. Entry-time comparisons use references available by that fill. |
| `nav` | NAV with `account_id`, `currency`, `at`, `available_at`, `nav`, `complete_holdings`, `holdings_volatility_pct` keyed by instrument, and `entry_volatility_pct`. It must be available strictly before the first fill. |
| `holding_path` | PIT OHLC rows with currency. Complete minute coverage resolves the MFE within the exposure window. An optional `market_calendar` in Phase 1 calendar format establishes gaps when the market is closed. Partial paths yield an observed lower bound. |
| `post_exit_mark` | PIT price mark at the fixed post-exit time, 24 hours after final close by default. The Python API accepts a preset alternative window. |
| `adjustment_events` | Optional audit events with `at`, `available_at`, `kind` (`exposure_mark` or `non_execution_fee`) and one of `signed_notional_change` or `fee`. See booked FIFO PnL separately. |

A price mark adds `price` to a Phase 1 PIT row. Instrument marks carry
`currency`. All PIT rows carry the 13 provenance fields validated by
`outcome_v2.validate_pit_row`.

Optional root-level `risk_set` rows declare `episode_id`, `at`,
`available_at`, directional `marked_net_pnl` and boolean `realized`. Each
account snapshot covers every known exposure still at risk at that instant,
including holdings that remain open. A realization matches a recorded exit.
Without these snapshots the disposition report gives closed holding-duration
statistics. The other behavior statistics describe associations. Post-loss
sizing compares the first entry after the latest realized loss with the
median initial amount of earlier closed episodes in the same account and currency.

## Style

Per-episode `history` and optional `benchmark_history` carry ordered PIT
sessions. Identify the latter with `benchmark_instrument`. Pass `entry_asof`
when the decision preceded the first fill. The RSI and ATR percentage
features use the same ordered history prefix as the v2 simulator. Compare
candidate runs on that same frozen history. Complete `holding_path` and its
`observation_asof` support descriptive drawdown.

To include a sample in fitting, supply `label_window.label_available_at` and
all applicable label endpoints for horizon, MAE/MFE, post-exit comparison,
earliest fill and first sellability. Supply a preregistered `block_id` for
paired validation, or use the default calendar month of the decision. Folds
train only on earlier samples whose complete label intervals survive purging.
The report exposes each fold's training IDs, thresholds, support and held-out
errors. A candidate requires positive paired error improvement, enough
independent blocks and stable feature and direction across folds.

## Strategy v2

The simulation object contains `strategy`, `bars`, and `initial_cash`,
with optional `fees_bps` and `slippage_bps`. The strategy uses the v1
indicator/rule/risk shape plus `schema: "smartmoney_cub_strategy_dsl.v2"`,
`version: 2` and `execution: {"fill": "next_open"}`. Use a percent or
absolute ATR-multiple stop. A comparison operand can reference an indicator
ID or declare a finite constant. For example, `{"lt": ["rsi", {"kind":
"constant", "value": 30}]}`. The `atr_pct` indicator expresses ATR as a
percentage of the same bar's close. The Python compiler
`compile_stump_to_dsl_v2` takes one supported `DecisionStump` and a v2
template that specifies the exit and risk rules.

Bars are ordered Phase 1 PIT OHLCV rows. Use a common `session_id` for bars
within one session. `first_sellable_at`, `entry_tradable` and
`exit_tradable` are optional per-bar execution constraints. CN-A entries
cannot exit on their entry date. Stops and sizes are frozen on the signal bar,
and a blocked barrier exits at the next eligible observed open. Simulated
trades expose the signal and sellability times and whether a barrier latched.

"""Versioned offline strategy DSL with typed constants and mandatory risk."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from typing import Any, Mapping, Sequence

from smartmoney_cub_harness.schemas import SAFETY_DECLARATION
from smartmoney_cub_harness.stats import _finite
from smartmoney_cub_harness.trader.backtest import dsl

DSL_SCHEMA = "smartmoney_cub_strategy_dsl.v2"


@dataclass(frozen=True)
class Constant:
    value: float


@dataclass(frozen=True)
class ConditionV2:
    operator: str
    operands: tuple[dsl.Operand | Constant, ...]


@dataclass(frozen=True)
class StrategySpecV2:
    base: dsl.StrategySpec
    entry: tuple[ConditionV2, ...]
    exit: tuple[ConditionV2, ...]

    def to_dict(self) -> dict:
        payload = self.base.to_dict()
        payload.pop("fill")
        payload.update(schema=DSL_SCHEMA, version=2, execution={"fill": "next_open"}, safety=SAFETY_DECLARATION)
        for key, rule in (("entry", self.entry), ("exit", self.exit)):
            payload[key] = {"all": [
                {condition.operator: [
                    operand.indicator_id if isinstance(operand, dsl.Operand)
                    else {"kind": "constant", "value": operand.value}
                    for operand in condition.operands
                ]}
                for condition in rule
            ]}
        return payload


def validate_strategy_v2(payload: Mapping[str, Any]) -> StrategySpecV2:
    """Use the frozen v1 grammar for shared fields and validate v2 deltas."""
    root = dsl._as_mapping(payload, "strategy")
    allowed = tuple(key for key in dsl.TOP_LEVEL_KEYS if key != "fill")
    dsl._reject_unknown(root, (*allowed, "schema", "execution", "safety"), "")
    dsl._require_keys(root, (*dsl.REQUIRED_TOP_LEVEL_KEYS, "schema", "execution"), "strategy")
    if root["schema"] != DSL_SCHEMA or type(root["version"]) is not int or root["version"] != 2:
        raise dsl.StrategyError("schema", f"expected {DSL_SCHEMA} with version 2")
    if root.get("safety", SAFETY_DECLARATION) != SAFETY_DECLARATION:
        raise dsl.StrategyError("safety", "invalid safety declaration")
    if root["execution"] != {"fill": "next_open"}:
        raise dsl.StrategyError("execution.fill", "v2 requires next_open")
    if dsl._as_mapping(root["stop"], "stop").get("kind") == "none":
        raise dsl.StrategyError("stop.kind", "v2 requires a stop")
    indicators = root["indicators"]
    if not isinstance(indicators, (tuple, list)) or not indicators:
        raise dsl.StrategyError("indicators", "expected a non-empty list of indicators")
    indicators = [dict(dsl._as_mapping(indicator, f"indicators[{i}]")) for i, indicator in enumerate(indicators)]
    validation_indicators = [
        {**item, "kind": "atr"} if item.get("kind") == "atr_pct" else item for item in indicators
    ]
    if root["stop"].get("kind") == "atr_multiple" and not any(item.get("kind") == "atr" for item in indicators):
        raise dsl.StrategyError("stop.kind", "atr_multiple requires an absolute atr indicator")
    # Shared validation owns arity, indicator IDs, operator and rule structure.
    validation = {key: root[key] for key in allowed}
    validation.update(version=1, indicators=validation_indicators)
    literals: dict[tuple[str, int, str, int], Constant] = {}
    for side in ("entry", "exit"):
        rule = dsl._as_mapping(root[side], side)
        conditions = rule.get("all")
        if not isinstance(conditions, (list, tuple)):
            continue
        transformed = []
        for index, item in enumerate(conditions):
            condition = dsl._as_mapping(item, f"{side}.all[{index}]")
            transformed.append({})
            for operator, operands in condition.items():
                transformed[-1][operator] = operands
                if not isinstance(operands, (tuple, list)):
                    continue
                transformed[-1][operator] = list(operands)
                for position, operand in enumerate(operands):
                    if not isinstance(operand, Mapping):
                        continue
                    path = f"{side}.all[{index}].{operator}[{position}]"
                    if (set(operand) != {"kind", "value"} or operand["kind"] != "constant"
                            or not _finite(operand["value"])):
                        raise dsl.StrategyError(path, "expected a finite numeric constant")
                    literals[side, index, operator, position] = Constant(float(operand["value"]))
                    transformed[-1][operator][position] = indicators[0].get("id")
        validation[side] = {**rule, "all": transformed}
    try:
        base = dsl.validate_strategy(validation)
    except OverflowError as exc:
        raise dsl.StrategyError("strategy", "number exceeds supported range") from exc
    base = dsl.StrategySpec(
        version=2, name=base.name, universe=base.universe,
        indicators=tuple(dsl.IndicatorSpec(item.id, raw["kind"], item.source, item.period)
                         for item, raw in zip(base.indicators, indicators)),
        entry=base.entry, exit=base.exit, stop=base.stop, target=base.target, sizing=base.sizing,
        filters=base.filters,
    )

    def recover(side: str, rule: dsl.RuleSpec) -> tuple[ConditionV2, ...]:
        return tuple(
            ConditionV2(item.operator, tuple(literals.get((side, index, item.operator, pos), operand)
                                             for pos, operand in enumerate(item.operands)))
            for index, item in enumerate(rule.conditions)
        )

    return StrategySpecV2(base, recover("entry", base.entry), recover("exit", base.exit))


def load_strategy_v2(payload: Mapping[str, Any] | str | bytes) -> StrategySpecV2:
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload, parse_constant=dsl._reject_json_constant,
                                 object_pairs_hook=dsl._object_without_duplicates)
        except dsl.StrategyError:
            raise
        except ValueError as exc:
            raise dsl.StrategyError("strategy", f"invalid JSON: {exc}") from exc
    return validate_strategy_v2(payload)


def indicator_series_v2(indicators: Sequence[dsl.IndicatorSpec], bars: Sequence[Any]) -> dict[str, list[float]]:
    from smartmoney_cub_harness.trader.backtest.engine import _atr, _build_indicator_series

    result = _build_indicator_series([item for item in indicators if item.kind != "atr_pct"], bars)
    for item in indicators:
        if item.kind == "atr_pct":
            result[item.id] = [100 * atr / bar.close for atr, bar in zip(_atr(bars, item.period), bars)]
    return result


def rule_holds_v2(rule: Sequence[ConditionV2], series: Mapping[str, Sequence[float]], index: int) -> bool:
    return all(_condition_holds(condition, series, index) for condition in rule)


def _condition_holds(condition: ConditionV2, series: Mapping[str, Sequence[float]], index: int) -> bool:
    def values_at(at: int) -> tuple[float, ...]:
        return tuple(operand.value if isinstance(operand, Constant) else series[operand.indicator_id][at]
                     for operand in condition.operands)

    if index < 0:
        return False
    current = values_at(index)
    if not all(map(math.isfinite, current)):
        return False
    operator = condition.operator
    if operator == "is_true":
        return current[0] > 0
    left, right = current
    if operator == "gt":
        return left > right
    if operator == "lt":
        return left < right
    if operator == "gte":
        return left >= right
    if operator == "lte":
        return left <= right
    if index == 0:
        return False
    previous_left, previous_right = values_at(index - 1)
    if not all(map(math.isfinite, (previous_left, previous_right))):
        return False
    if operator == "crosses_above":
        return previous_left <= previous_right and left > right
    return previous_left >= previous_right and left < right


STUMP_INDICATORS = {
    "rsi_14": dsl.IndicatorSpec("rsi_14", "rsi", "close", 14),
    "atr_pct_14": dsl.IndicatorSpec("atr_pct_14", "atr_pct", "close", 14),
}


@dataclass(frozen=True)
class DecisionStump:
    feature: str
    threshold: float
    operator: str
    left_support: int
    right_support: int

    def signals(self, value: float | None) -> bool:
        if not _finite(value):
            return False
        return value <= self.threshold if self.operator == "lte" else value > self.threshold


def compile_stump_to_dsl_v2(stump: DecisionStump, template: Mapping[str, Any]) -> dict:
    """Compile one raw-feature split using a validated v2 risk/exit template.

    The missing-value policy is abstention in both implementations. The
    threshold is in raw indicator units even when the training fold scaled it.
    """
    if not isinstance(stump, DecisionStump) or stump.feature not in STUMP_INDICATORS:
        raise dsl.StrategyError("stump.feature", "feature is not a supported point-in-time indicator")
    if (stump.operator not in ("lte", "gt") or not _finite(stump.threshold)
            or any(type(count) is not int or count < 10 for count in (stump.left_support, stump.right_support))):
        raise dsl.StrategyError("stump", "expected one finite split with at least ten samples per leaf")
    payload = validate_strategy_v2(template).to_dict()
    expected = STUMP_INDICATORS[stump.feature]
    indicator = {"id": expected.id, "kind": expected.kind, "source": expected.source, "period": expected.period}
    existing = next((item for item in payload["indicators"] if item["id"] == expected.id), None)
    if existing is None:
        payload["indicators"].append(indicator)
    elif existing != indicator:
        raise dsl.StrategyError("stump.feature", "template has a conflicting indicator declaration")
    payload["entry"] = {"all": [{stump.operator: [stump.feature, {"kind": "constant", "value": stump.threshold}]}]}
    return validate_strategy_v2(payload).to_dict()

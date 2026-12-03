from datetime import datetime, timedelta, timezone

import pytest

from smartmoney_cub_harness.episodes import rebuild_position_episodes
from smartmoney_cub_harness.stats import benjamini_yekutieli, holm_bonferroni, paired_block_bootstrap_diff
from smartmoney_cub_harness.trader.style_model import StyleSample, analyze_style, extract_entry_features, fit_style_model
from test_phase2_episodes import fill, mark


def test_paired_blocks_and_family_corrections():
    inconclusive = paired_block_bootstrap_diff([5, 5], [1, 2], ["a", "a"])
    assert inconclusive["status"] == "inconclusive" and inconclusive["n_blocks"] == 1
    assert inconclusive["estimate"] == 3.5 and inconclusive["ci_lower"] is None
    result = paired_block_bootstrap_diff(list(range(10)), list(range(-2, 8)), list(range(5)) * 2)
    assert result["estimate"] == result["ci_lower"] == 2
    assert result["ci"] == (2, 2)
    unequal = paired_block_bootstrap_diff([5, 5, 0, 0, 0, 0], [0] * 6, [1, 1, 2, 3, 4, 5])
    assert unequal["estimate"] == pytest.approx(10 / 6)
    assert unequal["ci"][0] < unequal["estimate"] < unequal["ci"][1]
    assert holm_bonferroni([.03, .01, .04])["adjusted_p_values"] == pytest.approx([.06, .03, .06])
    assert holm_bonferroni([.03, .01, .04])["rejected"] == [False, True, False]
    assert benjamini_yekutieli([.03, .01, .04])["adjusted_p_values"] == pytest.approx([.073333333, .055, .073333333])
    assert benjamini_yekutieli([.03, .01, .04])["rejected"] == [True, True, True]


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), True, "0.1", -1, 2])
@pytest.mark.parametrize("correction", [holm_bonferroni, benjamini_yekutieli])
def test_invalid_p_values(invalid, correction):
    with pytest.raises(ValueError, match="p value"):
        correction([invalid])


@pytest.mark.parametrize("challenger, baseline, ids", [
    ([1], [], [1]), ([float("nan")], [1], ["a"]), ([1], [0], [True]), ([1], [0], [""]),
])
def test_invalid_bootstrap(challenger, baseline, ids):
    with pytest.raises(ValueError):
        paired_block_bootstrap_diff(challenger, baseline, ids)


def test_strict_pit_rejects_future_and_missing_fields():
    episode, = rebuild_position_episodes([fill("1", "BUY", 1440, 10, 1), fill("2", "SELL", 1450, 11, 1)])
    history = [mark(day * 1440 - 60, day * 1440, open=10, close=10, low=9, high=11) for day in range(-20, 1)]
    features = extract_entry_features(episode, history, benchmark_instrument="INDEX",
                                     benchmark_history=[{**row, "instrument_id": "INDEX"} for row in history])
    assert features["values"] == {"rsi_14": 50, "atr_pct_14": 20, "entry_percentile": 50,
                                  "benchmark_trend_pct": 0, "benchmark_volatility_pct": 0}
    assert extract_entry_features(episode, history[:5])["status"] == "insufficient_pit"
    broken = {k: v for k, v in history[-1].items() if k != "data_revision"}
    with pytest.raises(ValueError, match="missing_pit_fields"):
        extract_entry_features(episode, [broken])
    with pytest.raises(ValueError, match="future_leakage"):
        extract_entry_features(episode, [mark(1440, 1500, open=10, close=10, low=9, high=11)])
    report = analyze_style([episode], evidence={episode.episode_id: {"history": history}})
    assert report["status"] == "insufficient_samples"
    assert report["profiles"]["entry_percentile"]["chronological_tercile_support"] == [1, 0, 0]
    assert report["exploratory_observation"]["candidate_eligible"] is False


def samples(count=100, *, block_count=10):
    base = datetime(2025, 1, 1, tzinfo=timezone.utc)
    data = []
    for index in range(count):
        start = base + timedelta(days=index)
        value = index % 10
        end = start + timedelta(hours=1)
        window = {"decision_asof": start, "exit_time": end, "label_available_at": end}
        if index == 38:
            window["post_window_end_at"] = start + timedelta(days=3)
        data.append(StyleSample(str(index), window, {"rsi_14": value}, 1 if value >= 5 else -1,
                                str(index // 10 % block_count)))
    return data


def test_fold_local_fit_purges_long_label_and_ignores_validation_outlier():
    data = samples()
    result = fit_style_model(data)
    fold = result["folds"][2]
    assert "38" in fold["purged_prior_ids"]
    assert "38" not in fold["train_ids"]
    assert "40" in fold["test_ids"] and "60" not in fold["train_ids"]
    assert fold["stump"]["threshold"] == 4
    assert all(fold["stump"][side] >= 10 for side in ("left_support", "right_support"))
    perturbed = [StyleSample(sample.episode_id, sample.window, {"rsi_14": 1000}, sample.outcome, sample.block_id)
                 if int(sample.episode_id) >= 40 else sample for sample in data]
    changed_fold = fit_style_model(perturbed)["folds"][2]
    assert changed_fold["stump"] == fold["stump"]
    assert changed_fold["preprocessing"] == fold["preprocessing"]
    all_median = sorted(sample.features["rsi_14"] for sample in perturbed)[50]
    assert all_median == 1000 != fold["preprocessing"]["rsi_14"]["median_imputation"]
    assert result["status"] == "candidate"
    assert result["candidate"]["feature"] == "rsi_14"


def test_insufficient_samples_and_validation_blocks():
    assert fit_style_model(samples(29))["status"] == "insufficient_samples"
    small_blocks = fit_style_model(samples(block_count=4))
    assert small_blocks["status"] == "inconclusive"
    assert small_blocks["candidate"] is None
    assert small_blocks["oos_paired_improvement"]["n_blocks"] == 4
    no_features = [StyleSample(item.episode_id, item.window, {}, item.outcome, item.block_id) for item in samples()]
    assert fit_style_model(no_features)["status"] == "insufficient_samples"

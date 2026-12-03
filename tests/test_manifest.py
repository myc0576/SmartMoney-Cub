from __future__ import annotations

import json

import pytest

from smartmoney_cub_harness.cli import main
from smartmoney_cub_harness.manifest import validate_run_manifest
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION


def valid_manifest() -> dict:
    return {
        "schema": "smartmoney_cub_run_manifest.v1",
        "run_id": "toy-after-close",
        "decision_time": "2026-06-01T15:30:00+08:00",
        "mode": "after-close",
        "safety": SAFETY_DECLARATION,
        "data_sources": [
            {
                "name": "toy_strategy",
                "fetch_time": "2026-06-01T15:29:58+08:00",
                "available_at": "2026-06-01T15:30:00+08:00",
                "data_quality_flag": "ok",
            }
        ],
    }


def test_manifest_accepts_valid_manifest():
    result = validate_run_manifest(valid_manifest())

    assert result["ok"] is True
    assert result["errors"] == []
    assert result["safety"] == SAFETY_DECLARATION


def test_manifest_rejects_future_available_data():
    manifest = valid_manifest()
    manifest["data_sources"][0]["available_at"] = "2026-06-01T15:31:00+08:00"

    result = validate_run_manifest(manifest)

    assert result["ok"] is False
    assert "future_leakage:toy_strategy" in result["errors"]


def test_manifest_rejects_missing_quality_flag():
    manifest = valid_manifest()
    del manifest["data_sources"][0]["data_quality_flag"]

    result = validate_run_manifest(manifest)

    assert result["ok"] is False
    assert "missing_data_quality_flag:toy_strategy" in result["errors"]


def test_manifest_requires_safety_declaration():
    manifest = valid_manifest()
    del manifest["safety"]

    result = validate_run_manifest(manifest)

    assert result["ok"] is False
    assert "missing_or_invalid_safety_declaration" in result["errors"]


def test_manifest_cli_reports_offset_mismatches_without_crashing(tmp_path, capsys):
    manifest = valid_manifest()
    manifest["data_sources"][0]["available_at"] = "2026-06-01T15:31:00"
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")

    assert main(["validate-manifest", str(path)]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["errors"] == [
        "timezone_mismatch_fetch_time:toy_strategy",
        "timezone_mismatch_decision_time:toy_strategy",
    ]
    assert result["safety"] == SAFETY_DECLARATION


def test_manifest_compares_equivalent_offsets_as_instants():
    manifest = valid_manifest()
    manifest["data_sources"][0]["available_at"] = "2026-06-01T07:30:00Z"

    assert validate_run_manifest(manifest)["ok"] is True


def test_manifest_keeps_legacy_timestamps_with_consistent_offset_convention():
    manifest = valid_manifest()
    manifest["decision_time"] = "2026-06-01T15:30:00"
    manifest["data_sources"][0]["fetch_time"] = "2026-06-01T15:29:58"
    manifest["data_sources"][0]["available_at"] = "2026-06-01T15:30:00"

    assert validate_run_manifest(manifest)["ok"] is True
    manifest["data_sources"][0]["available_at"] = "2026-06-01T15:31:00"
    assert validate_run_manifest(manifest)["errors"] == ["future_leakage:toy_strategy"]


@pytest.mark.parametrize("flag", [[], {}])
def test_manifest_rejects_non_string_quality_flags(flag):
    manifest = valid_manifest()
    manifest["data_sources"][0]["data_quality_flag"] = flag

    assert validate_run_manifest(manifest)["errors"] == ["invalid_data_quality_flag:toy_strategy"]


def test_manifest_rejects_null_sources():
    manifest = valid_manifest()
    manifest["data_sources"] = None

    assert validate_run_manifest(manifest)["errors"] == ["data_sources_not_list"]

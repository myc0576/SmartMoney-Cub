"""Exercise the v2 contract over HTTP using a disposable offline workspace."""

from __future__ import annotations

import base64
import io
import json
import threading
import zipfile
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

import pytest

from smartmoney_cub_harness.decision_quality import CAPABILITIES
from smartmoney_cub_harness.evidence_signing import generate_keypair
from smartmoney_cub_harness.holdout_ledger import HoldoutLedger
from smartmoney_cub_harness.promotion_authority import AUTHORITY_DB, PromotionAuthority
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION
from smartmoney_cub_harness.shadow_promotion import (
    ShadowPromotionStore,
    ShadowSpec,
    ShadowWindow,
    TrustedKeyEntry,
    TrustPolicy,
    sign_promotion_artifact,
)
from smartmoney_cub_harness.task_ledger import TaskLedger
from smartmoney_cub_harness.workbench.server import WorkbenchHandler, WorkbenchService
from smartmoney_cub_harness.workbench.v2_api import MAX_CHECKUP_BODY, MAX_UPLOAD_BYTES

CHECKUP = "/api/v2/blotter-checkup"
GOVERNANCE = "/api/v2/governance-status"
ABORT = "/api/v2/shadow/abort"

CSV = b"""date,time,symbol,side,price,quantity,fee
2025-01-02,09:35,000001,BUY,10.01,100,0
2025-01-03,10:05,000001,SELL,11.02,100,1.25
2025-01-03,11:05,000002,BUY,20.3,100,
"""


@pytest.fixture
def workbench(tmp_path):
    service = WorkbenchService(tmp_path / "workspace")
    handler = type("V2TestHandler", (WorkbenchHandler,), {"service": service})
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server.server_port, service
        finally:
            server.shutdown()
            worker.join()
            service.close()


def _request(port, method, path, payload=None, headers=None):
    if payload is not None:
        payload = json.dumps(payload)
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body=payload, headers=headers or {})
        response = connection.getresponse()
        assert response.getheader("Content-Type") == "application/json; charset=utf-8"
        data = json.loads(response.read())
        assert data["safety"] == SAFETY_DECLARATION
        return response.status, data
    finally:
        connection.close()


def _snapshot(root):
    # SQLite readers may advance the shared-memory read marks in a WAL index.
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*")
            if path.is_file() and not path.name.endswith("-shm")}


def _upload(content=CSV, filename="toy.csv"):
    return {"filename": filename, "content_base64": base64.b64encode(content).decode(), "market": "CN-A"}


def test_upload_checkup_uses_fifo_and_leaves_workspace_untouched(workbench):
    port, service = workbench
    before = _snapshot(service.root)
    status, body = _request(port, "POST", CHECKUP, _upload())
    assert status == 200
    assert body["schema_version"] == "workbench_checkup.v2"
    assert body["source"] == "upload"
    assert body["filename"] == "toy.csv"
    summary = body["summary"]
    assert {key: summary[key] for key in summary if key != "warnings"} == {
        "fill_count": 3, "episode_count": 2, "closed_episodes": 1, "open_right_censored": 1,
        "win_rate": 1.0, "net_pnl": 99.75, "fees_known_ratio": pytest.approx(2 / 3), "blocking_errors": [],
    }
    assert [issue["code"] for issue in summary["warnings"]] == ["fees_unknown"]
    attribution = body["attribution"]
    assert set(attribution["capability_matrix"]) == set(CAPABILITIES)
    assert "score" not in attribution
    assert attribution["capability_matrix"]["entry_timing"]["eligible_episodes"] == 1
    assert attribution["capability_matrix"]["entry_timing"]["right_censored"] == 1
    assert attribution["capability_matrix"]["scaling_in"]["not_applicable"] == 2
    assert {episode["exit_timing"]["status"] for episode in attribution["episodes"].values()} == {
        "insufficient_market_data", "right_censored",
    }
    behavior = body["behavioral_biases"]
    assert set(behavior) == {
        "interpretation", "disposition_effect", "post_loss_sizing_tilt", "overtrading_burst", "profit_giveback",
    }
    assert behavior["disposition_effect"]["mode"] == "closed_descriptive_only"
    style = body["style_profile"]
    assert style["status"] == "insufficient_samples"
    assert style["descriptive_episodes"] == 2
    assert style["profiles"]["holding_days"]["buckets"]
    assert 3 <= len(body["plain_summary_bullets"]) <= 5
    assert "3 笔成交" in body["plain_summary_bullets"][0]
    assert _snapshot(service.root) == before
    assert service.store.list_fills() == []


def test_workspace_checkup_empty_then_existing_fills(workbench):
    port, service = workbench
    status, empty = _request(port, "GET", CHECKUP)
    assert status == 200
    assert empty["source"] == "workspace"
    assert empty["summary"]["episode_count"] == 0
    assert empty["summary"]["win_rate"] is None
    assert "暂无成交" in empty["plain_summary_bullets"][0]
    fills = [
        {"trade_date": "2025-01-02", "symbol": "000001", "side": "BUY", "price": 10, "quantity": 1, "fee": 0.1},
        {"trade_date": "2025-01-03", "symbol": "000001", "side": "SELL", "price": 12, "quantity": 1, "fee": 0.1},
    ]
    service.store.add_fills(fills)
    before = _snapshot(service.root)
    status, populated = _request(port, "GET", CHECKUP)
    assert status == 200
    assert populated["summary"]["net_pnl"] == 1.8
    assert populated["summary"]["closed_episodes"] == 1
    assert _request(port, "POST", CHECKUP, {"use_workspace": True, "market": "CN-A"}) == (200, populated)
    assert _snapshot(service.root) == before


def test_checkup_extracts_tsv_json_and_xlsx(workbench):
    port, _ = workbench
    header, *rows = [line.split(",") for line in CSV.decode().splitlines()]
    workbook = io.BytesIO()
    sheet = []
    for index, row in enumerate([header, *rows], 1):
        cells = "".join(
            f'<c r="{column}{index}" t="inlineStr"><is><t>{value}</t></is></c>'
            for column, value in zip("ABCDEFG", row)
        )
        sheet.append(f"<row>{cells}</row>")
    with zipfile.ZipFile(workbook, "w") as archive:
        archive.writestr("xl/worksheets/sheet1.xml", f"<worksheet><sheetData>{''.join(sheet)}</sheetData></worksheet>")
    inputs = [
        ("toy.tsv", CSV.replace(b",", b"\t")),
        ("toy.json", json.dumps({"fills": [dict(zip(header, row)) for row in rows]}).encode()),
        ("toy.xlsx", workbook.getvalue()),
    ]
    for filename, content in inputs:
        status, body = _request(port, "POST", CHECKUP, _upload(content, filename))
        assert status == 200, filename
        assert body["summary"]["episode_count"] == 2, filename
        assert body["summary"]["net_pnl"] == 99.75, filename


@pytest.mark.parametrize("payload, expected, code", [
    ({"filename": "toy.csv", "content_base64": "!!?"}, 400, "bad_request"),
    ({"filename": "toy.csv", "content_base64": []}, 400, "bad_request"),
    ({"use_workspace": "true"}, 400, "bad_request"),
])
def test_checkup_rejects_bad_payload(workbench, payload, expected, code):
    port, _ = workbench
    status, body = _request(port, "POST", CHECKUP, payload)
    assert status == expected
    assert body["code"] == code
    assert body["error"]


def test_checkup_rejects_oversize_before_reading_and_after_decoding(workbench):
    port, service = workbench
    before = _snapshot(service.root)
    status, body = _request(port, "POST", CHECKUP, headers={"Content-Length": str(MAX_CHECKUP_BODY + 1)})
    assert (status, body["code"]) == (413, "too_large")
    status, body = _request(port, "POST", CHECKUP, _upload(b"x" * (MAX_UPLOAD_BYTES + 1)))
    assert (status, body["code"]) == (413, "too_large")
    assert _snapshot(service.root) == before


def test_governance_empty_creates_no_stores_and_unknown_abort_returns_400(workbench):
    port, service = workbench
    before = _snapshot(service.root)
    assert not (service.root / AUTHORITY_DB).exists()
    assert not (service.root / "state" / "tasks.sqlite3").exists()
    assert _request(port, "GET", GOVERNANCE) == (200, {
        "safety": SAFETY_DECLARATION,
        "schema_version": "workbench_governance.v2",
        "authority": {"champions": [], "candidates": [], "recent_events": [], "pending_outbox": 0},
        "shadow": {"sessions": []},
        "holdout": {"reservations": [], "isolation_mode": "exploration_only"},
        "recent_tasks": [],
    })
    status, unknown = _request(port, "POST", ABORT, {"session_id": "missing", "actor": "toy", "note": "Pause"})
    assert (status, unknown["code"]) == (400, "shadow_session_not_found")
    assert _snapshot(service.root) == before


@pytest.fixture
def governance_records(workbench, tmp_path):
    _, service = workbench
    now = datetime.now(timezone.utc)
    scope = {"scope": "toy-scope", "family": "toy-family"}
    deadline = now + timedelta(hours=1)
    private, public = tmp_path / "toy.key", tmp_path / "toy.pub"
    key = generate_keypair(private, public)
    policy = TrustPolicy((TrustedKeyEntry(
        key["key_id"], public.read_text(), "verifier", "active",
        (now - timedelta(days=1)).isoformat(), (now + timedelta(days=1)).isoformat(), scope["scope"],
    ),))
    binding = {"gate_version": "toy-v1", "dataset_lineage": "toy-data",
               "pack_digest": "3" * 64, "trust_policy": policy.policy_hash}
    authority = PromotionAuthority(service.root, enable_writes=True)
    incumbent = authority.register_immutable_candidate({"name": "toy-incumbent"})["candidate_hash"]
    candidate = authority.register_immutable_candidate({"name": "toy-candidate"}, parent_hash=incumbent)["candidate_hash"]
    authority.record_evaluation(candidate_hash=incumbent, metrics={
        "sample_count": 20, "future_leakage_count": 0, "failure_count": 0,
        "false_alert_rate": 0.2, "missed_opportunity_rate": 0.25, "risk_contract_violation_rate": 0,
        "false_alert_denominator": 10, "missed_opportunity_denominator": 12, "risk_contract_denominator": 20,
    }, **binding)
    event = authority.approve_promotion(
        **scope, **binding, candidate_hash=incumbent, incumbent_hash=None, expected_version=0,
        actor="toy-reviewer", note="Assign baseline", operation_id="toy-bootstrap", expires_at=deadline,
    )
    holdout = HoldoutLedger(service.root)
    reservation = holdout.reserve_holdout(
        reservation_id="toy-holdout", scope=scope["scope"], data_lineage=binding["dataset_lineage"],
        window_start="2025-01-01", window_end="2025-01-31", canonical_event_ids=["toy-event"],
        candidate_hashes=[candidate], gate_version=binding["gate_version"], baseline_ref=incumbent,
        primary_metric="toy-effect", min_effect=0.05, has_independent_read_isolation=True,
    )
    spec = ShadowSpec(
        "toy-session", candidate, incumbent, **scope, gate_version=binding["gate_version"],
        dataset_lineage=binding["dataset_lineage"], pack_digest=binding["pack_digest"],
        incumbent_version=1, window=ShadowWindow(2, 3, 0.0),
    )
    shadow = ShadowPromotionStore(authority.path, policy)
    context = spec.approval_context(
        trust_policy=policy, approval_stage="verify", expected_version=0, actor="toy-verifier",
        note="Reviewed toy evidence", operation_id="toy-verify",
        issued_at=(now - timedelta(seconds=1)).isoformat(), expires_at=deadline.isoformat(),
    )
    session = shadow.create_session(spec, sign_promotion_artifact(context, private))
    with TaskLedger(service.root).start("toy-review") as task:
        task.checkpoint("toy-checkpoint")
    return authority, scope, event, reservation, shadow, session, task


def test_governance_reads_real_records_without_writing(workbench, governance_records):
    port, service = workbench
    authority, scope, event, reservation, _, session, task = governance_records
    before = _snapshot(service.root)
    status, result = _request(port, "GET", GOVERNANCE)
    assert status == 200
    assert result["authority"]["champions"] == [authority.get_champion(**scope)]
    assert [row["candidate_hash"] for row in result["authority"]["candidates"]] == [
        session.spec.candidate_hash, session.spec.incumbent_hash,
    ]
    assert result["authority"]["recent_events"] == [event]
    assert result["authority"]["pending_outbox"] == 1
    assert result["shadow"]["sessions"][0]["session_id"] == session.spec.session_id
    assert result["shadow"]["sessions"][0]["status"] == session.status
    assert result["holdout"] == {"reservations": [reservation], "isolation_mode": "isolated_verifier"}
    assert result["recent_tasks"][0]["task_id"] == task.task_id
    assert result["recent_tasks"][0]["status"] == "completed"
    assert _snapshot(service.root) == before
    assert authority.reproject_outbox()["projected_count"] == 1
    assert _request(port, "GET", GOVERNANCE)[1]["authority"]["pending_outbox"] == 0


def test_abort_requires_post_and_note_and_preserves_champion(workbench, governance_records):
    port, service = workbench
    authority, scope, _, _, shadow, session, _ = governance_records
    before = _snapshot(service.root)
    champion = authority.get_champion(**scope)
    request = {"session_id": session.spec.session_id, "actor": "toy-reviewer"}
    status, body = _request(port, "POST", ABORT, request)
    assert status == 400
    assert "note" in body["error"]
    status, body = _request(port, "POST", ABORT, {**request, "session_id": [], "note": "Pause"})
    assert status == 400
    assert "session_id" in body["error"]
    request["note"] = "Pause for manual review"
    assert _request(port, "DELETE", ABORT, request)[0] == 405
    assert _snapshot(service.root) == before
    status, body = _request(port, "POST", ABORT, request)
    assert status == 200
    assert body["session_id"] == session.spec.session_id
    assert body["status"] == "shadow_aborted"
    assert body["version"] == session.version + 1
    assert body["champion_mutated"] is False
    assert shadow.get_session(session.spec.session_id).status == "shadow_aborted"
    assert authority.get_champion(**scope) == champion
    assert _request(port, "POST", ABORT, request) == (200, body)

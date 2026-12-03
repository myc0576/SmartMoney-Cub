"""Offline journal checkup and governance routes for the Workbench."""

from __future__ import annotations

import base64
import binascii
import csv
import io
import json
import math
import re
import sqlite3
import zipfile
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree

from smartmoney_cub_harness import extractors
from smartmoney_cub_harness.decision_quality import analyze_decision_quality
from smartmoney_cub_harness.episodes import rebuild_position_episodes
from smartmoney_cub_harness.holdout_ledger import _reservation_record
from smartmoney_cub_harness.promotion_authority import AUTHORITY_DB, _transaction
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION
from smartmoney_cub_harness.shadow_promotion import ShadowPromotionStore, TrustPolicy
from smartmoney_cub_harness.store import Store
from smartmoney_cub_harness.task_ledger import TaskLedger
from smartmoney_cub_harness.trader.style_model import analyze_style

if TYPE_CHECKING:
    from smartmoney_cub_harness.workbench.server import WorkbenchHandler

CHECKUP = "/api/v2/blotter-checkup"
GOVERNANCE = "/api/v2/governance-status"
SHADOW_ABORT = "/api/v2/shadow/abort"
MAX_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_BASE64_CHARS = 4 * ((MAX_UPLOAD_BYTES + 2) // 3)
MAX_CHECKUP_BODY = MAX_BASE64_CHARS + 4096
MAX_UPLOAD_ROWS = 5000
RECENT_LIMIT = 50


class RequestError(ValueError):
    def __init__(self, message: str, *, status: int = 400, code: str = "bad_request"):
        super().__init__(message)
        self.status = status
        self.code = code


def _too_large(message: str) -> RequestError:
    return RequestError(message, status=413, code="too_large")


def _read_payload(handler: WorkbenchHandler, limit: int) -> dict[str, Any]:
    try:
        length = int(handler.headers.get("Content-Length", "0"))
        if length < 0 or handler.headers.get("Transfer-Encoding"):
            raise ValueError
    except ValueError:
        handler.close_connection = True
        raise RequestError("A valid Content-Length is required") from None
    if length > limit:
        handler.close_connection = True
        raise _too_large("Request body exceeds the size limit")
    try:
        return handler._read_json()
    except (RecursionError, ValueError):
        raise RequestError("Request JSON exceeds parser limits") from None


def _text(payload: dict[str, Any], key: str, limit: int) -> str:
    value = payload.get(key)
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise RequestError(f"{key} must be non-empty text of at most {limit} characters")
    return value


def _check_xlsx_size(content: bytes) -> None:
    # The workbook extractor expands ZIP members and pads sparse worksheet rows.
    with zipfile.ZipFile(io.BytesIO(content)) as workbook:
        members = workbook.infolist()
        if len(members) > 500 or sum(member.file_size for member in members) > 16 * 1024 * 1024:
            raise _too_large("Expanded XLSX exceeds the size limit")
        sheets = sorted(member.filename for member in members
                        if member.filename.startswith("xl/worksheets/sheet") and member.filename.endswith(".xml"))
        if not sheets:
            return
        row_count = 0
        with workbook.open(sheets[0]) as sheet:
            for _, cell in ElementTree.iterparse(sheet, events=("end",)):
                tag = cell.tag.rsplit("}", 1)[-1]
                if tag == "row":
                    row_count += 1
                    if row_count > MAX_UPLOAD_ROWS + 25:
                        raise _too_large("XLSX rows exceed the size limit")
                if tag == "c" and cell.get("r"):
                    if not re.fullmatch(r"[A-Z]{1,2}[1-9][0-9]*", cell.attrib["r"], re.ASCII | re.IGNORECASE):
                        raise RequestError("XLSX contains a cell outside the supported table columns")
                cell.clear()


def _extract_upload(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    filename = _text(payload, "filename", 255).replace("\\", "/").rsplit("/", 1)[-1]
    if filename in ("", ".", ".."):
        raise RequestError("filename must include a file name")
    encoded = payload.get("content_base64")
    if not isinstance(encoded, str) or not encoded:
        raise RequestError("content_base64 must be non-empty base64 text")
    if len(encoded) > MAX_BASE64_CHARS:
        raise _too_large("Uploaded file exceeds the 2 MiB limit")
    try:
        content = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise RequestError("content_base64 is not valid base64") from None
    if len(content) > MAX_UPLOAD_BYTES:
        raise _too_large("Uploaded file exceeds the 2 MiB limit")
    kind = extractors.detect_source_kind(filename, content=content)
    try:
        if kind == "xlsx":
            _check_xlsx_size(content)
        result = extractors.extract(content, file_name=filename, source_kind=kind)
    except RequestError:
        raise
    except (ArithmeticError, csv.Error, ValueError, zipfile.BadZipFile, ElementTree.ParseError):
        raise RequestError("The uploaded file could not be parsed", status=422, code="extraction_failed") from None
    except Exception:
        if kind != "pdf":
            raise
        # Optional PDF and OCR engines define their own parse exceptions.
        raise RequestError("The uploaded PDF could not be parsed", status=422, code="extraction_failed") from None
    if len(result["rows"]) > MAX_UPLOAD_ROWS:
        raise _too_large(f"Uploaded file exceeds {MAX_UPLOAD_ROWS} extracted rows")
    return filename, result


def blotter_checkup(store: Store, payload: dict[str, Any]) -> dict[str, Any]:
    market = _text(payload, "market", 32).strip().upper() if "market" in payload else "CN-A"
    use_workspace = payload.get("use_workspace", False)
    if type(use_workspace) is not bool:
        raise RequestError("use_workspace must be a boolean")
    filename = None
    issues: list[dict[str, Any]] = []
    if use_workspace:
        if "filename" in payload or "content_base64" in payload:
            raise RequestError("Choose either a workspace checkup or an uploaded file")
        records = store.list_fills()
        for row in records:
            # The legacy Workbench store uses portfolios to separate journals.
            row.setdefault("account_id", row["portfolio_id"])
    else:
        filename, extraction = _extract_upload(payload)
        records = extraction["rows"]
        if extraction["status"] != "ok":
            issues.append({"code": extraction["status"], "severity": "error",
                           "detail": extraction.get("reason") or "没有提取到可用的成交记录。"})
        for row in records:
            # The extractor distinguishes a declared zero fee from a blank field.
            if row.get("fee") is not None and math.isfinite(row["fee"]):
                row["fee_exact"] = str(row["fee"])
            else:
                row["fee"] = None
            issues.extend({"code": code, "severity": "warning", "row": row["row_index"] + 1}
                          for code in row.get("warnings", ()))

    # This rebuild uses the shared fill normalization and Decimal FIFO allocator,
    # carrying original fee and boundary metadata directly into the episodes.
    episodes = rebuild_position_episodes(records, market=market, issues=issues)
    fills = [fill for episode in episodes for fill in (*episode.entry_fills, *episode.exit_fills)]
    closed = [episode for episode in episodes if episode.status == "closed"]
    comparable = [episode for episode in closed if episode.net_pnl is not None and episode.fees_known
                  and not episode.corporate_action_flag]
    currencies = {episode.currency for episode in episodes if episode.matches}
    known_fees = sum(fill.fee_basis == "actual" for fill in fills)
    if known_fees < len(fills):
        issues.append({"code": "fees_unknown", "severity": "warning",
                       "detail": "部分成交缺少实际费用，汇总盈亏仅扣除已知费用。"})
    if len(currencies) > 1:
        issues.append({"code": "mixed_currencies", "severity": "warning",
                       "detail": "成交包含多种币种，汇总盈亏留空，请查看按币种归因。"})
    summary = {
        "fill_count": len(fills),
        "episode_count": len(episodes),
        "closed_episodes": len(closed),
        "open_right_censored": len(episodes) - len(closed),
        "win_rate": sum(episode.net_pnl > 0 for episode in comparable) / len(comparable) if comparable else None,
        "net_pnl": float(sum(episode.net_pnl for episode in episodes
                             if episode.net_pnl is not None and not episode.corporate_action_flag))
        if len(currencies) <= 1 else None,
        "fees_known_ratio": known_fees / len(fills) if fills else 0.0,
        "blocking_errors": [issue for issue in issues if issue["severity"] == "error"],
        "warnings": [issue for issue in issues if issue["severity"] == "warning"],
    }
    attribution = analyze_decision_quality(episodes)
    behavior = attribution.pop("behavior")
    style = analyze_style(episodes)
    if episodes:
        first = (f"共识别 {len(fills)} 笔成交、{len(episodes)} 个持仓周期，"
                 f"其中 {len(closed)} 个已闭仓、{len(episodes) - len(closed)} 个尚未闭仓。")
    elif use_workspace and not records:
        first = "当前工作区暂无成交。可上传交割单即时体检，也可先向工作区导入成交。"
    else:
        first = "未能从这些记录重建持仓周期，请核对成交日期、方向、价格和数量。"
    bullets = [
        first,
        f"胜率使用 {len(comparable)} 个费用明确且可完整核算的闭仓周期，"
        f"实际费用覆盖 {known_fees}/{len(fills)} 笔成交。"
        if fills else "暂无可用于计算胜率和费用覆盖的成交样本。",
        "缺少行情、基准和账户净值证据，择时与仓位风险等归因只能显示可用证据；"
        "处置效应仅描述闭仓样本。",
        f"风格画像描述了 {style['descriptive_episodes']} 个持仓周期，"
        f"有完整点时特征与标签的样本为 {style['sample_count']} 个。",
    ]
    if summary["blocking_errors"]:
        bullets.append(f"有 {len(summary['blocking_errors'])} 项问题需要核对，部分成交可能未计入结果。")
    return {
        "safety": SAFETY_DECLARATION,
        "schema_version": "workbench_checkup.v2",
        "source": "workspace" if use_workspace else "upload",
        "filename": filename,
        "summary": summary,
        "attribution": attribution,
        "behavioral_biases": behavior,
        "style_profile": style,
        "plain_summary_bullets": bullets,
    }


def _tables(db: sqlite3.Connection) -> set[str]:
    return {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _pending_outbox(db: sqlite3.Connection, projection: Path) -> int:
    # The source outbox is append-only. The default projection is replaced
    # atomically after the corresponding task records have been committed.
    projected = set()
    try:
        with projection.open(encoding="utf-8") as rows:
            projected = {json.loads(row)["operation_id"] for row in rows if row.strip()}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return sum(row["operation_id"] not in projected for row in db.execute(
        "SELECT operation_id FROM outbox JOIN promotion_events USING (operation_id) WHERE request_hash IS NOT NULL"
    ))


def governance_status(root: Path) -> dict[str, Any]:
    authority: dict[str, Any] = {"champions": [], "candidates": [], "recent_events": [], "pending_outbox": 0}
    sessions: list[dict[str, Any]] = []
    reservations: list[dict[str, Any]] = []
    tasks: list[dict[str, Any]] = []
    path = root / AUTHORITY_DB
    if path.is_file():
        with _transaction(path, read_only=True) as db:
            tables = _tables(db)
            if db.execute("PRAGMA user_version").fetchone()[0] == 2:
                rows = db.execute("""SELECT c.*, (
                    SELECT e.payload FROM promotion_events e
                    WHERE e.scope = c.scope AND e.family = c.family
                    AND e.kind IN ('promoted', 'rolled_back', 'circuit_breaker')
                    ORDER BY e.rowid DESC LIMIT 1
                ) AS latest_event FROM champions c ORDER BY c.scope, c.family""")
                for row in rows:
                    champion = dict(row)
                    event = champion.pop("latest_event")
                    champion["status"] = json.loads(event)["status"] if event else "unassigned"
                    champion["safety"] = SAFETY_DECLARATION
                    authority["champions"].append(champion)
                authority["pending_outbox"] = _pending_outbox(db, path.with_name("promotion_events.jsonl"))
            if "candidates" in tables:
                authority["candidates"] = [
                    {**dict(row), "payload": json.loads(row["payload"]), "safety": SAFETY_DECLARATION}
                    for row in db.execute("SELECT * FROM candidates ORDER BY rowid DESC LIMIT ?", (RECENT_LIMIT,))
                ]
            if "promotion_events" in tables:
                authority["recent_events"] = [json.loads(row["payload"]) for row in db.execute(
                    "SELECT payload FROM promotion_events ORDER BY rowid DESC LIMIT ?", (RECENT_LIMIT,)
                )]
            if "shadow_sessions" in tables:
                sessions = [{"session_id": row["session_id"], **json.loads(row["payload"])} for row in db.execute(
                    "SELECT session_id, payload FROM shadow_sessions ORDER BY rowid DESC"
                )]
            if "holdout_reservations" in tables:
                reservations = [_reservation_record(row) for row in db.execute(
                    "SELECT * FROM holdout_reservations ORDER BY rowid DESC"
                )]

    task_path = root / "state" / "tasks.sqlite3"
    if task_path.is_file():
        # TaskLedger.list_tasks reconciles interrupted jobs and can persist changes.
        with _transaction(task_path, read_only=True) as db:
            if "task_entries" in _tables(db):
                tasks = [TaskLedger._record(row) for row in db.execute(
                    "SELECT * FROM task_entries WHERE is_step = 0 ORDER BY rowid DESC LIMIT ?", (RECENT_LIMIT,)
                )]
    mode = "isolated_verifier" if any(row["isolation_mode"] == "isolated_verifier" for row in reservations) else "exploration_only"
    return {
        "safety": SAFETY_DECLARATION,
        "schema_version": "workbench_governance.v2",
        "authority": authority,
        "shadow": {"sessions": sessions},
        "holdout": {"reservations": reservations, "isolation_mode": mode},
        "recent_tasks": tasks,
    }


def abort_shadow(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    note = _text(payload, "note", 2000)
    session_id = _text(payload, "session_id", 255)
    actor = _text(payload, "actor", 255)
    path = root / AUTHORITY_DB
    if not path.is_file():
        raise RequestError("Unknown shadow session", code="shadow_session_not_found")
    with _transaction(path, read_only=True) as db:
        if "shadow_sessions" not in _tables(db):
            raise RequestError("Unknown shadow session", code="shadow_session_not_found")
    # Abort neither verifies a promotion signature nor receives a champion writer.
    store = ShadowPromotionStore(path, TrustPolicy(()), initialize=False)
    try:
        session = store.abort_shadow(session_id, actor, note)
    except ValueError as exc:
        if str(exc) == "shadow_session_not_found":
            raise RequestError("Unknown shadow session", code=str(exc)) from None
        if str(exc) == "invalid_shadow_transition":
            raise RequestError("The shadow session cannot be aborted in its current state",
                               status=409, code=str(exc)) from None
        raise
    return {**asdict(session), "session_id": session_id, "champion_mutated": False}


def dispatch(handler: WorkbenchHandler, path: str) -> bool:
    if path not in (CHECKUP, GOVERNANCE, SHADOW_ABORT):
        return False

    method = handler.command
    service = handler.service
    try:
        if path == CHECKUP and method == "GET":
            payload = blotter_checkup(service.store, {"use_workspace": True})
        elif path == CHECKUP and method == "POST":
            payload = blotter_checkup(service.store, _read_payload(handler, MAX_CHECKUP_BODY))
        elif path == GOVERNANCE and method == "GET":
            payload = governance_status(service.root)
        elif path == SHADOW_ABORT and method == "POST":
            payload = abort_shadow(service.root, _read_payload(handler, 16 * 1024))
        else:
            handler.close_connection = True
            raise RequestError("HTTP method is not supported for this endpoint", status=405, code="method_not_allowed")
    except RequestError as error:
        handler._json({"status": "error", "error": str(error), "code": error.code,
                       "safety": SAFETY_DECLARATION}, status=error.status)
    except sqlite3.Error:
        handler._json({"status": "error", "error": "Workspace data could not be accessed",
                       "code": "workspace_unavailable", "safety": SAFETY_DECLARATION}, status=503)
    else:
        handler._json(payload)
    return True

"""按检定批量复核质量标记。

检修员多选同一次检定形成的一组标记，逐条签认「恢复可用 / 保持拒用」；
每条决定只作用于自己的标记，包外针对同一读数的有效拒收意见不受影响。
签认通过的「恢复可用」决定生成误报处置清单，异常检测随后消费清单：
尚未办结的异常按本轮决定结案，已确认并通报的异常不被批量撤回，
改为留下可继续办理的更正待办，复核人与负责人都留痕，便于事后核对。
整包重试只补失败项，不改已签认的决定。
"""

from contextlib import contextmanager
from datetime import datetime
import os
from pathlib import Path
import sqlite3

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.store import store

router = APIRouter(prefix="/api/review", tags=["批量复核"])

FLAG_MODULE = "quality_flag"
ANOMALY_MODULE = "anomaly_detect"
CALIBRATION_MODULE = "calibration"

DECISION_RESTORE = "恢复可用"
DECISION_KEEP = "保持拒用"
REVIEWABLE_STATUS = "已确认"

ITEM_SIGNED = "已签认"
ITEM_RETRY = "待重试"

DISP_OPEN = "待办理"
DISP_DONE = "已办结"
DISP_RETRY = "待重试"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


@contextmanager
def database():
    path = Path(os.environ.get("REVIEW_DB", "runtime/review.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS batches ("
                "id INTEGER PRIMARY KEY, calibration TEXT NOT NULL, reviewer TEXT NOT NULL,"
                " receipt TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS items ("
                "id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL, flag_id INTEGER NOT NULL,"
                " decision TEXT NOT NULL, anomaly_id INTEGER, note TEXT,"
                " state TEXT NOT NULL, result TEXT NOT NULL DEFAULT '', signed_at TEXT,"
                " UNIQUE(batch_id, flag_id))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS dispositions ("
                "id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL, flag_id INTEGER NOT NULL,"
                " anomaly_id INTEGER NOT NULL, decision TEXT NOT NULL, receipt TEXT NOT NULL,"
                " reviewer TEXT NOT NULL, state TEXT NOT NULL, result TEXT NOT NULL DEFAULT '',"
                " applied_at TEXT, UNIQUE(batch_id, flag_id))"
            )
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


class DecisionItem(BaseModel):
    flag_id: int = Field(ge=1)
    decision: str = Field(pattern=r"^(恢复可用|保持拒用)$")
    anomaly_id: int | None = Field(default=None, ge=1)
    note: str | None = None


class ReviewBatchPayload(BaseModel):
    calibration: str = Field(min_length=1, max_length=100)
    reviewer: str = Field(min_length=1, max_length=100)
    decisions: list[DecisionItem] = Field(min_length=1)


def _validate_payload(payload: ReviewBatchPayload) -> None:
    calibrations = store.rows(CALIBRATION_MODULE)
    if not any(str(row.get("登记编号")) == payload.calibration for row in calibrations):
        raise HTTPException(404, f"检定记录 {payload.calibration} 不存在")
    flags = {row["id"]: row for row in store.rows(FLAG_MODULE)}
    seen = set()
    problems = []
    for item in payload.decisions:
        if item.flag_id in seen:
            problems.append(f"标记 {item.flag_id} 重复选择")
            continue
        seen.add(item.flag_id)
        flag = flags.get(item.flag_id)
        if flag is None:
            problems.append(f"标记 {item.flag_id} 不存在或已归档")
        elif str(flag.get("检定编号") or "") != payload.calibration:
            problems.append(
                f"标记 {item.flag_id} 属于检定「{flag.get('检定编号') or '未登记'}」，"
                f"不在本次检定 {payload.calibration} 范围内"
            )
    if problems:
        raise HTTPException(409, "；".join(problems))


def _sign_item(batch, item) -> tuple[str, str]:
    """把一条复核决定签认到对应标记上；只动该标记，同一回执重试幂等。"""
    outcome: dict[str, str] = {}
    with store.edit(FLAG_MODULE):
        flag = store.find(FLAG_MODULE, item["flag_id"])
        if flag is None:
            outcome.update(state=ITEM_RETRY, result=f"质量标记 {item['flag_id']} 不存在或已归档")
        elif str(flag.get("检定编号") or "") != batch["calibration"]:
            outcome.update(
                state=ITEM_RETRY,
                result=f"标记不属于检定 {batch['calibration']}，待资料更正后重试",
            )
        elif flag.get("复核回执") == batch["receipt"] and flag.get("复核决定") == item["decision"]:
            outcome.update(state=ITEM_SIGNED, result="决定已签认，本次为重试幂等")
        elif flag.get("status") != REVIEWABLE_STATUS:
            outcome.update(
                state=ITEM_RETRY,
                result=f"标记当前状态为{flag.get('status')}，仅已确认的有效拒收可办理复核",
            )
        else:
            flag["复核决定"] = item["decision"]
            flag["复核人"] = batch["reviewer"]
            flag["复核回执"] = batch["receipt"]
            flag["复核时间"] = _now()
            if item["decision"] == DECISION_RESTORE:
                flag["status"] = "已撤回"
                flag["pending"] = False
                result = "复核恢复可用，标记已撤回"
            else:
                result = "复核保持拒用，标记维持已确认"
            outcome.update(state=ITEM_SIGNED, result=result)
    return outcome["state"], outcome["result"]


def _load_batch(batch_id: int):
    with database() as conn:
        batch = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    if batch is None:
        raise HTTPException(404, f"复核批次 {batch_id} 不存在")
    return batch


def _process_pending_items(batch_id: int) -> None:
    """逐条签认待重试的决定；已签认的一律不动。失败项留在待重试，可整包重试。"""
    batch = _load_batch(batch_id)
    with database() as conn:
        items = conn.execute(
            "SELECT * FROM items WHERE batch_id=? AND state=? ORDER BY id",
            (batch_id, ITEM_RETRY),
        ).fetchall()
    for item in items:
        state, result = _sign_item(batch, item)
        with database() as conn:
            conn.execute(
                "UPDATE items SET state=?, result=?, signed_at=? WHERE id=?",
                (state, result, _now() if state == ITEM_SIGNED else None, item["id"]),
            )
            if state == ITEM_SIGNED and item["decision"] == DECISION_RESTORE and item["anomaly_id"]:
                conn.execute(
                    "INSERT OR IGNORE INTO dispositions"
                    "(batch_id, flag_id, anomaly_id, decision, receipt, reviewer, state, result)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (
                        batch_id, item["flag_id"], item["anomaly_id"], item["decision"],
                        batch["receipt"], batch["reviewer"], DISP_OPEN, "待异常检测消费",
                    ),
                )


def _apply_disposition(disp) -> tuple[str, str]:
    """异常检测消费一条误报处置：关联复核回执，按异常当前状态结案或登记更正待办。"""
    outcome: dict[str, str] = {}
    with store.edit(ANOMALY_MODULE):
        anomaly = store.find(ANOMALY_MODULE, disp["anomaly_id"])
        if anomaly is None:
            outcome.update(state=DISP_RETRY, result=f"异常事件 {disp['anomaly_id']} 不存在或已归档")
        else:
            anomaly["复核回执"] = disp["receipt"]
            anomaly["复核人"] = disp["reviewer"]
            status = anomaly.get("status")
            if status == "已撤回":
                outcome.update(state=DISP_DONE, result="异常已撤回，复核回执已关联")
            elif status == "已确认":
                anomaly["更正待办"] = {
                    "状态": "待办理",
                    "来源回执": disp["receipt"],
                    "复核决定": disp["decision"],
                    "复核人": disp["reviewer"],
                    "登记时间": _now(),
                    "说明": "复核决定恢复可用，但异常已确认并通报，不能批量撤回，需人工更正",
                }
                anomaly["pending"] = True
                outcome.update(state=DISP_DONE, result="异常已确认并通报，已登记更正待办")
            else:
                anomaly["status"] = "已撤回"
                anomaly["pending"] = False
                anomaly["结案说明"] = f"误报结案：按复核回执 {disp['receipt']} 恢复可用"
                outcome.update(state=DISP_DONE, result="已按复核决定结案，异常撤回")
    return outcome["state"], outcome["result"]


def _batch_detail(batch_id: int) -> dict:
    with database() as conn:
        batch = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        if batch is None:
            raise HTTPException(404, f"复核批次 {batch_id} 不存在")
        items = conn.execute(
            "SELECT * FROM items WHERE batch_id=? ORDER BY id", (batch_id,)
        ).fetchall()
        dispositions = conn.execute(
            "SELECT * FROM dispositions WHERE batch_id=? ORDER BY id", (batch_id,)
        ).fetchall()
    return {
        "id": batch["id"],
        "calibration": batch["calibration"],
        "reviewer": batch["reviewer"],
        "receipt": batch["receipt"],
        "created_at": batch["created_at"],
        "items": [dict(item) for item in items],
        "dispositions": [dict(disp) for disp in dispositions],
        "summary": {
            "已签认": sum(1 for item in items if item["state"] == ITEM_SIGNED),
            "待重试": sum(1 for item in items if item["state"] == ITEM_RETRY),
            "处置已办结": sum(1 for disp in dispositions if disp["state"] == DISP_DONE),
            "处置待办理": sum(1 for disp in dispositions if disp["state"] != DISP_DONE),
        },
    }


@router.post("/batches", status_code=201)
def create_batch(payload: ReviewBatchPayload):
    """按检定登记一组复核决定并逐条签认，每项都有独立结果。"""
    _validate_payload(payload)
    with database() as conn:
        cursor = conn.execute(
            "INSERT INTO batches(calibration, reviewer, created_at) VALUES (?,?,?)",
            (payload.calibration, payload.reviewer, _now()),
        )
        batch_id = cursor.lastrowid
        receipt = f"REV-{batch_id:04d}"
        conn.execute("UPDATE batches SET receipt=? WHERE id=?", (receipt, batch_id))
        for item in payload.decisions:
            conn.execute(
                "INSERT INTO items(batch_id, flag_id, decision, anomaly_id, note, state, result)"
                " VALUES (?,?,?,?,?,?,?)",
                (
                    batch_id, item.flag_id, item.decision, item.anomaly_id, item.note,
                    ITEM_RETRY, "待签认",
                ),
            )
    _process_pending_items(batch_id)
    return _batch_detail(batch_id)


@router.get("/batches")
def list_batches(calibration: str | None = None):
    """按检定查看复核批次，默认返回最近一百批。"""
    where = "WHERE b.calibration=? " if calibration else ""
    params = (ITEM_RETRY, calibration) if calibration else (ITEM_RETRY,)
    with database() as conn:
        rows = conn.execute(
            "SELECT b.*, "
            "(SELECT COUNT(*) FROM items i WHERE i.batch_id=b.id) AS item_count, "
            "(SELECT COUNT(*) FROM items i WHERE i.batch_id=b.id AND i.state=?) AS retry_count "
            f"FROM batches b {where}ORDER BY b.id DESC LIMIT 100",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


@router.get("/batches/{batch_id}")
def get_batch(batch_id: int):
    """复核批次详情：逐项决定结果与误报处置清单。"""
    return _batch_detail(batch_id)


@router.post("/batches/{batch_id}/retry")
def retry_batch(batch_id: int):
    """整包重试：只补签失败项，不改已签认的决定。"""
    _process_pending_items(batch_id)
    return _batch_detail(batch_id)


@router.post("/batches/{batch_id}/apply")
def apply_batch(batch_id: int):
    """异常检测消费本批的误报处置清单；已办结项不重复办理。"""
    _load_batch(batch_id)
    with database() as conn:
        dispositions = conn.execute(
            "SELECT * FROM dispositions WHERE batch_id=? AND state IN (?,?) ORDER BY id",
            (batch_id, DISP_OPEN, DISP_RETRY),
        ).fetchall()
    for disp in dispositions:
        state, result = _apply_disposition(disp)
        with database() as conn:
            conn.execute(
                "UPDATE dispositions SET state=?, result=?, applied_at=? WHERE id=?",
                (state, result, _now(), disp["id"]),
            )
    return _batch_detail(batch_id)

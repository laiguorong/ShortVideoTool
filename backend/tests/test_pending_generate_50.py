# -*- coding: utf-8 -*-
"""v50 #待生成：发布任务内先生成视频再发布。

覆盖（均驱动生产代码，无仿真副本）：
1. ITEM_STATUS_PENDING_GENERATE 常量 = "pending_generate"。
2. cancel_task：只改 task.status=cancelled，明细状态与成品占用全部保留。
3. retry_task：video_id 为空的失败明细复活回 pending_generate；有视频的回 waiting。
4. dispatch_all_waiting：全为待生成明细的任务也会 submit worker（否则生成阶段永不启动）。
"""
from __future__ import annotations

import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.db import database as db_module
from app.db import migrations
from app.services import publish_service
from app.services.publish_service import ITEM_STATUS_PENDING_GENERATE


@pytest.fixture(autouse=True)
def _init_db():
    tmp = Path(tempfile.mkdtemp(prefix="dt_v50_"))
    (tmp / "db").mkdir(parents=True, exist_ok=True)
    db_module.init_db(tmp / "db" / "short_video_tools.db")
    migrations.migrate(db_module.db)
    yield db_module.db


def _task_row(task_id: str, status: str = "running") -> dict:
    now = "2026-12-18 00:00:00"
    return {
        "id": task_id, "task_name": task_id,
        "project_ids_json": "[]", "account_ids_json": '["accA"]',
        "shop_ids_json": "[]", "per_account_count": 1,
        "start_time": now, "end_time": now,
        "interval_minutes": 60, "parallel_strategy": "serial",
        "title_topic_mode": "random", "shop_assign_mode": "round",
        "status": status, "create_time": now, "update_time": now,
    }


def _item_row(item_id: str, task_id: str, *, status: str = "waiting",
              video_id: str = "", fail_code: str | None = None,
              fail_reason: str | None = None, plan_time: str | None = None) -> dict:
    now = "2026-12-18 00:00:00"
    return {
        "id": item_id, "task_id": task_id,
        "plan_time": plan_time or (datetime.now() + timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S"),
        "account_id": "accA", "project_id": "projA", "video_id": video_id,
        "shop_id": "shopA", "status": status,
        "fail_reason": fail_reason if fail_reason is not None else ("x" if status == "failed" else None),
        "fail_code": fail_code, "retry_count": 0,
        "source": "project", "create_time": now, "update_time": now,
    }


def test_pending_status_constant():
    assert ITEM_STATUS_PENDING_GENERATE == "pending_generate"


def test_cancel_keeps_items_and_video_occupancy():
    """取消只改任务状态；明细状态与成品占用保留（用户拍板 2026-12-18）。"""
    db = db_module.db
    db.insert("publish_task", _task_row("tCancel"))
    db.insert("publish_task_item", _item_row("i_wait", "tCancel", video_id="v1"))
    db.insert("publish_task_item", _item_row("i_pend", "tCancel", status=ITEM_STATUS_PENDING_GENERATE))
    db.insert("generated_video", {"id": "v1", "project_id": "projA", "combination_key": "k1",
                                  "file_path": "finished/projA/a.mp4", "file_size": 1,
                                  "duration_ms": 1000, "status": "occupied"})
    with patch("app.services.task_service.task_service.request_cancel", return_value=False):
        publish_service.cancel_task("tCancel")

    assert db.query_one("SELECT status FROM publish_task WHERE id='tCancel'")["status"] == "cancelled"
    assert db.query_one("SELECT status FROM publish_task_item WHERE id='i_wait'")["status"] == "waiting"
    assert db.query_one("SELECT status FROM publish_task_item WHERE id='i_pend'")["status"] == ITEM_STATUS_PENDING_GENERATE
    assert db.query_one("SELECT status FROM generated_video WHERE id='v1'")["status"] == "occupied"


def test_retry_gen_fail_goes_pending_generate():
    """现场生成失败的明细复活回 pending_generate；普通发布失败回 waiting。"""
    db = db_module.db
    db.insert("publish_task", _task_row("tRetry", status="paused"))
    db.insert("publish_task_item", _item_row("i_genfail", "tRetry", status="failed",
                                             video_id="", fail_reason="自动生成数量不足"))
    db.insert("publish_task_item", _item_row("i_pubfail", "tRetry", status="failed",
                                             video_id="v2", fail_reason="发布超时"))

    result = publish_service.retry_task("tRetry")

    assert result["retried"] == 2
    assert db.query_one("SELECT status FROM publish_task_item WHERE id='i_genfail'")["status"] == ITEM_STATUS_PENDING_GENERATE
    assert db.query_one("SELECT status FROM publish_task_item WHERE id='i_pubfail'")["status"] == "waiting"


def test_dispatch_includes_pending_generate_items():
    """全为待生成明细的任务也要 submit worker，否则生成阶段无机会执行。"""
    db = db_module.db
    db.insert("publish_task", _task_row("tDispatch"))
    db.insert("publish_task_item",
              _item_row("i_only", "tDispatch", status=ITEM_STATUS_PENDING_GENERATE))

    with patch("app.services.publish_service.task_service.submit", return_value="bg1") as mock_submit:
        n = publish_service.dispatch_all_waiting("tDispatch")

    assert n == 1, f"应 submit 1 个 worker，实际 {n}"
    mock_submit.assert_called_once()

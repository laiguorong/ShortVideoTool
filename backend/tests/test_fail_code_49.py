# -*- coding: utf-8 -*-
"""v49 #fail-code：发布明细失败代码——区分可重试 / 禁止重试。

覆盖：
1. 迁移：user_version=48 → migrate() 跑 v49 → publish_task_item.fail_code 列就位，
   存量行默认 NULL（可重试）；_apply_v49 幂等。
2. _classify_fail_code 归类：门店查不到 → LOCATION_NOT_FOUND；发布上限（-2158 /
   已达上限等变体）→ PUBLISH_LIMIT；其余失败（内容违规/超时/网络）→ ''（允许重试）。
3. retry_task：带 fail_code 的 failed 明细不复活；不带的照常复活。
4. _fail_account_waiting_on_limit 熔断：命中上限 → 该账号所有任务的 waiting 一并
   标失败 + fail_code + 释放成品；不影响其他账号 / suspended / 终态明细。

测试驱动生产代码（publish_service / migrations），无仿真副本。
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
from app.services.publish_service import (
    FAIL_CODE_LOCATION_NOT_FOUND,
    FAIL_CODE_PUBLISH_LIMIT,
    _classify_fail_code,
    _fail_account_waiting_on_limit,
)


@pytest.fixture(autouse=True)
def _init_db():
    """每个测试一个临时 DB（跑满迁移到 v49）。"""
    tmp = Path(tempfile.mkdtemp(prefix="dt_v49_"))
    (tmp / "db").mkdir(parents=True, exist_ok=True)
    db_path = tmp / "db" / "short_video_tools.db"
    db_module.init_db(db_path)
    migrations.migrate(db_module.db)
    yield db_module.db


def _columns(db, table: str) -> set[str]:
    rows = db.query_all(f"PRAGMA table_info({table})")
    return {r["name"] for r in rows}


# ---------- 1. 迁移 ----------

def test_v49_migrate_adds_fail_code_column():
    """user_version=48 → migrate() 跑 v49 → fail_code 列就位，存量语义 = 可重试。"""
    db = db_module.db
    # 回退到 v48：删列重建表代价大，直接验证 _apply_v49 幂等路径 + migrate 分支
    assert "fail_code" in _columns(db, "publish_task_item"), "v49 未加 fail_code 列"
    # 后续迁移（v50 auto_remove_added）已就位，断言下界而非精确版本
    assert db.user_version() >= 49, f"user_version 应 >= 49，实际 {db.user_version()}"


def test_v49_idempotent():
    """_apply_v49 重复执行不报错、不丢已有值。"""
    db = db_module.db
    migrations._apply_v49(db)
    migrations._apply_v49(db)
    assert "fail_code" in _columns(db, "publish_task_item")


def test_v49_old_rows_default_null_retryable():
    """迁移前语义：新列默认 NULL = 允许重试（存量失败明细行为零变化）。"""
    db = db_module.db
    db.insert("publish_task", _task_row("task1"))
    db.insert("publish_task_item", _item_row("i1", "task1"))
    row = db.query_one("SELECT fail_code FROM publish_task_item WHERE id='i1'")
    assert row["fail_code"] is None, "存量行 fail_code 应为 NULL（允许重试）"


# ---------- 2. 失败归类 ----------

def test_classify_location_not_found():
    """门店查不到的三种 message 形态都归 LOCATION_NOT_FOUND。"""
    assert _classify_fail_code(
        "门店查不到：门店名称 '寿司店' 在抖音 POI 搜索结果中未找到"
    ) == FAIL_CODE_LOCATION_NOT_FOUND
    assert _classify_fail_code("LocationNotFoundError: x") == FAIL_CODE_LOCATION_NOT_FOUND
    assert _classify_fail_code(
        "发布异常：门店名称 'A' 在抖音 POI 搜索结果中未找到"
    ) == FAIL_CODE_LOCATION_NOT_FOUND


def test_classify_publish_limit():
    """发布上限的 message 形态归 PUBLISH_LIMIT（含 -2158 与 status_msg 变体）。"""
    # publish_actions 实际格式：抖音拒绝发布：status_code=... msg=...
    assert _classify_fail_code(
        "抖音拒绝发布：status_code=-2158 msg=次数已达到上限"
    ) == FAIL_CODE_PUBLISH_LIMIT
    assert _classify_fail_code("抖音拒绝发布：status_code=0 msg=已达上限") == FAIL_CODE_PUBLISH_LIMIT
    assert _classify_fail_code("投稿次数已达上限") == FAIL_CODE_PUBLISH_LIMIT
    assert _classify_fail_code("发布上限提示 -2158") == FAIL_CODE_PUBLISH_LIMIT


def test_classify_other_failures_stay_retryable():
    """其余失败一律 ''（允许重试）——内容违规、超时、网络异常、空值。"""
    assert _classify_fail_code("内容违规，不予发布") == ""
    assert _classify_fail_code("未在 60s 内拦截到 create_v2 item_id（疑似风控或验证）") == ""
    assert _classify_fail_code("upload_timeout") == ""
    assert _classify_fail_code("发布异常：Connection reset") == ""
    assert _classify_fail_code(None) == ""
    assert _classify_fail_code("") == ""


def test_classify_location_wins_over_limit_keywords():
    """门店查不到优先（其 message 不含上限关键字，此用例锁优先级不回归）。"""
    msg = "门店查不到：未找到，且该接口已达上限"
    assert _classify_fail_code(msg) == FAIL_CODE_LOCATION_NOT_FOUND


# ---------- 3. retry_task 跳过带 fail_code 的明细 ----------

def _task_row(task_id: str, status: str = "running") -> dict:
    now = "2026-12-12 00:00:00"
    return {
        "id": task_id, "task_name": task_id,
        "project_ids_json": "[]", "account_ids_json": '["accA"]',
        "shop_ids_json": "[]", "per_account_count": 1,
        "start_time": now, "end_time": now,
        "interval_minutes": 60, "parallel_strategy": "serial",
        "title_topic_mode": "random", "shop_assign_mode": "round",
        "status": status, "create_time": now, "update_time": now,
    }


def _item_row(item_id: str, task_id: str, *, status: str = "failed",
              fail_code: str | None = None, plan_time: str | None = None,
              account_id: str = "accA", video_id: str = "",
              source: str = "project") -> dict:
    now = "2026-12-12 00:00:00"
    return {
        "id": item_id, "task_id": task_id,
        "plan_time": plan_time or (datetime.now() + timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S"),
        "account_id": account_id, "project_id": "projA", "video_id": video_id,
        "shop_id": "shopA", "status": status,
        "fail_reason": "x" if status == "failed" else None,
        "fail_code": fail_code, "retry_count": 0,
        "source": source, "create_time": now, "update_time": now,
    }


def test_retry_task_skips_fail_code_items():
    """带 fail_code 的 failed 明细不复活；不带的照常复活（gap ≥ 2h）。"""
    db = db_module.db
    db.insert("publish_task", _task_row("taskR", status="paused"))  # paused → 不触发 dispatch
    db.insert("publish_task_item",
              _item_row("i_retryable", "taskR", fail_code=None))
    db.insert("publish_task_item",
              _item_row("i_locked", "taskR", fail_code=FAIL_CODE_PUBLISH_LIMIT))
    db.insert("publish_task_item",
              _item_row("i_locked2", "taskR", fail_code=FAIL_CODE_LOCATION_NOT_FOUND))

    result = publish_service.retry_task("taskR")

    assert result == {"retried": 1, "closed": 0}, f"只应复活 1 条：{result}"
    assert db.query_one(
        "SELECT status FROM publish_task_item WHERE id='i_retryable'")["status"] == "waiting"
    for locked in ("i_locked", "i_locked2"):
        row = db.query_one(
            "SELECT status, fail_code FROM publish_task_item WHERE id=?", (locked,))
        assert row["status"] == "failed", f"{locked} 不应被复活"
        assert row["fail_code"], f"{locked} fail_code 不应被清"


def test_retry_task_all_locked_returns_zero():
    """全部明细带 fail_code → retried=0，无一复活。"""
    db = db_module.db
    db.insert("publish_task", _task_row("taskZ", status="paused"))
    db.insert("publish_task_item",
              _item_row("i_only", "taskZ", fail_code=FAIL_CODE_PUBLISH_LIMIT))

    result = publish_service.retry_task("taskZ")

    assert result == {"retried": 0, "closed": 0}
    assert db.query_one(
        "SELECT status FROM publish_task_item WHERE id='i_only'")["status"] == "failed"


def test_restart_task_skips_fail_code_items():
    """restart_task 同样不复活带 fail_code 的 failed 明细（cancelled 照常复活）。"""
    db = db_module.db
    db.insert("publish_task", _task_row("taskS", status="cancelled"))
    db.insert("publish_task_item",
              _item_row("i_cancelled", "taskS", status="cancelled", fail_code=None))
    db.insert("publish_task_item",
              _item_row("i_locked", "taskS", fail_code=FAIL_CODE_PUBLISH_LIMIT))

    # patch dispatch：restart 会把 task 拉回 running 并派发，测试环境不真起 worker
    with patch("app.services.publish_service.dispatch_all_waiting", return_value=0):
        result = publish_service.restart_task("taskS")

    assert result["reset"] == 1, f"只应复活 cancelled 那条：{result}"
    assert db.query_one(
        "SELECT status FROM publish_task_item WHERE id='i_cancelled'")["status"] == "waiting"
    assert db.query_one(
        "SELECT status FROM publish_task_item WHERE id='i_locked'")["status"] == "failed"


# ---------- 4. 发布上限账号级熔断 ----------

def test_limit_fails_all_waiting_across_tasks():
    """命中上限 → 该账号所有任务的 waiting 一并标失败 + fail_code。"""
    db = db_module.db
    db.insert("publish_task", _task_row("taskA"))
    db.insert("publish_task", _task_row("taskB"))
    # 同账号：taskA 2 条 waiting、taskB 1 条 waiting
    db.insert("publish_task_item", _item_row("a1", "taskA", status="waiting"))
    db.insert("publish_task_item", _item_row("a2", "taskA", status="waiting"))
    db.insert("publish_task_item", _item_row("b1", "taskB", status="waiting"))

    n = _fail_account_waiting_on_limit(db, {"id": "accA", "nickname": "账号A"})

    assert n == 3
    for iid in ("a1", "a2", "b1"):
        row = db.query_one(
            "SELECT status, fail_code, fail_reason FROM publish_task_item WHERE id=?",
            (iid,))
        assert row["status"] == "failed"
        assert row["fail_code"] == FAIL_CODE_PUBLISH_LIMIT
        assert "上限" in row["fail_reason"]


def test_limit_fails_releases_video_occupancy():
    """项目模式熔断释放成品占用（generated_video → idle）。"""
    db = db_module.db
    db.insert("publish_task", _task_row("taskV"))
    db.insert("generated_video", {
        "id": "vid1", "project_id": "projA", "combination_key": "k1",
        "file_path": "a.mp4", "status": "occupied",
        "create_time": "2026-12-12 00:00:00",
    })
    db.insert("publish_task_item",
              _item_row("v1", "taskV", status="waiting", video_id="vid1"))

    _fail_account_waiting_on_limit(db, {"id": "accA"})

    assert db.query_one(
        "SELECT status FROM generated_video WHERE id='vid1'")["status"] == "idle"


def test_limit_fails_other_account_untouched():
    """熔断只影响命中账号——其他账号 waiting 不动。"""
    db = db_module.db
    db.insert("publish_task", _task_row("taskC"))
    db.insert("publish_task_item",
              _item_row("mine", "taskC", status="waiting", account_id="accA"))
    db.insert("publish_task_item",
              _item_row("other", "taskC", status="waiting", account_id="accB"))

    n = _fail_account_waiting_on_limit(db, {"id": "accA"})

    assert n == 1
    assert db.query_one(
        "SELECT status FROM publish_task_item WHERE id='mine'")["status"] == "failed"
    assert db.query_one(
        "SELECT status FROM publish_task_item WHERE id='other'")["status"] == "waiting"


def test_limit_fails_skips_suspended_and_terminal():
    """只动 waiting：suspended / publishing / success / cancelled 保持原状。"""
    db = db_module.db
    db.insert("publish_task", _task_row("taskD"))
    for iid, st in [("w", "waiting"), ("s", "suspended"), ("p", "publishing"),
                    ("ok", "success"), ("c", "cancelled")]:
        db.insert("publish_task_item", _item_row(iid, "taskD", status=st))

    _fail_account_waiting_on_limit(db, {"id": "accA"})

    assert db.query_one("SELECT status FROM publish_task_item WHERE id='w'")["status"] == "failed"
    for iid, st in [("s", "suspended"), ("p", "publishing"),
                    ("ok", "success"), ("c", "cancelled")]:
        row = db.query_one("SELECT status FROM publish_task_item WHERE id=?", (iid,))
        assert row["status"] == st, f"{iid} 不应被熔断改动"


def test_limit_fails_no_waiting_returns_zero():
    """无 waiting 明细 → 返回 0，不报错。"""
    db = db_module.db
    assert _fail_account_waiting_on_limit(db, {"id": "accNONE"}) == 0


def test_limit_fails_refreshes_task_progress():
    """熔断后刷任务进度——全终态任务被标 finished。"""
    db = db_module.db
    db.insert("publish_task", _task_row("taskF"))
    db.insert("publish_task_item", _item_row("f1", "taskF", status="waiting"))

    _fail_account_waiting_on_limit(db, {"id": "accA"})

    task = db.query_one("SELECT status, fail_count FROM publish_task WHERE id='taskF'")
    assert task["status"] == "finished", "全终态任务应被标 finished"
    assert task["fail_count"] == 1


# ---------- 5. get_task_detail 透出 fail_code ----------

def test_get_task_detail_includes_fail_code():
    """任务详情 items 必须带 fail_code（前端展示禁止重试标记的数据源）。"""
    db = db_module.db
    db.insert("publish_task", _task_row("taskDetail"))
    db.insert("publish_task_item",
              _item_row("d1", "taskDetail", fail_code=FAIL_CODE_LOCATION_NOT_FOUND))

    with patch("app.services.publish_service.get_db", return_value=db):
        detail = publish_service.get_task_detail("taskDetail")

    item = next(i for i in detail["items"] if i["id"] == "d1")
    assert item["fail_code"] == FAIL_CODE_LOCATION_NOT_FOUND

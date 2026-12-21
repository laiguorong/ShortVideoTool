# -*- coding: utf-8 -*-
"""v50 #auto-remove-added：拉取任务自动移除加库标记开关。

覆盖：
1. 迁移：fresh DB → migrate() → shop_pull_task.auto_remove_added 列就位，存量任务默认 0；
   _apply_v50 幂等；旧列名 auto_unlist 自动改名且保留原值。
2. CRUD：create_task / update_task 正确写入 auto_remove_added。
3. _upsert_shop 自动移除加库标记（真实生产代码，非仿真）：
   - 勾选 + 本次无佣金 + 原已加库 → 更新时 is_added_to_library=0、added_time=NULL；
   - 未勾选 → 原加库状态不变；
   - 有佣金 → 原加库状态不变；
   - 未加库 → 不产生"取消加库"动作（added_time 保持 NULL）；
   - 新入库门店 → 不受影响。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.db import database as db_module
from app.db import migrations
from app.db.utils import fill_common_fields, new_id
from app.services import selection_service


@pytest.fixture(autouse=True)
def _init_db():
    tmp = Path(tempfile.mkdtemp(prefix="dt_v50_"))
    (tmp / "db").mkdir(parents=True, exist_ok=True)
    db_path = tmp / "db" / "short_video_tools.db"
    db_module.init_db(db_path)
    migrations.migrate(db_module.db)
    # _get_shop_columns 模块级缓存：每个测试新 DB 需清空，否则沿用旧表列集合
    selection_service._SHOP_COLS_CACHE = None
    yield db_module.db


def _columns(db, table: str) -> set[str]:
    return {r["name"] for r in db.query_all(f"PRAGMA table_info({table})")}


def _shop_row(poi_id: str, is_cps: int = 0, added: int = 0) -> dict:
    r = {
        "id": new_id(), "poi_id": poi_id, "name": f"店-{poi_id}",
        "is_cps": is_cps, "is_added_to_library": added,
        "spu_count": 0, "cps_spu_count": 0, "delivery_spu_count": 0,
        "detail_fetched": 0,
    }
    fill_common_fields(r, is_insert=True)
    return r


def _pulled(poi_id: str, is_cps: int) -> dict:
    """模拟 merge_poi_to_shop_dict 输出（本次拉到 is_cps）。"""
    return {"poi_id": poi_id, "name": f"店-{poi_id}", "is_cps": is_cps}


# ---------- 1. 迁移 ----------

def test_v50_migrate_adds_auto_remove_added_column():
    db = db_module.db
    assert "auto_remove_added" in _columns(db, "shop_pull_task")
    assert db.user_version() >= 50
    # 存量行默认 0（不自动移除加库标记）
    r = {
        "id": new_id(), "task_name": "old", "keyword": "火锅",
        "cities": "[]", "account_id": "acc1", "interval_config": "{}",
        "status": "enabled",
    }
    fill_common_fields(r, is_insert=True)
    db.insert("shop_pull_task", r)
    row = db.query_one(
        "SELECT auto_remove_added FROM shop_pull_task WHERE id=?", (r["id"],))
    assert row["auto_remove_added"] == 0


def test_v50_idempotent():
    migrations._apply_v50(db_module.db)
    migrations._apply_v50(db_module.db)
    assert "auto_remove_added" in _columns(db_module.db, "shop_pull_task")


def test_v50_renames_legacy_auto_unlist_keeping_value():
    """已跑过旧 v50（列名 auto_unlist）的库：兜底改名且保留原值 1。"""
    db = db_module.db
    r = {
        "id": new_id(), "task_name": "old", "keyword": "火锅",
        "cities": "[]", "account_id": "acc1", "interval_config": "{}",
        "status": "enabled",
    }
    fill_common_fields(r, is_insert=True)
    db.insert("shop_pull_task", r)
    db.execute("ALTER TABLE shop_pull_task RENAME COLUMN auto_remove_added TO auto_unlist")
    db.execute("UPDATE shop_pull_task SET auto_unlist=1")
    migrations._ensure_critical_columns(db)
    assert "auto_unlist" not in _columns(db, "shop_pull_task")
    assert "auto_remove_added" in _columns(db, "shop_pull_task")
    row = db.query_one(
        "SELECT auto_remove_added FROM shop_pull_task WHERE id=?", (r["id"],))
    assert row["auto_remove_added"] == 1


# ---------- 2. CRUD ----------

def _task_body(name: str, auto_remove_added: bool) -> dict:
    return {
        "task_name": name, "keyword": "火锅", "cities": [],
        "account_id": "acc1", "interval": {"type": "hour", "value": 6},
        "auto_remove_added": auto_remove_added,
    }


def test_create_task_persists_auto_remove_added():
    created = selection_service.create_task(**_task_body("t1", True))
    assert created["auto_remove_added"] == 1
    row = db_module.db.query_one(
        "SELECT auto_remove_added FROM shop_pull_task WHERE id=?", (created["id"],))
    assert row["auto_remove_added"] == 1


def test_update_task_persists_auto_remove_added():
    created = selection_service.create_task(**_task_body("t2", False))
    assert created["auto_remove_added"] == 0
    updated = selection_service.update_task(created["id"], auto_remove_added=True)
    assert updated["auto_remove_added"] == 1
    row = db_module.db.query_one(
        "SELECT auto_remove_added FROM shop_pull_task WHERE id=?", (created["id"],))
    assert row["auto_remove_added"] == 1


# ---------- 3. _upsert_shop 自动移除加库标记 ----------

def _added_row(db) -> dict:
    return db.query_one(
        "SELECT is_added_to_library, added_time FROM shop WHERE poi_id='p1'")


def test_auto_remove_added_when_no_commission():
    db = db_module.db
    db.insert("shop", _shop_row("p1", is_cps=1, added=1))
    db.execute("UPDATE shop SET added_time='2026-01-01 00:00:00' WHERE poi_id='p1'")

    selection_service._upsert_shop(_pulled("p1", is_cps=0), auto_remove_added=True)

    row = _added_row(db)
    assert row["is_added_to_library"] == 0
    assert row["added_time"] is None


def test_auto_remove_added_off_keeps_added():
    db = db_module.db
    db.insert("shop", _shop_row("p1", is_cps=1, added=1))
    db.execute("UPDATE shop SET added_time='2026-01-01 00:00:00' WHERE poi_id='p1'")

    selection_service._upsert_shop(_pulled("p1", is_cps=0), auto_remove_added=False)

    row = _added_row(db)
    assert row["is_added_to_library"] == 1
    assert row["added_time"] == "2026-01-01 00:00:00"


def test_auto_remove_added_keeps_added_when_has_commission():
    db = db_module.db
    db.insert("shop", _shop_row("p1", is_cps=0, added=1))
    db.execute("UPDATE shop SET added_time='2026-01-01 00:00:00' WHERE poi_id='p1'")

    selection_service._upsert_shop(_pulled("p1", is_cps=1), auto_remove_added=True)

    row = _added_row(db)
    assert row["is_added_to_library"] == 1
    assert row["added_time"] == "2026-01-01 00:00:00"


def test_auto_remove_added_noop_when_not_added():
    db = db_module.db
    db.insert("shop", _shop_row("p1", is_cps=1, added=0))

    selection_service._upsert_shop(_pulled("p1", is_cps=0), auto_remove_added=True)

    row = _added_row(db)
    assert row["is_added_to_library"] == 0
    assert row["added_time"] is None


def test_auto_remove_added_ignores_new_shop():
    db = db_module.db
    action, _ = selection_service._upsert_shop(
        _pulled("p1", is_cps=0), auto_remove_added=True)
    assert action == "new"
    row = _added_row(db)
    assert row["is_added_to_library"] == 0
    assert row["added_time"] is None

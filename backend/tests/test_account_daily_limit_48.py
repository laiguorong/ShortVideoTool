# -*- coding: utf-8 -*-
"""v48 #account-daily-limit：账号每天发布数量上限。

覆盖：
1. 迁移：v1 建表 + user_version=47 → migrate() 跑 v48 → account.daily_publish_limit
   列就位，存量行默认 75；重复执行幂等（值不被冲掉）。
2. 服务层 update_daily_limit：存在 → update_by_id 写入；不存在 → 404。
3. 请求模型校验：1-75 通过，0 / 76 拒绝。
4. list_accounts SELECT 带新列（前端向导靠它回显默认值）。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.db import database as db_module
from app.db import migrations
from app.models.account import UpdateDailyLimitRequest
from app.services import account_service


def _fresh_db() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="dt_v48_"))
    (tmp / "db").mkdir(parents=True, exist_ok=True)
    db_path = tmp / "db" / "short_video_tools.db"
    db_module.init_db(db_path)
    return db_path


def _columns(db, table: str) -> set[str]:
    rows = db.query_all(f"PRAGMA table_info({table})")
    return {r["name"] for r in rows}


def _insert_account(db, acc_id: str, limit_clause: str = "") -> None:
    db.execute(
        "INSERT INTO account(id, douyin_id, cookie_encrypted, create_time, update_time) "
        "VALUES (?, ?, 'enc', '2026-12-12 00:00:00', '2026-12-12 00:00:00')"
        + limit_clause,
        (acc_id, f"dy_{acc_id}"),
    )


def test_v48_migrate_adds_column_with_default_75():
    """fresh DB → v1 建表 → version=47 → migrate() 只跑 v48 → 列就位 + 默认 75。"""
    _fresh_db()
    db = db_module.db

    v1_ddl = next(d for v, d in migrations.MIGRATIONS if v == 1)
    db.executescript(v1_ddl)
    db.set_user_version(47)

    # 迁移前没有该列
    assert "daily_publish_limit" not in _columns(db, "account")

    migrations.migrate(db)

    # 注意：migrate 跑到当前最新版（v48 之后已有 v49 fail-code），断言下界而非精确版本
    assert db.user_version() >= 48, f"user_version 应 >= 48，实际 {db.user_version()}"
    assert "daily_publish_limit" in _columns(db, "account"), "v48 未加 daily_publish_limit 列"

    # 存量行（迁移前插入的语义 = 不带该列）默认 75
    _insert_account(db, "acc_old")
    row = db.query_one(
        "SELECT daily_publish_limit FROM account WHERE id=?", ("acc_old",))
    assert row["daily_publish_limit"] == 75, "默认值应为 75"


def test_v48_idempotent_preserves_custom_value():
    """_apply_v48 重复执行不报错，且不冲掉用户已改的值。"""
    _fresh_db()
    db = db_module.db
    db.executescript(next(d for v, d in migrations.MIGRATIONS if v == 1))

    migrations._apply_v48(db)
    _insert_account(db, "acc_a")
    db.execute("UPDATE account SET daily_publish_limit=30 WHERE id=?", ("acc_a",))

    # 重跑（模拟 user_version 被重置后再次执行）
    migrations._apply_v48(db)
    migrations._apply_v48(db)

    row = db.query_one("SELECT daily_publish_limit FROM account WHERE id=?", ("acc_a",))
    assert row["daily_publish_limit"] == 30, "重复迁移不应冲掉自定义上限"


def test_update_daily_limit_writes_value():
    """存在 → update_by_id 写入 daily_publish_limit。"""
    mock_db = MagicMock()
    mock_db.query_one.return_value = {"id": "acc1"}

    with patch("app.services.account_service.get_db", return_value=mock_db):
        account_service.update_daily_limit("acc1", 30)

    mock_db.update_by_id.assert_called_once_with("account", "acc1",
                                                 {"daily_publish_limit": 30})


def test_update_daily_limit_missing_account_404():
    """账号不存在 → HTTPException 404（不静默假成功）。"""
    mock_db = MagicMock()
    mock_db.query_one.return_value = None

    with patch("app.services.account_service.get_db", return_value=mock_db):
        with pytest.raises(HTTPException) as exc:
            account_service.update_daily_limit("nope", 30)

    assert exc.value.status_code == 404
    mock_db.update_by_id.assert_not_called()


def test_update_daily_limit_request_validation():
    """Pydantic 边界：1/75 合法，0/76 拒绝（与向导 1-75 口径一致）。"""
    assert UpdateDailyLimitRequest(limit=1).limit == 1
    assert UpdateDailyLimitRequest(limit=75).limit == 75
    with pytest.raises(ValidationError):
        UpdateDailyLimitRequest(limit=0)
    with pytest.raises(ValidationError):
        UpdateDailyLimitRequest(limit=76)


def test_list_accounts_sql_includes_new_column():
    """list_accounts 的 SELECT 必须带 daily_publish_limit（向导回显的数据源）。"""
    mock_db = MagicMock()
    mock_db.query_page.return_value = {"list": [], "total": 0}

    with patch("app.services.account_service.get_db", return_value=mock_db), \
         patch("app.services.account_service.get_data_dir", return_value=Path(tempfile.mkdtemp())):
        account_service.list_accounts()

    sql = mock_db.query_page.call_args[0][0]
    assert "daily_publish_limit" in sql, f"list_accounts SELECT 缺新列：{sql}"

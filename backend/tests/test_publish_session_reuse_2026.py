# -*- coding: utf-8 -*-
"""2026-12-17 发布优化：同账号浏览器会话复用（不引入并发、不碰指纹）。

覆盖：
1. PublishBrowserSession.open/publish_one/close 生命周期 + close 幂等。
2. 同会话连发 2 条：每条重新 goto，且第 2 条 click 时看不到第 1 条的 create_v2 响应
   （变异敏感：删掉 publish_one 开头的 self._network_log = [] 本测试会变红）。
3. _publish_one_task 按账号分组：同账号 N 条明细用同一会话（open 一次 / publish N 次
   / close 一次），账号组之间串行；plan_time 交错也不影响分组。
4. 会话打开失败降级：_open_publish_session 抛错 → inner 走老路径（session=None），
   不因会话失败改变原错误语义。
5. 无 session 时 inner 调 client.publish_video（原路径保留）。

测试直接驱动生产代码（mock 只替换浏览器/IO 边界），无仿真副本。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.db import database as db_module
from app.db import migrations
from app.db.utils import now_str
from app.services import publish_service
from app.core.douyin.publish_actions import PublishBrowserSession


@pytest.fixture(autouse=True)
def _init_db():
    tmp = Path(tempfile.mkdtemp(prefix="psess_"))
    (tmp / "db").mkdir(parents=True, exist_ok=True)
    db_module.init_db(tmp / "db" / "short_video_tools.db")
    migrations.migrate(db_module.db)
    yield db_module.db


def _fake_info():
    info = MagicMock()
    info.start_ts = None
    info.progress = ""
    # MagicMock 的缺省属性都是 truthy MagicMock：这些必须显式赋真实值，
    # 否则 raise_for_cancel 误判取消、cache 时间戳比较抛 TypeError。
    info.cancel_requested = False
    info.cache_task_status = None
    info.cache_task_status_last_ts = 0.0
    return info


def _seed_task(items: list[tuple[str, str, str]], task_status="running", video_path=""):
    """items: [(item_id, account_id, plan_time)] → 建 task + account + 明细。

    明细走 video_dir 模式；默认 video_path 为空，mock 会话/inner 的测试不真发视频。
    test_inner_without_session_uses_client 需传真实 video_path。
    """
    d = db_module.db
    tid = "task_publish_1"
    d.execute(
        """INSERT INTO publish_task
           (id, task_name, project_ids_json, account_ids_json, shop_ids_json,
            per_account_count, start_time, interval_minutes, status, create_time, update_time)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (tid, "会话复用测试", "[]", "[]", "[]", 10,
         "2026-12-17 10:00:00", 60, task_status, now_str(), now_str()))
    accs = set()
    for iid, aid, _pt in items:
        accs.add(aid)
    for aid in accs:
        d.execute(
            """INSERT INTO account
               (id, douyin_id, cookie_encrypted, status, create_time, update_time)
               VALUES (?,?,?,?,?,?)""",
            (aid, aid, "x", "normal", now_str(), now_str()))
    for iid, aid, pt in items:
        d.execute(
            """INSERT INTO publish_task_item
               (id, task_id, plan_time, account_id, project_id, video_id, shop_id,
                status, source, video_path, create_time, update_time)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (iid, tid, pt, aid, "p", "v", "", "waiting", "video_dir",
             video_path, now_str(), now_str()))
    return tid


# ---------- 1. 会话生命周期 + 每条日志隔离 + close 幂等 ----------

def test_session_lifecycle_and_log_isolation():
    """每条 publish_one 重新 goto；network_log 每条重置；close 幂等。"""
    s = PublishBrowserSession(
        profile_dir=Path("/tmp/fake_profile"),
        headless=True,
        account_dir=Path(tempfile.mkdtemp(prefix="psess_accdir_")),
    )
    page = MagicMock()
    ctx = MagicMock()
    ctx.new_page.return_value = page
    pw = MagicMock()
    pw.chromium.launch_persistent_context.return_value = ctx

    with patch("playwright.sync_api.sync_playwright") as sp:
        sp.return_value.start.return_value = pw
        s.open()

        # 模拟上一条发布残留的响应
        s._network_log.append({"url": "https://douyin.com/aweme/create_v2", "body_full": "old"})
        # 用最小 mock 走 publish_one 的前半段（goto 后找不到文件输入框即返回）
        page.locator.return_value.first.wait_for.side_effect = RuntimeError("no input")
        r1 = s.publish_one(video_path=Path("/tmp/a.mp4"), title="t",
                           declaration="d", location="")
        assert r1["success"] is False and r1["message"] == "no_file_input"

        # 关键：上一条的 create_v2 已被清空，不会混进本条判断
        assert s._network_log == [], "每条视频必须重置 response 日志"

        s.close()
        s.close()  # 幂等
        ctx.close.assert_called_once()
        pw.stop.assert_called_once()
        # 每条都重新进上传页
        assert page.goto.call_count == 1


# ---------- 2. 按账号分组：同账号共用一次会话 ----------

def test_worker_groups_by_account_and_reuses_session():
    """3 条明细 A1,B1,A2（plan_time 交错）→ 账号 A/B 各开一次会话，组内连发。"""
    d = db_module.db
    tid = _seed_task([
        ("i_a1", "acc_A", "2026-12-17 10:01:00"),
        ("i_b1", "acc_B", "2026-12-17 10:02:00"),
        ("i_a2", "acc_A", "2026-12-17 10:03:00"),
    ])
    info = _fake_info()

    # 每个 mock 会话记录 open/close 与 publish 次数
    sessions: dict[str, MagicMock] = {}

    def _open_side_effect(account):
        aid = account["id"]
        sess = MagicMock()
        sess.publish_one.return_value = {
            "success": True, "online_video_id": "1234567890", "message": "ok"}
        sessions[aid] = sess
        return sess

    def _inner_side_effect(item_id, inf, session=None):
        # 把本次 inner 用到的会话记到明细上，验证 A1/A2 用同一个会话对象
        aid = d.query_one("SELECT account_id FROM publish_task_item WHERE id=?", (item_id,))["account_id"]
        seen.setdefault(aid, []).append(session)
        d.update_by_id("publish_task_item", item_id, {"status": "success"})
        return "success"

    seen: dict[str, list] = {}

    with patch.object(publish_service, "_open_publish_session", side_effect=_open_side_effect), \
         patch.object(publish_service, "_publish_one_item_inner", side_effect=_inner_side_effect):
        result = publish_service._publish_one_task(tid, info)

    assert result == "success", result
    # 两个账号各开一次会话
    assert set(sessions) == {"acc_A", "acc_B"}
    for sess in sessions.values():
        sess.close.assert_called_once()
    # A1、A2 拿到的是同一个会话对象；B1 是另一个
    assert seen["acc_A"][0] is seen["acc_A"][1], "同账号多条明细必须复用同一会话"
    assert seen["acc_A"][0] is not seen["acc_B"][0], "不同账号必须不同会话"


# ---------- 3. 组内失败不中断同账号后续 + 账号处理顺序 ----------

def test_group_failure_does_not_stop_same_account_and_order():
    """A1 失败后 A2 仍用同一会话继续；账号处理顺序按最早 plan_time（A 先 B 后）。"""
    d = db_module.db
    tid = _seed_task([
        ("i_a1", "acc_A", "2026-12-17 10:01:00"),
        ("i_b1", "acc_B", "2026-12-17 10:02:00"),
        ("i_a2", "acc_A", "2026-12-17 10:03:00"),
    ])
    info = _fake_info()
    order: list[str] = []

    def _open_side_effect(account):
        aid = account["id"]
        order.append(aid)
        return MagicMock()

    def _inner_side_effect(item_id, inf, session=None):
        d.update_by_id("publish_task_item", item_id, {
            "status": "failed" if item_id == "i_a1" else "success"})
        return "failed" if item_id == "i_a1" else "success"

    with patch.object(publish_service, "_open_publish_session", side_effect=_open_side_effect), \
         patch.object(publish_service, "_publish_one_item_inner", side_effect=_inner_side_effect):
        result = publish_service._publish_one_task(tid, info)

    assert result == "partial", result
    assert order == ["acc_A", "acc_B"], f"账号处理顺序应按最早 plan_time：{order}"
    # A2 状态应为 success——证明 A1 失败后同账号后续没有被跳过
    assert d.query_one("SELECT status FROM publish_task_item WHERE id='i_a2'")["status"] == "success"


# ---------- 4. 会话打开失败 → 降级老路径（session=None） ----------

def test_session_open_failure_falls_back_to_legacy_path():
    """_open_publish_session 抛错 → inner 收到 session=None，按老路径处理。"""
    d = db_module.db
    tid = _seed_task([("i_a1", "acc_A", "2026-12-17 10:01:00")])
    info = _fake_info()
    seen_session = []

    def _inner_side_effect(item_id, inf, session=None):
        seen_session.append(session)
        d.update_by_id("publish_task_item", item_id, {"status": "success"})
        return "success"

    with patch.object(publish_service, "_open_publish_session",
                      side_effect=RuntimeError("profile 缺失")), \
         patch.object(publish_service, "_publish_one_item_inner", side_effect=_inner_side_effect):
        result = publish_service._publish_one_task(tid, info)

    assert result == "success", result
    assert seen_session == [None], "会话失败必须降级 session=None"


# ---------- 5. inner 无 session 走 client.publish_video ----------

def test_inner_without_session_uses_client():
    """inner(session=None) 仍调用 client.publish_video（原路径未破坏）。"""
    d = db_module.db
    video = Path(tempfile.mkdtemp(prefix="psess_vid_")) / "v.mp4"
    video.write_bytes(b"fake")
    tid = _seed_task([("i_a1", "acc_A", "2099-12-17 10:01:00")], video_path=str(video))
    d.execute("UPDATE publish_task_item SET status='publishing' WHERE id='i_a1'")
    info = _fake_info()

    fake_client = MagicMock()
    fake_client.publish_video.return_value = {
        "success": True, "online_video_id": "1234567890", "message": "ok"}

    with patch("app.services.video_dir_service.move_to_published", return_value=str(video)), \
         patch.object(publish_service, "get_douyin_client", return_value=fake_client), \
         patch.object(publish_service.account_service, "get_cookie", return_value="ck"), \
         patch.object(publish_service, "creation_service") as cs, \
         patch.object(publish_service, "_write_publish_record", return_value="rec"), \
         patch.object(publish_service, "_inc_shop_publish_count"):
        cs.random_text.side_effect = lambda *a, **k: "标题"
        result = publish_service._publish_one_item_inner("i_a1", info)

    assert result == "success", result
    fake_client.publish_video.assert_called_once()


# ---------- 6. 连发 2 条：每条独立 goto + network_log 隔离（变异敏感） ----------

def test_two_publishes_reload_page_and_isolate_log():
    """同会话连发 2 条：每条重新 goto，且第 2 条看不到第 1 条的 create_v2 响应。

    直接驱动 PublishBrowserSession.publish_one 两次（生产代码），只 mock 浏览器与
    IO 边界。关键断言：
    - page.goto 调用 2 次（每条都重新进上传页，不复用上一条表单）；
    - 第 2 条 click 时传入的 network_log 不含第 1 条的 create_v2 记录。

    变异敏感：删掉 publish_one 开头的 `self._network_log = []` → 第 1 条的
    create_v2 残留 → 本测试断言失败。
    """
    s = PublishBrowserSession(
        profile_dir=Path("/tmp/fake_profile_2pub"),
        headless=True,
        account_dir=Path(tempfile.mkdtemp(prefix="psess_2pub_")),
    )
    page = MagicMock()
    ctx = MagicMock()
    ctx.new_page.return_value = page
    pw = MagicMock()
    pw.chromium.launch_persistent_context.return_value = ctx

    # 拦截 click_publish_and_capture：记录它拿到的 network_log 快照，注入本条的 create_v2
    captured_logs: list[list[dict]] = []
    item_ids = iter(["111111111", "222222222"])

    def _click(_page, mode, network_log, **kwargs):
        # 快照：click 调用那一刻日志的样子（此时应只有本条、且干净）
        captured_logs.append(list(network_log))
        oid = next(item_ids)
        network_log.append({"url": "https://douyin.com/aweme/create_v2",
                            "body_full": f'{{"item_id":"{oid}"}}',
                            "sc_status_code": 0})
        return oid

    with patch("playwright.sync_api.sync_playwright") as sp, \
         patch("app.core.douyin.publish_actions.safe_screenshot"), \
         patch("app.core.douyin.publish_actions.dismiss_unfinished_banner"), \
         patch("app.core.douyin.publish_actions.wait_upload_done", return_value=True), \
         patch("app.core.douyin.publish_actions.fill_title"), \
         patch("app.core.douyin.publish_actions.set_self_declaration"), \
         patch("app.core.douyin.publish_actions.set_schedule"), \
         patch("app.core.douyin.publish_actions.set_allow_save"), \
         patch("app.core.douyin.publish_actions.click_publish_and_capture",
               side_effect=_click):
        sp.return_value.start.return_value = pw
        s.open()

        # 第 1 条：成功后日志里留下它的 create_v2
        r1 = s.publish_one(video_path=Path("/tmp/one.mp4"), title="t1",
                           declaration="d", location="")
        assert r1["online_video_id"] == "111111111"
        assert any("create_v2" in r.get("url", "") for r in s._network_log), \
            "前置条件：第 1 条应在日志里留下 create_v2"

        # 第 2 条：若 publish_one 未重置日志，第 1 条残留会带进来
        r2 = s.publish_one(video_path=Path("/tmp/two.mp4"), title="t2",
                           declaration="d", location="")
        assert r2["online_video_id"] == "222222222"

        s.close()

    # 每条都重新进上传页（不复用上一条的已填表单）
    assert page.goto.call_count == 2, "连发 2 条应 goto 上传页 2 次"
    # 第 2 条 click 时拿到的日志必须是干净的：不含第 1 条的 item_id
    assert len(captured_logs) == 2
    assert "111111111" not in str(captured_logs[1]), \
        f"第 2 条不应看到第 1 条的 create_v2 响应：{captured_logs[1]}"

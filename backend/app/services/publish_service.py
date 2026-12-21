# -*- coding: utf-8 -*-
"""发布中心服务（F-05）：发布任务排期、明细状态机、执行发布、发布记录留痕（F-06）。

状态机（F-05-R6 / 附录 10.1）：
明细 waiting → publishing → success / failed；waiting ⇄ suspended（账号失效挂起/恢复）；waiting → cancelled。

#待生成（v50）：confirm 时成品池不够的项目，明细落 pending_generate（video_id 为空），
发布 worker 启动时先在该项目现场生成视频、回填 video_id 并转 waiting，再走原发布流程。
生成与发布都在发布任务内完成；取消任务只改 task.status，明细状态与视频占用均保留。
"""

import json
import random
import threading
from datetime import datetime, timedelta
from pathlib import Path

from loguru import logger

from app.core import notifier
from app.core.douyin import get_douyin_client, LoginInvalidError, RiskControlError
from app.db import get_db
from app.db.utils import now_str
from app.services import account_service, creation_service
from app.services.publish_schedule import (
    IntroSpec, ProjectSpec, ScheduleConfig, ScheduleOverflowError,
    VideoDirProjectSpec, VideoDirScheduleConfig, VideoDirScheduleItem,
    build_schedule, build_video_dir_schedule,
)
from app.services.task_service import _fmt_hms, raise_for_cancel, task_service, interruptible_sleep, _TaskCancelled
from app.services.video_dir_service import scan_video_dir as _scan_video_dir

# 发布失败重试上限（F-05-R4）
MAX_RETRY = 3
# 任务重试的最小计划时间间隔：plan_time 距 now 不足该阈值 → 直接关闭，不可重试
RETRY_MIN_GAP_HOURS = 2

# #待生成（v50）：成品池不足时明细的挂起状态；video_id 为空，发布 worker 内先生成再回填转 waiting
ITEM_STATUS_PENDING_GENERATE = "pending_generate"
# 现场生成失败的 fail_reason 标记——retry 据此判"该重新生成"而非"重新发布"
# （不能仅凭 video_id 空判定：老数据/视频目录模式也可能为空，会误伤）
_PENDING_GEN_FAIL_PREFIX = "自动生成"

# ---------- #fail-code 失败代码（v49）----------
# 语义：publish_task_item.fail_code 为空 → 允许重试；非空 → 禁止重试（永久失败）。
# 仅对两类失败打码：门店查不到、发布接口返回发布上限（用户拍板 2026-12-12）。
FAIL_CODE_LOCATION_NOT_FOUND = "LOCATION_NOT_FOUND"   # 门店查不到
FAIL_CODE_PUBLISH_LIMIT = "PUBLISH_LIMIT"             # 发布上限（抖音侧次数耗尽）

# 关键字 → 失败代码。匹配对象是 publish_actions 返回的 message 原文：
#   门店：f"门店查不到：门店名称 'X' 在抖音 POI 搜索结果中未找到"
#   上限：f"抖音拒绝发布：status_code=-2158 msg=次数已达到上限..."（status_msg 也可能是
#         "已达上限"/"投稿次数已达上限"等变体，见 publish_actions._FAIL_MSG_KEYWORDS）
_LOCATION_FAIL_KEYWORDS = ("门店查不到", "LocationNotFoundError", "POI 搜索结果中未找到")
_PUBLISH_LIMIT_FAIL_KEYWORDS = (
    "已达上限",            # 覆盖 次数已达到上限 / 投稿次数已达上限 / 已达上限
    "次数已达到上限",
    "发布上限",
    "-2158",              # 抖音 create_v2 次数上限 status_code
)


def _classify_fail_code(message: str | None) -> str:
    """按失败信息归类失败代码；归不上类返回 ''（= 允许重试）。

    只对门店查不到 / 发布上限打码，其余失败（内容违规、超时、网络异常等）
    一律返回 ''，保持现状可重试。匹配不区分大小写（status_code=-2158 可能
    混在任意位置的 msg 里）。
    """
    if not message:
        return ""
    msg = str(message)
    if any(kw in msg for kw in _LOCATION_FAIL_KEYWORDS):
        return FAIL_CODE_LOCATION_NOT_FOUND
    if any(kw in msg for kw in _PUBLISH_LIMIT_FAIL_KEYWORDS):
        return FAIL_CODE_PUBLISH_LIMIT
    return ""


# ---------- 任务创建（F-05.1 / F-05-R1） ----------

# 默认字段值（#413 发布管理重设计）
_DEFAULT_DECLARATION = "ai_generated"   # ai_generated / none
_DEFAULT_ALLOW_DOWNLOAD = 0
# #calc_mode：迁移期保留旧字段 fallback 默认值（仅作 schema 默认 / 旧列兼容，不再被业务硬编码写入）
_DEFAULT_SAME_INTERVAL = 60
_DEFAULT_DIFF_INTERVAL = 10
# #calc_mode：新字段默认值
_DEFAULT_SCHEDULE_MODE = "balanced"
_DEFAULT_VIDEO_DIR_SCHEDULE_MODE = "fixed"  # 视频目录模式默认 fixed（用户场景）
_DEFAULT_FIXED_INTERVAL = 10
_DEFAULT_BALANCED_STEP = 60


def _parse_flexible(s: str) -> datetime:
    """#420：兼容无秒（yyyy-MM-dd HH）与带秒两种格式（旧 [旧] create_task 接口透传历史草稿）。"""
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(f"时间格式无法解析：{s}（应为 yyyy-MM-dd HH:mm）")


def _target_day() -> datetime:
    """目标日期：当前时间未超过 5 点（00:00-04:59）用今天，达到/超过 5 点用明天。
    与前端 PublishWizardDialog.targetDate() 口径一致。"""
    now = datetime.now()
    return now if now.hour < 5 else now + timedelta(days=1)


def _default_start_end() -> tuple[str, str]:
    """默认起始 = 目标日期 07:00，结束 = 目标日期 22:00。"""
    target_day = _target_day()
    start = target_day.replace(hour=7, minute=0, second=0, microsecond=0)
    end = target_day.replace(hour=22, minute=0, second=0, microsecond=0)
    return (start.strftime("%Y-%m-%d %H:%M:%S"),
            end.strftime("%Y-%m-%d %H:%M:%S"))


def _default_task_name() -> str:
    """统一任务名（新建/复制同口径）：发布任务_MMDD_时间戳后5位。
    MMDD 按目标日期取；时间戳后 5 位与前端 Date.now() % 100000 对齐。"""
    target_day = _target_day()
    suffix = int(datetime.now().timestamp() * 1000) % 100000
    return f"发布任务_{target_day.strftime('%m%d')}_{suffix}"


def _serialize_per_account_json(
    per_acc: list | tuple,
    daily_limit_mode: str,
    fallback_schedule_mode: str,
    fallback_fixed_min: int,
    fallback_balanced_min: int,
) -> str:
    """#fix-calc-mode-per-acc-save：save_draft 入 daily_limit_per_account_json 的统一序列化。

    - 推荐形态 list[dict]（来自路由层 model_dump()）：含 account_id / limit / schedule_mode /
      fixed_interval_min / balanced_step_min。daily_limit_mode='per_account' 时写完整 4 字段；
      'global' 时只取 account_id + limit（保持原行为）。
    - 兼容形态 list[tuple[str, int]]：取 account_id + limit，schedule_mode / interval 字段
      走顶层 fallback（旧测试/旧调用方不会因签名变更挂掉）。
    - 老数据 interval_min 单字段（#save_draft 老版本写了 interval_min，但当前调用方不再传）
      也兜底兼容。

    返回:
        JSON 字符串，可直接写 daily_limit_per_account_json 列。
    """
    if not per_acc:
        return json.dumps([], ensure_ascii=False)
    # 兼容旧 tuple 形态：list[dict] 的第一项是 dict，反之 tuple
    if isinstance(per_acc[0], dict):
        records: list[dict] = []
        for r in per_acc:
            entry: dict = {
                "account_id": r["account_id"],
                "limit": int(r["limit"]),
            }
            if daily_limit_mode == "per_account":
                entry["schedule_mode"] = (
                    r.get("schedule_mode") or fallback_schedule_mode
                )
                entry["fixed_interval_min"] = int(
                    r.get("fixed_interval_min")
                    or r.get("interval_min")  # 老数据兼容
                    or fallback_fixed_min
                )
                entry["balanced_step_min"] = int(
                    r.get("balanced_step_min")
                    or r.get("interval_min")  # 老数据兼容
                    or fallback_balanced_min
                )
            records.append(entry)
        return json.dumps(records, ensure_ascii=False)
    # tuple 形态（旧路径）
    return json.dumps(
        [{"account_id": aid, "limit": lim} for aid, lim in per_acc],
        ensure_ascii=False,
    )


def _resolve_intros(project_id: str) -> list[dict]:
    """取项目所有启用的简介 + 话题，顺序按 create_time。"""
    from app.services import publish_intro_service
    rows = publish_intro_service.list_intros(project_id)
    return [r for r in rows if r.get("enabled", 1)]


def _resolve_project_shops(project_id: str) -> list[str]:
    """取项目当前可发布的门店 ID 列表（绑定的 ∩ is_added=1 ∩ is_cps=1，按 sort_order）。

    #444：业务硬约束——未加库 / 无佣金的店不能进入发布流程。
    #445：preview/confirm 用此集合判断 draft 勾的店是否仍可发布。
    """
    from app.services import publish_intro_service
    rows = publish_intro_service.list_project_shops(project_id)
    return [r["shop_id"] for r in rows]


def _resolve_raw_project_shop_ids(project_id: str) -> set[str]:
    """取项目已绑定门店 ID 全集（不过滤 is_added/is_cps；用于 extra_in_draft 检测）。

    #445：用于检测 draft 勾的店是否曾绑定项目但已被彻底移除（区别于 stale_in_draft 的"业务失效"）。
    """
    d = get_db()
    return {r["shop_id"] for r in d.query_all(
        "SELECT shop_id FROM project_shop WHERE project_id=?",
        (project_id,))}


def _resolve_schedule_fields(src: dict) -> tuple[str, int, int, int | None]:
    """#calc_mode：三字段 + same_project_interval_min 统一解析（三处共用，保证 fallback 链一致）。

    行为：
    - schedule_mode：None → 'fixed'（is None 检查，避免 0/false 陷阱）
    - fixed_interval_min：None → _DEFAULT_FIXED_INTERVAL
    - balanced_step_min：None → fallback 到 same_project_interval_min（仍 None）→ _DEFAULT_BALANCED_STEP
    - same_project_interval_min：None → None（保留 None，由调用方按需走 DEFAULT）

    Returns:
        (schedule_mode, fixed_interval_min, balanced_step_min, same_project_interval_min)
    """
    schedule_mode = src.get("schedule_mode") if src.get("schedule_mode") is not None else _DEFAULT_VIDEO_DIR_SCHEDULE_MODE
    fixed_interval_min = (
        int(src["fixed_interval_min"]) if src.get("fixed_interval_min") is not None
        else _DEFAULT_FIXED_INTERVAL
    )
    balanced_step_min = (
        int(src["balanced_step_min"]) if src.get("balanced_step_min") is not None
        else (int(src["same_project_interval_min"]) if src.get("same_project_interval_min") is not None
              else _DEFAULT_BALANCED_STEP)
    )
    same_proj = src.get("same_project_interval_min")
    same_project_interval_min = int(same_proj) if same_proj is not None else None
    return schedule_mode, fixed_interval_min, balanced_step_min, same_project_interval_min


def save_draft(task_name: str,
               projects_payload: list[dict],
               account_ids: list[str],
               daily_limit_mode: str,
               daily_limit_global: int,
               # #fix-calc-mode-per-acc-save：原 list[tuple[str, int]] → list[dict]
               # 路由层从 Pydantic DailyLimitEntry 直接 model_dump() 过来，带 5 个字段：
               # account_id / limit / schedule_mode / fixed_interval_min / balanced_step_min
               # 老 tuple 形态也兼容（调用方不传 mode 时走顶层 fallback）
               daily_limit_per_account: list[dict] | list[tuple[str, int]] = (),
               start_time: str | None = None,
               end_time: str | None = None,
               # #calc_mode 新字段（默认 balanced 60min，向后兼容旧调用）
               schedule_mode: str = _DEFAULT_SCHEDULE_MODE,
               fixed_interval_min: int = _DEFAULT_FIXED_INTERVAL,
               balanced_step_min: int = _DEFAULT_BALANCED_STEP,
               # 旧字段保留（向后兼容旧调用，balanced_step_min 优先）
               same_project_interval_min: int = _DEFAULT_SAME_INTERVAL,
               diff_project_interval_min: int = _DEFAULT_DIFF_INTERVAL,
               declaration: str = _DEFAULT_DECLARATION,
               allow_download: bool = False,
               task_id: str | None = None,
               # #418：视频目录模式字段
               project_source: str = "project",
               video_dirs: list[dict] | None = None,
               manual_shops: dict[str, list[dict]] | None = None,
               # 视频简介-按项目一一对应：{dir_id: [str, ...]}
               manual_intros: dict[str, list[str]] | None = None) -> dict:
    """保存草稿（#413 拆分版）：写 publish_task(status=draft)，不展开明细。

    R12 修：传 task_id 时改为 UPDATE（用于 wizard 回退后重保存），
    否则 INSERT 新 draft。
    参数:
        projects_payload: [{"project_id": str, "shop_ids": [..], "intro_ids": [..]}, ...]
            shop_ids / intro_ids 是用户在前端勾选的顺序（可选；为空时回查项目绑定）
        daily_limit_per_account：list[dict]（推荐）或 list[tuple[str, int]]（兼容旧调用）
            dict 推荐形态：
              {"account_id": str, "limit": int,
               "schedule_mode": "fixed"|"balanced",
               "fixed_interval_min": int, "balanced_step_min": int}
            daily_limit_mode='per_account' 时入 daily_limit_per_account_json 完整保存；
            daily_limit_mode='global' 时 JSON 也保存但只取 account_id+limit（保持原行为）。
        #calc_mode：schedule_mode / fixed_interval_min / balanced_step_min 三个新字段；
            旧调用只传 same/diff_project_interval_min 也兼容——会落 balanced_step_min。
    返回:
        {"task_id": str, "draft": True}
    """
    if not account_ids:
        raise ValueError("账号列表不能为空")
    # #418：视频目录模式 project_source='video_dir' 时不强制 projects_payload 非空
    if project_source != "video_dir" and not projects_payload:
        raise ValueError("项目列表不能为空")
    if project_source == "video_dir" and not video_dirs:
        raise ValueError("视频目录列表不能为空")

    d = get_db()
    default_start, default_end = _default_start_end()
    start_time = start_time or default_start
    end_time = end_time or default_end

    # 账号校验
    for aid in account_ids:
        acc = d.query_one("SELECT status FROM account WHERE id=? AND deleted=0", (aid,))
        if not acc:
            raise ValueError("账号不存在")
        if acc["status"] != "normal":
            raise ValueError("账号非正常状态，请先处理登录态")

    # #calc_mode 兼容旧调用：如果 caller 只传了 same_project_interval_min，未传 balanced_step_min（仍为 None/默认 60），
    # 把 same_project_interval_min 当作 balanced_step_min 写库（旧行为等价）。
    # 注意：显式传 balanced_step_min=60 的合法输入不应被旧字段覆盖——下方判断用 None 占位 sentinel 不够，
    # 改用「balanced_step_min 未显式传入」的标志位。
    # 由于函数签名是 `balanced_step_min: int = _DEFAULT_BALANCED_STEP`，无法区分"传了 60"与"用默认 60"；
    # 这里采取保守策略：仅当 same_project_interval_min 非默认 60 时才覆盖 balanced_step_min，
    # 避免 caller 主动传 60 时被 silent 覆盖。
    if same_project_interval_min != _DEFAULT_SAME_INTERVAL:
        # 旧调用方显式传了 same_project_interval_min（旧参数路径），把它写到 balanced_step_min
        balanced_step_min = same_project_interval_min
    # interval_minutes 列保留（兼容旧 UI 读出）
    interval_minutes_value = fixed_interval_min if schedule_mode == "fixed" else balanced_step_min

    if task_id:
        # UPDATE 路径：仅允许 draft 状态覆盖
        cur = d.query_one("SELECT status FROM publish_task WHERE id=? AND deleted=0", (task_id,))
        if not cur:
            raise ValueError(f"草稿 {task_id} 不存在")
        if cur["status"] != "draft":
            raise ValueError(f"任务状态 {cur['status']} 不可覆盖（仅 draft 可重新保存）")
        d.update_by_id("publish_task", task_id, {
            "task_name": task_name,
            "project_ids_json": json.dumps([p["project_id"] for p in projects_payload]),
            "account_ids_json": json.dumps(account_ids),
            "shop_ids_json": json.dumps([]),
            "per_account_count": daily_limit_global if daily_limit_mode == "global" else 0,
            "start_time": start_time,
            "interval_minutes": interval_minutes_value,
            "shop_assign_mode": "round",
            "status": "draft",
            "end_time": end_time,
            "daily_limit_mode": daily_limit_mode,
            "daily_limit_global": daily_limit_global,
            # #fix-calc-mode-per-acc-save：per_account 时写入完整 4 字段（含 schedule_mode + 两个 interval）
            "daily_limit_per_account_json": _serialize_per_account_json(
                daily_limit_per_account, daily_limit_mode,
                schedule_mode, fixed_interval_min, balanced_step_min),
            # #calc_mode 新字段
            "schedule_mode": schedule_mode,
            "fixed_interval_min": fixed_interval_min,
            "balanced_step_min": balanced_step_min,
            # 旧字段保留
            "same_project_interval_min": same_project_interval_min,
            "diff_project_interval_min": diff_project_interval_min,
            "declaration": declaration,
            "allow_download": 1 if allow_download else 0,
            "projects_payload_json": json.dumps(projects_payload, ensure_ascii=False),
            # #418：视频目录模式字段
            "project_source": project_source,
            "video_dirs_json": json.dumps(video_dirs or [], ensure_ascii=False),
            "manual_shops_json": json.dumps(manual_shops or {}, ensure_ascii=False),
            "manual_intros_json": json.dumps(manual_intros or {}, ensure_ascii=False),
        })
        return {"task_id": task_id, "draft": True}

    # INSERT 路径（首次落草稿）
    # interval_minutes 字段 deprecated（#413 审查 #23）：保留以兼容旧记录；
    # 新逻辑读 schedule_mode / fixed_interval_min / balanced_step_min。
    new_task_id = d.insert("publish_task", {
        "task_name": task_name,
        "project_ids_json": json.dumps([p["project_id"] for p in projects_payload]),
        "account_ids_json": json.dumps(account_ids),
        "shop_ids_json": json.dumps([]),
        "per_account_count": daily_limit_global if daily_limit_mode == "global" else 0,
        "start_time": start_time,
        "interval_minutes": interval_minutes_value,
        "shop_assign_mode": "round",
        "status": "draft",
        "end_time": end_time,
        "daily_limit_mode": daily_limit_mode,
        "daily_limit_global": daily_limit_global,
        # #fix-calc-mode-per-acc-save：per_account 时写入完整 4 字段（含 schedule_mode + 两个 interval）
        "daily_limit_per_account_json": _serialize_per_account_json(
            daily_limit_per_account, daily_limit_mode,
            schedule_mode, fixed_interval_min, balanced_step_min),
        # #calc_mode 新字段
        "schedule_mode": schedule_mode,
        "fixed_interval_min": fixed_interval_min,
        "balanced_step_min": balanced_step_min,
        # 旧字段保留
        "same_project_interval_min": same_project_interval_min,
        "diff_project_interval_min": diff_project_interval_min,
        "declaration": declaration,
        "allow_download": 1 if allow_download else 0,
        # #418：视频目录模式字段
        "project_source": project_source,
        "video_dirs_json": json.dumps(video_dirs or [], ensure_ascii=False),
        "manual_shops_json": json.dumps(manual_shops or {}, ensure_ascii=False),
        "manual_intros_json": json.dumps(manual_intros or {}, ensure_ascii=False),
    })
    d.update_by_id("publish_task", new_task_id, {
        "projects_payload_json": json.dumps(projects_payload, ensure_ascii=False),
    })
    return {"task_id": new_task_id, "draft": True}


def preview_task(task_id: str) -> dict:
    """计算排期预览（#413）：不入库、不占成品。"""
    d = get_db()
    task = d.query_one("SELECT * FROM publish_task WHERE id=? AND deleted=0", (task_id,))
    if not task:
        raise ValueError("任务不存在")
    if task["status"] not in ("draft", "running", "paused", "finished"):
        raise ValueError(f"任务状态 {task['status']} 不支持预览")

    projects_payload = json.loads(task.get("projects_payload_json") or "[]")
    if not projects_payload:
        raise ValueError("草稿缺少项目配置")

    # 构造 ScheduleConfig（#413 审查 #2：回查结果固化到 projects_payload_json，
    # 避免下次 preview 拿到最新绑定而与用户预期不一致）
    projects: list[ProjectSpec] = []
    payload_dirty = False
    # #439 + #445：B 方案——提交前校验 draft 与 DB 一致性，收集 stale_in_draft / extra_in_draft
    # 给前端 wizard 拦截使用，避免 stale 草稿带病进入排期
    validation_warnings: list[dict] = []
    for p in projects_payload:
        project_id = p["project_id"]
        # #438 修：之前用 `p.get("shop_ids") or _resolve_project_shops(...)`，
        # `or` 把空 list 视为 falsy → fallback 到 DB 全部绑定（含 wizard step3 未显示/未选的店）。
        # 改为：明确 None 才 fallback（兼容旧草稿缺字段）；空 list = 用户意图（虽 canAdvance 阻止）。
        shop_ids_payload = p.get("shop_ids")
        if shop_ids_payload is None:
            shop_ids = _resolve_project_shops(project_id)
            p["shop_ids"] = shop_ids
            payload_dirty = True
            logger.warning(
                "[preview] 项目 {} draft.shop_ids 缺失，fallback 到 DB 全部 {} 家: {}",
                project_id, len(shop_ids), shop_ids)
        else:
            shop_ids = shop_ids_payload
            # #445：可发布集合 = project_shop 绑定 ∩ is_added=1 ∩ is_cps=1
            publishable_shops = set(_resolve_project_shops(project_id))
            draft_set = set(shop_ids)
            # stale_in_draft：draft 勾的但当前不可用
            stale_in_draft = [s for s in shop_ids if s not in publishable_shops]
            # extra_in_draft：draft 勾的店曾绑定项目但已被彻底移除
            raw_binding = _resolve_raw_project_shop_ids(project_id)
            extra_in_draft = [s for s in shop_ids if s not in raw_binding]
            db_shop_ids = _resolve_project_shops(project_id)
            logger.info(
                "[preview] 项目 {} draft.shop_ids={} ({}) / publishable={} ({}) / raw_binding={}",
                project_id, shop_ids, len(shop_ids),
                db_shop_ids, len(db_shop_ids), len(raw_binding))
            if stale_in_draft:
                logger.warning(
                    "[preview] 项目 {} draft 中 {} 家店当前不可用（被取消加库/无佣金/解除绑定）: {}",
                    project_id, len(stale_in_draft), stale_in_draft)
            if extra_in_draft:
                logger.warning(
                    "[preview] 项目 {} draft 中 {} 家店已彻底解除绑定: {}",
                    project_id, len(extra_in_draft), extra_in_draft)
            # #439：非空时收集到 warnings 返回给前端
            if stale_in_draft or extra_in_draft:
                validation_warnings.append({
                    "project_id": project_id,
                    "stale_in_draft": stale_in_draft,
                    "extra_in_draft": extra_in_draft,
                })
        # 简介字段同样改为 None 才 fallback
        intro_ids_payload = p.get("intro_ids")
        if intro_ids_payload is None:
            intro_ids = [r["id"] for r in _resolve_intros(project_id)]
            p["intro_ids"] = intro_ids
            payload_dirty = True
        else:
            intro_ids = intro_ids_payload
        if not shop_ids:
            raise ValueError(f"项目 {project_id} 门店为空")
        # #456：视频简介允许为空（前端不勾选/不输入 → intro_ids=[] → 表示不添加视频简介）
        # 不再 raise；ProjectSpec.intros=() 视为有效配置

        # 简介表查 topics
        all_intros = {r["id"]: r for r in _resolve_intros(project_id)}
        intros: list[IntroSpec] = []
        for iid in intro_ids:
            row = all_intros.get(iid)
            if not row:
                continue
            topics = row.get("topics") or []
            intros.append(IntroSpec(id=row["id"], content=row["content"], topics=tuple(topics)))

        # 门店名/类目查 shop（用于快照，但 preview 不入快照——仅 items 返回）
        projects.append(ProjectSpec(
            id=project_id, title="",
            shop_ids=tuple(shop_ids), intros=tuple(intros),
            shop_names=tuple(p.get("shop_names") or []),
            shop_cities=tuple(p.get("shop_cities") or []),
            shop_poi_ids=tuple(p.get("shop_poi_ids") or [])))

    # 每天上限解析（#413 审查 #9：避免 None/0 误判——显式 None 检查）
    if task["daily_limit_mode"] == "global":
        per_acc = ()
        per_acc_sched = ()
        gl = task["daily_limit_global"]
        global_lim = 0 if gl is None else int(gl)
    else:
        raw = json.loads(task.get("daily_limit_per_account_json") or "[]")
        per_acc = tuple((r["account_id"], int(r["limit"])) for r in raw)
        # #596：从 DB JSON 读 per_account 算模式 + 4 元组 (老记录无这俩字段 → fallback balanced 60/10)
        per_acc_sched = tuple(
            (r["account_id"],
             r.get("schedule_mode") or _DEFAULT_SCHEDULE_MODE,
             int(r.get("fixed_interval_min") or _DEFAULT_FIXED_INTERVAL),
             int(r.get("balanced_step_min") or _DEFAULT_BALANCED_STEP))
            for r in raw
        )
        global_lim = 0

    # C6 修：dirty 写回改事务内，原子保证
    if payload_dirty:
        with d.transaction():
            d.update_by_id("publish_task", task_id, {
                "projects_payload_json": json.dumps(projects_payload, ensure_ascii=False),
            })

    cfg = ScheduleConfig(
        account_ids=tuple(json.loads(task["account_ids_json"])),
        projects=tuple(projects),
        daily_limit_mode=task["daily_limit_mode"],
        daily_limit_global=global_lim,
        daily_limit_per_account=per_acc,
        # #596：per_account 下从 DB JSON 读回每账号算模式 + 间隔
        daily_limit_per_account_schedule=per_acc_sched,
        start_time=task["start_time"],
        end_time=task["end_time"],
        # #calc_mode：优先新字段，旧字段 fallback（用 is None 避免 0 陷阱）
        schedule_mode=task.get("schedule_mode") if task.get("schedule_mode") is not None else _DEFAULT_SCHEDULE_MODE,
        fixed_interval_min=int(task["fixed_interval_min"]) if task.get("fixed_interval_min") is not None else _DEFAULT_FIXED_INTERVAL,
        balanced_step_min=int(task["balanced_step_min"]) if task.get("balanced_step_min") is not None else (
            int(task["same_project_interval_min"]) if task.get("same_project_interval_min") is not None else _DEFAULT_BALANCED_STEP
        ),
        same_project_interval_min=task.get("same_project_interval_min"),
        diff_project_interval_min=task.get("diff_project_interval_min"),
    )
    try:
        items, stats = build_schedule(cfg)
    except ScheduleOverflowError as e:
        return {"task_id": task_id, "overflow": True, "message": str(e),
                "items": [], "stats": {},
                "validation": {"warnings": validation_warnings, "has_warnings": bool(validation_warnings)}}

    return {
        "task_id": task_id,
        "overflow": False,
        "items": [
            {
                "account_id": it.account_id,
                "project_id": it.project_id,
                "shop_id": it.shop_id,
                "intro_id": it.intro_id,
                "intro_content": it.intro_content,
                "intro_topics": list(it.intro_topics),
                "plan_time": it.plan_time,
                # #596：preview 阶段把每条的算模式 + 间隔带上（confirm 路径 INSERT 时直接取用）
                "schedule_mode": it.schedule_mode,
                "interval_min": it.interval_min,
            }
            for it in items
        ],
        "stats": {
            "total": stats.total,
            "by_account": stats.by_account,
            "by_project": stats.by_project,
        },
        # #439：draft 与 DB 一致性校验结果，供前端 wizard 拦截/提示
        "validation": {
            "warnings": validation_warnings,
            "has_warnings": bool(validation_warnings),
        },
    }


def _confirm_task_from_video_dir(task: dict) -> dict:
    """#418：从 publish_task(video_dir) 重建 payload 调 _confirm_video_dir。

    旧 draft（status=draft）处理：先物理删旧 task 行（items + task_id），
    再 INSERT 新 running 任务。返回的 task_id 是新任务的 ID（与旧 draft 不同）。
    """
    import json as _json
    # #calc_mode：统一解析三字段（None 检查 + balanced→same→DEFAULT fallback）
    schedule_mode, fixed_interval_min, balanced_step_min, same_project_interval_min = _resolve_schedule_fields(task)
    payload = {
        "task_name": task["task_name"],
        "account_ids": _json.loads(task["account_ids_json"] or "[]"),
        "daily_limit_mode": task["daily_limit_mode"] or "global",
        "daily_limit_global": task["daily_limit_global"] or 0,
        "daily_limit_per_account": _json.loads(task.get("daily_limit_per_account_json") or "[]"),
        "start_time": task["start_time"],
        "end_time": task["end_time"],
        # #calc_mode：三字段透传用户原始选择；same_project_interval_min 也透传（中段 fallback 需要）
        "schedule_mode": schedule_mode,
        "fixed_interval_min": fixed_interval_min,
        "balanced_step_min": balanced_step_min,
        "same_project_interval_min": same_project_interval_min,
        "declaration": task.get("declaration") or _DEFAULT_DECLARATION,
        "allow_download": bool(task.get("allow_download")),
        "project_source": "video_dir",
        "video_dirs": _json.loads(task.get("video_dirs_json") or "[]"),
        "manual_shops": _json.loads(task.get("manual_shops_json") or "{}"),
        # 视频简介-按项目一一对应：从 DB JSON 还原 {dir_id: [str, ...]}
        "manual_intros": _json.loads(task.get("manual_intros_json") or "{}"),
    }
    d = get_db()
    old_task_id = task["id"]
    result = _confirm_video_dir(payload)
    # 旧 draft 物理删除（之前 _confirm_video_dir 不会清）
    try:
        d.execute("DELETE FROM publish_task_item WHERE task_id=?", (old_task_id,))
        d.execute("DELETE FROM publish_task WHERE id=?", (old_task_id,))
    except Exception as exc:
        logger.warning("[confirm_task-video-dir] 删除旧 draft {} 失败: {}", old_task_id, exc)
    return result


def confirm_task(task_id: str) -> dict:
    """确认草稿 → 落库明细 + 占成品 + draft→running。

    #418：视频目录模式走 _confirm_video_dir 旁路；不走 generated_video 占用。
    """
    d = get_db()
    task = d.query_one("SELECT * FROM publish_task WHERE id=? AND deleted=0", (task_id,))
    if not task:
        raise ValueError("任务不存在")
    if task["status"] != "draft":
        raise ValueError(f"任务状态 {task['status']} 不可确认（仅 draft 可确认）")
    # #418：视频目录模式早返回（不走 preview_task / 水量校验 / 占成品）
    if (task.get("project_source") or "project") == "video_dir":
        return _confirm_task_from_video_dir(task)

    preview = preview_task(task_id)
    if preview.get("overflow"):
        raise ValueError(preview.get("message") or "时间窗不足")

    items = preview["items"]
    # 水量校验 #待生成 v50：与 confirm_task_direct 对齐——按项目核对可生成数能否补缺口
    need_by_project: dict[str, int] = {}
    for it in items:
        pid = it["project_id"]
        need_by_project[pid] = need_by_project.get(pid, 0) + 1
    for pid, need_p in need_by_project.items():
        idle_p = d.query_one(
            "SELECT COUNT(*) AS c FROM generated_video WHERE project_id=? AND status='idle'",
            (pid,))["c"]
        gap = need_p - idle_p
        if gap <= 0:
            continue
        gen_avail = creation_service.combination_available(pid)["available"]
        if gen_avail < gap:
            raise ValueError(
                f"[水量] 项目「{pid}」需 {need_p} 条，现有成品 {idle_p} 条、可生成 {gen_avail} 条，"
                f"合计仍缺 {gap - gen_avail} 条。请减少发布数量或补充该项目素材"
            )
    project_ids_set = set(need_by_project)

    # 按 (project_id, create_time) 顺序取用成品
    with d.transaction():
        inserted = 0
        cursor: dict[str, list[dict]] = {}
        for pid in project_ids_set:
            cursor[pid] = d.query_all(
                "SELECT * FROM generated_video WHERE project_id=? AND status='idle' ORDER BY create_time",
                (pid,))
        for it in items:
            pool = cursor.get(it["project_id"]) or []
            # #待生成 v50：成品池空落 pending_generate，不抛错，由发布 worker 现场生成回填
            video = pool.pop(0) if pool else None
            # 取门店名快照（#413 审查 #10：缺门店→清晰报错，不抛 KeyError）
            shop = d.query_one("SELECT * FROM shop WHERE id=? AND deleted=0", (it["shop_id"],))
            if not shop:
                raise ValueError(f"门店 {it['shop_id']} 不存在或已删除")
            intro_row = None
            if it["intro_id"]:
                # #456：intro_id 为空表示「不添加视频简介」，跳过 DB 查询
                intro_row = d.query_one(
                    "SELECT content FROM video_intro WHERE id=? AND deleted=0",
                    (it["intro_id"],))
                if not intro_row:
                    raise ValueError(f"简介 {it['intro_id']} 不存在或已删除")
            d.insert("publish_task_item", {
                "task_id": task_id,
                "plan_time": it["plan_time"],
                "account_id": it["account_id"],
                "project_id": it["project_id"],
                "video_id": video["id"] if video else "",
                "shop_id": it["shop_id"],
                "intro_id": it["intro_id"],
                "intro_snapshot": intro_row["content"] if intro_row else it["intro_content"],
                "topics_snapshot": json.dumps(it["intro_topics"], ensure_ascii=False),
                "declaration": task["declaration"],
                "allow_download": task["allow_download"],
                "status": "waiting" if video else ITEM_STATUS_PENDING_GENERATE,
                # #596：preview 阶段已带算模式 + 间隔（按账号从 cfg 写出）；老 preview 数据可能缺这俩字段 → fallback balanced 60
                "schedule_mode": it.get("schedule_mode") or _DEFAULT_SCHEDULE_MODE,
                "interval_min": int(it.get("interval_min") or _DEFAULT_BALANCED_STEP),
            })
            if video:
                d.execute("UPDATE generated_video SET status='occupied' WHERE id=?", (video["id"],))
            inserted += 1
        # #v42：status='running' 时若 started_at 仍为空则写入（first-running-at 语义）——
        # 不能用 update_by_id（仅支持 `?` 占位符），这里直接 execute 配合 COALESCE
        d.execute(
            "UPDATE publish_task SET status='running', "
            "started_at=COALESCE(started_at, ?), "
            "per_account_count=?, update_time=? WHERE id=?",
            (now_str(), inserted // max(len(json.loads(task["account_ids_json"])), 1),
             now_str(), task_id))
    # #confirm-kickoff：事务外立即派发任务下全部 waiting 明细（绕开 plan_time<=now gate）
    try:
        kicked = dispatch_all_waiting(task_id)
        logger.info("[publish] 任务 {} 实时派发 {} 条", task_id, kicked)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[publish] 任务 {} 实时派发失败: {}", task_id, exc)

    return {"task_id": task_id, "item_count": inserted, "running": True}


# ---------- #441 直传 payload 版预览/确认（wizard 临时化） ----------

def _resolve_projects_payload(payload: dict) -> tuple[list, list]:
    """#441：从 payload.projects 构造 ProjectSpec 列表 + 收集 warnings（draft vs DB 不一致）。
    纯函数 + 只读；不写 DB，不依赖 task_id。
    入参 payload: DraftRequest 序列化后的 dict，含 projects=[{project_id, shop_ids, intro_ids}]
    返回 (projects, warnings)
    - projects: list[ProjectSpec] 给 build_schedule 用
    - warnings: list[{project_id, stale_in_draft, extra_in_draft}]
    """
    projects: list[ProjectSpec] = []
    warnings: list[dict] = []
    projects_payload = payload.get("projects") or []
    for p in projects_payload:
        project_id = p["project_id"]
        # shop_ids: None 才 fallback 到 DB（兼容旧 wizard）；空 list 报错（前端 canAdvance 阻止）
        shop_ids_payload = p.get("shop_ids")
        if shop_ids_payload is None:
            shop_ids = _resolve_project_shops(project_id)
        else:
            shop_ids = shop_ids_payload
            # #445：可发布集合 = project_shop 绑定 ∩ is_added=1 ∩ is_cps=1
            publishable_shops = set(_resolve_project_shops(project_id))
            draft_set = set(shop_ids)
            # stale_in_draft：draft 勾的但当前不可用（被取消加库 / 无佣金 / 解除绑定）
            stale_in_draft = [s for s in shop_ids if s not in publishable_shops]
            # extra_in_draft：draft 勾的店曾绑定项目但已被彻底移除（区别于 stale_in_draft 的业务失效）
            raw_binding = _resolve_raw_project_shop_ids(project_id)
            extra_in_draft = [s for s in shop_ids if s not in raw_binding]
            if stale_in_draft or extra_in_draft:
                warnings.append({
                    "project_id": project_id,
                    "stale_in_draft": stale_in_draft,
                    "extra_in_draft": extra_in_draft,
                })
        # intro_ids 同样
        intro_ids_payload = p.get("intro_ids")
        if intro_ids_payload is None:
            intro_ids = [r["id"] for r in _resolve_intros(project_id)]
        else:
            intro_ids = intro_ids_payload
        if not shop_ids:
            raise ValueError(f"项目 {project_id} 门店列表为空")
        # #456：视频简介允许为空（前端不勾/不输入 → intro_ids=[]），
        # 下方 intros 循环自然得到 intros=()，下游排期层用占位 intro_id='' 渲染
        # 构造 IntroSpec（取 content + topics）
        # #453：DB 优先（list 模式 / 含 enabled=0），DB miss 时回退到 payload 内的 content。
        # manual 模式：intro_id 是前端稳定 uuid `intro_<pid>_<idx>`，DB 必 miss，全走 fallback。
        # list 模式：intro_id 是 video_intro.id，正常命中；万一 enabled=0 也命中（不再被 _resolve_intros 过滤）。
        from app.services import publish_intro_service
        all_intros_raw = {r["id"]: r for r in publish_intro_service.list_intros(project_id)}
        payload_intro_contents = p.get("intro_contents") or []
        payload_intro_topics = p.get("intro_topics") or []
        intros: list[IntroSpec] = []
        for idx, iid in enumerate(intro_ids):
            row = all_intros_raw.get(iid)
            if row and not row.get("deleted"):
                topics = row.get("topics") or []
                intros.append(IntroSpec(id=row["id"], content=row["content"], topics=tuple(topics)))
                continue
            # #453 fallback：manual 模式 / enabled=0（list_intros 仍返回，未删）
            content = payload_intro_contents[idx] if idx < len(payload_intro_contents) else ""
            topics_raw = payload_intro_topics[idx] if idx < len(payload_intro_topics) else ""
            if isinstance(topics_raw, str):
                try:
                    topics_tuple = tuple(json.loads(topics_raw) or [])
                except (json.JSONDecodeError, TypeError):
                    topics_tuple = ()
            elif isinstance(topics_raw, list):
                topics_tuple = tuple(topics_raw)
            else:
                topics_tuple = ()
            if not content:
                # #456：content 为空（manual 模式未传 / list 模式 DB miss 且 payload 未补）→
                # 静默跳过此 intro；intros=() 合法，由排期层用占位 intro_id='' 渲染
                continue
            intros.append(IntroSpec(id=iid, content=content, topics=topics_tuple))
        projects.append(ProjectSpec(
            id=project_id, title="",
            shop_ids=tuple(shop_ids), intros=tuple(intros),
            shop_names=tuple(p.get("shop_names") or []),
            shop_cities=tuple(p.get("shop_cities") or []),
            shop_poi_ids=tuple(p.get("shop_poi_ids") or [])))
    return projects, warnings


# ---------- #418 视频目录模式辅助函数 ----------

def _build_video_dir_specs(payload: dict) -> list:
    """把 payload.video_dirs + payload.manual_shops 转成 VideoDirProjectSpec 列表。"""
    from app.services.publish_schedule import VideoDirProjectSpec
    video_dirs_in = payload.get("video_dirs") or []
    manual_shops_in = payload.get("manual_shops") or {}
    if not video_dirs_in:
        raise ValueError("[项目] 视频目录列表不能为空")
    specs = []
    for vd in video_dirs_in:
        abs_path = vd.get("abs_path") or ""
        if not abs_path:
            raise ValueError(f"[项目] 视频目录 {vd.get('id')} 路径为空")
        info = _scan_video_dir(abs_path)
        dir_id = vd.get("id") or abs_path
        shops = manual_shops_in.get(dir_id) or []
        if not shops:
            raise ValueError(f"[门店] 目录 {info['dir_name']} 必须至少输入一家门店")
        shop_names = tuple(s.get("name") for s in shops if s.get("name"))
        if not shop_names:
            raise ValueError(f"[门店] 目录 {info['dir_name']} 门店名称不能为空")
        specs.append(VideoDirProjectSpec(
            id=dir_id,
            title=info["dir_name"],
            abs_path=info["abs_path"],
            video_paths=tuple(info["video_files"]),
            shop_names=shop_names,
        ))
    return specs


def _validate_payload_video_dir(payload: dict) -> None:
    """#418 视频目录模式硬校验（账号 + 时间窗）。"""
    if not payload.get("account_ids"):
        raise ValueError("[账号] 账号列表不能为空")
    d = get_db()
    for aid in payload["account_ids"]:
        acc = d.query_one("SELECT status FROM account WHERE id=? AND deleted=0", (aid,))
        if not acc:
            raise ValueError(f"[账号] 账号 {aid} 不存在")
        if acc["status"] != "normal":
            raise ValueError(f"[账号] 账号 {acc.get('nickname') or aid} 非正常状态")
    default_start, default_end = _default_start_end()
    start_time = payload.get("start_time") or default_start
    end_time = payload.get("end_time") or default_end
    if start_time >= end_time:
        raise ValueError("[时间] 结束时间必须晚于起始时间")
    # #597：video_dir 模式同样校验起始时间不能是过去（confirm 路径已走 _validate_payload 兜底；
    # 这里再加硬校验以保护直接 confirm-direct video_dir 的路径）
    try:
        start_dt = _parse_flexible(start_time)
    except ValueError as e:
        raise ValueError(f"[时间] {e}") from None
    if start_dt <= datetime.now():
        raise ValueError(
            f"[时间] 起始时间必须晚于当前（起始 {start_dt.strftime('%Y-%m-%d %H:%M')}，"
            f"当前 {datetime.now().strftime('%Y-%m-%d %H:%M')}），请重新选择"
        )


def _preview_video_dir(payload: dict) -> dict:
    """#418 视频目录模式 preview。"""
    # #293：先 normalize 把 account_snapshots → account_ids，否则 video_dir 模式早返回时无 account_ids
    _normalize_payload(payload)
    if not payload.get("account_ids"):
        raise ValueError("[账号] 账号列表不能为空")
    default_start, default_end = _default_start_end()
    start_time = payload.get("start_time") or default_start
    end_time = payload.get("end_time") or default_end
    if payload["daily_limit_mode"] == "global":
        per_acc = ()
        global_lim = int(payload.get("daily_limit_global") or 0)
        per_acc_sched = ()
    else:
        per_acc_raw = payload.get("daily_limit_per_account") or []
        per_acc = tuple((r["account_id"], int(r["limit"])) for r in per_acc_raw)
        # #596：per_account 下每账号独立算模式 + 4 元组 (老记录无这俩字段 → fallback fixed 10/balanced 60)
        per_acc_sched = tuple(
            (r["account_id"],
             r.get("schedule_mode") or _DEFAULT_VIDEO_DIR_SCHEDULE_MODE,
             int(r.get("fixed_interval_min") or _DEFAULT_FIXED_INTERVAL),
             int(r.get("balanced_step_min") or _DEFAULT_BALANCED_STEP))
            for r in per_acc_raw
        )
        global_lim = 0
    # #calc_mode：统一解析三字段（与 _confirm_video_dir / _confirm_task_from_video_dir 共用）
    schedule_mode, fixed_interval_min, balanced_step_min, _ = _resolve_schedule_fields(payload)
    specs = _build_video_dir_specs(payload)
    cfg = VideoDirScheduleConfig(
        account_ids=tuple(payload["account_ids"]),
        video_dirs=tuple(specs),
        daily_limit_mode=payload["daily_limit_mode"],
        daily_limit_global=global_lim,
        daily_limit_per_account=per_acc,
        # #596：per_account 下每账号独立算模式 + 间隔
        daily_limit_per_account_schedule=per_acc_sched,
        start_time=start_time,
        end_time=end_time,
        # #calc_mode：三字段透传，与 ScheduleConfig 一致
        schedule_mode=schedule_mode,
        fixed_interval_min=fixed_interval_min,
        balanced_step_min=balanced_step_min,
        # 视频简介-按项目一一对应：payload.manual_intros = {dir_id: [str, ...]}
        manual_intros={
            d.id: tuple(payload.get("manual_intros", {}).get(d.id) or ())
            for d in specs
        },
    )
    try:
        items, stats = build_video_dir_schedule(cfg)
    except ScheduleOverflowError as e:
        # 异常类自带 category（time / video），前端按 category 回退到对应 step
        # message 前缀由异常构造方负责加，confirm 直接透传
        msg = str(e)
        if e.category == "video":
            msg = f"[视频] {msg}"
        else:
            msg = f"[时间] {msg}"
        return {"overflow": True, "type": f"{e.category}_shortage", "message": msg,
                "items": [], "stats": {},
                "validation": {"warnings": [], "has_warnings": False}}
    # 视频目录 id → 目录名 映射（#418：预览项目列显示 dir_name 与 wizard step2 一致）
    dir_name_map = {d.id: d.title for d in cfg.video_dirs}
    # #596：账号→(mode, fixed_min, balanced_min) 映射（4 元组按 mode 取对应字段）
    sched_by_acc = {aid: (mode, fixed_min, balanced_min)
                    for aid, mode, fixed_min, balanced_min in per_acc_sched}
    # #fix-preview-display：账号昵称/备注映射（与项目模式同源 = payload["account_snapshots"]）
    acc_nickname_map: dict[str, str] = {
        a.get("id", ""): (a.get("nickname") or "")
        for a in (payload.get("account_snapshots") or [])
    }
    acc_remark_map: dict[str, str] = {
        a.get("id", ""): (a.get("remark") or "")
        for a in (payload.get("account_snapshots") or [])
    }
    return {
        "overflow": False,
        "items": [
            {
                "account_id": it.account_id,
                "account_nickname": acc_nickname_map.get(it.account_id, ""),
                "account_remark": acc_remark_map.get(it.account_id, ""),
                "project_id": it.project_id,
                "project_title": dir_name_map.get(it.project_id, it.project_id),
                "shop_id": it.shop_name,
                "shop_name": it.shop_name,
                "intro_id": "",
                "intro_content": it.intro_content,
                "intro_topics": [],
                "plan_time": it.plan_time,
                "video_path": it.video_path,
                # #596：per_account 模式带该账号的 mode + 按 mode 取对应 interval；global 模式带顶层
                "schedule_mode": (
                    sched_by_acc[it.account_id][0]
                    if payload["daily_limit_mode"] == "per_account" and it.account_id in sched_by_acc
                    else schedule_mode
                ),
                "interval_min": (
                    (sched_by_acc[it.account_id][1] if sched_by_acc[it.account_id][0] == "fixed"
                     else sched_by_acc[it.account_id][2])
                    if payload["daily_limit_mode"] == "per_account" and it.account_id in sched_by_acc
                    else (fixed_interval_min if schedule_mode == "fixed" else balanced_step_min)
                ),
            }
            for it in items
        ],
        "stats": {
            "total": stats.total,
            "by_account": stats.by_account,
            "by_project": stats.by_directory,
        },
        "task_id": None,
        "validation": {"warnings": [], "has_warnings": False},
    }


def _confirm_video_dir(payload: dict) -> dict:
    """#418 视频目录模式 confirm（#595：明细入库前实时跳过被占视频）。

    - 自构 cfg 设 skip_locked_videos=True；scheduler 选 vp 前现查 DB 跳过被占
    - 全占 → 抛 ScheduleVideoShortageError → 400 给前端
    - 时间窗 / 排期字段统一算一次（之前重复两遍，bug 风险）
    """
    _normalize_payload(payload)
    _validate_payload_video_dir(payload)
    # ===== 公共字段：scheduler cfg 构造 + INSERT 落库共用（统一计算） =====
    specs = _build_video_dir_specs(payload)
    default_start, default_end = _default_start_end()
    start_time = payload.get("start_time") or default_start
    end_time = payload.get("end_time") or default_end
    daily_limit_mode = payload["daily_limit_mode"]
    if daily_limit_mode == "global":
        per_acc: list = []
        per_acc_sched: tuple = ()
        global_lim = int(payload.get("daily_limit_global") or 0)
    else:
        per_acc_raw = payload.get("daily_limit_per_account") or []
        per_acc = [
            {"account_id": r["account_id"], "limit": int(r["limit"])}
            for r in per_acc_raw
        ]
        # #596：per_account 下每账号独立算模式 + 4 元组 (老字段 interval_min 兼容 → 转固定 4 元组)
        per_acc_sched = tuple(
            (r["account_id"],
             r.get("schedule_mode") or _DEFAULT_VIDEO_DIR_SCHEDULE_MODE,
             int(r.get("fixed_interval_min") or r.get("interval_min") or _DEFAULT_FIXED_INTERVAL),
             int(r.get("balanced_step_min") or _DEFAULT_BALANCED_STEP))
            for r in per_acc_raw
        )
        global_lim = 0
    # #calc_mode：四字段（scheduler 用前三，DB 落库用 same_project_interval_min）
    schedule_mode, fixed_interval_min, balanced_step_min, same_project_interval_min = _resolve_schedule_fields(payload)
    # ===== scheduler cfg =====
    cfg = VideoDirScheduleConfig(
        account_ids=tuple(payload["account_ids"]),
        video_dirs=tuple(specs),
        daily_limit_mode=daily_limit_mode,
        daily_limit_global=global_lim,
        daily_limit_per_account=tuple((r["account_id"], int(r["limit"])) for r in per_acc),
        # #596：per_account 下每账号独立算模式 + 间隔
        daily_limit_per_account_schedule=per_acc_sched,
        start_time=start_time,
        end_time=end_time,
        schedule_mode=schedule_mode,
        fixed_interval_min=fixed_interval_min,
        balanced_step_min=balanced_step_min,
        manual_intros={
            d.id: tuple(payload.get("manual_intros", {}).get(d.id) or ())
            for d in specs
        },
        # #595：开启实时跳过被占视频——scheduler 在选 vp 前现查 DB
        skip_locked_videos=True,
    )
    # ===== 事务（默认 deferred）：scheduler + INSERT 在内 =====
    # 桌面端 UI 无并发 confirm，无需 IMMEDIATE 抢写锁；
    # 保留 scheduler 在事务内是为了事务原子性（scheduler 抛错则全部回滚）。
    # 保存 manual_intros 到 JSON（编辑回显 + 历史快照）——按项目一一对应的 dict
    manual_intros_json = json.dumps(payload.get("manual_intros") or {}, ensure_ascii=False)
    d = get_db()
    declaration = payload.get("declaration") or _DEFAULT_DECLARATION
    allow_download = bool(payload.get("allow_download"))
    video_dirs_json = json.dumps(payload.get("video_dirs") or [], ensure_ascii=False)
    manual_shops_json = json.dumps(payload.get("manual_shops") or {}, ensure_ascii=False)
    # #596：账号→(mode, fixed, balanced) 映射（4 元组按 mode 取对应字段），INSERT item 时直接取
    sched_by_acc = {aid: (mode, fixed_min, balanced_min)
                    for aid, mode, fixed_min, balanced_min in per_acc_sched}
    with d.transaction():
        try:
            items, _ = build_video_dir_schedule(cfg)
        except ScheduleOverflowError as e:
            # category: 'video' → [视频] 前缀；'time' → [时间] 前缀
            prefix = "[视频]" if e.category == "video" else "[时间]"
            raise ValueError(f"{prefix} {e}") from e
        # 转 dict（与原 preview['items'] shape 对齐，下游 INSERT 不感知）
        dir_name_map = {d.id: d.title for d in specs}
        items_raw = [
            {
                "account_id": it.account_id,
                "project_id": it.project_id,
                "project_title": dir_name_map.get(it.project_id, it.project_id),
                "shop_id": it.shop_name,
                "shop_name": it.shop_name,
                "intro_id": "",
                "intro_content": it.intro_content,
                "intro_topics": [],
                "plan_time": it.plan_time,
                "video_path": it.video_path,
                # #596：per_account 模式带 mode + 按 mode 取对应 interval；global 模式带顶层
                "_schedule_mode": (
                    sched_by_acc[it.account_id][0]
                    if daily_limit_mode == "per_account" and it.account_id in sched_by_acc
                    else schedule_mode
                ),
                "_interval_min": (
                    (sched_by_acc[it.account_id][1] if sched_by_acc[it.account_id][0] == "fixed"
                     else sched_by_acc[it.account_id][2])
                    if daily_limit_mode == "per_account" and it.account_id in sched_by_acc
                    else (fixed_interval_min if schedule_mode == "fixed" else balanced_step_min)
                ),
            }
            for it in items
        ]
        if not items_raw:
            raise ValueError("[项目] 视频目录模式下无可发布明细")
        task_id = d.insert("publish_task", {
            "task_name": payload["task_name"],
            "account_ids_json": json.dumps(payload["account_ids"], ensure_ascii=False),
            "project_ids_json": json.dumps([it["project_id"] for it in items_raw], ensure_ascii=False),
            "shop_ids_json": json.dumps([]),
            "per_account_count": 0,
            "interval_minutes": fixed_interval_min if schedule_mode == "fixed" else balanced_step_min,
            "start_time": start_time,
            "end_time": end_time,
            # #calc_mode：透传用户实际选择 + 旧字段 fallback（不再硬编码 DEFAULT，保留用户原值）
            "schedule_mode": schedule_mode,
            "fixed_interval_min": fixed_interval_min,
            "balanced_step_min": balanced_step_min,
            "same_project_interval_min": same_project_interval_min if same_project_interval_min is not None else _DEFAULT_SAME_INTERVAL,
            "diff_project_interval_min": _DEFAULT_DIFF_INTERVAL,
            "daily_limit_mode": daily_limit_mode,
            "daily_limit_global": global_lim,
            "daily_limit_per_account_json": json.dumps(per_acc, ensure_ascii=False),
            "declaration": declaration,
            "allow_download": 1 if allow_download else 0,
            "status": "draft",
            "project_source": "video_dir",
            "video_dirs_json": video_dirs_json,
            "manual_shops_json": manual_shops_json,
            "manual_intros_json": manual_intros_json,
            "projects_payload_json": json.dumps([], ensure_ascii=False),
        })
        for it in items_raw:
            d.insert("publish_task_item", {
                "task_id": task_id,
                "plan_time": it["plan_time"],
                "account_id": it["account_id"],
                "project_id": it["project_id"],
                "video_id": "",
                "video_path": it["video_path"],
                # #fix-video-dir-shop-name（v46）：video_dir 模式没真实门店 ID，
                # 之前把店名（如「寿司店」）写到 shop_id 列会让 list_records JOIN miss；
                # 修法：shop_id 留空，店名写 shop_name 列。items_raw 里的 shop_id
                # 实际是 shop_name（items_raw 由 build_video_dir_schedule 填的 it.shop_name）。
                "shop_id": "",
                "shop_name": it["shop_id"],
                "intro_id": "",
                "intro_snapshot": it.get("intro_content") or "",  # #292：写入 manual intro
                "topics_snapshot": "[]",
                "declaration": declaration,
                "allow_download": 1 if allow_download else 0,
                "source": "video_dir",
                "status": "waiting",
                # #596：明细行存算模式 + 间隔（per_account 模式取该账号的；global 模式取顶层）
                "schedule_mode": it["_schedule_mode"],
                "interval_min": it["_interval_min"],
            })
        # #v42：首次进入 running 时写 started_at；用 execute + COALESCE（update_by_id 仅支持 ? 占位符）
        d.execute(
            "UPDATE publish_task SET status='running', "
            "started_at=COALESCE(started_at, ?), "
            "per_account_count=?, update_time=? WHERE id=?",
            (now_str(), len(items_raw) // max(len(payload["account_ids"]), 1), now_str(), task_id))
    # #confirm-kickoff：事务外立即派发任务下全部 waiting 明细（绕开 plan_time<=now gate）
    # 失败仅日志，不回滚 confirm 的成功包
    try:
        kicked = dispatch_all_waiting(task_id)
        logger.info("[publish] 视频目录任务 {} 实时派发 {} 条", task_id, kicked)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[publish] 视频目录任务 {} 实时派发失败: {}", task_id, exc)
    logger.info("[publish] 视频目录任务 {} 落库完成 items={}", task_id, len(items_raw))
    return {"task_id": task_id, "item_count": len(items_raw), "running": True}


def _normalize_payload(payload: dict) -> None:
    """#450：把新形态（project_snapshots + account_snapshots）规整成旧形态字段，
    下游 _soft_validate_payload / _validate_payload / _resolve_projects_payload 不需感知。
    - account_snapshots → account_ids + account_labels（保持顺序）
    - project_snapshots[].shops → projects[].shop_ids + shop_names + shop_cities + shop_poi_ids
    - project_snapshots[].intros（content 文本）→ projects[].intro_ids（每条前端 uuid）+ intro_contents + intro_topics
    #451 简化：pydantic v2 dump 后必为 dict，isinstance 死分支去掉，统一 .get() 兜底。
    """
    account_snaps = payload.get("account_snapshots") or []
    if account_snaps and not payload.get("account_ids"):
        payload["account_ids"] = [a.get("id", "") for a in account_snaps]
        payload["account_labels"] = [
            a.get("nickname") or a.get("remark") or ""
            for a in account_snaps
        ]
    proj_snaps = payload.get("project_snapshots") or []
    if proj_snaps and not payload.get("projects"):
        normalized = []
        for pd in proj_snaps:
            shops = pd.get("shops") or []
            intros = pd.get("intros") or []
            normalized.append({
                "project_id": pd.get("id", ""),
                "project_title": pd.get("title") or "",
                "shop_ids": [s.get("id", "") for s in shops],
                "shop_names": [s.get("name", "") for s in shops],
                "shop_cities": [s.get("city", "") for s in shops],
                "shop_poi_ids": [s.get("poi_id", "") for s in shops],
                # #450：intro_ids 用每条 intro 的 id（前端 uuid）；intro_contents 用 content；
                # intro_topics 用 JSON 字符串，便于日志读
                "intro_ids": [i.get("id", "") for i in intros],
                "intro_contents": [i.get("content", "") for i in intros],
                "intro_topics": [
                    json.dumps(i.get("topics") or [], ensure_ascii=False)
                    for i in intros
                ],
            })
        payload["projects"] = normalized


def _soft_validate_payload(payload: dict) -> None:
    """#445：软校验（preview-direct 阶段使用）。
    仅校验 wizard 必填项 + 账号存在 + 项目存在 + 时间窗；店/intro 业务属性不硬校验（仅 warnings）。
    错误仍带 step prefix（[账号]/[项目]/[时间]），方便前端回退。
    """
    d = get_db()
    # 1. 账号
    account_ids = payload.get("account_ids") or []
    if not account_ids:
        raise ValueError("[账号] 账号列表不能为空")
    marks = ",".join("?" * len(account_ids))
    acc_rows = d.query_all(
        f"SELECT id, status FROM account WHERE id IN ({marks}) AND deleted=0",
        tuple(account_ids))
    acc_status_map = {r["id"]: (r["status"] or "normal") for r in acc_rows}
    for aid in account_ids:
        if aid not in acc_status_map:
            raise ValueError(f"[账号] 账号 {aid} 不存在或已删除")
        if acc_status_map[aid] != "normal":
            raise ValueError(f"[账号] 账号 {aid} 非正常状态，请先处理登录态")
    # 2. 项目
    projects_payload = payload.get("projects") or []
    if not projects_payload:
        raise ValueError("[项目] 项目列表不能为空")
    seen_proj = set()
    for p in projects_payload:
        pid = p["project_id"]
        if pid in seen_proj:
            raise ValueError(f"[项目] 项目 {pid} 重复")
        seen_proj.add(pid)
    proj_marks = ",".join("?" * len(seen_proj))
    proj_rows = d.query_all(
        f"SELECT id, status FROM project WHERE id IN ({proj_marks}) AND deleted=0",
        tuple(seen_proj))
    proj_status_map = {r["id"]: (r["status"] or "normal") for r in proj_rows}
    for pid in seen_proj:
        if pid not in proj_status_map:
            raise ValueError(f"[项目] 项目 {pid} 不存在或已删除")
        if proj_status_map[pid] != "normal":
            raise ValueError(f"[项目] 项目 {pid} 已停用，请重新选择")
    # 3. 时间窗
    default_start, default_end = _default_start_end()
    start_time = payload.get("start_time") or default_start
    end_time = payload.get("end_time") or default_end
    try:
        start_dt = _parse_flexible(start_time)
        end_dt = _parse_flexible(end_time)
    except ValueError as e:
        raise ValueError(f"[时间] {e}") from None
    # #597：起始时间不能是过去——先校验（避免 start 在过去日时，[时间] 同一天先抛掩盖主错误）
    if start_dt <= datetime.now():
        raise ValueError(
            f"[时间] 起始时间必须晚于当前（起始 {start_dt.strftime('%Y-%m-%d %H:%M')}，"
            f"当前 {datetime.now().strftime('%Y-%m-%d %H:%M')}），请重新选择"
        )
    if start_dt.date() != end_dt.date():
        raise ValueError("[时间] 起始/结束时间必须同一天")
    if end_dt <= start_dt:
        raise ValueError("[时间] 结束时间必须晚于起始时间")


def _validate_payload(payload: dict) -> None:
    """#441 + #445：硬校验（confirm-direct 阶段使用）。
    错误信息加 step prefix 让前端决定回退到哪一步：
    - [账号] xxx → step 1
    - [项目] xxx → step 2
    - [门店] xxx → step 3
    - [简介] xxx → step 4
    - [时间] xxx → step 5
    - [排期] xxx → step 5
    """
    d = get_db()
    # 1. 账号（#442：批量查 + 一次性校验 status，None 视为 normal 兜底）
    account_ids = payload.get("account_ids") or []
    if not account_ids:
        raise ValueError("[账号] 账号列表不能为空")
    marks = ",".join("?" * len(account_ids))
    acc_rows = d.query_all(
        f"SELECT id, status FROM account WHERE id IN ({marks}) AND deleted=0",
        tuple(account_ids))
    acc_status_map = {r["id"]: (r["status"] or "normal") for r in acc_rows}
    for aid in account_ids:
        if aid not in acc_status_map:
            raise ValueError(f"[账号] 账号 {aid} 不存在或已删除")
        if acc_status_map[aid] != "normal":
            raise ValueError(f"[账号] 账号 {aid} 非正常状态，请先处理登录态")
    # 2. 项目（#442：批量查）
    projects_payload = payload.get("projects") or []
    if not projects_payload:
        raise ValueError("[项目] 项目列表不能为空")
    seen_proj = set()
    for p in projects_payload:
        pid = p["project_id"]
        if pid in seen_proj:
            raise ValueError(f"[项目] 项目 {pid} 重复")
        seen_proj.add(pid)
    proj_marks = ",".join("?" * len(seen_proj))
    proj_rows = d.query_all(
        f"SELECT id, status FROM project WHERE id IN ({proj_marks}) AND deleted=0",
        tuple(seen_proj))
    proj_status_map = {r["id"]: (r["status"] or "normal") for r in proj_rows}
    for pid in seen_proj:
        if pid not in proj_status_map:
            raise ValueError(f"[项目] 项目 {pid} 不存在或已删除")
        if proj_status_map[pid] != "normal":
            raise ValueError(f"[项目] 项目 {pid} 已停用，请重新选择")
    # 3. 门店（#442 批量查 + #444 加库/佣金校验）
    # 收集所有候选 sid 去重后一次查表
    candidate_shop_ids: set[str] = set()
    for p in projects_payload:
        for sid in (p.get("shop_ids") or []):
            candidate_shop_ids.add(sid)
    # 批量查 deleted / is_added_to_library / is_cps
    shop_meta_map: dict[str, dict] = {}
    if candidate_shop_ids:
        sm = ",".join("?" * len(candidate_shop_ids))
        shop_rows = d.query_all(
            f"SELECT id, deleted, is_added_to_library, is_cps FROM shop WHERE id IN ({sm})",
            tuple(candidate_shop_ids))
        shop_meta_map = {r["id"]: r for r in shop_rows}
    # db_shops 用过滤后的列表（#444 list_project_shops 已 is_added=1 + is_cps=1）
    for p in projects_payload:
        pid = p["project_id"]
        db_shops = set(_resolve_project_shops(pid))
        shop_ids = p.get("shop_ids") or []
        if not shop_ids:
            raise ValueError(f"[门店] 项目 {pid} 至少选择 1 家门店")
        for sid in shop_ids:
            if sid not in db_shops:
                raise ValueError(f"[门店] 门店 {sid} 未绑定到项目 {pid}（或未加库/无佣金），请回第 3 步重新选择")
            meta = shop_meta_map.get(sid)
            if not meta or meta["deleted"]:
                raise ValueError(f"[门店] 门店 {sid} 不存在或已删除，请回第 3 步重新选择")
            # #444：业务硬约束——未加库 / 无佣金的店不能发布（与 #414 drawer UI 过滤对齐）
            if not meta["is_added_to_library"]:
                raise ValueError(f"[门店] 门店 {sid} 未加库，请回第 3 步选择已加库的门店")
            if not meta["is_cps"]:
                raise ValueError(f"[门店] 门店 {sid} 无佣金，请回第 3 步选择有佣金的门店")
    # 4. 简介（#442：批量查 deleted/enabled）
    candidate_intro_ids: set[str] = set()
    for p in projects_payload:
        for iid in (p.get("intro_ids") or []):
            candidate_intro_ids.add(iid)
    intro_meta_map: dict[str, dict] = {}
    if candidate_intro_ids:
        im = ",".join("?" * len(candidate_intro_ids))
        intro_rows = d.query_all(
            f"SELECT id, project_id, deleted, enabled FROM video_intro WHERE id IN ({im})",
            tuple(candidate_intro_ids))
        intro_meta_map = {r["id"]: r for r in intro_rows}
    for p in projects_payload:
        pid = p["project_id"]
        enabled_intro_ids = {r["id"] for r in _resolve_intros(pid)}
        intro_ids = p.get("intro_ids") or []
        intro_contents = p.get("intro_contents") or []
        # #456：视频简介允许为空（前端勾选空数组 = 不添加视频简介），不再 raise
        for idx, iid in enumerate(intro_ids):
            if iid in enabled_intro_ids:
                continue
            # #453：manual 模式 intro_id 是前端稳定 uuid，不在 video_intro 表——
            # 用 payload 的 intro_contents[idx] 兜底放行；保证 content 非空
            manual_content = intro_contents[idx] if idx < len(intro_contents) else ""
            if manual_content and manual_content.strip():
                continue
            row = intro_meta_map.get(iid)
            if not row or row["deleted"]:
                raise ValueError(f"[简介] 简介 {iid} 不存在或已删除，请回第 4 步重新选择")
            if not row["enabled"]:
                raise ValueError(f"[简介] 简介 {iid} 已停用，请回第 4 步重新选择")
            raise ValueError(f"[简介] 简介 {iid} 不在项目 {pid} 下，请回第 4 步重新选择")
    # 5. per_account 模式覆盖校验（#442：per_account 必须覆盖所有 account_ids）
    if payload.get("daily_limit_mode") == "per_account":
        per_acc_raw = payload.get("daily_limit_per_account") or []
        per_acc_ids = {r.get("account_id") for r in per_acc_raw if r.get("account_id")}
        missing = [aid for aid in account_ids if aid not in per_acc_ids]
        if missing:
            raise ValueError(
                f"[排期] 分账号模式下账号 {missing} 未指定每天上限"
            )
        extra = [aid for aid in per_acc_ids if aid not in acc_status_map]
        if extra:
            raise ValueError(
                f"[账号] 分账号模式下账号 {list(extra)} 不在发布账号列表中"
            )
        for r in per_acc_raw:
            lim = int(r.get("limit") or 0)
            if lim < 1:
                raise ValueError(
                    f"[排期] 账号 {r.get('account_id')} 每天上限必须 ≥ 1"
                )
            # #596：per_account 下每账号独立算模式 + 间隔必须给且合法
            mode = r.get("schedule_mode")
            if mode not in ("fixed", "balanced"):
                raise ValueError(
                    f"[排期] 账号 {r.get('account_id')} 计算模式必须为 fixed 或 balanced，当前：{mode!r}"
                )
            # 两个独立间隔字段都校验（4 元组语义——切 mode 也不丢另一字段值）
            fixed_min = r.get("fixed_interval_min")
            if not isinstance(fixed_min, int) or fixed_min < 1:
                raise ValueError(
                    f"[排期] 账号 {r.get('account_id')} 固定间隔必须 ≥ 1 分钟，当前：{fixed_min!r}"
                )
            balanced_min = r.get("balanced_step_min")
            if not isinstance(balanced_min, int) or balanced_min < 1:
                raise ValueError(
                    f"[排期] 账号 {r.get('account_id')} 均衡间隔必须 ≥ 1 分钟，当前：{balanced_min!r}"
                )
    elif payload.get("daily_limit_mode") == "global":
        gl = int(payload.get("daily_limit_global") or 0)
        if gl < 1:
            raise ValueError("[排期] 全局每天上限必须 ≥ 1")
    else:
        raise ValueError(f"[排期] daily_limit_mode 非法：{payload.get('daily_limit_mode')!r}")
    # 5. 时间窗
    default_start, default_end = _default_start_end()
    start_time = payload.get("start_time") or default_start
    end_time = payload.get("end_time") or default_end
    try:
        start_dt = _parse_flexible(start_time)
        end_dt = _parse_flexible(end_time)
    except ValueError as e:
        raise ValueError(f"[时间] {e}") from None
    # #597：起始时间不能是过去——先校验（避免 start 在过去日时，[时间] 同一天先抛掩盖主错误）
    if start_dt <= datetime.now():
        raise ValueError(
            f"[时间] 起始时间必须晚于当前（起始 {start_dt.strftime('%Y-%m-%d %H:%M')}，"
            f"当前 {datetime.now().strftime('%Y-%m-%d %H:%M')}），请重新选择"
        )
    if start_dt.date() != end_dt.date():
        raise ValueError("[时间] 起始/结束时间必须同一天")
    if end_dt <= start_dt:
        raise ValueError("[时间] 结束时间必须晚于起始时间")


def preview_task_direct(payload: dict) -> dict:
    """#441 + #445：纯预览（不入库）。直接接 DraftRequest 序列化 payload。
    流程：_soft_validate_payload → _resolve_projects_payload（收集 stale_in_draft warnings）→
          构造 ScheduleConfig → build_schedule
    返回结构与 preview_task 兼容（items/stats/validation/overflow）。
    preview 阶段不硬校验店/intro 业务属性（让 warnings 暴露），confirm 阶段才硬阻塞。

    #418 视频目录模式：旁路 projects/build_schedule，调 scan_video_dir + build_video_dir_schedule。
    """
    # #418：视频目录模式早返回（不走 _normalize_payload / _resolve_projects_payload）
    if payload.get("project_source") == "video_dir":
        return _preview_video_dir(payload)
    # #451：先规整快照形态再打日志（否则新形态走下来取不到 projects/intro_contents）
    _normalize_payload(payload)
    # #fix-preview-display：构造渲染快照字典（不再让前端依赖 wizard state 反查）。
    # 数据源 = payload 里 wizard 传来的 snapshots（_normalize_payload 后已落到 projects / account_snapshots）。
    #  - 账号昵称/备注：account_snapshots[].nickname/remark
    #  - 项目名：projects[].project_title
    #  - 店名：projects[].shop_names（同 shop_id 出现多次时取首条；项目模式无重复）
    acc_nickname_map: dict[str, str] = {
        a.get("id", ""): (a.get("nickname") or "")
        for a in (payload.get("account_snapshots") or [])
    }
    acc_remark_map: dict[str, str] = {
        a.get("id", ""): (a.get("remark") or "")
        for a in (payload.get("account_snapshots") or [])
    }
    proj_title_map: dict[str, str] = {
        p.get("project_id", ""): (p.get("project_title") or "")
        for p in (payload.get("projects") or [])
    }
    # #453 修复：原 zip(shop_ids, shop_names) 以最短列表截断——遗留任务只存 shop_ids 时
    # 店名会全空。改为按 shop_ids 索引构造，shop_names 缺失时回源 shop 表补齐。
    all_preview_shop_ids: list[str] = []
    for _p in (payload.get("projects") or []):
        all_preview_shop_ids.extend(_p.get("shop_ids") or [])
    preview_shop_lookup = _batch_shop_basic(all_preview_shop_ids)
    shop_name_map: dict[str, str] = {}
    for _p in (payload.get("projects") or []):
        _snames = _p.get("shop_names") or []
        for _i, _sid in enumerate(_p.get("shop_ids") or []):
            _name = _snames[_i] if _i < len(_snames) else (preview_shop_lookup.get(_sid) or {}).get("name", "")
            if _sid and _name and _sid not in shop_name_map:
                shop_name_map[_sid] = _name
    # 软校验（账号存在/项目存在/时间窗；店/intro 业务属性不卡）
    _soft_validate_payload(payload)
    # 构造 ProjectSpec + 收集 warnings
    projects, warnings = _resolve_projects_payload(payload)
    # 时间窗 + 排期配置
    default_start, default_end = _default_start_end()
    start_time = payload.get("start_time") or default_start
    end_time = payload.get("end_time") or default_end
    if payload["daily_limit_mode"] == "global":
        per_acc = ()
        global_lim = int(payload.get("daily_limit_global") or 0)
        per_acc_sched = ()
    else:
        per_acc_raw = payload.get("daily_limit_per_account") or []
        per_acc = tuple((r["account_id"], int(r["limit"])) for r in per_acc_raw)
        # #596：per_account 下每账号独立算模式 + 4 元组
        per_acc_sched = tuple(
            (r["account_id"],
             r.get("schedule_mode") or _DEFAULT_SCHEDULE_MODE,
             int(r.get("fixed_interval_min") or _DEFAULT_FIXED_INTERVAL),
             int(r.get("balanced_step_min") or _DEFAULT_BALANCED_STEP))
            for r in per_acc_raw
        )
        global_lim = 0
    cfg = ScheduleConfig(
        account_ids=tuple(payload["account_ids"]),
        projects=tuple(projects),
        daily_limit_mode=payload["daily_limit_mode"],
        daily_limit_global=global_lim,
        daily_limit_per_account=per_acc,
        # #596：per_account 下每账号独立算模式 + 间隔
        daily_limit_per_account_schedule=per_acc_sched,
        start_time=start_time,
        end_time=end_time,
        # #calc_mode：优先新字段，旧字段 fallback（is None 避免 0 陷阱）
        schedule_mode=payload.get("schedule_mode") if payload.get("schedule_mode") is not None else _DEFAULT_SCHEDULE_MODE,
        fixed_interval_min=int(payload["fixed_interval_min"]) if payload.get("fixed_interval_min") is not None else _DEFAULT_FIXED_INTERVAL,
        balanced_step_min=(
            int(payload["balanced_step_min"]) if payload.get("balanced_step_min") is not None
            else (int(payload["same_project_interval_min"]) if payload.get("same_project_interval_min") is not None
                  else _DEFAULT_BALANCED_STEP)
        ),
        same_project_interval_min=payload.get("same_project_interval_min"),
        diff_project_interval_min=payload.get("diff_project_interval_min"),
    )
    try:
        items, stats = build_schedule(cfg)
    except ScheduleOverflowError as e:
        return {"overflow": True, "message": str(e),
                "items": [], "stats": {},
                "validation": {"warnings": warnings, "has_warnings": bool(warnings)}}
    return {
        "overflow": False,
        "items": [
            {
                "account_id": it.account_id,
                "account_nickname": acc_nickname_map.get(it.account_id, ""),
                "account_remark": acc_remark_map.get(it.account_id, ""),
                "project_id": it.project_id,
                "project_title": proj_title_map.get(it.project_id, ""),
                "shop_id": it.shop_id,
                "shop_name": shop_name_map.get(it.shop_id, ""),
                "intro_id": it.intro_id,
                "intro_content": it.intro_content,
                "intro_topics": list(it.intro_topics),
                "plan_time": it.plan_time,
                # 项目模式没有视频路径概念，留空字符串与视频目录模式对齐
                "video_path": "",
                # #596：preview 阶段带上算模式 + 间隔（confirm 路径 INSERT 时取用）
                "schedule_mode": it.schedule_mode,
                "interval_min": it.interval_min,
            }
            for it in items
        ],
        "stats": {
            "total": stats.total,
            "by_account": stats.by_account,
            "by_project": stats.by_project,
        },
        "task_id": None,
        "validation": {"warnings": warnings, "has_warnings": bool(warnings)},
    }


def confirm_task_direct(payload: dict) -> dict:
    """#441：直接接 payload 一次性入库（不需要先 save_draft）。
    事务内：硬校验 → INSERT publish_task → build_schedule → 水量校验 → 占成品 + 落明细 + status='running'。

    #418 视频目录模式：旁路 project_pool/build_schedule，走 scan + build_video_dir_schedule。
    """
    # #418：视频目录模式早返回
    if payload.get("project_source") == "video_dir":
        return _confirm_video_dir(payload)
    # #451：先规整快照形态再打日志
    _normalize_payload(payload)
    d = get_db()
    # 1. 硬校验（任一不通过直接抛 ValueError，前端按 prefix 决定回退）
    _validate_payload(payload)
    # 2. 构造 + 收集 warnings
    projects, warnings = _resolve_projects_payload(payload)
    if warnings:
        # 阻塞：让前端回 step 3 重选门店
        raise ValueError(
            f"[门店] {len(warnings)} 个项目门店配置已变更，请回第 3 步重新选择"
        )
    # #fix-confirm-direct-dlm-name：先把 daily_limit_mode 落成 local，后续 L1586-1599
    # 直接引用 —— 否则 NameError（之前误把 daily_limit_mode= 当成 ScheduleConfig 的 kwarg，
    # 实际 L1594 / L1597 表达式里没有这个 local）。生产触发条件：复制→confirm-direct → per_account。
    daily_limit_mode = payload["daily_limit_mode"]
    # 3. 解析 daily_limit
    if daily_limit_mode == "global":
        per_acc = ()
        global_lim = int(payload.get("daily_limit_global") or 0)
        per_acc_sched = ()
    else:
        per_acc_raw = payload.get("daily_limit_per_account") or []
        per_acc = tuple((r["account_id"], int(r["limit"])) for r in per_acc_raw)
        # #596：per_account 下每账号独立算模式 + 4 元组
        per_acc_sched = tuple(
            (r["account_id"],
             r.get("schedule_mode") or _DEFAULT_SCHEDULE_MODE,
             int(r.get("fixed_interval_min") or _DEFAULT_FIXED_INTERVAL),
             int(r.get("balanced_step_min") or _DEFAULT_BALANCED_STEP))
            for r in per_acc_raw
        )
        global_lim = 0
    # 4. 时间窗
    default_start, default_end = _default_start_end()
    start_time = payload.get("start_time") or default_start
    end_time = payload.get("end_time") or default_end
    # 4.5 #calc_mode 解析三个新字段（落库时复用，避免在事务块内重新读 payload）
    schedule_mode = payload.get("schedule_mode") if payload.get("schedule_mode") is not None else _DEFAULT_SCHEDULE_MODE
    fixed_interval_min = int(payload["fixed_interval_min"]) if payload.get("fixed_interval_min") is not None else _DEFAULT_FIXED_INTERVAL
    balanced_step_min = (
        int(payload["balanced_step_min"]) if payload.get("balanced_step_min") is not None
        else (int(payload["same_project_interval_min"]) if payload.get("same_project_interval_min") is not None
              else _DEFAULT_BALANCED_STEP)
    )
    # 5. 构造 ScheduleConfig + build_schedule
    cfg = ScheduleConfig(
        account_ids=tuple(payload["account_ids"]),
        projects=tuple(projects),
        daily_limit_mode=payload["daily_limit_mode"],
        daily_limit_global=global_lim,
        daily_limit_per_account=per_acc,
        # #596：per_account 下每账号独立算模式 + 间隔
        daily_limit_per_account_schedule=per_acc_sched,
        start_time=start_time,
        end_time=end_time,
        # #calc_mode：优先新字段，旧字段 fallback（is None 避免 0 陷阱）
        schedule_mode=payload.get("schedule_mode") if payload.get("schedule_mode") is not None else _DEFAULT_SCHEDULE_MODE,
        fixed_interval_min=int(payload["fixed_interval_min"]) if payload.get("fixed_interval_min") is not None else _DEFAULT_FIXED_INTERVAL,
        balanced_step_min=(
            int(payload["balanced_step_min"]) if payload.get("balanced_step_min") is not None
            else (int(payload["same_project_interval_min"]) if payload.get("same_project_interval_min") is not None
                  else _DEFAULT_BALANCED_STEP)
        ),
        same_project_interval_min=payload.get("same_project_interval_min"),
        diff_project_interval_min=payload.get("diff_project_interval_min"),
    )
    try:
        items, stats = build_schedule(cfg)
    except ScheduleOverflowError as e:
        raise ValueError(f"[时间] {e}") from None
    needed = len(items)
    project_ids_set = {it.project_id for it in items}
    account_ids_json = json.dumps(payload["account_ids"], ensure_ascii=False)
    # #596：per_account 下写入 JSON 时带 schedule_mode / fixed_interval_min / balanced_step_min（编辑回显 + 历史留痕）
    # #fix-confirm-direct-dlm-name L600：per_acc_sched 是 4 元组 (aid, mode, fixed, balanced)
    # （与 ScheduleConfig.daily_limit_per_account_schedule 类型一致，见 publish_schedule.py:164），
    # 解包时跳过第 1 位 aid（已从 per_acc 拿）；之前解成 3 元组 → too many values to unpack。
    daily_limit_per_account_json = json.dumps(
        [
            {
                "account_id": aid,
                "limit": lim,
                **({"schedule_mode": mode,
                    "fixed_interval_min": fixed_min,
                    "balanced_step_min": balanced_min}
                   if daily_limit_mode == "per_account" else {}),
            }
            for (aid, lim), (_, mode, fixed_min, balanced_min) in zip(per_acc, per_acc_sched)
        ] if daily_limit_mode == "per_account"
        else [{"account_id": aid, "limit": lim} for aid, lim in per_acc],
        ensure_ascii=False)
    # #fix-intro-mode-roundtrip：持久化 wizard step 4 选中的 introMode（list / manual），
    # 复制/编辑回填时还原。publish_task 表无 intro_mode 列（wizard 概念）所以落到 projects_payload_json 内。
    _projects_intro_mode = {
        pp.get("project_id"): pp.get("intro_mode", "list")
        for pp in payload.get("projects") or []
        if pp.get("project_id")
    }
    projects_payload_json = json.dumps(
        [{"project_id": p.id,
          "shop_ids": list(p.shop_ids),
          "shop_names": list(p.shop_names),
          "shop_cities": list(p.shop_cities),
          "shop_poi_ids": list(p.shop_poi_ids),
          "intro_ids": [it.id for it in p.intros],
          "intro_mode": "manual" if _projects_intro_mode.get(p.id) == "manual" else "list",
         }
         for p in projects], ensure_ascii=False)
    # shop_ids_json 用 dict.fromkeys 保序（按勾选顺序去重；不影响实际派发）
    shop_ids_ordered = list(dict.fromkeys(
        sid for p in projects for sid in p.shop_ids))
    shop_ids_json = json.dumps(shop_ids_ordered, ensure_ascii=False)
    # 同样声明取快照（事务内外一致即可）
    declaration = payload.get("declaration") or _DEFAULT_DECLARATION
    allow_download = bool(payload.get("allow_download"))
    # 6. 事务内：水量校验 → INSERT publish_task → 占成品 → 落明细 → status='running'
    # #442：水量 COUNT 必须与占成品在同一事务上下文，避免两台客户端同时 confirm-direct
    # 各自算到 available=N 都进入事务 → 超量占用。
    # SQLite WAL + d.transaction 串行化保证：事务内 COUNT 与 cursor 预加载同一事务上下文，原子。
    with d.transaction():
        # 6.1 水量校验（事务内）#待生成 v50：
        # 旧逻辑「空闲成品总数 < 需求总数 → 报错」改为「按项目核对可生成数能否补上缺口」。
        # 成品不够的明细落 pending_generate，发布 worker 内现场生成回填，不再阻塞建任务。
        need_by_project: dict[str, int] = {}
        for it in items:
            need_by_project[it.project_id] = need_by_project.get(it.project_id, 0) + 1
        for pid, need_p in need_by_project.items():
            idle_p = d.query_one(
                "SELECT COUNT(*) AS c FROM generated_video WHERE project_id=? AND status='idle'",
                (pid,))["c"]
            gap = need_p - idle_p
            if gap <= 0:
                continue
            gen_avail = creation_service.combination_available(pid)["available"]
            if gen_avail < gap:
                raise ValueError(
                    f"[水量] 项目「{pid}」需 {need_p} 条，现有成品 {idle_p} 条、可生成 {gen_avail} 条，"
                    f"合计仍缺 {gap - gen_avail} 条。请减少发布数量或补充该项目素材"
                )
        # 6.2 INSERT publish_task (临时 draft 状态，事务结束前 UPDATE 为 running)
        task_id = d.insert("publish_task", {
            "task_name": payload["task_name"],
            "account_ids_json": account_ids_json,
            "project_ids_json": json.dumps([p.id for p in projects], ensure_ascii=False),
            "shop_ids_json": shop_ids_json,
            "per_account_count": 0,  # 事务末尾 UPDATE 覆盖
            "interval_minutes": fixed_interval_min if schedule_mode == "fixed" else balanced_step_min,  # legacy 列兼容（#calc_mode：与 save_draft 一致）
            "parallel_strategy": "serial",  # legacy 列兼容
            "title_topic_mode": "random",  # legacy 列兼容
            "shop_assign_mode": "round",  # legacy 列兼容
            "projects_payload_json": projects_payload_json,
            "daily_limit_mode": payload["daily_limit_mode"],
            "daily_limit_global": global_lim,
            "daily_limit_per_account_json": daily_limit_per_account_json,
            "start_time": start_time,
            "end_time": end_time,
            "same_project_interval_min": int(payload["same_project_interval_min"]) if payload.get("same_project_interval_min") is not None else _DEFAULT_SAME_INTERVAL,
            "diff_project_interval_min": int(payload["diff_project_interval_min"]) if payload.get("diff_project_interval_min") is not None else _DEFAULT_DIFF_INTERVAL,
            # #calc_mode 新字段（落库 + 兼容读；is None 避免 0 陷阱）
            "schedule_mode": payload.get("schedule_mode") if payload.get("schedule_mode") is not None else _DEFAULT_SCHEDULE_MODE,
            "fixed_interval_min": int(payload["fixed_interval_min"]) if payload.get("fixed_interval_min") is not None else _DEFAULT_FIXED_INTERVAL,
            "balanced_step_min": (
                int(payload["balanced_step_min"]) if payload.get("balanced_step_min") is not None
                else (int(payload["same_project_interval_min"]) if payload.get("same_project_interval_min") is not None
                      else _DEFAULT_BALANCED_STEP)
            ),
            "declaration": declaration,
            "allow_download": 1 if allow_download else 0,
            "status": "draft",  # 事务内临时状态；最终落 running
        })
        # 6.3 预加载每个项目的成品池（事务内 + 紧跟 COUNT 保证一致）
        cursor: dict[str, list[dict]] = {}
        for pid in project_ids_set:
            cursor[pid] = d.query_all(
                "SELECT * FROM generated_video WHERE project_id=? AND status='idle' ORDER BY create_time",
                (pid,))
        # #596：账号→(mode, fixed, balanced) 映射（4 元组按 mode 取对应字段），INSERT item 时直接取
        sched_by_acc = {aid: (mode, fixed_min, balanced_min)
                        for aid, mode, fixed_min, balanced_min in per_acc_sched}
        # 6.4 落明细 + 占成品
        inserted = 0
        for it in items:
            pool = cursor.get(it.project_id) or []
            # #待生成 v50：成品池空不再抛错，落 pending_generate（video_id 空），
            # 由发布 worker 内现场生成后回填。有成品时行为完全不变。
            video = pool.pop(0) if pool else None
            shop_row = d.query_one("SELECT * FROM shop WHERE id=? AND deleted=0", (it.shop_id,))
            if not shop_row:
                raise ValueError(f"门店 {it.shop_id} 不存在或已删除")
            # #456：占位条目 intro_id='' → 短路 DB 查询，直接用 IntroSpec.content 兜底
            if it.intro_id:
                intro_row = d.query_one(
                    "SELECT content FROM video_intro WHERE id=? AND deleted=0",
                    (it.intro_id,))
            else:
                intro_row = None
            # #450：临时文本模式——前端用 crypto.randomUUID() 作 intro_id，
            # video_intro 表里查不到时直接用 IntroSpec.content 兜底（不抛错）。
            intro_content_snapshot = (
                intro_row["content"] if intro_row else it.intro_content
            )
            # #596：per_account 模式按该账号 mode 取对应 fixed/balanced 字段；global 取顶层
            if payload["daily_limit_mode"] == "per_account" and it.account_id in sched_by_acc:
                item_mode, item_fixed, item_balanced = sched_by_acc[it.account_id]
                item_interval = item_fixed if item_mode == "fixed" else item_balanced
            else:
                item_mode = schedule_mode
                item_interval = (
                    fixed_interval_min if schedule_mode == "fixed" else balanced_step_min
                )
            d.insert("publish_task_item", {
                "task_id": task_id,
                "plan_time": it.plan_time,
                "account_id": it.account_id,
                "project_id": it.project_id,
                "video_id": video["id"] if video else "",
                "shop_id": it.shop_id,
                "intro_id": it.intro_id,
                "intro_snapshot": intro_content_snapshot,
                "topics_snapshot": json.dumps(it.intro_topics, ensure_ascii=False),
                "declaration": declaration,
                "allow_download": 1 if allow_download else 0,
                "status": "waiting" if video else ITEM_STATUS_PENDING_GENERATE,
                # #596：明细行存算模式 + 间隔（per_account 模式取该账号的；global 模式取顶层）
                "schedule_mode": item_mode,
                "interval_min": item_interval,
            })
            if video:
                d.execute("UPDATE generated_video SET status='occupied' WHERE id=?", (video["id"],))
            inserted += 1
        # 6.5 UPDATE status='running'（事务结束前最后一次写）
        # #v42：首次进入 running 时写 started_at；用 execute + COALESCE（update_by_id 仅支持 ? 占位符）
        d.execute(
            "UPDATE publish_task SET status='running', "
            "started_at=COALESCE(started_at, ?), "
            "per_account_count=?, update_time=? WHERE id=?",
            (now_str(), inserted // max(len(payload["account_ids"]), 1),
             now_str(), task_id))
    # #confirm-kickoff：事务外立即派发任务下全部 waiting 明细（绕开 plan_time<=now gate）
    # 失败仅日志，不回滚 confirm 的成功包
    try:
        kicked = dispatch_all_waiting(task_id)
        logger.info("[publish] 任务 {} 实时派发 {} 条", task_id, kicked)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[publish] 任务 {} 实时派发失败: {}", task_id, exc)
    return {"task_id": task_id, "item_count": inserted, "running": True}


def _build_account_snapshots(account_ids: list[str]) -> list[dict]:
    """按 account_ids 顺序查 account 表填 nickname/remark（duplicate_task 复制时填 account_snapshots 字段）。

    publish_task 表不存 account snapshots（运行时数据），duplicate_task 必须主动拼才能让
    复制后的向导 payload 含可读账号名（前端 wizard 显示用）。返回新形态 [{id,nickname,remark}]。
    """
    if not account_ids:
        return []
    d = get_db()
    marks = ",".join("?" * len(account_ids))
    rows = d.query_all(
        f"SELECT id, nickname, remark FROM account WHERE id IN ({marks}) AND deleted=0",
        tuple(account_ids))
    by_id = {r["id"]: r for r in rows}
    return [
        {
            "id": aid,
            "nickname": (by_id[aid].get("nickname") if aid in by_id else None),
            "remark": (by_id[aid].get("remark") if aid in by_id else None),
        }
        for aid in account_ids
    ]


def _safe_json_list(raw: object) -> list[str]:
    """intro_topics 旧形态存 JSON 字符串（如 '["#A0"]'）→ list[str]；解析失败返回空列表。"""
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw]
    try:
        parsed = json.loads(raw)
        return [str(x) for x in parsed] if isinstance(parsed, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def _batch_shop_basic(shop_ids: list[str]) -> dict:
    """一次性从 shop 表取 {id: {"name","city","poi_id"}}，用于补齐遗留任务缺失的门店属性。

    #453 遗留 bug 修复：#450 前创建的任务在 projects_payload_json 只存了 shop_ids
    （无 shop_names/shop_cities/shop_poi_ids），复制/编辑回显时门店 name/city/poi_id 应回源补齐。
    """
    if not shop_ids:
        return {}
    d = get_db()
    marks = ",".join("?" * len(shop_ids))
    rows = d.query_all(
        f"SELECT id, name, city, poi_id FROM shop WHERE id IN ({marks}) AND deleted=0",
        tuple(shop_ids),
    )
    return {
        r["id"]: {
            "name": r.get("name") or "",
            "city": r.get("city") or "",
            "poi_id": r.get("poi_id") or "",
        }
        for r in rows
    }


def _project_payload_to_snapshot(pp: dict, shop_lookup: dict | None = None) -> dict:
    """旧形 projects_payload 单条 → 新形 project_snapshot（#453 修复 zip 塌空 bug）。

    原实现用 `zip(shop_ids, shop_names, ...)` 按最短列表截断：遗留任务只存了 shop_ids
    （平行数组缺失/为空），zip 即塌成 0 个元组 → 复制/编辑门店与简介回显全空。
    改为按 shop_ids 索引构造，缺失的并行字段用 shop_lookup（shop 表）补齐；
    intro 仅 id 可补（content/topics 无独立存储，遗留任务缺失则留空）。
    """
    shop_ids = pp.get("shop_ids") or []
    shop_names = pp.get("shop_names") or []
    shop_cities = pp.get("shop_cities") or []
    shop_poi_ids = pp.get("shop_poi_ids") or []
    intro_ids = pp.get("intro_ids") or []
    intro_contents = pp.get("intro_contents") or []
    intro_topics_raw = pp.get("intro_topics") or []
    lookup = shop_lookup or {}
    shops = []
    for i, sid in enumerate(shop_ids):
        basic = lookup.get(sid) or {}
        shops.append({
            "id": sid,
            "name": shop_names[i] if i < len(shop_names) else basic.get("name", ""),
            "city": shop_cities[i] if i < len(shop_cities) else basic.get("city", ""),
            "poi_id": shop_poi_ids[i] if i < len(shop_poi_ids) else basic.get("poi_id", ""),
        })
    intros = []
    for i, iid in enumerate(intro_ids):
        topics = intro_topics_raw[i] if i < len(intro_topics_raw) else None
        intros.append({
            "id": iid,
            "content": intro_contents[i] if i < len(intro_contents) else "",
            "topics": _safe_json_list(topics) if topics is not None else [],
        })
    return {
        "id": pp.get("project_id", ""),
        "title": pp.get("project_title", ""),
        "shops": shops,
        "intros": intros,
        "introMode": pp.get("intro_mode", "list"),
    }


def duplicate_task(task_id: str) -> dict:
    """复制任务为向导 payload（#453 改 / #publish-contract 统一新形态）：不写库，返回新形态
    project_snapshots / account_snapshots 让前端 wizard 回显（与首建 buildDraftPayload 形态一致）。

    用户在 wizard 里修改后点确认 → 走 confirm_task_direct 创建新任务（status=running）。
    不限状态：running / paused / draft / finished / cancelled 均可复制。源任务不受影响。
    """
    d = get_db()
    src = d.query_one("SELECT * FROM publish_task WHERE id=? AND deleted=0", (task_id,))
    if not src:
        raise ValueError("源任务不存在")
    projects_payload = json.loads(src.get("projects_payload_json") or "[]")
    for _pp in projects_payload:
        if "intro_mode" not in _pp:
            _pp["intro_mode"] = "list"
    per_acc = json.loads(src.get("daily_limit_per_account_json") or "[]")
    schedule_mode = src.get("schedule_mode") if src.get("schedule_mode") is not None else _DEFAULT_SCHEDULE_MODE
    fixed_interval_min = int(src["fixed_interval_min"]) if src.get("fixed_interval_min") is not None else _DEFAULT_FIXED_INTERVAL
    balanced_step_min = (
        int(src["balanced_step_min"]) if src.get("balanced_step_min") is not None
        else (int(src["same_project_interval_min"]) if src.get("same_project_interval_min") is not None
              else _DEFAULT_BALANCED_STEP)
    )
    account_ids = json.loads(src["account_ids_json"] or "[]")
    account_snapshots = _build_account_snapshots(account_ids)
    # 收集全部 shop_id 一次性回源补齐遗留任务缺失的 name/city/poi_id（#453 修复）
    all_shop_ids: list[str] = []
    for _pp in projects_payload:
        all_shop_ids.extend(_pp.get("shop_ids") or [])
    # #453 去重：同一门店可能跨多个项目重复出现，dict.fromkeys 收紧占位符数量
    all_shop_ids = list(dict.fromkeys(all_shop_ids))
    shop_lookup = _batch_shop_basic(all_shop_ids)
    project_snapshots = [_project_payload_to_snapshot(pp, shop_lookup) for pp in projects_payload]
    payload = {
        "task_name": _default_task_name(),
        "account_snapshots": account_snapshots,
        "project_snapshots": project_snapshots,
        "daily_limit_mode": src["daily_limit_mode"],
        "daily_limit_global": src["daily_limit_global"] or 0,
        "daily_limit_per_account": [
            {
                "account_id": r["account_id"],
                "limit": int(r["limit"]),
                "schedule_mode": r.get("schedule_mode") or schedule_mode,
                "fixed_interval_min": int(r.get("fixed_interval_min") or r.get("interval_min") or fixed_interval_min),
                "balanced_step_min": int(r.get("balanced_step_min") or r.get("interval_min") or balanced_step_min),
            }
            for r in per_acc
        ],
        "start_time": src["start_time"],
        "end_time": src["end_time"],
        "schedule_mode": schedule_mode,
        "fixed_interval_min": fixed_interval_min,
        "balanced_step_min": balanced_step_min,
        "declaration": src["declaration"],
        "allow_download": bool(src["allow_download"]),
        "project_source": src.get("project_source") or "project",
        "video_dirs": json.loads(src.get("video_dirs_json") or "[]"),
        "manual_shops": json.loads(src.get("manual_shops_json") or "{}"),
        "manual_intros": json.loads(src.get("manual_intros_json") or "{}"),
    }
    return {"payload": payload}


def get_task_detail_ro(task_id: str) -> dict:
    """只读详情（#413）：与 get_task_detail 等价，但语义上不再支持编辑。"""
    return get_task_detail(task_id)


def list_tasks(page: int = 1, page_size: int = 20,
                status: str | None = None,
                account_id: str | None = None) -> dict:
    """任务列表（含进度汇总）。
    C3：按状态过滤；#454：按账号过滤——只返回含该账号明细的任务。
    实现：用 EXISTS 子查命中 publish_task_item（即使任务本身已无 account_ids_json 也能命中）。"""
    d = get_db()
    where = "WHERE t.deleted=0"
    params: tuple = ()
    if status:
        where += " AND t.status=?"
        params = (status,)
    if account_id:
        # #454：任务只要有过该账号的明细即命中；status filter + account filter 叠加
        where += " AND EXISTS (SELECT 1 FROM publish_task_item i WHERE i.task_id=t.id AND i.account_id=?)"
        params = params + (account_id,)
    page_data = d.query_page(
        f"""SELECT t.*,
                  (SELECT COUNT(*) FROM publish_task_item i WHERE i.task_id=t.id AND i.status='success') AS success_count_real,
                  (SELECT COUNT(*) FROM publish_task_item i WHERE i.task_id=t.id AND i.status='failed') AS fail_count_real,
                  (SELECT COUNT(*) FROM publish_task_item i WHERE i.task_id=t.id) AS item_total
           FROM publish_task t {where} ORDER BY t.create_time DESC""",
        params, page, page_size)
    # #publish-contract 出参：每行解析 *_json 为结构化对象（含 display_status）
    page_data["list"] = [_task_row_to_response(r) for r in page_data.get("list", [])]
    return page_data


def _derive_display_status(task: dict) -> str:
    """派生状态显示值（前端徽标用）。

    规则：
    - 终态 finished 且有失败明细 → 'partial'（区分纯成功 vs 含失败）
    - 终态 cancelled 但有成功明细 → 'partial'（区分纯取消 vs 部分成功）
    - 其他状态 → 原值
    """
    status = task.get("status") or ""
    fail = task.get("fail_count_real") or 0
    success = task.get("success_count_real") or 0
    if status == "finished" and fail > 0:
        return "partial"
    if status == "cancelled" and success > 0:
        return "partial"
    return status


def _projects_payload_to_snapshots(projects_payload: list[dict]) -> list[dict]:
    """#publish-contract：旧形 projects_payload（平行数组）→ 新形 project_snapshots（对象数组）。

    与首建 buildDraftPayload / duplicate_task 形态一致，供 get_task_detail / list_tasks 出参复用。
    #453 修复：遗留任务平行数组缺失时按 id 索引补齐（不再 zip 塌空）。
    """
    all_shop_ids: list[str] = []
    for pp in (projects_payload or []):
        all_shop_ids.extend(pp.get("shop_ids") or [])
    # #453 去重：同一门店可能跨多个项目重复出现，dict.fromkeys 收紧占位符数量
    all_shop_ids = list(dict.fromkeys(all_shop_ids))
    shop_lookup = _batch_shop_basic(all_shop_ids)
    return [_project_payload_to_snapshot(pp, shop_lookup) for pp in (projects_payload or [])]


def _task_row_to_response(row: dict, with_snapshots: bool = False) -> dict:
    """#publish-contract 出参：publish_task 行 → 统一结构化 dict。

    - 所有 `*_json` 字符串列 json.loads → 去 `_json` 后缀字段（account_ids/project_ids/video_dirs/...）
    - with_snapshots=True（详情/编辑）：额外返回新形态 account_snapshots/project_snapshots（与首建对齐）
    - 删除原 `*_json` 字符串键，避免两套并存（前端不再 JSON.parse）
    """
    out = dict(row)
    # 显式 list/dict 默认值映射。
    # 注意：#publish-contract 阶段删了 account_ids / project_ids / projects_payload 旧字段
    # （前端已改用 account_snapshots / project_snapshots 新形态，不再消费 *_json 旧形），
    # 所以这里也不解析这些列——避免 CPU 浪费 + 与前端冗余字段保持一致。
    json_cols: dict[str, tuple[str, object]] = {
        "video_dirs_json": ("video_dirs", []),
        "manual_shops_json": ("manual_shops", {}),
        "manual_intros_json": ("manual_intros", {}),
        "daily_limit_per_account_json": ("daily_limit_per_account", []),
    }
    task_id = row.get("id", "?")  # 仅日志用：定位损坏列所在任务
    for src, (dst, default) in json_cols.items():
        raw = out.get(src)
        if raw:
            try:
                out[dst] = json.loads(raw)
            except (json.JSONDecodeError, TypeError) as e:
                # 损坏数据不再静默 fallback——打 warn 便于排查（前端拿到空结构也无感）
                logger.warning(
                    "[publish] _task_row_to_response: 任务 {} 列 {} JSON 解析失败，使用 fallback={} err={}",
                    task_id, src, default, e)
                out[dst] = default
        else:
            out[dst] = default
        out.pop(src, None)
    out["display_status"] = _derive_display_status(row)
    if with_snapshots:
        out["account_snapshots"] = _build_account_snapshots(out.get("account_ids") or [])
        out["project_snapshots"] = _projects_payload_to_snapshots(out.get("projects_payload") or [])
    return out


def get_task_detail(task_id: str) -> dict:
    """任务详情 + 全部明细（#413 真机 bug 修复：补 real count）。"""
    d = get_db()
    task = d.query_one(
        """SELECT t.*,
                  (SELECT COUNT(*) FROM publish_task_item i WHERE i.task_id=t.id AND i.status='success') AS success_count_real,
                  (SELECT COUNT(*) FROM publish_task_item i WHERE i.task_id=t.id AND i.status='failed') AS fail_count_real,
                  (SELECT COUNT(*) FROM publish_task_item i WHERE i.task_id=t.id) AS item_total
           FROM publish_task t WHERE t.id=? AND t.deleted=0""",
        (task_id,))
    if not task:
        raise ValueError("任务不存在")
    items = d.query_all(
        # #fix-detail-shop-name-video-path：项目模式 shop_name / video_path 之前一直显示空。
        # 根因：原 SQL 写 `SELECT i.*, ... AS shop_name, v.file_path AS video_path`：
        #   1) `i.*` 展开含 i.shop_name（v46 加的列，default `''`）和 i.video_path（默认 NULL）
        #   2) `COALESCE(...) AS shop_name` 和 `v.file_path AS video_path` 是同名 AS 别名
        #   3) Python `sqlite3.Row` + `dict(row)` 在**列名重复时保留第一个**——所以 dict['shop_name']
        #      拿到的是 i.shop_name=''，永远不是 COALESCE 算出的 'A门店1'；video_path 同理
        # 修法：手工枚举 i 的列，**跳过 i.shop_name / i.video_path**（让同名 AS 别名唯一）。
        """SELECT i.id, i.task_id, i.plan_time, i.account_id, i.project_id, i.video_id,
                  i.shop_id, i.status, i.fail_reason, i.fail_code, i.retry_count, i.publish_record_id,
                  i.create_time, i.update_time, i.intro_id, i.intro_snapshot, i.topics_snapshot,
                  i.declaration, i.allow_download, i.source, i.schedule_mode, i.interval_min,
                  a.nickname AS account_nickname, a.remark AS account_remark,
                  -- #fix-video-dir-shop-name（v46）：video_dir 模式 shop_id='' → LEFT JOIN miss
                  -- 改用 i.shop_name 兜底（v46 写入的列）；项目模式 i.shop_name='' → s.name
                  COALESCE(NULLIF(i.shop_name, ''), s.name, '') AS shop_name,
                  -- #fix-video-dir-video-path：video_dir 模式 i.video_id='' → LEFT JOIN generated_video miss
                  -- 改用 i.video_path 兜底（_confirm_video_dir 行 1055 写入的列）；
                  -- 项目模式 i.video_path=NULL → 走 v.file_path
                  COALESCE(NULLIF(i.video_path, ''), v.file_path, '') AS video_path,
                  v.combination_key AS video_combination_key,
                  COALESCE(p.title, json_extract(vd.value, '$.dir_name')) AS video_title
           FROM publish_task_item i
           LEFT JOIN account a ON i.account_id=a.id
           LEFT JOIN shop s ON i.shop_id=s.id
           LEFT JOIN generated_video v ON i.video_id=v.id
           LEFT JOIN project p ON i.project_id=p.id
           LEFT JOIN publish_task t ON t.id=i.task_id
           LEFT JOIN json_each(t.video_dirs_json) vd ON json_extract(vd.value, '$.id') = i.project_id
           WHERE i.task_id=? ORDER BY i.plan_time""",
        (task_id,))
    task_resp = _task_row_to_response(task, with_snapshots=True)
    return {**task_resp, "items": items}


def toggle_task(task_id: str, paused: bool) -> dict:
    """任务暂停/恢复（暂停期间到期明细顺延）。

    #bugfix：恢复时若 worker 已 break 退出，需主动 dispatch_all_waiting 唤醒；
    暂停时只改 task.status，worker 内的 task.status gate 会让 while 循环自然退出。
    """
    d = get_db()
    d.update_by_id("publish_task", task_id, {"status": "paused" if paused else "running"})
    if not paused:
        # 恢复：从 paused → running，worker 可能已 break（task.status gate 触发），主动唤醒
        try:
            n = dispatch_all_waiting(task_id)
            if n:
                logger.info("[toggle_task] 恢复后派发 {} 条 waiting task={}", n, task_id[:8])
        except Exception as exc:  # noqa: BLE001
            logger.warning("[toggle_task] 恢复派发异常: {} task={}", exc, task_id[:8])
    return d.query_one("SELECT id, status FROM publish_task WHERE id=?", (task_id,))


def cancel_task(task_id: str) -> int:
    """取消任务：只把 task.status 改 cancelled，明细状态与成品占用全部保留。

    #待生成 v50（用户拍板 2026-12-18）：取消时明细不再批量置 cancelled、成品不再
    释放——明细保留最后状态，待生成明细仍是待生成、成品占用原样保留。

    #bugfix：同时 request_cancel task_service 让 worker 抛 _TaskCancelled 退出 publish 池。
    否则 worker 仍在 while 循环占用 task_id 引用，后续 dispatch 会再起一个新 worker，
    → publish 池任务翻倍 + info.progress 双写乱
    """
    d = get_db()
    d.update_by_id("publish_task", task_id, {"status": "cancelled"})
    # 让 worker 自查 cancel_requested 后停止（_publish_one_task while 循环抛 _TaskCancelled break）
    try:
        from app.services.task_service import task_service
        if task_service.request_cancel(task_id):
            logger.info("[cancel] task={} worker 已请求退出", task_id[:8])
    except Exception as exc:  # noqa: BLE001
        logger.warning("[cancel] request_cancel 异常: {} task={}", exc, task_id[:8])
    return 0


def restart_task(task_id: str) -> dict:
    """#优化：cancelled / paused 任务可重启——task 回 running，明细重置回 waiting，重新派发。

    与 retry_task 的区别：
    - restart 处理整个任务（含 cancelled 的 success/failed/cancelled 明细）
    - retry 只复活 failed 明细，其他不动

    规则：
    - cancelled / paused 两态可重启；其他状态走原 cancel/retry 即可
    - paused 任务允许重启：worker 已被 task.status gate 阻在 while 外（cancel_requested 已发），
      拉回 running 后 dispatch 唤起新 worker，旧的 cancel 信号在新 worker 上无效
    - cancelled / failed 明细都改回 waiting 重新派发
    - success 明细保持 success 不动（避免重复发布）
    - 拉回 status='running' 后调 dispatch_all_waiting 主动派发
    """
    d = get_db()
    task = d.query_one("SELECT status FROM publish_task WHERE id=? AND deleted=0", (task_id,))
    if not task:
        raise ValueError("任务不存在")
    # #bugfix：paused 也允许重启——之前只允许 cancelled，但 paused 是 cancel 前的中间态，
    # 用户 UX 期望「暂停后能重启」跟「取消后能重启」一致
    if task["status"] not in ("cancelled", "paused"):
        raise ValueError(f"仅已取消/已暂停任务可重启，当前状态：{task['status']}")

    # 重置 cancelled/failed → waiting（success 不动，避免重复发布）
    # #fail-code（v49）：带 fail_code 的 failed（门店查不到/发布上限）是永久失败，
    # 重启也不复活——与 retry_task 同一语义（用户拍板 2026-12-12）
    reset_count = d.execute(
        """UPDATE publish_task_item SET status='waiting', fail_reason=NULL
           WHERE task_id=? AND status IN ('cancelled','failed')
             AND (fail_code IS NULL OR fail_code='')""",
        (task_id,))
    # 重新占成品
    d.execute(
        """UPDATE generated_video SET status='occupied'
           WHERE id IN (SELECT video_id FROM publish_task_item
                        WHERE task_id=? AND video_id IS NOT NULL AND video_id != ''
                          AND status='waiting')""",
        (task_id,))
    # 拉回 running
    d.update_by_id("publish_task", task_id, {"status": "running"})
    # 主动 dispatch 派发全部 waiting
    try:
        n = dispatch_all_waiting(task_id)
        logger.info("[restart_task] {} 复活 {} 条 / 派发 {} 条", task_id[:8], reset_count, n)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[restart_task] dispatch 异常: {} task={}", exc, task_id[:8])
        n = 0
    return {"reset": reset_count, "dispatched": n}


def delete_task(task_id: str) -> None:
    """删除任务（draft / finished / cancelled 三态可删；running / paused 不可删）。

    发布记录（publish_record）按 F-05-R10 永久保留。
    draft 状态兜底：先释放 publish_task_item 引用的 generated_video 占用（防
    confirm 后回滚 draft 留下的 occupied 永不归还），再硬删明细 + 软删 task。
    finished/cancelled 状态下所有明细已是 success/failed/cancelled 终态，video
    已自然归还，无须再释放。
    """
    d = get_db()
    task = d.query_one("SELECT status FROM publish_task WHERE id=? AND deleted=0", (task_id,))
    if not task:
        raise ValueError("任务不存在")
    if task["status"] not in ("draft", "finished", "cancelled"):
        raise ValueError("仅 draft / 已终态任务可删除")
    # draft 状态兜底释放视频占用：仅释放非空 video_id 行（视频目录模式 video_id 为空，跳过）
    if task["status"] == "draft":
        for it in d.query_all(
            "SELECT video_id FROM publish_task_item "
            "WHERE task_id=? AND video_id IS NOT NULL AND video_id != ''",
            (task_id,),
        ):
            d.execute("UPDATE generated_video SET status='idle' WHERE id=?", (it["video_id"],))
    d.soft_delete_by_id("publish_task", task_id)
    d.execute("DELETE FROM publish_task_item WHERE task_id=?", (task_id,))


# ---------- 调度执行（F-05.3） ----------

def _dispatch_items(item_ids: list[str]) -> int:
    """#455 改：按 task_id 分组 submit 投递——每 publish_task 一次 submit。

    旧版每 item submit → publish 池任务数 = 明细数（一个视频一个任务队列）。
    新版按 task_id 分组 → 每 task 一次 submit，worker 函数 _publish_one_task 内部
    循环原子 UPDATE waiting→publishing 抢占并调 inner（task_service pool max_workers=1
    仍限制并发）。

    关键修复 #bugfix-dispatch-claim：
    原版 dispatch 阶段对每条 item 都原子 UPDATE waiting→publishing，结果所有 waiting
    都被抢光（但只 submit 1 次），worker 进入 while 时 SELECT waiting 已空 → 立刻 break
    → done_count=0 → return "failed"，task 永远卡在「publishing 但没前进」。
    修：dispatch 只 submit 不抢 item，状态翻转由 _publish_one_task 2199-2204 行自己抢。

    参数:
        item_ids: 已在外层过滤好的 publish_task_item.id 列表
    返回:
        实际成功 submit 的 task 数（去重后）

    复用点：
    - dispatch_all_waiting：confirm/resume/启动恢复 后拉全部 waiting id 后调

    幂等：submitted_tasks 去重保证同 task 只 submit 一次（worker 已在跑 → 跳过）。
    """
    if not item_ids:
        return 0
    d = get_db()
    # #fix-dispatch-claim-XXX：dispatch 不再原子 UPDATE waiting→publishing。原版让前端
    # 立即看到状态翻转（视觉收益 ≤ 几十 ms），但代价是 worker SELECT waiting 已空 → 立刻
    # break → done_count=0 → task 立即 failed。状态翻转由 _publish_one_task 2199-2204 行
    # 自己抢即可。
    # 预取去重的 task_id + task_name：dispatch 只决定 submit 哪些 task
    marks = ",".join("?" * len(item_ids))
    rows = d.query_all(
        f"""SELECT DISTINCT pti.task_id, pt.task_name
            FROM publish_task_item pti
            JOIN publish_task pt ON pt.id = pti.task_id
            WHERE pti.id IN ({marks})""",
        tuple(item_ids))

    submitted_tasks: set[str] = set()
    # #455：跨线程并发时两个 worker 都可能抢到不同 item 但同 task → submitted_tasks 必须线程安全
    submit_lock = threading.Lock()
    count = 0
    for r in rows:
        task_id = r["task_id"]
        with submit_lock:
            if task_id in submitted_tasks:
                # 同 task 已 submit（worker 还在跑）→ 跳过
                continue
            try:
                task_service.submit("publish", r["task_name"],
                                    lambda info, tid=task_id: _publish_one_task(tid, info))
                submitted_tasks.add(task_id)
                count += 1
            except Exception as exc:  # noqa: BLE001
                # submit 失败：items 保持 waiting，需手动 retry/重新 confirm 再派发
                logger.error("[dispatch] submit 失败 task={} err={}", task_id[:8], exc)
                raise
    return count


def dispatch_all_waiting(task_id: str) -> int:
    """#confirm-kickoff-2：确认后派发任务下全部 waiting 明细（按 plan_time 升序）。

    一次拉全部 waiting 明细，原子 UPDATE 抢占（与其他 worker 并发安全）；
    submit 到 publish 池（max_workers=1 同账号串行 / 跨账号并行），前端立刻看到
    全部 waiting→publishing 的进度推进；
    - _publish_one_item 仍把 item.plan_time 作为 schedule 透传给抖音，平台仍按原
      时刻 release；本地只是更早把请求投递到 publish 池。

    幂等性：原子 UPDATE WHERE status='waiting' 保证同一明细只被一个 worker 抢占；
    重复调用本函数也会因 status 已变 publishing/success/failed 而返回 0。

    必须在事务外调用（事务内起 publish 线程池会持锁竞争）。
    """
    d = get_db()
    # #bugfix：暂停门——task.status != 'running' 时拒绝派发
    cur_task = d.query_one("SELECT status FROM publish_task WHERE id=? AND deleted=0", (task_id,))
    if not cur_task or cur_task["status"] != "running":
        return 0
    # #待生成 v50：把 pending_generate 一并纳入派发——否则全为待生成明细的任务
    # 一条都 submit 不到，worker 永远不启动，生成阶段没机会跑。
    # _dispatch_items 只按 task_id 去重 submit，不翻转明细状态，故带入安全；
    # worker 内 _publish_one_task 会先把待生成补齐再走原 waiting 循环。
    rows = d.query_all(
        """SELECT id FROM publish_task_item
           WHERE task_id=? AND status IN ('waiting', 'pending_generate')
           ORDER BY plan_time ASC, id ASC""",
        (task_id,))
    ids = [r["id"] for r in rows]
    return _dispatch_items(ids)


def _publish_one_item_inner(item_id: str, info, session=None) -> str:
    """#455 改：单条 item 发布核心逻辑（被 _publish_one_task 循环调用，不直接 submit）。

    原 _publish_one_item 的完整业务：账号校验 → 标题/话题 → 上传发布 → 回查留痕。
    #418：item.source='video_dir' 时视频来自文件系统（item.video_path），不走 generated_video；
    shop_id 实际是手动输入的门店名称（poi_id 留空，发时按名称模糊匹配）。

    状态机契约：返 "success" / "partial"（账号挂起） / "failed" / "failed"（重试耗尽）。
    用户取消抛 _TaskCancelled；外层 worker 捕获后 break 循环。

    2026-12-17：session 非 None 时用 PublishBrowserSession.publish_one（同一账号会话复用，
    不重复开关浏览器）；None 时走原 client.publish_video 路径（兼容其他调用方）。
    """
    d = get_db()
    item = d.query_one("SELECT * FROM publish_task_item WHERE id=?", (item_id,))
    if not item or item["status"] not in ("publishing", "waiting"):
        return "明细状态异常，跳过"
    is_video_dir = (item.get("source") or "project") == "video_dir"
    # 视频来源：video_dir 模式读 video_path 字段；项目模式查 generated_video
    # #bugfix：abs_video 必须在此阶段算好——后面 video_dir 模式构造 title 时会用到（避免 NameError）
    if is_video_dir:
        video_path = item.get("video_path") or ""
        if not video_path or not Path(video_path).exists():
            logger.warning("[发布] video_dir 明细 {} 视频文件不存在: {}",
                           item_id[:8], video_path)
            d.update_by_id("publish_task_item", item_id,
                           {"status": "failed", "fail_reason": "视频文件不存在或已被移动"})
            _refresh_task_progress(item["task_id"])
            info.message = "视频文件不存在"
            return "failed"
        # 视频目录模式：构造伪 video dict（_write_publish_record 取 file_path）
        video = {"id": "", "file_path": video_path}
        abs_video = Path(video_path)
        # #fix-video-dir-shop-name（v46）：item.shop_id 已统一留空字符串，店名在 item.shop_name；
        # 同时兼容老数据（v46 migration 之前的行——item.shop_id 实际是店名）做兜底。
        # id 仍放店名占位（publish_video 走"按名称匹配"路径），name 用真实店名。
        item_shop_name = item.get("shop_name") or item.get("shop_id") or ""
        shop = {
            "id": item_shop_name,  # 占位 id = 店名（publish_video 走"按名称匹配"）
            "name": item_shop_name,
            "poi_id": "",
        }
    else:
        video = d.query_one("SELECT * FROM generated_video WHERE id=?", (item["video_id"],))
        shop = d.query_one("SELECT * FROM shop WHERE id=?", (item["shop_id"],))
        abs_video = _video_abs_path(video["file_path"]) if video else None
    account = d.query_one("SELECT * FROM account WHERE id=? AND deleted=0", (item["account_id"],))

    # PR3 #56 + #59 P0 #10：进度模板 + 失败 message 字段填充
    import time
    # 任务 #66：统一用 task_service 注入的 start_ts
    start_ts = info.start_ts or time.time()
    pub_task = d.query_one("SELECT task_name, account_ids_json, project_ids_json FROM publish_task WHERE id=?", (item["task_id"],))
    # 任务 #59 P0 #10：分子恒 1 误导——改为"项目名 + 用时"，不再秀 1/总数
    project_name = pub_task["task_name"] if pub_task else "未命名任务"
    # #v42：inner 不再写 info.progress——worker 独占控制本字段
    # （保持「成功 N / 失败 M / 总 K，用时 H:MM:SS」格式贯穿任务队列展示）

    # 账号登录态二次校验（F-05-R6）
    if not account or account["status"] in ("invalid", "disabled"):
        d.update_by_id("publish_task_item", item_id,
                       {"status": "suspended", "fail_reason": "账号登录态失效，挂起"})
        notifier.notify("warn", "publish", "发布明细挂起：账号失效",
                        f"明细 {item_id[:8]} 已挂起，账号恢复后自动继续",
                        action=f"relogin:{item['account_id']}")
        info.message = f"账号登录已失效：{account.get('nickname') or account.get('remark') or '账号不存在'}"
        # 任务 #59 P0 #2：返 "partial" 而非 "账号失效挂起"（状态机契约对齐）
        return "partial"

    # 标题/话题随机（项目池+全局池，变量替换）
    title = creation_service.random_text("title", item["project_id"]) or (video["file_path"].split("/")[-1])
    topic = creation_service.random_text("topic", item["project_id"]) or ""
    title = _replace_placeholders(title, shop)
    # #292：视频目录模式标题用 intro_snapshot + 文件名前缀；video_title = 目录名
    video_title = ""
    proj_row = None
    if not is_video_dir:
        # #94：原嵌套 f-string 假设 project 存在，无 null check；项目被删时 KeyError
        # 抛到外层 except Exception 才打 logger.warning，但没标哪个缺失。先查再 null check。
        proj_row = d.query_one("SELECT title FROM project WHERE id=?", (item["project_id"],))
        if not proj_row:
            logger.warning("[发布] project 缺失 item={} project_id={}", item_id[:8], item["project_id"])
            d.update_by_id("publish_task_item", item_id,
                           {"status": "failed", "fail_reason": "项目不存在"})
            _refresh_task_progress(item["task_id"])
            info.message = "项目不存在"
            return "failed"
        video_title = proj_row["title"]
        # 项目模式下：标题优先 intro 内容
        if item.get("intro_snapshot"):
            title = item["intro_snapshot"]
    else:
        # 视频目录模式：video_title = 目录名（从 item.project_id 查 publish_task）
        task_row = d.query_one("SELECT video_dirs_json, task_name FROM publish_task WHERE id=?", (item["task_id"],))
        try:
            vds = json.loads(task_row["video_dirs_json"] or "[]") if task_row else []
            vd = next((v for v in vds if v.get("id") == item["project_id"]), None)
            video_title = vd["dir_name"] if vd else "video_dir"
        except Exception:
            video_title = "video_dir"
        # 视频目录模式：标题用 intro 内容（manual_intros 轮转）
        if item.get("intro_snapshot"):
            title = item["intro_snapshot"]
        else:
            title = f"{video_title}_{Path(str(abs_video)).stem}"

    # 会话复用模式（session 非 None）：浏览器已由 worker 打开并持有，无需 client/cookie
    client = get_douyin_client() if session is None else None
    cookie = account_service.get_cookie(account["id"]) if session is None else ""
    logger.info("[发布] 开始发布明细 {id}：账号={acc} 门店={shop} 视频={video} source={src}",
                id=item_id[:8], acc=account["nickname"] or account["remark"],
                shop=shop["name"] if shop else "?",
                video=str(abs_video).split("/")[-1], src=item.get("source") or "project")
    retry = 0
    # 透传 plan_time 给抖音做平台定时发布；retry_task 已过滤掉过期明细，这里不再降级
    schedule_param = item.get("plan_time") or ""
    # #bugfix：plan_time 已过期 → 直接标 failed 跳过（抖音会判「定时发布时间已过」拒收，省一次重试）
    if schedule_param:
        from datetime import datetime as _dt
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                when = _dt.strptime(schedule_param, fmt)
                if when <= _dt.now():
                    d.update_by_id("publish_task_item", item_id,
                                   {"status": "failed", "fail_reason": "计划发布时间已过，跳过"})
                    _refresh_task_progress(item["task_id"])
                    info.message = "计划发布时间已过"
                    logger.warning("[发布] 明细 {} plan_time={} 已过期，跳过派发",
                                   item_id[:8], schedule_param)
                    return "failed"
                break
            except ValueError:
                continue
    # #129：发布循环顶部检查取消——发布动作可能要等几分钟上传/审核
    raise_for_cancel(info)
    # #高危-2：retry 期间取消 → 视频占用必须释放，否则卡在 occupied 永不退出
    try:
        # 任务 #59 P1 #8：while retry < MAX_RETRY（首次尝试 + (MAX_RETRY-1) 次重试 = MAX_RETRY 次发送）
        while retry < MAX_RETRY:
            try:
                # #bugfix：location 必须用门店**名称**而非 poi_id（抖音搜索按名称匹配；
                # poi_id 是抖音内部 ID，搜索不到会直接 fail）。视频目录模式同理。
                # shop 可能为 None（项目模式下 shop 被软删）—— 退化为空串
                shop_name = (shop.get("name") if shop else "") or ""
                if session is not None:
                    # 2026-12-17 会话复用：同一账号浏览器已开，连发不重开
                    result = session.publish_one(
                        video_path=abs_video, title=title,
                        declaration="无需添加自主声明",
                        location=shop_name,
                        schedule=schedule_param,
                        allow_save=bool(item.get("allow_download")),
                    )
                else:
                    result = client.publish_video(
                        cookie, str(abs_video), title, topic, shop_name,
                        account_id=account["id"],
                        schedule=schedule_param,
                        allow_save=bool(item.get("allow_download")),
                    )
                if result.get("success"):
                    # #bugfix：视频目录模式先 move 到 _published/，再写 record 拿新路径
                    # 否则 record.video_local_path 存的是旧路径，「定位」按钮失效
                    if is_video_dir:
                        from app.services.video_dir_service import move_to_published
                        new_abs = move_to_published(str(abs_video))
                        video = {"id": "", "file_path": new_abs}
                    record_id = _write_publish_record(item, account, shop, title, topic,
                                                      video, video_title, result["online_video_id"])
                    # #publish-count：发布成功后门店 publish_count +1
                    # （项目模式用 shop.id、video_dir 模式按 shop.name 反查；详见 _inc_shop_publish_count）
                    _inc_shop_publish_count(d, is_video_dir, shop)
                    # #成品状态机：发布成功 → 项目模式成品由 occupied 转 published（可删终态，
                    # 不再参与后续分配）。video_dir 模式 item.video_id 为空，无成品记录可改。
                    if item.get("video_id"):
                        d.execute("UPDATE generated_video SET status='published' WHERE id=?",
                                  (item["video_id"],))
                    d.update_by_id("publish_task_item", item_id, {
                        "status": "success", "publish_record_id": record_id,
                        "fail_reason": None, "fail_code": None})
                    _refresh_task_progress(item["task_id"])
                    # PR3 #56 + #59 P0 #10：progress 改"项目名 + 用时"（账号/视频数分子恒 1 误导）
                    # #v42：success 走 info.message——worker 独占控制 progress 字段
                    info.message = f"发布成功：{video_title}（用时 {_fmt_hms(time.time() - start_ts)}）"
                    logger.info("[发布] 明细 {id} 发布成功，线上视频 {oid}",
                                id=item_id[:8], oid=result["online_video_id"])
                    return "success"
                # 发布明确失败：内容违规类不重试（F-05-R4）
                # #fail-code（v49）：归类失败代码——门店查不到 / 发布上限 打码禁止重试，
                # 其余（含内容违规）fail_code 留空维持可重试语义（用户拍板 2026-12-12）
                fail_msg = result.get("message", "发布失败")
                fail_code = _classify_fail_code(fail_msg)
                d.update_by_id("publish_task_item", item_id, {
                    "status": "failed", "fail_reason": fail_msg,
                    **({"fail_code": fail_code} if fail_code else {})})
                if not is_video_dir:
                    _release_video(item["video_id"])
                _refresh_task_progress(item["task_id"])
                if fail_code == FAIL_CODE_PUBLISH_LIMIT:
                    # 账号级熔断：发布上限是账号维度的硬约束，该账号剩余 waiting
                    # 明细（含其他任务）继续跑也必然失败 → 一并标失败，省掉逐条
                    # 开浏览器的空转（用户拍板 2026-12-12）
                    _fail_account_waiting_on_limit(d, account)
                info.message = fail_msg
                logger.warning("[发布] 明细 {id} 明确失败：{msg} fail_code={fc}",
                               id=item_id[:8], msg=fail_msg,
                               fc=fail_code or "-")
                # 任务 #59 P0 #2：返 "failed" 而非 "发布失败：..."（状态机契约对齐）
                return "failed"
            except LoginInvalidError:
                d.update_by_id("publish_task_item", item_id,
                               {"status": "suspended", "fail_reason": "账号登录态失效，挂起"})
                d.update_by_id("account", account["id"], {"status": "invalid"})
                notifier.notify("warn", "publish", "发布失败：账号失效",
                                "明细已挂起", action=f"relogin:{account['id']}")
                info.message = f"账号登录已失效：{account.get('nickname') or account.get('remark') or account['id']}"
                logger.warning("[发布] 明细 {id} 账号失效挂起", id=item_id[:8])
                # 任务 #59 P0 #2：账号失效挂起视为"部分失败"（业务上后续会重试）
                return "partial"
            except RiskControlError as e:
                retry += 1
                logger.warning("[发布] 明细 {id} 风控拦截（第 {r}/{m} 次重试）：{e}",
                               id=item_id[:8], r=retry, m=MAX_RETRY, e=e)
                if retry >= MAX_RETRY:
                    d.update_by_id("publish_task_item", item_id,
                                   {"status": "failed", "fail_reason": f"风控拦截：{e}"})
                    if not is_video_dir:
                        _release_video(item["video_id"])
                    _refresh_task_progress(item["task_id"])
                    info.message = "抖音风控拦截，稍后自动重试"
                    # 任务 #59 P0 #2：返 "failed" 状态机契约对齐
                    return "failed"
                interruptible_sleep(min(60 * retry, 300), info)
            except Exception as e:  # noqa: BLE001 网络类可重试
                retry += 1
                logger.warning("[发布] 明细 {id} 异常（第 {r}/{m} 次重试）：{e}",
                               id=item_id[:8], r=retry, m=MAX_RETRY, e=e)
                if retry >= MAX_RETRY:
                    d.update_by_id("publish_task_item", item_id,
                                   {"status": "failed", "fail_reason": str(e)})
                    if not is_video_dir:
                        _release_video(item["video_id"])
                    _refresh_task_progress(item["task_id"])
                    info.message = f"发布异常：{e}"
                    # 任务 #59 P0 #2：返 "failed" 状态机契约对齐
                    return "failed"
                interruptible_sleep(min(60 * retry, 300), info)
        info.message = "多次重试仍失败"
        # 任务 #59 P0 #2：返 "failed" 状态机契约对齐
        return "failed"
    except _TaskCancelled:
        # #高危-2：取消路径释放视频 + 标 cancelled（避免 retry 期间 cancel 视频卡死）
        # 已成功发布的（status=success）跳过——上面 return 已成功路径
        current = d.query_one("SELECT status FROM publish_task_item WHERE id=?", (item_id,))
        if current and current["status"] not in ("success", "failed", "cancelled"):
            d.update_by_id("publish_task_item", item_id, {"status": "cancelled", "fail_reason": "用户取消"})
            if not is_video_dir:
                _release_video(item["video_id"])
            _refresh_task_progress(item["task_id"])
        info.message = "已取消"
        logger.info("[发布] 明细 {id} 用户取消，视频已释放", id=item_id[:8])
        raise


def _open_publish_session(account: dict):
    """为账号打开一个可复用发布会话（2026-12-17）。

    失败抛异常，调用方负责降级到逐条老路径。检查项与 client.publish_video 一致：
    profile/cookies 缺失快速失败；headless 沿用 browser_show_window 配置。
    """
    from app.core.douyin.publish_actions import PublishBrowserSession
    from app.services.douyin_account import get_profile_dir, get_account_manager
    from app.services.setting_service import load_settings

    account_id = account["id"]
    profile_dir = get_profile_dir(account_id)
    account_dir = get_account_manager()._account_dir(account_id)
    has_cookies = ((profile_dir / "Default" / "Network" / "Cookies").exists()
                   or (profile_dir / "Default" / "Cookies").exists())
    if not has_cookies:
        raise LoginInvalidError(f"账号 {account_id} profile 缺失或 cookies 为空，请先登录")
    try:
        headless = not load_settings().get("browser_show_window", False)
    except Exception:
        headless = True
    session = PublishBrowserSession(
        profile_dir, headless=headless, account_dir=account_dir, risk_wait_seconds=300)
    session.open()
    return session


def _generate_pending_items(task_id: str, info) -> None:
    """#待生成 v50：发布 worker 内先把本任务所有 pending_generate 明细的视频补齐。

    生成与发布都在发布任务内完成——本函数即"先生成"阶段，跑完才进原发布循环。
    流程：按项目分组统计缺口 → create_generate_task 入 generate 池（独立队列，
    与 publish 池不互相阻塞）→ 轮询等生成任务终态 → 取该项目 idle 成品回填
    video_id、成品标 occupied、明细转 waiting。生成失败/取消则明细标 failed。

    取消语义（用户拍板 2026-12-18）：取消/暂停只改 task.status，明细状态保留
    最后状态、成品占用保留。故本函数在检测到任务非 running 时直接返回，不改动
    任何 pending_generate 明细；已生成的成品保持 idle 留在池里供后续复用。
    """
    d = get_db()
    pending = d.query_all(
        f"SELECT id, project_id FROM publish_task_item "
        f"WHERE task_id=? AND status='{ITEM_STATUS_PENDING_GENERATE}'",
        (task_id,))
    if not pending:
        return

    task_row = d.query_one("SELECT status FROM publish_task WHERE id=?", (task_id,))
    if not task_row or task_row["status"] != "running":
        logger.info("[待生成] 任务 {} 非 running（{}），跳过生成阶段",
                    task_id[:8], (task_row or {}).get("status"))
        return

    # 按项目统计缺口（一个项目一次生成，复用现有 create_generate_task 的可生成数校验）
    gap_by_project: dict[str, int] = {}
    for r in pending:
        pid = r["project_id"]
        gap_by_project[pid] = gap_by_project.get(pid, 0) + 1
    logger.info("[待生成] 任务 {} 待补 {} 条，涉及 {} 个项目",
                task_id[:8], len(pending), len(gap_by_project))

    gen_jobs: list[tuple[str, str]] = []  # (generate_task_id, project_id)
    for pid, gap in gap_by_project.items():
        try:
            raise_for_cancel(info)
        except _TaskCancelled:
            raise
        try:
            res = creation_service.create_generate_task(pid, gap)
            gen_jobs.append((res["generate_task_id"], pid))
            logger.info("[待生成] 项目 {} 提交生成 {} 条 → generate_task {}",
                        str(pid)[:8], gap, res["generate_task_id"][:8])
        except Exception as exc:  # noqa: BLE001 生成本身失败 → 该项目明细标失败，不卡住其它项目
            logger.warning("[待生成] 项目 {} 生成提交失败：{}", str(pid)[:8], exc)
            reason = f"自动生成失败：{exc}"
            for r in pending:
                if r["project_id"] == pid:
                    d.update_by_id("publish_task_item", r["id"],
                                   {"status": "failed", "fail_reason": reason})
            _refresh_task_progress(task_id)

    if not gen_jobs:
        return

    # 轮询等所有生成任务终态（generate 表 status：finished/failed/cancelled）
    _TERMINAL = {"finished", "failed", "cancelled"}
    while True:
        try:
            raise_for_cancel(info)
        except _TaskCancelled:
            raise
        # 任务被取消/暂停 → 立即停手，明细保留 pending_generate，成品留在池里
        cur = d.query_one("SELECT status FROM publish_task WHERE id=?", (task_id,))
        if not cur or cur["status"] != "running":
            logger.info("[待生成] 任务 {} 状态变为 {}，生成阶段停手",
                        task_id[:8], (cur or {}).get("status"))
            return
        unfinished = [g for g in gen_jobs
                      if (d.query_one("SELECT status FROM generate_task WHERE id=?", (g[0],)) or {}).get("status") not in _TERMINAL]
        if not unfinished:
            break
        interruptible_sleep(1.0, info)

    # 回填：每个项目把新生成的 idle 成品分配给该项目的 pending 明细
    for gen_id, pid in gen_jobs:
        gen_row = d.query_one("SELECT status, fail_count FROM generate_task WHERE id=?", (gen_id,))
        item_ids = [r["id"] for r in pending if r["project_id"] == pid]
        if (gen_row or {}).get("status") != "finished":
            reason = f"自动生成未成功（状态 {gen_row.get('status') if gen_row else '未知'}）"
            for iid in item_ids:
                d.update_by_id("publish_task_item", iid,
                               {"status": "failed", "fail_reason": reason})
            logger.warning("[待生成] 项目 {} 生成任务 {} 未成功，{} 条明细标失败",
                           str(pid)[:8], gen_id[:8], len(item_ids))
            continue
        videos = d.query_all(
            "SELECT id FROM generated_video WHERE project_id=? AND status='idle' ORDER BY create_time",
            (pid,))
        filled = 0
        for iid in item_ids:
            if filled >= len(videos):
                d.update_by_id("publish_task_item", iid,
                               {"status": "failed", "fail_reason": "自动生成数量不足"})
                continue
            vid = videos[filled]["id"]
            d.update_by_id("publish_task_item", iid,
                           {"video_id": vid, "status": "waiting"})
            d.execute("UPDATE generated_video SET status='occupied' WHERE id=?", (vid,))
            filled += 1
        logger.info("[待生成] 项目 {} 回填 {} / {} 条", str(pid)[:8], filled, len(item_ids))
    _refresh_task_progress(task_id)


def _publish_one_task(task_id: str, info) -> str:
    """task 维度 worker：按账号分组顺序执行 waiting 明细直到全部 done 或取消/暂停。

    2026-12-17 优化：同账号的明细在同一条浏览器会话里连发，跑完该账号才关闭浏览器
    （原来每条明细都开关一次浏览器，慢且扰动大）。跨账号仍严格串行，publish 池
    max_workers=1 不变——不引入并发，避免 profile 冲突和风控关联。

    执行结构：
      取全部 waiting → 按 account_id 分组（组内保持 plan_time 升序）→
      逐账号组：open 会话 → 组内原子抢占 + 逐条 inner → finally close 会话。

    降级：会话打开失败（profile 缺失/浏览器异常）→ session=None → inner 走原
    client.publish_video 逐条路径，行为与改造前完全一致。

    取消：raise_for_cancel 抛 _TaskCancelled → 停止处理 + finally close 会话，
    返回 partial；剩余 waiting 由 cancel_task API 批量转 cancelled。
    暂停：task.status != 'running' → 停止本轮，等 toggle_task 恢复唤醒。

    进度模板沿用："成功 N / 失败 M / 总 K，用时 X"（worker 独占 info.progress）。
    """
    import time as _time
    d = get_db()
    start_ts = info.start_ts or _time.time()
    task = d.query_one("SELECT task_name, status FROM publish_task WHERE id=?", (task_id,))
    task_name = (task["task_name"] if task else "未命名任务")
    total = d.query_one(
        "SELECT COUNT(*) AS c FROM publish_task_item WHERE task_id=?", (task_id,))["c"]

    done_count = 0
    any_partial = False
    any_failed = False

    info.progress = f"成功 0 / 失败 0 / 总 {total}，用时 {_fmt_hms(_time.time() - start_ts)}"

    # 暂停门缓存：每 3s 强刷一次 task.status，避免每条明细多一次 round-trip
    def _task_running() -> bool:
        now_ts = _time.time()
        last_check = getattr(info, "cache_task_status_last_ts", 0.0)
        cached = getattr(info, "cache_task_status", None)
        if (now_ts - last_check) >= 3 or cached is None:
            cur = d.query_one("SELECT status FROM publish_task WHERE id=?", (task_id,))
            cached = cur["status"] if cur else None
            info.cache_task_status = cached
            info.cache_task_status_last_ts = now_ts
        return bool(cached) and cached == "running"

    def _bump_progress():
        nonlocal total
        counts = d.query_one(
            """SELECT
                   COUNT(*) AS total,
                   SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS success_total,
                   SUM(CASE WHEN status='failed'  THEN 1 ELSE 0 END) AS failed_total
               FROM publish_task_item WHERE task_id=?""",
            (task_id,))
        total = counts["total"] or 0
        info.progress = (f"成功 {counts['success_total'] or 0} / 失败 {counts['failed_total'] or 0} "
                         f"/ 总 {total}，用时 {_fmt_hms(_time.time() - start_ts)}")

    stop = False  # 取消/暂停后置 True，停止后续账号组

    # #待生成 v50：发布前先补齐本任务所有待生成明细的视频（生成+发布都在本 worker 内）
    # 必须在 while 循环之前——否则全为待生成明细时 rows 为空会直接 break，
    # 任务被误判 failed。_TaskCancelled 不吞，交给 task_service 统一记 cancelled。
    try:
        _generate_pending_items(task_id, info)
    except _TaskCancelled:
        any_partial = True
        return "partial"

    while not stop:
        try:
            raise_for_cancel(info)
        except _TaskCancelled:
            any_partial = True
            break
        if not _task_running():
            break

        # 取全部 waiting（plan_time 升序），按 account_id 分组；组内顺序保持 plan_time。
        # 账号组顺序 = 各账号第一条明细的出现顺序（即最早待发时间顺序）。
        rows = d.query_all(
            """SELECT id, account_id FROM publish_task_item
               WHERE task_id=? AND status='waiting'
               ORDER BY plan_time ASC, id ASC""",
            (task_id,))
        if not rows:
            break

        groups: dict[str, list[str]] = {}
        for r in rows:
            groups.setdefault(r["account_id"], []).append(r["id"])

        for acc_id, item_ids in groups.items():
            if stop:
                break
            try:
                raise_for_cancel(info)
            except _TaskCancelled:
                any_partial = True
                stop = True
                break
            if not _task_running():
                stop = True
                break

            # 为该账号开一条会话；账号失效或打开失败则降级逐条老路径
            session = None
            account = d.query_one("SELECT * FROM account WHERE id=? AND deleted=0", (acc_id,))
            if account and account["status"] not in ("invalid", "disabled"):
                try:
                    session = _open_publish_session(account)
                except Exception as exc:  # noqa: BLE001 会话失败降级，不改变原错误语义
                    logger.warning("[发布] 账号 {} 会话打开失败，降级逐条发布：{}",
                                   str(acc_id)[:8], exc)

            try:
                for item_id in item_ids:
                    try:
                        raise_for_cancel(info)
                    except _TaskCancelled:
                        any_partial = True
                        stop = True
                        break
                    if not _task_running():
                        stop = True
                        break

                    # 原子抢占：防止与其他 worker 并发
                    changed = d.execute(
                        "UPDATE publish_task_item SET status='publishing' WHERE id=? AND status='waiting'",
                        (item_id,))
                    if not changed:
                        continue

                    try:
                        result = _publish_one_item_inner(item_id, info, session=session)
                    except _TaskCancelled:
                        any_partial = True
                        stop = True
                        break

                    if result == "success":
                        done_count += 1
                    elif result == "partial":
                        # 账号挂起——后续 resume_suspended_items 可恢复；算部分成功
                        done_count += 1
                        any_partial = True
                    else:  # failed
                        any_failed = True
                    _bump_progress()
            finally:
                # 该账号全部明细处理完（或取消/暂停）→ 关闭会话 flush profile
                if session is not None:
                    try:
                        session.close()
                    except Exception as exc:  # noqa: BLE001 关闭失败不影响任务终态
                        logger.warning("[发布] 账号 {} 会话关闭异常：{}", str(acc_id)[:8], exc)

    # 终态：全失败 → failed；有失败或挂起 → partial；全成功 → success
    if done_count == 0:
        return "failed"
    if any_failed or any_partial:
        return "partial"
    return "success"


def _replace_placeholders(title: str, shop: dict | None) -> str:
    """标题变量占位符替换：{门店名} {城市} {类目}。None/非字符串统一退化为空串。"""
    if not shop:
        return title

    def _s(v) -> str:
        return v if isinstance(v, str) else (v or "")

    return (title.replace("{门店名}", _s(shop.get("name", "")))
                 .replace("{城市}", _s(shop.get("city")))
                 .replace("{类目}", _s(shop.get("category", ""))))


def _video_abs_path(rel_path: str):
    """成品相对路径转绝对。"""
    from app.services.setting_service import get_data_dir
    return get_data_dir() / rel_path


def _write_publish_record(item: dict, account: dict, shop: dict, title: str, topic: str,
                          video: dict, video_title: str, online_video_id: str) -> str:
    """写发布记录（F-06-R1/R2 快照冗余）。

    #413：把 publish_task_item 上的 intro/topics/declaration/allow_download 透传，
    发布记录永久保留发布时的配置快照。

    shop 可能为 None（项目模式下 shop 被软删）—— 退化为空字符串/None。
    """
    d = get_db()
    import json as _json
    raw_topics = item.get("topics_snapshot") or "[]"
    try:
        topics_list = _json.loads(raw_topics) if isinstance(raw_topics, str) else (raw_topics or [])
    except _json.JSONDecodeError:
        topics_list = []
    shop = shop or {}
    return d.insert("publish_record", {
        "publish_title": title,
        "publish_topics": topic,
        "publish_time": now_str(),
        "video_title": video_title,
        "account_id": account["id"],
        "account_snapshot": account.get("remark") or account.get("nickname", ""),
        "shop_id": shop.get("id") or "",
        "shop_snapshot": f"{shop.get('name', '')}|{shop.get('category', '')}",
        "project_id": item["project_id"],
        "video_id": video["id"],
        "video_local_path": video["file_path"],
        "online_video_id": online_video_id,
        "task_item_id": item["id"],
        "intro_snapshot": item.get("intro_snapshot"),
        "topics_snapshot": _json.dumps(topics_list, ensure_ascii=False),
        "declaration": item.get("declaration"),
        "allow_download": item.get("allow_download"),
    })


def _inc_shop_publish_count(d, is_video_dir: bool, shop: dict | None) -> None:
    """视频发布成功后，给门店 publish_count +1（#publish-count）。

    两种模式：
    - 项目模式（is_video_dir=False）：shop["id"] 直接就是真 shop.id，单条 UPDATE。
    - 视频目录模式（is_video_dir=True）：shop["id"] 是店名占位符（v46 之后
      publish_record.shop_id=""，#fix-video-dir-shop-name 前置修复留下的兼容；
      v46 之前曾存店名）。按 shop["name"] 反查真实 shop.id
      （is_added=1 AND is_cps=1 的第一家，与 wizard list_project_shops 加载约束
      对齐——只统计「发布中心在用」的店）。

    静默策略：
      - shop 缺失 / shop["id"] 空 / 按 name 反查不到 → 不计入
      - 不抛错：发布次数是 UI 统计指标，不应阻塞发布主流程

    注意：故意不查 shop.deleted=0（反查 SQL 里 already 加 AND s.deleted=0）。
    """
    if not shop:
        return
    target_id: str | None = None
    if is_video_dir:
        name = (shop.get("name") or "").strip()
        if not name:
            return
        row = d.query_one(
            "SELECT id FROM shop "
            "WHERE name=? AND deleted=0 "
            "  AND is_added_to_library=1 AND is_cps=1 "
            "ORDER BY id LIMIT 1",
            (name,),
        )
        if not row:
            return
        target_id = row["id"]
    else:
        target_id = (shop.get("id") or "").strip()
        if not target_id:
            return
    d.execute(
        "UPDATE shop SET publish_count = publish_count + 1 WHERE id=?",
        (target_id,),
    )


def _release_video(video_id: str) -> None:
    """失败释放成品占用（F-05-R2；表无 update_time 列）。"""
    get_db().execute("UPDATE generated_video SET status='idle' WHERE id=?", (video_id,))


def _fail_account_waiting_on_limit(d, account: dict) -> int:
    """#fail-code 账号级熔断：发布上限命中 → 该账号所有任务的 waiting 明细一并标失败。

    上限是抖音账号维度的硬约束——剩余明细继续跑也必然逐条再失败（每条都要
    开浏览器 + 上传 + 等拒），所以直接终态化：
      • status='failed' + fail_code=PUBLISH_LIMIT（retry_task/restart_task 跳过）
      • 项目模式释放成品占用（video_dir 模式无占用）
      • 刷各受影响任务的进度（可能直接 finished）

    范围 = 所有任务（用户拍板 2026-12-12）；只动 waiting，不碰
    publishing（当前条）/ suspended（账号挂起是另一语义）/ 终态。
    返回熔断的明细数。
    """
    account_id = account["id"]
    rows = d.query_all(
        """SELECT id, task_id, video_id, source FROM publish_task_item
           WHERE account_id=? AND status='waiting'""",
        (account_id,))
    if not rows:
        return 0
    reason = "已达发布上限，剩余计划一并失败"
    task_ids: set[str] = set()
    for r in rows:
        d.update_by_id("publish_task_item", r["id"], {
            "status": "failed", "fail_reason": reason,
            "fail_code": FAIL_CODE_PUBLISH_LIMIT,
        })
        if (r.get("source") or "project") != "video_dir" and r.get("video_id"):
            _release_video(r["video_id"])
        task_ids.add(r["task_id"])
    for tid in task_ids:
        _refresh_task_progress(tid)
    logger.warning(
        "[发布] 账号 {acc} 命中发布上限，熔断 {n} 条 waiting 明细（涉及 {t} 个任务）",
        acc=account.get("nickname") or account.get("remark") or account_id,
        n=len(rows), t=len(task_ids))
    try:
        notifier.notify(
            "warn", "publish", "发布上限已命中",
            f"账号「{account.get('nickname') or account.get('remark') or account_id}」"
            f"已达发布上限，剩余 {len(rows)} 条计划已一并失败，不再重试")
    except Exception as exc:  # noqa: BLE001 通知失败不影响熔断结果
        logger.warning("[发布] 熔断通知失败: {}", exc)
    return len(rows)


def _refresh_task_progress(task_id: str) -> None:
    """刷新任务成功/失败计数；全部终态则完成任务并通知。"""
    d = get_db()
    total = d.query_one("SELECT COUNT(*) AS c FROM publish_task_item WHERE task_id=?", (task_id,))["c"]
    done = d.query_one(
        "SELECT COUNT(*) AS c FROM publish_task_item WHERE task_id=? AND status IN ('success','failed','cancelled')",
        (task_id,))["c"]
    success = d.query_one(
        "SELECT COUNT(*) AS c FROM publish_task_item WHERE task_id=? AND status='success'", (task_id,))["c"]
    fail = d.query_one(
        "SELECT COUNT(*) AS c FROM publish_task_item WHERE task_id=? AND status='failed'", (task_id,))["c"]
    d.update_by_id("publish_task", task_id, {"success_count": success, "fail_count": fail})
    if done >= total:
        d.update_by_id("publish_task", task_id, {"status": "finished"})
        task = d.query_one("SELECT task_name FROM publish_task WHERE id=?", (task_id,))
        notifier.notify("info", "publish", f"发布任务完成：{task['task_name']}",
                        f"成功 {success} / 失败 {fail}")


def resume_suspended_items(account_id: str) -> int:
    """账号恢复后，其挂起明细恢复待发布（F-05-R6），返回恢复数。"""
    d = get_db()
    return d.execute(
        """UPDATE publish_task_item SET status='waiting'
           WHERE account_id=? AND status='suspended'""",
        (account_id,))


def retry_task(task_id: str) -> dict:
    """任务级重试：遍历 failed 明细，按 plan_time 阈值分流。

    - plan_time - now >= RETRY_MIN_GAP_HOURS → 复活 waiting，立即 dispatch_all_waiting
      主动唤醒 worker（#bugfix：旧版只复活 waiting 不主动派发 → 复活后无明细执行）
    - plan_time - now <  RETRY_MIN_GAP_HOURS → 永久 failed 关闭，释放成品占回 idle

    plan_time 一律不改（保留用户原定时）。
    返回 {retried: N, closed: M} 便于前端 toast。
    """
    d = get_db()
    task = d.query_one("SELECT id, status FROM publish_task WHERE id=?", (task_id,))
    if not task:
        raise ValueError("任务不存在")
    if task["status"] == "cancelled":
        raise ValueError("已取消任务不可重试")
    # #bugfix：finished 任务允许 retry——复活明细的同时把 task 拉回 running，
    # 否则 dispatch_all_waiting gate 一直拒，明细永远 waiting 不出库
    if task["status"] == "finished":
        d.update_by_id("publish_task", task_id, {"status": "running"})
        task["status"] = "running"
    # #bugfix：paused 任务允许 retry（复活明细等 resume 派发）但 running 任务才立即 dispatch
    _task_active = task["status"] == "running"

    failed_items = d.query_all(
        # #待生成 v50：多查 fail_reason——retry 要据此区分"现场生成失败"(回 pending_generate)
        # 与"发布失败"(回 waiting)，不能只看 video_id 是否为空
        "SELECT id, plan_time, video_id, retry_count, fail_reason FROM publish_task_item "
        "WHERE task_id=? AND status='failed' "
        # #fail-code（v49）：非空 fail_code = 永久失败（门店查不到/发布上限），
        # 手动重试也跳过——重跑必然再失败，白开浏览器（用户拍板 2026-12-12）
        "AND (fail_code IS NULL OR fail_code='')",
        (task_id,))
    if not failed_items:
        return {"retried": 0, "closed": 0}

    now = datetime.now()
    retried = 0
    closed = 0
    for it in failed_items:
        gap_ok = False
        if it["plan_time"]:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    when = datetime.strptime(it["plan_time"], fmt)
                    gap_ok = (when - now) >= timedelta(hours=RETRY_MIN_GAP_HOURS)
                    break
                except ValueError:
                    continue
        # #待生成 v50：现场生成失败的明细（fail_reason 带"自动生成"标记）复活回
        # pending_generate 让 worker 重新生成；其余（发布失败）保持原逻辑回 waiting
        # + 重新占成品。不能仅凭 video_id 空判定——老数据/视频目录模式也会空，会误伤。
        is_gen_fail = str(it.get("fail_reason") or "").startswith(_PENDING_GEN_FAIL_PREFIX)
        if gap_ok:
            d.update_by_id("publish_task_item", it["id"], {
                "status": ITEM_STATUS_PENDING_GENERATE if is_gen_fail else "waiting",
                "fail_reason": None, "retry_count": 0,
            })
            if not is_gen_fail:
                d.execute("UPDATE generated_video SET status='occupied' WHERE id=?",
                          (it["video_id"],))
            retried += 1
        else:
            # 关闭：保留 failed 终态，释放成品，写明关闭原因
            reason = (f"计划时间 {it['plan_time']} 距当前不足"
                      f"{RETRY_MIN_GAP_HOURS}小时，已关闭")
            d.update_by_id("publish_task_item", it["id"], {
                "status": "failed",
                "fail_reason": reason,
                "retry_count": (it["retry_count"] or 0) + 1,
            })
            if not is_gen_fail:
                d.execute("UPDATE generated_video SET status='idle' WHERE id=?",
                          (it["video_id"],))
            closed += 1

    # #bugfix：复活后必须主动 dispatch，否则等不到 worker。
    # paused 任务不 dispatch（dispatch_all_waiting 内部 gate 会拒），等 resume 唤醒
    if retried:
        logger.info("[retry_task] {} 复活 {} 条 / 关闭 {} 条", task_id, retried, closed)
        if _task_active:
            try:
                n = dispatch_all_waiting(task_id)
                if n:
                    logger.info("[retry_task] {} 主动派发 {} 条 waiting",
                                task_id[:8], n)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[retry_task] dispatch 异常: {} task={}", exc, task_id[:8])
    return {"retried": retried, "closed": closed}


# ---------- 发布记录（F-06） ----------

def resolve_record_video_path(raw: str) -> tuple[str, bool]:
    """解析发布记录的 video_local_path → (绝对路径, 文件是否存在)。

    与 GET /publish/records/{id}/abs-path 共用同一套判定，避免列表「预览」按钮
    与真实文件状态不一致。兼容：
      • 相对路径（项目模式）以 data_dir 为基准；
      • 视频目录模式下发布后文件被移入 _published/ 子目录的兼容查找。
    """
    from pathlib import Path
    from app.services.setting_service import get_data_dir
    if not raw:
        return "", False
    p = Path(raw)
    if not p.is_absolute():
        p = get_data_dir() / p
    if p.exists():
        return str(p), True
    parent, name = p.parent, p.name
    if parent.name != "_published":
        candidate = parent / "_published" / name
        if candidate.exists():
            return str(candidate), True
    return str(p), False


def list_records(account_id: str = "", shop_id: str = "", project_id: str = "",
                 start_time: str = "", end_time: str = "", page: int = 1, page_size: int = 20,
                 keyword: str = "") -> dict:
    """发布记录分页查询（F-06.1；#456：单字段入参查询 + 关键词搜索）。

    参数:
        keyword: 搜索关键词，匹配 publish_title / intro_snapshot / account_snapshot / shop_snapshot
    """
    d = get_db()
    where = "WHERE 1=1"
    params: list = []
    if account_id:
        where += " AND r.account_id=?"
        params.append(account_id)
    if shop_id:
        where += " AND r.shop_id=?"
        params.append(shop_id)
    if project_id:
        where += " AND r.project_id=?"
        params.append(project_id)
    if start_time:
        where += " AND r.publish_time>=?"
        params.append(start_time)
    if end_time:
        where += " AND r.publish_time<=?"
        params.append(end_time)
    if keyword:
        # #456：关键词 4 字段模糊匹配
        where += " AND (r.publish_title LIKE ? OR r.intro_snapshot LIKE ? OR r.account_snapshot LIKE ? OR r.shop_snapshot LIKE ?)"
        kw = f"%{keyword}%"
        params.extend([kw, kw, kw, kw])
    result = d.query_page(
        f"""SELECT r.*, t.title AS project_title,
                   i.plan_time AS plan_time, i.status AS item_status, i.fail_reason AS item_fail_reason
            FROM publish_record r
            LEFT JOIN project t ON r.project_id=t.id
            LEFT JOIN publish_task_item i ON i.id = r.task_item_id
            {where} ORDER BY r.publish_time DESC""",
        tuple(params), page, page_size)
    # 预览按钮按文件是否存在显示（删除已发布成品后路径快照仍在、文件已删）
    for row in result["list"]:
        _, row["video_exists"] = resolve_record_video_path(row["video_local_path"] or "")
    return result


def export_records(filters: dict, out_path: str) -> str:
    """导出发布记录 Excel（openpyxl，F-06.3）。"""
    from openpyxl import Workbook
    result = list_records(page=1, page_size=100000, **filters)
    wb = Workbook()
    ws = wb.active
    ws.title = "发布记录"
    headers = ["发布标题", "发布话题", "发布时间", "视频标题", "账号", "门店", "本地地址", "线上作品ID"]
    ws.append(headers)
    for r in result["list"]:
        ws.append([
            r["publish_title"], r["publish_topics"], r["publish_time"], r["video_title"],
            r["account_snapshot"], r["shop_snapshot"], r["video_local_path"], r["online_video_id"],
        ])
    wb.save(out_path)
    return out_path

"""算力码服务（需求22，2026-09-04）：订阅天数卡

商业模式（客户确认）：纯订阅天数卡。
- 管理后台批量生成算力码（每组填有效天数 N，10=10天卡 / 30=月卡 / 90=季卡...），不写价格
- 客户在「设备管理」输入码激活 → 账号级 compute_expires_at 顺延 N 天（名下所有设备共享）
- 有效期内设备可正常开播/直播；到期自动停用（开播台拦截 + 运行中到期停播）
- 已激活码后台显示激活客户/激活时间/到期时间；未激活码可批量作废删除

需求29（2026-09-16）新增：**每日限时**
- 生成码时可设「每天最多播 N 小时」（写入码的 daily_hours）
- 客户激活时同步到账号级 `Customer.daily_live_limit_hours`
- 按**北京时间自然日**累计当日已播时长，到点 → 拦截开播 + 运行中强制停播
- ⚠️ 每日限时与天数有效期是**两个独立闸门**，任一不过都开不了播：
    · compute_expires_at 管「这个账号有没有买算力」
    · daily_live_limit_hours 管「今天还能播多久」
"""
from datetime import datetime, timedelta
import random
import string

from sqlalchemy import or_
from sqlalchemy.orm import Session
from loguru import logger

from app.models import Customer, ComputeCode, ComputeCodeLog

# 码字符集：去掉易混淆的 0/O/1/I
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_GROUPS = 4
_CODE_GROUP_LEN = 4


class CodeNotFound(Exception):
    """算力码不存在或已失效"""
    pass


class CodeUsed(Exception):
    """算力码已被激活使用"""
    pass


class CustomerNotFound(Exception):
    """客户不存在"""
    pass


def _rand_group() -> str:
    return "".join(random.choice(_CODE_ALPHABET) for _ in range(_CODE_GROUP_LEN))


def _make_code() -> str:
    return "-".join(_rand_group() for _ in range(_CODE_GROUPS))


def generate_codes(db: Session, days: int, count: int,
                   admin_id: int, remark: str = "",
                   daily_hours: int = 0,
                   price_cents: int = 0) -> list[ComputeCode]:
    """批量生成 count 个唯一算力码（每码 days 天）。返回新生成的行列表。

    daily_hours（需求29）：每日限时小时数。
      0  = 不改变账号现有设置（**默认**，避免生成码时忘了填就把已有上限解除）
      1~24 = 客户激活后，账号的每日直播上限被设为该值
    price_cents（2026-09-19 利润统计）：售价（分）。0 = 暂不定价（可后台补填）。
    """
    if not days or days <= 0:
        raise ValueError("days must be positive")
    if count <= 0 or count > 500:
        raise ValueError("count must be 1..500")
    try:
        daily_hours = int(daily_hours or 0)
    except (TypeError, ValueError):
        raise ValueError("daily_hours must be an integer")
    if daily_hours < 0 or daily_hours > 24:
        raise ValueError("daily_hours must be 0..24")
    try:
        price_cents = int(price_cents or 0)
    except (TypeError, ValueError):
        raise ValueError("price_cents must be an integer")
    if price_cents < 0 or price_cents > 100_000_000:
        raise ValueError("price_cents must be 0..100000000")

    created: list[ComputeCode] = []
    attempts = 0
    while len(created) < count and attempts < count * 20:
        attempts += 1
        code = _make_code()
        exists = db.query(ComputeCode).filter(ComputeCode.code == code).first()
        if exists:
            continue
        row = ComputeCode(
            code=code,
            days=days,
            daily_hours=daily_hours,
            price_cents=price_cents,
            status="unused",
            created_by=admin_id,
            remark=remark or (f"{days}天算力码"
                              + (f"·每日{daily_hours}小时" if daily_hours else "")),
            created_at=datetime.utcnow(),
        )
        db.add(row)
        created.append(row)
    db.commit()
    if len(created) < count:
        logger.warning(f"[compute] 生成码不足：请求 {count} 实得 {len(created)}")
    return created


def delete_unused_codes(db: Session, code_ids: list[int], admin_id: int) -> int:
    """批量删除「未激活」算力码（物理删除记录）。
    已激活码不允许删除（涉及已售客户权益），返回实际删除条数。
    说明：未激活码无业务价值，删除即物理移除、不留流水（避免对已删行的 FK 悬空）。"""
    deleted = 0
    rows = db.query(ComputeCode).filter(ComputeCode.id.in_(code_ids)).all()
    for row in rows:
        if row.status != "unused":
            # 已激活/已作废：不动数据（避免误删客户权益）
            logger.info(f"[compute] 跳过删除非未激活码 {row.code} (status={row.status})")
            continue
        db.delete(row)
        deleted += 1
    db.commit()
    return deleted


def find_code(db: Session, code: str) -> ComputeCode | None:
    code = (code or "").strip().upper()
    if not code:
        return None
    return db.query(ComputeCode).filter(ComputeCode.code == code).first()


def activate_code(db: Session, code: str, customer_id: int,
                  op_by: int | None = None) -> ComputeCode:
    """客户激活算力码：账号 compute_expires_at 顺延 days 天。
    返回被激活的码行。码不存在/已用 → 抛异常。"""
    c: Customer = db.query(Customer).filter_by(id=customer_id).with_for_update().first()
    if not c:
        raise CustomerNotFound(f"customer {customer_id} not found")

    row = find_code(db, code)
    if not row:
        raise CodeNotFound("算力码不存在")
    if row.status != "unused":
        raise CodeUsed("算力码已被激活使用")

    now = datetime.utcnow()
    old_exp = c.compute_expires_at
    # 顺延：仍有效则在其上 +days；否则从当下起算
    base = old_exp if (old_exp and old_exp > now) else now
    new_exp = base + timedelta(days=row.days)

    # 更新账号到期
    c.compute_expires_at = new_exp
    c.compute_activated_at = now

    # 需求29：码上设了每日限时 → 同步到账号。
    # ⚠️ 码上为 0 时**不动**账号现有值：否则生成码时漏填就会把客户已有的每日上限解除。
    applied_daily = 0
    if getattr(row, "daily_hours", 0):
        applied_daily = int(row.daily_hours)
        c.daily_live_limit_hours = applied_daily

    # 更新码状态
    row.status = "activated"
    row.activated_customer_id = customer_id
    row.activated_at = now
    row.activated_prev_expires = old_exp
    row.expires_at = new_exp

    # 流水
    db.add(ComputeCodeLog(
        compute_code_id=row.id,
        code=row.code,
        customer_id=customer_id,
        action="activate",
        days=row.days,
        prev_expires_at=old_exp,
        new_expires_at=new_exp,
        op_by=op_by,
        created_at=now,
    ))
    db.commit()
    logger.info(f"[compute] 客户{customer_id} 激活码 {row.code} +{row.days}天 到期→{new_exp}"
                + (f" 每日限时→{applied_daily}小时" if applied_daily else ""))
    return row


def get_customer_status(db: Session, customer_id: int) -> dict:
    """客户算力状态（设备页展示 + 拦截判定）。
    返回：active(是否有效) / expires_at / days_left(剩余整天天数，ceil) / expired(已过期) / activated_at"""
    c = db.query(Customer).filter_by(id=customer_id).first()
    if not c:
        return {"active": False, "expires_at": None, "days_left": 0,
                "expired": True, "activated_at": None, "remaining": "未激活"}
    exp = c.compute_expires_at
    now = datetime.utcnow()
    if not exp:
        return {"active": False, "expires_at": None, "days_left": 0,
                "expired": False, "activated_at": c.compute_activated_at,
                "remaining": "未激活"}
    expired = exp <= now
    days_left = 0 if expired else max(1, (exp - now).days + (1 if (exp - now).seconds else 0))
    if expired:
        remaining = "已过期"
    else:
        remaining = f"剩余 {days_left} 天"
    return {
        "active": not expired,
        "expires_at": exp,
        "days_left": days_left,
        "expired": expired,
        "activated_at": c.compute_activated_at,
        "remaining": remaining,
    }


def has_active_compute(db: Session, customer_id: int) -> bool:
    """是否持有未过期算力（供开播台启动拦截）。"""
    st = get_customer_status(db, customer_id)
    return st["active"]


# ============================================================
# 需求29（2026-09-16）：每日直播限时
# ============================================================


def _fmt_hours(seconds: float) -> str:
    """秒 → 「X 小时 Y 分钟」展示文案"""
    m = int(max(0, seconds) // 60)
    h, m = divmod(m, 60)
    return f"{h} 小时 {m} 分钟" if h else f"{m} 分钟"


def bj_day_start_utc(now_utc: datetime | None = None) -> datetime:
    """北京时间「当天 00:00」对应的 UTC 时刻。

    ⚠️ 为什么必须换算时区：库里统一存 UTC，展示时才 +8h 变北京时间。
    「每天限时」若按 UTC 自然日算，重置点会落在**北京时间早上 8 点** ——
    客户会觉得"明明还没到 0 点，时间怎么自己回来了"。所以按北京时间自然日重置。
    """
    now = now_utc or datetime.utcnow()
    bj = now + timedelta(hours=8)
    return bj.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=8)


def get_daily_used_seconds(db: Session, customer_id: int,
                           now_utc: datetime | None = None) -> float:
    """客户名下所有设备「今天」已直播的秒数（北京时间自然日）。

    直接由 live_dialog_session 现算，**不新增累计计数字段** —— 计数器需要在
    停播 / 下播 / 异常退出 / 容器重启 等每条路径上都记得回写，极易漏记而失准；
    现算的代价只是一次范围查询（场次量级很小，实测全库仅 242 场）。
    进行中的场次算到当下；跨天场次只计入与今天重叠的部分。
    """
    from app.models import LiveDialogSession
    now = now_utc or datetime.utcnow()
    day_start = bj_day_start_utc(now)
    rows = (db.query(LiveDialogSession.started_at, LiveDialogSession.closed_at)
            .filter(LiveDialogSession.customer_id == customer_id,
                    LiveDialogSession.started_at <= now,
                    or_(LiveDialogSession.closed_at.is_(None),
                        LiveDialogSession.closed_at >= day_start))
            .all())
    total = 0.0
    for st, en in rows:
        if not st:
            continue
        lo = max(st, day_start)
        hi = min(en or now, now)
        if hi > lo:
            total += (hi - lo).total_seconds()
    return total


def get_daily_limit_hours(db: Session, customer_id: int) -> int:
    """只取账号的每日上限（0=不限）。

    ⚠️ 单独拆出来是为了给 director 的 10 秒 tick 用：它每轮都要判断"要不要停播"，
    不能每轮都去扫一遍直播场次。先读这一列，为 0 就直接跳过，零额外开销。
    """
    c = db.query(Customer).filter_by(id=customer_id).first()
    return int(getattr(c, "daily_live_limit_hours", 0) or 0) if c else 0


def daily_limit_state(db: Session, customer_id: int,
                      now_utc: datetime | None = None) -> dict:
    """每日限时状态（开播拦截 / 运行中停播 / 页面展示**共用同一份口径**）。

    返回：
      limit_hours   每日上限（0=不限）
      used_seconds  今日已播秒数
      used_hours    今日已播小时（2 位小数，展示用）
      left_seconds  今日剩余秒数（不限时返回 None）
      exhausted     今日是否已用完
      unlimited     是否不限时
      text          展示文案
    """
    limit = get_daily_limit_hours(db, customer_id)
    used = get_daily_used_seconds(db, customer_id, now_utc)
    if limit <= 0:
        return {"limit_hours": 0, "used_seconds": used,
                "used_hours": round(used / 3600.0, 2),
                "left_seconds": None, "exhausted": False, "unlimited": True,
                "text": f"今日已播 {_fmt_hours(used)}（不限时）"}
    cap = limit * 3600.0
    left = max(0.0, cap - used)
    exhausted = used >= cap
    return {"limit_hours": limit, "used_seconds": used,
            "used_hours": round(used / 3600.0, 2),
            "left_seconds": left, "exhausted": exhausted, "unlimited": False,
            "text": (f"今日已播满 {limit} 小时，明天再播" if exhausted
                     else f"今日已播 {_fmt_hours(used)} / 上限 {limit} 小时")}


def daily_limit_exhausted(db: Session, customer_id: int,
                          now_utc: datetime | None = None) -> bool:
    """今日限时是否已用完。**不限时（limit=0）时不做场次查询**，直接 False。

    供 director 每轮 tick 调用 —— 绝大多数客户没设限时，这条快路径保证零额外开销。
    """
    if get_daily_limit_hours(db, customer_id) <= 0:
        return False
    return daily_limit_state(db, customer_id, now_utc)["exhausted"]

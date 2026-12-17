"""钱包服务：加扣款（事务 + 流水）"""
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.models import Customer, WalletLog


class InsufficientBalance(Exception):
    """余额不足"""
    pass


def get_balance(db: Session, customer_id: int) -> int:
    c = db.query(Customer).filter_by(id=customer_id).with_for_update().first()
    return c.balance_cents if c else 0


def add_balance(db: Session, customer_id: int, amount_cents: int,
                type_: str = "recharge", ref_order_id: str | None = None,
                note: str | None = None) -> int:
    """加款（充值/退款）。返回操作后余额。"""
    if amount_cents <= 0:
        raise ValueError("amount must be positive")

    c: Customer = db.query(Customer).filter_by(id=customer_id).with_for_update().first()
    if not c:
        raise ValueError(f"customer {customer_id} not found")

    c.balance_cents = c.balance_cents + amount_cents
    log = WalletLog(
        customer_id=customer_id,
        type=type_,
        amount_cents=amount_cents,
        balance_after_cents=c.balance_cents,
        ref_order_id=ref_order_id,
        note=note,
        created_at=datetime.utcnow(),
    )
    db.add(log)
    db.flush()
    return c.balance_cents


def deduct_balance(db: Session, customer_id: int, amount_cents: int,
                   ref_order_id: str | None = None, note: str | None = None) -> int:
    """扣款（消费）。余额不足抛 InsufficientBalance。返回操作后余额。"""
    if amount_cents <= 0:
        raise ValueError("amount must be positive")

    c: Customer = db.query(Customer).filter_by(id=customer_id).with_for_update().first()
    if not c:
        raise ValueError(f"customer {customer_id} not found")
    if c.balance_cents < amount_cents:
        raise InsufficientBalance(
            f"customer {customer_id} balance {c.balance_cents} < required {amount_cents}"
        )

    c.balance_cents = c.balance_cents - amount_cents
    log = WalletLog(
        customer_id=customer_id,
        type="consume",
        amount_cents=-amount_cents,
        balance_after_cents=c.balance_cents,
        ref_order_id=ref_order_id,
        note=note,
        created_at=datetime.utcnow(),
    )
    db.add(log)
    db.flush()

    # 功能⑨ 微信提醒：余额扣到 0 时推一次「余额不足」（参考站「订阅到期」对应）
    # 防重复：balance_alert_at 非空且 24h 内 → 不重复发；用户充值后自动放开（下次扣到 0 再提醒）
    if c.balance_cents <= 0:
        try:
            from app.services import pushplus
            now = datetime.utcnow()
            last = c.balance_alert_at
            if last is None or (now - last) > timedelta(hours=24):
                pushplus.push_to_customer(
                    db, customer_id, pushplus.EVENT_EXPIRE,
                    "算力余额已用完",
                    "你的算力余额已扣到 0，设备 AI 功能将暂停。请尽快到客户中心充值，避免直播中断。",
                )
                c.balance_alert_at = now
        except Exception:
            # 提醒失败不影响扣款主流程
            pass
    return c.balance_cents

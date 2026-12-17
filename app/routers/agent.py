"""代理后台 Web 端（av102 代理功能）

设计要点
--------
1. 代理登录入口独立：/agent/login（手机号 + 密码），写 actor_type="agent"，
   与 /cyw800 的 actor_type="admin" 完全隔离，代理拿不到总后台任何页面。
2. 界面复用 admin/base.html，按 session 里的 permissions 隐藏未授权菜单。
3. 所有列表数据一律按 agent_id 过滤 —— 代理只看得到自己的客户/设备。
4. 只读 + 有限的写操作（充值、发码），不含：模型定价、LLM/STT/TTS 厂商配置、
   固件烧录、更新日志发布（这些是总后台能力，代理不可见）。
"""
import csv
import io
import json
import logging
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from sqlalchemy.orm import Session
from sqlalchemy import desc, func

from app.config import settings
from app.db import get_db
from app.models import (
    Admin, Customer, Device, RechargeOrder, WalletLog, AuditLog,
    LiveDialogSession, LiveDialogMessage, ComputeCode,
)
from app.auth import (
    verify_password, login_agent, logout,
    current_agent, agent_required, agent_module_required,
    agent_modules, agent_has, parse_permissions, AGENT_MODULES,
)
from app.services import compute_power as cp

_log = logging.getLogger("agent.router")

router = APIRouter(prefix="/agent", tags=["agent"])


# ---------- 公共工具 ----------

def _host(request: Request) -> str:
    """取对外域名（反代场景优先 X-Forwarded-Host，其次 Host 头）"""
    return (request.headers.get("x-forwarded-host")
            or request.headers.get("host")
            or "")


def _ctx(request: Request, me: dict, **extra) -> dict:
    """统一模板上下文：侧栏菜单按权限渲染（复用 admin/base.html 布局）"""
    perms = parse_permissions(me.get("permissions"))
    nav = []
    for key, row in AGENT_MODULES.items():
        if key in (perms.get("modules") or []):
            label, group, url = row[0], row[1], row[2]
            icon = row[3] if len(row) > 3 else "•"
            nav.append({"key": key, "label": label, "group": group,
                        "url": url, "icon": icon})
    h = _host(request)
    ctx = {
        "request": request,
        "me": {
            "id": me.get("id"),
            "username": me.get("phone"),
            "name": me.get("name") or me.get("phone"),
            "role": "agent",
            "phone": me.get("phone"),
            "agent_code": me.get("agent_code"),
        },
        "agent": me,
        "agent_nav": nav,
        "agent_perms": perms,
        "is_agent_view": True,
        "public_host": h,
        "customer_login_url": (
            f"/a/{me.get('agent_code')}/client/login" if me.get("agent_code") else ""
        ),
        "customer_login_url_full": (
            f"https://{h}/a/{me.get('agent_code')}/client/login"
            if (h and me.get("agent_code")) else ""
        ),
    }
    ctx.update(extra)
    return ctx


def _my_customer_ids(db: Session, agent_id: int) -> list:
    rows = db.query(Customer.id).filter(Customer.agent_id == agent_id).all()
    return [r[0] for r in rows]


# ---------- 登录 / 登出 ----------

@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if current_agent(request):
        return RedirectResponse("/agent/", status_code=302)
    return request.app.state.templates.TemplateResponse(
        request, "agent/login.html", {"request": request}
    )


@router.post("/login")
def login_submit(
    request: Request,
    phone: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    # 手机号：去掉首尾空格 + 全角数字归一化（输入法全角状态是常见误输入）
    phone = (phone or "").strip()
    phone = phone.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    pwd = (password or "").strip()
    a: Admin | None = (
        db.query(Admin)
        .filter(Admin.phone == phone)
        .filter(Admin.role == "agent")
        .first()
    )
    # av105 隐私口径：三类失败（号码不存在 / 账号停用 / 密码错）页面一律同一句，
    # 不回吐该号码的真实身份与角色（防账号枚举），
    # 也不出现任何其它入口路径（防扫后台）。真实原因只写服务端日志。
    reason = ""
    if not a:
        reason = "not_found"
    elif not a.is_active:
        reason = "inactive"
    elif not verify_password(pwd, a.password_hash):
        reason = "bad_password"

    if reason:
        _log.warning("agent login fail: phone=%r reason=%s agent_id=%s",
                     phone, reason, a.id if a else None)
        return request.app.state.templates.TemplateResponse(
            request, "agent/login.html",
            {"request": request, "phone": phone, "error": "手机号或密码错误"},
            status_code=401,
        )
    a.last_login_at = datetime.utcnow()
    db.add(AuditLog(actor_type="agent", actor_id=a.id, action="login",
                    ip=request.client.host if request.client else None))
    db.commit()
    login_agent(request, a.id, a.phone or "", a.name or "", a.permissions or "",
                a.agent_code or "")
    _log.info(f"agent login ok: agent_id={a.id} phone={phone!r}")
    return RedirectResponse("/agent/", status_code=302)


@router.get("/logout")
def logout_view(request: Request):
    logout(request)
    return RedirectResponse("/agent/login", status_code=302)


# ---------- 概览 ----------

@router.get("/", response_class=HTMLResponse)
@agent_required
def dashboard(request: Request, db: Session = Depends(get_db)):
    me = current_agent(request)
    aid = me["id"]

    cust_ids = _my_customer_ids(db, aid)
    cust_count = len(cust_ids)
    dev_count = db.query(func.count(Device.id)).filter(Device.agent_id == aid).scalar() or 0
    # 已绑定/活跃设备（判「在线」要看内存 registry，这里只统计已绑定设备）
    bound_count = (
        db.query(func.count(Device.id))
        .filter(Device.agent_id == aid)
        .filter(Device.customer_id.isnot(None))
        .scalar() or 0
    )
    # 近 7 天新增客户
    week_ago = datetime.utcnow() - timedelta(days=7)
    new_cust = (
        db.query(func.count(Customer.id))
        .filter(Customer.agent_id == aid)
        .filter(Customer.created_at >= week_ago)
        .scalar() or 0
    )
    # 充值汇总
    recharge_sum = 0
    if cust_ids:
        row = (
            db.query(func.coalesce(func.sum(RechargeOrder.amount_cents), 0))
            .filter(RechargeOrder.customer_id.in_(cust_ids))
            .filter(RechargeOrder.pay_status == "paid")
            .scalar()
        )
        recharge_sum = int(row or 0)
    # 最近客户
    recent = (
        db.query(Customer).filter(Customer.agent_id == aid)
        .order_by(desc(Customer.id)).limit(8).all()
    )
    # 最近设备
    recent_dev = (
        db.query(Device).filter(Device.agent_id == aid)
        .order_by(desc(Device.id)).limit(8).all()
    )
    # 算力到期预警（30 天内到期）
    expiring = []
    for c in (db.query(Customer).filter(Customer.agent_id == aid)
              .filter(Customer.compute_expires_at.isnot(None))
              .filter(Customer.compute_expires_at <= datetime.utcnow() + timedelta(days=30))
              .order_by(Customer.compute_expires_at).limit(10).all()):
        expiring.append(c)

    return request.app.state.templates.TemplateResponse(
        request, "agent/dashboard.html",
        _ctx(request, me,
             stats={"cust_count": cust_count, "dev_count": dev_count,
                    "bound_count": bound_count, "new_cust": new_cust,
                    "recharge_sum": recharge_sum},
             recent_customers=recent, recent_devices=recent_dev,
             expiring=expiring, now=datetime.utcnow()),
    )


# ---------- 客户管理 ----------

@router.get("/customers", response_class=HTMLResponse)
@agent_module_required("customers")
def customers_list(request: Request, q: str = "", db: Session = Depends(get_db)):
    me = current_agent(request)
    query = db.query(Customer).filter(Customer.agent_id == me["id"])
    if q.strip():
        kw = f"%{q.strip()}%"
        query = query.filter(
            (Customer.phone.like(kw)) | (Customer.nickname.like(kw))
        )
    customers = query.order_by(desc(Customer.id)).limit(500).all()

    # 每个客户的设备数 + 算力到期（列表页展示用）
    rows = []
    for c in customers:
        dev_n = db.query(func.count(Device.id)).filter(Device.customer_id == c.id).scalar() or 0
        rows.append({"c": c, "dev_n": dev_n})

    return request.app.state.templates.TemplateResponse(
        request, "agent/customers.html",
        _ctx(request, me, rows=rows, q=q, now=datetime.utcnow()),
    )


@router.get("/customers/{cid}", response_class=HTMLResponse)
@agent_module_required("customers")
def customer_detail(request: Request, cid: int, db: Session = Depends(get_db)):
    me = current_agent(request)
    c = (db.query(Customer)
         .filter(Customer.id == cid).filter(Customer.agent_id == me["id"]).first())
    if not c:
        return RedirectResponse("/agent/customers", status_code=302)
    devices = db.query(Device).filter(Device.customer_id == c.id).order_by(desc(Device.id)).all()
    compute = cp.get_customer_status(db, c.id)
    # 充值流水
    orders = (db.query(RechargeOrder).filter(RechargeOrder.customer_id == c.id)
              .order_by(desc(RechargeOrder.id)).limit(30).all())
    return request.app.state.templates.TemplateResponse(
        request, "agent/customer_detail.html",
        _ctx(request, me, c=c, devices=devices, compute=compute, orders=orders),
    )


@router.post("/customers/{cid}/recharge")
@agent_module_required("recharges")
def customer_recharge(
    request: Request,
    cid: int,
    amount_yuan: float = Form(...),
    note: str = Form(""),
    db: Session = Depends(get_db),
):
    """代理给自己的客户手动充值（余额加钱）。总后台同一能力在 /cyw800/customers。"""
    me = current_agent(request)
    c = (db.query(Customer)
         .filter(Customer.id == cid).filter(Customer.agent_id == me["id"]).first())
    if not c:
        return RedirectResponse("/agent/customers", status_code=302)
    cents = int(round(amount_yuan * 100))
    if cents <= 0:
        return RedirectResponse(f"/agent/customers/{cid}", status_code=302)

    c.balance_cents = (c.balance_cents or 0) + cents
    db.add(WalletLog(customer_id=c.id, type="recharge", amount_cents=cents,
                     balance_after_cents=c.balance_cents,
                     note=f"代理充值{f'（{note}）' if note else ''}"))
    db.add(AuditLog(actor_type="agent", actor_id=me["id"], action="recharge",
                    target=str(c.id),
                    detail=f"amount_cents={cents}, note={note}",
                    ip=request.client.host if request.client else None))
    db.commit()
    _log.info(f"agent recharge: agent={me['id']} customer={c.id} cents={cents}")
    return RedirectResponse(f"/agent/customers/{cid}", status_code=302)


@router.post("/customers/{cid}/toggle-active")
@agent_module_required("customers")
def customer_toggle_active(request: Request, cid: int, db: Session = Depends(get_db)):
    me = current_agent(request)
    c = (db.query(Customer)
         .filter(Customer.id == cid).filter(Customer.agent_id == me["id"]).first())
    if not c:
        return RedirectResponse("/agent/customers", status_code=302)
    c.is_active = not bool(c.is_active)
    db.add(AuditLog(actor_type="agent", actor_id=me["id"],
                    action="customer_enable" if c.is_active else "customer_disable",
                    target=str(c.id),
                    ip=request.client.host if request.client else None))
    db.commit()
    return RedirectResponse(f"/agent/customers/{cid}", status_code=302)


# ---------- 设备管理 ----------

@router.get("/devices", response_class=HTMLResponse)
@agent_module_required("devices")
def devices_list(request: Request, q: str = "", status_f: str = "",
                 db: Session = Depends(get_db)):
    me = current_agent(request)
    query = db.query(Device).filter(Device.agent_id == me["id"])
    if q.strip():
        kw = f"%{q.strip()}%"
        query = query.filter((Device.device_id.like(kw)) | (Device.mac.like(kw)))
    if status_f.strip():
        query = query.filter(Device.status == status_f.strip())
    devices = query.order_by(desc(Device.id)).limit(500).all()

    # 关联客户手机号（展示用）
    cids = [d.customer_id for d in devices if d.customer_id]
    cmap = {}
    if cids:
        for c in db.query(Customer).filter(Customer.id.in_(cids)).all():
            cmap[c.id] = c
    return request.app.state.templates.TemplateResponse(
        request, "agent/devices.html",
        _ctx(request, me, devices=devices, cmap=cmap, q=q, status_f=status_f),
    )


# ---------- 对话历史 ----------

@router.get("/dialogs", response_class=HTMLResponse)
@agent_module_required("dialogs")
def dialogs_list(request: Request, limit: int = 100, db: Session = Depends(get_db)):
    me = current_agent(request)
    cust_ids = _my_customer_ids(db, me["id"])
    sessions, msgs = [], []
    if cust_ids:
        sessions = (db.query(LiveDialogSession)
                    .filter(LiveDialogSession.customer_id.in_(cust_ids))
                    .order_by(desc(LiveDialogSession.id)).limit(50).all())
    sid = request.query_params.get("sid")
    if sid:
        try:
            msgs = (db.query(LiveDialogMessage)
                    .filter(LiveDialogMessage.session_id == int(sid))
                    .order_by(LiveDialogMessage.id).limit(int(limit)).all())
        except Exception:
            msgs = []
    return request.app.state.templates.TemplateResponse(
        request, "agent/dialogs.html",
        _ctx(request, me, sessions=sessions, msgs=msgs, sid=sid),
    )


# ---------- 充值管理 ----------

@router.get("/recharges", response_class=HTMLResponse)
@agent_module_required("recharges")
def recharges_list(request: Request, db: Session = Depends(get_db)):
    me = current_agent(request)
    cust_ids = _my_customer_ids(db, me["id"])
    orders, logs = [], []
    if cust_ids:
        orders = (db.query(RechargeOrder)
                  .filter(RechargeOrder.customer_id.in_(cust_ids))
                  .order_by(desc(RechargeOrder.id)).limit(300).all())
        logs = (db.query(WalletLog)
                .filter(WalletLog.customer_id.in_(cust_ids))
                .order_by(desc(WalletLog.id)).limit(300).all())
    return request.app.state.templates.TemplateResponse(
        request, "agent/recharges.html",
        _ctx(request, me, orders=orders, logs=logs),
    )


# ---------- 消费统计 ----------

@router.get("/usage", response_class=HTMLResponse)
@agent_module_required("usage")
def usage_page(request: Request, db: Session = Depends(get_db)):
    me = current_agent(request)
    cust_ids = _my_customer_ids(db, me["id"])
    rows = []
    if cust_ids:
        agg = (db.query(WalletLog.customer_id, func.sum(WalletLog.amount_cents))
               .filter(WalletLog.customer_id.in_(cust_ids))
               .group_by(WalletLog.customer_id).all())
        spent = {cid: int(v or 0) for cid, v in agg}
        for c in db.query(Customer).filter(Customer.id.in_(cust_ids)).all():
            rows.append({"c": c, "delta": spent.get(c.id, 0)})
        rows.sort(key=lambda r: r["delta"])
    return request.app.state.templates.TemplateResponse(
        request, "agent/usage.html",
        _ctx(request, me, rows=rows),
    )


# ---------- 算力码（代理给自己客户发码）----------

@router.get("/compute-codes", response_class=HTMLResponse)
@agent_module_required("compute")
def compute_codes(request: Request, db: Session = Depends(get_db)):
    me = current_agent(request)
    # 代理只能看到自己生成的码（created_by=自己 admin.id，且带代理标记备注）
    codes = (db.query(ComputeCode)
             .filter(ComputeCode.created_by == me["id"])
             .order_by(desc(ComputeCode.id)).limit(300).all())
    # 已激活给我名下客户的码
    cust_ids = _my_customer_ids(db, me["id"])
    used = []
    if cust_ids:
        used = (db.query(ComputeCode)
                .filter(ComputeCode.activated_customer_id.in_(cust_ids))
                .order_by(desc(ComputeCode.id)).limit(200).all())
    return request.app.state.templates.TemplateResponse(
        request, "agent/compute_codes.html",
        _ctx(request, me, codes=codes, used=used),
    )


@router.post("/compute-codes/generate")
@agent_module_required("compute")
def compute_codes_generate(
    request: Request,
    days: int = Form(...),
    count: int = Form(1),
    remark: str = Form(""),
    db: Session = Depends(get_db),
):
    """代理生成算力码（天数卡）。

    复用总后台同一 service（generate_codes），只是 created_by 记成代理自己的
    admin.id，备注里带 [代理] 前缀便于总后台审计归属。
    """
    me = current_agent(request)
    days = int(days or 0)
    count = int(count or 0)
    if days <= 0 or count <= 0:
        return RedirectResponse("/agent/compute-codes", status_code=302)
    count = min(count, 100)  # 单次上限，防误操作批量发码

    from app.services.compute_power import generate_codes
    note = f"[代理{me.get('phone') or me['id']}] {remark}".strip()
    try:
        created = generate_codes(db, days=days, count=count,
                                 admin_id=me["id"], remark=note)
    except ValueError as e:
        _log.warning(f"agent gen codes rejected: {e}")
        return RedirectResponse("/agent/compute-codes", status_code=302)

    db.add(AuditLog(actor_type="agent", actor_id=me["id"], action="gen_compute_code",
                    target=f"days={days},count={len(created)}",
                    ip=request.client.host if request.client else None))
    db.commit()
    _log.info(f"agent gen compute codes: agent={me['id']} days={days} got={len(created)}")
    return RedirectResponse("/agent/compute-codes", status_code=302)


# ---------- 账户（改密码）----------

@router.get("/account", response_class=HTMLResponse)
@agent_required
def account_page(request: Request, db: Session = Depends(get_db)):
    me = current_agent(request)
    a = db.query(Admin).filter(Admin.id == me["id"]).first()
    return request.app.state.templates.TemplateResponse(
        request, "agent/account.html", _ctx(request, me, a=a, ok=None),
    )


@router.post("/account/password")
@agent_required
def account_change_password(
    request: Request,
    old_password: str = Form(...),
    new_password: str = Form(...),
    new_password2: str = Form(...),
    db: Session = Depends(get_db),
):
    from app.auth import hash_password
    me = current_agent(request)
    a = db.query(Admin).filter(Admin.id == me["id"]).first()
    if a is None:
        return RedirectResponse("/agent/login", status_code=302)

    def _render(msg: str, ok: bool = False):
        return request.app.state.templates.TemplateResponse(
            request, "agent/account.html", _ctx(request, me, a=a, ok=ok, err=None if ok else msg),
        )

    if not verify_password(old_password, a.password_hash):
        return _render("原密码不正确")
    if new_password != new_password2:
        return _render("两次新密码不一致")
    if len(new_password) < 6:
        return _render("新密码至少 6 位")
    a.password_hash = hash_password(new_password)
    db.add(AuditLog(actor_type="agent", actor_id=a.id, action="change_password",
                    ip=request.client.host if request.client else None))
    db.commit()
    return _render("密码已修改", ok=True)

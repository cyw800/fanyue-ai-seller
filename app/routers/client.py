"""客户 Web 端"""
import asyncio
import csv
import io
import json
import logging
import re
import secrets
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import httpx

from fastapi import APIRouter, Depends, Request, Form, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, StreamingResponse
from sqlalchemy.orm import Session
from sqlalchemy import desc, func, or_
import uuid

from app.config import BASE_DIR, settings
from app.db import get_db
from app.models import Customer, Device, RechargeOrder, LLMOrder, WalletLog, AuditLog, PasswordResetToken, LiveDialogSession, LiveDialogMessage, VoiceprintSample, ScriptItem, LLMProvider, STTProvider, TTSProvider, Changelog, LiveRoom, CustomerBlacklist, SpeechConfig, VoiceClone, Product, Admin, Announcement
from app.auth import (
    hash_password, verify_password, login_customer, logout,
    current_customer, customer_required,
)

# ============================================================
# av102 代理归属：路径前缀（/a/{agent_code}/...）
# ------------------------------------------------------------
# 每个代理有独立客户登录地址：https://<你的域名>/a/<agent_code>/client/login
# 客户在这条链接注册/登录 → 客户 agent_id 写死为该代理；
# 客户再绑定设备 → 设备 agent_id 同步写该代理（"在哪激活就归谁"）。
# ============================================================

_AGENT_CODE_RE = re.compile(r"^[a-z0-9]{4,32}$")


def _resolve_agent(db: Session, agent_code: str | None):
    """按路径前缀取代理（Admin.role=agent 且启用）。非法/不存在返回 None。"""
    if not agent_code:
        return None
    code = (agent_code or "").strip().lower()
    if not _AGENT_CODE_RE.match(code):
        return None
    return (
        db.query(Admin)
        .filter(Admin.agent_code == code)
        .filter(Admin.role == "agent")
        .filter(Admin.is_active.is_(True))
        .first()
    )


def _agent_login_url(agent) -> str:
    """代理的客户登录地址（相对路径；页面里再拼域名）"""
    if not agent or not agent.agent_code:
        return "/client/login"
    return f"/a/{agent.agent_code}/client/login"


def _agent_register_url(agent) -> str:
    if not agent or not agent.agent_code:
        return "/client/register"
    return f"/a/{agent.agent_code}/client/register"


def _agent_home_url(agent) -> str:
    if not agent or not agent.agent_code:
        return "/client/"
    return f"/a/{agent.agent_code}/client/"

from app.services import mail as mail_service
from app.services import pushplus
from app.services import compute_power as cp
from app.services.llm import call_llm
from app.services.wallet import InsufficientBalance
from app.services.sales_modes import SALES_MODES
from app.services.speech_config_gen import (
    TONE_PROMPTS, AFTER_SALES_OPTIONS, AFTER_SALES_MAP,
    DEFAULT_TONE, DEFAULT_SALES_MODE,
    generate_speech_config, start_generate_in_background,
)

_log = logging.getLogger("client.router")

router = APIRouter(prefix="/client", tags=["client"])

# ---------- 注册登录 ----------

def _welcome_redirect(request: Request, db: Session, customer) -> str:
    """登录/注册成功后的落地页。

    走代理专属地址进来的客户，登录后仍留在代理路径下（地址栏一致，归属不乱）。
    """
    ag = _resolve_agent(db, request.path_params.get("agent_code"))
    if ag is None:
        ac = request.session.get("customer_agent_code") if hasattr(request, "session") else None
        ag = _resolve_agent(db, ac)
    return f"/a/{ag.agent_code}/client/" if ag else "/client/"


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if current_customer(request):
        return RedirectResponse("/client/", status_code=302)
    return request.app.state.templates.TemplateResponse(
        request, "client/login.html", {"request": request}
    )

@router.post("/login")
def login_submit(
    request: Request,
    phone: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    c: Customer | None = db.query(Customer).filter_by(phone=phone).first()
    if not c:
        _log.warning(f"login fail: phone={phone!r} reason=not_found ip={request.client.host if request.client else '?'}")
        return request.app.state.templates.TemplateResponse(
            request, "client/login.html", {"request": request, "error": "手机号或密码错误", "phone": phone},
            status_code=401,
        )
    if not c.is_active:
        _log.warning(f"login fail: phone={phone!r} reason=inactive customer_id={c.id}")
        return request.app.state.templates.TemplateResponse(
            request, "client/login.html", {"request": request, "error": "账号已停用，请联系客服", "phone": phone},
            status_code=401,
        )
    if not verify_password(password, c.password_hash):
        _log.warning(f"login fail: phone={phone!r} reason=bad_password customer_id={c.id} hash_prefix={c.password_hash[:7]}")
        return request.app.state.templates.TemplateResponse(
            request, "client/login.html", {"request": request, "error": "手机号或密码错误", "phone": phone},
            status_code=401,
        )
    c.last_login_at = datetime.utcnow()
    db.add(AuditLog(actor_type="customer", actor_id=c.id, action="login",
                    ip=request.client.host if request.client else None))
    db.commit()
    login_customer(request, c.id, c.phone, agent_id=c.agent_id)
    _log.info(f"login ok: customer_id={c.id} phone={phone!r}")
    return RedirectResponse("/client/", status_code=302)

@router.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    if current_customer(request):
        return RedirectResponse("/client/", status_code=302)
    return request.app.state.templates.TemplateResponse(
        request, "client/register.html", {"request": request}
    )

@router.post("/register")
def register_submit(
    request: Request,
    phone: str = Form(...),
    password: str = Form(...),
    password2: str = Form(...),
    nickname: str = Form(""),
    email: str = Form(""),
    db: Session = Depends(get_db),
):
    if password != password2:
        return request.app.state.templates.TemplateResponse(
            request, "client/register.html", {"request": request, "error": "两次密码不一致", "phone": phone, "nickname": nickname, "email": email},
            status_code=400,
        )
    if len(password) < 6:
        return request.app.state.templates.TemplateResponse(
            request, "client/register.html", {"request": request, "error": "密码至少 6 位", "phone": phone, "nickname": nickname, "email": email},
            status_code=400,
        )
    if db.query(Customer).filter_by(phone=phone).first():
        return request.app.state.templates.TemplateResponse(
            request, "client/register.html", {"request": request, "error": "手机号已注册", "phone": phone, "nickname": nickname, "email": email},
            status_code=400,
        )
    c = Customer(
        phone=phone, password_hash=hash_password(password),
        nickname=nickname or f"用户{phone[-4:]}",
        email=email.strip() or None,
        balance_cents=0,
    )
    db.add(c)
    db.flush()
    db.add(AuditLog(actor_type="customer", actor_id=c.id, action="register",
                    ip=request.client.host if request.client else None))
    db.commit()
    login_customer(request, c.id, c.phone, agent_id=c.agent_id)
    return RedirectResponse("/client/", status_code=302)

@router.get("/logout")
def logout_view(request: Request):
    logout(request)
    return RedirectResponse("/client/login", status_code=302)


# ============================================================
# av102 代理专属客户入口：/a/{agent_code}/client/...
# ------------------------------------------------------------
# ⚠ 必须用**无前缀**独立 router 注册。
#   本文件主 router 带 prefix="/client"，若把 /a/... 挂在它下面，
#   真实路径会变成 /client/a/{code}/client/login（多一层 /client），
#   客户照对外公布的 /a/{code}/client/login 打开就是 404。
#   （历史版本踩过这个坑，已修正为下面的 agent_client_router。）
# ============================================================
agent_client_router = APIRouter(tags=["agent-client"])



@agent_client_router.get("/a/{agent_code}/client/login", response_class=HTMLResponse)
def ac_login_page(request: Request, agent_code: str, db: Session = Depends(get_db)):
    ag = _resolve_agent(db, agent_code)
    if ag is None:
        return request.app.state.templates.TemplateResponse(
            request, "client/login.html",
            {"request": request,
             "error": "该代理链接无效或已停用，请向您的服务商确认登录地址"},
            status_code=404,
        )
    if current_customer(request):
        return RedirectResponse(f"/a/{ag.agent_code}/client/", status_code=302)
    return request.app.state.templates.TemplateResponse(
        request, "client/login.html",
        {"request": request, "agent": ag, "agent_code": ag.agent_code,
         "register_url": _agent_register_url(ag)},
    )


@agent_client_router.post("/a/{agent_code}/client/login")
def ac_login_submit(request: Request, agent_code: str,
                    phone: str = Form(...), password: str = Form(...),
                    db: Session = Depends(get_db)):
    ag = _resolve_agent(db, agent_code)
    ctx = {"request": request, "agent": ag, "agent_code": agent_code,
           "register_url": _agent_register_url(ag) if ag else "/client/register"}

    def _fail(msg: str, status: int = 401):
        ctx["error"] = msg
        ctx["phone"] = phone
        return request.app.state.templates.TemplateResponse(
            request, "client/login.html", ctx, status_code=status)

    if ag is None:
        return _fail("该代理链接无效或已停用，请向您的服务商确认登录地址", 404)

    c: Customer | None = db.query(Customer).filter_by(phone=phone).first()
    if not c or not c.is_active or not verify_password(password, c.password_hash):
        _log.warning(f"agent login fail: code={agent_code!r} phone={phone!r}")
        return _fail("手机号或密码错误")

    # 归属校验：客户已属别家代理则拒绝（防串户）；未归属（NULL）才认这条链接
    if c.agent_id is None:
        c.agent_id = ag.id
        db.add(AuditLog(actor_type="agent", actor_id=ag.id, action="customer_claim",
                        target=str(c.id),
                        ip=request.client.host if request.client else None))
        _log.info(f"agent claim customer: agent={ag.id} customer={c.id}")
    elif c.agent_id != ag.id:
        _log.warning(f"agent login rejected: customer={c.id} "
                     f"owned_by={c.agent_id} tried={ag.id}")
        return _fail("该手机号不属于本服务商，请使用为您开户的登录地址")

    c.last_login_at = datetime.utcnow()
    db.add(AuditLog(actor_type="customer", actor_id=c.id, action="login",
                    ip=request.client.host if request.client else None))
    db.commit()
    login_customer(request, c.id, c.phone, agent_id=c.agent_id,
                   agent_code=ag.agent_code)
    return RedirectResponse(f"/a/{ag.agent_code}/client/", status_code=302)


@agent_client_router.get("/a/{agent_code}/client/register", response_class=HTMLResponse)
def ac_register_page(request: Request, agent_code: str, db: Session = Depends(get_db)):
    ag = _resolve_agent(db, agent_code)
    if ag is None:
        return request.app.state.templates.TemplateResponse(
            request, "client/register.html",
            {"request": request,
             "error": "该代理链接无效或已停用，请向您的服务商确认登录地址"},
            status_code=404,
        )
    if current_customer(request):
        return RedirectResponse(f"/a/{ag.agent_code}/client/", status_code=302)
    return request.app.state.templates.TemplateResponse(
        request, "client/register.html",
        {"request": request, "agent": ag, "agent_code": ag.agent_code,
         "login_url": _agent_login_url(ag)},
    )


@agent_client_router.post("/a/{agent_code}/client/register")
def ac_register_submit(request: Request, agent_code: str,
                       phone: str = Form(...), password: str = Form(...),
                       password2: str = Form(...), nickname: str = Form(""),
                       email: str = Form(""), db: Session = Depends(get_db)):
    ag = _resolve_agent(db, agent_code)
    ctx = {"request": request, "agent": ag, "agent_code": agent_code,
           "phone": phone, "nickname": nickname, "email": email,
           "login_url": _agent_login_url(ag) if ag else "/client/login"}

    def _fail(msg: str, status: int = 400):
        ctx["error"] = msg
        return request.app.state.templates.TemplateResponse(
            request, "client/register.html", ctx, status_code=status)

    if ag is None:
        return _fail("该代理链接无效或已停用，请向您的服务商确认登录地址", 404)
    if password != password2:
        return _fail("两次密码不一致")
    if len(password) < 6:
        return _fail("密码至少 6 位")
    if db.query(Customer).filter_by(phone=phone).first():
        return _fail("手机号已注册，请直接登录")

    c = Customer(
        phone=phone, password_hash=hash_password(password),
        nickname=nickname or f"用户{phone[-4:]}",
        email=email.strip() or None,
        balance_cents=0,
        agent_id=ag.id,          # ★ 经代理链接注册 → 归属该代理
    )
    db.add(c)
    db.flush()
    db.add(AuditLog(actor_type="customer", actor_id=c.id, action="register",
                    ip=request.client.host if request.client else None))
    db.add(AuditLog(actor_type="agent", actor_id=ag.id, action="customer_register",
                    target=str(c.id),
                    ip=request.client.host if request.client else None))
    db.commit()
    _log.info(f"agent register: agent={ag.id} customer={c.id} phone={phone!r}")
    login_customer(request, c.id, c.phone, agent_id=ag.id, agent_code=ag.agent_code)
    return RedirectResponse(f"/a/{ag.agent_code}/client/", status_code=302)


@agent_client_router.get("/a/{agent_code}/client/", response_class=HTMLResponse)
def ac_home(request: Request, agent_code: str):
    """代理路径下的客户首页 → 重定向到通用客户首页（归属已在 session 里）"""
    if not current_customer(request):
        return RedirectResponse(f"/a/{agent_code}/client/login", status_code=302)
    return RedirectResponse("/client/", status_code=302)

# ---------- 我的主页 ----------

@router.get("/", response_class=HTMLResponse)
@customer_required
def home(request: Request, db: Session = Depends(get_db)):
    me = current_customer(request)
    c: Customer = db.query(Customer).filter_by(id=me["id"]).first()
    devices = db.query(Device).filter_by(customer_id=c.id).all()
    recent_orders = db.query(LLMOrder).filter_by(customer_id=c.id) \
        .order_by(desc(LLMOrder.id)).limit(10).all()
    # 需求28：客户首页改为展示「系统公告」（原「最近更新」changelog 展示入口已下线）。
    # 只取已发布的，置顶优先、发布时间倒序；首页横幅最多展示 3 条。
    announcements = db.query(Announcement).filter(
        Announcement.is_published == True  # noqa: E712
    ).order_by(
        Announcement.is_pinned.desc(), Announcement.published_at.desc(), Announcement.id.desc()
    ).limit(3).all()
    # 需求29：每日限时状态（横幅下的小字提示 + 是否已用尽）
    daily_limit = cp.daily_limit_state(db, c.id)
    return request.app.state.templates.TemplateResponse(
        request, "client/home.html", {"request": request, "me": me, "customer": c,
         "devices": devices, "recent_orders": recent_orders,
         "announcements": announcements, "daily_limit": daily_limit,
         "now": datetime.now()},
    )

# ============================================================
# av104 强制绑定闸门（客户没绑设备 → 后台全站弹窗要激活码）
# ------------------------------------------------------------
# 判定口径：客户名下**一台已绑定设备都没有**（Device.customer_id == 客户 id）。
#   - 已绑过设备的客户再登录：不弹窗
#   - 绑定成功后：弹窗立即消失（base.html 每次渲染都重查）
#   - 代理路径进来的客户同样被拦（他们最终都被重定向到 /client/，同一套 base.html）
#
# ⚠️ 写库动作全部收敛到 _try_bind_by_code()：
#   表单路由 /client/bind-device 与弹窗接口 /client/api/bind-activation
#   共用同一份规则，避免两处逻辑漂移。
#   （Device.customer_id 在全系统只有这一个写入点 —— 保持这条不变量。）
# ============================================================

_FW_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")


def _norm_activation_code(raw: str) -> str:
    """归一化激活码：去首尾空白 + 全角数字转半角 + 去掉中间的空格/连字符

    和 av103 手机号是同一类坑：输入法在全角状态下打出的「１２３４５６」
    在库里永远匹配不上，统一在入口转半角。
    """
    s = (raw or "").strip()
    s = s.translate(_FW_DIGITS)
    return re.sub(r"[\s\-]", "", s)


def _try_bind_by_code(db: Session, customer_id: int, raw_code: str,
                      session_agent_id=None, ip: str | None = None):
    """按 6 位激活码把设备绑到该客户名下。

    返回 (device, err)：成功 → (dev, None)；失败 → (None, "给客户看的中文原因")。
    ★ 全系统唯一写 Device.customer_id 的地方。
    """
    code = _norm_activation_code(raw_code)
    if not code:
        return None, "请输入设备屏幕上的 6 位激活码"
    if not re.fullmatch(r"\d{6}", code):
        return None, "激活码是 6 位数字，请核对设备屏幕"

    dev: Device | None = (db.query(Device)
                          .filter(Device.activation_code == code).first())
    if dev is None:
        return None, "激活码无效，请核对设备屏幕上的 6 位数字"
    if dev.customer_id == customer_id:
        # 幂等：已经是自己名下的设备，重复点「确定」不该报错
        return dev, None
    if dev.customer_id is not None:
        return None, "该激活码已绑定到其他账号，请联系客服"

    dev.customer_id = customer_id
    dev.status = "bound"
    dev.bound_at = datetime.utcnow()
    # 用过后立即清掉，避免重复绑定（理论上已绑定不会有 customer_id 为 NULL 的）
    dev.activation_code = None

    # ★ av102 代理归属：在谁的客户页面激活，设备就归谁。
    # 归属优先取客户自身档案（customer.agent_id，注册/首次登录时已写死），
    # 客户未归属（NULL=总后台直营）时才回落到当前会话里的代理前缀。
    _c_row = db.query(Customer).filter_by(id=customer_id).first()
    _owner_agent_id = _c_row.agent_id if _c_row else None
    if _owner_agent_id is None and session_agent_id:
        _owner_agent_id = session_agent_id
        if _c_row is not None:
            _c_row.agent_id = _owner_agent_id   # 顺手把客户档案补上归属，防下次丢
    if _owner_agent_id is not None:
        dev.agent_id = _owner_agent_id

    db.add(AuditLog(actor_type="customer", actor_id=customer_id, action="bind_device",
                    target=dev.device_id, ip=ip))
    db.commit()
    # 功能⑨ 微信提醒：设备绑定成功（开关 bind）
    try:
        pushplus.push_to_customer(
            db, customer_id, pushplus.EVENT_BIND,
            "设备绑定成功",
            f"你的设备 {dev.device_id} 已成功绑定到凡越AI直播卖货机器人，可以开始使用 AI 卖货功能了。",
        )
    except Exception:
        _log.exception("push bind failed")
    return dev, None


# ---------- 设备管理（绑定 + 算力码激活，需求22）----------

@router.get("/bind-device", response_class=HTMLResponse)
@customer_required
def bind_device_page(request: Request, db: Session = Depends(get_db)):
    me = current_customer(request)
    c = db.query(Customer).filter_by(id=me["id"]).first()
    devices = db.query(Device).filter_by(customer_id=c.id) \
        .order_by(Device.id.desc()).all()
    compute = cp.get_customer_status(db, c.id)
    # 需求29：每日限时状态（今日已播 / 上限）
    daily_limit = cp.daily_limit_state(db, c.id)
    return request.app.state.templates.TemplateResponse(
        request, "client/bind_device.html", {
            "request": request, "me": me, "devices": devices,
            "compute": compute, "daily_limit": daily_limit,
            "ok_msg": request.query_params.get("ok", ""),
        }
    )

@router.post("/bind-device/compute-activate")
@customer_required
def bind_device_compute_activate(
    request: Request,
    compute_code: str = Form(...),
    db: Session = Depends(get_db),
):
    """客户输入算力码 → 账号级算力到期顺延。失败回填 error 内联展示。"""
    me = current_customer(request)
    c = db.query(Customer).filter_by(id=me["id"]).first()
    code = (compute_code or "").strip()
    try:
        cp.activate_code(db, code, c.id, op_by=c.id)
    except cp.CodeNotFound:
        err = "算力码不存在，请核对后重新输入"
    except cp.CodeUsed:
        err = "该算力码已被激活使用，无法重复兑换"
    except Exception as e:
        _log.exception("[compute-activate] unexpected")
        err = f"激活失败，请稍后重试"
    else:
        # 成功：重定向回设备管理页带成功提示（展示新的算力到期/剩余天数）
        return RedirectResponse("/client/bind-device?ok=算力码激活成功", status_code=302)
    # 失败：重查设备与算力状态回填页面
    devices = db.query(Device).filter_by(customer_id=c.id) \
        .order_by(Device.id.desc()).all()
    compute = cp.get_customer_status(db, c.id)
    return request.app.state.templates.TemplateResponse(
        request, "client/bind_device.html",
        {"request": request, "me": me, "devices": devices,
         "compute": compute, "daily_limit": cp.daily_limit_state(db, c.id),
         "err_msg": err, "bad_code": code},
        status_code=400,
    )

# 兼容旧锚点：仍可用 /bind-device 顶部设备激活码绑定

@router.post("/bind-device")
@customer_required
def bind_device_submit(
    request: Request,
    activation_code: str = Form(...),
    db: Session = Depends(get_db),
):
    """客户用 6 位激活码绑定设备（设备管理页里的表单入口）

    设备首次 OTA 时后端生成 6 位数字激活码，xiaozhi 固件语音/屏幕播报。
    客户在客户端只填激活码即可，不要求知道 16 位 device_id。

    av104：绑定逻辑抽到 _try_bind_by_code()，与强制弹窗共用同一份规则。
    """
    me = current_customer(request)
    dev, err = _try_bind_by_code(
        db, me["id"], activation_code,
        session_agent_id=me.get("agent_id"),
        ip=request.client.host if request.client else None,
    )
    if err:
        c0 = db.query(Customer).filter_by(id=me["id"]).first()
        return request.app.state.templates.TemplateResponse(
            request, "client/bind_device.html",
            {"request": request, "me": me,
             "devices": db.query(Device).filter_by(customer_id=c0.id).order_by(Device.id.desc()).all(),
             "compute": cp.get_customer_status(db, c0.id),
             "daily_limit": cp.daily_limit_state(db, c0.id),
             "err_msg": err},
            status_code=400,
        )
    return RedirectResponse("/client/", status_code=302)


@router.post("/api/bind-activation")
@customer_required
def api_bind_activation(
    request: Request,
    activation_code: str = Form(""),
    db: Session = Depends(get_db),
):
    """av104 强制绑定弹窗的提交接口（返回 JSON，页面不整刷）。

    成功 → {"ok": true, "device_id": "...", "redirect": "/client/"}
    失败 → {"ok": false, "error": "中文原因"}，HTTP 400
    """
    me = current_customer(request)
    dev, err = _try_bind_by_code(
        db, me["id"], activation_code,
        session_agent_id=me.get("agent_id"),
        ip=request.client.host if request.client else None,
    )
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    _log.info(f"bind gate ok: customer_id={me['id']} device={dev.device_id}")
    return JSONResponse({"ok": True, "device_id": dev.device_id,
                         "redirect": "/client/"})

# ============================================================
# 抖音直播助手（2026-08-27 新增）
# 客户配置直播间 → 后端生成 token → 客户本地 DouyinBarrageGrab 抓弹幕
# 推送到 ws://<你的服务器IP>:8888/ws → 弹幕走 LLM → 设备扬声器播出
# ============================================================

import re as _re_live

_LIVE_URL_RE = _re_live.compile(r"(?:live\.douyin\.com/)?(\d{10,20})")
_TOKENS = "abcdefghijkmnpqrstuvwxyz23456789"  # 去掉 0/1/l/o 易混淆
import secrets as _secrets_live

def _gen_barrage_token() -> str:
    """生成 24 位 URL safe token（主播本地配 DouyinBarrageGrab 用）"""
    return "".join(_secrets_live.choice(_TOKENS) for _ in range(24))

def _notify_barrage_sync():
    """通知 8888 barrage 进程立即同步 collector（保存地址/开启/停止直播助手后调用）

    fire-and-forget：失败只记日志（后台还有 15s 周期扫描兜底），绝不让页面请求失败。
    """
    def _do():
        try:
            import urllib.request
            urllib.request.urlopen(
                "http://127.0.0.1:8888/admin/kick-sync", data=b"", timeout=3
            ).read()
        except Exception as e:
            _log.warning(f"notify barrage sync failed (non-fatal): {e}")
    threading.Thread(target=_do, daemon=True).start()

async def _speak_open_line(db, dev) -> bool:
    """开播即开场（复刻参考站"开始导播→立即推话术让设备开口"）。

    8000 进程**不直接播音**——真正播音在 8888 导播引擎进程里做（admin/open-line →
    director.speak_open_line），因为周期定时器 director_loop 跑在 8888，其 _last_timer
    在 8888 内存；若从 8000 直接 speak 无法刷新它，会导致开播约 10s 后 director_loop
    误判定时到期又补播一遍开场首条（连说两遍）。改由 8888 触发后开场与周期无缝衔接。

    这里只做 fire-and-forget 通知（开播响应不被 TTS 拖慢秒级）；返回 True 表示通知已发出。
    设备离线 / 无可用话术由 8888 端 speak_open_line 静默兜底。
    """
    try:
        if not dev or not getattr(dev, "id", None):
            return False

        def _do():
            try:
                import urllib.request as _ur
                req = _ur.Request(
                    "http://127.0.0.1:8888/admin/open-line",
                    data=b'{"device_id": %d}' % dev.id,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                _ur.urlopen(req, timeout=3).read()
            except Exception as e:
                _log.warning(f"notify open-line device={getattr(dev, 'id', None)} failed (non-fatal): {e}")

        import threading
        threading.Thread(target=_do, daemon=True).start()
        return True
    except Exception as e:
        _log.warning(f"speak open line device={getattr(dev, 'id', None)} failed: {e}")
        return False

def _parse_room_id(live_url: str) -> str | None:
    """从抖音直播间 URL/ID 提取 room_id

    支持：
      - https://live.douyin.com/123456789
      - live.douyin.com/123456789
      - 1234567890123456789（纯数字）
    """
    live_url = (live_url or "").strip()
    if not live_url:
        return None
    m = _LIVE_URL_RE.search(live_url)
    if m:
        return m.group(1)
    if live_url.isdigit() and 10 <= len(live_url) <= 20:
        return live_url
    return None

@router.get("/live", response_class=HTMLResponse)
@customer_required
def live_page(request: Request, device_id: int | None = None,
              error: str | None = None, db: Session = Depends(get_db)):
    """【直播助手已下线 2026-09-04】旧入口统一收敛到「开播台 /client/broadcast」。

    直播助手的实时弹幕/老板说/开始停止等能力已全部并入开播台（broadcast），
    本路由仅保留为兼容重定向，避免旧书签/历史外链 404。不再渲染 live.html。
    """
    me = current_customer(request)
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first() if device_id else None
    if dev:
        return RedirectResponse(f"/client/broadcast?device_id={device_id}", status_code=302)
    return RedirectResponse("/client/broadcast", status_code=302)

@router.get("/live/status")
@customer_required
def live_status(request: Request, device_id: int = 0, db: Session = Depends(get_db)):
    """轻量 JSON：设备直播状态（话术配置第三步「一键开播」卡片用）"""
    me = current_customer(request)
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    if not dev:
        return JSONResponse({"ok": False, "live_mode": "off"}, status_code=404)
    return JSONResponse({
        "ok": True,
        "live_mode": dev.live_mode,
        "live_room_id": dev.live_room_id or "",
        "has_room": bool(dev.live_room_id),
        "live_url": dev.live_url or "",
    })

# ================= 开播台（av51，参考站独立开播控制台）=================
# 一屏搞定：选直播间 → 一键开播 → 实时弹幕/礼物/关注 → 老板说手动播报
# - 不放直播间 CRUD（仍走 /client/rooms）
# - 不放历史会话（回看走 /client/data-center 直播记录汇总，逐条明细已随直播助手下线）
# - 前端每 3s 轮询 /broadcast/stream 拉最新消息

def _broadcast_active_device(db: Session, customer_id: int, device_id: int | None):
    """开播台默认选直播中的设备，否则选第一个 bound 设备。"""
    devices = db.query(Device).filter_by(customer_id=customer_id, status="bound") \
        .order_by(Device.id.asc()).all()
    if not devices:
        devices = db.query(Device).filter_by(customer_id=customer_id) \
            .order_by(Device.id.asc()).all()
    if not devices:
        return None, []
    if device_id:
        sel = next((d for d in devices if d.id == device_id), None)
        if sel:
            return sel, devices
    # 默认：先看有没有正在直播的设备
    for d in devices:
        if d.live_mode == "auto":
            return d, devices
    return devices[0], devices

def _device_is_online(dev):
    """设备此刻是否真在线：查同进程内存 registry（WS 断连即 unregister，最实时）。

    2026-09-03 av62 修"拔电不显示离线"：原判定用 DB last_seen_at(<300s)，但 WS 断连收尾会把
    last_seen_at 刷成断连时刻，导致拔电后仍被当 300s 内"在线"。改用 registry：拔电/断网时 WS
    立即断开 → 该 mac 立即从 registry 移除 → 立刻判离线（页面 3s 轮询内变灰）。
    broadcast_stream 与 xiaozhi_ws 同跑 8000 进程，共享 device_manager 单例，可直接读。

    2026-09-04 av64j 加控制通道：设备插上电但主语音 WS 未连（idle 待唤醒）时，
    device_manager 里没有该 mac（会误判"离线"）。控制通道开机即连、独立于语音流，
    故"真在线" = 主语音 WS 在线 **或** 控制通道在线。两者都跑在 8000 进程，可直接读单例。

    2026-09-16 av108 控制通道改宽限口径：控制通道自身重连有实测最长 45s 空窗
    （16:16:51.883 断 → 16:17:36.816 回）。空窗内主语音 WS 也已按需断开（固件播完即关）
    → 两条判据同时失效 → 页面闪现"设备离线"，用户误以为掉线。
    故这里用 is_online_grace（严格在线 或 90s 内见过设备），把空窗盖住。
    ⚠️ 只影响"显示"，不影响发指令 —— send_command 仍走严格 CONNECTED。
    """
    try:
        mac = getattr(dev, "mac", None)
        if not mac:
            return False
        from app.services.device_manager import device_manager
        if device_manager.get(mac) is not None:
            return True
        try:
            from app.services.control_channel import control_channel
            if control_channel.is_online_grace(mac):
                return True
        except Exception:
            # 老版本无 is_online_grace 时退回严格口径，保证页面不炸
            try:
                from app.services.control_channel import control_channel as _cc2
                if _cc2.is_online(mac):
                    return True
            except Exception:
                pass
        return False
    except Exception:
        # 兜底：读不到 registry（如异进程/单测）时退回 DB 在线宽限
        try:
            lsa = getattr(dev, "last_seen_at", None)
            return bool(lsa and (datetime.utcnow() - lsa).total_seconds() < 300)
        except Exception:
            return False

def _device_voice_online(dev):
    """设备"语音通道"是否真连上：查同进程 device_manager 主语音 WS registry。

    2026-09-04 av64v：区分「能收话术」(主语音 WS 在) vs 「只是插着电/黑屏待机」(仅 control 通道在)。
    设备黑屏待机(idle)时固件会断开主语音 WS、只维持 control 通道 → device_manager 无该 mac，
    此时后台置 auto 也推不进话术(亮屏/开场全落空)，界面却仍显示"开播中·待机"误导用户。
    本函数即该判据：True=主语音 WS 在(开播能真播)；False=语音断(设备待机/离线，需唤醒才能开口)。
    """
    try:
        mac = getattr(dev, "mac", None)
        if not mac:
            return False
        from app.services.device_manager import device_manager
        return device_manager.get(mac) is not None
    except Exception:
        return False


def _device_speak_state(dev):
    """判定设备当前"播报态"（2026-09-03 开播台 直播中/待机 细分）：
    返回 speaking(正在口播) / standby(开播中·待机等弹幕) / off(未直播)。
    依据：live_mode==auto 且 device_manager 内存里该 mac 正在口播(last_speak_until 未过期)。
    注：broadcast_stream 与 internal/speak 同跑在 8000 进程，共享 device_manager 单例，可直接读。
    """
    try:
        if getattr(dev, "live_mode", None) != "auto":
            return "off"
        mac = getattr(dev, "mac", None) or getattr(dev, "device_id", "") or ""
        if mac:
            from app.services.device_manager import device_manager
            if device_manager.speaking(mac):
                return "speaking"
        return "standby"
    except Exception:
        return "standby" if getattr(dev, "live_mode", None) == "auto" else "off"

def _device_console_state(dev, now=None):
    """计算开播台左侧设备列表的展示态（卖货机 console，2026-09-03 加口播细分）：
    live=直播中(auto且正在口播) / live_idle=开播中·待机(auto开启但此刻没在口播) /
    standby=待机·在线(bound 非auto 且在线) / offline=离线 / frozen=未激活。
    用户口径：只有设备真在说话才叫"直播中"；导播开着但没在播时显示"开播中·待机"。
    返回 dict：{id, device_id, state, state_label, bound(bool), last_seen_iso,
                live_mode, live_paused, has_room}
    """
    now = now or datetime.utcnow()
    bound = dev.status == "bound"
    is_live = dev.live_mode == "auto"
    voice_on = _device_voice_online(dev) if is_live else None
    if not bound:
        state, state_label = "frozen", "未激活/已禁用"
    elif is_live:
        # auto 开启三档（av64v：不再把"语音断的设备"假装成"开播中·待机"）：
        #   语音通 + 正在口播 → live(直播中)；语音通 + 没口播 → live_idle(开播中·待机等弹幕)
        #   语音断 + 控制通(插电黑屏待机) → sleeping(设备待机·上线自动开场)
        #   语音断 + 控制也断(断电/离线)   → offline(设备离线)
        # av108：`_device_is_online` 现用控制通道宽限口径（90s），故控制通道自身的
        #   45s 重连空窗不再让页面闪"设备离线"，稳定停在 sleeping。
        if not voice_on:
            online = _device_is_online(dev)  # 含 control 通道宽限兜底
            state, state_label = ("sleeping", "待机·上线自动开场") if online else ("offline", "设备离线")
        else:
            speaking = _device_speak_state(dev) == "speaking"
            state, state_label = ("live", "直播中") if speaking else ("live_idle", "开播中·待机")
    else:
        # 未开播：在线判定用 device_manager 内存 registry（WS 断连即离线，不靠 DB 300s 宽限）。
        # 2026-09-03 av62：原 `now - last_seen_at < 300` 会被 WS 断连收尾刷新的 last_seen_at
        #   骗过 → 拔电后仍显示"待机·在线" 5 分钟。改 registry 后拔电 3s 内即变"离线"。
        online = _device_is_online(dev)
        state, state_label = ("standby", "待机·在线") if online else ("offline", "离线")
    return {
        "id": dev.id,
        "device_id": dev.device_id,
        "state": state,
        "state_label": state_label,
        "bound": bound,
        "live_mode": dev.live_mode or "off",
        "voice_online": bool(voice_on),  # av64v：auto 态下主语音 WS 是否真连上（能收话术）
        "live_paused": bool(getattr(dev, "live_paused", False)),
        "anti_cold": bool(getattr(dev, "anti_cold_enabled", True)),
        "manual_wake": bool(getattr(dev, "manual_wake", False)),
        "has_room": bool(dev.room_ref_id or dev.live_room_id),
        # ★ av107：直播间降级为可选记忆，未绑房不再是异常态，仅作文案提示
        "room_label": (f"房间 {dev.live_room_id}" if dev.live_room_id else "未绑直播间（可选）"),
        "last_seen_iso": dev.last_seen_at.isoformat() if dev.last_seen_at else None,
    }

@router.get("/broadcast", response_class=HTMLResponse)
@customer_required
def broadcast_page(request: Request, device_id: int | None = None, db: Session = Depends(get_db)):
    """开播台主页（卖货机 console 布局，2026-09-03 stage A-4）：
    左设备列表(四态) + 右操作区(启动导播/暂停-恢复/手动指令/消息流)。
    """
    me = current_customer(request)
    active_dev, devices = _broadcast_active_device(db, me["id"], device_id)

    # av78：商品库商品（开播台选品用）。列该客户已保存、且已有话术方案/音色的商品，
    # 供开播前勾选「本场上架商品」（可多选，整套配置跟随，见 app/services/app_to_device）。
    prod_rows = []
    _prods = (
        db.query(Product).filter_by(customer_id=me["id"])
        .order_by(Product.updated_at.desc(), Product.id.desc()).all()
    )
    for _p in _prods:
        prod_rows.append({
            "id": _p.id,
            "product_name": _p.product_name or "",
            "sales_mode": _p.sales_mode or "retail",
            "role_name": _p.role_name or "",
            "has_plan": bool(_p.direct_plan_json),
            "has_voice": bool(_p.voice_id or _p.tts_voice),
            "has_llm": bool(_p.llm_provider_id),
        })

    rooms = db.query(LiveRoom).filter_by(customer_id=me["id"]) \
        .order_by(LiveRoom.id.desc()).all()

    # ★ av113：直播间占用标记 —— 同一直播间同一时刻只能被一台设备绑定。
    #   旧行为：唯一性校验只在 broadcast_start 后端做，客户在下拉里选到别的设备已占用的
    #   房间、点「启动导播」才被 alert 拦下（前置发现太晚）。现改为在下拉里直接标出
    #   「（设备 XX 使用中）」并置灰，客户一眼可见、无从误选。
    #   ⚠️ 只统计「别的设备」（被本设备自己占用的那间当然可选）。
    _occupied: dict[str, str] = {}
    for _d in db.query(Device).filter(
        Device.customer_id == me["id"],
        Device.live_room_id.isnot(None),
        Device.live_room_id != "",
    ).all():
        if active_dev and _d.id == active_dev.id:
            continue  # 自己的占用不算冲突
        _occupied[str(_d.live_room_id)] = _d.device_id

    room_rows = [
        {
            "id": r.id,
            "room_name": r.room_name,
            "room_number": r.room_number,
            "platform": r.platform,
            "platform_label": ROOM_PLATFORMS.get(r.platform, r.platform),
            # 被别的设备占用时记设备号（空=可用）；前端据此置灰 + 提示
            "busy_device": _occupied.get(str(r.room_number), ""),
        }
        for r in rooms
    ]
    now = datetime.utcnow()
    dev_rows = [_device_console_state(d, now) for d in devices]

    # 当前设备绑定的直播间展示信息
    cur_room_view = None
    if active_dev:
        room_ref = next((r for r in room_rows if r["id"] == active_dev.room_ref_id), None)
        if room_ref:
            cur_room_view = room_ref
        elif active_dev.live_url or active_dev.live_room_id:
            cur_room_view = {
                "id": 0, "room_name": f"直播间 {active_dev.live_room_id or ''}",
                "room_number": str(active_dev.live_room_id or ""),
                "platform_label": "抖音",
            }

    return request.app.state.templates.TemplateResponse(
        request, "client/broadcast.html",
        {"request": request, "me": me, "active_dev": active_dev, "devices": devices,
         "dev_rows": dev_rows, "rooms": room_rows, "cur_room": cur_room_view,
         "products": prod_rows,  # av78 选品开播
         # av64v：active_dev 的 console 态，供顶部状态条首屏如实渲染（不需等 poll 3s 才纠正）。
         "active_console": (next((r for r in dev_rows if r["id"] == active_dev.id), None)
                            if active_dev else None)},
    )

@router.get("/broadcast/stream")
@customer_required
def broadcast_stream(request: Request, device_id: int = 0, db: Session = Depends(get_db)):
    """开播台轮询 JSON：当前直播态 + 当次会话的弹幕/礼物/关注 + 计数。"""
    me = current_customer(request)
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    if not dev:
        return JSONResponse({"ok": False, "error": "设备不存在或无权操作"}, status_code=404)

    barrages: list[dict] = []
    gifts: list[dict] = []
    follows: list[dict] = []
    enters: list[dict] = []
    likes: list[dict] = []
    systems: list[dict] = []
    directors: list[dict] = []  # av64c：导播/轮播系统自播话术（reply_to=None 的 AI 独立播报），对齐参考站 director 消息
    barrage_count = 0
    reply_count = 0
    gift_count = 0
    follow_count = 0
    live_started_at = None

    if dev.live_mode == "auto":
        sess = (
            db.query(LiveDialogSession)
            .filter(LiveDialogSession.device_id == dev.id,
                    LiveDialogSession.closed_at.is_(None))
            .order_by(LiveDialogSession.id.desc())
            .first()
        )
        if sess:
            live_started_at = sess.started_at.isoformat() if sess.started_at else None
            # 顶层统计：直接走 session 上的聚合（避免重复查 message）
            barrage_count = sess.barrage_count or 0
            reply_count = sess.reply_count or 0
            msgs = (
                db.query(LiveDialogMessage)
                .filter_by(session_id=sess.id)
                .order_by(desc(LiveDialogMessage.id))
                .limit(200)
                .all()
            )
            reply_map: dict[int | None, list] = {}
            for m in msgs:
                if m.msg_type == "reply":
                    reply_map.setdefault(m.reply_to_msg_id, []).append(m)
            for m in reversed(msgs):
                row = {
                    "id": m.id, "nick": m.user_nick or "匿名",
                    "content": m.content,
                    "created_at": m.created_at.isoformat() if m.created_at else None,
                    "amount_cents": m.amount_cents,
                    "gift_count": m.gift_count,
                    # av64c：带方向/类型标识，供前端区分 AI 导播自播(reply→AI/轮播)与观众弹幕
                    "direction": m.direction or "in",
                    "msg_type": m.msg_type,
                }
                if m.msg_type == "barrage":
                    row["replies"] = [
                        {"content": r.content,
                         "created_at": r.created_at.isoformat() if r.created_at else None}
                        for r in reversed(reply_map.get(m.id, []))
                    ]
                    barrages.append(row)
                elif m.msg_type == "reply" and m.reply_to_msg_id is None:
                    # av64c：reply_to=None 的 AI 独立播报 = 导播系统自播话术（开场/定时/防冷场/随机报时 user_nick=AI，
                    # 商品轮播 user_nick=轮播）→ 归 director（对齐参考站 direct_engine/topic_carousel → msg-director）
                    directors.append(row)
                elif m.msg_type == "gift":
                    gifts.append(row)
                elif m.msg_type == "follow":
                    follows.append(row)
                elif m.msg_type == "enter":
                    enters.append(row)
                elif m.msg_type == "like":
                    likes.append(row)
                elif m.msg_type == "system":
                    systems.append(row)
            barrages = barrages[:50]
            gifts = gifts[:20]
            follows = follows[:20]
            enters = enters[:20]
            likes = likes[:20]
            systems = systems[:20]
            directors = directors[:50]
            gift_count = len(gifts)
            follow_count = len(follows)
        else:
            # 理论上 live_mode=auto 但没活跃会话（采集刚拉起来）—— 返回空数据
            pass
    else:
        # 关闭遗留未关闭会话
        stale = (
            db.query(LiveDialogSession)
            .filter(LiveDialogSession.device_id == dev.id,
                    LiveDialogSession.closed_at.is_(None))
            .all()
        )
        if stale:
            for s in stale:
                s.closed_at = datetime.utcnow()
            db.commit()

    return JSONResponse({
        "ok": True,
        "live_mode": dev.live_mode or "off",
        # 设备此刻是否真在线（av62：内存 registry，WS 断连即离线）。前端据此切"待机·在线/离线"。
        "online": _device_is_online(dev),
        # av64v：auto 态下设备"主语音 WS"是否真连上(能收话术)。False=设备黑屏待机/离线，需唤醒才开口。
        "voice_online": _device_voice_online(dev),
        # 口播态细分（2026-09-03）：同一进程读 device_manager.speaking(mac)。
        #   live_mode=auto 且正在口播 → speak_state="speaking"(正在口播/直播中)
        #   live_mode=auto 且非口播     → speak_state="standby"(开播中·待机等弹幕)
        #   live_mode=off               → speak_state="off"(未直播)
        # 兜底：即使 registry 查不到(进程内无该mac)，只要 auto 就当 standby(开播中)。
        "speak_state": _device_speak_state(dev),
        "paused": bool(getattr(dev, "live_paused", False)),
        "anti_cold": bool(getattr(dev, "anti_cold_enabled", True)),
        "manual_wake": bool(getattr(dev, "manual_wake", False)),
        "live_url": dev.live_url or "",
        "live_room_id": dev.live_room_id or "",
        "room_ref_id": dev.room_ref_id or 0,
        "live_started_at": live_started_at,
        "barrage_count": barrage_count,
        "reply_count": reply_count,
        "gift_count": gift_count,
        "follow_count": follow_count,
        "barrages": barrages,
        "gifts": gifts,
        "follows": follows,
        "enters": enters,
        "likes": likes,
        "systems": systems,
        "directors": directors,
    })

@router.post("/broadcast/save-config")
@customer_required
def broadcast_save_config(
    request: Request,
    device_id: int = Form(...),
    room_ref_id: str = Form(""),
    live_priority: str = Form("barrage"),
    db: Session = Depends(get_db),
):
    """开播台保存配置：选直播间（绑设备）+ 问答优先级。
    room_ref_id=0 表示"使用设备当前已绑直播间不动"。
    """
    me = current_customer(request)
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    if not dev:
        return JSONResponse({"ok": False, "error": "设备不存在或无权操作"}, status_code=404)
    if room_ref_id and str(room_ref_id).isdigit() and int(room_ref_id) > 0:
        rr = db.query(LiveRoom).filter_by(id=int(room_ref_id), customer_id=me["id"]).first()
        if not rr:
            return JSONResponse({"ok": False, "error": "直播间不存在或无权操作"}, status_code=404)
        new_room_id = rr.room_number
        new_room_url = _room_platform_url(rr.platform, rr.room_number) or ""
        # 一问一答：同一直播间只能被一台设备绑定
        claimed = db.query(Device).filter(
            Device.live_room_id == new_room_id, Device.id != dev.id).first()
        if claimed:
            return JSONResponse(
                {"ok": False,
                 "error": f"直播间 {new_room_id} 已被设备「{claimed.device_id}」绑定，请更换直播间"},
                status_code=400)
        if (dev.room_ref_id != rr.id or dev.live_room_id != new_room_id
                or dev.live_url != new_room_url):
            dev.room_ref_id = rr.id
            dev.live_room_id = new_room_id
            dev.live_url = new_room_url
    # ★ av107：直播间降级为「可选记忆」——不绑直播间也允许保存配置（无房时房间相关字段保持空）
    dev.live_priority = "user" if live_priority == "user" else "barrage"
    if not dev.live_barrage_token:
        dev.live_barrage_token = _gen_barrage_token()
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="broadcast_config_save",
                    target=f"device={dev.device_id} room={dev.live_room_id} prio={dev.live_priority}",
                    ip=request.client.host if request.client else None))
    db.commit()
    _notify_barrage_sync()
    return JSONResponse({"ok": True, "live_priority": dev.live_priority,
                         "live_room_id": dev.live_room_id or "",
                         "room_ref_id": dev.room_ref_id or 0})

def _log_broadcast_system(db, dev, text: str):
    """在设备当前开放会话里落一条 system(out) 展示消息（A-3：系统事件栏）。无开放会话则跳过。"""
    try:
        sess = (
            db.query(LiveDialogSession)
            .filter_by(device_id=dev.id, closed_at=None)
            .order_by(LiveDialogSession.id.desc())
            .first()
        )
        if not sess:
            return
        db.add(LiveDialogMessage(
            session_id=sess.id, msg_type="system", direction="out",
            user_nick="系统", content=text,
        ))
        sess.last_active_at = datetime.utcnow()
        db.commit()
    except Exception:
        db.rollback()
        _log.exception(f"log system msg failed device={dev.id}")

@router.post("/broadcast/start")
@customer_required
async def broadcast_start(request: Request, device_id: int = Form(...),
                          room_id: int = Form(0),
                          product_ids: str = Form(""),
                          sales_mode: str = Form(""),
                          db: Session = Depends(get_db)):
    """开播台一键开播：复用 speech-config go-live 的核心（绑房间 + 归档 + 推 onair）。

    参考站语义（2026-09-03 av63）：开播台顶部"直播间"下拉只是前端记忆选中态，真正把设备切到
    所选直播间发生在点「启动导播」这一刻。room_id>0 且与设备当前绑定不同 → 先切绑（含同一直播间
    唯一性校验）再开播；room_id=0 → 沿用设备当前绑定直播间。

    av78（2026-09-06 选品开播）：product_ids 为选中的商品库商品 id（逗号分隔，可多选）。
    启动导播前选好销售模式：若选了商品（零售/本地）→ 先调 apply_products_to_device 把选中商品
    整套应用到设备（首个=导播主配置；每个选中商品从商品库最新 plan 重建其话术；记录本场上架
    商品集 live_product_ids / carousel_product_ids），此后弹幕回复/轮播只在选中的商品间讲
    （根治"讲一半串到别的商品"）。no_product 或无选中 → 沿用现状，不清空已有 live_product_ids。

    av79（2026-09-07 开播台销售模式自选）：sales_mode 为前端「本场要讲什么」卡片自选的销售模式
    （retail/local/no_product），不再写死跟随话术配置。落地规则：
      · 勾了商品 → 以商品为准整套应用（apply_products_to_device 用首个商品的 sales_mode 覆盖设备，
        与勾选内容天然一致），前端据此回填模式；
      · 没勾商品 → 沿用设备现有话术开播（同 av78，不清空上架集）。"主动切到要卖货模式却没选商品"
        由前端 MODE_TOUCHED 在点启动前提示拦截，后端不因 sales_mode 单独拦，避免破坏"直接沿用开播"。
    """
    me = current_customer(request)
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    if not dev:
        return JSONResponse({"ok": False, "error": "设备不存在或无权操作"}, status_code=404)
    # ★ 需求22：算力到期未续 → 拦截开播
    cexp = db.query(Customer).filter_by(id=me["id"]).first()
    if not cp.has_active_compute(db, cexp.id):
        st = cp.get_customer_status(db, cexp.id)
        hint = ("算力已到期，请到「设备管理」激活新算力码" if st["expired"]
                else "还没有可用算力，请到「设备管理」激活算力码")
        return JSONResponse({"ok": False, "error": hint, "need_compute": True}, status_code=403)
    # ★ 需求29：当日直播时长用尽 → 拦截开播（与「到期」相互独立的第二个闸门，次日 0 点重置）
    dls = cp.daily_limit_state(db, cexp.id)
    if dls["exhausted"]:
        return JSONResponse(
            {"ok": False, "need_daily_limit": True,
             "error": (f"今日直播时长已达上限（{dls['limit_hours']} 小时），已播满 "
                       f"{dls['used_hours']} 小时，请明天再开播")},
            status_code=403)
    # ★ av63：启动导播时若带了 room_id（下拉选中值）且与设备当前绑定不同 → 先切绑（占用校验）
    _room_switched = False   # ★ av113：本请求是否发生了「换直播间」
    if room_id > 0 and room_id != (dev.room_ref_id or 0):
        rr = db.query(LiveRoom).filter_by(id=room_id, customer_id=me["id"]).first()
        if not rr:
            return JSONResponse({"ok": False, "error": "直播间不存在或无权操作"}, status_code=404)
        new_room_id = rr.room_number
        new_room_url = _room_platform_url(rr.platform, rr.room_number) or ""
        # ★ av113：占用校验升级 —— 按「真实房间号」比，而不是只比 live_room_id。
        #   历史数据里 device.live_room_id 可能是从 live_url 解析出的数字 room_id，
        #   而 LiveRoom.room_number 是客户手填的房间号（两者不一定相等）→ 旧校验会漏判，
        #   出现"两台设备绑同一房间"却不报错。这里同时比 room_ref_id 与 live_room_id。
        claimed = db.query(Device).filter(
            Device.id != dev.id,
            or_(Device.room_ref_id == rr.id,
                Device.live_room_id == new_room_id,
                Device.live_room_id == str(rr.id)),
        ).first()
        if claimed:
            return JSONResponse(
                {"ok": False,
                 "error": f"直播间 {new_room_id} 已被设备「{claimed.device_id}」绑定，请更换直播间"},
                status_code=400)
        if (dev.room_ref_id != rr.id or dev.live_room_id != new_room_id
                or dev.live_url != new_room_url):
            dev.room_ref_id = rr.id
            dev.live_room_id = new_room_id
            dev.live_url = new_room_url
            _room_switched = True
    # ★ av113：换直播间 → 旧直播间的商品绝不能继续跟着。
    #   客户要求「一个直播间卖什么货，跟着直播间走；换直播间就要重新选商品」。
    #   前端已在换房时清空勾选并提示，但前端可被绕过（直接 POST / 旧页面缓存 / 脚本）。
    #   故此处做**后端兜底**：换房时若本次没带商品，就把设备的本场上架商品集清空
    #   （live_product_ids / carousel_product_ids / 轮播游标），让设备回到"无商品"，
    #   宁可这一场不主动讲品，也不让它在 A 间讲 B 间的货。
    #   ⚠️ 只清"本场上架集"，不动 script_item 话术库（客户资产）与 SpeechConfig 主配置
    #      ——后者仍用于弹幕回复的人设/售后等非商品信息，清掉会影响开播可用性。
    _cleared_stale = False
    if _room_switched and not (product_ids or "").strip():
        if (dev.live_product_ids or "") or (dev.carousel_product_ids or ""):
            _log.warning(
                "[broadcast_start] av113 room switched without products -> clear stale "
                "live_product_ids device=%s room=%s old_ids=%r",
                dev.id, dev.live_room_id, dev.live_product_ids,
            )
            dev.live_product_ids = ""
            dev.carousel_product_ids = ""
            dev.carousel_index = 0
            _cleared_stale = True
    # ★ av107：直播间降级为「可选记忆」——未绑直播间也允许开播（room_id 为空串落库，采集走本机跟随）
    # ---- av78 选品开播：把勾选的本场上架商品整套应用到设备（首个=主配置）----
    applied_products = 0
    picked_products: list = []
    _pid_raw = [x.strip() for x in (product_ids or "").split(",") if x.strip()]
    if _pid_raw and not all(p == "0" for p in _pid_raw):
        _ids: list[int] = []
        for _it in _pid_raw:
            try:
                _ids.append(int(_it))
            except ValueError:
                pass
        if _ids:
            _seen, picked_products = set(), []
            # 保持勾选顺序、去重、仅保留归属本客户且存在的商品
            _prod_map = {p.id: p for p in db.query(Product).filter(
                Product.customer_id == me["id"], Product.id.in_(_ids)).all()}
            for _i in _ids:
                if _i in _prod_map and _i not in _seen:
                    _seen.add(_i)
                    picked_products.append(_prod_map[_i])
        if picked_products:
            from app.services.app_to_device import apply_products_to_device
            _r = apply_products_to_device(db, dev, picked_products, customer_id=me["id"])
            applied_products = _r.get("applied", 0)
            _log.info(
                "[broadcast_start] apply products device=%s n=%d names=%s",
                dev.id, applied_products,
                [p.product_name for p in picked_products][:20],
            )
    # 归档遗留未关闭会话
    db.query(LiveDialogSession).filter(
        LiveDialogSession.device_id == dev.id, LiveDialogSession.closed_at.is_(None)
    ).update({LiveDialogSession.closed_at: datetime.utcnow()})
    was_off = dev.live_mode != "auto"
    dev.live_mode = "auto"
    dev.live_paused = False  # 新一场直播默认恢复播报（2026-09-03 stage A）
    dev.live_started_at = datetime.utcnow()
    db.add(LiveDialogSession(
        device_id=dev.id, customer_id=me["id"],
        # ★ av107：room_id 列是 NOT NULL，未绑直播间时用空串占位（不加迁移）
        room_id=dev.live_room_id or "", live_url=dev.live_url,
    ))
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="broadcast_start",
                    target=f"device={dev.device_id} room={dev.live_room_id} via=broadcast",
                    ip=request.client.host if request.client else None))
    db.commit()
    _notify_barrage_sync()
    # ★ 改动点③：开播即开场（设备在线时立即播第一条定时话术，不等 director interval）
    #   av64d：先 MCP 亮度 100 亮屏（唤醒待机黑屏的设备），再推开场话术 → 零人工唤醒
    spoke_open = False
    if was_off:
        # ★ av64j 免人工唤醒：若设备主语音 WS 未连（device_manager 无此 mac），但独立
        #   控制通道在线（control_channel）→ 经控制通道发 start，让固件自己拉起主语音 WS。
        #   设备拉起主 WS 后由 _on_device_ready(live_mode==auto) 自动亮屏+开场，无需人工碰设备。
        # ★ av112 关键改动：**去掉 `_dm.get(...) is None` 前置条件，开播时无条件补发一次 start**。
        #   原因：av112 给 wake() 加了 live_mode 闸门（关播不再唤醒），于是"开播那一刻"
        #   成了唯一的唤醒时机。而此处 lmode 刚刚由本请求 commit 成 auto，闸门必然放行。
        #   若仍保留"主 WS 离线才发"的判断，会出现危险竞态：设备上电后主语音 WS 由别的
        #   路径临时建连（比如刚断线还在 device_manager 里残留）→ 此处跳过发 start →
        #   那台连接随后断掉 → 看门狗因闸门只认 auto、会补发，但若此刻恰逢控制通道重连空窗
        #   就会漏掉 → 变成"开播不出声"的新故障。无条件补发一次的成本仅是重复一帧 start
        #   （固件按幂等处理，已在 idle 则忽略），安全性远大于收益。
        try:
            from app.services.control_channel import control_channel as _cc
            if _cc.is_online(dev.mac):
                _log.info("broadcast_start: force wake main ws mac=%s -> send start", dev.mac)
                await _cc.send_command(dev.mac, "start")
                # 给固件拉起主语音 WS + 服务端 _on_device_ready 留出时间
                await asyncio.sleep(1.5)
        except Exception:
            _log.exception("control wake on start failed")
        try:
            from app.routers.xiaozhi_compat import device_screen
            await device_screen(dev.mac, on=True)
        except Exception:
            _log.exception("wake screen on start failed")
        try:
            spoke_open = await _speak_open_line(db, dev)
        except Exception:
            _log.exception("speak open line failed")
    if was_off:
        try:
            _room_txt = f"（房间号 {dev.live_room_id}）" if dev.live_room_id else "（未绑直播间，采集跟随本机设置）"
            pushplus.push_to_customer(
                db, me["id"], pushplus.EVENT_ONAIR,
                "直播已开播",
                f"设备 {dev.device_id} 的 AI 直播助手已开启，正在值守直播间{_room_txt}。",
            )
        except Exception:
            _log.exception("push onair failed")
    try:
        _log_broadcast_system(db, dev, "🎬 直播开始，AI 已上线值守（点击暂停可静默直播间）")
    except Exception:
        _log.exception("start system msg failed")
    return JSONResponse({"ok": True, "live_mode": "auto",
                         "live_room_id": dev.live_room_id or "",
                         "room_ref_id": dev.room_ref_id or 0,
                         "live_url": dev.live_url or "",
                         "opened": spoke_open,
                         "room_switched": _room_switched,        # ★ av113
                         "cleared_stale": _cleared_stale,        # ★ av113
                         "applied_products": applied_products,
                         "live_products": [p.product_name for p in picked_products],
                         "live_product_ids": dev.live_product_ids or "",
                         "sales_mode": dev.sales_mode or "retail"})

@router.post("/broadcast/stop")
@customer_required
async def broadcast_stop(request: Request, device_id: int = Form(...), db: Session = Depends(get_db)):
    """开播台停止直播。"""
    me = current_customer(request)
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    if not dev:
        return JSONResponse({"ok": False, "error": "设备不存在或无权操作"}, status_code=404)
    # 记录设备当前是否在线（决定要不要 close WS）
    was_online = True
    try:
        from app.services.device_manager import device_manager
        was_online = device_manager.get(dev.mac) is not None
    except Exception:
        was_online = True
    dev.live_mode = "off"
    dev.live_paused = False  # 下播同时复位暂停态（2026-09-03 stage A）
    # 先在仍开放的会话里落一条 system 停播消息，再把会话关闭（保证它出现在最后一条里）
    try:
        _log_broadcast_system(db, dev, "⏹ AI 直播已停止，设备已下播（可重新开播）")
    except Exception:
        _log.exception("stop system msg failed")
    db.query(LiveDialogSession).filter(
        LiveDialogSession.device_id == dev.id, LiveDialogSession.closed_at.is_(None)
    ).update({LiveDialogSession.closed_at: datetime.utcnow()})
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="broadcast_stop",
                    target=f"device={dev.device_id} via=broadcast",
                    ip=request.client.host if request.client else None))
    db.commit()
    _notify_barrage_sync()
    # ★ 改动点①（2026-09-03 av64d 待机黑屏/一键唤醒版）：不再断开设备 WS——
    #   xiaozhi 固件 idle 断线后不会自动重连（按需建连，只有唤醒词/按键才建连），
    #   踢掉 WS 就再也够不着设备 → 点「启动导播」唤不醒，只能人工碰设备。
    #   改为：设备保持常连 + 停掉在播音频 + MCP 屏幕亮度 0（待机黑屏）；
    #   下次点「启动导播」→ 亮度 100 亮屏 + 开场话术，自动唤醒零人工。
    if was_online:
        try:
            from app.routers.xiaozhi_compat import device_mute_and_dark
            await device_mute_and_dark(dev.mac)
        except Exception:
            _log.exception("standby mute_and_dark failed")
    return JSONResponse({"ok": True, "live_mode": "off", "kicked": was_online})

@router.post("/broadcast/pause")
@customer_required
async def broadcast_pause(request: Request, device_id: int = Form(...), db: Session = Depends(get_db)):
    """暂停播报（卖货机式软开关，2026-09-03 stage A）：直播间仍在线、弹幕/礼物/进入照常采集
    展示，但 AI 不再主动播报（定时逼单/轮播/进人欢迎/点赞/关注/礼物反馈都停）。
    手动指挥（老板说 / 手动指令框）例外，仍可让设备说话。停止=彻底下播。

    av69（2026-09-06）：点「暂停」立即掐断正在播的这句话 + 清空排队待播话术，
    让设备马上闭嘴，而不是等当前句说完/排队连播。屏幕保持点亮（观众互动仍展示）。
    """
    me = current_customer(request)
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    if not dev:
        return JSONResponse({"ok": False, "error": "设备不存在或无权操作"}, status_code=404)
    dev.live_paused = True
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="broadcast_pause",
                    target=f"device={dev.device_id} via=broadcast",
                    ip=request.client.host if request.client else None))
    db.commit()
    _notify_barrage_sync()
    # av69：暂停即掐断在播 + 清自动话术队列（不熄屏、不断 WS）
    try:
        from app.routers.xiaozhi_compat import device_stop_auto_speak
        await device_stop_auto_speak(dev.mac, dark=False)
    except Exception:
        _log.exception("pause device_stop_auto_speak failed")
    try:
        _log_broadcast_system(db, dev, "⏸ 已暂停自动播报（直播间保持在线，观众互动仍记录展示）")
    except Exception:
        _log.exception("pause system msg failed")
    return JSONResponse({"ok": True, "paused": True})

@router.post("/broadcast/resume")
@customer_required
def broadcast_resume(request: Request, device_id: int = Form(...), db: Session = Depends(get_db)):
    """恢复播报：解除暂停软开关。"""
    me = current_customer(request)
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    if not dev:
        return JSONResponse({"ok": False, "error": "设备不存在或无权操作"}, status_code=404)
    dev.live_paused = False
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="broadcast_resume",
                    target=f"device={dev.device_id} via=broadcast",
                    ip=request.client.host if request.client else None))
    db.commit()
    _notify_barrage_sync()
    try:
        _log_broadcast_system(db, dev, "▶ 已恢复自动播报")
    except Exception:
        _log.exception("resume system msg failed")
    return JSONResponse({"ok": True, "paused": False})

@router.post("/broadcast/toggle-anticold")
@customer_required
def broadcast_toggle_anticold(request: Request, device_id: int = Form(...),
                              db: Session = Depends(get_db)):
    """开播台防冷场开关（2026-09-03 stage A-4）：true=空闲自动讲品；false=彻底关闭。
    相当于卖货机 console 的防冷场开关。"""
    me = current_customer(request)
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    if not dev:
        return JSONResponse({"ok": False, "error": "设备不存在或无权操作"}, status_code=404)
    dev.anti_cold_enabled = not bool(getattr(dev, "anti_cold_enabled", True))
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="broadcast_toggle_anticold",
                    target=f"device={dev.device_id} anti_cold={dev.anti_cold_enabled}",
                    ip=request.client.host if request.client else None))
    db.commit()
    try:
        _log_broadcast_system(db, dev,
                              "🧊 已开启防冷场（空闲自动讲品）" if dev.anti_cold_enabled
                              else "🧊 已关闭防冷场（空闲不再自动讲品）")
    except Exception:
        _log.exception("anticold system msg failed")
    return JSONResponse({"ok": True, "anti_cold": bool(dev.anti_cold_enabled)})

@router.post("/broadcast/toggle-manual-wake")
@customer_required
def broadcast_toggle_manual_wake(request: Request, device_id: int = Form(...),
                                 db: Session = Depends(get_db)):
    """开播台人工唤醒开关（2026-09-04）：true=屏蔽外界现场声被识别应答。
    设备麦克风拾到的是直播间/现场的人声，若开着语音应答会把旁人说话当问题让小智接话
    （烧钱+抢话）。打开此开关后，服务端丢弃麦克风现场声（不送 STT→LLM→TTS）；
    注意仅屏蔽"现场声应答"，固件本地唤醒词「你好小智」仍可用，可用开播台手动播报触发。"""
    me = current_customer(request)
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    if not dev:
        return JSONResponse({"ok": False, "error": "设备不存在或无权操作"}, status_code=404)
    dev.manual_wake = not bool(getattr(dev, "manual_wake", False))
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="broadcast_toggle_manual_wake",
                    target=f"device={dev.device_id} manual_wake={dev.manual_wake}",
                    ip=request.client.host if request.client else None))
    db.commit()
    try:
        _log_broadcast_system(db, dev,
                              "🖐 已开启人工唤醒（屏蔽外界现场声应答）" if dev.manual_wake
                              else "🖐 已关闭人工唤醒（外界现场声可触发应答）")
    except Exception:
        _log.exception("manual_wake system msg failed")
    return JSONResponse({"ok": True, "manual_wake": bool(dev.manual_wake)})

@router.post("/broadcast/boss-say")
@customer_required
def broadcast_boss_say(
    request: Request,
    device_id: int = Form(...),
    text: str = Form(...),
    db: Session = Depends(get_db),
):
    """开播台老板说（与 /client/live/boss-say 同等）。"""
    me = current_customer(request)
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    if not dev:
        return JSONResponse({"ok": False, "error": "设备不存在或无权操作"}, status_code=404)
    text = (text or "").strip()
    if not text:
        return JSONResponse({"ok": False, "error": "请先输入要说的话"}, status_code=400)
    if len(text) > 200:
        return JSONResponse({"ok": False, "error": "内容太长了，请控制在 200 字以内"}, status_code=400)
    mac = dev.mac or dev.device_id
    if not mac:
        return JSONResponse({"ok": False, "error": "设备缺少标识"}, status_code=400)
    voice = None
    try:
        from app.services.tts_voices import resolve_device_voice
        voice = resolve_device_voice(db, dev)
    except Exception:
        pass
    payload = {"mac": mac, "text": text, "session_id": 0, "ref_msg_id": 0, "src": "manual"}
    if voice:
        payload["voice"] = voice
    delivered, reason, frames = False, "unknown", 0
    try:
        r = httpx.post(
            f"{settings.main_api_base}/api/xiaozhi/internal/speak",
            json=payload,
            headers={"X-Internal-Token": settings.internal_token},
            timeout=30.0,
        )
        if r.status_code == 200:
            data = r.json()
            delivered = bool(data.get("delivered"))
            reason = data.get("reason", "unknown") if not delivered else ""
            frames = data.get("frames", 0)
        else:
            reason = f"http_{r.status_code}"
    except Exception as e:
        _log.warning(f"broadcast boss-say push failed device={dev.id}: {e}")
        reason = "exception"
    try:
        sess = db.query(LiveDialogSession).filter_by(
            device_id=dev.id, closed_at=None).order_by(LiveDialogSession.id.desc()).first()
        if not sess:
            sess = LiveDialogSession(device_id=dev.id, customer_id=dev.customer_id,
                                     room_id=dev.live_room_id or "")
            db.add(sess)
            db.flush()
        db.add(LiveDialogMessage(
            session_id=sess.id, msg_type="reply", direction="out", user_nick="老板",
            content=text, error=None if delivered else f"tts_{reason}",
        ))
        sess.reply_count = (sess.reply_count or 0) + 1
        sess.last_active_at = datetime.utcnow()
        db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="boss_say",
                        target=f"device={dev.device_id} via=broadcast",
                        detail=f"chars={len(text)} delivered={delivered}",
                        ip=request.client.host if request.client else None))
        db.commit()
    except Exception:
        db.rollback()
        _log.exception(f"broadcast boss-say record failed device={dev.id}")
    if delivered:
        return JSONResponse({"ok": True, "delivered": True, "frames": frames})
    hint = {
        "offline": "设备不在线，请确认设备已开机并连上网络",
        "device_offline": "设备不在线，请确认设备已开机并连上网络",
        "ws_closed": "设备连接已断开，请确认设备已开机并连上网络",
        "unknown_device_404": "设备未注册或未激活",
        "bad_token": "内部服务异常（token）",
        "no_internal_token_configured": "系统未配置内部服务",
        "empty_text_or_mac": "内容为空或设备无标识",
        "exception": "服务异常，请稍后重试",
        "http_401": "内部服务鉴权失败",
        "http_404": "设备未注册",
    }.get(reason)
    return JSONResponse({"ok": False, "delivered": False,
                         "error": hint or f"设备暂未播出（{reason}）"}, status_code=400)

# ================= 直播间管理（2026-09-01 功能⑤，参考站 /rooms）=================
ROOM_PLATFORMS = {"douyin": "抖音", "kuaishou": "快手", "wechat": "视频号"}
_OPEN_PLATFORMS = {"douyin"}  # 快手/视频号「即将开放」，先做平台抽象层

def _room_platform_url(platform: str, room_number: str) -> str | None:
    """直播间外链：抖音 live.douyin.com/{房间号}；快手 live.kuaishou.com/u/{uid}；视频号暂无"""
    if platform == "douyin":
        return f"https://live.douyin.com/{room_number}"
    if platform == "kuaishou":
        return f"https://live.kuaishou.com/u/{room_number}"
    return None

def _room_validate(platform: str, room_name: str, room_number: str) -> str | None:
    """校验直播间表单；返回错误信息（None=通过）"""
    platform = (platform or "").strip().lower()
    room_name = (room_name or "").strip()
    room_number = (room_number or "").strip()
    if platform not in _OPEN_PLATFORMS:
        return f"平台「{ROOM_PLATFORMS.get(platform, platform)}」即将开放，当前仅支持抖音"
    if not room_name:
        return "请填写直播间名称"
    if len(room_name) > 30:
        return "直播间名称请控制在 30 字以内"
    if not room_number.isdigit() or not (4 <= len(room_number) <= 20):
        return "房间号需为 4~20 位纯数字"
    return None

@router.get("/rooms", response_class=HTMLResponse)
@customer_required
def rooms_page(request: Request, db: Session = Depends(get_db)):
    """直播间管理：多房间卡片列表 + 新增/编辑/删除"""
    me = current_customer(request)
    rooms = db.query(LiveRoom).filter_by(customer_id=me["id"]).order_by(LiveRoom.id.desc()).all()
    room_rows = []
    for r in rooms:
        room_rows.append({
            "id": r.id,
            "platform": r.platform,
            "platform_name": ROOM_PLATFORMS.get(r.platform, r.platform),
            "room_name": r.room_name,
            "room_number": r.room_number,
            "room_url": _room_platform_url(r.platform, r.room_number),
            "created_at": r.created_at,
        })

    return request.app.state.templates.TemplateResponse(
        request, "client/rooms.html",
        {"request": request, "me": me, "room_rows": room_rows,
         "platforms": ROOM_PLATFORMS},
    )

@router.post("/rooms/new")
@customer_required
def room_new(
    request: Request,
    platform: str = Form("douyin"),
    room_name: str = Form(...),
    room_number: str = Form(...),
    db: Session = Depends(get_db),
):
    me = current_customer(request)
    err = _room_validate(platform, room_name, room_number)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    dup = db.query(LiveRoom).filter_by(customer_id=me["id"], room_number=room_number).first()
    if dup:
        return JSONResponse({"ok": False, "error": f"房间号 {room_number} 已被直播间「{dup.room_name}」使用，请勿重复添加"},
                            status_code=400)
    dup_name = db.query(LiveRoom).filter_by(customer_id=me["id"], room_name=room_name.strip()).first()
    if dup_name:
        return JSONResponse({"ok": False, "error": f"直播间名称「{room_name.strip()}」已存在，请换个名称"},
                            status_code=400)
    r = LiveRoom(customer_id=me["id"], platform=platform.lower(),
                 room_name=room_name.strip(), room_number=room_number.strip())
    db.add(r)
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="room_new",
                    target=f"{r.room_name}({r.room_number})",
                    ip=request.client.host if request.client else None))
    db.commit()
    return JSONResponse({"ok": True, "id": r.id})

@router.post("/rooms/{rid}/update")
@customer_required
def room_update(
    request: Request, rid: int,
    platform: str = Form("douyin"),
    room_name: str = Form(...),
    room_number: str = Form(...),
    db: Session = Depends(get_db),
):
    me = current_customer(request)
    r = db.query(LiveRoom).filter_by(id=rid, customer_id=me["id"]).first()
    if not r:
        return JSONResponse({"ok": False, "error": "直播间不存在或无权操作"}, status_code=404)
    err = _room_validate(platform, room_name, room_number)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    dup = db.query(LiveRoom).filter_by(customer_id=me["id"], room_number=room_number)\
        .filter(LiveRoom.id != rid).first()
    if dup:
        return JSONResponse({"ok": False, "error": f"房间号 {room_number} 已被直播间「{dup.room_name}」使用"},
                            status_code=400)
    dup_name = db.query(LiveRoom).filter_by(customer_id=me["id"], room_name=room_name.strip())\
        .filter(LiveRoom.id != rid).first()
    if dup_name:
        return JSONResponse({"ok": False, "error": f"直播间名称「{room_name.strip()}」已存在，请换个名称"},
                            status_code=400)
    old_number = r.room_number
    r.platform = platform.lower()
    r.room_name = room_name.strip()
    r.room_number = room_number.strip()
    # 换房间不动设备配置：房间号变了 → 已关联设备的直播地址自动跟随
    if old_number != r.room_number:
        room_url = _room_platform_url(r.platform, r.room_number)
        for dev in db.query(Device).filter_by(room_ref_id=r.id).all():
            dev.live_url = room_url
            dev.live_room_id = r.room_number
            _log.info(f"room {r.id} number {old_number}->{r.room_number}: device {dev.device_id} url synced")
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="room_update",
                    target=f"{r.room_name}({r.room_number})",
                    ip=request.client.host if request.client else None))
    db.commit()
    if old_number != r.room_number:
        _notify_barrage_sync()
    return JSONResponse({"ok": True})

@router.post("/rooms/{rid}/delete")
@customer_required
def room_delete(request: Request, rid: int, db: Session = Depends(get_db)):
    me = current_customer(request)
    r = db.query(LiveRoom).filter_by(id=rid, customer_id=me["id"]).first()
    if not r:
        return JSONResponse({"ok": False, "error": "直播间不存在或无权操作"}, status_code=404)
    name, number = r.room_name, r.room_number
    # 清理设备上的房间引用（保留设备直播配置，客户仍可在直播助手手动使用）
    db.query(Device).filter_by(room_ref_id=r.id).update({Device.room_ref_id: None})
    db.delete(r)
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="room_delete",
                    target=f"{name}({number})",
                    ip=request.client.host if request.client else None))
    db.commit()
    return JSONResponse({"ok": True})

@router.get("/blacklist", response_class=HTMLResponse)
@customer_required
def blacklist_page(request: Request, db: Session = Depends(get_db)):
    # 2026-09-02：黑名单已并入 /client/settings 页面，原入口直接重定向
    return RedirectResponse("/client/settings?tab=bl", status_code=302)

@router.post("/blacklist/add")
@customer_required
def blacklist_add(request: Request, user_nick: str = Form(...),
                  user_id: str = Form(""), note: str = Form(""),
                  db: Session = Depends(get_db)):
    """添加黑名单：昵称必填（trim），平台用户ID可选；同客户同昵称去重"""
    me = current_customer(request)
    nick = (user_nick or "").strip()
    uid = (user_id or "").strip()
    note_txt = (note or "").strip()
    if not nick:
        return JSONResponse({"ok": False, "error": "昵称不能为空"}, status_code=400)
    if len(nick) > 64:
        return JSONResponse({"ok": False, "error": "昵称过长（≤64 字）"}, status_code=400)
    dup = (
        db.query(CustomerBlacklist)
        .filter_by(customer_id=me["id"], user_nick=nick)
        .first()
    )
    if dup:
        return JSONResponse({"ok": False, "error": f"「{nick}」已在黑名单中"}, status_code=400)
    b = CustomerBlacklist(customer_id=me["id"], user_nick=nick,
                          user_id=uid or None, note=note_txt[:128] or None)
    db.add(b)
    db.flush()
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="blacklist_add",
                    target=f"{nick}|user_id={uid or '-'}|note={note_txt[:50] or '-'}",
                    ip=request.client.host if request.client else None))
    db.commit()
    return JSONResponse({"ok": True, "id": b.id, "user_nick": nick})

@router.post("/blacklist/{bid}/delete")
@customer_required
def blacklist_delete(request: Request, bid: int, db: Session = Depends(get_db)):
    """删除黑名单条目（越权校验）"""
    me = current_customer(request)
    b = db.query(CustomerBlacklist).filter_by(id=bid).first()
    if not b or b.customer_id != me["id"]:
        return JSONResponse({"ok": False, "error": "条目不存在或无权操作"}, status_code=404)
    nick = b.user_nick
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="blacklist_delete",
                    target=nick, ip=request.client.host if request.client else None))
    db.delete(b)
    db.commit()
    return JSONResponse({"ok": True, "deleted": nick})

# ============================================================
# 微信提醒（功能⑨，2026-09-01）：pushplus 推送设置页
# 事件：bind 设备绑定 / onair 开播提醒 / expire 余额不足 / stream_error 推流异常
# ============================================================

@router.get("/notify", response_class=HTMLResponse)
@customer_required
def notify_page(request: Request, db: Session = Depends(get_db)):
    # 2026-09-02：微信提醒已并入 /client/settings 页面，原入口直接重定向
    return RedirectResponse("/client/settings?tab=nt", status_code=302)

@router.post("/notify/save")
@customer_required
async def notify_save(request: Request, db: Session = Depends(get_db)):
    """保存 token + 开关（JSON 接口）"""
    me = current_customer(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    token = (body.get("token") or "").strip()
    on_events = body.get("events") or []
    if not isinstance(on_events, list):
        on_events = []
    # 只保留合法事件，去重保序
    valid = []
    for ev in on_events:
        ev = str(ev).strip()
        if ev in pushplus.ALL_EVENTS and ev not in valid:
            valid.append(ev)
    c = db.query(Customer).filter_by(id=me["id"]).first()
    if not c:
        return JSONResponse({"ok": False, "error": "客户不存在"}, status_code=404)
    c.pushplus_token = token[:64] or None
    c.notify_flags = ",".join(valid)
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="notify_save",
                    target=f"token={'set' if token else 'cleared'} flags={','.join(valid) or '-'}",
                    ip=request.client.host if request.client else None))
    db.commit()
    return JSONResponse({"ok": True, "events": valid})

@router.post("/notify/test")
@customer_required
def notify_test(request: Request, db: Session = Depends(get_db)):
    """测试推送：用已保存的 token 发一条测试消息到微信"""
    me = current_customer(request)
    c = db.query(Customer).filter_by(id=me["id"]).first()
    if not c or not (c.pushplus_token or "").strip():
        return JSONResponse({"ok": False, "error": "请先填写并保存 pushplus token"}, status_code=400)
    ok = pushplus.send(c.pushplus_token.strip(), "测试消息",
                       "如果你收到这条消息，说明微信提醒配置成功。")
    return JSONResponse({"ok": ok, "sent": ok,
                         "error": None if ok else "推送失败（token 无效或网络异常）"})

# ============================================================
# 数据中心（2026-09-01 功能⑦）：指标卡 + 实时监控 + 直播记录筛选 + CSV 导出
# ============================================================

def _dc_session_query(db: Session, customer_id: int, device_id: int | None = None,
                      days: int = 0):
    """数据中心公共查询：该客户（可限定设备/时间）的 LiveDialogSession 查询对象"""
    q = db.query(LiveDialogSession).filter(LiveDialogSession.customer_id == customer_id)
    if device_id:
        q = q.filter(LiveDialogSession.device_id == device_id)
    if days and days > 0:
        since = datetime.utcnow() - timedelta(days=days)
        q = q.filter(LiveDialogSession.started_at >= since)
    return q

def _dc_summary(db: Session, customer_id: int, device_id: int | None = None):
    """指标卡：今日/总场次、时长（秒）+ 实时监控列表"""
    now = datetime.utcnow()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    q_all = _dc_session_query(db, customer_id, device_id, days=0)
    q_today = _dc_session_query(db, customer_id, device_id, days=0).filter(
        LiveDialogSession.started_at >= today_start)

    def _stats(q):
        rows = q.with_entities(
            LiveDialogSession.started_at, LiveDialogSession.closed_at).all()
        cnt = len(rows)
        seconds = 0
        for started, closed in rows:
            end = closed or now
            if end > started:
                seconds += (end - started).total_seconds()
        return cnt, int(seconds)

    today_cnt, today_sec = _stats(q_today)
    total_cnt, total_sec = _stats(q_all)

    # 实时监控：有未关闭直播会话的设备（join Device 拿 room_id / 设备标识）
    live_rows = (
        db.query(LiveDialogSession, Device)
        .join(Device, Device.id == LiveDialogSession.device_id)
        .filter(LiveDialogSession.customer_id == customer_id,
                LiveDialogSession.closed_at.is_(None))
        .order_by(LiveDialogSession.started_at.desc())
        .limit(20)
        .all()
    )
    if device_id:
        live_rows = [x for x in live_rows if x[0].device_id == device_id]
    monitoring = []
    for s, d in live_rows:
        elapsed = int((now - s.started_at).total_seconds()) if now > s.started_at else 0
        monitoring.append({
            "device_id": d.device_id, "room_id": s.room_id,
            "started_at": s.started_at.isoformat() if s.started_at else "",
            "elapsed_sec": elapsed,
            "barrage_count": s.barrage_count or 0,
            "reply_count": s.reply_count or 0,
        })
    return {
        "today_count": today_cnt, "today_seconds": today_sec,
        "total_count": total_cnt, "total_seconds": total_sec,
        "monitoring": monitoring,
    }

def _dc_fmt_duration(seconds: int) -> str:
    h, rem = divmod(int(seconds or 0), 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}小时{m}分"
    if m:
        return f"{m}分{s}秒"
    return f"{s}秒"

@router.get("/data-center", response_class=HTMLResponse)
@customer_required
def data_center_page(request: Request, device_id: int | None = None,
                     days: int = 7, db: Session = Depends(get_db)):
    """数据中心：指标卡 + 实时监控 + 直播记录 + 筛选导出"""
    me = current_customer(request)
    devices = db.query(Device).filter_by(customer_id=me["id"]).order_by(Device.id.asc()).all()
    if device_id:
        dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
        if not dev:
            device_id = None  # 越权/失效设备回落全部
    if days not in (1, 7, 30, 0):
        days = 7

    summary = _dc_summary(db, me["id"], device_id)
    dev_map = {d.id: d for d in devices}

    # 直播记录（当前筛选，倒序 50 条）
    sessions = (
        _dc_session_query(db, me["id"], device_id, days)
        .order_by(desc(LiveDialogSession.id)).limit(50).all()
    )
    session_rows = [{
        "id": s.id,
        "device": dev_map[s.device_id].device_id if s.device_id in dev_map else f"#{s.device_id}",
        "room_id": s.room_id,
        "started_at": s.started_at,
        "closed_at": s.closed_at,
        "duration_sec": int((s.closed_at or datetime.utcnow()).timestamp()
                            - s.started_at.timestamp()) if s.started_at else 0,
        "barrage_count": s.barrage_count or 0,
        "reply_count": s.reply_count or 0,
    } for s in sessions]

    return request.app.state.templates.TemplateResponse(
        request, "client/data_center.html",
        {"request": request, "me": me, "devices": devices,
         "device_id": device_id, "days": days,
         "summary": summary, "fmt_duration": _dc_fmt_duration,
         "session_rows": session_rows},
    )

@router.get("/data-center/summary")
@customer_required
def data_center_summary(request: Request, device_id: int | None = None,
                        db: Session = Depends(get_db)):
    """30s 自动刷新用：指标卡 + 实时监控 JSON"""
    me = current_customer(request)
    summary = _dc_summary(db, me["id"], device_id)
    summary["today_duration_text"] = _dc_fmt_duration(summary["today_seconds"])
    summary["total_duration_text"] = _dc_fmt_duration(summary["total_seconds"])
    for m in summary["monitoring"]:
        m["elapsed_text"] = _dc_fmt_duration(m["elapsed_sec"])
    return JSONResponse(summary)

def _csv_response(filename: str, header: list[str], rows: list[list]):
    buf = io.StringIO()
    # utf-8-sig BOM：Excel 打开中文不乱码
    body = "\ufeff"
    writer = csv.writer(buf)
    writer.writerow(header)
    writer.writerows(rows)
    body += buf.getvalue()
    return StreamingResponse(
        iter([body.encode("utf-8")]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

@router.post("/data-center/export")
@customer_required
def data_center_export(request: Request, device_id: int | None = Form(None),
                       days: int = Form(7), db: Session = Depends(get_db)):
    """导出直播记录 CSV（当前筛选）"""
    me = current_customer(request)
    if device_id:
        dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
        if not dev:
            return JSONResponse({"ok": False, "error": "设备不存在"}, status_code=400)
    if days not in (1, 7, 30, 0):
        days = 7
    dev_map = {d.id: d.device_id for d in db.query(Device).filter_by(customer_id=me["id"]).all()}
    sessions = (
        _dc_session_query(db, me["id"], device_id, days)
        .order_by(desc(LiveDialogSession.id)).all()
    )
    rows = []
    for s in sessions:
        dur = 0
        if s.started_at:
            end = s.closed_at or datetime.utcnow()
            dur = int(max(0, (end - s.started_at).total_seconds()))
        rows.append([
            s.id, dev_map.get(s.device_id, f"#{s.device_id}"), s.room_id,
            s.started_at.strftime("%Y-%m-%d %H:%M:%S") if s.started_at else "",
            s.closed_at.strftime("%Y-%m-%d %H:%M:%S") if s.closed_at else "",
            _dc_fmt_duration(dur),
            s.barrage_count or 0, s.reply_count or 0,
            (s.total_prompt_tokens or 0) + (s.total_completion_tokens or 0),
        ])
    fname = f"fanyue_sessions_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return _csv_response(
        fname,
        ["会话ID", "设备", "房间号", "开始时间", "结束时间", "时长", "弹幕数", "AI回复数", "Tokens"],
        rows,
    )

@router.post("/data-center/export-messages")
@customer_required
def data_center_export_messages(request: Request, device_id: int | None = Form(None),
                                days: int = Form(7), db: Session = Depends(get_db)):
    """导出消息明细 CSV（弹幕/AI 回复/礼物等，当前筛选）"""
    me = current_customer(request)
    if device_id:
        dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
        if not dev:
            return JSONResponse({"ok": False, "error": "设备不存在"}, status_code=400)
    if days not in (1, 7, 30, 0):
        days = 7
    sess_ids = [s.id for s in _dc_session_query(db, me["id"], device_id, days).all()]
    dev_map = {d.id: d.device_id for d in db.query(Device).filter_by(customer_id=me["id"]).all()}
    msgs = []
    if sess_ids:
        msgs = (
            db.query(LiveDialogMessage, LiveDialogSession)
            .join(LiveDialogSession, LiveDialogSession.id == LiveDialogMessage.session_id)
            .filter(LiveDialogMessage.session_id.in_(sess_ids))
            .order_by(LiveDialogMessage.id.asc()).all()
        )
    TYPE_LABEL = {"barrage": "弹幕", "reply": "AI回复", "gift": "礼物", "follow": "关注", "system": "系统"}
    rows = []
    for m, s in msgs:
        rows.append([
            m.created_at.strftime("%Y-%m-%d %H:%M:%S") if m.created_at else "",
            dev_map.get(s.device_id, f"#{s.device_id}"), s.room_id,
            TYPE_LABEL.get(m.msg_type, m.msg_type), m.direction,
            m.user_nick or "", m.content, m.gift_count if m.gift_count else "",
            m.error or "",
        ])
    fname = f"fanyue_messages_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return _csv_response(
        fname,
        ["时间", "设备", "房间号", "类型", "方向", "昵称", "内容", "礼物数", "错误"],
        rows,
    )

# 直播记录：按场查看直播消息流明细（av87：承接原"实时对话/实力对话"能力）
_MSG_TYPE_META = {
    # (label, emoji/icon, 头像底色) —— 渲染风格与开播台消息流保持一致
    "director": ("主播", "🎙️", "#ffe6da"), "system": ("系统", "📢", "#eef2ff"),
    "gift": ("礼物", "🎁", "#fff6e5"), "enter": ("进入", "👋", "#e7eefb"),
    "follow": ("关注", "⭐", "#e7f6ef"), "reply": ("AI回复", "🤖", "#e7f6ef"),
    "like": ("点赞", "❤️", "#fbe7f6"), "error": ("异常", "⚠️", "#fdecec"),
    "barrage": ("弹幕", "💬", "#eef1f5"),
}

@router.get("/data-center/session/{sid}", response_class=HTMLResponse)
@customer_required
def data_center_session_detail(request: Request, sid: int,
                               db: Session = Depends(get_db)):
    """某场直播（LiveDialogSession）的消息流明细，逐条回放弹幕/AI回复/礼物等"""
    me = current_customer(request)
    sess = db.query(LiveDialogSession).filter_by(
        id=sid, customer_id=me["id"]).first()
    if not sess:
        # 越权/不存在 → 回到数据中心列表
        return RedirectResponse("/client/data-center", status_code=302)
    dev = db.query(Device).filter_by(id=sess.device_id).first()
    msgs = (db.query(LiveDialogMessage)
            .filter(LiveDialogMessage.session_id == sess.id)
            .order_by(LiveDialogMessage.id.asc()).all())
    # 时长展示（未结束按当前时刻）
    end_dt = sess.closed_at or datetime.utcnow()
    dur_sec = int(max(0, (end_dt - sess.started_at).total_seconds())) if sess.started_at else 0
    return request.app.state.templates.TemplateResponse(
        request, "client/data_center_session.html",
        {"request": request, "me": me, "sess": sess, "dev": dev,
         "msgs": msgs, "type_meta": _MSG_TYPE_META,
         "dur_text": _dc_fmt_duration(dur_sec)},
    )

# ============================================================
# 话术库（2026-08-29 从管理员后台迁移到客户中心）
# 一个商品挂 N 条话术；启用的话术直播时注入该客户设备的弹幕 AI
# ============================================================

def _script_groups(db: Session, customer_id: int):
    """按商品分组返回该客户的话术"""
    items = (
        db.query(ScriptItem)
        .filter(ScriptItem.customer_id == customer_id)
        .order_by(ScriptItem.product_name.asc(), ScriptItem.sort_order.asc(), ScriptItem.id.asc())
        .all()
    )
    groups: dict[str, list] = {}
    for s in items:
        groups.setdefault(s.product_name, []).append(s)
    product_groups = [
        {"product": p, "rows": its, "enabled_count": sum(1 for x in its if x.enabled)}
        for p, its in groups.items()
    ]
    return product_groups, len(items)

@router.get("/scripts", response_class=HTMLResponse)
@customer_required
def scripts_page(request: Request, db: Session = Depends(get_db)):
    # 2026-09-01：直播话术配置已升级为三步向导（/client/speech-config）
    # 老 /client/scripts 入口重定向到新页面，保留话术库管理子页（专家模式）
    return RedirectResponse("/client/speech-config", status_code=302)

@router.post("/scripts/new")
@customer_required
def scripts_new(request: Request,
                product_name: str = Form(...),
                title: str = Form(...),
                content: str = Form(...),
                enabled: str = Form("on"),
                sort_order: int = Form(0),
                db: Session = Depends(get_db)):
    me = current_customer(request)
    s = ScriptItem(
        customer_id=me["id"],
        product_name=product_name.strip(),
        title=title.strip(),
        content=content.strip(),
        type="fixed",  # av80：客户话术库手写=成品话术，逐条直读
        enabled=(enabled == "on"),
        sort_order=sort_order,
    )
    db.add(s)
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="script_new",
                    target=f"{s.product_name}/{s.title}",
                    ip=request.client.host if request.client else None))
    db.commit()
    return RedirectResponse("/client/scripts", status_code=302)

@router.post("/scripts/group-toggle")
@customer_required
def scripts_group_toggle(request: Request,
                         product_name: str = Form(...),
                         enabled: str = Form("on"),
                         db: Session = Depends(get_db)):
    """多选：一键启用/停用一个商品下的全部话术（仅限本人）

    注意：本路由必须注册在 /scripts/{sid} 之前，
    否则 POST /scripts/group-toggle 会先命中 int 参数路由而 422。
    """
    me = current_customer(request)
    n = db.query(ScriptItem).filter(
        ScriptItem.product_name == product_name,
        ScriptItem.customer_id == me["id"],
    ).update({ScriptItem.enabled: (enabled == "on")}, synchronize_session=False)
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="script_group_toggle",
                    target=product_name, detail=f"en={enabled} n={n}",
                    ip=request.client.host if request.client else None))
    db.commit()
    return RedirectResponse("/client/scripts", status_code=302)

# ---------- AI 一键生成话术（2026-09-01，参考站「话术配置/一键生成」）----------

def _parse_script_json(text: str) -> list[dict]:
    """清洗 LLM 输出的 JSON 数组 [{"title":..,"content":..}, ...]；解析失败返回 []"""
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*", "", t).strip()   # 去掉 ```json 包裹
    t = re.sub(r"\s*```$", "", t).strip()
    s, e = t.find("["), t.rfind("]")                 # 只保留第一个 [ 到最后一个 ]
    if s >= 0 and e > s:
        t = t[s:e + 1]
    try:
        data = json.loads(t)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    out: list[dict] = []
    for it in data:
        if isinstance(it, dict) and it.get("title") and it.get("content"):
            out.append({
                "title": str(it["title"]).strip()[:128],
                "content": str(it["content"]).strip(),
            })
    return out

@router.post("/scripts/ai-generate")
@customer_required
def scripts_ai_generate(request: Request,
                        product_name: str = Form(...),
                        selling_points: str = Form(""),
                        count: int = Form(5),
                        db: Session = Depends(get_db)):
    """一键生成话术：商品信息 → LLM 自动写 N 条话术并入库启用

    - 复用客户设备的 LLM（call_llm 自动扣算力、写订单）
    - LLM 输出 JSON 数组，清洗后批量写入 ScriptItem（同商品名下追加）
    - 注意：必须注册在 /scripts/{sid} 之前，否则 "ai-generate" 会被 int 路由 422
    """
    me = current_customer(request)
    pn = product_name.strip()
    if not pn:
        return JSONResponse({"ok": False, "error": "请填写商品名称"}, status_code=400)
    count = max(1, min(count or 5, 10))

    dev = db.query(Device).filter_by(customer_id=me["id"]).order_by(Device.id.asc()).first()
    if not dev:
        return JSONResponse({"ok": False, "error": "请先绑定设备再生成话术"}, status_code=400)

    system_prompt = (
        "你是资深电商直播带货话术专家。根据用户提供的商品信息创作直播间口播话术。要求：\n"
        "1. 口语化、自然、有感染力，像真人主播在说话，不要书面语\n"
        "2. 覆盖开场白、核心卖点讲解、互动答疑、促单逼单等场景，各条互不重复\n"
        "3. 每条话术 60~150 字\n"
        "4. 严禁使用《广告法》极限词（如：最、第一、绝对、国家级、顶级等）\n"
        "5. 只输出 JSON 数组，不要输出任何其他文字或解释。格式："
        '[{"title":"开场白","content":"..."},{"title":"核心卖点","content":"..."}]'
    )
    user_prompt = f"商品名称：{pn}\n"
    if selling_points.strip():
        user_prompt += f"卖点描述：{selling_points.strip()}\n"
    user_prompt += f"请生成 {count} 条话术。"

    try:
        res = call_llm(db, me["id"], dev.id, user_prompt, system_prompt=system_prompt)
    except InsufficientBalance:
        return JSONResponse({"ok": False, "error": "余额不足，请先充值"}, status_code=400)
    except Exception as e:
        _log.warning(f"ai-generate llm fail customer={me['id']} err={e}")
        return JSONResponse({"ok": False, "error": "生成失败，请稍后重试"}, status_code=502)

    text = (res.text or "").strip()
    if res.used_mock or text.startswith("[mock"):
        return JSONResponse({"ok": False, "error": "当前无可用大模型，暂不能生成，请联系客服"}, status_code=400)
    if text.startswith("[LLM 异常"):
        return JSONResponse({"ok": False, "error": "大模型调用异常，请稍后重试"}, status_code=502)

    items = _parse_script_json(text)
    if not items:
        _log.warning(f"ai-generate bad json customer={me['id']} product={pn!r} raw={text[:200]}")
        return JSONResponse({"ok": False, "error": "生成内容格式异常，请重试一次"}, status_code=502)

    # 合规红线过滤（2026-09-01）：命中违规词的条目不入库
    from app.services import compliance
    clean_items, blocked = [], []
    for it in items:
        if compliance.has_violation(it["content"]):
            blocked.append(it["title"])
        else:
            clean_items.append(it)
    if not clean_items:
        return JSONResponse({"ok": False, "error": "生成的话术全部含违规表述（如极限词），请换一种描述重新生成"},
                            status_code=400)

    for i, it in enumerate(clean_items):
        db.add(ScriptItem(customer_id=me["id"], product_name=pn[:128],
                          title=it["title"], content=it["content"],
                          type="fixed",  # av80：话术库 AI 生成=完整成品话术，直读
                          enabled=True, sort_order=i))
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="script_ai_generate",
                    target=pn, detail=f"n={len(clean_items)} blocked={len(blocked)} cost={res.amount_cents} model={res.model_name}",
                    ip=request.client.host if request.client else None))
    db.commit()
    return JSONResponse({"ok": True, "created": len(clean_items), "items": clean_items,
                         "cost_cents": res.amount_cents, "blocked": len(blocked)})

@router.post("/scripts/{sid}")
@customer_required
def scripts_update(sid: int, request: Request,
                   product_name: str = Form(...),
                   title: str = Form(...),
                   content: str = Form(...),
                   enabled: str = Form("off"),
                   sort_order: int = Form(0),
                   db: Session = Depends(get_db)):
    me = current_customer(request)
    s = db.query(ScriptItem).filter_by(id=sid, customer_id=me["id"]).first()
    if not s:
        raise HTTPException(404, "script not found")
    s.product_name = product_name.strip()
    s.title = title.strip()
    s.content = content.strip()
    s.enabled = (enabled == "on")
    s.sort_order = sort_order
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="script_update",
                    target=f"{s.product_name}/{s.title} en={s.enabled}",
                    ip=request.client.host if request.client else None))
    db.commit()
    return RedirectResponse("/client/scripts", status_code=302)

@router.post("/scripts/{sid}/toggle")
@customer_required
def scripts_toggle(sid: int, request: Request, db: Session = Depends(get_db)):
    """单选启用/停用一条话术（直播时只注入 enabled=True 的）"""
    me = current_customer(request)
    s = db.query(ScriptItem).filter_by(id=sid, customer_id=me["id"]).first()
    if not s:
        raise HTTPException(404, "script not found")
    s.enabled = not s.enabled
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="script_toggle",
                    target=f"{s.product_name}/{s.title} en={s.enabled}",
                    ip=request.client.host if request.client else None))
    db.commit()
    return RedirectResponse("/client/scripts", status_code=302)

@router.post("/scripts/{sid}/delete")
@customer_required
def scripts_delete(sid: int, request: Request, db: Session = Depends(get_db)):
    me = current_customer(request)
    s = db.query(ScriptItem).filter_by(id=sid, customer_id=me["id"]).first()
    if not s:
        raise HTTPException(404, "script not found")
    name = f"{s.product_name}/{s.title}"
    db.delete(s)
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="script_delete",
                    target=name, ip=request.client.host if request.client else None))
    db.commit()
    return RedirectResponse("/client/scripts", status_code=302)

# ============================================================
# AI 角色页已下线（2026-09-07）：原 GET/POST /role 及 /persona/* /rule/*
#   /role-product/* /role/carousel /role/sales-mode /role/voice 路由整体移除，
#   人设改由直播话术配置 SpeechConfig.persona_prompt 承载。
#   下方 /role-preview 音色试听被 speech-config 复用，保留。
# ============================================================

@router.get("/role-preview")
@customer_required
async def role_preview(request: Request, role: str = "", voice: str = ""):
    """点「试听」：按角色/音色合成一句话，返回 audio/mpeg（不落库）。

    走当前启用的 TTS provider（豆包启用则试听豆包音色，真实反映设备效果）。
    传 voice 时按目录音色合成；传 role 时按角色当前 provider 映射音色。
    """
    from fastapi.responses import Response
    from app.db import SessionLocal
    from app.services.role_prompts import ROLE_PROMPTS
    from app.services.tts import pick_tts_provider, synthesize_text
    from app.services.tts_voices import (
        map_role_voice, voice_display_name, validate_voice,
    )
    role = (role or "").strip()
    voice = (voice or "").strip()

    with SessionLocal() as db:
        prov = pick_tts_provider(db)
        kind = (prov.provider_kind if prov else None) or "edge_tts"
        lang = "普通话"
        spk: str | None = None
        vname = ""

        if voice:
            # ---- 音色试听：必须在当前 provider 目录内 ----
            if not validate_voice(kind, voice):
                return Response(status_code=400)
            spk = voice
            vname = voice_display_name(kind, voice)
            # 英文音色（en_ 前缀）念不了纯中文：豆包 2.0 会静默返回 0 字节
            lang = "English" if voice.startswith("en_") else "普通话"
        else:
            # ---- 角色试听：按角色在当前 provider 下的映射音色 ----
            meta = ROLE_PROMPTS.get(role)
            if not meta:
                return Response(status_code=400)
            lang = meta.get("language", "普通话")
            spk = map_role_voice(role, kind)
            vname = role

        if lang == "粤语":
            text = "你好呀，欢迎来到直播间，慢慢睇，中意就话我知！"
        elif lang == "English":
            text = "Hi there, welcome to the live room! Feel free to ask me anything."
        elif vname:
            text = f"你好呀，我是{vname}，欢迎来到直播间，有任何问题都可以问我哦。"
        else:
            text = "你好呀，欢迎来到直播间，有任何问题都可以问我哦。"

        try:
            audio, _fmt = await synthesize_text(text, db=db, voice=spk)
            # 豆包偶发 200 但 0 字节（无错误码）：英文音色配中文文本必现，换英文语重试
            if not audio:
                audio, _fmt = await synthesize_text(
                    "Hi there, welcome to the live room! Feel free to ask me anything.",
                    db=db, voice=spk)
        except Exception:
            try:
                audio, _fmt = await synthesize_text(
                    "Hi there, welcome to the live room! Feel free to ask me anything.",
                    db=db, voice=spk)
            except Exception:
                return Response(status_code=503)
    return Response(content=audio, media_type="audio/mpeg") if audio else Response(status_code=503)

# ============================================================
# 抖音弹幕列表（2026-09-04 需求20：直播助手已下线，弹幕历史并入数据中心回看）
# 2026-09-07 av87：客户侧"历史对话"(dialog_session/dialog_message) 已删除，
# 保留底层表与 admin 排查页、xiaozhi 语音对话写入；直播消息流改由数据中心按场查看。
# ============================================================

_VOICEPRINT_ALLOWED = {".wav", ".mp3", ".m4a", ".ogg", ".webm"}
_VOICEPRINT_DIR = BASE_DIR / "data" / "voiceprints"

@router.get("/voiceprint", response_class=HTMLResponse)
@customer_required
def voiceprint_page(request: Request, db: Session = Depends(get_db)):
    # 2026-09-02：声纹已并入 /client/settings 页面，原入口直接重定向
    return RedirectResponse("/client/settings?tab=vp", status_code=302)

@router.post("/voiceprint")
@customer_required
def voiceprint_upload(
    request: Request,
    label: str = Form("老板"),
    device_id: int = Form(0),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    me = current_customer(request)
    label = (label or "老板").strip()[:64]
    if not file or not file.filename:
        return RedirectResponse("/client/voiceprint?error=nofile", status_code=302)
    ext = Path(file.filename).suffix.lower()
    if ext not in _VOICEPRINT_ALLOWED:
        return RedirectResponse("/client/voiceprint?error=type", status_code=302)
    # 落盘
    _VOICEPRINT_DIR.mkdir(parents=True, exist_ok=True)
    fname = f"vp_{me['id']}_{int(datetime.now().timestamp())}{ext}"
    fpath = _VOICEPRINT_DIR / fname
    with fpath.open("wb") as f:
        f.write(file.file.read())
    # 设备归属（可选）
    dev_id = device_id or None
    if dev_id:
        okdev = db.query(Device).filter_by(id=dev_id, customer_id=me["id"]).first()
        if not okdev:
            dev_id = None
    sample = VoiceprintSample(
        customer_id=me["id"],
        device_id=dev_id,
        label=label,
        file_path=f"data/voiceprints/{fname}",
        file_size=fpath.stat().st_size,
        mime_type=file.content_type or "audio/wav",
        note=f"来源:{file.filename}",
    )
    db.add(sample)
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="voiceprint_upload",
                    target=f"label={label}", ip=request.client.host if request.client else None))
    db.commit()
    return RedirectResponse("/client/voiceprint?ok=1", status_code=302)

@router.post("/voiceprint/{sid}/delete")
@customer_required
def voiceprint_delete(request: Request, sid: int, db: Session = Depends(get_db)):
    me = current_customer(request)
    s = db.query(VoiceprintSample).filter_by(id=sid, customer_id=me["id"]).first()
    if s:
        s.status = "deleted"
        db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="voiceprint_delete",
                        target=f"vp={s.id}", ip=request.client.host if request.client else None))
        db.commit()
    return RedirectResponse("/client/voiceprint?deleted=1", status_code=302)

# ============================================================
# 模型选择（2026-08-30 新增，需求13）
# ============================================================
# 客户每台设备可自选 LLMProvider/Model、STTProvider/Model、TTSProvider
# 优先级：设备自选 > admin 按 priority 选路
# ============================================================

# TTS provider 一旦切换，原 device.tts_voice 可能不兼容——保存时自动清空并提示

@router.get("/models", response_class=HTMLResponse)
@customer_required
def client_models_page(request: Request, db: Session = Depends(get_db)):
    """客户模型选择页：每台设备一行，4 个下拉"""
    me = current_customer(request)
    cur = me["id"]
    devices = db.query(Device).filter_by(customer_id=cur).order_by(Device.id.asc()).all()
    # 全部 enabled provider（前端按 device_id 取该设备的）
    llm_providers = db.query(LLMProvider).filter(
        LLMProvider.enabled == True  # noqa: E712
    ).order_by(LLMProvider.priority.asc(), LLMProvider.id.asc()).all()
    stt_providers = db.query(STTProvider).filter(
        STTProvider.enabled == True  # noqa: E712
    ).order_by(STTProvider.priority.asc(), STTProvider.id.asc()).all()
    tts_providers = db.query(TTSProvider).filter(
        TTSProvider.enabled == True  # noqa: E712
    ).order_by(TTSProvider.priority.asc(), TTSProvider.id.asc()).all()
    # LLMProvider 可能较多 model（admin 端有「拉取模型」），但当前没有存 model 列表；
    # 让客户能直接手填 model 名（前端提供 text input 兜底）
    return request.app.state.templates.TemplateResponse(
        request, "client/models.html",
        {"request": request, "me": me,
         "devices": devices,
         "llm_providers": llm_providers,
         "stt_providers": stt_providers,
         "tts_providers": tts_providers},
    )

@router.post("/models/save")
@customer_required
async def client_models_save(request: Request, db: Session = Depends(get_db)):
    """保存设备模型自选（表单提交，每行一个设备）"""
    me = current_customer(request)
    cur = me["id"]
    form = await request.form()
    # 收集所有 device_id
    device_ids = set()
    for k in form.keys():
        if k.startswith("llm_provider_"):
            try:
                device_ids.add(int(k.rsplit("_", 1)[-1]))
            except Exception:
                pass

    saved = 0
    cleared_voice = 0
    for did in device_ids:
        dev = db.query(Device).filter_by(id=did, customer_id=cur).first()
        if not dev:
            continue
        # 1) LLM
        old_pid = dev.llm_provider_id
        llm_pid = (form.get(f"llm_provider_{did}") or "").strip()
        if llm_pid == "" or llm_pid == "__auto__":
            dev.llm_provider_id = None
            dev.llm_model = None
        else:
            try:
                pid = int(llm_pid)
                if db.query(LLMProvider).filter_by(id=pid, enabled=True).first():
                    dev.llm_provider_id = pid
                    new_model = (form.get(f"llm_model_{did}") or "").strip() or None
                    dev.llm_model = new_model
            except Exception:
                pass
        # 2) STT
        stt_pid = (form.get(f"stt_provider_{did}") or "").strip()
        if stt_pid == "" or stt_pid == "__auto__":
            dev.stt_provider_id = None
            dev.stt_model = None
        else:
            try:
                pid = int(stt_pid)
                if db.query(STTProvider).filter_by(id=pid, enabled=True).first():
                    dev.stt_provider_id = pid
                    new_model = (form.get(f"stt_model_{did}") or "").strip() or None
                    dev.stt_model = new_model
            except Exception:
                pass
        # 3) TTS — 切 provider 时清 tts_voice（避免不兼容）
        # 2026-09-26 修复（任务511，异常②根因之一）：
        #   原逻辑 `if dev.tts_provider_id is not None:` 才有机会清 tts_voice。
        #   而 device 9 的 tts_provider_id 恰为 None（走"跟随系统/auto"），
        #   于是「有残留音色 + provider_id 为空」这个组合永远清不掉 —— 漏洞。
        #   改为：只要 provider 归零（或切换），就清 tts_voice，不再看 provider_id 是否为 None。
        tts_pid = (form.get(f"tts_provider_{did}") or "").strip()
        if tts_pid == "" or tts_pid == "__auto__":
            if dev.tts_voice:
                dev.tts_voice = None
                cleared_voice += 1
            dev.tts_provider_id = None
        else:
            try:
                pid = int(tts_pid)
                if db.query(TTSProvider).filter_by(id=pid, enabled=True).first():
                    if dev.tts_provider_id != pid and dev.tts_voice:
                        # provider 切换了，原 voice 不一定兼容
                        dev.tts_voice = None
                        cleared_voice += 1
                    dev.tts_provider_id = pid
            except Exception:
                pass
        dev.updated_at = datetime.utcnow()
        saved += 1

    if saved:
        db.add(AuditLog(
            actor_type="customer", actor_id=cur, action="device_models_update",
            target=f"count={saved}", detail=f"cleared_voice={cleared_voice}",
            ip=request.client.host if request.client else None,
        ))
    db.commit()
    if cleared_voice:
        return RedirectResponse("/client/models?saved=1&cleared_voice=" + str(cleared_voice),
                                status_code=302)
    return RedirectResponse("/client/models?saved=1", status_code=302)

# ============================================================
# 设置中心（2026-09-02）：声纹识别 / 黑名单 / 微信提醒 三个 tab 合一
# - 三个原路由（/client/voiceprint, /client/blacklist, /client/notify）的 API 全部保留
# - 页面层只做聚合，提交仍然走老接口
# ============================================================

@router.get("/settings", response_class=HTMLResponse)
@customer_required
def settings_page(request: Request, db: Session = Depends(get_db)):
    """设置中心：声纹 + 黑名单 + 微信提醒 三合一"""
    me = current_customer(request)

    # 1) 声纹
    samples = db.query(VoiceprintSample).filter_by(customer_id=me["id"]) \
        .order_by(desc(VoiceprintSample.id)).all()
    devices = db.query(Device).filter_by(customer_id=me["id"]).all()

    # 2) 黑名单
    bl_rows = (
        db.query(CustomerBlacklist)
        .filter_by(customer_id=me["id"])
        .order_by(CustomerBlacklist.id.desc())
        .all()
    )
    bl_items = [
        {
            "id": b.id, "user_nick": b.user_nick, "user_id": b.user_id or "",
            "note": b.note or "", "created_at": b.created_at,
        }
        for b in bl_rows
    ]

    # 3) 微信提醒
    c = db.query(Customer).filter_by(id=me["id"]).first()
    nt_token = (c.pushplus_token or "").strip() if c else ""
    nt_flags = set(pushplus.parse_flags(c.notify_flags)) if c else set()
    nt_events = [
        {
            "key": ev, "name": pushplus.ALL_EVENTS[ev],
            "desc": pushplus.EVENT_DESC[ev], "on": ev in nt_flags,
        }
        for ev in pushplus.ALL_EVENTS
    ]

    return request.app.state.templates.TemplateResponse(
        request, "client/settings.html",
        {
            "request": request, "me": me,
            "samples": samples, "devices": devices,
            "bl_items": bl_items,
            "nt_token": nt_token, "nt_has_token": bool(nt_token),
            "nt_events": nt_events,
        },
    )

# ============================================================
# 账户与安全（2026-09-07 新增，av90）
# 侧栏独立菜单项直达：GET /client/account 展示页
# POST /client/account/password 修改登录密码
# ============================================================

@router.get("/account", response_class=HTMLResponse)
@customer_required
def account_page(request: Request, db: Session = Depends(get_db)):
    """账户与安全页：展示登录手机号/昵称 + 修改登录密码表单"""
    me = current_customer(request)
    c: Customer | None = db.query(Customer).filter_by(id=me["id"]).first()
    phone = c.phone if c else me.get("phone", "")
    nickname = c.nickname if c else ""
    email = c.email if c else ""
    return request.app.state.templates.TemplateResponse(
        request, "client/account.html",
        {
            "request": request, "me": me,
            "phone": phone, "nickname": nickname, "email": email,
            "ok": request.query_params.get("ok") == "1",
        },
    )

@router.post("/account/password")
@customer_required
def account_change_password(
    request: Request,
    old_password: str = Form(...),
    new_password: str = Form(...),
    new_password2: str = Form(...),
    db: Session = Depends(get_db),
):
    """修改登录密码：校验原密码 → 校验两次一致/长度 → 更新 hash → 记审计 → 跳回"""
    me = current_customer(request)
    c: Customer | None = db.query(Customer).filter_by(id=me["id"]).first()
    phone = c.phone if c else me.get("phone", "")
    nickname = c.nickname if c else ""
    email = c.email if c else ""

    def _error(msg: str):
        return request.app.state.templates.TemplateResponse(
            request, "client/account.html",
            {
                "request": request, "me": me,
                "phone": phone, "nickname": nickname, "email": email,
                "ok": False, "error": msg,
            },
            status_code=400,
        )

    if not c or not c.password_hash or not verify_password(old_password, c.password_hash):
        return _error("原密码不正确，请重新输入")
    if new_password != new_password2:
        return _error("两次输入的新密码不一致")
    if len(new_password) < 6:
        return _error("新密码至少 6 位")

    c.password_hash = hash_password(new_password)
    db.add(AuditLog(actor_type="customer", actor_id=c.id, action="customer_change_password",
                    ip=request.client.host if request.client else None))
    db.commit()
    _log.info(f"customer change password ok: customer_id={c.id}")
    return RedirectResponse("/client/account?ok=1", status_code=302)

# ============================================================
# 客户中心公开更新日志页（2026-08-30 新增，需求12）
# ============================================================

# ============================================================
# 客户中心「最近更新」页 —— 需求28（2026-09-16）**已下线**
# ------------------------------------------------------------
# 原 @router.get("/changelog") 客户视角更新日志页已删除（连首页卡片一起摘掉）。
# 原因：用户要求客户中心后台去掉「最近更新」功能，改由「系统公告」（Announcement）
#      承担面向客户的信息触达。`client/changelog.html` 模板保留为孤儿文件以备回滚。
# ⚠️ admin 侧 `/cyw800/changelog`（更新日志管理）仍保留，供内部版本记录。
# ============================================================


@router.get("/help", response_class=HTMLResponse)
@customer_required
def client_help(request: Request):
    """帮助中心：新手指南 + 各功能模块使用说明（静态文档页）"""
    me = current_customer(request)
    return request.app.state.templates.TemplateResponse(
        request, "client/help.html",
        {"request": request, "me": me},
    )


# ============================================================
# 同步烧录（2026-09-07，需求24）
# 为什么是「下载烧录包」而不是「网页一键烧」：
#   服务器在云端没有 USB 口；ESP32 插在客户自己的电脑上（CH340，COM5/COM7）。
#   浏览器出于安全限制不能直接读写串口，所以只能由服务端把
#   「对应固件 + 一键烧录工具」打包成 zip，客户下载后本地双击 bat 烧录。
# 权限：客户只能烧「已绑定到自己账号」的设备，MAC 会写进烧录包并做校验。
# ============================================================

@router.get("/firmware", response_class=HTMLResponse)
@customer_required
def firmware_page(request: Request, db: Session = Depends(get_db)):
    """烧录固件页：选板型+屏幕生成烧录包，并展示本机信息"""
    me = current_customer(request)
    from app.services import firmware_catalog as fwcat
    from app.services import flash_package as fwpkg

    payload = fwcat.page_payload()

    my_devices = db.query(Device).filter(
        Device.customer_id == me["id"]
    ).order_by(Device.bound_at.desc().nullslast(), Device.id.desc()).all()

    now = datetime.utcnow()
    dev_list = []
    primary = None
    for d in my_devices:
        online = _device_is_online(d)
        dev_list.append({
            "id": d.id,
            "name": _device_label(d),
            "mac": d.mac or "",
            "hardware_model": d.hardware_model or "",
            "firmware_version": d.firmware_version or "",
            "online": online,
        })
        # 「本机信息」优先取在线的；都不在线就取最近绑定的那台
        if primary is None or (online and not primary.get("online")):
            primary = {**dev_list[-1]}

    machine = fwcat.describe_machine(
        (primary or {}).get("hardware_model", ""),
        (primary or {}).get("hardware_model", ""),
        (primary or {}).get("firmware_version", ""),
    )
    if primary:
        machine["device_name"] = primary["name"]
        machine["mac"] = primary["mac"]
    # chip 由板型串兜底推断（固件上报里常带 esp32s3/esp32c3）
    if not machine.get("chip"):
        hm = (hardware_model_of(primary) if primary else "").lower()
        machine["chip"] = "esp32c3" if "c3" in hm else ("esp32s3" if hm else "")
        machine = fwcat.describe_machine(
            machine["chip"],
            (primary or {}).get("hardware_model", ""),
            (primary or {}).get("firmware_version", ""),
        )
        if primary:
            machine["device_name"] = primary["name"]
            machine["mac"] = primary["mac"]

    fw_items = []
    for it in fwpkg.verify_all():
        fw_items.append({
            "ok": it.get("ok"),
            "key": it.get("key"),
            "display_name": (fwcat.FIRMWARE_FILES.get(it.get("key") or "", {}) or {}).get("display_name", it.get("key")),
            "size_text": fwpkg.human_size(it.get("size") or 0),
            "error": it.get("error", ""),
        })

    return request.app.state.templates.TemplateResponse(
        request, "client/firmware.html",
        {
            "request": request, "me": me,
            "boards": payload["boards"],
            "screens": payload["screens"],
            "boards_json": json.dumps(payload["boards"], ensure_ascii=False),
            "screens_json": json.dumps(payload["screens"], ensure_ascii=False),
            "devices": dev_list,
            "devices_json": json.dumps(dev_list, ensure_ascii=False),
            "machine": machine,
            "firmware_files": fw_items,
            "catalog_stats": payload["stats"],
            # av100：在线烧录总开关（Web Serial + esptool-js），前端据此决定按钮可用性
            "online_flash_enabled": bool(getattr(fwcat, "ONLINE_FLASH_ENABLED", False)),
            # av101：在线烧录可调参数 —— 波特率档位 / 握手看门狗 / 自动重试次数
            "bauds": payload.get("bauds") or [],
            "bauds_json": json.dumps(payload.get("bauds") or [], ensure_ascii=False),
            "default_baud": payload.get("default_baud", 460800),
            "handshake_timeout_ms": payload.get("handshake_timeout_ms", 20000),
            "handshake_retry": payload.get("handshake_retry", 2),
        },
    )


def hardware_model_of(dev: Optional[dict]) -> str:
    """从设备 dict 里取板型串（小工具，避免页面路由里到处 .get 链）。"""
    return (dev or {}).get("hardware_model", "") or ""


def _device_label(dev) -> str:
    """设备的展示名。Device 表没有 name 字段，用备注/设备号兜底。"""
    if dev is None:
        return ""
    return (getattr(dev, "remark", "") or "").strip() \
        or dev.device_id or dev.mac or f"设备 {dev.id}"


@router.post("/firmware/package")
@customer_required
async def firmware_build_package(request: Request, db: Session = Depends(get_db)):
    """生成并返回烧录包（zip 流）。

    校验链：① 板型+屏幕必须能解析出固件 → ② 传了 mac 就必须是本客户的设备
    → ③ 固件 md5 必须与清单一致（防半截固件烧成砖）→ ④ 才打包。
    """
    me = current_customer(request)
    from app.services import firmware_catalog as fwcat
    from app.services import flash_package as fwpkg

    form = await request.form()
    board_key = (form.get("board_key") or "").strip()
    screen_key = (form.get("screen_key") or "").strip()
    mac = (form.get("mac") or "").strip()

    plan = fwcat.resolve(board_key, screen_key)
    if not plan.get("ok"):
        return JSONResponse({"ok": False, "error": plan.get("error")}, status_code=400)

    if mac:
        own = db.query(Device).filter(Device.customer_id == me["id"]).all()
        want = fwcat._norm_mac(mac)
        if not any(fwcat._norm_mac(d.mac) == want for d in own):
            return JSONResponse(
                {"ok": False, "error": "只能给自己账号下已绑定的设备烧录固件"},
                status_code=403,
            )

    pkg = fwpkg.build_package(board_key, screen_key)
    if not pkg.get("ok"):
        return JSONResponse({"ok": False, "error": pkg.get("error")}, status_code=400)

    db.add(AuditLog(
        actor_type="customer", actor_id=me["id"], action="firmware_download",
        target=mac or "-",
        detail=f"board={board_key} screen={screen_key} size={pkg['size']}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()

    return StreamingResponse(
        io.BytesIO(pkg["data"]),
        media_type="application/zip",
        headers={
            # 中文名必须走 RFC 5987 编码，否则 Starlette 写 latin-1 头会 500
            "Content-Disposition": fwpkg.content_disposition(pkg["filename"]),
            "X-Package-Size": str(pkg["size"]),
        },
    )


@router.get("/firmware/check")
@customer_required
def firmware_check(request: Request):
    """固件体检：逐个核对 app/firmware 下固件是否存在、大小与 md5 是否匹配"""
    from app.services import firmware_catalog as fwcat
    from app.services import flash_package as fwpkg

    items = []
    for it in fwpkg.verify_all():
        meta = fwcat.FIRMWARE_FILES.get(it.get("key") or "", {}) or {}
        items.append({
            "key": it.get("key"),
            "ok": bool(it.get("ok")),
            "display_name": meta.get("display_name", it.get("key")),
            "version": meta.get("version", ""),
            "size_text": fwpkg.human_size(it.get("size") or 0),
            "md5": it.get("md5", ""),
            "error": it.get("error", ""),
        })
    return JSONResponse({"ok": True, "items": items})


@router.get("/firmware/online-plan")
@customer_required
def firmware_online_plan(request: Request, board: str = "", screen: str = "", db: Session = Depends(get_db)):
    """在线烧录参数（av100）：给浏览器 esptool-js 用的板型/屏幕/芯片/固件指纹。

    浏览器拿到后自己向 ``/firmware/raw`` 拉固件字节流并在本地写串口，
    服务端全程不接触串口，只下发参数与固件。
    """
    from app.services import flash_package as fwpkg

    plan = fwpkg.online_plan(board, screen, raw_base="/client")
    if not plan.get("ok"):
        return JSONResponse({"ok": False, "error": plan.get("error") or "参数无效"}, status_code=400)
    return JSONResponse({"ok": True, "plan": plan})


@router.get("/firmware/raw")
@customer_required
def firmware_raw(request: Request, board: str = "", screen: str = "", db: Session = Depends(get_db)):
    """下载固件 bin 字节流（av100），供浏览器在线烧录。

    与 ``/firmware/package``（zip 烧录包）的区别：这里只给**一份 bin**，
    浏览器把它读成 ArrayBuffer 后直接写进芯片，不再落地成文件。
    ``Cache-Control: no-store`` + 暴露 md5 头，方便前端边下边校验。
    """
    from app.services import flash_package as fwpkg

    plan = fwpkg.online_plan(board, screen, raw_base="/client")
    if not plan.get("ok"):
        return JSONResponse({"ok": False, "error": plan.get("error") or "参数无效"}, status_code=400)

    fw = plan["firmware"]
    try:
        data = fwpkg.read_firmware_bytes(fw["key"])
    except FileNotFoundError as exc:
        return JSONResponse({"ok": False, "error": f"固件文件缺失：{exc}"}, status_code=404)

    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/octet-stream",
        headers={
            # 下发的是裸固件，ASCII 降级名要 .bin，不能变成 xxx.bin.zip
            "Content-Disposition": fwpkg.content_disposition(fw["filename"], fallback_ext=".bin"),
            "Content-Length": str(len(data)),
            "X-Firmware-Md5": fw["md5"],
            "X-Firmware-Size": str(len(data)),
            "Cache-Control": "no-store",
            # 前端 js 要读这几个头来校验，跨源场景需显式暴露
            "Access-Control-Expose-Headers": "X-Firmware-Md5, X-Firmware-Size, Content-Length",
        },
    )

# ============================================================
# 直播话术配置（2026-09-01，参考站 /speech-config 1:1 克隆）
# 三步向导：选销售模式 → 填信息 → 一键 LLM 生成
# 智能模式 / 专家模式 顶部切换；专家模式展示生成结果并可微调
# ============================================================

def _speech_cfg_for_device(db: Session, customer_id: int, device_id: int) -> Optional[SpeechConfig]:
    return db.query(SpeechConfig).filter_by(device_id=device_id, customer_id=customer_id).first()

def _speech_cfg_voice_options(db: Session, device: Optional[Device]) -> list[dict]:
    """列出可选音色（参考站三栏布局完整字段：scene/subtitle/avatar/language）"""
    try:
        from app.services.tts_voices import (
            current_provider_kind, get_voice_catalog, voice_tier,
        )
        kind = current_provider_kind(db)
        voices = get_voice_catalog(kind)
        tier = voice_tier(kind)
        out = []
        for v in voices:
            tags = v.get("tags") or []
            scene = v.get("scene") or "直播带货"
            # 根据 tags 二次推断（语音闲聊 / 社交陪伴 / 角色扮演 / 教育 → 社交陪伴）
            if any(t in tags for t in ("语音闲聊", "社交陪伴", "角色扮演", "教育")):
                scene = "社交陪伴"
            gender = v.get("gender") or ""
            lang = v.get("lang") or "zh"
            # 副标题：中文「男声 直播带货」/ 英文「English · Female」
            if lang == "en":
                en_gender = {"女": "Female", "男": "Male"}.get(gender, "")
                subtitle = f"English · {en_gender}".strip(" ·")
            else:
                subtitle = f"{gender}声 {scene}".strip()
            out.append({
                "id": v["id"],
                "name": v.get("name") or v["id"],
                "gender": gender,
                "scene": scene,
                "tags": tags,
                "lang": lang,
                "tier": tier,
                "subtitle": subtitle,
                "desc": v.get("desc") or f"{gender}声 · {scene} · {lang}",
            })
        return out
    except Exception:
        return []

def _load_speech_config_context(db: Session, customer_id: int, device_id: int | None,
                                product: Optional["Product"] = None):
    """加载 speech-config 页所需的所有上下文（智能模式/专家模式共用）。

    当传入 product（商品库某商品）时，进入「商品编辑态」：所有来源字段改从该商品的
    完整快照构造，active_dev 为空、绝不写任何 device/speech_config（见 Product 模型注释）。

    Returns:
        dict 含 devices / active_dev / cfg / scripts / sales_modes / tone_prompts /
        after_sales_options / voice_options / voice_clones / cur_voice_name
    """
    from app.services.tts_voices import current_provider_kind
    # ============ 商品编辑态（product_mode）：字段全部来自商品快照 ============
    if product is not None:
        cfg = None
        plan_ctx = _speech_cfg_plan_context_for(product.persona_prompt,
                                                product.direct_plan_json)
        voice_options = _speech_cfg_voice_options(db, None)
        voice_clones = [
            {"id": c.id, "label": c.label, "status": c.status,
             "created_at": c.created_at.isoformat() if c.created_at else ""}
            for c in db.query(VoiceClone).filter(
                VoiceClone.customer_id == customer_id, VoiceClone.status == "ready"
            ).order_by(VoiceClone.id.desc()).all()
        ]
        cur_voice_name = _speech_cfg_cur_voice_name(db, product, None)  # Product 具 voice_id
        llm_providers = [
            {"id": p.id, "name": p.name, "provider_kind": p.provider_kind,
             "priority": p.priority}
            for p in db.query(LLMProvider).filter(LLMProvider.enabled == True)  # noqa: E712
            .order_by(LLMProvider.priority.asc(), LLMProvider.id.asc()).all()
        ]
        return {
            "product_mode": True,
            "product_edit": {
                "id": product.id,
                "product_name": product.product_name,
                "voice_id": product.voice_id or "",
                "llm_provider_id": product.llm_provider_id,
                "llm_model": product.llm_model or "",
            },
            "devices": [],
            "active_dev": None,
            "cfg": cfg,
            "scripts": [],
            "sales_modes": SALES_MODES,
            "tone_prompts": TONE_PROMPTS,
            "after_sales_options": AFTER_SALES_OPTIONS,
            "voice_options": voice_options,
            "voice_clones": voice_clones,
            "cur_voice_name": cur_voice_name,
            "llm_providers": llm_providers,
            "dev_llm": {"provider_id": product.llm_provider_id, "model": product.llm_model or ""},
            "plan_ctx": plan_ctx,
            # av97：Product 无防刷屏名单列 → 商品编辑态为空，前端显示只读提示
            "flood_filter_names": "",
        }

    devices = db.query(Device).filter_by(customer_id=customer_id, status="bound").order_by(Device.id.asc()).all()
    if not devices:
        devices = db.query(Device).filter_by(customer_id=customer_id).order_by(Device.id.asc()).all()
    active_dev = None
    if device_id:
        active_dev = next((d for d in devices if d.id == device_id), None)
    if not active_dev and devices:
        active_dev = devices[0]

    cfg = None
    scripts = []
    if active_dev:
        cfg = _speech_cfg_for_device(db, customer_id, active_dev.id)
        if cfg and cfg.status == "done":
            product_name = ""
            try:
                pl = json.loads(cfg.product_links_json or "[]")
                if pl and pl[0].get("name"):
                    product_name = pl[0]["name"].strip()
            except Exception:
                pass
            if not product_name:
                product_name = (cfg.role_name or "主播") + "的商品"
            if (cfg.sales_mode or "") == "no_product":
                product_name = (cfg.role_name or "主播") + "的互动"
            from sqlalchemy import or_ as _or
            scripts = db.query(ScriptItem).filter(
                ScriptItem.customer_id == customer_id,
                _or(ScriptItem.product_name == product_name,
                    ScriptItem.product_name == f"{cfg.role_name or '主播'}的商品"),
            ).order_by(ScriptItem.sort_order.asc(), ScriptItem.id.asc()).all()

    return {
        "devices": devices,
        "active_dev": active_dev,
        "cfg": cfg,
        "scripts": scripts,
        "sales_modes": SALES_MODES,
        "tone_prompts": TONE_PROMPTS,
        "after_sales_options": AFTER_SALES_OPTIONS,
        "voice_options": _speech_cfg_voice_options(db, active_dev),
        "voice_clones": [
            {"id": c.id, "label": c.label, "status": c.status,
             "created_at": c.created_at.isoformat() if c.created_at else ""}
            for c in db.query(VoiceClone).filter(
                VoiceClone.customer_id == customer_id, VoiceClone.status == "ready"
            ).order_by(VoiceClone.id.desc()).all()
        ],
        "cur_voice_name": _speech_cfg_cur_voice_name(db, cfg, active_dev),
        # ---- 专家模式 model tab：可选的 LLM 服务商 + 当前设备模型现状 ----
        "llm_providers": [
            {"id": p.id, "name": p.name, "provider_kind": p.provider_kind,
             "priority": p.priority}
            for p in db.query(LLMProvider).filter(LLMProvider.enabled == True)  # noqa: E712
            .order_by(LLMProvider.priority.asc(), LLMProvider.id.asc()).all()
        ],
        "dev_llm": {
            "provider_id": active_dev.llm_provider_id if active_dev else None,
            "model": active_dev.llm_model if active_dev else "",
        },
        # ---- 导播方案（专家模式 1:1 页面所需，2026-09-02）----
        "plan_ctx": _speech_cfg_plan_context(cfg),
        # av97：防刷屏名单（设备级，商家/运营/助播昵称）
        "flood_filter_names": (getattr(cfg, "flood_filter_names", "") or "") if cfg else "",
    }

def _speech_cfg_plan_context(cfg: Optional[SpeechConfig]) -> dict:
    """把 SpeechConfig.direct_plan_json 解析为前端专家模式页面需要的整块上下文。

    Returns dict（无 cfg 或未生成时 plan=None，前端显示「请先一键生成基础配置」）:
        plan             完整合并后的 direct_plan dict（已 clamp + merge 默认）
        plan_groups      左侧分组导航元数据（三组 11 模块）
        field_constraints 字段约束
        system_prompt    角色提示词（= cfg.persona_prompt，智能体 tab 编辑对象）
    """
    from app.services.speech_config_plan import (
        FIELD_CONSTRAINTS, PLAN_GROUPS, clamp_numeric, default_plan_export, decode_plan,
    )
    if not cfg or cfg.status != "done":
        return {"plan": None, "plan_groups": PLAN_GROUPS,
                "field_constraints": FIELD_CONSTRAINTS,
                "system_prompt": cfg.persona_prompt if cfg else ""}
    plan = decode_plan(cfg.direct_plan_json)
    clamp_numeric(plan)
    return {
        "plan": plan,
        "plan_groups": PLAN_GROUPS,
        "field_constraints": FIELD_CONSTRAINTS,
        "system_prompt": (cfg.persona_prompt or "").strip(),
        "defaults": default_plan_export(),
    }

def _speech_cfg_plan_context_for(persona_prompt: Optional[str],
                                 plan_json: Optional[str]) -> dict:
    """商品编辑态用的 plan 上下文（2026-09-03，商品库）。

    与 _speech_cfg_plan_context 不同的是：Product 没有 status 列，保存商品时必已
    写入 direct_plan_json（由 /client/products/save 写回），故这里不设「未生成占位」，
    始终 decode_plan + clamp_numeric 并 merge 默认后返回整份可用方案。

    Returns dict 结构与 _speech_cfg_plan_context 完全一致（含 defaults）：
        plan / plan_groups / field_constraints / system_prompt / defaults
    """
    from app.services.speech_config_plan import (
        FIELD_CONSTRAINTS, PLAN_GROUPS, clamp_numeric, default_plan_export, decode_plan,
    )
    plan = decode_plan(plan_json)
    clamp_numeric(plan)
    return {
        "plan": plan,
        "plan_groups": PLAN_GROUPS,
        "field_constraints": FIELD_CONSTRAINTS,
        "system_prompt": (persona_prompt or "").strip(),
        "defaults": default_plan_export(),
    }

@router.get("/speech-config", response_class=HTMLResponse)
@customer_required
def speech_config_page(request: Request, db: Session = Depends(get_db), device_id: int | None = None):
    """直播话术配置 - 智能模式（av45 三步向导）。可选 ?device_id=N 切换设备。"""
    me = current_customer(request)
    ctx = _load_speech_config_context(db, me["id"], device_id)
    return request.app.state.templates.TemplateResponse(
        request, "client/speech_config_smart.html",
        {"request": request, "me": me, "mode": "smart", **ctx},
    )

@router.get("/speech-config/expert", response_class=HTMLResponse)
@customer_required
def speech_config_expert_page(request: Request, db: Session = Depends(get_db), device_id: int | None = None):
    """直播话术配置 - 专家模式。

    2026-09-02 起专家模式与智能模式合并为同一单页（/client/speech-config），
    页内顶部天蓝开关（智能模式 / 专家模式）切换，彻底对齐参考站形态。
    旧的独立专家页路由一律 302 回单页（保留 ?expert=1 让前端默认落在专家模式）。
    """
    me = current_customer(request)
    q = f"/client/speech-config?expert=1"
    if device_id:
        q += f"&device_id={device_id}"
    return RedirectResponse(q, status_code=302)

def _speech_cfg_cur_voice_name(db: Session, cfg: Optional[SpeechConfig], device: Optional[Device]) -> str:
    """当前选中音色的显示名（克隆音色 → 克隆名；官方音色 → 目录名）"""
    if not cfg or not cfg.voice_id:
        return "未选择音色（用当前 TTS 默认）"
    vid = cfg.voice_id
    if vid.startswith("clone:"):
        cid = vid.split(":", 1)[1]
        try:
            vc = db.query(VoiceClone).filter_by(id=int(cid)).first()
            if vc:
                return f"🎤 {vc.label}（声音复刻）"
        except Exception:
            pass
        return "声音复刻音色"
    from app.services.tts_voices import voice_display_name
    name = voice_display_name(None, vid)
    if name == vid:
        # 目录可能因 provider 不同查不到，尝试用当前 provider
        from app.services.tts_voices import current_provider_kind
        name = voice_display_name(current_provider_kind(db), vid)
    return name

@router.post("/speech-config/step1")
@customer_required
async def speech_config_step1(request: Request, db: Session = Depends(get_db)):
    """第一步：保存销售模式（页面无后端逻辑，只校验合法值）"""
    me = current_customer(request)
    data = await request.json()
    device_id = int(data.get("device_id") or 0)
    sales_mode = (data.get("sales_mode") or "").strip()
    if sales_mode not in SALES_MODES:
        return JSONResponse({"ok": False, "error": "销售模式不合法"}, status_code=400)
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    if not dev:
        return JSONResponse({"ok": False, "error": "设备不存在或无权操作"}, status_code=404)
    cfg = _speech_cfg_for_device(db, me["id"], device_id)
    if not cfg:
        cfg = SpeechConfig(customer_id=me["id"], device_id=device_id, sales_mode=sales_mode,
                            after_sales="seven_return_freight", tone=DEFAULT_TONE)
        db.add(cfg)
    else:
        cfg.sales_mode = sales_mode
    db.commit()
    return JSONResponse({"ok": True, "next": 2})

@router.post("/speech-config/step2")
@customer_required
async def speech_config_step2(request: Request, db: Session = Depends(get_db)):
    """第二步：保存信息 + 启动异步生成。返回 status=generating；前端轮询 /status"""
    me = current_customer(request)
    data = await request.json()
    device_id = int(data.get("device_id") or 0)
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    if not dev:
        return JSONResponse({"ok": False, "error": "设备不存在或无权操作"}, status_code=404)
    if dev.status != "bound":
        return JSONResponse({"ok": False, "error": "请先到「设备管理」完成设备绑定"}, status_code=400)

    # ---- 字段校验 ----
    sales_mode = (data.get("sales_mode") or "retail").strip()
    if sales_mode not in SALES_MODES:
        return JSONResponse({"ok": False, "error": "销售模式不合法"}, status_code=400)

    role_name = (data.get("role_name") or "").strip()[:64]
    selling_points = (data.get("selling_points") or "").strip()[:500]

    # ---- local 模式专属字段（门店地址/营业时间/套餐/服务方式）----
    store_address = (data.get("store_address") or "").strip()[:256]
    business_hours = (data.get("business_hours") or "").strip()[:128]
    raw_pkgs = data.get("local_packages") or []
    if not isinstance(raw_pkgs, list):
        return JSONResponse({"ok": False, "error": "套餐格式错误"}, status_code=400)
    local_packages = []
    for p in raw_pkgs[:10]:
        if isinstance(p, dict):
            name = (p.get("name") or "").strip()[:64]
            price = (p.get("price") or "").strip()[:32]
            promo = (p.get("promo") or "").strip()[:128]
            if name or price or promo:
                local_packages.append({"name": name, "price": price, "promo": promo})
        elif isinstance(p, str) and p.strip():
            local_packages.append(p.strip()[:64])
    local_service_type = (data.get("local_service_type") or "store_pickup").strip()
    if local_service_type not in ("store_pickup", "delivery", "both", "custom"):
        local_service_type = "store_pickup"
    if sales_mode == "local" and not store_address:
        return JSONResponse({"ok": False, "error": "本地服务模式请填写门店地址"}, status_code=400)

    # product_links（no_product 模式无商品，忽略该字段）
    raw_links = data.get("product_links") or []
    if not isinstance(raw_links, list):
        return JSONResponse({"ok": False, "error": "产品链接格式错误"}, status_code=400)
    product_links = []
    for p in raw_links[:5]:  # 最多 5 条
        if not isinstance(p, dict):
            continue
        name = (p.get("name") or "").strip()[:64]
        price = (p.get("price") or "").strip()[:32]
        promo = (p.get("promo") or "").strip()[:128]
        url = (p.get("url") or "").strip()[:256]
        if not (name or price or promo or url):
            continue
        product_links.append({"name": name, "price": price, "promo": promo, "url": url})

    after_sales = (data.get("after_sales") or "seven_return_freight").strip()
    if after_sales not in AFTER_SALES_MAP and after_sales != "custom":
        return JSONResponse({"ok": False, "error": "售后政策不合法"}, status_code=400)
    custom_after_sales = (data.get("custom_after_sales") or "").strip()[:256]
    if after_sales == "custom" and not custom_after_sales:
        return JSONResponse({"ok": False, "error": "选择了「自定义」售后，请填写具体内容"}, status_code=400)
    # no_product 模式强制无售后概念
    if sales_mode == "no_product" and after_sales != "none":
        after_sales = "none"

    tone = (data.get("tone") or DEFAULT_TONE).strip()
    if tone not in TONE_PROMPTS:
        return JSONResponse({"ok": False, "error": "人设语气不合法"}, status_code=400)

    voice_id = (data.get("voice_id") or "").strip()[:128]

    # av88：条数设置控件已去掉，本路由不再接收「防冷场/关键词生成条数」两个入参，
    # 生成数量交由后台生成服务采用固定默认（防冷场 10 条 / 关键词 5 条）。

    # ---- 启动后台生成 ----
    kwargs = dict(
        customer_id=me["id"],
        device_id=device_id,
        sales_mode=sales_mode,
        role_name=role_name,
        selling_points=selling_points,
        product_links=product_links,
        after_sales=after_sales,
        custom_after_sales=custom_after_sales,
        tone=tone,
        voice_id=voice_id,
        store_address=store_address,
        business_hours=business_hours,
        local_packages=local_packages,
        local_service_type=local_service_type,
    )
    start_generate_in_background(**kwargs)
    return JSONResponse({"ok": True, "next": 3, "status": "generating"})

@router.get("/speech-config/status/{device_id}")
@customer_required
def speech_config_status(request: Request, device_id: int, db: Session = Depends(get_db)):
    """轮询生成状态"""
    me = current_customer(request)
    cfg = _speech_cfg_for_device(db, me["id"], device_id)
    if not cfg:
        return JSONResponse({"ok": True, "status": "idle"})
    payload = {
        "ok": True,
        "status": cfg.status,
        "last_error": cfg.last_error or "",
        # av75：成功侧温和提示（如合规剔除优化），与 last_error(失败/降级) 分离，
        # 前端据此用绿色 toast 而非 ⚠️ 失败式 alert 展示
        "gen_notice_ok": getattr(cfg, "gen_notice", "") or "",
        "persona_prompt": cfg.persona_prompt or "",
        "voice_id": cfg.voice_id or "",
        "role_name": cfg.role_name or "",
        "tone": cfg.tone or DEFAULT_TONE,
        "after_sales": cfg.after_sales or "seven_return_freight",
        "custom_after_sales": cfg.custom_after_sales or "",
        "sales_mode": cfg.sales_mode or DEFAULT_SALES_MODE,
        "selling_points": cfg.selling_points or "",
        "store_address": getattr(cfg, "store_address", "") or "",
        "business_hours": getattr(cfg, "business_hours", "") or "",
        "local_packages": (json.loads(cfg.local_packages_json) if getattr(cfg, "local_packages_json", None) else []),
        "local_service_type": getattr(cfg, "local_service_type", "") or "",
        # av97：防刷屏名单（商家/运营/助播昵称，一行一个）——这些账号发言照常展示但不触发 AI
        "flood_filter_names": getattr(cfg, "flood_filter_names", "") or "",
    }
    if cfg.status == "done":
        # 把话术带回去
        product_name = ""
        try:
            pl = json.loads(cfg.product_links_json or "[]")
            if pl and pl[0].get("name"):
                product_name = pl[0]["name"].strip()
        except Exception:
            pass
        if not product_name:
            product_name = (cfg.role_name or "主播") + "的商品"
        from sqlalchemy import or_ as _or
        scripts = db.query(ScriptItem).filter(
            ScriptItem.customer_id == me["id"],
            _or(ScriptItem.product_name == product_name,
                ScriptItem.product_name == f"{cfg.role_name or '主播'}的商品"),
        ).order_by(ScriptItem.sort_order.asc(), ScriptItem.id.asc()).all()
        payload["scripts"] = [
            {"id": s.id, "title": s.title or "通用", "content": s.content,
             "enabled": s.enabled, "scenario": ""}
            for s in scripts
        ]
        payload["product_name"] = product_name
        # av64w：一键生成完成后，把最新导播方案(direct_plan_json)带回，
        # 前端据此刷新专家模式 EX2_.PLAN（同一会话内切专家模式即显示新 AI 内容）
        try:
            from app.services.speech_config_plan import decode_plan, clamp_numeric
            plan = decode_plan(cfg.direct_plan_json)
            clamp_numeric(plan)
            payload["direct_plan"] = plan
        except Exception:
            payload["direct_plan"] = None
        # av64y / av75：真降级（LLM 断连/余额不足走了基础模板）时 last_error 承载降级原因，
        # 透出为 gen_notice 由前端 ⚠️ 警告；而「生成成功但个别句子被合规优化」走 gen_notice_ok(绿色)，
        # 二者通道彻底分离，不再共用 last_error。见 payload 顶部 gen_notice_ok。
        if (cfg.last_error or "").strip():
            payload["gen_notice"] = cfg.last_error.strip()
    return JSONResponse(payload)

@router.get("/speech-config/rooms")
@customer_required
def speech_config_rooms(request: Request, device_id: int = 0, db: Session = Depends(get_db)):
    """第三步「一键开播」要展示的直播间列表 + 当前设备绑定态

    2026-09-02：参考站第三步是从客户已加的直播间里选一个开播，单选高亮 + 「+ 添加直播间」入口。
    """
    me = current_customer(request)
    dev = None
    if device_id:
        dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    rooms = db.query(LiveRoom).filter_by(customer_id=me["id"]).order_by(LiveRoom.id.desc()).all()
    payload = {
        "ok": True,
        "rooms": [
            {
                "id": r.id,
                "name": r.room_name,
                "number": r.room_number,
                "platform": r.platform,
                "platform_label": ROOM_PLATFORMS.get(r.platform, r.platform),
                "url": _room_platform_url(r.platform, r.room_number) or "",
            }
            for r in rooms
        ],
    }
    if dev:
        payload["device"] = {
            "id": dev.id,
            "live_room_id": dev.live_room_id or "",
            "room_ref_id": dev.room_ref_id,
            "live_url": dev.live_url or "",
            "live_mode": dev.live_mode or "off",
        }
    return JSONResponse(payload)

@router.post("/speech-config/go-live")
@customer_required
async def speech_config_go_live(request: Request, db: Session = Depends(get_db)):
    """第三步「一键开播」：话术已生成 → 直播页开播。

    ★ av107（2026-09-16）：直播间已降级为「可选记忆」——
    - 传 room_ref_id > 0：把该直播间绑到当前设备（保留原有行为）
    - 不传 / 传 0：不再要求设备已有 live_room_id，直接以设备现状开播（未绑房时
      房间字段留空，弹幕由本机采集器按本地配置跟随）
    """
    me = current_customer(request)
    data = await request.json()
    device_id = int(data.get("device_id") or 0)
    room_ref_id = data.get("room_ref_id") or 0
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    if not dev:
        return JSONResponse({"ok": False, "error": "设备不存在或无权操作"}, status_code=404)
    # ★ 需求22：算力到期未续 → 拦截开播
    cexp = db.query(Customer).filter_by(id=me["id"]).first()
    if not cp.has_active_compute(db, cexp.id):
        st = cp.get_customer_status(db, cexp.id)
        hint = ("算力已到期，请到「设备管理」激活新算力码" if st["expired"]
                else "还没有可用算力，请到「设备管理」激活算力码")
        return JSONResponse({"ok": False, "error": hint, "need_compute": True}, status_code=403)
    # ★ 需求29：当日直播时长用尽 → 拦截开播（与「到期」相互独立的第二个闸门，次日 0 点重置）
    dls = cp.daily_limit_state(db, cexp.id)
    if dls["exhausted"]:
        return JSONResponse(
            {"ok": False, "need_daily_limit": True,
             "error": (f"今日直播时长已达上限（{dls['limit_hours']} 小时），已播满 "
                       f"{dls['used_hours']} 小时，请明天再开播")},
            status_code=403)
    if not _speech_cfg_for_device(db, me["id"], device_id):
        return JSONResponse({"ok": False, "error": "请先完成话术配置生成"}, status_code=400)

    # 房间来源：room_ref_id 优先 → 把 LiveRoom 绑到设备；否则要求设备已有 live_room_id
    new_room_id = dev.live_room_id
    new_room_url = dev.live_url
    if room_ref_id:
        rr = db.query(LiveRoom).filter_by(id=int(room_ref_id), customer_id=me["id"]).first()
        if not rr:
            return JSONResponse({"ok": False, "error": "直播间不存在或无权操作"}, status_code=404)
        new_room_id = rr.room_number
        new_room_url = _room_platform_url(rr.platform, rr.room_number) or ""
        # 真正绑定到 device（这样 /client/live 自动显示该直播间）
        if dev.room_ref_id != rr.id or dev.live_room_id != new_room_id or dev.live_url != new_room_url:
            dev.room_ref_id = rr.id
            dev.live_room_id = new_room_id
            dev.live_url = new_room_url
    # ★ av107：直播间降级为「可选记忆」——room_ref_id 为空且设备未绑房时也允许开播
    #   （new_room_id / new_room_url 可能为空，会话按空房号落库，采集走本机跟随兜底）

    # 先归档遗留未关闭会话，再开新会话（一场直播一个会话）
    db.query(LiveDialogSession).filter(
        LiveDialogSession.device_id == dev.id, LiveDialogSession.closed_at.is_(None)
    ).update({LiveDialogSession.closed_at: datetime.utcnow()})
    was_off = dev.live_mode != "auto"
    dev.live_mode = "auto"
    dev.live_started_at = datetime.utcnow()
    db.add(LiveDialogSession(
        device_id=dev.id,
        customer_id=me["id"],
        # ★ av107：room_id 列是 NOT NULL，未绑直播间时用空串占位（不加迁移）
        room_id=new_room_id or "",
        live_url=new_room_url,
    ))
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="live_start",
                    target=f"device={dev.device_id} room={new_room_id} via=speech-config",
                    ip=request.client.host if request.client else None))
    db.commit()
    _notify_barrage_sync()
    # ★ 改动点③：开播即开场（从停播切到开播时才触发，避免重复开播抢话）
    #   av64d：先 MCP 亮屏（唤醒待机黑屏），再推开场话术 → 零人工唤醒
    spoke_open = False
    if was_off:
        # ★ av109（2026-09-16）：补齐 av64j 免人工唤醒——本路径（专家模式话术页一键开播）原缺控制通道补 start，
        #   导致设备黑屏待机时开场话术被静默丢弃（主语音 WS 未拉起）。
        #   此处与 /broadcast/start 同步，保证两条开播路径行为一致。
        # ★ av112：同步去掉"主 WS 离线"前置条件，开播时无条件补发一次 start
        #   （原因详见 /broadcast/start 同段注释：唤醒加了 live_mode 闸门后，
        #    开播这一刻是唯一唤醒时机，必须确保发出）。
        try:
            from app.services.control_channel import control_channel as _cc
            if _cc.is_online(dev.mac):
                _log.info("go_live: force wake main ws mac=%s -> send start", dev.mac)
                await _cc.send_command(dev.mac, "start")
                await asyncio.sleep(1.5)
        except Exception:
            _log.exception("control wake on go-live failed")
        try:
            from app.routers.xiaozhi_compat import device_screen
            await device_screen(dev.mac, on=True)
        except Exception:
            _log.exception("wake screen on go-live failed")
        try:
            spoke_open = await _speak_open_line(db, dev)
        except Exception:
            _log.exception("speak open line failed")
    if was_off:
        # 只在真正从停播切到开播时推送开播提醒，避免重复开播刷通知
        try:
            _room_txt = f"（房间号 {new_room_id}）" if new_room_id else "（未绑直播间，采集跟随本机设置）"
            pushplus.push_to_customer(
                db, me["id"], pushplus.EVENT_ONAIR,
                "直播已开播",
                f"设备 {dev.device_id} 的 AI 直播助手已开启，正在值守直播间{_room_txt}。",
            )
        except Exception:
            _log.exception("push onair failed")
    return JSONResponse({"ok": True, "live_mode": "auto",
                         "live_room_id": new_room_id, "live_url": new_room_url or "",
                         "opened": spoke_open})

@router.post("/speech-config/stop-live")
@customer_required
async def speech_config_stop_live(request: Request, db: Session = Depends(get_db)):
    """第三步「一键开播」配套停止：auto → off + 关闭未结束会话"""
    me = current_customer(request)
    data = await request.json()
    device_id = int(data.get("device_id") or 0)
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    if not dev:
        return JSONResponse({"ok": False, "error": "设备不存在或无权操作"}, status_code=404)
    dev.live_mode = "off"
    db.query(LiveDialogSession).filter(
        LiveDialogSession.device_id == dev.id, LiveDialogSession.closed_at.is_(None)
    ).update({LiveDialogSession.closed_at: datetime.utcnow()})
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="live_stop",
                    target=f"device={dev.device_id} via=speech-config",
                    ip=request.client.host if request.client else None))
    db.commit()
    _notify_barrage_sync()
    # ★ 改动点①（av64d 同步）：不再踢 WS（设备常连才能被"启动导播"远程唤醒），
    #   改为静音 + 待机黑屏
    try:
        from app.routers.xiaozhi_compat import device_mute_and_dark
        await device_mute_and_dark(dev.mac)
    except Exception:
        _log.exception("speech-config stop-live mute_and_dark failed")
    return JSONResponse({"ok": True, "live_mode": "off"})

@router.post("/speech-config/expert/save")
@customer_required
async def speech_config_expert_save(request: Request, db: Session = Depends(get_db)):
    """专家模式：保存基础字段修改（角色名/卖点/售后/语气/音色/产品链接）"""
    me = current_customer(request)
    data = await request.json()
    device_id = int(data.get("device_id") or 0)
    cfg = _speech_cfg_for_device(db, me["id"], device_id)
    if not cfg:
        return JSONResponse({"ok": False, "error": "请先在「智能模式」走完三步生成"}, status_code=400)
    if "role_name" in data:
        cfg.role_name = (data.get("role_name") or "").strip()[:64]
    if "selling_points" in data:
        cfg.selling_points = (data.get("selling_points") or "").strip()[:500]
    if "after_sales" in data:
        cfg.after_sales = (data.get("after_sales") or "seven_return_freight")
        if cfg.after_sales not in AFTER_SALES_MAP and cfg.after_sales != "custom":
            cfg.after_sales = "seven_return_freight"
    if "custom_after_sales" in data:
        cfg.custom_after_sales = (data.get("custom_after_sales") or "").strip()[:256]
    if "tone" in data:
        if data["tone"] in TONE_PROMPTS:
            cfg.tone = data["tone"]
    if "voice_id" in data:
        voice_id = (data.get("voice_id") or "").strip()[:128]
        # 2026-09-26 修复（任务511，异常②的第 3 个写入点）：
        #   此处在 2026-09-23 收口 validate_voice 时被漏掉了 —— 它是唯一一个
        #   **不校验就写 device.tts_voice** 的用户侧入口（只截断 128 字符）。
        #   device 9 的脏音色（豆包名 + qwen provider）极可能就是从这条路径写入的：
        #   前端音色选择器按「当前 provider」列出候选，但 cfg.voice_id 是**已存量**，
        #   客户在旧 provider（豆包）下选过音色后切到 qwen，选择器仍以存量 id 为基准，
        #   保存时原样回写 → 跨厂商污染落库。现在统一过 validate_voice。
        from app.services.tts_voices import validate_voice, current_provider_kind
        if voice_id and not voice_id.startswith("clone:"):
            _kind = current_provider_kind(db)
            if not validate_voice(_kind, voice_id):
                _log.warning(
                    f"[speech-config] 拒绝脏音色 voice_id={voice_id!r}（不属于当前 provider="
                    f"{_kind!r} 的合法音色集合）device_id={device_id} → 已忽略，回落角色映射"
                )
                voice_id = ""
        cfg.voice_id = voice_id
        if voice_id:
            d = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
            if d:
                d.tts_voice = voice_id
    if "product_links" in data:
        raw_links = data.get("product_links") or []
        pl = []
        for p in (raw_links if isinstance(raw_links, list) else [])[:5]:
            if not isinstance(p, dict):
                continue
            pl.append({
                "name": (p.get("name") or "").strip()[:64],
                "price": (p.get("price") or "").strip()[:32],
                "promo": (p.get("promo") or "").strip()[:128],
                "url": (p.get("url") or "").strip()[:256],
            })
        cfg.product_links_json = json.dumps(pl, ensure_ascii=False)
    if "persona_prompt" in data:
        cfg.persona_prompt = (data.get("persona_prompt") or "").strip()[:4000]
    # av97：防刷屏名单（设备级配置；商品编辑态不写这里，见 exProductSave）
    if "flood_filter_names" in data:
        cfg.flood_filter_names = (data.get("flood_filter_names") or "").strip()[:2000]
    db.commit()
    return JSONResponse({"ok": True})

@router.post("/speech-config/expert/script/new")
@customer_required
async def speech_config_expert_new_script(request: Request, db: Session = Depends(get_db)):
    """专家模式：新增一条话术（product_name 自动归属当前配置的商品分组）"""
    me = current_customer(request)
    data = await request.json()
    device_id = int(data.get("device_id") or 0)
    cfg = _speech_cfg_for_device(db, me["id"], device_id)
    if not cfg:
        return JSONResponse({"ok": False, "error": "请先在「智能模式」走完三步生成"}, status_code=400)
    title = (data.get("title") or "").strip()[:64]
    content = (data.get("content") or "").strip()[:1000]
    if not title or not content:
        return JSONResponse({"ok": False, "error": "标题和内容不能为空"}, status_code=400)
    # 归属分组：与生成时同规则（第一个产品名，兜底「角色名+的商品」）
    product_name = ""
    try:
        pl = json.loads(cfg.product_links_json or "[]")
        if pl and pl[0].get("name"):
            product_name = pl[0]["name"].strip()
    except Exception:
        pass
    if not product_name:
        product_name = (cfg.role_name or "主播") + "的商品"
    # 新话术排最后
    max_sort = db.query(func.max(ScriptItem.sort_order)).filter(
        ScriptItem.customer_id == me["id"],
        ScriptItem.product_name == product_name,
    ).scalar() or 0
    s = ScriptItem(
        customer_id=me["id"],
        product_name=product_name,
        title=title,
        content=content,
        type=(data.get("type") or "fixed") if (data.get("type") or "fixed") in ("fixed", "generated") else "fixed",
        enabled=bool(data.get("enabled", True)),
        sort_order=int(max_sort) + 1,
    )
    db.add(s)
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="script_new",
                    target=f"{product_name}/{title} via=expert",
                    ip=request.client.host if request.client else None))
    db.commit()
    db.refresh(s)
    return JSONResponse({"ok": True, "id": s.id})

@router.post("/speech-config/expert/script/{sid}")
@customer_required
async def speech_config_expert_edit_script(request: Request, sid: int, db: Session = Depends(get_db)):
    """专家模式：编辑单条话术"""
    me = current_customer(request)
    data = await request.json()
    s = db.query(ScriptItem).filter_by(id=sid, customer_id=me["id"]).first()
    if not s:
        return JSONResponse({"ok": False, "error": "话术不存在或无权操作"}, status_code=404)
    if "title" in data:
        s.title = (data.get("title") or "").strip()[:64]
    if "content" in data:
        s.content = (data.get("content") or "").strip()[:1000]
    if "enabled" in data:
        s.enabled = bool(data.get("enabled"))
    if "sort_order" in data:
        try:
            s.sort_order = int(data.get("sort_order") or 0)
        except Exception:
            pass
    db.commit()
    return JSONResponse({"ok": True})

@router.post("/speech-config/expert/script/{sid}/delete")
@customer_required
def speech_config_expert_delete_script(request: Request, sid: int, db: Session = Depends(get_db)):
    me = current_customer(request)
    s = db.query(ScriptItem).filter_by(id=sid, customer_id=me["id"]).first()
    if not s:
        return JSONResponse({"ok": False, "error": "话术不存在或无权操作"}, status_code=404)
    db.delete(s)
    db.commit()
    return JSONResponse({"ok": True})

@router.post("/speech-config/expert/model")
@customer_required
async def speech_config_expert_model(request: Request, db: Session = Depends(get_db)):
    """专家模式「模型配置」子 tab：保存当前设备的对话 LLM（服务商 + 模型名）。

    与 /client/models 同一数据源（device.llm_provider_id / device.llm_model），
    但只在专家模式上下文里操作当前设备，保持页面内 fetch 不跳转。
    """
    me = current_customer(request)
    data = await request.json()
    device_id = int(data.get("device_id") or 0)
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    if not dev:
        return JSONResponse({"ok": False, "error": "设备不存在或无权操作"}, status_code=404)
    llm_pid_raw = (data.get("llm_provider_id") or "").strip()
    if llm_pid_raw in ("", "__auto__", "auto"):
        dev.llm_provider_id = None
        dev.llm_model = None
    else:
        try:
            pid = int(llm_pid_raw)
        except Exception:
            return JSONResponse({"ok": False, "error": "服务商参数不合法"}, status_code=400)
        if not db.query(LLMProvider).filter_by(id=pid, enabled=True).first():
            return JSONResponse({"ok": False, "error": "服务商不存在或未启用"}, status_code=400)
        dev.llm_provider_id = pid
        new_model = (data.get("llm_model") or "").strip() or None
        dev.llm_model = new_model
    dev.updated_at = datetime.utcnow()
    db.add(AuditLog(
        actor_type="customer", actor_id=me["id"], action="expert_model_update",
        target=f"device={dev.device_id}",
        detail=f"llm_provider={dev.llm_provider_id} model={dev.llm_model or 'auto'}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return JSONResponse({"ok": True})

@router.post("/speech-config/expert/plan-load")
@customer_required
def speech_config_expert_plan_load(request: Request, db: Session = Depends(get_db), device_id: int | None = None):
    """专家模式「话术配置」载入：返回当前设备完整导播方案 + 约束 + 默认方案。

    对齐参考站载入链路（loadDefaults → 找 device 绑定的 plan → _l 取配置 → We 合并）。
    凡越一 device 一份 SpeechConfig.direct_plan_json，载入即把后端 JSON 合并默认后返回，
    并带上 field_constraints（前端校验用）与 defaults（前端兜底/恢复用）。
    """
    me = current_customer(request)
    qd = request.query_params
    dev_id = qd.get("device_id") if device_id is None else device_id
    try:
        dev_id = int(dev_id or 0)
    except (TypeError, ValueError):
        dev_id = 0
    dev = db.query(Device).filter_by(id=dev_id, customer_id=me["id"]).first() if dev_id else None
    if not dev:
        return JSONResponse({"ok": False, "error": "设备不存在或无权操作"}, status_code=404)

    from app.services.speech_config_plan import (
        FIELD_CONSTRAINTS, PLAN_GROUPS, default_plan_export, encode_plan, decode_plan, clamp_numeric,
    )
    cfg = _speech_cfg_for_device(db, me["id"], dev.id)
    # 无 cfg / 未生成时直接落一份默认方案并返回（前端切到专家模式也能直接编辑存）
    plan = default_plan_export()
    system_prompt = ""
    if cfg is None:
        cfg = SpeechConfig(customer_id=me["id"], device_id=dev.id,
                           sales_mode="retail", after_sales="seven_return_freight",
                           tone=DEFAULT_TONE, status="done")
        db.add(cfg)
    if cfg.status != "done":
        cfg.status = "done"  # plan-load 视为具备基础配置（专家模式可直接接管）
    if cfg.direct_plan_json:
        plan = decode_plan(cfg.direct_plan_json)
    clamp_numeric(plan)
    system_prompt = (cfg.persona_prompt or "").strip()
    cfg.direct_plan_json = encode_plan(plan)
    db.commit()

    return JSONResponse({
        "ok": True,
        "plan": plan,
        "system_prompt": system_prompt,
        "field_constraints": FIELD_CONSTRAINTS,
        "plan_groups": PLAN_GROUPS,
        "defaults": default_plan_export(),
        "agent": {
            "llm_model_id": dev.llm_provider_id,
            "llm_model_name": dev.llm_model or "",
            "tts_voice_id": dev.tts_voice or "",
            "tts_voice_name": _speech_cfg_cur_voice_name(db, cfg, dev),
        },
        "cur_voice_name": _speech_cfg_cur_voice_name(db, cfg, dev),
    })

@router.post("/speech-config/expert/plan-save")
@customer_required
async def speech_config_expert_plan_save(request: Request, db: Session = Depends(get_db)):
    """专家模式「保存修改」：整份保存导播方案 + 角色提示词。

    对齐参考站保存（agent 写 system_prompt + plan 整份保存）：
      - data.system_prompt → SpeechConfig.persona_prompt（agent 角色提示词）
      - data.plan         → SpeechConfig.direct_plan_json（11 模块整份方案）
      - 后台同样执行 validate_plan 校验（模板超长 / {变量} / 时间词），命中即 400 拒绝
    """
    me = current_customer(request)
    data = await request.json()
    device_id = int(data.get("device_id") or 0)
    cfg = _speech_cfg_for_device(db, me["id"], device_id)
    if not cfg:
        return JSONResponse({"ok": False, "error": "配置不存在，请先在智能模式生成"}, status_code=400)

    from app.services.speech_config_plan import validate_plan, clamp_numeric, encode_plan
    # 角色提示词（智能体 tab）
    if "system_prompt" in data:
        sp = (data.get("system_prompt") or "").strip()[:4000]
        if sp != (cfg.persona_prompt or "").strip():
            cfg.persona_prompt = sp
    # 导播方案（整份）
    if "plan" in data and isinstance(data.get("plan"), dict):
        patch = data["plan"]
        # 后端兜底校验（与前端校验同规则）
        errs = validate_plan(patch)
        if errs:
            return JSONResponse({"ok": False, "error": errs[0], "errors": errs}, status_code=400)
        plan = dict(patch)
        clamp_numeric(plan)
        cfg.direct_plan_json = encode_plan(plan)
    db.add(AuditLog(
        actor_type="customer", actor_id=me["id"], action="expert_plan_save",
        target=f"device={device_id}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return JSONResponse({"ok": True})

# ============================================================
# 商品库（2026-09-03，参考站 /products 1:1 语义）
# 客户把「直播话术配置」专家模式调好的整套参数（智能体 persona + 话术 direct_plan
# + 模型 llm + 音色 voice）保存成一个「商品」模板预设。商品完全独立，绝不写任何
# device / speech_config；命名取产品链接 product_links 第一项的 name。
# 修改某商品 → 复用 speech_config_smart.html 的专家编辑 UI（product_mode 上下文）
# 编辑后写回该商品（POST /client/products/{pid}/save）。
# ============================================================

def _product_name_from_links_json(product_links_json: Optional[str],
                                  role_name: Optional[str]) -> str:
    """商品命名 = 产品链接第一项的 name；无则兜底「角色名+的商品」（参考 expert/save 逻辑）"""
    name = ""
    try:
        pl = json.loads(product_links_json or "[]")
        if pl and pl[0].get("name"):
            name = pl[0]["name"].strip()
    except Exception:
        pass
    if not name:
        name = (role_name or "主播") + "的商品"
    return name[:128]


@router.get("/products", response_class=HTMLResponse)
@customer_required
def products_page(request: Request, db: Session = Depends(get_db)):
    """商品库列表页（参考站 /products）。列每客户已保存的商品模板，可「修改 / 删除 / 应用」。"""
    me = current_customer(request)
    rows = db.query(Product).filter_by(customer_id=me["id"]).order_by(
        Product.updated_at.desc(), Product.id.desc()).all()
    items = []
    for p in rows:
        items.append({
            "id": p.id,
            "product_name": p.product_name,
            "note": p.note or "",
            "sales_mode": p.sales_mode or "retail",
            "role_name": p.role_name or "",
            # 是否有完整话术方案（plan 已生成）
            "has_plan": bool(p.direct_plan_json),
            "has_voice": bool(p.voice_id or p.tts_voice),
            "has_llm": bool(p.llm_provider_id),
            "product_count": _product_links_count(p.product_links_json),
            "updated_at": p.updated_at.strftime("%Y-%m-%d %H:%M") if p.updated_at else "",
        })
    mode_names = {k: v.get("name", k) for k, v in SALES_MODES.items()} if isinstance(SALES_MODES, dict) else {}
    return request.app.state.templates.TemplateResponse(
        request, "client/products.html",
        {"request": request, "me": me, "items": items, "sales_mode_names": mode_names},
    )


def _product_links_count(product_links_json: Optional[str]) -> int:
    try:
        return len(json.loads(product_links_json or "[]") or [])
    except Exception:
        return 0


@router.post("/products/from-device")
@customer_required
async def products_from_device(request: Request, db: Session = Depends(get_db)):
    """「📦 保存到商品库」：把当前设备 speech_config 专家参数完整快照存为一个商品。

    严格遵循用户决策——只读快照建 Product，绝不写 device / speech_config。
    命名 = product_links[0].name。同一客户同名商品已存在则直接覆盖更新（模板更新语义）。
    """
    me = current_customer(request)
    data = await request.json()
    device_id = int(data.get("device_id") or 0)
    dev = db.query(Device).filter_by(id=device_id, customer_id=me["id"]).first()
    if not dev:
        return JSONResponse({"ok": False, "error": "设备不存在或无权操作"}, status_code=404)
    cfg = db.query(SpeechConfig).filter_by(device_id=device_id, customer_id=me["id"]).first()
    if not cfg:
        return JSONResponse({"ok": False, "error": "该设备还没有话术配置，请先走完智能模式生成"}, status_code=400)

    # ---- 专家三块优先取前端提交的（编辑态临时改动），否则回落到设备已存快照 ----
    persona_prompt = (data.get("system_prompt") or cfg.persona_prompt or "").strip()[:4000]
    plan_json = None
    if data.get("plan") and isinstance(data["plan"], dict):
        from app.services.speech_config_plan import validate_plan, clamp_numeric, encode_plan
        errs = validate_plan(data["plan"])
        if errs:
            return JSONResponse({"ok": False, "error": errs[0], "errors": errs}, status_code=400)
        patch = dict(data["plan"])
        clamp_numeric(patch)
        plan_json = encode_plan(patch)
    else:
        plan_json = cfg.direct_plan_json

    # ---- LLM（前端提交优先）----
    llm_provider_id = None
    llm_model = None
    _llm_pid_raw = data.get("llm_provider_id")
    if _llm_pid_raw in (None, "", "__auto__", "auto"):
        llm_provider_id = None
        llm_model = None
    else:
        try:
            _pid = int(_llm_pid_raw)
        except Exception:
            return JSONResponse({"ok": False, "error": "大模型服务商参数不合法"}, status_code=400)
        if not db.query(LLMProvider).filter_by(id=_pid, enabled=True).first():
            return JSONResponse({"ok": False, "error": "大模型服务商不存在或未启用"}, status_code=400)
        llm_provider_id = _pid
        llm_model = (data.get("llm_model") or "").strip() or None
    if llm_provider_id is None:
        # 未指定则回落设备当前实际设置
        llm_provider_id = dev.llm_provider_id
        llm_model = dev.llm_model

    # ---- 音色（前端提交优先，回落 cfg.voice_id / device.tts_voice）----
    voice_id = (data.get("voice_id") or cfg.voice_id or dev.tts_voice or "").strip()[:128]
    tts_voice = dev.tts_voice or voice_id

    product_name = _product_name_from_links_json(cfg.product_links_json, cfg.role_name)

    # 商品命名可被前端注掉（编辑商品名不可行时以模板链接名优先）——产品名唯一性不做硬约束
    existing = db.query(Product).filter_by(
        customer_id=me["id"], product_name=product_name).first()
    if existing:
        # 覆盖更新该模板（保留原 id / from_device 首源）
        p = existing
        p.persona_prompt = persona_prompt
        p.direct_plan_json = plan_json
        p.llm_provider_id = llm_provider_id
        p.llm_model = llm_model
        p.voice_id = voice_id
        p.tts_voice = tts_voice
        p.note = None
        # 基础快照同步
        _copy_cfg_into_product(p, cfg)
        p.updated_at = datetime.utcnow()
        action, target = "product_upsert", f"{product_name} (id={p.id})"
    else:
        p = Product(
            customer_id=me["id"],
            product_name=product_name,
            from_device_id=cfg.device_id if hasattr(cfg, "device_id") else dev.id,
            from_device_mac=dev.mac,
            persona_prompt=persona_prompt,
            direct_plan_json=plan_json,
            llm_provider_id=llm_provider_id,
            llm_model=llm_model,
            voice_id=voice_id,
            tts_voice=tts_voice,
        )
        _copy_cfg_into_product(p, cfg)
        db.add(p)
        action, target = "product_save", product_name
    db.flush()
    db.add(AuditLog(
        actor_type="customer", actor_id=me["id"], action=action, target=target,
        detail=f"from_device={dev.device_id}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return JSONResponse({"ok": True, "id": p.id, "name": p.product_name})


def _copy_cfg_into_product(p: Product, cfg: SpeechConfig) -> None:
    """把 SpeechConfig 的基础向导字段快照进商品（from-device 建库/覆盖共用）"""
    p.sales_mode = cfg.sales_mode or "retail"
    p.role_name = cfg.role_name
    p.selling_points = cfg.selling_points
    p.product_links_json = cfg.product_links_json
    p.after_sales = cfg.after_sales or "seven_return_freight"
    p.custom_after_sales = cfg.custom_after_sales
    p.store_address = cfg.store_address
    p.business_hours = cfg.business_hours
    p.local_packages_json = cfg.local_packages_json
    p.local_service_type = cfg.local_service_type
    p.tone = cfg.tone or DEFAULT_TONE


@router.post("/products/{pid}/save")
@customer_required
async def product_save(request: Request, pid: int, db: Session = Depends(get_db)):
    """商品编辑态（专家 UI，product_mode）统一保存：写回商品库该商品，绝不写任何设备。

    处理前端 exProductSave() 提交的：
      - system_prompt     → persona_prompt（智能体角色提示词）
      - plan（dict）      → direct_plan_json（11 模块整份，validate + clamp + encode）
      - llm_provider_id   → llm_provider_id（__auto__/空 → None）
      - llm_model         → llm_model
      - voice_id          → voice_id（tts_voice 同步冗余）
    """
    me = current_customer(request)
    p = db.query(Product).filter_by(id=pid, customer_id=me["id"]).first()
    if not p:
        return JSONResponse({"ok": False, "error": "商品不存在或无权操作"}, status_code=404)
    data = await request.json()

    if "system_prompt" in data:
        p.persona_prompt = (data.get("system_prompt") or "").strip()[:4000]
    if data.get("plan") and isinstance(data["plan"], dict):
        from app.services.speech_config_plan import validate_plan, clamp_numeric, encode_plan
        errs = validate_plan(data["plan"])
        if errs:
            return JSONResponse({"ok": False, "error": errs[0], "errors": errs}, status_code=400)
        patch = dict(data["plan"])
        clamp_numeric(patch)
        p.direct_plan_json = encode_plan(patch)
    # LLM（__auto__ / 空 / None → None，走设备自动）
    _pid_raw = data.get("llm_provider_id")
    if _pid_raw in (None, "", "__auto__", "auto"):
        p.llm_provider_id = None
        p.llm_model = None
    else:
        try:
            _pid = int(_pid_raw)
        except Exception:
            return JSONResponse({"ok": False, "error": "大模型服务商参数不合法"}, status_code=400)
        if not db.query(LLMProvider).filter_by(id=_pid, enabled=True).first():
            return JSONResponse({"ok": False, "error": "大模型服务商不存在或未启用"}, status_code=400)
        p.llm_provider_id = _pid
        p.llm_model = (data.get("llm_model") or "").strip() or None
    # 音色
    if "voice_id" in data:
        vid = (data.get("voice_id") or "").strip()[:128]
        p.voice_id = vid
        p.tts_voice = vid or p.tts_voice
    p.updated_at = datetime.utcnow()
    db.add(AuditLog(
        actor_type="customer", actor_id=me["id"], action="product_edit_save",
        target=f"{p.product_name} (id={p.id})",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return JSONResponse({"ok": True, "id": p.id, "name": p.product_name})


@router.get("/products/{pid}/edit", response_class=HTMLResponse)
@customer_required
def product_edit_page(request: Request, pid: int, db: Session = Depends(get_db)):
    """商品「修改」→ 复用直播话术配置 expert 编辑 UI（product_mode 上下文）。

    渲染 speech_config_smart.html 时把 product 传入 _load_speech_config_context：
    所有模板变量从商品完整快照构造，active_dev/cfg 为空 → 前端进入只编辑商品的专家态。
    """
    me = current_customer(request)
    p = db.query(Product).filter_by(id=pid, customer_id=me["id"]).first()
    if not p:
        return HTMLResponse('<div style="padding:40px;font-family:sans-serif">商品不存在或无权操作'
                            '。<a href="/client/products">返回商品库</a></div>', status_code=404)
    ctx = _load_speech_config_context(db, me["id"], device_id=None, product=p)
    return request.app.state.templates.TemplateResponse(
        request, "client/speech_config_smart.html",
        {"request": request, "me": me, "mode": "expert", **ctx},
    )


@router.post("/products/{pid}/delete")
@customer_required
def product_delete(request: Request, pid: int, db: Session = Depends(get_db)):
    me = current_customer(request)
    p = db.query(Product).filter_by(id=pid, customer_id=me["id"]).first()
    if not p:
        return JSONResponse({"ok": False, "error": "商品不存在或无权操作"}, status_code=404)
    name = p.product_name
    db.delete(p)
    db.add(AuditLog(
        actor_type="customer", actor_id=me["id"], action="product_delete",
        target=f"{name} (id={pid})",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return JSONResponse({"ok": True})

# ============================================================
# 声音复刻（2026-09-01，参考站 /voice-clones 1:1 克隆）
# 录制/上传一段清晰语音 → AI 克隆相似声音 → 在「直播话术配置」音色选择中使用
# 状态机：init(待训练) → training(训练中) → ready(可用)；免费档配额 1 个
# ============================================================

_VOICE_CLONE_DIR = BASE_DIR / "data" / "voice_clones"
_VOICE_CLONE_EXT = {".wav", ".mp3", ".m4a"}
_VOICE_CLONE_MAX_BYTES = 10 * 1024 * 1024  # 10MB
_VOICE_CLONE_QUOTA = 1  # 免费档配额

def _voice_clone_dir_for(vc_id: int) -> Path:
    d = _VOICE_CLONE_DIR / str(vc_id)
    d.mkdir(parents=True, exist_ok=True)
    return d

def _wav_meta(path: Path):
    """解析 WAV 采样率/时长；非 WAV 或解析失败返回 (None, None)"""
    try:
        import wave
        with wave.open(str(path), "rb") as w:
            rate = w.getframerate()
            frames = w.getnframes()
            dur = int(frames * 1000 / rate) if rate else None
            return rate, dur
    except Exception:
        return None, None

def _clone_voice_id(cid: int) -> str:
    """克隆音色在 SpeechConfig.voice_id 里的存储形态（前缀 clone: 便于 TTS 链路识别）"""
    return f"clone:{cid}"

@router.get("/voice-clones", response_class=HTMLResponse)
@customer_required
def voice_clones_page(request: Request, db: Session = Depends(get_db)):
    """声音复刻主页（参考站 /voice-clones 1:1 克隆）"""
    me = current_customer(request)
    clones = (
        db.query(VoiceClone)
        .filter_by(customer_id=me["id"])
        .order_by(VoiceClone.id.desc())
        .all()
    )
    return request.app.state.templates.TemplateResponse(
        request, "client/voice_clones.html",
        {
            "request": request, "me": me,
            "clones": clones,
            "quota": _VOICE_CLONE_QUOTA,
            "used": len(clones),
        },
    )

@router.post("/voice-clones")
@customer_required
async def voice_clone_create(request: Request, db: Session = Depends(get_db)):
    """创建音色（命名 0/20 字；免费档配额 1 个）"""
    me = current_customer(request)
    data = await request.json()
    label = (data.get("label") or "").strip()[:20]
    if not label:
        return JSONResponse({"ok": False, "error": "请先给音色起个名字（20 字以内）"}, status_code=400)
    existing = db.query(VoiceClone).filter_by(customer_id=me["id"]).count()
    if existing >= _VOICE_CLONE_QUOTA:
        return JSONResponse(
            {"ok": False, "error": f"免费档最多创建 {_VOICE_CLONE_QUOTA} 个声音，删除后可重新创建"},
            status_code=400,
        )
    vc = VoiceClone(customer_id=me["id"], label=label, tier="free", status="init")
    db.add(vc)
    db.commit()
    db.refresh(vc)
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="voice_clone_create",
                    detail=f"create voice clone id={vc.id} label={label}"))
    db.commit()
    return JSONResponse({"ok": True, "id": vc.id})

@router.post("/voice-clones/{cid}/train")
@customer_required
async def voice_clone_train(request: Request, cid: int, file: UploadFile = File(...),
                            db: Session = Depends(get_db)):
    """上传训练音频（16KHz+ / <10MB / WAV MP3 M4A / 建议 15~20s）
    mock 实现：落盘后 status=training，后台线程 5 秒置 ready + 生成假 xiaozhi_clone_id
    """
    me = current_customer(request)
    vc = db.query(VoiceClone).filter_by(id=cid, customer_id=me["id"]).first()
    if not vc:
        return JSONResponse({"ok": False, "error": "音色不存在或无权操作"}, status_code=404)
    if vc.status == "training":
        return JSONResponse({"ok": False, "error": "该音色正在训练中，请稍候"}, status_code=400)
    if vc.status == "ready":
        return JSONResponse({"ok": False, "error": "该音色已训练完成，无需重复上传"}, status_code=400)

    fname = (file.filename or "").strip()
    ext = Path(fname).suffix.lower()
    if ext not in _VOICE_CLONE_EXT:
        return JSONResponse({"ok": False, "error": "仅支持 WAV / MP3 / M4A 格式"}, status_code=400)
    raw = await file.read()
    if not raw:
        return JSONResponse({"ok": False, "error": "文件为空"}, status_code=400)
    if len(raw) > _VOICE_CLONE_MAX_BYTES:
        return JSONResponse({"ok": False, "error": "文件超过 10MB，请压缩后重试"}, status_code=400)

    # 落盘 data/voice_clones/{cid}/{ts}.{ext}
    d = _voice_clone_dir_for(cid)
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    spath = d / f"{ts}{ext}"
    spath.write_bytes(raw)

    rate, dur_ms = _wav_meta(spath)
    if rate is not None and rate < 16000:
        spath.unlink(missing_ok=True)
        return JSONResponse({"ok": False, "error": "音频采样率过低，请上传 16KHz 以上的清晰录音"}, status_code=400)

    vc.audio_path = f"data/voice_clones/{cid}/{spath.name}"
    vc.audio_size = len(raw)
    vc.duration_ms = dur_ms
    vc.sample_rate = rate
    vc.status = "training"
    vc.note = ""
    db.commit()
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="voice_clone_train",
                    detail=f"upload training audio id={cid} size={len(raw)} rate={rate}"))
    db.commit()

    # mock 训练：后台线程 5 秒后置 ready（真实实现对接小智克隆 API，替换 _finish 即可）
    def _finish():
        from app.db import SessionLocal
        time.sleep(5)
        s = SessionLocal()
        try:
            row = s.query(VoiceClone).filter_by(id=cid).first()
            if row and row.status == "training":
                row.status = "ready"
                row.xiaozhi_clone_id = f"mock_clone_{cid}_{int(time.time())}"
                s.commit()
                _log.info(f"[voice_clone] train done id={cid}")
        except Exception as e:
            _log.warning(f"[voice_clone] finish train fail: {e}")
        finally:
            s.close()

    threading.Thread(target=_finish, daemon=True, name="voice-clone-train").start()
    return JSONResponse({"ok": True, "status": "training"})

@router.get("/voice-clones/{cid}/status")
@customer_required
def voice_clone_status(request: Request, cid: int, db: Session = Depends(get_db)):
    """轻量状态查询（训练中轮询用）"""
    me = current_customer(request)
    vc = db.query(VoiceClone).filter_by(id=cid, customer_id=me["id"]).first()
    if not vc:
        return JSONResponse({"ok": False, "error": "音色不存在或无权操作"}, status_code=404)
    return JSONResponse({"ok": True, "id": vc.id, "label": vc.label, "status": vc.status,
                         "xiaozhi_clone_id": vc.xiaozhi_clone_id})

@router.post("/voice-clones/{cid}/delete")
@customer_required
def voice_clone_delete(request: Request, cid: int, db: Session = Depends(get_db)):
    """删除音色（连同音频文件；被话术配置引用时摘除引用）"""
    me = current_customer(request)
    vc = db.query(VoiceClone).filter_by(id=cid, customer_id=me["id"]).first()
    if not vc:
        return JSONResponse({"ok": False, "error": "音色不存在或无权操作"}, status_code=404)
    # 摘除 SpeechConfig 引用
    db.query(SpeechConfig).filter_by(customer_id=me["id"], voice_id=_clone_voice_id(cid)).update({"voice_id": ""})
    # 删音频文件
    if vc.audio_path:
        try:
            p = BASE_DIR / vc.audio_path
            if p.exists():
                p.unlink()
        except Exception as e:
            _log.warning(f"[voice_clone] remove audio fail: {e}")
    db.delete(vc)
    db.commit()
    db.add(AuditLog(actor_type="customer", actor_id=me["id"], action="voice_clone_delete",
                    detail=f"delete voice clone id={cid}"))
    db.commit()
    return JSONResponse({"ok": True})

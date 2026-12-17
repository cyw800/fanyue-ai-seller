"""认证 + Session + 密码"""
import functools
from datetime import datetime
from fastapi import Request, HTTPException, status
from passlib.context import CryptContext
from sqlalchemy.orm import Session

from app.config import settings

# bcrypt 4+ 跟 passlib 1.7.4 兼容有点问题，用 bcrypt 直接算
import bcrypt as _bcrypt

# ----------------- 密码 -----------------

def hash_password(plain: str) -> str:
    """bcrypt 哈希密码"""
    return _bcrypt.hashpw(plain.encode("utf-8"), _bcrypt.gensalt(rounds=10)).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    """验证密码"""
    if not hashed:
        return False
    try:
        return _bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except Exception:
        return False


# ----------------- Session -----------------

def login_admin(request: Request, admin_id: int, username: str, role: str):
    request.session["admin_id"] = admin_id
    request.session["admin_username"] = username
    request.session["admin_role"] = role
    request.session["actor_type"] = "admin"


def login_customer(request: Request, customer_id: int, phone: str):
    request.session["customer_id"] = customer_id
    request.session["customer_phone"] = phone
    request.session["actor_type"] = "customer"


def login_agent(request: Request, agent_id: int, phone: str, name: str = "",
                permissions: str = "", agent_code: str = ""):
    """代理登录：actor_type=agent，与 admin/customer 完全隔离的会话命名空间。

    注意不能复用 admin_id/admin_role，否则 admin_required 会把代理念成管理员，
    代理就能进总后台（越权）。
    """
    request.session["agent_id"] = agent_id
    request.session["agent_phone"] = phone
    request.session["agent_name"] = name or phone
    request.session["agent_permissions"] = permissions or ""
    request.session["agent_code"] = agent_code or ""
    request.session["actor_type"] = "agent"


def login_customer(request: Request, customer_id: int, phone: str, agent_id: int | None = None,
                   agent_code: str = ""):
    """客户登录（agent_id/agent_code 用于记住「这个客户属于哪个代理」）。

    通过代理专属地址 /a/{agent_code}/client/login 登录时传入 agent_code，
    后续绑定设备即可把设备归属写死到该代理名下。
    """
    request.session["customer_id"] = customer_id
    request.session["customer_phone"] = phone
    if agent_id:
        request.session["customer_agent_id"] = agent_id
    if agent_code:
        request.session["customer_agent_code"] = agent_code
    request.session["actor_type"] = "customer"


def logout(request: Request):
    request.session.clear()


def current_admin(request: Request) -> dict | None:
    if request.session.get("actor_type") != "admin":
        return None
    return {
        "id": request.session.get("admin_id"),
        "username": request.session.get("admin_username"),
        "role": request.session.get("admin_role"),
    }


def current_customer(request: Request) -> dict | None:
    if request.session.get("actor_type") != "customer":
        return None
    return {
        "id": request.session.get("customer_id"),
        "phone": request.session.get("customer_phone"),
        # 客户归属代理（NULL=总后台直营）。注册/登录时若走代理专属地址则记住。
        "agent_id": request.session.get("customer_agent_id"),
        "agent_code": request.session.get("customer_agent_code"),
    }


def current_agent(request: Request) -> dict | None:
    """当前登录代理。actor_type=agent 才算，管理员不算代理。"""
    if request.session.get("actor_type") != "agent":
        return None
    return {
        "id": request.session.get("agent_id"),
        "phone": request.session.get("agent_phone"),
        "name": request.session.get("agent_name"),
        "permissions": request.session.get("agent_permissions") or "",
        "agent_code": request.session.get("agent_code") or "",
    }


# ----------------- 权限位 -----------------

# 代理可被授权的功能模块（键=permissions JSON 里的 modules 元素）
# 值=(中文名, 侧栏分组, 路径, 侧栏图标)，侧栏按此顺序渲染，未授权的不显示。
AGENT_MODULES = {
    "dashboard":   ("概览",       "运营", "/agent/",              "◈"),
    "customers":   ("客户管理",   "运营", "/agent/customers",     "☰"),
    "devices":     ("设备管理",   "运营", "/agent/devices",       "⌘"),
    "dialogs":     ("对话历史",   "运营", "/agent/dialogs",       "▤"),
    "compute":     ("算力码管理", "财务", "/agent/compute-codes", "⌛"),
    "recharges":   ("充值管理",   "财务", "/agent/recharges",     "¥"),
    "usage":       ("消费统计",   "财务", "/agent/usage",         "∑"),
}

# 套餐模板：一键套用的常用权限组合（总后台新增代理时选模板再微调）
AGENT_TEMPLATES = {
    "basic":  ("基础版（只能看自己的客户和设备）", ["dashboard", "customers", "devices"]),
    "sales":  ("销售版（含充值发码）",             ["dashboard", "customers", "devices", "compute", "recharges"]),
    "full":   ("全功能版",                         ["dashboard", "customers", "devices", "dialogs", "compute", "recharges", "usage"]),
}


def agent_modules(perms: str | dict | None) -> list:
    """从 permissions 解析出已授权的模块键列表（保持 AGENT_MODULES 的声明顺序）"""
    import json as _json
    if not perms:
        return []
    data = perms
    if isinstance(perms, str):
        try:
            data = _json.loads(perms)
        except Exception:
            return []
    if not isinstance(data, dict):
        return []
    mods = data.get("modules") or []
    if not isinstance(mods, list):
        return []
    return [k for k in AGENT_MODULES if k in mods]


def agent_has(perms: str | dict | None, module: str) -> bool:
    """代理是否有权访问某模块"""
    return module in agent_modules(perms)


def parse_permissions(perms: str | dict | None) -> dict:
    """归一化为 dict，便于模板里取开关字段"""
    import json as _json
    if not perms:
        return {"modules": []}
    if isinstance(perms, dict):
        d = dict(perms)
    else:
        try:
            d = _json.loads(perms)
        except Exception:
            d = {}
    if not isinstance(d, dict):
        d = {}
    d.setdefault("modules", [])
    return d


def build_permissions(modules: list, **extra) -> str:
    """把勾选的模块列表序列化成 permissions JSON 字符串"""
    import json as _json
    d = {"modules": [m for m in modules if m in AGENT_MODULES]}
    d.update(extra)
    return _json.dumps(d, ensure_ascii=False)


# ----------------- 装饰器 -----------------

def admin_required(fn):
    """要求管理员登录"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        request: Request = kwargs.get("request") or args[0]
        if current_admin(request) is None:
            raise HTTPException(status_code=status.HTTP_302_FOUND,
                                headers={"Location": "/cyw800/login"})
        return fn(*args, **kwargs)
    return wrapper


def super_required(fn):
    """要求超级管理员登录（代理后台管理、总后台才有的功能用）"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        request: Request = kwargs.get("request") or args[0]
        me = current_admin(request)
        if me is None:
            raise HTTPException(status_code=status.HTTP_302_FOUND,
                                headers={"Location": "/cyw800/login"})
        if (me.get("role") or "") != "super":
            raise HTTPException(status_code=403, detail="仅超级管理员可操作")
        return fn(*args, **kwargs)
    return wrapper


def customer_required(fn):
    """要求客户登录"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        request: Request = kwargs.get("request") or args[0]
        if current_customer(request) is None:
            raise HTTPException(status_code=status.HTTP_302_FOUND,
                                headers={"Location": "/client/login"})
        return fn(*args, **kwargs)
    return wrapper


def agent_required(fn):
    """要求代理登录"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        request: Request = kwargs.get("request") or args[0]
        if current_agent(request) is None:
            raise HTTPException(status_code=status.HTTP_302_FOUND,
                                headers={"Location": "/agent/login"})
        return fn(*args, **kwargs)
    return wrapper


def agent_module_required(module: str):
    """要求代理已授权某模块（未授权跳回代理首页，不暴露页面存在性）"""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            request: Request = kwargs.get("request") or args[0]
            me = current_agent(request)
            if me is None:
                raise HTTPException(status_code=status.HTTP_302_FOUND,
                                    headers={"Location": "/agent/login"})
            if not agent_has(me.get("permissions"), module):
                raise HTTPException(status_code=status.HTTP_302_FOUND,
                                    headers={"Location": "/agent/"})
            return fn(*args, **kwargs)
        return wrapper
    return deco

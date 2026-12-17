"""设备 API（首次激活 + 心跳 + 推理调用）"""
import json
import secrets
import string
from datetime import datetime
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session
from sqlalchemy import desc

from app.db import get_db
from app.models import Device, Customer, AuditLog, LLMOrder
from app.services import wallet, llm

router = APIRouter(prefix="/api/device", tags=["device"])


def _generate_activation_code() -> str:
    """6 位数字激活码"""
    return "".join(secrets.choice(string.digits) for _ in range(6))


def _generate_device_id() -> str:
    """16 位大写字母数字设备 ID"""
    return "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(16))


@router.post("/activate")
def activate(
    request: Request,
    mac: str = Header(..., alias="Device-Mac"),
    client_id: str = Header(..., alias="Device-ClientId"),
    hardware_model: str = Header("esp32-s3", alias="Device-Model"),
    firmware_version: str = Header("0.0.0", alias="Device-Firmware"),
    db: Session = Depends(get_db),
):
    """设备首次激活：返回 device_id + 激活码

    ESP32 烧好固件 → 配网 → 连服务器 → POST /api/device/activate
    服务器分配 device_id（生成或已存在）+ 6 位激活码（设备语音播报）
    用户在客户端用激活码绑定设备
    """
    mac = mac.strip().lower()
    dev = db.query(Device).filter_by(mac=mac).first()

    if dev is None:
        # 首次接入：新建
        dev = Device(
            device_id=_generate_device_id(),
            mac=mac,
            client_id=client_id,
            hardware_model=hardware_model,
            firmware_version=firmware_version,
            status="active",  # 已激活但未绑定客户
            last_seen_at=datetime.utcnow(),
            last_ip=request.client.host if request.client else None,
        )
        db.add(dev)
        db.flush()
        first_time = True
    else:
        first_time = False
        dev.client_id = client_id
        dev.firmware_version = firmware_version
        dev.last_seen_at = datetime.utcnow()
        dev.last_ip = request.client.host if request.client else None

    activation_code = _generate_activation_code()
    dev.remark = (dev.remark or "") + f" [{datetime.utcnow().strftime('%m-%d %H:%M')} code={activation_code}]"

    db.add(AuditLog(
        actor_type="device", actor_id=dev.id, action="activate",
        target=mac, detail=f"first={first_time} model={hardware_model}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()

    return {
        "ok": True,
        "device_id": dev.device_id,
        "activation_code": activation_code,
        "bound": dev.customer_id is not None,
        "first_time": first_time,
        "server_time": datetime.utcnow().isoformat() + "Z",
    }


@router.post("/heartbeat")
def heartbeat(
    request: Request,
    device_id: str = Header(..., alias="Device-Id"),
    db: Session = Depends(get_db),
):
    """设备心跳"""
    dev = db.query(Device).filter_by(device_id=device_id).first()
    if not dev:
        raise HTTPException(404, "device not found")
    dev.last_seen_at = datetime.utcnow()
    dev.last_ip = request.client.host if request.client else None
    db.commit()
    return {"ok": True, "server_time": datetime.utcnow().isoformat() + "Z"}


@router.post("/chat")
def chat(
    request: Request,
    body: dict,
    device_id: str = Header(..., alias="Device-Id"),
    db: Session = Depends(get_db),
):
    """设备推理调用（mock 实现）

    body: {"model": "deepseek-chat", "prompt": "..."}
    """
    dev = db.query(Device).filter_by(device_id=device_id).first()
    if not dev:
        raise HTTPException(404, "device not found")
    if dev.status not in ("active", "bound"):
        raise HTTPException(403, f"device status {dev.status} not allowed")
    if dev.customer_id is None:
        raise HTTPException(403, "device not bound to customer")

    model = body.get("model", "deepseek-chat")
    prompt = body.get("prompt", "")
    if not prompt:
        raise HTTPException(400, "prompt empty")

    dev.last_seen_at = datetime.utcnow()

    try:
        result = llm.call_llm(db, customer_id=dev.customer_id, device_id=dev.id,
                              model_name=model, prompt=prompt)
    except wallet.InsufficientBalance:
        raise HTTPException(402, "balance not enough, please recharge")
    except ValueError as e:
        raise HTTPException(400, str(e))

    return {
        "ok": True,
        "text": result.text,
        "usage": {
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "total_tokens": result.total_tokens,
            "amount_cents": result.amount_cents,
        },
        "order_id": result.order_id,
        "balance_cents": result.new_balance_cents,
    }

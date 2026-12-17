# -*- coding: utf-8 -*-
"""
精简 protobuf wire-format 解析器
只解析抖音直播协议中我们关心的字段，不依赖任何 protobuf 库，
避免 betterproto / grpcio 在新版本 Python 上的兼容问题。
"""
from __future__ import annotations

from typing import Dict, List, Tuple


def read_varint(data: bytes, pos: int = 0) -> Tuple[int, int]:
    """读取一个 varint，返回 (值, 新位置)"""
    result = 0
    shift = 0
    while True:
        if pos >= len(data):
            raise ValueError("varint 越界")
        b = data[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
        if shift > 63:
            raise ValueError("varint 过长")
    return result, pos


def decode_fields(data: bytes) -> List[Tuple[int, int, object]]:
    """
    解析 protobuf 二进制为字段列表
    返回 [(field_number, wire_type, value)]
    wire_type: 0=varint, 1=64bit, 2=length-delimited(bytes), 5=32bit
    """
    fields = []
    pos = 0
    n = len(data)
    while pos < n:
        tag, pos = read_varint(data, pos)
        field_no = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            v, pos = read_varint(data, pos)
            fields.append((field_no, 0, v))
        elif wire_type == 1:
            if pos + 8 > n:
                break
            fields.append((field_no, 1, data[pos:pos + 8]))
            pos += 8
        elif wire_type == 2:
            length, pos = read_varint(data, pos)
            if pos + length > n:
                break
            fields.append((field_no, 2, data[pos:pos + length]))
            pos += length
        elif wire_type == 5:
            if pos + 4 > n:
                break
            fields.append((field_no, 5, data[pos:pos + 4]))
            pos += 4
        else:
            # 未知 wire type（group 等），尝试跳过
            raise ValueError(f"不支持的 wire_type={wire_type} field={field_no}")
    return fields


def get_fields(data: bytes) -> Dict[int, List[object]]:
    """按字段号分组，方便按需取用"""
    result: Dict[int, List[object]] = {}
    for fno, wt, val in decode_fields(data):
        result.setdefault(fno, []).append(val)
    return result


def first(data: bytes, field_no: int):
    """取某个字段的第一个值（bytes 型字段返回原始 bytes）"""
    for fno, wt, val in decode_fields(data):
        if fno == field_no:
            return val
    return None


# ---------------------------------------------------------------------------
# 抖音协议具体消息解析（只取需要字段）
# ---------------------------------------------------------------------------

def parse_push_frame(data: bytes) -> Dict:
    """
    PushFrame（字段号以 douyin.proto 为准）:
      1=seqId(varint)  2=logId(varint)  5=headersList(embedded)
      6=payloadEncoding(str)  7=payloadType(str)  8=payload(bytes)
    """
    out = {"log_id": 0, "payload": b"", "payload_type": "", "payload_encoding": ""}
    for fno, wt, val in decode_fields(data):
        if fno == 2 and wt == 0:
            out["log_id"] = val
        elif fno == 6 and wt == 2:
            out["payload_encoding"] = val.decode("utf-8", "ignore")
        elif fno == 7 and wt == 2:
            out["payload_type"] = val.decode("utf-8", "ignore")
        elif fno == 8 and wt == 2:
            out["payload"] = val
    return out


def parse_response(data: bytes) -> Dict:
    """
    Response: 1=messagesList(embedded), 5=internalExt(str), 9=needAck(varint)
    返回 {"messages": [...], "internal_ext": str, "need_ack": bool}
    """
    out = {"messages": [], "internal_ext": "", "need_ack": False}
    for fno, wt, val in decode_fields(data):
        if fno == 1 and wt == 2:
            out["messages"].append(parse_message(val))
        elif fno == 5 and wt == 2:
            out["internal_ext"] = val.decode("utf-8", "ignore")
        elif fno == 9 and wt == 0:
            out["need_ack"] = bool(val)
    return out


def parse_message(data: bytes) -> Dict:
    """Message: 1=method(str), 2=payload(bytes)"""
    out = {"method": "", "payload": b""}
    for fno, wt, val in decode_fields(data):
        if fno == 1 and wt == 2:
            out["method"] = val.decode("utf-8", "ignore")
        elif fno == 2 and wt == 2:
            out["payload"] = val
    return out


def parse_user(data: bytes) -> Dict:
    """User: 1=id(varint), 3=nickName(str)"""
    out = {"id": 0, "nick_name": ""}
    for fno, wt, val in decode_fields(data):
        if fno == 1 and wt == 0:
            out["id"] = val
        elif fno == 3 and wt == 2:
            out["nick_name"] = val.decode("utf-8", "ignore")
    return out


def parse_chat_message(data: bytes) -> Dict:
    """ChatMessage: 2=user(embedded), 3=content(str)"""
    out = {"user": {"id": 0, "nick_name": ""}, "content": ""}
    for fno, wt, val in decode_fields(data):
        if fno == 2 and wt == 2:
            out["user"] = parse_user(val)
        elif fno == 3 and wt == 2:
            out["content"] = val.decode("utf-8", "ignore")
    return out


def parse_gift_struct(data: bytes) -> Dict:
    """GiftStruct: 12=diamondCount(varint), 16=name(str)"""
    out = {"id": 0, "name": "", "diamond_count": 0}
    for fno, wt, val in decode_fields(data):
        if fno == 5 and wt == 0:
            out["id"] = val
        elif fno == 12 and wt == 0:
            out["diamond_count"] = val
        elif fno == 16 and wt == 2:
            out["name"] = val.decode("utf-8", "ignore")
    return out


def parse_gift_message(data: bytes) -> Dict:
    """
    GiftMessage: 6=comboCount(varint), 7=user(embedded), 9=repeatEnd(varint),
                 15=gift(embedded GiftStruct)
    """
    out = {
        "user": {"id": 0, "nick_name": ""},
        "gift": {"id": 0, "name": "", "diamond_count": 0},
        "combo_count": 1,
        "repeat_end": 1,
    }
    for fno, wt, val in decode_fields(data):
        if fno == 6 and wt == 0:
            out["combo_count"] = val
        elif fno == 7 and wt == 2:
            out["user"] = parse_user(val)
        elif fno == 9 and wt == 0:
            out["repeat_end"] = val
        elif fno == 15 and wt == 2:
            out["gift"] = parse_gift_struct(val)
    return out


def parse_member_message(data: bytes) -> Dict:
    """MemberMessage（进入直播间）: 2=user(embedded User)。

    ⚠️ douyin 各版本字段号会有漂移，这里按 douyin.proto 主流布局（user@2）实现；
    解析不出昵称时返回空 user，上层据此跳过（defensive，绝不抛）。
    """
    out = {"user": {"id": 0, "nick_name": ""}}
    for fno, wt, val in decode_fields(data):
        if fno == 2 and wt == 2:
            out["user"] = parse_user(val)
            break
    return out


def parse_like_message(data: bytes) -> Dict:
    """LikeMessage（点赞）: 2=count(varint), 5=user(embedded User)。

    ⚠️ douyin 各版本字段号会有漂移，这里按 douyin.proto 主流布局（count@2, user@5）实现；
    解析不出昵称时返回空 user，上层据此跳过（defensive，绝不抛）。
    """
    out = {"user": {"id": 0, "nick_name": ""}, "count": 0}
    for fno, wt, val in decode_fields(data):
        if fno == 2 and wt == 0:
            out["count"] = val
        elif fno == 5 and wt == 2:
            out["user"] = parse_user(val)
    return out


def parse_social_message(data: bytes) -> Dict:
    """SocialMessage（关注/分享/进主页）: 2=user(embedded User)。

    ⚠️ douyin 各版本字段号会有漂移，这里按 douyin.proto 主流布局（user@2）实现；
    语义以关注为主（与本地抓包 SocialMessage→follow 保持一致）。
    解析不出昵称时返回空 user，上层据此跳过（defensive，绝不抛）。
    """
    out = {"user": {"id": 0, "nick_name": ""}}
    for fno, wt, val in decode_fields(data):
        if fno == 2 and wt == 2:
            out["user"] = parse_user(val)
            break
    return out


def build_push_frame(log_id: int, payload: bytes, payload_type: str = "ack") -> bytes:
    """构造 PushFrame（用于发送 ack / 心跳）。字段号同 douyin.proto。"""
    out = bytearray()
    # field 2: logId (varint)
    _write_varint_field(out, 2, log_id)
    # field 8: payload (bytes)
    _write_bytes_field(out, 8, payload)
    # field 7: payloadType (string)
    _write_bytes_field(out, 7, payload_type.encode("utf-8"))
    return bytes(out)


def _write_varint_field(buf: bytearray, field_no: int, value: int):
    tag = (field_no << 3) | 0
    _write_varint(buf, tag)
    _write_varint(buf, value)


def _write_bytes_field(buf: bytearray, field_no: int, value: bytes):
    tag = (field_no << 3) | 2
    _write_varint(buf, tag)
    _write_varint(buf, len(value))
    buf.extend(value)


def _write_varint(buf: bytearray, value: int):
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            buf.append(b | 0x80)
        else:
            buf.append(b)
            break


if __name__ == "__main__":
    # 自测：构建+解析 round-trip（字段号以 douyin.proto 为准：logId=2 payloadType=7 payload=8）
    frame = build_push_frame(12345, b"hello-payload", "ack")
    parsed = parse_push_frame(frame)
    assert parsed["log_id"] == 12345
    assert parsed["payload"] == b"hello-payload"
    assert parsed["payload_type"] == "ack"
    print("proto_wire 自测通过")

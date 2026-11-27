"""Packet's on-demand GPU API (the same routes as the official CLI)."""
from http.client import HTTPSConnection, HTTPException
import json
import re


HOST = "dash.packet.ai"
RELEASED = {"terminated", "deleted", "cancelled", "canceled", "un_subscribed"}
NON_TERMINABLE = RELEASED | {"stopping", "un_subscribing", "terminating"}


class PacketRejected(RuntimeError):
    """A definitive client-side rejection, not a lost mutation response."""


def check_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"pk_live_[A-Za-z0-9_-]{12,200}", value):
        raise ValueError("请在本机输入 Packet GPU 管理 Key（pk_live_ 开头），不是 Token Factory Key。")
    return value


def instance_id(value):
    value = str(value)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", value):
        raise ValueError("实例 ID 无效。")
    return value


def parse_ssh(command):
    if isinstance(command, str):
        address = r"([a-zA-Z0-9_][\w.\-]{0,63})@([A-Za-z0-9][A-Za-z0-9.:\-]{0,254}|\[[0-9a-fA-F:]+\])"
        flags = re.fullmatch(r"ssh\s+-p\s+([0-9]{1,5})\s+" + address, command.strip(), flags=re.ASCII)
        if flags:
            p, user, host = flags.groups()
        else:
            suffix = re.fullmatch(r"ssh\s+" + address + r"(?:\s+-p\s+([0-9]{1,5}))?", command.strip(), flags=re.ASCII)
            if not suffix:
                raise RuntimeError("Packet 的 SSH 地址格式不支持自动填写，请在控制台查看。")
            user, host, p = suffix.groups()
        p = int(p or 22)
        if 1 <= p <= 65535:
            return {"host": host.strip("[]"), "user": user, "port": p}
    raise RuntimeError("SSH 连接信息尚未就绪。")


def clean(value, default="—"):
    return " ".join(value.split())[:160] if isinstance(value, str) and value.strip() else default


def _request(key, path, *, method="GET", payload=None):
    conn = HTTPSConnection(HOST, timeout=15)
    try:
        headers = {"Authorization": "Bearer " + key, "Accept": "application/json"}
        body = json.dumps(payload).encode() if payload is not None else None
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, "/api/v1" + path, body=body, headers=headers)
        with conn.getresponse() as response:
            code = response.status
            if code == 204:
                return {}
            if code in (401, 403):
                raise PacketRejected("Packet GPU 管理 Key 无效或没有权限。")
            if code in (400, 402, 404, 422):
                raise PacketRejected(f"Packet 拒绝请求（HTTP {code}）；请检查钱包、库存和实例权限。")
            if not 200 <= code < 300:
                raise RuntimeError(f"Packet 返回 HTTP {code}；请刷新实例状态后再操作。")
            body = response.read(4 * 1024 * 1024 + 1)
    except (OSError, HTTPException) as exc:
        raise RuntimeError("Packet 请求中断或超时；如果刚执行了开机或终止，请先刷新实例，不会自动重试。") from exc
    finally:
        conn.close()
    if len(body) > 4 * 1024 * 1024:
        raise RuntimeError("Packet 返回数据超过限制。")
    if not body and method == "DELETE":
        return {}
    try:
        result = json.loads(body)
        if isinstance(result, dict) and result.get("success") is not False:
            return result.get("data", result)
    except (ValueError, TypeError):
        pass
    raise RuntimeError("Packet 返回了无法核对的数据；请先在控制台确认结果。")


def launch_options(data):
    if not isinstance(data, dict) or not isinstance(data.get("products"), list):
        raise RuntimeError("无法识别 Packet 库存结构。")
    result = []
    for row in data["products"]:
        if not isinstance(row, dict):
            continue
        name, price, stock = clean(row.get("name")), row.get("pricePerHourCents"), row.get("totalAvailableGpus")
        result.append({"name": name, "vram": row.get("vramGb") if type(row.get("vramGb")) is int else None,
                       "cents": price if type(price) is int and price >= 0 else None,
                       "stock": stock if type(stock) is int and stock >= 0 else None})
    return result


def instances(data):
    if not isinstance(data, dict) or not isinstance(data.get("instances"), list):
        raise RuntimeError("无法识别 Packet 实例列表。")
    result = []
    for row in data["instances"]:
        if not isinstance(row, dict):
            continue
        try:
            identifier = instance_id(row["id"])
        except (KeyError, ValueError):
            continue
        metadata, gpu = row.get("metadata"), row.get("gpu")
        name = (metadata.get("displayName") if isinstance(metadata, dict) else None) or row.get("name")
        result.append({"id": identifier, "name": clean(name), "status": clean(row.get("status")).lower(),
                       "gpu": clean(gpu.get("model") if isinstance(gpu, dict) else None)})
    return result


def management_job(action, key, payload, ctx):
    check_key(key)
    ctx.report("正在联系 Packet GPU 管理接口")
    if action == "refresh":
        from .launch import quotes
        inventory = _request(key, "/launch-options")
        offers = launch_options(inventory)
        try:
            available = quotes(inventory)
        except RuntimeError:
            available = []
        return {"offers": offers, "quotes": available, "instances": instances(_request(key, "/instances"))}
    identifier = instance_id(payload["id"])
    if action == "ssh":
        data = _request(key, f"/instances/{identifier}/connection")
        info = data.get("connection") if isinstance(data, dict) else None
        # Never return the remote login password, even if the provider includes one.
        return {"ssh": parse_ssh(info.get("ssh_command") if isinstance(info, dict) else None)}
    if action == "inspect":
        row = next((row for row in instances(_request(key, "/instances")) if row["id"] == identifier), None)
        return {"instance": row}
    if action == "terminate":
        ctx.check_canceled()
        _request(key, f"/instances/{identifier}", method="DELETE")
        return {"requested": identifier}
    raise ValueError("不支持的 Packet 管理操作。")

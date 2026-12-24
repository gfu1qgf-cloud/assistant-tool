"""Packet's documented v2 on-demand GPU API."""
from http.client import HTTPSConnection, HTTPException
import json
import re


HOST = "dash.packet.ai"
API_PREFIX = "/api/v2"
LAUNCH_OPTIONS = "/instances/launch-options"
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


def _request(key, path, *, method="GET", payload=None, idempotency_key=None):
    conn = HTTPSConnection(HOST, timeout=15)
    try:
        headers = {"Authorization": "Bearer " + key, "Accept": "application/json"}
        body = json.dumps(payload).encode() if payload is not None else None
        if body is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        conn.request(method, API_PREFIX + path, body=body, headers=headers)
        with conn.getresponse() as response:
            code = response.status
            if code == 204:
                return {}
            if code == 401:
                raise PacketRejected("Packet GPU 管理 Key 无效、已撤销或已过期（401）。")
            if code == 403:
                raise PacketRejected("此 Key 或团队角色无权执行该操作（403）。")
            if code in (400, 402, 404, 422):
                raise PacketRejected(f"Packet 拒绝请求（HTTP {code}）；请检查钱包、库存和实例权限。")
            if code == 410:
                raise RuntimeError("Packet 已停用此接口（HTTP 410）；刷新无效，请核对官方 API 版本。")
            if not 200 <= code < 300:
                raise RuntimeError(f"Packet 返回 HTTP {code}；请刷新实例状态后再操作。")
            body = response.read(4 * 1024 * 1024 + 1)
    except (OSError, HTTPException) as exc:
        if method == "GET":
            raise RuntimeError("Packet 查询超时或连接中断，当前实例状态未知；请刷新，不能据此判断已终止或停费。") from exc
        raise RuntimeError("Packet 请求中断或超时；如果刚执行了开机或终止，请先刷新实例，不会自动重试。") from exc
    finally:
        conn.close()
    if len(body) > 4 * 1024 * 1024:
        raise RuntimeError("Packet 返回数据超过限制。")
    if method == "DELETE":
        return {}
    try:
        result = json.loads(body)
        if isinstance(result, dict) and result.get("success") is not False:
            return result
    except (ValueError, TypeError):
        pass
    raise RuntimeError("Packet 返回了无法核对的数据；请先在控制台确认结果。")


def pod(row):
    if not isinstance(row, dict) or row.get("id") is None:
        raise ValueError("Packet 返回了无实例 ID 的记录。")
    state = clean(row.get("state")).lower()
    name = clean(row.get("name"))
    return {"id": instance_id(row["id"]), "name": clean(row.get("display_name"), name),
            "request_name": name, "status": state, "gpu": clean(row.get("product_id"))}


def instances(data):
    if not isinstance(data, dict) or not isinstance(data.get("instances"), list):
        raise RuntimeError("无法识别 Packet 实例列表。")
    result = []
    for row in data["instances"]:
        try:
            result.append(pod(row))
        except ValueError:
            continue
    return result


def ssh_connection(data):
    host = data.get("ip") if isinstance(data, dict) else None
    if not isinstance(host, str) or not host or data.get("unreachable_reason"):
        raise RuntimeError("Packet 尚未提供可用的 SSH 地址，请稍后查询实例。")
    addr = f"[{host}]" if ":" in host else host
    remote_port, user = data.get("port"), data.get("username")
    if type(remote_port) is not int or not isinstance(user, str):
        raise RuntimeError("Packet SSH 连接数据不完整。")
    return parse_ssh(f"ssh -p {remote_port} {user}@{addr}")


def management_job(action, key, payload, ctx):
    check_key(key)
    ctx.report("正在联系 Packet GPU 管理接口")
    if action == "refresh":
        from .launch import catalogue_5090, regional_quotes
        result = {"offers": [], "quotes": [], "instances": []}
        try:
            result["instances"] = instances(_request(key, "/instances"))
        except (RuntimeError, ValueError) as exc:
            result["instance_error"] = str(exc)
        ctx.check_canceled()
        try:
            opts = _request(key, LAUNCH_OPTIONS)
            catalog, products = catalogue_5090(opts)
        except (RuntimeError, ValueError) as exc:
            result["quote_error"] = str(exc)
            return result
        result["offers"] = catalog
        if not catalog:
            result["quote_status"] = "Packet 已返回本账户目录，但没有列出 RTX 5090；当前没有可下单报价。"
            return result
        if not products:
            result["quote_status"] = "Packet 目录有 5090，但没有符合单张 32 GB 按小时开机条件的商品，见库存表。"
            return result
        try:
            result["quotes"] = regional_quotes(opts, products, key, _request)
        except (RuntimeError, ValueError) as exc:
            result["quote_error"] = str(exc)
        matched = {row["product"] for row in result["quotes"]}
        for item in catalog:
            if item["product"] not in matched and item["status"] == "等待地区库存":
                item["status"] = "地区库存未确认"
        result["offers"] = [item for item in catalog if item["product"] not in matched]
        result["offers"].extend({**item, "name": "RTX 5090 · " + item["region"], "vram": 32,
                                 "status": "有货" if item["stock"] else "无余量"}
                                for item in result["quotes"])
        if not result["quotes"]:
            result["quote_status"] = "目录有 5090 报价，但没有核实任何地区的余量，未开放开机。"
        elif not any(row["stock"] > 0 for row in result["quotes"]):
            result["quote_status"] = "Packet 已核实表中各地区余量为 0；未核实的地区不能下单。"
        if not isinstance(opts.get("sshKeys"), list) or opts["sshKeys"]:
            result["launch_block"] = "不能确认账户 SSH 公钥列表为空，未开放开机。"
        return result
    identifier = instance_id(payload["id"])
    if action == "ssh":
        # Never return the remote login password, even if the provider includes one.
        return {"ssh": ssh_connection(_request(key, f"/instances/{identifier}/connection"))}
    if action == "inspect":
        row = pod(_request(key, f"/instances/{identifier}"))
        if row["id"] != identifier:
            raise RuntimeError("Packet 返回了另一个实例，操作已停止。")
        return {"instance": row}
    if action == "terminate":
        ctx.check_canceled()
        _request(key, f"/instances/{identifier}", method="DELETE")
        return {"requested": identifier}
    raise ValueError("不支持的 Packet 管理操作。")

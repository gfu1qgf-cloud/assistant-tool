"""Explicitly confirmed, journaled one-card on-demand launch. No blind POST retry."""
import base64
import binascii
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from uuid import uuid4
from urllib.parse import urlencode

from .gpu import LAUNCH_OPTIONS, PacketRejected, RELEASED, _request, check_key, clean, instance_id, instances, management_job


MODEL = re.compile(r"(?:NVIDIA\s+)?(?:GeForce\s+)?RTX\s*5090", re.I)
HOURLY = {"hourly", "payg", "pay_as_you_go", "on_demand", "ondemand", "per_hour", "usage"}


def _code(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_.:-]{1,120}", value))


def products_5090(data):
    if not isinstance(data.get("products"), list) or not isinstance(data.get("regions"), list):
        raise RuntimeError("Packet 未返回可核对的 v2 商品与地区。")
    products = {}
    for product in data["products"]:
        if not isinstance(product, dict):
            continue
        names = [clean(product.get(field)) for field in ("name", "gpuFamily")]
        if not any(MODEL.fullmatch(name) for name in names):
            continue
        identifier, service = product.get("id"), product.get("serviceId")
        cents, hold = product.get("pricePerHourCents"), product.get("minimumCents")
        billing = re.sub(r"[-\s]+", "_", clean(product.get("billingType")).casefold())
        if (not _code(identifier) or not _code(service) or type(cents) is not int or not 0 < cents < 100000
                or billing not in HOURLY or product.get("vramGb") != 32
                or type(product.get("gpuCount")) is not int or product["gpuCount"] != 1
                or product.get("preorder") is not False or product.get("available") is False):
            continue
        item = {"product": identifier, "service": service, "cents": cents,
                "hold": max((cents + 1) // 2, hold) if type(hold) is int else (cents + 1) // 2}
        if identifier in products and products[identifier] != item:
            raise RuntimeError("Packet 同一个 5090 商品返回不同价格，已停止开机。")
        products[identifier] = item
    return list(products.values())


def inventory_5090(key, request):
    data = request(key, LAUNCH_OPTIONS)
    products = products_5090(data)
    if not products:
        return data, []
    query = urlencode([("serviceId", value) for value in sorted({item["service"] for item in products})])
    availability = request(key, "/instances/category-check?" + query)
    slots, services = availability.get("freeSlots"), availability.get("compatibleServiceIds")
    if (availability.get("checkFailed", False) is not False or not isinstance(slots, dict)
            or not isinstance(services, list)):
        raise RuntimeError("Packet 库存检查不完整。暂不显示为有货，也不会提交开机。")
    regions = {}
    for region in data["regions"]:
        if not isinstance(region, dict) or type(region.get("id")) is not int or region["id"] < 1:
            continue
        label = clean(region.get("name"), "")
        if label:
            regions[region["id"]] = label
    result = []
    for product in products:
        by_region = slots.get(product["service"])
        if product["service"] not in services or not isinstance(by_region, dict):
            continue
        for region, label in sorted(regions.items()):
            count = by_region.get(str(region))
            if type(count) is int and count >= 0:
                result.append({**product, "region_id": region, "region": label, "stock": count})
    return data, result


def _pod_key(launch_id):
    executable = shutil.which("ssh-keygen")
    if not executable:
        raise RuntimeError("未找到本机 OpenSSH 的 ssh-keygen，未提交开机。")
    directory = Path.home() / ".ssh" / "packet-video"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = directory / launch_id
    if identity.exists() or identity.with_suffix(".pub").exists():
        raise RuntimeError("专用 SSH 文件已存在，未覆盖、未提交开机。")
    try:
        subprocess.run([executable, "-q", "-t", "ed25519", "-N", "", "-C", launch_id, "-f", str(identity)],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=12, check=True)
        public = identity.with_suffix(".pub").read_text(encoding="ascii")
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise RuntimeError("无法生成专用 SSH 密钥，未提交开机。") from exc
    return str(identity), public


def public_line(public):
    parts = public.split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519" or not re.fullmatch(r"[A-Za-z0-9+/]{68}", parts[1]):
        raise ValueError("实例 SSH 公钥无效；未提交开机。")
    try:
        raw = base64.b64decode(parts[1], validate=True)
    except binascii.Error as exc:
        raise ValueError("实例 SSH 公钥无效；未提交开机。") from exc
    if not raw.startswith(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20") or len(raw) != 51:
        raise ValueError("实例 SSH 公钥无效；未提交开机。")
    return f"ssh-ed25519 {parts[1]}"


def read_receipt(file):
    try:
        data = file.read_json()
    except FileNotFoundError:
        return None
    if (not isinstance(data, dict) or not re.fullmatch(r"assistant-5090-[a-f0-9]{20}", str(data.get("name")))
            or not isinstance(data.get("identity"), str) or not Path(data["identity"]).is_absolute()):
        raise RuntimeError("上次开机记录无法读取。请先核对云端实例，避免重复计费。")
    if data.get("id") is not None:
        instance_id(data["id"])
    return data


def reconcile(rows, receipt):
    if not receipt:
        return None
    if receipt.get("id") is not None:
        return next((row for row in rows if row["id"] == receipt["id"] and row["request_name"] == receipt["name"]), None)
    matching = [row for row in rows if row["request_name"] == receipt["name"]]
    return matching[0] if len(matching) == 1 else None


def boot_5090(key, payload, ctx, journal):
    check_key(key)
    if payload.get("confirmed") is not True:
        raise ValueError("未确认本次开机，未提交。")
    if read_receipt(journal):
        raise RuntimeError("上一笔开机未核对，请先刷新实例，避免重复计费。")
    approved = payload["quote"]
    if not _code(approved.get("product")) or type(approved.get("region_id")) is not int:
        raise ValueError("报价未完整确认，未提交开机。")
    ctx.report("正在核对 5090 实时库存、费率和已有实例")
    rows = instances(_request(key, "/instances"))
    if any(row["status"] not in RELEASED and (row["request_name"].startswith("assistant-5090-")
                                             or "5090" in row["gpu"]) for row in rows):
        raise RuntimeError("账户已有未释放的 5090。请先使用或终止该实例，不会再租一台。")
    options, fresh_quotes = inventory_5090(key, _request)
    if not isinstance(options.get("sshKeys"), list) or options["sshKeys"]:
        raise RuntimeError("账户 SSH 公钥列表不为空或无法验证；未开机，也未修改账户公钥。")
    fresh = next((row for row in fresh_quotes if row["product"] == approved["product"]
                  and row["region_id"] == approved["region_id"]), None)
    if not fresh or not fresh["stock"] or any(fresh[key] != approved.get(key) for key in ("cents", "hold", "region", "service")):
        raise RuntimeError("库存、地区或费率已变化；未开机。请刷新并重新确认报价。")
    name = "assistant-5090-" + uuid4().hex[:20]
    identity, public = _pod_key(name)
    public_line(public)
    request = {"name": name, "product_id": fresh["product"], "region_id": fresh["region_id"],
               "ssh_key_ids": [], "shared_volume_ids": []}
    ctx.report("正在提交一次按小时开机请求")
    idem = str(uuid4())
    state = {"name": name, "identity": identity, "id": None, "idempotency_key": idem}
    try:
        with journal.open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(state, ensure_ascii=False))
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as exc:
        raise RuntimeError("另一处已经提交或正在核对开机，未重复开机。") from exc
    # An uncertain outcome must keep the receipt, even across a program restart.
    try:
        result = _request(key, "/instances", method="POST", payload=request, idempotency_key=idem)
    except PacketRejected:
        journal.unlink(missing_ok=True)
        raise
    if not isinstance(result, dict) or result.get("id") is None:
        raise RuntimeError("未收到可核对的实例 ID，请刷新实例列表，不要重复开机。")
    state["id"] = instance_id(result["id"])
    journal.write_json(state)
    return {"booted": state}


def refresh_launch(key, payload, ctx, journal):
    result = management_job("refresh", key, payload, ctx)
    try:
        receipt = read_receipt(journal)
    except (OSError, ValueError, RuntimeError):
        result["launch_warning"] = "上次开机记录无法读取；先核对上面的实例列表，再决定是否解除。"
        return result
    result["launch_pending"] = receipt is not None
    row = reconcile(result["instances"], receipt)
    if row:
        result["launch_row"] = row
        if row["status"] in {"running", "active"}:
            try:
                result["launched_ssh"] = {**management_job("ssh", key, {"id": row["id"]}, ctx)["ssh"],
                                          "identity": receipt["identity"]}
            except RuntimeError:
                pass   # Provisioning may lag behind the instance status.
    return result

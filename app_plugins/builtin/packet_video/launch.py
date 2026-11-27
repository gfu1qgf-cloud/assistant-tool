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

from .gpu import PacketRejected, RELEASED, _request, check_key, clean, instance_id, instances, management_job


MODEL = re.compile(r"(?:NVIDIA\s+)?(?:GeForce\s+)?RTX\s*5090", re.I)


def _pool_id(raw):
    if type(raw) is int and 0 < raw <= 2**53 - 1:
        return raw
    if isinstance(raw, str) and re.fullmatch(r"[1-9][0-9]{0,14}", raw):
        return int(raw)
    return None


def quotes(data):
    if (not isinstance(data, dict) or not isinstance(data.get("products"), list)
            or not isinstance(data.get("pools"), list)):
        raise RuntimeError("Packet 没有返回可核对的 GPU 报价与资源池。")
    selected = {}
    ambiguous = set()
    for product in data["products"]:
        if not isinstance(product, dict) or not MODEL.fullmatch(clean(product.get("name"))) or product.get("vramGb") != 32:
            continue
        cents, total, ids = (product.get(key) for key in ("pricePerHourCents", "totalAvailableGpus", "poolIds"))
        if type(cents) is not int or not 0 < cents < 100000 or type(total) is not int or total < 0 or not isinstance(ids, list):
            continue
        valid_ids = {_pool_id(value) for value in ids} - {None}
        for pool in data["pools"]:
            if not isinstance(pool, dict):
                continue
            identifier, stock = _pool_id(pool.get("id")), pool.get("available_gpus")
            if identifier not in valid_ids or type(stock) is not int or stock < 0:
                continue
            region = clean(pool.get("region") or pool.get("location") or pool.get("name"), "未公布")
            item = {"pool": identifier, "wire_pool": pool["id"], "region": region, "cents": cents, "stock": min(stock, total)}
            if identifier in selected and selected[identifier] != item:
                ambiguous.add(identifier)
            selected[identifier] = item
    return [selected[identifier] for identifier in sorted(selected) if identifier not in ambiguous]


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


def _startup_script(public):
    parts = public.split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519" or not re.fullmatch(r"[A-Za-z0-9+/]{68}", parts[1]):
        raise ValueError("实例 SSH 公钥无效；未提交开机。")
    try:
        raw = base64.b64decode(parts[1], validate=True)
    except binascii.Error as exc:
        raise ValueError("实例 SSH 公钥无效；未提交开机。") from exc
    if not raw.startswith(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20") or len(raw) != 51:
        raise ValueError("实例 SSH 公钥无效；未提交开机。")
    # Startup code is fixed; the only interpolated data is a validated public key.
    key = f"ssh-ed25519 {parts[1]}"
    return ('#!/bin/bash\nset -eu\n'
            'home="$(getent passwd ubuntu | cut -d: -f6)"\n[ -n "$home" ]\n'
            'group="$(id -gn ubuntu)"\n'
            'if [ "$(id -u)" = 0 ]; then\n'
            '  install -d -o ubuntu -g "$group" -m 700 "$home/.ssh"\n'
            '  touch "$home/.ssh/authorized_keys"\n'
            '  chown ubuntu:"$group" "$home/.ssh/authorized_keys"\n'
            'else\n'
            '  [ "$(id -un)" = ubuntu ]\n'
            '  mkdir -p -m 700 "$home/.ssh"\n'
            '  touch "$home/.ssh/authorized_keys"\n'
            'fi\n'
            'chmod 600 "$home/.ssh/authorized_keys"\n'
            f"key='{key}'\n"
            'grep -Fxq "$key" "$home/.ssh/authorized_keys" || printf "\\n%s\\n" "$key" >> "$home/.ssh/authorized_keys"\n')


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
        return next((row for row in rows if row["id"] == receipt["id"] and row["name"] == receipt["name"]), None)
    matching = [row for row in rows if row["name"] == receipt["name"]]
    return matching[0] if len(matching) == 1 else None


def boot_5090(key, payload, ctx, journal):
    check_key(key)
    if payload.get("confirmed_no_account_keys") is not True:
        raise ValueError("未确认账户级 SSH 公钥列表为空，未提交开机。")
    if read_receipt(journal):
        raise RuntimeError("上一笔开机未核对，请先刷新实例，避免重复计费。")
    approved = payload["quote"]
    if type(approved.get("pool")) is not int or type(approved.get("cents")) is not int or not isinstance(approved.get("region"), str):
        raise ValueError("报价未完整确认，未提交开机。")
    ctx.report("正在核对 5090 实时库存、费率和已有实例")
    rows = instances(_request(key, "/instances"))
    if any(row["status"] not in RELEASED and (row["name"].startswith("assistant-5090-")
                                             or MODEL.fullmatch(row["gpu"])) for row in rows):
        raise RuntimeError("账户已有未释放的 5090。请先使用或终止该实例，不会再租一台。")
    fresh = next((item for item in quotes(_request(key, "/launch-options")) if item["pool"] == approved["pool"]), None)
    if not fresh or not fresh["stock"] or fresh["cents"] != approved["cents"] or fresh["region"] != approved["region"]:
        raise RuntimeError("库存、地区或费率已变化；未开机。请刷新并重新确认报价。")
    name = "assistant-5090-" + uuid4().hex[:20]
    identity, public = _pod_key(name)
    request = {"name": name, "pool_id": fresh["wire_pool"], "vgpus": 1, "startup_script": _startup_script(public)}
    ctx.report("正在提交一次按小时开机请求")
    state = {"name": name, "identity": identity, "id": None}
    try:
        with journal.open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(state, ensure_ascii=False))
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as exc:
        raise RuntimeError("另一处已经提交或正在核对开机，未重复开机。") from exc
    # An uncertain outcome must keep the receipt, even across a program restart.
    try:
        result = _request(key, "/instances", method="POST", payload=request)
    except PacketRejected:
        journal.unlink(missing_ok=True)
        raise
    if not isinstance(result, dict) or result.get("instance_id") is None:
        raise RuntimeError("未收到可核对的实例 ID，请刷新实例列表，不要重复开机。")
    state["id"] = instance_id(result["instance_id"])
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

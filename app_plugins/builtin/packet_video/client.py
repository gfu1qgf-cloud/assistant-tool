"""OpenSSH loopback forwarding and a small, deliberately private ComfyUI client."""
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
import ipaddress
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import subprocess
import tempfile
import time
from urllib.parse import urlencode
from uuid import UUID, uuid4
from model.AppDataStorage import data_file, data_io


class ComfyError(RuntimeError):
    pass


class ConnectionLost(ComfyError):
    pass


def port(value):
    number = int(value)
    if not 1 <= number <= 65535:
        raise ValueError("端口必须在 1–65535。")
    return number


def _ssh_endpoint(profile):
    host, user = profile["host"].strip(), profile["user"].strip()
    try:
        local_host = ipaddress.ip_address(host)
        valid = "%" not in host and not (local_host.is_multicast or local_host.is_unspecified)
    except ValueError:
        valid = len(host) <= 253 and bool(re.fullmatch(
            r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*", host))
    if not valid or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}", user):
        raise ValueError("填写 SSH 的 IP/主机和用户名，不要粘贴整条命令。")
    key = Path(profile["identity"]).expanduser()
    if not profile["identity"] or not key.is_absolute() or not key.is_file() or key.suffix.casefold() == ".pub":
        raise ValueError("请选择本机专用 SSH 私钥文件。这里只保存路径，不读取或上传私钥内容。")
    local_pin = key.with_suffix(".known_hosts")
    use_local_pin = (key.parent.resolve() == (Path.home() / ".ssh" / "packet-video").resolve()
                     and bool(re.fullmatch(r"assistant-5090-[a-f0-9]{20}", key.name))
                     and local_pin.is_file() and not local_pin.is_symlink())
    trust = ["-o", f'UserKnownHostsFile="{local_pin}"', "-o", "GlobalKnownHostsFile=none",
             "-o", "UpdateHostKeys=no"] if use_local_pin else []
    return (["-F", "none", "-T", "-p", str(port(profile["ssh_port"])),
             "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
             "-o", "ForwardAgent=no", "-o", "ConnectTimeout=10",
             "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2", "-i", str(key), *trust],
            ["-l", user, "--", host])


def ssh_arguments(profile, local_port):
    common, target = _ssh_endpoint(profile)
    return [*common, "-v", "-N", "-o", "ExitOnForwardFailure=yes",
            "-L", f"127.0.0.1:{port(local_port)}:127.0.0.1:{port(profile['comfy_port'])}", *target]


def ssh_deployment_arguments(profile):
    common, target = _ssh_endpoint(profile)
    return [*common, "-o", "ClearAllForwardings=yes", "-o", "PasswordAuthentication=no",
            "-o", "KbdInteractiveAuthentication=no", *target]


def ssh_failure(log):
    message = _read_log(log).lower()
    if b"host key verification failed" in message or b"remote host identification has changed" in message:
        return "SSH 主机指纹未信任或已变化。请核对控制台指纹后通过 OpenSSH 确认；插件不会跳过验证。"
    if b"permission denied" in message:
        return "SSH 公钥认证失败。请检查用户名、实例上安装的公钥及本机私钥；加密私钥可交由 ssh-agent 解锁。"
    return "SSH 隧道未建立。请核对主机、SSH 端口、实例状态和远端 ComfyUI 是否已启动。"


def _read_log(path):
    with data_file(path).open("rb") as stream:
        return stream.read(32768)


@contextmanager
def tunnel(profile, ctx):
    executable = shutil.which("ssh")
    if not executable:
        raise ComfyError("未找到 OpenSSH 客户端（ssh）。")
    with socket.socket() as local:
        local.bind(("127.0.0.1", 0))
        local_port = local.getsockname()[1]
    ctx.report("正在建立 SSH 隧道")
    with data_io.TemporaryDirectory(prefix="packet-ssh-") as scratch:
        log = Path(scratch) / "ssh.log"
        with data_file(log).open("wb") as writer:
            proc = subprocess.Popen([executable, *ssh_arguments(profile, local_port)], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=writer,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            client = ComfyClient(local_port)
            until = time.monotonic() + 16
            while time.monotonic() < until:
                ctx.check_canceled()
                if proc.poll() is not None:
                    raise ComfyError(ssh_failure(log))
                if b"new port-listener" not in _read_log(log):
                    time.sleep(0.20)
                    continue
                try:
                    info = client.read_json("/system_stats", timeout=1.5)
                except ConnectionLost:
                    time.sleep(0.25)
                    continue
                if not isinstance(info.get("system"), dict) or not isinstance(info.get("devices"), list):
                    raise ComfyError("连接目标不是可识别的 ComfyUI 服务。")
                if proc.poll() is not None:
                    raise ComfyError(ssh_failure(log))
                yield client, info
                return
            raise ComfyError(ssh_failure(log))
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)


class ComfyClient:
    def __init__(self, local_port):
        self.port = port(local_port)

    @contextmanager
    def response(self, route, *, method="GET", body=None, mime=None, timeout=12):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            try:
                conn.request(method, route, body=body, headers={"Content-Type": mime} if mime else {})
                incoming = conn.getresponse()
            except (OSError, HTTPException) as exc:
                raise ConnectionLost("ComfyUI 连接中断或超时。") from exc
            with incoming as response:
                if response.status != 200:
                    raise ComfyError(f"ComfyUI 返回 HTTP {response.status}（{route.partition('?')[0]}）。")
                yield response
        finally:
            conn.close()

    @staticmethod
    def _read(response, size):
        try:
            return response.read(size)
        except (OSError, HTTPException) as exc:
            raise ConnectionLost("ComfyUI 传输中断或超时。") from exc

    def read_json(self, route, **options):
        with self.response(route, **options) as response:
            data = self._read(response, 8 * 1024 * 1024 + 1)
        if len(data) > 8 * 1024 * 1024:
            raise ComfyError("ComfyUI 状态数据超过限制。")
        try:
            result = json.loads(data)
        except ValueError as exc:
            raise ComfyError("ComfyUI 未返回有效的 JSON。") from exc
        if not isinstance(result, dict):
            raise ComfyError("ComfyUI 状态结构不可识别。")
        return result

    def upload(self, filename):
        path = Path(filename)
        extension = path.suffix.casefold()
        if extension not in {".png", ".jpg", ".jpeg", ".webp"}:
            raise ValueError("参考图仅支持 PNG、JPEG、WebP。")
        with data_file(path).open("rb") as stream:
            image = stream.read(24 * 1024 * 1024 + 1)
        if not 0 < len(image) <= 24 * 1024 * 1024:
            raise ValueError("参考图为空或超过 24 MB。")
        name, boundary = f"packet-{uuid4().hex}{extension}", uuid4().hex
        head = f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{name}"\r\n\r\n'
        tail = f"\r\n--{boundary}--\r\n"
        data = self.read_json("/upload/image", method="POST", body=head.encode() + image + tail.encode(),
                              mime=f"multipart/form-data; boundary={boundary}", timeout=45)
        if data.get("name") != name or data.get("subfolder") not in (None, "") or data.get("type") != "input":
            raise ComfyError("远端未确认本次上传的参考图。")
        return name

    def submit(self, graph, prompt_id):
        payload = {"prompt": graph, "prompt_id": prompt_id, "client_id": prompt_id}
        data = self.read_json("/prompt", method="POST", body=json.dumps(payload).encode(), mime="application/json")
        try:
            return str(UUID(str(data.get("prompt_id"))))
        except (ValueError, TypeError) as exc:
            raise ComfyError("未收到可核对的任务 ID；为防止重复生成，不会自动重提。") from exc

    def download(self, item, stream, ctx):
        with self.response("/view?" + urlencode(item), timeout=40) as response:
            header = response.getheader("Content-Length")
            expected = int(header) if header and header.isdecimal() else None
            limit = 512 * 1024 * 1024
            if expected is not None and not 0 < expected <= limit:
                raise ComfyError("成品为空或超过 512 MB。")
            total, last_percent = 0, -1
            while chunk := self._read(response, 128 * 1024):
                ctx.check_canceled()
                total += len(chunk)
                if total > limit:
                    raise ComfyError("成品超过 512 MB。")
                stream.write(chunk)
                percent = min(98, total * 100 // expected) if expected else None
                if percent != last_percent:
                    ctx.report("正在下载成品", percent)
                    last_percent = percent
            if not total or (expected is not None and expected != total):
                raise ComfyError("成品传输不完整，可以重新收取，无需重生成。")


def output_item(record, node):
    status = record.get("status", {})
    if not isinstance(status, dict) or status.get("status_str") != "success" or status.get("completed") is not True:
        raise ComfyError("远端任务未成功完成；请在该实例的 ComfyUI 查看失败节点。")
    outputs = record.get("outputs", {})
    value = outputs.get(node, {}) if isinstance(outputs, dict) else {}
    items = set()
    for entries in value.values() if isinstance(value, dict) else ():
        for item in entries if isinstance(entries, list) else ():
            if not isinstance(item, dict) or item.get("type") != "output":
                continue
            name, folder = item.get("filename"), item.get("subfolder", "")
            if (not isinstance(name, str) or not name.lower().endswith(".mp4") or len(name) > 255
                    or not isinstance(folder, str) or len(folder) > 512
                    or any(mark in (name + folder) for mark in ("\\", ":", "\x00"))
                    or "/" in name or folder.startswith("/") or ".." in PurePosixPath(folder).parts):
                continue
            items.add((name, folder))
    if len(items) != 1:
        raise ComfyError("此任务的选定输出节点未返回唯一 MP4，不会下载其他任务或任意选择。")
    name, folder = items.pop()
    return {"filename": name, "subfolder": folder, "type": "output"}

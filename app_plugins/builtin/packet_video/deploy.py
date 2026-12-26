"""Deploy to an existing, strictly verified Packet pod."""
from pathlib import Path
from queue import Empty, Queue
import re
import shlex
import shutil
import subprocess
import threading
import time

from .client import ComfyError, port, ssh_deployment_arguments
from .gpu import management_job
from .ltx_models import FILES, MODEL, REVISION, check_token, verify_access


SSH_COMMAND = "env -u BASH_ENV -u ENV bash -c 'set +x; IFS= read -r HF_TOKEN || exit 70; export HF_TOKEN; exec bash -s'"
PROGRESS = {
    b"LTX_ENV": "正在准备 ComfyUI 与 CUDA 环境",
    b"LTX_MODELS": "正在下载官方 LTX‑2.5 权重（已有文件可续用）",
    b"LTX_START": "正在启动仅监听本机的 ComfyUI",
}
ERRORS = {
    b"LTX_GPU": "这台实例未识别到 RTX 5090，未安装。",
    b"LTX_LOCKED": "该实例已有部署任务，未重复执行。",
    b"LTX_DISK": "实例空闲磁盘不足 45 GB，未下载权重。",
    b"LTX_DENIED": "实例端被 Hugging Face 拒绝下载，请核对授权。",
    b"LTX_PORT": "ComfyUI 端口已有其他服务，未停止或覆盖。",
    b"LTX_BOOT": "ComfyUI 启动未成功，请查实例内 comfyui.log。",
    b"LTX_FAILED": "部署未完成，请查实例内 ~/packet-ltx-test/deploy.log 或 deploy-models.log。",
}

RECIPE = r'''set +x
set -Eeuo pipefail
umask 077
token="$HF_TOKEN"
unset HF_TOKEN HF_DEBUG
exec 3>&1
trap 'echo LTX_FAILED >&3' ERR
base="$HOME/packet-ltx-test"
test ! -L "$base"
install -d -m 700 "$base"
cd "$base"
exec 9>deploy.lock
flock -n 9 || { echo LTX_LOCKED >&3; exit 17; }
exec >deploy.log 2>&1
if ! nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits |
        awk -F, '$1=="NVIDIA GeForce RTX 5090" && $2>=30000 {ok=1} END {exit !ok}'; then
    echo LTX_GPU >&3; exit 18
fi
echo LTX_ENV >&3
if [ ! -f ComfyUI/main.py ]; then
    stage=$(mktemp -d -p "$base" comfy-stage.XXXXXXXX)
    curl --proto '=https' --tlsv1.2 -fsS --connect-timeout 12 --max-time 90 \
        -o "$stage/comfy.tar.gz" https://codeload.github.com/Comfy-Org/ComfyUI/tar.gz/refs/tags/v0.46.0
    mkdir "$stage/ComfyUI"
    tar -xzf "$stage/comfy.tar.gz" -C "$stage/ComfyUI" --strip-components=1 --no-same-owner --no-same-permissions
    test -f "$stage/ComfyUI/main.py"
    mv -T -- "$stage/ComfyUI" "$base/ComfyUI"
    rm -f -- "$stage/comfy.tar.gz"
    rmdir -- "$stage"
fi
rp=@@PORT@@
health="http://127.0.0.1:$rp/system_stats"
healthy() { curl --noproxy '*' -fsS --max-time 2 "$health" >/dev/null 2>&1; }
owned() {
    pid=$(cat comfyui.pid 2>/dev/null || true)
    [[ "$pid" =~ ^[0-9]+$ ]] && [ "$(readlink -- "/proc/$pid/cwd" || true)" = "$base/ComfyUI" ]
}
if healthy && ! owned; then echo LTX_PORT >&3; exit 19; fi
if [ ! -x .venv/bin/python ]; then python3 -m venv --without-pip .venv; fi
py="$base/.venv/bin/python"
if ! "$py" -m pip --version >/dev/null 2>&1; then
    curl --proto '=https' --tlsv1.2 -fsS --connect-timeout 12 --max-time 45 \
        -o get-pip.py https://bootstrap.pypa.io/get-pip.py
    "$py" get-pip.py --no-input --no-cache-dir --index-url https://pypi.org/simple
fi
if ! "$py" -c 'import torch, torchvision, torchaudio; assert torch.cuda.is_available()' >/dev/null 2>&1; then
    timeout 10m "$py" -m pip install --no-input --no-cache-dir --retries 1 --timeout 20 --progress-bar off \
        --only-binary=:all: --index-url https://download.pytorch.org/whl/cu130 torch torchvision torchaudio
fi
if [ ! -x .venv/bin/hf ] || ! "$py" -c 'import aiohttp, av, transformers, safetensors'; then
    timeout 7m "$py" -m pip install --no-input --no-cache-dir --retries 1 --timeout 20 --progress-bar off \
        --index-url https://pypi.org/simple -r ComfyUI/requirements.txt huggingface_hub
fi
"$py" -c 'import torch; x=torch.ones((32,32),device="cuda"); assert (x@x).sum().item()==32768'
set -- @@FILES@@
echo LTX_MODELS >&3
for asset; do
    if [ ! -s "$base/ComfyUI/models/$asset" ]; then
        free=$(df -PB1 "$base" | awk 'NR==2 {print $4}')
        if [ "$free" -lt 45000000000 ]; then echo LTX_DISK >&3; exit 20; fi
        break
    fi
done
if ! HF_TOKEN="$token" HF_ENDPOINT=https://huggingface.co HF_HUB_VERBOSITY=warning HF_HUB_DISABLE_TELEMETRY=1 \
        HF_HUB_DISABLE_PROGRESS_BARS=1 HF_HOME="$base/hf-cache" HF_HUB_DOWNLOAD_TIMEOUT=60 \
        timeout --kill-after=15s 35m "$base/.venv/bin/hf" download @@MODEL@@ --revision @@REVISION@@ \
        --local-dir "$base/ComfyUI/models" --max-workers 3 "$@" >deploy-models.log 2>&1; then
    unset token
    if grep -Eqi 'GatedRepoError|HTTP (401|403)|(401|403) Client Error' deploy-models.log; then
        echo LTX_DENIED >&3; exit 21
    fi
    echo LTX_FAILED >&3; exit 22
fi
unset token
echo LTX_START >&3
if healthy; then
    if owned; then echo LTX_READY >&3; exit 0; fi
    echo LTX_PORT >&3; exit 19
fi
(
    cd ComfyUI
    nohup "$py" main.py --listen 127.0.0.1 --port "$rp" --disable-auto-launch --disable-api-nodes \
        >../comfyui.log 2>&1 < /dev/null 3>&- 9>&- &
    echo "$!" > ../comfyui.pid
)
for attempt in $(seq 1 35); do
    if healthy && owned; then echo LTX_READY >&3; exit 0; fi
    sleep 2
done
echo LTX_BOOT >&3; exit 23
'''


def recipe(comfy_port):
    return (RECIPE.replace("@@PORT@@", str(port(comfy_port)))
            .replace("@@FILES@@", " ".join(map(shlex.quote, FILES)))
            .replace("@@MODEL@@", shlex.quote(MODEL)).replace("@@REVISION@@", REVISION))


def check_target(packet_key, identifier, profile, ctx):
    live = management_job("ssh", packet_key, {"id": identifier}, ctx)["ssh"]
    if (live["host"].casefold(), live["port"], live["user"]) != (
            profile["host"].casefold(), port(profile["ssh_port"]), profile["user"]):
        raise ComfyError("所选实例与「图生视频」的 SSH 地址不一致。先填入正确的实例地址；未发送 Token。")
    key = Path(profile["identity"]).resolve()
    if key.parent != (Path.home() / ".ssh" / "packet-video").resolve() or not re.fullmatch(
            r"assistant-5090-[a-f0-9]{20}", key.name):
        raise ComfyError("一键部署仅发送 Token 给使用专用 SSH 公钥的 Packet 实例。")


def deploy_environment(packet_key, identifier, profile, token, ctx):
    token = check_token(token)
    args = ssh_deployment_arguments(profile)
    executable = shutil.which("ssh")
    if not executable:
        raise ComfyError("未找到 OpenSSH 客户端（ssh）。")
    check_target(packet_key, identifier, profile, ctx)
    verify_access(token, ctx)
    ctx.check_canceled()
    ctx.report("正在连接已核对主机指纹的 Packet 实例")
    proc = subprocess.Popen([executable, *args, SSH_COMMAND], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    events = Queue()

    def send_secret():
        try:
            with proc.stdin:
                proc.stdin.write((token + "\n" + recipe(profile["comfy_port"])).encode("ascii"))
        except OSError:
            pass  # SSH errors are handled separately; never print stdin.

    def listen():
        seen = set()
        try:
            with proc.stdout:
                while line := proc.stdout.readline(8192):
                    event = line.strip()
                    if event not in PROGRESS and event not in ERRORS and event != b"LTX_READY":
                        lowered = event.lower()
                        if b"host key verification failed" in lowered or b"remote host identification has changed" in lowered:
                            event = b"HOST_KEY"
                        elif b"permission denied" in lowered:
                            event = b"PUBLIC_KEY"
                        else:
                            continue
                    if event not in seen:
                        seen.add(event)
                        events.put(event)
        finally:
            events.put(None)

    writer = threading.Thread(target=send_secret, daemon=True)
    reader = threading.Thread(target=listen, daemon=True)
    writer.start()
    reader.start()
    try:
        ready, error = False, None
        expires = time.monotonic() + 60 * 55
        while time.monotonic() < expires:
            ctx.check_canceled()
            try:
                event = events.get(timeout=0.25)
            except Empty:
                continue
            if event is None:
                break
            if event in PROGRESS:
                ctx.report(PROGRESS[event])
            elif event in ERRORS:
                error = ERRORS[event]
            elif event == b"LTX_READY":
                ready = True
            elif event == b"HOST_KEY":
                error = "SSH 主机未信任或指纹已变化；未发送 Token。请独立核对指纹。"
            elif event == b"PUBLIC_KEY":
                error = "实例未接受本机专用公钥；未发送 Token。"
        if ready:
            try:
                if proc.wait(timeout=3) == 0:
                    return {"model_deployed": True}
            except subprocess.TimeoutExpired:
                pass
        raise ComfyError(error or "部署连接中断或超时。可以重新部署已有实例，不会开新 GPU。")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        writer.join(timeout=1)
        reader.join(timeout=1)

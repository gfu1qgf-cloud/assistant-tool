"""Check the exact official LTX assets before making any paid request."""
from http.client import HTTPException, HTTPSConnection
import re
from urllib.parse import urlsplit


HUB = "huggingface.co"
MODEL = "Lightricks/LTX-2.5"
REVISION = "69ecadd4932572caf956135d41cbcdbd697aa442"
LICENSE_URL = f"https://{HUB}/{MODEL}"
TOKEN_URL = f"https://{HUB}/settings/tokens"
FILES = (
    "diffusion_models/ltx-2.5-22b-distilled-transformer-comfy-int8-convrot.safetensors",
    "text_encoders/gemma4-12b-with-proj-ltx-2.5-comfy-int8-convrot.safetensors",
    "vae/ltx-2.5-video-vae-conv-bf16.safetensors",
    "vae/ltx-2.5-audio-vae-bf16.safetensors",
    "latent_upscale_models/ltx-2.5-latent-spatial-upscaler-x2-bf16-1.0.safetensors",
)
class ModelAccessError(RuntimeError):
    pass


def check_token(token):
    if not isinstance(token, str) or not re.fullmatch(r"hf_[A-Za-z0-9_-]{12,250}", token):
        raise ModelAccessError("请先在「模型下载授权」填入 Hugging Face 的只读 Token。")
    return token


def _file_head(token, name):
    conn = HTTPSConnection(HUB, timeout=7)
    try:
        conn.request("HEAD", f"/{MODEL}/resolve/{REVISION}/{name}",
                     headers={"Authorization": "Bearer " + token, "Accept": "application/octet-stream"})
        with conn.getresponse() as response:
            redirect = response.status in (301, 302, 303, 307, 308)
            # For a CDN redirect Content-Length describes the empty redirect body,
            # not the weight file. Only the Hub's linked metadata describes that file.
            size = response.getheader("X-Linked-Size") if redirect else response.getheader("Content-Length")
            etag = response.getheader("X-Linked-Etag") if redirect else response.getheader("ETag")
            return response.status, response.getheader("Location"), size, etag, response.getheader("X-Repo-Commit")
    except (OSError, HTTPException):
        raise ModelAccessError("Hugging Face 检查超时或连不上。请检查网络后重试。") from None
    finally:
        conn.close()


def _valid_asset(status, location, size, etag, commit):
    if not isinstance(size, str) or not re.fullmatch(r"[0-9]{1,15}", size) or int(size) < 1_000_000:
        return False
    if commit != REVISION or not isinstance(etag, str) or not re.fullmatch(
            r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})", etag.strip('"')):
        return False
    if status == 200:
        return True
    if status not in (301, 302, 303, 307, 308) or not location:
        return False
    try:
        url = urlsplit(location)
        # Only the authenticated response from the fixed official Hub proves
        # access. We never visit the signed URL or forward the token to a CDN.
        return (url.scheme == "https" and bool(url.hostname) and url.port in (None, 443)
                and url.username is None and url.password is None)
    except ValueError:
        return False


def verify_access(token, ctx):
    token = check_token(token)
    for index, name in enumerate(FILES, 1):
        ctx.check_canceled()
        ctx.report(f"正在核对 LTX‑2.5 官方权重下载权限 · {index}/{len(FILES)}")
        status, location, size, etag, commit = _file_head(token, name)
        if status in (401, 403):
            raise ModelAccessError(f"Hugging Face 拒绝下载（HTTP {status}）。请确认模型页已开通，且只读 Token "
                                   "属于同一账号并有权读取该模型。")
        if status == 429:
            raise ModelAccessError("Hugging Face 暂时限流（HTTP 429）。请稍后再试。")
        if not _valid_asset(status, location, size, etag, commit):
            raise ModelAccessError(f"无法核实官方权重下载权限（HTTP {status}）。请检查服务状态后重试。")
    ctx.check_canceled()
    return {"model_ready": True}

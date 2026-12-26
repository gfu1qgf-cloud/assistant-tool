"""Local downloaded LLM discovery, lifecycle management, and streaming inference.

Supports three offline-capable local backends:
1. GGUF files via managed local ``llama-server`` (llama.cpp) or in-process ``llama-cpp-python``.
2. Local HuggingFace / safetensors model directories via ``transformers`` + ``torch`` (``local_files_only=True``).
3. Local OpenAI-compatible loopback servers (127.0.0.1 / localhost, e.g. Ollama / LM Studio / llama-server).
"""
import gc
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
import time
from urllib.parse import urlsplit

import requests

from model.AIProviderStream import ChatStream, sse_events


LOCAL_CONFIG_KEY = "local_models"
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_SHARD_RE = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$", re.IGNORECASE)
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_LOOPBACK_HOST = "127.0.0.1"
_LOOPBACK_SCHEME = "http"


def _loopback_endpoint(port, path=""):
    return f"{_LOOPBACK_SCHEME}://{_LOOPBACK_HOST}:{int(port)}{path}"


def default_local_settings():
    return {
        "model_dirs": [],
        "model_files": [],
        "llama_server_path": "",
        "server_url": "",
        "ctx_size": 8192,
        "gpu_layers": -1,
        "threads": 0,
    }


def _clean_path_list(items):
    seen = set()
    out = []
    for raw in items or ():
        text = str(raw or "").strip()
        if not text:
            continue
        norm = os.path.normpath(text)
        key = norm.casefold()
        if key not in seen:
            seen.add(key)
            out.append(norm)
    return out


def validate_loopback_url(url):
    text = str(url or "").strip().rstrip("/")
    if not text:
        return ""
    parsed = urlsplit(text)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in _LOCAL_HOSTS:
        raise ValueError("本地服务地址仅允许指向本机回环地址（127.0.0.1 或 localhost）。")
    if parsed.username or parsed.password:
        raise ValueError("本地服务地址不能包含用户名或密码。")
    return text


def normalize_local_settings(raw):
    base = default_local_settings()
    if not isinstance(raw, dict):
        return base
    base["model_dirs"] = _clean_path_list(raw.get("model_dirs"))
    base["model_files"] = _clean_path_list(raw.get("model_files"))
    base["llama_server_path"] = str(raw.get("llama_server_path") or "").strip()
    raw_url = str(raw.get("server_url") or "").strip()
    try:
        base["server_url"] = validate_loopback_url(raw_url)
    except ValueError:
        base["server_url"] = ""
    try:
        base["ctx_size"] = max(1024, min(131072, int(raw.get("ctx_size", 8192))))
    except (TypeError, ValueError):
        base["ctx_size"] = 8192
    try:
        base["gpu_layers"] = max(-1, min(256, int(raw.get("gpu_layers", -1))))
    except (TypeError, ValueError):
        base["gpu_layers"] = -1
    try:
        base["threads"] = max(0, min(128, int(raw.get("threads", 0))))
    except (TypeError, ValueError):
        base["threads"] = 0
    return base


def extract_local_settings(config):
    if not isinstance(config, dict):
        return default_local_settings()
    client_cfg = config.get("ai_model_client")
    if isinstance(client_cfg, dict) and LOCAL_CONFIG_KEY in client_cfg:
        return normalize_local_settings(client_cfg.get(LOCAL_CONFIG_KEY))
    if LOCAL_CONFIG_KEY in config:
        return normalize_local_settings(config.get(LOCAL_CONFIG_KEY))
    return default_local_settings()


def _format_size(size_bytes):
    if not size_bytes or size_bytes <= 0:
        return ""
    gb = size_bytes / (1024 ** 3)
    if gb >= 1.0:
        return f"{gb:.1f} GB"
    return f"{size_bytes / (1024 ** 2):.0f} MB"


def _is_mmproj_file(path):
    name = path.name.lower()
    return name.endswith(".gguf") and ("mmproj" in name or "projector" in name)


def _find_matching_mmproj(gguf_path):
    parent = gguf_path.parent
    try:
        candidates = [p for p in parent.iterdir() if p.is_file() and _is_mmproj_file(p)]
    except OSError:
        return ""
    if not candidates:
        return ""
    stem_tokens = {tok for tok in re.split(r"[^a-z0-9]+", gguf_path.stem.lower()) if len(tok) >= 3}
    candidates.sort(
        key=lambda p: (
            len(stem_tokens.intersection(re.split(r"[^a-z0-9]+", p.stem.lower()))),
            p.stat().st_size if p.exists() else 0,
        ),
        reverse=True,
    )
    return str(candidates[0])


def _is_hf_model_dir(path):
    if not path.is_dir():
        return False
    cfg = path / "config.json"
    if not cfg.is_file():
        return False
    try:
        for child in path.iterdir():
            if child.is_file() and child.suffix.lower() in {".safetensors", ".bin"}:
                return True
    except OSError:
        return False
    return False


def _hf_dir_info(path):
    total_size = 0
    vision = False
    try:
        for child in path.iterdir():
            if child.is_file() and child.suffix.lower() in {".safetensors", ".bin"}:
                total_size += child.stat().st_size
    except OSError:
        pass
    try:
        meta = json.loads((path / "config.json").read_text(encoding="utf-8", errors="ignore"))
        if isinstance(meta, dict):
            vision = bool(meta.get("vision_config") or meta.get("mm_tokens_per_image"))
    except Exception:
        pass
    return total_size, vision


def _make_unique_id(base_id, used_ids):
    candidate = base_id
    suffix = 2
    while candidate in used_ids:
        candidate = f"{base_id}#{suffix}"
        suffix += 1
    used_ids.add(candidate)
    return candidate


def _register_gguf(path, rows, seen_paths, used_ids):
    norm = os.path.normpath(str(path))
    key = norm.casefold()
    if key in seen_paths or _is_mmproj_file(path):
        return
    shard = _SHARD_RE.search(path.name)
    if shard and int(shard.group(1)) > 1:
        return
    seen_paths.add(key)
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    mmproj = _find_matching_mmproj(path)
    model_id = _make_unique_id(f"gguf:{path.stem}", used_ids)
    size_tag = _format_size(size)
    display = f"{path.name}  [GGUF" + (f" · {size_tag}" if size_tag else "") + "]"
    rows.append({
        "id": model_id,
        "name": display,
        "path": norm,
        "backend": "gguf",
        "mmproj": mmproj,
        "size_bytes": size,
        "vision": bool(mmproj),
        "free": True,
    })


def _register_hf_dir(path, rows, seen_paths, used_ids):
    norm = os.path.normpath(str(path))
    key = norm.casefold()
    if key in seen_paths:
        return
    seen_paths.add(key)
    size, vision = _hf_dir_info(path)
    model_id = _make_unique_id(f"hf:{path.name}", used_ids)
    size_tag = _format_size(size)
    display = f"{path.name}  [HF 目录" + (f" · {size_tag}" if size_tag else "") + "]"
    rows.append({
        "id": model_id,
        "name": display,
        "path": norm,
        "backend": "transformers",
        "mmproj": "",
        "size_bytes": size,
        "vision": vision,
        "free": True,
    })


def _scan_dir(root_path, rows, seen_paths, used_ids, max_depth=3):
    if not root_path.is_dir():
        return
    if _is_hf_model_dir(root_path):
        _register_hf_dir(root_path, rows, seen_paths, used_ids)
        return
    stack = [(root_path, 0)]
    while stack:
        current, depth = stack.pop()
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            continue
        for entry in entries:
            if entry.is_file() and entry.suffix.lower() == ".gguf":
                _register_gguf(entry, rows, seen_paths, used_ids)
            elif entry.is_dir() and depth < max_depth:
                if entry.name.startswith(".") or entry.name.lower() in {"__pycache__", ".git"}:
                    continue
                if _is_hf_model_dir(entry):
                    _register_hf_dir(entry, rows, seen_paths, used_ids)
                else:
                    stack.append((entry, depth + 1))


def discover_local_models(config):
    settings = extract_local_settings(config)
    rows = []
    seen_paths = set()
    used_ids = set()

    for raw in settings["model_files"]:
        path = Path(raw)
        if path.is_file() and path.suffix.lower() == ".gguf":
            _register_gguf(path, rows, seen_paths, used_ids)
        elif _is_hf_model_dir(path):
            _register_hf_dir(path, rows, seen_paths, used_ids)

    for raw in settings["model_dirs"]:
        _scan_dir(Path(raw), rows, seen_paths, used_ids)

    server_url = settings["server_url"]
    if server_url:
        models_url = server_url if server_url.endswith("/models") else f"{server_url}/models"
        try:
            resp = requests.get(models_url, timeout=(1.5, 3.0), allow_redirects=False)
            if 200 <= resp.status_code < 300:
                payload = resp.json()
                items = payload if isinstance(payload, list) else payload.get("data", payload.get("models", []))
                for item in items or ():
                    if not isinstance(item, dict):
                        continue
                    mid = str(item.get("id") or item.get("name") or "").strip()
                    if not mid:
                        continue
                    model_id = _make_unique_id(f"server:{mid}", used_ids)
                    rows.append({
                        "id": model_id,
                        "name": f"{mid}  [本地服务]",
                        "path": mid,
                        "backend": "server",
                        "server_url": server_url,
                        "mmproj": "",
                        "size_bytes": 0,
                        "vision": None,
                        "free": True,
                    })
        except Exception:
            pass

    rows.sort(key=lambda r: r["id"].casefold())
    return rows


def _find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((_LOOPBACK_HOST, 0))
        return sock.getsockname()[1]


def _resolve_llama_server_binary(settings):
    explicit = settings.get("llama_server_path", "").strip()
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return str(p)
        raise RuntimeError(f"设置的 llama-server 路径不存在：{explicit}")
    for candidate in ("llama-server", "llama-server.exe"):
        found = shutil.which(candidate)
        if found:
            return found
    return ""


def _build_openai_messages(messages, system):
    history = [{"role": "system", "content": system}] if system else []
    for item in messages:
        if item.get("images"):
            content = [{"type": "text", "text": item["text"]}] if item.get("text") else []
            for image in item.get("images", []):
                content.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:{image['mime']};base64,{image['data']}"},
                })
            history.append({"role": item["role"], "content": content})
        else:
            history.append({"role": item["role"], "content": item.get("text") or ""})
    return history


class LocalLLMManager:
    """Manages local model loading, caching, streaming chat, and clean unloading."""

    def __init__(self):
        self._lock = threading.RLock()
        self._active_kind = ""  # "", "llama_server", "llama_cpp", "transformers"
        self._active_key = None
        self._active_label = ""
        self._proc = None
        self._proc_port = 0
        self._proc_ready = False
        self._llama_obj = None
        self._hf_tokenizer = None
        self._hf_model = None

    def loaded_label(self):
        with self._lock:
            if self._active_kind == "llama_server":
                if self._proc is not None and self._proc.poll() is not None:
                    self._clear_locked()
                elif not self._proc_ready:
                    return ""
            return self._active_label

    def _clear_locked(self):
        self._proc_ready = False
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            self._proc_port = 0
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if self._llama_obj is not None:
            try:
                if hasattr(self._llama_obj, "close"):
                    self._llama_obj.close()
            except Exception:
                pass
            self._llama_obj = None
        if self._hf_model is not None or self._hf_tokenizer is not None:
            self._hf_model = None
            self._hf_tokenizer = None
            gc.collect()
            try:
                import torch
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:
                pass
        self._active_kind = ""
        self._active_key = None
        self._active_label = ""

    def unload(self):
        with self._lock:
            was = self._active_label
            self._clear_locked()
            return was

    def _resolve_target(self, model_id, config):
        rows = discover_local_models(config)
        for row in rows:
            if row["id"] == model_id:
                return row
        direct = Path(str(model_id or "").strip().strip('"'))
        if direct.is_file() and direct.suffix.lower() == ".gguf":
            return {
                "id": f"gguf:{direct.stem}",
                "name": direct.name,
                "path": os.path.normpath(str(direct)),
                "backend": "gguf",
                "mmproj": _find_matching_mmproj(direct),
                "vision": bool(_find_matching_mmproj(direct)),
                "free": True,
            }
        if _is_hf_model_dir(direct):
            size, vision = _hf_dir_info(direct)
            return {
                "id": f"hf:{direct.name}",
                "name": direct.name,
                "path": os.path.normpath(str(direct)),
                "backend": "transformers",
                "mmproj": "",
                "size_bytes": size,
                "vision": vision,
                "free": True,
            }
        raise RuntimeError(
            f"未找到本地模型「{model_id}」。请先点击「加载本地模型…」添加已下载的 .gguf 文件或 HuggingFace 模型目录，或刷新模型列表。"
        )

    def _ensure_llama_server(self, binary, model_path, mmproj, settings, context):
        key = ("llama_server", binary, model_path, mmproj, settings["ctx_size"], settings["gpu_layers"], settings["threads"])
        with self._lock:
            if (
                self._active_kind == "llama_server"
                and self._active_key == key
                and self._proc is not None
                and self._proc.poll() is None
                and self._proc_ready
            ):
                return self._proc_port
            self._clear_locked()
            port = _find_free_port()
            cmd = [
                binary,
                "--host", _LOOPBACK_HOST,
                "--port", str(port),
                "-m", model_path,
                "-c", str(settings["ctx_size"]),
                "-ngl", str(settings["gpu_layers"]),
            ]
            if settings["threads"] > 0:
                cmd.extend(["-t", str(settings["threads"])])
            if mmproj:
                cmd.extend(["--mmproj", mmproj])
            kwargs = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.PIPE,
                "stdin": subprocess.DEVNULL,
            }
            if os.name == "nt":
                kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
            context.report("正在加载本地模型（启动 llama-server）…", 18)
            proc = subprocess.Popen(cmd, **kwargs)
            self._proc = proc
            self._proc_port = port
            self._proc_ready = False
            self._active_kind = "llama_server"
            self._active_key = key
            self._active_label = Path(model_path).name

        health_url = _loopback_endpoint(port, "/health")
        deadline = time.monotonic() + 180.0
        try:
            while time.monotonic() < deadline:
                context.check_canceled()
                if proc.poll() is not None:
                    err = ""
                    try:
                        err = (proc.stderr.read() or b"").decode("utf-8", errors="ignore").strip()[-500:]
                    except Exception:
                        pass
                    raise RuntimeError("llama-server 启动失败（可能是显存/内存不足或版本不支持该模型架构）。" + (f"\n{err}" if err else ""))
                try:
                    r = requests.get(health_url, timeout=(1.0, 2.0), allow_redirects=False)
                    if r.status_code == 200:
                        with self._lock:
                            if self._proc is proc:
                                self._proc_ready = True
                        return port
                except requests.RequestException:
                    pass
                time.sleep(0.35)
            raise RuntimeError("本地模型加载超时（超过 180 秒），请检查模型体积与显存/内存占用。")
        except BaseException:
            with self._lock:
                if self._proc is proc:
                    self._clear_locked()
            raise

    def _chat_via_http(self, base_url, remote_model, messages, options, context, on_delta):
        streaming = bool(options.get("stream", False))
        maximum = max(128, min(128000, int(options.get("max_tokens", 4096))))
        system = str(options.get("system", ""))
        payload = {
            "model": remote_model,
            "messages": _build_openai_messages(messages, system),
            "max_tokens": maximum,
            "stream": streaming,
        }
        if options.get("temperature") is not None:
            payload["temperature"] = float(options["temperature"])
        if options.get("top_p") is not None:
            payload["top_p"] = float(options["top_p"])
        url = base_url.rstrip("/") + "/chat/completions"
        started = time.monotonic()
        accumulator = ChatStream("local", remote_model, on_delta) if streaming else None
        response = None
        deadline = time.monotonic() + 600.0
        try:
            response = requests.post(url, json=payload, timeout=(10, 300), allow_redirects=False, stream=True)
            if not 200 <= response.status_code < 300:
                detail = response.text[:500]
                raise RuntimeError(f"本地推理服务返回 HTTP {response.status_code}：{detail}")
            if streaming and "text/event-stream" in response.headers.get("Content-Type", "").lower():
                done = False
                for event in sse_events(response, context, deadline, MAX_RESPONSE_BYTES):
                    text_ev = event.strip()
                    if not text_ev:
                        continue
                    if text_ev == "[DONE]":
                        done = True
                        break
                    data = json.loads(text_ev)
                    if isinstance(data, dict) and data.get("error"):
                        err = data["error"]
                        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                        raise RuntimeError(f"本地推理错误：{msg}")
                    accumulator.feed(data)
                data = accumulator.result(done)
            else:
                data = response.json()
        except requests.RequestException as error:
            raise RuntimeError(f"无法连接本地推理服务（{type(error).__name__}）。") from None
        finally:
            if response is not None:
                response.close()

        choice = (data.get("choices") or [{}])[0]
        content = (choice.get("message") or {}).get("content") or ""
        text = content if isinstance(content, str) else "".join(
            part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text"
        )
        if not text.strip():
            raise RuntimeError("本地模型未返回可显示的文字，请检查模型或增大输出上限。")
        if on_delta and (accumulator is None or not accumulator.parts):
            on_delta(text)
        usage = data.get("usage") or {}
        reason = choice.get("finish_reason", "")
        return {
            "text": text,
            "provider": "local",
            "model": remote_model,
            "requested_model": remote_model,
            "reported_model": str(data.get("model") or remote_model),
            "web_enabled": False,
            "usage": {"input": usage.get("prompt_tokens", 0), "output": usage.get("completion_tokens", 0)},
            "elapsed": round(time.monotonic() - started, 2),
            "warning": "回答达到输出上限，可能未完。" if reason in {"MAX_TOKENS", "length"} else "",
        }

    def _chat_via_llama_cpp(self, model_path, model_id, messages, options, settings, context, on_delta):
        from llama_cpp import Llama

        key = ("llama_cpp", model_path, settings["ctx_size"], settings["gpu_layers"], settings["threads"])
        with self._lock:
            if self._active_kind != "llama_cpp" or self._active_key != key or self._llama_obj is None:
                self._clear_locked()
                context.report("正在加载 GGUF 模型（llama-cpp-python）…", 20)
                kwargs = {
                    "model_path": model_path,
                    "n_ctx": settings["ctx_size"],
                    "n_gpu_layers": settings["gpu_layers"],
                    "verbose": False,
                }
                if settings["threads"] > 0:
                    kwargs["n_threads"] = settings["threads"]
                self._llama_obj = Llama(**kwargs)
                self._active_kind = "llama_cpp"
                self._active_key = key
                self._active_label = Path(model_path).name
            llm = self._llama_obj

        started = time.monotonic()
        history = _build_openai_messages(messages, str(options.get("system", "")))
        maximum = max(128, min(128000, int(options.get("max_tokens", 4096))))
        gen_kwargs = {"messages": history, "max_tokens": maximum, "stream": bool(options.get("stream", False))}
        if options.get("temperature") is not None:
            gen_kwargs["temperature"] = float(options["temperature"])
        if options.get("top_p") is not None:
            gen_kwargs["top_p"] = float(options["top_p"])

        context.report("本地模型正在生成回答…", 45)
        parts = []
        usage = {"input": 0, "output": 0}
        reason = ""
        if gen_kwargs["stream"]:
            for chunk in llm.create_chat_completion(**gen_kwargs):
                context.check_canceled()
                choice = (chunk.get("choices") or [{}])[0]
                delta = (choice.get("delta") or {}).get("content") or ""
                if delta:
                    parts.append(delta)
                    if on_delta:
                        on_delta(delta)
                if choice.get("finish_reason"):
                    reason = choice["finish_reason"]
            text = "".join(parts)
        else:
            data = llm.create_chat_completion(**gen_kwargs)
            choice = (data.get("choices") or [{}])[0]
            text = (choice.get("message") or {}).get("content") or ""
            reason = choice.get("finish_reason", "")
            u = data.get("usage") or {}
            usage = {"input": u.get("prompt_tokens", 0), "output": u.get("completion_tokens", 0)}
            if on_delta and text:
                on_delta(text)
        if not text.strip():
            raise RuntimeError("本地模型未返回可显示的文字。")
        return {
            "text": text,
            "provider": "local",
            "model": model_id,
            "requested_model": model_id,
            "reported_model": Path(model_path).name,
            "web_enabled": False,
            "usage": usage,
            "elapsed": round(time.monotonic() - started, 2),
            "warning": "回答达到输出上限，可能未完。" if reason == "length" else "",
        }

    def _chat_via_transformers(self, model_dir, model_id, messages, options, context, on_delta):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer, StoppingCriteria, StoppingCriteriaList, TextIteratorStreamer

        key = ("transformers", model_dir)
        with self._lock:
            if self._active_kind != "transformers" or self._active_key != key or self._hf_model is None:
                self._clear_locked()
                context.report("正在加载本地 HuggingFace 模型（首次加载较慢）…", 18)
                tokenizer = AutoTokenizer.from_pretrained(model_dir, local_files_only=True)
                load_kwargs = {"local_files_only": True, "low_cpu_mem_usage": True}
                if torch.cuda.is_available():
                    load_kwargs["torch_dtype"] = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
                    try:
                        import accelerate  # noqa: F401
                        load_kwargs["device_map"] = "auto"
                    except ImportError:
                        pass
                else:
                    load_kwargs["torch_dtype"] = torch.float32
                model = AutoModelForCausalLM.from_pretrained(model_dir, **load_kwargs)
                if "device_map" not in load_kwargs and torch.cuda.is_available():
                    model = model.to("cuda")
                model.eval()
                self._hf_tokenizer = tokenizer
                self._hf_model = model
                self._active_kind = "transformers"
                self._active_key = key
                self._active_label = Path(model_dir).name
            tokenizer = self._hf_tokenizer
            model = self._hf_model

        context.check_canceled()
        started = time.monotonic()
        system = str(options.get("system", ""))
        chat_msgs = [{"role": "system", "content": system}] if system else []
        for item in messages:
            chat_msgs.append({"role": item["role"], "content": item.get("text") or ""})

        if hasattr(tokenizer, "apply_chat_template") and getattr(tokenizer, "chat_template", None):
            prompt = tokenizer.apply_chat_template(chat_msgs, tokenize=False, add_generation_prompt=True)
        else:
            prompt = "\n".join(f"{m['role']}: {m['content']}" for m in chat_msgs) + "\nassistant: "

        inputs = tokenizer(prompt, return_tensors="pt")
        device = next(model.parameters()).device
        inputs = {k: v.to(device) for k, v in inputs.items()}
        input_tokens = int(inputs["input_ids"].shape[-1])
        maximum = max(128, min(32768, int(options.get("max_tokens", 4096))))

        cancel_flag = threading.Event()

        import queue

        class _CancelStop(StoppingCriteria):
            def __call__(self, input_ids, scores, **kwargs):
                if cancel_flag.is_set():
                    return True
                is_canceled = getattr(context, "is_canceled", None)
                if callable(is_canceled) and is_canceled():
                    cancel_flag.set()
                    return True
                return False

        streamer = TextIteratorStreamer(tokenizer, skip_prompt=True, skip_special_tokens=True, timeout=0.3)
        temp = options.get("temperature")
        top_p = options.get("top_p")
        do_sample = (temp is None or float(temp) > 0.0)
        gen_kwargs = {
            **inputs,
            "max_new_tokens": maximum,
            "streamer": streamer,
            "stopping_criteria": StoppingCriteriaList([_CancelStop()]),
            "do_sample": do_sample,
        }
        if do_sample:
            if temp is not None:
                gen_kwargs["temperature"] = max(0.01, float(temp))
            if top_p is not None:
                gen_kwargs["top_p"] = float(top_p)

        gen_error = []

        def _run_generate():
            try:
                with torch.no_grad():
                    model.generate(**gen_kwargs)
            except Exception as exc:
                gen_error.append(exc)
            finally:
                try:
                    streamer.end()
                except Exception:
                    pass

        context.report("本地模型正在生成回答…", 45)
        worker = threading.Thread(target=_run_generate, daemon=True)
        worker.start()

        parts = []
        stream_iter = iter(streamer)
        try:
            while True:
                context.check_canceled()
                try:
                    chunk = next(stream_iter)
                except queue.Empty:
                    if not worker.is_alive():
                        break
                    continue
                except StopIteration:
                    break
                context.check_canceled()
                if chunk:
                    parts.append(chunk)
                    if on_delta:
                        on_delta(chunk)
        except BaseException:
            cancel_flag.set()
            worker.join(timeout=5.0)
            raise
        worker.join(timeout=5.0)
        if gen_error:
            raise RuntimeError(f"本地 Transformers 推理失败：{gen_error[0]}")
        text = "".join(parts)
        if not text.strip():
            raise RuntimeError("本地模型未返回可显示的文字。")
        output_tokens = len(tokenizer.encode(text, add_special_tokens=False))
        return {
            "text": text,
            "provider": "local",
            "model": model_id,
            "requested_model": model_id,
            "reported_model": Path(model_dir).name,
            "web_enabled": False,
            "usage": {"input": input_tokens, "output": output_tokens},
            "elapsed": round(time.monotonic() - started, 2),
            "warning": "",
        }

    def chat(self, model_id, messages, options, config, context, *, on_delta=None):
        settings = extract_local_settings(config)
        target = self._resolve_target(model_id, config)
        backend = target["backend"]

        if backend == "server":
            base_url = validate_loopback_url(target.get("server_url") or settings["server_url"])
            if not base_url:
                raise RuntimeError("未配置有效的本机回环服务地址（127.0.0.1 或 localhost）。")
            return self._chat_via_http(base_url, target["path"], messages, options, context, on_delta)

        if backend == "gguf":
            if any(item.get("images") for item in messages) and not target.get("mmproj"):
                raise RuntimeError("当前 GGUF 模型同目录下未检测到多模态投影文件（mmproj*.gguf），暂不支持发送图片。")
            binary = _resolve_llama_server_binary(settings)
            if binary:
                port = self._ensure_llama_server(binary, target["path"], target.get("mmproj", ""), settings, context)
                result = self._chat_via_http(
                    _loopback_endpoint(port, "/v1"),
                    Path(target["path"]).name,
                    messages,
                    options,
                    context,
                    on_delta,
                )
                result["model"] = target["id"]
                result["requested_model"] = target["id"]
                return result
            try:
                import llama_cpp  # noqa: F401
            except ImportError:
                raise RuntimeError(
                    "已识别到 GGUF 模型文件，但未找到推理引擎。\n"
                    "推荐方案（原生支持 Gemma 4 12B 等新架构）：下载 llama.cpp 预编译包，并在「设置 → AI 模型试用台 → 本地模型」里指定 llama-server.exe 路径；"
                    "或者在当前 Python 环境中安装 llama-cpp-python。"
                ) from None
            return self._chat_via_llama_cpp(target["path"], target["id"], messages, options, settings, context, on_delta)

        if backend == "transformers":
            if any(item.get("images") for item in messages):
                raise RuntimeError("本地 Transformers 目录模式当前仅支持纯文字对话；如需多模态识图，请使用 GGUF + mmproj 或 llama-server。")
            return self._chat_via_transformers(target["path"], target["id"], messages, options, context, on_delta)

        raise RuntimeError(f"不支持的本地模型后端类型：{backend}")


_MANAGER = LocalLLMManager()


def local_llm_manager():
    return _MANAGER


def unload_local_model():
    return _MANAGER.unload()

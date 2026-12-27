"""Trusted ComfyUI API exports and per-job input binding."""
import copy
import json
import re
from pathlib import Path
from model.AppDataStorage import data_file

from model.SensitiveData import redact_sensitive_text


GRAPH_LIMIT = 4 * 1024 * 1024
VIDEO_NODES = {"SaveVideo", "VHS_VideoCombine"}
SPECS = {
    "image": {"image"},
    "text": {"text", "value", "prompt", "positive_prompt"},
    "seconds": {"seconds", "duration", "value"},
    "frames": {"length", "frames", "num_frames", "frame_count"},
    "width": {"width", "value"},
    "height": {"height", "value"},
}


def read_graph(filename):
    if not filename:
        raise ValueError("请选择可信工作流的 API JSON。")
    with data_file(filename).open("rb") as stream:
        encoded = stream.read(GRAPH_LIMIT + 1)
    if len(encoded) > GRAPH_LIMIT:
        raise ValueError("工作流 JSON 超过 4 MB。")
    data = json.loads(encoded)
    graph = data.get("prompt", data) if isinstance(data, dict) else None
    if (not isinstance(graph, dict) or not graph or len(graph) > 1000
            or any(not re.fullmatch(r"[0-9]+(?::[0-9]+)*", key)
                   or not isinstance(node, dict) or not isinstance(node.get("class_type"), str)
                   or not isinstance(node.get("inputs"), dict) for key, node in graph.items())):
        raise ValueError("请选择 ComfyUI 的「导出（API）」JSON；画布工作流 JSON 不能直接提交。")
    for node in graph.values():
        for name, value in node["inputs"].items():
            compact = re.sub(r"[^a-z]", "", name.casefold())
            if (isinstance(value, str) and value.strip()
                    and (compact.endswith(("apikey", "accesstoken", "password", "clientsecret"))
                         or redact_sensitive_text(value) != value)):
                raise ValueError("工作流含疑似凭据。请清空内嵌 Key 后重新导出；插件不会上传这些内容。")
    return graph


def choices(graph, kind):
    for identifier, node in graph.items():
        cls = node["class_type"]
        meta = node.get("_meta")
        title = str(meta.get("title") or cls).strip() if isinstance(meta, dict) else cls
        if kind == "output":
            if cls in VIDEO_NODES:
                yield identifier, f"{title} 〔{identifier}〕"
            continue
        if kind == "image" and cls != "LoadImage":
            continue
        for name, value in node["inputs"].items():
            accepted = isinstance(value, str) if kind in {"image", "text"} else type(value) in (int, float)
            if name in SPECS[kind] and accepted:
                yield (identifier, name), f"{title} · {name} 〔{identifier}〕"


def suggested(graph, kind):
    options = list(choices(graph, kind))
    if kind == "text" and len(options) > 1:
        positive = [key for key, name in options if re.search(r"positive|正向", name, re.I)]
        if len(positive) == 1:
            return positive[0]
    if kind in {"seconds", "width", "height"}:
        direct = [key for key, label in options if key[1] != "value" or kind in label.casefold()
                  or (kind == "seconds" and "duration" in label.casefold())]
        return direct[0] if len(direct) == 1 else None
    return options[0][0] if len(options) == 1 else None


def bind(graph, fields, values):
    result = copy.deepcopy(graph)
    for kind in ("output", "image", "text", "seconds", "frames", "width", "height"):
        address = fields.get(kind)
        if isinstance(address, list):
            address = tuple(address)
        if address is None and kind not in {"output", "image", "text"}:
            continue
        if address not in dict(choices(graph, kind)):
            raise ValueError(f"请核对工作流参数映射：{kind}。")
    addresses = [tuple(key) for kind, key in fields.items() if kind != "output" and key is not None]
    if len(addresses) != len(set(addresses)) or (fields.get("seconds") and fields.get("frames")):
        raise ValueError("同一个输入不能绑定两次，时长和帧数请只绑定一种。")
    for kind, value in values.items():
        if fields.get(kind) is not None:
            identifier, name = fields[kind]
            result[identifier]["inputs"][name] = value
    return result

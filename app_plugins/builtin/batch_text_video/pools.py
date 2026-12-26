"""Resource libraries and explicit batch pairing. Never deletes source files."""
from model.AppDataStorage import data_file
from collections import defaultdict
import copy
from functools import lru_cache
from pathlib import Path
import uuid

from .store import file_identity

RESOURCE_KEYS = ("settings", "jobs", "music", "next_music_id", "backgrounds", "copy_pool", "image_pool", "resource_pools", "resource_orders", "render_configs")


def migrate_pools(state):
    from .custom_pools import normalize_pools
    normalize_pools(state)
    from .task_naming import refresh_task_names
    refresh_task_names(state)
    # Run once: removing a library item must not resurrect it from an old job.
    if "copy_pool" not in state:
        state["copy_pool"] = [copy.deepcopy(job) for job in state["jobs"]
                              if job.get("title") or job.get("body") or job.get("task_dir") or job.get("voice_path")]
        state["backgrounds"] = list(dict.fromkeys(state.get("backgrounds", []) +
                                                  [job["path"] for job in state["jobs"] if job.get("path")]))
    if "image_pool" not in state:
        items = []
        for layer in state["settings"].get("layers", []):
            if layer["kind"] == "image":
                items.extend(layer.get("sequence_items", []) or [layer])
        state["image_pool"] = []
        known = set()
        for item in items:
            if item.get("path") and file_identity(item["path"]) not in known:
                state["image_pool"].append(copy.deepcopy(item))
                known.add(file_identity(item["path"]))

    from .pool_order import normalize
    normalize(state)
    from .pool_exclusion import attach
    state["settings"]["layers"] = attach(state["settings"]["layers"], state)


def add_videos(state, paths):
    from .engine import VIDEO_SUFFIXES
    from .layers import IMAGE_SUFFIXES
    known = {file_identity(path) for path in state["backgrounds"]}
    added = 0
    for value in paths:
        path = Path(value).resolve()
        key = file_identity(path)
        if path.is_file() and path.suffix.casefold() in VIDEO_SUFFIXES | IMAGE_SUFFIXES and key not in known:
            state["backgrounds"].append(str(path))
            known.add(key)
            added += 1
    return added


def merge_copies(state, entries, sheet=False):
    """Import to the copy library, not to the export queue."""
    from .matching import merge_entries
    from .task_texts import merge_sheet_entries
    proxy = {"jobs": state["copy_pool"], "backgrounds": []}
    if sheet:
        added, updated = merge_sheet_entries(proxy, entries)
    else:
        added, updated = merge_entries(proxy, entries), 0
    add_videos(state, [entry["path"] for entry in entries if entry.get("path")])
    return added, updated


def new_copy():
    return {"id": uuid.uuid4().hex, "path": "", "title": "", "body": "", "name": "新文案",
            "label": "新文案", "status": "需配置", "output": "", "error": "", "voice_path": ""}


def pairing_plan(copies, videos, mode="copies", *, quantity=None):
    if mode not in {"copies", "videos", "one_to_one", "single"}:
        raise ValueError("搭配方式无效。")
    if quantity is not None:
        if not quantity or len(quantity) > 1000:
            raise ValueError('数量基准须包含1–1000项。')
        return [dict(copy=copies[index % len(copies)] if copies else None,
                     path=videos[0 if mode == 'single' else index % len(videos)] if videos else '', quantity_key=list(key))
                for index, key in enumerate(quantity)]
    if not videos:
        if copies:
            return [{"copy": item, "path": ""} for item in copies]
        if mode == "videos":
            return [{"copy": None, "path": ""}]
        raise ValueError("文案池为空：请添加文案，或使用“每个背景配一条文案”搭配固定控件。")
    if not copies:
        if mode != "videos":
            raise ValueError("文案池为空：请添加文案，或使用“每个背景配一条文案”搭配固定文本框。")
        return [{"copy": None, "path": path} for path in videos]
    if mode == "one_to_one" and len(copies) != len(videos):
        raise ValueError(f"一对一需要数量相同：文案{len(copies)}条，背景{len(videos)}个。")
    length = len(videos) if mode == "videos" else len(copies)
    return [{"copy": copies[index % len(copies)],
             "path": videos[0] if mode == "single" else videos[index % len(videos)]}
            for index in range(length)]


def pair_identity(copy_id, path, quantity=None, *, resolve=file_identity):
    key = (copy_id, resolve(path) if path else '')
    if quantity is not None:
        if not isinstance(quantity, (tuple, list)) or len(quantity) != 2 or any(not isinstance(p, str) or not p for p in quantity):
            raise ValueError('成品数量基准记录无效。')
        key += tuple(quantity)
    return key


def apply_pairs(state, pairs):
    # Validate the whole plan before changing the queue.
    resolve = lru_cache(maxsize=None)(file_identity)
    def is_file(path):
        return Path(path).is_file()

    exists = lru_cache(maxsize=None)(is_file)
    keys = [pair_identity(pair['copy']['id'] if pair['copy'] else '', pair['path'],
                          pair.get('quantity_key'), resolve=resolve) for pair in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("搭配中有重复的文案＋背景组合，请先调整；队列未变。")
    for pair in pairs:
        if pair["path"] and not exists(pair["path"]):
            raise ValueError("背景素材不存在：" + Path(pair["path"]).name)
        if pair.get("voice_path") and not exists(pair["voice_path"]):
            raise ValueError("人声文件不存在：" + Path(pair["voice_path"]).name)
    jobs_by_key, jobs_by_id, names = defaultdict(dict), defaultdict(list), defaultdict(set)
    for index, job in enumerate(state['jobs']):
        jobs_by_key[tuple(job.get('pair_key', []))][index] = job
        jobs_by_id[job['id']].append(index)
        names[job.get('task_dir', '')].add(job.get('name'))
    suffixes = {}
    added = updated = 0
    for pair, key in zip(pairs, keys):
        source = pair["copy"] or {"title": "", "body": "", "name": Path(pair["path"]).stem + "_文字版" if pair["path"] else "控件合成"}
        matches = jobs_by_key.get(key, {})
        index = min(matches, default=None)
        if index is None and pair["copy"] and not pair.get('quantity_key'):
            index = next((i for i in jobs_by_id.get(source["id"], ())
                          if (resolve(state["jobs"][i]["path"]) if state["jobs"][i].get("path") else "") == key[1]),
                         None)
        existing = state["jobs"][index] if index is not None else None
        fields = {field: copy.deepcopy(source.get(field, "")) for field in
                  ("title", "body", "voice_path", "task_subtitle_path", "task_audio_name", "task_background_path", "task_dir", "task_id", "task_type", "label", "text_source")}
        fields.update(path=pair["path"], copy_id=key[0], pair_key=list(key),
                      requires_title=bool(source.get("requires_title")), task_audio_auto=source.get("task_audio_auto") is not False,
                      task_voice_optional=bool(source.get("task_voice_optional")), match_error=source.get("match_error", ""))
        if pair.get('quantity_key'): fields['quantity_key'] = copy.deepcopy(pair['quantity_key'])
        for field in ("task_date", "task_year", "task_filename_auto"):
            if field in source: fields[field] = copy.deepcopy(source[field])
        # Keep the task's original narration when a row is temporarily replaced
        # by a pool/file, so returning to the task source is meaningful.
        fields["task_voice_path"] = source.get("task_voice_path", source.get("voice_path", ""))
        if "voice_override" in pair or "voice_override" in source or existing and "voice_override" in existing:
            fields["voice_override"] = bool(pair.get("voice_override", source.get("voice_override", False)))
        if "voice_path" in pair:
            fields["voice_path"] = pair["voice_path"]
        if existing:
            changed = any(existing.get(field, existing.get("voice_path", "") if field == "task_voice_path" else "") != value
                          for field, value in fields.items())
            previous_key = tuple(existing.get('pair_key', []))
            previous_dir = existing.get('task_dir', '')
            existing.update(fields)
            if previous_key != key:
                jobs_by_key[previous_key].pop(index)
                jobs_by_key[key][index] = existing
            if previous_dir != existing['task_dir']:
                # A reassignment can free a name in a directory, including an
                # earlier numeric suffix. Rebuild only those two name indexes.
                for directory in {previous_dir, existing['task_dir']}:
                    names[directory] = {job.get('name') for job in state['jobs']
                                        if job.get('task_dir', '') == directory}
                suffixes.clear()
            if changed:
                existing.update(status="待生成", error="")
                updated += 1
        else:
            name = source.get("name") or source.get("label") or "文字版"
            directory = fields['task_dir']
            used = names[directory]
            base = name
            number = suffixes.get((directory, base), 2)
            while name in used:
                name, number = f"{base}_{number}", number + 1
            suffixes[directory, base] = number
            used.add(name)
            job = {**fields, "id": uuid.uuid4().hex, "name": name,
                   "status": "待生成", "output": "", "error": ""}
            jobs_by_key[key][len(state['jobs'])] = job
            jobs_by_id[job['id']].append(len(state['jobs']))
            state["jobs"].append(job)
            added += 1
    return added, updated


def bind_pool_layers(layers, state):
    """Keep the next item by stable ID across edits/reordering of a pool."""
    result = copy.deepcopy(layers)
    for index, layer in enumerate(result):
        if layer['kind']=='caption':
            from .caption_rotation import bind as bind_styles, active as rotating
            bind_styles(layer,state)
            from .cursor_pool import bind as bind_cursor
            if not rotating(layer):bind_cursor(layer,state)
        if layer["kind"] == "watermark":
            layer["corners"] = dict(zip(layer["corners"], bind_pool_layers(list(layer["corners"].values()), state)))
            continue
        if layer.get("source") != "pool":
            continue
        if layer['kind'] == 'audio_visualizer':
            from .audio_visualizer import bind_pool
            result[index] = bind_pool(layer, state)
            continue
        old = layer.get("sequence_items", [])
        cursor = layer.get("sequence_cursor", 0)
        next_id = old[cursor % len(old)]["id"] if old else None
        if layer["kind"] in {"image", "caption"}:
            from .custom_pools import get_pool
            pool_id = layer.get("pool_id", "")
            image_pool = get_pool(state, pool_id) if pool_id else None
            allowed = {"image", "video", "visual"} if layer["kind"] == "image" else {"subtitle"}
            if image_pool and image_pool["kind"] not in allowed:
                raise ValueError("控件与来源池的类型不匹配，请在来源中重新选择。")
            image_items = image_pool["items"] if image_pool else state["image_pool"]
            layer["pool_name"] = image_pool["name"] if image_pool else "默认图片池"
            items = [{key: item[key] for key in ("id", "path", "name", "thumbnail") if key in item}
                     for item in image_items]
            if layer["kind"] == "caption":
                items = [{**item, "caption_file": item["path"]} for item in items]
        else:
            field = layer.get("pool_field", "full")
            items = []
            pool_id = layer.get("pool_id", "")
            from .custom_pools import get_pool
            text_pool = get_pool(state, pool_id, "text") if pool_id else None
            source_items = text_pool["items"] if text_pool else state["copy_pool"]
            layer["pool_name"] = text_pool["name"] if text_pool else "默认文案池"
            for item in source_items:
                if text_pool:
                    path = Path(item["path"])
                    if not path.is_file() or path.stat().st_size > 160000:
                        raise ValueError("文案池文件不存在或过大：" + path.name)
                    content = data_file(path).read_text("utf-8-sig")
                    lines = content.splitlines()
                    item = {**item, "title": lines[0] if lines else "", "body": "\n".join(lines[1:])}
                value = item.get(field, "") if field in {"title", "body"} else "\n".join(
                    text for text in (item.get("title", ""), item.get("body", "")) if text)
                if value.strip():
                    items.append({"id": item["id"], "text": value})
        layer["sequence_items"] = items
        layer["sequence_cursor"] = next((i for i, item in enumerate(items) if item["id"] == next_id),
                                        cursor % len(items) if items else 0)
    from .pool_exclusion import attach
    return attach(result, state)


def migrate_resource_fields(state):
    """Fill only historical optional libraries, without decoding any media."""
    if not isinstance(state.get('settings'), dict) or not isinstance(state.get('jobs'), list) or not isinstance(state.get('music'), list):
        raise ValueError('项目资源记录格式异常，未覆盖原记录。')
    state.setdefault('backgrounds', [])
    if any(key not in state for key in ('copy_pool', 'image_pool', 'resource_pools')):
        from .layers import DEFAULT_LAYERS
        state['settings'].setdefault('layers', copy.deepcopy(DEFAULT_LAYERS))
        migrate_pools(state)
    state.setdefault('resource_orders', {})
    return state


def snapshot(state):
    # Queue operations can access inactive snapshots older than named pools.
    if any(key not in state for key in ('backgrounds', 'copy_pool', 'image_pool', 'resource_pools')):
        state = migrate_resource_fields(copy.deepcopy(state))
    result = {key: copy.deepcopy(state[key]) for key in RESOURCE_KEYS if key not in {'resource_orders','render_configs'}}
    result['resource_orders'] = copy.deepcopy(state.get('resource_orders', {}))
    result['render_configs'] = copy.deepcopy(state.get('render_configs', {}))
    return result

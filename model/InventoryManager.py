from model.AppDataStorage import data_io, data_file, data_directory
import json
import hashlib
import math
import os
import errno
import re
import shutil
import stat
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional

from app_paths import APP_ROOT, DATA_ROOT
from model.GoogleDriveHelper import load_drive_service
from model.InventoryDownloadPool import DOWNLOAD_WORKERS, DriveDownloadClients, FileProgress, completed_downloads
from model.TransferConcurrency import file_workers
from model.MaterialDuplicateIndex import MaterialDuplicateIndex
from model.MaterialSourceDownloader import (
    DownloadError,
    download_google_drive_source,
    parse_material_drive_link,
    resolve_google_drive_folder_name,
)

DEFAULT_INVENTORY_STATE_FILE = DATA_ROOT / "InventoryState.json"
DEFAULT_MATERIAL_LIBRARY_ROOT = APP_ROOT / "MaterialLibrary"

_STORE_LOCKS: Dict[str, threading.RLock] = {}
_STORE_LOCKS_GUARD = threading.Lock()


class MaterialNameConflictError(ValueError):
    """An existing library entry already uses the requested material name."""


def get_inventory_store_lock(path=None) -> threading.RLock:
    target_path = Path(path or DEFAULT_INVENTORY_STATE_FILE).resolve()
    canonical_key = os.path.normcase(str(target_path))
    with _STORE_LOCKS_GUARD:
        lock = _STORE_LOCKS.get(canonical_key)
        if lock is None:
            lock = threading.RLock()
            _STORE_LOCKS[canonical_key] = lock
        return lock


SECONDS_PER_DAY = 24 * 60 * 60
PERSON_AVATAR_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
MATERIAL_IMAGE_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".jfif",
    ".webp",
    ".bmp",
    ".gif",
    ".tif",
    ".tiff",
    ".heic",
    ".avif",
}
GOOGLE_SHEET_LINK_RE = re.compile(
    r"^https?://docs\.google\.com/spreadsheets/d/([A-Za-z0-9_-]+)(?:[/?#].*)?$",
    re.IGNORECASE,
)

STATUS_NORMAL = "normal"
STATUS_INITIAL = "initial"
STATUS_MODERATE = "moderate"
STATUS_CRITICAL = "critical"

STATUS_RANK = {
    STATUS_NORMAL: 0,
    STATUS_INITIAL: 1,
    STATUS_MODERATE: 2,
    STATUS_CRITICAL: 3,
}

STATUS_LABELS = {
    STATUS_NORMAL: "充足",
    STATUS_INITIAL: "初步报警",
    STATUS_MODERATE: "中度报警",
    STATUS_CRITICAL: "高危报警",
}


def _number(value, default=0.0):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(result):
        return float(default)
    return max(0.0, result)


def _integer(value, default=0):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return int(default)


def current_quantity(item, now=None):
    now = time.time() if now is None else float(now)
    quantity = _number(item.get("quantity"))
    daily_usage = _number(item.get("daily_usage"))
    updated_at = _number(item.get("updated_at"), now)
    elapsed = max(0.0, now - updated_at)
    return max(0.0, quantity - daily_usage * elapsed / SECONDS_PER_DAY)


def item_status(item, now=None):
    quantity = current_quantity(item, now)
    daily_usage = _number(item.get("daily_usage"))
    if quantity <= 1e-9:
        return STATUS_CRITICAL
    if daily_usage <= 1e-9:
        return STATUS_NORMAL
    days_left = quantity / daily_usage
    if days_left < 1:
        return STATUS_MODERATE
    if days_left < 2:
        return STATUS_INITIAL
    return STATUS_NORMAL


def inventory_summary(items, now=None):
    now = time.time() if now is None else float(now)
    counts = {status: 0 for status in STATUS_RANK}
    evaluated = []
    worst = STATUS_NORMAL
    for item in items:
        row = dict(item)
        row["current_quantity"] = current_quantity(item, now)
        daily_usage = _number(item.get("daily_usage"))
        row["days_left"] = (
            row["current_quantity"] / daily_usage
            if daily_usage > 1e-9
            else math.inf
        )
        row["status"] = item_status(item, now)
        counts[row["status"]] += 1
        if STATUS_RANK[row["status"]] > STATUS_RANK[worst]:
            worst = row["status"]
        evaluated.append(row)
    return {"items": evaluated, "counts": counts, "worst": worst}


class InventoryStore:
    def __init__(self, path=None, material_root=None, *, auto_extract=True, archive_canceled=None,
                 download_progress=None, download_workers=DOWNLOAD_WORKERS):
        self.path = data_file(path or DEFAULT_INVENTORY_STATE_FILE).path
        self.auto_extract = auto_extract is not False
        self.archive_canceled = archive_canceled
        self.download_progress = download_progress
        self.download_workers = file_workers("inventory", download_workers)
        if material_root is None:
            material_root = (
                DEFAULT_MATERIAL_LIBRARY_ROOT
                if path is None
                else self.path.parent / "MaterialLibrary"
            )
        self.material_root = Path(material_root)

    @property
    def lock(self) -> threading.RLock:
        return get_inventory_store_lock(self.path)

    def _default_state(self):
        return {
            "version": 4,
            "items": [],
            "materials": [],
            "people": [],
            "material_library_root": str(self.material_root.resolve()),
        }

    def load(self):
        with self.lock:
            managed = data_file(self.path)
            if not managed.exists():
                return self._default_state()
            try:
                data = json.loads(managed.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError) as error:
                raise ValueError("库存记录无法读取：{}".format(error)) from error
            if not isinstance(data, dict) or not isinstance(data.get("items", []), list):
                raise ValueError("库存记录格式不正确")
            items = []
            now = time.time()
            for raw in data.get("items", []):
                if not isinstance(raw, dict):
                    continue
                name = str(raw.get("name", "")).strip()
                if not name:
                    continue
                items.append(
                    {
                        "id": str(raw.get("id") or uuid.uuid4().hex),
                        "name": name,
                        "quantity": _number(raw.get("quantity")),
                        "daily_usage": _number(raw.get("daily_usage")),
                        "updated_at": _number(raw.get("updated_at"), now),
                        # updated_at is the consumption baseline and may change
                        # when a different item is edited. It is not an edit time.
                        "modified_at": _number(raw.get("modified_at")),
                    }
                )
            materials = []
            raw_materials = data.get("materials", [])
            if isinstance(raw_materials, list):
                for raw in raw_materials:
                    if not isinstance(raw, dict):
                        continue
                    name = str(raw.get("name", "")).strip()
                    path = str(raw.get("path", "")).strip()
                    if not name or not path:
                        continue
                    sources = []
                    for source in raw.get("sources", []):
                        if not isinstance(source, dict):
                            continue
                        source_type = str(source.get("type", "")).strip()
                        value = str(source.get("value", "")).strip()
                        if source_type not in {
                            "local",
                            "google_drive",
                            "material_library",
                        } or not value:
                            continue
                        normalized_source = dict(source)
                        normalized_source.update({
                            "type": source_type,
                            "value": value,
                            "label": str(source.get("label", "")).strip(),
                        })
                        sources.append(normalized_source)
                    source_summary = str(raw.get("source_summary", "")).strip()
                    if not source_summary:
                        source_summary = f"{_integer(raw.get('source_count', 0))} 项"
                    materials.append({
                        "id": str(raw.get("id") or uuid.uuid4().hex),
                        "name": name,
                        "path": path,
                        "created_at": str(raw.get("created_at", "")).strip(),
                        "updated_at": str(
                            raw.get("updated_at") or raw.get("created_at", "")
                        ).strip(),
                        "source_count": _integer(raw.get("source_count", 0)),
                        "source_summary": source_summary,
                        "sources": sources,
                    })
            people = []
            raw_people = data.get("people", [])
            from .PrivateDataPaths import remap_path_fields
            remap_path_fields(raw_people,{'avatar_path'})
            if isinstance(raw_people, list):
                for raw in raw_people:
                    if not isinstance(raw, dict):
                        continue
                    name = str(raw.get("name", "")).strip()
                    path = str(raw.get("path", "")).strip()
                    if not name or not path:
                        continue
                    sources = []
                    for source in raw.get("sources", []):
                        if not isinstance(source, dict):
                            continue
                        source_type = str(source.get("type", "")).strip()
                        value = str(source.get("value", "")).strip()
                        if source_type not in {
                            "local",
                            "google_drive",
                            "material_library",
                        } or not value:
                            continue
                        normalized_source = dict(source)
                        normalized_source.update({
                            "type": source_type,
                            "value": value,
                            "label": str(source.get("label", "")).strip(),
                        })
                        sources.append(normalized_source)
                    bindings = raw.get("bindings", {})
                    bindings = dict(bindings) if isinstance(bindings, dict) else {}
                    bindings["google_sheets"] = self._normalize_google_sheet_links(
                        bindings.get("google_sheets", raw.get("google_sheet_links", [])),
                        strict=False,
                    )
                    metadata = raw.get("metadata", {})
                    metadata = dict(metadata) if isinstance(metadata, dict) else {}
                    person_path = Path(path)
                    people.append({
                        "id": str(raw.get("id") or uuid.uuid4().hex),
                        "name": name,
                        "path": path,
                        "material_path": str(
                            raw.get("material_path") or person_path / "素材"
                        ),
                        "avatar_path": str(raw.get("avatar_path", "")).strip(),
                        "bindings": bindings,
                        "metadata": metadata,
                        "created_at": str(raw.get("created_at", "")).strip(),
                        "updated_at": str(
                            raw.get("updated_at") or raw.get("created_at", "")
                        ).strip(),
                        "source_count": len(sources),
                        "source_summary": self._material_source_summary(sources),
                        "sources": sources,
                    })
            return {
                "version": 4,
                "items": items,
                "materials": materials,
                "people": people,
                "material_library_root": str(self.material_root.resolve()),
            }

    def _write(self, state):
        with self.lock:
            data_directory(self.path.parent).ensure(parents=True, exist_ok=True)
            temp_path = self.path.with_name(f"{self.path.name}.{uuid.uuid4().hex}.tmp")
            try:
                data_file(temp_path).write_text_direct(
                    json.dumps(state, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                for attempt in range(10):
                    try:
                        data_io.replace(str(temp_path), str(self.path))
                        break
                    except PermissionError:
                        if attempt == 9:
                            raise
                        time.sleep(min(0.08, 0.005 * (2 ** min(attempt, 4))))
            finally:
                if temp_path.exists():
                    try:
                        data_file(temp_path).unlink()
                    except OSError:
                        pass

    def list_items(self):
        return self.load()["items"]

    def list_materials(self):
        return self.load()["materials"]

    def validate_material_name(self, name, *, state=None, excluding_id=None):
        """Read-only preflight, also reused inside the final write transaction."""
        name = str(name or "").strip()
        if not name:
            raise ValueError("素材名称不能为空")
        state = self.load() if state is None else state
        if any(item["id"] != excluding_id and item["name"].casefold() == name.casefold()
               for item in state["materials"]):
            raise MaterialNameConflictError(f"已经有同名素材：{name}")
        return name

    def rename_material(self, material_id, name):
        """Rename the catalog entry without moving its directory or changing its ID."""
        with self.lock:
            state = self.load()
            material = next((item for item in state["materials"] if item["id"] == material_id), None)
            if material is None:
                raise KeyError("找不到要重命名的素材")
            name = self.validate_material_name(name, state=state, excluding_id=material_id)
            if name != material["name"]:
                material["name"] = name
                material["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
                for person in state["people"]:
                    for source in person["sources"]:
                        if (source["type"] == "material_library" and source["value"] == material_id
                                and not source.get("removed_original")):
                            source["label"] = name
                self._write(state)
            return material

    def touch_material(self, material_id):
        """Record a successful monitored download as a material update."""
        with self.lock:
            state = self.load()
            for material in state["materials"]:
                if material["id"] == material_id:
                    material["updated_at"] = datetime.now().astimezone().isoformat(
                        timespec="seconds"
                    )
                    self._write(state)
                    return material
            raise KeyError("找不到要更新时间的素材")

    @staticmethod
    def _images_for_source(source_kind, source, root_text, seen_paths):
        images = []
        root_text = str(root_text or "").strip()
        if not root_text:
            return images
        root = Path(root_text)
        if root.is_file():
            candidates = [root]
        elif root.is_dir():
            try:
                candidates = sorted(
                    (
                        path
                        for path in root.rglob("*")
                        if path.is_file()
                        and path.suffix.lower() in MATERIAL_IMAGE_SUFFIXES
                    ),
                    key=lambda path: str(path.relative_to(root)).casefold(),
                )
            except OSError:
                candidates = []
        else:
            candidates = []

        source_id = str(source.get("id") or "")
        source_name = str(source.get("name") or "")
        for image_path in candidates:
            if image_path.suffix.lower() not in MATERIAL_IMAGE_SUFFIXES:
                continue
            try:
                resolved = image_path.resolve()
                size_bytes = image_path.stat().st_size
            except OSError:
                continue
            path_key = os.path.normcase(str(resolved))
            if path_key in seen_paths:
                continue
            seen_paths.add(path_key)
            try:
                relative_path = str(image_path.relative_to(root))
            except ValueError:
                relative_path = image_path.name
            images.append({
                "id": f"{source_kind}:{source_id}:{relative_path}",
                "source_kind": source_kind,
                "source_id": source_id,
                "source_name": source_name,
                # Keep the old names for callers written before people sources
                # were included in task image assignment.
                "material_id": source_id,
                "material_name": source_name,
                "name": image_path.name,
                "relative_path": relative_path,
                "path": str(resolved),
                "size_bytes": size_bytes,
            })
        return images

    @classmethod
    def _image_groups_from_state(cls, state):
        groups = []
        seen_paths = set()
        for material in state.get("materials", []):
            root_text = str(material.get("path") or "").strip()
            images = cls._images_for_source(
                "material",
                material,
                root_text,
                seen_paths,
            )
            groups.append({
                "id": f"material:{material.get('id', '')}",
                "source_kind": "material",
                "source_id": str(material.get("id") or ""),
                "source_type_label": "素材管理",
                "updated_at": material.get("updated_at") or material.get("created_at") or "",
                "name": str(material.get("name") or ""),
                "path": root_text,
                "image_count": len(images),
                "images": images,
            })
        for person in state.get("people", []):
            root_text = str(person.get("material_path") or "").strip()
            if not root_text and str(person.get("path") or "").strip():
                root_text = str(Path(person["path"]) / "素材")
            images = cls._images_for_source(
                "person",
                person,
                root_text,
                seen_paths,
            )
            groups.append({
                "id": f"person:{person.get('id', '')}",
                "source_kind": "person",
                "source_id": str(person.get("id") or ""),
                "source_type_label": "人物素材",
                "updated_at": person.get("updated_at") or person.get("created_at") or "",
                "name": str(person.get("name") or ""),
                "path": root_text,
                "image_count": len(images),
                "images": images,
            })
        return groups

    @classmethod
    def _material_images_from_state(cls, state):
        return [
            image
            for group in cls._image_groups_from_state(state)
            if group["source_kind"] == "material"
            for image in group["images"]
        ]

    def list_material_images(self):
        """List assignable image files in the regular material library."""
        return self._material_images_from_state(self.load())

    def list_image_groups(self):
        """List regular and person material entries with their contained images."""
        return self._image_groups_from_state(self.load())

    def move_material_images(self, assignments):
        """Move material images to target directories as one rollback-safe batch."""
        with self.lock:
            state = self.load()
            available = {
                os.path.normcase(str(Path(image["path"]).resolve())): image
                for group in self._image_groups_from_state(state)
                for image in group["images"]
            }
            normalized = []
            seen_sources = set()
            material_root = self.material_root.resolve()
            for raw_assignment in assignments or ():
                if not isinstance(raw_assignment, dict):
                    raise ValueError("图片分配数据无效")
                source_text = str(raw_assignment.get("path") or "").strip()
                target_text = str(raw_assignment.get("target_dir") or "").strip()
                if not source_text or not target_text:
                    raise ValueError("图片来源或目标任务目录为空")
                source = Path(source_text).resolve()
                source_key = os.path.normcase(str(source))
                image = available.get(source_key)
                if image is None or not source.is_file():
                    raise ValueError(f"图片已经不在素材库中：{source}")
                if "expected_size" in raw_assignment or "expected_mtime_ns" in raw_assignment:
                    stat = source.stat()
                    if (raw_assignment.get("expected_size"), raw_assignment.get("expected_mtime_ns")) != (stat.st_size, stat.st_mtime_ns):
                        raise ValueError(f"图片已在核对后更新，请重新分析：{source.name}")
                if source_key in seen_sources:
                    raise ValueError(f"同一张图片不能重复分配：{source.name}")
                target_dir = Path(target_text).resolve()
                try:
                    target_dir.relative_to(material_root)
                except ValueError:
                    pass
                else:
                    raise ValueError("任务目录不能位于素材库内部")
                seen_sources.add(source_key)
                normalized.append({
                    "source": source,
                    "target_dir": target_dir,
                    "image": image,
                    "task_label": str(raw_assignment.get("task_label") or ""),
                })
            if not normalized:
                raise ValueError("请至少选择一张要分配的图片")

            moved = []
            try:
                for assignment in normalized:
                    target_dir = assignment["target_dir"]
                    data_directory(target_dir).ensure(parents=True, exist_ok=True)
                    target = self._unique_copy_target(
                        target_dir,
                        assignment["source"].name,
                    )
                    data_io.move(str(assignment["source"]), str(target))
                    moved.append({
                        "source": assignment["source"],
                        "target": target,
                        "image": assignment["image"],
                        "task_label": assignment["task_label"],
                    })

                removed_materials = [
                    material
                    for material in state.get("materials", [])
                    if not str(material.get("path") or "").strip()
                    or not material_directory_has_files(material.get("path"))
                ]
                if removed_materials:
                    removed_ids = {
                        str(material.get("id") or "")
                        for material in removed_materials
                    }
                    state["materials"] = [
                        material
                        for material in state.get("materials", [])
                        if str(material.get("id") or "") not in removed_ids
                    ]
                    state["version"] = max(4, _integer(state.get("version"), 4))
                    self._write(state)
            except Exception:
                for item in reversed(moved):
                    target = item["target"]
                    source = item["source"]
                    try:
                        if target.exists():
                            data_directory(source.parent).ensure(parents=True, exist_ok=True)
                            data_io.move(str(target), str(source))
                    except OSError:
                        pass
                raise

            for material in removed_materials:
                path = Path(str(material.get("path") or ""))
                if path.is_dir() and not material_directory_has_files(path):
                    data_io.rmtree(path, ignore_errors=True)
            return {
                "moved": [
                    {
                        "source": str(item["source"]),
                        "target": str(item["target"]),
                        "material_id": item["image"]["material_id"],
                        "material_name": item["image"]["material_name"],
                        "source_kind": item["image"]["source_kind"],
                        "task_label": item["task_label"],
                    }
                    for item in moved
                ],
                "removed_materials": removed_materials,
            }

    def list_people(self):
        return self.load()["people"]

    def _settle(self, items, now):
        settled = []
        for item in items:
            row = dict(item)
            row["quantity"] = current_quantity(item, now)
            row["updated_at"] = now
            settled.append(row)
        return settled

    def add_item(self, name, quantity, daily_usage):
        name = str(name or "").strip()
        if not name:
            raise ValueError("库存名称不能为空")
        with self.lock:
            state = self.load()
            if any(item["name"].casefold() == name.casefold() for item in state["items"]):
                raise ValueError("已经有同名库存：{}".format(name))
            now = time.time()
            state["items"] = self._settle(state["items"], now)
            item = {
                "id": uuid.uuid4().hex,
                "name": name,
                "quantity": _number(quantity),
                "daily_usage": _number(daily_usage),
                "updated_at": now,
                "modified_at": now,
            }
            state["items"].append(item)
            self._write(state)
            return item

    def update_item(self, item_id, name, quantity, daily_usage):
        name = str(name or "").strip()
        if not name:
            raise ValueError("库存名称不能为空")
        with self.lock:
            state = self.load()
            now = time.time()
            state["items"] = self._settle(state["items"], now)
            if any(
                item["id"] != item_id and item["name"].casefold() == name.casefold()
                for item in state["items"]
            ):
                raise ValueError("已经有同名库存：{}".format(name))
            for item in state["items"]:
                if item["id"] == item_id:
                    item.update(
                        name=name,
                        quantity=_number(quantity),
                        daily_usage=_number(daily_usage),
                        updated_at=now,
                        modified_at=now,
                    )
                    self._write(state)
                    return item
            raise KeyError("找不到要修改的库存")

    def add_stock(self, item_id, amount):
        amount = _number(amount)
        if amount <= 0:
            raise ValueError("补充数量必须大于 0")
        with self.lock:
            state = self.load()
            now = time.time()
            state["items"] = self._settle(state["items"], now)
            for item in state["items"]:
                if item["id"] == item_id:
                    item["quantity"] += amount
                    item["modified_at"] = now
                    self._write(state)
                    return item
            raise KeyError("找不到要补充的库存")

    def delete_item(self, item_id):
        with self.lock:
            state = self.load()
            before = len(state["items"])
            state["items"] = [item for item in state["items"] if item["id"] != item_id]
            if len(state["items"]) == before:
                raise KeyError("找不到要删除的库存")
            self._write(state)

    def summary(self, now=None):
        return inventory_summary(self.list_items(), now)

    @staticmethod
    def _safe_material_directory_name(name):
        safe_name = re.sub(r'[\\/:*?"<>|]+', "_", str(name or "")).strip(" .")
        return safe_name[:80] or "素材"

    @staticmethod
    def _unique_copy_target(parent, source_name):
        source_name = str(source_name or "素材")
        candidate = parent / source_name
        if not candidate.exists():
            return candidate
        source_path = Path(source_name)
        stem = source_path.stem or "素材"
        suffix = source_path.suffix
        index = 2
        while True:
            candidate = parent / f"{stem} ({index}){suffix}"
            if not candidate.exists():
                return candidate
            index += 1

    def _normalize_material_sources(self, source_paths):
        sources = []
        seen = set()
        material_root = self.material_root.resolve()
        for raw_path in source_paths or ():
            text = str(raw_path or "").strip().strip('"')
            if not text:
                continue
            if text.casefold().startswith(("http://", "https://")):
                try:
                    drive_link = parse_material_drive_link(text)
                except DownloadError as error:
                    raise ValueError(f"不支持的素材链接：{error}") from error
                key = f"google_drive:{drive_link.identity}"
                if key not in seen:
                    seen.add(key)
                    sources.append({
                        "type": "google_drive",
                        "value": text,
                        "label": (
                            "Google Drive 文件夹"
                            if drive_link.is_folder
                            else "Google Drive 文件"
                        ),
                    })
                continue
            source = Path(text).expanduser()
            if not source.exists():
                raise ValueError(f"素材来源不存在：{source}")
            source = source.resolve()
            if source == material_root or material_root in source.parents:
                raise ValueError("不能把素材库自身或其内部目录再次加入素材库")
            key = os.path.normcase(str(source))
            if key not in seen:
                seen.add(key)
                sources.append({
                    "type": "local",
                    "value": str(source),
                    "label": source.name,
                })
        if not sources:
            raise ValueError("请添加至少一个本地文件、文件夹或 Google Drive 链接")
        return sources

    @staticmethod
    def _material_source_summary(sources):
        local_count = sum(item.get("type") == "local" for item in sources)
        drive_count = sum(item.get("type") == "google_drive" for item in sources)
        library_count = sum(
            item.get("type") == "material_library" for item in sources
        )
        known_count = local_count + drive_count + library_count
        other_count = max(0, len(sources) - known_count)
        parts = []
        if local_count:
            parts.append(f"本地 {local_count}")
        if drive_count:
            parts.append(f"网盘 {drive_count}")
        if library_count:
            parts.append(f"素材库 {library_count}")
        if other_count:
            parts.append(f"其他 {other_count}")
        return " / ".join(parts)

    @property
    def people_root(self):
        return self.material_root / "人物素材"

    @staticmethod
    def _person_avatar_directory(person_id, external_directory):
        """Shared by create/update; only the program-owned avatar is private."""
        from model.AppDataStorage import application_storage
        storage = application_storage()
        if not storage.protected:
            return Path(external_directory)
        storage.check(write=True)
        identity = hashlib.sha256(str(person_id).encode()).hexdigest()[:20]
        return storage.for_plugin('inventory').directory('avatars').directory(identity).ensure()

    @staticmethod
    def _normalize_google_sheet_links(values, strict=True):
        if isinstance(values, str):
            values = re.split(r"[\s,，;；]+", values)
        elif not isinstance(values, (list, tuple, set)):
            values = [] if values is None else [values]
        links = []
        seen_keys = set()
        for value in values:
            link = str(value or "").strip()
            if not link:
                continue
            match = GOOGLE_SHEET_LINK_RE.fullmatch(link)
            if not match:
                if strict:
                    raise ValueError(f"不是有效的 Google 表格链接：{link}")
                continue
            spreadsheet_id = match.group(1)
            gid_match = re.search(r"(?:[?#&]gid=)(\d+)", link, flags=re.IGNORECASE)
            link_key = (spreadsheet_id, gid_match.group(1) if gid_match else "")
            if link_key in seen_keys:
                continue
            seen_keys.add(link_key)
            links.append(link)
        return links

    @staticmethod
    def _normalize_avatar_source(value):
        text = str(value or "").strip().strip('"')
        if not text:
            return None
        path = Path(text).expanduser()
        if not path.is_file():
            raise ValueError(f"人物图片不存在：{path}")
        if path.suffix.lower() not in PERSON_AVATAR_SUFFIXES:
            raise ValueError("人物图片仅支持 PNG、JPG、WEBP、BMP 或 GIF")
        return path.resolve()

    def _download_checkpoint(self, operation, identity, sources):
        if not any(source.get("type") == "google_drive" for source in sources):
            return None
        key = json.dumps([operation, identity, sources], ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        return self.material_root / ".download-checkpoints.tmp" / digest

    @staticmethod
    def _clear_download_checkpoint(path):
        if path is None:
            return
        data_io.rmtree(path, ignore_errors=True)
        try:
            data_directory(path.parent).remove()
        except OSError:
            pass

    @staticmethod
    def _link_or_copy(source, target):
        try:
            data_io.link(source, target)
        except OSError:
            data_io.copy2(source, target)
        return target

    def _copy_material_sources(
        self, sources, staging_dir, progress_callback=None, download_checkpoint=None,
    ):
        duplicate_index = None
        parallel = len(sources) > 1 and all(item["type"] == "google_drive" for item in sources)
        dedup_lock = threading.RLock()

        def download_directory(index):
            if download_checkpoint is not None:
                return download_checkpoint / f"source-{index}"
            return staging_dir / f".drive-source-{index}"

        def download_error(error):
            if download_checkpoint is not None and any(
                path.is_file() for path in download_checkpoint.rglob("*")
            ):
                raise DownloadError(
                    f"{error}。已下载部分保存在 {download_checkpoint}；"
                    "使用相同名称和来源再次提交即可继续。"
                ) from error
            if download_checkpoint is not None:
                self._clear_download_checkpoint(download_checkpoint)
            raise error

        def build_index():
            roots = [self.material_root, staging_dir]
            if download_checkpoint is not None:
                roots.append(download_checkpoint)
            return MaterialDuplicateIndex(roots)

        def transfer(index, item, **options):
            folder = download_directory(index)
            data_directory(folder).ensure(parents=True, exist_ok=download_checkpoint is not None)
            return download_google_drive_source(
                item["value"], folder, progress_callback=progress_callback,
                duplicate_index=duplicate_index, reuse_existing=download_checkpoint is not None,
                **({"cancelled": self.archive_canceled} if self.archive_canceled is not None else {}),
                **options,
            )

        if parallel:
            duplicate_index = build_index()
            meter = FileProgress(len(sources), "库存网盘来源已处理", progress_callback, self.download_progress)
            errors = []
            with DriveDownloadClients(load_drive_service) as clients:
                def transfer_source(job):
                    index, item = job
                    # Nested Drive folders stay serial here: the *whole* import
                    # must use at most the configured limit, not that many per link.
                    return transfer(index, item, workers=1, dedup_lock=dedup_lock,
                                    service_factory=clients.get)

                for _item, _result, error in completed_downloads(enumerate(sources, 1),
                        transfer_source, workers=min(self.download_workers, len(sources)),
                        cancelled=self.archive_canceled):
                    if error is not None:
                        errors.append(error)
                    meter.advance()
            if self.archive_canceled and self.archive_canceled():
                download_error(InterruptedError("库存下载已取消"))
            if errors:
                download_error(errors[0])

        for index, source_info in enumerate(sources, 1):
            if self.archive_canceled and self.archive_canceled():
                download_error(InterruptedError("库存下载已取消"))
            if progress_callback is not None:
                progress_callback(
                    f"正在处理来源 {index}/{len(sources)}：{source_info['label']}"
                )
            if source_info["type"] == "local":
                source = Path(source_info["value"])
                target = self._unique_copy_target(staging_dir, source.name)
                if source.is_dir():
                    data_io.copytree(str(source), str(target))
                else:
                    data_io.copy2(str(source), str(target))
                if duplicate_index is not None:
                    duplicate_index.register_tree(target)
                continue

            download_dir = download_directory(index)
            if not parallel:
                if duplicate_index is None:
                    duplicate_index = build_index()
                try:
                    transfer(index, source_info, workers=self.download_workers,
                             **({"file_progress": self.download_progress} if self.download_progress else {}))
                except Exception as error:
                    download_error(error)
            for downloaded in list(download_dir.iterdir()):
                if downloaded.name.endswith((".part", ".resume.json", ".complete.json")):
                    continue
                if downloaded.is_symlink() or (downloaded.is_dir() and any(
                    child.is_symlink() for child in downloaded.rglob("*")
                )):
                    raise ValueError("网盘下载缓存包含符号链接，已停止入库")
                if downloaded.is_dir() and not material_directory_has_files(downloaded):
                    if downloaded.is_symlink() or downloaded.parent != download_dir:
                        raise ValueError("网盘下载目录异常，已停止入库")
                    if download_checkpoint is None:
                        data_io.rmtree(downloaded)
                    continue
                target = self._unique_copy_target(staging_dir, downloaded.name)
                if download_checkpoint is None:
                    data_io.move(str(downloaded), str(target))
                elif downloaded.is_dir():
                    data_io.copytree(str(downloaded), str(target), copy_function=self._link_or_copy,
                                    ignore=shutil.ignore_patterns("*.part", "*.resume.json",
                                                                  "*.complete.json"))
                else:
                    self._link_or_copy(str(downloaded), str(target))
                if self.auto_extract:
                    from model.InventoryArchive import finish_download, suffix
                    archives=(tuple(p for p in target.rglob('*') if p.is_file() and suffix(p))
                              if target.is_dir() else (target,))
                    for archive in archives:
                        out,_unpacked=finish_download(archive,True,log=progress_callback,cancelled=self.archive_canceled)
                        if archive==target:
                            target=out
                duplicate_index.register_tree(target)
            if download_checkpoint is None:
                data_directory(download_dir).remove()
        if self.archive_canceled and self.archive_canceled():
            download_error(InterruptedError("库存下载已取消"))

    @staticmethod
    def _remove_material_path(path):
        path = Path(path)
        if path.is_dir():
            data_io.rmtree(path, ignore_errors=True)
            return
        try:
            data_file(path).unlink()
        except OSError:
            pass

    def add_material(
        self,
        name,
        source_paths,
        progress_callback=None,
        use_drive_folder_name=False,
    ):
        name = str(name or "").strip()
        if not name and not use_drive_folder_name:
            raise ValueError("素材名称不能为空")
        sources = self._normalize_material_sources(source_paths)
        if use_drive_folder_name:
            folder_source = next(
                (
                    item for item in sources
                    if item.get("type") == "google_drive"
                    and parse_material_drive_link(item.get("value", "")).is_folder
                ),
                None,
            )
            if folder_source is None:
                raise ValueError(
                    "已勾选“使用谷歌文件夹名称”，"
                    "但素材来源中没有 Google Drive 文件夹链接"
                )
            if progress_callback is not None:
                progress_callback("正在读取 Google Drive 文件夹名称…")
            try:
                name = resolve_google_drive_folder_name(folder_source["value"])
            except DownloadError as error:
                raise ValueError(str(error)) from error

        name = self.validate_material_name(name)

        material_id = uuid.uuid4().hex
        data_directory(self.material_root).ensure(parents=True, exist_ok=True)
        checkpoint = self._download_checkpoint("material_add", name, sources)
        staging_dir = self.material_root / f".{material_id}.tmp"
        final_dir = self.material_root / (
            f"{self._safe_material_directory_name(name)}-{material_id[:8]}"
        )
        try:
            data_directory(staging_dir).ensure()
            self._copy_material_sources(
                sources,
                staging_dir,
                progress_callback=progress_callback,
                download_checkpoint=checkpoint,
            )
            if not material_directory_has_files(staging_dir):
                raise ValueError("没有可保存的新文件；重复的网盘素材已自动跳过")

            with self.lock:
                state = self.load()
                self.validate_material_name(name, state=state)

                data_io.replace(str(staging_dir), str(final_dir))
                created_at = datetime.now().astimezone().isoformat(timespec="seconds")
                material = {
                    "id": material_id,
                    "name": name,
                    "path": str(final_dir.resolve()),
                    "created_at": created_at,
                    "updated_at": created_at,
                    "source_count": len(sources),
                    "source_summary": self._material_source_summary(sources),
                    "sources": sources,
                }
                state["materials"].append(material)
                state["version"] = 4
                state["material_library_root"] = str(self.material_root.resolve())
                try:
                    self._write(state)
                except OSError:
                    data_io.rmtree(final_dir, ignore_errors=True)
                    raise
                self._clear_download_checkpoint(checkpoint)
                return material
        except Exception:
            data_io.rmtree(staging_dir, ignore_errors=True)
            raise

    def append_material(self, material_id, source_paths, progress_callback=None):
        pre_state = self.load()
        pre_material = next(
            (item for item in pre_state["materials"] if item["id"] == material_id),
            None,
        )
        if pre_material is None:
            raise KeyError("找不到要追加的素材")

        pre_dir = Path(pre_material["path"])
        if not pre_dir.exists():
            raise ValueError("素材保存位置已经不存在，请先点击“查库”清理记录")
        if not pre_dir.is_dir():
            raise ValueError("素材保存位置不是文件夹，无法追加内容")

        sources = self._normalize_material_sources(source_paths)
        data_directory(self.material_root).ensure(parents=True, exist_ok=True)
        checkpoint = self._download_checkpoint("material_append", material_id, sources)
        staging_dir = self.material_root / (
            f".{material_id}.append-{uuid.uuid4().hex[:8]}.tmp"
        )
        moved_targets = []
        try:
            data_directory(staging_dir).ensure()
            self._copy_material_sources(
                sources,
                staging_dir,
                progress_callback=progress_callback,
                download_checkpoint=checkpoint,
            )
            if not material_directory_has_files(staging_dir):
                raise ValueError("没有可追加的新文件；重复的网盘素材已自动跳过")

            with self.lock:
                state = self.load()
                material = next(
                    (item for item in state["materials"] if item["id"] == material_id),
                    None,
                )
                if material is None:
                    raise KeyError("找不到要追加的素材")

                final_dir = Path(material["path"])
                if not final_dir.exists():
                    raise ValueError("素材保存位置已经不存在，请先点击“查库”清理记录")
                if not final_dir.is_dir():
                    raise ValueError("素材保存位置不是文件夹，无法追加内容")

                for staged_item in list(staging_dir.iterdir()):
                    target = self._unique_copy_target(final_dir, staged_item.name)
                    data_io.move(str(staged_item), str(target))
                    moved_targets.append(target)
                data_directory(staging_dir).remove()

                material["sources"] = list(material.get("sources", [])) + sources
                material["source_count"] = len(material["sources"])
                material["source_summary"] = self._material_source_summary(
                    material["sources"]
                )
                material["updated_at"] = datetime.now().astimezone().isoformat(
                    timespec="seconds"
                )
                state["version"] = 4
                state["material_library_root"] = str(self.material_root.resolve())
                self._write(state)
                self._clear_download_checkpoint(checkpoint)
                return material
        except Exception:
            for target in reversed(moved_targets):
                self._remove_material_path(target)
            data_io.rmtree(staging_dir, ignore_errors=True)
            raise

    def add_person(
        self,
        name,
        avatar_path="",
        google_sheet_links=None,
        source_paths=None,
        progress_callback=None,
        metadata=None,
        bindings=None,
    ):
        name = str(name or "").strip()
        if not name:
            raise ValueError("人物名称不能为空")

        pre_state = self.load()
        if any(item["name"].casefold() == name.casefold() for item in pre_state["people"]):
            raise ValueError(f"已经有同名人物：{name}")

        avatar_source = self._normalize_avatar_source(avatar_path)
        sheet_links = self._normalize_google_sheet_links(google_sheet_links)
        raw_sources = [value for value in (source_paths or []) if str(value or "").strip()]
        sources = self._normalize_material_sources(raw_sources) if raw_sources else []
        person_bindings = dict(bindings) if isinstance(bindings, dict) else {}
        person_bindings["google_sheets"] = sheet_links
        person_metadata = dict(metadata) if isinstance(metadata, dict) else {}

        person_id = uuid.uuid4().hex
        data_directory(self.people_root).ensure(parents=True, exist_ok=True)
        checkpoint = self._download_checkpoint("person_add", name, sources)
        staging_dir = self.people_root / f".{person_id}.tmp"
        final_dir = self.people_root / (
            f"{self._safe_material_directory_name(name)}-{person_id[:8]}"
        )
        private_avatar = None
        directory_installed = False
        record_committed = False
        try:
            data_directory(staging_dir).ensure()
            staging_material_dir = staging_dir / "素材"
            data_directory(staging_material_dir).ensure()
            avatar_name = ""
            if avatar_source is not None:
                avatar_name = f"人物图片{avatar_source.suffix.lower()}"
                avatar_dir = self._person_avatar_directory(person_id, staging_dir)
                avatar_target = avatar_dir / avatar_name
                if avatar_dir != staging_dir:
                    private_avatar = avatar_target
                data_io.copy2(str(avatar_source), str(avatar_target))
            if sources:
                self._copy_material_sources(
                    sources,
                    staging_material_dir,
                    progress_callback=progress_callback,
                    download_checkpoint=checkpoint,
                )
                if not material_directory_has_files(staging_material_dir):
                    raise ValueError("没有可保存的人物素材；重复的网盘素材已自动跳过")

            with self.lock:
                state = self.load()
                if any(item["name"].casefold() == name.casefold() for item in state["people"]):
                    raise ValueError(f"已经有同名人物：{name}")

                data_io.replace(str(staging_dir), str(final_dir))
                directory_installed = True
                now_text = datetime.now().astimezone().isoformat(timespec="seconds")
                person = {
                    "id": person_id,
                    "name": name,
                    "path": str(final_dir.resolve()),
                    "material_path": str((final_dir / "素材").resolve()),
                    "avatar_path": (
                        str((private_avatar or final_dir / avatar_name).resolve()) if avatar_name else ""
                    ),
                    "bindings": person_bindings,
                    "metadata": person_metadata,
                    "created_at": now_text,
                    "updated_at": now_text,
                    "source_count": len(sources),
                    "source_summary": self._material_source_summary(sources),
                    "sources": sources,
                }
                state["people"].append(person)
                state["version"] = 4
                state["material_library_root"] = str(self.material_root.resolve())
                self._write(state)
                record_committed = True
                self._clear_download_checkpoint(checkpoint)
                return person
        except Exception:
            # Once the record is committed, a later checkpoint-cleanup error
            # must not remove files that the saved person now references.
            if not record_committed:
                data_io.rmtree(staging_dir, ignore_errors=True)
                if directory_installed:
                    data_io.rmtree(final_dir, ignore_errors=True)
                if private_avatar is not None:
                    self._remove_material_path(private_avatar)
            raise

    def append_person_material(self, person_id, source_paths, progress_callback=None):
        pre_state = self.load()
        pre_person = next(
            (item for item in pre_state["people"] if item["id"] == person_id),
            None,
        )
        if pre_person is None:
            raise KeyError("找不到要追加素材的人物")
        pre_person_dir = Path(pre_person["path"])
        if not pre_person_dir.is_dir():
            raise ValueError("人物素材保存位置已经不存在，请先点击“查库”")

        sources = self._normalize_material_sources(source_paths)
        data_directory(self.people_root).ensure(parents=True, exist_ok=True)
        checkpoint = self._download_checkpoint("person_append", person_id, sources)
        staging_dir = self.people_root / (
            f".{person_id}.append-{uuid.uuid4().hex[:8]}.tmp"
        )
        moved_targets = []
        try:
            data_directory(staging_dir).ensure()
            self._copy_material_sources(
                sources,
                staging_dir,
                progress_callback=progress_callback,
                download_checkpoint=checkpoint,
            )
            if not material_directory_has_files(staging_dir):
                raise ValueError("没有可追加的人物素材；重复的网盘素材已自动跳过")

            with self.lock:
                state = self.load()
                person = next(
                    (item for item in state["people"] if item["id"] == person_id),
                    None,
                )
                if person is None:
                    raise KeyError("找不到要追加素材的人物")
                person_dir = Path(person["path"])
                if not person_dir.is_dir():
                    raise ValueError("人物素材保存位置已经不存在，请先点击“查库”")

                material_dir = Path(person["material_path"])
                data_directory(material_dir).ensure(parents=True, exist_ok=True)

                for staged_item in list(staging_dir.iterdir()):
                    target = self._unique_copy_target(material_dir, staged_item.name)
                    data_io.move(str(staged_item), str(target))
                    moved_targets.append(target)
                data_directory(staging_dir).remove()

                person["sources"] = list(person.get("sources", [])) + sources
                person["source_count"] = len(person["sources"])
                person["source_summary"] = self._material_source_summary(person["sources"])
                person["updated_at"] = datetime.now().astimezone().isoformat(
                    timespec="seconds"
                )
                state["version"] = 4
                self._write(state)
                self._clear_download_checkpoint(checkpoint)
                return person
        except Exception:
            for target in reversed(moved_targets):
                self._remove_material_path(target)
            data_io.rmtree(staging_dir, ignore_errors=True)
            raise

    def import_materials_to_person(
        self,
        person_id,
        material_ids,
        remove_originals=False,
        progress_callback=None,
    ):
        """Copy existing material-library entries into one person's material folder.

        The regular material directories are moved to a temporary holding directory
        before a destructive import is committed.  This lets both the copied person
        files and the original library entries be restored if the state write fails.
        """
        pre_state = self.load()
        pre_person = next(
            (item for item in pre_state["people"] if item["id"] == person_id),
            None,
        )
        if pre_person is None:
            raise KeyError("找不到要导入素材的人物")

        requested_ids = []
        seen_ids = set()
        for material_id in material_ids or ():
            material_id = str(material_id or "").strip()
            if material_id and material_id not in seen_ids:
                seen_ids.add(material_id)
                requested_ids.append(material_id)
        if not requested_ids:
            raise ValueError("请至少选择一项素材库素材")

        materials_by_id = {
            item["id"]: item for item in pre_state["materials"]
        }
        missing_ids = [
            material_id
            for material_id in requested_ids
            if material_id not in materials_by_id
        ]
        if missing_ids:
            raise KeyError("部分素材记录已经不存在，请刷新素材库后重试")
        selected_materials = [
            materials_by_id[material_id] for material_id in requested_ids
        ]

        person_dir = Path(pre_person["path"])
        if not person_dir.is_dir():
            raise ValueError("人物素材保存位置已经不存在，请先点击“查库”")
        source_paths = []
        seen_paths = set()
        for material in selected_materials:
            source_path = Path(material["path"])
            if not source_path.exists():
                raise ValueError(
                    f"素材“{material['name']}”的保存位置已经不存在，请先查库"
                )
            if not material_directory_has_files(source_path):
                raise ValueError(
                    f"素材“{material['name']}”的保存位置为空，请先查库"
                )
            normalized_path = os.path.normcase(str(source_path.resolve()))
            if normalized_path in seen_paths:
                raise ValueError("选中的素材记录指向同一目录，请先查库清理重复记录")
            seen_paths.add(normalized_path)
            source_paths.append(source_path)

        data_directory(self.people_root).ensure(parents=True, exist_ok=True)
        import_token = uuid.uuid4().hex[:8]
        staging_dir = self.people_root / (
            f".{person_id}.material-import-{import_token}.tmp"
        )
        holding_dir = self.material_root / (
            f".material-import-trash-{import_token}.tmp"
        )
        moved_targets = []
        held_paths = []

        try:
            data_directory(staging_dir).ensure()
            total = len(selected_materials)
            for index, (material, source_path) in enumerate(
                zip(selected_materials, source_paths),
                start=1,
            ):
                if progress_callback:
                    progress_callback(
                        f"正在导入素材库项目（{index}/{total}）：{material['name']}"
                    )
                group_name = self._safe_material_directory_name(material["name"])
                staged_group = self._unique_copy_target(staging_dir, group_name)
                if source_path.is_dir():
                    data_io.copytree(str(source_path), str(staged_group))
                else:
                    data_directory(staged_group).ensure()
                    data_io.copy2(
                        str(source_path),
                        str(staged_group / source_path.name),
                    )
                if not material_directory_has_files(staged_group):
                    raise ValueError(f"素材“{material['name']}”中没有可导入的文件")

            with self.lock:
                state = self.load()
                person = next(
                    (item for item in state["people"] if item["id"] == person_id),
                    None,
                )
                if person is None:
                    raise KeyError("找不到要导入素材的人物")
                curr_materials_by_id = {
                    item["id"]: item for item in state["materials"]
                }
                if any(mid not in curr_materials_by_id for mid in requested_ids):
                    raise KeyError("部分素材记录已经不存在，请刷新素材库后重试")

                material_dir = Path(person["material_path"])
                data_directory(material_dir).ensure(parents=True, exist_ok=True)

                for staged_item in list(staging_dir.iterdir()):
                    target = self._unique_copy_target(material_dir, staged_item.name)
                    data_io.move(str(staged_item), str(target))
                    moved_targets.append(target)
                data_directory(staging_dir).remove()

                imported_sources = [
                    {
                        "type": "material_library",
                        "value": material["id"],
                        "label": curr_materials_by_id[material["id"]]["name"],
                        "original_path": str(source_path.resolve()),
                        "removed_original": bool(remove_originals),
                    }
                    for material, source_path in zip(selected_materials, source_paths)
                ]
                person["sources"] = list(person.get("sources", [])) + imported_sources
                person["source_count"] = len(person["sources"])
                person["source_summary"] = self._material_source_summary(person["sources"])
                person["updated_at"] = datetime.now().astimezone().isoformat(
                    timespec="seconds"
                )

                if remove_originals:
                    data_directory(holding_dir).ensure()
                    for material, source_path in zip(selected_materials, source_paths):
                        held_path = self._unique_copy_target(
                            holding_dir,
                            source_path.name,
                        )
                        data_io.move(str(source_path), str(held_path))
                        held_paths.append((source_path, held_path))
                    state["materials"] = [
                        item
                        for item in state["materials"]
                        if item["id"] not in seen_ids
                    ]

                state["version"] = 4
                state["material_library_root"] = str(self.material_root.resolve())
                self._write(state)
        except Exception:
            for original_path, held_path in reversed(held_paths):
                if held_path.exists():
                    data_directory(original_path.parent).ensure(parents=True, exist_ok=True)
                    data_io.move(str(held_path), str(original_path))
            for target in reversed(moved_targets):
                self._remove_material_path(target)
            data_io.rmtree(staging_dir, ignore_errors=True)
            data_io.rmtree(holding_dir, ignore_errors=True)
            raise

        data_io.rmtree(holding_dir, ignore_errors=True)
        if progress_callback:
            progress_callback(
                f"已向人物“{person['name']}”导入 {len(selected_materials)} 项素材"
            )
        return {
            "person": person,
            "imported_materials": selected_materials,
            "removed_materials": selected_materials if remove_originals else [],
        }

    def update_person_profile(
        self,
        person_id,
        name,
        google_sheet_links=None,
        avatar_path="",
        remove_avatar=False,
        metadata_update=None,
    ):
        name = str(name or "").strip()
        if not name:
            raise ValueError("人物名称不能为空")
        with self.lock:
            state = self.load()
            person = next(
                (item for item in state["people"] if item["id"] == person_id),
                None,
            )
            if person is None:
                raise KeyError("找不到要修改的人物")
            if any(
                item["id"] != person_id and item["name"].casefold() == name.casefold()
                for item in state["people"]
            ):
                raise ValueError(f"已经有同名人物：{name}")

            person_dir = Path(person["path"])
            if not person_dir.is_dir():
                raise ValueError("人物素材保存位置已经不存在，请先点击“查库”")
            sheet_links = self._normalize_google_sheet_links(google_sheet_links)
            avatar_source = self._normalize_avatar_source(avatar_path)
            old_avatar_text = str(person.get("avatar_path") or "").strip()
            old_avatar = Path(old_avatar_text) if old_avatar_text else None
            new_avatar_target = None
            avatar_temp = None
            avatar_backup = None
            avatar_installed = False

            # Large task/material media stays external. New private avatar
            # copies and their rollback files belong in the encrypted namespace.
            avatar_dir = self._person_avatar_directory(person_id, person_dir)

            try:
                if avatar_source is not None:
                    same_avatar = (
                        old_avatar is not None
                        and old_avatar.exists()
                        and avatar_source == old_avatar.resolve()
                    )
                    if same_avatar:
                        new_avatar_target = old_avatar
                    else:
                        new_avatar_target = avatar_dir / (
                            f"人物图片{avatar_source.suffix.lower()}"
                        )
                        avatar_temp = avatar_dir / (
                            f".avatar-{uuid.uuid4().hex[:8]}.tmp{avatar_source.suffix.lower()}"
                        )
                        data_io.copy2(str(avatar_source), str(avatar_temp))
                        if new_avatar_target.exists():
                            avatar_backup = avatar_dir / (
                                f".avatar-backup-{uuid.uuid4().hex[:8]}"
                                f"{new_avatar_target.suffix}"
                            )
                            data_io.replace(str(new_avatar_target), str(avatar_backup))
                        data_io.replace(str(avatar_temp), str(new_avatar_target))
                        avatar_installed = True

                person["name"] = name
                bindings = dict(person.get("bindings", {}))
                bindings["google_sheets"] = sheet_links
                person["bindings"] = bindings
                metadata = dict(person.get("metadata", {}))
                if isinstance(metadata_update, dict):
                    metadata.update(metadata_update)
                person["metadata"] = metadata
                if new_avatar_target is not None:
                    person["avatar_path"] = str(new_avatar_target.resolve())
                elif remove_avatar:
                    person["avatar_path"] = ""
                person["updated_at"] = datetime.now().astimezone().isoformat(
                    timespec="seconds"
                )
                state["version"] = 4
                self._write(state)
            except Exception:
                if avatar_temp is not None:
                    self._remove_material_path(avatar_temp)
                if avatar_installed and new_avatar_target is not None:
                    self._remove_material_path(new_avatar_target)
                if avatar_backup is not None and avatar_backup.exists():
                    data_io.replace(str(avatar_backup), str(new_avatar_target))
                raise

            if avatar_backup is not None:
                self._remove_material_path(avatar_backup)
            current_avatar = str(person.get("avatar_path") or "").strip()
            if old_avatar is not None and old_avatar.exists():
                if not current_avatar or Path(current_avatar) != old_avatar:
                    self._remove_material_path(old_avatar)
            return person

    def remove_person_record(self, person_id):
        with self.lock:
            state = self.load()
            before = len(state["people"])
            state["people"] = [
                item for item in state["people"] if item["id"] != person_id
            ]
            if len(state["people"]) == before:
                raise KeyError("找不到要移除的人物")
            state["version"] = 4
            self._write(state)

    def check_people(self, *, check_canceled=None):
        with self.lock:
            state = self.load()
            kept = []
            removed = []
            cleared_avatars = []
            changed = False
            for person in state["people"]:
                if check_canceled:
                    check_canceled()
                if not Path(person["path"]).is_dir():
                    removed.append({**person, "check_reason": "人物素材目录不存在"})
                    changed = True
                    continue
                avatar_path = str(person.get("avatar_path") or "").strip()
                if avatar_path and not Path(avatar_path).is_file():
                    person["avatar_path"] = ""
                    cleared_avatars.append(person)
                    changed = True
                kept.append(person)
            if changed:
                if check_canceled:
                    check_canceled()
                state["people"] = kept
                state["version"] = 4
                self._write(state)
            # An empty registered person or its managed 素材 directory is
            # valid (e.g. someone created the profile before importing).
            protected = [person[key] for person in kept for key in ("path", "material_path")]
            protected.extend(material["path"] for material in state["materials"])
            deleted, skipped = _prune_empty_people_folders(
                self.material_root.resolve() / self.people_root.name, protected, check_canceled)
            return {
                "kept": kept,
                "removed": removed,
                "cleared_avatars": cleared_avatars,
                "empty_folders_removed": deleted,
                "empty_folders_skipped": skipped,
            }

    def remove_material_record(self, material_id):
        with self.lock:
            state = self.load()
            before = len(state["materials"])
            state["materials"] = [
                item for item in state["materials"] if item["id"] != material_id
            ]
            if len(state["materials"]) == before:
                raise KeyError("找不到要移除的素材")
            self._write(state)

    def check_materials(self):
        with self.lock:
            state = self.load()
            kept = []
            removed = []
            for material in state["materials"]:
                path = Path(material["path"])
                if not path.exists():
                    removed.append({**material, "check_reason": "保存位置不存在"})
                    continue
                try:
                    has_files = material_directory_has_files(path)
                except OSError:
                    kept.append(material)
                    continue
                if not has_files:
                    removed.append({**material, "check_reason": "素材目录已空"})
                    continue
                kept.append(material)
            if removed:
                state["materials"] = kept
                self._write(state)
            return {"kept": kept, "removed": removed}


def _prune_empty_people_folders(root, protected_paths, check_canceled=None):
    """Remove only verified empty directories, deepest first, under 人物素材."""
    check = check_canceled or (lambda: None)
    protected = {root, *(Path(os.path.abspath(path)) for path in protected_paths if path)}
    deleted = skipped = 0
    pending = [(root, False)]
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    private = getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0) | getattr(stat, "FILE_ATTRIBUTE_SYSTEM", 0)
    while pending:
        check()
        path, visited = pending.pop()
        try:
            info = path.lstat()
            flags = getattr(info, "st_file_attributes", 0)
            if not stat.S_ISDIR(info.st_mode) or flags & reparse or (path != root and flags & private):
                continue
            # Reject a junction/symlink in any descendant component, even if
            # it was changed after the parent directory was enumerated.
            if path.resolve(strict=True) != path:
                continue
            if visited:
                target = data_directory(path)
                if target.path == path and root in path.parents:
                    target.remove()  # rmdir: the OS atomically rejects a nonempty directory
                    deleted += 1
                continue
            children = []
            has_other_entries = False
            with os.scandir(path) as entries:
                for entry in entries:
                    check()
                    # Staging/rollback directories can legitimately be empty
                    # for a while. Hidden entries and all real files block rmdir.
                    if not entry.name.startswith(".") and entry.is_dir(follow_symlinks=False):
                        children.append((path / entry.name, False))
                    else:
                        has_other_entries = True
            if path not in protected and not has_other_entries:
                pending.append((path, True))
            pending.extend(children)
        except FileNotFoundError:
            continue  # Another process already removed it.
        except OSError as error:
            if not visited or (error.errno not in {errno.ENOTEMPTY, errno.EEXIST}
                               and getattr(error, "winerror", None) != 145):
                skipped += 1
    return deleted, skipped


def material_directory_has_files(path):
    path = Path(path)
    if path.is_file():
        return True
    if not path.is_dir():
        return False
    return any(child.is_file() for child in path.rglob("*"))


def material_directory_stats(path, cancelled=None):
    path = Path(path)
    if not path.exists():
        return {"status": "保存位置不存在", "file_count": 0, "size_bytes": 0}
    if path.is_file():
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        return {"status": "正常", "file_count": 1, "size_bytes": size}
    file_count = 0
    size_bytes = 0
    try:
        for child in path.rglob("*"):
            if cancelled and cancelled():
                raise InterruptedError("素材目录信息刷新已取消。")
            if child.is_file():
                file_count += 1
                try:
                    size_bytes += child.stat().st_size
                except OSError:
                    pass
    except OSError as error:
        return {
            "status": f"无法检查：{error}",
            "file_count": file_count,
            "size_bytes": size_bytes,
        }
    return {
        "status": "正常" if file_count else "目录已空",
        "file_count": file_count,
        "size_bytes": size_bytes,
    }

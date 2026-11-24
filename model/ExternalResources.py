"""Opt-in placement for public, replaceable plugin resources, never private state."""
import os
from pathlib import Path
import re
import shutil
import threading

from model.AppDataStorage import ManagedDirectory, application_storage
from model.PrivateDataCatalog import no_reparse


CONFIG_KEY = "external_resource_directory"
_LOCK = threading.RLock()
_RESERVE = 256 * 1024**2


def default_resource_root():
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return local / "AssistantTool" / "Resources"


def _absolute(value):
    if not isinstance(value, (str, Path)):
        raise ValueError("卷外资源目录必须是完整的本地路径。")
    path = Path(value).expanduser()
    if (not path.is_absolute() or ".." in path.parts
            or (os.name == "nt" and not re.fullmatch(r"[A-Za-z]:\\", path.anchor))):
        raise ValueError("请选择本地磁盘上的完整目录；不接受相对路径或网络共享。")
    return Path(os.path.abspath(path))


def _check_location(value, private):
    volume = getattr(getattr(private, "guard", None), "volume", None)
    excluded = Path(volume.root) if volume is not None else private.root
    if value.is_relative_to(excluded) or value.is_relative_to(private.root):
        raise ValueError("公开资源不能放在程序的私有数据区或当前绑定的加密卷内。")
    if private.resolve(value) != value:
        raise ValueError("该目录属于已迁移的私有数据，不能用作公开资源目录。")
    anchor = Path(value.anchor)
    if not anchor.is_dir():
        raise OSError("卷外资源磁盘不可用：" + str(anchor))
    if os.name == "nt":
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(str(anchor)) == 4:
            raise ValueError("不能把公开缓存目录设在映射的网络磁盘上。")
    try:
        no_reparse(value, anchor)
    except ValueError as error:
        raise ValueError("卷外资源目录不能使用符号链接或目录联接。") from error


def validate_resource_root(setting="", *, private=None):
    """Validation has no mkdir side effects, including in the settings form."""
    private = private if private is not None else application_storage()
    root = _absolute(default_resource_root() if setting in ("", None) else setting)
    _check_location(root, private)
    parent = root
    while not parent.exists():
        parent = parent.parent
    if not parent.is_dir():
        raise ValueError("资源路径或它的上级被普通文件占用。")
    return root


class _Namespace:
    protected = False  # Keep this resource broker separate from the VC data service.

    def __init__(self, root, private):
        self.root = root
        self.private = private

    def resolve(self, path):
        path = _absolute(path)
        if not path.is_relative_to(self.root):
            raise ValueError("不能访问插件资源目录之外的文件。")
        return path

    def check(self, path, *, write=False):
        path = self.resolve(path)
        _check_location(path, self.private)
        return path

    def check_capacity(self, path, required):
        parent = self.check(path, write=True)
        while not parent.exists():
            parent = parent.parent
        if shutil.disk_usage(parent).free < _RESERVE + max(0, int(required)):
            raise OSError("卷外资源磁盘空间不足；没有写入加密卷。")


class ResourceDirectory(ManagedDirectory):
    """Keep path validation lexical until the broker has rejected reparse points."""

    def _child(self, name):
        raw = str(name)
        relative = Path(raw)
        if not raw or not relative.parts or relative.is_absolute() or relative.drive or ".." in relative.parts or ":" in raw:
            raise ValueError("资源名称必须是插件目录内的相对名称。")
        return self.storage.check(self.path / relative)

    def directory(self, name):
        return ResourceDirectory(self._child(name), storage=self.storage)

    def require_space(self, required):
        self.storage.check_capacity(self.path, required)


class ExternalResources:
    def __init__(self, setting="", *, private=None, config_error=""):
        self.setting = setting
        self.private = private if private is not None else application_storage()
        self.config_error = config_error

    def for_plugin(self, plugin_id):
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,79}", str(plugin_id)):
            raise ValueError("插件资源命名空间无效。")
        if self.config_error:
            raise OSError(self.config_error)
        root = validate_resource_root(self.setting, private=self.private) / plugin_id
        return self._directory(root)

    def _directory(self, root):
        namespace = _Namespace(root, self.private)
        return ResourceDirectory(namespace.check(root), storage=namespace)


def external_resource_directory(path):
    """Host/diagnostic callers with an explicit, validated working directory."""
    resources = ExternalResources()
    return resources._directory(validate_resource_root(path, private=resources.private))


def application_resources():
    """One directory choice per running application; no hot swap mid-job."""
    private = application_storage()
    with _LOCK:
        resources = getattr(private, "_external_resources", None)
        if resources is None:
            try:
                config = private.file_at(private.root / "config.json").read_json(encoding="utf-8-sig")
                if not isinstance(config, dict):
                    raise ValueError("invalid configuration")
                resources = ExternalResources(config.get(CONFIG_KEY, ""), private=private)
            except FileNotFoundError:
                resources = ExternalResources(private=private)
            except (OSError, ValueError):
                resources = ExternalResources(private=private,
                    config_error="无法读取卷外资源目录设置；未写入其他位置。请检查配置后重启。")
            private._external_resources = resources
        return resources

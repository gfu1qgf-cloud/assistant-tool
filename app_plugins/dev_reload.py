"""Source-only hot reload for plugins with audited registration and lifecycles."""
from dataclasses import dataclass
from importlib import import_module, util
from importlib.abc import Loader, MetaPathFinder
from pathlib import Path
import sys
from uuid import uuid4

from qt_compat import QtCore, QtWidgets
from app_plugins.host import PluginContext, PluginHost, developer_reload_available
from model.AppDataStorage import data_file
from model.node_workflow.graph import NodeRegistry


@dataclass(frozen=True)
class _ReloadSpec:
    package: str
    class_name: str
    alias: str
    validate_modules: tuple = ()  # Empty means eagerly validate the entire small package.
    nodes: bool = False
    process_services: tuple = ()


# A workflow may hold a registry snapshot while it runs. Wait for these
# consumers too, without touching their tasks. Unrelated jobs don't block.
_WORKFLOW_OWNERS = ("node_workflow", "task_delivery", "smart_video_editor", "batch_text_video")
_PILOTS = {
    "temporary_totp": _ReloadSpec("app_plugins.builtin.temporary_totp", "TemporaryTotpPlugin", "temporary_totp_plugin"),
    "batch_text_video": _ReloadSpec("app_plugins.builtin.batch_text_video", "BatchTextVideoPlugin",
        "batch_text_video_plugin", ("ui", "background", "workflow_nodes", "node_effects"), nodes=True,
        process_services=("numeric_wheel", "thumbnails")),
    "video_stitch": _ReloadSpec("app_plugins.builtin.video_stitch", "VideoStitchPlugin",
        "video_stitch_plugin", nodes=True),
    "video_prompt_assistant": _ReloadSpec("app_plugins.builtin.video_prompt_assistant", "VideoPromptAssistantPlugin",
        "video_prompt_assistant_plugin"),
}


def unsupported_reason(host, plugin_id):
    if not developer_reload_available():
        return "正式 EXE 不支持源码重载。"
    if plugin_id not in _PILOTS or host.plugin(plugin_id) is None:
        return "该插件暂未接入安全重载，请使用重启生效。"
    if not host.is_enabled(plugin_id):
        return "该插件本次未启用，请先保存启用设置并重启。"
    return ""


def _source_directory(package):
    spec = util.find_spec(package)
    if spec is None or not spec.origin or spec.submodule_search_locations is None:
        raise RuntimeError("没有找到插件的 Python 源文件。")
    return Path(spec.origin).parent


class _SourceGeneration(MetaPathFinder, Loader):
    """Separate module identities: old callbacks never execute partially reloaded code."""

    def __init__(self, package, directory):
        self.name = package + "_dev_reload_" + uuid4().hex
        self.modules = {}
        # Freeze the source before running code, including lazily loaded dialog
        # modules. Compiling bytes reads the file's declared encoding and ignores
        # stale bytecode even for rapid, same-size edits.
        for file in sorted(directory.rglob("*.py")):
            relative = file.relative_to(directory)
            if "__pycache__" in relative.parts:
                continue
            if file.is_symlink() or not file.resolve().is_relative_to(directory.resolve()):
                raise ValueError("插件源码目录不能通过链接引用外部 Python 文件。")
            parts = list(relative.with_suffix("").parts)
            is_package = parts[-1] == "__init__"
            if is_package:
                parts.pop()
            name = ".".join([self.name, *parts])
            self.modules[name] = (str(file), compile(data_file(file).read_bytes(), str(file), "exec"), is_package)
        if self.name not in self.modules:
            raise ValueError("插件源码缺少 __init__.py。")

    def find_spec(self, fullname, path=None, target=None):
        item = self.modules.get(fullname)
        if item:
            file, _, is_package = item
            return util.spec_from_loader(fullname, self, origin=file, is_package=is_package)

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        file, code, _ = self.modules[module.__name__]
        module.__file__ = file
        exec(code, module.__dict__)

    def release(self):
        if self in sys.meta_path:
            sys.meta_path.remove(self)
        for name in tuple(sys.modules):
            if name == self.name or name.startswith(self.name + "."):
                sys.modules.pop(name, None)
        parent_name, _, child_name = self.name.rpartition(".")
        parent = sys.modules.get(parent_name)
        if parent is not None:
            vars(parent).pop(child_name, None)


class _StagedPluginHost:
    """A candidate can declare commands and nodes, never open windows or start host jobs."""

    register_command = PluginHost.register_command

    def __init__(self):
        self._commands = {}
        self.node_registry = NodeRegistry()


def _menu_shape(entries):
    return {key: (command.locations, command.order, command.submenu, command.checkable)
            for key, (_, command) in entries.items()}


def _ensure_ready(host, plugin_id, old, spec):
    manager = host._background_tasks
    if manager is not None:
        if not manager.is_accepting():
            raise RuntimeError("程序正在退出或暂停接单，不能重载插件。")
        if not manager.is_owner_settled(plugin_id):
            raise RuntimeError("该插件仍有排队、运行或收尾的后台任务，请等它完成再重载。没有取消任务。")
        if spec.nodes and any(not manager.is_owner_settled(owner) for owner in _WORKFLOW_OWNERS
                              if owner != plugin_id):
            raise RuntimeError("有渲染或节点工作流可能正在使用此插件的节点，请等后台任务结束。没有取消任务。")
    if (any(owner == plugin_id for entries in (host._settings_pages, host._main_widgets, host._tab_pages)
            for owner, _ in entries.values())
            or not spec.nodes and (plugin_id in host.node_registry.owners.values()
                                   or plugin_id in host.node_registry.workflow_type_owners.values())
            or any(entry.owner == plugin_id for entry in host.google_authorizations.entries())):
        raise RuntimeError("该插件注册了菜单以外的宿主服务，当前不能安全重载。")
    check = getattr(old, "can_reload", None)
    if not callable(check):
        raise RuntimeError("该版本没有安全重载检查，请正常重启一次。")
    allowed, reason = check()
    if not allowed:
        raise RuntimeError(reason or "该插件暂时不能重载。")
    if spec.nodes:
        controller = getattr(host.main_window, "node_workspace", None)
        check = getattr(controller, "can_refresh_plugin_nodes", None)
        if controller is not None and (not callable(check) or not check()):
            raise RuntimeError("请等节点预览结束，并关闭节点工作流窗口后再重载。不会停止任务或丢弃草稿。")


def _node_updates(live, staged, plugin_id, spec):
    updates = []
    for values, owners in (("definitions", "owners"), ("workflow_types", "workflow_type_owners")):
        old, new = getattr(live, values), getattr(staged, values)
        live_owners, new_owners = getattr(live, owners), getattr(staged, owners)
        if new and not spec.nodes:
            raise ValueError("该插件还未接入节点安全重载，请重启应用节点变更。")
        owned = {key for key, owner in live_owners.items() if owner == plugin_id}
        if owned - new.keys() or (new.keys() & old.keys()) - owned:
            raise ValueError("新代码删除了已注册的节点／工作流类型，或与其他插件冲突，请重启应用变更。")
        if values == "definitions":
            names = {d.lex.name for key, d in old.items() if key not in owned and d.lex is not None}
            if any(d.lex is not None and d.lex.name in names for d in new.values()):
                raise ValueError("新代码的 LEX 能力名与其他插件冲突。")
        updates.extend(((old, new), (live_owners, new_owners)))
    return updates


def _retire(old):
    # The normal application shutdown may cancel workers. A plugin that has
    # a dedicated reload hook must never go through that shutdown path.
    return getattr(old, "stop_for_reload", old.stop)()


def reload_plugin(host, plugin_id):
    """Commit only one approved plugin. Keep the old instance if preparation fails."""
    reason = unsupported_reason(host, plugin_id)
    if reason:
        raise RuntimeError(reason)
    app = QtWidgets.QApplication.instance()
    if app is None or QtCore.QThread.currentThread() != app.thread():
        raise RuntimeError("插件重载只能在主界面操作。")
    if getattr(host, "_development_reload_active", False):
        raise RuntimeError("已经有插件正在重载。")
    host._development_reload_active = True
    generation, new, installed = None, None, False
    try:
        old = host.plugin(plugin_id)
        spec = _PILOTS[plugin_id]
        _ensure_ready(host, plugin_id, old, spec)
        generation = _SourceGeneration(spec.package, _source_directory(spec.package))
        sys.meta_path.insert(0, generation)
        # These GUI services live for the process. Their Qt filters and
        # thumbnail workers must not end up calling a retired generation.
        for module in spec.process_services:
            sys.modules[generation.name + "." + module] = import_module(spec.package + "." + module)
        new_package = import_module(generation.name)
        # Compile every file, but avoid importing every optional feature of a
        # large plugin on the GUI thread. Validate its primary entry points.
        modules = ((generation.name + "." + module for module in spec.validate_modules)
                   if spec.validate_modules else generation.modules)
        for module_name in modules:
            import_module(module_name)
        new = getattr(new_package, spec.class_name)()
        if (new.plugin_id != plugin_id or int(getattr(new, "required_api_version", 1)) > host.api_version
                or not callable(getattr(new, "can_reload", None))
                or spec.nodes and not callable(getattr(new, "stop_for_reload", None))):
            raise ValueError("新代码的插件 ID、接口版本或重载约定不匹配。")
        staged = _StagedPluginHost()
        context = PluginContext(staged, plugin_id)
        new.register(context)
        old_commands = {key: row for key, row in host._commands.items() if row[0] == plugin_id}
        if not old_commands or _menu_shape(staged._commands) != _menu_shape(old_commands):
            raise ValueError("新代码改变了菜单结构，请重启程序应用。")
        if any(command.checkable or not callable(command.callback) for _, command in staged._commands.values()):
            raise ValueError("当前重载只支持普通菜单命令。")
        updates = _node_updates(host.node_registry, staged.node_registry, plugin_id, spec)
        if getattr(new, "start", None) is not None and new.start() is False:
            raise RuntimeError("新版本拒绝启动。")
        _ensure_ready(host, plugin_id, old, spec)

        # Existing QAction signal handlers dispatch by command ID. No need to
        # rebuild menus or touch another plugin's action objects.
        actions = []
        for key, (_, command) in staged._commands.items():
            for action in (host._main_actions.get(key), host._tool_actions.get(key)):
                if action is not None:
                    actions.append((action, command, action.text(), action.toolTip()))
        try:
            for action, command, _, _ in actions:
                action.setText(command.title)
                action.setToolTip(command.tooltip)
            if _retire(old) is False:
                raise RuntimeError("旧版本未能安全停止，未切换插件。")
        except (Exception, SystemExit):
            for action, _, text, tip in actions:
                action.setText(text)
                action.setToolTip(tip)
            raise
        context._host = host
        host._commands.update(staged._commands)
        for target, additions in updates:
            target.update(additions)
        if staged.node_registry.definitions or staged.node_registry.workflow_types:
            host._plugin_node_revision = getattr(host, "_plugin_node_revision", 0) + 1
        host._plugins[plugin_id] = new
        host._contexts[plugin_id] = context
        if getattr(host.main_window, spec.alias, None) is old:
            setattr(host.main_window, spec.alias, new)
        host._started.add(plugin_id)
        host._start_errors.pop(plugin_id, None)
        generations = vars(host).setdefault("_development_generations", {})
        prior = generations.get(plugin_id)
        generations[plugin_id] = generation
        installed = True
        if prior is not None:
            prior.release()
        return new
    except SystemExit as error:
        raise RuntimeError("插件源码尝试退出进程，未切换版本。") from error
    finally:
        if not installed and generation is not None:
            try:
                if new is not None and callable(getattr(new, "stop", None)):
                    _retire(new)
            except (Exception, SystemExit):
                pass  # Candidate never received the live host.
            finally:
                generation.release()
        host._development_reload_active = False

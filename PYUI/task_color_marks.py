"""User-selected task row backgrounds layered over language colors."""
import os

from qt_compat import QtCore, QtGui, QtWidgets
from model.AppDataStorage import application_storage


COLORS = (
    ("红色", "#E34A58"), ("橙色", "#EC8B24"), ("黄色", "#E5BB12"),
    ("绿色", "#26995C"), ("蓝色", "#3484E6"), ("紫色", "#9C59D1"),
)
_COLOR_ROLE = int(QtCore.Qt.ItemDataRole.UserRole) + 320
_COLOR_VALUES = frozenset(color for _, color in COLORS)
_FILENAME = "TaskColorMarks.json"


def _mix(base, accent, amount):
    return QtGui.QColor(*(round(a + (b - a) * amount)
                          for a, b in zip(base.getRgb()[:3], accent.getRgb()[:3])))


class TaskColorDelegate(QtWidgets.QStyledItemDelegate):
    def __init__(self, table):
        super().__init__(table)
        self._color_table = table

    def row_color(self, index):
        if getattr(self._color_table, "_manual_task_marks_active", False):
            return index.siblingAtColumn(0).data(_COLOR_ROLE)
        return None

    @staticmethod
    def apply_row_color(option, color):
        if not color:
            return
        roles = QtGui.QPalette.ColorRole
        base = option.palette.color(roles.Base)
        accent = QtGui.QColor(color)
        dark = base.lightness() < 128
        text = QtGui.QColor("#F1F3F4" if dark else "#202124")
        option.backgroundBrush = QtGui.QBrush(_mix(base, accent, .35 if dark else .26))
        option.palette.setColor(roles.Text, text)
        # Maintain a stronger selection tint so the mark is visible immediately.
        option.palette.setColor(roles.Highlight, _mix(base, accent, .55))
        option.palette.setColor(roles.HighlightedText, text)
        option.showDecorationSelected = True

    def paint(self, painter, option, index):
        color = self.row_color(index)
        if not color:
            return super().paint(painter, option, index)
        styled = QtWidgets.QStyleOptionViewItem(option)
        self.initStyleOption(styled, index)
        self.apply_row_color(styled, color)
        widget = styled.widget
        style = widget.style() if widget else QtWidgets.QApplication.style()
        style.drawControl(QtWidgets.QStyle.ControlElement.CE_ItemViewItem, styled, painter, widget)


class TaskColorMarks:
    def __init__(self, table, *, storage=None):
        self.table = table
        self._project = ""
        self._temporary = {}
        self._permanent = {}
        self._icons = {}
        self.table._manual_task_marks_active = False
        self.table.setItemDelegate(TaskColorDelegate(table))
        self._storage = application_storage() if storage is None else storage
        self._file = self._storage.file_at(self._storage.root / _FILENAME)
        self._read_failed = False
        try:
            self._permanent = self._load_permanent()
        except (OSError, ValueError):
            self._read_failed = True

    def _load_permanent(self):
        try:
            content = self._file.read_json()
        except FileNotFoundError:
            return {}
        if (not isinstance(content, dict) or content.get("version") != 1
                or not isinstance(content.get("projects"), dict)):
            raise ValueError("Invalid task color marks")
        result = {}
        for project, entries in content["projects"].items():
            if not isinstance(entries, list):
                raise ValueError("Invalid project entries")
            colors = {}
            for row in entries:
                if not (isinstance(row, list) and len(row) == 3
                        and all(isinstance(value, str) and value for value in row)
                        and row[2] in _COLOR_VALUES):
                    raise ValueError("Invalid task color")
                colors[tuple(row[:2])] = row[2]
            if colors:
                result[project] = colors
        return result

    def bind_project(self, project):
        # The loader already resolves the project; switching dates uses memory only.
        self._project = self._project_key(project) if project else ""
        self._render()

    def _project_key(self, project):
        path = os.path.normcase(os.path.abspath(os.fspath(project)))
        if self._storage.protected:
            root = os.path.normcase(os.fspath(self._storage.root))
            try:
                if os.path.commonpath((path, root)) == root:
                    return "volume:" + os.path.relpath(path, root)
            except ValueError:  # different drives
                pass
        return "path:" + path

    def _key(self, row):
        number = self.table.item(row, 0)
        kind = self.table.item(row, 2)
        if number is None or kind is None or not number.text().strip() or not kind.text().strip():
            return None
        return os.path.normcase(kind.text().strip()), os.path.normcase(number.text().strip())

    def _icon(self, color):
        if color not in self._icons:
            pixmap = QtGui.QPixmap(24, 24)
            pixmap.setDevicePixelRatio(2)
            pixmap.fill(QtGui.QColor(color))
            self._icons[color] = QtGui.QIcon(pixmap)
        return self._icons[color]

    def _render(self):
        colors = self._current_marks(self._project)
        if not colors and not self.table._manual_task_marks_active:
            return
        painted = changed = False
        with QtCore.QSignalBlocker(self.table):
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                if item is None:
                    continue
                color, previous = colors.get(self._key(row)), item.data(_COLOR_ROLE)
                painted |= bool(color)
                if color != previous:
                    item.setData(_COLOR_ROLE, color)
                    changed = True
        self.table._manual_task_marks_active = painted
        if changed:
            self.table.viewport().update()

    def _current_marks(self, project):
        return self._permanent.get(project, {}) | self._temporary.get(project, {})

    def _save_permanent(self, project, marks):
        if marks == self._permanent.get(project, {}):
            return True
        updated = dict(self._permanent)
        if marks:
            updated[project] = marks
        else:
            updated.pop(project, None)
        try:
            if self._read_failed:
                raise ValueError("Existing color marks could not be read")
            self._file.write_json({"version": 1, "projects": {
                namespace: [[*key, color] for key, color in sorted(colors.items())]
                for namespace, colors in updated.items()
            }})
        except (OSError, ValueError):
            QtWidgets.QMessageBox.warning(self.table, "未能保存任务颜色标记",
                "永久标记未修改。请检查程序数据卷是否可写、标记记录是否可读取，再重启软件重试。")
            return False
        self._permanent = updated
        return True

    def _set(self, project, keys, color, *, permanent=False):
        if not project or project != self._project:
            return
        temporary = dict(self._temporary.get(project, {}))
        saved = dict(self._permanent.get(project, {}))
        for key in keys:
            temporary.pop(key, None)
            saved.pop(key, None)
            if color:
                (saved if permanent else temporary)[key] = color
        # Don't report a downgrade to temporary unless the permanent entry
        # actually went away. A failed write never changes the visible marks.
        if permanent and self._read_failed:
            QtWidgets.QMessageBox.warning(self.table, "未能保存任务颜色标记",
                "原有永久标记无法读取，未覆盖记录。仍可以使用临时标记。")
            return
        if not self._save_permanent(project, saved):
            return
        if temporary:
            self._temporary[project] = temporary
        else:
            self._temporary.pop(project, None)
        self._render()

    def _clear_project(self, project):
        self._set(project, self._current_marks(project), None)

    def add_menu(self, parent_menu, rows):
        menu = parent_menu.addMenu("标记颜色")
        project = self._project
        keys = {key for row in rows if 0 <= row < self.table.rowCount() and not self.table.isRowHidden(row)
                if (key := self._key(row)) is not None}
        if not project or not keys:
            menu.setEnabled(False)
            return menu
        for permanent, name, marks in (
            (False, "临时标记（退出后清除）", self._temporary),
            (True, "永久标记（重启后保留）", self._permanent),
        ):
            submenu = menu.addMenu(name)
            current = marks.get(project, {})
            for caption, color in COLORS:
                action = submenu.addAction(self._icon(color), caption)
                action.setCheckable(True)
                action.setChecked(all(current.get(key) == color for key in keys))
                action.triggered.connect(
                    lambda _checked=False, choice=color, save=permanent: self._set(project, keys, choice, permanent=save))
        menu.addSeparator()
        marked = self._current_marks(project)
        clear = menu.addAction("清除所选标记")
        clear.setEnabled(any(key in marked for key in keys))
        clear.triggered.connect(lambda _checked=False: self._set(project, keys, None))
        clear_all = menu.addAction("清除本项目全部标记")
        clear_all.setEnabled(bool(marked))
        clear_all.triggered.connect(lambda _checked=False: self._clear_project(project))
        return menu

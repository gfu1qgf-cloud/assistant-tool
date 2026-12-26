from model.AppDataStorage import data_directory
from model.QtThreadLifecycle import connect_thread_finished, thread_is_active
import copy
import logging
import random
import hashlib
import json
import re
import traceback
from pathlib import Path
from types import SimpleNamespace
from model.BackgroundTasks import BackgroundTaskResultError, directory_resource
from model.ConfigTransactions import read_api_statuses

from qt_compat import QtCore, QtWidgets
from PYUI.wrapped_hint import WrappedHint

from app_plugins.api import (
    TASK_CONTEXT_MENU,
    PluginCommand,
    PluginMainWidget,
    PluginSettingsPage,
)
from model.ApiKeyHelper import (
    API_KEY_STATUSES_CONFIG_KEY,
    format_unix_time,
    normalize_api_keys,
    select_api_keys_for_attempt,
)
from model.AudioHelper import CreateAudio, CreateAudio3, CreateAudioLatest, CreateTTSAudio
from model.SensitiveData import redact_sensitive_text
from model.AudioSettings import audio_profile_voice_count, normalize_audio_settings
from model.SpokenDateCheck import date_context_snapshot, normalize_language, review_task_dates
from PYUI.main_setting_pyui import AudioProfileDialog


def generate_srt_whisper_only(*args, **kwargs):
    # Merely checking/skipping existing audio must not import the native model.
    from model.SubtitleHelper import generate_srt_whisper_only as generate
    return generate(*args, **kwargs)


TASK_AUDIO_SUBTITLE_CONFIG_KEY = "task_audio_subtitle"
TASK_MEDIA_SUBMENU = "音频与字幕"
MENU_VISIBILITY_KEYS = (
    ("show_audio_only", "生成任务音频【不带字幕】"),
    ("show_audio_with_subtitle", "生成任务音频【带字幕】"),
    ("show_audio_task_name", "生成任务音频【使用任务名】"),
    ("show_subtitle_default", "生成任务字幕"),
    ("show_subtitle_custom", "生成任务字幕【不使用默认配置】"),
)
DEFAULT_TASK_AUDIO_SUBTITLE_SETTINGS = {
    "show_audio_only": True,
    "show_audio_with_subtitle": True,
    "show_audio_task_name": True,
    "show_subtitle_default": True,
    "show_subtitle_custom": True,
    "subtitle_include_line_breaks": False,
    "subtitle_max_words_per_block": 0,
    "subtitle_block_gap_ms": -1,
    "overwrite_existing_subtitles": False,
    "check_audio_language": True,
    "accepted_audio_languages": ["sk"],
    "check_script_dates": True,
    "auto_fix_script_dates": False,
}
AUDIO_SUFFIXES = (".wav", ".mp3", ".m4a")
BASELINE_AUDIO_LANGUAGE = "sk"
AUDIO_LANGUAGE_NAMES = {
    "sk": "斯洛伐克语", "cs": "捷克语", "pl": "波兰语", "zh": "中文", "en": "英语",
    "fr": "法语", "de": "德语", "es": "西班牙语", "it": "意大利语", "pt": "葡萄牙语",
    "ru": "俄语", "uk": "乌克兰语", "ro": "罗马尼亚语", "hu": "匈牙利语", "sl": "斯洛文尼亚语",
    "hr": "克罗地亚语", "sr": "塞尔维亚语", "bg": "保加利亚语", "nl": "荷兰语", "el": "希腊语",
    "ar": "阿拉伯语", "tr": "土耳其语", "fa": "波斯语", "he": "希伯来语", "ja": "日语", "ko": "韩语",
    "sv": "瑞典语", "da": "丹麦语", "no": "挪威语", "fi": "芬兰语", "vi": "越南语", "th": "泰语",
    "id": "印度尼西亚语", "hi": "印地语", "unknown": "未识别",
}


def _accepted_languages(value):
    if isinstance(value, str):
        value = re.split(r"[,，;；\s]+", value.strip())
    if not isinstance(value, (list, tuple, set)):
        return [BASELINE_AUDIO_LANGUAGE]
    return sorted({normalize_language(code) for code in value if str(code).strip()
                   and re.fullmatch(r"[a-z]{2,3}|unknown", normalize_language(code))})


def _date_issue_signature(review):
    return hashlib.sha256(json.dumps([review.reference.isoformat(), [
        (issue.message, issue.start, issue.end) for issue in review.issues
    ]], ensure_ascii=False).encode()).hexdigest()


def _bounded_int(value, default, minimum, maximum):
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = int(default)
    return max(minimum, min(maximum, value))


def settings_from_config(config):
    config = config if isinstance(config, dict) else {}
    source = config.get(TASK_AUDIO_SUBTITLE_CONFIG_KEY)
    source = source if isinstance(source, dict) else {}
    result = dict(DEFAULT_TASK_AUDIO_SUBTITLE_SETTINGS)
    for key, _title in MENU_VISIBILITY_KEYS:
        if key in source:
            result[key] = bool(source[key])
    result["subtitle_include_line_breaks"] = bool(source.get(
        "subtitle_include_line_breaks",
        config.get("subtitle_include_line_breaks", False),
    ))
    result["subtitle_max_words_per_block"] = _bounded_int(
        source.get(
            "subtitle_max_words_per_block",
            config.get("subtitle_max_words_per_block", 0),
        ),
        0,
        0,
        50,
    )
    result["subtitle_block_gap_ms"] = _bounded_int(
        source.get(
            "subtitle_block_gap_ms",
            config.get("subtitle_block_gap_ms", -1),
        ),
        -1,
        -1,
        5000,
    )
    result["overwrite_existing_subtitles"] = bool(source.get(
        "overwrite_existing_subtitles", False
    ))
    for key in ("check_audio_language", "check_script_dates", "auto_fix_script_dates"):
        result[key] = bool(source.get(key, result[key]))
    result["accepted_audio_languages"] = _accepted_languages(source.get("accepted_audio_languages"))
    return result


def find_task_audio_file(target_dir, task_name=""):
    target_dir = Path(target_dir)
    stems = ["task_audio"]
    task_name = str(task_name or "").strip()
    if task_name and task_name.casefold() != "task_audio":
        stems.append(task_name)
    for stem in stems:
        for suffix in AUDIO_SUFFIXES:
            candidate = target_dir / (stem + suffix)
            if candidate.is_file():
                return candidate
    return None


class TaskAudioSubtitleSettingsPage:
    def __init__(self, parent=None):
        self.widget = QtWidgets.QWidget(parent)
        self.settings = dict(DEFAULT_TASK_AUDIO_SUBTITLE_SETTINGS)
        self.audio_settings = {}
        self._audio_settings_source_present = False
        self._audio_settings_modified = False
        layout = QtWidgets.QVBoxLayout(self.widget)
        tabs = QtWidgets.QTabWidget(self.widget)
        layout.addWidget(tabs)

        defaults_tab = QtWidgets.QWidget(tabs)
        defaults_layout = QtWidgets.QVBoxLayout(defaults_tab)
        menu_group = QtWidgets.QGroupBox("任务右键菜单", defaults_tab)
        menu_layout = QtWidgets.QVBoxLayout(menu_group)
        self.menu_checkboxes = {}
        for key, title in MENU_VISIBILITY_KEYS:
            checkbox = QtWidgets.QCheckBox(title, menu_group)
            self.menu_checkboxes[key] = checkbox
            menu_layout.addWidget(checkbox)
        defaults_layout.addWidget(menu_group)

        subtitle_group = QtWidgets.QGroupBox("默认字幕参数", defaults_tab)
        subtitle_form = QtWidgets.QFormLayout(subtitle_group)
        self.line_break_checkbox = QtWidgets.QCheckBox("保留任务文案换行", subtitle_group)
        self.max_words_spinbox = QtWidgets.QSpinBox(subtitle_group)
        self.max_words_spinbox.setRange(0, 50)
        self.max_words_spinbox.setSpecialValueText("按字符")
        self.max_words_spinbox.setSuffix(" 个")
        self.max_words_spinbox.setToolTip("设置 4 时会尽量形成每块 3–4 个单词。")
        self.gap_spinbox = QtWidgets.QSpinBox(subtitle_group)
        self.gap_spinbox.setRange(-1, 5000)
        self.gap_spinbox.setSpecialValueText("保留原间隔")
        self.gap_spinbox.setSuffix(" ms")
        self.gap_spinbox.setToolTip("设置 0 ms 时字幕块首尾相接。")
        self.overwrite_checkbox = QtWidgets.QCheckBox(
            "默认覆盖已经存在的 SRT", subtitle_group
        )
        subtitle_form.addRow("换行：", self.line_break_checkbox)
        subtitle_form.addRow("每块最多单词：", self.max_words_spinbox)
        subtitle_form.addRow("字幕块间隔：", self.gap_spinbox)
        subtitle_form.addRow("已有字幕：", self.overwrite_checkbox)
        defaults_layout.addWidget(subtitle_group)
        hint = WrappedHint(
            "主界面的字幕控件仍可用于快速调整；“临时配置”只影响本次右键操作，"
            "不会修改这里的全局默认值。",
            defaults_tab,
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#666;")
        defaults_layout.addWidget(hint)
        defaults_layout.addStretch(1)
        tabs.addTab(defaults_tab, "默认与菜单")

        check_tab = QtWidgets.QWidget(tabs)
        check_layout = QtWidgets.QVBoxLayout(check_tab)
        self.check_language = QtWidgets.QCheckBox("生成音频前检查语言", check_tab)
        check_layout.addWidget(self.check_language)
        language_label = QtWidgets.QLabel("我接受的语言（可多选，勾选后不再提醒）", check_tab)
        check_layout.addWidget(language_label)
        self.languages = QtWidgets.QListWidget(check_tab)
        self.languages.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.NoSelection)
        check_layout.addWidget(self.languages, 1)
        extra_layout = QtWidgets.QFormLayout()
        self.extra_languages = QtWidgets.QLineEdit(check_tab)
        self.extra_languages.setPlaceholderText("可选，如 sv、id；多个用逗号隔开")
        extra_label = QtWidgets.QLabel("其他语言代码：", check_tab)
        extra_label.setBuddy(self.extra_languages)
        extra_layout.addRow(extra_label, self.extra_languages)
        check_layout.addLayout(extra_layout)
        for control in (language_label, self.languages, extra_label, self.extra_languages):
            self.check_language.toggled.connect(control.setEnabled)
        self.check_dates = QtWidgets.QCheckBox("生成音频前检查台词日期和截止时间", check_tab)
        self.auto_fix_dates = QtWidgets.QCheckBox("自动修正明确的开场日期（仅本次配音和联动字幕）", check_tab)
        check_layout.addWidget(self.check_dates)
        check_layout.addWidget(self.auto_fix_dates)
        self.check_dates.toggled.connect(self.auto_fix_dates.setEnabled)
        self.check_language.setChecked(True)
        self.check_dates.setChecked(True)
        self._load_languages([BASELINE_AUDIO_LANGUAGE])
        check_hint = WrappedHint(
            "日期按明确的计划发布日期核对，没填则用当天。只做本地检查，不调用 AI，"
            "不把历史日期当成过期，也不擅自改动截止日期或任务表原文。", check_tab,
        )
        check_hint.setWordWrap(True)
        check_layout.addWidget(check_hint)
        tabs.addTab(check_tab, "生成前检查")

        profiles_tab = QtWidgets.QWidget(tabs)
        profiles_layout = QtWidgets.QVBoxLayout(profiles_tab)
        self.profile_table = QtWidgets.QTableWidget(profiles_tab)
        self.profile_table.setColumnCount(7)
        self.profile_table.setHorizontalHeaderLabels(
            ["名称", "模型", "Voice 数量", "语速", "音调", "稳定性", "性别/标签"]
        )
        self.profile_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.profile_table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.profile_table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.profile_table.verticalHeader().setVisible(False)
        header = self.profile_table.horizontalHeader()
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.Stretch)
        profiles_layout.addWidget(self.profile_table, 1)
        buttons = QtWidgets.QHBoxLayout()
        self.add_button = QtWidgets.QPushButton("新增", profiles_tab)
        self.edit_button = QtWidgets.QPushButton("查看/编辑", profiles_tab)
        self.copy_button = QtWidgets.QPushButton("复制", profiles_tab)
        self.remove_button = QtWidgets.QPushButton("删除", profiles_tab)
        for button in (self.add_button, self.edit_button, self.copy_button, self.remove_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        profiles_layout.addLayout(buttons)
        note = WrappedHint(
            "配置名称必须与任务表格中的语音参数一致。双击一项可以编辑。",
            profiles_tab,
        )
        note.setWordWrap(True)
        note.setStyleSheet("color:#666;")
        profiles_layout.addWidget(note)
        tabs.addTab(profiles_tab, "AI 语音配置")

        self.add_button.clicked.connect(self.add_profile)
        self.edit_button.clicked.connect(self.edit_profile)
        self.copy_button.clicked.connect(self.copy_profile)
        self.remove_button.clicked.connect(self.remove_profile)
        self.profile_table.itemSelectionChanged.connect(self._update_buttons)
        self.profile_table.doubleClicked.connect(
            lambda index: self.edit_profile(index.row())
        )
        self._update_buttons()

    @staticmethod
    def _number_text(value):
        try:
            return "{:g}".format(float(value))
        except (TypeError, ValueError):
            return ""

    def _load_languages(self, codes):
        self.languages.clear()
        accepted = set(codes)
        for code, name in AUDIO_LANGUAGE_NAMES.items():
            item = QtWidgets.QListWidgetItem(f"{name}（{code}）", self.languages)
            item.setData(QtCore.Qt.ItemDataRole.UserRole, code)
            item.setCheckState(QtCore.Qt.CheckState.Checked if code in accepted else QtCore.Qt.CheckState.Unchecked)
        self.extra_languages.setText(", ".join(sorted(accepted.difference(AUDIO_LANGUAGE_NAMES))))

    def _refresh_profiles(self, selected_name=""):
        self.profile_table.setRowCount(0)
        selected_row = -1
        for row, (name, profile) in enumerate(self.audio_settings.items()):
            self.profile_table.insertRow(row)
            values = (
                name,
                str(profile.get("model") or ""),
                str(audio_profile_voice_count(profile)),
                self._number_text(profile.get("speed")),
                str(profile.get("pitch") or ""),
                self._number_text(profile.get("stability")),
                str(profile.get("sex") or ""),
            )
            for column, value in enumerate(values):
                item = QtWidgets.QTableWidgetItem(value)
                if column in (2, 3, 4, 5):
                    item.setTextAlignment(QtCore.Qt.AlignCenter)
                self.profile_table.setItem(row, column, item)
            if name == selected_name:
                selected_row = row
        if selected_row >= 0:
            self.profile_table.selectRow(selected_row)
        self._update_buttons()

    def _selected_profile(self):
        row = self.profile_table.currentRow()
        item = self.profile_table.item(row, 0) if row >= 0 else None
        return item.text() if item is not None else ""

    def _update_buttons(self):
        enabled = bool(self._selected_profile())
        for button in (self.edit_button, self.copy_button, self.remove_button):
            button.setEnabled(enabled)

    def _open_profile_dialog(self, original_name="", profile=None, suggested_name=""):
        dialog = AudioProfileDialog(
            existing_names=self.audio_settings,
            original_name=original_name,
            profile=profile,
            suggested_name=suggested_name,
            parent=self.widget,
        )
        if dialog.exec() != QtWidgets.QDialog.Accepted:
            return None
        return dialog.result_name, dialog.result_profile

    def add_profile(self):
        result = self._open_profile_dialog(suggested_name="新语音配置")
        if result is not None:
            name, profile = result
            self.audio_settings[name] = profile
            self._audio_settings_modified = True
            self._refresh_profiles(name)

    def edit_profile(self, row=None):
        if isinstance(row, int) and row >= 0:
            self.profile_table.selectRow(row)
        original_name = self._selected_profile()
        if not original_name:
            return
        result = self._open_profile_dialog(
            original_name=original_name,
            profile=self.audio_settings[original_name],
        )
        if result is None:
            return
        name, profile = result
        updated = {}
        for existing_name, existing_profile in self.audio_settings.items():
            updated[name if existing_name == original_name else existing_name] = (
                profile if existing_name == original_name else existing_profile
            )
        self.audio_settings = updated
        self._audio_settings_modified = True
        self._refresh_profiles(name)

    def copy_profile(self):
        original_name = self._selected_profile()
        if not original_name:
            return
        suggested = original_name + " - 副本"
        suffix = 2
        folded = {name.casefold() for name in self.audio_settings}
        while suggested.casefold() in folded:
            suggested = f"{original_name} - 副本 {suffix}"
            suffix += 1
        result = self._open_profile_dialog(
            profile=copy.deepcopy(self.audio_settings[original_name]),
            suggested_name=suggested,
        )
        if result is not None:
            name, profile = result
            self.audio_settings[name] = profile
            self._audio_settings_modified = True
            self._refresh_profiles(name)

    def remove_profile(self):
        name = self._selected_profile()
        if not name:
            return
        answer = QtWidgets.QMessageBox.question(
            self.widget,
            "删除语音配置",
            f"确定删除“{name}”吗？\n引用这个名称的任务将无法生成音频。",
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.No,
        )
        if answer == QtWidgets.QMessageBox.Yes:
            self.audio_settings.pop(name, None)
            self._audio_settings_modified = True
            self._refresh_profiles()

    def load_config(self, config):
        source = config if isinstance(config, dict) else {}
        self.settings = settings_from_config(config)
        self.audio_settings = normalize_audio_settings(
            source.get("audio_settings", {})
        )
        # A host may provide a filtered view containing only its own settings.
        # Missing is not the same as an explicitly empty profile collection:
        # do not let a missing field erase the full config when the dialog is
        # saved.  Explicit user edits still take precedence.
        self._audio_settings_source_present = "audio_settings" in source
        self._audio_settings_modified = False
        for key, checkbox in self.menu_checkboxes.items():
            checkbox.setChecked(bool(self.settings[key]))
        self.line_break_checkbox.setChecked(
            self.settings["subtitle_include_line_breaks"]
        )
        self.max_words_spinbox.setValue(
            self.settings["subtitle_max_words_per_block"]
        )
        self.gap_spinbox.setValue(self.settings["subtitle_block_gap_ms"])
        self.overwrite_checkbox.setChecked(
            self.settings["overwrite_existing_subtitles"]
        )
        self.check_language.setChecked(self.settings["check_audio_language"])
        self._load_languages(self.settings["accepted_audio_languages"])
        self.check_dates.setChecked(self.settings["check_script_dates"])
        self.auto_fix_dates.setChecked(self.settings["auto_fix_script_dates"])
        self._refresh_profiles()

    def current_settings(self):
        settings = dict(DEFAULT_TASK_AUDIO_SUBTITLE_SETTINGS)
        for key, checkbox in self.menu_checkboxes.items():
            settings[key] = checkbox.isChecked()
        settings.update({
            "subtitle_include_line_breaks": self.line_break_checkbox.isChecked(),
            "subtitle_max_words_per_block": self.max_words_spinbox.value(),
            "subtitle_block_gap_ms": self.gap_spinbox.value(),
            "overwrite_existing_subtitles": self.overwrite_checkbox.isChecked(),
            "check_audio_language": self.check_language.isChecked(),
            "accepted_audio_languages": sorted(set(_accepted_languages(self.extra_languages.text())).union(
                self.languages.item(i).data(QtCore.Qt.ItemDataRole.UserRole)
                for i in range(self.languages.count())
                if self.languages.item(i).checkState() == QtCore.Qt.CheckState.Checked
            )),
            "check_script_dates": self.check_dates.isChecked(),
            "auto_fix_script_dates": self.auto_fix_dates.isChecked(),
        })
        return settings

    def update_config(self, config):
        settings = self.current_settings()
        config[TASK_AUDIO_SUBTITLE_CONFIG_KEY] = settings
        if (
            self._audio_settings_source_present
            or self._audio_settings_modified
        ):
            config["audio_settings"] = copy.deepcopy(self.audio_settings)
        config["subtitle_include_line_breaks"] = settings[
            "subtitle_include_line_breaks"
        ]
        config["subtitle_max_words_per_block"] = settings[
            "subtitle_max_words_per_block"
        ]
        config["subtitle_block_gap_ms"] = settings["subtitle_block_gap_ms"]


class SubtitleOptionsDialog(QtWidgets.QDialog):
    def __init__(self, settings, parent=None):
        super().__init__(parent)
        settings = dict(settings or {})
        self.setWindowTitle("本次字幕配置")
        layout = QtWidgets.QVBoxLayout(self)
        form = QtWidgets.QFormLayout()
        self.line_break_checkbox = QtWidgets.QCheckBox("保留任务文案换行", self)
        self.line_break_checkbox.setChecked(
            bool(settings.get("subtitle_include_line_breaks", False))
        )
        self.max_words_spinbox = QtWidgets.QSpinBox(self)
        self.max_words_spinbox.setRange(0, 50)
        self.max_words_spinbox.setSpecialValueText("按字符")
        self.max_words_spinbox.setSuffix(" 个")
        self.max_words_spinbox.setValue(int(settings.get("subtitle_max_words_per_block", 0)))
        self.gap_spinbox = QtWidgets.QSpinBox(self)
        self.gap_spinbox.setRange(-1, 5000)
        self.gap_spinbox.setSpecialValueText("保留原间隔")
        self.gap_spinbox.setSuffix(" ms")
        self.gap_spinbox.setValue(int(settings.get("subtitle_block_gap_ms", -1)))
        self.overwrite_checkbox = QtWidgets.QCheckBox("覆盖已经存在的 SRT", self)
        self.overwrite_checkbox.setChecked(
            bool(settings.get("overwrite_existing_subtitles", False))
        )
        form.addRow("换行：", self.line_break_checkbox)
        form.addRow("每块最多单词：", self.max_words_spinbox)
        form.addRow("字幕块间隔：", self.gap_spinbox)
        form.addRow("已有字幕：", self.overwrite_checkbox)
        layout.addLayout(form)
        note = QtWidgets.QLabel("这些参数只用于本次操作，不会修改全局默认配置。", self)
        note.setStyleSheet("color:#666;")
        layout.addWidget(note)
        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel,
            self,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self):
        return {
            "subtitle_include_line_breaks": self.line_break_checkbox.isChecked(),
            "subtitle_max_words_per_block": self.max_words_spinbox.value(),
            "subtitle_block_gap_ms": self.gap_spinbox.value(),
            "overwrite_existing_subtitles": self.overwrite_checkbox.isChecked(),
        }


class TaskAudioSubtitleWorker(QtCore.QThread):
    progress = QtCore.pyqtSignal(str, int)
    completed = QtCore.pyqtSignal(dict)
    failed = QtCore.pyqtSignal(str, str)

    def __init__(self, plugin, operation, jobs, options, parent=None):
        super().__init__(parent)
        self.plugin = plugin
        self.operation = operation
        self.jobs = list(jobs)
        self.options = dict(options or {})

    def run(self):
        try:
            result = self.plugin._execute_jobs(
                self.operation,
                self.jobs,
                self.options,
                lambda message, level=logging.INFO: self.progress.emit(
                    str(message), int(level)
                ),
                interrupted=self.isInterruptionRequested,
            )
            self.completed.emit(result)
        except Exception as error:
            self.failed.emit(
                f"{type(error).__name__}: {error}", traceback.format_exc()
            )


class TaskAudioSubtitleQuickActions(QtWidgets.QWidget):
    def __init__(self, plugin, config=None, parent=None):
        super().__init__(parent)
        self.plugin = plugin
        config = config if isinstance(config, dict) else {}
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)

        audio_row = QtWidgets.QHBoxLayout()
        audio_row.addWidget(QtWidgets.QLabel("音频", self))
        self.audio_button = QtWidgets.QPushButton("生成音频", self)
        self.audio_button.setObjectName("gen_audio_btn")
        self.use_task_name_checkbox = QtWidgets.QCheckBox("使用任务名", self)
        self.use_task_name_checkbox.setObjectName(
            "audio_use_task_name_checkbox"
        )
        self.use_task_name_checkbox.setToolTip(
            "勾选后使用任务名称生成音频，并且不会联动生成字幕。"
        )
        self.use_task_name_checkbox.setChecked(
            bool(config.get("audio_use_task_name", False))
        )
        audio_row.addWidget(self.audio_button)
        audio_row.addWidget(self.use_task_name_checkbox)
        audio_row.addStretch(1)
        layout.addLayout(audio_row)

        subtitle_row = QtWidgets.QHBoxLayout()
        subtitle_row.addWidget(QtWidgets.QLabel("字幕", self))
        self.subtitle_button = QtWidgets.QPushButton("生成字幕", self)
        self.subtitle_button.setObjectName("gen_vtt_btn")
        self.line_break_checkbox = QtWidgets.QCheckBox("字幕携带换行", self)
        self.line_break_checkbox.setObjectName(
            "subtitle_line_break_checkbox"
        )
        subtitle_row.addWidget(self.subtitle_button)
        subtitle_row.addWidget(self.line_break_checkbox)
        subtitle_row.addStretch(1)
        layout.addLayout(subtitle_row)

        options_form = QtWidgets.QFormLayout()
        options_form.setContentsMargins(0, 0, 0, 0)
        self.max_words_spinbox = QtWidgets.QSpinBox(self)
        self.max_words_spinbox.setObjectName("subtitle_max_words_spinbox")
        self.max_words_spinbox.setRange(0, 50)
        self.max_words_spinbox.setSpecialValueText("不限")
        options_form.addRow("每块最多单词", self.max_words_spinbox)
        self.gap_ms_spinbox = QtWidgets.QSpinBox(self)
        self.gap_ms_spinbox.setObjectName("subtitle_gap_ms_spinbox")
        self.gap_ms_spinbox.setRange(-1, 5000)
        self.gap_ms_spinbox.setSpecialValueText("保留")
        self.gap_ms_spinbox.setSuffix(" ms")
        options_form.addRow("字幕块间隔", self.gap_ms_spinbox)
        layout.addLayout(options_form)

        self.audio_button.clicked.connect(self._generate_audio)
        self.subtitle_button.clicked.connect(
            lambda _checked=False: plugin.generate_all_subtitles()
        )

    def _generate_audio(self, _checked=False):
        use_task_name = self.use_task_name_checkbox.isChecked()
        self.plugin.generate_all_audio(
            use_task_name=use_task_name,
            with_subtitles=not use_task_name,
        )


class TaskAudioSubtitlePlugin:
    plugin_id = "task_audio_subtitle"
    display_name = "任务音频与字幕"
    version = "1.1"
    required_api_version = 1

    def __init__(self):
        self.context = None
        self.settings = dict(DEFAULT_TASK_AUDIO_SUBTITLE_SETTINGS)
        self.audio_settings = {}
        self._audio_settings_source_present = False
        self.worker = None
        self._background_handles = {}
        self._key_index = 0
        self._bound = False
        self.quick_actions = None
        self._suppress_language_warning_this_run = False

    def register(self, context):
        self.context = context
        self._load_config(context.load_config())
        from app_plugins.builtin.speech_workflow import register_speech_node
        register_speech_node(context)
        commands = (
            ("audio_only", "生成任务音频【不带字幕】", "show_audio_only", self._audio_only),
            ("audio_with_subtitle", "生成任务音频【带字幕】", "show_audio_with_subtitle", self._audio_with_subtitle),
            ("audio_task_name", "生成任务音频【使用任务名】", "show_audio_task_name", self._audio_task_name),
            ("subtitle_default", "生成任务字幕", "show_subtitle_default", self._subtitle_default),
            ("subtitle_custom", "生成任务字幕【不使用默认配置】", "show_subtitle_custom", self._subtitle_custom),
        )
        for order, (command_id, title, visibility_key, callback) in enumerate(commands, 60):
            context.register_command(PluginCommand(
                command_id=command_id,
                title=title,
                callback=callback,
                locations=frozenset({TASK_CONTEXT_MENU}),
                tooltip="只处理当前选中的任务",
                order=order,
                enabled=lambda rows, plugin=self: bool(rows) and (plugin.worker is None),
                submenu=TASK_MEDIA_SUBMENU,
                visible=lambda _rows, key=visibility_key, plugin=self: bool(
                    plugin.settings.get(key, True)
                ),
            ))
        context.register_settings_page(PluginSettingsPage(
            page_id="settings",
            title="音频与字幕插件",
            factory=TaskAudioSubtitleSettingsPage,
            order=105,
        ))
        context.register_main_widget(PluginMainWidget(
            widget_id="quick_actions",
            factory=self.create_quick_actions,
            order=40,
            title="任务音频与字幕",
        ))

    def create_quick_actions(self, parent=None):
        self.quick_actions = TaskAudioSubtitleQuickActions(
            self,
            self.context.load_config(),
            parent,
        )
        return self.quick_actions

    @property
    def parent(self):
        return self.context.parent_widget

    def _load_config(self, config):
        config = config if isinstance(config, dict) else {}
        self.settings = settings_from_config(config)
        if "audio_settings" in config:
            self.audio_settings = normalize_audio_settings(
                config.get("audio_settings", {})
            )
            self._audio_settings_source_present = True

    def start(self):
        self._load_config(self.context.load_config())
        self._bind_main_controls()
        self._sync_main_controls()

    def _bind_main_controls(self):
        if self._bound:
            return
        controls = self.quick_actions
        bindings = (
            (getattr(controls, "line_break_checkbox", None), "toggled"),
            (getattr(controls, "max_words_spinbox", None), "valueChanged"),
            (getattr(controls, "gap_ms_spinbox", None), "valueChanged"),
        )
        for widget, signal_name in bindings:
            if widget is not None:
                getattr(widget, signal_name).connect(self._capture_main_controls)
        self._bound = True

    def _capture_main_controls(self, *_args):
        controls = self.quick_actions
        line_break = getattr(controls, "line_break_checkbox", None)
        max_words = getattr(controls, "max_words_spinbox", None)
        gap = getattr(controls, "gap_ms_spinbox", None)
        if line_break is not None:
            self.settings["subtitle_include_line_breaks"] = line_break.isChecked()
        if max_words is not None:
            self.settings["subtitle_max_words_per_block"] = max_words.value()
        if gap is not None:
            self.settings["subtitle_block_gap_ms"] = gap.value()

    def _sync_main_controls(self):
        controls = self.quick_actions
        widgets = (
            (getattr(controls, "line_break_checkbox", None), "setChecked", self.settings["subtitle_include_line_breaks"]),
            (getattr(controls, "max_words_spinbox", None), "setValue", self.settings["subtitle_max_words_per_block"]),
            (getattr(controls, "gap_ms_spinbox", None), "setValue", self.settings["subtitle_block_gap_ms"]),
        )
        for widget, method, value in widgets:
            if widget is None:
                continue
            widget.blockSignals(True)
            getattr(widget, method)(value)
            widget.blockSignals(False)
        self._sync_busy_controls()

    def apply_settings(self, config):
        self._load_config(config)
        self._sync_main_controls()
        return True

    def update_config(self, config):
        self._capture_main_controls()
        if self.quick_actions is not None:
            config["audio_use_task_name"] = (
                self.quick_actions.use_task_name_checkbox.isChecked()
            )
        config[TASK_AUDIO_SUBTITLE_CONFIG_KEY] = dict(self.settings)
        if self._audio_settings_source_present or self.audio_settings:
            config["audio_settings"] = copy.deepcopy(self.audio_settings)
        config["subtitle_include_line_breaks"] = self.settings[
            "subtitle_include_line_breaks"
        ]
        config["subtitle_max_words_per_block"] = self.settings[
            "subtitle_max_words_per_block"
        ]
        config["subtitle_block_gap_ms"] = self.settings["subtitle_block_gap_ms"]
        return config

    def is_running(self):
        return self.worker is not None or bool(self._background_handles)

    def can_close(self):
        if self.worker is not None:
            return False, "任务音频或字幕仍在生成，请等待完成后再退出。"
        return True, ""

    def stop(self):
        if self.worker is not None:
            self.worker.requestInterruption()
            if not self.worker.wait(5000):
                self.context.log('音频/字幕生成仍在安全停止，保留线程。', logging.WARNING)
                return False
        return True

    def current_subtitle_settings(self):
        self._capture_main_controls()
        return {
            "subtitle_include_line_breaks": self.settings["subtitle_include_line_breaks"],
            "subtitle_max_words_per_block": self.settings["subtitle_max_words_per_block"],
            "subtitle_block_gap_ms": self.settings["subtitle_block_gap_ms"],
            "overwrite_existing_subtitles": self.settings[
                "overwrite_existing_subtitles"
            ],
        }

    def _audio_only(self, rows):
        self.start_audio(rows, with_subtitles=False, use_task_name=False)

    def _audio_with_subtitle(self, rows):
        self.start_audio(rows, with_subtitles=True, use_task_name=False)

    def _audio_task_name(self, rows):
        self.start_audio(rows, with_subtitles=False, use_task_name=True)

    def _subtitle_default(self, rows):
        self.start_subtitles(rows, self.current_subtitle_settings())

    def _subtitle_custom(self, rows):
        dialog = SubtitleOptionsDialog(self.current_subtitle_settings(), self.parent)
        if dialog.exec() == QtWidgets.QDialog.Accepted:
            self.start_subtitles(rows, dialog.values())

    def generate_all_audio(self, use_task_name=False, with_subtitles=True):
        self.start_audio(self._visible_task_rows(), with_subtitles, use_task_name)

    def generate_all_subtitles(self):
        self.start_subtitles(self._visible_task_rows(), self.current_subtitle_settings())

    def _visible_task_rows(self):
        visible_rows = getattr(self.parent, "visibleTaskRows", None)
        return visible_rows() if callable(visible_rows) else range(len(getattr(self.parent, "task_list", []) or []))

    def _target_jobs(self, rows):
        targets = self.context.task_targets(tuple(rows or ()))
        jobs = []
        for target in targets:
            task = target.get("task")
            if task is None:
                continue
            language = str(self.context.task_language(task) or "unknown").strip().lower()
            jobs.append({
                "label": target.get("label") or str(getattr(task, "task_id", "")),
                "target_dir": str(target.get("target_dir") or ""),
                "task": task,
                "language": language if language and language != "unknown" else "sk",
                "detected_language": language or "unknown",
            })
        return jobs

    @staticmethod
    def _audio_output_path(job, use_task_name):
        task = job["task"]
        stem = (
            str(getattr(task, "task_name", "") or "").strip()
            if use_task_name else "task_audio"
        ) or "task_audio"
        return Path(job["target_dir"]) / (stem + ".mp3")

    def _confirm_audio_language(self, jobs, options):
        if not self.settings["check_audio_language"] or self._suppress_language_warning_this_run:
            return True
        accepted = set(self.settings["accepted_audio_languages"])
        use_task_name = bool(options.get("use_task_name", False))
        unusual = [
            job for job in jobs
            if normalize_language(job.get("detected_language", job.get("language"))) not in accepted
            and str(getattr(job["task"], "task_audio_text", "") or "").strip()
            and not self._audio_output_path(job, use_task_name).exists()
        ]
        if not unusual:
            return True
        lines = []
        for job in unusual:
            code = job.get("detected_language", "unknown")
            name = AUDIO_LANGUAGE_NAMES.get(normalize_language(code), code)
            lines.append(f"{job['label']}：{name}（{code}）")
        dialog = QtWidgets.QMessageBox(self.parent)
        dialog.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        dialog.setWindowTitle("生成音频前检查语言")
        dialog.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        allowed = "、".join(AUDIO_LANGUAGE_NAMES.get(code, code) for code in sorted(accepted)) or "未设置"
        dialog.setText(
            f"有 {len(unusual)} 个任务不在你接受的语言列表中，或未能识别。\n"
            f"当前接受：{allowed}"
        )
        preview = "\n".join(lines[:6])
        if len(lines) > 6:
            preview += f"\n……另有 {len(lines) - 6} 个任务（点击‘显示详细信息’查看）"
        dialog.setInformativeText(
            preview + "\n\n请核对任务语音文案；短句的自动识别也可能误判。"
        )
        if len(lines) > 6:
            dialog.setDetailedText("\n".join(lines))
        dialog.setStandardButtons(
            QtWidgets.QMessageBox.StandardButton.Yes |
            QtWidgets.QMessageBox.StandardButton.No
        )
        dialog.button(QtWidgets.QMessageBox.StandardButton.Yes).setText("继续生成")
        dialog.button(QtWidgets.QMessageBox.StandardButton.No).setText("取消生成")
        dialog.setDefaultButton(QtWidgets.QMessageBox.StandardButton.No)
        checkbox = QtWidgets.QCheckBox("本次程序运行不再提醒（重启后恢复）", dialog)
        dialog.setCheckBox(checkbox)
        if dialog.exec() != QtWidgets.QMessageBox.StandardButton.Yes:
            return False
        if checkbox.isChecked():
            self._suppress_language_warning_this_run = True
        return True

    @staticmethod
    def _with_date_fix(job, review):
        task = copy.copy(job["task"])
        task.task_audio_text = review.corrected_text
        if review.corrected_chinese is not None:
            task.task_audio_text_zh = review.corrected_chinese
        return {**job, "task": task}

    def _date_preflight(self, jobs, options):
        if not self.settings["check_script_dates"]:
            return jobs
        auto_fix = self.settings["auto_fix_script_dates"]
        reviewed = []
        alerts = []
        for job in jobs:
            task = job["task"]
            if (not str(getattr(task, "task_audio_text", "") or "").strip()
                    or not any(str(getattr(task, key, "") or "").strip()
                               for key in ("task_audio_type", "task_audio_voice_id"))):
                reviewed.append((job, None))
                continue
            result = review_task_dates(task, job.get("detected_language", job.get("language")))
            if not result.issues or self._audio_output_path(job, options.get("use_task_name", False)).exists():
                reviewed.append((job, None))
                continue
            if auto_fix and result.corrected_text is not None:
                reviewed.append((self._with_date_fix(job, result), None))
                self.context.log(f"[任务音频] {job['label']}：已准备开场日期修正，仅用于本次配音和联动字幕，任务表未更改。")
            else:
                reviewed.append((job, result))
                alerts.append((job, result))
        if not alerts:
            return [job for job, _review in reviewed]
        decision = self._confirm_audio_dates(alerts, len(reviewed) - len(alerts))
        if decision == "cancel":
            return []
        selected = []
        for job, result in reviewed:
            if result is None:
                selected.append(job)
            elif decision == "original":
                selected.append({**job, "date_override": _date_issue_signature(result)})
            elif decision == "fix" and result.corrected_text is not None:
                selected.append(self._with_date_fix(job, result))
            else:
                first = result.issues[0].message
                self.context.log(f"[任务音频] {job['label']}：待核对日期，未调用配音。{first}", level=logging.WARNING)
        return selected

    def _confirm_audio_dates(self, alerts, eligible_count):
        dialog = QtWidgets.QMessageBox(self.parent)
        dialog.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        dialog.setWindowTitle("生成音频前检查日期")
        dialog.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        lines = []
        for job, review in alerts:
            pieces = [issue.message for issue in review.issues]
            if review.corrected_text is not None:
                pieces.extend(f"建议：「{issue.original}」→「{issue.replacement}」" for issue in review.issues)
            lines.append(f"{job['label']}：{' '.join(pieces)}")
        dialog.setText(f"{len(alerts)} 个任务的台词有日期问题，尚未调用配音。")
        preview = "\n".join(lines[:3])
        if len(lines) > 3:
            preview += "\n完整清单见「显示详细信息」。"
            dialog.setDetailedText("\n".join(lines))
        dialog.setInformativeText(preview + "\n\n修正只用于本次配音和联动字幕，任务表原文不变。")
        safe = dialog.addButton("仅生成其余任务" if eligible_count else "暂不生成", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        allow_fix = any(review.corrected_text is not None for _job, review in alerts)
        fix = dialog.addButton("应用明确修正，跳过其余问题", QtWidgets.QMessageBox.ButtonRole.ActionRole) if allow_fix else None
        original = dialog.addButton("确认全部按原文生成", QtWidgets.QMessageBox.ButtonRole.DestructiveRole)
        cancel = dialog.addButton("取消本批", QtWidgets.QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(safe)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        clicked = dialog.clickedButton()
        return "original" if clicked is original else "fix" if fix and clicked is fix else "skip" if clicked is safe else "cancel"

    def start_audio(self, rows, with_subtitles=False, use_task_name=False):
        options = self.current_subtitle_settings()
        options.update({
            "with_subtitles": bool(with_subtitles),
            "use_task_name": bool(use_task_name),
        })
        self._start_operation("audio", rows, options)

    def start_subtitles(self, rows, options):
        self._start_operation("subtitle", rows, options)

    def _start_operation(self, operation, rows, options):
        if self.worker is not None:
            QtWidgets.QMessageBox.information(
                self.parent, "音频与字幕", "已有生成任务正在运行，请等待完成。"
            )
            return
        jobs = self._target_jobs(rows)
        if not jobs:
            return
        if operation == "audio":
            options = {**options, "check_script_dates": self.settings["check_script_dates"]}
            jobs = self._date_preflight(jobs, options)
            if not jobs:
                return
            if not self._confirm_audio_language(jobs, options):
                self.context.log("[任务音频] 用户取消：检测到未接受的语言或未识别语言。")
                return
        if callable(getattr(self.context, "submit_background_task", None)):
            config = self.context.load_config()
            serialized = [{**job, "target_dir": str(job["target_dir"]), "task": {
                **{key: str(getattr(job["task"], key, "") or "") for key in
                   ("task_id", "task_name", "task_audio_text", "task_audio_type", "task_audio_voice_id")},
                **(date_context_snapshot(job["task"]) if options.get("check_script_dates") else {}),
            }}
                for job in jobs]
            payload = {"operation": operation, "jobs": serialized, "options": dict(options),
                "audio_settings": copy.deepcopy(self.audio_settings),
                "config": {},
                "config_path": str(Path(getattr(self.parent, "config_name", "config.json")).resolve()),
                "model_name": self.context.loaded_whisper_model_name() or
                    (config.get("smart_video_editor") or {}).get("whisper_model_size", "base"),
                "key_index": self._key_index}
            prepare = getattr(self.context, 'prepare_elevenlabs', None)
            if callable(prepare): payload['elevenlabs_binding'] = prepare()
            resources = [directory_resource(job["target_dir"]) for job in jobs]
            if operation == "audio" and any(job["task"]["task_audio_voice_id"] or
                    self.audio_settings.get(job["task"]["task_audio_type"], {}).get("model", "").startswith("elevenlabs")
                    for job in serialized):
                resources.append("elevenlabs:audio-generation")
            signature = hashlib.sha256(json.dumps([operation, serialized, options], sort_keys=True,
                                                   ensure_ascii=False).encode()).hexdigest()
            title = ("生成音频与字幕" if options.get("with_subtitles") else "生成任务音频") if operation == "audio" else "生成任务字幕"
            handle = self.context.submit_background_task(title=f"{title} · {len(jobs)} 个任务", runner=run_task_audio_job,
                payload=payload, kind="network" if operation == "audio" else "media", resources=resources,
                dedup_key=signature)
            if handle.task_id in self._background_handles:
                return
            self._background_handles[handle.task_id] = handle
            handle.completed.connect(lambda result, current=handle: self._background_completed(current, result))
            handle.finished.connect(lambda current=handle: self._background_finished(current))
            self.context.log(f"[{title}] 已提交后台，可继续处理其他任务；相同目录自动排队。")
            self._sync_busy_controls()
            return
        worker = TaskAudioSubtitleWorker(
            self, operation, jobs, options, parent=self.parent
        )
        worker.progress.connect(self._on_progress)
        worker.completed.connect(self._on_completed)
        worker.failed.connect(self._on_failed)
        connect_thread_finished(worker, self, 'worker', self._on_finished)
        self.worker = worker
        self._sync_busy_controls()
        title = "任务音频" if operation == "audio" else "任务字幕"
        self.context.log(f"[{title}] 开始处理 {len(jobs)} 个任务。")
        worker.start()

    def _sync_busy_controls(self):
        busy = self.worker is not None
        controls = self.quick_actions
        for button, normal_text in (
            (getattr(controls, "audio_button", None), "生成音频"),
            (getattr(controls, "subtitle_button", None), "生成字幕"),
        ):
            if button is not None:
                button.setEnabled(not busy)
                button.setText("正在处理…" if busy else normal_text)

    def _background_completed(self, handle, result):
        self._key_index = result.get("key_index", self._key_index)
        summary = result.get("summary", "处理完成。")
        self.context.notify("音频与字幕", summary, critical=bool(result.get("failed")))
        def details():
            box = QtWidgets.QMessageBox(self.parent)
            box.setWindowTitle("音频与字幕结果")
            box.setText(summary)
            box.setDetailedText("\n".join(result.get("date_warnings", []) + result.get("failures", []) + result.get("paths", [])))
            box.exec()
        handle.set_result_handler(details, pending=bool(result.get("failed") or result.get("skipped_date_review")))

    def _background_finished(self, handle):
        self._background_handles.pop(handle.task_id, None)
        self._sync_busy_controls()

    def _on_progress(self, message, level):
        self.context.log(message, level=level)

    def _on_completed(self, result):
        summary = str(result.get("summary") or "处理完成。")
        self.context.log(summary, level=logging.ERROR if result.get("failed") else logging.INFO)
        self.context.notify(
            "音频与字幕处理完成",
            summary,
            critical=bool(result.get("failed")),
        )
        if result.get("failed"):
            QtWidgets.QMessageBox.warning(
                self.parent,
                "部分任务处理失败",
                summary + "\n\n详细信息已写入程序日志。",
            )

    def _on_failed(self, message, details):
        self.context.log(f"[音频与字幕错误] {message}\n{details}", level=logging.ERROR)
        QtWidgets.QMessageBox.critical(
            self.parent,
            "音频与字幕处理失败",
            f"{message}\n\n完整错误已写入程序日志。",
        )

    def _on_finished(self):
        worker = self.worker
        self.worker = None
        if worker is not None:
            worker.deleteLater()
        self._sync_busy_controls()

    def _select_api_keys(self, progress):
        config = self.context.load_config()
        api_keys = config.get("elevenlabs_api_keys")
        if api_keys is None:
            api_keys = config.get("elevenlabs_api_key", "")
        api_keys = normalize_api_keys(api_keys)
        if not api_keys:
            return []
        from model.ElevenLabsKeyPolicy import select_tts_candidates, PREFERENCES
        selected, next_index, selection = select_tts_candidates(
            api_keys,
            config.get(API_KEY_STATUSES_CONFIG_KEY, {}),
            self._key_index,
            preferences=config.get(PREFERENCES),
        )
        self._key_index = next_index
        if selected:
            return selected
        mode = selection.get("mode")
        if mode == 'paid_reserved':
            progress('只有付费备用 Key，普通任务不会自动使用；请添加普通 Key，或明确取消某个 Key 的备用标记。', logging.ERROR)
            return []
        if mode == "waiting_exhausted":
            key = selection.get("next_key", "")
            progress(
                "所有 ElevenLabs Key 的额度都已用完；距离刷新最近的 Key "
                f"(...{key[-4:]}) 将在 {format_unix_time(selection.get('next_retry_unix'))} 后测试。",
                logging.ERROR,
            )
        elif mode == "waiting_cooldown":
            progress(
                "所有 ElevenLabs Key 都在冷却中，最早将在 "
                f"{format_unix_time(selection.get('next_retry_unix'))} 后重试。",
                logging.ERROR,
            )
        elif mode == 'no_permission':
            progress('当前 Key 清单没有可用的语音生成权限，请在 ElevenLabs 开启 Text to Speech 后重置状态。', logging.ERROR)
        else:
            progress("没有可用的 ElevenLabs API Key。", logging.ERROR)
        return []

    def _create_audio(self, task, result_file, progress):
        session = getattr(self.context, 'elevenlabs_binding', None)
        session_args = {
            'is_canceled': getattr(self, '_interrupted', lambda: False),
            'raise_transport_failure': True,
        }
        if session:
            session_args['api_session'] = session
        voice_id = str(getattr(task, "task_audio_voice_id", "") or "").strip()
        if voice_id:
            created = CreateAudioLatest(
                getattr(task, "task_audio_text", ""), str(result_file), voice_id=voice_id,
                api_keys=[] if session else self._select_api_keys(progress),
                api_key_status_config=getattr(self.parent, "config_name", "config.json"),
                progress_callback=progress, **session_args,
            )
            if created is False:
                progress("任务语音ID生成失败；请核对ID、Key对该声音和最新模型的使用权限。未随机换声或降级模型。", logging.ERROR)
            return created is not False and result_file.exists()
        audio_type = str(getattr(task, "task_audio_type", "") or "").strip()
        profile = self.audio_settings.get(audio_type)
        if profile is None:
            raise ValueError(f"语音参数“{audio_type or '空'}”没有对应配置")
        text = str(getattr(task, "task_audio_text", "") or "").strip()
        if not text:
            raise ValueError("任务语音文案为空")
        model = profile.get("model")
        if model == "edge":
            speed = float(profile.get("speed", 1.0))
            CreateTTSAudio(
                text,
                profile["sex"],
                str(result_file),
                rate="{:+d}%".format(round((speed - 1.0) * 100)),
                pitch=profile.get("pitch", "+0Hz"),
                progress_callback=progress,
            )
            return result_file.exists()
        if model == "elevenlabs":
            voices = profile.get("voices") or []
            voice_ids = profile.get("voice_ids") or []
            speed = float(profile.get("speed", 1.0))
            if voices:
                voice = random.choice(voices)
                voice_id = voice.get("id")
                speed = float(voice.get("speed", speed))
            elif voice_ids:
                voice_id = random.choice(voice_ids)
            else:
                raise ValueError("ElevenLabs 语音配置中没有 Voice ID")
            created = CreateAudio(
                text,
                str(result_file),
                voice_id=voice_id,
                speed=speed,
                api_keys=[] if session else self._select_api_keys(progress),
                api_key_status_config=getattr(self.parent, "config_name", "config.json"),
                progress_callback=progress, **session_args,
            )
            return created is not False and result_file.exists()
        if model == "elevenlabs3":
            voice_ids = profile.get("voice_ids") or []
            if not voice_ids:
                raise ValueError("ElevenLabs v3 语音配置中没有 Voice ID")
            created = CreateAudio3(
                text,
                str(result_file),
                voice_id=random.choice(voice_ids),
                stability=float(profile.get("stability", 0.35)),
                api_keys=[] if session else self._select_api_keys(progress),
                api_key_status_config=getattr(self.parent, "config_name", "config.json"),
                progress_callback=progress, **session_args,
            )
            return created is not False and result_file.exists()
        raise ValueError(f"不支持的音频模型：{model or '空'}")

    def _create_subtitle(self, audio_file, task, language, options):
        subtitle_file = Path(audio_file).with_suffix(".srt")
        overwrite = bool(options.get("overwrite_existing_subtitles", False))
        if subtitle_file.exists() and not overwrite:
            return "existing", subtitle_file
        gap_ms = _bounded_int(
            options.get("subtitle_block_gap_ms", -1), -1, -1, 5000
        )
        text = str(getattr(task, "task_audio_text", "") or "")
        from model.ElevenLabsTimings import load_timings
        words = load_timings(audio_file, text)
        if words is not None:
            from model.SubtitleHelper import generate_srt_from_word_timings
            created = generate_srt_from_word_timings(words, subtitle_file,
                include_line_breaks=bool(options.get("subtitle_include_line_breaks", False)),
                max_words_per_block=_bounded_int(options.get("subtitle_max_words_per_block", 0), 0, 0, 50),
                block_gap_ms=None if gap_ms < 0 else gap_ms)
            progress = getattr(self, "_subtitle_progress", None)
            if progress: progress("任务字幕：复用 ELE 生成时的时间戳，无需本地对齐；已有普通 SRT 保留。")
            return "generated" if created else "existing", subtitle_file
        generate_srt_whisper_only(
            str(audio_file),
            text,
            str(subtitle_file),
            language=str(language or "sk"),
            include_line_breaks=bool(
                options.get("subtitle_include_line_breaks", False)
            ),
            max_words_per_block=_bounded_int(
                options.get("subtitle_max_words_per_block", 0), 0, 0, 50
            ),
            block_gap_ms=None if gap_ms < 0 else gap_ms,
            model=self.context.whisper_model(),
            cancelled=getattr(self, "_interrupted", None),
            progress=getattr(self, "_subtitle_progress", None),
        )
        return "generated", subtitle_file

    def _execute_jobs(self, operation, jobs, options, progress, interrupted=lambda: False, item_progress=None):
        stats = {
            "audio_generated": 0,
            "audio_existing": 0,
            "subtitle_generated": 0,
            "subtitle_existing": 0,
            "missing_audio": 0,
            "skipped_no_voice": 0,
            "skipped_no_text": 0,
            "skipped_date_review": 0,
            "failed": 0,
            "cancelled": 0,
        }
        failures = []
        date_warnings = []
        paths = []
        self._interrupted = interrupted
        total = len(jobs)
        for index, job in enumerate(jobs, 1):
            if interrupted():
                stats["cancelled"] = total - index + 1
                break
            task = job["task"]
            label = str(job.get("label") or index)
            target_dir = Path(job["target_dir"])
            try:
                if operation == "audio":
                    use_task_name = bool(options.get("use_task_name", False))
                    audio_file = self._audio_output_path(job, use_task_name)
                    if audio_file.exists():
                        stats["audio_existing"] += 1
                    else:
                        if (not str(getattr(task, "task_audio_type", "") or "").strip()
                                and not str(getattr(task, "task_audio_voice_id", "") or "").strip()):
                            stats["skipped_no_voice"] += 1
                            continue
                        if not str(getattr(task, "task_audio_text", "") or "").strip():
                            stats["skipped_no_text"] += 1
                            continue
                        if options.get("check_script_dates"):
                            # A queue can cross midnight or a cutoff. Recheck
                            # before TTS, but respect an unchanged explicit override.
                            date_result = review_task_dates(task, job.get("detected_language", job.get("language")))
                            if date_result.issues and job.get("date_override") != _date_issue_signature(date_result):
                                stats["skipped_date_review"] += 1
                                warning = f"{label}：待核对日期，未调用配音。{date_result.issues[0].message}"
                                date_warnings.append(warning)
                                progress(warning, logging.WARNING)
                                continue
                        data_directory(target_dir).ensure(parents=True, exist_ok=True)
                        progress(f"[{index}/{total}] {label}")
                        if self._create_audio(task, audio_file, progress):
                            stats["audio_generated"] += 1
                            paths.append(str(audio_file))
                            progress(f"音频已生成：{audio_file.name}")
                        else:
                            raise RuntimeError("音频接口没有返回有效文件")
                    if options.get("with_subtitles"):
                        state, subtitle_file = self._create_subtitle(
                            audio_file, task, job.get("language"), options
                        )
                        stats[f"subtitle_{state}"] += 1
                        if state == "generated":
                            paths.append(str(subtitle_file))
                            progress(f"字幕已生成：{subtitle_file.name}")
                else:
                    audio_file = find_task_audio_file(
                        target_dir, getattr(task, "task_name", "")
                    )
                    if audio_file is None:
                        stats["missing_audio"] += 1
                        continue
                    state, subtitle_file = self._create_subtitle(
                        audio_file, task, job.get("language"), options
                    )
                    stats[f"subtitle_{state}"] += 1
                    if state == "generated":
                        paths.append(str(subtitle_file))
                        progress(f"字幕已生成：{subtitle_file.name}")
            except Exception as error:
                if interrupted():
                    stats["cancelled"] = total - index + 1
                    break
                stats["failed"] += 1
                task_id = str(getattr(task, "task_id", "") or index)[:48]
                reason = " ".join(redact_sensitive_text(str(error)).split())
                failures.append(f"任务 {task_id}：{reason or type(error).__name__}")
                progress(failures[-1], logging.ERROR)
            finally:
                if item_progress is not None:
                    item_progress(index, total)
        summary = (
            "音频与字幕处理完成："
            f"音频新生成 {stats['audio_generated']}、已有 {stats['audio_existing']}；"
            f"字幕新生成 {stats['subtitle_generated']}、已有 {stats['subtitle_existing']}；"
            f"正常跳过：未填语音 {stats['skipped_no_voice']}、未填文案 {stats['skipped_no_text']}、"
            f"缺少音频 {stats['missing_audio']}；真正失败 {stats['failed']}"
        )
        if stats["cancelled"]:
            summary += f"、取消 {stats['cancelled']}"
        if stats["skipped_date_review"]:
            summary += f"；待核对日期 {stats['skipped_date_review']}（未生成）"
        if failures:
            first = failures[0]
            summary += f"\n首个失败：{first[:180]}{'…' if len(first) > 180 else ''}"
        return {"summary": summary, "failures": failures, "date_warnings": date_warnings, "paths": paths, **stats}


class _AudioJobService:
    """Reuse the tested execution methods with a plain, worker-only context.

    No PluginContext, QWidget, TaskData or mutable GUI configuration crosses
    the queue boundary. The legacy QThread adapter is kept for standalone use.
    """
    _audio_output_path = staticmethod(TaskAudioSubtitlePlugin._audio_output_path)
    _select_api_keys = TaskAudioSubtitlePlugin._select_api_keys
    _create_audio = TaskAudioSubtitlePlugin._create_audio
    _create_subtitle = TaskAudioSubtitlePlugin._create_subtitle
    _execute_jobs = TaskAudioSubtitlePlugin._execute_jobs

    def __init__(self, payload, context):
        def whisper_model():
            from globalValue import globalValue
            return globalValue.get_whisper_model(payload["model_name"])
        def config_snapshot():
            config = copy.deepcopy(payload["config"])
            if payload["config_path"]:
                # Queued jobs keep settings, not stale worker-owned Key state.
                config[API_KEY_STATUSES_CONFIG_KEY] = read_api_statuses(payload["config_path"])
            return config
        self.context = SimpleNamespace(load_config=config_snapshot,
            whisper_model=whisper_model, elevenlabs_binding=payload.get('elevenlabs_binding'))
        self.parent = SimpleNamespace(config_name=payload["config_path"])
        self.audio_settings = payload["audio_settings"]
        self._key_index = payload.get("key_index", 0)
        self._subtitle_progress = lambda message: context.report(str(message))


def run_task_audio_job(payload, context):
    service = _AudioJobService(payload, context)
    jobs = [{**job, "task": SimpleNamespace(**job["task"])} for job in payload["jobs"]]
    position = 0
    def progress(message, level=logging.INFO):
        nonlocal position
        match = re.match(r"\[(\d+)/(\d+)\]", str(message))
        if match:
            position = int(match.group(1)) - 1
        context.log(message)
        context.report(str(message), int(position * 100 / max(1, len(jobs))))
    last_percent = -1
    def item_progress(index, total):
        nonlocal last_percent, position
        position = index
        percent = int(index*100/max(1,total))
        if percent != last_percent:
            last_percent = percent
            context.report('处理音频与字幕', percent)
    result = service._execute_jobs(payload["operation"], jobs, payload["options"],
                                  progress, interrupted=context.is_canceled, item_progress=item_progress)
    result["key_index"] = service._key_index
    context.log(result["summary"])
    if result["failed"] and not context.is_canceled():
        raise BackgroundTaskResultError(result["summary"], result)
    return result

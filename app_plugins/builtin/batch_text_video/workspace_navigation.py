"""Visible task actions; navigation never reads media or changes pool cursors."""
from qt_compat import QtCore, QtWidgets
from .component_ui import Combo


class WorkspaceNavigation:
    def init_workspace_navigation(self, layout):
        self.navigation = QtWidgets.QWidget(self)
        row = QtWidgets.QHBoxLayout(self.navigation)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(QtWidgets.QLabel('项目'))
        self.project_selector = Combo()
        self.project_selector.setAccessibleName('切换项目')
        self.project_selector.setMinimumWidth(140)
        self.project_selector.setMaximumWidth(240)
        self.project_selector.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.project_selector.setMinimumContentsLength(12)
        self.project_selector.activated.connect(self._navigate_project)
        row.addWidget(self.project_selector)

        from .quick_batch_panel import QuickBatchPanel, quick_auto_pair, quick_run_pending
        self._workspace_mode = 'studio'
        self.studio_mode_btn = QtWidgets.QPushButton('工坊精调', self.navigation)
        self.batch_mode_btn = QtWidgets.QPushButton('快捷产线', self.navigation)
        for btn in (self.studio_mode_btn, self.batch_mode_btn):
            btn.setCheckable(True)
            btn.setAutoDefault(False)
        self.studio_mode_btn.setChecked(True)
        self.studio_mode_btn.setToolTip('完整精调模式：图层、特效、预览与全部参数。')
        self.batch_mode_btn.setToolTip('大批量产线模式：隐藏细颗粒参数，专注一键投料、自动搭配、预检与批量开跑。')
        self.studio_mode_btn.clicked.connect(lambda: self.set_workspace_mode('studio'))
        self.batch_mode_btn.clicked.connect(lambda: self.set_workspace_mode('batch'))
        row.addSpacing(8)
        row.addWidget(self.studio_mode_btn)
        row.addWidget(self.batch_mode_btn)

        self.theme_toggle_btn = QtWidgets.QPushButton('🌙 夜晚主题', self.navigation)
        self.theme_toggle_btn.setAutoDefault(False)
        self.theme_toggle_btn.setToolTip('一键切换白天 / 夜晚主题（自动记住）')
        self.theme_toggle_btn.clicked.connect(self.toggle_workspace_theme)
        row.addSpacing(6)
        row.addWidget(self.theme_toggle_btn)

        row.addStretch()
        self.quick_import_sheet_btn = QtWidgets.QPushButton('导文案', self.navigation)
        self.quick_import_folder_btn = QtWidgets.QPushButton('导目录', self.navigation)
        self.quick_pair_btn = QtWidgets.QToolButton(self.navigation)
        self.quick_pair_btn.setText('一键搭配')
        self.quick_pair_btn.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        pair_menu = QtWidgets.QMenu(self.quick_pair_btn)
        pair_menu.addAction('一键自动搭配入队', lambda: quick_auto_pair(self))
        pair_menu.addAction('打开详细搭配窗口…', self.compose_queue)
        self.quick_pair_btn.setMenu(pair_menu)
        self.quick_pair_btn.clicked.connect(lambda: quick_auto_pair(self))
        self.quick_run_btn = QtWidgets.QPushButton('一键开跑', self.navigation)
        self.quick_import_sheet_btn.setToolTip('从当前任务表格导入文案（含人声与字幕）')
        self.quick_import_folder_btn.setToolTip('导入任务目录到素材池')
        self.quick_pair_btn.setToolTip('按现有文案池与背景池一键自动搭配入队；点右侧箭头可打开详细搭配窗口。')
        self.quick_run_btn.setToolTip('将当前已勾选的待完成任务加入计划并立即开始批量渲染。')
        self.quick_import_sheet_btn.clicked.connect(self.import_sheet_text)
        self.quick_import_folder_btn.clicked.connect(self.add_task_folder)
        self.quick_run_btn.clicked.connect(lambda: quick_run_pending(self))
        for btn in (self.quick_import_sheet_btn, self.quick_import_folder_btn, self.quick_run_btn):
            btn.setAutoDefault(False)
        row.addWidget(self.quick_import_sheet_btn)
        row.addWidget(self.quick_import_folder_btn)
        row.addWidget(self.quick_pair_btn)
        row.addWidget(self.quick_run_btn)
        layout.insertWidget(1, self.navigation)

        self.quick_batch_panel = QuickBatchPanel(self)
        self.quick_batch_panel.hide()
        self._studio_splitter_sizes = None
        self._batch_splitter_sizes = None
        if hasattr(self, 'splitter') and hasattr(self, 'preview_page'):
            preview_index = self.splitter.indexOf(self.preview_page)
            insert_at = preview_index if preview_index >= 0 else 1
            self.splitter.insertWidget(insert_at, self.quick_batch_panel)
            self.splitter.setStretchFactor(insert_at, 1)
            self.splitter.setStretchFactor(self.splitter.indexOf(self.preview_page), 1)
        else:
            splitter_index = layout.indexOf(self.splitter)
            if splitter_index >= 0:
                layout.insertWidget(splitter_index + 1, self.quick_batch_panel, 1)
            else:
                layout.addWidget(self.quick_batch_panel, 1)

        self.pool_tools = QtWidgets.QWidget()
        tools = QtWidgets.QVBoxLayout(self.pool_tools)
        tools.setContentsMargins(0, 0, 0, 0)
        actions = QtWidgets.QHBoxLayout()
        actions.setSpacing(4)
        self.pool_add_button = QtWidgets.QToolButton()
        self.pool_add_button.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.pool_add_menu = QtWidgets.QMenu(self.pool_add_button)
        self.pool_add_button.setMenu(self.pool_add_menu)
        self.pool_add_menu.aboutToShow.connect(self._populate_pool_add_menu)
        self.pool_add_button.clicked.connect(self.add_to_visible_pool)
        actions.addWidget(self.pool_add_button)
        actions.addStretch()
        self.pool_count_label = QtWidgets.QLabel()
        self.pool_count_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
        actions.addWidget(self.pool_count_label)
        tools.addLayout(actions)
        self.resource_pane_layout.insertWidget(0, self.pool_tools)
        self.resources.currentChanged.connect(self.refresh_resource_actions)
        self.tabs.currentChanged.connect(self.refresh_resource_actions)
        from .workspace_style import install_style
        install_style(self)
        self.refresh_navigation()

    def toggle_workspace_theme(self):
        from .workspace_style import install_style, save_theme_choice
        current = getattr(self, "_ui_theme", "light")
        next_theme = "light" if current == "dark" else "dark"
        store_dir = getattr(getattr(self, "store", None), "directory", None)
        save_theme_choice(store_dir, next_theme)
        install_style(self, theme=next_theme)
        if hasattr(self, "status"):
            self.status.setText("已切换到夜晚主题。" if next_theme == "dark" else "已切换到白天主题。")

    def set_workspace_mode(self, mode):
        mode = 'batch' if mode == 'batch' else 'studio'
        prev_mode = getattr(self, '_workspace_mode', 'studio')
        if hasattr(self, 'splitter') and hasattr(self, 'preview_page') and prev_mode != mode:
            current_sizes = self.splitter.sizes()
            if sum(current_sizes) > 0:
                if prev_mode == 'studio':
                    self._studio_splitter_sizes = list(current_sizes)
                else:
                    self._batch_splitter_sizes = list(current_sizes)

        self._workspace_mode = mode
        if hasattr(self, 'studio_mode_btn'):
            self.studio_mode_btn.setChecked(mode == 'studio')
        if hasattr(self, 'batch_mode_btn'):
            self.batch_mode_btn.setChecked(mode == 'batch')

        if hasattr(self, 'splitter') and hasattr(self, 'preview_page'):
            self.splitter.setVisible(True)
            if hasattr(self, 'left_column'):
                self.left_column.setVisible(mode == 'studio')
            if hasattr(self, 'right_tabs'):
                self.right_tabs.setVisible(mode == 'studio')
            self.preview_page.setVisible(True)
            if hasattr(self, 'quick_batch_panel'):
                self.quick_batch_panel.setVisible(mode == 'batch')
            total = max(self.splitter.width(), 1200)
            if mode == 'batch':
                sizes = self._batch_splitter_sizes or [0, int(total * 0.60), int(total * 0.40), 0]
                if len(sizes) == self.splitter.count():
                    self.splitter.setSizes(sizes)
            else:
                sizes = self._studio_splitter_sizes or [260, 0, max(380, total - 700), 440]
                if len(sizes) == self.splitter.count():
                    self.splitter.setSizes(sizes)
        else:
            if hasattr(self, 'splitter'):
                self.splitter.setVisible(mode == 'studio')
            if hasattr(self, 'quick_batch_panel'):
                self.quick_batch_panel.setVisible(mode == 'batch')

        if mode == 'batch' and hasattr(self, 'quick_batch_panel'):
            self.quick_batch_panel.refresh()
            if hasattr(self, 'update_preview'):
                self.update_preview()

    def select_job_for_preview(self, job_id):
        for row, job in enumerate(self.state.get('jobs', [])):
            if job['id'] == job_id:
                with QtCore.QSignalBlocker(self.jobs):
                    self.jobs.setCurrentCell(row, 0)
                self._selection_changed(row)
                break

    def open_job_in_studio(self, job_id):
        self.set_workspace_mode('studio')
        self.select_job_for_preview(job_id)

    def show_resources(self):
        self.set_workspace_mode('studio')
        self.tabs.setCurrentWidget(self.resources)
        key = self.visible_pool_key()
        if key: self._remember_resource(key)
        self.refresh_resource_actions()

    def show_design(self):
        self.set_workspace_mode('studio')
        self.tabs.setCurrentIndex(self.layer_tab_index)
        self.right_tabs.setCurrentIndex(0)

    def _navigate_project(self, *_):
        identifier = self.project_selector.currentData()
        if identifier: self.switch_profile(identifier)
        self.refresh_navigation()

    def refresh_navigation(self):
        if not hasattr(self, 'project_selector'): return
        with QtCore.QSignalBlocker(self.project_selector):
            self.project_selector.clear()
            for profile in self.state['profiles']:
                self.project_selector.addItem(profile['name'], profile['id'])
            self.project_selector.setCurrentIndex(max(0, self.project_selector.findData(self.state['active_profile'])))
        self.refresh_resource_actions()
        if hasattr(self, 'quick_batch_panel'):
            self.quick_batch_panel.refresh()
        self.update_navigation_busy(self.is_batch_busy())

    def update_navigation_busy(self, busy):
        if not hasattr(self, 'project_selector'): return
        self.project_selector.setEnabled(not busy or self.state['active_profile'] in self._host_plans)
        self.canvas_settings_action.setEnabled(not busy)
        self.set_pool_close_enabled(not busy)
        self.render_queue_panel.tools.set_editable(not busy)
        for name in ('quick_import_sheet_btn', 'quick_import_folder_btn', 'quick_pair_btn', 'quick_run_btn'):
            btn = getattr(self, name, None)
            if btn is not None:
                btn.setEnabled(not busy)
        if hasattr(self, 'quick_batch_panel'):
            self.quick_batch_panel.set_busy(busy)

    def visible_pool_key(self):
        page = self.resources.currentWidget()
        return page.property('resource_key') if page is not None else None

    def refresh_resource_actions(self, *_):
        if not hasattr(self, 'pool_tools'): return
        self.pool_tools.setVisible(self.tabs.currentWidget() is self.resources)
        key = self.visible_pool_key()
        if not key: return
        table = self.table_for(key)
        if not table.property('navigation_connected'):
            table.setProperty('navigation_connected', True)
            table.itemSelectionChanged.connect(self.refresh_resource_actions)
        label = {'backgrounds': '添加背景…', 'copy_pool': '新增文案',
                 'image_pool': '添加图片…', 'music': '添加音乐…'}.get(key, '添加文件…')
        self.pool_add_button.setText(label)
        self.pool_add_button.setAccessibleName(label)
        count, selected = table.rowCount(), len(table.identifiers())
        self.pool_count_label.setText(f'{count} 项 · 已选 {selected} 项' if count else '暂无素材')

    def _pool_command(self, key, callback):
        if self.is_batch_busy(): return
        for index in range(self.resources.count()):
            if self.pool_key_at(index) == key:
                self.resources.setCurrentIndex(index)
                break
        self.show_resources()
        self._active_resource_key = key
        self.table_for(key).setFocus()
        callback()

    def add_to_visible_pool(self):
        key = self.visible_pool_key()
        callback = {'backgrounds': self.add_videos, 'copy_pool': self.add_manual_copy,
                    'image_pool': self.choose_pool_images, 'music': self.add_music}.get(key, self.choose_custom_files)
        if key: self._pool_command(key, callback)

    def _populate_pool_add_menu(self):
        self.pool_add_menu.clear()
        self.pool_add_menu.addAction(self.pool_add_button.text(), self.add_to_visible_pool)
        if self.visible_pool_key() == 'copy_pool':
            self.pool_add_menu.addAction('导入当前任务文案、人声及字幕…', self.import_sheet_text)
            self.pool_add_menu.addAction('导入任务文件夹…', self.add_task_folder)

    def add_pool_use_actions(self, menu, key):
        from .custom_pools import get_pool
        if not key:
            return
        pool = get_pool(self.state, key[5:]) if key.startswith('pool:') else None
        kind = pool['kind'] if pool else {'image_pool': 'image', 'backgrounds': 'background',
                                         'copy_pool': 'text', 'music': 'music'}[key]
        selected = bool(self.table_for(key).identifiers())
        def add(text, callback, enabled=True):
            action = menu.addAction(text, lambda _=False: self._pool_command(key, callback))
            action.setEnabled(enabled and not self.is_batch_busy())
        if kind in {'image', 'video', 'visual'}:
            add('所选素材 → 固定图层', lambda: self.use_pool_images(False, key), selected)
            add('绑定此池 → 逐个成品循环', lambda: self.use_pool_images(True, key))
            add('所选素材 → 抠像工作台…', lambda: self.matte_pool_selection(key=key), selected)
        if kind == 'music':
            add('用此池作为背景音乐', lambda: self.use_custom_music(pool['id'] if pool else ''))
        elif kind == 'voice':
            add('所选人声 → 当前任务／所选队列', lambda: self.use_custom_voices(pool['id']), selected)
        if kind in {'background', 'video', 'visual', 'text', 'voice'}:
            add('批量搭配，加入渲染队列…', self.compose_queue)

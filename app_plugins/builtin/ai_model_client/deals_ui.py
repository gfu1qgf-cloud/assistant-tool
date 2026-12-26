"""OpenRouter price comparison with handoff to existing chat and video flows."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.OpenRouterCatalog import (
    COLLECTION, OFFER_CANDIDATES, ORIGIN, dollars, endpoint_quotes, estimate_text, get_public, text_models,
)
from model.QtThreadLifecycle import connect_thread_finished
from .chat_style import apply_chat_style
from .ui import ClientWorker, safe_ui
from .video_pricing import comparable_price, price_summary, usd
from .video_service import VideoAPI, VideoError

VIDEO_EXAMPLE = dict(duration=8, resolution='720p', aspect_ratio='16:9', generate_audio=True)


def read_catalog(_payload, job):
    chats = text_models(get_public('models', job, {'endpoints': '/api/v1/chat/completions'})['data'])
    try:
        videos = VideoAPI().catalog(job)
    except (ValueError, VideoError):
        videos = []
    models = {row['id'] for row in chats + videos}
    quotes, failed = {}, 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = {pool.submit(endpoint_quotes, model, job): model for model in OFFER_CANDIDATES if model in models}
        for future in as_completed(pending):
            job.check_canceled()
            try:
                quotes[pending[future]] = future.result()
            except ValueError:
                failed += 1
    return chats, videos, quotes, failed


def check_endpoints(payload, job):
    return payload['model'], endpoint_quotes(payload['model'], job)


class DealsDialog(QtWidgets.QDialog):
    def __init__(self, chat):
        super().__init__()
        self.chat = chat
        self.handle = self.operation = None
        self.closing = False
        self.rows, self.videos, self.quotes = [], [], {}
        self.setObjectName('aiChatWindow')
        self.setWindowTitle('OpenRouter 优惠与比价')
        self.resize(1040, 690)
        self.setMinimumSize(760, 490)
        layout = QtWidgets.QVBoxLayout(self)
        toolbar = QtWidgets.QHBoxLayout()
        layout.addLayout(toolbar)
        heading = QtWidgets.QLabel('OpenRouter 优惠与比价', self)
        heading.setObjectName('conversationTitle')
        toolbar.addWidget(heading, 1)
        self.refresh = QtWidgets.QPushButton('刷新行情', self)
        self.refresh.clicked.connect(self.refresh_catalog)
        toolbar.addWidget(self.refresh)
        official = QtWidgets.QPushButton('官方优惠榜', self)
        official.clicked.connect(lambda: self.open_link(COLLECTION))
        toolbar.addWidget(official)
        self.catalog_status = self.label('刷新后可查首批优惠候选和全部聊天、视频模型。')
        layout.addWidget(self.catalog_status)

        controls = QtWidgets.QHBoxLayout()
        layout.addLayout(controls)
        self.search = QtWidgets.QLineEdit(self)
        self.search.setPlaceholderText('搜索模型或厂商')
        controls.addWidget(self.search, 1)
        self.kind = QtWidgets.QComboBox(self)
        self.kind.addItems(['聊天模型', '视频模型'])
        controls.addWidget(self.kind)
        self.scope = QtWidgets.QComboBox(self)
        self.scope.addItems(['已核实优惠', '全部模型', '免费聊天'])
        controls.addWidget(self.scope)
        self.sort = QtWidgets.QComboBox(self)
        self.sort.addItems(['折扣从高到低', '预计费用从低到高', '模型名称', '预计费用从高到低'])
        controls.addWidget(self.sort)

        self.counts = QtWidgets.QWidget(self)
        counts = QtWidgets.QHBoxLayout(self.counts)
        counts.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.counts)
        self.input_tokens = self.token_input(counts, '示例输入', 2000)
        self.output_tokens = self.token_input(counts, '示例输出', 1000)
        counts.addWidget(self.label('按所填 Token 比较文字费用'), 1)
        self.video_basis = self.label('视频示例：8 秒 / 720p / 16:9 / 有声 / 无参考图。按目录价格估算。')
        self.video_basis.hide()
        layout.addWidget(self.video_basis)
        self.table = QtWidgets.QTableWidget(0, 5, self)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, 1)

        details = QtWidgets.QHBoxLayout()
        layout.addLayout(details)
        self.endpoints = QtWidgets.QComboBox(self)
        self.endpoints.setMinimumContentsLength(24)
        details.addWidget(self.endpoints, 1)
        self.check = QtWidgets.QPushButton('查选中模型的供应商报价', self)
        self.check.clicked.connect(self.check_selected)
        details.addWidget(self.check)
        self.details = self.label('')
        layout.addWidget(self.details)
        footer = QtWidgets.QHBoxLayout()
        layout.addLayout(footer)
        self.status = self.label('')
        footer.addWidget(self.status, 1)
        self.use = QtWidgets.QPushButton('应用到聊天', self)
        self.use.setObjectName('sendChat')
        self.use.clicked.connect(self.apply_selected)
        footer.addWidget(self.use)
        self.playground = QtWidgets.QPushButton('官方模型试用页', self)
        self.playground.clicked.connect(self.open_model)
        footer.addWidget(self.playground)
        self.close_button = QtWidgets.QPushButton('关闭', self)
        self.close_button.clicked.connect(self.close)
        footer.addWidget(self.close_button)

        self.table.currentCellChanged.connect(self.update_selection)
        self.endpoints.currentIndexChanged.connect(self.update_details)
        self.search.textChanged.connect(self.render)
        self.kind.currentIndexChanged.connect(self.change_kind)
        for widget in (self.scope, self.sort):
            widget.currentIndexChanged.connect(self.render)
        for widget in (self.input_tokens, self.output_tokens):
            widget.valueChanged.connect(self.render)
        apply_chat_style(self)
        self.render()

    def label(self, value):
        label = WrappedHint(value, self)
        label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        return label

    def token_input(self, layout, name, value):
        layout.addWidget(self.label(name))
        widget = QtWidgets.QSpinBox(self)
        widget.setRange(0, 2_000_000)
        widget.setSingleStep(100)
        widget.setValue(value)
        layout.addWidget(widget)
        return widget

    def child_chat_windows(self):
        return []

    def selected(self):
        index = self.table.currentRow()
        item = self.table.item(index, 0) if index >= 0 else None
        return item.data(QtCore.Qt.ItemDataRole.UserRole) if item else None

    def estimate(self, pricing):
        return estimate_text(pricing, self.input_tokens.value(), self.output_tokens.value())

    def change_kind(self, index):
        video = index == 1
        self.counts.setVisible(not video)
        self.video_basis.setVisible(video)
        self.scope.model().item(2).setEnabled(not video)
        if video and self.scope.currentIndex() == 2:
            self.scope.setCurrentIndex(1)
        self.render()

    def best_offer(self, row):
        quotes = [quote for quote in self.quotes.get(row['id'], []) if quote['discount']]
        if row['kind'] == 'video':
            return max(quotes, key=lambda quote: quote['discount'], default=None)
        return min((quote for quote in quotes if self.estimate(quote['pricing']) is not None),
                   key=lambda quote: self.estimate(quote['pricing']), default=None)

    def render(self, *_args):
        current = self.selected()
        previous_offer = self.endpoints.currentData()
        video = self.kind.currentIndex() == 1
        source = self.videos if video else self.rows
        scope = self.scope.currentIndex()
        needle = self.search.text().strip().casefold()
        visible = []
        for row in source:
            if needle not in (row['name'] + ' ' + row['id']).casefold():
                continue
            offer = self.best_offer(row)
            if (scope == 0 and offer is None) or (scope == 2 and not row.get('free')):
                continue
            pricing = offer['pricing'] if offer else row.get('pricing', {})
            cost, reason = comparable_price(row, VIDEO_EXAMPLE) if video else (self.estimate(pricing), '')
            visible.append((row, offer, pricing, cost, reason))
        if self.sort.currentIndex() == 0:
            visible.sort(key=lambda entry: (-(entry[1]['discount'] if entry[1] else 0), entry[0]['name'].casefold()))
        elif self.sort.currentIndex() in (1, 3):
            direction = 1 if self.sort.currentIndex() == 1 else -1
            visible.sort(key=lambda entry: (entry[3] is None, direction * (entry[3] or 0)))
        else:
            visible.sort(key=lambda entry: entry[0]['name'].casefold())

        self.table.blockSignals(True)
        self.table.clearContents()
        self.table.setRowCount(len(visible))
        if video:
            self.table.setHorizontalHeaderLabels(['视频模型', '已查供应商折扣', '目录参考价', '时长 / 分辨率', '示例估价 / 条'])
        else:
            self.table.setHorizontalHeaderLabels(['聊天模型', '优惠或免费', '输入 / 百万', '输出 / 百万', '示例费用'])
        selected_index = 0
        for index, (row, offer, pricing, cost, reason) in enumerate(visible):
            badge = f"{offer['discount'] * 100:g}% 优惠" if offer else ('免费' if row.get('free') else '—')
            if video:
                durations = f"{min(row['durations'])}–{max(row['durations'])} 秒" if row['durations'] else '依模型'
                formats = ' / '.join(row['resolutions']) or '按像素尺寸'
                text = (row['name'], badge, price_summary(row), f'{durations} · {formats}',
                        usd(cost) if cost is not None else '无法估算')
            else:
                text = (row['name'], badge, self.unit(pricing.get('prompt')), self.unit(pricing.get('completion')), dollars(cost))
            for col, value in enumerate(text):
                item = QtWidgets.QTableWidgetItem(value)
                if col == 0:
                    item.setData(QtCore.Qt.ItemDataRole.UserRole, row)
                    item.setToolTip(row['id'])
                elif video and col == 4 and reason:
                    item.setToolTip(reason)
                self.table.setItem(index, col, item)
            if current and row['id'] == current['id']:
                selected_index = index
        if visible:
            self.table.selectRow(selected_index)
        self.table.blockSignals(False)
        self.update_selection()
        selected = self.selected()
        if current and selected and current['id'] == selected['id'] and previous_offer:
            for index in range(1, self.endpoints.count()):
                if self.endpoints.itemData(index)['tag'] == previous_offer['tag']:
                    self.endpoints.setCurrentIndex(index)
                    break

    @staticmethod
    def unit(value):
        return dollars(value * 1_000_000) if value is not None else '未公布'

    def update_selection(self, *_args):
        row = self.selected()
        self.endpoints.blockSignals(True)
        self.endpoints.clear()
        self.endpoints.addItem('目录参考价 · 默认路由', None)
        if row:
            for offer in self.quotes.get(row['id'], []):
                badge = f" · {offer['discount'] * 100:g}% 优惠" if offer['discount'] else ''
                self.endpoints.addItem(offer['tag'] + badge, offer)
            best = self.best_offer(row)
            if best:
                for index in range(1, self.endpoints.count()):
                    if self.endpoints.itemData(index)['tag'] == best['tag']:
                        self.endpoints.setCurrentIndex(index)
                        break
        self.endpoints.blockSignals(False)
        self.update_details()

    def update_details(self, *_args):
        row = self.selected()
        offer = self.endpoints.currentData()
        self.refresh.setEnabled(self.handle is None)
        self.check.setEnabled(row is not None and self.handle is None)
        self.playground.setEnabled(row is not None)
        self.use.setEnabled(row is not None and self.handle is None)
        if row is None:
            self.details.setText('没有匹配模型。可切换为“全部模型”，再选择某个模型查询报价。')
            return
        if row['kind'] == 'video':
            self.use.setText('在视频窗口查看费用')
            self.details.setText(row['id'] + ' · 视频费用随时长、分辨率和声音变化。供应商折扣与目录参考价分别显示，进入视频窗口核对本次费用。')
            return
        pricing = offer['pricing'] if offer else row['pricing']
        cost = self.estimate(pricing)
        if offer and cost is None:
            self.use.setEnabled(False)
        self.use.setText('用此报价设置聊天' if offer else '在聊天中使用')
        context = row.get('context')
        capabilities = ['支持图片输入'] if row['vision'] else []
        if type(context) is int:
            capabilities.append(f'{context:,} Token 上下文')
        self.details.setText(
            ' · '.join([row['id'], *capabilities]) + '\n'
            + f"输入 {self.unit(pricing.get('prompt'))}/百万 · 输出 {self.unit(pricing.get('completion'))}/百万"
            + f" · 示例预计 {dollars(cost)}"
            + (f" · 每次请求另计 {dollars(pricing['request'])}（已计入）" if pricing.get('request') else '')
            + '\n按所填文字用量估算，图片、缓存和工具费用随实际请求变化。'
        )

    @safe_ui
    def apply_selected(self):
        row = self.selected()
        if not row or self.handle:
            return
        if row['kind'] == 'video':
            video = self.chat.open_video()
            if video is None or video.handle:
                self.status.setText('请等待视频窗口当前操作结束。')
                return
            video.fill_models(self.videos)
            video.search.clear()
            video.select_catalog_model(row['id'])
        elif not self.chat.apply_openrouter_choice(row, self.endpoints.currentData()):
            self.status.setText(self.chat.status.text())
            return
        if self.isWindow():
            self.close()

    def open_model(self):
        row = self.selected()
        if row:
            self.open_link(ORIGIN + '/' + row['id'] + '#playground')

    def open_link(self, url):
        QtGui.QDesktopServices.openUrl(QtCore.QUrl(url))

    @safe_ui
    def refresh_catalog(self):
        self.start('catalog', read_catalog, {})

    @safe_ui
    def check_selected(self):
        row = self.selected()
        if row:
            self.start('quotes', check_endpoints, {'model': row['id']})

    def start(self, kind, runner, payload):
        if self.handle:
            return
        self.operation = {'type': 'openrouter_deals', 'kind': kind}
        worker = ClientWorker(runner, payload, self)
        self.handle = worker
        queued = QtCore.Qt.ConnectionType.QueuedConnection
        worker.completed.connect(lambda result: self.loaded(worker, result), queued)
        worker.failed.connect(lambda message: self.failed(worker, message), queued)
        connect_thread_finished(worker, self, 'handle', self.finished, pass_thread=True)
        self.status.setText('正在读取 OpenRouter 公共价格…')
        self.update_details()
        worker.start()

    @safe_ui
    def loaded(self, worker, result):
        if worker is not self.handle or self.closing:
            return
        if self.operation['kind'] == 'catalog':
            self.rows, videos, self.quotes, failed = result
            self.videos = [{**row, 'kind': 'video'} for row in videos]
            note = f'更新于 {datetime.now():%H:%M:%S} · {len(self.rows)} 个聊天模型、{len(self.videos)} 个视频模型'
            note += f' · 已查 {len(self.quotes)} 个优惠候选，另有 {failed} 个未取得报价' if failed else f' · 已查 {len(self.quotes)} 个优惠候选'
            self.catalog_status.setText(note + '。其余模型可按需查价。')
        else:
            model, quotes = result
            self.quotes[model] = quotes
        self.status.setText('已更新报价。')
        self.render()

    def failed(self, worker, message):
        if worker is self.handle and not self.closing:
            self.status.setText(message)

    def finished(self, worker):
        if worker is not self.handle:
            return
        self.handle = self.operation = None
        if self.closing:
            self.deleteLater()
        else:
            self.update_details()

    def reject(self):
        self.close()

    def closeEvent(self, event):
        self.closing = True
        if self.handle:
            self.handle.requestInterruption()
        else:
            self.deleteLater()
        event.accept()

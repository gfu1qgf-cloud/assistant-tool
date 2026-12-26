"""Qt styling shared by the smart-editor windows."""
from qt_compat import QtCore, QtWidgets


def surface(widget, name):
    widget.setObjectName(name)
    widget.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground)
    return widget


def heading(text, parent):
    label = QtWidgets.QLabel(text, parent)
    label.setObjectName("editorSectionTitle")
    return label


def style_dialog(dialog, layout):
    surface(dialog, "smartEditor")
    dialog.setStyleSheet(_EDITOR_STYLE)
    layout.setContentsMargins(10, 8, 10, 8)
    layout.setSpacing(5)


def dialog_intro(layout, title, description, *, summary_only=False):
    card = surface(QtWidgets.QWidget(layout.parentWidget()), "editorHeader")
    row = QtWidgets.QHBoxLayout(card)
    row.setContentsMargins(12, 7, 12, 7)
    row.setSpacing(12)
    title_label = QtWidgets.QLabel(title, card)
    title_label.setObjectName("editorTitle")
    description.setObjectName("editorHeaderSummary")
    description.setWordWrap(True)
    row.addWidget(title_label)
    row.addWidget(description, 1)
    if summary_only:
        description.setAlignment(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
    layout.insertWidget(0, card)
    return row


def blocker_style(blocked):
    color, background, border = (
        ("#9f2627", "#fff0ef", "#edb7b4") if blocked
        else ("#78520d", "#fff6e4", "#ead3a3")
    )
    return (
        f"QLabel {{ color:{color}; background:{background}; border:1px solid {border};"
        f"border-left:3px solid {color}; border-radius:6px; padding:4px 9px; font-weight:600; }}"
    )


_EDITOR_STYLE = """
QDialog#smartEditor { background:#eaf0f4; }
QWidget#editorHeader { background:#142839; border-radius:8px; }
QLabel#editorTitle { color:#f1f8fc; font-size:17px; font-weight:700; }
QLabel#editorHeaderSummary { color:#c9dce9; }
QWidget#editorPanel, QWidget#editorFooter, QWidget#editorToolbar {
    background:#ffffff; border:1px solid #ccd8e2; border-radius:7px;
}
QWidget#editorScrollBody { background:#fff; }
QLabel#editorSectionTitle { color:#1f3b50; font-weight:700; }
QLabel#editorMuted { color:#465e72; }
QMenuBar { background:transparent; color:#dfedf4; }
QMenuBar::item { background:transparent; padding:4px 7px; border-radius:4px; }
QMenuBar::item:selected { background:#2b475c; }
QMenu { background:#ffffff; color:#20384a; border:1px solid #aabecd; padding:4px; }
QMenu::item { padding:5px 24px; }
QMenu::item:selected { background:#e1eff4; color:#142839; }
QMenu::item:disabled { color:#758795; }
QMenu::separator { height:1px; background:#d7e2e9; margin:3px 6px; }
QPushButton, QToolButton {
    color:#264256; background:#f8fafc; border:1px solid #ccd8e2;
    border-radius:5px; padding:3px 8px;
}
QPushButton:hover, QToolButton:hover { background:#e8f2f5; border-color:#a2bdcd; }
QPushButton:pressed, QToolButton:pressed { background:#d6e8ee; }
QPushButton:focus, QToolButton:focus { border-color:#147572; }
QPushButton:disabled, QToolButton:disabled {
    color:#6d8292; background:#eef3f6; border-color:#e0e8ee;
}
QToolButton[popupMode="2"] { padding-right:16px; }
QToolButton::menu-indicator { subcontrol-position:right center; right:4px; }
QPushButton#editorPrimary {
    padding:6px 16px; color:#fff; background:#116967; border:0; font-weight:700;
}
QPushButton#editorPrimary:hover { background:#0c7974; }
QPushButton#editorPrimary:pressed { background:#0c5554; }
QPushButton#editorPrimary:focus { outline:1px solid #fff; }
QPushButton#editorPrimary:disabled { color:#596f7d; background:#dbe6eb; }
QPushButton#editorAction {
    color:#126461; background:#e9f5f3; border-color:#b1d7d1; font-weight:600;
}
QPushButton#editorAction:hover { background:#d7efea; border-color:#7bb9af; }
QPushButton#editorAction:disabled { color:#6d8292; background:#eef3f6; border-color:#e0e8ee; }
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {
    color:#223d50; background:#fff; border:1px solid #ccd8e2; border-radius:5px;
    padding:3px 6px; selection-background-color:#d9edf0; selection-color:#163c49;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus { border-color:#147572; }
QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled {
    color:#6d8292; background:#eef3f6;
}
QComboBox { padding-right:20px; }
QComboBox::drop-down { width:19px; border:0; }
QComboBox::down-arrow, QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {
    image:url(:/qt-project.org/styles/commonstyle/images/arrow-down-16.png);
    width:9px; height:9px;
}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {
    image:url(:/qt-project.org/styles/commonstyle/images/arrow-up-16.png);
    width:9px; height:9px;
}
QComboBox QAbstractItemView {
    color:#20384a; background:#fff; border:1px solid #aabecd;
    selection-color:#153a4a; selection-background-color:#e0eff2;
}
QCheckBox { color:#264256; spacing:5px; }
QCheckBox:disabled { color:#6d8292; }
QGroupBox {
    color:#244155; border:1px solid #d5e0e8; border-radius:6px;
    margin-top:10px; font-weight:600;
}
QGroupBox::title { subcontrol-origin:margin; left:7px; padding:0 3px; }
QTabWidget::pane { border:1px solid #ccd8e2; border-radius:6px; background:#fff; }
QTabWidget#editorModes::pane { border:0; background:transparent; }
QTabWidget#editorScriptTabs::pane { border:0; }
QTabBar::tab {
    color:#465e72; background:#eaf0f4; padding:4px 8px;
    border:1px solid #ccd8e2; border-bottom:2px solid #ccd8e2;
    border-top-left-radius:6px; border-top-right-radius:6px; margin-right:3px;
}
QTabBar::tab:hover { background:#f1f7f9; }
QTabBar::tab:selected { color:#105f61; background:#fff; border-bottom-color:#178680; }
QTabWidget#editorModes QTabBar#editorModeBar::tab { padding:4px 14px; font-weight:600; }
QTabWidget#editorInspector QTabBar#editorInspectorBar::tab { padding:4px 5px; }
QTreeView, QTableView, QTextEdit, QPlainTextEdit {
    color:#263e52; background:#fff; alternate-background-color:#f2f6f9;
    border:1px solid #d5e0e8; border-radius:5px; gridline-color:#e5edf2;
    selection-color:#153a4a; selection-background-color:#d9edf0;
}
QTreeView::item { padding:2px 1px; }
QTreeView#editorBlockers::item { padding:1px; }
QTreeView#editorBlockers QHeaderView::section { padding:2px 6px; }
QHeaderView::section {
    color:#3c566c; background:#edf3f7; border:0; border-bottom:1px solid #d5e0e8;
    padding:4px 6px; font-weight:600;
}
QPlainTextEdit#editorScriptText { padding:5px; }
QScrollArea#editorCanvas {
    background:#111d2a; border:1px solid #253d51; border-radius:5px;
}
QSplitter::handle { background:transparent; }
QSplitter::handle:hover { background:#adccd6; }
QScrollBar:vertical { background:#eef3f6; width:10px; margin:1px; }
QScrollBar:horizontal { background:#eef3f6; height:10px; margin:1px; }
QScrollBar::handle { background:#b3c8d5; border-radius:4px; min-width:22px; min-height:22px; }
QScrollBar::handle:hover { background:#7fabbc; }
QScrollBar::add-line, QScrollBar::sub-line { width:0; height:0; }
QScrollBar::add-page, QScrollBar::sub-page { background:transparent; }
"""

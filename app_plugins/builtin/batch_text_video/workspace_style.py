"""Local palette for the batch video workspace."""
from qt_compat import QtCore, QtGui, QtWidgets


def install_style(owner):
    dark = owner.palette().color(QtGui.QPalette.ColorRole.Window).lightnessF() < .5
    if dark:
        canvas, surface, tint, border = '#181e28', '#222a37', '#2b3648', '#414d61'
        text, muted, selected, accent = '#edf2fa', '#b2bed1', '#2c405a', '#8bb9ff'
    else:
        canvas, surface, tint, border = '#eef2f7', '#ffffff', '#f4f7fb', '#d6dee9'
        text, muted, selected, accent = '#1d2a3b', '#52627b', '#e6eefc', '#2556ad'

    owner.setObjectName('batchVideoWorkspace')
    for tabs in (owner.tabs, owner.resources, owner.right_tabs, owner.project_tabs,
                 owner.render_queue_panel.tabs):
        tabs.setProperty('workspacePane', True)
        tabs.tabBar().setProperty('workspaceTabs', 'main')
        tabs.tabBar().setUsesScrollButtons(True)
    owner.task_text_panel.setObjectName('workspaceCopy')
    owner.layer_scroll.setObjectName('workspacePropertyArea')
    owner.layer_panel.setObjectName('workspacePropertyBody')
    owner.layer_panel.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground)
    owner.layer_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
    owner.preview_stack.setObjectName('workspaceViewport')
    owner.preview_stack.setContentsMargins(1, 1, 1, 1)
    owner.animation_timeline.setObjectName('workspaceTimeline')
    owner.animation_timeline.setContentsMargins(8, 5, 8, 6)
    owner.render_queue_panel.flat.search.setProperty('workspaceField', 'search')
    for widget in (owner.pool_count_label, owner.duration_status):
        widget.setProperty('workspaceLabel', 'muted')
    for widget in (owner.play_preview_button, owner.render_queue_panel.start_button):
        widget.setProperty('workspaceAction', 'primary')
    for widget in (owner.render_queue_panel.table, owner.render_queue_panel.flat.table, owner.jobs):
        widget.setProperty('workspaceTable', True)
        widget.setShowGrid(False)

    dark_controls = f"""
        QDialog {{ background: {canvas}; }}
        QMenuBar, QMenu, QAbstractItemView {{ background: {surface}; color: {text}; }}
        QMenuBar::item:selected, QMenu::item:selected {{ background: {selected}; }}
        QLabel, QCheckBox, QGroupBox {{ color: {text}; }}
        QLineEdit, QPlainTextEdit, QAbstractSpinBox {{
            background: {surface}; color: {text}; selection-background-color: {selected};
            selection-color: {text}; border: 1px solid {border};
        }}
        QLineEdit:disabled, QPlainTextEdit:disabled, QAbstractSpinBox:disabled {{
            color: {muted}; background: {tint};
        }}
        QToolButton#property_section_toggle {{ color: {text}; }}
    """ if dark else ''
    owner.setStyleSheet(dark_controls + f"""
        QDialog#batchVideoWorkspace {{ background: {canvas}; }}
        QTabWidget[workspacePane="true"]::pane {{
            border: 1px solid {border}; border-radius: 3px; background: {surface};
        }}
        QTabBar[workspaceTabs]::tab {{
            color: {muted}; background: {tint}; border: 1px solid {border};
            border-bottom: 2px solid {border}; padding: 4px 8px; min-height: 16px;
        }}
        QTabBar[workspaceTabs="compact"]::tab {{ padding: 4px 7px; }}
        QTabBar[workspaceTabs]::tab:hover {{ color: {text}; background: {selected}; }}
        QTabBar[workspaceTabs]::tab:selected {{
            color: {accent}; background: {surface}; border-bottom: 2px solid {accent};
        }}
        QLabel[workspaceLabel="muted"] {{ color: {muted}; }}
        QLabel[workspaceLabel="strong"] {{ color: {text}; font-weight: 600; }}
        QScrollArea#workspacePropertyArea, QWidget#workspacePropertyBody, QWidget#workspaceInspectorPage {{
            background: {surface};
        }}
        QStackedWidget#workspaceViewport {{
            background: #171e29; border: 1px solid #364459; border-radius: 4px;
        }}
        QWidget#workspaceTimeline, QWidget#property_section_header {{
            border: 1px solid {border}; border-radius: 5px; background: {tint};
        }}
        QGroupBox#workspaceCopy {{
            background: {surface}; border: 1px solid {border}; border-radius: 5px;
            margin-top: 10px; padding: 4px;
        }}
        QGroupBox#workspaceCopy::title {{ subcontrol-origin: margin; left: 8px; color: {text}; }}
        QLineEdit[workspaceField="search"] {{
            color: {text}; background: {surface}; border: 1px solid {border};
            border-radius: 5px; padding: 3px 6px; min-height: 17px;
            selection-color: {text}; selection-background-color: {selected};
        }}
        QLineEdit[workspaceField="search"]:focus {{ border-color: {accent}; }}
        QPushButton, QToolButton, QComboBox {{
            border: 1px solid {border}; border-radius: 5px; padding: 3px 7px;
            color: {text}; background: {surface}; min-height: 16px;
        }}
        QComboBox {{ padding-right: 18px; }}
        QComboBox::drop-down {{
            subcontrol-origin: padding; subcontrol-position: top right; width: 18px;
            background: transparent; border: none;
        }}
        QComboBox::down-arrow, QToolButton::menu-arrow {{
            image: url(:/qt-project.org/styles/commonstyle/images/arrow-down-16.png);
            width: 9px; height: 9px;
        }}
        QComboBox QAbstractItemView {{
            color: {text}; background: {surface}; border: 1px solid {border};
            selection-color: {text}; selection-background-color: {selected};
        }}
        QToolButton[popupMode="1"] {{ padding-right: 16px; }}
        QToolButton::menu-button {{
            subcontrol-origin: padding; subcontrol-position: top right; width: 14px;
            background: transparent; border: none;
        }}
        QTabBar QToolButton {{ padding: 0; min-height: 0; border-radius: 2px; }}
        QPushButton:hover:enabled, QToolButton:hover:enabled, QComboBox:hover:enabled {{
            background: {selected}; border-color: {accent};
        }}
        QPushButton:pressed, QToolButton:pressed, QComboBox:on {{ background: {selected}; }}
        QPushButton:focus, QToolButton:focus, QComboBox:focus {{ border-color: {accent}; }}
        QPushButton[workspaceAction="primary"] {{
            color: white; background: #2858b4; border-color: #2858b4; font-weight: 600;
        }}
        QPushButton[workspaceAction="primary"]:hover:enabled {{ background: #1b458f; }}
        QPushButton[workspaceAction="primary"]:focus {{ border-color: #81adef; }}
        QPushButton:disabled, QToolButton:disabled, QComboBox:disabled,
        QPushButton[workspaceAction="primary"]:disabled {{
            color: {muted}; background: {tint}; border-color: {border};
        }}
        QTableWidget[workspaceTable="true"] {{
            border: 1px solid {border}; border-radius: 4px;
        }}
        QTableWidget[workspaceTable="true"] QHeaderView::section {{
            background: {tint}; color: {text}; border: 0; border-bottom: 1px solid {border};
            padding: 4px 5px; min-height: 18px; font-weight: 600;
        }}
    """)

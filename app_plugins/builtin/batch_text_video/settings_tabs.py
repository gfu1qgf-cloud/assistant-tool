"""Settings tabs with independently scrolling content."""
from qt_compat import QtWidgets


def scroll_page(content):
    page = QtWidgets.QScrollArea()
    page.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
    page.setWidgetResizable(True)
    page.setWidget(content)
    return page


class SettingsTabs(QtWidgets.QTabWidget):
    def __init__(self, pages):
        super().__init__()
        self.setDocumentMode(True)
        self.pages = {}
        for key, (title, widget) in pages.items():
            page = scroll_page(widget)
            self.pages[key] = page
            self.addTab(page, title)

    def select_page(self, key):
        page = self.pages[key]
        self.setCurrentWidget(page)
        return page

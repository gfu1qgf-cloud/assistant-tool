"""Qt test doubles for native methods that cannot be patched on Shiboken types."""
from unittest.mock import patch

from qt_compat import QtWidgets


def mock_menu_exec(action=lambda *_args: None):
    """Keep real QAction objects but replace the blocking menu event loop."""
    class TestMenu(QtWidgets.QMenu):
        def exec(self, *args):
            return action(self, *args)

    return patch.object(QtWidgets, 'QMenu', TestMenu)

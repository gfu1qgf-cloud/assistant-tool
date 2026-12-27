"""Internal build probe; packaged only by the explicit local-test spec option."""
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


def main():
    if not getattr(sys, "frozen", False):
        raise RuntimeError("This probe tests an isolated frozen build.")
    from qt_compat import QtCore, QtWidgets, delete_qobject
    from model.MediaPlayback import QtMediaReviewSurface

    ffmpeg = Path(sys._MEIPASS) / "runtime" / "ffmpeg" / "ffmpeg.exe"
    QtCore.QCoreApplication.addLibraryPath(str(Path(sys._MEIPASS) / "PySide6" / "plugins"))
    with TemporaryDirectory(prefix="assistant-qt-runtime-") as directory:
        os.chdir(directory)
        fixture = Path(directory) / "sample.mp4"
        subprocess.run([str(ffmpeg), "-v", "error", "-f", "lavfi", "-i",
                        "color=c=blue:s=160x90:r=10:d=2", "-threads", "2",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(fixture)],
                       check=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
        app = QtWidgets.QApplication([sys.argv[0]])
        surface = QtMediaReviewSurface(preload_enabled=False)
        surface.resize(320, 200)
        surface.show()
        surface.errorOccurred.connect(lambda _message: app.exit(22))
        deadline = QtCore.QTimer()
        deadline.setSingleShot(True)
        deadline.timeout.connect(lambda: app.exit(21))
        poll = QtCore.QTimer()

        def check_frame():
            backend = surface.backend
            frame = backend._last_frames[backend._active]
            if frame is None or backend._seek_pending[backend._active]:
                return
            image = frame.toImage()
            if image.isNull():
                return
            pixel = image.pixelColor(image.width() // 2, image.height() // 2)
            app.exit(0 if pixel.blue() > 220 and abs(frame.startTime() / 1e6 - 1) <= .15 else 23)

        poll.timeout.connect(check_frame)
        poll.start(20)
        deadline.start(10000)
        surface.prepare(str(fixture), 0, 2, 1.0)
        code = app.exec()
        poll.stop()
        deadline.stop()
        surface.release()
        surface.close()
        surface.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        del surface
        delete_qobject(app)
        os.chdir(Path(sys.executable).parent)
        return code


def lex_smoke():
    """Load the actual local Monaco page and complete its Qt ↔ JS handshake."""
    if not getattr(sys, "frozen", False):
        raise RuntimeError("This probe tests an isolated frozen build.")
    # Headless test hosts need no GPU context. Leave the application default
    # and WebEngine sandbox unchanged.
    os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu")
    from PySide6.QtWebEngineWidgets import QWebEngineView  # Initialize before QApplication.
    from qt_compat import QtCore, QtWidgets, delete_qobject
    from PYUI.lex_studio import ASSETS, EditorBridge, editor_view

    QtCore.QCoreApplication.addLibraryPath(str(Path(sys._MEIPASS) / "PySide6" / "plugins"))
    if not (ASSETS / "vendor/vs/loader.js").is_file():
        return 31
    app = QtWidgets.QApplication([sys.argv[0]])
    bridge = EditorBridge()
    view = editor_view(None, bridge)
    assert isinstance(view, QWebEngineView)
    source = "def main(inputs, ctx):\n    return None\n"
    bridge.received.connect(lambda: bridge.load.emit(source, '{"api":[],"inputs":[]}'))
    bridge.modified.connect(lambda code: app.exit(0) if code == source else None)
    view.loadFinished.connect(lambda ok: None if ok else app.exit(32))
    deadline = QtCore.QTimer()
    deadline.setSingleShot(True)
    deadline.timeout.connect(lambda: app.exit(33))
    view.resize(700,400)
    view.show()
    deadline.start(15000)
    view.load(QtCore.QUrl.fromLocalFile(str(ASSETS / "index.html")))
    code = app.exec()
    deadline.stop()
    view.close()
    view.deleteLater()
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    del view
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    delete_qobject(app)
    return code


if sys.argv[1:] == ["--isolated-media-smoke"]:
    raise SystemExit(main())
if sys.argv[1:] == ["--isolated-lex-smoke"]:
    raise SystemExit(lex_smoke())

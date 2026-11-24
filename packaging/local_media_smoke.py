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


if sys.argv[1:] == ["--isolated-media-smoke"]:
    raise SystemExit(main())

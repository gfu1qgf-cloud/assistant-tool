"""Local art-style sample sheet. No network, generation, or user file scans."""
from functools import lru_cache
from pathlib import Path
from qt_compat import QtCore, QtGui
from model.AppDataStorage import data_file

PREVIEW_ASSET = Path(__file__).with_name('assets') / 'style-examples.jpg'
AUTO_STYLE = 'solemn-style-explore'
# Read left-to-right, top-to-bottom; cropped exactly from the original 3x3 grid.
PREVIEW_CELLS = {
    'solemn-classical-oil': 0,
    'solemn-fine-art-watercolor': 1,
    'solemn-digital-fine-art': 2,
    'solemn-stained-glass': 3,
    'solemn-fresco-tempera': 4,
    'solemn-mosaic-art': 5,
    'solemn-marble-relief': 6,
    'solemn-engraved-art': 7,
    'lzx4-biblical-image-prompts': 8,
}


@lru_cache(maxsize=1)
def _sheet():
    try:
        if not PREVIEW_ASSET.is_file() or PREVIEW_ASSET.stat().st_size > 2_000_000:
            return QtGui.QImage()
        sheet = QtGui.QImage.fromData(data_file(PREVIEW_ASSET).read_bytes())
        if sheet.isNull() or sheet.width() != sheet.height() or not 300 <= sheet.width() <= 1800:
            return QtGui.QImage()
        return sheet
    except (OSError, ValueError):
        return QtGui.QImage()


def preview_image(identifier):
    if identifier != AUTO_STYLE and identifier not in PREVIEW_CELLS:
        return QtGui.QImage()
    sheet = _sheet()
    if sheet.isNull():
        return QtGui.QImage()
    if identifier == AUTO_STYLE:
        return sheet.copy()
    i = PREVIEW_CELLS[identifier]
    col, row = i % 3, i // 3
    left, right = col * sheet.width() // 3, (col + 1) * sheet.width() // 3
    top, bottom = row * sheet.height() // 3, (row + 1) * sheet.height() // 3
    return sheet.copy(left, top, right - left, bottom - top)


def preview_pixmap(identifier, size=None):
    image = preview_image(identifier)
    if image.isNull():
        return QtGui.QPixmap()
    pixmap = QtGui.QPixmap.fromImage(image)
    if size:
        pixmap = pixmap.scaled(size, size, QtCore.Qt.AspectRatioMode.KeepAspectRatio,
            QtCore.Qt.TransformationMode.SmoothTransformation)
    return pixmap

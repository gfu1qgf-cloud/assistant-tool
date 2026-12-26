"""Offline face geometry; no identity recognition, image storage or network."""
from pathlib import Path
import threading

from model.AppDataStorage import data_file


_MODELS = threading.local()


def get_face_models():
    import cv2
    if not hasattr(_MODELS, "models"):
        models = []
        for name in ("haarcascade_frontalface_default.xml", "haarcascade_profileface.xml"):
            path = Path(cv2.data.haarcascades) / name
            # Read XML through Python so a non-ASCII installation path also works.
            try:
                storage = cv2.FileStorage(data_file(path).read_text(encoding="utf8"),
                                          cv2.FILE_STORAGE_READ | cv2.FILE_STORAGE_MEMORY)
                try:
                    model = cv2.CascadeClassifier()
                    model.read(storage.getFirstTopLevelNode())
                finally:
                    storage.release()
            except (OSError, cv2.error) as error:
                raise ValueError("无法读取本地人脸定位模型，请修复软件安装：" + name) from error
            if model.empty():
                raise ValueError("缺少本地人脸定位模型，请修复软件安装：" + name)
            models.append(model)
        _MODELS.models = models
    return _MODELS.models


def detect_rgba(data, *, check=lambda: None, models=get_face_models):
    """Prefer frontal faces; otherwise check both profile directions."""
    import cv2
    import numpy as np

    check()
    height, width = data.shape[:2]
    alpha = data[:, :, 3:4].astype(np.float32) / 255
    rgb = np.rint(data[:, :, :3] * alpha + 128 * (1 - alpha)).astype(np.uint8)
    gray = cv2.equalizeHist(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY))
    frontal, profile = models()
    options = dict(scaleFactor=1.1, minNeighbors=5, minSize=(24, 24))
    faces = [tuple(map(int, box)) for box in frontal.detectMultiScale(gray, **options)]
    check()
    if not faces:
        faces = [tuple(map(int, box)) for box in profile.detectMultiScale(gray, **options)]
        check()
        for x, y, w, h in profile.detectMultiScale(cv2.flip(gray, 1), **options):
            faces.append((width - int(x) - int(w), int(y), int(w), int(h)))
    check()
    faces.sort(key=lambda box: (-box[2] * box[3],
                               (box[0] + box[2] / 2 - width / 2)**2 + (box[1] + box[3] / 2 - height / 2)**2,
                               box[0], box[1]))
    unique = []
    for x, y, w, h in faces:
        duplicate = False
        for a, b, c, d in unique:
            overlap = max(0, min(x + w, a + c) - max(x, a)) * max(0, min(y + h, b + d) - max(y, b))
            if overlap > .4 * (w * h + c * d - overlap):
                duplicate = True
                break
        if not duplicate:
            unique.append((x, y, w, h))
    x, y, w, h = unique[0] if unique else (0, 0, width, height)
    return dict(found=len(unique), ax=(x + w / 2) / width, ay=(y + h / 2) / height, aspect=width / height)

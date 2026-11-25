"""Local image operations; only staged, uniquely named PNGs may be written."""
import os
from pathlib import Path
import stat

from PIL import Image, ImageOps

from model.AppDataStorage import data_file, data_io
from model.BackgroundTasks import BackgroundTaskResultError


IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".jfif", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".ico"})
IMAGE_FORMATS = ("PNG", "JPEG", "WEBP", "BMP", "TIFF", "GIF", "ICO")
MAX_PIXELS = 48_000_000
MAX_SOURCE_BYTES = 180 * 1024**2


def _publish_file(source, target):
    # Windows rename does not replace; Unix hard-link creates exclusively.
    if os.name == "nt":
        data_io.rename(source, target)
    else:
        data_io.link(source, target)
        data_file(source).unlink()


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _save_pair(image, source, boxes, labels, check):
    folder = source.parent
    with data_io.TemporaryDirectory(prefix=".quick-split-", dir=str(folder)) as temporary:
        staged = [Path(temporary) / "a.png", Path(temporary) / "b.png"]
        stamps = []
        for target, box in zip(staged, boxes):
            check()
            with image.crop(box) as crop, data_file(target).open("xb") as stream:
                crop.save(stream, format="PNG", compress_level=3, exif=b"")
            stamps.append(_stamp(target.lstat()))

        for index in range(1, 10001):
            check()
            ending = "" if index == 1 else f" ({index})"
            targets = [folder / f"{source.stem}_{label}{ending}.png" for label in labels]
            if any(target.exists() or target.is_symlink() for target in targets):
                continue
            try:
                _publish_file(staged[0], targets[0])
            except FileExistsError:
                continue
            try:
                _publish_file(staged[1], targets[1])
            except OSError as error:
                # Roll back only the file this operation created, never one
                # that was replaced or edited by someone else.
                try:
                    if _stamp(targets[0].lstat()) == stamps[0]:
                        if isinstance(error, FileExistsError):
                            _publish_file(targets[0], staged[0])
                            continue
                        data_file(targets[0]).unlink()
                except OSError:
                    pass
                if targets[0].exists():
                    raise ValueError(f"第二张保存失败；第一张已保留在 {targets[0].name}。{error}") from error
                raise
            return targets
    raise ValueError("同名输出太多，未生成。")


def _face_position(image, check):
    try:
        import cv2
        import numpy as np
        from model.LocalFaceDetection import detect_rgba
    except ImportError as error:
        raise ValueError("本地人脸检测组件缺失，未生成。") from error
    check()
    scale = min(1, 1024 / max(image.size))
    size = tuple(max(1, round(value * scale)) for value in image.size)
    with image.resize(size, Image.Resampling.LANCZOS) as thumbnail, thumbnail.convert("RGBA") as rgba:
        try:
            position = detect_rgba(np.asarray(rgba), check=check)
        except cv2.error as error:
            raise ValueError("本地人脸检测失败。") from error
    if not position["found"]:
        raise ValueError("没检测到人脸，未切割；可改用「图片切割」。")
    return position["ax"], position["ay"]


def split_image(path, axis, *, at_face=False, check=lambda: None):
    if axis not in {"horizontal", "vertical"}:
        raise ValueError("无效的图片切割方向。")
    source = Path(path)
    if not source.is_absolute() or source.suffix.casefold() not in IMAGE_EXTENSIONS:
        raise ValueError("请提供支持的本地图片。")
    info = source.lstat()
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
        raise ValueError("只处理本地普通图片文件。")
    if info.st_size > MAX_SOURCE_BYTES:
        raise ValueError("原图超过 180 MiB，未处理。")
    source = source.resolve(strict=True)
    check()
    with data_file(source).open("rb") as stream:
        if _stamp(os.fstat(stream.fileno())) != _stamp(info):
            raise ValueError("读取前原图已变化。")
        with Image.open(stream, formats=IMAGE_FORMATS) as original:
            if original.width * original.height > MAX_PIXELS:
                raise ValueError("原图超过 4800 万像素，未处理。")
            if getattr(original, "n_frames", 1) != 1:
                raise ValueError("动图或多页图片没有自动截成静态图，原图保留。")
            check()
            with ImageOps.exif_transpose(original) as upright:
                if _stamp(os.fstat(stream.fileno())) != _stamp(info):
                    raise ValueError("读取时原图已变化，未生成切割图。")
                width, height = upright.size
                length = width if axis == "horizontal" else height
                if length < 2:
                    raise ValueError("所选方向不足 2 像素，不能切割。")
                if at_face:
                    x, y = _face_position(upright, check)
                    fraction = x if axis == "horizontal" else y
                    middle = max(1, min(length - 1, round(length * fraction)))
                else:
                    middle = length // 2
                if axis == "horizontal":
                    boxes = [(0, 0, middle, height), (middle, 0, width, height)]
                    labels = ("左", "右")
                else:
                    boxes = [(0, 0, width, middle), (0, middle, width, height)]
                    labels = ("上", "下")
                if at_face:
                    labels = tuple("人脸" + label for label in labels)
                if upright.mode in {"1", "L", "LA", "I;16", "RGB", "RGBA", "P"}:
                    paths = _save_pair(upright, source, boxes, labels, check)
                else:
                    with upright.convert("RGBA" if "A" in upright.getbands() else "RGB") as converted:
                        converted.info.pop("icc_profile", None)
                        paths = _save_pair(converted, source, boxes, labels, check)
    return paths


def run_image_split(payload, context):
    inputs = payload["files"]
    at_face = payload.get("at_face") is True
    title = "人脸切割" if at_face else "图片切割"
    result = {"paths": [], "failures": [], "completed": 0}
    for index, file in enumerate(inputs, 1):
        context.report(f"{title} {index}/{len(inputs)} · {Path(file).name}", (index - 1) * 100 // len(inputs))
        try:
            outputs = split_image(file, payload["axis"], at_face=at_face, check=context.check_canceled)
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as error:
            result["failures"].append(f"{Path(file).name}：{error}")
        else:
            result["completed"] += 1
            result["paths"].extend(str(path) for path in outputs)
    result["summary"] = f"已切割 {result['completed']} 张，生成 {len(result['paths'])} 张 PNG；原图未修改。"
    if result["failures"]:
        result["summary"] += f" {len(result['failures'])} 张未完成。"
    for message in result["failures"]:
        context.log(message)
    context.log(result["summary"])
    if result["failures"]:
        raise BackgroundTaskResultError(result["summary"], result)
    return result

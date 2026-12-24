"""Fetch one accessible Facebook or Instagram video for contact sheets."""
from model.AppDataStorage import data_directory
from model.OfflineMode import require_online

from pathlib import Path
import re
from urllib.parse import urlsplit


class DownloadCanceled(Exception):
    pass


def is_facebook_video_url(value):
    try:
        parsed = urlsplit(str(value).strip())
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return (
        parsed.scheme in {"http", "https"}
        and not parsed.username
        and not parsed.password
        and (
            host in {"fb.watch", "fb.com", "facebook.com"}
            or host.endswith(".facebook.com")
            or host.endswith(".fb.watch")
            or host.endswith(".fb.com")
        )
    )


_INSTAGRAM_PATH = re.compile(
    r"/(?:(?!share/)[A-Za-z0-9_.]+/)?(reels?|p|tv)/([A-Za-z0-9_-]{1,64})/?", re.IGNORECASE)


def instagram_post(value):
    """Return a vetted canonical video-post path and case-sensitive shortcode."""
    try:
        parsed = urlsplit(str(value).strip())
        if (parsed.scheme not in {"http", "https"}
                or parsed.hostname not in {"instagram.com", "www.instagram.com", "m.instagram.com"}
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in {None, 443 if parsed.scheme == "https" else 80}):
            return None
    except ValueError:
        return None
    match = _INSTAGRAM_PATH.fullmatch(parsed.path)
    if not match:
        return None
    kind, shortcode = match.groups()
    kind = kind.lower()
    if kind in {"reels", "reel"}:
        if shortcode.lower() == "audio":
            return None
        kind = "reel"
    return kind, shortcode


def reference_platform(value):
    if instagram_post(value):
        return "Instagram"
    if is_facebook_video_url(value):
        return "Facebook"
    return None


def download_facebook_video(url, destination, *, browser="", profile="", progress=None, canceled=None):
    """Download one video only; login cookies stay in memory and are never persisted here."""
    instagram = instagram_post(url)
    platform = "Instagram" if instagram else reference_platform(url)
    if not platform:
        raise ValueError("请输入有效的 Facebook 或 Instagram 视频／Reels 链接。")
    require_online(f"获取 {platform} 参考视频")
    try:
        import yt_dlp
    except ImportError as exc:
        raise RuntimeError("缺少 yt-dlp 依赖；请安装更新后的 requirements.txt。") from exc

    destination = Path(destination)
    from model.MediaStorage import require_media_output, require_media_space
    require_media_output(destination)
    data_directory(destination).ensure(parents=True, exist_ok=True)

    def hook(data):
        downloaded = int(data.get('downloaded_bytes') or 0)
        expected = int(data.get('total_bytes') or data.get('total_bytes_estimate') or 0)
        require_media_space(destination, max(0, expected-downloaded))
        if canceled and canceled():
            raise DownloadCanceled("已取消获取视频。")
        if progress and data.get("status") == "downloading":
            total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
            downloaded = data.get("downloaded_bytes") or 0
            progress(downloaded, total)

    options = {
        "format": "best[height<=720][ext=mp4]/best[height<=720]/best",
        "outtmpl": str(destination / "source.%(ext)s"),
        "noplaylist": True,
        "continuedl": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 20,
        "skip_unavailable_fragments": False,
        "quiet": True,
        "noprogress": True,
        "no_warnings": True,
        "progress_hooks": [hook],
    }
    download_url = str(url).strip()
    if instagram:
        kind, shortcode = instagram
        # Canonical single-post URL, not an arbitrary redirect or profile feed.
        download_url = f"https://www.instagram.com/{kind}/{shortcode}/"
        options["playlistend"] = 1
        options["format"] += "/bestvideo[height<=720]/bestvideo"
    if browser:
        if browser not in {"chrome", "edge"}:
            raise ValueError("只支持 Chrome 或 Edge 的登录状态。")
        options["cookiesfrombrowser"] = (browser, profile or None, None, None)

    if canceled and canceled():
        raise DownloadCanceled("已取消获取视频。")
    try:
        with yt_dlp.YoutubeDL(options) as downloader:
            info = downloader.extract_info(download_url, download=True)
    except yt_dlp.utils.DownloadError as exc:
        raise RuntimeError(
            f"暂时无法获取 {platform} 视频。请确认是可观看的视频帖或 Reels，不是静态图片；也可选择本地视频。"
        ) from exc
    if canceled and canceled():
        raise DownloadCanceled("已取消获取视频。")
    files = sorted(
        (path for path in destination.glob("source.*") if path.is_file()
         and path.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov", ".flv"}
         and path.stat().st_size > 0),
        key=lambda path: path.stat().st_size,
        reverse=True,
    )
    if not files:
        raise RuntimeError("链接解析完成，但没有获得可读取的视频文件。")
    return files[0], str((info or {}).get("title") or f"{platform} 视频")

"""Transfer a public HTTPS file to Drive through bounded memory, without a spool."""

from contextlib import contextmanager
from email.message import Message
import http.client
import ipaddress
import re
import socket
import ssl
import time
from urllib.parse import unquote, urljoin, urlsplit


CHUNK = 8 * 1024 * 1024
MAX_FILE_SIZE = 5 * 1024**4
TIMEOUT = 25


def parse_public_url(value):
    value = str(value).strip()
    try:
        parts = urlsplit(value)
        if (not value.isascii() or len(value) > 8192 or any(ord(ch) <= 32 or ord(ch) == 127 for ch in value)
                or "\\" in value or parts.scheme != "https" or not parts.hostname
                or parts.username is not None or parts.port not in {None, 443}
                or not re.fullmatch(r"[a-zA-Z0-9.-]+", parts.hostname)
                or "." not in parts.hostname):
            raise ValueError()
    except ValueError:
        raise ValueError("请粘贴公开的 HTTPS 文件直链；不接受登录凭据或自定义端口。") from None
    return parts._replace(fragment="")


def _public_addresses(host):
    rows = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    if not rows:
        raise ValueError("无法解析下载链接的域名。")
    for family, _kind, _proto, _name, address in rows:
        ip = ipaddress.ip_address(address[0])
        if (family not in {socket.AF_INET, socket.AF_INET6}
                or not ip.is_global or ip.is_multicast or ip.is_reserved
                or getattr(ip, "ipv4_mapped", None) or getattr(ip, "six_to_four", None)
                or getattr(ip, "teredo", None) or ip in ipaddress.ip_network("64:ff9b::/96")):
            raise ValueError("下载链接指向非公网地址，已拒绝连接。")
    return rows


class _PublicConnection(http.client.HTTPSConnection):
    def connect(self):
        # Resolve once, then connect to the verified socket address; TLS still
        # validates the original hostname. Do not use system proxies or cookies.
        addresses = _public_addresses(self.host)
        deadline = time.monotonic() + self.timeout
        for family, kind, proto, _name, address in addresses:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            sock = socket.socket(family, kind, proto)
            try:
                sock.settimeout(min(8, left))
                sock.connect(address)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                self.sock.settimeout(self.timeout)
                return
            except ssl.SSLError:
                sock.close()
                raise
            except OSError:
                sock.close()
        raise OSError("源站无法建立连接。")


def _open(url, headers, check, *, redirect=True):
    for _ in range(6):
        check()
        parts = parse_public_url(url)
        connection = _PublicConnection(parts.hostname, timeout=TIMEOUT,
                                       context=ssl.create_default_context())
        try:
            route = parts.path or "/"
            if parts.query:
                route += "?" + parts.query
            connection.request("GET", route, headers={"Accept-Encoding": "identity",
                                                        "User-Agent": "AssistantTool File Import", **headers})
            response = connection.getresponse()
            if response.status not in {301, 302, 303, 307, 308} or not redirect:
                return parts.geturl(), connection, response
            location = response.getheader("Location")
            response.close()
            if not location:
                raise ValueError("下载地址重定向失败。")
            url = urljoin(parts.geturl(), location)
        except BaseException:
            connection.close()
            raise
        connection.close()
    raise ValueError("下载地址重定向次数过多。")


def _read_exact(response, count, check):
    data = bytearray()
    deadline = time.monotonic() + 180
    while len(data) < count:
        check()
        if time.monotonic() >= deadline:
            raise TimeoutError("网络分块读取超时。")
        block = response.read1(min(128 * 1024, count - len(data)))
        if not block:
            raise OSError("源站提前结束传输。")
        data.extend(block)
    return bytes(data)


def _filename(response, url):
    message = Message()
    message["Content-Disposition"] = response.getheader("Content-Disposition", "")
    name = message.get_filename() or unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    name = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*\u202a-\u202e\u2066-\u2069]', "_", name).strip(" .")
    if not name:
        raise ValueError("源站没有提供文件名，请使用带文件名的直链。")
    if len(name) > 240:
        raise ValueError("源站文件名过长。")
    return name


def _identity_encoded(response):
    return response.getheader("Content-Encoding", "identity").strip().lower() in {"", "identity"}


class DownloadSource:
    def __init__(self, url, check):
        self.url, self.check = url, check
        self.connection = self.response = None
        self.cursor = self.cache_start = 0
        self.cache = b""

    def open(self):
        self.url, self.connection, self.response = _open(self.url, {}, self.check)
        response = self.response
        if response.status != 200:
            raise ValueError(f"源站未返回文件（HTTP {response.status}），请检查链接是否过期或需要登录。")
        self.mime = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
        if not _identity_encoded(response):
            raise ValueError("源站返回了压缩传输，无法准确核对分块大小。")
        length = response.getheader("Content-Length", "")
        if not length.isascii() or not length.isdecimal() or len(length) > 16:
            raise ValueError("源站没有报告文件大小，无法开始可核对的大文件上传。")
        self.size = int(length)
        if not 0 < self.size <= MAX_FILE_SIZE:
            raise ValueError("源文件为空或超过支持的大小。")
        self.etag = response.getheader("ETag", "")
        if not re.fullmatch(r'"[!#-~]{1,256}"', self.etag):
            self.etag = ""
        self.name = _filename(response, self.url)
        self.cache = _read_exact(response, min(512, self.size), self.check)
        self.cursor = len(self.cache)
        beginning = self.cache.removeprefix(b"\xef\xbb\xbf").lstrip().lower()
        if (self.mime in {"text/html", "application/xhtml+xml"}
                or beginning.startswith((b"<!doctype html", b"<html", b"<head", b"<body"))):
            raise ValueError("链接返回的是网页，不是文件。请复制实际下载直链。")
        if not re.fullmatch(r"[-+.a-z0-9]+/[-+.a-z0-9]+", self.mime):
            self.mime = "application/octet-stream"

    def close(self):
        if self.response is not None:
            self.response.close()
            self.response = None
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def _reconnect(self, offset):
        self.close()
        if not self.etag:
            raise ValueError("源站断开且没有稳定的文件版本标记，无法安全续传。")
        _, self.connection, self.response = _open(self.url, {
            "Range": f"bytes={offset}-", "If-Match": self.etag,
        }, self.check, redirect=False)
        response = self.response
        if (response.status != 206 or response.getheader("ETag") != self.etag
                or response.getheader("Content-Range") != f"bytes {offset}-{self.size - 1}/{self.size}"
                or not _identity_encoded(response)):
            raise ValueError("源站不支持续传，或源文件已经变化；没有拼接不同版本的数据。")

    def getbytes(self, begin, length):
        try:
            return self._getbytes(begin, length)
        except ssl.SSLError:
            self.close()
            raise ValueError("源站 HTTPS 证书验证失败。") from None
        except (OSError, http.client.HTTPException):
            # Never retry a half-consumed source stream as a Drive error.
            self.close()
            raise ValueError("源站重新读取仍失败，未继续上传。") from None

    def _getbytes(self, begin, length):
        self.check()
        if not 0 <= begin < self.size or not 0 < length <= CHUNK:
            raise ValueError("网盘返回了无效的分块位置。")
        end = min(begin + length, self.size)
        if not self.cache_start <= begin <= self.cursor:
            self._reconnect(begin)
            self.cache, self.cache_start, self.cursor = b"", begin, begin
        first = self.cache[begin - self.cache_start:min(end, self.cursor) - self.cache_start]
        remaining = max(0, end - self.cursor)
        if remaining:
            try:
                tail = _read_exact(self.response, remaining, self.check)
            except (OSError, http.client.HTTPException):
                self._reconnect(self.cursor)
                tail = _read_exact(self.response, remaining, self.check)
            self.cache = first + tail
            self.cache_start, self.cursor = begin, end
            return self.cache
        return first


@contextmanager
def open_download(url, check):
    source = DownloadSource(url, check)
    try:
        try:
            source.open()
        except ssl.SSLError:
            raise ValueError("源站 HTTPS 证书验证失败。") from None
        except (OSError, http.client.HTTPException):
            raise ValueError("下载链接读取失败或中断，请检查网络及链接有效期。") from None
        yield source
    finally:
        source.close()


def import_url(service, parent_id, url, check, progress):
    from googleapiclient.http import MediaUpload
    from model.GoogleDriveHelper import is_retryable_upload_error, list_remote_children

    with open_download(url, check) as source:
        check()
        if list_remote_children(service, parent_id, source.name, max_retries=0):
            raise ValueError(f"目标已有同名项目「{source.name}」，未覆盖。")

        class Media(MediaUpload):
            def chunksize(self): return CHUNK
            def mimetype(self): return source.mime
            def size(self): return source.size
            def resumable(self): return True
            def has_stream(self): return False
            def getbytes(self, begin, length): return source.getbytes(begin, length)

        request = service.files().create(
            body={"name": source.name, "parents": [parent_id]}, media_body=Media(),
            fields="id", supportsAllDrives=True)
        receipt, retries, last = None, 0, 0
        while receipt is None:
            check()
            try:
                status, receipt = request.next_chunk()
            except Exception as error:
                if not is_retryable_upload_error(error):
                    raise
                retries += 1
                if retries > 3:
                    raise ValueError("网盘连接多次中断；结果待核对，请先查看目标目录。") from None
                time.sleep(retries)
                continue
            if status:
                current = status.resumable_progress
                if current <= last:
                    retries += 1
                    if retries > 3:
                        raise ValueError("网盘连续未确认上传进度，已停止；请核对目标。")
                else:
                    retries, last = 0, current
                progress(source.name, min(1, last / source.size))
            elif receipt is None:
                raise ValueError("网盘没有返回上传进度，已停止；请核对目标。")
        if not isinstance(receipt, dict) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", str(receipt.get("id", ""))):
            raise ValueError("网盘未确认文件已保存，请先核对目标目录。")
        confirmed = service.files().get(fileId=receipt["id"], supportsAllDrives=True,
                                         fields="id,name,size,parents,trashed").execute()
        if (confirmed.get("id") != receipt["id"] or confirmed.get("name") != source.name
                or str(confirmed.get("size")) != str(source.size) or confirmed.get("trashed") is True
                or parent_id not in (confirmed.get("parents") or [])):
            raise ValueError("网盘未确认文件大小或归档位置，请先核对目标目录。")
        return source.name

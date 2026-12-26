"""Test the URL importer with in-memory source and Drive transports."""

import io
import json
import socket
import threading
import unittest
from unittest.mock import Mock, patch

from googleapiclient.http import HttpRequest
from httplib2 import Response

from model import DirectLinkUpload as direct
from model.BackgroundTasks import TaskRunContext
from model.TaskDeliveryBackground import run_quick_upload


URL = "https://files.example.com/archive.zip?signature=synthetic"
MODEL = "model.DirectLinkUpload"
UI = "app_plugins.builtin.task_delivery_quick_upload"


class Source(io.BytesIO):
    def __init__(self, data, *, headers=None, status=200, total=None):
        super().__init__(data)
        self.status = status
        self.headers = {
            "Content-Length": str(len(data) if total is None else total),
            "Content-Type": "application/zip",
            "ETag": '"stable-1"',
            **(headers or {}),
        }

    def getheader(self, name, default=None):
        return self.headers.get(name, default)


class DirectLinkTests(unittest.TestCase):
    def test_only_public_https_addresses_are_allowed(self):
        for url in ("http://example.com/a.zip", "https://user@example.com/a.zip",
                    "https://example.com:8443/file", "https://localhost/admin", "file:///C:/secret"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                direct.parse_public_url(url)
        for ip in ("127.0.0.1", "10.1.2.3", "169.254.169.254", "::1", "::ffff:127.0.0.1"):
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            with (self.subTest(ip=ip), patch.object(socket, "getaddrinfo", return_value=[
                    (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443))
            ]), self.assertRaisesRegex(ValueError, "非公网")):
                direct._public_addresses("files.example.com")

    def test_source_interrupt_resumes_from_verified_offset_and_reuses_buffer(self):
        original = b"0123456789" * 120
        connection = Mock()
        initial = Source(original[:600], total=len(original))
        resumed = Source(original[512:], status=206,
                         headers={"Content-Range": f"bytes 512-{len(original)-1}/{len(original)}"})
        with patch(MODEL + "._open", side_effect=[(URL, connection, initial), (URL, connection, resumed)]) as opening:
            with direct.open_download(URL, lambda: None) as source:
                self.assertEqual(source.getbytes(0, 900), original[:900])
                self.assertEqual(source.getbytes(400, 800), original[400:])
                self.assertEqual(opening.call_count, 2)
                self.assertEqual(opening.call_args.args[1], {"Range": "bytes=512-", "If-Match": '"stable-1"'})
                self.assertFalse(opening.call_args.kwargs["redirect"])
        self.assertTrue(initial.closed)
        self.assertTrue(resumed.closed)

    def test_wrong_range_or_new_source_version_aborts(self):
        with patch(MODEL + "._open", side_effect=[
            (URL, Mock(), Source(b"x" * 600, total=999)),
            (URL, Mock(), Source(b"y" * 487, status=206, headers={
                "ETag": '"replaced"', "Content-Range": "bytes 512-998/999",
            })),
        ]):
            with direct.open_download(URL, lambda: None) as source, self.assertRaisesRegex(ValueError, "源文件已经变化"):
                source.getbytes(0, 999)

    def test_html_even_with_a_zip_filename_is_not_uploaded(self):
        fake = Mock()
        with patch(MODEL + "._open", return_value=(URL, Mock(), Source(b"<!doctype html>sign in"))):
            with self.assertRaisesRegex(ValueError, "网页"):
                direct.import_url(fake, "destination", URL, lambda: None, lambda *_: None)
        fake.files.assert_not_called()

    def test_sdk_upload_is_chunked_and_confirms_destination(self):
        chunk = 256 * 1024
        data = bytes(range(256)) * 1200
        upload_uri = "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable"
        transport = Mock()
        received = bytearray()

        def exchange(uri, method, body=None, headers=None, **_options):
            if method == "POST":
                return Response({"status": "200", "location": upload_uri + "&session=test"}), b""
            self.assertEqual(method, "PUT")
            self.assertLessEqual(len(body), chunk)
            begin = len(received)
            received.extend(body)
            self.assertEqual(headers["Content-Range"], f"bytes {begin}-{len(received)-1}/{len(data)}")
            if len(received) < len(data):
                return Response({"status": "308", "range": f"bytes=0-{len(received)-1}"}), b""
            return Response({"status": "200"}), b'{"id":"new-file"}'

        transport.request.side_effect = exchange
        service = Mock()
        files = service.files.return_value
        files.create.side_effect = lambda **kw: HttpRequest(
            transport, lambda _resp, data: json.loads(data), upload_uri,
            method="POST", body=b"{}", resumable=kw["media_body"])
        files.get.return_value.execute.return_value = {
            "id": "new-file", "name": "archive.zip", "parents": ["destination"], "size": str(len(data)),
        }
        progress = Mock()
        with (patch(MODEL + ".CHUNK", chunk),
              patch(MODEL + "._open", return_value=(URL, Mock(), Source(data))),
              patch("model.GoogleDriveHelper.list_remote_children", return_value=[])):
            self.assertEqual(direct.import_url(service, "destination", URL, lambda: None, progress), "archive.zip")
        self.assertEqual(received, data)
        self.assertEqual(transport.request.call_count, 3)
        self.assertGreater(progress.call_args.args[1], .8)
        self.assertEqual(files.get.call_args.kwargs["fileId"], "new-file")

    def test_network_only_job_never_allocates_a_local_snapshot(self):
        context = TaskRunContext(threading.Event(), lambda *_: None, lambda *_: None)
        with (patch(UI + ".load_drive_service", return_value=object()),
              patch(UI + ".get_or_create_remote_folder", side_effect=["date", "slot", "target"]),
              patch(UI + ".import_url", return_value="archive.zip") as importer,
              patch("model.TaskDeliveryBackground.upload_work_directory", side_effect=AssertionError("local write"))):
            result = run_quick_upload({"sources": [{"download_url": URL}], "name": "归档",
                                       "parent_folder": "destination", "batch_date": "2026-12-18",
                                       "batch_slot": "02"}, context)
        self.assertEqual(result["url_imported"], 1)
        self.assertEqual(result["batch"], "1218/02")
        self.assertEqual(importer.call_args.args[1:3], ("target", URL))

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from app_plugins.builtin.packet_video import client, gpu, jobs, workflow
from app_plugins.builtin.packet_video import idle_release
from app_plugins.builtin.packet_video.plugin import PacketVideoPlugin
from model.AppDataStorage import ApplicationStorage
from model.SensitiveData import redact_sensitive_text
from qt_compat import QtWidgets


GRAPH = {
    "12": {"class_type": "LoadImage", "inputs": {"image": "old.png"}},
    "13:10": {"class_type": "PrimitiveStringMultiline", "_meta": {"title": "Positive prompt"}, "inputs": {"value": ""}},
    "13:11": {"class_type": "CLIPTextEncode", "_meta": {"title": "Negative prompt"}, "inputs": {"text": ""}},
    "18": {"class_type": "SaveVideo", "inputs": {"video": ["40", 0]}},
    "20": {"class_type": "LTXVEmptyLatentVideo", "inputs": {"width": 576, "height": 1024, "length": 145}},
}
FIELDS = {kind: workflow.suggested(GRAPH, kind) for kind in workflow.SPECS | {"output": None}}
STATUS = {"completed": True, "status_str": "success"}


class FakeContext:
    def __init__(self):
        self.events = []

    def check_canceled(self):
        pass

    def is_canceled(self):
        return False

    def report(self, message, percent=None):
        self.events.append((message, percent))


def history():
    return {"status": STATUS, "outputs": {
        "18": {"images": [{"type": "output", "subfolder": "clips", "filename": "generated.mp4"}]},
        "99": {"videos": [{"type": "output", "subfolder": "", "filename": "other.mp4"}]},
    }}


class WorkflowTests(unittest.TestCase):
    def test_positive_prompt_and_image_bound_without_mutating_template(self):
        graph = workflow.bind(GRAPH, FIELDS, {"image": "uploaded.png", "text": "Waterfall", "frames": 145})
        self.assertEqual(graph["12"]["inputs"]["image"], "uploaded.png")
        self.assertEqual(graph["13:10"]["inputs"]["value"], "Waterfall")
        self.assertEqual(graph["13:11"]["inputs"]["text"], "")
        self.assertEqual(GRAPH["12"]["inputs"]["image"], "old.png")
        with self.assertRaises(ValueError):
            workflow.bind(GRAPH, {**FIELDS, "output": "99"}, {})

    def test_canvas_format_fails_with_api_export_instruction(self):
        with tempfile.TemporaryDirectory() as base:
            path = Path(base) / "workflow.json"
            path.write_text(json.dumps({"nodes": [{"id": 1}]}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "导出（API）"):
                workflow.read_graph(path)
            path.write_text(json.dumps(GRAPH), encoding="utf-8")
            self.assertEqual(workflow.read_graph(path), GRAPH)

    def test_embedded_credential_is_not_saved_or_treated_as_clipboard_text(self):
        sample = "pk_" + "live_" + "simulated_only_do_not_use"
        self.assertEqual(redact_sensitive_text(sample), "[REDACTED]")
        with tempfile.TemporaryDirectory() as base:
            path = Path(base) / "trusted.json"
            doc = {**GRAPH, "9": {"class_type": "CustomNode", "inputs": {"url": sample}}}
            path.write_text(json.dumps(doc), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "疑似凭据"):
                workflow.read_graph(path)

    def test_strict_ssh_and_no_public_bind_or_shell_arguments(self):
        with tempfile.TemporaryDirectory() as base:
            private = Path(base) / "key"
            private.touch()
            profile = {"host": "host.example.com", "user": "ubuntu", "identity": str(private),
                       "ssh_port": 30122, "comfy_port": 8188}
            args = client.ssh_arguments(profile, 50123)
            self.assertIn("StrictHostKeyChecking=yes", args)
            self.assertIn("ForwardAgent=no", args)
            self.assertIn("127.0.0.1:50123:127.0.0.1:8188", args)
            self.assertEqual(args[-2:], ["--", "host.example.com"])
            for host in ("-oProxyCommand=test", "https://example.com", "host x"):
                with self.assertRaises(ValueError):
                    client.ssh_arguments({**profile, "host": host}, 50123)

    def test_wrong_or_extra_mp4_does_not_download(self):
        data = history()
        self.assertEqual(client.output_item(data, "18")["filename"], "generated.mp4")
        data["outputs"]["18"]["images"].append({"filename": "another.mp4", "type": "output"})
        with self.assertRaisesRegex(client.ComfyError, "唯一"):
            client.output_item(data, "18")
        data["outputs"]["18"]["images"] = [{"filename": "this.mp4", "subfolder": "../", "type": "output"}]
        with self.assertRaises(client.ComfyError):
            client.output_item(data, "18")


class GpuTests(unittest.TestCase):
    def test_read_only_refresh_and_terminal_request_rest_contract(self):
        key = "pk_" + "live_" + "sample_that_is_not_real"
        config = {"products": [{"name": "RTX 5090", "vramGb": 32, "pricePerHourCents": 36, "totalAvailableGpus": 0}]}
        inst = {"instances": [{"id": 184, "name": "test", "status": "running", "gpu": {"model": "RTX 5090"}}]}
        with patch.object(gpu, "_request", side_effect=[config, inst, {"connection": {
                "ssh_command": "ssh -p 30122 ubuntu@node.example", "password": "not-for-ui"}}, {}]) as request:
            status = gpu.management_job("refresh", key, {}, FakeContext())
            self.assertEqual(status["offers"][0], {"name": "RTX 5090", "vram": 32, "cents": 36, "stock": 0})
            self.assertEqual(status["instances"][0]["id"], "184")
            self.assertEqual(gpu.management_job("ssh", key, {"id": 184}, FakeContext()),
                             {"ssh": {"host": "node.example", "user": "ubuntu", "port": 30122}})
            self.assertEqual(gpu.management_job("terminate", key, {"id": "184"}, FakeContext()), {"requested": "184"})
            request.assert_called_with(key, "/instances/184", method="DELETE")
            with self.assertRaises(ValueError):
                gpu.management_job("terminate", key, {"id": "../x"}, FakeContext())
            self.assertEqual(request.call_count, 4)

    def test_ssh_response_is_parsed_not_executed(self):
        self.assertEqual(gpu.parse_ssh("ssh ubuntu@node.example -p 30122")["port"], 30122)
        self.assertEqual(gpu.parse_ssh("ssh ubuntu@node.example")["port"], 22)
        with self.assertRaises(RuntimeError):
            gpu.parse_ssh("ssh ubuntu@node.example -p 30122 ; unexpected")


class IdleReleaseTests(unittest.TestCase):
    def setUp(self):
        self.profile = {"host": "pod.example", "user": "ubuntu", "ssh_port": 30125}
        self.payload = {"id": "107", "profile": self.profile}
        self.ssh = {"host": "pod.example", "user": "ubuntu", "port": 30125}
        self.running = {"instance": {"id": "107", "status": "running"}}
        self.empty = {"queue_running": [], "queue_pending": []}
        self.receipt = Mock()
        self.receipt.exists.return_value = False
        self.service = Mock()
        self.service.read_json.return_value = self.empty
        @contextmanager
        def tunnel(_profile, _ctx):
            yield self.service, {}
        self.enterContext(patch.object(idle_release, "tunnel", tunnel))
        self.enterContext(patch.object(idle_release.time, "sleep"))
        self.manage = self.enterContext(patch.object(idle_release, "management_job"))

    def run_release(self):
        return idle_release.release_if_idle("simulated", self.payload, FakeContext(), self.receipt)

    def test_pending_receipt_prevents_release_and_countdown_starts_after_work(self):
        timer = idle_release.IdleRelease("107", self.profile, 10)
        self.assertEqual(timer.remaining(blocked=False, now=0), 10)
        self.assertEqual(timer.remaining(blocked=False, now=9), 1)
        self.assertIsNone(timer.remaining(blocked=True, now=12))
        self.assertEqual(timer.remaining(blocked=False, now=20), 10)
        self.assertEqual(timer.remaining(blocked=False, now=31), 0)
        self.receipt.exists.return_value = True
        self.assertIn("held", self.run_release())
        self.manage.assert_not_called()

    def test_busy_or_unknown_queue_or_changed_endpoint_never_terminates(self):
        self.manage.side_effect = [self.running, {"ssh": self.ssh}]
        self.service.read_json.side_effect = [self.empty, {"queue_running": [["different job"]], "queue_pending": []}]
        self.assertIn("held", self.run_release())
        self.assertEqual([c.args[0] for c in self.manage.call_args_list], ["inspect", "ssh"])
        self.manage.side_effect = [self.running, {"ssh": {**self.ssh, "port": 30124}}]
        with self.assertRaisesRegex(RuntimeError, "SSH 地址"):
            self.run_release()
        self.manage.side_effect = [self.running, {"ssh": self.ssh}]
        self.service.read_json.side_effect = None
        self.service.read_json.return_value = {}
        with self.assertRaisesRegex(RuntimeError, "队列状态"):
            self.run_release()
        self.assertNotIn("terminate", [c.args[0] for c in self.manage.call_args_list])

    def test_single_terminate_only_after_both_checks_and_distinguishes_acceptance(self):
        pending = {"instance": {"id": "107", "status": "terminating"}}
        self.manage.side_effect = [self.running, {"ssh": self.ssh}, {"requested": "107"}, pending, pending, pending]
        self.assertEqual(self.run_release(), {"requested": "107"})
        self.assertEqual([c.args[0] for c in self.manage.call_args_list],
                         ["inspect", "ssh", "terminate", "inspect", "inspect", "inspect"])
        self.assertEqual(self.service.read_json.call_count, 2)
        self.manage.side_effect = [self.running, {"ssh": self.ssh}, {"requested": "107"},
                                   {"instance": {"id": "107", "status": "terminated"}}]
        self.assertEqual(self.run_release(), {"released": "107"})

    def test_stopped_is_not_mistaken_for_released(self):
        self.manage.return_value = {"instance": {"id": "107", "status": "stopped"}}
        with self.assertRaisesRegex(RuntimeError, "不是运行中"):
            self.run_release()
        self.assertEqual([c.args[0] for c in self.manage.call_args_list], ["inspect"])


class JobIntegrationTests(unittest.TestCase):
    def test_disconnected_submission_can_be_collected_without_second_post(self):
        calls, state = [], {}
        ffmpeg, _ = jobs.resolve_tools()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            media = root / "fixture.mp4"
            subprocess.run([ffmpeg, "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=red:s=64x128:r=24",
                            "-f", "lavfi", "-i", "sine=frequency=440", "-t", "6", "-c:v", "libx264",
                            "-c:a", "aac", str(media)], check=True, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            encoded = media.read_bytes()

            class Server(BaseHTTPRequestHandler):
                def log_message(self, *_args):
                    pass

                def reply(self, value):
                    body = value if isinstance(value, bytes) else json.dumps(value).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_POST(self):
                    calls.append(("POST", self.path))
                    raw = self.rfile.read(int(self.headers["Content-Length"]))
                    if self.path == "/upload/image":
                        name = raw.split(b'filename="')[1].split(b'"')[0].decode()
                        self.reply({"name": name, "subfolder": "", "type": "input"})
                    elif self.path == "/prompt":
                        state.update(json.loads(raw))
                        # Simulates a commit at the remote end immediately before the link drops.
                        self.close_connection = True

                def do_GET(self):
                    url = urlsplit(self.path)
                    calls.append(("GET", url.path))
                    if url.path == "/history/" + state["prompt_id"]:
                        self.reply({state["prompt_id"]: history()})
                    elif url.path == "/view":
                        state["requested"] = parse_qs(url.query)
                        self.reply(encoded)
                    else:
                        self.send_error(404)

            server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            @contextmanager
            def fake_tunnel(_profile, _context):
                yield client.ComfyClient(server.server_port), {}
            try:
                image = root / "sample.png"
                image.write_bytes(b"mock server accepts this fixture")
                receipt = ApplicationStorage(root / "data").for_plugin("packet_video").file("pending.json")
                payload = {"profile": {}, "image": str(image), "graph": GRAPH, "fields": FIELDS, "seconds": 6,
                           "directory": str(root), "values": {"text": "Waterfall"}}
                context = FakeContext()
                with patch.object(jobs, "tunnel", fake_tunnel):
                    with self.assertRaises(client.ConnectionLost):
                        jobs.run_job(payload, context, receipt)
                    self.assertEqual(receipt.read_json()["id"], state["prompt_id"])
                    result = jobs.run_job({"receipt": receipt.read_json()}, context, receipt)
                self.assertEqual(calls.count(("POST", "/prompt")), 1)
                self.assertEqual(state["requested"]["filename"], ["generated.mp4"])
                video, graph = map(Path, result["paths"])
                self.assertEqual(video.read_bytes(), encoded)
                self.assertEqual(json.loads(graph.read_text(encoding="utf-8"))["13:10"]["inputs"]["value"], "Waterfall")
                self.assertFalse(receipt.exists())
                self.assertTrue(any("音轨" in stage for stage, _ in context.events))
            finally:
                server.shutdown()
                server.server_close()
                worker.join(2)

    def test_wait_does_not_treat_another_prompt_as_ours(self):
        service = Mock()
        service.read_json.side_effect = [{}, {"queue_pending": [[1, str(uuid4())]]}] * 6
        with self.assertRaisesRegex(client.ComfyError, "未找到"):
            jobs._wait(service, str(uuid4()), FakeContext(), interval=0)


class PacketDialogTests(unittest.TestCase):
    def test_tools_entry_opens_both_pages_and_restore_uses_local_receipt(self):
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        with tempfile.TemporaryDirectory() as temp:
            plugin = PacketVideoPlugin()
            context = SimpleNamespace(storage=ApplicationStorage(temp).for_plugin("packet_video"),
                                      register_command=Mock(), parent_widget=None)
            plugin.register(context)
            dialog = context.register_command.call_args.args[0].callback(())
            self.assertEqual(dialog.windowTitle(), "Packet.ai 云端视频")
            self.assertFalse(dialog.resume.isEnabled())
            self.assertEqual(dialog.seconds.value(), 6)
            graph = Path(temp) / "graph.json"
            graph.write_text(json.dumps(GRAPH), encoding="utf-8")
            dialog.workflow.setText(str(graph))
            self.assertEqual(dialog.mapping["image"].currentData(), ("12", "image"))
            plugin.receipt.write_json({"id": str(uuid4())})
            dialog.refresh()
            self.assertFalse(dialog.generate.isEnabled())
            self.assertTrue(dialog.resume.isEnabled())
            self.assertTrue(plugin.stop())
            app.processEvents()

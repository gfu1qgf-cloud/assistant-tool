import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import shutil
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
from app_plugins.builtin.packet_video import launch
from app_plugins.builtin.packet_video import deploy, ltx_models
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


class PacketModelSetupTests(unittest.TestCase):
    token = "hf_" + "sample_for_model_tests"
    key = "pk_" + "live_" + "sample_for_model_tests"

    def profile(self):
        return {"host": "verified.example", "user": "ubuntu", "ssh_port": 2323, "comfy_port": 8188,
                "identity": str(Path.home() / ".ssh" / "packet-video" / ("assistant-5090-" + "9" * 20))}

    def test_hf_open_checks_five_files_without_following_redirect_or_leaking_token(self):
        expected = "https://us.aws.cdn.hf.co/object"
        asset = (302, expected, "740000000", '"' + "a" * 64 + '"', ltx_models.REVISION)
        with patch.object(ltx_models, "_file_head", return_value=asset) as head:
            self.assertTrue(ltx_models.verify_access(self.token, FakeContext())["model_ready"])
            self.assertEqual([call.args[1] for call in head.call_args_list], list(ltx_models.FILES))
        url = "https://huggingface.co/login?next=" + self.token
        with patch.object(ltx_models, "_file_head", return_value=(302, url, "0", None, None)):
            with self.assertRaisesRegex(ltx_models.ModelAccessError, "HTTP 302") as error:
                ltx_models.verify_access(self.token, FakeContext())
            self.assertNotIn(self.token, str(error.exception))
            self.assertNotIn(url, str(error.exception))

    def test_token_stays_at_hub_and_redirect_uses_linked_size(self):
        headers = {"Location": "https://new-region.cdn.hf.co/signed", "Content-Length": "0",
                   "X-Linked-Size": "740000000", "X-Linked-Etag": '"' + "b" * 64 + '"',
                   "X-Repo-Commit": ltx_models.REVISION}
        response = SimpleNamespace(status=302, getheader=headers.get)

        @contextmanager
        def get_response():
            yield response

        connection = Mock()
        connection.getresponse.side_effect = get_response
        with patch.object(ltx_models, "HTTPSConnection", return_value=connection) as connect:
            self.assertTrue(ltx_models.verify_access(self.token, FakeContext())["model_ready"])
        self.assertEqual(connection.request.call_count, 5)
        for call in connect.call_args_list:
            self.assertEqual(call.args, ("huggingface.co",))
        for call in connection.request.call_args_list:
            self.assertEqual(call.args[0], "HEAD")
            self.assertTrue(call.args[1].startswith(f"/{ltx_models.MODEL}/resolve/{ltx_models.REVISION}/"))
            self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer " + self.token)
        headers["X-Repo-Commit"] = "0" * 40
        with patch.object(ltx_models, "HTTPSConnection", return_value=connection):
            with self.assertRaises(ltx_models.ModelAccessError):
                ltx_models.verify_access(self.token, FakeContext())

    def test_deploy_refuses_mismatched_instance_before_loading_token_remotely(self):
        with patch.object(deploy, "ssh_deployment_arguments", return_value=["ssh"]), \
                patch.object(deploy.shutil, "which", return_value="ssh"), \
                patch.object(deploy, "management_job", return_value={"ssh": {
                    "host": "different.example", "port": 2323, "user": "ubuntu"}}), \
                patch.object(deploy.subprocess, "Popen") as process, \
                patch.object(deploy, "verify_access") as verify:
            with self.assertRaisesRegex(client.ComfyError, "不一致"):
                deploy.deploy_environment(self.key, "100", self.profile(), self.token, FakeContext())
        process.assert_not_called()
        verify.assert_not_called()

    def test_same_dedicated_key_reuses_explicitly_verified_host_file(self):
        with tempfile.TemporaryDirectory() as home, patch.object(client.Path, "home", return_value=Path(home)):
            profile = self.profile()
            key = Path(profile["identity"])
            key.parent.mkdir(parents=True)
            key.touch()
            pin = key.with_suffix(".known_hosts")
            pin.touch()
            for args in (client.ssh_arguments(profile, 29999), client.ssh_deployment_arguments(profile)):
                self.assertIn(f'UserKnownHostsFile="{pin}"', args)
                self.assertIn("StrictHostKeyChecking=yes", args)
                self.assertIn("GlobalKnownHostsFile=none", args)

    def test_deploy_uses_token_only_as_ssh_input_and_local_comfy_port(self):
        class Stream(io.BytesIO):
            def close(self):
                pass

        proc = Mock(stdin=Stream(), stdout=io.BytesIO(b"LTX_ENV\nLTX_MODELS\nLTX_READY\n"))
        proc.poll.return_value = proc.wait.return_value = 0
        with patch.object(deploy, "ssh_deployment_arguments", return_value=["-T", "host"]), \
                patch.object(deploy.shutil, "which", return_value="ssh"), \
                patch.object(deploy, "check_target"), patch.object(deploy, "verify_access"), \
                patch.object(deploy.subprocess, "Popen", return_value=proc) as process:
            self.assertTrue(deploy.deploy_environment(self.key, "100", self.profile(), self.token,
                                                       FakeContext())["model_deployed"])
        self.assertNotIn(self.token, str(process.call_args))
        written = proc.stdin.getvalue().decode("ascii")
        first, recipe = written.split("\n", 1)
        self.assertEqual(first, self.token)
        self.assertNotIn(self.token, recipe)
        self.assertIn("--listen 127.0.0.1", recipe)
        self.assertIn("HF_ENDPOINT=https://huggingface.co", recipe)
        self.assertTrue(all(name in recipe for name in ltx_models.FILES))

class GpuTests(unittest.TestCase):
    def test_read_only_refresh_and_terminal_request_rest_contract(self):
        key = "pk_" + "live_" + "sample_that_is_not_real"
        config = {"products": [], "regions": [], "sshKeys": []}
        inst = {"instances": [{"id": "184", "name": "test", "state": "running", "product_id": "prod_rtx5090"}]}
        with patch.object(gpu, "_request", side_effect=[inst, config, {
                "ip": "node.example", "port": 30122, "username": "ubuntu", "password": "not-for-ui"}, {}]) as request:
            status = gpu.management_job("refresh", key, {}, FakeContext())
            self.assertEqual(status["offers"], [])
            self.assertEqual(status["instances"][0]["id"], "184")
            self.assertEqual(status["instances"][0]["status"], "running")
            self.assertEqual(gpu.management_job("ssh", key, {"id": 184}, FakeContext()),
                             {"ssh": {"host": "node.example", "user": "ubuntu", "port": 30122}})
            self.assertEqual(gpu.management_job("terminate", key, {"id": "184"}, FakeContext()), {"requested": "184"})
            request.assert_called_with(key, "/instances/184", method="DELETE")
            with self.assertRaises(ValueError):
                gpu.management_job("terminate", key, {"id": "../x"}, FakeContext())
            self.assertEqual(request.call_count, 4)

    def test_retired_offer_does_not_disable_running_instance_list(self):
        key = LaunchTests.fake_key
        listed = {"instances": [{"id": "184", "name": "one", "state": "running", "product_id": "prod_rtx5090"}]}
        with patch.object(gpu, "_request", side_effect=[listed, RuntimeError("retired 410")]):
            result = gpu.management_job("refresh", key, {}, FakeContext())
        self.assertEqual(result["instances"][0]["id"], "184")
        self.assertEqual(result["quote_error"], "retired 410")
        self.assertFalse(result["quotes"])

    def test_wire_get_post_and_empty_accepted_delete(self):
        mock = Mock()
        @contextmanager
        def response(status, data):
            yield SimpleNamespace(status=status, read=lambda _: data)
        mock.getresponse.side_effect = [response(201, b'{"id":"pod_33"}'), response(202, b""), response(410, b"{}")]
        with patch.object(gpu, "HTTPSConnection", return_value=mock):
            value = gpu._request(LaunchTests.fake_key, "/instances", method="POST", payload={"product_id": "p"},
                                 idempotency_key="test-id")
            self.assertEqual(value["id"], "pod_33")
            self.assertEqual(mock.request.call_args.args[:2], ("POST", "/api/v2/instances"))
            self.assertEqual(mock.request.call_args.kwargs["headers"]["Idempotency-Key"], "test-id")
            self.assertEqual(gpu._request(LaunchTests.fake_key, "/instances/pod_33", method="DELETE"), {})
            with self.assertRaisesRegex(RuntimeError, "刷新无效"):
                gpu._request(LaunchTests.fake_key, "/instances/launch-options")

    def test_ssh_response_is_parsed_not_executed(self):
        self.assertEqual(gpu.parse_ssh("ssh ubuntu@node.example -p 30122")["port"], 30122)
        self.assertEqual(gpu.parse_ssh("ssh ubuntu@node.example")["port"], 22)
        with self.assertRaises(RuntimeError):
            gpu.parse_ssh("ssh ubuntu@node.example -p 30122 ; unexpected")


class LaunchTests(unittest.TestCase):
    fake_key = "pk_" + "live_" + "sample_for_launch_tests"
    model_token = "hf_" + "sample_for_launch_tests"

    def setUp(self):
        # Observed Packet naming and nullable availability; only IDs are synthetic.
        product = {"id": "prod_rtx5090", "name": "1 x NVIDIA RTX 5090 Dynamic", "gpuFamily": "nl2_dcent_5090_32g",
                   "vramGb": 32, "pricePerHourCents": 29,
                   "minimumCents": 15, "billingType": "hourly", "serviceId": "svc5090", "gpuCount": 1,
                   "available": None, "preorder": False}
        self.raw = {
            "products": [
                product,
                {**product, "id": "monthly", "billingType": "monthly"},
                {**product, "id": "double", "name": "2 x NVIDIA RTX 5090 Dynamic", "vramGb": 64, "gpuCount": 2},
                {**product, "id": "mobile", "name": "RTX 5090 Laptop"},
                {**product, "name": "RTX 4090", "id": "other"},
            ],
            "regions": [{"id": 43, "name": "Netherlands"}, {"id": 44, "name": "Netherlands2"}], "sshKeys": [],
        }
        self.stock = {"compatibleServiceIds": ["svc5090"], "freeSlots": {"svc5090": {"43": 2, "44": 0}},
                      "checkFailed": False}
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.journal = ApplicationStorage(directory).for_plugin("packet_video").file("launch-pending.json")
        self.identity = str(Path(directory) / "private-mock")
        blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))
        self.public = "ssh-ed25519 " + base64.b64encode(blob).decode() + " disposable-comment"
        _, self.quotes = launch.inventory_5090(self.fake_key, Mock(side_effect=[self.raw, self.stock]))
        self.payload = {"confirmed": True, "quote": self.quotes[0]}
        self.get_key = self.enterContext(patch.object(launch, "_pod_key", return_value=(self.identity, self.public)))
        self.request = self.enterContext(patch.object(launch, "_request"))
        self.preflight = self.enterContext(patch.object(launch, "verify_access", wraps=ltx_models.verify_access))
        self.enterContext(patch.object(ltx_models, "_file_head", return_value=(
            302, "https://us.aws.cdn.hf.co/asset", "740000000", "a" * 64, ltx_models.REVISION)))

    def boot(self, payload=None):
        return launch.boot_5090(self.fake_key, payload or self.payload, FakeContext(), self.journal,
                                model_token=self.model_token)

    def test_gated_weights_or_missing_token_prevent_even_contacting_packet(self):
        with self.assertRaisesRegex(ltx_models.ModelAccessError, "未提交 GPU 开机"):
            launch.boot_5090(self.fake_key, self.payload, FakeContext(), self.journal)
        ltx_models._file_head.side_effect = [
            (302, "https://us.aws.cdn.hf.co/test", "740000000", "a" * 64, ltx_models.REVISION),
            (403, None, None, None, None),
        ]
        with self.assertRaisesRegex(ltx_models.ModelAccessError, "HTTP 403.*未提交 GPU 开机"):
            self.boot()
        self.request.assert_not_called()
        self.get_key.assert_not_called()
        self.assertFalse(self.journal.exists())

    def test_strict_5090_quotes_and_no_launch_without_confirmation(self):
        self.assertEqual([item["region_id"] for item in self.quotes], [43, 44])
        self.assertEqual([item["stock"] for item in self.quotes], [2, 0])
        self.assertEqual({item["product"] for item in self.quotes}, {"prod_rtx5090"})
        self.assertEqual(self.quotes[0]["cents"], 29)
        with self.assertRaisesRegex(ValueError, "未确认"):
            self.boot({**self.payload, "confirmed": False})
        self.request.assert_not_called()
        self.get_key.assert_not_called()

    def test_catalogue_preserved_when_no_region_has_a_verified_stock_count(self):
        stock = {**self.stock, "freeSlots": {"svc5090": {}}}
        with patch.object(gpu, "_request", side_effect=[{"instances": []}, self.raw, stock]):
            data = gpu.management_job("refresh", self.fake_key, {}, FakeContext())
        self.assertFalse(data["quotes"])
        self.assertIn("没有核实", data["quote_status"])
        self.assertEqual(data["offers"][0]["status"], "地区库存未确认")
        self.assertIsNone(data["offers"][0]["stock"])
        self.assertEqual(data["offers"][0]["cents"], 29)
        self.assertIn("不是指定", next(x for x in data["offers"] if x["product"] == "mobile")["status"])

    def test_preorder_and_missing_price_are_diagnostic_not_purchasable(self):
        base = self.raw["products"][0]
        opts = {**self.raw, "products": [{**base, "preorder": True}, {**base, "id": "missing", "pricePerHourCents": None}]}
        request = Mock(side_effect=[{"instances": []}, opts])
        with patch.object(gpu, "_request", request):
            data = gpu.management_job("refresh", self.fake_key, {}, FakeContext())
        self.assertFalse(data["quotes"])
        self.assertEqual(request.call_count, 2)
        self.assertEqual([x["status"] for x in data["offers"]], ["仅预购，未开放按需", "缺少实时价或商品标识"])

    def test_failed_availability_keeps_catalogue_for_inspection(self):
        with patch.object(gpu, "_request", side_effect=[{"instances": []}, self.raw, RuntimeError("mock 502")]):
            data = gpu.management_job("refresh", self.fake_key, {}, FakeContext())
        self.assertEqual(data["quote_error"], "mock 502")
        self.assertFalse(data["quotes"])
        self.assertEqual(data["offers"][0]["cents"], 29)

    def test_cannot_launch_if_account_keys_exist_or_stock_check_is_incomplete(self):
        self.raw["sshKeys"] = [{"id": "existing"}]
        self.request.side_effect = [{"instances": []}, self.raw, self.stock]
        with self.assertRaisesRegex(RuntimeError, "SSH 公钥列表"):
            self.boot()
        self.raw["sshKeys"] = []
        self.request.side_effect = [{"instances": []}, self.raw, {**self.stock, "checkFailed": True}]
        with self.assertRaisesRegex(RuntimeError, "库存检查不完整"):
            self.boot()
        self.assertTrue(all(not x.kwargs for x in self.request.call_args_list))

    def test_price_change_or_missing_stock_never_posts(self):
        self.raw["products"][0]["pricePerHourCents"] = 55
        self.request.side_effect = [{"instances": []}, self.raw, self.stock]
        with self.assertRaisesRegex(RuntimeError, "费率已变化"):
            self.boot()
        self.assertEqual([call.args[1] for call in self.request.call_args_list],
                         ["/instances", "/instances/launch-options", "/instances/category-check?serviceId=svc5090"])
        self.assertFalse(self.journal.exists())
        self.get_key.assert_not_called()

    def test_launch_one_paid_request_without_private_key_or_alternate_card(self):
        self.request.side_effect = [{"instances": []}, self.raw, self.stock, {"id": "405"}]
        result = self.boot()["booted"]
        self.assertEqual(result["id"], "405")
        self.assertEqual(self.journal.read_json(), result)
        payload = self.request.call_args.kwargs["payload"]
        self.assertEqual(self.request.call_args.kwargs["method"], "POST")
        self.assertEqual(payload, {"region_id": 43, "product_id": "prod_rtx5090", "name": result["name"],
                                   "ssh_key_ids": [], "shared_volume_ids": []})
        self.assertEqual(self.request.call_args.kwargs["idempotency_key"], result["idempotency_key"])
        self.assertNotIn(self.identity, str(payload))
        self.assertNotIn(self.fake_key, str(payload))
        self.assertNotIn(self.model_token, str(payload))
        with self.assertRaisesRegex(RuntimeError, "上一笔"):
            self.boot()
        self.assertEqual(self.request.call_count, 4)

    def test_lost_post_reply_retains_request_and_reconciles_by_name(self):
        self.request.side_effect = [{"instances": []}, self.raw, self.stock, RuntimeError("simulated timeout")]
        with self.assertRaisesRegex(RuntimeError, "timeout"):
            self.boot()
        saved = self.journal.read_json()
        self.assertIsNone(saved["id"])
        self.assertEqual(launch.reconcile([{"request_name": saved["name"], "id": "223"}], saved)["id"], "223")
        self.assertIsNone(launch.reconcile([{"request_name": "unrelated", "id": "223"}], saved))
        with self.assertRaisesRegex(RuntimeError, "上一笔"):
            self.boot()
        self.assertEqual(self.request.call_count, 4)

    def test_definite_provider_rejection_allows_a_new_confirmation(self):
        self.request.side_effect = [{"instances": []}, self.raw, self.stock, gpu.PacketRejected("simulated 402")]
        with self.assertRaises(gpu.PacketRejected):
            self.boot()
        self.assertFalse(self.journal.exists())

    def test_parallel_launch_cannot_overwrite_reserved_receipt_or_submit(self):
        self.request.side_effect = [{"instances": []}, self.raw, self.stock]
        existing = {"id": None, "name": "assistant-5090-" + "b" * 20, "identity": self.identity}
        def overlapping_launch(_name):
            self.journal.write_json(existing)
            return self.identity, self.public
        self.get_key.side_effect = overlapping_launch
        with self.assertRaisesRegex(RuntimeError, "另一处"):
            self.boot()
        self.assertEqual(self.journal.read_json(), existing)
        self.assertEqual(self.request.call_count, 3)

    def test_malformed_public_key_refused_and_comments_not_interpolated(self):
        with self.assertRaises(ValueError):
            launch.public_line("ssh-ed25519 not-the-key")
        self.assertNotIn("untrusted comment", launch.public_line(self.public + " untrusted comment"))


class OpenSSHKeyTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ssh-keygen"), "local OpenSSH required")
    def test_real_keygen_creates_two_local_files_and_fixed_bootstrap_accepts_pub(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(launch.Path, "home", return_value=Path(temp)):
            identity, public = launch._pod_key("assistant-5090-test")
            self.assertTrue(Path(identity).is_file())
            self.assertEqual(Path(identity).with_suffix(".pub").read_text(encoding="ascii"), public)
            self.assertIn(public.split()[1], launch.public_line(public))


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
    def test_collect_never_overwrites_when_a_competing_final_appears(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_id = str(uuid4())
            state = {"id": job_id, "directory": directory, "seconds": 6,
                     "output_node": "18", "graph": GRAPH}
            final = root / f"Packet_{job_id}" / "成片.mp4"
            service = Mock()
            service.download.side_effect = lambda item, stream, ctx: stream.write(b"new downloaded file")
            operation = "rename" if jobs.os.name == "nt" else "link"
            publish = getattr(jobs.data_io, operation)
            def compete(source, destination):
                Path(destination).write_bytes(b"other job won the race")
                return publish(source, destination)
            with (patch.object(jobs, "_wait", return_value=history()),
                  patch.object(jobs, "probe", return_value=SimpleNamespace(audio_index=0, width=64, height=128, duration=6)),
                  patch.object(jobs, "run_process"),
                  patch.object(jobs.data_io, operation, side_effect=compete)):
                with self.assertRaisesRegex(client.ComfyError, "未覆盖"):
                    jobs._collect(service, state, FakeContext(), "fixture-ffmpeg", "fixture-ffprobe")
            self.assertEqual(final.read_bytes(), b"other job won the race")
            self.assertFalse(list(final.parent.glob("*.part.mp4")))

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
            self.assertFalse(dialog.gpu.boot.isEnabled())
            dialog.gpu._result({"offers": [], "instances": [], "quotes": [
                {"product": "p", "region_id": 43, "region": "US West", "stock": 1, "cents": 36, "hold": 18},
            ]})
            self.assertFalse(dialog.gpu.boot.isEnabled())
            dialog.gpu.hf_token.setText(PacketModelSetupTests.token)
            self.assertTrue(dialog.gpu.boot.isEnabled())
            self.assertIn("0.36", dialog.gpu.pool.currentText())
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

    def test_instance_list_is_preserved_when_packet_is_unreachable(self):
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        with tempfile.TemporaryDirectory() as temp:
            plugin = PacketVideoPlugin()
            context = SimpleNamespace(storage=ApplicationStorage(temp).for_plugin("packet_video"),
                                      register_command=Mock(), parent_widget=None)
            plugin.register(context)
            dialog = plugin.open()
            panel = dialog.gpu
            panel._result({"offers": [], "instances": [
                {"id": "123", "name": "test", "gpu": "5090", "status": "running"}]})
            panel.instances.selectRow(0)
            self.assertTrue(panel.terminate.isEnabled())  # No HF token is required.
            panel._result({"offers": [], "instances": [], "instance_error": "Packet 查询超时"})
            self.assertEqual(panel.instances.rowCount(), 1)
            self.assertTrue(panel.instances_stale)
            self.assertIn("不代表当前状态", panel.instances.toolTip())
            self.assertFalse(panel.terminate.isEnabled())
            panel._result({"offers": [], "instances": []})
            self.assertEqual(panel.instances.rowCount(), 0)
            self.assertFalse(panel.instances_stale)
            self.assertTrue(plugin.stop())
            app.processEvents()

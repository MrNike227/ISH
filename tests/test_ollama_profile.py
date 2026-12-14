"""Model setup, memory headroom and the real chat and development entry points."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import ollama_profile as profile
from autonomous_build import local_model
from chat_interface import ChatInterfaceMixin
from development_roles import MODEL_ROLES, role_prompt
from model_settings_interface import ModelSettingsMixin
from resource_governor import gpu_stats

URL = "http://localhost:11434"
GPU = ("GTX 1070 Ti", "12", 1024, 8192)
CHAT, CODE, LARGE = "qwen3:8b", "qwen2.5-coder:7b", "qwen3:14b"
QUESTION = [dict(role="user", content="Сравни две архитектуры")]
GIB = 2 ** 30


def machine(available=16):
    return SimpleNamespace(virtual_memory=lambda: SimpleNamespace(total=24 * GIB, available=available * GIB))


def config():
    models = dict(chat=CHAT, code=CODE, deep=LARGE, url=URL)
    return dict(ollama_model=CHAT, ollama_url=URL, ollama_profile=models)


def response(data=None, lines=(), status=200):
    obj = Mock(status=status)
    obj.read.return_value = json.dumps(data).encode()
    obj.readline.side_effect = [json.dumps(line).encode() + b"\n" for line in lines] + [b""]
    return obj


class SetupTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("psutil", machine()), ("gpu_stats", Mock(return_value=GPU))):
            patcher = patch.object(profile, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        space = patch("ollama_profile.check_download")
        space.start()
        self.addCleanup(space.stop)
        local = patch("ollama_profile.offline.active", return_value=False)
        local.start()
        self.addCleanup(local.stop)

    def test_detect_hardware_and_opt_in(self):
        self.assertEqual(profile.detect(False)[0], dict(chat=CHAT, code=CODE, deep=CHAT))
        models, hardware = profile.detect(True)
        self.assertIn("GTX 1070 Ti", hardware)
        self.assertEqual(models["deep"], LARGE)
        self.assertEqual(profile.select_models(16000, 6000, 8)["chat"], "qwen3:4b")
        self.assertEqual(profile.select_models(16000, 0, 8)["code"], "qwen2.5-coder:3b")
        self.assertEqual(profile.select_models(0, 0, 1)["chat"], "qwen2.5:1.5b")
        with self.assertRaises(ValueError):
            profile.select_models(11000, 6000, 8, True)

    @patch("resource_governor.shutil.which", return_value="nvidia-smi")
    @patch("resource_governor.subprocess.run")
    def test_driver_report_and_unavailable_metrics(self, run, which):
        run.return_value.stdout = "GTX 1070 Ti, 12, 1024, 8192\r\n"
        self.assertEqual(gpu_stats(), GPU)
        run.return_value.stdout = "NVIDIA, 15, [N/A], 8192"
        self.assertIsNone(gpu_stats())

    @patch("ollama_profile.http.client.HTTPConnection")
    def test_download_only_missing_then_verify(self, client):
        conn = client.return_value
        conn.getresponse.side_effect = [
            response(dict(models=[dict(name=CHAT)])),
            response(lines=[dict(total=40, completed=20), dict(status="success")]),
            response(lines=[dict(status="success")]),
            response(dict(models=[dict(name=name) for name in (CHAT, CODE, LARGE)])),
        ]
        notices = []
        result = profile.prepare(URL, True, False, lambda: False, notices.append)
        calls = [c.args for c in conn.request.call_args_list]
        self.assertEqual([c[1] for c in calls], ["/api/tags", "/api/pull", "/api/pull", "/api/tags"])
        self.assertEqual([json.loads(c[2])["model"] for c in calls[1:3]], [CODE, LARGE])
        self.assertTrue(any("50%" in line for line in notices))
        self.assertEqual(result["deep"], LARGE)
        self.assertEqual(conn.close.call_count, 4)

    @patch("ollama_profile._pull")
    @patch("ollama_profile.installed")
    def test_offline_can_reuse_installed_models_but_never_pull(self, installed, pull):
        installed.return_value = {CHAT, CODE}
        self.assertEqual(profile.prepare(URL, False, True, lambda: False, Mock())["deep"], CHAT)
        with self.assertRaisesRegex(RuntimeError, "автономный"):
            profile.prepare(URL, True, True, lambda: False, Mock())
        pull.assert_not_called()

    @patch("ollama_profile._pull")
    @patch("ollama_profile.installed", return_value={CHAT})
    def test_unconfirmed_installation_is_rejected(self, installed, pull):
        with self.assertRaisesRegex(RuntimeError, "не подтвердила"):
            profile.prepare(URL, False, False, lambda: False, Mock())

    @patch("ollama_profile.http.client.HTTPConnection")
    def test_cancel_during_stream_does_not_start_second_download(self, client):
        conn = client.return_value
        conn.getresponse.side_effect = [response(dict(models=[])), response(lines=[dict(total=10, completed=1)])]
        stop = threading.Event()
        with self.assertRaises(InterruptedError):
            profile.prepare(URL, True, False, stop.is_set, lambda text: stop.set() if "10%" in text else None)
        self.assertEqual(conn.request.call_count, 2)
        self.assertEqual(conn.close.call_count, 2)

    @patch("ollama_profile.http.client.HTTPConnection")
    def test_errors_and_redirects(self, client):
        for url in ("http://example.org", "http://user@localhost", URL + "/path"):
            with self.assertRaises(ValueError):
                profile.installed(url)
        client.assert_not_called()
        for result in (response(status=302), response(lines=[dict(error="no space")]), response()):
            client.return_value.getresponse.return_value = result
            with self.assertRaises(RuntimeError):
                profile._pull(URL, CHAT, Mock(), Mock())
        self.assertEqual(client.return_value.request.call_count, 3)


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.settings = config()
        self.gpu = Mock(return_value=GPU)
        for name, value in (("psutil", machine()), ("gpu_stats", self.gpu)):
            patcher = patch.object(profile, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_pressure_ram_vram_and_busy_service(self):
        def selected(**extra):
            return profile.chat_settings(dict(self.settings, **extra), QUESTION)["ollama_model"]

        self.assertEqual(selected(), LARGE)
        self.assertEqual(selected(resource_pressure=True), CHAT)
        with patch.object(profile, "psutil", machine(9)):
            self.assertEqual(selected(), CHAT)
        with profile._inference:
            self.assertEqual(selected(), CHAT)
        self.gpu.return_value = ("GTX", "5", 5200, 8192)
        self.assertEqual(selected(), CHAT)
        self.gpu.return_value = ("GTX", "5", 3300, 8192)
        with patch.object(profile, "psutil", machine(13)):
            self.assertEqual(selected(), CHAT)
        self.assertEqual(selected(), LARGE)

    def test_manual_changes_vision_and_remote_do_not_select_profile(self):
        for extra in (dict(ollama_model="custom"), dict(images=["image"]), dict(ollama_url="http://example.org")):
            settings = dict(self.settings, **extra)
            self.assertIs(profile.chat_settings(settings, QUESTION), settings)
        self.settings["ollama_profile"]["deep"] = "custom-cloud"
        self.assertIsNone(profile.active_profile(self.settings))

    @patch("chat_interface.post_json", return_value=dict(message=dict(content="ответ")))
    def test_real_chat_payload_and_route(self, post):
        app = ChatInterfaceMixin()
        for question, pressure, model, think, context in (
            ("Привет", False, CHAT, False, 4096),
            ("Сравни системы", False, LARGE, True, 8192),
            ("Разбери алгоритм", True, CHAT, False, 4096),
        ):
            settings = dict(self.settings, resource_pressure=pressure)
            answer, route = app._run_providers("Только локально", settings, [dict(role="user", content=question)])
            self.assertEqual(answer, "ответ")
            self.assertIn(model, route)
            payload = post.call_args.args[1]
            self.assertEqual(payload["model"], model)
            self.assertIs(payload["think"], think)
            self.assertEqual(payload["options"]["num_ctx"], context)
            self.assertEqual(payload["keep_alive"], 0)
            self.assertEqual(settings["ollama_model"], CHAT)
        self.assertIn("экономия ресурсов", route)

    @patch("chat_interface.post_json")
    def test_no_visible_tokens_after_reasoning_retries_without_thinking(self, post):
        post.side_effect = [dict(message=dict(content=""), done_reason="length"),
                            dict(message=dict(content="ответ"), done_reason="stop")]
        answer, _ = ChatInterfaceMixin()._run_providers("Только локально", self.settings, QUESTION)
        self.assertEqual(answer, "ответ")
        self.assertEqual([call.args[1]["think"] for call in post.call_args_list], [True, False])

    def test_online_and_manual_chat_unchanged(self):
        app = ChatInterfaceMixin()
        app._call_online = Mock(return_value="OK")
        app._run_providers("Только онлайн", self.settings, QUESTION)
        app._call_online.assert_called_once_with(self.settings, QUESTION)
        with patch("chat_interface.post_json", return_value=dict(message=dict(content="OK"))) as post:
            app._run_providers("Только локально", dict(self.settings, ollama_profile=None), QUESTION)
            payload = post.call_args.args[1]
            self.assertNotIn("think", payload)
            self.assertEqual(payload["keep_alive"], "2m")
        self.gpu.assert_not_called()

    def test_roles_and_manual_override(self):
        for role in MODEL_ROLES:
            messages = [dict(role="system", content=role_prompt(role, "работа"))]
            expected = CODE if role in ("coder", "tester") else CHAT
            self.assertEqual(profile.role_local_name(self.settings, messages), expected)
            self.settings[f"developer_{role}_model"] = "manual"
            self.assertEqual(profile.role_local_name(self.settings, messages), "manual")
            messages[0]["role"] = "user"
            self.assertEqual(profile.role_local_name(self.settings, messages), CHAT)

    @patch("autonomous_build.http.client.HTTPConnection")
    def test_autonomous_request(self, client):
        conn = client.return_value
        conn.getresponse.return_value = response(dict(message=dict(content="{}")))
        messages = [dict(role="system", content=role_prompt("tester", "работа"))]
        self.assertEqual(local_model(self.settings, messages, structured=True), "{}")
        payload = json.loads(conn.request.call_args.args[2])
        self.assertEqual(payload["model"], CODE)
        self.assertEqual(payload["options"]["num_ctx"], 8192)
        self.assertEqual(payload["format"], "json")
        self.assertEqual(payload["keep_alive"], 0)
        self.assertNotIn("think", payload)
        conn.close.assert_called_once()

    def test_measurement_requires_server_data_for_exact_model(self):
        ps = dict(models=[dict(model=LARGE, size=11 * GIB, size_vram=6 * GIB)])
        self.assertIn("6.0 ГиБ из 11.0", profile.usage_label(ps, LARGE))
        self.assertEqual(profile.usage_label(ps, CHAT), "")
        ps["models"][0].pop("size_vram")
        self.assertEqual(profile.usage_label(ps, LARGE), "")


class ProfileUITests(unittest.TestCase):
    def setUp(self):
        self.ui = ui = ModelSettingsMixin()
        ui.config = dict(ollama_url=URL, ollama_model="old", mode="Авто")
        for key in ("profile_status_var", "profile_large_var", "profile_usage_var", "profile_setup",
                    "profile_restore", "ollama_url_var", "ollama_model_var"):
            setattr(ui, key, Mock())
        ui.ollama_url_var.get.return_value = URL
        ui.ollama_model_var.get.return_value = "old"
        ui.profile_large_var.get.return_value = True
        ui._profile_inputs = (URL, "old", True)
        ui._profile_cancel = threading.Event()

    def test_activate_and_restore_disk_config(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            with patch("model_settings_interface.CONFIG_PATH", path):
                self.ui._finish_profile_setup(config()["ollama_profile"], "")
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["ollama_model"], CHAT)
                self.ui.restore_profile()
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                                 dict(ollama_url=URL, ollama_model="old", mode="Авто", ollama_profile=None))

    @patch("model_settings_interface.atomic_json_save")
    def test_stale_form_and_cancel_leave_preferences_untouched(self, save):
        self.ui.profile_large_var.get.return_value = False
        self.ui._finish_profile_setup(config()["ollama_profile"], "")
        self.ui._profile_cancel = threading.Event()
        self.ui._profile_cancel.set()
        self.ui._finish_profile_setup(None, "Ошибка")
        save.assert_not_called()
        self.assertEqual(self.ui.config["ollama_model"], "old")

    @patch("model_settings_interface.atomic_json_save", side_effect=OSError())
    def test_disk_error_keeps_prior_config(self, save):
        self.ui._finish_profile_setup(config()["ollama_profile"], "")
        self.assertEqual(self.ui.config["ollama_model"], "old")
        self.ui.ollama_model_var.set.assert_not_called()

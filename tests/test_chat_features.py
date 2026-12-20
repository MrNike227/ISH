"""End-to-end boundaries for the chat, offline documents, routing and projects."""
from __future__ import annotations

import io
import json
import os
import queue
import re
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("APPDATA", tempfile.mkdtemp(prefix="ish_chat_features_"))

import main
import offline
from ai_router import route
from app_helpers import read_attachment
from attachments import Draft, crop_box, process_files
from chat_stream import Generation, Stopped, read_stream
from chat_tools import export_pdf
from context_engine import trim_conversation_context
from conversation_store import Store
from PIL import Image
from plugin_manager import PluginManager
from resource_governor import ResourceGovernor


class LocalStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "test.db"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)

    def test_temporary_never_inserted_or_synced(self):
        app = main.ISHApp.__new__(main.ISHApp)
        app.store = self.store
        app.config = {}
        app.research_library = SimpleNamespace(items=[])
        transient = self.store.create_temporary()
        private = self.store.create_conversation()
        ordinary = self.store.create_conversation()
        self.store.set_options(private, excluded=True)
        for cid in (transient, private, ordinary):
            self.store.add_message(cid, "user", "Задача")
        self.assertEqual(len(self.store.get_message_page(transient)), 1)
        self.assertEqual(len(self.store.search_messages("задача", conversation_id=transient)), 1)
        self.assertEqual([r["id"] for r in app._build_cloud_snapshot()["conversations"]], [ordinary])
        reopened = Store(self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.conversation_ids(), {private, ordinary})
        self.assertTrue(reopened.options(private)["excluded"])

    def test_search_folder_pin_and_edit_branch(self):
        one = self.store.create_conversation("Пример")
        self.store.create_conversation("Второй")
        self.store.set_options(one, pinned=True, folder="Учёба", excluded=True)
        self.store.add_message(one, "user", "ПРОВЕРКА 100%")
        self.store.add_message(one, "assistant", "Раз")
        self.store.add_message(one, "user", "Новое")
        self.assertEqual(self.store.list_conversations()[0]["id"], one)
        self.assertEqual(len(self.store.list_conversations("учёба")), 1)
        self.assertEqual(len(self.store.list_conversations("проверка 100%")), 1)
        self.assertFalse(self.store.list_conversations("проверка_100%"))
        edit = self.store.branch_before(one, self.store.get_messages(one)[2]["id"])
        self.assertEqual(len(self.store.get_messages(edit)), 2)
        self.assertEqual(len(self.store.get_messages(one)), 3)
        self.assertTrue(self.store.options(edit)["excluded"])

    def test_projects_and_scheduler_persist_and_coalesce_missed_runs(self):
        ws = self.store.workspace
        project = ws.add_project("Архив")
        item = ws.save(project, "Заголовок", "Строка")
        ws.save(project, "Заголовок", "ФОРМУЛА", item=item)
        self.assertFalse(ws.search(1))
        self.assertEqual(ws.search(project, "формула")[0]["id"], item)
        ws.schedule(project, "Исследование", "Тема", 100, 0)
        ws.schedule(project, "Запись в журнал", "Запись", 105, 10)
        self.assertEqual(ws.claim(140, False)["action"], "Запись в журнал")
        self.assertIsNone(ws.claim(140, False))
        self.assertEqual(ws.claim(140, True)["body"], "Тема")
        self.assertIsNone(ws.claim(140, True))
        reopened = Store(self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(len(reopened.workspace.search(project, "запись")), 1)
        self.assertEqual(reopened.workspace.tasks()[0]["due"], 145)

    def test_disabled_plugin_is_not_loaded_even_when_python_is_on(self):
        manager = PluginManager(self.path.parent, enabled_python=True)
        (manager.plugins_dir / "sample.py").write_text("raise AssertionError()", encoding="utf-8")
        manager.set_plugin_enabled("sample.py", False)
        reopened = PluginManager(self.path.parent, enabled_python=True)
        self.assertIsNone(reopened.try_handle_command("/test"))

    def test_pdf_round_trip_including_cyrillic(self):
        from pypdf import PdfReader
        pdf = self.path.with_suffix(".pdf")
        export_pdf(pdf, "# Проект\n\nПривет, мир!\n" + "Строка\n" * 140)
        pages = PdfReader(pdf).pages
        self.assertGreater(len(pages), 1)
        self.assertIn("Привет", pages[0].extract_text())

    def test_scanned_pdf_uses_ocr_only_for_blank_text_layer(self):
        from reportlab.pdfgen.canvas import Canvas
        pdf = self.path.with_suffix(".pdf")
        doc = Canvas(str(pdf))
        doc.drawString(40, 100, "native text")
        doc.showPage()
        doc.rect(2, 2, 200, 200)
        doc.showPage()
        doc.save()
        with patch("app_helpers.image_text", return_value="Скан") as ocr:
            text = read_attachment(pdf)
        ocr.assert_called_once()
        self.assertIn("native text", text)
        self.assertIn("Скан", text)

    def test_image_formats_and_misleading_extension(self):
        for suffix in (".jpeg", ".jpg", ".bmp", ".webp", ".png"):
            file = self.path.with_suffix(suffix)
            Image.new("RGB", (40, 60), "white").save(file)
            with patch("app_helpers.image_text", return_value="OCR"):
                self.assertEqual(read_attachment(file), "OCR")
        Image.new("RGB", (10, 10)).save(file, format="BMP")
        with self.assertRaises(RuntimeError):
            read_attachment(file)

    def test_ram_save_applies_actual_requested_settings(self):
        app = main.ISHApp.__new__(main.ISHApp)
        app.config = {}
        app.resource_governor = ResourceGovernor()
        app._schedule_cloud_sync = Mock()
        app.resource_status_var = Mock()
        for key, value in dict(background_ram="8192", reserve="4096", background_cpu="76", idle="4",
                               resource_profile="Пользовательский", game=False).items():
            variable = Mock()
            variable.get.return_value = value
            setattr(app, key + "_var", variable)
        with patch("settings_interface.atomic_json_save"):
            app.save_resource_settings()
        self.assertEqual(app.config["background_ram_limit_mb"], 8192)
        self.assertEqual(app.resource_governor.max_ram_mb, 8192)
        self.assertIn("8192", app.resource_status_var.set.call_args.args[0])


class ChatFlowTests(unittest.TestCase):
    def test_attachment_uses_question_first_under_context_budget(self):
        prompt = "Сколько всего?"
        messages = [{"role": "system", "content": "system"},
                    {"role": "user", "content": prompt + "\n\n[Контекст файла: a]\n" + "x" * 40000}]
        result = trim_conversation_context(messages, max_chars=18000)
        self.assertTrue(result[-1]["content"].startswith(prompt))
        self.assertLessEqual(sum(len(x["content"]) for x in result), 18000)

    def test_worker_first_choice_and_cancelled_attachment_are_chat_scoped(self):
        app = main.ISHApp.__new__(main.ISHApp)
        app.events = queue.Queue()
        app.current_chat_id = "B"
        app.pending_attachment = None
        app.store = Mock()
        draft = Draft(busy=True)
        app.drafts = {"A": draft}
        app._file_event(("A", draft, "file", ("file", "text", None)))
        app._file_event(("A", draft, "done", None))
        self.assertIsNone(app.pending_attachment)
        self.assertEqual(draft.content(), ("file", "text"))
        draft.stop.set()
        app._file_event(("A", draft, "file", ("another", "text", None)))
        self.assertEqual(len(draft.files), 1)

    def test_crop_and_multiple_clipboard_images(self):
        self.assertEqual(crop_box((25, 30), (5, 6), (200, 100), (100, 50)), (10, 12, 50, 60))
        events = queue.Queue()
        inputs = [Image.new("RGB", (60, 30)) for _ in range(2)]
        with patch("attachments.image_text", return_value="Изображение"):
            process_files(events, "A", Draft(), inputs, False, preview=False)
        files = [data for _, (_, _, kind, data) in events.queue if kind == "file"]
        self.assertEqual(len(files), 2)
        self.assertTrue(all(f[2] is None for f in files))

    def test_offline_blocks_external_urls_and_selects_loopback(self):
        offline.configure(True)
        try:
            self.assertTrue(offline.local_url("http://[::1]:11434"))
            with self.assertRaises(OSError):
                offline._check("urllib.Request", ("https://example.org/",))
            offline._check("urllib.Request", ("http://127.0.0.1:11434/",))
        finally:
            offline.configure(False)

    def test_sse_ndjson_cancel_and_truncation(self):
        job = Generation(queue.Queue(), "id")
        lines = [b'data: {"choices":[{"delta":{"content":"hi"}}]}\n', b'data: [DONE]\n']
        response = read_stream(lines, True, job)
        self.assertEqual(response["choices"][0]["message"]["content"], "hi")
        self.assertEqual(read_stream([b'{"message":{"content":"ok"},"done":true}'], False, job)["message"]["content"], "ok")
        with self.assertRaises(RuntimeError):
            read_stream(lines[:1], True, job)
        job.stop()
        with self.assertRaises(Stopped):
            read_stream(lines, True, job)

    def test_settings_reach_auto_chat_and_sensitive_request_stays_local(self):
        app = main.ISHApp.__new__(main.ISHApp)
        app.config = dict(main.DEFAULT_CONFIG, smart_routing_enabled=True, smart_routing_preference="quality")
        app.api_key = "dummy"
        app.resource_governor = Mock()
        app._call_online = Mock()
        app._call_ollama = Mock(return_value="local")
        app.events = queue.Queue()
        settings = app._current_model_settings()
        self.assertTrue(settings["smart_routing_enabled"])
        self.assertIn("allow_sensitive_cloud_fallback", settings)
        self.assertEqual(settings["smart_routing_preference"], "quality")
        app._reply_worker("Авто", settings, [{"role": "user", "content": "пароль из примера"}], "a")
        app._call_online.assert_not_called()
        app._call_ollama.assert_called_once()

    def test_vision_forces_local_and_uses_ollama_images(self):
        settings = dict(api_key="dummy", images=["aW1n"], ollama_url="http://localhost:11434",
                        ollama_model="vision", job=Generation(queue.Queue(), "a"))
        self.assertEqual(route("Только онлайн", [], settings)[0], ("local",))
        stream = io.BytesIO(b'{"message":{"content":"image description"},"done":true}\n')
        with patch("chat_stream.open_request", return_value=stream) as http:
            app = main.ISHApp.__new__(main.ISHApp)
            answer, _ = app._run_providers("Авто", settings, [{"role":"user", "content":"Опиши"}])
        self.assertTrue(http.call_args.args[2])
        self.assertEqual(json.loads(http.call_args.args[0].data)["messages"][0]["images"], ["aW1n"])
        self.assertEqual(answer, "image description")

    def test_cloud_decline_never_calls_model(self):
        app = main.ISHApp.__new__(main.ISHApp)
        app._call_online = Mock()
        events = queue.Queue()
        job = Generation(events, "id")
        settings = dict(api_key="dummy", confirm_online=True, job=job, online_url="https://example.org")
        worker = threading.Thread(target=app._reply_worker, args=("Только онлайн", settings, [], "id"), daemon=True)
        worker.start()
        self.assertEqual(events.get(timeout=3)[1][1], "route")
        events.get(timeout=3)[1][2][-1].put(False)
        worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        app._call_online.assert_not_called()
        self.assertEqual(events.get(timeout=3)[1][1], "cancel")

    def test_all_modules_bundled_and_available_in_workspace(self):
        root = Path(main.__file__).parent
        build = (root / "BUILD_EXE.bat").read_text(encoding="utf-8-sig")
        workspace = (root / "app_helpers.py").read_text(encoding="utf-8")
        # PyInstaller accepts globs for groups of files, e.g. qt_*.py.
        patterns = re.findall(r'--add-data "([^;]+\.py);source_project"', build)
        bundled = {file.name for pattern in patterns for file in root.glob(pattern) if file.is_file()}
        for module in root.glob("*.py"):
            self.assertIn(module.name, bundled)
            self.assertIn(f'"{module.name}"', workspace)


class RegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_partial_workspace_repaired_without_replacing_changes(self):
        import app_helpers
        bundle = self.root / "source_project"
        bundle.mkdir()
        (bundle / "main.py").write_text("original")
        (bundle / "ai_router.py").write_text("module")
        with (
            patch.dict(os.environ, {}),
            patch("app_helpers.sys.frozen", True, create=True),
            patch("app_helpers.DATA_DIR", self.root),
            patch("app_helpers.resource_path", side_effect=lambda name: self.root / name),
            patch("app_helpers.resolve_container_root", return_value=self.root),
        ):
            workspace = app_helpers.prepare_source_workspace()
            (workspace / "main.py").write_text("modified")
            (workspace / "ai_router.py").unlink()
            self.assertEqual(app_helpers.prepare_source_workspace(), workspace)
            self.assertEqual((workspace / "main.py").read_text(), "modified")
            self.assertEqual((workspace / "ai_router.py").read_text(), "module")

    def test_last_answer_and_snapshot_use_bounded_queries(self):
        store = Store(self.root / "chats.db")
        self.addCleanup(store.close)
        empty = store.create_conversation()
        cid = store.create_conversation()
        store.set_options(cid, folder="Тест")
        store.set_options(empty, folder="Тест")
        store.add_message(cid, "assistant", "1")
        store.add_message(cid, "assistant", "2")
        store.add_message(cid, "user", "3")
        self.assertEqual(store.last_answer(empty), "")
        self.assertEqual(store.last_answer(cid), "2")
        self.assertEqual(store.folders(), ["Тест"])
        statements = []
        store.db.set_trace_callback(statements.append)
        snapshot = {c["id"]: c["messages"] for c in store.sync_conversations()}
        self.assertEqual(len(statements), 1)
        self.assertEqual(snapshot[empty], [])
        self.assertEqual([m["content"] for m in snapshot[cid]], ["1", "2", "3"])
        self.assertFalse(store.has_temporary_chats())
        temp = store.create_temporary()
        self.assertTrue(store.has_temporary_chats())
        store.add_message(temp, "assistant", "4")
        self.assertEqual(store.last_answer(temp), "4")
        self.assertNotIn(temp, {c["id"] for c in store.sync_conversations()})

    def test_invalid_persisted_numbers_are_recovered(self):
        from app_configuration import normalize_config
        config = dict(background_cpu_limit_percent="abc", background_ram_limit_mb=None, model_idle_minutes=-1,
                      temperature=float("nan"), font_size="14", research_interval_hours=float("inf"),
                      plugins_enabled="false", background_min_available_ram_mb="8192", memory=["мысль"])
        normalize_config(config)
        self.assertEqual(config["background_cpu_limit_percent"], 85)
        self.assertEqual(config["background_ram_limit_mb"], 5120)
        self.assertEqual(config["temperature"], 0.7)
        self.assertEqual(config["model_idle_minutes"], 0)
        self.assertEqual(config["font_size"], 14)
        self.assertEqual(config["research_interval_hours"], 3)
        self.assertFalse(config["plugins_enabled"])
        self.assertEqual(config["memory"], ["мысль"])

    def test_large_text_attachment_reads_only_the_requested_prefix(self):
        from app_configuration import MAX_ATTACHMENT_CHARS
        stream = Mock()
        stream.read.return_value = "ы" * (MAX_ATTACHMENT_CHARS + 1)
        with patch("pathlib.Path.open") as opener:
            opener.return_value.__enter__.return_value = stream
            content = read_attachment(self.root / "big.log")
        stream.read.assert_called_once_with(MAX_ATTACHMENT_CHARS + 1)
        self.assertIn("сокращён", content)
        self.assertEqual(content.count("ы"), MAX_ATTACHMENT_CHARS)

    def test_memory_query_processed_once_and_metadata_preserved(self):
        import intelligent_memory as memory
        query = "любимый язык?"
        facts, metadata = memory.normalize_memory_metadata(["Мой любимый язык Python", "Название проекта ISH"])
        with (
            patch.object(memory, "_expanded_tokens", wraps=memory._expanded_tokens) as tokenize,
            patch.object(memory, "_new_metadata", side_effect=AssertionError("unexpected migration")),
        ):
            self.assertEqual(memory.normalize_memory_metadata(facts, metadata), (facts, metadata))
            matches = memory.select_memory_records(facts, metadata, query, semantic_enabled=False)
        self.assertEqual(matches[0]["text"], facts[0])
        self.assertEqual(sum(call.args == (query,) for call in tokenize.call_args_list), 1)

    def test_chat_hint_does_not_read_history_on_keypress(self):
        app = main.ISHApp.__new__(main.ISHApp)
        app.chat_subtitle_label = Mock()
        app.root = Mock()
        app.store = Mock()
        app.store.options.return_value = dict(excluded=False)
        app.store.is_temporary.return_value = False
        app.root.after.return_value = "timer"
        app.resource_governor = ResourceGovernor()
        app.config = {}
        app.api_key = "dummy"
        app.current_chat_id = "1"
        app.latencies, app.drafts = {}, {}
        app.pending_attachment = None
        app.input_box = Mock()
        app.input_box.get.return_value = "анализ"
        app.chat_mode_var = Mock()
        app.chat_mode_var.get.return_value = "Авто"
        app._history_sensitive = True
        app._update_route_hint(object())
        app._update_route_hint(object())
        app.store.options.assert_not_called()
        app._update_route_hint()
        app.store.get_messages.assert_not_called()
        self.assertIn("Локально", app.chat_subtitle_label.configure.call_args.kwargs["text"])

    def test_sensitive_web_search_blocked_even_without_cloud_key(self):
        app = main.ISHApp.__new__(main.ISHApp)
        app.chat_mode_var = Mock()
        app.chat_mode_var.get.return_value = "Авто"
        app.config, app.latencies = {}, {}
        app.store = Mock()
        app.store.options.return_value = {"excluded": False}
        app.store.is_temporary.return_value = False
        app.events = queue.Queue()
        app.current_chat_id = "1"
        app.resource_governor = ResourceGovernor()
        app.api_key = ""
        app.avatar = None
        app.send_button, app.status_var = Mock(), Mock()
        app._build_api_messages = Mock(return_value=[dict(role="user", content="вопрос")])
        with patch("chat_tools.threading.Thread") as thread, patch("chat_tools.text_dialog") as dialog:
            app._begin_reply("мой пароль", web="поиск")
            dialog.assert_not_called()
            self.assertEqual(thread.call_args.kwargs["target"], app._reply_worker)
            self.assertFalse(thread.call_args.kwargs["args"][1]["memory_semantic_enabled"])

    def test_failed_event_reschedules_queue(self):
        app = main.ISHApp.__new__(main.ISHApp)
        app.root, app.events = Mock(), queue.Queue()
        app._database_restore_in_progress = False
        app.events.put(("test_result", ()))
        with self.assertRaises(ValueError):
            app._process_events()
        app.root.after.assert_called_once_with(100, app._process_events)

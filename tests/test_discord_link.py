"""One persistent Discord application and isolated local replies. No live services."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from discord_link import answer_question, bind_link, load_link, local_model

APP_ID = "123456789012345678"
OTHER_ID = "234567890123456789"
URL = "http://localhost:11434"


class DiscordLinkTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name).resolve()
        self.link = self.data / "discord_link.json"
        self.root = self.data / "DiscordBot"

    def test_only_explicit_binding_creates_a_project_and_persists_just_the_id(self):
        self.assertIsNone(load_link(self.data))
        self.assertFalse(self.root.exists())
        self.assertFalse(self.link.exists())
        app_id, project = bind_link(self.data, APP_ID)
        self.assertEqual((app_id, project.root), (APP_ID, self.root))
        self.assertEqual(json.loads(self.link.read_text(encoding="utf-8")), {"application_id": APP_ID})
        restored_id, restored = load_link(self.data)
        self.assertEqual((restored_id, restored.root), (APP_ID, self.root))
        self.assertTrue(restored.read("bot.py"))

    def test_invalid_application_id_creates_nothing(self):
        for value in ("", "bot", "1" * 14, "1" * 21, "0" + APP_ID, "１" * 18):
            with self.subTest(value=value), self.assertRaises(ValueError):
                bind_link(self.data, value)
        self.assertFalse(self.root.exists())
        self.assertFalse(self.link.exists())

    def test_rebinding_requires_the_current_id_and_preserves_edited_code(self):
        _, project = bind_link(self.data, APP_ID)
        project.save("bot.py", "# custom code\n", project.read("bot.py"))
        for previous in ("", OTHER_ID):
            with self.subTest(previous=previous), self.assertRaises(ValueError):
                bind_link(self.data, OTHER_ID, previous_id=previous)
        self.assertEqual(load_link(self.data)[0], APP_ID)
        bind_link(self.data, OTHER_ID, previous_id=APP_ID)
        restored_id, restored = load_link(self.data)
        self.assertEqual((restored_id, restored.read("bot.py")), (OTHER_ID, "# custom code\n"))

    def test_invalid_link_is_never_silently_overwritten(self):
        for content in ('{"application_id": "bad"}', "{"):
            self.link.write_text(content, encoding="utf-8")
            with self.subTest(content=content), self.assertRaises(ValueError):
                load_link(self.data)
            with self.assertRaises(ValueError):
                bind_link(self.data, APP_ID)
            self.assertEqual(self.link.read_text(encoding="utf-8"), content)
            self.assertFalse(self.root.exists())

    def test_existing_unlinked_folder_is_not_replaced(self):
        self.root.mkdir()
        original = self.root / "bot.py"
        original.write_text("# existing", encoding="utf-8")
        with self.assertRaises((ValueError, FileExistsError)):
            bind_link(self.data, APP_ID)
        self.assertEqual(original.read_text(encoding="utf-8"), "# existing")
        self.assertFalse(self.link.exists())

    def test_link_file_cannot_redirect_binding(self):
        outside = self.data / "other.json"
        outside.write_text(json.dumps({"application_id": APP_ID}), encoding="utf-8")
        self.root.mkdir()
        (self.root / "bot.py").write_text("# existing", encoding="utf-8")
        try:
            self.link.symlink_to(outside)
        except OSError as exc:
            self.skipTest(str(exc))
        with self.assertRaises(ValueError):
            load_link(self.data)
        with self.assertRaises(ValueError):
            bind_link(self.data, OTHER_ID, previous_id=APP_ID)
        self.assertTrue(self.link.is_symlink())
        self.assertEqual(json.loads(outside.read_text(encoding="utf-8")), {"application_id": APP_ID})


class DiscordAnswerTests(unittest.TestCase):
    def test_only_local_ollama_models_are_eligible(self):
        config = {"ollama_url": URL, "ollama_model": "qwen3:8b"}
        self.assertEqual(local_model(config), "qwen3:8b")
        for override in ({"ollama_url": "https://example.org"}, {"ollama_model": ""},
                         {"ollama_model": "test:cloud"}, {"ollama_model": "test:7b-cloud"}):
            with self.subTest(override=override):
                invalid = config | override
                self.assertEqual(local_model(invalid), "")
                ask = Mock()
                answer_question(ask, invalid["ollama_url"], invalid["ollama_model"], "Привет")
                ask.assert_not_called()

    def test_question_uses_only_the_current_message_and_limits_the_reply(self):
        ask = Mock(return_value="т" * 3000)
        answer = answer_question(ask, URL, "qwen3:8b", "Сколько будет два плюс два?")
        ask.assert_called_once()
        settings, messages = ask.call_args.args
        self.assertEqual((settings["ollama_url"], settings["ollama_model"]), (URL, "qwen3:8b"))
        self.assertIsNotNone(settings["job"])
        self.assertIs(settings["local_only"], True)
        self.assertIs(settings["stream_replies"], False)
        self.assertEqual([message["role"] for message in messages], ["system", "user"])
        self.assertEqual(messages[1]["content"], "Сколько будет два плюс два?")
        self.assertTrue(answer.startswith("т"))
        self.assertLessEqual(len(answer), 2000)

    def test_failure_does_not_disclose_local_error_details(self):
        for ask in (Mock(side_effect=RuntimeError("private details")), Mock(return_value="   ")):
            answer = answer_question(ask, URL, "qwen3:8b", "Привет")
            self.assertTrue(answer.strip())
            self.assertNotIn("private details", answer)

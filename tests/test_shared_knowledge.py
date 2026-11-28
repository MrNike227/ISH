# -*- coding: utf-8 -*-
from __future__ import annotations

import unittest
from unittest import mock
from urllib.error import HTTPError
from io import BytesIO

from shared_knowledge import (
    SharedKnowledgeClient,
    SharedKnowledgeError,
    build_knowledge_record,
    sanitize_public_text,
    validate_source_url,
)


class SharedKnowledgePrivacyTests(unittest.TestCase):
    def test_email_phone_and_secret_are_redacted(self):
        value = sanitize_public_text(
            "Документация API: обратитесь user@example.com или +1 202 555 0199. Ключ sk-12345678901234567890"
        )
        self.assertNotIn("user@example.com", value)
        self.assertNotIn("+1 202 555 0199", value)
        self.assertNotIn("sk-12345678901234567890", value)

    def test_personal_disclosure_is_rejected(self):
        with self.assertRaises(SharedKnowledgeError):
            sanitize_public_text("Мой адрес находится в центре города, это личная информация.")

    def test_empty_and_too_short_text_rejected(self):
        for value in ("", "коротко"):
            with self.subTest(value=value), self.assertRaises(SharedKnowledgeError):
                sanitize_public_text(value)

    def test_only_https_source_without_credentials(self):
        self.assertEqual(validate_source_url("https://example.org/article"), "https://example.org/article")
        for value in ("http://example.org", "https://user:pass@example.org/a", "javascript:alert(1)"):
            with self.subTest(value=value), self.assertRaises(SharedKnowledgeError):
                validate_source_url(value)

    def test_record_hash_is_stable(self):
        args = ("Полезная техническая документация", "Описание безопасного способа настройки сервера.", "https://example.org/docs")
        self.assertEqual(build_knowledge_record(*args), build_knowledge_record(*args))


class SharedKnowledgeClientTests(unittest.TestCase):
    def test_rejects_service_role_key(self):
        with self.assertRaises(SharedKnowledgeError):
            SharedKnowledgeClient("https://project.supabase.co", "service_role_secret", "user-jwt")

    def test_requires_authenticated_session(self):
        with self.assertRaises(SharedKnowledgeError):
            SharedKnowledgeClient("https://project.supabase.co", "sb_publishable_x", "")

    def test_submit_sets_pending_only_and_never_sends_user_data(self):
        client = SharedKnowledgeClient("https://project.supabase.co", "sb_publishable_x", "user-jwt")
        captured = {}
        def fake_request(method, path, payload=None, prefer=""):
            captured.update(method=method, path=path, payload=payload, prefer=prefer)
            return [{**payload, "status": "pending", "id": "row-id"}]
        with mock.patch.object(client, "_request", side_effect=fake_request):
            row = client.submit(
                "Публичная инструкция по настройке Python",
                "Установите зависимости из официального файла requirements и проверьте версии перед запуском.",
                "https://example.org/python-guide",
            )
        self.assertEqual(row["status"], "pending")
        self.assertNotIn("conversation", captured["payload"])
        self.assertNotIn("memory", captured["payload"])
        self.assertNotIn("email", captured["payload"])
        self.assertEqual(captured["method"], "POST")

    def test_search_only_queries_approved_rows(self):
        client = SharedKnowledgeClient("https://project.supabase.co", "sb_publishable_x", "user-jwt")
        with mock.patch.object(client, "_request", return_value=[]) as request:
            self.assertEqual(client.search("python installation"), [])
        self.assertIn("status=eq.approved", request.call_args.args[1])


if __name__ == "__main__":
    unittest.main(verbosity=2)

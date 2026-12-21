"""The model can propose exact text only. ISH owns file selection and diff syntax."""
import difflib
import json
import unittest
from unittest.mock import Mock, patch

from code_edits import MAX_EDITS, MAX_RESPONSE_CHARS
from development_roles import message_role, role_prompt
from regression_tests import add_regression_tests
from self_improvement import (
    apply_multi_file_unified_diff,
    generate_validated_multi_file_unified_diff as generate,
    generate_validated_unified_diff,
)

MODULE = "feature.py"
TEST = "tests/test_feature.py"


def edits(*changes):
    return json.dumps({"edits": [dict(path=p, old=old, new=new) for p, old, new in changes]})


class CodeEditTests(unittest.TestCase):
    def generate(self, sources, response, **options):
        return generate(sources, [], Mock(return_value=response), max_attempts=1, **options)

    def test_out_of_order_edits_use_original_positions_and_local_diff_coordinates(self):
        middle = "".join(f"line{i} = {i}\n" for i in range(12))
        source = "a = 1\n" + middle + "b = 2\n"
        new = "a = 11\nb = 2\n" + middle + "b = 3\n"
        response = edits((MODULE, "b = 2", "b = 3"), (MODULE, "a = 1", "a = 11\nb = 2"))
        fence = chr(96) * 3
        result = self.generate({MODULE: source}, f"{fence}json\n{response}\n{fence}")
        self.assertEqual(result, "".join(difflib.unified_diff(
            source.splitlines(True), new.splitlines(True), "a/feature.py", "b/feature.py",
        )))
        self.assertEqual(apply_multi_file_unified_diff({MODULE: source}, result)[MODULE], new)

    def test_ambiguous_stale_overlapping_and_cascaded_edits_fail_closed(self):
        sources = {MODULE: 'a = "aaa"\nb = "aaa"\n'}
        for changes in [
            [("", "x")], [(" ", "x")], [("aaa", "x")], [("missing", "x")],
            [("a =", "a =")], [("a =", "c ="), ("a", "d")],
            [('a = "', 'z = "'), ('a = "aaa"', "x = 0")],
            [("a =", "z ="), ("z =", "x =")],
            [("a =", "z ="), ("a =", "x =")],
            [(sources[MODULE], "")], [("a =", "def")],
            [("a =", "import unittest\na =")],
        ]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.generate(sources, edits(*[(MODULE, old, new) for old, new in changes]))
        with self.assertRaisesRegex(ValueError, "неоднозначен"):
            self.generate({MODULE: 'a = "aaa"'}, edits((MODULE, "aa", "b")))

    def test_raw_diff_and_malformed_or_oversized_json_are_not_edit_requests(self):
        valid = dict(path=MODULE, old="1", new="2")
        for value in [
            "--- a/feature.py\n+++ b/feature.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n",
            '{"edits":[],"edits":[' + json.dumps(valid) + ']}',
            "x" * (MAX_RESPONSE_CHARS + 1), '{"edits":[]}', '[]', '{}', 'null',
            json.dumps({"edits": [valid] * (MAX_EDITS + 1)}),
            json.dumps({"edits": [dict(valid, new=None)]}),
            json.dumps({"edits": [dict(valid, all=True)]}),
            json.dumps({"edits": [valid], "extra": 1}),
            json.dumps({"edits": [valid, {}]}),
        ]:
            with self.subTest(value=value[:60]), self.assertRaises(ValueError):
                self.generate({MODULE: "x = 1\n"}, value)

    def test_only_allowlisted_paths_and_new_tests_can_be_created(self):
        for path in ["../other.py", "CON.py", ".git/config.py", "sub/file.py", "tests/other.py"]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.generate({path: None}, edits((path, "", "x = 1")))
        for value in [
            edits(("other.py", "1", "2")), edits((TEST, "x", "y = 3")),
            edits((TEST, "", "")), edits((TEST, "", "x = 1"), (TEST, "", "y = 2")),
        ]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.generate({MODULE: "x = 1", TEST: None}, value, allow_subset=True)

    def test_new_test_and_automatic_api_regressions_apply_together(self):
        for old_test in [None, "import unittest\n\nx = 1\ny = 2"]:
            with self.subTest(existing=bool(old_test)):
                sources = {MODULE: "def f():\n    return 'я'\n", TEST: old_test}
                test_edit = ("x = 1", "x = 2") if old_test else ("", "import unittest\nx = 2")
                result = self.generate(sources, edits(
                    (MODULE, "return 'я'", "return 'ю'"), (TEST, *test_edit),
                ))
                result = add_regression_tests(sources, result, MODULE)
                self.assertEqual("--- /dev/null" in result, old_test is None)
                updated = apply_multi_file_unified_diff(sources, result)
                self.assertIn("return 'ю'", updated[MODULE])
                self.assertIn("x = 2", updated[TEST])
                self.assertIn("signature.bind(", updated[TEST])

    def test_preserves_crlf_blank_context_and_missing_final_newline(self):
        for source in ["a = 1\r\n\r\nb = 2\r\n", "a = 1\n\n", "a = 1", "a = 1\n\nb = 2"]:
            with self.subTest(source=source):
                result = self.generate({MODULE: source}, edits((MODULE, "a = 1", "a = 3")))
                updated = apply_multi_file_unified_diff({MODULE: source}, result.rstrip("\n"))
                self.assertEqual(updated[MODULE], source.replace("a = 1", "a = 3"))
        source = "x = 1  # comment\n"
        result = self.generate({MODULE: source}, edits((MODULE, source, source + "y = 2\n")))
        with self.assertRaises(ValueError):
            apply_multi_file_unified_diff({MODULE: source.rstrip()}, result)

    def test_retries_preserve_role_and_do_not_accumulate_responses_or_source(self):
        sources = {MODULE: "x = 1\n", "other.py": "y = 2\n"}
        task = [{"role": "system", "content": role_prompt("coder", "Измени код.")},
                {"role": "user", "content": "Задание\nx = 1"}]
        model = Mock(side_effect=[
            "failed-answer" * 1000, edits(("other.py", "2", "3")), edits((MODULE, "1", "2")),
        ])
        result = generate(sources, task, model, allow_subset=True, required_path=MODULE)
        self.assertEqual(apply_multi_file_unified_diff(sources, result, allow_subset=True), {MODULE: "x = 2\n"})
        self.assertEqual(len(task), 2)
        self.assertNotIn("edits", task[0]["content"])
        for messages, attempt in [call.args for call in model.call_args_list]:
            self.assertEqual(message_role(messages), "coder")
            self.assertEqual(len(messages), 2 + int(attempt > 0))
            content = "\n".join(m["content"] for m in messages)
            self.assertIn('"edits"', content)
            self.assertEqual(content.count("x = 1"), 1)
            self.assertNotIn("failed-answer", content)
            self.assertNotIn("@@", content)
            self.assertLess(len(content), 1100)

    def test_replay_must_reproduce_the_requested_code(self):
        model = Mock(return_value=edits((MODULE, "1", "2")))
        with patch("self_improvement.apply_multi_file_unified_diff", return_value={MODULE: "x=9\n"}):
            with self.assertRaisesRegex(ValueError, "не совпало"):
                generate_validated_unified_diff("x=1\n", MODULE, [], model, max_attempts=1)

    def test_qwen_reasoning_and_wrappers_are_separate_from_exact_python_strings(self):
        old = 'x = "<think>"'
        new = 'x = "</think>"'
        source = {MODULE: old + "\n"}
        answer = edits((MODULE, old, new))
        fence = chr(96) * 3
        for response in (
            f"\ufeff<think>План {{}} и [1]</think>\nВот замена\n{fence}JSON\n{answer}\n{fence}\nГотово.",
            json.dumps(json.loads(answer)["edits"]),
            json.dumps(json.loads(answer)["edits"][0]),
        ):
            with self.subTest(response=response):
                result = self.generate(source, response)
                self.assertEqual(apply_multi_file_unified_diff(source, result)[MODULE], new + "\n")

    def test_never_selects_an_inner_or_competing_edit(self):
        answer = edits((MODULE, "1", "2"))
        for response in (
            "<think>Незаконченный план " + answer,
            answer + "\n" + answer, answer + "\n[", "{" + answer, answer[1:-1],
            chr(96) * 3 + "json\n" + answer, answer + ", null",
            answer + "\n--- a/feature.py\n+++ b/feature.py",
            answer.replace('"old":', '"old":"stale","old":'),
        ):
            with self.subTest(response=response), self.assertRaises(ValueError):
                self.generate({MODULE: "x = 1\n"}, response)

    def test_empty_structured_refusal_is_retried_once_with_a_smaller_scope(self):
        call = Mock(return_value=edits())
        with self.assertRaisesRegex(ValueError, "после 2 попыток"):
            generate({MODULE: "x = 1\n"}, [], call)
        self.assertEqual(call.call_count, 2)
        self.assertIn("минимальное полезное изменение", call.call_args.args[0][-1]["content"])


class EditTransportTests(unittest.TestCase):
    def setUp(self):
        from chat_interface import ChatInterfaceMixin
        self.local = ChatInterfaceMixin._call_ollama
        self.online = ChatInterfaceMixin._call_online
        self.settings = dict(ollama_url="http://localhost:11434", ollama_model="qwen3:14b",
                             online_url="https://example.invalid", online_model="model", api_key="fake",
                             task_profile="self_improvement")
        self.sources = {MODULE: "x = 1\n"}
        self.answer = {"message": {"content": edits((MODULE, "1", "2"))}}

    def generate_local(self, **options):
        return generate(self.sources, [], lambda m, i: self.local(self.settings, m), **options)

    def assert_schema(self, schema):
        self.assertEqual(schema["required"], ["edits"])
        self.assertFalse(schema["additionalProperties"])
        array = schema["properties"]["edits"]
        self.assertEqual(array["maxItems"], MAX_EDITS)
        self.assertFalse(array["items"]["additionalProperties"])
        self.assertEqual(array["items"]["required"], ["path", "old", "new"])
        self.assertEqual(array["items"]["properties"]["path"]["enum"], [MODULE])

    def test_qwen_schema_is_scoped_to_edits_and_never_added_to_normal_chat(self):
        with patch("chat_interface.post_json", return_value=self.answer) as post:
            self.generate_local()
            self.local(self.settings, [{"role": "user", "content": "edits"}])
        body, plain = (call.args[1] for call in post.call_args_list)
        self.assert_schema(body["format"])
        self.assertFalse(body["think"])
        self.assertNotIn("format", plain)
        self.assertNotIn("think", plain)

    def test_legacy_ollama_fallback_still_checks_exact_matches(self):
        bad = {"message": {"content": edits((MODULE, "missing", "2"))}}
        with patch("chat_interface.post_json", side_effect=[RuntimeError("HTTP 400: format"), bad]) as post:
            with self.assertRaisesRegex(ValueError, "old не найден"):
                self.generate_local(max_attempts=1)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args.args[1]["format"], "json")
        self.assertNotIn("think", post.call_args.args[1])
        with patch("chat_interface.post_json", side_effect=RuntimeError("HTTP 401")) as post:
            with self.assertRaisesRegex(RuntimeError, "HTTP 401"):
                self.generate_local()
            post.assert_called_once()

    def test_incomplete_json_restarts_whole_request_even_if_text_looks_valid(self):
        partial = dict(self.answer, done_reason="length")
        self.settings.update(job=Mock(), stream_replies=True)
        with patch("chat_interface.request_chat", side_effect=[partial, self.answer]) as request:
            self.assertIn("+x = 2", self.generate_local())
        self.assertEqual(request.call_count, 2)
        settings, _, body = request.call_args.args
        self.assertFalse(settings["stream_replies"])
        self.assertTrue(self.settings["stream_replies"])
        self.assert_schema(body["format"])
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
        self.assertIn("оборвался", body["messages"][-1]["content"])

    def test_empty_or_truncated_answers_are_bounded_and_do_not_trigger_auto_routing(self):
        from self_improvement_interface import SelfImprovementInterfaceMixin
        app = Mock(config=dict(self.settings, mode="Авто"), api_key="fake", _call_online=self.online)
        result = {"choices": [dict(self.answer, finish_reason="length")]}
        with patch("chat_interface.post_json", return_value=result) as post:
            with self.assertRaisesRegex(ValueError, "после 3 попыток.*оборвался"):
                generate(self.sources, [], lambda m, i: SelfImprovementInterfaceMixin._current_model_call(app, m, i),
                         max_attempts=10)
        self.assertEqual(post.call_count, 3)
        app._call_ollama.assert_not_called()
        config = post.call_args.args[1]["response_format"]["json_schema"]
        self.assertTrue(config["strict"])
        self.assert_schema(config["schema"])
        with patch("chat_interface.post_json", return_value={"message": {"content": ""}}) as post:
            with self.assertRaisesRegex(ValueError, "не вернула текст"):
                self.generate_local(max_attempts=1)
            post.assert_called_once()

    def test_autonomous_connection_uses_the_same_schema_and_no_cloud_fallback(self):
        from autonomous_build import local_model
        with patch("autonomous_build.http.client.HTTPConnection") as create:
            connection = create.return_value
            response = connection.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps(self.answer).encode()
            generate(self.sources, [], lambda m, i: local_model(self.settings, m, i))
        self.assertEqual(create.call_args.args, ("127.0.0.1", 11434))
        body = json.loads(connection.request.call_args.args[2])
        self.assert_schema(body["format"])
        self.assertFalse(body["think"])
        connection.close.assert_called_once()

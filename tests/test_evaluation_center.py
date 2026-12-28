"""Static criteria, real loopback transport and disposable Qt history."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox

import evaluation_center as suite
from chat_stream import Stopped
from qt_evaluation import EvaluationPage
from qt_tasks import TaskService

MODEL = "qwen3:8b"
DIGEST = "b" * 64
BASE = "http://127.0.0.1:11434"
TAG = {"name": MODEL, "digest": DIGEST}


def expected(case):
    if case.broken:
        return json.dumps({"edits": [{"path": "sample.py", "old": case.broken,
                                      "new": case.accepted[0] + "\n"}]})
    return case.accepted[0]


def result(version="4.4.4", status="pass", ms=1234):
    return dict(suite=suite.SUITE, version=version, model=MODEL, digest=DIGEST,
                when="2026-01-02T03:04:05+00:00", idle=2,
                rows=[dict(status=status, ms=ms) for _ in suite.CASES])


class CriteriaTests(unittest.TestCase):
    def test_correct_solutions_and_strict_exact_match(self):
        for case in suite.CASES:
            with self.subTest(case=case.title):
                self.assertEqual(suite.grade(case, expected(case)), "pass")
                wrong = expected(case).replace("sample.py", "other.py") if case.broken else "Неверно. " + expected(case)
                self.assertNotEqual(suite.grade(case, wrong), "pass")
        self.assertEqual(suite.grade(suite.CASES[3], "```python\ndef square(n):\n    return n**2\n```"), "pass")
        self.assertEqual(suite.grade(suite.CASES[1], "ПЕТЯ"), "pass")

    def test_output_is_never_executed_and_edits_cannot_touch_other_paths(self):
        code = suite.CASES[3]
        repair = suite.CASES[6]
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "probe"
            extra = f"open({str(marker)!r},'w')\n"
            self.assertEqual(suite.grade(code, extra + expected(code)), "miss")
            bad = json.dumps({"edits": [dict(path="sample.py", old=repair.broken, new=extra + repair.accepted[0])]})
            self.assertEqual(suite.grade(repair, bad), "miss")
            self.assertFalse(marker.exists())
            self.assertEqual(suite.grade(repair, bad.replace("sample.py", "../other.py")), "invalid")
        self.assertEqual(suite.grade(code, " " * 4097 + expected(code)), "invalid")
        self.assertEqual(suite.grade(repair, "invalid"), "invalid")

    def test_synthetic_memory_uses_real_retrieval_without_embeddings(self):
        with patch("intelligent_memory._embed_texts") as embedding:
            for case in suite.CASES[-3:]:
                context = suite.messages(case)[0]["content"]
                self.assertIn(case.accepted[0], context)
                self.assertEqual(sum(f in context for f in suite.FACTS), 2)
            embedding.assert_not_called()

    def test_reject_remote_model_address_and_cloud_alias(self):
        with patch("ollama_profile.http.client.HTTPConnection") as client:
            for endpoint in ("https://example.com", "http://user:pass@localhost", BASE + "/unsafe"):
                with self.assertRaises(ValueError):
                    suite.evaluate(endpoint, MODEL, threading.Event(), None)
            for name in ("qwen3:cloud", "qwen3-cloud:latest", "bad name"):
                with self.assertRaises(ValueError):
                    suite.evaluate(BASE, name, threading.Event(), None)
            client.assert_not_called()
        for item in (dict(TAG, remote_model="qwen"), dict(TAG, remote_host="remote"), dict(TAG, digest="")):
            with patch.object(suite, "_request", return_value={"models": [item]}) as request:
                with self.assertRaises(ValueError):
                    suite.evaluate(BASE, MODEL, threading.Event(), None)
                request.assert_called_once()

    def test_single_model_real_loopback_and_stable_benchmark_settings(self):
        received = []

        class Server(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self, obj):
                raw = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self.respond({"models": [TAG]} if self.path == "/api/tags" else {})

            def do_POST(self):
                case = suite.CASES[len(received)]
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path, payload))
                self.respond(dict(model=payload["model"], done=True, message=dict(content=expected(case))))

        server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=.05), daemon=True).start()
        events = []
        run = suite.evaluate("http://127.0.0.1:%s" % server.server_port, MODEL, threading.Event(), events.append)
        self.assertEqual(events, list(range(len(suite.CASES))))
        self.assertEqual(suite.scores(run)[0], [(3, 3)] * 4)
        self.assertEqual(run["digest"], DIGEST)
        for case, (path, payload) in zip(suite.CASES, received, strict=True):
            self.assertEqual(path, "/api/chat")
            self.assertEqual(payload["model"], MODEL)
            self.assertEqual(payload["options"], suite.OPTIONS)
            self.assertIs(payload["think"], False)
            self.assertEqual("format" in payload, case.group == 2)

    def test_correct_guess_cannot_mask_retrieval_loss_or_truncation(self):
        replies = [dict(done=True, model=MODEL, message={"content": expected(c)}) for c in suite.CASES]
        replies[0]["done_reason"] = "length"
        tags = {"models": [TAG]}
        with patch.object(suite, "_request", side_effect=[tags, *replies, tags]), \
                patch.object(suite, "select_memory_records", return_value=[]):
            run = suite.evaluate(BASE, MODEL, threading.Event(), Mock())
        self.assertEqual(run["rows"][0]["status"], "limit")
        self.assertEqual(suite.scores(run)[0], [(2, 3), (3, 3), (3, 3), (0, 3)])

    def test_partial_and_changed_model_cannot_publish_report(self):
        for item in (dict(done=False, model=MODEL, message={}), dict(done=True, model="other", message={})):
            with patch.object(suite, "_request", side_effect=[{"models": [TAG]}, item]):
                with self.assertRaises(ValueError):
                    suite.evaluate(BASE, MODEL, threading.Event(), Mock())
        replies = [dict(done=True, model=MODEL, message={"content": expected(c)}) for c in suite.CASES]
        with patch.object(suite, "_request", side_effect=[
            {"models": [TAG]}, *replies, {"models": [dict(TAG, digest="c" * 64)]}
        ]):
            with self.assertRaisesRegex(ValueError, "изменилась"):
                suite.evaluate(BASE, MODEL, threading.Event(), Mock())

    def test_cancel_stops_next_request(self):
        with patch.object(suite, "_request", return_value={"models": [TAG]}) as request:
            cancel = threading.Event()
            with self.assertRaises(Stopped):
                suite.evaluate(BASE, MODEL, cancel, lambda _: cancel.set())
            request.assert_called_once()

    def test_comparison_requires_matching_versions_of_model_and_suite(self):
        run = result()
        base = result(version="4.4.3", status="miss", ms=2234)
        table = suite.summary_table(run, base)
        self.assertEqual(table[0][-1], "+100 п.п.")
        self.assertEqual(table[-1][-1], "-1.00 с")
        for changed in (dict(base, digest="c" * 64), dict(base, suite=2), dict(base, idle=0)):
            self.assertTrue(all(row[-1] == "—" for row in suite.summary_table(run, changed)))
        self.assertIn("4.4.3", suite.report(run, base))
        self.assertIn("4.4.4", suite.report(run, base))

    def test_history_is_bounded_and_contains_no_answers_or_raw_prompts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "checks.json"
            path.write_text("{")
            self.assertEqual(suite.load_history(path), [])
            private = dict(result(), response="PRIVATE")
            broken = result()
            broken["rows"][0]["status"] = []
            path.write_text(json.dumps([private, broken, *([result()] * 50)]))
            with self.assertRaises(ValueError):
                suite.save_result(path, private)
            history = suite.save_result(path, result(ms=555))
            self.assertEqual(len(history), suite.LIMIT)
            self.assertEqual(suite.load_history(path)[0]["rows"][0]["ms"], 555)
            raw = path.read_text(encoding="utf-8")
            self.assertNotIn("PRIVATE", raw)
            self.assertNotIn(suite.CASES[0].question, raw)


class PageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["ish-evaluation-tests"])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        data = patch("qt_evaluation.DATA_DIR", Path(directory.name))
        data.start()
        self.addCleanup(data.stop)
        self.host = SimpleNamespace(tasks=TaskService(threads=1), smoke=False, notify=Mock(),
                                    config=dict(ollama_model=MODEL, ollama_url=BASE, memory=["PRIVATE"]))
        self.addCleanup(self.host.tasks.shutdown)
        self.page = EvaluationPage(self.host)
        self.addCleanup(self.page.deleteLater)
        self.addCleanup(self.page.shutdown)

    def wait(self):
        until = time.monotonic() + 3
        while self.page.running and time.monotonic() < until:
            self.app.processEvents()
            time.sleep(.005)
        self.assertFalse(self.page.running)

    def test_no_automatic_run_saved_history_comparison_copy_and_clear(self):
        page = self.page
        self.assertFalse(page.running)
        self.assertFalse(page.copy.isEnabled())
        self.assertEqual(page.table.item(0, 1).text(), "—")
        suite.save_result(page.path, result(version="4.4.3", status="miss"))
        suite.save_result(page.path, result())
        with patch.object(suite, "evaluate", return_value=result()) as run:
            page.start.click()
            page._start()
            self.wait()
            run.assert_called_once()
            self.assertNotIn("PRIVATE", str(run.call_args))
        self.assertIn("4.4.3", page.other.currentText())
        self.assertEqual(page.table.item(0, 3).text(), "+100 п.п.")
        with patch("qt_evaluation.QApplication.clipboard") as clipboard:
            page.copy.click()
            self.assertIn("Эталон", clipboard.return_value.setText.call_args.args[0])
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            page.clear.click()
        self.assertFalse(page.path.exists())
        self.assertFalse(page.copy.isEnabled())

    def test_cancellation_discards_late_report_and_prevents_writes(self):
        def late(base, model, event, progress, **kwargs):
            progress(0)
            event.wait(1)
            return result()

        with patch.object(suite, "evaluate", side_effect=late):
            self.page.start.click()
            self.page.cancel.click()
            self.wait()
        self.assertFalse(self.page.path.exists())
        self.assertIn("остановлена", self.page.status.text())
        self.assertFalse(self.page.runs)

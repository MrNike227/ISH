"""Real loopback I/O only. No models, external network or GUI required."""
from __future__ import annotations

import json
import queue
import socket
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from autonomous_build import local_model
from chat_stream import Generation, Stopped, read_stream, request_chat


@contextmanager
def _server(raw_response):
    """Send exactly the bytes requested, then wait for the client to disconnect."""
    ready, disconnected = threading.Event(), threading.Event()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(5)

        def serve():
            with listener.accept()[0] as peer, peer.makefile("rb") as stream:
                peer.settimeout(5)
                length = 0
                for line in stream:
                    if line == b"\r\n":
                        break
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1])
                stream.read(length)
                if raw_response:
                    peer.sendall(raw_response)
                ready.set()
                try:
                    if stream.read(1) == b"":
                        disconnected.set()
                except ConnectionResetError:
                    disconnected.set()

        server = threading.Thread(target=serve, daemon=True)
        server.start()
        try:
            yield listener.getsockname(), ready, disconnected
        finally:
            server.join(timeout=6)


class TransportTests(unittest.TestCase):
    def assert_interrupt(self, raw_response, *, autonomous=False, stream=False, attempt=0):
        stop = threading.Event()
        job = Generation(queue.SimpleQueue(), "id", cancel_event=stop)
        results = queue.SimpleQueue()
        with _server(raw_response) as (address, ready, disconnected):
            def send():
                try:
                    if autonomous:
                        local_model(dict(ollama_url="http://%s:%d" % address,
                                         ollama_model="qwen3:8b", cancel_event=stop), [], attempt=attempt)
                    else:
                        settings = dict(job=job, stream_replies=stream, local_only=True)
                        request_chat(settings, "http://%s:%d/api/chat" % address, {}, timeout=10)
                    results.put("unexpected success")
                except Exception as exc:
                    results.put(exc)

            worker = threading.Thread(target=send, daemon=True)
            worker.start()
            self.assertTrue(ready.wait(4))
            if stream:
                self.assertEqual(job.events.get(timeout=2)[1][1:], ("token", "abc"))
            else:
                time.sleep(.05)  # let the worker enter getresponse() / read()
            self.assertTrue(worker.is_alive())
            if stream:
                job.stop()
            else:
                stop.set()
            worker.join(timeout=1.5)
            self.assertFalse(worker.is_alive(), "cancellation waited for the HTTP timeout")
            self.assertIsInstance(results.get_nowait(), Stopped)
            self.assertTrue(disconnected.wait(1), "server did not see the cancellation")

    def test_waiting_for_ollama_headers_can_be_cancelled(self):
        self.assert_interrupt(b"")

    def test_slow_edit_response_with_connection_close_can_be_cancelled(self):
        self.assert_interrupt(b'HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{"message":')

    def test_stream_cancel_after_first_token_interrupts_blocked_read(self):
        self.assert_interrupt(b'HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n'
                              b'{"message":{"content":"abc"}}\n', stream=True)

    def test_direct_autonomy_connection_is_interruptible(self):
        self.assert_interrupt(b"HTTP/1.0 200 OK\r\n\r\n{", autonomous=True)

    def test_autonomous_fallback_lookup_is_interruptible(self):
        self.assert_interrupt(b"", autonomous=True, attempt=2)

    def test_cancel_before_send_never_opens_connection(self):
        job = Generation(queue.SimpleQueue(), "id")
        job.stop()
        with patch("chat_stream.open_request") as send, self.assertRaises(Stopped):
            request_chat({"job": job}, "http://localhost:11434/api/chat", {})
        send.assert_not_called()

    def test_local_transport_still_rejects_remote_addresses_and_redirects(self):
        settings = {"job": Generation(queue.SimpleQueue(), "id"), "local_only": True}
        with patch("socket.create_connection") as connect, self.assertRaisesRegex(RuntimeError, "localhost"):
            request_chat(settings, "https://example.org/api/chat", {})
        connect.assert_not_called()
        response = b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:1/\r\nContent-Length: 0\r\n\r\n"
        with _server(response) as (address, _, _), self.assertRaisesRegex(RuntimeError, "Перенаправление"):
            request_chat(settings, "http://%s:%d/api/chat" % address, {}, timeout=3)

    def test_http_failure_without_cancel_keeps_status_for_schema_retry(self):
        raw = b"HTTP/1.1 422 Unprocessable Content\r\nContent-Length: 0\r\n\r\n"
        settings = dict(job=Generation(queue.SimpleQueue(), "id"), local_only=True)
        with _server(raw) as (address, _, _), self.assertRaisesRegex(RuntimeError, r"HTTP 422"):
            request_chat(settings, "http://%s:%d/api/chat" % address, {}, timeout=3)

    def test_stream_preserves_server_token_counts_not_chunk_counts(self):
        job = Generation(queue.SimpleQueue(), "id")
        lines = [b'{"message":{"content":"ab"}}\n',
                 b'{"message":{"content":"cd"},"done":true,"eval_count":17,"eval_duration":2000000000}\n']
        job.started = 50
        with patch("chat_stream.time.monotonic", return_value=50.25):
            data = read_stream(lines, False, job)
        self.assertEqual(data["message"]["content"], "abcd")
        self.assertEqual(job.first_token, .25)
        self.assertEqual((data["eval_count"], data["eval_duration"]), (17, 2000000000))

    def test_non_streaming_metrics_do_not_invent_first_token(self):
        expected = {"message": {"content": "ok"}, "eval_count": 8, "eval_duration": 20}
        blob = json.dumps(expected).encode()
        raw = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(blob) + blob
        job = Generation(queue.SimpleQueue(), "id")
        with _server(raw) as (address, _, _):
            result = request_chat(dict(job=job, local_only=True, stream_replies=False),
                                  "http://%s:%d/api/chat" % address, {}, timeout=3)
        self.assertEqual(result, expected)
        self.assertIsNone(job.first_token)

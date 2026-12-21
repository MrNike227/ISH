"""Streaming Chat Completions SSE and Ollama NDJSON, independent of Tk."""
from __future__ import annotations

import json
import queue
import socket
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager

from offline import local_url


class Stopped(Exception):
    pass


class Generation:
    """One identity per request. A late worker cannot append to the next answer."""
    def __init__(self, events, cid, cancel_event=None):
        self.events = events
        self.cid = cid
        self.cancel = cancel_event if cancel_event is not None else threading.Event()
        self.partial = ""
        self.started = 0.0
        self.first_token = None

    def check(self):
        if self.cancel.is_set():
            raise Stopped()

    def stop(self):
        self.cancel.set()

    def emit(self, event, data):
        self.check()
        self.events.put(("generation", (self, event, data)))

    def token(self, value):
        if value:
            if self.first_token is None:
                self.first_token = time.monotonic() - self.started
            self.emit("token", value)

    def approve(self, url, messages):
        result = queue.Queue(maxsize=1)
        self.emit("approve", (url, messages, result))
        while True:
            self.check()
            try:
                if not result.get(timeout=0.15):
                    raise Stopped()
                return
            except queue.Empty:
                continue


class _LocalOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, *args):
        fp.close()
        raise RuntimeError("Перенаправление локального запроса запрещено.")


@contextmanager
def cancellable_connection(connection, cancel):
    """Interrupt HTTP upload, waiting for headers, and blocking reads on cancellation.

    HTTPConnection can relinquish its socket to HTTPResponse as soon as the
    headers arrive. Capture that same socket before reading headers, via the
    instance's response factory. Only the requesting thread closes its buffers.
    """
    if cancel is None:
        yield None
        return
    if cancel.is_set():
        raise Stopped()
    finished = threading.Event()
    active_socket = None

    def track(conn):
        nonlocal connection, active_socket
        if cancel.is_set():
            raise Stopped()
        connection, active_socket = conn, None
        response = conn.response_class

        def capture(sock, *args, **kwargs):
            nonlocal active_socket
            active_socket = sock
            return response(sock, *args, **kwargs)

        conn.response_class = capture
        return conn

    if connection is not None:
        track(connection)

    def interrupt():
        while not finished.wait(.05):
            if cancel.is_set() and connection is not None:
                sock = active_socket or connection.sock
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass  # The response may already have closed normally.
                    return

    watcher = threading.Thread(target=interrupt, name="ISH-HTTP-stop", daemon=True)
    watcher.start()
    try:
        yield track
    finally:
        finished.set()
        watcher.join()
        # A forced EOF can also produce a decoder error or truncated stream.
        # All of those are cancellations, never triggers for a fallback model.
        if cancel.is_set():
            raise Stopped()


class _TrackedHTTP(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    """Keep urllib's proxy, TLS verification and redirect handling intact."""
    def __init__(self, track):
        super().__init__()
        self.track = track

    def do_open(self, http_class, request, **kwargs):
        def create(*args, **options):
            return self.track(http_class(*args, **options))

        return super().do_open(create, request, **kwargs)


def open_request(request, timeout, local_only, track=None):
    handlers = []
    if local_only:
        if not local_url(request.full_url):
            raise RuntimeError("Для этого режима укажи Ollama на localhost или 127.0.0.1.")
        handlers.extend((urllib.request.ProxyHandler({}), _LocalOnly()))
    if track:
        handlers.append(_TrackedHTTP(track))
    return urllib.request.build_opener(*handlers).open(request, timeout=timeout)


def read_stream(response, online, job):
    pieces = []
    reason = None
    complete = False
    stats = {}
    for raw in response:
        job.check()
        line = raw.decode("utf-8").strip()
        if not line or line.startswith((":", "event:", "id:", "retry:")):
            continue
        if line.startswith("data:"):
            line = line[5:].strip()
        if line == "[DONE]":
            complete = True
            break
        data = json.loads(line)
        if data.get("error"):
            raise RuntimeError(str(data["error"])[:500])
        if online:
            choices = data.get("choices")
            if not choices:
                continue
            choice = choices[0]
            text = (choice.get("delta") or choice.get("message") or {}).get("content")
            reason = choice.get("finish_reason") or reason
            complete = bool(reason or "message" in choice)
        else:
            text = data.get("message", {}).get("content")
            reason = data.get("done_reason")
            complete = bool(data.get("done"))
            if complete:
                # The server counts tokens, network chunks do not correspond to them.
                stats = {key: data[key] for key in ("eval_count", "eval_duration") if key in data}
        if isinstance(text, str) and text:
            pieces.append(text)
            job.token(text)
        if complete:
            break
    job.check()
    if not complete:
        raise RuntimeError("Поток ответа прерван. Повтори запрос.")
    message = {"content": "".join(pieces)}
    if online:
        return {"choices": [{"message": message, "finish_reason": reason}]}
    return {"message": message, "done_reason": reason, **stats}


def request_chat(settings, url, payload, headers=None, timeout=180, *, online=False):
    job = settings["job"]
    job.check()
    stream = settings.get("stream_replies", True)
    body = json.dumps({**payload, "stream": stream}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json", **(headers or {})
    })
    local_only = not online and settings.get("local_only", False)
    with cancellable_connection(None, job.cancel) as track:
        try:
            with open_request(request, timeout, local_only, track) as response:
                job.check()
                if stream:
                    return read_stream(response, online, job)
                return json.load(response)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise RuntimeError(f"HTTP {exc.code} · {exc.reason}") from exc

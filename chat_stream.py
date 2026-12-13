"""Streaming Chat Completions SSE and Ollama NDJSON, independent of Tk."""
from __future__ import annotations

import json
import queue
import threading
import time
import urllib.error
import urllib.request

from offline import local_url


class Stopped(Exception):
    pass


class Generation:
    """One identity per request. A late worker cannot append to the next answer."""
    def __init__(self, events, cid):
        self.events = events
        self.cid = cid
        self.cancel = threading.Event()
        self.response = None
        self.partial = ""
        self.started = 0.0
        self.first_token = None

    def check(self):
        if self.cancel.is_set():
            raise Stopped()

    def stop(self):
        self.cancel.set()
        response = self.response
        if response is not None:
            # Closing a buffered stream can wait on a read. Never block Tk.
            threading.Thread(target=response.close, daemon=True).start()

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
    def redirect_request(self, *args):
        raise RuntimeError("Перенаправление локального запроса запрещено.")


def open_request(request, timeout, local_only):
    if local_only:
        if not local_url(request.full_url):
            raise RuntimeError("Для этого режима укажи Ollama на localhost или 127.0.0.1.")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _LocalOnly())
        return opener.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


def read_stream(response, online, job):
    pieces = []
    reason = None
    complete = False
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
    return {"message": message, "done_reason": reason}


def request_chat(settings, url, payload, headers=None, timeout=180, *, online=False):
    job = settings["job"]
    job.check()
    stream = settings.get("stream_replies", True)
    body = json.dumps({**payload, "stream": stream}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json", **(headers or {})
    })
    local_only = not online and settings.get("local_only", False)
    try:
        with open_request(request, timeout, local_only) as response:
            job.response = response
            job.check()
            if stream:
                return read_stream(response, online, job)
            return json.load(response)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} · {exc.reason}") from exc
    finally:
        job.response = None

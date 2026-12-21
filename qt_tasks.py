"""Bounded background work for the Qt client. Widgets and callbacks stay on the GUI thread."""
from __future__ import annotations

import multiprocessing
import os
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass

from PySide6.QtCore import QObject, QTimer, Qt, Signal, Slot


@dataclass(frozen=True)
class Sample:
    name: str
    kind: str
    wait_ms: float
    duration_ms: float
    status: str


def worker_identity():
    return os.getpid()


def _compute(function, args):
    started = time.monotonic()
    try:
        return started, function(*args), None
    except Exception as error:
        return started, None, error


class Task:
    def __init__(self, name, kind):
        self.name = name
        self.kind = kind
        self.created = time.monotonic()
        self.started = None
        self.cancelled = threading.Event()

    def cancel(self):
        """Suppress delivery and skip queued IO. Active jobs use their own stop tokens."""
        self.cancelled.set()


class TaskService(QObject):
    finished = Signal(object, object, object, float)
    error = Signal(str)
    problem = Signal(str, object)
    changed = Signal()
    heartbeat = Signal()

    def __init__(self, parent=None, *, threads=4):
        super().__init__(parent)
        self.samples = deque(maxlen=200)
        self.delays = deque(maxlen=600)
        self._callbacks = {}
        self._pool = None
        self._pending = queue.Queue()
        self._chat = queue.Queue()
        self._closed = threading.Event()
        self.finished.connect(self._deliver, Qt.ConnectionType.QueuedConnection)
        self._threads = [threading.Thread(target=self._worker, args=(self._pending,), name=f"ISH-IO-{i}", daemon=True)
                         for i in range(threads)]
        # Keep a worker available for a foreground reply even during long downloads.
        self._threads.append(threading.Thread(target=self._worker, args=(self._chat,), name="ISH-chat", daemon=True))
        for thread in self._threads:
            thread.start()
        self._beat = QTimer(self)
        self._beat.setTimerType(Qt.TimerType.PreciseTimer)
        self._beat.timeout.connect(self._tick)
        self._last = time.monotonic()
        self._beat.start(100)

    def _tick(self):
        self.heartbeat.emit()
        now = time.monotonic()
        self.delays.append(max(0, (now - self._last) * 1000 - self._beat.interval()))
        self._last = now

    @property
    def active(self):
        return len(self._callbacks)

    def _register(self, name, kind, on_success, on_error):
        if self._closed.is_set():
            raise RuntimeError("ИШ завершает работу.")
        task = Task(name, kind)
        self._callbacks[task] = (on_success, on_error)
        if self.active > 64:
            self._report(task, None, RuntimeError("Очередь заполнена. Повторите операцию позже."))
        return task

    def submit(self, name, work, on_success=None, on_error=None):
        task = self._register(name, "Поток", on_success, on_error)
        if self.active <= 64:
            self._pending.put((task, work))
        return task

    def submit_chat(self, name, work, on_success=None, on_error=None):
        task = self._register(name, "Чат", on_success, on_error)
        if self.active <= 64:
            self._chat.put((task, work))
        return task

    def _report(self, task, value, error):
        if not self._closed.is_set():
            try:
                self.finished.emit(task, value, error, time.monotonic())
            except RuntimeError:
                # The QObject may have just been destroyed during shutdown.
                if not self._closed.is_set():
                    raise

    def _worker(self, jobs):
        while not self._closed.is_set():
            item = jobs.get()
            if item is None:
                break
            task, work = item
            task.started = time.monotonic()
            try:
                self._report(task, None if task.cancelled.is_set() else work(), None)
            except Exception as error:
                self._report(task, None, error)
            finally:
                # Do not keep a closure with file content alive while the pool is idle.
                del item, task, work

    def cpu(self, name, function, *args, on_success=None, on_error=None):
        """Run an importable function on plain serializable values in a separate process."""
        task = self._register(name, "Процесс", on_success, on_error)
        if self.active > 64:
            return task

        def done(payload):
            task.started, result, error = payload
            self._report(task, result, error)

        try:
            if self._pool is None:
                self._pool = multiprocessing.get_context("spawn").Pool(1)
            self._pool.apply_async(_compute, (function, args), callback=done,
                                   error_callback=lambda exc: self._report(task, None, exc))
        except Exception as error:
            self._report(task, None, error)
        return task

    @Slot(object, object, object, float)
    def _deliver(self, task, value, error, ended):
        pair = self._callbacks.pop(task, None)
        if pair is None or self._closed.is_set():
            return
        started = task.started or ended
        cancelled = task.cancelled.is_set()
        status = "Отменено" if cancelled else "Ошибка" if error is not None else "Готово"
        self.samples.append(Sample(task.name, task.kind, max(0, started-task.created)*1000,
                                   max(0, ended-started)*1000, status))
        self.changed.emit()
        if cancelled:
            return
        success, failure = pair
        try:
            if error is not None:
                self.problem.emit(task.name, error)
                if failure:
                    failure(error)
                else:
                    self.error.emit(str(error))
            elif success:
                success(value)
        except Exception as exc:
            self.problem.emit(task.name, exc)
            self.error.emit(f"Не удалось показать результат. {exc}")

    def shutdown(self):
        if self._closed.is_set():
            return
        self._closed.set()
        self._beat.stop()
        for task in self._callbacks:
            task.cancel()
        self._callbacks.clear()
        for jobs, count in ((self._pending, len(self._threads) - 1), (self._chat, 1)):
            while not jobs.empty():
                try:
                    jobs.get_nowait()
                except queue.Empty:
                    break
            for _ in range(count):
                jobs.put(None)
        if self._pool is not None:
            self._pool.terminate()
            self._pool.join()
            self._pool = None

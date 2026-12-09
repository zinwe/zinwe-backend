"""
A bounded queue of sends drained by a fixed set of background threads (DECISIONS L49–L53, the sign-in code timing
oracle).

Sign-in codes are emailed off the request: the request only puts one job on the queue, the same job whether or not
the email has an account, so the answer time never tells. The old way (a thread per request, and the send done in the
request when 16 were already running) brought the oracle back under load: once every slot was busy a real account's
answer took the SMTP time and an unknown email's didn't. Here a busy queue only makes the email later, for everyone.

When the queue is full (a flood: `maxsize` sends waiting) the job is dropped and logged, never run in the request; the
person asks for a new code. Workers start on the first job and live with the process (daemon threads). Each job gets
`close_old_connections()` before and the thread's DB connection closed after, as `z_devices.web_push` does.
"""
from __future__ import annotations

import logging
import queue
import threading
from typing import Any, Callable

from django.db import close_old_connections, connection


class SendQueue:
    def __init__(self, name: str, workers: int = 4, maxsize: int = 1000, logger: str = "zinwe.auth") -> None:
        self.name = name
        self.workers = workers
        self._queue: queue.Queue[tuple[Callable[..., Any], tuple[Any, ...]]] = queue.Queue(maxsize)
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._log = logging.getLogger(logger)

    def _start_workers(self) -> None:
        with self._lock:
            self._threads = [t for t in self._threads if t.is_alive()]
            while len(self._threads) < self.workers:
                thread = threading.Thread(target=self._work, name=f"{self.name}-{len(self._threads) + 1}", daemon=True)
                thread.start()
                self._threads.append(thread)

    def submit(self, fn: Callable[..., Any], *args: Any) -> bool:
        """Queue `fn(*args)`; returns at once. False (logged) when the queue is full: the job is dropped."""
        self._start_workers()
        try:
            self._queue.put_nowait((fn, args))
        except queue.Full:
            self._log.error("%s: %s sends already waiting; this one was dropped", self.name, self._queue.maxsize)
            return False
        return True

    def _work(self) -> None:
        while True:
            fn, args = self._queue.get()
            try:
                close_old_connections()
                fn(*args)
            except Exception:  # noqa: BLE001 -- the jobs log their own failures; never let a worker die
                self._log.exception("%s: send failed", self.name)
            finally:
                try:
                    connection.close()
                finally:
                    self._queue.task_done()

    def join(self) -> None:
        """Wait until every queued job ran (tests)."""
        self._queue.join()

    def waiting(self) -> int:
        return self._queue.qsize()

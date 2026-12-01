"""Bound synchronous provider reads, including connection and header waits."""

from concurrent.futures import Future
from threading import Lock, Thread
from time import monotonic


class FeedDeadline:
    """One deadline and at most one in-flight read per adapter."""

    def __init__(self, timeout, error_type, subject):
        self._timeout = timeout
        self._error_type = error_type
        self._subject = subject
        self._lock = Lock()

    def remaining(self, deadline):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise self._error_type(f"{self._subject} read exceeded its deadline.")
        return remaining

    def run(self, read):
        deadline = monotonic() + self._timeout
        if not self._lock.acquire(blocking=False):
            raise self._error_type(f"An {self._subject} read is already in progress.")
        result = Future()

        def work():
            try:
                try:
                    value = read(deadline)
                finally:
                    self._lock.release()
            except BaseException as error:
                result.set_exception(error)
            else:
                result.set_result(value)

        # urllib's socket timeout is per operation. Bound the caller while
        # the in-flight worker finishes or observes the deadline.
        try:
            Thread(target=work, daemon=True).start()
        except BaseException:
            self._lock.release()
            raise
        try:
            value = result.result(timeout=self.remaining(deadline))
        except TimeoutError:
            raise self._error_type(f"{self._subject} read exceeded its deadline.") from None
        self.remaining(deadline)
        return value

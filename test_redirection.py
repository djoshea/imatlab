"""Regression tests for imatlab._redirection.

These need no MATLAB, no engine and no installed kernelspec: `redirect` only
needs an fd and a callback.  Run with::

    python -m unittest test_redirection -v

Note that the tests redirect a scratch fd rather than fd 1 or 2 -- redirecting
the real std streams would fight pytest's own capture.
"""

import os
import sys
import tempfile
import threading
import time
import unittest

from imatlab import _redirection


def _wait_for(predicate, timeout=5.0):
    """Delivery is asynchronous, so poll instead of assuming."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _redirect_threads():
    return [t for t in threading.enumerate()
            if t.name.startswith("imatlab-redirect-")]


class RedirectTests(unittest.TestCase):

    def setUp(self):
        self.fd = os.open(os.devnull, os.O_WRONLY)
        self.addCleanup(self._close_fd)
        self.received = []

    def _close_fd(self):
        try:
            os.close(self.fd)
        except OSError:
            pass

    def collect(self, text):
        self.received.append(text)

    @property
    def text(self):
        return "".join(self.received)

    def test_split_multibyte_character_is_reassembled(self):
        # The exact failure that killed the drain thread: a strict decode of a
        # chunk ending mid-character raises UnicodeDecodeError.
        with _redirection.redirect(self.fd, self.collect):
            os.write(self.fd, b"\xe2\x96")
            time.sleep(0.1)
            os.write(self.fd, b"\x88")
            self.assertTrue(_wait_for(lambda: self.text == "█"))

    def test_invalid_utf8_does_not_kill_the_thread(self):
        with _redirection.redirect(self.fd, self.collect):
            os.write(self.fd, b"\xffbad")
            self.assertTrue(_wait_for(lambda: "bad" in self.text))
            self.assertIn("�", self.text)
            os.write(self.fd, b"after")
            self.assertTrue(_wait_for(lambda: "after" in self.text))

    def test_raising_callback_does_not_stop_delivery(self):
        calls = []

        def callback(text):
            calls.append(text)
            if len(calls) == 1:
                raise RuntimeError("boom")

        with _redirection.redirect(self.fd, callback) as handle:
            os.write(self.fd, b"first")
            self.assertTrue(_wait_for(lambda: len(calls) >= 1))
            self.assertTrue(_wait_for(lambda: handle.n_errors >= 1))
            os.write(self.fd, b"second")
            self.assertTrue(_wait_for(
                lambda: any("second" in c for c in calls[1:])))

    def test_flood_drops_oldest_and_never_blocks_the_writer(self):
        os.environ["IMATLAB_OUTPUT_BUFFER_BYTES"] = str(1 << 16)
        self.addCleanup(os.environ.pop, "IMATLAB_OUTPUT_BUFFER_BYTES", None)

        gate = threading.Event()
        first = threading.Event()

        def callback(text):
            first.set()
            gate.wait(10)
            self.received.append(text)

        payload = b"x" * 4096
        with _redirection.redirect(self.fd, callback) as handle:
            os.write(self.fd, b"PRIME")  # Park the sender inside the callback.
            self.assertTrue(_wait_for(first.is_set))
            # The sender is parked in the callback; the drainer must keep
            # draining regardless, so these writes cannot block.
            started = time.monotonic()
            for _ in range(512):            # 2 MiB against a 64 KiB cap
                os.write(self.fd, payload)
            os.write(self.fd, b"TAIL")
            elapsed = time.monotonic() - started
            gate.set()
            self.assertTrue(_wait_for(lambda: "TAIL" in self.text))

        self.assertLess(elapsed, 5.0, "writer was blocked by a slow consumer")
        self.assertGreater(handle.dropped_bytes, 0)
        self.assertIn("[imatlab: dropped", self.text)
        self.assertTrue(self.text.endswith("TAIL"))

    def test_teardown_restores_fd_and_stops_threads(self):
        before = _redirect_threads()
        with _redirection.redirect(self.fd, self.collect):
            os.write(self.fd, b"hello")
            self.assertTrue(_wait_for(lambda: "hello" in self.text))
            self.assertEqual(len(_redirect_threads()) - len(before), 2)
        self.assertTrue(_wait_for(
            lambda: _redirect_threads() == before, timeout=10))
        # The fd is usable again and no longer feeds the callback.
        os.write(self.fd, b"ignored")
        time.sleep(0.2)
        self.assertNotIn("ignored", self.text)


class SafeExcepthookTests(unittest.TestCase):

    def setUp(self):
        self._thread_hook = threading.excepthook
        self._unraisable_hook = sys.unraisablehook
        self.addCleanup(self._restore)

    def _restore(self):
        threading.excepthook = self._thread_hook
        sys.unraisablehook = self._unraisable_hook

    def test_thread_traceback_goes_to_the_given_fd(self):
        # Without this hook, a dying thread's traceback goes through C stdio
        # while holding the GIL, which is half of the deadlock being fixed.
        with tempfile.TemporaryFile() as sink:
            _redirection.install_safe_excepthook(sink.fileno())

            def boom():
                raise ValueError("kaboom")

            thread = threading.Thread(target=boom, name="exploding")
            thread.start()
            thread.join(5)
            self.assertFalse(thread.is_alive())

            sink.seek(0)
            written = sink.read().decode("utf-8", "replace")

        self.assertIn("exploding", written)
        self.assertIn("ValueError: kaboom", written)


if __name__ == "__main__":
    unittest.main()

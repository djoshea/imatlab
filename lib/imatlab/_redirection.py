"""Capture of C-level stdout/stderr.

Inspired from https://github.com/minrk/wurlitzer, but using sockets in order to
support Windows.

Safety contract for the threads started here
--------------------------------------------
They are the *only* readers of the socket that has been dup2'd over the
captured fd.  If they die or stall, that socket's buffer fills and any C code
writing to the fd blocks inside ``write()`` **while holding the C stdio FILE
lock**.  In this kernel that writer is the MATLAB engine's dispatch thread,
which runs inside this process and which also delivers the engine's completion
events, so a stalled reader hangs cell execution as well.

Worse: any CPython path that then does a GIL-holding ``fprintf``/``fflush`` on
that same FILE blocks *with the GIL held*, freezing every thread in the
process -- including ipykernel's control channel, so interrupt and restart stop
working too.  The default threading excepthook is exactly such a path, which is
why `install_safe_excepthook` exists.

So these threads must never raise out of their loop, must never call
``print``/``sys.std*``/``logging``/``warnings``, and must drain the socket
completely before doing anything slow.
"""

import codecs
from collections import deque
from contextlib import contextmanager
import os
import select
from selectors import DefaultSelector, EVENT_READ
import socket
import sys
import threading
import traceback

_RECV_SIZE = 1 << 16        # bytes per recv()
_SOCK_BUF = 1 << 20         # requested socket buffer; macOS defaults to ~8 KiB
_DEFAULT_CAP = 4 << 20      # bytes retained before the oldest output is dropped
_SELECT_TIMEOUT = 0.2       # how often the threads re-check `running`
_JOIN_TIMEOUT = 2.0
_MAX_REPORTS = 5            # internal error reports written to the saved fd
_KEEP_ERRORS = 20           # internal errors retained on the handle
_MAX_CALLBACK_FAILURES = 10


def _buffer_cap():
    try:
        return max(1 << 16, int(os.environ["IMATLAB_OUTPUT_BUFFER_BYTES"]))
    except (KeyError, ValueError):
        return _DEFAULT_CAP


class RedirectHandle:
    """Yielded by `redirect`; exposes what the drain threads swallowed."""

    def __init__(self, fd, save_fd):
        self.fd = fd
        self.save_fd = save_fd
        self.errors = deque(maxlen=_KEEP_ERRORS)
        self.n_errors = 0
        self.dropped_bytes = 0


@contextmanager
def redirect(fd, callback, encoding="utf-8", on_error=None):
    """Redirect C-level `fd` into `callback`.

    `callback` receives `str`, decoded incrementally with ``errors="replace"``,
    so neither a multi-byte character split across a recv() boundary nor a
    stray non-UTF-8 byte can raise.  Exceptions escaping `callback` are
    swallowed and reported best-effort -- see the module docstring for why they
    must never propagate.

    Two threads are used.  The drainer only ever recv()s, into a byte-capped
    ring buffer; the sender decodes and calls `callback`.  So a slow or broken
    consumer costs output, not a parked writer.  Once the buffer is full the
    *oldest* bytes are dropped and a marker is emitted in their place.
    """
    handle = RedirectHandle(fd, os.dup(fd))
    save_fd = handle.save_fd
    save_fd_open = True
    running = True

    def report(message):
        """Best-effort internal error report.  Must never raise or block."""
        handle.n_errors += 1
        handle.errors.append(message)
        if handle.n_errors > _MAX_REPORTS:
            return
        if on_error is not None:
            try:
                on_error("%s", message)
                return
            except BaseException:
                pass
        try:
            if not save_fd_open:
                return
            payload = ("\n[imatlab] " + message + "\n").encode("utf-8",
                                                               "replace")
            # `save_fd` shares its file description with the original fd, so we
            # must not set O_NONBLOCK on it; poll for writability instead.
            if select.select([], [save_fd], [], 0)[1]:
                os.write(save_fd, payload[:4096])
        except BaseException:
            pass

    s_in, s_out = socket.socketpair()
    try:
        for sock, opt in ((s_in, socket.SO_SNDBUF), (s_out, socket.SO_RCVBUF)):
            try:
                sock.setsockopt(socket.SOL_SOCKET, opt, _SOCK_BUF)
            except OSError:
                pass  # Best effort: the kernel may cap or refuse the request.
        os.dup2(s_in.fileno(), fd)
    finally:
        # `s_in.close()`, *not* `os.close(s_in.fileno())`: the latter leaves the
        # socket object believing it still owns that fd number, so its __del__
        # closes it a second time -- possibly after the number has been recycled
        # by an unrelated open().  `fd` now holds the only reference to this
        # endpoint, so the socketpair stays alive.
        s_in.close()
    s_out.setblocking(False)

    sel = DefaultSelector()
    sel.register(s_out, EVENT_READ)

    cap = _buffer_cap()
    cond = threading.Condition()
    chunks = deque()
    buffered = 0
    dropped = 0
    drain_done = False

    def drain_once():
        """Empty the socket.  Returns ``(chunks, still_open)``."""
        got = []
        while True:
            try:
                data = s_out.recv(_RECV_SIZE)
            except (BlockingIOError, InterruptedError):
                return got, True    # Momentarily empty; go back to select().
            except OSError:
                return got, False   # ECONNRESET / EBADF: treat as EOF.
            if not data:
                return got, False   # Peer gone.  Must not spin on select().
            got.append(data)
            if len(data) < _RECV_SIZE:
                return got, True    # Drained; skip a guaranteed-EAGAIN recv().

    def drainer():
        nonlocal buffered, dropped, drain_done
        open_ = True
        try:
            while running and open_:
                try:
                    # Never `_, = sel.select()`: with a timeout that unpack
                    # raises ValueError, which is the failure this whole
                    # rewrite exists to prevent.
                    if not sel.select(_SELECT_TIMEOUT):
                        continue
                    got, open_ = drain_once()
                    if not got:
                        continue
                    with cond:
                        chunks.extend(got)
                        buffered += sum(map(len, got))
                        while buffered > cap and len(chunks) > 1:
                            stale = chunks.popleft()
                            buffered -= len(stale)
                            dropped += len(stale)
                        cond.notify()
                except BaseException as exc:
                    report("drain thread for fd {}: {!r}".format(fd, exc))
        finally:
            with cond:
                drain_done = True
                cond.notify_all()

    def sender():
        nonlocal buffered, dropped
        decoder = codecs.getincrementaldecoder(encoding or "utf-8")("replace")
        failures = 0
        deliver = True
        while True:
            with cond:
                while not chunks and not drain_done:
                    cond.wait(_SELECT_TIMEOUT)
                if not chunks:
                    if drain_done:
                        break
                    continue
                batch = b"".join(chunks)
                chunks.clear()
                buffered = 0
                lost, dropped = dropped, 0
            try:
                if lost:
                    # The stream now has a hole in it, so whatever partial
                    # character the decoder was holding is meaningless.
                    decoder.reset()
                    handle.dropped_bytes += lost
                text = decoder.decode(batch)
                if lost:
                    text = ("\n[imatlab: dropped {} bytes of output]\n"
                            .format(lost)) + text
                if text and deliver:
                    callback(text)
                failures = 0
            except BaseException as exc:
                failures += 1
                report("output callback for fd {} failed ({}): {!r}"
                       .format(fd, failures, exc))
                if deliver and failures >= _MAX_CALLBACK_FAILURES:
                    # Keep draining, stop delivering: losing output beats
                    # wedging the process behind a broken consumer.
                    deliver = False
                    report("output callback for fd {} failed {} times; "
                           "discarding further output from this stream"
                           .format(fd, failures))
        try:
            text = decoder.decode(b"", True)  # Flush a trailing partial char.
            if text and deliver:
                callback(text)
        except BaseException:
            pass

    drain_thread = threading.Thread(
        target=drainer, name="imatlab-redirect-drain-{}".format(fd),
        daemon=True)
    send_thread = threading.Thread(
        target=sender, name="imatlab-redirect-send-{}".format(fd), daemon=True)
    drain_thread.start()
    send_thread.start()

    try:
        yield handle
    finally:
        running = False
        save_fd_open = False
        os.dup2(save_fd, fd)  # Drops the last ref to s_in, so s_out sees EOF.
        drain_thread.join(timeout=_JOIN_TIMEOUT)
        with cond:
            drain_done = True
            cond.notify_all()
        send_thread.join(timeout=_JOIN_TIMEOUT)
        if drain_thread.is_alive() or send_thread.is_alive():
            # Leak save_fd, s_out and the selector.  A live thread may still
            # touch them, and writing into a recycled fd number would be worse
            # than the leak.
            report("redirect teardown for fd {}: threads still alive, "
                   "leaking descriptors".format(fd))
        else:
            os.close(save_fd)
            sel.close()
            s_out.close()


def install_safe_excepthook(fd):
    """Route uncaught thread tracebacks to `fd`, bypassing C stdio.

    CPython's default threading excepthook prints through the C ``stdout``/
    ``stderr`` FILE objects **while holding the GIL** (``print_exception``
    starts with ``fflush(stdout)``).  If those fds have been redirected into a
    socket whose buffer is full -- exactly what `redirect` sets up while MATLAB
    is writing -- that ``fflush`` blocks on the stdio lock with the GIL held,
    and every thread in the process stops for good.

    ``os.write`` takes no stdio lock and releases the GIL, so routing
    tracebacks through it removes that failure mode for *any* thread, whatever
    raised.  It does not cover CPython's other GIL-holding ``fprintf`` paths
    (``PySys_WriteStderr``, the fatal-error handlers); those are made unlikely
    instead by `redirect` keeping the socket drained.
    """
    def write(header, exc_type, exc_value, exc_tb):
        try:
            text = header + "".join(
                traceback.format_exception(exc_type, exc_value, exc_tb))
            payload = text.encode("utf-8", "replace")
            # A short wait, not zero: a traceback is worth a moment. select()
            # releases the GIL, so this can never reproduce the deadlock above.
            if select.select([], [fd], [], 0.5)[1]:
                os.write(fd, payload)
        except BaseException:
            pass

    def thread_hook(args):
        name = getattr(args.thread, "name", None) or "<unknown>"
        write("\n[imatlab] uncaught exception in thread {}:\n".format(name),
              args.exc_type, args.exc_value, args.exc_traceback)

    def unraisable_hook(args):
        write("\n[imatlab] unraisable exception in {!r}:\n".format(args.object),
              args.exc_type, args.exc_value, args.exc_traceback)

    threading.excepthook = thread_hook
    sys.unraisablehook = unraisable_hook

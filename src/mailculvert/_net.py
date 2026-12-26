"""Connections whose every step ends in time."""

from __future__ import annotations

import _thread
import selectors
import socket
import ssl
import threading
from collections.abc import Callable, Sequence
from contextvars import copy_context
from functools import cache
from ipaddress import IPv4Address
from queue import Empty, SimpleQueue
from time import monotonic
from typing import Any, TypeVar

# For the name, TCP and TLS together. A port that a host blocks must leave time for the next account.
CONNECT_TIMEOUT = 10.0
_CHUNK = 64 * 1024
# Of a socket without a timeout.
_NOT_NOW = (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError)

T = TypeVar("T")


class Deadline:
    __slots__ = ("_at",)

    def __init__(self, seconds: float) -> None:
        self._at = monotonic() + seconds

    def left(self) -> float:
        """Seconds; an error when there are none."""
        left = self._at - monotonic()
        if left <= 0:
            raise TimeoutError("the time is over")
        return left

    def acquire(self, lock: threading.RLock) -> bool:
        """Whether it got the lock and there is time left to use it. The caller releases it also when there is not."""
        return lock.acquire(timeout=max(0, self._at - monotonic())) and not self.is_over()

    def within(self, seconds: float) -> Deadline:
        """The earlier one of this and that many seconds from now."""
        step = Deadline(seconds)
        return step if step._at < self._at else self

    def is_over(self, after: float = 0) -> bool:
        return monotonic() + after >= self._at


def bounded(work: Callable[[], T], deadline: Deadline) -> T:
    """Runs what the standard library cannot interrupt in a thread of its own, which is left behind when time is up."""
    # Neither a `Future` nor `threading.Thread`: an exception of a signal handler can leave their locks taken, and with
    # that of `threading` no thread of the process starts any more. These two are one step each.
    done: SimpleQueue[tuple[Any, BaseException | None]] = SimpleQueue()

    def run() -> None:
        try:
            done.put((work(), None))
        except BaseException as error:
            done.put((None, error))

    left = deadline.left()
    try:
        # The end of the interpreter does not wait for it, but for the caller.
        _thread.start_new_thread(copy_context().run, (run,))
    except RuntimeError:
        # No new threads: the interpreter is shutting down, or the system has no more.
        return work()
    result: T
    try:
        result, error = done.get(timeout=left)
    except Empty:
        raise TimeoutError("no answer in time") from None
    if error is not None:
        raise error
    return result


def is_loopback(host: str) -> bool:
    if host in ("localhost", "::1"):
        return True
    try:
        return IPv4Address(host).is_loopback
    except ValueError:
        return False


@cache
def tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


class Connection:
    """A socket that takes the time left before every step. All errors are ``OSError``."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock

    def secure(self, host: str, deadline: Deadline) -> None:
        """Goes on with TLS. The certificate and its name have been checked when this returns."""
        try:
            self._sock = tls_context().wrap_socket(self._sock, server_hostname=host, do_handshake_on_connect=False)
        except ValueError:
            raise OSError("the host has a name that TLS cannot check") from None
        self._sock.settimeout(deadline.left())
        assert isinstance(self._sock, ssl.SSLSocket)
        self._sock.do_handshake()

    def send(self, data: bytes | memoryview, deadline: Deadline) -> None:
        """``sendall`` of TLS would begin its timeout anew for every record."""
        view = memoryview(data)
        while view:
            self._sock.settimeout(deadline.left())
            view = view[self._sock.send(view[:_CHUNK]) :]

    def send_until_answered(
        self, data: bytes | memoryview, deadline: Deadline, is_answer: Callable[[bytes], bool] = lambda _: True
    ) -> bytes | None:
        """Stops when the other side says something, which is returned; it may take no more. Nothing when it closed.

        ``None`` when all has been sent and there is no answer yet. What ``is_answer`` denies does not stop it.
        """
        view = memoryview(data)
        while True:
            received = self.receive_now()
            if received is not None:
                if is_answer(received):
                    return received
            elif not view:
                return None
            else:
                try:
                    view = view[self._sock.send(view[:_CHUNK]) :]
                except _NOT_NOW:
                    with selectors.DefaultSelector() as selector:
                        selector.register(self._sock, selectors.EVENT_READ | selectors.EVENT_WRITE)
                        selector.select(deadline.left())
            deadline.left()

    def receive_into(self, buffer: memoryview, deadline: Deadline) -> int:
        self._sock.settimeout(deadline.left())
        return self._sock.recv_into(buffer)

    def receive(self, deadline: Deadline) -> bytes:
        """Nothing when the other side has closed."""
        self._sock.settimeout(deadline.left())
        return self._sock.recv(_CHUNK)

    def receive_now(self) -> bytes | None:
        """What is there already. ``None`` when that is nothing."""
        self._sock.settimeout(0)
        try:
            return self._sock.recv(_CHUNK)
        except _NOT_NOW:
            return None

    def close(self) -> None:
        self._sock.close()


def connect(host: str, port: int, *, tls: bool, deadline: Deadline) -> Connection:
    """Opens a new connection. With TLS the certificate has been checked."""
    step = deadline.within(CONNECT_TIMEOUT)
    try:
        # The resolver of the system has no timeout.
        found = bounded(lambda: socket.getaddrinfo(host, port, type=socket.SOCK_STREAM), step)
    except UnicodeError:
        raise OSError("the host has a name that is not valid") from None
    connection = Connection(_open(found, step))
    try:
        if tls:
            connection.secure(host, step)
    except BaseException:
        connection.close()
        raise
    return connection


def _open(found: Sequence[tuple[int, int, int, str, tuple[Any, ...]]], step: Deadline) -> socket.socket:
    reason = "the host has no address"
    for index, (family, kind, protocol, _, address) in enumerate(found):
        # An address that swallows everything leaves its share to the others.
        share = step.left() / (len(found) - index)
        try:
            sock = socket.socket(family, kind, protocol)
        except OSError as error:
            reason = str(error)
            continue
        try:
            sock.settimeout(share)
            sock.connect(address)
            # The final dot follows the message by itself and must not wait for the other side to confirm that.
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return sock
        except OSError as error:
            sock.close()
            reason = str(error)
        except BaseException:
            sock.close()
            raise
    raise OSError(reason)
